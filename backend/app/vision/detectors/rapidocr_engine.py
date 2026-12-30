# backend/app/vision/detectors/rapidocr_engine.py
"""
AEGIS AI - RapidOCR engine + roster-constrained name matching (Phase 46 C)
==========================================================================

RapidOCR (PP-OCR models on ONNX Runtime, Apache-2.0) behind the existing
``OCREngine`` contract from hud.py: ``name``, ``available``,
``read_text(roi, whitelist) -> (text, confidence 0..1) | None``.

Optional-dependency pattern (same as torch/paddleocr in pyproject's ``ml``
extra): the package is imported lazily inside a guard, never at module
import. When neither ``rapidocr`` (current package) nor
``rapidocr_onnxruntime`` (previous package) is installed, ``available``
is False and callers fall back to the current OCR (Tesseract, then the
digit templates for HUD counters). To enable it, add ``rapidocr`` to the
``ml`` extra in backend/pyproject.toml -- deliberately NOT done blindly
here: the wheel + model files must be pinned/measured on labelled frames
first (see Phase 46 Batch C report). Zero API spend either way: inference
is local CPU.

Roster-constrained matching: OCR name text is matched ONLY against
registered roster names. A clear unique match returns the canonical
registered spelling; anything else is UNKNOWN -- never the raw OCR text
and never a guessed roster name (a wrong identity is worse than none).
This complements ``match_name_to_roster`` in services/observer_pilot
(exact/containment -> index): this matcher additionally tolerates a
single-character OCR substitution (SC0UT -> SCOUT) when the winner is
unique and clears both a similarity floor and a margin over the
runner-up, and returns the canonical name for nameplate consumers.
"""

from __future__ import annotations

import math
import re
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import structlog

from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.vision.rapidocr")

UNKNOWN_NAME = "UNKNOWN"


def _load_rapidocr_class():
    """RapidOCR class from either package name, or None when absent."""
    for module_name in ("rapidocr", "rapidocr_onnxruntime"):
        try:
            module = __import__(module_name)
        except ImportError:
            continue
        cls = getattr(module, "RapidOCR", None)
        if cls is not None:
            return cls
    return None


