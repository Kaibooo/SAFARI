"""Re-observe viewpoints: where to stand for a closer, clear look at an object.

Candidates are the cells of the planner's grid in a ring around the object's footprint that
the agent can reach and that see the object: the straight line to the centre of the footprint
crosses no wall of the elevation wall map and no occupied cell, except the object's own and
those under furniture low enough to look over. Only cells closer to the object than its closest
unoccluded observation so far are candidates: a viewpoint has to show more than was seen.
Among the candidates within DETOUR of the shortest path, the one whose direction from the
object is farthest from the directions it was seen from is taken, facing the footprint's centre.
"""

import math
from collections import namedtuple

import cv2
import numpy as np
from skimage.graph import MCP_Geometric

from safari import geometry, planner, walls

RING = (1.0, 1.5)  # m from the footprint
WIDE_RING = (0.8, 1.8)  # m, when RING holds no candidate
LOW_TOP = 0.8  # m above the floor; furniture lower than this does not hide what is behind it
OWN_MARGIN = 0.15  # m; occupied cells this close to the footprint are the object's own
DETOUR = 2.0  # m of path beyond the shortest that a better direction is worth
START_RADIUS = 0.25  # m; like the planner's A*, a path may start through any cell this close
GRID_MARGIN = 2.5  # m of grid around the agent and the objects' rings, for the paths between

# World position and yaw (m, rad), path length from the agent (m), distance to the footprint
# (m), and the angle (degrees) to the nearest direction the object was seen from (None: never)
Viewpoint = namedtuple("Viewpoint", "x y yaw path distance angle")


def rectangle(position, instances):
    """(low, high) corners (world x, y) of the grid to query for viewpoints of `instances`
    from the agent's position."""
    reach = WIDE_RING[1] + GRID_MARGIN
    corners = [np.asarray(position[:2], dtype=np.float64)]
    for instance in instances:
        x0, y0, x1, y1 = instance.footprint.box
        corners += [geometry.cell_center((x0, y0)), geometry.cell_center((x1, y1))]
    corners = np.array(corners)
    return corners.min(axis=0) - reach, corners.max(axis=0) + reach


class Ground:
    """A rectangle of the planner's grid as the agent stands in it: the path length from the
    agent to every cell, and the cells that block a line of sight at camera height."""

    def __init__(self, grid, position, floor, wall_map, instances):
        """grid: planner.Grid; position: the agent's (world x, y); floor: world z of the
        agent's floor; instances: all persistent instances."""
        self.origin, shape = grid.origin, grid.states.shape
        self.free = grid.states == planner.FREE
        at = np.asarray(position[:2]) / geometry.VOXEL + geometry.GRID_OFFSET - self.origin
        x, y = np.ogrid[: shape[0], : shape[1]]
        near = np.hypot(x + 0.5 - at[0], y + 0.5 - at[1]) <= START_RADIUS / geometry.VOXEL
        start = near & (grid.states != planner.OCCUPIED)
        costs = np.where(self.free | start, 1.0, np.inf)
        self.path = np.full(shape, np.inf)
        if start.any():
            self.path = MCP_Geometric(costs).find_costs(np.argwhere(start))[0] * geometry.VOXEL
        self.walls = wall_map.walls_in(self.origin, shape)
        low = np.zeros(shape, dtype=bool)
        for instance in instances:
            top = int((instance.keys % geometry.Z_LEVELS).max()) - geometry.Z_OFFSET + 1
            if top * geometry.VOXEL - floor < LOW_TOP:
                low |= self.mask(instance.footprint.grown)
        self.tall = (grid.states == planner.OCCUPIED) & ~low

    def mask(self, footprint):
        """The cells of a footprint (instances.Patch) on this rectangle."""
        cells = footprint.cells - self.origin
        cells = cells[np.all((cells >= 0) & (cells < self.free.shape), axis=1)]
        mask = np.zeros(self.free.shape, dtype=bool)
        mask[tuple(cells.T)] = True
        return mask

    def reach(self, x, y):
        """The length (m) of the agent's path to a world position, None if it cannot get there
        or stand there: the cell is not free, or no path leads to it."""
        cell = np.floor(np.array((x, y)) / geometry.VOXEL).astype(int) + geometry.GRID_OFFSET
        cell = tuple(cell - self.origin)
        inside = all(0 <= c < n for c, n in zip(cell, self.free.shape))
        if not inside or not self.free[cell] or not np.isfinite(self.path[cell]):
            return None
        return float(self.path[cell])

    def viewpoint(self, instance, views, max_path=None):
        """The viewpoint to re-observe an instance from, or None. views: its unoccluded
        observations so far (Instance.views); max_path: the longest path (m) worth it."""
        own = self.mask(instance.footprint)
        if not own.any():
            return None
        distance = cv2.distanceTransform(1 - own.view(np.uint8), cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
        distance *= geometry.VOXEL
        closest = min((d for _, d, _ in views), default=np.inf)
        blocked = (self.walls | (self.tall & (distance >= OWN_MARGIN))) & ~own
        centre = np.argwhere(own).mean(axis=0) + 0.5
        reached = self.free & np.isfinite(self.path) & (distance < closest)
        for low, high in (RING, WIDE_RING):
            cells = np.argwhere(reached & (distance >= low) & (distance <= high))
            if len(cells):
                x, y = walls.crossed(cells + 0.5, np.broadcast_to(centre, cells.shape))
                cells = cells[~blocked[x, y].any(axis=1)]
            if len(cells):
                break
        else:
            return None
        path = self.path[tuple(cells.T)]
        limit = path.min() + DETOUR
        if max_path is not None:
            limit = min(limit, max_path)
        cells, path = cells[path <= limit], path[path <= limit]
        if not len(cells):
            return None
        offset = cells + 0.5 - centre
        bearing = np.degrees(np.arctan2(offset[:, 1], offset[:, 0]))
        seen = np.array([b for _, _, b in views])
        apart = np.abs((bearing[:, None] - seen + 180) % 360 - 180).min(axis=1, initial=180.0)
        # The farthest from the earlier directions, then the shortest path, then the first cell
        k = np.lexsort((path, -apart))[0]
        x, y = geometry.cell_center(cells[k] + self.origin)
        return Viewpoint(
            float(x), float(y), math.atan2(-offset[k, 1], -offset[k, 0]), float(path[k]),
            float(distance[tuple(cells[k])]), float(apart[k]) if len(seen) else None,
        )
