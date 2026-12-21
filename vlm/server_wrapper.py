import base64
import time
from typing import Any, Dict

import cv2
import numpy as np
import requests
from flask import Flask, jsonify, request


class ServerMixin:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    def process_payload(self, payload: dict) -> dict:
        raise NotImplementedError


def host_model(model: Any, name: str, port: int = 5000) -> None:
    """
    Hosts a model as a REST API using Flask. Each request is handled in its own thread;
    the model serializes its own GPU work.
    """
    app = Flask(__name__)

    @app.route(f"/{name}", methods=["POST"])
    def process_request() -> Dict[str, Any]:
        payload = request.json
        return jsonify(model.process_payload(payload))

    app.run(host="localhost", port=port, threaded=True)


def image_to_str(img_np: np.ndarray, quality: float = 90.0) -> str:
    encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), quality]
    retval, buffer = cv2.imencode(".jpg", img_np, encode_param)
    img_str = base64.b64encode(buffer).decode("utf-8")
    return img_str


def str_to_image(img_str: str) -> np.ndarray:
    img_bytes = base64.b64decode(img_str)
    img_arr = np.frombuffer(img_bytes, dtype=np.uint8)
    img_np = cv2.imdecode(img_arr, cv2.IMREAD_ANYCOLOR)
    return img_np


# SAM3 runs one forward pass per text prompt, so a single request can take seconds
REQUEST_TIMEOUT_SECONDS = 240.0
REQUEST_TOTAL_TIMEOUT_SECONDS = 300.0
REQUEST_RETRY_SLEEP_SECONDS = 0.2


def send_request(url: str, **kwargs: Any) -> dict:
    # Servers accept concurrent requests and run their model on one at a time, so clients
    # of several evaluation processes need no coordination; the wait for the model counts
    # towards the request timeout.
    # Create a payload dict which is a clone of kwargs but all np.array values are
    # converted to strings
    payload = {}
    for k, v in kwargs.items():
        if isinstance(v, np.ndarray):
            payload[k] = image_to_str(v, quality=kwargs.get("quality", 90))
        else:
            payload[k] = v
    # Set the headers
    headers = {"Content-Type": "application/json"}

    start_time = time.time()
    while True:
        try:
            resp = requests.post(
                url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT_SECONDS
            )
            if resp.status_code == 200:
                return resp.json()
            raise Exception(f"Request to {url} failed: {resp.status_code}")
        except (
            requests.exceptions.Timeout,
            requests.exceptions.RequestException,
        ) as e:
            print(e)
            if time.time() - start_time > REQUEST_TOTAL_TIMEOUT_SECONDS:
                raise Exception(
                    f"Request to {url} timed out after "
                    f"{REQUEST_TOTAL_TIMEOUT_SECONDS} seconds"
                )
            time.sleep(REQUEST_RETRY_SLEEP_SECONDS)
