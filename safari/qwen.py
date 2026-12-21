"""Client of the Qwen3-VL-8B vLLM service (scripts/qwen.sh), JSON-schema constrained."""

import base64
import json
import os
import time
from collections import Counter

import requests

MODEL = "qwen3-vl-8b-instruct"
TEMPERATURE = 0.0  # Technical Supplement, Tab. "Principal implementation ... parameters"
MAX_TOKENS = 2048
TIMEOUT = 120.0  # s


class QwenClient:
    def __init__(self):
        port = int(os.environ.get("QWEN_PORT", 8000))
        self.url = f"http://127.0.0.1:{port}/v1/chat/completions"
        # Per kind of call: calls, seconds, prompt_tokens, completion_tokens
        self.usage = {}

    def chat(self, kind, system, user, schema, images=()):
        """One chat of the given kind (the name its use is counted under): the user message
        is the images followed by the text; the reply is constrained to `schema` (vLLM
        structured outputs). An image is JPEG bytes, or (header, JPEG bytes) to put a line of
        text in front of it. Returns (reply as a dict, or None if it is not one JSON object;
        reply text; seconds; token usage)."""
        content = []
        for image in images:
            header, image = image if isinstance(image, tuple) else (None, image)
            if header is not None:
                content.append({"type": "text", "text": header})
            url = "data:image/jpeg;base64," + base64.b64encode(image).decode()
            content.append({"type": "image_url", "image_url": {"url": url}})
        content.append({"type": "text", "text": user})
        payload = {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": kind, "schema": schema, "strict": True},
            },
        }
        start = time.perf_counter()
        response = requests.post(self.url, json=payload, timeout=TIMEOUT)
        seconds = time.perf_counter() - start
        response.raise_for_status()
        body = response.json()
        text, usage = body["choices"][0]["message"]["content"], body.get("usage", {})
        total = self.usage.setdefault(kind, Counter())
        total.update(calls=1, seconds=seconds)
        total.update({key: usage.get(key, 0) for key in ("prompt_tokens", "completion_tokens")})
        try:
            reply = json.loads(text)
        except (TypeError, ValueError):
            reply = None
        return reply if isinstance(reply, dict) else None, text, seconds, usage
