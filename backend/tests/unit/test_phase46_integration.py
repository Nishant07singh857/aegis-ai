"""Phase 46 Batch F: cross-batch integration root causes.

Covers the seams batches A-E left between them: video API schemas
dropping tier fields, MJPEG fps cap, vision runtime not forwarding
scrcpy tier knobs, undeclared production/test deps, deprecated
``datetime.utcnow`` defaults, streaming default resolution vs the
1080p decision, dead .dockerignore under root build context, and
legacy detectors instantiating PaddleOCR directly.
"""

from __future__ import annotations

import re
from datetime import timezone
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]
_BACKEND = _REPO / "backend"


# ── 1. video schemas expose tier fields ──────────────────────────────

_TIER = {
    "tier": "program",
    "max_size": 1920,
    "max_fps": 60,
    "video_bit_rate": 16_000_000,
    "turn_screen_off": False,
    "meets_1080p60": True,
}


def test_slot_feed_status_keeps_tier_fields():
    from app.api.v1.video.router import SlotFeedStatus

    slot = SlotFeedStatus(
        slot_number=1, label="Team 1", status="connected",
        capture_tier="program", tier_profile=_TIER,
        program_quality_met=True,
    )
    dumped = slot.model_dump()
    assert dumped["capture_tier"] == "program"
    assert dumped["tier_profile"]["max_size"] == 1920
    assert dumped["tier_profile"]["max_fps"] == 60
    assert dumped["program_quality_met"] is True


def test_video_status_and_on_air_keep_tier_fields():
    from app.api.v1.video.router import OnAirResponse, VideoStatusResponse

    status = VideoStatusResponse(
        capture_running=True, capture_backend="scrcpy", on_air_slot=1,
        generated_at="2026-12-29T00:00:00+00:00", counts={}, slots=[],
        tier_summary={"program": _TIER, "analysis": {**_TIER, "tier": "analysis"}},
    )
    assert status.model_dump()["tier_summary"]["program"]["max_fps"] == 60

    on_air = OnAirResponse(
        slot_number=1, label="Team 1", feed_status="connected",
        set_by="director", at="2026-12-29T00:00:00+00:00",
        capture_tier="program", tier_profile=_TIER,
        capture_backend="scrcpy",
    )
    dumped = on_air.model_dump()
    assert dumped["capture_tier"] == "program"
    assert dumped["tier_profile"]["meets_1080p60"] is True
    assert dumped["capture_backend"] == "scrcpy"


def test_mjpeg_fps_follows_program_tier_analysis_capped(monkeypatch):
    """Program slot defaults/caps at program tier fps (60), analysis
    slot stays capped at analysis tier fps (15) — not the old flat 10."""
    from app.api.v1.video import router as video_router
    from app.vision.capture.config import CaptureConfig

    manager = video_router.multi_device_manager
    monkeypatch.setattr(manager, "capture_config", CaptureConfig())
    monkeypatch.setattr(manager, "_on_air_slot", 3)

    assert video_router._resolve_feed_fps(3, sim=False, requested=None) == (60.0, "program")
    assert video_router._resolve_feed_fps(3, sim=False, requested=30.0) == (30.0, "program")
    assert video_router._resolve_feed_fps(3, sim=False, requested=120.0) == (60.0, "program")
    assert video_router._resolve_feed_fps(4, sim=False, requested=None) == (15.0, "analysis")
    assert video_router._resolve_feed_fps(4, sim=False, requested=60.0) == (15.0, "analysis")
    # Simulator is the program-feed test pattern.
    assert video_router._resolve_feed_fps(4, sim=True, requested=None) == (60.0, "program")


# ── 2. vision runtime forwards scrcpy tier knobs ─────────────────────

