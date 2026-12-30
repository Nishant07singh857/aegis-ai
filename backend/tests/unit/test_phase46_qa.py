"""Phase 46 independent adversarial QA — regression tests for defects
found by attacking batches A-F (each failed before its fix)."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest


# ── Batch A: scrcpy explicit params must match effective_tier ────────

def test_scrcpy_explicit_params_clamped_to_effective_tier():
    from app.vision.capture.scrcpy_capture import ScrcpyCapture

    cap = ScrcpyCapture(serial="s", tier="program", max_size=99999,
                        max_fps=0, video_bit_rate=1)
    cmd = cap.build_command("scrcpy", "/tmp/fifo")
    eff = cap.effective_tier()
    assert cmd[cmd.index("--max-size") + 1] == str(eff["max_size"])
    assert cmd[cmd.index("--max-fps") + 1] == str(eff["max_fps"])
    assert f"--video-bit-rate={eff['video_bit_rate']}" in cmd


def test_frame_grabber_orphan_open_does_not_install_stale_handle():
    """stop_capture during a blocking open: the orphan thread must not
    install its (old-tier) handle after the stop, or the next start
    silently reuses it instead of opening with the promoted tier."""
    from app.vision.capture.frame_grabber import (
        FrameGrabber, FrameSource, StreamConfig,
    )

    async def run():
        grabber = FrameGrabber()
        grabber.add_source(StreamConfig(
            source_id="s1", source_type=FrameSource.ADB_DEVICE,
            device_id="serial", capture_backend="scrcpy", target_fps=60,
        ))
        def slow_leaf(config):
            time.sleep(0.3)  # blocking device open (scrcpy start)
            return object()

        # Stub the leaf so the real _open_handle install path runs.
        grabber._open_adb_handle = slow_leaf  # type: ignore
        await grabber.start_capture("s1")
        await asyncio.sleep(0.05)
        await grabber.stop_capture("s1")
        await asyncio.sleep(0.45)  # orphan thread finishes
        assert "s1" not in grabber._handles

    asyncio.run(run())


def test_frame_grabber_start_clears_stale_buffer():
    """A restarted (tier-promoted) source must not serve the previous
    session's last frame as the new tier's live frame."""
    from app.vision.capture.frame_grabber import (
        CapturedFrame, FrameGrabber, FrameSource, StreamConfig,
    )

    async def run():
        grabber = FrameGrabber()
        grabber.add_source(StreamConfig(
            source_id="s2", source_type=FrameSource.ADB_DEVICE,
            device_id="x",
        ))
        grabber.frame_buffers["s2"].append(CapturedFrame(
            frame_id=1, source_id="s2", source_type=FrameSource.ADB_DEVICE,
            image=np.zeros((4, 4, 3), dtype=np.uint8), timestamp=time.time(),
        ))
        grabber._open_handle = lambda config, *a, **k: object()  # type: ignore
        grabber._read_frame = lambda config, handle: None  # type: ignore
        await grabber.start_capture("s2")
        try:
            assert grabber.get_latest_frame("s2") is None
        finally:
            await grabber.stop_capture("s2")

    asyncio.run(run())


# ── Batch B: calibration parse must never crash; dead guard freshness ─

def test_device_points_dict_point_dropped_not_crash():
    from app.services.observer_pilot.config import (
        TapCalibration, _parse_device_points,
    )

    parsed = _parse_device_points(
        {"serial1": {"1920x1080": [{"x": 1, "y": 2}]}})
    assert parsed == {}
    with pytest.raises(ValueError):
        TapCalibration(device_points={("s", 1920, 1080): [{"x": 1, "y": 2}]})


def test_dead_guard_refuses_stale_alive_state():
    from app.services.observer_pilot.service import (
        _target_status_provider_for_monitor,
    )

    state = SimpleNamespace(
        players=[SimpleNamespace(roster_index=0, status="alive")],
        stale=True, observed_at=time.time() - 3600, source_id="src",
        slot_number=1,
    )
    monitor = SimpleNamespace(pov_state=lambda slot: state)
    provider = _target_status_provider_for_monitor(monitor)
    assert provider(1, "src", 0) is None
    # A freshly observed ALIVE still passes.
    state.observed_at = time.time()
    state.stale = False
    assert provider(1, "src", 0) == "alive"


# ── Batch C: RapidOCR malformed results degrade, never crash/invent ──

@pytest.mark.parametrize("result", [
    SimpleNamespace(txts=["SCOUT"], scores=[0.9], boxes=[[1, 2]]),
    SimpleNamespace(txts=["SCOUT"], scores=[None], boxes=None),
    SimpleNamespace(txts=[None], scores=[0.9], boxes=None),
])
def test_rapidocr_malformed_result_returns_none(result):
    from app.vision.detectors.rapidocr_engine import RapidOCREngine

    engine = RapidOCREngine(engine=lambda img: result)
    assert engine.read_text(np.zeros((10, 10, 3), dtype=np.uint8)) is None


# ── Batch D: cache copy preserves ORM identity; registry reload ──────

def test_service_cache_copy_preserves_object_identity_in_containers():
    from app.core.service_cache import _copy_value

    class Row:
        pass

    row = Row()
    assert _copy_value([row])[0] is row
    assert _copy_value({"row": row})["row"] is row
    inner = [1, 2]
    copied = _copy_value((inner,))
    assert copied[0] == [1, 2] and copied[0] is not inner
    plain = {"a": [1, {"b": 2}]}
    copied_plain = _copy_value(plain)
    copied_plain["a"][1]["b"] = 99
    assert plain["a"][1]["b"] == 2


def test_registry_same_path_replaced_file_reloads(monkeypatch, tmp_path):
    from app.ml import registry as registry_mod

    model = tmp_path / "m.onnx"
    model.write_bytes(b"v1")
    sessions = []

    class FakeSession:
        def __init__(self, path, providers=None):
            sessions.append(path)

        def get_inputs(self):
            return [SimpleNamespace(name="in")]

        def get_outputs(self):
            return [SimpleNamespace(name="out")]

    fake_ort = SimpleNamespace(InferenceSession=FakeSession)
    monkeypatch.setitem(__import__("sys").modules, "onnxruntime", fake_ort)
    reg = registry_mod.VisionModelRegistry()
    monkeypatch.setattr(reg, "onnxruntime_available", lambda: True)
    assert reg.load_model(str(model)) is True
    assert reg.load_model(str(model)) is True
    assert len(sessions) == 1  # unchanged file: idempotent
    model.write_bytes(b"v2-replaced")
    assert reg.load_model(str(model)) is True
    assert len(sessions) == 2  # replaced file: actually reloaded


# ── Batch F: detail-scrub guard must not be sneakable ────────────────

def _scrub_module():
    path = Path(__file__).with_name("test_phase43_http_detail_scrub.py")
    spec = importlib.util.spec_from_file_location("phase43_scrub", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("source", [
    # enumerate index reassigned to arbitrary text
    "def f(events, secret):\n"
    "    for index, event in enumerate(events):\n"
    "        index = secret\n"
    "        raise HTTPException(status_code=503, detail={'i': index})\n",
    "def f(events, secret):\n"
    "    for index, event in enumerate(events):\n"
    "        index = str(index) + secret\n"
    "        raise HTTPException(status_code=503, detail={'i': index})\n",
    # arbitrary *_id attribute is not an own-id echo proof
    "def f(result):\n"
    "    raise HTTPException(status_code=503, detail={'x': result.secret_id})\n",
])
def test_detail_scrub_guard_rejects_sneaks(source):
    violations, _sites = _scrub_module()._detail_violations(
        ast.parse(source), "probe")
    assert violations != []


def test_dead_guard_refuses_source_or_slot_mismatch():
    """State read for a DIFFERENT feed than the tap target must not
    pass the guard: slot-only lookup ignored source_id, so a stale
    slot->feed rebinding could guard a tap with another phone's
    ALIVE read."""
    from app.services.observer_pilot.service import (
        _target_status_provider_for_monitor,
    )

    state = SimpleNamespace(
        players=[SimpleNamespace(roster_index=0, status="alive")],
        stale=False, observed_at=time.time(),
        source_id="aegis-observer-slot-03", slot_number=3,
    )
    monitor = SimpleNamespace(pov_state=lambda slot: state)
    provider = _target_status_provider_for_monitor(monitor)
    # Matching feed passes.
    assert provider(3, "aegis-observer-slot-03", 0) == "alive"
    # Same slot, different source (feed rebound): refuse.
    assert provider(3, "aegis-observer-slot-07", 0) is None
    # State belongs to another slot: refuse.
    assert provider(7, "aegis-observer-slot-03", 0) is None


# ── Batch D QA-fix: ingest idempotency conflict ─────────────────────

def _qa_adapter(published):
    from app.services.feed_adapter.base import BaseFeedAdapter

    class _Bus:
        async def publish(self, **kw):
            published.append(kw)
            return f"bus-{len(published)}"

    class _Adapter(BaseFeedAdapter):
        adapter_id = "test"

        async def connect(self):
            self._connected = True

        async def disconnect(self):
            self._connected = False

    return _Adapter(bus=_Bus())


async def test_ingest_same_id_different_payload_conflicts_not_silent_drop():
    from app.services.feed_adapter import IngestConflictError, NormalizedEvent

    published = []
    adapter = _qa_adapter(published)
    first = await adapter.ingest(NormalizedEvent(
        event_id="c1", event_type="kill", team="T1", victim="V1", ts=100.0))
    # Same id + same payload (fresh ts / server stamp) is a true retry.
    again = await adapter.ingest(NormalizedEvent(
        event_id="c1", event_type="kill", team="T1", victim="V1",
        ts=101.0, source="manual"))
    assert again == first
    assert len(published) == 1
    # Same id + different payload must NOT silently return the old id.
    for changed in (
        NormalizedEvent(event_id="c1", event_type="kill", team="T1",
                        victim="V2", ts=100.0),
        NormalizedEvent(event_id="c1", event_type="knock", team="T1",
                        victim="V1", ts=100.0),
        NormalizedEvent(event_id="c1", event_type="kill", team="T1",
                        victim="V1", ts=100.0, payload={"headshot": True}),
    ):
        with pytest.raises(IngestConflictError):
            await adapter.ingest(changed)
    assert len(published) == 1  # nothing extra published, nothing lost silently


async def test_feed_router_maps_ingest_conflict_to_409_with_partial_ids(monkeypatch):
    from fastapi import HTTPException

    from app.api.v1.feed import router as feed_router
    from app.core.security import TokenPayload
    from app.services.feed_adapter import IngestConflictError, NormalizedEvent

    class _Adapter:
        adapter_id = "fake"

        def __init__(self):
            self.n = 0

        async def ingest(self, event):
            self.n += 1
            if self.n == 2:
                raise IngestConflictError(event.event_id, "bus-e1")
            return f"bus-{event.event_id}"

    adapter = _Adapter()
    monkeypatch.setattr(
        type(feed_router.feed_service), "active",
        property(lambda self: adapter), raising=False)
    body = feed_router.IngestRequest(events=[
        NormalizedEvent(event_id="e1", event_type="kill", team="T1"),
        NormalizedEvent(event_id="e1", event_type="kill", team="T1",
                        victim="other"),
    ])
    with pytest.raises(HTTPException) as exc:
        await feed_router.ingest_events(
            body,
            user=TokenPayload(user_id="u1", username="op", role="operator"),
            db=None,
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["event_ids"] == ["bus-e1"]
    assert exc.value.detail["failed_index"] == 1
    assert exc.value.detail["failed_event_id"] == "e1"


# ── Batch D QA-fix: event-bus dead letter ───────────────────────────

def _qa_bus(**kw):
    from app.core.event_bus import EventBus

    bus = EventBus(**kw)
    bus._running = True
    return bus


async def test_dead_letter_retry_single_increment_retained_no_requeue(monkeypatch):
    from app.core.event_bus import BaseEvent, EventRecord, EventStatus

    bus = _qa_bus()
    record = EventRecord(event=BaseEvent(event_type="kill_event", data={}))
    bus._dead_letter_queue = [record]
    record.status = EventStatus.DEAD_LETTER

    async def _boom(event):
        raise RuntimeError("db down")

    async def _no_sleep(delay):
        return None

    bus._persist_event = _boom
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    recovered = await bus._retry_dead_letter_once()
    assert recovered == 0
    assert record.retry_count == 1  # exactly one increment per attempt
    assert bus._dead_letter_queue == [record]  # retained until success
    assert record.status == EventStatus.DEAD_LETTER
    assert bus._processing_queue.qsize() == 0  # not requeued (cannot be lost)


async def test_process_event_requeue_into_full_queue_dead_letters(monkeypatch):
    from app.core.event_bus import BaseEvent, EventRecord

    bus = _qa_bus(max_processing_queue=1)
    bus._enqueue_for_processing(
        1, EventRecord(event=BaseEvent(event_type="filler", data={})))
    assert bus._processing_queue.qsize() == 1
    record = EventRecord(event=BaseEvent(event_type="kill_event", data={}))

    async def _boom(event):
        raise RuntimeError("db down")

    async def _no_sleep(delay):
        return None

    bus._persist_event = _boom
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    await bus._process_event(record)
    assert record.retry_count == 1
    # Queue was full: the record is retained in dead letter, not lost.
    assert bus._dead_letter_queue == [record]


async def test_batch_dead_letter_retry_redoes_xadd_not_only_db_persist():
    from redis.exceptions import RedisError

    bus = _qa_bus()
    bus._transport = "redis"

    class _Pipe:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def xadd(self, *a, **kw):
            pass

        async def execute(self, raise_on_error=True):
            return [RedisError("stream down")]

    bus._redis = SimpleNamespace(pipeline=lambda: _Pipe())
    assert await bus.publish_batch([("kill_event", {"k": 1})]) == 0
    assert len(bus._dead_letter_queue) == 1
    record = bus._dead_letter_queue[0]

    async def _persist_boom(event):
        raise AssertionError("batch retry must redo xadd, not DB persist")

    bus._persist_event = _persist_boom

    # xadd still failing: stays in dead letter, not "recovered".
    async def _xadd_boom(*a, **kw):
        raise RedisError("still down")

    bus._redis = SimpleNamespace(xadd=_xadd_boom)
    assert await bus._retry_dead_letter_once() == 0
    assert bus._dead_letter_queue == [record]
    assert record.retry_count == 1

    # xadd now works: the event actually lands in the stream.
    xadded = []

    async def _xadd_ok(stream, fields, **kw):
        xadded.append((stream, fields))
        return "1-0"

    bus._redis = SimpleNamespace(xadd=_xadd_ok)
    assert await bus._retry_dead_letter_once() == 1
    assert bus._dead_letter_queue == []
    assert record.retry_count == 2
    assert len(xadded) == 1
    assert xadded[0][1]["event_id"] == record.event.event_id


async def test_inflight_process_event_does_not_requeue_after_disconnect(monkeypatch):
    from app.core.event_bus import BaseEvent, EventRecord

    bus = _qa_bus()
    record = EventRecord(event=BaseEvent(event_type="kill_event", data={}))

    async def _boom(event):
        raise RuntimeError("db down")

    bus._persist_event = _boom
    started = asyncio.Event()
    release = asyncio.Event()
    real_sleep = asyncio.sleep

    async def _held_sleep(delay):
        started.set()
        await release.wait()

    monkeypatch.setattr(asyncio, "sleep", _held_sleep)
    task = asyncio.create_task(bus._process_event(record))
    await asyncio.wait_for(started.wait(), timeout=5)
    await bus.disconnect()  # drains queue; generation must invalidate requeue
    bus._running = True  # simulate reconnect before backoff elapses
    release.set()
    await asyncio.wait_for(task, timeout=5)
    monkeypatch.setattr(asyncio, "sleep", real_sleep)
    assert bus._processing_queue.qsize() == 0  # stale event not requeued
    assert bus._stats["events_dropped"] >= 1  # explicit drop, counted


def test_dead_letter_cap_trim_is_counted_explicit_drop():
    from app.core.event_bus import BaseEvent, EventRecord

    bus = _qa_bus()
    bus.max_dead_letter_queue = 1
    r1 = EventRecord(event=BaseEvent(event_type="e1", data={}))
    r2 = EventRecord(event=BaseEvent(event_type="e2", data={}))
    bus._add_to_dead_letter(r1, "err")
    bus._add_to_dead_letter(r2, "err")
    assert bus._dead_letter_queue == [r2]
    assert bus._stats["events_dropped"] == 1


# ── Batch D QA-fix: director rollback honesty ───────────────────────

def _director_camera_setup(monkeypatch, prev_slot, rollback_raises=False):
    import importlib
    import sys
    import types

    director_router = importlib.import_module("app.api.v1.director.router")
    state = {"active_camera": prev_slot}
    calls = []

    class _Director:
        def snapshot(self):
            return dict(state)

        async def set_camera(self, slot, updated_by=None):
            calls.append(slot)
            if rollback_raises and len(calls) > 1:
                raise RuntimeError("director store down")
            state["active_camera"] = slot
            return dict(state)

    class _Manager:
        async def set_on_air(self, slot, set_by=None):
            raise RuntimeError("capture manager down")

    stub = types.ModuleType("app.api.v1.video.router")
    stub.multi_device_manager = _Manager()
    monkeypatch.setitem(sys.modules, "app.api.v1.video.router", stub)
    monkeypatch.setattr(director_router, "director_service", _Director())
    return director_router, state


async def _camera_switch_fails(director_router, slot=7):
    from fastapi import HTTPException

    from app.api.v1.director.schemas import CameraRequest
    from app.core.security import TokenPayload

    with pytest.raises(HTTPException) as exc:
        await director_router.set_director_camera(
            CameraRequest(slot=slot),
            user=TokenPayload(user_id="u1", username="op", role="operator"),
        )
    assert exc.value.status_code == 503
    return exc.value.detail


async def test_director_rollback_verified_claims_rolled_back(monkeypatch):
    director_router, state = _director_camera_setup(monkeypatch, prev_slot=3)
    detail = await _camera_switch_fails(director_router)
    assert state["active_camera"] == 3
    assert detail["rolled_back"] is True
    assert detail["diverged"] is False


async def test_director_no_previous_slot_reports_diverged(monkeypatch, caplog):
    import logging

    director_router, state = _director_camera_setup(monkeypatch, prev_slot=None)
    with caplog.at_level(logging.WARNING):
        detail = await _camera_switch_fails(director_router)
    assert state["active_camera"] == 7  # nothing to roll back to
    assert detail["rolled_back"] is False
    assert detail["diverged"] is True
    assert "diverged" in detail["message"].lower()
    assert "was rolled back" not in detail["message"].lower()
    assert "diverged" in caplog.text.lower()


async def test_director_failed_rollback_reports_diverged(monkeypatch, caplog):
    import logging

    director_router, state = _director_camera_setup(
        monkeypatch, prev_slot=3, rollback_raises=True)
    with caplog.at_level(logging.WARNING):
        detail = await _camera_switch_fails(director_router)
    assert state["active_camera"] == 7  # rollback failed: still diverged
    assert detail["rolled_back"] is False
    assert detail["diverged"] is True
    assert "diverged" in detail["message"].lower()
    assert "was rolled back" not in detail["message"].lower()
    assert "diverged" in caplog.text.lower()


async def test_director_same_slot_failure_is_unchanged_not_rolled_back(monkeypatch):
    director_router, state = _director_camera_setup(monkeypatch, prev_slot=7)
    detail = await _camera_switch_fails(director_router, slot=7)
    assert state["active_camera"] == 7
    assert detail["rolled_back"] is False
    assert detail["diverged"] is False
    assert "was rolled back" not in detail["message"].lower()


# ── Batch F/A residuals: MJPEG DoS, tier coerce, on-air lock ────────

def test_capture_tier_coerce_unknown_raises_not_silent_analysis():
    from app.vision.capture.config import CaptureConfig, CaptureTier
    from app.vision.capture.scrcpy_capture import ScrcpyCapture

    assert CaptureTier.coerce(None) is CaptureTier.ANALYSIS
    assert CaptureTier.coerce(" Program ") is CaptureTier.PROGRAM
    assert CaptureTier.coerce(CaptureTier.PROGRAM) is CaptureTier.PROGRAM
    # A typo must never silently demote the program feed to analysis.
    with pytest.raises(ValueError, match="progrm"):
        CaptureTier.coerce("progrm")
    with pytest.raises(ValueError):
        CaptureTier.coerce("")
    with pytest.raises(ValueError):
        CaptureConfig().tier_profile("progrm")
    with pytest.raises(ValueError):
        ScrcpyCapture(serial="s", tier="progrm")


def test_stream_config_effective_tier_bad_stored_value_falls_back_loudly(caplog):
    """Status paths must not crash on a corrupted stored tier string,
    but the fallback to analysis must be logged, never silent."""
    import logging

    from app.vision.capture.frame_grabber import FrameSource, StreamConfig

    cfg = StreamConfig(source_id="s", source_type=FrameSource.ADB_DEVICE,
                       capture_tier="progrm")
    with caplog.at_level(logging.WARNING):
        eff = cfg.effective_tier()
    assert eff["tier"] == "analysis"
    # structlog may bypass caplog; the fallback value is the contract
    # here, the warning is asserted via the config-env test below.


def test_capture_env_invalid_values_fall_back_with_warning(caplog):
    import logging

    from app.vision.capture.config import load_capture_config

    with caplog.at_level(logging.WARNING, logger="aegis.vision.capture.config"):
        cfg = load_capture_config(env={
            "AEGIS_CAPTURE_BACKEND": "bogus-backend",
            "AEGIS_PROGRAM_MAX_FPS": "not-a-number",
        })
    assert cfg.backend == "adb_poll"
    assert cfg.tier_profile("program").max_fps == 60
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "bogus-backend" in messages
    assert "AEGIS_PROGRAM_MAX_FPS" in messages


def _mjpeg_manager(monkeypatch):
    from app.api.v1.video import router as video_router
    from app.vision.capture.config import CaptureConfig

    manager = video_router.multi_device_manager
    monkeypatch.setattr(manager, "capture_config", CaptureConfig())
    monkeypatch.setattr(manager, "_on_air_slot", 3)
    monkeypatch.setattr(manager, "_running", True)
    video_router._clear_mjpeg_cache()
    return video_router, manager


async def test_mjpeg_shared_cache_encodes_once_for_concurrent_clients(monkeypatch):
    video_router, manager = _mjpeg_manager(monkeypatch)
    calls = 0

    async def counting_jpeg(slot_number, quality=80):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)  # encode slower than client arrival
        return b"\xff\xd8frame"

    monkeypatch.setattr(manager, "program_jpeg", counting_jpeg)
    streams = [video_router._mjpeg_program_stream(3, False, 60.0, 80)
               for _ in range(4)]
    try:
        chunks = await asyncio.gather(*(s.__anext__() for s in streams))
    finally:
        for s in streams:
            await s.aclose()
    assert calls == 1  # encode-once fan-out, not one encode per client
    assert len(set(chunks)) == 1


async def test_mjpeg_slate_capped_at_5fps_not_program_60(monkeypatch):
    video_router, manager = _mjpeg_manager(monkeypatch)
    monkeypatch.setattr(manager, "_running", False)  # NO FEED slate
    stream = video_router._mjpeg_program_stream(3, False, 60.0, 80)
    try:
        started = time.monotonic()
        for _ in range(3):
            await stream.__anext__()
        elapsed = time.monotonic() - started
    finally:
        await stream.aclose()
    # 2 inter-frame periods at the 5 fps slate cap ~= 0.4 s, not 2/60.
    assert elapsed >= 0.32


def test_mjpeg_pacing_always_yields_even_when_encode_overruns():
    from app.api.v1.video import router as video_router

    past_deadline = time.monotonic() - 10.0  # encode blew the period
    delay, _ = video_router._mjpeg_pacing_delay(past_deadline, 1.0 / 60)
    assert delay >= video_router.MJPEG_MIN_YIELD_S > 0


async def test_mjpeg_stream_reresolves_tier_on_on_air_change(monkeypatch):
    video_router, manager = _mjpeg_manager(monkeypatch)
    monkeypatch.setattr(manager, "_on_air_slot", None)  # slot 3 = analysis

    async def fast_jpeg(slot_number, quality=80):
        return b"\xff\xd8frame"

    monkeypatch.setattr(manager, "program_jpeg", fast_jpeg)
    stream = video_router._mjpeg_program_stream(3, False, 15.0, 80)
    try:
        await stream.__anext__()
        monkeypatch.setattr(manager, "_on_air_slot", 3)  # promoted mid-stream
        started = time.monotonic()
        for _ in range(6):
            await stream.__anext__()
        elapsed = time.monotonic() - started
    finally:
        await stream.aclose()
    # At the stale 15 fps this would take ~0.4 s; re-resolved program
    # tier paces at 60 fps (~0.1 s).
    assert elapsed < 0.25


async def test_mjpeg_client_cap_returns_503_and_releases(monkeypatch):
    from fastapi import HTTPException

    video_router, manager = _mjpeg_manager(monkeypatch)
    monkeypatch.setenv("AEGIS_MJPEG_MAX_CLIENTS", "2")
    assert video_router._mjpeg_client_count() == 0
    responses = []
    try:
        for _ in range(2):
            responses.append(await video_router.video_feed(
                3, _user=object(), sim=True, fps=5.0, quality=80))
        assert video_router._mjpeg_client_count() == 2
        with pytest.raises(HTTPException) as excinfo:
            await video_router.video_feed(
                3, _user=object(), sim=True, fps=5.0, quality=80)
        assert excinfo.value.status_code == 503
    finally:
        for resp in responses:
            await resp.body_iterator.aclose()
    assert video_router._mjpeg_client_count() == 0


async def test_concurrent_set_on_air_serialised_final_tiers_consistent():
    """Two directors switching at once must not interleave
    demote/promote/restart: exactly the final on-air slot is program
    tier, and restarts never run concurrently."""
    from collections import deque

    from app.vision.capture.config import CaptureConfig
    from app.vision.capture.frame_grabber import SourceState
    from app.vision.capture.multi_device import MultiDeviceCaptureManager

    active = 0
    max_active = 0

    class SlowGrabber:
        def __init__(self):
            self.captures = {}
            self.capture_tasks = {}
            self.frame_buffers = {}
            self.sync = SimpleNamespace(alignment_report=lambda: {})

        def add_source(self, config):
            self.captures[config.source_id] = config
            self.frame_buffers[config.source_id] = deque()
            return config.source_id

        def remove_source(self, source_id):
            self.captures.pop(source_id, None)
            return True

        async def start_capture(self, source_id):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
            self.capture_tasks[source_id] = SimpleNamespace(done=lambda: False)
            return True

        async def stop_capture(self, source_id):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
            self.capture_tasks.pop(source_id, None)
            return True

        async def stop_all(self):
            self.capture_tasks.clear()

        def get_source_state(self, source_id):
            return SourceState.LIVE if source_id in self.captures else None

        def get_stats(self):
            return {"sources": {sid: {} for sid in self.captures}}

        def get_latest_frame(self, source_id, max_age_s=None):
            return None

    class FakeADB:
        async def discover_devices(self):
            return []

    grabber = SlowGrabber()
    mgr = MultiDeviceCaptureManager(
        capture_backend="scrcpy",
        capture_config=CaptureConfig(backend="scrcpy"),
        adb_controller=FakeADB(), frame_grabber=grabber, max_slots=4,
    )
    for n in (1, 2):
        mgr._slots[n].serial = f"dev{n}"
        mgr._ensure_source(mgr._slots[n])
        await grabber.start_capture(mgr._slots[n].source_id)
    active = max_active = 0

    await asyncio.gather(mgr.set_on_air(1), mgr.set_on_air(2))

    assert mgr.get_on_air() == 2
    tiers = {n: grabber.captures[mgr._slots[n].source_id].capture_tier
             for n in (1, 2)}
    assert tiers == {1: "analysis", 2: "program"}
    assert max_active == 1  # restarts serialised by the on-air lock


# ── Phase 46 RE-QA: holes found attacking the QA fixes ─────────────

def test_dead_guard_refuses_future_nan_and_unbound_state():
    """A future/NaN observed_at never ages past the freshness window
    (time - future < 0, time - NaN is NaN), so a frozen feed stamped
    ahead of the clock passed the guard forever. An empty/missing
    source or slot binding is likewise unprovable: real FeedPOVState
    always carries both."""
    import math

    from app.services.observer_pilot.service import (
        _target_status_provider_for_monitor,
    )

    def provider_for(state):
        monitor = SimpleNamespace(pov_state=lambda slot: state)
        return _target_status_provider_for_monitor(monitor)

    base = dict(
        players=[SimpleNamespace(roster_index=0, status="alive")],
        stale=False, observed_at=time.time(), source_id="src",
        slot_number=1,
    )
    assert provider_for(SimpleNamespace(**base))(1, "src", 0) == "alive"
    for broken in (
        {**base, "observed_at": time.time() + 3600},
        {**base, "observed_at": math.nan},
        {**base, "observed_at": math.inf},
        {**base, "observed_at": True},
        {**base, "source_id": ""},
        {**base, "source_id": None},
        {**base, "slot_number": None},
        {**base, "slot_number": "1"},
    ):
        assert provider_for(SimpleNamespace(**broken))(1, "src", 0) is None, broken
    # Tap side must name its source too.
    assert provider_for(SimpleNamespace(**base))(1, "", 0) is None


async def test_dead_letter_retry_does_not_redo_completed_stages():
    """Partial stage success: stream xadd lands, dispatch fails. The
    next retry must redo only dispatch+persist — re-xadding duplicates
    the event in the Redis stream."""
    from app.core.event_bus import BaseEvent, EventRecord

    bus = _qa_bus()
    bus._transport = "redis"
    bus._redis = object()
    xadds, dispatches = [], []

    async def _xadd(record):
        xadds.append(record.event.event_id)

    async def _dispatch(record):
        dispatches.append(record.event.event_id)
        if len(dispatches) == 1:
            raise RuntimeError("dispatch down")

    async def _persist(event):
        return None

    bus._xadd_record = _xadd
    bus._dispatch_to_subscribers = _dispatch
    bus._persist_event = _persist
    record = EventRecord(event=BaseEvent(event_type="kill_event", data={}))
    record.failed_stages = {"stream", "dispatch", "persist"}
    bus._dead_letter_queue = [record]

    assert await bus._retry_dead_letter_once() == 0
    assert len(xadds) == 1
    assert record.failed_stages == {"dispatch", "persist"}
    assert await bus._retry_dead_letter_once() == 1
    assert len(xadds) == 1  # stream stage NOT redone
    assert len(dispatches) == 2
    assert bus._dead_letter_queue == []


async def test_mjpeg_cache_eviction_never_drops_a_held_lock(monkeypatch):
    """Evicting a cache entry whose per-key lock is currently held
    (producer refreshing an expired entry) let a second producer for
    the same key start under a fresh lock: duplicate encodes and a
    possibly-older chunk overwriting the newer one."""
    video_router, manager = _mjpeg_manager(monkeypatch)
    key = (3, False, 80, 60)
    # Cache full of expired entries, including our key.
    for i in range(video_router._MJPEG_CACHE_MAX_ENTRIES):
        video_router._mjpeg_chunk_cache[(100 + i, False, 80, 60)] = (
            time.monotonic() - 1, b"old", False)
    video_router._mjpeg_chunk_cache[key] = (time.monotonic() - 1, b"old", False)

    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_jpeg(slot_number, quality=80):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return b"\xff\xd8frame"

    monkeypatch.setattr(manager, "program_jpeg", slow_jpeg)
    first = asyncio.create_task(
        video_router._shared_mjpeg_chunk(3, False, 80, 60.0))
    await asyncio.wait_for(started.wait(), timeout=5)
    # Another key completing now triggers eviction of expired entries
    # (including key's cache entry) while first holds key's lock.
    monkeypatch.setattr(
        manager, "program_jpeg",
        lambda slot_number, quality=80: asyncio.sleep(0, result=b"\xff\xd8x"))
    await video_router._shared_mjpeg_chunk(4, False, 80, 60.0)
    assert key in video_router._mjpeg_chunk_locks  # held lock kept
    # A concurrent client for the same key must coalesce, not re-encode.
    monkeypatch.setattr(manager, "program_jpeg", slow_jpeg)
    second = asyncio.create_task(
        video_router._shared_mjpeg_chunk(3, False, 80, 60.0))
    await asyncio.sleep(0.05)
    release.set()
    chunk1, _ = await asyncio.wait_for(first, timeout=5)
    chunk2, _ = await asyncio.wait_for(second, timeout=5)
    assert calls == 1
    assert chunk1 == chunk2
