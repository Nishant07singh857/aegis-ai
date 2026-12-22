"""Phase 41 Batch 3F: M-3 scrub sweep remainder + hardening.

Covers:
* ``scrub_db_error_text`` quadratic-cost bound (long-token messages
  scrub fast and still redact);
* ``live_stats`` simulator-source denylist prefix hardening
  (``feed_adapter: simulator`` / double prefix cannot bypass);
* monitor health ``last_error`` choke points scrub credential-shaped
  text before it is surfaced;
* grep guard: the credential-reachable files fixed in the sweep stay
  free of bare ``{e}``/``{exc}``/``error=str(...)`` log sites.

All credential-shaped strings below are synthetic fakes.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db.error_scrub import scrub_db_error_text
from app.services.live_stats import _non_live_source
from app.vision.capture.feed_health_monitor import MultiFeedHealthTracker

_FAKE_PW = "hunter2secret"
_FAKE_URL = f"postgresql://dbuser:{_FAKE_PW}@db.internal:5432/aegis"


# ── scrub_db_error_text: bounded cost, still redacts ────────────────


def test_scrub_long_token_message_fast_and_redacts():
    # Pre-3F this shape was quadratic (16k token = 7.6s measured;
    # the 100k input cap still allowed minutes of CPU in a log path).
    text = "a" * 50_000 + f" password={_FAKE_PW} connection refused"
    start = time.perf_counter()
    out = scrub_db_error_text(text)
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"scrub took {elapsed:.2f}s for 50k token"
    assert _FAKE_PW not in out
    assert "password=<redacted>" in out
    assert "connection refused" in out


def test_scrub_long_dash_token_fast():
    # Many word boundaries: the credential-KV pattern's start points.
    text = "a-" * 25_000 + f" token={_FAKE_PW}"
    start = time.perf_counter()
    out = scrub_db_error_text(text)
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"scrub took {elapsed:.2f}s for dash token"
    assert _FAKE_PW not in out


def test_scrub_still_redacts_url_and_long_prefixed_key():
    out = scrub_db_error_text(f"connect failed: {_FAKE_URL}")
    assert _FAKE_PW not in out
    assert "dbuser" not in out
    # Prefix within the bound (20 chars) still redacts.
    out = scrub_db_error_text(f"production_database_password={_FAKE_PW} x")
    assert _FAKE_PW not in out


# ── live_stats: simulator-source prefix hardening ───────────────────


@pytest.mark.parametrize(
    "source",
    [
        "simulator",
        "demo",
        "feed_adapter:simulator",
        "feed_adapter: simulator",  # space after prefix (3F)
        "feed_adapter:feed_adapter:simulator",  # double stamp (3F)
        "feed_adapter: feed_adapter: demo",
        "  Feed_Adapter: Simulator  ",
    ],
)
def test_non_live_source_catches_prefix_variants(source):
    event = SimpleNamespace(source=source)
    assert _non_live_source(event, {}) in {"simulator", "demo"}
    # Payload-source shape is hardened the same way.
    assert _non_live_source(SimpleNamespace(source=None), {"source": source})


@pytest.mark.parametrize(
    "source",
    ["vision_killfeed", "feed_adapter:vision", "feed_adapter: vision", "spotter"],
)
def test_non_live_source_passes_live_sources(source):
    event = SimpleNamespace(source=source)
    assert _non_live_source(event, {}) is None


# ── monitor health last_error choke points ──────────────────────────


def test_monitor_health_record_error_scrubs_last_error():
    tracker = MultiFeedHealthTracker()
    tracker.register_feed("slot-1")
    tracker.record_error("slot-1", f"killfeed: connect {_FAKE_URL} failed", 1000.0)
    last_error = tracker.feeds["slot-1"].last_error
    assert _FAKE_PW not in last_error
    assert "dbuser" not in last_error
    assert len(last_error) <= 300


def test_monitor_health_record_reader_error_scrubs_last_error():
    tracker = MultiFeedHealthTracker()
    tracker.register_feed("slot-2")
    tracker.record_reader_error(
        "slot-2", f"alive: password={_FAKE_PW} rejected", 1000.0
    )
    assert _FAKE_PW not in tracker.feeds["slot-2"].last_error


# ── grep guard over the sweep's fixed files ─────────────────────────

_BARE_RE = re.compile(r"error=str\((?:exc|e|err)\)|\{(?:exc|e|err)\}")

# Credential-reachable files fixed in Batch 3F (DB/Redis/bus publish,
# network/OBS/stream, API-surfaced last_error, unknown-origin
# catch-alls). Phase 42 (Worker B1) extended this guard to the sites
# 3F left open: main.py (20 bare ``{e}`` + 1 ``error=str(e)``), the
# core/security.py site (fixed by the auth worker at
# core/security.py:218, guarded here and in
# test_phase42_b1_scrub_sweep.py's _OWNED_FILES), and every
# remaining raw ``error=str(exc)`` local site outside the swept set
# (storyteller, ML export/fallback/registry/wiring, training, vision
# capture/detectors/band-change, replay/derivations/observer-pilot
# config, audio) — classified local/pure in 3F, scrubbed in Phase 42
# because exception text is of unknown provenance (subprocess stderr,
# provider/file errors) and scrubbing is cheap. Bare ``{e}``/``{exc}``
# sites in those same files were scrubbed too, so the whole list
# below must stay at zero.
_FIXED_FILES = [
    "agents/agent_registry.py",
    "agents/analytics_agents/team_chemistry.py",
    "agents/base_agent.py",
    "agents/commentary_agents/hype_detector.py",
    "agents/commentary_agents/language_manager.py",
    "agents/fight_agents/fight_detector.py",
    "agents/highlight_agents/clip_detector.py",
    "agents/observer_agents/director_ai.py",
    "agents/narrative_agents/storyteller.py",
    "agents/orchestrator.py",
    "ai/ollama.py",
    "ai/optional_paid.py",
    "analysis/service.py",
    "analytics/points_calculator.py",
    "analytics/report_generator.py",
    "api/v1/players/service.py",
    "api/v1/predictions/service.py",
    "api/v1/stories/service.py",
    "api/v1/teams/service.py",
    "api/v1/tournament/service.py",
    "audio/commentary_feed.py",
    "audio/commentary_modes.py",
    "audio/game_audio.py",
    "audio/mixer.py",
    "audio/profanity.py",
    "broadcast/obs_client.py",
    "broadcast/replay_controller.py",
    "cluster/registry.py",
    "core/cache.py",
    "core/event_bus.py",
    "core/rate_limit_middleware.py",
    "core/security.py",
    "core/service_cache.py",
    "intelligence/commentary_engine.py",
    "main.py",
    "ml/fallback_chain.py",
    "ml/fight_detection/export.py",
    "ml/registry.py",
    "ml/vision_wiring.py",
    "overlays/data_pusher.py",
    "overlays/overlay_server.py",
    "services/director_learning/journal.py",
    "services/director_learning/knobs.py",
    "services/live_director/rotation_intake.py",
    "services/live_director/service.py",
    "services/live_stats.py",
    "services/match_clock.py",
    "services/observer_pilot/config.py",
    "services/observer_pilot/executor.py",
    "services/observer_pilot/pov_journal.py",
    "services/observer_pilot/roster.py",
    "services/observer_pilot/service.py",
    "services/observer_pilot/state.py",
    "services/phase_tracker.py",
    "services/pip/pip_service.py",
    "services/replay/queue.py",
    "services/replay/recorder.py",
    "services/replay/renderer.py",
    "services/replay/service.py",
    "services/rundown/rundown_service.py",
    "services/vision_intelligence/attribution.py",
    "services/vision_intelligence/derivations.py",
    "services/vision_intelligence/service.py",
    "services/vision_intelligence/story_flagger.py",
    "streaming/service.py",
    "training/batch_collector.py",
    "training/data_collector.py",
    "utils/network_utils.py",
    "vision/band_change.py",
    "vision/capture/multi_device.py",
    "vision/capture/pipeline.py",
    "vision/capture/scrcpy_capture.py",
    "vision/detectors/icon_matcher.py",
    "vision/detectors/killfeed.py",
    "vision/detectors/pov_reader.py",
    "vision/multi_feed_monitor.py",
    "vision/models/trained_registration.py",
    "vision/runtime.py",
]


def test_fixed_files_have_no_bare_exception_log_sites():
    app_dir = Path(__file__).resolve().parents[2] / "app"
    offenders = []
    for rel in _FIXED_FILES:
        text = (app_dir / rel).read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if _BARE_RE.search(line):
                offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, "bare exception log sites regressed:\n" + "\n".join(
        offenders
    )
