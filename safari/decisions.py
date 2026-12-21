"""SAFARI's decisions and what they do to the planner.

At every step, once the regions are up to date, the policy reads the planning round on the
last observation and
- gives back the masks of the regions that ended, without touching the planner's task;
- handles the earliest trigger of a settled region (it settled, or the frontiers associated
  with it at its last decision are all gone): it takes the frontier snapshots, asks the VLM
  (reasoning) and sends what the reply decides, the region's mask set and a commitment to a
  frontier or a re-observation of an object;
- keeps the planner's exhaustion viewpoints current: one object to re-observe for every
  settled region that has not been re-observed and that the VLM did not take the target for
  unlikely in.

The default decision (no mask, the highest-ranked frontier) is the base policy's own choice
and leaves the planner to it: it is not sent, except to give back the masks its region
holds, and then the planner keeps its task and its plan. Any other decision replaces the
planner's task and makes it plan anew. Episodes in which the VLM never departs from the
default therefore run exactly as without SAFARI.

Triggers wait while the planner heads to a target object, re-observes (the exploration goes
on from the decision after the re-observation) or has run out of frontiers (the exhaustion
viewpoints are under way), and while the camera is tilted.
"""

import contextlib
import math
import os
import time
from collections import Counter

import numpy as np

from safari import frontiers, geometry, planner, reasoning, snapshots, viewpoints
from safari.vocabulary import target_categories

MAX_PATH = 5.0  # m of path that a re-observation during exploration may take to its viewpoint
MAX_REOBSERVATIONS = 2  # re-observations during exploration per episode
# Reachable frontiers left at which the planner may turn to its exhaustion viewpoints within a
# round or two: from then on they are checked against the map every step
LOW_FRONTIERS = 1


def _preferred(region, members, views):
    """The members in the order to pick the one to re-observe: the region's representative,
    then the ones whose closest unoccluded observation (views: instance id -> Instance.views)
    was from farthest, never seen ones first."""

    def rank(member):
        closest = min((distance for _, distance, _ in views[member.id]), default=math.inf)
        return member.id != region.representative, -closest, member.id

    return sorted(members, key=rank)


