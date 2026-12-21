"""
SAM 3.1 text-prompted image detection and segmentation service.

The server runs in its own environment (with the sam3 package) and is started with
    python -m vlm.detector.sam3 --checkpoint <sam3.1_multiplex.pt> [--repo <sam3 src>]
It only depends on numpy and PIL besides sam3, so it does not import server_wrapper.

A request carries target prompts, vocabulary prompts (SAFARI's controlled category list), or
both. The two kinds go through the model separately; see SAM3Detector.
"""

import argparse
import base64
import copy
import io
import json
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np
from PIL import Image

SAM3_VERSION = "sam3.1"
# Detections below this probability are dropped inside SAM3
OUTPUT_PROB_THRESH = 0.5
# Instances kept per request over all prompts, highest score first
MAX_INSTANCES = 16
# Vocabulary detections: mask IoM above which the lower-scoring detection of the same prompt
# is dropped, and the margin (fraction of the image) a box center must keep from the border.
# Same values as the video pipeline the target prompts go through.
VOCABULARY_NMS_IOM = 0.1
VOCABULARY_BORDER_MARGIN = 0.025
# Side of the square the frame is resized to for the vocabulary prompts (SAM3's own is 1008),
# a multiple of the backbone's patch and attention window (14 x 24 pixels)
VOCABULARY_IMAGE_SIZE = 672


def _as_numpy(value: Any) -> np.ndarray:
    if hasattr(value, "detach"):
        value = value.detach().cpu()
    if hasattr(value, "numpy"):
        value = value.numpy()
    array = np.asarray(value)
    if array.ndim == 0:
        array = array.reshape(1)
    return array


def _str_to_image(img_str: str) -> np.ndarray:
    # The client encodes the RGB array with cv2 (as if BGR); flip back to RGB
    image_bytes = base64.b64decode(img_str)
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    return np.asarray(image)[:, :, ::-1].copy()


def _resize_mask(mask: np.ndarray, width: int, height: int) -> np.ndarray:
    mask = np.asarray(mask)
    while mask.ndim > 2:
        mask = np.squeeze(mask, axis=0) if mask.shape[0] == 1 else mask[0]
    if mask.shape != (height, width):
        mask_image = Image.fromarray(mask.astype(np.uint8))
        mask = np.asarray(mask_image.resize((width, height), Image.NEAREST))
    return (mask > 0).astype(np.uint8)


def _instances(
    outputs: Dict[str, Any], prompt_index: int, width: int, height: int
) -> List[Dict[str, Any]]:
    scores = _as_numpy(outputs.get("out_probs", []))
    boxes = _as_numpy(outputs.get("out_boxes_xywh", []))
    masks = _as_numpy(outputs.get("out_binary_masks", []))
    instances = []
    for index in range(min(len(scores), len(boxes), len(masks))):
        mask = _resize_mask(masks[index], width, height)
        if not np.any(mask):
            continue
        # Boxes are normalized xywh
        x, y, w, h = [float(v) for v in np.asarray(boxes[index]).reshape(-1)[:4]]
        x1, y1 = max(0.0, min(1.0, x)), max(0.0, min(1.0, y))
        x2, y2 = max(0.0, min(1.0, x + w)), max(0.0, min(1.0, y + h))
        instances.append(
            {
                "prompt_index": prompt_index,
                "score": float(scores[index]),
                "bbox_xyxy": [
                    int(round(x1 * width)),
                    int(round(y1 * height)),
                    int(round(x2 * width)),
                    int(round(y2 * height)),
                ],
                **_encode_mask(mask),
            }
        )
    return instances


def _encode_mask(mask: np.ndarray) -> Dict[str, Any]:
    # Row-major, one bit per pixel (np.packbits)
    return {
        "mask": base64.b64encode(np.packbits(mask)).decode(),
        "mask_shape": list(mask.shape),
    }


def _nms_iom(probs: Any, masks: Any, iom_threshold: float) -> List[int]:
    """Greedy NMS on binary masks by intersection over the smaller mask; kept indices."""
    import torch

    order = torch.argsort(probs, descending=True).tolist()
    # Pixel counts in fp32: the model thread runs under bf16 autocast
    with torch.autocast("cuda", enabled=False):
        flat = masks.flatten(1).float()
        areas = flat.sum(1)
        inter = flat @ flat.T
        iom = inter / torch.minimum(areas[:, None], areas[None, :]).clamp(min=1.0)
    iom = iom.cpu()
    kept = []
    for i in order:
        if all(iom[i, j] <= iom_threshold for j in kept):
            kept.append(i)
    return kept


