"""2D elevation wall map and the same-space test built on it.

Every queried frame's depth adds, on the planner's grid, the seen cells (the polygon from the
camera through the farthest point of every image column) and the hits: per cell one bit per
5 cm level, for points BELOW_LOW-WALL_HIGH above the agent's floor. Walls are the cells hit
in the band WALL_LOW-WALL_HIGH (above furniture, below ceilings and their lamps, free in door
openings), except hits on or next to the voxels of detected objects (tall furniture), cells
hit in the band but not below it with a cell hit below it within SHELF_DEPTH (wall cabinets
over a counter), and connected parts smaller than MIN_EXTENT (lamps, plants).
"""

import functools
import math

import cv2
import numpy as np

from safari import geometry

WALL_LOW, WALL_HIGH = 1.5, 1.9  # m above the agent's floor
BELOW_LOW = 1.0  # m; below the band and above most furniture
SHELF_DEPTH = 0.5  # m; wall cabinets reach at most this far from the wall they hang on
DEPTH_LIMIT = 4.9  # m; farther pixels' surface is unknown (the sensor's range ends at 5 m)
ROW_STRIDE, COLUMN_STRIDE = 8, 4  # sampled pixels (the rows of a wall fall in the same cells)
MIN_EXTENT = 0.6  # m; smaller connected parts (bounding box side) are not walls
DOOR_WIDTH = 1.3  # m; a gap between walls up to this wide is a doorway
OWN_MARGIN = 0.15  # m; walls and unseen cells closer to a footprint than this do not separate it
DOOR_MARGIN = 0.4  # m; a doorway closer to a footprint than this does not separate it
SIGHT_MARGIN = 0.1  # m; walls closer than this to either end of a line of sight do not block it

# Bit k of a cell: the level k * VOXEL above BELOW_LOW (relative to the agent's floor)
_LEVELS = int(round((WALL_HIGH - BELOW_LOW) / geometry.VOXEL))
_BAND_FROM = int(round((WALL_LOW - BELOW_LOW) / geometry.VOXEL))
_BAND = np.uint32(((1 << _LEVELS) - 1) & ~((1 << _BAND_FROM) - 1))
_BELOW = np.uint32((1 << _BAND_FROM) - 1)
_SQUARE = np.ones((3, 3), np.uint8)
_PLUS = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))


def _span(metres):
    """A length in whole planner cells."""
    return round(metres / geometry.VOXEL)


def _cell(metres):
    """Planner cell indices of world x or y coordinates (the map's border ones off it)."""
    index = np.floor(np.asarray(metres) / geometry.VOXEL).astype(np.int64) + geometry.GRID_OFFSET
    return np.clip(index, 0, geometry.GRID_SIZE - 1)


def _mark(bits, x, y, level, count):
    """Set a bit per voxel (planner cell x, y and level) in a per-cell bit map: bit k for
    level k, for `count` levels."""
    inside = (level >= 0) & (level < count)
    bit = np.left_shift(1, level[inside]).astype(np.uint32)
    np.bitwise_or.at(bits, (x[inside], y[inside]), bit)


def _spread(bits):
    """Every cell's bits or-ed with those of its 8 neighbours."""
    rows = bits.copy()
    rows[1:] |= bits[:-1]
    rows[:-1] |= bits[1:]
    out = rows.copy()
    out[:, 1:] |= rows[:, :-1]
    out[:, :-1] |= rows[:, 1:]
    return out


def _grow(mask, metres, shrink=False):
    """A uint8 mask grown (or shrunk) by an octagon of that radius."""
    radius = _span(metres)
    diagonal = round(radius * (2 - math.sqrt(2)))
    change = cv2.erode if shrink else cv2.dilate
    return change(change(mask, _PLUS, iterations=diagonal), _SQUARE, iterations=radius - diagonal)


