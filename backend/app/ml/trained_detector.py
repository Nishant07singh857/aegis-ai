# backend/app/ml/trained_detector.py
"""
AEGIS AI - Trained Model Detector (Phase 15, W3)

ONNX-runtime wrapper around the models produced by the Phase-15
training pipelines (``app/ml/fight_detection/export.py`` and
``app/ml/killfeed_detection/export.py``).

Drop-in replacement for the Phase-14 heuristic detectors: same
duck-type interface — ``async detect(frame, **kwargs)``,
``get_detection_regions()``, ``set_config/get_config``,
``get_last_result()``, ``get_stats()``, ``reset()`` — and results
use ``app.ml.detection_result`` types with the identical method
surface (``is_successful``, ``filter_by_confidence``, ``to_dict``,
``count``, ``get_best_detection``).

No top-level imports from ``app.vision`` (concurrent edits) and no
heavy imports at module load: ``onnxruntime`` and ``cv2`` are
imported lazily, only when a model is actually available. Without
them, ``detect()`` raises a clear ``RuntimeError`` — the
``ChainedDetector`` catches it and falls back to heuristics.

Expected model formats:
    - decode_mode "yolov5" (from fight_detection's ModelExporter):
        input name ``input``, shape (B, 3, 640, 640), RGB, float32, /255
        outputs ``output_p3`` (stride 8), ``output_p4`` (stride 16),
        ``output_p5`` (stride 32); each (B, 3*(4+num_classes), H, W)
        with YOLOv5-style anchor decoding and NO separate objectness
        score — confidence = max sigmoid class score.
        7 fight classes by default:
        player_shooting, player_knocked, explosion, muzzle_flash,
        blood_effect, damage_indicator, knock_animation
    - decode_mode "yolov8" (from killfeed_detection's KillFeedExporter,
        i.e. ultralytics YOLOv8 ``model.export(format="onnx")``):
        SINGLE output of shape (B, 4+num_classes, N) — rows 0..3 are
        DECODED xyxy box corners in model-input pixels, rows 4.. are
        the sigmoided class scores (ultralytics bakes the DFL box
        decode and the sigmoid into the exported graph; verified
        against ultralytics 8.4.182, the version pinned in
        training/requirements-train.txt). (B, N, 4+num_classes)
        transposed layouts are accepted too. Confidence = max class
        score; there is no objectness head in YOLOv8.
        2 kill-feed classes by default: killfeed_panel, killfeed_entry.
    - decode_mode "rfdetr" (RF-DETR exports, e.g. the Phase-15 kill-feed
      model from train_rfdetr_nano_killfeed.ipynb): TWO raw outputs —
      dets (B,Q,4) normalized cxcywh + labels (B,Q,C) raw logits,
      background in the last slot (verified against rfdetr 1.11.2
      export layout). Decode: per-class sigmoid, drop bg, global
      top-k over Q*C' query/class pairs (a per-query argmax would
      silently drop extra classes a query scores on), cxcywh→xyxy
      in model-input pixels. Needs normalize_imagenet=True and
      input_size matching the training resolution (384 for
      RFDETRNano default). Preprocess is a direct STRETCH-resize to
      input_size (no letterbox — see _preprocess).
      SMOKE-TESTED 2026-12-17 against the real best.onnx
      (107,641,697 B, fp32, opset 17, input [1,3,384,384], outputs
      dets (1,300,4) + labels (1,300,2)): the training dataset is
      SINGLE class, so labels x2 = killfeed_entry + background —
      the earlier "(1,Q,3)" contract (panel+entry+bg) was wrong.
      Letterbox preprocess gave max score ~0.005 on real entry
      frames; stretch-resize + ImageNet norm gave max logit 1.38
      (sigmoid ~0.80) with correct entry-row boxes. The registry
      "killfeed" entry therefore now selects rfdetr with classes
      ["killfeed_entry"]; without VISION_MODEL_PATH pointing at a
      real file nothing on the live path changes (heuristic
      fallback). There is deliberately NO best.onnx in this repo.

Honest limits (stated, not hidden):
    - decode_mode must match the model that produced the .onnx. The
      "yolov5" mode matches THIS repo's FightDetectionModel; the
      "yolov8" mode matches ultralytics-exported YOLOv8 weights
      (the Phase-15 kill-feed pipeline). A wrong decode yields
      boxes, not silence — verify visually on real frames.
    - No accuracy claims are made anywhere here; mAP lives in the
      training reports (app/ml/*/evaluator.py).
"""

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import structlog

