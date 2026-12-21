"""Functional regions r_k = (O_k, phi_k, o_k^rep).

The regions are disjoint sets of two or more confirmed instances, a function of the
instances and the wall map alone (partition). They are computed again whenever the set of
confirmed instances changes and when a region is due to settle, so a region is legal by how
it is made: every two members are in one space (walls.WallMap.same_space) and within
D_REGION, and nothing is checked or undone afterwards. An object that can join no other is in
no region.

A region keeps its id while its members change (RegionMap): the sets of a new partition
continue the regions they share the most members with. An id is never used again once its
region has ended. A region's label and representative come from its snapshot when its present
members settle (labeling); until then it has none.
"""

import functools
from collections import namedtuple

import cv2
import numpy as np

from safari import geometry

R_GROUP = 3.0  # m between the footprints of two objects for them to pull their regions together
D_REGION = 6.0  # m between the footprints of any two members of a region
S_SETTLE = 10  # steps a region's members must stay unchanged for it to settle
GAP_CELL = 3  # planner cells per cell of the grid that footprint distances are measured on

_REACH = int(D_REGION / (GAP_CELL * geometry.VOXEL)) + 2  # of a distance field, in its cells


# What RegionMap.update did at a step: whether it computed the partition, the regions that
# settled, and those that ended as (region, ids of the regions now holding its members)
Change = namedtuple("Change", "partitioned settled ended")


class Region:
    def __init__(self, region_id):
        self.id = region_id  # of the episode, in the order the regions began
        self.members = frozenset()  # instance ids

    def become(self, members, step):
        """Take these members: they have to settle (again), and what an earlier settle gave
        does not describe them."""
        self.members, self.changed_step, self.settled = members, step, False
        self.label = self.representative = self.snapshot = None  # of the members' settle


@functools.lru_cache(maxsize=512)
def _field(footprint):
    """Of a footprint on the grid of GAP_CELL planner cells: (its cells, the distance (grid
    cells) to it of every cell within _REACH of its bounding box, the cell of that [0, 0])."""
    cells = footprint.cells // GAP_CELL
    origin = cells.min(axis=0) - _REACH
    grid = np.ones(cells.max(axis=0) - origin + _REACH + 1, dtype=np.uint8)
    grid[tuple((cells - origin).T)] = 0
    distance = cv2.distanceTransform(grid, cv2.DIST_L2, cv2.DIST_MASK_PRECISE)
    return np.argwhere(grid == 0) + origin, distance, origin


def gaps(footprints):
    """(n x n) distance (m) between footprints: the closest pair of their cells; beyond
    D_REGION only some larger distance."""
    fields = [_field(footprint) for footprint in footprints]
    starts = np.cumsum([0] + [len(cells) for cells, _, _ in fields[:-1]])
    cells = np.concatenate([cells for cells, _, _ in fields])
    gap = np.empty((len(fields), len(fields)))
    for row, (_, distance, origin) in zip(gap, fields):
        # Cells off the field are farther than its border
        at = np.clip(cells - origin, 0, np.array(distance.shape) - 1)
        row[:] = np.minimum.reduceat(distance[tuple(at.T)], starts)
    return gap * GAP_CELL * geometry.VOXEL


def partition(instances, wall_map):
    """The regions of the confirmed `instances`, as sets of instance ids. Pairs of objects
    in one space, by rising distance up to R_GROUP (equal ones by their ids), join the
    clusters they are in when every two of the joined members are in one space and within
    D_REGION; the clusters of two or more are the regions."""
    if not instances:
        return []
    instances = sorted(instances, key=lambda instance: instance.id)
    footprints = [instance.footprint for instance in instances]
    gap = gaps(footprints)
    legal = wall_map.same_space(footprints, gap <= D_REGION)
    a, b = np.nonzero(np.triu(legal & (gap <= R_GROUP), 1))
    cluster = np.arange(len(instances))
    for k in np.argsort(gap[a, b], kind="stable"):
        one, other = cluster[a[k]], cluster[b[k]]
        if one != other and legal[one, other]:
            legal[one] &= legal[other]
            legal[:, one] &= legal[:, other]
            cluster[cluster == other] = one
    return [
        frozenset(instances[k].id for k in np.flatnonzero(cluster == c))
        for c in np.flatnonzero(np.bincount(cluster) > 1)
    ]


class RegionMap:
    def __init__(self):
        self.regions = {}  # id -> Region
        self._confirmed = frozenset()
        self._next_id = 1

    def update(self, step, instances, wall_map):
        """instances: the confirmed ones. Returns the Change of this step."""
        confirmed = frozenset(instance.id for instance in instances)
        partitioned = confirmed != self._confirmed or bool(self._due(step))
        ended = []
        if partitioned:
            self._confirmed = confirmed
            ended = self._replace(step, partition(instances, wall_map))
        settled = self._due(step)
        for region in settled:
            region.settled = True
        return Change(partitioned, settled, ended)

    def _replace(self, step, clusters):
        """The regions become the clusters of a partition. Each region is continued by at most
        one cluster and each cluster continues at most one region: by falling number of shared
        members, then the older region, then the cluster with the older member. The other
        clusters begin regions and the other regions end; returns those, as in Change."""
        shares = sorted(
            (-len(members & region.members), region.id, min(members), k)
            for k, members in enumerate(clusters)
            for region in self.regions.values()
            if members & region.members
        )
        continues = {}  # cluster -> region id
        for _, region_id, _, k in shares:
            if k not in continues and region_id not in continues.values():
                continues[k] = region_id
        regions = {}
        for k, members in enumerate(clusters):
            if k in continues:
                region = self.regions[continues[k]]
            else:
                region = Region(self._next_id)
                self._next_id += 1
            if region.members != members:
                region.become(members, step)
            regions[region.id] = region
        home = {m: region.id for region in regions.values() for m in region.members}
        ended = [
            (region, sorted({home[m] for m in region.members if m in home}))
            for region in self.regions.values()
            if region.id not in regions
        ]
        self.regions = regions
        return ended

    def _due(self, step):
        return [
            region for region in self.regions.values()
            if not region.settled and step - region.changed_step >= S_SETTLE
        ]
