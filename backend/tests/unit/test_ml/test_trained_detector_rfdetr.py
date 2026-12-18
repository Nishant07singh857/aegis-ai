# backend/tests/unit/test_ml/test_trained_detector_rfdetr.py
"""
Phase 33 W4 RF-DETR decode + Track A best.onnx integration (2026-12-17).

What this proves, and what it does NOT prove:

Proves (all with synthetic/mock tensors — NO real model file):
  1. decode_mode="rfdetr" decodes the rfdetr 1.11.2 export layout:
     dets (B,Q,4) normalized cxcywh + labels (B,Q,C) raw logits,
     background = last slot, dropped. Per-class sigmoid + GLOBAL
     ranking over Q*C' pairs: one query scoring high on BOTH
     classes yields TWO boxes (a per-query argmax would drop one).
  2. cxcywh -> xyxy in model-input pixels (384 default here), and
     stretch-resize preprocess + per-axis coordinate unmapping on
     non-square frames (letterbox measured max score ~0.005 on the
     real model; stretch measured sigmoid ~0.80 — see registry.py).
  3. normalize_imagenet=True applies ImageNet mean/std after /255;
     the default (False) path is byte-identical to before.
  4. A mocked ONNX session runs end-to-end through detect() with
     the rfdetr config — the placeholder the patch was tested
     against. The mock is labelled as such everywhere; it is NOT
     best.onnx and proves nothing about real-model accuracy.
  5. REGISTRY FLIP (2026-12-17 smoke test): registry "killfeed" is
     rfdetr / ["killfeed_entry"] / normalize_imagenet / (384,384) —
     the real best.onnx is SINGLE class, labels (1,300,2) =
     entry + background. Without VISION_MODEL_PATH the live path
     is unchanged (no detector -> heuristic fallback), and the
     TrainedDetector generic default is still yolov5/normalize=False.
  6. YOLO26 fallback: a YOLO26 ultralytics export shares the
     yolov8 single-output layout (B, 4+C, N); the existing yolov8
     decode turns it into panel/entry boxes. This test uses a
     synthetic tensor in that layout, NOT a real YOLO26 file.

Real-model behaviour is covered only by the env-guarded test at the
bottom (skipped unless VISION_MODEL_PATH points at a real file;
best.onnx is deliberately NOT in this repo). Synthetic tests prove
decode/preprocess/config math, not detection accuracy.
"""

import os
from types import SimpleNamespace

import numpy as np
import pytest

from app.ml.registry import (
    DETECTOR_MODEL_CONFIG,
    VisionModelRegistry,
)
from app.ml.trained_detector import (
    KILLFEED_DEFAULT_CLASSES,
    KILLFEED_RFDETR_CLASSES,
    TrainedDetector,
    TrainedDetectorConfig,
)


def _make_rfdetr_detector(**overrides):
    kwargs = dict(
        classes=list(KILLFEED_DEFAULT_CLASSES),
        decode_mode="rfdetr",
        normalize_imagenet=True,
        input_size=(384, 384),
        conf_threshold=0.5,
        nms_iou=1.0,  # no NMS suppression in decode tests
    )
    kwargs.update(overrides)
    cfg = TrainedDetectorConfig(**kwargs)
    return TrainedDetector(name="test_rfdetr", config=cfg)


