# Frontiers after one planning round (SAFARI)
# The stamp is that of the observation the round planned on
Header header
# Habitat step of that observation: actions executed in the episode before it
int32 step
# Reachable active frontiers, value descending then path length ascending
# (ExplorationManager::getSortedSemanticFrontiers); without those force-dormant in this round
SafariFrontier[] frontiers
# Active frontiers masked by any region
int32[] masked_ids
# Committed frontier; -1 without a commitment
int32 commit_id
# The single commitment or re-observe task
int8 TASK_NONE=0
int8 TASK_COMMIT=1
int8 TASK_REOBSERVE=2  # heading to a re-observe viewpoint
int8 task
# Active or dormant frontier the exploration round heads to; -1 in other rounds, or when that
# frontier was force-dormant in this round
int32 target_id
# Exhaustion viewpoints not used yet, in order (/safari/exhaustion)
SafariViewpoint[] exhaustion_viewpoints
# The round heads to the first of them: all frontiers are exhausted
bool exhaustion_running
