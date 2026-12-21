"""The planner as SAFARI sees it: the frontiers it publishes after every planning
round, and the services that take decisions, exhaustion viewpoints and grid queries.

Round k is the planning on the observation of step k (round 0: the reset observation). The
evaluation loop hands SAFARI the observation of step k after publishing it and before
ACTION_FINISH, so the planner has finished round k - 1 and applies what it is sent now before
round k.
"""

import threading
import time
from collections import namedtuple

import numpy as np
import rospy
from plan_env.msg import SafariFrontiers, SafariViewpoint
from plan_env.srv import LocalGrid, SafariDecision, SafariExhaustion
from std_msgs.msg import Int32

# SafariFrontiers.task: the planner's single task
NO_TASK, COMMIT, REOBSERVE = 0, 1, 2
# What a planning round ended with (params.FINAL_RESULT); the first rounds, which only turn the
# camera around, report nothing (NO_RESULT)
NO_RESULT, EXPLORE, SEARCH_OBJECT, STUCKING, NO_FRONTIER, REACH_OBJECT, VIEWPOINT = range(-1, 6)
FINISHED = (STUCKING, NO_FRONTIER, REACH_OBJECT)  # the planner has ended the episode
# LocalGrid cell states; FREE cells are the only ones the planner's A* passes
FREE, OCCUPIED, INFLATED, UNKNOWN = range(4)

FRONTIERS_WAIT = 5.0  # s for the frontiers of the last round to arrive
GRID_WAIT = 1.0  # s for the planner to apply the depth frame a grid query asks for
SERVICE_WAIT = 60.0  # s for the planner node to come up

# A reachable active frontier: stable id, centroid (world, m), value, A* path length (m) and
# whether the planner's 2D ray from the agent to the centroid met no occupied cell
Frontier = namedtuple("Frontier", "id x y value path_length visible")
# A planning round: its frontiers in rank order (value falling, then path length rising), the
# ids masked among them, the committed frontier (-1: none), the task, the frontier the round
# headed to (-1: none), the exhaustion viewpoints (x, y, yaw) not used yet, whether the round
# headed to the first of them, and what the round ended with
Round = namedtuple(
    "Round", "frontiers masked commit task target exhaustion exhaustion_running result"
)
# Cell states of a rectangle of the planner's grid; origin: the planner cell of states[0, 0]
Grid = namedtuple("Grid", "states origin")


class Planner:
    def __init__(self):
        self._arrived = threading.Condition()
        self._rounds = {}  # round -> SafariFrontiers
        self._stamps = {}  # step -> stamp of its observation
        self._result = NO_RESULT
        self._services = {}
        rospy.Subscriber("/safari/frontiers", SafariFrontiers, self._on_frontiers, queue_size=50)
        rospy.Subscriber("/ros/expl_state", Int32, self._on_result, queue_size=10)

    def _on_frontiers(self, msg):
        with self._arrived:
            self._rounds[msg.step] = msg
            self._arrived.notify_all()

    def _on_result(self, msg):
        self._result = msg.data

    def _call(self, name, kind, *request):
        if name not in self._services:
            rospy.wait_for_service(name, timeout=SERVICE_WAIT)
            self._services[name] = rospy.ServiceProxy(name, kind)
        return self._services[name](*request)

    def start_episode(self, stamp):
        """stamp: of the reset observation, which round 0 plans on."""
        with self._arrived:
            self._rounds, self._stamps = {}, {0: stamp}
        self._result = NO_RESULT

    def observed(self, step, stamp):
        """The observation of a step was published under this stamp."""
        self._stamps[step] = stamp

    def round(self, step):
        """The planning round on the observation of a step, or None if its frontiers do not
        arrive. The planner publishes them, and before them what the round ended with, before
        the action that the step after it executes."""
        deadline = time.monotonic() + FRONTIERS_WAIT
        with self._arrived:
            while True:
                msg = self._rounds.get(step)
                if msg is not None and msg.header.stamp == self._stamps[step]:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._arrived.wait(remaining)
        return Round(
            [Frontier(f.id, f.x, f.y, f.value, f.path_length, f.visible) for f in msg.frontiers],
            frozenset(msg.masked_ids), msg.commit_id, msg.task, msg.target_id,
            [(v.x, v.y, v.yaw) for v in msg.exhaustion_viewpoints], msg.exhaustion_running,
            self._result,
        )

    def decide(self, step, region, masks=(), commit=-1, viewpoint=None, keep_task=False):
        """Send a decision for the round of `step`: the region's mask set (frontier ids),
        and a commitment to a frontier or a re-observation from a viewpoint (x, y, yaw), which
        replaces the planner's task; with keep_task only the mask set. Returns whether the
        planner took it."""
        x, y, yaw = viewpoint or (0.0, 0.0, 0.0)
        return self._call(
            "/safari/decision", SafariDecision,
            step, region, list(masks), commit, viewpoint is not None, x, y, yaw, keep_task,
        ).accepted

    def exhaust(self, step, viewpoints):
        """Replace the exhaustion viewpoints (x, y, yaw) the planner holds, in order."""
        listed = [SafariViewpoint(x=x, y=y, yaw=yaw) for x, y, yaw in viewpoints]
        return self._call("/safari/exhaustion", SafariExhaustion, step, listed).accepted

    def grid(self, low, high, step):
        """The grid of the rectangle low-high (world x, y) once the planner has applied the
        depth frame of `step`; after GRID_WAIT the map as it is."""
        deadline = time.monotonic() + GRID_WAIT
        while True:
            response = self._call("/safari/local_grid", LocalGrid, *low, *high)
            if response.stamp >= self._stamps[step] or time.monotonic() > deadline:
                break
            time.sleep(0.005)
        states = np.frombuffer(response.cells, dtype=np.uint8).reshape(response.nx, response.ny)
        return Grid(states, np.array([response.x0, response.y0]))