def _rfdetr_outputs():
    """Synthetic rfdetr-style pair: dets (1,4,4), labels (1,4,3).

    Classes: 0=killfeed_panel, 1=killfeed_entry, 2=background (dropped).
    Query 2 scores high on BOTH classes — the global top-k case.
    Query 3 is all-low and must be thresholded out.
    """
    dets = np.array([[
        [0.25, 0.25, 0.50, 0.25],   # q0 -> model (0, 48, 192, 144)
        [0.75, 0.50, 0.25, 0.50],   # q1 -> model (240, 96, 336, 288)
        [0.50, 0.50, 0.20, 0.20],   # q2 -> model (153.6, 153.6, 230.4, 230.4)
        [0.10, 0.10, 0.10, 0.10],   # q3 -> low scores, filtered out
    ]], dtype=np.float32)
    labels = np.array([[
        [2.0, -1.0, -5.0],    # q0: panel 0.881, entry 0.269
        [-2.0, 3.0, 0.0],     # q1: panel 0.119, entry 0.953
        [4.0, 3.5, -10.0],    # q2: panel 0.982, entry 0.971 (BOTH kept)
        [-5.0, -5.0, 5.0],    # q3: real classes ~0.007, bg high (dropped)
    ]], dtype=np.float32)
    return [dets, labels]


def _decode(det, outputs):
    return det._decode_outputs(
        outputs, scale=1.0, pad=(0.0, 0.0),
        frame_width=384, frame_height=384,
        conf_threshold=0.5, nms_iou=1.0, class_filter=None,
    )