@functools.lru_cache(maxsize=512)
def _reach(footprint):
    """Of a footprint: the distance (cells) to it of every cell closer than DOOR_MARGIN (the
    wider margin) to its box, and the planner cell of that [0, 0]."""
    pad = _span(DOOR_MARGIN)
    free = cv2.copyMakeBorder(1 - footprint.mask, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=1)
    distance = cv2.distanceTransform(free, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    return distance, np.array(footprint.box[:2]) - pad


def crossed(start, end):
    """(x, y), each (n x m): the cells that the segments from `start` to `end` ((n x 2), in
    cells) cross, some of them more than once. A segment is followed along its longer axis
    from its end lower on that axis, so both directions of a segment give the same cells."""
    steep = np.abs(end[:, 1] - start[:, 1]) > np.abs(end[:, 0] - start[:, 0])
    start, end = (np.where(steep[:, None], p[:, ::-1], p) for p in (start, end))
    back = start[:, :1] > end[:, :1]
    low, high = np.where(back, end, start), np.where(back, start, end)  # (along, across)
    slope = (high[:, 1] - low[:, 1]) / np.maximum(high[:, 0] - low[:, 0], 1e-9)
    first, last = np.floor(low[:, :1]), np.floor(high[:, :1])
    column = np.minimum(first + np.arange(int((last - first).max()) + 1), last)
    # In one column of cells a segment spans at most two rows: those of its two ends there
    ends = np.clip(np.stack((column, column + 1)), low[:, :1], high[:, :1])
    row = np.floor(low[:, 1:] + (ends - low[:, :1]) * slope[:, None])
    along = np.concatenate((column, column), axis=1).astype(np.intp)
    across = np.concatenate(tuple(row), axis=1).astype(np.intp)
    return np.where(steep[:, None], across, along), np.where(steep[:, None], along, across)


class WallMap:
    def __init__(self, camera):
        size = geometry.GRID_SIZE
        self._hit = np.zeros((size, size), dtype=np.uint32)  # levels a depth point fell in
        self._solid = np.zeros((size, size), dtype=np.uint32)  # levels a detected object fills
        self._seen = np.zeros((size, size), dtype=np.uint8)  # cells a depth ray passed over
        # Bounds of the cells seen and of the objects' cells; none before the first frame
        self._low, self._high = np.full(2, size), np.zeros(2, dtype=int)
        self._floor = 0  # level of bit 0: BELOW_LOW above the floor the agent stands on
        self._walls = None
        # The sampled pixels, row by row: their optical-frame points at depth 1, (3 x N)
        v, u = np.mgrid[0 : camera.height : ROW_STRIDE, 0 : camera.width : COLUMN_STRIDE]
        self._columns = u.shape[1]
        u, v = u + 0.5 - camera.width / 2, v + 0.5 - camera.height / 2
        rays = u, v, np.full(u.shape, camera.focal)
        self._rays = (np.stack(rays).reshape(3, -1) / camera.focal).astype(np.float32)

    def add(self, pose, depth):
        depth = depth[::ROW_STRIDE, ::COLUMN_STRIDE].ravel()
        # Beyond DEPTH_LIMIT the surface is unknown, but the ray is free up to it
        rays = pose.rotation.astype(np.float32) @ self._rays
        x, y, z = rays * np.minimum(depth, DEPTH_LIMIT) + pose.position.astype(np.float32)[:, None]
        distance = (x - pose.position[0]) ** 2 + (y - pose.position[1]) ** 2
        columns = np.arange(self._columns)
        far = distance.reshape(-1, self._columns).argmax(axis=0) * self._columns + columns
        polygon = _cell(np.vstack((pose.position[:2], np.stack((x[far], y[far]), axis=1))))
        cv2.fillPoly(self._seen, [polygon[:, ::-1].astype(np.int32)], 1)
        self._cover(polygon)

        height = z - pose.floor
        hit = (depth > 0) & (depth <= DEPTH_LIMIT) & (height >= BELOW_LOW) & (height < WALL_HIGH)
        floor = int(np.floor((pose.floor + BELOW_LOW) / geometry.VOXEL + 1e-6))
        self._floor = floor + geometry.Z_OFFSET
        level = np.floor(z[hit] / geometry.VOXEL).astype(np.int64) - floor
        _mark(self._hit, _cell(x[hit]), _cell(y[hit]), level, _LEVELS)

    def block(self, keys):
        """Voxels of detected objects: depth points in them (or next to them) are not walls."""
        x, y, level = geometry.voxel_index(keys).T
        # One level lower than the hits, for the level below the lowest hit one
        _mark(self._solid, x, y, level - self._floor + 1, _LEVELS + 2)
        self._cover(np.stack((x, y), axis=1))

    def _cover(self, cells):
        """The window grows to hold these planner cells (N x 2): every seen cell and every
        cell of a detected object (so of every footprint) is in it."""
        self._low = np.minimum(self._low, cells.min(axis=0))
        self._high = np.maximum(self._high, cells.max(axis=0) + 1)
        self._walls = None

    def _window(self):
        """The part of the map that walls() and seen() cover; empty before the first frame."""
        (x0, y0), (x1, y1) = np.maximum(self._low - 2, 0), self._high + 2
        return slice(x0, x1), slice(y0, y1)

    def walls(self):
        """(mask, origin): the wall cells around the cells seen so far; origin is the planner
        cell of mask[0, 0]. Before the first frame the mask is empty (0 x 0)."""
        if self._walls is None:
            window = self._window()
            solid = _spread(self._solid[window])
            hit = self._hit[window] & ~(solid | (solid >> 1) | (solid >> 2))
            walls = np.zeros(hit.shape, dtype=bool)
            if hit.size:
                # Adjacent hits of one surface can miss a cell between samples: close by a cell
                band = cv2.dilate(((hit & _BAND) != 0).astype(np.uint8), _SQUARE)
                below = cv2.dilate(((hit & _BELOW) != 0).astype(np.uint8), _SQUARE)
                candidates = band & (below | (1 - _grow(below, SHELF_DEPTH)))
                _, labels, stats, _ = cv2.connectedComponentsWithStats(candidates, connectivity=8)
                extent = np.maximum(stats[:, cv2.CC_STAT_WIDTH], stats[:, cv2.CC_STAT_HEIGHT])
                keep = extent - 2 >= _span(MIN_EXTENT)
                keep[0] = False
                walls = keep[labels]
            self._walls = walls, np.array([window[0].start, window[1].start])
        return self._walls

    def seen(self):
        """The seen cells, over the same window as the walls."""
        return self._seen[self._window()] > 0

    def walls_in(self, origin, shape):
        """The wall cells of a rectangle of the planner's grid (`origin`: the planner cell of
        its [0, 0]); cells that no frame has covered are not walls."""
        walls, corner = self.walls()
        out = np.zeros(shape, dtype=bool)
        low = np.maximum(corner, origin)
        high = np.minimum(corner + walls.shape, np.add(origin, shape))
        if np.all(low < high):
            (x0, y0), (x1, y1) = low - corner, high - corner
            (u0, v0), (u1, v1) = low - origin, high - origin
            out[u0:u1, v0:v1] = walls[x0:x1, y0:y1]
        return out

    def sight(self, start, points):
        """Whether the straight line from `start` (one point, or one for each of `points`) to
        each of `points` ((n x 2); world x, y) crosses no wall cell. Wall cells closer than
        SIGHT_MARGIN to either end do not count:
        the walls are a cell wider than what was hit, and the camera or the point may be right
        against one."""
        start, points = (np.asarray(p, dtype=np.float64) for p in (start, points))
        if not len(points):
            return np.zeros(0, dtype=bool)
        walls, origin = self.walls()
        a = np.broadcast_to(start / geometry.VOXEL + geometry.GRID_OFFSET, points.shape)
        b = points / geometry.VOXEL + geometry.GRID_OFFSET
        x, y = crossed(a, b)
        local = np.stack((x - origin[0], y - origin[1]))
        inside = np.all((local >= 0) & (local < np.array(walls.shape)[:, None, None]), axis=0)
        wall = np.zeros(x.shape, dtype=bool)
        wall[inside] = walls[local[0][inside], local[1][inside]]
        centre = np.stack((x, y), axis=-1) + 0.5
        near = np.minimum(
            np.linalg.norm(centre - a[:, None], axis=-1),
            np.linalg.norm(centre - b[:, None], axis=-1),
        )
        return ~np.any(wall & (near >= _span(SIGHT_MARGIN)), axis=1)

    def same_space(self, footprints, candidates):
        """(n x n) for the candidate pairs of footprints (a symmetric matrix): every cell that
        the straight line between the two centroids crosses is seen and is neither a wall nor
        in a doorway. Cells close to either of the two footprints do not count: closer than
        OWN_MARGIN the walls and unseen cells (the wall an object stands against, the cells a
        tall one hides), closer than DOOR_MARGIN the doorways (corners and niches are as
        narrow). The answer for a pair depends on the two footprints and the map alone."""
        walls, origin = self.walls()
        # Gaps of a cell or two between the rays of the seen polygons are seen
        seen = cv2.morphologyEx(self._seen[self._window()], cv2.MORPH_CLOSE, _SQUARE) > 0
        closed = _grow(_grow(walls.view(np.uint8), DOOR_WIDTH / 2), DOOR_WIDTH / 2, shrink=True)
        # What a line meets in each cell: nothing (0), a doorway (1), a wall or an unseen cell (2)
        meets = np.where(walls | ~seen, np.uint8(2), closed)
        fields = [_reach(footprint) for footprint in footprints]
        shape = np.array([distance.shape for distance, _ in fields])
        corner = np.array([corner for _, corner in fields])
        first = np.cumsum([0] + [distance.size for distance, _ in fields[:-1]])
        flat = np.concatenate([distance.ravel() for distance, _ in fields])

        def distance(index, cells):
            """From each cell to the footprint of that index (cells; inf beyond _reach)."""
            local = cells - corner[index]
            inside = np.all((local >= 0) & (local < shape[index]), axis=1)
            at = first[index] + local[:, 0] * shape[index, 1] + local[:, 1]
            return np.where(inside, flat[np.where(inside, at, 0)], np.inf)

        centre = np.array([footprint.cells.mean(axis=0) for footprint in footprints]) + 0.5
        same = np.zeros(candidates.shape, dtype=bool)
        a, b = np.nonzero(np.triu(candidates, 1))
        if len(a):
            x, y = crossed(centre[a], centre[b])
            met = meets[x - origin[0], y - origin[1]]
            pair, sample = np.nonzero(met)
            cells = np.stack((x[pair, sample], y[pair, sample]), axis=1)
            # Distances between cells are roots of whole numbers, so whole margins compare exactly
            margin = np.where(met[pair, sample] == 2, _span(OWN_MARGIN), _span(DOOR_MARGIN))
            far = np.minimum(distance(a[pair], cells), distance(b[pair], cells)) >= margin
            apart = np.zeros(len(a), dtype=bool)
            apart[pair[far]] = True
            same[a, b] = same[b, a] = ~apart
        return same