from .detection_result import DetectionBox, DetectionResult, DetectionStatus

logger = structlog.get_logger("aegis.ml.trained_detector")

DEFAULT_CLASSES = [
    "player_shooting",
    "player_knocked",
    "explosion",
    "muzzle_flash",
    "blood_effect",
    "damage_indicator",
    "knock_animation",
]

#: Classes of the Phase-15 YOLO kill-feed pipeline (killfeed_detection/):
#: ``killfeed_panel`` = whole feed region (OCR crop target),
#: ``killfeed_entry`` = one kill row (per-row OCR crop).
#: Order must match DatasetConfig.class_names in killfeed_detection/dataset.py.
#: This stays the 2-class contract for the yolov8/YOLO26 decode path;
#: the RF-DETR model below is a DIFFERENT, single-class contract.
KILLFEED_DEFAULT_CLASSES = [
    "killfeed_panel",
    "killfeed_entry",
]

#: Classes of the trained RF-DETR kill-feed model (best.onnx,
#: smoke-tested 2026-12-17): the Kaggle dataset is SINGLE class, so
#: labels (B,Q,2) = [killfeed_entry, background] and class_id 0 is
#: the entry row — NOT killfeed_panel. There is no panel output;
#: panel localisation remains the heuristic OCR region's job.
KILLFEED_RFDETR_CLASSES = [
    "killfeed_entry",
]

# Anchors from FightDetectionModel config: (p3/stride8, p4/stride16, p5/stride32)
DEFAULT_ANCHORS = [
    [(10, 13), (16, 30), (33, 23)],       # P3 small
    [(30, 61), (62, 45), (59, 119)],      # P4 medium
    [(116, 90), (156, 198), (373, 326)],  # P5 large
]
DEFAULT_STRIDES = (8, 16, 32)
DEFAULT_INPUT_SIZE = (640, 640)  # (height, width)


@dataclass
class TrainedDetectorConfig:
    """Runtime knobs for TrainedDetector (overridable via set_config)."""

    classes: List[str] = field(default_factory=lambda: list(DEFAULT_CLASSES))
    anchors: List[List[Tuple[int, int]]] = field(
        default_factory=lambda: [list(a) for a in DEFAULT_ANCHORS]
    )
    strides: Tuple[int, int, int] = DEFAULT_STRIDES
    input_size: Tuple[int, int] = DEFAULT_INPUT_SIZE  # (h, w)
    conf_threshold: float = 0.25
    nms_iou: float = 0.45
    max_detections: int = 300
    class_filter: Optional[List[str]] = None  # None = keep all model classes
    decode_mode: str = "yolov5"  # "yolov5" | "yolov8" | "direct" | "rfdetr"
    #   yolov5 : anchor heads (B, 3*(4+C), H, W) x3 — fight_detection models
    #   yolov8 : ultralytics-exported single output (B, 4+C, N), decoded
    #            xyxy + sigmoided scores — killfeed_detection models,
    #            and the YOLO26 fallback (same ultralytics layout)
    #   direct : pre-decoded (B, N, 6) xyxy+conf+class_id passthrough
    #   rfdetr : RF-DETR exports — dets (B,Q,4) normalized cxcywh +
    #            labels (B,Q,C) logits, background = last slot.
    #            Requires normalize_imagenet=True and stretch-resize
    #            preprocess (no letterbox). Registry "killfeed"
    #            selects it since the 2026-12-17 best.onnx smoke
    #            test (single class: labels (1,300,2)); still inert
    #            while VISION_MODEL_PATH is unset/missing.
    #   ImageNet mean/std for RF-DETR exports
    #   (rfdetr/export/_runtime/preprocess.py).
    normalize_imagenet: bool = False  # True for RF-DETR exports only
    onnx_providers: List[str] = field(default_factory=lambda: ["CPUExecutionProvider"])
    intra_op_threads: int = 0  # 0 = onnxruntime default


