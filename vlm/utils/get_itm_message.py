import os

import cv2
import numpy as np
from vlm.itm.blip2itm import BLIP2ITMClient

# scripts/eval.sh gives each evaluation worker one replica of the service
itmclient = BLIP2ITMClient(port=int(os.environ.get("BLIP2_PORT", 12200)))

def get_itm_message_cosine(rgb_image, label, room):
    if room != "everywhere":
        txt = f"Seems like there is a {room} or a {label} ahead?"
    else:
        txt = f"Seems like there is a {label} ahead?"
    cosine = itmclient.cosine(rgb_image, txt)
    return cosine