# One reachable active frontier of a planning round (SAFARI)
int32 id              # stable id (FrontierMap2D::searchFrontiers)
float64 x             # centroid in the world frame (m)
float64 y
float64 value         # max value-map score in the 5x5 cells around the centroid, as in hybrid
float64 path_length   # A* path length from the agent (m)
bool visible          # the 2D ray from the agent to the centroid crosses no occupied cell
