# backend/app/ml/registry.py
"""
AEGIS AI - Vision Model Registry (Phase 15, W3)

Loads a trained ONNX model from the ``VISION_MODEL_PATH`` environment
variable and hands out ``TrainedDetector`` instances. When the env var
is unset, empty, or the file is missing, the registry reports
``has_model() == False`` and every caller degrades to heuristics —
honestly, and logged.

Design notes:
    - ``onnxruntime`` is imported lazily inside ``load_model()`` only.
      Importing this module (or the whole ``app.ml`` package) never
      requires it.
    - ``has_model()`` never loads the model — it is a cheap
      env-var + file-exists check suitable for health endpoints.
    - Singleton via ``get_registry()`` so the (heavy) session is
      created once per process; ``unload()`` releases it.
"""

import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog

from ..db.error_scrub import scrub_db_error_text

from .trained_detector import (
    DEFAULT_CLASSES,
    KILLFEED_RFDETR_CLASSES,
    TrainedDetector,
    TrainedDetectorConfig,
)

logger = structlog.get_logger("aegis.ml.registry")

VISION_MODEL_PATH_ENV = "VISION_MODEL_PATH"

# Which Phase-14 detector names a trained model can back, and which of
# the model's classes each one cares about. Unknown names → get_detector
# returns None so the caller falls back to the heuristic detector.
MODEL_DETECTOR_MAP: Dict[str, Optional[List[str]]] = {
    # Generic: all 7 fight classes (yolov5-style anchor model).
    "fight_detector": None,
    # Phase-14 knock detector's job, expressed with model classes.
    "knock_detector": [
        "player_knocked",
        "knock_animation",
        "blood_effect",
        "damage_indicator",
    ],
    # Trained kill-feed model: the Phase-14 OCR KillFeedDetector
    # consults it FIRST for entry localisation (see
    # app/ml/vision_wiring.py, which filters killfeed_entry boxes).
    # Phase 33 W4 gate LIFTED 2026-12-17: the real best.onnx was
    # smoke-tested (107,641,697 B, fp32, opset 17, input
    # [1,3,384,384], outputs dets (1,300,4) + labels (1,300,2)).
    # The dataset is SINGLE class — labels x2 = killfeed_entry +
    # background; the earlier "(1,Q,3)" panel+entry+bg contract was
    # wrong, and class_id 0 is the entry row, not the panel.
    # Stretch-resize preprocess + ImageNet norm measured max logit
    # 1.38 (sigmoid ~0.80) with correct entry boxes on real frames;
    # letterbox measured max score ~0.005. Hence rfdetr below.
    # Still inert while VISION_MODEL_PATH is unset/missing —
    # heuristic OCR fallback unchanged. The yolov8 decode path
    # (2-class panel/entry, KILLFEED_DEFAULT_CLASSES) remains for
    # a YOLO26/YOLOv8 export via explicit override.
    "killfeed": list(KILLFEED_RFDETR_CLASSES),
}

# Per-detector decode configuration: the .onnx behind each name must be
# decoded the way its training pipeline exported it.
DETECTOR_MODEL_CONFIG: Dict[str, Dict[str, Any]] = {
    "fight_detector": {"decode_mode": "yolov5", "classes": list(DEFAULT_CLASSES)},
    "knock_detector": {"decode_mode": "yolov5", "classes": list(DEFAULT_CLASSES)},
    "killfeed": {
        "decode_mode": "rfdetr",
        "classes": list(KILLFEED_RFDETR_CLASSES),
        "normalize_imagenet": True,
        "input_size": (384, 384),
    },
}