def test_runtime_stream_config_carries_analysis_tier_knobs():
    from app.vision.capture.config import CaptureConfig
    from app.vision.runtime import VisionCaptureService

    async def _ingest(_event):  # pragma: no cover - never called
        return "x"

    config = CaptureConfig(
        backend="scrcpy", adb_serial="serial-1",
        scrcpy_max_size=960, scrcpy_max_fps=15,
        scrcpy_video_bit_rate=3_500_000, scrcpy_turn_screen_off=True,
    )
    service = VisionCaptureService(ingest=_ingest, config=config)
    assert service._add_source_from_config() is True
    cfg = service._grabber.captures[service.SOURCE_ID]
    assert cfg.capture_tier == "analysis"
    assert cfg.scrcpy_max_size == 960
    assert cfg.scrcpy_max_fps == 15
    assert cfg.scrcpy_video_bit_rate == 3_500_000
    assert cfg.scrcpy_turn_screen_off is True


# ── 4. declared dependencies ─────────────────────────────────────────

def test_pyproject_declares_pytesseract_and_fakeredis():
    text = (_BACKEND / "pyproject.toml").read_text(encoding="utf-8")
    main_deps = text.split("[tool.poetry.extras]")[0]
    dev_deps = text.split("[tool.poetry.group.dev.dependencies]")[1]
    # Production code imports pytesseract (hud/killfeed): main deps.
    assert re.search(r"^pytesseract\s*=", main_deps, re.M)
    # Integration tests import fakeredis: dev group.
    assert re.search(r"^fakeredis\s*=", dev_deps, re.M)


# ── 5. no datetime.utcnow in backend/app ─────────────────────────────

def test_no_datetime_utcnow_in_app_and_defaults_are_aware():
    offenders = []
    for path in sorted((_BACKEND / "app").rglob("*.py")):
        if "datetime.utcnow" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(_BACKEND)))
    assert offenders == []

    from app.db.models.commentary import Commentary
    from app.db.models.event_store import EventStore
    from app.db.models.story import Story, StorySetting

    for model, column in (
        (Commentary, "created_at_utc"),
        (EventStore, "processed_at"),
        (Story, "generated_at_utc"),
        (StorySetting, "updated_at_utc"),
    ):
        col = model.__table__.c[column]
        assert col.type.timezone is True
        # mapped_column wraps the zero-arg lambda to take ctx
        value = col.default.arg(None)  # type: ignore[operator]
        assert value.tzinfo is timezone.utc


# ── 7. streaming default is 1080p with coherent bitrate ──────────────

def test_streaming_defaults_1080p30_coherent_bitrate():
    from app.api.v1.stream.schemas import StreamStartRequest, StreamStatusResponse
    from app.streaming.service import StreamConfig, StreamService

    cfg = StreamConfig()
    assert cfg.resolution == "1080p"
    assert (cfg.width, cfg.height) == (1920, 1080)
    assert cfg.fps == 30
    assert cfg.video_bitrate == "8000k"
    assert StreamStartRequest(destinations=["youtube"]).resolution == "1080p"
    assert StreamStatusResponse(state="idle").resolution == "1080p"
    import inspect

    assert inspect.signature(StreamService.start).parameters["resolution"].default == "1080p"


def test_streamer_entrypoint_and_compose_defaults_1080p30():
    entry = (_REPO / "infrastructure/docker/streamer-entrypoint.sh").read_text()
    assert "STREAM_WIDTH:-1920" in entry
    assert "STREAM_HEIGHT:-1080" in entry
    assert "VIDEO_BITRATE:-8000k" in entry
    compose = (_REPO / "infrastructure/docker/docker-compose.streaming.yml").read_text()
    assert "STREAM_WIDTH:-1920" in compose
    assert "STREAM_HEIGHT:-1080" in compose
    assert "VIDEO_BITRATE:-8000k" in compose


# ── 8. dockerignore adjacent to Dockerfiles (root context) ───────────

