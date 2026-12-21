"""SAFARI's hook in the evaluation loop: every step it updates the persistent
instances and the wall map and derives the regions from them; when a region settles it takes
the region's snapshot and labels the region from it; then the settled regions and the
planner's frontiers are decided on (decisions.Policy).

The modes: `base` builds all of this without acting on it, so it neither listens
nor talks to the planner; `full` acts; `no_mask` never masks a frontier; `no_reobserve` never
re-observes; `proximity` leaves the regions without label and representative (no Qwen call at
a settle); `exhaustive` re-observes every region that has something to re-observe, without
asking the VLM.

Per episode it writes, under <output>/safari/<scene>_<index>/: events.jsonl (instance merges;
region settles with the Qwen request and reply; regions that ended; in the acting modes the
decisions with their requests and replies, the triggers skipped, the masks given back and the
exhaustion viewpoints sent), steps.jsonl (per-step counts, time and the planner's last round),
summary.json, the region snapshots, and the final state: instances.json, their voxels in
instances.npz, the wall map and the trajectory in map.npz. An episode may end before any step
or any queried frame: its outputs are then empty. Visualization (smoke) also lets Qwen give reasons and saves, per
decision, the frontier snapshots shown and what a top-down picture needs (decision_*.npz).
"""

import json
import os
import time

import numpy as np

from safari import frontiers, geometry, labeling, snapshots
from safari.instances import InstanceMap, frame_instances
from safari.qwen import QwenClient
from safari.regions import RegionMap
from safari.vocabulary import PROMPTS
from safari.walls import WallMap
from vlm.detector.sam3 import SAM3Client

MODES = ("off", "base", "full", "no_mask", "no_reobserve", "proximity", "exhaustive")
STRIDE = 2  # of a run of forward steps, every STRIDE-th one's frame queries the vocabulary
# What a step's time goes to; the last four in the acting modes only (decisions.Policy.step).
# The first is a request the evaluation waits for together with its own requests on the frame
# (detect); the others add to the step
STAGES = (
    "sam3_vocabulary", "instances", "regions", "snapshots", "labeling",
    "planner", "frontier_snapshots", "viewpoints", "decision",
)