@pytest.mark.unit
@pytest.mark.ml
class TestRfdetrDecode:
    """decode_mode='rfdetr' turns dets+labels into boxes."""

    def test_sigmoid_bg_drop_and_xyxy(self):
        det = _make_rfdetr_detector()
        raw = det._decode_rfdetr(_rfdetr_outputs())
        # Raw rows are score-desc across ALL Q*C' pairs.
        assert raw.shape[1] == 6
        top = raw[0]
        assert top[5] == pytest.approx(0)            # q2, panel
        assert top[4] == pytest.approx(0.982014, abs=1e-4)
        assert top[0:4] == pytest.approx((153.6, 153.6, 230.4, 230.4))
        # Background slot never appears as a class id.
        assert set(raw[:, 5].astype(int)) <= {0, 1}
        # No score equals sigmoid(bg) of any query: bg is dropped,
        # not relabelled (q3's bg logit 5.0 -> 0.993 would stand out).
        assert not np.any(np.isclose(raw[:, 4], 0.993307, atol=1e-4))

    def test_one_query_two_classes_not_argmax_dropped(self):
        """The point of global top-k: q2 yields panel AND entry boxes."""
        det = _make_rfdetr_detector()
        boxes, labels, confs = _decode(det, _rfdetr_outputs())
        assert len(boxes) == 4  # q0-panel, q1-entry, q2-panel, q2-entry
        by_label = {}
        for b, lb, c in zip(boxes, labels, confs):
            by_label.setdefault(lb, []).append((b, c))
        assert len(by_label["killfeed_panel"]) == 2
        assert len(by_label["killfeed_entry"]) == 2
        q2_panel = [b for b, _ in by_label["killfeed_panel"]
                    if abs(b.x - 153.6) < 1e-6][0]
        q2_entry = [b for b, _ in by_label["killfeed_entry"]
                    if abs(b.x - 153.6) < 1e-6][0]
        assert (q2_panel.x, q2_panel.y,
                q2_panel.x + q2_panel.width,
                q2_panel.y + q2_panel.height) == pytest.approx(
            (153.6, 153.6, 230.4, 230.4))
        assert (q2_entry.x, q2_entry.y) == pytest.approx((153.6, 153.6))

    def test_named_outputs_matched_not_positional(self):
        """Outputs arriving as [labels, dets] still decode via names."""
        session = SimpleNamespace(get_outputs=lambda: [
            SimpleNamespace(name="labels"),
            SimpleNamespace(name="dets"),
        ])
        det = _make_rfdetr_detector()
        det._session = session  # injected mock session (not a real model)
        dets, labels = _rfdetr_outputs()
        boxes, lbls, _ = _decode(det, [labels, dets])
        assert len(boxes) == 4
        assert set(lbls) == {"killfeed_panel", "killfeed_entry"}

    def test_shape_fallback_without_session_names(self):
        """No session at all -> shape fallback ((*,*,4) = dets)."""
        det = _make_rfdetr_detector()  # session=None, no output names
        boxes, _, _ = _decode(det, _rfdetr_outputs())
        assert len(boxes) == 4

    def test_missing_output_raises_clear_error(self):
        det = _make_rfdetr_detector()
        dets, _ = _rfdetr_outputs()
        with pytest.raises(ValueError, match="rfdetr decode needs"):
            det._decode_rfdetr([dets])

    def test_stretch_unmapping_non_square_frame(self):
        """Normalized cxcywh maps back by frame w/h independently.

        Frame 1280x720 stretch-resized to 384x384: scale_x=0.3,
        scale_y=384/720. Box cx=cy=0.5, w=h=0.5 -> model xyxy
        (96,96,288,288) -> frame (320,180,960,540). A uniform-scale
        (letterbox) unmap would give different y — this is the
        regression test for the 2026-12-17 preprocess fix.
        """
        det = _make_rfdetr_detector(classes=list(KILLFEED_RFDETR_CLASSES))
        dets = np.array([[[0.5, 0.5, 0.5, 0.5]]], dtype=np.float32)
        labels = np.array([[[4.0, -5.0]]], dtype=np.float32)  # entry + bg
        boxes, lbls, _ = det._decode_outputs(
            [dets, labels], scale=(384 / 1280, 384 / 720), pad=(0.0, 0.0),
            frame_width=1280, frame_height=720,
            conf_threshold=0.5, nms_iou=1.0, class_filter=None,
        )
        assert len(boxes) == 1
        assert lbls == ["killfeed_entry"]
        b = boxes[0]
        assert (b.x, b.y, b.x + b.width, b.y + b.height) == pytest.approx(
            (320.0, 180.0, 960.0, 540.0))

    def test_single_class_labels_width_two(self):
        """Real best.onnx contract: labels (1,4,2) = entry + background."""
        det = _make_rfdetr_detector(classes=list(KILLFEED_RFDETR_CLASSES))
        dets = np.array([[
            [0.10, 0.40, 0.16, 0.03],
            [0.10, 0.45, 0.16, 0.03],
            [0.50, 0.50, 0.20, 0.20],
            [0.90, 0.90, 0.05, 0.05],
        ]], dtype=np.float32)
        labels = np.array([[
            [1.38, -2.0],    # sigmoid 0.799 — the measured smoke logit
            [0.5, 0.0],      # 0.622
            [-5.0, 5.0],     # entry low, bg high (dropped)
            [-1.0, 2.0],     # 0.269, below threshold
        ]], dtype=np.float32)
        boxes, lbls, confs = det._decode_outputs(
            [dets, labels], scale=(384 / 1280, 384 / 720), pad=(0.0, 0.0),
            frame_width=1280, frame_height=720,
            conf_threshold=0.5, nms_iou=1.0, class_filter=None,
        )
        assert lbls == ["killfeed_entry", "killfeed_entry"]
        assert confs[0] == pytest.approx(0.799, abs=1e-3)
        # cx=0.10,w=0.16 -> x 0.02*1280=25.6; cy=0.40,h=0.03 -> y 0.385*720
        assert boxes[0].x == pytest.approx(25.6)
        assert boxes[0].y == pytest.approx(277.2)
        assert boxes[0].width == pytest.approx(204.8)
        assert boxes[0].height == pytest.approx(21.6)

    def test_labels_width_mismatch_raises_not_mislabels(self):
        """2-class config vs single-class labels must raise, not call
        every entry box killfeed_panel (the pre-flip bug)."""
        det = _make_rfdetr_detector()  # panel+entry config
        dets = np.zeros((1, 2, 4), dtype=np.float32)
        labels = np.zeros((1, 2, 2), dtype=np.float32)  # entry+bg only
        det._output_names = ["dets", "labels"]
        with pytest.raises(ValueError, match="does not match"):
            det._decode_rfdetr([dets, labels])

    def test_dets_labels_q_mismatch_raises_value_error(self):
        """Named dets/labels with different Q is a malformed graph:
        clear ValueError, not IndexError from indexing dets with
        label-query indices (labels Q > dets Q case)."""
        det = _make_rfdetr_detector()
        dets = np.zeros((1, 2, 4), dtype=np.float32)
        labels = np.zeros((1, 4, 3), dtype=np.float32)  # panel+entry+bg
        det._output_names = ["dets", "labels"]
        with pytest.raises(ValueError, match="query count mismatch"):
            det._decode_rfdetr([dets, labels])

    def test_conf_threshold_filters(self):
        det = _make_rfdetr_detector()
        boxes, _, _ = det._decode_outputs(
            _rfdetr_outputs(), scale=1.0, pad=(0.0, 0.0),
            frame_width=384, frame_height=384,
            conf_threshold=0.99, nms_iou=1.0, class_filter=None,
        )
        assert boxes == []


