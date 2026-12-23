"""Phase 44 Batch C: code-quality refactor equivalence + QA minors.

Locks in: single Detection* class identity across ml/vision, single
feed_schemas loader/module identity, shared env parsing semantics,
shared journal scheduling, cleaned __all__ surfaces (star-import),
optional_paid find_spec hardening (zero-spend gate unchanged).
"""

from __future__ import annotations

import asyncio
import importlib.util

import pytest


# ── detection types: one definition ──────────────────────────────────


def test_detection_types_single_identity() -> None:
    from app.ml.detection_result import (
        DetectionBox as MlBox,
        DetectionResult as MlResult,
        DetectionStatus as MlStatus,
    )
    from app.vision.detectors.base_detector import (
        DetectionBox,
        DetectionResult,
        DetectionStatus,
    )

    assert DetectionBox is MlBox
    assert DetectionResult is MlResult
    assert DetectionStatus is MlStatus


def test_detection_filter_short_lists_and_empty_demotion() -> None:
    """Vision path now gets the Batch B short-list fix (was diverged)."""
    from app.vision.detectors.base_detector import (
        DetectionBox,
        DetectionResult,
        DetectionStatus,
    )

    res = DetectionResult(
        detector_name="x",
        boxes=[
            DetectionBox(0, 0, 10, 10, 0.9, "a"),
            DetectionBox(0, 0, 5, 5, 0.4, "b"),
        ],
        labels=["a"],
        confidences=[0.9],
    )
    assert res.get_best_detection().label == "a"
    kept = res.filter_by_confidence(0.3)
    assert kept.count == 2
    assert kept.labels == ["a", "b"]  # box.label fallback, no zip-drop
    empty = res.filter_by_confidence(0.99)
    assert empty.count == 0
    assert empty.status == DetectionStatus.NOT_FOUND


# ── feed_schemas: one loader, one module ─────────────────────────────


def test_feed_schemas_single_loader_and_module() -> None:
    from app.vision.detectors.hud import _feed_schemas as hud_loader
    from app.vision.feed_schemas import feed_schemas
    from app.vision.multi_feed_monitor import _feed_schemas as mfm_loader
    from app.vision.runtime import _feed_schemas as rt_loader

    assert hud_loader is mfm_loader is rt_loader is feed_schemas
    assert feed_schemas() is feed_schemas()


# ── env parsing ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("", None),
        ("  ", None),
        ("abc", None),
        ("0", None),
        ("-2.5", None),
        ("2.5", 2.5),
        (" 3 ", 3.0),
    ],
)
def test_env_positive_float_semantics(monkeypatch, raw, expected) -> None:
    from app.env_utils import env_positive_float
    from app.services.grenade_trajectory.service import _env_float as grenade
    from app.services.vision_intelligence.service import _env_float as vision

    if raw is None:
        monkeypatch.delenv("AEGIS_BATCHC_PROBE", raising=False)
    else:
        monkeypatch.setenv("AEGIS_BATCHC_PROBE", raw)
    assert env_positive_float("AEGIS_BATCHC_PROBE") == expected
    assert grenade is env_positive_float
    assert vision is env_positive_float


def test_match_point_env_int_alias(monkeypatch) -> None:
    from app.services.match_point.service import _env_int, _smash_env_int

    assert _smash_env_int is _env_int
    monkeypatch.delenv("AEGIS_BATCHC_INT", raising=False)
    assert _env_int("AEGIS_BATCHC_INT", 7) == 7
    monkeypatch.setenv("AEGIS_BATCHC_INT", "junk")
    assert _env_int("AEGIS_BATCHC_INT", 7) == 7
    monkeypatch.setenv("AEGIS_BATCHC_INT", "12")
    assert _env_int("AEGIS_BATCHC_INT", 7) == 12


# ── journal scheduling mixin ─────────────────────────────────────────


def test_journal_scheduling_shared_and_behaves() -> None:
    from app.services.director_learning.journal import DecisionJournal
    from app.services.journal_scheduling import JournalSchedulingMixin
    from app.services.observer_pilot.pov_journal import POVJournal

    assert issubclass(DecisionJournal, JournalSchedulingMixin)
    assert issubclass(POVJournal, JournalSchedulingMixin)

    ran: list[str] = []

    async def _persist() -> None:
        ran.append("done")

    for journal in (DecisionJournal(), POVJournal()):
        # No running loop here: factory is stashed, not dropped/raised.
        journal._schedule(lambda: _persist())
        assert len(journal._pending) == 1
        asyncio.run(journal.drain())
        assert journal._pending == []
    assert ran == ["done", "done"]


# ── __all__ cleanup (Batch A QA minor) ───────────────────────────────


def test_all_surfaces_have_no_junk_and_star_import_works() -> None:
    import app.services.director_learning as director_learning
    import app.services.live_director as live_director

    for module in (director_learning, live_director):
        assert "annotations" not in module.__all__
        assert "Optional" not in module.__all__
        for name in module.__all__:
            assert hasattr(module, name), f"{module.__name__}.{name}"
    assert "models" not in director_learning.__all__
    # Submodule still reachable as an attribute (ORM registration).
    assert hasattr(director_learning, "models")
    # Real live_director entry points are exported now.
    for name in ("get_live_director", "set_live_director", "build_live_director"):
        assert name in live_director.__all__

    ns: dict = {}
    exec("from app.services.live_director import *", ns)  # noqa: S102 - star-import surface is the subject
    assert "get_live_director" in ns and "Optional" not in ns
    ns = {}
    exec("from app.services.director_learning import *", ns)  # noqa: S102
    assert "DecisionJournal" in ns and "annotations" not in ns


# ── optional_paid find_spec hardening (Batch E QA minor) ─────────────


def test_optional_paid_available_survives_find_spec_value_error(
    monkeypatch,
) -> None:
    """Present-but-broken SDK probe must not raise; gate stays closed
    without ENABLE_PAID_LLM (zero-spend)."""
    from app.ai import optional_paid

    monkeypatch.setenv("ENABLE_PAID_LLM", "true")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")

    def _boom(name, *args, **kwargs):
        raise ValueError(f"broken spec for {name}")

    monkeypatch.setattr(importlib.util, "find_spec", _boom)
    assert optional_paid.OpenAIProvider().available() is False
    assert optional_paid.GeminiProvider().available() is False

    # Zero-spend gate: without the flag construction still refuses.
    monkeypatch.delenv("ENABLE_PAID_LLM")
    with pytest.raises(RuntimeError):
        optional_paid.OpenAIProvider()