class TrainedDetector:
    """
    Duck-typed drop-in for Phase-14 detectors, backed by an ONNX model.

    Pass either an existing ``onnxruntime.InferenceSession`` or a
    ``model_path`` (loaded lazily on first ``detect``).
    """

    def __init__(
        self,
        name: str = "trained_detector",
        model_path: Optional[str] = None,
        session: Any = None,
        config: Optional[TrainedDetectorConfig] = None,
        **overrides: Any,
    ):
        self.name = name
        self.model_path = model_path
        self._session = session
        self.config = config or TrainedDetectorConfig()
        for key, value in overrides.items():
            if hasattr(self.config, key):
                setattr(self.config, key, value)
            else:
                logger.warning("unknown_config_key", key=key, detector=name)

        self._total_detections = 0
        self._total_processing_time = 0.0
        self._last_result: Optional[DetectionResult] = None
        self._input_name: Optional[str] = None
        self._output_names: List[str] = []
        if session is not None:
            # Best-effort only: injected sessions may be stubs (tests)
            # or real ort sessions. The rfdetr decoder re-derives
            # names from the session when this list is empty.
            try:
                self._output_names = [o.name for o in session.get_outputs()]
            except Exception:
                self._output_names = []
        self._log = logger.bind(detector=name)

    # ── duck-type interface (mirrors BaseDetector) ──────────────────

    async def detect(self, frame: np.ndarray, **kwargs) -> DetectionResult:
        """
        Run the trained model on a BGR frame → DetectionResult.

        Raises:
            RuntimeError: no model loaded, onnxruntime/cv2 missing.
            ValueError: frame is not a valid BGR image.
        """
        start = time.time()

        if (frame is None or not isinstance(frame, np.ndarray)
                or frame.ndim != 3 or frame.shape[2] != 3
                or frame.shape[0] == 0 or frame.shape[1] == 0):
            raise ValueError(
                "frame must be a non-empty BGR np.ndarray (H, W, 3)")

        conf_threshold = float(kwargs.get("conf_threshold", self.config.conf_threshold))
        nms_iou = float(kwargs.get("nms_iou", self.config.nms_iou))
        class_filter = kwargs.get("class_filter", self.config.class_filter)

        session = self._ensure_session()
        tensor, scale, pad = self._preprocess(frame)

        input_name = self._input_name or session.get_inputs()[0].name
        self._input_name = input_name
        outputs = session.run(None, {input_name: tensor})

        boxes, labels, confidences = self._decode_outputs(
            outputs, scale, pad,
            frame_width=frame.shape[1], frame_height=frame.shape[0],
            conf_threshold=conf_threshold, nms_iou=nms_iou,
            class_filter=class_filter,
        )

        elapsed_ms = (time.time() - start) * 1000
        self._total_detections += 1
        self._total_processing_time += elapsed_ms

        result = DetectionResult(
            detector_name=self.name,
            status=DetectionStatus.SUCCESS if boxes else DetectionStatus.NOT_FOUND,
            boxes=boxes,
            labels=labels,
            confidences=confidences,
            frame_width=frame.shape[1],
            frame_height=frame.shape[0],
            processing_time_ms=elapsed_ms,
            extra_data={
                "source": "trained_model",
                "model": self._model_label(),
                "conf_threshold": conf_threshold,
                "nms_iou": nms_iou,
            },
        )
        self._last_result = result
        self._log.debug("detect", count=len(boxes), ms=round(elapsed_ms, 1))
        return result

    def get_detection_regions(
        self, frame_width: int, frame_height: int
    ) -> List[DetectionBox]:
        """The trained model scans the full frame (resized internally)."""
        return [
            DetectionBox(
                x=0.0, y=0.0,
                width=float(frame_width), height=float(frame_height),
                confidence=1.0, label="full_frame",
            )
        ]

    def set_config(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            if hasattr(self.config, key):
                setattr(self.config, key, value)
            else:
                raise ValueError(f"unknown config key: {key}")

    def get_config(self) -> Dict[str, Any]:
        return {
            "classes": list(self.config.classes),
            "strides": list(self.config.strides),
            "input_size": list(self.config.input_size),
            "conf_threshold": self.config.conf_threshold,
            "nms_iou": self.config.nms_iou,
            "max_detections": self.config.max_detections,
            "class_filter": self.config.class_filter,
            "decode_mode": self.config.decode_mode,
            "normalize_imagenet": self.config.normalize_imagenet,
            "model_path": self.model_path,
        }

    def get_last_result(self) -> Optional[DetectionResult]:
        return self._last_result

    def get_stats(self) -> Dict[str, Any]:
        avg = (
            self._total_processing_time / max(1, self._total_detections)
            if self._total_detections > 0
            else 0.0
        )
        return {
            "detector": self.name,
            "backend": "trained_onnx",
            "model": self._model_label(),
            "total_detections": self._total_detections,
            "avg_processing_time_ms": round(avg, 2),
            "last_result": self._last_result.to_dict() if self._last_result else None,
        }

    def reset(self) -> None:
        self._total_detections = 0
        self._total_processing_time = 0.0
        self._last_result = None
        self._log.debug("reset")

    def close(self) -> None:
        """Release the ONNX session (safe to call multiple times)."""
        self._session = None
        self._input_name = None
        self._output_names = []

    # ── session handling (lazy) ─────────────────────────────────────

    def _model_label(self) -> str:
        if self.model_path:
            return self.model_path.rsplit("/", 1)[-1]
        return "in-memory-session"

    def _ensure_session(self) -> Any:
        if self._session is not None:
            return self._session
        if not self.model_path:
            raise RuntimeError(
                f"{self.name}: no trained model loaded (no session, no model_path)"
            )
        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError(
                "onnxruntime is not installed — install the backend 'ml' extra "
                "(pip install '.[ml]') to run trained models"
            ) from exc

        sess_options = ort.SessionOptions()
        if self.config.intra_op_threads > 0:
            sess_options.intra_op_num_threads = self.config.intra_op_threads
        self._session = ort.InferenceSession(
            self.model_path,
            sess_options=sess_options,
            providers=self.config.onnx_providers,
        )
        self._output_names = [o.name for o in self._session.get_outputs()]
        self._log.info("model_loaded", path=self.model_path,
                       outputs=self._output_names)
        return self._session

    # ── preprocessing ───────────────────────────────────────────────

    def _preprocess(
        self, frame: np.ndarray
    ) -> Tuple[np.ndarray, Tuple[float, float], Tuple[float, float]]:
        """
        BGR frame → (1,3,H,W) float32 RGB /255 at input_size.
        Returns (tensor, (scale_x, scale_y), (pad_x, pad_y)) where
        scale maps frame pixels to model-input pixels per axis.

        decode_mode="rfdetr": direct STRETCH-resize to input_size,
        no letterbox, pad (0, 0), independent per-axis scales.
        Measured 2026-12-17 on the real best.onnx + real entry
        frames: letterbox gave max score ~0.005 (the grey bars are
        out-of-distribution for this model), stretch-resize gave
        max logit 1.38 (sigmoid ~0.80) with correct entry boxes.
        Normalized cxcywh boxes therefore map back by frame w/h
        independently (scale_x != scale_y on non-square frames).

        All other modes (yolov5/yolov8/direct): letterbox unchanged
        — uniform scale, grey (114) padding, scale_x == scale_y.
        """
        try:
            import cv2
        except ImportError as exc:
            raise RuntimeError(
                "opencv (cv2) is not installed — install the backend 'ml' extra "
                "to run trained models"
            ) from exc

        target_h, target_w = self.config.input_size
        h, w = frame.shape[:2]

        if self.config.decode_mode == "rfdetr":
            canvas = cv2.resize(
                frame, (target_w, target_h), interpolation=cv2.INTER_LINEAR
            )
            scale = (target_w / w, target_h / h)
            pad = (0.0, 0.0)
        else:
            s = min(target_w / w, target_h / h)
            new_w = min(target_w, max(1, int(round(w * s))))
            new_h = min(target_h, max(1, int(round(h * s))))
            resized = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
            pad_x = (target_w - new_w) / 2.0
            pad_y = (target_h - new_h) / 2.0
            canvas = np.full((target_h, target_w, 3), 114, dtype=np.uint8)
            canvas[int(round(pad_y)):int(round(pad_y)) + new_h,
                   int(round(pad_x)):int(round(pad_x)) + new_w] = resized
            scale = (s, s)
            pad = (pad_x, pad_y)

        rgb = canvas[:, :, ::-1]  # BGR → RGB
        tensor = rgb.transpose(2, 0, 1).astype(np.float32) / 255.0
        if self.config.normalize_imagenet:
            # RF-DETR exports expect ImageNet-normalized input
            # (rfdetr/export/_runtime/preprocess.py).
            mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)[:, None, None]
            std = np.array([0.229, 0.224, 0.225], dtype=np.float32)[:, None, None]
            tensor = (tensor - mean) / std
        return tensor[None], scale, pad

    # ── decoding ────────────────────────────────────────────────────

    def _decode_outputs(
        self,
        outputs: List[np.ndarray],
        scale,  # float (uniform letterbox) or (scale_x, scale_y) stretch
        pad: Tuple[float, float],
        frame_width: int,
        frame_height: int,
        conf_threshold: float,
        nms_iou: float,
        class_filter: Optional[List[str]],
    ) -> Tuple[List[DetectionBox], List[str], List[float]]:
        if self.config.decode_mode not in ("direct", "rfdetr", "yolov8", "yolov5"):
            # Phase 44: a typo'd decode_mode silently fell through to
            # the yolov5 anchor decode — wrong boxes, no error.
            raise ValueError(
                f"unknown decode_mode {self.config.decode_mode!r}: "
                "expected yolov5|yolov8|direct|rfdetr"
            )
        if self.config.decode_mode == "direct":
            all_preds = [self._decode_direct(o) for o in outputs]
        elif self.config.decode_mode == "rfdetr":
            all_preds = [self._decode_rfdetr(outputs)]
        elif self.config.decode_mode == "yolov8":
            all_preds = [self._decode_yolov8(o) for o in outputs]
        else:
            all_preds = [
                self._decode_yolov5_head(out, anchors, stride)
                for out, anchors, stride in zip(outputs, self.config.anchors, self.config.strides)
            ]
        # each pred: (N, 6) → x1,y1,x2,y2,conf,class_id (model-input coords)
        preds = np.concatenate(all_preds, axis=0) if all_preds else np.zeros((0, 6))

        keep_classes = None
        if class_filter is not None:
            # Phase 44: an explicit EMPTY filter means keep NOTHING;
            # truthiness made [] mean keep-everything.
            keep_classes = {self.config.classes.index(c) for c in class_filter
                            if c in self.config.classes}

        boxes: List[DetectionBox] = []
        labels: List[str] = []
        confidences: List[float] = []

        if preds.shape[0] == 0:
            return boxes, labels, confidences

        # Phase 44: drop non-finite / out-of-range rows centrally.
        # NaN boxes passed the fx2<=fx1 check (False for NaN) and
        # shipped; inf confidence passed any threshold; a negative
        # class_id indexed classes[-1] (the LAST class) as its label.
        finite = np.isfinite(preds).all(axis=1)
        preds = preds[finite]
        if preds.shape[0] == 0:
            return boxes, labels, confidences
        preds = preds[(preds[:, 5] >= 0)
                      & (preds[:, 5] == np.floor(preds[:, 5]))
                      & (preds[:, 4] >= 0.0) & (preds[:, 4] <= 1.0)]
        if preds.shape[0] == 0:
            return boxes, labels, confidences
        for class_id in np.unique(preds[:, 5].astype(int)):
            cid = int(class_id)
            if cid < 0 or (keep_classes is not None and cid not in keep_classes):
                continue
            cls_preds = preds[preds[:, 5] == class_id]
            cls_preds = cls_preds[cls_preds[:, 4] >= conf_threshold]
            if cls_preds.shape[0] == 0:
                continue
            scale_x, scale_y = (
                (float(scale[0]), float(scale[1]))
                if isinstance(scale, (tuple, list))
                else (float(scale), float(scale))
            )
            for idx in self._nms(cls_preds[:, :4], cls_preds[:, 4], nms_iou):
                x1, y1, x2, y2 = cls_preds[idx, :4]
                # undo preprocess → frame coords: letterbox has
                # pad + uniform scale; rfdetr stretch has pad (0,0)
                # and independent per-axis scales.
                fx1 = max(0.0, (x1 - pad[0]) / scale_x)
                fy1 = max(0.0, (y1 - pad[1]) / scale_y)
                fx2 = min(float(frame_width), (x2 - pad[0]) / scale_x)
                fy2 = min(float(frame_height), (y2 - pad[1]) / scale_y)
                if fx2 <= fx1 or fy2 <= fy1:
                    continue
                conf = float(cls_preds[idx, 4])
                label = self.config.classes[cid] if cid < len(self.config.classes) else f"class_{cid}"
                boxes.append(DetectionBox(
                    x=fx1, y=fy1, width=fx2 - fx1, height=fy2 - fy1,
                    confidence=conf, label=label,
                ))
                labels.append(label)
                confidences.append(conf)

        # cap + sort by confidence desc
        order = np.argsort([-b.confidence for b in boxes])[: max(0, int(self.config.max_detections))]
        boxes = [boxes[i] for i in order]
        labels = [labels[i] for i in order]
        confidences = [confidences[i] for i in order]
        return boxes, labels, confidences

    @staticmethod
    def _sigmoid(x: np.ndarray) -> np.ndarray:
        return 1.0 / (1.0 + np.exp(-x))

    def _decode_yolov5_head(
        self, head: np.ndarray, anchors: List[Tuple[int, int]], stride: int
    ) -> np.ndarray:
        """
        Decode one YOLOv5-style anchor head: (B, 3*(4+C), H, W)
        → (N, 6) [x1,y1,x2,y2,conf,class_id] in model-input pixels.
        """
        b, _, gh, gw = head.shape
        num_classes = len(self.config.classes)
        head = head.reshape(b, 3, 4 + num_classes, gh, gw).transpose(0, 1, 3, 4, 2)
        pred = head[0]  # batch 0

        grid_y, grid_x = np.meshgrid(np.arange(gh), np.arange(gw), indexing="ij")
        grid = np.stack([grid_x, grid_y], axis=-1)[None, None]  # (1,1,gh,gw,2)

        xy = (self._sigmoid(pred[..., 0:2]) * 2.0 - 0.5 + grid) * stride
        anchor = np.array(anchors, dtype=np.float32).reshape(1, 3, 1, 1, 2)
        wh = (self._sigmoid(pred[..., 2:4]) * 2.0) ** 2 * anchor

        cls_scores = self._sigmoid(pred[..., 4:])
        class_id = cls_scores.argmax(axis=-1)
        conf = cls_scores.max(axis=-1)

        x1y1 = xy - wh / 2.0
        x2y2 = xy + wh / 2.0
        out = np.concatenate(
            [x1y1, x2y2, conf[..., None], class_id[..., None].astype(np.float32)],
            axis=-1,
        )
        return out.reshape(-1, 6)

    def _decode_yolov8(self, out: np.ndarray) -> np.ndarray:
        """
        Decode an ultralytics-exported YOLOv8 ONNX output.

        The exported graph (``model.export(format="onnx")``) emits ONE
        tensor of shape (B, 4+num_classes, N): rows 0..3 are the DECODED
        xyxy box corners in model-input pixels, rows 4.. are the
        sigmoided class scores. Verified against ultralytics 8.4.182
        (the version pinned in training/requirements-train.txt).
        (B, N, 4+num_classes) transposed layouts are accepted too.

        Returns (N, 6) [x1,y1,x2,y2,conf,class_id] in model-input pixels.
        """
        arr = np.asarray(out)
        if arr.ndim != 3 or arr.shape[0] < 1:
            raise ValueError(
                f"yolov8 decode expects a (B, 4+C, N) or (B, N, 4+C) "
                f"tensor, got shape {arr.shape}"
            )
        num_classes = len(self.config.classes)
        want = 4 + num_classes
        head = arr[0]  # batch 0
        if head.shape[0] == want:
            pass  # (4+C, N) — the standard ultralytics layout
        elif head.shape[-1] == want:
            head = head.T  # (N, 4+C) → (4+C, N)
        else:
            raise ValueError(
                f"yolov8 decode: no axis of length {want} (4+{num_classes} "
                f"classes) in output shape {arr.shape} — wrong decode_mode "
                f"or wrong model?"
            )
        if head.shape[1] == 0:
            return np.zeros((0, 6), dtype=np.float64)
        boxes_xyxy = head[0:4, :].T          # (N, 4)
        scores = head[4:4 + num_classes, :].T  # (N, C), already sigmoided
        class_id = scores.argmax(axis=1)
        conf = scores.max(axis=1)
        out6 = np.concatenate(
            [boxes_xyxy,
             conf[:, None],
             class_id[:, None].astype(np.float32)],
            axis=1,
        )
        return out6

    def _decode_direct(self, head: np.ndarray) -> np.ndarray:
        """Passthrough decode: head already (B, N, 6) xyxy+conf+class_id."""
        return np.asarray(head[0]).reshape(-1, 6)

    def _session_output_names(self) -> List[str]:
        """Output names for rfdetr matching, from cache or live session."""
        if self._output_names:
            return list(self._output_names)
        try:
            return [o.name for o in self._session.get_outputs()]
        except Exception:
            return []

    def _match_rfdetr_pair_by_shape(
        self, outputs: List[np.ndarray]
    ) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
        """Shape fallback for a name-less rfdetr graph (Phase 36, L-8).

        Returns the (dets, labels) pair ONLY when exactly one ordered
        pair of outputs is jointly consistent: dets (B,Q,4), labels
        (B,Q,C'+1) with the same B and Q, where C' is the configured
        class count (the +1 is the background slot). Zero pairs or
        more than one pair -> (None, None) and the caller raises
        instead of guessing. The ambiguity case is real: with 3
        classes, labels are (B,Q,4) too, so shape alone cannot tell
        dets from labels — a named graph is required there.
        """
        num_classes = len(self.config.classes)
        arrays = [np.asarray(o) for o in outputs]
        pairs: List[Tuple[int, int]] = []
        for i, d in enumerate(arrays):
            if d.ndim != 3 or d.shape[-1] != 4:
                continue
            for j, lab in enumerate(arrays):
                if j == i or lab.ndim != 3:
                    continue
                if lab.shape[-1] != num_classes + 1:
                    continue
                if lab.shape[0] != d.shape[0] or lab.shape[1] != d.shape[1]:
                    continue
                pairs.append((i, j))
        if len(pairs) != 1:
            return None, None
        i, j = pairs[0]
        return outputs[i], outputs[j]

    def _decode_rfdetr(self, outputs: List[np.ndarray]) -> np.ndarray:
        """Decode an RF-DETR export → (N, 6) xyxy+conf+class_id, model-input pixels.

        Expects the raw pair: dets (B,Q,4) normalized cxcywh and labels
        (B,Q,C) raw logits with background in the last slot (rfdetr 1.11.2
        export layout). Mirrors rfdetr's PostProcess._select_topk: per-class
        sigmoid, drop bg, global ranking over Q*C' query/class pairs — a
        per-query argmax would drop extra classes a query scores on.
        Output tensors are matched by EXACT name ("dets"/"labels",
        case-insensitive) with a shape-based fallback that only fires
        when exactly one (dets, labels) pair is jointly consistent
        (dets (B,Q,4), labels (B,Q,C'+1) with the same B/Q — the +1 is
        the background slot). Substring matching ("det" in name) and
        the old shape fallback (any (*,*,4) = dets, any other 3-D
        array = labels) were removed in Phase 36 (L-8): both could
        silently swap the tensors — e.g. a 3-class model makes labels
        (B,Q,4), indistinguishable from dets by shape alone. When the
        pair is ambiguous or absent, decode raises instead of guessing.

        NOTE on the draft (drafts/aegis-rfdetr-decode-patch.md §1e):
        ranking uses a full descending argsort instead of the draft's
        argpartition(-Q*C'), which is an edge-case hazard when Q*C'
        equals the flat length. Semantics are identical; Q*C' is
        small (e.g. 300 queries × 2 classes = 600 pairs).

        Reachable only with decode_mode="rfdetr" — selected by the
        registry "killfeed" entry since the 2026-12-17 best.onnx
        smoke test (single class, labels (1,300,2)), inert while
        VISION_MODEL_PATH is unset/missing. The labels width MUST
        equal len(classes)+1 (background slot); a mismatch raises
        instead of silently mislabelling class_id 0 (e.g. the old
        2-class panel/entry config against the single-class model
        would have called every entry box "killfeed_panel").
        """
        names = self._session_output_names()
        dets = labels = None
        for out, name in zip(outputs, names):
            # Phase 36 (L-8): EXACT name match only. The old substring
            # test ("det" in name / "label" in name) would accept
            # "detections", "label_scores" or any other near-miss and
            # silently decode the wrong tensor as dets/labels.
            n = (name or "").strip().lower()
            if n == "dets" and dets is None:
                dets = out
            elif n == "labels" and labels is None:
                labels = out
        if dets is None or labels is None:  # name-less graph: shape pair
            dets, labels = self._match_rfdetr_pair_by_shape(outputs)
        if dets is None or labels is None:
            raise ValueError(
                "rfdetr decode needs dets (B,Q,4) + labels (B,Q,C); got "
                + str([getattr(o, "shape", None) for o in outputs])
            )
        labels_arr = np.asarray(labels)
        want_width = len(self.config.classes) + 1  # + background slot
        if labels_arr.ndim != 3 or labels_arr.shape[-1] != want_width:
            raise ValueError(
                f"rfdetr decode: labels shape {labels_arr.shape} does not "
                f"match {len(self.config.classes)} configured class(es) + "
                f"background (want (B,Q,{want_width})) — wrong classes "
                f"config for this model?"
            )
        dets_arr = np.asarray(dets)
        if (dets_arr.ndim != 3 or dets_arr.shape[-1] != 4
                or dets_arr.shape[0] != labels_arr.shape[0]
                or dets_arr.shape[1] != labels_arr.shape[1]):
            # Named outputs skip the shape-pair fallback's same-Q
            # check, so a malformed graph could reach d[qi] below
            # and die with IndexError (labels Q > dets Q) or
            # silently ignore extra dets queries (dets Q > labels Q).
            raise ValueError(
                f"rfdetr decode: dets/labels query count mismatch — "
                f"dets shape {dets_arr.shape}, labels shape "
                f"{labels_arr.shape} (want the same Q in (B,Q,4) and "
                f"(B,Q,{want_width})) — malformed graph?"
            )
        h, w = self.config.input_size
        d = np.asarray(dets[0], dtype=np.float64)                    # (Q,4)
        scores = self._sigmoid(np.asarray(labels[0], dtype=np.float64)[..., :-1])
        qn, cn = scores.shape                                        # (Q, C')
        if qn == 0 or cn == 0:
            return np.zeros((0, 6), dtype=np.float64)
        flat = scores.reshape(-1)
        order = np.argsort(-flat)  # score desc, all Q*C' pairs
        qi, ci = np.unravel_index(order, (qn, cn))
        b = d[qi]                                                    # (N,4) cxcywh
        x1 = (b[:, 0] - b[:, 2] / 2) * w
        y1 = (b[:, 1] - b[:, 3] / 2) * h
        x2 = (b[:, 0] + b[:, 2] / 2) * w
        y2 = (b[:, 1] + b[:, 3] / 2) * h
        return np.stack(
            [x1, y1, x2, y2, flat[order], ci.astype(np.float64)], axis=1
        )

    @staticmethod
    def _nms(boxes: np.ndarray, scores: np.ndarray, iou_threshold: float) -> List[int]:
        """Classic per-call NMS (boxes already single-class)."""
        if boxes.shape[0] == 0:
            return []
        x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
        areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
        order = scores.argsort()[::-1]
        keep: List[int] = []
        while order.size > 0:
            i = int(order[0])
            keep.append(i)
            xx1 = np.maximum(x1[i], x1[order[1:]])
            yy1 = np.maximum(y1[i], y1[order[1:]])
            xx2 = np.minimum(x2[i], x2[order[1:]])
            yy2 = np.minimum(y2[i], y2[order[1:]])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            iou = inter / np.maximum(areas[i] + areas[order[1:]] - inter, 1e-9)
            order = order[1:][iou <= iou_threshold]
        return keep