@pytest.mark.unit
@pytest.mark.ml
class TestRfdetrPreprocess:
    """ImageNet normalisation only when explicitly enabled."""

    def test_imagenet_branch(self):
        det = _make_rfdetr_detector()
        frame = np.zeros((384, 384, 3), dtype=np.uint8)
        frame[:, :] = (0, 0, 255)  # solid red in BGR -> RGB (1, 0, 0)
        tensor, scale, pad = det._preprocess(frame)
        assert tensor.shape == (1, 3, 384, 384)
        assert scale == pytest.approx((1.0, 1.0))
        assert pad == pytest.approx((0.0, 0.0))
        assert tensor[0, 0, 0, 0] == pytest.approx((1 - 0.485) / 0.229)
        assert tensor[0, 1, 0, 0] == pytest.approx((0 - 0.456) / 0.224)
        assert tensor[0, 2, 0, 0] == pytest.approx((0 - 0.406) / 0.225)

    def test_default_path_unchanged_plain_div255(self):
        det = _make_rfdetr_detector(normalize_imagenet=False)
        frame = np.zeros((384, 384, 3), dtype=np.uint8)
        frame[:, :] = (0, 0, 255)
        tensor, _, _ = det._preprocess(frame)
        assert tensor[0, 0, 0, 0] == pytest.approx(1.0)
        assert tensor[0, 1, 0, 0] == pytest.approx(0.0)
        assert tensor[0, 2, 0, 0] == pytest.approx(0.0)

    def test_rfdetr_stretch_no_letterbox_bars_non_square(self):
        """720x1280 frame -> 384x384 stretch: no grey bars, per-axis scale."""
        det = _make_rfdetr_detector(classes=list(KILLFEED_RFDETR_CLASSES))
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        frame[:, :] = (0, 0, 255)  # solid red BGR
        tensor, scale, pad = det._preprocess(frame)
        assert tensor.shape == (1, 3, 384, 384)
        assert scale == pytest.approx((384 / 1280, 384 / 720))
        assert pad == (0.0, 0.0)
        # Corners are image content (red), NOT letterbox grey (114):
        # top-left under letterbox would be grey padding.
        assert tensor[0, 0, 0, 0] == pytest.approx((1 - 0.485) / 0.229)
        assert tensor[0, 0, -1, -1] == pytest.approx((1 - 0.485) / 0.229)

    def test_yolov8_letterbox_unchanged(self):
        """YOLO path keeps letterbox: uniform scale + grey pad bars."""
        cfg = TrainedDetectorConfig(
            classes=list(KILLFEED_DEFAULT_CLASSES), decode_mode="yolov8",
            input_size=(640, 640),
        )
        det = TrainedDetector(name="test_yolo_letterbox", config=cfg)
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        frame[:, :] = (0, 0, 255)
        tensor, scale, pad = det._preprocess(frame)
        assert tensor.shape == (1, 3, 640, 640)
        assert scale == pytest.approx((0.5, 0.5))
        assert pad == pytest.approx((0.0, 140.0))
        assert tensor[0, 0, 0, 0] == pytest.approx(114 / 255)  # grey bar
        assert tensor[0, 0, 320, 320] == pytest.approx(1.0)    # red centre


