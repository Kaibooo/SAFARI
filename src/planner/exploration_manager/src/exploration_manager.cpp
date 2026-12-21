/**
 * @file exploration_manager.cpp
 * @brief Implementation of exploration manager for autonomous semantic navigation
 * @author Zager-Zhang
 *
 * This file implements the ExplorationManager class that handles various
 * exploration strategies including distance-based, semantic-based, hybrid,
 * and TSP-optimized frontier selection for autonomous robot exploration.
 */

#include <exploration_manager/exploration_manager.h>
#include <exploration_manager/exploration_data.h>
#include <lkh_mtsp_solver/SolveMTSP.h>
#include <plan_env/map_ros.h>
#include <path_searching/kino_astar.h>
#include <trajectory_manager/optimizer.h>

#include <algorithm>
#include <sstream>

using namespace Eigen;

namespace apexnav_planner {

ExplorationManager::~ExplorationManager() = default;

void ExplorationManager::initialize(ros::NodeHandle& nh)
{
  // Initialize SDF map and get object map reference
  sdf_map_.reset(new SDFMap2D);
  sdf_map_->initMap(nh);
  object_map2d_ = sdf_map_->object_map2d_;
  last_over_depth_object_cloud_.reset(new pcl::PointCloud<pcl::PointXYZ>);

  // Initialize frontier map and path finder
  frontier_map2d_.reset(new FrontierMap2D(sdf_map_, nh));
  path_finder_.reset(new Astar2D);
  path_finder_->init(nh, sdf_map_);

  // Initialize exploration data and parameter containers
  ed_.reset(new ExplorationData);
  ep_.reset(new ExplorationParam);

  // Load exploration parameters from ROS parameter server
  nh.param("exploration/policy", ep_->policy_mode_, 0);
  nh.param("exploration/sigma_threshold", ep_->sigma_threshold_, 0.030);
  nh.param("exploration/max_to_mean_threshold", ep_->max_to_mean_threshold_, 1.2);
  nh.param("exploration/max_to_mean_percentage", ep_->max_to_mean_percentage_, 0.95);
  nh.param("exploration/tsp_dir", ep_->tsp_dir_, string("null"));

  // Get map parameters for ray casting initialization
  double resolution = sdf_map_->getResolution();
  Eigen::Vector2d origin, size;
  sdf_map_->getRegion(origin, size);

  // Initialize ray caster for collision checking and TSP service client
  ray_caster2d_.reset(new RayCaster2D);
  ray_caster2d_->setParams(resolution, origin);
  tsp_client_ = nh.serviceClient<lkh_mtsp_solver::SolveMTSP>("/solve_tsp", true);

  // Initialize KinoAstar and GCopter for real-world trajectory planning
  kinoastar_.reset(new KinoAstar(nh, sdf_map_));
  kinoastar_->init();
  
  Config gcopter_config(nh);
  gcopter_.reset(new Gcopter(gcopter_config, nh, sdf_map_, kinoastar_));
  
  ROS_INFO("[ExplorationManager] KinoAstar and GCopter initialized for real-world mode");
}

int ExplorationManager::planNextBestPoint(const Vector3d& pos, const double& yaw)
{
  Vector2d pos2d = Vector2d(pos(0), pos(1));
  ros::Time t1 = ros::Time::now();
  auto t2 = t1;

  // Clear previous planning results
  ed_->tsp_tour_.clear();
  ed_->next_best_path_.clear();
  ed_->next_frontier_id_ = -1;
  safari_.exhaustion_running = false;
  safari_.masks_restored = false;
  vector<pcl::shared_ptr<pcl::PointCloud<pcl::PointXYZ>>> object_clouds;
  sdf_map_->object_map2d_->getTopConfidenceObjectCloud(object_clouds);

  // ==================== Navigation Mode: High-Confidence Objects ====================
  if (!object_clouds.empty()) {
    ROS_WARN("[Navigation Mode] Get object_cloud num = %ld", object_clouds.size());

    // Try to find path to each detected object in order of confidence
    for (auto object_cloud : object_clouds) {
      if (searchObjectPath(pos, object_cloud, ed_->next_pos_, ed_->next_best_path_))
        return SEARCH_BEST_OBJECT;
    }
  }

  // ==================== Navigation Mode: Over-Depth Objects ====================
  if (!object_map2d_->over_depth_object_cloud_->points.empty()) {
    ROS_WARN("[Navigation Mode (Over Depth)] Get over depth object cloud");
    if (searchObjectPath(
            pos, object_map2d_->over_depth_object_cloud_, ed_->next_pos_, ed_->next_best_path_))
      return SEARCH_OVER_DEPTH_OBJECT;
  }

  // ==================== Exploration Mode: Frontier-Based Planning ====================
  sdf_map_->object_map2d_->getTopConfidenceObjectCloud(object_clouds, false);
  pcl::shared_ptr<pcl::PointCloud<pcl::PointXYZ>> top_object_cloud(
      new pcl::PointCloud<pcl::PointXYZ>);
  if (object_clouds.size() >= 1)
    top_object_cloud = object_clouds[0];

  // Reachable active frontiers, ranked once for SAFARI and the hybrid policy
  rankFrontiers(pos2d);

  // SAFARI: a re-observe viewpoint, else the committed frontier, else
  // the base policy over the unmasked frontiers
  if (safari_.task == SafariState::REOBSERVE) {
    std::string end_reason;
    if (planViewpoint(pos2d, yaw, safari_.viewpoint, end_reason))
      return SEARCH_VIEWPOINT;
    endTask(end_reason);
  }

  Eigen::Vector2d next_best_pos;
  std::vector<Eigen::Vector2d> next_best_path;
  if (safari_.task == SafariState::COMMIT) {
    for (auto& frontier : ranked_frontiers_) {
      if (frontier.id != safari_.commit_id)
        continue;
      next_best_pos = frontier.position;
      next_best_path = frontier.path;
    }
    if (next_best_path.empty())
      endTask("no_path");
  }
  if (next_best_path.empty())
    exploreUnmasked(pos2d, next_best_pos, next_best_path);

  // Handle case when no passable frontiers are found
  if (next_best_path.empty()) {
    ROS_WARN("Maybe no passable frontier.");

    // Try suspicious objects as backup
    if (!top_object_cloud->points.empty() &&
        searchObjectPath(pos, top_object_cloud, ed_->next_pos_, ed_->next_best_path_))
      return SEARCH_SUSPICIOUS_OBJECT;

    // SAFARI: all frontiers, masked ones included, are exhausted; re-observe the exhaustion
    // viewpoints before falling back to the dormant frontiers
    if (planExhaustion(pos2d, yaw))
      return SEARCH_VIEWPOINT;

    // Try dormant frontiers as last resort
    chooseExplorationPolicy(pos2d, ed_->dormant_frontier_averages_, next_best_pos, next_best_path);

    // Extreme search mode when all normal options fail
    if (next_best_path.empty()) {
      ROS_ERROR("search exterme case!!!");

      // Try extreme object search with relaxed constraints
      for (auto object_cloud : object_clouds) {
        if (!object_cloud->points.empty() &&
            searchObjectPathExtreme(pos, object_cloud, ed_->next_pos_, ed_->next_best_path_))
          return SEARCH_EXTREME;
      }

      // Include lower confidence objects in extreme search
      sdf_map_->object_map2d_->getTopConfidenceObjectCloud(object_clouds, false, true);
      for (auto object_cloud : object_clouds) {
        if (!object_cloud->points.empty() &&
            searchObjectPathExtreme(pos, object_cloud, ed_->next_pos_, ed_->next_best_path_))
          return SEARCH_EXTREME;
      }

      // Try cached over-depth objects as final option
      if (!object_map2d_->over_depth_object_cloud_->points.empty())
        last_over_depth_object_cloud_ = object_map2d_->over_depth_object_cloud_;

      if (!last_over_depth_object_cloud_->points.empty() &&
          searchObjectPathExtreme(
              pos, last_over_depth_object_cloud_, ed_->next_pos_, ed_->next_best_path_)) {
        return SEARCH_EXTREME;
      }
    }

    // Final error handling when no valid targets exist
    if (next_best_path.empty()) {
      if (ed_->frontiers_.empty()) {
        ROS_ERROR("No coverable frontier!!");
        return NO_COVERABLE_FRONTIER;
      }
      else {
        ROS_ERROR("No passable frontier!!");
        return NO_PASSABLE_FRONTIER;
      }
    }
  }

  // Store successful planning results
  ed_->next_pos_ = next_best_pos;
  ed_->next_best_path_ = next_best_path;
  ed_->next_frontier_id_ = frontierIdAt(next_best_pos);

  // Performance monitoring
  double total_time = (ros::Time::now() - t2).toSec();
  ROS_ERROR_COND(total_time > 0.25, "[Plan NBV] Total time %.2lf s too long!!!", total_time);

  return EXPLORATION;
}

// Run the base policy over the active frontiers that no region masks. Once none of them is
// reachable, the masked ones return to the candidates
void ExplorationManager::exploreUnmasked(
    const Vector2d& cur_pos, Vector2d& next_best_pos, vector<Vector2d>& next_best_path)
{
  std::set<int> masked;
  maskedFrontierIds(masked);
  if (masked.empty()) {
    chooseExplorationPolicy(
        cur_pos, ed_->frontier_averages_, next_best_pos, next_best_path, &ranked_frontiers_);
    return;
  }

  vector<Vector2d> unmasked;
  for (int i = 0; i < (int)ed_->frontier_averages_.size(); ++i)
    if (!masked.count(ed_->frontier_ids_[i]))
      unmasked.push_back(ed_->frontier_averages_[i]);
  vector<SemanticFrontier> unmasked_ranked;
  for (auto& frontier : ranked_frontiers_)
    if (!masked.count(frontier.id))
      unmasked_ranked.push_back(frontier);
  chooseExplorationPolicy(cur_pos, unmasked, next_best_pos, next_best_path, &unmasked_ranked);
  if (!next_best_path.empty())
    return;

  std::ostringstream fields;
  fields << ",\"masked\":" << masked.size() << ",\"unmasked\":" << unmasked.size();
  safari_.masks_restored = true;
  safariLog("mask_restored", fields.str());
  chooseExplorationPolicy(
      cur_pos, ed_->frontier_averages_, next_best_pos, next_best_path, &ranked_frontiers_);
}

// Head to a viewpoint (x, y, yaw), then turn to its yaw (ExplorationFSM::callActionPlanner). False
// once it is reached or cannot be reached, with the reason.
bool ExplorationManager::planViewpoint(
    const Vector2d& cur_pos, double yaw, const Vector3d& viewpoint, std::string& end_reason)
{
  Vector2d target = viewpoint.head<2>();
  double yaw_diff = viewpoint(2) - yaw;
  while (yaw_diff < -M_PI) yaw_diff += 2 * M_PI;
  while (yaw_diff > M_PI) yaw_diff -= 2 * M_PI;

  if ((cur_pos - target).norm() <= ViewpointConstants::REACH_DISTANCE) {
    if (fabs(yaw_diff) <= ViewpointConstants::YAW_TOLERANCE) {
      end_reason = "reached";
      return false;
    }
    ed_->next_pos_ = target;
    ed_->next_best_path_ = { cur_pos, target };
    return true;
  }

  path_finder_->reset();
  if (path_finder_->astarSearch(cur_pos, target, 0.2, AstarBudget::OBJECT) != Astar2D::REACH_END) {
    end_reason = "no_path";
    return false;
  }
  ed_->next_pos_ = target;
  ed_->next_best_path_ = path_finder_->getPath();
  return true;
}

// Re-observe the exhaustion viewpoints in order: each one is used up once reached or found
// unreachable, and the next one follows in the same round. False when none is left. A viewpoint
// interrupted by a target or by new frontiers stays first.
bool ExplorationManager::planExhaustion(const Vector2d& cur_pos, double yaw)
{
  std::string end_reason;
  while (!safari_.exhaustion.empty()) {
    const Vector3d& viewpoint = safari_.exhaustion.front();
    std::ostringstream fields;
    fields << ",\"viewpoint\":[" << viewpoint(0) << "," << viewpoint(1) << "," << viewpoint(2)
           << "],\"left\":" << safari_.exhaustion.size();
    if (safari_.exhaustion_step < 0) {
      safari_.exhaustion_step = safari_.step;
      safariLog("exhaustion_start", fields.str());
    }
    if (planViewpoint(cur_pos, yaw, viewpoint, end_reason)) {
      safari_.exhaustion_running = true;
      return true;
    }
    fields << ",\"since\":" << safari_.exhaustion_step << ",\"reason\":\"" << end_reason << "\"";
    safariLog("exhaustion_end", fields.str());
    safari_.exhaustion.pop_front();
    safari_.exhaustion_step = -1;
  }
  return false;
}

// All reachable active frontiers with their ids and line of sight from the agent, ranked as the
// hybrid policy ranks them: value descending, then path length ascending
void ExplorationManager::rankFrontiers(const Vector2d& cur_pos)
{
  getSortedSemanticFrontiers(cur_pos, ed_->frontier_averages_, ranked_frontiers_, &ed_->frontier_ids_);
  for (auto& frontier : ranked_frontiers_)
    frontier.visible = frontier_map2d_->isVisible(cur_pos, frontier.position);
  ranked_step_ = safari_.step;
}

// Called once per planning round after the frontiers are updated: carry the masks over to the
// frontiers detected in place of masked ones, and end a commitment whose
// frontier is no longer active. Logs the round's frontier ids and lineage.
void ExplorationManager::updateSafariFrontiers(int step)
{
  safari_.step = step;
  vector<FrontierLineage> lineage;
  frontier_map2d_->takeLineage(lineage);

  std::ostringstream lin, carried;
  for (auto& l : lineage) {
    lin << (lin.tellp() > 0 ? "," : "") << "[" << l.old_id_ << "," << l.old_dormant_ << ","
        << l.old_size_ << "," << l.inherited_ << ",[";
    for (int k = 0; k < (int)l.overlaps_.size(); ++k)
      lin << (k ? "," : "") << "[" << l.overlaps_[k].first << "," << l.overlaps_[k].second << "]";
    lin << "]]";
  }

  // The lineage is that of one frontier search. Its old ids are those masked before the search and
  // its new ids those after it, and a new frontier may carry the id of another removed one: decide
  // on the masks as they were before the search, not on the ids added while going through it.
  for (auto& region : safari_.region_masks) {
    const std::set<int> masked_before = region.second;
    for (auto& l : lineage) {
      if (!masked_before.count(l.old_id_))
        continue;
      carried << (carried.tellp() > 0 ? "," : "") << "[" << region.first << "," << l.old_id_ << ",[";
      for (int k = 0; k < (int)l.overlaps_.size(); ++k) {
        region.second.insert(l.overlaps_[k].first);
        carried << (k ? "," : "") << l.overlaps_[k].first;
      }
      carried << "]]";
    }
  }

  // Masks of frontiers that are gone, neither active nor dormant, have no effect
  std::set<int> alive(ed_->frontier_ids_.begin(), ed_->frontier_ids_.end());
  alive.insert(ed_->dormant_frontier_ids_.begin(), ed_->dormant_frontier_ids_.end());
  for (auto region = safari_.region_masks.begin(); region != safari_.region_masks.end();) {
    for (auto id = region->second.begin(); id != region->second.end();)
      id = alive.count(*id) ? std::next(id) : region->second.erase(id);
    region = region->second.empty() ? safari_.region_masks.erase(region) : std::next(region);
  }

  if (safari_.task == SafariState::COMMIT &&
      std::find(ed_->frontier_ids_.begin(), ed_->frontier_ids_.end(), safari_.commit_id) ==
          ed_->frontier_ids_.end()) {
    bool dormant = std::find(ed_->dormant_frontier_ids_.begin(), ed_->dormant_frontier_ids_.end(),
                       safari_.commit_id) != ed_->dormant_frontier_ids_.end();
    endTask(dormant ? "dormant" : "vanished");
  }

  auto join = [](const vector<int>& ids) {
    std::ostringstream out;
    for (int k = 0; k < (int)ids.size(); ++k) out << (k ? "," : "") << ids[k];
    return out.str();
  };
  std::ostringstream fields;
  fields << ",\"active\":[" << join(ed_->frontier_ids_) << "],\"dormant\":["
         << join(ed_->dormant_frontier_ids_) << "],\"lineage\":[" << lin.str()
         << "],\"mask_carried\":[" << carried.str() << "]";
  safariLog("frontiers", fields.str());
}

// Apply a decision for the round `step` (the next one): replace the region's mask set, and replace
// the commitment or re-observe task with the decision's. A decision
// commits or re-observes, not both, and a re-observe decision masks nothing. With keep_task it
// replaces the region's mask set and nothing else: the task and the round it was set in stay, and
// the round is not forced to replan (a region that ended gives its masks back without disturbing
// the commitment or re-observation under way). Such a decision carries no task of its own.
bool ExplorationManager::applyDecision(int step, int region_id, const vector<int>& mask_ids,
    int commit_id, bool reobserve, const Vector3d& viewpoint, bool keep_task)
{
  if (reobserve && (commit_id >= 0 || !mask_ids.empty()))
    return false;
  if (keep_task && (commit_id >= 0 || reobserve))
    return false;

  safari_.step = step;  // the log lines below belong to that round
  if (!keep_task && safari_.task != SafariState::NONE)
    endTask("replaced");
  std::ostringstream fields;
  fields << ",\"region\":" << region_id << ",\"masks\":[";
  for (int k = 0; k < (int)mask_ids.size(); ++k) fields << (k ? "," : "") << mask_ids[k];
  fields << "],\"commit\":" << commit_id << ",\"reobserve\":" << reobserve << ",\"viewpoint\":["
         << viewpoint(0) << "," << viewpoint(1) << "," << viewpoint(2)
         << "],\"keep_task\":" << keep_task;
  safariLog("decision", fields.str());

  if (region_id >= 0) {
    if (mask_ids.empty())
      safari_.region_masks.erase(region_id);
    else
      safari_.region_masks[region_id] = std::set<int>(mask_ids.begin(), mask_ids.end());
  }
  if (keep_task)
    return true;

  if (reobserve) {
    safari_.task = SafariState::REOBSERVE;
    safari_.viewpoint = viewpoint;
  }
  else if (commit_id >= 0) {
    safari_.task = SafariState::COMMIT;
    safari_.commit_id = commit_id;
  }
  safari_.task_step = step;
  safari_.replan = true;
  return true;
}

// Replace the exhaustion viewpoints for the round `step` (the next one). They are only held: the
// task and the plan stay, so the round may keep last round's path.
void ExplorationManager::setExhaustion(int step, const vector<Vector3d>& viewpoints)
{
  safari_.step = step;  // the log lines below belong to that round
  if (safari_.exhaustion_step >= 0)
    safariLog("exhaustion_end", ",\"since\":" + std::to_string(safari_.exhaustion_step) +
                                    ",\"reason\":\"replaced\"");
  std::ostringstream fields;
  fields << ",\"viewpoints\":[";
  for (int k = 0; k < (int)viewpoints.size(); ++k)
    fields << (k ? "," : "") << "[" << viewpoints[k](0) << "," << viewpoints[k](1) << ","
           << viewpoints[k](2) << "]";
  fields << "]";
  safariLog("exhaustion", fields.str());
  safari_.exhaustion.assign(viewpoints.begin(), viewpoints.end());
  safari_.exhaustion_step = -1;
}

void ExplorationManager::endTask(const std::string& reason)
{
  static const char* names[] = { "none", "commit", "reobserve" };
  std::ostringstream fields;
  fields << ",\"task\":\"" << names[safari_.task] << "\",\"commit\":" << safari_.commit_id
         << ",\"since\":" << safari_.task_step << ",\"reason\":\"" << reason << "\"";
  safariLog("task_end", fields.str());
  safari_.task = SafariState::NONE;
  safari_.commit_id = -1;
  safari_.task_step = -1;
  safari_.replan = true;
}

// After FrontierMap2D::setForceDormantFrontier in this round: the frontiers it removed leave this
// round's lists, and a commitment to one of them ends
void ExplorationManager::dropFrontiers(const vector<int>& removed, const std::string& reason)
{
  frontier_map2d_->getFrontiers(ed_->frontiers_, ed_->frontier_averages_);
  frontier_map2d_->getDormantFrontiers(ed_->dormant_frontiers_, ed_->dormant_frontier_averages_);
  frontier_map2d_->getFrontierIds(ed_->frontier_ids_, ed_->dormant_frontier_ids_);
  std::set<int> gone(removed.begin(), removed.end());
  ranked_frontiers_.erase(std::remove_if(ranked_frontiers_.begin(), ranked_frontiers_.end(),
                              [&](const SemanticFrontier& f) { return gone.count(f.id) > 0; }),
      ranked_frontiers_.end());

  std::ostringstream fields;
  fields << ",\"reason\":\"" << reason << "\",\"removed\":[";
  for (int k = 0; k < (int)removed.size(); ++k) fields << (k ? "," : "") << removed[k];
  fields << "]";
  safariLog("force_dormant", fields.str());
  if (safari_.task == SafariState::COMMIT && gone.count(safari_.commit_id))
    endTask(reason);
}

// Whether an exploration round may keep heading to the frontier of the last round instead of the
// one it just chose (path stability, ExplorationFSM::callActionPlanner): only to the committed
// frontier while a commitment holds, and to a masked frontier only while the masked ones are
// restored. Frontiers are re-detected and masks carried over in rounds the stability heuristic
// takes for unchanged, so the frontier kept may have become masked since it was chosen.
bool ExplorationManager::canKeepTarget(int frontier_id)
{
  if (safari_.task == SafariState::COMMIT)
    return frontier_id == safari_.commit_id;
  if (safari_.masks_restored)
    return true;
  std::set<int> masked;
  maskedFrontierIds(masked);
  return !masked.count(frontier_id);
}

// Active frontiers masked by any region
void ExplorationManager::maskedFrontierIds(std::set<int>& masked)
{
  masked.clear();
  for (auto id : ed_->frontier_ids_)
    for (auto& region : safari_.region_masks)
      if (region.second.count(id))
        masked.insert(id);
}

// Id of the active, else dormant, frontier whose centroid is at pos in this round; -1 if none
int ExplorationManager::frontierIdAt(const Vector2d& pos)
{
  for (int i = 0; i < (int)ed_->frontier_averages_.size(); ++i)
    if ((ed_->frontier_averages_[i] - pos).norm() < 1e-6)
      return ed_->frontier_ids_[i];
  for (int i = 0; i < (int)ed_->dormant_frontier_averages_.size(); ++i)
    if ((ed_->dormant_frontier_averages_[i] - pos).norm() < 1e-6)
      return ed_->dormant_frontier_ids_[i];
  return -1;
}

// One line per SAFARI event on stdout (planner.log)
void ExplorationManager::safariLog(const std::string& event, const std::string& fields)
{
  std::cout << "[SAFARI] {\"event\":\"" << event << "\",\"step\":" << safari_.step << fields
            << "}" << std::endl;
}

void ExplorationManager::chooseExplorationPolicy(Vector2d cur_pos, vector<Vector2d> frontiers,
    Vector2d& next_best_pos, vector<Vector2d>& next_best_path,
    const vector<SemanticFrontier>* sorted)
{
  switch (ep_->policy_mode_) {
    case ExplorationParam::DISTANCE:
      ROS_WARN("[Exploration Mode] Find Closest Frontier");
      findClosestFrontierPolicy(cur_pos, frontiers, next_best_pos, next_best_path);
      break;

    case ExplorationParam::SEMANTIC:
      ROS_WARN("[Exploration Mode] Find Highest Semantic Value Frontier");
      findHighestSemanticsFrontierPolicy(cur_pos, frontiers, next_best_pos, next_best_path);
      break;

    case ExplorationParam::HYBRID:
      ROS_WARN("[Exploration Mode] Working on Hybrid Mode");
      hybridExplorePolicy(cur_pos, frontiers, next_best_pos, next_best_path, sorted);
      break;

    case ExplorationParam::TSP_DIST:
      ROS_WARN("[Exploration Mode] Working on TSP Distance Mode");
      findTSPTourPolicy(cur_pos, frontiers, next_best_pos, next_best_path);
      break;

    default:
      ROS_WARN("[Exploration Mode] Unknown Mode");
      break;
  }
}

// sorted: the frontiers already ranked by getSortedSemanticFrontiers, if they were
void ExplorationManager::hybridExplorePolicy(Vector2d cur_pos, vector<Vector2d> frontiers,
    Vector2d& next_best_pos, vector<Vector2d>& next_best_path,
    const vector<SemanticFrontier>* sorted)
{
  double std_dev_threshold = ep_->sigma_threshold_;
  double max_to_mean_threshold = ep_->max_to_mean_threshold_;
  vector<SemanticFrontier> sem_frontiers;
  if (sorted)
    sem_frontiers = *sorted;
  else
    getSortedSemanticFrontiers(cur_pos, frontiers, sem_frontiers);
  if (sem_frontiers.empty())
    return;

  double std_dev, max_to_mean, mean;
  calcSemanticFrontierInfo(sem_frontiers, std_dev, max_to_mean, mean);

  // Decide between exploitation and exploration based on semantic statistics
  if (std_dev > std_dev_threshold && max_to_mean > max_to_mean_threshold) {
    ROS_WARN("Exploit the semantic value (TSP)!!");
    vector<Vector2d> high_sem_frontiers;

    // Select high-value frontiers for TSP optimization
    for (auto sem_frontier : sem_frontiers) {
      double auto_max_to_mean_threshold =
          max(max_to_mean_threshold, ep_->max_to_mean_percentage_ * max_to_mean);
      if (sem_frontier.semantic_value / mean < auto_max_to_mean_threshold)
        break;
      high_sem_frontiers.push_back(sem_frontier.position);
    }
    findTSPTourPolicy(cur_pos, high_sem_frontiers, next_best_pos, next_best_path);
  }
  else {
    ROS_WARN("Explore the environment (Closest)!!");
    findClosestFrontierPolicy(cur_pos, frontiers, next_best_pos, next_best_path);
  }
}

void ExplorationManager::findHighestSemanticsFrontierPolicy(Vector2d cur_pos,
    vector<Vector2d> frontiers, Vector2d& next_best_pos, vector<Vector2d>& next_best_path)
{
  next_best_path.clear();

  // Container for frontier-value pairs for sorting
  vector<pair<Vector2d, double>> frontier_values;

  // Compute semantic value for each frontier
  for (auto frontier : frontiers) {
    Vector2i idx;
    sdf_map_->posToIndex(frontier, idx);
    auto nbrs = allNeighbors(idx, 2);  // 5x5 neighborhood

    // Find maximum semantic value in local neighborhood
    double value = sdf_map_->value_map_->getValue(idx);
    for (auto nbr : nbrs) {
      if (!sdf_map_->isInMap(nbr))
        continue;
      value = max(value, sdf_map_->value_map_->getValue(nbr));
    }

    frontier_values.emplace_back(frontier, value);
  }

  // Sort by semantic value (descending), then by distance (ascending)
  auto compareFrontiers = [&cur_pos](
                              const pair<Vector2d, double>& a, const pair<Vector2d, double>& b) {
    if (fabs(a.second - b.second) > 1e-5) {
      return a.second > b.second;  // Higher semantic value first
    }
    else {
      double dist_a = (a.first - cur_pos).norm();
      double dist_b = (b.first - cur_pos).norm();
      return dist_a < dist_b;  // Closer distance first for tie-breaking
    }
  };

  std::sort(frontier_values.begin(), frontier_values.end(), compareFrontiers);

  // Update frontier list with sorted order
  frontiers.clear();
  for (const auto& fv : frontier_values) {
    frontiers.push_back(fv.first);
  }

  // Select first reachable frontier from sorted list
  for (int i = 0; i < (int)frontiers.size(); i++) {
    std::vector<Eigen::Vector2d> tmp_path;
    Eigen::Vector2d tmp_pos;
    if (!searchFrontierPath(cur_pos, frontiers[i], tmp_pos, tmp_path))
      continue;
    next_best_pos = tmp_pos;
    next_best_path = tmp_path;
    break;
  }
}

void ExplorationManager::findClosestFrontierPolicy(Vector2d cur_pos, vector<Vector2d> frontiers,
    Vector2d& next_best_pos, vector<Vector2d>& next_best_path)
{
  next_best_path.clear();

  // Sort frontiers by Euclidean distance for efficient processing
  std::sort(frontiers.begin(), frontiers.end(), [&cur_pos](const Vector2d& a, const Vector2d& b) {
    return (a - cur_pos).norm() < (b - cur_pos).norm();
  });

  double min_len = std::numeric_limits<double>::max();

  // Find the frontier with shortest actual path length
  for (int i = 0; i < (int)frontiers.size(); i++) {
    // Skip if Euclidean distance already exceeds best path length
    if ((frontiers[i] - cur_pos).norm() >= min_len)
      continue;

    std::vector<Eigen::Vector2d> tmp_path;
    Eigen::Vector2d tmp_pos;

    // Attempt path planning to this frontier
    if (!searchFrontierPath(cur_pos, frontiers[i], tmp_pos, tmp_path))
      continue;

    // Update best solution if this path is shorter
    double len = Astar2D::pathLength(tmp_path);
    if (len < min_len) {
      min_len = len;
      next_best_pos = tmp_pos;
      next_best_path = tmp_path;
    }
  }
}

void ExplorationManager::findTSPTourPolicy(Vector2d cur_pos, vector<Vector2d> frontiers,
    Vector2d& next_best_pos, vector<Vector2d>& next_best_path)
{
  next_best_path.clear();
  vector<Vector2d> filter_frontiers;
  for (auto frontier : frontiers) {
    Vector2d tmp_pos;
    vector<Vector2d> tmp_path;
    if (searchFrontierPath(cur_pos, frontier, tmp_pos, tmp_path))
      filter_frontiers.push_back(frontier);
  }

  vector<int> indices;
  computeATSPTour(cur_pos, filter_frontiers, indices);
  ed_->tsp_tour_.push_back(cur_pos);
  for (auto idx : indices) ed_->tsp_tour_.push_back(filter_frontiers[idx]);

  if (!indices.empty()) {
    for (auto idx : indices) {
      Vector2d next_bext_frontier = filter_frontiers[idx];
      if (searchFrontierPath(cur_pos, next_bext_frontier, next_best_pos, next_best_path))
        break;
    }
  }
}

double ExplorationManager::computePathCost(const Vector2d& pos1, const Vector2d& pos2)
{
  path_finder_->reset();
  if (path_finder_->astarSearch(pos1, pos2, 0.25, AstarBudget::TSP_PAIR) == Astar2D::REACH_END)
    return Astar2D::pathLength(path_finder_->getPath());
  return 10000.0;
}

void ExplorationManager::computeATSPCostMatrix(
    const Vector2d& cur_pos, const vector<Vector2d>& frontiers, Eigen::MatrixXd& mat)
{
  int dimen = frontiers.size() + 1;
  mat.resize(dimen, dimen);

  // Agent to frontiers
  for (int i = 1; i < dimen; i++) {
    mat(0, i) = computePathCost(cur_pos, frontiers[i - 1]);
    mat(i, 0) = 0;
  }

  // Costs between frontiers
  for (int i = 1; i < dimen; ++i) {
    for (int j = i + 1; j < dimen; ++j) {
      double cost = computePathCost(frontiers[i - 1], frontiers[j - 1]);
      mat(i, j) = cost;
      mat(j, i) = cost;
    }
  }

  // Diag
  for (int i = 0; i < dimen; ++i) {
    mat(i, i) = 100000.0;
  }
}

void ExplorationManager::computeATSPTour(
    const Vector2d& cur_pos, const vector<Vector2d>& frontiers, vector<int>& indices)
{
  indices.clear();
  if (frontiers.empty()) {
    ROS_ERROR("No frontier to compute tsp!");
    return;
  }
  else if (frontiers.size() == 1) {
    indices.push_back(0);
    return;
  }
  /* change ATSP to lhk3 */
  auto t1 = ros::Time::now();

  // Get cost matrix for current state and clusters
  Eigen::MatrixXd cost_mat;
  computeATSPCostMatrix(cur_pos, frontiers, cost_mat);
  const int dimension = cost_mat.rows();

  double mat_time = (ros::Time::now() - t1).toSec();
  t1 = ros::Time::now();

  // Initialize ATSP par file
  // Create problem file
  ofstream file(ep_->tsp_dir_ + "/atsp_tour.atsp");
  file << "NAME : amtsp\n";
  file << "TYPE : ATSP\n";
  file << "DIMENSION : " + to_string(dimension) + "\n";
  file << "EDGE_WEIGHT_TYPE : EXPLICIT\n";
  file << "EDGE_WEIGHT_FORMAT : FULL_MATRIX\n";
  file << "EDGE_WEIGHT_SECTION\n";
  for (int i = 0; i < dimension; ++i) {
    for (int j = 0; j < dimension; ++j) {
      int int_cost = 100 * cost_mat(i, j);
      file << int_cost << " ";
    }
    file << "\n";
  }
  file.close();

  // Create par file
  const int drone_num = 1;
  file.open(ep_->tsp_dir_ + "/atsp_tour.par");
  file << "SPECIAL\n";
  file << "PROBLEM_FILE = " + ep_->tsp_dir_ + "/atsp_tour.atsp\n";
  file << "SALESMEN = " << to_string(drone_num) << "\n";
  file << "MTSP_OBJECTIVE = MINSUM\n";
  file << "RUNS = 1\n";
  file << "TRACE_LEVEL = 0\n";
  file << "TOUR_FILE = " + ep_->tsp_dir_ + "/atsp_tour.tour\n";
  file.close();

  auto par_dir = ep_->tsp_dir_ + "/atsp_tour.atsp";

  lkh_mtsp_solver::SolveMTSP srv;
  srv.request.prob = 1;
  if (!tsp_client_.call(srv)) {
    ROS_ERROR("Fail to solve ATSP.");
    return;
  }

  // Read optimal tour from the tour section of result file
  ifstream res_file(ep_->tsp_dir_ + "/atsp_tour.tour");
  string res;
  while (getline(res_file, res)) {
    // Go to tour section
    if (res.compare("TOUR_SECTION") == 0)
      break;
  }

  // Read path for ATSP formulation
  while (getline(res_file, res)) {
    // Read indices of frontiers in optimal tour
    int id = stoi(res);
    if (id == 1)  // Ignore the current state
      continue;
    if (id == -1)
      break;
    indices.push_back(id - 2);  // Idx of solver-2 == Idx of frontier
  }

  res_file.close();

  // for (auto idx : indices) ROS_WARN("ATSP idx = %d", idx);

  double tsp_time = (ros::Time::now() - t1).toSec();
  ROS_WARN("[ATSP Tour] Cost mat: %lf, TSP: %lf", mat_time, tsp_time);
}

Vector2d ExplorationManager::findNearestObjectPoint(
    const Vector3d& start, const pcl::shared_ptr<pcl::PointCloud<pcl::PointXYZ>>& object_cloud)
{
  pcl::KdTreeFLANN<pcl::PointXYZ> kdtree;
  kdtree.setInputCloud(object_cloud);
  std::vector<int> pointIdxNKNSearch(1);
  std::vector<float> pointNKNSquaredDistance(1);

  pcl::PointXYZ cur_pt;
  cur_pt.x = start(0);
  cur_pt.y = start(1);
  cur_pt.z = start(2);

  if (kdtree.nearestKSearch(cur_pt, 1, pointIdxNKNSearch, pointNKNSquaredDistance) <= 0) {
    ROS_ERROR("[Bug] No nearest object point found.");
    return Vector2d(-1000.0, -1000.0);  // Error indicator
  }

  int nearest_idx = pointIdxNKNSearch[0];
  auto nearest_point = object_cloud->points[nearest_idx];
  return Vector2d(nearest_point.x, nearest_point.y);
}

bool ExplorationManager::trySearchObjectPathWithDistance(const Vector2d& start2d,
    const Vector2d& object_pose, double distance, Eigen::Vector2d& refined_pos,
    std::vector<Eigen::Vector2d>& refined_path, const std::string& debug_msg)
{
  path_finder_->reset();
  if (path_finder_->astarSearch(start2d, object_pose, distance, AstarBudget::OBJECT) ==
      Astar2D::REACH_END) {
    std::vector<Eigen::Vector2d> path = path_finder_->getPath();
    Vector2d tmp_pos(-1000.0, -1000.0);

    // Find valid position along the path (from end to start)
    for (int i = path.size() - 1; i >= 0; i--) {
      if (sdf_map_->getOccupancy(path[i]) != SDFMap2D::OCCUPIED &&
          sdf_map_->getOccupancy(path[i]) != SDFMap2D::UNKNOWN &&
          sdf_map_->getInflateOccupancy(path[i]) != 1) {
        tmp_pos = path[i];
        break;
      }
    }

    // Search path to the valid position
    path_finder_->reset();
    if (path_finder_->astarSearch(start2d, tmp_pos, 0.2, AstarBudget::OBJECT) ==
        Astar2D::REACH_END) {
      refined_path = path_finder_->getPath();
      refined_pos = tmp_pos;
      if (!debug_msg.empty()) {
        ROS_WARN("%s", debug_msg.c_str());
      }
      return true;
    }
  }
  return false;
}

bool ExplorationManager::searchObjectPath(const Vector3d& start,
    const pcl::shared_ptr<pcl::PointCloud<pcl::PointXYZ>>& object_cloud,
    Eigen::Vector2d& refined_pos, std::vector<Eigen::Vector2d>& refined_path)
{
  Vector2d start2d = Vector2d(start(0), start(1));

  // Find nearest accessible point in object cloud
  Vector2d object_pose = findNearestObjectPoint(start, object_cloud);
  if (object_pose.x() < -999.0)
    return false;  // Error indicator from findNearestObjectPoint

  // Try different safety distances in order of preference
  const std::vector<double> distances = { 0.5, 0.70, 0.85 };
  const std::vector<std::string> debug_messages = { "I'm going to the object! dist = 0.5m!",
    "I'm going to the object! dist = 0.70m!", "I'm going to the object! dist = 0.85m!" };

  // Attempt path planning with each safety distance
  for (size_t i = 0; i < distances.size(); ++i) {
    if (trySearchObjectPathWithDistance(
            start2d, object_pose, distances[i], refined_pos, refined_path, debug_messages[i])) {
      return true;
    }
  }

  ROS_ERROR("Failed to find object path.");
  return false;
}

void ExplorationManager::getSortedSemanticFrontiers(const Vector2d& cur_pos,
    const vector<Vector2d>& frontiers, vector<SemanticFrontier>& sem_frontiers,
    const vector<int>* ids)
{
  // Filter and sort frontiers based on semantic values and reachability
  sem_frontiers.clear();

  for (int i = 0; i < (int)frontiers.size(); ++i) {
    const Vector2d& frontier = frontiers[i];
    SemanticFrontier sem_frontier;
    sem_frontier.position = frontier;
    if (ids)
      sem_frontier.id = (*ids)[i];

    // Compute semantic value from local neighborhood
    Vector2i idx;
    sdf_map_->posToIndex(frontier, idx);
    auto nbrs = allNeighbors(idx, 2);  // 5x5 grid neighborhood
    double value = sdf_map_->value_map_->getValue(idx);

    // Find maximum semantic value in neighborhood (ignoring occupied cells)
    for (auto& nbr : nbrs) {
      if (!sdf_map_->isInMap(nbr))
        continue;
      if (sdf_map_->getInflateOccupancy(nbr) == 1 ||
          sdf_map_->getOccupancy(nbr) == SDFMap2D::OCCUPIED)
        continue;
      value = std::max(value, sdf_map_->value_map_->getValue(nbr));
    }
    sem_frontier.semantic_value = value;

    // Validate reachability and compute path cost
    Vector2d tmp_pos;
    vector<Vector2d> tmp_path;
    if (!searchFrontierPath(cur_pos, frontier, tmp_pos, tmp_path)) {
      // Assign high cost penalty for unreachable frontiers
      sem_frontier.path_length = 1000000;
      sem_frontier.path.clear();
    }
    else {
      sem_frontier.path_length = Astar2D::pathLength(tmp_path);
      sem_frontier.path = tmp_path;
    }

    // Only include frontiers with valid paths
    if (!sem_frontier.path.empty())
      sem_frontiers.push_back(sem_frontier);
  }

  // Sort by semantic value (desc) then by path length (asc)
  std::sort(sem_frontiers.begin(), sem_frontiers.end());
}

void ExplorationManager::calcSemanticFrontierInfo(const vector<SemanticFrontier>& sem_frontiers,
    double& std_dev, double& max_to_mean, double& mean, bool if_print)
{
  // Handle empty frontier list
  if (sem_frontiers.empty()) {
    std::cout << "No semantic frontiers available." << std::endl;
    max_to_mean = 1.0;  // Neutral ratio
    std_dev = 0.0;      // No variation
    mean = 0.0;
    return;
  }

  // Compute mean and maximum semantic values
  double sum = 0.0;
  double max_value = 0.0;
  for (const auto& frontier : sem_frontiers) {
    sum += frontier.semantic_value;
    max_value = max(max_value, frontier.semantic_value);
  }
  mean = sum / sem_frontiers.size();

  // Compute standard deviation
  double variance_sum = 0.0;
  for (const auto& frontier : sem_frontiers)
    variance_sum += (frontier.semantic_value - mean) * (frontier.semantic_value - mean);

  max_to_mean = mean > 1e-6 ? max_value / mean : 0.0;
  std_dev = std::sqrt(variance_sum / sem_frontiers.size());

  // Print summary statistics
  std::cout << "Mean Value: " << std::fixed << std::setprecision(3) << mean;
  std::cout << " , Standard Deviation: " << std::fixed << std::setprecision(3) << std_dev;
  std::cout << " , Max-to-Mean: " << std::fixed << std::setprecision(3) << max_to_mean << std::endl;

  // Print detailed frontier values if requested
  if (if_print) {
    for (const auto& sem_frontier : sem_frontiers)
      std::cout << "Value: " << std::fixed << std::setprecision(3) << sem_frontier.semantic_value
                << std::endl;
  }
}

bool ExplorationManager::planTrajectory(
    const Eigen::VectorXd& start, const Eigen::VectorXd& end, const Vector3d& ctrl)
{
  if (!gcopter_ || !kinoastar_) {
    ROS_WARN_THROTTLE(1.0, "[ExplorationManager] GCopter or KinoAstar not initialized for real-world mode");
    return false;
  }
  
  Eigen::VectorXd goal_state, current_state;
  Vector3d control = ctrl;
  goal_state = end;
  current_state = start;

  // Kinodynamic A* search
  kinoastar_->reset();
  kinoastar_->search(goal_state, current_state, control);
  kinoastar_->getKinoNode();
  
  if (kinoastar_->has_path_) {
    kinoastar_->kinoastarFlatPathPub(kinoastar_->flat_trajs_);
    gcopter_->minco_plan();
    std::vector<Trajectory<7, 3>> final_trajes = gcopter_->final_trajes;
    gcopter_->mincoPathPub(gcopter_->final_trajes, gcopter_->final_singuls);
    return true;
  }
  
  return false;
}

}  // namespace apexnav_planner
