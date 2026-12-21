"""Frontier snapshots and what they show of a region.

A frontier's snapshot is the view toward its centroid from a place the agent has stood at.

From where the agent is now, when the camera has a line of sight there: the planner's 2D ray
met no occupied cell (Frontier.visible) and the line crosses no wall of the elevation wall map
(the planner's ray slips through gaps of a few cells that a wall leaves next to other
obstacles).

Few frontiers are in sight like that: the planner retires a frontier it sees clearly, so the
ones it lists are mostly around a corner, behind furniture or out of range. Those get their
snapshot from the trail, the places of this episode the agent stood at with a level camera:
the nearest one on the agent's floor that is RANGE from the centroid with no wall of the wall
map in between. The planner's ray is not known from there, so the rendering itself is checked:
it has to reach the frontier. A frontier is a stretch of the boundary of what was seen, and
that boundary mostly runs along a line of sight that grazes whatever hid the rest, so the line
to the centroid itself is often half covered; the rendering reaches the frontier if, at the
camera's height, REACH_SHARE of the REACH_SIDE to either side of the centroid is not hidden
behind something nearer. A frontier that no view reaches has no snapshot, since a view of what
is in the way would show the wrong thing.
"""

import math
from collections import namedtuple

import numpy as np
import quaternion

from safari import geometry

K = 4  # frontiers shown to the VLM (Technical Supplement)
ASSOCIATED_POINTS = 3  # voxels of a region a snapshot must show to be associated with it
DEPTH_TOLERANCE = 0.10  # m between a voxel and the rendered surface for the voxel to be shown
DEPTH_LIMIT = 4.9  # m; farther pixels' surface is unknown (the sensor's range ends at 5 m)
# m between a place of the trail and the centroid it looks at: not on top of the frontier,
# where the direction to its centroid says little, and the centroid well within the depth range
RANGE = (1.0, 4.0)
SPACING = 0.5  # m; the trail keeps one place per cell of this size
FLOOR_TOLERANCE = 0.2  # m between the floor heights of two places on the same floor
TRIES = 3  # places of the trail rendered for one frontier, the nearest first
REACH_SIDE = 0.5  # m to either side of its centroid that a frontier is taken to span
REACH_SHARE = 0.25  # of that span in which a rendering must show the way to the frontier
REACH_MARGIN = 0.3  # m that the surface there may be nearer than the centroid
REACH_ROWS = 8  # rows each way from the image's middle row: the view at the camera's height
# m within which a listed frontier takes the place of one that left the list. The planner
# rebuilds clusters under new ids: in recorded episodes a cluster that kept its id
# moved up to 0.44 m in a round, and the renamed one that fired a trigger twice was 0.41 m away
SUCCESSOR_RADIUS = 0.5

# A place the agent stands or stood at: the step, the camera pose in the world, and the
# simulator's position and rotation of the agent there
Station = namedtuple("Station", "step pose position rotation")
# A frontier's snapshot: the image, its depth (m), the camera it was taken with, the station it
# was taken from, whether that is the agent's present place in the planner's line of sight,
# and, if it is not, how the rendering reaches the frontier (_reach)
Snapshot = namedtuple("Snapshot", "frontier rgb depth pose station direct reach")


class Camera:
    """Looks from a place the agent stands or stood at in any direction: HabitatSim's
    get_observations_at renders there, and the agent, its sensors and the last step's
    observation are afterwards exactly what they were, so the episode goes on as if nothing had
    been rendered. The sensors keep their tilt, so it renders level while the camera is level."""

    def __init__(self, sim, camera):
        self.sim, self.camera = sim, camera

    def station(self, step, pose):
        """Where the agent is now; pose: the camera pose of this step's observation."""
        state = self.sim.get_agent_state()
        return Station(step, pose, state.position.copy(), state.rotation)

    def look(self, station, yaw):
        """(RGB, depth in m) from a station with the camera turned to the world direction
        `yaw`."""
        sim = self.sim
        before, last = sim.get_agent_state(), sim._prev_sim_obs
        # The agent turns about the vertical axis, y in the simulator; its yaw there differs
        # from the world's by a constant
        turn = quaternion.from_rotation_vector([0.0, yaw - station.pose.yaw, 0.0])
        seen = sim.get_observations_at(station.position, station.rotation * turn)
        sim._prev_sim_obs = last
        after = sim.get_agent_state()
        states = [(before, after)]
        states += [(s, after.sensor_states[name]) for name, s in before.sensor_states.items()]
        if not all(np.array_equal(a.position, b.position) and a.rotation == b.rotation
                   for a, b in states):
            raise RuntimeError("rendering a frontier snapshot moved the agent")
        return seen["rgb"], geometry.metric_depth(self.camera, seen["depth"])


def remember(trail, station):
    """Add a station to the trail ({cell: Station}) unless the trail has one in the same
    SPACING cell of the same floor."""
    x, y = np.floor(station.pose.position[:2] / SPACING).astype(int)
    trail.setdefault((int(x), int(y), round(station.pose.floor / FLOOR_TOLERANCE)), station)