@pytest.mark.unit
@pytest.mark.ml
class TestRfdetrMockSessionEndToEnd:
    """detect() through a MOCKED ort session (placeholder, not best.onnx)."""

    async def test_detect_with_mock_session(self):
        dets, labels = _rfdetr_outputs()
        seen = {}

        class _MockSession:
            def get_inputs(self):
                return [SimpleNamespace(name="input")]
            def get_outputs(self):
                return [SimpleNamespace(name="dets"),
                        SimpleNamespace(name="labels")]
            def run(self, _names, inputs):
                seen["tensor"] = inputs["input"]
                return [dets, labels]

        det = _make_rfdetr_detector()
        det._session = _MockSession()
        frame = np.zeros((640, 640, 3), dtype=np.uint8)
        result = await det.detect(frame)
        assert result.is_successful
        assert len(result.boxes) == 4
        # Input was ImageNet-normalised: black frame -> (0-0.485)/0.229.
        assert seen["tensor"].shape == (1, 3, 384, 384)
        assert float(seen["tensor"][0, 0].mean()) == pytest.approx(
            (0 - 0.485) / 0.229)
        # Stretch undo (square frame: uniform 640 -> 384, scale 0.6);
        # q0 model box (0, 48, 192, 144) lands at frame (0, 80, 320, 240).
        panel_boxes = [b for b, lb in zip(result.boxes, result.labels)
                       if lb == "killfeed_panel"]
        assert any((b.x, b.y, b.x + b.width, b.y + b.height)
                   == pytest.approx((0.0, 80.0, 320.0, 240.0))
                   for b in panel_boxes)


@pytest.mark.unit
@pytest.mark.ml
class TestRfdetrRegistryFlip:
    """Registry killfeed = rfdetr since 2026-12-17 smoke test; no
    model file still means no detector (heuristic fallback)."""

    def test_defaults_are_not_rfdetr(self):
        cfg = TrainedDetectorConfig()
        assert cfg.decode_mode == "yolov5"
        assert cfg.normalize_imagenet is False

    def test_registry_killfeed_is_rfdetr_single_class(self):
        cfg = DETECTOR_MODEL_CONFIG["killfeed"]
        assert cfg["decode_mode"] == "rfdetr"
        assert cfg["classes"] == ["killfeed_entry"]
        assert cfg["normalize_imagenet"] is True
        assert cfg["input_size"] == (384, 384)

    def test_registry_get_detector_applies_rfdetr_config(self, monkeypatch, tmp_path):
        fake_onnx = tmp_path / "best.onnx"
        fake_onnx.write_bytes(b"not-a-real-model")
        monkeypatch.setenv("VISION_MODEL_PATH", str(fake_onnx))
        reg = VisionModelRegistry()
        monkeypatch.setattr(reg, "_session", object())  # skip real load
        det = reg.get_detector("killfeed")
        assert det is not None
        assert det.config.decode_mode == "rfdetr"
        assert det.config.classes == ["killfeed_entry"]
        assert det.config.class_filter == ["killfeed_entry"]
        assert det.config.normalize_imagenet is True
        assert det.config.input_size == (384, 384)

    def test_registry_yolov8_override_still_reachable(self, monkeypatch, tmp_path):
        """YOLO26/YOLOv8 fallback: explicit override restores the
        2-class yolov8 decode (panel+entry) unchanged."""
        fake_onnx = tmp_path / "killfeed.onnx"
        fake_onnx.write_bytes(b"not-a-real-model")
        monkeypatch.setenv("VISION_MODEL_PATH", str(fake_onnx))
        reg = VisionModelRegistry()
        monkeypatch.setattr(reg, "_session", object())
        det = reg.get_detector(
            "killfeed", decode_mode="yolov8",
            classes=list(KILLFEED_DEFAULT_CLASSES),
            class_filter=list(KILLFEED_DEFAULT_CLASSES),
            normalize_imagenet=False, input_size=(640, 640),
        )
        assert det.config.decode_mode == "yolov8"
        assert det.config.classes == ["killfeed_panel", "killfeed_entry"]
        assert det.config.normalize_imagenet is False
        assert det.config.input_size == (640, 640)

    def test_no_model_still_no_detector(self, monkeypatch):
        monkeypatch.delenv("VISION_MODEL_PATH", raising=False)
        reg = VisionModelRegistry()
        assert reg.has_model() is False
        assert reg.get_detector("killfeed") is None


