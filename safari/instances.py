"""Persistent object instances built from per-frame vocabulary detections.

A detection is an instance seen in one frame (frame_instances). InstanceMap.update joins each
to the instance it continues or keeps it as a new one; two instances become one only by the
merge rule (InstanceMap._one), whether one frame or several brought them.
"""

import functools
import math

import cv2
import numpy as np

from safari import geometry
from safari.vocabulary import NAMES, compatible

SAME_FRAME_IOU = 0.5  # detections of one frame above this mask IoU are one object
ASSOCIATE_SCORE = 0.3  # footprint overlap for a detection to join an instance
MERGE_OVERLAP = 0.5  # footprint overlap for two same-category instances to be one
CROSS_MERGE_SHARE = 0.8  # shared voxels of the smaller for two instances of other categories
CONFIRM_FRAMES = 2  # frames an instance must be seen in to take part in grouping
# Foreground of a mask: every PIXEL_STRIDE-th pixel, one lattice step in from the mask's
# edge, no farther than DEPTH_LIMIT, and by depth up to
# d50 + max(TAIL_MIN_MARGIN, TAIL_SCALE * (d90 - d50))
PIXEL_STRIDE = 2
DEPTH_LIMIT = 4.9  # m
TAIL_SCALE = 2.5
TAIL_MIN_MARGIN = 0.30  # m
MIN_VOXELS = 10  # detections with fewer voxels left are dropped
# An unoccluded observation of an instance. In the frame, the mask is whole: at
# most EDGE_SHARE of its outline on the image border, FAR_SHARE of its pixels beyond the
# depth range, and OCCLUDER_SHARE of the RING_PX pixels around it on a surface closer (by
# OCCLUSION_MARGIN) than the mask next to it. And it shows the instance as known now: IN_VIEW
# of the instance's voxels project inside the image and the depth range, at most OUTSIDE of
# those off the mask (grown by MASK_GROW_PX)
EDGE_SHARE = 0.05
FAR_SHARE = 0.05
OCCLUDER_SHARE = 0.10
OCCLUSION_MARGIN = 0.10  # m
RING_PX = 3
IN_VIEW = 0.8
OUTSIDE = 0.3
MASK_GROW_PX = 5

_SQUARE = np.ones((3, 3), np.uint8)


class Patch:
    """A binary mask on a grid, kept as the part inside a `box` (low corner, high corner):
    `mask` (uint8), whose [0, 0] is the low corner. An instance's footprint is the patch of
    the planner cells under its voxels, with at least one free cell around."""

    def __init__(self, origin, mask):
        self.mask = mask
        self.box = (*map(int, origin), *(int(o) + n for o, n in zip(origin, mask.shape)))
        self.count = int(np.count_nonzero(mask))

    @functools.cached_property
    def cells(self):
        """(N x 2) grid indices of the set cells."""
        return np.argwhere(self.mask) + self.box[:2]

    @functools.cached_property
    def grown(self):
        """A footprint with its cells grown by one."""
        return Patch(self.box[:2], cv2.dilate(self.mask, _SQUARE))

    def shared(self, other):
        """The number of cells set in both."""
        r0, c0 = map(max, self.box[:2], other.box[:2])
        r1, c1 = map(min, self.box[2:], other.box[2:])
        if r0 >= r1 or c0 >= c1:
            return 0
        a, b = (
            p.mask[r0 - p.box[0] : r1 - p.box[0], c0 - p.box[1] : c1 - p.box[1]]
            for p in (self, other)
        )
        return int(np.count_nonzero(a & b))

    def overlap(self, other):
        """The cells shared with another patch, as a share of the smaller of the two."""
        return self.shared(other) / min(self.count, other.count)

    def union(self, other):
        """(origin, mask) of the cells set in either."""
        r0, c0 = map(min, self.box[:2], other.box[:2])
        r1, c1 = map(max, self.box[2:], other.box[2:])
        mask = np.zeros((r1 - r0, c1 - c0), dtype=np.uint8)
        for p in (self, other):
            mask[p.box[0] - r0 : p.box[2] - r0, p.box[1] - c0 : p.box[3] - c0] |= p.mask
        return (r0, c0), mask


class FrameMask(Patch):
    """A detection mask of one frame (of that `shape`); `whole`: the frame shows the masked
    object whole (_whole)."""

    def __init__(self, origin, mask, shape, whole=False):
        super().__init__(origin, mask)
        self.shape, self.whole = shape, whole

    def full(self):
        y0, x0, y1, x1 = self.box
        mask = np.zeros(self.shape, dtype=np.uint8)
        mask[y0:y1, x0:x1] = self.mask
        return mask