class RapidOCREngine:
    """OCREngine backed by RapidOCR when installed; honest None otherwise.

    ``engine`` / ``engine_factory`` injection is the test seam (the test
    venv has no RapidOCR installed): pass any callable taking a BGR image
    and returning a RapidOCR-shaped result.
    """

    name = "rapidocr"

    def __init__(self, engine=None,
                 engine_factory: Optional[Callable[[], object]] = None) -> None:
        self._engine = engine
        self._factory = engine_factory
        self._load_failed = False

    def _ensure_engine(self):
        if self._engine is not None or self._load_failed:
            return self._engine
        try:
            if self._factory is not None:
                self._engine = self._factory()
            else:
                cls = _load_rapidocr_class()
                if cls is None:
                    self._load_failed = True
                    return None
                self._engine = cls()
        except Exception as exc:  # broken install/model: fall back, don't crash
            logger.warning("rapidocr_load_failed",
                           error=scrub_db_error_text(exc)[:200])
            self._load_failed = True
            return None
        return self._engine

    @property
    def available(self) -> bool:
        return self._ensure_engine() is not None

    @staticmethod
    def _lines(result) -> List[Tuple[float, float, str, float]]:
        """Normalize RapidOCR result shapes -> [(y, x, text, score)].

        rapidocr_onnxruntime: ``( [[box, text, score], ...] | None, elapse )``
        rapidocr (current):   object with ``.txts`` / ``.scores`` / ``.boxes``
        """
        lines: List[Tuple[float, float, str, float]] = []
        if result is None:
            return lines
        txts = getattr(result, "txts", None)
        if txts is not None:
            scores = getattr(result, "scores", None) or [0.0] * len(txts)
            boxes = getattr(result, "boxes", None)
            for i, (text, score) in enumerate(zip(txts, scores)):
                # QA fix: malformed lines degrade to UNKNOWN, never
                # crash (1-d box / None score) or invent text
                # (str(None) == "None" was returned as a read).
                if not isinstance(text, str) or not text.strip():
                    continue
                try:
                    score_f = float(score)
                    x = y = 0.0
                    if boxes is not None and i < len(boxes) and len(boxes[i]):
                        pts = np.asarray(boxes[i], dtype=float)
                        x, y = float(pts[:, 0].min()), float(pts[:, 1].min())
                except (TypeError, ValueError, IndexError):
                    continue
                lines.append((y, x, text, score_f))
            return lines
        if isinstance(result, tuple) and len(result) == 2:
            result = result[0]
        if not result:
            return lines
        for item in result:
            try:
                box, text, score = item[0], item[1], item[2]
                if not isinstance(text, str) or not text.strip():
                    continue
                pts = np.asarray(box, dtype=float)
                x, y = float(pts[:, 0].min()), float(pts[:, 1].min())
                lines.append((y, x, text, float(score)))
            except (TypeError, ValueError, IndexError):
                continue  # malformed line: skip it, never invent text
        return lines

    def read_text(self, roi: np.ndarray,
                  whitelist: str = "") -> Optional[Tuple[str, float]]:
        engine = self._ensure_engine()
        if engine is None or roi is None or getattr(roi, "size", 0) == 0:
            return None
        img = roi
        if img.ndim == 2:  # RapidOCR expects a colour image
            img = np.repeat(img[:, :, None], 3, axis=2)
        try:
            result = engine(np.ascontiguousarray(img))
        except Exception as exc:
            logger.warning("rapidocr_read_failed",
                           error=scrub_db_error_text(exc)[:200])
            return None
        lines = [(y, x, t.strip(), s) for y, x, t, s in self._lines(result)
                 if t and t.strip()]
        if not lines:
            return None
        # A NaN score means the engine gave no usable confidence: the
        # whole read is UNKNOWN, never promoted to a passing score.
        if any(not math.isfinite(s) for _, _, _, s in lines):
            return None
        lines.sort(key=lambda ln: (ln[0], ln[1]))  # reading order
        text = " ".join(t for _, _, t, _ in lines)
        if whitelist:
            allowed = set(whitelist)
            text = "".join(ch for ch in text if ch in allowed)
            text = re.sub(r"\s+", " ", text).strip()
            if not text:
                return None
        conf = sum(s for _, _, _, s in lines) / len(lines)
        return text, max(0.0, min(1.0, conf))


# ---------------------------------------------------------------------------
# Roster-constrained name matching
# ---------------------------------------------------------------------------

def _normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").casefold())


def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def match_roster_name(ocr_text: Optional[str],
                      roster: Iterable[str],
                      min_similarity: float = 0.80,
                      min_margin: float = 0.15) -> Optional[str]:
    """Canonical roster name the OCR text names, or None (UNKNOWN).

    Exact normalized match wins only when unique. Otherwise a fuzzy
    match must clear ``min_similarity`` AND beat the runner-up by
    ``min_margin``; names shorter than 4 normalized chars match exactly
    only (one substitution in a 3-char name is a different player).
    """
    ocr_norm = _normalize(ocr_text or "")
    names = [n for n in roster if n and _normalize(n)]
    if not ocr_norm or not names:
        return None
    exact = [n for n in names if _normalize(n) == ocr_norm]
    if len(exact) == 1:
        return exact[0]
    if exact or len(ocr_norm) < 4:
        return None  # duplicate roster names / too short: never guess
    scored = []
    for name in names:
        norm = _normalize(name)
        if len(norm) < 4:
            continue
        sim = 1.0 - _edit_distance(ocr_norm, norm) / max(len(ocr_norm), len(norm))
        scored.append((sim, name))
    if not scored:
        return None
    scored.sort(key=lambda kv: kv[0], reverse=True)
    best_sim, best_name = scored[0]
    second_sim = scored[1][0] if len(scored) > 1 else 0.0
    if best_sim >= min_similarity and best_sim - second_sim >= min_margin:
        return best_name
    return None


def resolve_roster_name(ocr_text: Optional[str],
                        roster: Sequence[str]) -> str:
    """Roster name or the literal ``UNKNOWN`` -- never raw/wrong text."""
    return match_roster_name(ocr_text, roster) or UNKNOWN_NAME


__all__ = ["RapidOCREngine", "UNKNOWN_NAME",
           "match_roster_name", "resolve_roster_name"]
