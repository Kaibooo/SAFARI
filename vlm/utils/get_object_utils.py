import os

import cv2
import numpy as np
from vlm.detector.sam3 import SAM3Client

# scripts/eval.sh gives each evaluation worker one replica of the service
sam3_detector = SAM3Client(port=int(os.environ.get("SAM3_PORT", 12100)))

# Every target name is also prompted with these aliases (one SAM3 forward pass per
# prompt); detections of any alias count as the target.
SAM3_TARGET_ALIASES = {
    "bed": ("bed", "bed frame", "bedframe"),
    "bed frame": ("bed frame", "bed", "bedframe"),
    "bedframe": ("bedframe", "bed frame", "bed"),
    "chair": ("chair", "armchair", "dining chair", "office chair"),
    "couch": ("couch", "sofa"),
    "sofa": ("sofa", "couch"),
    "potted plant": ("potted plant", "plant", "flowerpot", "planter", "houseplant"),
    "plant": ("plant", "potted plant", "flowerpot", "planter", "houseplant"),
    "flowerpot": ("flowerpot", "potted plant", "plant", "planter"),
    "toilet": ("toilet", "toilet bowl", "commode"),
    "tv": ("tv", "television", "tv monitor", "television screen"),
    "television": ("television", "tv", "tv monitor", "television screen"),
    "tv monitor": ("tv monitor", "tv", "television", "television screen"),
}


def _label_key(label):
    return " ".join(str(label).replace("_", " ").strip().lower().split())


def get_sam3_prompts(target_labels):
    """Return the text prompts for the target labels and the target of each prompt."""
    prompts = []
    prompt_targets = []
    seen = set()
    for target in target_labels:
        for text in (target, *SAM3_TARGET_ALIASES.get(_label_key(target), ())):
            key = _label_key(text)
            if key in seen:
                continue
            seen.add(key)
            prompts.append(text)
            prompt_targets.append(target)
    return prompts, prompt_targets


def draw_instance(segmented_img, mask, bbox, label, score, color):
    contours, _ = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        cv2.drawContours(segmented_img, [contour], 0, color, 4)

    x1, y1, x2, y2 = [int(v) for v in bbox]
    if x2 > x1 and y2 > y1:
        cv2.rectangle(segmented_img, (x1, y1), (x2, y2), color, 2)
        label_text = f"{label} ({score:.2f})"
        (text_width, text_height), _ = cv2.getTextSize(
            label_text, cv2.FONT_HERSHEY_DUPLEX, 0.7, 2
        )
        label_x = x1
        label_y = max(y1 - text_height, text_height + 2)
        cv2.rectangle(
            segmented_img,
            (label_x, label_y - 30),
            (label_x + text_width, label_y + text_height),
            color,
            2,
        )
        cv2.putText(
            segmented_img,
            label_text,
            (label_x, label_y),
            cv2.FONT_HERSHEY_DUPLEX,
            0.7,
            (255, 255, 255),
            1,
        )
    return segmented_img


def get_object(right_label, img):
    """Detect and segment the target with SAM3.

    right_label may hold several target names separated by '|'. Every returned label index
    is 0 (target).

    Returns:
        (image with drawn detections, scores, uint8 masks, label indices)
    """
    score_list = []
    object_masks_list = []
    label_list = []
    segmented_img = img.copy()
    target_labels = [label for label in map(str.strip, right_label.split("|")) if label]
    prompts, prompt_targets = get_sam3_prompts(target_labels)

    instances, _, _ = sam3_detector.detect(img, prompts)
    for instance in instances:
        score = float(instance["score"])
        object_mask = np.asarray(instance["mask"], dtype=np.uint8)
        segmented_img = draw_instance(
            segmented_img,
            object_mask,
            instance["bbox_xyxy"],
            prompt_targets[instance["prompt_index"]],
            score,
            color=(255, 0, 0),
        )
        score_list.append(score)
        object_masks_list.append(object_mask)
        label_list.append(0)

    return segmented_img, score_list, object_masks_list, label_list
