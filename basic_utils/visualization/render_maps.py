"""Render top-down planner snapshots from a map bag recorded by scripts/eval.sh (VIS=1).

Usage (apexnav env):
    python basic_utils/visualization/render_maps.py <maps.bag> <out dir> [--every 50]
        [--episodes <worker episodes.txt>]

For every episode in the bag it writes one PNG per `--every` steps plus the last step:
occupancy (occupied black, inflated light grey), BLIP-2 value map, frontiers (orange, dormant
grey), object clouds (red), the trajectory, and two headings at the robot: the agent heading from
odometry and the camera yaw the planner derives from the sensor pose for the value map
FOV confidence (map_ros.cpp: azimuth of the optical axis).
"""

import argparse
import itertools
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import rosbag

ACTION_EXEC, ACTION_FINISH, EPISODE_FINISH = 1, 2, 3
POINT_FIELD_DTYPES = {7: np.float32, 8: np.float64}
RESOLUTION = 0.05  # planner grid (sdf_map/resolution)


def cloud_to_array(msg, fields=("x", "y")):
    """PointCloud2 -> (N, len(fields)) array of the named float fields."""
    offsets = {f.name: (f.offset, POINT_FIELD_DTYPES[f.datatype]) for f in msg.fields
               if f.datatype in POINT_FIELD_DTYPES}
    dtype = np.dtype({"names": list(fields),
                      "formats": [offsets[name][1] for name in fields],
                      "offsets": [offsets[name][0] for name in fields],
                      "itemsize": msg.point_step})
    points = np.frombuffer(msg.data, dtype=dtype, count=msg.width * msg.height)
    return np.stack([points[name] for name in fields], axis=1).astype(np.float64)


def quat_to_matrix(q):
    x, y, z, w = q.x, q.y, q.z, q.w
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])


def camera_yaw(m):
    """Azimuth of the optical axis (third column of the optical-to-world rotation)."""
    return np.arctan2(m[1, 2], m[0, 2])


def snapshot_times(bag, every):
    """[(episode, step, time)]: the state just before step+1 executes, or at episode end."""
    seen = set()
    events = []
    for _, msg, t in bag.read_messages(topics=["/habitat/state_seq"]):
        run_id, seq, state = msg.data
        if (run_id, seq) not in seen:
            seen.add((run_id, seq))
            events.append((t.to_sec(), state))
    snaps = []
    episode, step = 0, 0
    for t, state in sorted(events):
        if state == ACTION_EXEC and step > 0 and step % every == 0:
            snaps.append((episode, step, t))
        elif state == ACTION_FINISH:
            step += 1
        elif state == EPISODE_FINISH:
            snaps.append((episode, step, t))
            episode, step = episode + 1, 0
    return snaps