class Safari:
    def __init__(self, mode, cfg, output_dir, visualize, sim):
        """sim: the evaluation's HabitatSim, which renders the frontier snapshots."""
        if mode not in MODES[1:]:
            raise ValueError(f"safari.mode must be one of {MODES}, got {mode!r}")
        self.mode = mode
        self.camera = geometry.camera_from_cfg(cfg)
        self.output_dir = output_dir
        self.debug = visualize
        self.commit_explore = cfg.safari.commit_explore  # explore(f) may commit to f
        # scripts/eval.sh gives each evaluation worker a SAM3 service for the vocabulary, another
        # than the one of its target detections where there are several; without it the
        # vocabulary goes to the service of the target detections
        target_port = os.environ.get("SAM3_PORT", 12100)
        self.sam3 = SAM3Client(port=int(os.environ.get("SAM3_VOCABULARY_PORT", target_port)))
        self.planner = None
        if mode != "base":
            # Only the acting modes need ROS and the planner's messages, and the planner
            # publishes its frontiers only once somebody listens
            from safari.planner import Planner

            self.planner, self.eye = Planner(), frontiers.Camera(sim, self.camera)

    def start_episode(self, key, target, stamp):
        """target: the evaluation's name of the target; stamp: of the reset observation."""
        self.dir = os.path.join(self.output_dir, "safari", key.replace(":", "_"))
        os.makedirs(self.dir, exist_ok=True)
        open(os.path.join(self.dir, "events.jsonl"), "w").close()
        self.queried = False  # whether the coming step's frame queries the vocabulary
        self.skipped = 0  # forward steps since the last query
        self.instances = InstanceMap()
        self.regions = RegionMap()
        self.wall_map = WallMap(self.camera)
        self.qwen = QwenClient()
        self.frames = {}  # step -> (rgb, pose) of the frames with detections
        self.trajectory = []
        # In the acting modes, where the agent stood with a level camera, for frontier
        # snapshots from there (frontiers.remember)
        self.trail = {}
        self.steps = []  # one record per step, for steps.jsonl
        self.policy = None
        if self.planner is not None:
            from safari.decisions import Policy

            self.planner.start_episode(stamp)
            self.policy = Policy(self, target)

    def log(self, event, record):
        with open(os.path.join(self.dir, "events.jsonl"), "a") as f:
            f.write(json.dumps({"event": event, **record}) + "\n")

    def vocabulary(self, forward, pitch):
        """The vocabulary prompts to ask SAM3 for on the coming step's frame:
        none while the camera is tilted (the initial look-down turns); all of them
        after every step that turns and every STRIDE-th one of a run of forward steps."""
        self.queried = pitch == 0 and (not forward or self.skipped + 1 >= STRIDE)
        if pitch == 0:
            self.skipped = 0 if self.queried else self.skipped + 1
        return PROMPTS if self.queried else ()

    def detect(self, rgb, forward, pitch):
        """The vocabulary detections of the coming step's frame and the seconds the request
        took, for `step`; nothing is asked of SAM3 on the frames `vocabulary` leaves out. A
        request of its own: the evaluation makes it alongside its requests on the frame."""
        prompts = self.vocabulary(forward, pitch)
        if not prompts:
            return [], 0.0
        start = time.perf_counter()
        _, found, _ = self.sam3.detect(rgb, vocabulary=prompts)
        return found, time.perf_counter() - start

    def step(self, step, rgb, observations, pitch, vocabulary_result, stamp):
        """rgb is the raw frame (before the baseline draws on it); vocabulary_result holds
        the detections of the prompts `vocabulary` gave for it (as `detect` returns them);
        stamp: the ROS stamp the observation was published under."""
        start = time.perf_counter()
        found, sam3_seconds = vocabulary_result
        compass = float(observations["compass"][0])
        pose = geometry.Pose(self.camera, observations["gps"], compass, pitch)
        self.trajectory.append(pose.position[:2])
        detections = []
        if self.queried:  # the frames that show something new (see vocabulary)
            depth = geometry.metric_depth(self.camera, observations["depth"])
            self.wall_map.add(pose, depth)
            detections = frame_instances(step, pose, depth, found)
        if detections:
            self.frames[step] = (rgb, pose)
            self.wall_map.block(np.concatenate([detection.keys for detection in detections]))
        merges = self.instances.update(detections)
        for keep, drop in merges:
            merge = {"step": step, "kept": keep.id, "dropped": drop.id, "category": keep.category}
            self.log("instance_merge", merge)
        t_instances = time.perf_counter()
        confirmed = self.instances.confirmed()
        change = self.regions.update(step, confirmed, self.wall_map)
        for region, into in change.ended:
            self.log("region_ended", {
                "step": step, "region": region.id, "members": sorted(region.members),
                "settled": region.settled, "label": region.label, "into": into,
            })
        t_regions = time.perf_counter()
        qwen = sum(self._settle(region, step) for region in change.settled)
        seconds = dict(zip(STAGES, (
            sam3_seconds, t_instances - start, t_regions - t_instances,
            time.perf_counter() - t_regions - qwen, qwen,
        )))
        planned = None  # the planner's last round
        if self.policy is not None:
            if pitch == 0:
                frontiers.remember(self.trail, self.eye.station(step, pose))
            planned, spent = self.policy.step(step, pose, stamp, change, merges)
            seconds.update(spent)
        self.steps.append({
            "step": step, "vocabulary": self.queried, "detections": len(detections),
            "instances": len(self.instances.instances), "confirmed": len(confirmed),
            "regions": len(self.regions.regions), "partitioned": change.partitioned,
            "settled": [region.id for region in change.settled],
            "ended": [region.id for region, _ in change.ended],
            "ms": {k: round(1000 * seconds.get(k, 0.0), 2) for k in STAGES},
            "planner": planned,
        })

    def _settle(self, region, step):
        """Region snapshot, then the region's label and representative from it
        (not in `proximity`); returns the seconds Qwen took."""
        members = [self.instances.instances[m] for m in sorted(region.members)]
        frame, shown = snapshots.select(members)
        som = {m.id: k + 1 for k, m in enumerate(shown)}
        marks = [(str(som[m.id]), m.frames[frame]) for m in shown]
        image = snapshots.render(self.frames[frame][0], marks)
        name = f"region_r{region.id}_step{step:03d}_frame{frame:03d}.jpg"
        jpeg = snapshots.jpeg(image)
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(jpeg)
        region.snapshot = {"step": step, "frame": frame, "som": som, "jpeg": jpeg, "name": name}
        record = {
            "step": step, "region": region.id, "members": [m.id for m in members],
            "categories": [m.category for m in members], "frame": frame,
            "som": [[k, i] for i, k in som.items()], "image": name,
        }
        seconds = 0.0
        if self.mode != "proximity":
            system, user, schema = labeling.request(members, som, self.debug)
            reply, text, seconds, usage = self.qwen.chat(
                "region_label", system, user, schema, [jpeg]
            )
            region.label, region.representative = labeling.result(reply)
            record.update({
                "reply": text, "qwen_seconds": round(seconds, 3), "usage": usage,
                # Exactly what was sent, for replaying the call
                "request": {"system": system, "user": user, "schema": schema, "image": name},
            })
        record.update({"label": region.label, "representative": region.representative})
        self.log("region_settled", record)
        return seconds

    def picture(self, name, pose, **arrays):
        """Save what a top-down picture of this moment needs as <name>.npz: the wall map, the
        trajectory, the camera, every instance's footprint with its region and whether it is
        confirmed, and `arrays`."""
        instances = list(self.instances.instances.values())
        regions = self.regions.regions.values()
        region_of = {m: region.id for region in regions for m in region.members}
        cells = [instance.footprint.cells for instance in instances]
        walls, origin = self.wall_map.walls()
        np.savez_compressed(
            os.path.join(self.dir, name + ".npz"),
            walls=walls, origin=origin, seen=self.wall_map.seen(),
            trajectory=np.array(self.trajectory).reshape(-1, 2),
            camera=np.array([*pose.position[:2], pose.yaw]),
            # Planner cells of the footprints, and the instance (index below) of each cell
            footprint_cells=np.concatenate(cells) if cells else np.zeros((0, 2), dtype=int),
            footprint_instance=np.repeat(np.arange(len(cells)), [len(c) for c in cells]),
            instance_ids=np.array([instance.id for instance in instances], dtype=int),
            instance_categories=np.array([instance.category for instance in instances], dtype=str),
            instance_confirmed=np.array([instance.confirmed for instance in instances], dtype=bool),
            # 0: in no region
            instance_regions=np.array([region_of.get(i.id, 0) for i in instances], dtype=int),
            region_ids=np.array([region.id for region in regions], dtype=int),
            region_labels=np.array([str(region.label) for region in regions], dtype=str),
            **arrays,
        )

    def finish_episode(self, step):
        """Write the episode's outputs; returns the summary for episodes.jsonl."""
        instances = self.instances.instances.values()
        regions = self.regions.regions.values()
        region_of = {m: region.id for region in regions for m in region.members}
        poses = {s: pose for s, (_, pose) in self.frames.items()}
        times = {k: [s["ms"][k] for s in self.steps] for k in STAGES}

        def per_step(reduce):  # 0 for an episode without a step
            return {k: round(float(reduce(v)), 2) if v else 0.0 for k, v in times.items()}

        summary = {
            "mode": self.mode,
            "steps": len(self.steps),
            # At the episode's end
            "instances": len(instances), "confirmed_instances": len(self.instances.confirmed()),
            "regions": [
                {"id": r.id, "label": r.label, "representative": r.representative,
                 "settled": r.settled, "members": sorted(r.members)}
                for r in regions
            ],
            # Per kind of Qwen call (region_label, decision): calls, seconds, prompt_tokens,
            # completion_tokens
            "qwen": self.qwen.usage,
            # Per step: mean and max milliseconds
            "step_ms_mean": per_step(np.mean),
            "step_ms_max": per_step(np.max),
        }
        if self.policy is not None:
            # Counts of the triggers, decisions and frontiers; the commitments and the
            # re-observations with the rounds they began and ended in (decisions.Policy)
            summary["decisions"] = self.policy.finish()
        with open(os.path.join(self.dir, "summary.json"), "w") as f:
            json.dump(summary, f, indent=1)
        with open(os.path.join(self.dir, "steps.jsonl"), "w") as f:
            f.writelines(json.dumps(record) + "\n" for record in self.steps)
        # frames: [step, mask pixels]; views: the unoccluded ones, [step, distance (m),
        # bearing (degrees)]; instances.npz: per instance o<id> its voxels' world indices
        with open(os.path.join(self.dir, "instances.json"), "w") as f:
            json.dump([
                {"id": i.id, "category": i.category, "votes": i.votes,
                 "frames": [[s, m.count] for s, m in sorted(i.frames.items())],
                 "region": region_of.get(i.id),
                 "views": [[s, round(d, 2), round(b, 1)] for s, d, b in i.views(poses)]}
                for i in instances
            ], f)
        offset = (geometry.GRID_OFFSET, geometry.GRID_OFFSET, geometry.Z_OFFSET)
        voxels = {f"o{i.id}": geometry.voxel_index(i.keys) - offset for i in instances}
        np.savez_compressed(os.path.join(self.dir, "instances.npz"), **voxels)
        walls, origin = self.wall_map.walls()
        trajectory = np.array(self.trajectory).reshape(-1, 2)
        np.savez_compressed(os.path.join(self.dir, "map.npz"), walls=walls, origin=origin,
                            seen=self.wall_map.seen(), trajectory=trajectory)
        return summary