class Instance:
    def __init__(self, category, keys, footprint, step, mask):
        self.id = None  # given by InstanceMap
        self.votes = {category: 1}  # category -> detections, in the order first seen
        self.keys = keys  # voxels, sorted
        self.footprint = footprint
        self.frames = {step: mask}  # step -> FrameMask

    @property
    def category(self):
        # Ties go to the category seen first
        return max(self.votes, key=self.votes.get)

    @property
    def confirmed(self):
        return len(self.frames) >= CONFIRM_FRAMES

    def absorb(self, other):
        for category, count in other.votes.items():
            self.votes[category] = self.votes.get(category, 0) + count
        at = np.searchsorted(self.keys, other.keys)
        new = self.keys[np.minimum(at, len(self.keys) - 1)] != other.keys
        self.keys = np.insert(self.keys, at[new], other.keys[new])
        self.footprint = Patch(*self.footprint.union(other.footprint))
        for step, mask in other.frames.items():
            mine = self.frames.get(step, mask)
            if mine is not mask:
                mask = FrameMask(*mine.union(mask), mask.shape, mine.whole and mask.whole)
            self.frames[step] = mask

    def views(self, poses):
        """The unoccluded observations (see EDGE_SHARE) as (step, distance, bearing): the 2D
        distance (m) from the camera to the nearest footprint cell, and the direction
        (degrees, world frame) from the footprint's centroid to the camera. They are judged
        against the instance as it is now; poses: step -> geometry.Pose."""
        points = geometry.voxel_centers(self.keys)
        cells = geometry.cell_center(self.footprint.cells)
        views = []
        for step, mask in self.frames.items():
            if not mask.whole:
                continue
            pose = poses[step]
            u, v, z = pose.pixels(points)
            height, width = mask.shape
            inside = (z > 0.1) & (z <= DEPTH_LIMIT)
            inside &= (u >= 0) & (u < width) & (v >= 0) & (v < height)
            if np.count_nonzero(inside) < IN_VIEW * len(points):
                continue
            grown = cv2.dilate(mask.full(), _SQUARE, iterations=MASK_GROW_PX)
            off = grown[v[inside].astype(int), u[inside].astype(int)] == 0
            if np.count_nonzero(off) > OUTSIDE * len(off):
                continue
            offset = pose.position[:2] - cells.mean(axis=0)
            distance = float(np.hypot(*(cells - pose.position[:2]).T).min())
            views.append((step, distance, math.degrees(math.atan2(offset[1], offset[0]))))
        return views


def _whole(depth, mask, box):
    """Whether the frame shows a masked object (box: the mask's bounding box) whole: not cut
    by the image border, the depth range or a closer surface (see EDGE_SHARE)."""
    edge = sum(np.count_nonzero(line) for line in (mask[0], mask[-1], mask[:, 0], mask[:, -1]))
    y0, x0 = max(box[0] - RING_PX, 0), max(box[1] - RING_PX, 0)
    mask, depth = (a[y0 : box[2] + RING_PX, x0 : box[3] + RING_PX] for a in (mask, depth))
    inside = mask > 0
    seen = inside & (depth > 0) & (depth <= DEPTH_LIMIT)
    area = np.count_nonzero(inside)
    if area - np.count_nonzero(seen) > FAR_SHARE * area:
        return False
    outline = np.count_nonzero(inside & (cv2.erode(mask, _SQUARE, borderValue=0) == 0))
    if edge > EDGE_SHARE * outline:
        return False
    ring = (cv2.dilate(mask, _SQUARE, iterations=RING_PX) > 0) & ~inside
    # The nearest depth of the mask within RING_PX of each pixel
    around = np.ones((2 * RING_PX + 1, 2 * RING_PX + 1), np.uint8)
    nearest = cv2.erode(np.where(seen, depth, np.float32(np.inf)), around)
    occluder = ring & (depth > 0) & (depth < nearest - OCCLUSION_MARGIN)
    return np.count_nonzero(occluder) <= OCCLUDER_SHARE * np.count_nonzero(ring)


def _foreground(pose, depth, mask, box):
    """(voxels, footprint) of a detection's foreground (see PIXEL_STRIDE; box: the mask's
    bounding box): of its voxels, those over the largest connected part of their footprint
    (by voxels; cells up to two empty cells apart connect). None if too few remain."""
    y0, x0 = box[0] - box[0] % PIXEL_STRIDE, box[1] - box[1] % PIXEL_STRIDE
    lattice = slice(y0, box[2], PIXEL_STRIDE), slice(x0, box[3], PIXEL_STRIDE)
    d = depth[lattice]
    inner = cv2.erode(np.ascontiguousarray(mask[lattice]), _SQUARE, borderValue=0)
    valid = (inner > 0) & (d > 0) & (d <= DEPTH_LIMIT)
    ranked = d[valid]
    if not len(ranked):
        return None
    middle, high = (len(ranked) - 1) // 2, (len(ranked) - 1) * 9 // 10
    ranked.partition((middle, high))
    limit = ranked[middle] + max(TAIL_MIN_MARGIN, TAIL_SCALE * (ranked[high] - ranked[middle]))
    v, u = np.nonzero(valid & (d <= limit))
    keys = np.unique(pose.voxel_keys(v * PIXEL_STRIDE + y0, u * PIXEL_STRIDE + x0, d[v, u]))
    cells = geometry.voxel_index(keys)[:, :2]
    origin = cells.min(axis=0) - 1
    cells -= origin
    occupied = np.zeros(cells.max(axis=0) + 2, dtype=np.uint8)
    occupied[tuple(cells.T)] = 1
    _, parts = cv2.connectedComponents(cv2.dilate(occupied, _SQUARE))
    part = parts[tuple(cells.T)]
    largest = np.argmax(np.bincount(part))
    if np.count_nonzero(part == largest) < MIN_VOXELS:
        return None
    return keys[part == largest], Patch(origin, occupied & (parts == largest))