def render(path, title, latest, markers, trajectory):
    """Rasterize the layers on the planner's 0.05 m grid and draw poses on top."""
    layers = {k: v for k, v in latest.items() if k.startswith("/") and len(v)}
    frontiers = {ns: np.concatenate([p for (n, _), p in markers.items() if n == ns and len(p)])
                 for ns in ("frontier", "dormant_frontier")
                 if any(n == ns and len(p) for (n, _), p in markers.items())}
    xy = [p[:, :2] for p in layers.values()] + list(frontiers.values())
    if trajectory:
        xy.append(np.array([p for p, _ in trajectory]))
    if not xy:
        return
    xy = np.concatenate(xy)
    lo = xy.min(axis=0) - 1.0
    hi = xy.max(axis=0) + 1.0
    shape = np.ceil((hi - lo) / RESOLUTION).astype(int) + 1
    image = np.ones((shape[1], shape[0], 3))

    def paint(points, color):
        # points sit at cell centers; rounding avoids floor() splitting a row on float noise
        ij = np.rint((points[:, :2] - lo) / RESOLUTION).astype(int)
        image[ij[:, 1], ij[:, 0]] = color

    value_range = None
    if "/grid_map/occupied_inflate" in layers:
        paint(layers["/grid_map/occupied_inflate"], (0.8, 0.8, 0.8))
    if "/grid_map/value_map" in layers:
        p = layers["/grid_map/value_map"]
        # ITM scores span a narrow range; color by this frame's range
        value_range = (p[:, 2].min(), max(p[:, 2].max(), p[:, 2].min() + 1e-6))
        norm = (p[:, 2] - value_range[0]) / (value_range[1] - value_range[0])
        paint(p, plt.cm.viridis(norm)[:, :3])
    if "/grid_map/occupied" in layers:
        paint(layers["/grid_map/occupied"], (0, 0, 0))
    if "dormant_frontier" in frontiers:
        paint(frontiers["dormant_frontier"], (0.5, 0.5, 0.5))
    if "frontier" in frontiers:
        paint(frontiers["frontier"], (1.0, 0.55, 0.0))
    if "/object/clouds" in layers:
        paint(layers["/object/clouds"], (0.9, 0.0, 0.0))

    fig, ax = plt.subplots(figsize=(9, 9))
    ax.imshow(image, origin="lower", extent=(lo[0], lo[0] + shape[0] * RESOLUTION,
                                             lo[1], lo[1] + shape[1] * RESOLUTION))
    if value_range:
        mappable = plt.cm.ScalarMappable(cmap="viridis", norm=plt.Normalize(*value_range))
        fig.colorbar(mappable, ax=ax, fraction=0.03, label="value")
    if trajectory:
        traj = np.array([p for p, _ in trajectory])
        ax.plot(traj[:, 0], traj[:, 1], "b-", lw=1)
        (x, y), agent_yaw = trajectory[-1]
        ax.arrow(x, y, 0.8 * np.cos(agent_yaw), 0.8 * np.sin(agent_yaw), color="lime",
                 width=0.04, label="agent heading")
        if "camera_yaw" in latest:
            yaw = latest["camera_yaw"]
            ax.arrow(x, y, 0.8 * np.cos(yaw), 0.8 * np.sin(yaw), color="magenta", width=0.04,
                     label="value-map camera yaw")
        ax.legend(loc="upper right", fontsize=8)
    ax.set_title(title)
    fig.savefig(path, dpi=110, bbox_inches="tight")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bag")
    parser.add_argument("out_dir")
    parser.add_argument("--every", type=int, default=50)
    parser.add_argument("--episodes", help="worker episode list, to name files by key")
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    names = []
    if args.episodes:
        names = [line.split("#")[0].strip().replace(":", "_")
                 for line in open(args.episodes) if line.split("#")[0].strip()]

    bag = rosbag.Bag(args.bag)
    snaps = snapshot_times(bag, args.every)
    latest, markers, trajectory = {}, {}, []
    expl_state = None
    snap_index = 0
    episode = 0
    for topic, msg, t in itertools.chain(bag.read_messages(), [(None, None, None)]):
        # A final sentinel renders the snapshots after the last message
        t = np.inf if t is None else t.to_sec()
        while snap_index < len(snaps) and t > snaps[snap_index][2]:
            ep, step, _ = snaps[snap_index]
            name = names[ep] if ep < len(names) else f"ep{ep}"
            render(out_dir / f"{name}_step{step:03d}.png",
                   f"{name}  step {step}  expl_state {expl_state}", latest, markers, trajectory)
            if snap_index + 1 == len(snaps) or snaps[snap_index + 1][0] != ep:
                # The planner clears its maps when an episode finishes
                latest, markers, trajectory = {}, {}, []
                episode += 1
            snap_index += 1
        if topic in ("/grid_map/occupied", "/grid_map/occupied_inflate", "/object/clouds"):
            latest[topic] = cloud_to_array(msg)
        elif topic == "/grid_map/value_map":
            latest[topic] = cloud_to_array(msg, ("x", "y", "intensity"))
        elif topic == "/planning_vis/frontier":
            key = (msg.ns, msg.id)
            if msg.action == 0:
                markers[key] = np.array([[p.x, p.y] for p in msg.points]).reshape(-1, 2)
            else:
                markers.pop(key, None)
        elif topic == "/habitat/odom":
            p, q = msg.pose.pose.position, msg.pose.pose.orientation
            agent_yaw = np.arctan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))
            if not trajectory or np.hypot(*(np.array(trajectory[-1][0]) - (p.x, p.y))) > 1e-3 \
                    or abs(trajectory[-1][1] - agent_yaw) > 1e-3:
                trajectory.append(((p.x, p.y), agent_yaw))
        elif topic == "/habitat/sensor_pose":
            latest["camera_yaw"] = camera_yaw(quat_to_matrix(msg.pose.pose.orientation))
        elif topic == "/ros/expl_state":
            expl_state = msg.data
    print(f"{len(snaps)} snapshots, {episode} episodes -> {out_dir}")


if __name__ == "__main__":
    main()