class VisionModelRegistry:
    """Registry for the optional trained vision model."""

    def __init__(self, model_dir: Optional[str] = None):
        self.model_dir = Path(
            model_dir or os.environ.get("AEGIS_MODEL_DIR", "backend/models")
        )
        self._session = None
        self._model_path: Optional[Path] = None
        self._onnxruntime_available: Optional[bool] = None
        # Phase 46: load/get/unload race — concurrent get_detector()
        # calls could each construct an InferenceSession (100MB+
        # model) and swap _session/_model_path under each other.
        # One RLock serialises lifecycle; detect() itself stays
        # lock-free on the handed-out session.
        self._lock = threading.RLock()
        self._detector_overrides: Dict[str, Any] = {}
        self._load_failed_key = None
        # QA fix: (path, mtime_ns, size) of the loaded session, so a
        # model file replaced at the SAME path is reloaded instead
        # of the idempotent fast-path serving the stale session.
        self._loaded_key = None

    # ── discovery ────────────────────────────────────────────────

    def resolve_model_path(self) -> Optional[Path]:
        """Path from VISION_MODEL_PATH, or None if unset/empty."""
        raw = os.environ.get(VISION_MODEL_PATH_ENV, "").strip().strip("\"'")
        if not raw:
            return None
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = (self.model_dir / path).resolve()
        return path

    def has_model(self) -> bool:
        """
        Cheap check: env var set AND file exists. Never loads anything.
        """
        path = self.resolve_model_path()
        return path is not None and path.is_file()

    def is_loaded(self) -> bool:
        return self._session is not None

    def onnxruntime_available(self) -> bool:
        if self._onnxruntime_available is None:
            try:
                import onnxruntime  # noqa: F401

                self._onnxruntime_available = True
            except Exception:
                # ImportError, or a broken native install (OSError
                # from the shared library) — either way unavailable.
                self._onnxruntime_available = False
        return self._onnxruntime_available

    def get_status(self) -> Dict[str, object]:
        """Health-check friendly snapshot — no model loading."""
        path = self.resolve_model_path()
        return {
            "env_var": VISION_MODEL_PATH_ENV,
            "env_set": path is not None,
            "path": str(path) if path else None,
            "file_exists": bool(path and path.is_file()),
            "onnxruntime_available": self.onnxruntime_available(),
            "loaded": self.is_loaded(),
            "has_model": self.has_model(),
            "mode": "trained" if self.is_loaded() else "heuristic",
            "supported_detectors": sorted(MODEL_DETECTOR_MAP),
        }

    # ── lifecycle ────────────────────────────────────────────────

    @staticmethod
    def _stat_key(model_path: Path):
        try:
            stat = model_path.stat()
            return (str(model_path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return (str(model_path), None, None)

    def load_model(self, path: Optional[str] = None, **detector_overrides) -> bool:
        with self._lock:
            return self._load_model_locked(path, **detector_overrides)

    def _load_model_locked(self, path: Optional[str] = None, **detector_overrides) -> bool:
        """
        Load the ONNX model into a shared InferenceSession.

        Returns True on success, False (logged) when the path is
        missing, onnxruntime is unavailable, or the file cannot be
        loaded (corrupt/unreadable/incompatible). Never raises for
        any of those — heuristic fallback is a normal, supported
        configuration.
        """
        model_path = Path(path).expanduser() if path else self.resolve_model_path()
        if (
            self._session is not None
            and model_path is not None
            and self._model_path is not None
            and Path(self._model_path).resolve() == model_path.resolve()
            and not detector_overrides
            and self._loaded_key == self._stat_key(model_path)
        ):
            return True  # same unchanged file already loaded (idempotent)
        if model_path is None or not model_path.is_file():
            logger.warning(
                "no_trained_model",
                detail=(
                    f"{VISION_MODEL_PATH_ENV} is unset or points to a missing file — "
                    "vision stays 100% heuristic"
                ),
                path=str(model_path) if model_path else None,
            )
            return False
        if not self.onnxruntime_available():
            logger.warning(
                "onnxruntime_missing",
                detail=(
                    "onnxruntime is not installed (it is named in the "
                    "'ml' extra but never declared as a dependency — "
                    "the Dockerfiles install a pinned wheel; on bare "
                    "metal install onnxruntime directly) — vision "
                    "stays 100% heuristic"
                ),
            )
            return False

        # A corrupt / unreadable / incompatible model file must
        # degrade to the heuristic fallback, never raise through
        # get_detector()/build_killfeed_detector() and take vision
        # down with it. The failure is memoised per (path, mtime,
        # size) so a permanently broken file is not re-parsed (and
        # re-logged) on every detector build; replacing the file
        # changes the key and retries.
        try:
            stat = model_path.stat()
            fail_key = (str(model_path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            fail_key = (str(model_path), None, None)
        if getattr(self, "_load_failed_key", None) == fail_key:
            logger.debug(
                "trained_model_load_previously_failed",
                path=str(model_path),
                detail="heuristic fallback (not retrying unchanged file)",
            )
            return False
        try:
            import onnxruntime as ort

            session = ort.InferenceSession(
                str(model_path), providers=["CPUExecutionProvider"]
            )
            inputs = [i.name for i in session.get_inputs()]
            outputs = [o.name for o in session.get_outputs()]
        except Exception as exc:
            # Phase 46: a failed (re)load must not destroy a working
            # session — keep serving the previous model.
            self._load_failed_key = fail_key
            logger.warning(
                "trained_model_load_failed",
                path=str(model_path),
                error_type=type(exc).__name__,
                error=scrub_db_error_text(exc)[:300],
                detail=(
                    "model file exists but could not be loaded "
                    "(corrupt, unreadable, or incompatible) — "
                    "vision stays 100% heuristic"
                ),
            )
            return False
        self._session = session
        self._model_path = model_path
        self._detector_overrides = detector_overrides
        self._load_failed_key = None
        self._loaded_key = fail_key
        logger.info(
            "trained_model_loaded",
            path=str(model_path),
            inputs=inputs,
            outputs=outputs,
        )
        return True

    def unload(self) -> None:
        with self._lock:
            self._session = None
            self._model_path = None
            self._detector_overrides = {}
            self._loaded_key = None
        logger.info("trained_model_unloaded")

    def refresh(self) -> Dict[str, object]:
        """Re-check env/file and unload a session whose file vanished.

        Phase 46: an explicitly loaded session (load_model(path))
        with VISION_MODEL_PATH unset is NOT vanished — has_model()
        only describes the env route. Unload only when the env
        points somewhere that no longer exists.
        """
        env_path = self.resolve_model_path()
        if (
            self._session is not None
            and env_path is not None
            and not env_path.is_file()
            and self._model_path is not None
            and Path(self._model_path).resolve() == env_path.resolve()
        ):
            logger.warning("model_file_vanished", action="unloading_session")
            self.unload()
        return self.get_status()

    # ── detectors ────────────────────────────────────────────────

    def supported_detectors(self) -> List[str]:
        return sorted(MODEL_DETECTOR_MAP)

    def get_detector(self, name: str, **overrides) -> Optional[TrainedDetector]:
        """
        Return a TrainedDetector for ``name`` (see MODEL_DETECTOR_MAP),
        or None when there is no usable trained model — the caller must
        then fall back to its heuristic detector.

        Returns None (never raises) for unknown names and for the
        no-model case; logs both.
        """
        if name not in MODEL_DETECTOR_MAP:
            logger.debug("detector_not_supported_by_model", name=name)
            return None
        with self._lock:
            return self._get_detector_locked(name, **overrides)

    def _get_detector_locked(self, name: str, **overrides) -> Optional[TrainedDetector]:
        # Phase 46 root cause: has_model() describes only the ENV
        # route, so an explicitly loaded session (load_model(path)
        # with VISION_MODEL_PATH unset) was never served — every
        # caller silently fell back to heuristics. A loaded session
        # is served as-is; has_model() gates only auto-loading.
        if self._session is None and not self.has_model():
            logger.debug(
                "no_model_for_detector",
                name=name,
                detail="heuristic fallback expected",
            )
            return None
        # Phase 44: a session loaded from a DIFFERENT path than the
        # current VISION_MODEL_PATH is stale — the operator replaced
        # the model file / env, and get_detector kept serving the old
        # session (and old model_path) forever. Reload on mismatch.
        current_path = self.resolve_model_path()
        if (self._session is not None and current_path is not None
                and self._model_path is not None
                and Path(self._model_path).resolve() != current_path.resolve()):
            logger.warning(
                "trained_model_path_changed",
                detail="VISION_MODEL_PATH changed; reloading session",
            )
            # Load-then-swap: load_model replaces the session only
            # on success, so a corrupt new file keeps the old model.
            # QA fix: actually SERVE that kept session — returning
            # None here made the retained session unreachable and
            # silently dropped to heuristics on every call.
            if not self.load_model() and self._session is None:
                return None
        if self._session is None:
            if not self.load_model():
                return None

        class_filter = MODEL_DETECTOR_MAP[name]
        model_cfg = DETECTOR_MODEL_CONFIG.get(name, {})
        config = TrainedDetectorConfig(
            classes=list(model_cfg.get("classes", DEFAULT_CLASSES)),
            decode_mode=model_cfg.get("decode_mode", "yolov5"),
            # Forwarded generically: the rfdetr "killfeed" entry
            # sets normalize_imagenet=True / input_size=(384, 384);
            # other entries take the defaults (False / (640, 640)).
            normalize_imagenet=bool(model_cfg.get("normalize_imagenet", False)),
            input_size=tuple(model_cfg.get("input_size", (640, 640))),
            class_filter=class_filter,
        )
        for key, value in {**(getattr(self, "_detector_overrides", {})), **overrides}.items():
            if hasattr(config, key):
                setattr(config, key, value)

        return TrainedDetector(
            name=f"trained_{name}",
            model_path=str(self._model_path),
            session=self._session,
            config=config,
        )


_registry: Optional[VisionModelRegistry] = None
_registry_lock = threading.Lock()


def get_registry() -> VisionModelRegistry:
    """Process-wide singleton registry."""
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = VisionModelRegistry()
    return _registry