class Policy:
    """The decisions of one episode."""

    def __init__(self, safari, target):
        """safari: the runtime.Safari of the episode; the policy reads its instances, regions,
        wall map and frames, and uses its planner link, camera, Qwen client and event log.
        target: the evaluation's name of the target."""
        self.safari, self.target = safari, target
        self.masking = safari.mode != "no_mask"
        self.reobserving = safari.mode != "no_reobserve"
        self.exhaustive = safari.mode == "exhaustive"
        self.anchors = target_categories(target)  # categories that name the target itself
        self.masks = {}  # region id -> the frontier ids of its mask set at the planner
        # The regions whose last valid decision took the target for unlikely in them: they hold
        # no exhaustion viewpoint, whether or not a frontier could be masked
        self.unlikely = set()
        self.pending = {}  # region id -> (step, kind) of its trigger not handled yet
        # region id -> {frontier id: (x, y)}: the frontiers associated at its last decision,
        # as the planner lists them now (frontiers.followed)
        self.associated = {}
        self.due = set()  # settled regions whose exhaustion entry is not computed yet
        self.entries = {}  # region id -> (instance id, Viewpoint) for when the frontiers run out
        self.sent = []  # [(region id, instance id, Viewpoint)]: the planner's exhaustion list
        self.reobserved = {}  # instance id -> "exploration" or "exhaustion"
        self.commitment = self.reobservation = None  # the records still open
        self.commitments, self.reobservations = [], []
        self.counts = Counter()
        self.seconds = {}

    @contextlib.contextmanager
    def _timed(self, stage):
        start = time.perf_counter()
        yield
        self.seconds[stage] += time.perf_counter() - start

    def step(self, step, pose, stamp, change, merges):
        """After the regions were updated at a step (change: regions.Change; merges: the
        (kept, dropped) instances that became one at it). Returns (the planner's last round
        as a record for steps.jsonl, None if its frontiers did not arrive; the seconds spent,
        by stage)."""
        start = time.perf_counter()
        self.seconds = dict.fromkeys(("frontier_snapshots", "viewpoints", "decision"), 0.0)
        link = self.safari.planner
        link.observed(step, stamp)
        for keep, drop in merges:  # a re-observed object stays so under the id that is kept
            if drop.id in self.reobserved:
                self.reobserved.setdefault(keep.id, self.reobserved.pop(drop.id))
        self._release(step, change.ended)
        self._forget()
        for region in change.settled:
            self.pending[region.id] = (step, "settled")
            self.due.add(region.id)
            self.counts["trigger_settled"] += 1
        last, record = link.round(step - 1), None
        if last is None:
            self.counts["rounds_missed"] += 1
        else:
            record = self._follow(step, last)
            if pose.pitch == 0 and last.result not in planner.FINISHED:
                self._act(step, pose, last)
        spent = time.perf_counter() - start - sum(self.seconds.values())
        return record, {"planner": spent, **self.seconds}

    def _release(self, step, ended):
        """The masks of the regions that ended (regions.Change.ended) go back to the
        candidates. Only the masks: the planner keeps its task and its plan (keep_task)."""
        for region, into in ended:
            masks = self.masks.pop(region.id, None)
            if masks is not None:
                accepted = self.safari.planner.decide(step, region.id, keep_task=True)
                self.counts["mask_releases"] += 1
                self.safari.log("mask_release", {
                    "step": step, "region": region.id, "masks": list(masks), "into": into,
                    "accepted": accepted,
                })

    def _forget(self):
        """A region's trigger and associated frontiers end with its settle: its members
        changed or it ended. Its masks and the VLM's judgement of it stay until a decision of
        it changes them or it ends, and its exhaustion viewpoint stays until it
        settles anew or ends: the object can be re-observed all the same while the region waits
        to settle again."""
        regions = self.safari.regions.regions
        settled = {region_id for region_id, region in regions.items() if region.settled}
        for kept in (self.pending, self.associated):
            for region_id in kept.keys() - settled:
                del kept[region_id]
        for region_id in self.entries.keys() - regions.keys():
            del self.entries[region_id]
        self.unlikely &= regions.keys()
        self.due &= settled

    def _follow(self, step, last):
        """Read the round on the last observation (planner.Round): what became of the
        commitment, the re-observation and the exhaustion viewpoints, and which regions lost
        the frontiers associated with them. Returns the round as a record."""
        at = step - 1  # the round
        if self.commitment is not None and last.commit != self.commitment["frontier"]:
            self.commitment["ended"], self.commitment = at, None
        open_ = self.reobservation
        if open_ is not None and open_["approach"] is None and last.result == planner.SEARCH_OBJECT:
            open_["approach"] = at  # a target object came up during it
        if open_ is not None and open_["kind"] == "exploration" and last.task != planner.REOBSERVE:
            open_["ended"], self.reobservation = at, None

        # The planner uses its exhaustion viewpoints up from the front: reached or out of reach
        # (its log says which), their objects are not tried again
        used = len(self.sent) - len(last.exhaustion)
        for region_id, instance_id, viewpoint in self.sent[:used]:
            if self.reobservation is None:  # used up in the round it came up in
                self._open("exhaustion", at, region_id, instance_id, viewpoint)
            self.reobservation["ended"], self.reobservation = at, None
            self.reobserved[instance_id] = "exhaustion"
        self.sent = self.sent[used:]
        open_ = self.reobservation
        if last.exhaustion_running and open_ is None and self.sent:
            self._open("exhaustion", at, *self.sent[0])
        elif not last.exhaustion_running and open_ is not None and open_["kind"] == "exhaustion":
            # A target or new frontiers came up; the viewpoint stays first in the planner's list
            open_["ended"], open_["interrupted"], self.reobservation = at, True, None

        # The frontiers associated with a region are followed through the planner's changes
        # of id; the region is decided on again when none of them goes on
        listed = {frontier.id: (frontier.x, frontier.y) for frontier in last.frontiers}
        for region_id, kept in list(self.associated.items()):
            going = frontiers.followed(kept, listed)
            self.counts["associated_renamed"] += len(going.keys() - kept.keys())
            self.associated[region_id] = going
            if not going:
                del self.associated[region_id]
                self.pending[region_id] = (step, "frontiers_gone")
                self.counts["trigger_frontiers_gone"] += 1
        if last.target in last.masked:  # no unmasked frontier was left to go to
            self.counts["rounds_masks_restored"] += 1
        return {
            "result": last.result, "task": last.task, "commit": last.commit,
            "target": last.target, "frontiers": len(last.frontiers),
            "masked": sorted(last.masked), "exhaustion": len(last.exhaustion),
            "exhaustion_running": last.exhaustion_running,
        }

    def _open(self, kind, at, region_id, instance_id, viewpoint):
        """Begin the record of a re-observation; `at`: the first round that heads to it."""
        # An exhaustion viewpoint may outlast its object's id (merged into another instance)
        instance = self.safari.instances.instances.get(instance_id)
        category = None if instance is None else instance.category
        self.reobservation = {
            "kind": kind, "step": at, "region": region_id, "instance": instance_id,
            "category": category, "anchor_is_target": category in self.anchors,
            "viewpoint": [round(v, 3) for v in viewpoint[:3]], "path": round(viewpoint.path, 2),
            "distance": round(viewpoint.distance, 2),
            "angle": None if viewpoint.angle is None else round(viewpoint.angle, 1),
            # ended: the first round without it; approach: the first round, from its start on,
            # that headed to a target object
            "ended": None, "approach": None,
        }
        self.reobservations.append(self.reobservation)

    def _act(self, step, pose, last):
        waiting = (
            last.result == planner.SEARCH_OBJECT or last.task == planner.REOBSERVE
            or last.exhaustion_running
        )
        if waiting:
            self.counts["steps_waiting"] += bool(self.pending)
        else:
            self._decisions(step, pose, last)
        if self.reobserving:
            self._exhaustion(step, pose, last)

    @staticmethod
    def _taken(step, snapshot):
        station, frontier = snapshot.station, snapshot.frontier
        distance = math.dist(station.pose.position[:2], (frontier.x, frontier.y))
        how = ["current"] if snapshot.direct else ["history"]
        reach = [] if snapshot.direct else [round(v, 2) for v in snapshot.reach]
        return [frontier.id, *how, step - station.step, round(distance, 2), *reach]

    def _members(self, region):
        return [self.safari.instances.instances[m] for m in sorted(region.members)]

    def _poses(self):
        return {step: pose for step, (_, pose) in self.safari.frames.items()}

    def _ground(self, step, pose, instances):
        """The planner's grid around the agent and these instances, for their viewpoints."""
        safari = self.safari
        grid = safari.planner.grid(*viewpoints.rectangle(pose.position, instances), step)
        everything = safari.instances.instances.values()
        return viewpoints.Ground(grid, pose.position, pose.floor, safari.wall_map, everything)

    def _exhaustion(self, step, pose, last):
        """Keep the planner's exhaustion viewpoints, for when the frontiers run out, current: one
        object to re-observe (the first of _preferred with a viewpoint) for every settled
        region of which no member was re-observed and that the VLM's last valid decision of it
        did not take the target for unlikely in (self.unlikely): such a region has no entry.

        A region's entry is computed when the region settles, or when a decision takes the
        target for likely in it again, from where the agent is then, and stays while the
        region, its members changed, waits to settle again; the entries
        are listed by their straight distance from the agent. Once at most
        LOW_FRONTIERS reachable frontiers are left, the planner may turn to the list any
        round, and the entries are checked every step on the planner's grid of the moment: a
        viewpoint stays for as long as the agent can get there, one that the map has closed
        off gives way to another of its region or drops out, and the list is in the order of
        the path lengths from the agent. The viewpoint the planner is heading to stays first,
        so that the goal does not change under way."""
        regions = self.safari.regions.regions
        listed = [
            region_id for region_id, region in sorted(regions.items())
            if (region.settled or region_id in self.entries) and region_id not in self.unlikely
            and not region.members & self.reobserved.keys()
        ]
        fresh = len(last.frontiers) <= LOW_FRONTIERS
        due = self.due - self.unlikely
        check = sorted(due | set(listed)) if fresh else sorted(due)
        if check:
            with self._timed("viewpoints"):
                members = {region_id: self._members(regions[region_id]) for region_id in check}
                ground = self._ground(step, pose, [m for group in members.values() for m in group])
                poses = self._poses()
                for region_id in check:
                    kept = self.entries.pop(region_id, None)
                    if region_id in due:
                        kept = None  # the region settled anew, with other members
                    if kept is not None:
                        path = ground.reach(*kept[1][:2])
                        if path is not None:
                            self.entries[region_id] = (kept[0], kept[1]._replace(path=path))
                            continue
                        self.counts["exhaustion_closed_off"] += 1
                    views = {m.id: m.views(poses) for m in members[region_id]}
                    for member in _preferred(regions[region_id], members[region_id], views):
                        viewpoint = ground.viewpoint(member, views[member.id])
                        if viewpoint is not None:
                            self.entries[region_id] = (member.id, viewpoint)
                            break
                    else:
                        self.counts["exhaustion_dropped"] += kept is not None
            self.counts["exhaustion_fresh_steps"] += fresh
        self.due.clear()

        def held_by_planner(entries):  # what the planner is sent of them
            return [(region_id, instance_id, viewpoint[:3])
                    for region_id, instance_id, viewpoint in entries]

        rest = {region_id: self.entries[region_id] for region_id in listed
                if region_id in self.entries
                and self.entries[region_id][0] not in self.reobserved}
        wanted = []
        if last.exhaustion_running and self.sent and self.sent[0][0] in rest:
            under_way = (self.sent[0][0], *rest[self.sent[0][0]])
            if held_by_planner([under_way]) == held_by_planner(self.sent[:1]):
                wanted.append(under_way)
                del rest[under_way[0]]

        def distance(region_id):
            viewpoint = rest[region_id][1]
            if fresh:
                return viewpoint.path, region_id
            return float(np.hypot(*(viewpoint[:2] - pose.position[:2]))), region_id

        wanted += [(region_id, *rest[region_id]) for region_id in sorted(rest, key=distance)]
        if held_by_planner(wanted) == held_by_planner(self.sent):
            self.sent = wanted
            return
        accepted = self.safari.planner.exhaust(step, [entry[2][:3] for entry in wanted])
        if accepted:
            open_ = self.reobservation
            if (open_ is not None and open_["kind"] == "exhaustion"
                    and held_by_planner(wanted[:1]) != held_by_planner(self.sent[:1])):
                # The viewpoint under way left the list (its region is no longer settled) or
                # gave way to one the agent can still get to
                open_["ended"], open_["interrupted"], self.reobservation = step, True, None
            self.sent = wanted
            self.counts["exhaustion_lists"] += 1
        self.safari.log("exhaustion", {
            "step": step, "accepted": accepted, "fresh": fresh,
            "viewpoints": [
                {"region": region_id, "instance": instance_id,
                 "viewpoint": [round(v, 3) for v in viewpoint[:3]],
                 # From the agent when the viewpoint was last checked: this step if fresh
                 "path": round(viewpoint.path, 2)}
                for region_id, instance_id, viewpoint in wanted
            ],
        })

    def _decisions(self, step, pose, last):
        """Handle the pending triggers, the earliest first, up to the first that is not skipped:
        at most one decision per step. The frontier snapshots are those of this
        step whatever the region."""
        taken = None
        for region_id in sorted(self.pending, key=lambda r: (self.pending[r][0], r)):
            fired, kind = self.pending.pop(region_id)
            if taken is None:
                with self._timed("frontier_snapshots"):
                    safari = self.safari
                    taken = frontiers.snapshots(
                        last.frontiers, safari.eye.station(step, pose), safari.trail.values(),
                        safari.wall_map, safari.eye,
                    )
                self.counts.update({f"frontiers_{k}": n for k, n in taken[1].items()})
                for k, s in enumerate(taken[2]) if safari.debug else ():
                    name = f"rejected_s{step:03d}_f{s.frontier.id}_{k}.jpg"
                    with open(os.path.join(safari.dir, name), "wb") as f:
                        f.write(snapshots.jpeg(s.rgb))
            region = self.safari.regions.regions[region_id]
            if self._decide(step, pose, last, region, fired, kind, *taken):
                break

    def _decide(self, step, pose, last, region, fired, kind, taken, seen, rejected):
        """The decision on a settled region whose trigger of that kind fired at that step;
        taken, seen, rejected: frontiers.snapshots of this step. Returns False if it was skipped:
        fewer than two unmasked frontiers with a snapshot and no object to re-observe leave
        nothing to decide."""
        safari = self.safari
        members, som = self._members(region), region.snapshot["som"]
        with self._timed("frontier_snapshots"):
            points = geometry.voxel_centers(np.concatenate([m.keys for m in members]))
            associated = {
                s.frontier.id: (s.frontier.x, s.frontier.y)
                for s in taken if frontiers.shows(s, points)
            }
        # K_t: the highest-ranked K of the frontiers with a snapshot that are not masked
        unmasked = [s for s in taken if s.frontier.id not in last.masked]
        shown = unmasked[: frontiers.K]
        ids = [s.frontier.id for s in shown]
        maskable = [i for i in ids if i in associated] if self.masking else []

        # Re-observable: marked on the region snapshot, not re-observed yet, and
        # with a viewpoint closer than it was ever seen unoccluded from
        reobservable, views = {}, {}  # som_id -> (member, Viewpoint)
        candidates = [m for m in members if m.id in som and m.id not in self.reobserved]
        if not self.reobserving or (
            not self.exhaustive and self.counts["reobserve"] >= MAX_REOBSERVATIONS
        ):
            candidates = []
        if candidates:
            with self._timed("viewpoints"):
                poses = self._poses()
                views = {m.id: m.views(poses) for m in candidates}
                ground = self._ground(step, pose, candidates)
                for member in candidates:
                    viewpoint = ground.viewpoint(member, views[member.id], MAX_PATH)
                    if viewpoint is not None:
                        reobservable[som[member.id]] = (member, viewpoint)

        event = {
            "step": step, "region": region.id, "trigger": kind, "fired": fired,
            # The planner's reachable active frontiers by how they were seen (the counts of
            # frontiers.snapshots), and those with a snapshot that are not masked
            "frontiers": {**seen, "unmasked": len(unmasked)},
            # Per snapshot: the frontier, whether it was taken from here in the planner's
            # line of sight, how many steps ago the agent stood where it was taken, how far
            # that is from the frontier's centroid (m) and, for one from the trail, the depth
            # on the camera's axis (m) and the share of the frontier's span the view reaches
            "snapshots": [self._taken(step, s) for s in taken],
            # The same per rendering from the trail that did not reach its frontier
            "rejected": [self._taken(step, s) for s in rejected],
            "masked": sorted(last.masked),
            "shown": ids, "associated": list(associated), "maskable": maskable,
            "reobservable": [
                {"som_id": som_id, "instance": member.id, "category": member.category,
                 "viewpoint": [round(v, 3) for v in viewpoint[:3]],
                 "path": round(viewpoint.path, 2), "distance": round(viewpoint.distance, 2),
                 "angle": None if viewpoint.angle is None else round(viewpoint.angle, 1)}
                for som_id, (member, viewpoint) in sorted(reobservable.items())
            ],
        }
        if len(unmasked) < 2 and not reobservable:
            self.counts["skipped"] += 1
            safari.log("decision_skipped", event)
            return False

        if self.exhaustive and reobservable:
            # Every region with something to re-observe is re-observed; the VLM is not asked
            member = _preferred(region, [m for m, _ in reobservable.values()], views)[0]
            decision, valid = reasoning.Decision(None, (), None, som[member.id]), True
        else:
            system, user, schema, headers = reasoning.request(
                self.target, region, members, som, set(reobservable),
                [s.frontier for s in shown], [i for i in ids if i in associated], maskable,
                safari.debug,
            )
            with self._timed("frontier_snapshots"):
                images = [region.snapshot["jpeg"]] + [snapshots.jpeg(s.rgb) for s in shown]
            reply, text, seconds, usage = safari.qwen.chat(
                "decision", system, user, schema, list(zip(headers, images))
            )
            self.seconds["decision"] += seconds
            decision = reasoning.interpret(reply, ids, maskable, set(reobservable))
            valid = decision is not None
            if not valid:  # the base policy with no mask, and no second try
                decision = reasoning.Decision(None, (), None, None)
            names = [region.snapshot["name"]]
            for s, image in zip(shown, images[1:]) if safari.debug else ():
                names.append(f"decision_s{step:03d}_r{region.id}_f{s.frontier.id}.jpg")
                with open(os.path.join(safari.dir, names[-1]), "wb") as f:
                    f.write(image)
            event.update({
                "reply": text, "qwen_seconds": round(seconds, 3), "usage": usage,
                # Exactly what was sent, for replaying the call; the frontier snapshots are
                # saved with visualization only
                "request": {"system": system, "user": user, "schema": schema,
                            "headers": headers, "images": names},
            })

        # The judgement holds whatever the decision sends: unlikely, the region gives up its
        # exhaustion viewpoint; likely again, it gets one computed at this step (_exhaustion)
        if decision.likely is False:
            self.unlikely.add(region.id)
            self.entries.pop(region.id, None)
        elif decision.likely and region.id in self.unlikely:
            self.unlikely.discard(region.id)
            self.due.add(region.id)
        masks, commit, member, viewpoint = list(decision.masks), -1, None, None
        if decision.som is not None:
            member, viewpoint = reobservable[decision.som]
        elif decision.frontier is not None:
            # Exploring the highest-ranked frontier left unmasked is the base policy's part:
            # no commitment
            first = next(i for i in ids if i not in masks)
            if safari.commit_explore and decision.frontier != first:
                commit = decision.frontier
        # The region keeps the frontiers it masked for as long as the VLM takes the target for
        # unlikely in it, and adds to them; it gives them back once a decision of it does not.
        # The planner replaces the region's mask set by what a decision carries.
        held = self.masks.get(region.id, ())
        kept = sorted(set(held) | set(masks)) if decision.likely is False else []
        # The default decision leaves the planner's task alone; it is sent only to give back
        # the masks of a region the target is now likely in
        default = not masks and commit < 0 and member is None
        sent, accepted = not default or bool(held and decision.likely), None
        if sent:
            accepted = safari.planner.decide(
                step, region.id, kept, commit, None if viewpoint is None else viewpoint[:3],
                keep_task=default,
            )
        if accepted:
            if not default:  # the decision replaced the planner's task
                if self.commitment is not None:
                    self.commitment["ended"], self.commitment = step, None
                if self.reobservation is not None:
                    self.reobservation["ended"], self.reobservation = step, None
            self.masks.pop(region.id, None)
            if kept:
                self.masks[region.id] = tuple(kept)
            if commit >= 0:
                self.commitment = {"step": step, "region": region.id, "frontier": commit,
                                   "rank": ids.index(commit) + 1, "ended": None}
                self.commitments.append(self.commitment)
            if member is not None:
                self.reobserved[member.id] = "exploration"
                self._open("exploration", step, region.id, member.id, viewpoint)
        self.associated.pop(region.id, None)
        if associated:
            self.associated[region.id] = associated

        action = "reobserve" if member is not None else "commit" if commit >= 0 else "mask"
        self.counts.update({
            "decisions": 1, "invalid": not valid,
            # The VLM took the target for unlikely in the region
            "unlikely": decision.likely is False,
            "default" if default else action: bool(accepted or not sent),
            "masked_decisions": bool(masks and accepted), "masks": len(masks) * bool(accepted),
            # All the frontiers shown were masked: none was named to explore
            "masked_all": bool(masks and accepted and decision.frontier is None),
            # Frontiers the region had masked and gives back with this decision
            "masks_replaced": len(set(held) - set(kept)) * bool(accepted),
            "not_sent": not sent, "rejected": sent and not accepted,
            # Default decisions that gave back the masks their region held
            "default_releases": bool(default and accepted),
        })
        event.update({
            "valid": valid, "likely": decision.likely, "masks": masks,
            "frontier": decision.frontier,
            "object_som_id": decision.som, "commit": commit,
            "reobserve": None if member is None else member.id,
            # held_masks: the region's mask set before the decision; region_masks: after it
            "held_masks": list(held),
            "region_masks": list(self.masks.get(region.id, ())),
            "planner_task": last.task, "sent": sent,
            "keep_task": sent and default, "accepted": accepted,
        })
        safari.log("decision", event)
        if safari.debug:
            listed = last.frontiers
            safari.picture(
                f"decision_s{step:03d}_r{region.id}", pose,
                # Per frontier: id, x, y, value, path length, visible to the planner
                frontiers=np.array(listed, dtype=np.float64).reshape(-1, 6),
                snapshots=np.array([s.frontier.id for s in taken], dtype=int),
                # Per snapshot taken from the trail: frontier id, x, y of where it was taken
                history=np.array(
                    [(s.frontier.id, *s.station.pose.position[:2]) for s in taken if not s.direct],
                    dtype=np.float64,
                ).reshape(-1, 3),
                masked=np.array(sorted(last.masked), dtype=int),
                shown=np.array(ids, dtype=int),
                associated=np.array(list(associated), dtype=int),
                masks=np.array(masks, dtype=int), commit=commit, region=region.id,
                # Per re-observable object: som_id, instance id, viewpoint x, y, yaw
                viewpoints=np.array(
                    [(som_id, m.id, *v[:3]) for som_id, (m, v) in sorted(reobservable.items())],
                    dtype=np.float64,
                ).reshape(-1, 5),
                reobserve=-1 if member is None else member.id,
            )
        return True

    def finish(self):
        """The episode's decisions for summary.json; records still open have no end."""
        counts = {key: int(n) for key, n in sorted(self.counts.items())}
        return {
            "counts": counts, "commitments": self.commitments,
            "reobservations": self.reobservations,
        }
