"""Phase 46 Batch A — capture tiers, screen-off, feed watchdog.

No hardware: config objects, a fake grabber, a fake ADB controller and
injected timestamps only. The root causes pinned here:

* one silent 960/15 scrcpy default served BOTH the AI-analysis feed
  and the on-air program feed, so program output was capped below
  the 1080p60 target with nothing in status/logs saying so;
* ``set_on_air`` never promoted the chosen feed's capture tier;
* no ``--turn-screen-off`` / ``--video-bit-rate`` in the scrcpy cmd;
* multi-device set ``reconnect_attempts=10**9``, and the grabber only
  recycled a dead handle after that many misses — a dropped feed was
  never reconnected; the supervisor likewise never restarted a source
  that existed but was not capturing;
* feed-health state went stale/false (instant OFFLINE on register,
  per-minute counters reset on every per-frame health update, fps
  never decaying, permanent reconnect penalty, alert spam).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from types import SimpleNamespace

import numpy as np
import pytest

from app.vision.capture.config import (
    CaptureConfig,
    CaptureTier,
    load_capture_config,
)
from app.vision.capture.feed_health_monitor import FeedHealthMonitor, HealthStatus
from app.vision.capture.frame_grabber import (
    CapturedFrame,
    FrameGrabber,
    FrameSource,
    SourceState,
    StreamConfig,
)
from app.vision.capture.multi_device import MultiDeviceCaptureManager
from app.vision.capture.scrcpy_capture import ScrcpyCapture

pytestmark = [pytest.mark.unit, pytest.mark.vision]


# ── 1. Tier profiles in config ──────────────────────────────────────

def test_default_tiers_separate_program_from_analysis():
    cfg = load_capture_config(env={})
    program = cfg.tier_profile(CaptureTier.PROGRAM)
    analysis = cfg.tier_profile(CaptureTier.ANALYSIS)
    assert (program.max_size, program.max_fps) == (1920, 60)
    assert program.video_bit_rate >= 12_000_000
    assert (analysis.max_size, analysis.max_fps) == (960, 15)
    # Legacy fields stay the ANALYSIS values (backward compatible:
    # the single-feed vision runtime is an analysis consumer).
    assert (cfg.scrcpy_max_size, cfg.scrcpy_max_fps) == (960, 15)
    summary = cfg.effective_tier_summary()
    assert summary["program"]["meets_1080p60"] is True
    assert summary["analysis"]["max_size"] == 960
    assert summary["turn_screen_off"] is False


def test_legacy_env_overrides_analysis_only_never_program():
    cfg = load_capture_config(env={
        "AEGIS_SCRCPY_MAX_SIZE": "1280",
        "AEGIS_SCRCPY_MAX_FPS": "24",
    })
    assert cfg.tier_profile("analysis").max_size == 1280
    assert cfg.tier_profile("analysis").max_fps == 24
    # The old single knob must not silently cap the program tier.
    assert cfg.tier_profile("program").max_size == 1920
    assert cfg.tier_profile("program").max_fps == 60


def test_program_env_override_is_explicit_and_warned(caplog):
    with caplog.at_level(logging.WARNING):
        cfg = load_capture_config(env={"AEGIS_PROGRAM_MAX_SIZE": "960",
                                       "AEGIS_PROGRAM_MAX_FPS": "15"})
    summary = cfg.effective_tier_summary()
    assert summary["program"]["max_size"] == 960
    assert summary["program"]["meets_1080p60"] is False
    assert any("program" in r.message.lower() for r in caplog.records)


def test_analysis_env_beats_legacy_and_values_are_clamped():
    cfg = load_capture_config(env={
        "AEGIS_SCRCPY_MAX_SIZE": "1280",
        "AEGIS_ANALYSIS_MAX_SIZE": "640",
        "AEGIS_PROGRAM_MAX_FPS": "-5",
        "AEGIS_PROGRAM_VIDEO_BIT_RATE": "1",
        "AEGIS_SCRCPY_TURN_SCREEN_OFF": "1",
    })
    assert cfg.tier_profile("analysis").max_size == 640
    assert cfg.tier_profile("program").max_fps >= 1
    assert cfg.tier_profile("program").video_bit_rate >= 100_000
    assert cfg.scrcpy_turn_screen_off is True


def test_capture_config_dataclass_defaults_match_env_defaults():
    cfg = CaptureConfig()
    assert cfg.tier_profile(CaptureTier.PROGRAM).max_size == 1920
    assert cfg.tier_profile(CaptureTier.ANALYSIS).max_fps == 15
    assert cfg.scrcpy_turn_screen_off is False


# ── 2. scrcpy command builder ───────────────────────────────────────

def test_scrcpy_bare_defaults_are_analysis_tier_unchanged():
    cap = ScrcpyCapture(serial="dev1")
    assert (cap.max_size, cap.max_fps) == (960, 15)
    cmd = cap.build_command("/usr/bin/scrcpy", "/tmp/video.mkv")
    assert cmd[cmd.index("--max-size") + 1] == "960"
    assert cmd[cmd.index("--max-fps") + 1] == "15"
    assert any(a.startswith("--video-bit-rate=") for a in cmd)
    assert "--turn-screen-off" not in cmd  # default off: operator visibility
    assert cap.effective_tier()["tier"] == "analysis"


def test_scrcpy_program_tier_and_turn_screen_off():
    cap = ScrcpyCapture(serial="dev1", tier=CaptureTier.PROGRAM,
                        turn_screen_off=True)
    assert (cap.max_size, cap.max_fps) == (1920, 60)
    assert cap.video_bit_rate >= 12_000_000
    cmd = cap.build_command("/usr/bin/scrcpy", "/tmp/video.mkv")
    assert cmd[cmd.index("--max-size") + 1] == "1920"
    assert cmd[cmd.index("--max-fps") + 1] == "60"
    assert "--turn-screen-off" in cmd
    eff = cap.effective_tier()
    assert eff["tier"] == "program" and eff["meets_1080p60"] is True
    assert eff["turn_screen_off"] is True


def test_scrcpy_explicit_cap_on_program_tier_is_visible_not_silent():
    cap = ScrcpyCapture(serial="dev1", tier="program", max_size=960, max_fps=15)
    eff = cap.effective_tier()
    assert eff["max_size"] == 960
    assert eff["meets_1080p60"] is False


def test_scrcpy_stale_frame_not_served_as_live():
    cap = ScrcpyCapture(serial="dev1")
    cap._latest_frame = np.zeros((4, 4, 3), dtype=np.uint8)
    cap._latest_frame_at = time.monotonic() - 60.0
    assert cap.read_frame() is None
    cap._latest_frame_at = time.monotonic()
    assert cap.read_frame() is not None


# ── 3. StreamConfig tier application ────────────────────────────────

def test_stream_config_default_analysis_and_program_promotion():
    cfg = StreamConfig(source_id="s", source_type=FrameSource.ADB_DEVICE)
    assert cfg.capture_tier == "analysis"
    assert (cfg.scrcpy_max_size, cfg.scrcpy_max_fps) == (960, 15)
    cfg.apply_tier_profile(CaptureConfig().tier_profile("program"))
    assert cfg.capture_tier == "program"
    assert (cfg.scrcpy_max_size, cfg.scrcpy_max_fps) == (1920, 60)
    assert cfg.scrcpy_video_bit_rate >= 12_000_000
    assert cfg.effective_tier()["meets_1080p60"] is True


# ── 4. Multi-device tiering ─────────────────────────────────────────

class _FakeGrabber:
    """Config-level grabber fake: records (re)starts, captures nothing."""

    def __init__(self):
        self.captures = {}
        self.capture_tasks = {}
        self.frame_buffers = {}
        self.started = []
        self.stopped = []
        self.sync = SimpleNamespace(alignment_report=lambda: {})

    def add_source(self, config):
        self.captures[config.source_id] = config
        self.frame_buffers[config.source_id] = deque()
        return config.source_id

    def remove_source(self, source_id):
        self.captures.pop(source_id, None)
        self.capture_tasks.pop(source_id, None)
        return True

    async def start_capture(self, source_id):
        self.started.append(source_id)
        self.capture_tasks[source_id] = SimpleNamespace(done=lambda: False)
        return True

    async def stop_capture(self, source_id):
        self.stopped.append(source_id)
        self.capture_tasks.pop(source_id, None)
        return True

    async def stop_all(self):
        self.capture_tasks.clear()

    def get_source_state(self, source_id):
        return SourceState.LIVE if source_id in self.captures else None

    def get_stats(self):
        return {"sources": {sid: {} for sid in self.captures}}

    def get_latest_frame(self, source_id, max_age_s=None):
        buf = self.frame_buffers.get(source_id)
        return buf[-1] if buf else None


class _FakeADB:
    def __init__(self, serials):
        self.serials = serials

    async def discover_devices(self):
        return [SimpleNamespace(serial=s, model="FakePhone",
                                connection_type="usb") for s in self.serials]


def _manager(backend="scrcpy", serials=("dev1", "dev2")):
    grabber = _FakeGrabber()
    mgr = MultiDeviceCaptureManager(
        capture_backend=backend,
        capture_config=CaptureConfig(backend=backend),
        adb_controller=_FakeADB(list(serials)),
        frame_grabber=grabber,
        max_slots=4,
    )
    return mgr, grabber


async def test_on_air_promotes_program_and_demotes_previous():
    mgr, grabber = _manager()
    for n, serial in ((1, "dev1"), (2, "dev2")):
        mgr._slots[n].serial = serial
        mgr._ensure_source(mgr._slots[n])
        await grabber.start_capture(mgr._slots[n].source_id)
    # Nobody on air: every feed is analysis tier.
    assert all(c.capture_tier == "analysis" for c in grabber.captures.values())

    payload = await mgr.set_on_air(2)
    cfg2 = grabber.captures[mgr._slots[2].source_id]
    cfg1 = grabber.captures[mgr._slots[1].source_id]
    assert (cfg2.capture_tier, cfg2.scrcpy_max_size, cfg2.scrcpy_max_fps) == (
        "program", 1920, 60)
    assert cfg2.target_fps == 60  # grabber polling must not cap program
    assert cfg1.capture_tier == "analysis"
    assert payload["capture_tier"] == "program"
    assert payload["tier_profile"]["meets_1080p60"] is True
    # Running scrcpy params are fixed at launch: promotion restarts it.
    assert mgr._slots[2].source_id in grabber.stopped
    assert grabber.started.count(mgr._slots[2].source_id) == 2

    await mgr.set_on_air(1)
    assert cfg1.capture_tier == "program"
    assert (cfg2.capture_tier, cfg2.scrcpy_max_size) == ("analysis", 960)

    status = await mgr.get_status()
    assert status["slots"][0]["capture_tier"] == "program"
    assert status["slots"][1]["capture_tier"] == "analysis"
    assert status["tier_summary"]["program"]["max_size"] == 1920


async def test_prearmed_on_air_slot_gets_program_tier_when_mapped():
    mgr, grabber = _manager()
    await mgr.set_on_air(3)  # no device/source yet
    mgr._slots[3].serial = "dev3"
    mgr._ensure_source(mgr._slots[3])
    cfg = grabber.captures[mgr._slots[3].source_id]
    assert cfg.capture_tier == "program"
    assert cfg.scrcpy_max_size == 1920


async def test_adb_poll_pacing_capped_but_tier_still_explicit():
    mgr, grabber = _manager(backend="adb_poll")
    mgr._slots[1].serial = "dev1"
    await mgr.set_on_air(1)
    mgr._ensure_source(mgr._slots[1])
    cfg = grabber.captures[mgr._slots[1].source_id]
    assert cfg.capture_tier == "program"
    # screencap polling cannot do 60fps; pacing stays at the old cap
    # and the slot status must not claim 1080p60 on this backend.
    assert cfg.target_fps == 10
    status = await mgr.get_status()
    assert status["slots"][0]["program_quality_met"] is False


async def test_supervisor_restarts_existing_but_dead_source():
    mgr, grabber = _manager()
    await mgr.discover_and_map()  # maps dev1/dev2, starts both
    assert len(grabber.started) == 2
    # Capture task dies (dropped feed); device still on ADB.
    grabber.capture_tasks.clear()
    grabber.started.clear()
    await mgr.discover_and_map()
    assert sorted(grabber.started) == sorted(grabber.captures)


async def test_supervisor_rebuilds_source_with_stale_serial():
    mgr, grabber = _manager()
    await mgr.discover_and_map()
    slot = mgr._slots[1]
    grabber.captures[slot.source_id].device_id = "stale-serial"
    await mgr.discover_and_map()
    assert grabber.captures[slot.source_id].device_id == slot.serial


def test_ensured_source_reconnect_policy_is_bounded():
    mgr, grabber = _manager()
    mgr._slots[1].serial = "dev1"
    mgr._ensure_source(mgr._slots[1])
    cfg = grabber.captures[mgr._slots[1].source_id]
    assert 1 <= cfg.reconnect_attempts <= 30  # was 10**9: never recycled
    assert cfg.feed_timeout_s > 0


async def test_program_jpeg_refuses_stale_frame():
    mgr, grabber = _manager()
    mgr._slots[1].serial = "dev1"
    mgr._ensure_source(mgr._slots[1])
    sid = mgr._slots[1].source_id
    old = CapturedFrame(frame_id=1, source_id=sid,
                        source_type=FrameSource.ADB_DEVICE,
                        timestamp=time.time() - 3600,
                        image=np.zeros((8, 8, 3), dtype=np.uint8))
    grabber.frame_buffers[sid] = deque([old])
    # Real grabber age-check is exercised via the manager's own guard:
    mgr._grabber = FrameGrabber()
    mgr._grabber.frame_buffers[sid] = deque([old])
    assert await mgr.program_jpeg(1) is None
    fresh = CapturedFrame(frame_id=2, source_id=sid,
                          source_type=FrameSource.ADB_DEVICE,
                          image=np.zeros((8, 8, 3), dtype=np.uint8))
    mgr._grabber.frame_buffers[sid] = deque([fresh])
    assert await mgr.program_jpeg(1) is not None


# ── 5. Grabber watchdog / reconnect ─────────────────────────────────

async def test_watchdog_recycles_dead_handle_despite_huge_attempt_cap():
    grabber = FrameGrabber()
    grabber.add_source(StreamConfig(
        source_id="dead", source_type=FrameSource.ADB_DEVICE,
        device_id="dev1", capture_backend="scrcpy", target_fps=50,
        reconnect_attempts=10 ** 9, reconnect_delay=0.05,
        feed_timeout_s=0.2,
    ))
    opens, closes = [], []

    def fake_open(config):
        handle = SimpleNamespace(n=len(opens))
        opens.append(handle)
        grabber._handles[config.source_id] = handle
        return handle

    async def no_frame(config, handle):
        return None

    grabber._open_handle = fake_open
    grabber._capture_frame = no_frame
    orig_close = grabber._close_handle

    def counting_close(source_id):
        if source_id in grabber._handles:
            closes.append(source_id)
        orig_close(source_id)

    grabber._close_handle = counting_close
    await grabber.start_capture("dead")
    try:
        await asyncio.sleep(0.9)
        assert closes, "dead handle was never recycled (no reconnect)"
        assert len(opens) >= 2, "capture never reopened after recycle"
        assert grabber.get_source_state("dead") == SourceState.RECONNECTING
    finally:
        await grabber.stop_all()


def test_backoff_is_capped_and_sanitised():
    grabber = FrameGrabber()
    assert grabber._next_backoff(1e9) == 60.0
    assert grabber._next_backoff(float("inf")) == 60.0
    assert 0 < grabber._next_backoff(float("nan")) <= 60.0
    assert 0 < grabber._next_backoff(-5.0) <= 60.0


async def test_open_failure_reports_reconnecting_immediately():
    grabber = FrameGrabber()
    grabber.add_source(StreamConfig(
        source_id="x", source_type=FrameSource.ADB_DEVICE, device_id="d",
        reconnect_attempts=10 ** 9, reconnect_delay=0.01,
    ))
    await grabber._note_failure(grabber.captures["x"], "boom", 0.01)
    assert grabber.get_source_state("x") == SourceState.RECONNECTING


def test_grabber_stats_expose_effective_tier():
    grabber = FrameGrabber()
    cfg = StreamConfig(source_id="s", source_type=FrameSource.ADB_DEVICE)
    cfg.apply_tier_profile(CaptureConfig().tier_profile("program"))
    grabber.add_source(cfg)
    stats = grabber.get_stats()["sources"]["s"]
    assert stats["capture_tier"] == "program"
    assert stats["tier_profile"]["max_size"] == 1920
    assert stats["tier_profile"]["meets_1080p60"] is True


# ── 6. Feed health monitor stale-state fixes ────────────────────────

def test_health_not_offline_immediately_after_register():
    m = FeedHealthMonitor()
    m.register_feed("f", expected_fps=15)
    health = m.update_health("f")
    assert health.status != HealthStatus.OFFLINE
    assert m.get_feed_health("f")["connection"]["last_frame_ago"] is None


def test_health_per_minute_counters_survive_per_frame_updates():
    m = FeedHealthMonitor()
    t0 = 1_000_000.0
    m.register_feed("f", expected_fps=15)
    m.feeds["f"].registered_at = t0
    m.feeds["f"].window_started_at = t0
    m.record_frame("f", timestamp=t0)
    for _ in range(40):
        m.record_frame_drop("f")
    # Grabber calls update_health per frame; that must not wipe the
    # per-minute drop counter before it can affect the score.
    for i in range(5):
        m.update_health("f", now=t0 + 0.1 * i)
    assert m.feeds["f"].frame_drops_last_minute == 40
    # …but the window does roll over after a minute.
    m.record_frame("f", timestamp=t0 + 61)
    m.update_health("f", now=t0 + 61)
    assert m.feeds["f"].frame_drops_last_minute == 0


def test_health_fps_decays_and_reconnect_penalty_expires():
    m = FeedHealthMonitor()
    t0 = 2_000_000.0
    m.register_feed("f", expected_fps=15)
    m.feeds["f"].registered_at = t0
    m.feeds["f"].window_started_at = t0
    for i in range(16):
        m.record_frame("f", timestamp=t0 + i / 15.0)
    m.update_health("f", now=t0 + 1.0)
    assert m.feeds["f"].actual_fps > 10
    m.update_health("f", now=t0 + 4.5)  # frames stopped, within timeout
    assert m.feeds["f"].actual_fps < 5

    for _ in range(10):
        m.record_error("f", "boom", now=t0)
    m.record_frame("f", timestamp=t0 + 61)
    health = m.update_health("f", now=t0 + 61)
    assert m.feeds["f"].reconnect_count == 10  # total kept for reporting
    assert health.health_score > 50  # old errors no longer penalise


def test_health_alerts_are_throttled():
    m = FeedHealthMonitor()
    t0 = 3_000_000.0
    m.register_feed("f", expected_fps=30)
    m.feeds["f"].registered_at = t0
    m.feeds["f"].window_started_at = t0
    m.record_frame("f", timestamp=t0)
    for _ in range(50):
        m.record_frame_drop("f")
    for i in range(20):
        m.update_health("f", now=t0 + 0.1 * i)
    assert len(m.alerts) <= 1


def test_health_reregister_preserves_counters():
    m = FeedHealthMonitor()
    m.register_feed("f")
    m.record_frame_drop("f")
    m.register_feed("f", expected_fps=60)
    assert m.feeds["f"].total_frame_drops == 1
    assert m.feeds["f"].expected_fps == 60
    assert math.isfinite(m.feeds["f"].health_score)