def _build_predictor(checkpoint_path: str) -> Any:
    from sam3 import build_sam3_predictor

    return build_sam3_predictor(
        version=SAM3_VERSION,
        checkpoint_path=checkpoint_path,
        compile=False,
        warm_up=False,
        max_num_objects=16,
        multiplex_count=16,
        use_fa3=False,
        use_rope_real=True,
        async_loading_frames=False,
        default_output_prob_thresh=OUTPUT_PROB_THRESH,
    )


class SAM3Detector:
    """Text-prompted detection with SAM3.1 on a single image, for two kinds of prompts.

    Target prompts: every one runs SAM3.1's video pipeline from a clean state, as if it were
    the only prompt (detection threshold, IoM NMS, boundary suppression, masklet scores), on
    the frame at SAM3's own 1008 x 1008. The frame passes through the vision backbone once;
    the target prompts share its features.

    Vocabulary prompts: the categories are furniture and appliances in a 640 x 480 frame, and
    the detector's cost grows faster than the number of image tokens, so the frame goes
    through the backbone again at VOCABULARY_IMAGE_SIZE. All prompts then pass through the
    detector's encoder and decoder in one batch (batch = prompt), followed by the same
    probability threshold and boundary suppression; the segmentation head runs only for the
    prompts with detections left, one prompt at a time and for those detections alone, and a
    per-prompt mask IoM NMS ends it. There is no tracker.

    The two kinds share the weights and nothing else, so target outputs do not depend on a
    vocabulary being asked, in the same request or another. Text features are computed once
    per prompt string (per vocabulary) and kept.
    """

    def __init__(self, checkpoint_path: str) -> None:
        # SAM3 turns on bf16 autocast for the rest of the life of the thread that builds
        # it (thread-local state), so the model is built and run in one dedicated thread.
        # The server handles each request in its own thread; requests queue for the model
        # thread one at a time.
        self._model_thread = ThreadPoolExecutor(max_workers=1)
        self.model = self._model_thread.submit(_build_predictor, checkpoint_path).result().model
        # Each target prompt asks the vision backbone for the features of the request's
        # image; the first call computes them and the other prompts of the request reuse them
        backbone = self.model.detector.backbone
        self._encode_image = backbone.forward_image
        backbone.forward_image = self._request_image_features
        self._image_features = None
        # Text features depend only on the prompt, and the same prompts recur every step
        self._encode_text = backbone.forward_text
        backbone.forward_text = self._cached_text_features
        self._text_features = {}
        self._vocabulary_tables = self._model_thread.submit(self._rotary_tables).result()
        # The model without two things it would do at every call, for either kind of prompts
        # (see the two methods); the target outputs are the same bytes with and without
        self._run_decoder = self.model.detector._run_decoder
        self.model.detector._run_decoder = self._run_decoder_with_host_sizes
        self._store_attention_projections_in_bf16()
        # What a grounding forward takes besides image and text: one query without boxes or
        # points. SAM3 builds it with the state of an image; it is the same for any image
        state = self._load(np.zeros((16, 16, 3), np.uint8))
        self._query = state["input_batch"].find_inputs[0]
        self._no_geometry = state["constants"]["empty_geometric_prompt"]
        state.clear()

    def _rotary_tables(self) -> List[Tuple[Any, Tuple[Any, ...], Tuple[Any, ...]]]:
        """Per global-attention block of the backbone: the block's attention, its rotary
        position tables (built for the token grid of a 1008 x 1008 frame) and the tables of
        the grid of a VOCABULARY_IMAGE_SIZE frame, computed the way SAM3 computes its own."""
        from sam3.model.vitdet import compute_axial_cis

        grid = VOCABULARY_IMAGE_SIZE // 14
        tables = []
        for block in self.model.detector.backbone.vision_backbone.trunk.blocks:
            attention = block.attn
            if block.window_size != 0:
                continue  # windows keep their size whatever the frame's
            scale = attention.rope_pt_size[0] / grid if attention.rope_interp else 1.0
            table = compute_axial_cis(
                dim=attention.head_dim,
                end_x=grid,
                end_y=grid,
                theta=attention.rope_theta,
                scale_pos=scale,
            ).to(attention.freqs_cis.device)
            own = (attention.freqs_cis, attention.freqs_cis_real, attention.freqs_cis_imag)
            tables.append((attention, own, (table, table.real, table.imag)))
        return tables

    def _run_decoder_with_host_sizes(
        self, *, encoder_out: Dict[str, Any], **arguments: Any
    ) -> Any:
        """SAM3's decoder, given the two sizes of the image feature grid as host numbers.

        Every layer of the decoder compares the sizes a dozen times and, for a grid other than
        the one it was built for (the vocabulary's), looks the grid's coordinates up by them.
        The encoder hands them over as a device tensor. Each comparison would then wait for the
        GPU, and the lookup, by tensor instead of by number, would never find what the layer
        before put there: the coordinates of the vocabulary's grid would be computed again in
        every layer and all of them kept, six more a request for as long as the service runs.
        With numbers the decoder keeps one entry per grid.
        """
        sizes = np.asarray(encoder_out["vis_feat_sizes"])
        return self._run_decoder(encoder_out={**encoder_out, "spatial_shapes": sizes}, **arguments)

    def _store_attention_projections_in_bf16(self) -> None:
        """An attention module keeps the projections of query, key and value in one weight and
        gives the linear function slices of it, which autocast converts to bf16. Autocast
        remembers the conversion of a whole weight but not of a slice, so an fp32 weight is
        converted at every call: 540 GPU kernels of a target request, 100 of a vocabulary
        request. Stored in bf16 it needs none, and the function computes with the same numbers
        (the model only ever runs under autocast, see __init__)."""
        import torch

        for module in self.model.modules():
            for name in ("in_proj_weight", "in_proj_bias"):
                parameter = getattr(module, name, None)
                if isinstance(parameter, torch.nn.Parameter):
                    parameter.data = parameter.data.to(torch.bfloat16)

    def _request_image_features(self, samples: Any) -> Dict[str, Any]:
        if self._image_features is None:
            self._image_features = self._encode_image(samples)
        return self._image_features

    def _cached_text_features(self, captions: List[str], device: Any) -> Dict[str, Any]:
        key = tuple(captions)
        if key not in self._text_features:
            self._text_features[key] = self._encode_text(captions, device=device)
        return self._text_features[key]

    def _load(self, image: np.ndarray) -> Dict[str, Any]:
        """A new SAM3 inference state holding the image at 1008 x 1008."""
        with tempfile.TemporaryDirectory(prefix="sam3_") as tmpdir:
            image_path = Path(tmpdir) / "frame.png"
            # Lossless either way; SAM3 reads the file right back, so skip compression
            Image.fromarray(image.astype(np.uint8)).save(image_path, compress_level=0)
            return self.model.init_state(
                resource_path=str(image_path),
                offload_video_to_cpu=False,
                async_loading_frames=False,
            )

    def detect(
        self, image: np.ndarray, prompts: Sequence[str] = (), vocabulary: Sequence[str] = ()
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float]:
        """Detect instances of every target prompt and of every vocabulary prompt.

        Returns the target instances, the vocabulary instances (prompt_index indexes the
        vocabulary) and the seconds the vocabulary prompts took in the model thread.
        """
        height, width = image.shape[:2]
        # Loading and resizing the image uses no model weights or autocast, so it runs
        # here, alongside the model thread
        instances = []
        if prompts:
            inference_state = self._load(image)
            try:
                outputs = self._model_thread.submit(
                    self._run_targets, inference_state, list(prompts)
                ).result()
            finally:
                inference_state.clear()
            for prompt_index, prompt_outputs in enumerate(outputs):
                instances.extend(_instances(prompt_outputs, prompt_index, width, height))
            instances.sort(key=lambda item: item["score"], reverse=True)
        vocabulary_instances, vocabulary_seconds = [], 0.0
        if vocabulary:
            import torchvision.transforms.functional as TF

            # As SAM3 loads its own frame, at the vocabulary's size
            size = (VOCABULARY_IMAGE_SIZE, VOCABULARY_IMAGE_SIZE)
            frame = TF.to_tensor(TF.resize(Image.fromarray(image.astype(np.uint8)), size=size))
            vocabulary_instances, vocabulary_seconds = self._model_thread.submit(
                self._run_vocabulary, frame, tuple(vocabulary), height, width
            ).result()
        return instances[:MAX_INSTANCES], vocabulary_instances, vocabulary_seconds

    def _run_targets(
        self, inference_state: Dict[str, Any], prompts: List[str]
    ) -> List[Dict[str, Any]]:
        try:
            # add_prompt first resets the text, detections and tracker state left by the
            # previous prompt; only the loaded image and its features carry over
            return [
                self.model.add_prompt(
                    inference_state,
                    frame_idx=0,
                    text_str=text,
                    output_prob_thresh=OUTPUT_PROB_THRESH,
                )[1]
                for text in prompts
            ]
        finally:
            self._image_features = None

    def _vocabulary_image_features(self, frame: Any) -> Dict[str, Any]:
        """The backbone's features of the vocabulary's frame. The backbone takes any frame
        size but for the rotary position tables of its global-attention blocks, which are
        buffers built for one token grid: they are exchanged for the pass."""
        import torch

        device = self.model.detector.device
        frame = (frame.unsqueeze(0).half().to(device) - 0.5) / 0.5
        names = ("freqs_cis", "freqs_cis_real", "freqs_cis_imag")
        try:
            for attention, _, tables in self._vocabulary_tables:
                for name, table in zip(names, tables):
                    setattr(attention, name, table)
            return self._encode_image(frame.to(torch.float32))
        finally:
            for attention, tables, _ in self._vocabulary_tables:
                for name, table in zip(names, tables):
                    setattr(attention, name, table)

    def _run_vocabulary(
        self, frame: Any, vocabulary: Tuple[str, ...], height: int, width: int
    ) -> Tuple[List[Dict[str, Any]], float]:
        """The vocabulary prompts on the frame (a 3 x S x S tensor in [0, 1]); masks come
        back at height x width.

        The steps of the detector's grounding forward (Sam3Image.forward_grounding), with the
        segmentation head moved behind the detection tests: in one batch it would compute
        pixel features for every prompt and masks for all their queries, a quarter of the
        pass's time and nearly all of its memory, for the few queries that are kept.
        """
        import torch
        import torch.nn.functional as F

        start = time.perf_counter()
        detector = self.model.detector
        count = len(vocabulary)
        with torch.inference_mode():
            features = self._vocabulary_image_features(frame)
            # One caption per prompt; query j reads caption j and the one image
            text = detector.backbone.forward_text(list(vocabulary), device=detector.device)
            per_prompt = []
            for index in range(count):
                find_input = copy.copy(self._query)
                find_input.text_ids = torch.full_like(self._query.text_ids, index)
                per_prompt.append(find_input)
            find_input = detector._batch_find_inputs(per_prompt, 0, count)
            find_input.img_ids = torch.zeros_like(find_input.img_ids)
            find_input.img_ids_np = np.zeros_like(find_input.img_ids_np)
            geometric_prompt = detector._batch_geometric_prompts_from_list(
                [self._no_geometry] * count
            )
            prompt, prompt_mask, backbone_out = detector._encode_prompt(
                {**text, **features}, find_input, geometric_prompt
            )
            backbone_out, encoded, _ = detector._run_encoder(
                backbone_out, find_input, prompt, prompt_mask
            )
            memory = encoded["encoder_hidden_states"]
            out, queries_out = detector._run_decoder(
                memory=memory,
                pos_embed=encoded["pos_embed"],
                src_mask=encoded["padding_mask"],
                out={},
                prompt=prompt,
                prompt_mask=prompt_mask,
                encoder_out=encoded,
            )
            # The multiplex detector's logits already include the presence score
            probs = out["pred_logits"].squeeze(-1).float().sigmoid()
            boxes = out["pred_boxes_xyxy"].float().clamp(0.0, 1.0)
            centers = (boxes[..., :2] + boxes[..., 2:]) / 2
            inside = (
                (centers > VOCABULARY_BORDER_MARGIN)
                & (centers < 1.0 - VOCABULARY_BORDER_MARGIN)
            ).all(-1)
            candidates = (probs > OUTPUT_PROB_THRESH) & inside
            # The one image, whatever the prompt
            image_ids = torch.zeros(1, dtype=torch.long, device=memory.device)
            instances = []
            for prompt_index in candidates.any(1).nonzero().flatten().tolist():
                queries = candidates[prompt_index].nonzero().flatten()
                one = slice(prompt_index, prompt_index + 1)
                logits = detector.segmentation_head(
                    backbone_feats=backbone_out["backbone_fpn"],
                    obj_queries=queries_out[-1:, one][:, :, queries],
                    image_ids=image_ids,
                    encoder_hidden_states=memory[:, one],
                    prompt=prompt[:, one],
                    prompt_mask=prompt_mask[one],
                )["pred_masks"][0].float()
                kept = _nms_iom(probs[prompt_index, queries], logits > 0, VOCABULARY_NMS_IOM)
                masks = F.interpolate(
                    logits[kept][:, None],
                    size=(height, width),
                    mode="bilinear",
                    align_corners=False,
                )[:, 0] > 0
                masks = masks.cpu().numpy().astype(np.uint8)
                kept = queries[kept]
                scores = probs[prompt_index, kept].cpu().tolist()
                prompt_boxes = boxes[prompt_index, kept].cpu().numpy()
                for mask, score, (x1, y1, x2, y2) in zip(masks, scores, prompt_boxes):
                    if not mask.any():
                        continue
                    instances.append(
                        {
                            "prompt_index": prompt_index,
                            "score": float(score),
                            "bbox_xyxy": [
                                int(round(x1 * width)),
                                int(round(y1 * height)),
                                int(round(x2 * width)),
                                int(round(y2 * height)),
                            ],
                            **_encode_mask(mask),
                        }
                    )
        return instances, time.perf_counter() - start


