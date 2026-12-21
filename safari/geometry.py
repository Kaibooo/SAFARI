"""Camera model and poses, the planner's grid and voxels in the ROS world frame.

The world frame is the planner's: x = -gps[2], y = -gps[0],
z = gps[1] (up, ground of the start at 0). Voxels are 5 cm cubes on the planner's grid. A
voxel is one int32 key, planner cell address * Z_LEVELS + level, and a planner cell's address
is x * GRID_SIZE + y of its indices; a set of voxels is a sorted key array.
"""

import math
from collections import namedtuple

import numpy as np

VOXEL = 0.05  # m, the planner's grid resolution
GRID_OFFSET = 800  # planner cell index = floor(world / VOXEL) + 40 m / VOXEL
GRID_SIZE = 1600  # planner cells per axis
Z_OFFSET, Z_LEVELS = 200, 400  # level = floor(world z / VOXEL) + Z_OFFSET

Camera = namedtuple("Camera", "width height focal height_m min_depth max_depth")


def camera_from_cfg(cfg):
    sensor = cfg.habitat.simulator.agents.main_agent.sim_sensors.depth_sensor
    # Habitat pixels are square: fy = fx
    focal = sensor.width / (2 * math.tan(math.radians(sensor.hfov) / 2))
    return Camera(
        sensor.width, sensor.height, focal, sensor.position[1], sensor.min_depth, sensor.max_depth
    )


def voxel_index(keys):
    """(N x 3) planner cell indices and levels of voxel keys."""
    cells, level = np.divmod(keys, Z_LEVELS)
    return np.stack((cells // GRID_SIZE, cells % GRID_SIZE, level), axis=1)


def voxel_centers(keys):
    """World (x, y, z) of the centres of voxels."""
    return (voxel_index(keys) - (GRID_OFFSET, GRID_OFFSET, Z_OFFSET) + 0.5) * VOXEL


def cell_center(xy):
    """World (x, y) of planner cell indices."""
    return (np.asarray(xy) - GRID_OFFSET + 0.5) * VOXEL


def metric_depth(camera, depth):
    metres = depth[:, :, 0] * (camera.max_depth - camera.min_depth)
    metres += camera.min_depth
    return metres


class Pose:
    """The camera of one step in the world: pixels to voxels, world points to pixels."""

    def __init__(self, camera, gps, compass, pitch):
        self.camera = camera
        self.gps, self.yaw, self.pitch = gps, compass, pitch  # yaw: of the agent, in the world
        # Optical frame (x right, y down, z forward) to world: Rz(compass + 90°) Ry(180°)
        # Rx(pitch + 90°), the rotation habitat2ros publishes as the sensor pose
        (sa, ca), (sc, cc) = (
            (math.sin(a), math.cos(a)) for a in (pitch + math.pi / 2, compass + math.pi / 2)
        )
        self.rotation = (
            np.array([[cc, -sc, 0], [sc, cc, 0], [0, 0, 1]])
            @ np.diag([-1.0, 1.0, -1.0])
            @ np.array([[1, 0, 0], [0, ca, -sa], [0, sa, ca]])
        )
        self.position = np.array([-gps[2], -gps[0], gps[1] + camera.height_m], dtype=np.float64)
        self.floor = self.position[2] - camera.height_m  # world z of the agent's floor

    def turned(self, yaw):
        """This camera turned in place to the world direction `yaw`."""
        return Pose(self.camera, self.gps, yaw, self.pitch)

    def voxel_keys(self, v, u, d):
        """Keys of the voxels holding the points at depth d (m, along the optical axis) of
        pixels (rows v, columns u); the map's border ones for points off it."""
        camera = self.camera
        x = (u + 0.5 - camera.width / 2) * d / camera.focal
        y = (v + 0.5 - camera.height / 2) * d / camera.focal
        offset = self.position / VOXEL + (GRID_OFFSET, GRID_OFFSET, Z_OFFSET)
        index = np.floor(self.rotation / VOXEL @ np.stack((x, y, d)) + offset[:, None])
        top = [[GRID_SIZE - 1], [GRID_SIZE - 1], [Z_LEVELS - 1]]
        ix, iy, level = np.minimum(np.maximum(index, 0), top)
        return ((ix * GRID_SIZE + iy) * Z_LEVELS + level).astype(np.int32)

    def pixels(self, points):
        """(u, v, z) of world points: pixel column and row (floats, possibly outside the
        image) and depth along the optical axis (z <= 0 behind the camera)."""
        camera = self.camera
        local = (points - self.position) @ self.rotation
        z = local[:, 2]
        with np.errstate(divide="ignore", invalid="ignore"):
            u = local[:, 0] / z * camera.focal + camera.width / 2
            v = local[:, 1] / z * camera.focal + camera.height / 2
        return u, v, z