def test_backend_dockerignore_adjacent_and_keeps_copy_paths():
    for name in ("Dockerfile.dockerignore", "Dockerfile.dev.dockerignore"):
        path = _BACKEND / name
        assert path.exists(), f"missing backend/{name}"
        patterns = [
            ln.strip() for ln in path.read_text().splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        # Root-context-relative exclusions for the heavy/dead trees.
        assert "backend/models" in patterns
        assert "backend/tests" in patterns
        # Nothing may exclude what the Dockerfiles COPY.
        for needed in ("backend/app", "backend/alembic",
                       "backend/pyproject.toml", "backend/poetry.lock",
                       "backend/alembic.ini"):
            assert needed not in patterns
            assert not any(
                p.rstrip("/") in ("backend", "*") for p in patterns
            )


# ── 9. legacy detectors use select_ocr_engine, not PaddleOCR ─────────

class _FakeOCR:
    name = "fake"
    available = True

    def __init__(self, text, confidence=0.9):
        self._text = text
        self._confidence = confidence
        self.calls = []

    def read_text(self, roi, whitelist):
        self.calls.append(whitelist)
        return self._text, self._confidence


def test_legacy_detectors_have_no_direct_paddleocr():
    for name in ("alive_counter", "knock_detector",
                 "weapon_detector", "zone_detector"):
        text = (_BACKEND / f"app/vision/detectors/{name}.py").read_text()
        assert "PaddleOCR(" not in text and "from paddleocr" not in text, name
        assert "select_ocr_engine" in text, name


def test_legacy_alive_counter_reads_via_injected_engine():
    from app.vision.detectors.alive_counter import AliveCounter

    det = AliveCounter(ocr=_FakeOCR("42 10"))
    info = det._read_counter(np.zeros((20, 80, 3), dtype=np.uint8), 0, 0)
    assert info is not None
    assert (info.players_remaining, info.teams_remaining) == (42, 10)
    assert info.confidence == pytest.approx(0.9)


def test_legacy_weapon_detector_reads_via_injected_engine():
    from app.vision.detectors.weapon_detector import WeaponDetector

    det = WeaponDetector(ocr=_FakeOCR("M416 30"))
    info = det._detect_weapon(np.zeros((20, 80, 3), dtype=np.uint8), 0, 0)
    assert info is not None
    assert info.primary_weapon == "M416"
    assert info.current_ammo == 30


def test_legacy_zone_timer_reads_via_injected_engine():
    from app.vision.detectors.zone_detector import ZoneDetector

    det = ZoneDetector(ocr=_FakeOCR("1:23"))
    assert det._read_timer(np.zeros((20, 80, 3), dtype=np.uint8)) == "1:23"


def test_legacy_knock_detector_reads_via_injected_engine():
    from app.vision.detectors.knock_detector import KnockDetector

    det = KnockDetector(ocr=_FakeOCR("SCOUT knocked BOB"))
    entries = det._extract_feed_text(np.zeros((200, 400, 3), dtype=np.uint8))
    assert entries == ["SCOUT knocked BOB"]


def test_legacy_detectors_zero_confidence_is_unknown():
    from app.vision.detectors.alive_counter import AliveCounter
    from app.vision.detectors.zone_detector import ZoneDetector

    frame = np.zeros((20, 80, 3), dtype=np.uint8)
    assert AliveCounter(ocr=_FakeOCR("42", 0.0))._read_counter(frame, 0, 0) is None
    assert ZoneDetector(ocr=_FakeOCR("1:23", 0.0))._read_timer(frame) is None


def test_poetry_lock_contains_declared_pytesseract_and_fakeredis():
    """poetry.lock must not lag pyproject: `poetry install` (prod
    Dockerfile) fails outright on a stale lock, and the declared
    pytesseract/fakeredis were absent from it."""
    lock = (_BACKEND / "poetry.lock").read_text(encoding="utf-8")
    assert 'name = "pytesseract"' in lock
    assert 'name = "fakeredis"' in lock
    # fakeredis's own dependency must be locked too.
    assert 'name = "sortedcontainers"' in lock
