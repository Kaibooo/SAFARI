# MultipleMasksWithConfidence.msg
# Semantic observation of one frame: the BLIP-2 ITM score and the detected objects.
# The stamp is that of the frame's depth image and poses; the planner applies it to that frame.
Header header

# ITM cosine of the whole image; NaN for the reset frame, which has no semantic observation
float64 itm_score

# Contains multiple masks; each mask is a boolean array
sensor_msgs/PointCloud2[] point_clouds

# Corresponding confidence scores
float32[] confidence_scores

# List of label indices
int32[] label_indices