def frame_instances(step, pose, depth, vocabulary_instances):
    """One frame's detections (masks: uint8, 0 or 1) as instances. Masks overlapping above
    SAME_FRAME_IOU are one object whatever their categories (SAM3 often finds one object
    under several prompts, e.g. dresser and desk, bed and sofa): the higher scoring one
    stays. Each mask's foreground is projected, and too small ones are dropped."""
    masks, instances = [], []
    for item in sorted(vocabulary_instances, key=lambda item: -item["score"]):
        pixels = item["mask"]
        x, y, w, h = cv2.boundingRect(pixels)
        mask = FrameMask((y, x), pixels[y : y + h, x : x + w].copy(), pixels.shape)
        if any((n := mask.shared(m)) > SAME_FRAME_IOU * (mask.count + m.count - n) for m in masks):
            continue
        masks.append(mask)
        foreground = _foreground(pose, depth, pixels, mask.box)
        if foreground is not None:
            mask.whole = _whole(depth, pixels, mask.box)
            instances.append(Instance(NAMES[item["prompt_index"]], *foreground, step, mask))
    return instances


class InstanceMap:
    def __init__(self):
        self.instances = {}  # id -> Instance, in creation order
        self._next_id = 1

    def _touching(self, instance):
        """The other instances whose footprints' boxes meet this one's."""
        x0, y0, x1, y1 = instance.footprint.box
        boxes = ((other, other.footprint.box) for other in self.instances.values())
        return [
            other for other, box in boxes
            if box[0] < x1 and box[2] > x0 and box[1] < y1 and box[3] > y0 and other is not instance
        ]

    def update(self, detections):
        """Add one frame's detections (frame_instances), each to another instance: by falling
        overlap of the grown footprints (at least ASSOCIATE_SCORE, same category), a detection
        joins the instance still free, or stays as a new one. Then merges; returns the
        (kept, dropped) instance pairs."""
        scores = []  # (-overlap, detection, instance id)
        for k, detection in enumerate(detections):
            for instance in self._touching(detection):
                if compatible(detection.category, instance.category):
                    score = detection.footprint.grown.overlap(instance.footprint.grown)
                    if score >= ASSOCIATE_SCORE:
                        scores.append((-score, k, instance.id))
        joined = {}  # detection -> instance id
        for _, k, n in sorted(scores):
            if k not in joined and n not in joined.values():
                joined[k] = n
        for k, detection in enumerate(detections):
            if k in joined:
                self.instances[joined[k]].absorb(detection)
            else:
                detection.id = joined[k] = self._next_id
                self.instances[detection.id] = detection
                self._next_id += 1
        return self._merge(sorted(joined.values()))

    def _one(self, a, b):
        """Whether two instances are one object: same-category ones whose footprints share
        MERGE_OVERLAP of the smaller; others (one object detected under two categories) when
        the smaller has CROSS_MERGE_SHARE of its voxels in the other and no frame detected
        the two apart."""
        overlap = a.footprint.overlap(b.footprint)
        if compatible(a.category, b.category):
            return overlap >= MERGE_OVERLAP
        if not overlap or not a.frames.keys().isdisjoint(b.frames):
            return False
        shared = np.intersect1d(a.keys, b.keys, assume_unique=True)
        return len(shared) >= CROSS_MERGE_SHARE * min(len(a.keys), len(b.keys))

    def _merge(self, pending):
        """Merge instances that are one object (only the pending ones, by id, can newly be);
        the earlier id is kept and the category goes by the combined votes."""
        merges = []
        while pending:
            instance = self.instances.get(pending.pop(0))
            for other in self._touching(instance) if instance else ():
                if self._one(instance, other):
                    keep, drop = sorted((instance, other), key=lambda i: i.id)
                    keep.absorb(drop)
                    del self.instances[drop.id]
                    merges.append((keep, drop))
                    pending.append(keep.id)
                    break
        return merges

    def confirmed(self):
        return [instance for instance in self.instances.values() if instance.confirmed]