def _reach(depth, distance, focal):
    """How a rendering turned to a frontier's centroid `distance` m away shows the way there,
    at the camera's height: (the depth (m) on the camera's axis; the share of the frontier's
    span, REACH_SIDE to either side of the centroid, in which the surface is not nearer than
    the centroid by more than REACH_MARGIN)."""
    row, column = depth.shape[0] // 2, depth.shape[1] // 2
    rows = slice(row - REACH_ROWS, row + REACH_ROWS + 1)
    half = max(REACH_ROWS, int(focal * REACH_SIDE / distance))
    span = depth[rows, max(column - half, 0) : column + half + 1]
    axis = depth[rows, column - REACH_ROWS : column + REACH_ROWS + 1]
    return float(np.median(axis)), float(np.mean(span >= distance - REACH_MARGIN))


def _take(frontier, station, camera, direct):
    offset = np.array((frontier.x, frontier.y)) - station.pose.position[:2]
    yaw = math.atan2(offset[1], offset[0])
    rgb, depth = camera.look(station, yaw)
    reach = None if direct else _reach(depth, float(np.hypot(*offset)), camera.camera.focal)
    return Snapshot(frontier, rgb, depth, station.pose.turned(yaw), station, direct, reach)


def snapshots(frontiers, here, trail, wall_map, camera):
    """The snapshots of the frontiers of a planning round, in the frontiers' order.

    here: the Station of the agent now, its camera level; trail: the Stations kept by
    `remember`. Returns (snapshots; counts; the renderings from the trail that did not reach
    their frontier, as Snapshots). counts: {"listed"; "current": taken from here in the
    planner's line of sight; "hidden_planner", "hidden_wall": not in that line of sight
    because the planner's ray was blocked, or only the wall map's; "history": of those, taken
    from the trail; "rejected": the renderings that did not reach; "blocked": frontiers of
    which every rendering tried was rejected}. A frontier counted in none of current, history
    and blocked had no place of the trail to be seen from."""
    points = np.array([(f.x, f.y) for f in frontiers]).reshape(-1, 2)
    clear = wall_map.sight(here.pose.position[:2], points)
    # The present place counts among the earlier ones: the camera may see over what blocks
    # the planner's ray
    places = [here] + [
        s for s in trail
        if s.step != here.step and abs(s.pose.floor - here.pose.floor) <= FLOOR_TOLERANCE
    ]
    at = np.array([s.pose.position[:2] for s in places])
    keys = ("listed", "current", "hidden_planner", "hidden_wall", "history", "rejected", "blocked")
    taken, rejected, counts = [], [], dict.fromkeys(keys, 0)
    counts["listed"] = len(frontiers)
    for frontier, point, in_sight in zip(frontiers, points, clear):
        if frontier.visible and in_sight:
            taken.append(_take(frontier, here, camera, True))
            counts["current"] += 1
            continue
        counts["hidden_wall" if frontier.visible else "hidden_planner"] += 1
        distance = np.hypot(*(at - point).T)
        near = np.flatnonzero((distance >= RANGE[0]) & (distance <= RANGE[1]))
        near = near[wall_map.sight(at[near], np.broadcast_to(point, (len(near), 2)))]
        near = near[np.argsort(distance[near], kind="stable")][:TRIES]
        for k in near:
            snapshot = _take(frontier, places[k], camera, False)
            if snapshot.reach[1] >= REACH_SHARE:
                taken.append(snapshot)
                counts["history"] += 1
                break
            rejected.append(snapshot)
        else:
            counts["blocked"] += bool(len(near))
    counts["rejected"] = len(rejected)
    return taken, counts, rejected


def shows(snapshot, points):
    """Whether a frontier snapshot is associated with a region: it shows ASSOCIATED_POINTS of
    `points`, the centres (world, (n x 3)) of the voxels of the region's members. A voxel is
    shown where the rendered surface is at its depth."""
    u, v, z = snapshot.pose.pixels(points)
    height, width = snapshot.depth.shape
    inside = (z > 0.1) & (z <= DEPTH_LIMIT) & (u >= 0) & (u < width) & (v >= 0) & (v < height)
    surface = snapshot.depth[v[inside].astype(int), u[inside].astype(int)]
    shown = np.abs(surface - z[inside]) <= DEPTH_TOLERANCE
    return np.count_nonzero(shown) >= ASSOCIATED_POINTS


def followed(kept, listed):
    """What became of frontiers in a planning round. kept: {id: (x, y)} where each was last
    listed; listed: {id: (x, y)} of the round's frontiers. A frontier goes on under its id,
    or, its id gone from the list, as the listed frontier nearest to where it was, within
    SUCCESSOR_RADIUS. Returns {id: (x, y)} of those that go on, as listed now."""
    going = {}
    for frontier_id, at in kept.items():
        if frontier_id not in listed:
            frontier_id = min(listed, key=lambda i: math.dist(at, listed[i]), default=None)
            if frontier_id is None or math.dist(at, listed[frontier_id]) > SUCCESSOR_RADIUS:
                continue
        going[frontier_id] = listed[frontier_id]
    return going