@pytest.mark.unit
@pytest.mark.ml
class TestYolo26FallbackStillDecodable:
    """YOLO26 (ultralytics export) plugs into the EXISTING yolov8 decode.

    YOLO26 exports the same single-output (B, 4+C, N) layout as
    YOLOv8 — decoded xyxy + sigmoided scores. This test feeds a
    synthetic tensor in exactly that layout; it is NOT a real
    YOLO26 file and proves decode compatibility, not YOLO26 quality.
    """

    def test_yolov8_layout_yields_panel_and_entry(self):
        cfg = TrainedDetectorConfig(
            classes=list(KILLFEED_DEFAULT_CLASSES),
            decode_mode="yolov8",
            conf_threshold=0.0,
            nms_iou=1.0,
        )
        det = TrainedDetector(name="test_yolo26_fallback", config=cfg)
        out = np.zeros((1, 6, 64), dtype=np.float32)
        out[0, 4:, :] = 0.01
        out[0, 0:4, 0] = [100.0, 50.0, 300.0, 90.0]    # entry row
        out[0, 4:6, 0] = [0.05, 0.92]                  # -> killfeed_entry
        out[0, 0:4, 1] = [90.0, 40.0, 320.0, 200.0]    # panel
        out[0, 4:6, 1] = [0.88, 0.10]                  # -> killfeed_panel
        boxes, labels, confs = det._decode_outputs(
            [out], scale=1.0, pad=(0.0, 0.0),
            frame_width=640, frame_height=640,
            conf_threshold=0.5, nms_iou=1.0, class_filter=None,
        )
        assert len(boxes) == 2
        by_label = {lb: (b, c) for b, lb, c in zip(boxes, labels, confs)}
        entry_box, entry_conf = by_label["killfeed_entry"]
        assert (entry_box.x, entry_box.y,
                entry_box.x + entry_box.width,
                entry_box.y + entry_box.height) == pytest.approx(
            (100.0, 50.0, 300.0, 90.0))
        assert entry_conf == pytest.approx(0.92)
        assert by_label["killfeed_panel"][1] == pytest.approx(0.88)


@pytest.mark.unit
@pytest.mark.ml
class TestRealBestOnnxGuarded:
    """Real-model check, ONLY when VISION_MODEL_PATH points at a real
    file (best.onnx is never committed to this repo). Skipped by
    default in CI / full-suite runs."""

    async def test_real_model_via_registry(self):
        path = os.environ.get("VISION_MODEL_PATH", "")
        if not path or not os.path.isfile(path):
            pytest.skip("VISION_MODEL_PATH unset/missing — no real model")
        pytest.importorskip("onnxruntime")
        pytest.importorskip("cv2")
        reg = VisionModelRegistry()
        det = reg.get_detector("killfeed")
        assert det is not None
        assert det.config.decode_mode == "rfdetr"
        assert det.config.classes == ["killfeed_entry"]
        frame = np.zeros((720, 1280, 3), dtype=np.uint8)  # blank frame
        result = await det.detect(frame)
        # Blank frame: no high-confidence false boxes allowed.
        assert all(c < 0.5 for c in result.confidences)
        assert set(result.labels) <= {"killfeed_entry"}