class SAM3RequestHandler(BaseHTTPRequestHandler):
    detector: SAM3Detector

    def do_POST(self) -> None:
        if self.path != "/sam3":
            self._respond(404, {"error": f"unknown path {self.path}"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            image = _str_to_image(payload["image"])
            vocabulary = payload.get("vocabulary", [])
            instances, vocabulary_instances, vocabulary_seconds = self.detector.detect(
                image, payload.get("prompts", []), vocabulary
            )
            response = {"instances": instances}
            if vocabulary:
                response["vocabulary_instances"] = vocabulary_instances
                response["vocabulary_seconds"] = vocabulary_seconds
            self._respond(200, response)
        except Exception as exc:
            print(f"SAM3 request failed: {exc!r}")
            self._respond(500, {"error": repr(exc)})

    def _respond(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SAM3Client:
    def __init__(self, port: int = 12100):
        self.url = f"http://localhost:{port}/sam3"

    def detect(
        self, image_numpy: np.ndarray, prompts: Sequence[str] = (), vocabulary: Sequence[str] = ()
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float]:
        """Return the target instances, the vocabulary instances and the seconds the
        vocabulary prompts took in the server's model thread. Instances have prompt_index,
        score, bbox_xyxy and a uint8 mask. The request carries the kinds of prompts given."""
        from ..server_wrapper import send_request

        payload = {"image": image_numpy}
        if prompts:
            payload["prompts"] = list(prompts)
        if vocabulary:
            payload["vocabulary"] = list(vocabulary)
        response = send_request(self.url, **payload)
        instances = response["instances"]
        vocabulary_instances = response.get("vocabulary_instances", [])
        for instance in instances + vocabulary_instances:
            height, width = instance["mask_shape"]
            packed = np.frombuffer(base64.b64decode(instance["mask"]), dtype=np.uint8)
            instance["mask"] = np.unpackbits(packed, count=height * width).reshape(
                height, width
            )
        return instances, vocabulary_instances, response.get("vocabulary_seconds", 0.0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=12100)
    parser.add_argument("--checkpoint", required=True, help="sam3.1_multiplex.pt")
    parser.add_argument(
        "--repo", default=None, help="SAM3 source checkout, if sam3 is not installed"
    )
    args = parser.parse_args()

    if args.repo:
        sys.path.insert(0, args.repo)
    print("Loading SAM3 detector...")
    SAM3RequestHandler.detector = SAM3Detector(args.checkpoint)
    print(f"Hosting SAM3 on port {args.port}...")
    ThreadingHTTPServer(("localhost", args.port), SAM3RequestHandler).serve_forever()
