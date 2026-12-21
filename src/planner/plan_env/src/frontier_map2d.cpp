/**
 * @file frontier_map2d.cpp
 * @brief Implementation of 2D frontier detection system for autonomous exploration
 *
 * This file provides the complete implementation of frontier detection algorithms
 * for autonomous robotic exploration. The system identifies boundaries between
 * known free space and unknown regions, performs intelligent clustering using
 * PCA-based subdivision, and provides visibility-based validation for efficient
 * exploration planning.
 *
 * @author Zager-Zhang
 */
#include <plan_env/frontier_map2d.h>
#include <algorithm>
#include <map>
#include <unordered_map>

namespace apexnav_planner {
FrontierMap2D::FrontierMap2D(const SDFMap2D::Ptr& sdf_map, ros::NodeHandle& nh)
{
  // Initialize core mapping infrastructure
  this->sdf_map_ = sdf_map;
  int voxel_num = sdf_map_->getVoxelNum();

  // Allocate and initialize frontier state flags for all grid cells
  frontier_flag_ = vector<char>(voxel_num, NONE);
  fill(frontier_flag_.begin(), frontier_flag_.end(), NONE);

  // Load exploration parameters from ROS parameter server
  nh.param("frontier/cluster_min", cluster_min_, -1);
  nh.param("frontier/cluster_size_xy", cluster_size_xy_, -1.0);
  nh.param("frontier/min_contain_unknown", min_contain_unknown_, 50);
  nh.param("frontier/min_view_finish_fraction", min_view_finish_fraction_, -1.0);

  // Initialize ray-casting system for visibility analysis
  raycaster_.reset(new RayCaster2D);
  resolution_ = sdf_map_->getResolution();
  Eigen::Vector2d origin, size;
  sdf_map_->getRegion(origin, size);
  raycaster_->setParams(resolution_, origin);

  // Setup perception utilities for sensor integration
  percep_utils_.reset(new PerceptionUtils2D(nh));

  next_id_ = 0;
}

void FrontierMap2D::searchFrontiers()
{
  // Clear previous candidate frontiers from current search iteration
  candidate_frontiers_.clear();

  // Determine spatial bounds of recently updated map regions
  Vector2d update_min, update_max;
  sdf_map_->getLocalUpdatedBox(update_min, update_max);

  // Removed frontiers hand their ids to the new frontiers detected in their place
  vector<Frontier2D> removed;
  vector<bool> removed_dormant;

  // Lambda function for efficient frontier removal and flag reset
  auto resetFlag = [&](list<Frontier2D>::iterator& iter, list<Frontier2D>& frontiers,
                       bool dormant) {
    Eigen::Vector2i idx;
    // Reset frontier flags for all cells in the frontier cluster
    for (auto cell : iter->cells_) {
      sdf_map_->posToIndex(cell, idx);
      frontier_flag_[toAdr(idx)] = NONE;
    }
    removed.push_back(std::move(*iter));
    removed_dormant.push_back(dormant);
    // Remove frontier from container and return updated iterator
    iter = frontiers.erase(iter);
  };

  // Process active frontiers: remove those in updated regions if changed
  for (auto iter = frontiers_.begin(); iter != frontiers_.end();) {
    if (haveOverlap(iter->box_min_, iter->box_max_, update_min, update_max) &&
        isFrontierChanged(*iter))
      resetFlag(iter, frontiers_, false);
    else
      ++iter;
  }

  // Process dormant frontiers: remove those in updated regions if changed
  for (auto iter = dormant_frontiers_.begin(); iter != dormant_frontiers_.end();) {
    if (haveOverlap(iter->box_min_, iter->box_max_, update_min, update_max) &&
        isFrontierChanged(*iter))
      resetFlag(iter, dormant_frontiers_, true);
    else
      ++iter;
  }

  // Search for new frontiers within slightly expanded updated region
  Vector2d search_min = update_min - Vector2d(1, 1);
  Vector2d search_max = update_max + Vector2d(1, 1);
  Vector2d box_min, box_max;
  sdf_map_->getMapBoundary(box_min, box_max);

  // Constrain search region to valid map boundaries
  for (int k = 0; k < 2; ++k) {
    search_min[k] = max(search_min[k], box_min[k]);
    search_max[k] = min(search_max[k], box_max[k]);
  }

  // Convert spatial bounds to grid indices for efficient iteration
  Eigen::Vector2i min_id, max_id;
  sdf_map_->posToIndex(search_min, min_id);
  sdf_map_->posToIndex(search_max, max_id);

  // Systematic grid scanning for frontier seed identification
  for (int x = min_id(0); x <= max_id(0); ++x)
    for (int y = min_id(1); y <= max_id(1); ++y) {
      Eigen::Vector2i cur(x, y);

      // Check for unprocessed cells that satisfy frontier conditions
      if (frontier_flag_[toAdr(cur)] == NONE && isSatisfyFrontier(cur)) {
        // Initiate region growing from identified frontier seed
        expandFrontier(cur);
      }
    }

  // Apply PCA-based subdivision to large frontier clusters
  splitLargeFrontiers(candidate_frontiers_);
  inheritFrontierIds(removed, removed_dormant);

  // Integrate newly discovered frontiers into active frontier set
  for (auto& tmp_ftr : candidate_frontiers_) frontiers_.insert(frontiers_.end(), tmp_ftr);
}

// A new frontier takes over the id of a removed one when they share at least half of the cells of
// the smaller; pairs are matched one to one, largest overlap first. A new frontier that takes over
// none gets the next id, so ids are never reused within an episode.
void FrontierMap2D::inheritFrontierIds(
    const vector<Frontier2D>& removed, const vector<bool>& removed_dormant)
{
  // Frontiers do not share cells: each cell address belongs to at most one removed frontier
  std::unordered_map<int, int> owner;
  Eigen::Vector2i idx;
  for (int i = 0; i < (int)removed.size(); ++i)
    for (auto& cell : removed[i].cells_) {
      sdf_map_->posToIndex(cell, idx);
      owner[toAdr(idx)] = i;
    }

  // Cells each new frontier shares with each removed one
  vector<std::map<int, int>> shared;
  for (auto& ftr : candidate_frontiers_) {
    std::map<int, int> counts;
    for (auto& cell : ftr.cells_) {
      sdf_map_->posToIndex(cell, idx);
      auto it = owner.find(toAdr(idx));
      if (it != owner.end())
        ++counts[it->second];
    }
    shared.push_back(counts);
  }

  struct Match {
    int cells, old_index, new_index;
  };
  vector<Match> matches;
  vector<Frontier2D*> candidates;
  for (auto& ftr : candidate_frontiers_) candidates.push_back(&ftr);
  for (int j = 0; j < (int)candidates.size(); ++j)
    for (auto& kv : shared[j]) {
      int smaller = std::min(candidates[j]->cells_.size(), removed[kv.first].cells_.size());
      if (2 * kv.second >= smaller)
        matches.push_back({ kv.second, kv.first, j });
    }
  std::sort(matches.begin(), matches.end(), [&](const Match& a, const Match& b) {
    if (a.cells != b.cells)
      return a.cells > b.cells;
    if (removed[a.old_index].id_ != removed[b.old_index].id_)
      return removed[a.old_index].id_ < removed[b.old_index].id_;
    return a.new_index < b.new_index;
  });

  vector<int> new_ids(candidates.size(), -1);
  vector<bool> taken(removed.size(), false);
  for (auto& m : matches) {
    if (new_ids[m.new_index] != -1 || taken[m.old_index])
      continue;
    new_ids[m.new_index] = removed[m.old_index].id_;
    taken[m.old_index] = true;
  }
  for (int j = 0; j < (int)candidates.size(); ++j)
    candidates[j]->id_ = new_ids[j] != -1 ? new_ids[j] : next_id_++;

  for (int i = 0; i < (int)removed.size(); ++i) {
    FrontierLineage lineage;
    lineage.old_id_ = removed[i].id_;
    lineage.old_dormant_ = removed_dormant[i];
    lineage.old_size_ = removed[i].cells_.size();
    lineage.inherited_ = taken[i];
    for (int j = 0; j < (int)candidates.size(); ++j) {
      auto it = shared[j].find(i);
      if (it != shared[j].end())
        lineage.overlaps_.push_back({ candidates[j]->id_, it->second });
    }
    lineage_.push_back(lineage);
  }
}

void FrontierMap2D::expandFrontier(const Eigen::Vector2i& first)
{
  // Initialize data structures for breadth-first region growing
  queue<Eigen::Vector2i> cell_queue;
  vector<Eigen::Vector2d> expanded;
  Vector2d pos;

  // Add seed cell to expansion queue and mark as active
  sdf_map_->indexToPos(first, pos);
  expanded.push_back(pos);
  cell_queue.push(first);
  frontier_flag_[toAdr(first)] = ACTIVE;

  // Execute breadth-first search for connected frontier region growing
  while (!cell_queue.empty()) {
    auto cur = cell_queue.front();
    cell_queue.pop();
    auto nbrs = allNeighbors(cur);

    // Examine all neighboring cells for potential cluster expansion
    for (auto nbr : nbrs) {
      int adr = toAdr(nbr);

      // Skip cells already processed or not satisfying frontier criteria
      if (frontier_flag_[adr] != NONE || !isSatisfyFrontier(nbr))
        continue;

      // Add qualified neighbor to expanding frontier cluster
      sdf_map_->indexToPos(nbr, pos);
      expanded.push_back(pos);
      cell_queue.push(nbr);
      frontier_flag_[adr] = ACTIVE;
    }
  }

  // Validate cluster size and create frontier object if meets minimum threshold
  if ((int)expanded.size() > cluster_min_) {
    Frontier2D frontier;
    frontier.cells_ = expanded;
    computeFrontierInfo(frontier);  // Calculate geometric properties and metadata
    candidate_frontiers_.push_back(frontier);
  }
  else {
    // Reset flags for clusters below minimum size threshold
    for (auto cell : expanded) {
      Vector2i cell_idx;
      sdf_map_->posToIndex(cell, cell_idx);
      frontier_flag_[toAdr(cell_idx)] = NONE;
    }
  }
}

/**
 * @brief Apply PCA-based subdivision to large frontier clusters for exploration optimization
 * @param frontiers Reference to frontier list for in-place modification
 */
void FrontierMap2D::splitLargeFrontiers(list<Frontier2D>& frontiers)
{
  list<Frontier2D> splits, tmps;

  // Process each frontier for potential horizontal subdivision
  for (auto it = frontiers.begin(); it != frontiers.end(); ++it) {
    // Attempt PCA-based horizontal splitting of current frontier
    if (splitHorizontally(*it, splits)) {
      // Integration subdivided fragments into temporary collection
      tmps.insert(tmps.end(), splits.begin(), splits.end());
      splits.clear();
    }
    else {
      // Retain original frontier if subdivision not beneficial
      tmps.push_back(*it);
    }
  }

  // Replace original frontier list with processed results
  frontiers = tmps;
}

bool FrontierMap2D::splitHorizontally(const Frontier2D& frontier, list<Frontier2D>& splits)
{
  auto mean = frontier.average_;  // Spatial centroid for PCA analysis
  bool need_split = false;

  // Check if any frontier cells exceed the spatial clustering threshold
  for (auto cell : frontier.cells_) {
    if ((cell - mean).norm() > cluster_size_xy_) {
      need_split = true;
      break;
    }
  }

  // Return early if frontier size is within acceptable bounds
  if (!need_split)
    return false;

  // Compute covariance matrix for Principal Component Analysis
  Eigen::Matrix2d cov;
  cov.setZero();
  for (auto cell : frontier.cells_) {
    Eigen::Vector2d diff = cell - mean;
    cov += diff * diff.transpose();  // Outer product for covariance computation
  }
  cov /= double(frontier.cells_.size());  // Normalize by sample count

  // Extract principal component eigenvector for optimal splitting direction
  Eigen::SelfAdjointEigenSolver<Eigen::Matrix2d> es(cov);
  Eigen::Vector2d first_pc = es.eigenvectors().col(1);  // Largest eigenvalue direction

  // Partition frontier cells along the primary principal component axis
  Frontier2D ftr1, ftr2;
  for (auto cell : frontier.cells_) {
    // Project cell displacement onto primary component for binary classification
    if ((cell - mean).dot(first_pc) >= 0)
      ftr1.cells_.push_back(cell);
    else
      ftr2.cells_.push_back(cell);
  }

  // Compute geometric properties for both frontier subdivisions
  computeFrontierInfo(ftr1);
  computeFrontierInfo(ftr2);

  // Recursively apply subdivision to first partition if still oversized
  list<Frontier2D> splits2;
  if (splitHorizontally(ftr1, splits2)) {
    splits.insert(splits.end(), splits2.begin(), splits2.end());
    splits2.clear();
  }
  else {
    splits.push_back(ftr1);
  }

  // Recursively apply subdivision to second partition if still oversized
  if (splitHorizontally(ftr2, splits2)) {
    splits.insert(splits.end(), splits2.begin(), splits2.end());
  }
  else {
    splits.push_back(ftr2);
  }

  return true;  // Successful subdivision completed
}

bool FrontierMap2D::dormantSeenFrontiers(Vector2d sensor_pos, double sensor_yaw)
{
  bool change_flag = false;

  // Configure perception utilities with current sensor pose
  percep_utils_->setPose(sensor_pos, sensor_yaw);

  // Evaluate all active frontiers for potential dormancy
  for (auto it = frontiers_.begin(); it != frontiers_.end();) {
    // Count connected unknown cells to validate frontier utility
    int cnt = countConnectUnknownGrids(it->average_);
    bool too_small = cnt < min_contain_unknown_;

    // Skip frontiers outside current sensor field of view
    if (!percep_utils_->insideFOV(it->average_)) {
      ++it;
      continue;
    }

    // Perform ray-casting visibility analysis from sensor to frontier
    bool visib = isVisible(sensor_pos, it->average_);

    // Move frontier to dormant state if visible or too small for exploration
    if (visib || too_small) {
      dormant_frontiers_.push_back(*it);

      // Update frontier flags to dormant state for all constituent cells
      for (auto cell : it->cells_) {
        Vector2i idx;
        sdf_map_->posToIndex(cell, idx);
        frontier_flag_[toAdr(idx)] = DORMANT;
      }
      // Remove frontier from active list and update tracking state
      it = frontiers_.erase(it);
      change_flag = true;
    }
    else {
      ++it;  // Continue to next frontier if no state change required
    }
  }
  return change_flag;
}

bool FrontierMap2D::isVisible(const Vector2d& sensor_pos, const Vector2d& point)
{
  // Trace the ray from the point back to the sensor, skipping the point's own cell
  raycaster_->input(point, sensor_pos);
  Vector2i idx;
  raycaster_->nextId(idx);
  while (raycaster_->nextId(idx)) {
    Vector2d pos;
    sdf_map_->indexToPos(idx, pos);

    // Skip immediate sensor vicinity to avoid self-occlusion
    if ((pos - sensor_pos).norm() < 0.1)
      break;

    // Check for obstacle blocking line of sight
    if (sdf_map_->getOccupancy(idx) == SDFMap2D::OCCUPIED)
      return false;
  }
  return true;
}

bool FrontierMap2D::isFrontierChanged(const Frontier2D& ft)
{
  // Check each cell in frontier cluster for continued boundary validity
  for (auto cell : ft.cells_) {
    Eigen::Vector2i idx;
    sdf_map_->posToIndex(cell, idx);

    // Return true if any cell no longer satisfies frontier criteria
    if (!isSatisfyFrontier(idx))
      return true;
  }
  return false;  // All cells maintain frontier boundary properties
}

void FrontierMap2D::computeFrontierInfo(Frontier2D& ftr)
{
  // Initialize centroid accumulator and bounding box with first cell
  ftr.average_.setZero();
  ftr.box_max_ = ftr.cells_.front();
  ftr.box_min_ = ftr.cells_.front();

  // Accumulate spatial properties across all frontier cells
  for (auto cell : ftr.cells_) {
    ftr.average_ += cell;  // Sum for centroid calculation

    // Update axis-aligned bounding box extrema
    for (int i = 0; i < 2; ++i) {
      ftr.box_min_[i] = min(ftr.box_min_[i], cell[i]);
      ftr.box_max_[i] = max(ftr.box_max_[i], cell[i]);
    }
  }

  // Compute final centroid as mean position of all cluster cells
  ftr.average_ /= double(ftr.cells_.size());
}

bool FrontierMap2D::isAnyFrontierChanged()
{
  // Get spatial bounds of recently updated map regions
  Vector2d update_min, update_max;
  sdf_map_->getLocalUpdatedBox(update_min, update_max);

  // Lambda function for frontier change evaluation with threshold-based detection
  auto checkChanges = [&](const list<Frontier2D>& frontiers) {
    for (auto ftr : frontiers) {
      // Skip frontiers outside updated region to optimize computation
      if (!haveOverlap(ftr.box_min_, ftr.box_max_, update_min, update_max))
        continue;

      // Calculate change threshold based on frontier size and configuration
      const int change_thresh = min_view_finish_fraction_ * ftr.cells_.size();
      int change_num = 0;

      // Count cells that no longer satisfy frontier boundary criteria
      for (auto cell : ftr.cells_) {
        Eigen::Vector2i idx;
        sdf_map_->posToIndex(cell, idx);

        // Increment counter and check threshold for early termination
        if (!isSatisfyFrontier(idx) && ++change_num >= change_thresh)
          return true;  // Significant changes detected
      }
    }
    return false;  // No significant changes found
  };

  if (checkChanges(frontiers_) || checkChanges(dormant_frontiers_))
    return true;
  return false;
}

int FrontierMap2D::countConnectUnknownGrids(const Eigen::Vector2d& pos)
{
  int unknown_threshold = min_contain_unknown_;

  // Initialize data structures for breadth-first connectivity search
  queue<Eigen::Vector2i> cell_queue;
  Vector2i idx;
  int cnt = 0;

  // Convert position to grid index and initialize search
  sdf_map_->posToIndex(pos, idx);
  cell_queue.push(idx);
  std::unordered_map<int, char> flag_visited;
  flag_visited[toAdr(idx)] = 1;
  cnt++;

  // Execute breadth-first search for connected unknown region analysis
  while (!cell_queue.empty()) {
    auto cur = cell_queue.front();
    cell_queue.pop();
    auto nbrs = allNeighbors(cur);

    // Examine all neighboring cells for unknown connectivity
    for (auto nbr : nbrs) {
      int adr = toAdr(nbr);

      // Skip cells not in unknown occupancy state or already visited
      if (sdf_map_->getOccupancy(nbr) != SDFMap2D::UNKNOWN || flag_visited.count(adr) ||
          sdf_map_->getInflateOccupancy(nbr))
        continue;

      // Add unvisited unknown cell to connectivity analysis
      cnt++;
      flag_visited[adr] = 1;
      Vector2d pos;
      sdf_map_->indexToPos(nbr, pos);
      cell_queue.push(nbr);
    }

    // Early termination if sufficient unknown cells identified
    if (cnt >= unknown_threshold)
      break;
  }
  return cnt;
}

vector<int> FrontierMap2D::setForceDormantFrontier(const Vector2d& frontier_center)
{
  // Initialize data structures for region growing around specified center
  queue<Eigen::Vector2i> cell_queue;
  vector<Eigen::Vector2d> expanded;
  Vector2i idx;

  // Convert center position to grid index and mark as force dormant
  sdf_map_->posToIndex(frontier_center, idx);
  expanded.push_back(frontier_center);
  cell_queue.push(idx);
  frontier_flag_[toAdr(idx)] = FORCE_DORMANT;

  // Execute breadth-first search for connected frontier region identification
  while (!cell_queue.empty()) {
    auto cur = cell_queue.front();
    cell_queue.pop();
    auto nbrs = allNeighbors(cur);

    // Examine neighbors for active or dormant frontier cells
    for (auto nbr : nbrs) {
      int adr = toAdr(nbr);

      // Only process cells that are currently active or dormant frontiers
      if (frontier_flag_[adr] != ACTIVE && frontier_flag_[adr] != DORMANT)
        continue;

      // Add frontier cell to force dormant region
      Vector2d pos;
      sdf_map_->indexToPos(nbr, pos);
      expanded.push_back(pos);
      cell_queue.push(nbr);
      frontier_flag_[adr] = FORCE_DORMANT;
    }
  }

  // Remove force dormant frontiers from active frontier list
  vector<int> removed;
  for (auto it = frontiers_.begin(); it != frontiers_.end();) {
    Vector2i avg_idx;
    sdf_map_->posToIndex(it->average_, avg_idx);
    if (frontier_flag_[toAdr(avg_idx)] == FORCE_DORMANT) {
      removed.push_back(it->id_);
      it = frontiers_.erase(it);
    }
    else {
      ++it;
    }
  }

  // Remove force dormant frontiers from dormant frontier list
  for (auto it = dormant_frontiers_.begin(); it != dormant_frontiers_.end();) {
    Vector2i avg_idx;
    sdf_map_->posToIndex(it->average_, avg_idx);
    if (frontier_flag_[toAdr(avg_idx)] == FORCE_DORMANT) {
      removed.push_back(it->id_);
      it = dormant_frontiers_.erase(it);
    }
    else {
      ++it;
    }
  }
  return removed;
}

void FrontierMap2D::getFrontiers(
    vector<vector<Eigen::Vector2d>>& clusters, vector<Vector2d>& averages)
{
  clusters.clear();
  averages.clear();

  // Extract cluster data from all active frontiers
  for (auto frontier : frontiers_) {
    clusters.push_back(frontier.cells_);
    averages.push_back(frontier.average_);
  }
}

void FrontierMap2D::getDormantFrontiers(
    vector<vector<Eigen::Vector2d>>& clusters, vector<Vector2d>& averages)
{
  clusters.clear();
  averages.clear();
  for (auto frontier : dormant_frontiers_) {
    clusters.push_back(frontier.cells_);
    averages.push_back(frontier.average_);
  }
}

void FrontierMap2D::getFrontierIds(vector<int>& ids, vector<int>& dormant_ids)
{
  ids.clear();
  dormant_ids.clear();
  for (auto& frontier : frontiers_) ids.push_back(frontier.id_);
  for (auto& frontier : dormant_frontiers_) dormant_ids.push_back(frontier.id_);
}

void FrontierMap2D::takeLineage(vector<FrontierLineage>& lineage)
{
  lineage.swap(lineage_);
  lineage_.clear();
}

void FrontierMap2D::getFrontierBoxes(vector<pair<Eigen::Vector2d, Eigen::Vector2d>>& boxes)
{
  boxes.clear();
  for (auto frontier : frontiers_) {
    Vector2d center = (frontier.box_max_ + frontier.box_min_) * 0.5;
    Vector2d scale = frontier.box_max_ - frontier.box_min_;
    boxes.push_back(make_pair(center, scale));
  }
}

bool FrontierMap2D::isSatisfyFrontier(const Eigen::Vector2i& idx)
{
  if (sdf_map_->getInflateOccupancy(idx))
    return false;
  // if (sdf_map_->isInMap(idx) && knownFree(idx) && isNeighborUnknown(idx))
  if (sdf_map_->isInMap(idx) && knownUnknown(idx) && isNeighborFree(idx))
    return true;
  return false;
}

}  // namespace apexnav_planner