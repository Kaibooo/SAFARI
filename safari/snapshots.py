"""Region snapshots with Set-of-Mark labels."""

import cv2
import numpy as np

# A member counts as visible in a frame when its mask there covers at least VISIBLE_AREA of
# the image
VISIBLE_AREA = 0.005
JPEG_QUALITY = 90

_COLORS = [
    (230, 25, 75), (60, 180, 75), (255, 225, 25), (0, 130, 200), (245, 130, 48),
    (145, 30, 180), (70, 240, 240), (240, 50, 230), (210, 245, 60), (250, 190, 212),
    (0, 128, 128), (220, 190, 255), (170, 110, 40), (255, 250, 200), (128, 0, 0),
]


def select(members):
    """(step, visible members) of a region's snapshot: the frame of a member that shows the
    most members, then the largest mask area of those, then the latest."""

    def visible(step):
        masks = [(m, m.frames[step]) for m in members if step in m.frames]
        return [m for m, mask in masks if mask.count >= VISIBLE_AREA * np.prod(mask.shape)]

    def rank(step):
        shown = visible(step)
        return len(shown), sum(m.frames[step].count for m in shown), step

    step = max({step for m in members for step in m.frames}, key=rank)
    return step, visible(step)


def render(rgb, marks):
    """The frame with the mask of each (text, FrameMask) mark tinted, outlined and labelled."""
    image = rgb.copy()
    drawn = []  # (text, crop of the mask, its corner (x, y), color)
    for index, (text, mask) in enumerate(marks):
        (y0, x0, y1, x1), crop = mask.box, mask.mask
        color = _COLORS[index % len(_COLORS)]
        patch = image[y0:y1, x0:x1]
        patch[crop > 0] = 0.65 * patch[crop > 0] + 0.35 * np.array(color)
        drawn.append((text, crop, (x0, y0), color))
    height, width = image.shape[:2]
    for _, crop, corner, color in drawn:
        contours, _ = cv2.findContours(crop, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(image, contours, -1, color, 2, offset=corner)
    for text, crop, corner, color in drawn:
        rows, cols = np.nonzero(crop)
        (tw, th), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.9, 2)
        x = min(max(int(np.median(cols)) + corner[0] - tw // 2, 4), width - tw - 4)
        y = min(max(int(np.median(rows)) + corner[1] + th // 2, th + 4), height - base - 4)
        cv2.rectangle(image, (x - 4, y - th - 4), (x + tw + 4, y + base), color, -1)
        cv2.rectangle(image, (x - 4, y - th - 4), (x + tw + 4, y + base), (0, 0, 0), 1)
        cv2.putText(image, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 0), 2)
    return image


def jpeg(rgb):
    bgr = np.ascontiguousarray(rgb[:, :, ::-1])
    return cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])[1].tobytes()
