"""Phase 46 Batch B — scrcpy control-channel player switching.

Root causes under test:
  * every tap spawned ``adb shell input tap`` (100-350 ms class) — no
    persistent control channel existed in observer_pilot;
  * uncalibrated default tap fractions still produced a physical tap
    (flag stamped, tap sent anyway) — a guessed tap;
  * the dead-player guard lived only in rules/service decision time,
    so a player dying between decision and tap could still be tapped.

No hardware: the transport is a fake recording exact wire bytes.
Expected bytes are derived from the scrcpy control protocol layout
(type/action/pointer_id/position/pressure/action_button/buttons,
big-endian — upstream ``control_msg.c`` INJECT_TOUCH_EVENT, 32 bytes
current framing, 28 bytes pre-action_button framing), never copied
from the implementation's output.
"""

from __future__ import annotations

import asyncio
import json
import struct
from types import SimpleNamespace
from typing import List, Optional

import numpy as np
import pytest

from app.services.observer_pilot.config import (
    ExecutorConfig,
    TapCalibration,
    TapPoint,
)
from app.services.observer_pilot.executor import POVTapExecutor, PilotControl
from app.services.observer_pilot.scrcpy_control import (
    ACTION_DOWN,
    ACTION_UP,
    POINTER_ID_GENERIC_FINGER,
    ControlChannelError,
    ControlChannelUnavailable,
    ScrcpyControlTapper,
    SocketControlTransport,
    build_inject_touch_event,
    build_tap_payload,
    parse_control_endpoints,
)
from app.services.observer_pilot.types import POVPlayerStatus

SLOT = 3
SOURCE = "aegis-observer-slot-03"
SERIAL = "SER123"
NOW = 1_700_000_000.0
# Fixed per-device player-button pixels for SERIAL at 1920x1080.
DEVICE_POINTS = [(100, 950), (300, 950), (500, 950), (700, 950)]


def calibrated() -> TapCalibration:
    return TapCalibration(
        device_points={(SERIAL, 1920, 1080): list(DEVICE_POINTS)}
    )


class FakeADB:
    def __init__(self, fail: bool = False) -> None:
        self.calls: List[tuple] = []
        self.fail = fail

    async def tap(self, serial: str, x: int, y: int) -> bool:
        self.calls.append((serial, x, y))
        if self.fail:
            raise RuntimeError("adb gone")
        return True


class FakeSend:
    """Mockable socket abstraction: records (serial, payload)."""

    def __init__(self, error: Optional[Exception] = None) -> None:
        self.calls: List[tuple] = []
        self.error = error

    async def __call__(self, serial: str, payload: bytes) -> None:
        self.calls.append((serial, payload))
        if self.error is not None:
            raise self.error


class ScriptedReader:
    def __init__(self, sequence: List[Optional[int]]) -> None:
        self._sequence = list(sequence)
        self._last: Optional[int] = None

    def __call__(self, frame) -> Optional[int]:
        if self._sequence:
            self._last = self._sequence.pop(0)
        return self._last


def frame(width: int = 1920, height: int = 1080) -> np.ndarray:
    return np.zeros((height, width, 3), dtype=np.uint8)


def make_executor(
    *,
    adb: Optional[FakeADB] = None,
    send: Optional[FakeSend] = None,
    reader=None,
    calibration: Optional[TapCalibration] = None,
    config: Optional[ExecutorConfig] = None,
    status_provider=None,
    control: Optional[PilotControl] = None,
    width: int = 1920,
    height: int = 1080,
    frame_override=None,
) -> POVTapExecutor:
    cfg = config or ExecutorConfig(
        verify_timeout_s=0.15,
        verify_poll_s=0.01,
        calibration=calibration if calibration is not None else calibrated(),
    )
    return POVTapExecutor(
        adb=adb if adb is not None else FakeADB(),
        config=cfg,
        control=control if control is not None else PilotControl(),
        device_resolver=lambda slot, src: SERIAL,
        frame_provider_for=lambda slot, src: (
            frame_override if frame_override is not None
            else frame(width, height)
        ),
        spectated_reader=reader if reader is not None else ScriptedReader([2]),
        scrcpy_tap=ScrcpyControlTapper(send) if send is not None else None,
        target_status_provider=status_provider,
    )


# ── protocol framing ─────────────────────────────────────────────


def test_inject_touch_down_exact_wire_bytes_current_framing():
    msg = build_inject_touch_event(
        action=ACTION_DOWN, x=100, y=200, screen_width=1080, screen_height=1920
    )
    expected = struct.pack(
        ">BBQiiHHHII",
        2,  # TYPE_INJECT_TOUCH_EVENT
        0,  # ACTION_DOWN
        POINTER_ID_GENERIC_FINGER,
        100,
        200,
        1080,
        1920,
        0xFFFF,  # pressure 1.0 fixed point
        1,  # BUTTON_PRIMARY action_button
        1,  # BUTTON_PRIMARY buttons
    )
    assert len(msg) == 32
    assert msg == expected
    assert POINTER_ID_GENERIC_FINGER == (1 << 64) - 2


def test_inject_touch_up_and_legacy28_framing():
    up = build_inject_touch_event(
        action=ACTION_UP, x=100, y=200, screen_width=1080, screen_height=1920
    )
    assert up[1] == 1  # ACTION_UP
    assert struct.unpack(">H", up[22:24])[0] == 0  # pressure released
    legacy = build_inject_touch_event(
        action=ACTION_DOWN, x=100, y=200, screen_width=1080,
        screen_height=1920, variant="legacy28",
    )
    assert len(legacy) == 28
    assert legacy == struct.pack(
        ">BBQiiHHHI", 2, 0, POINTER_ID_GENERIC_FINGER,
        100, 200, 1080, 1920, 0xFFFF, 1,
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(action=7, x=0, y=0, screen_width=100, screen_height=100),
        dict(action=ACTION_DOWN, x=-1, y=0, screen_width=100, screen_height=100),
        dict(action=ACTION_DOWN, x=100, y=0, screen_width=100, screen_height=100),
        dict(action=ACTION_DOWN, x=0, y=100, screen_width=100, screen_height=100),
        dict(action=ACTION_DOWN, x=0, y=0, screen_width=0, screen_height=100),
        dict(action=ACTION_DOWN, x=0, y=0, screen_width=70000, screen_height=100),
        dict(action=ACTION_DOWN, x=0, y=0, screen_width=100,
             screen_height=100, pressure=1.5),
        dict(action=ACTION_DOWN, x=0, y=0, screen_width=100,
             screen_height=100, variant="bogus"),
    ],
)
def test_inject_touch_validation_refuses_bad_input(kwargs):
    with pytest.raises(ValueError):
        build_inject_touch_event(**kwargs)


def test_tap_payload_is_down_then_up_same_point():
    payload = build_tap_payload(x=500, y=950, screen_width=1920, screen_height=1080)
    assert len(payload) == 64
    assert payload[:32][1] == ACTION_DOWN
    assert payload[32:][1] == ACTION_UP
    assert payload[10:22] == payload[42:54]  # identical position block


# ── transport abstraction ────────────────────────────────────────


async def test_tapper_sends_one_payload_and_wraps_errors():
    send = FakeSend()
    tapper = ScrcpyControlTapper(send)
    await tapper.tap(SERIAL, 500, 950, 1920, 1080)
    assert len(send.calls) == 1
    serial, payload = send.calls[0]
    assert serial == SERIAL
    assert payload == build_tap_payload(
        x=500, y=950, screen_width=1920, screen_height=1080
    )

    unavailable = ScrcpyControlTapper(
        FakeSend(error=ControlChannelUnavailable("no socket"))
    )
    with pytest.raises(ControlChannelUnavailable):
        await unavailable.tap(SERIAL, 500, 950, 1920, 1080)

    broken = ScrcpyControlTapper(FakeSend(error=OSError("reset")))
    with pytest.raises(ControlChannelError):
        await broken.tap(SERIAL, 500, 950, 1920, 1080)


class FakeWriter:
    def __init__(self, drain_error: Optional[Exception] = None) -> None:
        self.data = b""
        self.drain_error = drain_error
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        if self.drain_error is not None:
            raise self.drain_error

    def close(self) -> None:
        self.closed = True


async def test_socket_transport_lazy_connect_cache_and_error_kinds():
    writer = FakeWriter()
    connects = []

    async def connect(host, port):
        connects.append((host, port))
        return object(), writer

    transport = SocketControlTransport(
        {SERIAL: ("127.0.0.1", 27183)}, connect=connect
    )
    await transport.send(SERIAL, b"aa")
    await transport.send(SERIAL, b"bb")
    assert connects == [("127.0.0.1", 27183)]  # cached, one connection
    assert writer.data == b"aabb"

    # Unknown serial: unavailable (zero bytes) -> executor may fall back.
    with pytest.raises(ControlChannelUnavailable):
        await transport.send("OTHER", b"xx")

    # Connect failure: unavailable, nothing written.
    async def refuse(host, port):
        raise ConnectionRefusedError("no")

    refused = SocketControlTransport({SERIAL: ("127.0.0.1", 1)}, connect=refuse)
    with pytest.raises(ControlChannelUnavailable):
        await refused.send(SERIAL, b"xx")

    # Drain failure after write: ambiguous -> ControlChannelError and
    # the cached connection is dropped (stream may be desynced).
    bad_writer = FakeWriter(drain_error=ConnectionResetError("rst"))

    async def connect_bad(host, port):
        return object(), bad_writer

    broken = SocketControlTransport(
        {SERIAL: ("127.0.0.1", 27183)}, connect=connect_bad
    )
    with pytest.raises(ControlChannelError):
        await broken.send(SERIAL, b"xx")
    assert bad_writer.closed is True


def test_parse_control_endpoints_lenient_and_validated():
    parsed = parse_control_endpoints(
        "SER1=127.0.0.1:27183, SER2=10.0.0.5:27184,bogus,SER3=host:notaport,"
        "SER4=host:99999,=127.0.0.1:1"
    )
    assert parsed == {"SER1": ("127.0.0.1", 27183), "SER2": ("10.0.0.5", 27184)}
    assert parse_control_endpoints("") == {}
    assert parse_control_endpoints(None) == {}


# ── per-device fixed-coordinate calibration ──────────────────────


def test_device_points_validation():
    with pytest.raises(ValueError):  # out of bounds for its resolution
        TapCalibration(device_points={(SERIAL, 1920, 1080): [(1920, 10)]})
    with pytest.raises(ValueError):  # duplicate button coords
        TapCalibration(
            device_points={(SERIAL, 1920, 1080): [(10, 10), (10, 10)]}
        )
    with pytest.raises(ValueError):  # empty
        TapCalibration(device_points={(SERIAL, 1920, 1080): []})
    with pytest.raises(ValueError):  # bad resolution key
        TapCalibration(device_points={(SERIAL, 0, 1080): [(10, 10)]})


def test_device_points_priority_and_resolution_exactness():
    cal = TapCalibration(
        per_serial={SERIAL: [TapPoint(0.5, 0.5)] * 4},
        calibrated_profiles={SERIAL},
        device_points={(SERIAL, 1920, 1080): list(DEVICE_POINTS)},
    )
    points, is_calibrated = cal.resolve(SERIAL, 1920, 1080)
    assert is_calibrated is True
    assert [p.to_pixels(1920, 1080) for p in points] == DEVICE_POINTS
    # Different resolution: fixed pixels must NOT be reused.
    assert cal.resolve_device(SERIAL, 1280, 720) is None
    assert cal.resolve_device("OTHER", 1920, 1080) is None
    assert cal.resolve_device(SERIAL, 1920, 1080) == DEVICE_POINTS


def test_device_points_json_load_drops_invalid_keeps_valid(tmp_path):
    path = tmp_path / "cal.json"
    path.write_text(json.dumps({
        "device_points": {
            SERIAL: {"1920x1080": DEVICE_POINTS, "1280x720": [[9999, 10]]},
            "BAD": {"nonsense": [[1, 2]]},
        }
    }))
    cal = TapCalibration.load(str(path))
    assert cal.resolve_device(SERIAL, 1920, 1080) == DEVICE_POINTS
    assert cal.resolve_device(SERIAL, 1280, 720) is None


# ── executor: route order, fallback, verification ────────────────


async def test_scrcpy_primary_exact_device_coords_adb_untouched():
    adb, send = FakeADB(), FakeSend()
    ex = make_executor(adb=adb, send=send)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified"
    assert result.route == "scrcpy"
    assert result.taps_sent == 1
    assert result.calibrated is True
    assert adb.calls == []
    serial, payload = send.calls[0]
    assert serial == SERIAL
    # Target index 2 -> fixed device coords (500, 950) on 1920x1080.
    assert payload == build_tap_payload(
        x=500, y=950, screen_width=1920, screen_height=1080
    )


async def test_scrcpy_unavailable_falls_back_to_adb_same_attempt():
    adb = FakeADB()
    send = FakeSend(error=ControlChannelUnavailable("not connected"))
    ex = make_executor(adb=adb, send=send)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified"
    assert result.route == "adb"
    assert result.taps_sent == 1  # scrcpy wrote zero bytes: one tap total
    assert adb.calls == [(SERIAL, 500, 950)]
    assert "fallback" in result.reason


async def test_scrcpy_ambiguous_error_no_same_attempt_fallback_retry_adb():
    adb = FakeADB()
    send = FakeSend(error=ControlChannelError("reset mid-write"))
    # Camera reads old index 0 until the ADB retry tap lands, then 2.
    ex = make_executor(
        adb=adb, send=send,
        reader=lambda frame: 2 if adb.calls else 0,
    )
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified"
    assert result.taps_sent == 2
    assert len(send.calls) == 1  # ambiguous tap counted, not doubled
    assert adb.calls == [(SERIAL, 500, 950)]  # retry used the other route
    assert result.route == "adb"


async def test_route_order_configurable_adb_first_and_scrcpy_only():
    adb, send = FakeADB(), FakeSend()
    cfg = ExecutorConfig(
        verify_timeout_s=0.15, verify_poll_s=0.01,
        calibration=calibrated(), tap_route_order=("adb", "scrcpy"),
    )
    ex = make_executor(adb=adb, send=send, config=cfg)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified" and result.route == "adb"
    assert send.calls == []

    adb2 = FakeADB()
    cfg2 = ExecutorConfig(
        verify_timeout_s=0.15, verify_poll_s=0.01,
        calibration=calibrated(), tap_route_order=("scrcpy",),
    )
    ex2 = make_executor(
        adb=adb2,
        send=FakeSend(error=ControlChannelUnavailable("down")),
        config=cfg2,
    )
    result2 = await ex2.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result2.status == "failed_stay"
    assert result2.taps_sent == 0
    assert adb2.calls == []


def test_route_order_validation():
    with pytest.raises(ValueError):
        ExecutorConfig(tap_route_order=())
    with pytest.raises(ValueError):
        ExecutorConfig(tap_route_order=("carrier-pigeon",))
    with pytest.raises(ValueError):
        ExecutorConfig(tap_route_order=("adb", "adb"))


async def test_verify_preserved_on_scrcpy_route_two_taps_max():
    adb, send = FakeADB(), FakeSend()
    ex = make_executor(adb=adb, send=send, reader=ScriptedReader([0]))
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "failed_stay"
    assert result.taps_sent == 2
    assert len(send.calls) == 2  # retry stays on primary route
    assert adb.calls == []


async def test_kill_switch_blocks_scrcpy_route():
    send = FakeSend()
    ex = make_executor(send=send, control=PilotControl(enabled=False))
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_kill_switch"
    assert result.taps_sent == 0
    assert send.calls == []


# ── missing calibration = honest refusal ─────────────────────────


async def test_missing_calibration_refused_on_scrcpy_route():
    adb, send = FakeADB(), FakeSend()
    ex = make_executor(adb=adb, send=send, calibration=TapCalibration())
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_uncalibrated"
    assert result.taps_sent == 0
    assert result.calibrated is False
    assert send.calls == [] and adb.calls == []  # no guessed tap anywhere


async def test_missing_calibration_refused_at_wrong_resolution():
    # Calibrated for 1920x1080 only; frame is 1280x720 -> refusal.
    send = FakeSend()
    ex = make_executor(send=send, width=1280, height=720)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_uncalibrated"
    assert send.calls == []


async def test_require_calibration_explicit_modes():
    # Strict on ADB-only route: default profile refused.
    adb = FakeADB()
    cfg = ExecutorConfig(
        verify_timeout_s=0.15, verify_poll_s=0.01,
        calibration=TapCalibration(), require_calibration=True,
    )
    ex = make_executor(adb=adb, config=cfg)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_uncalibrated"
    assert adb.calls == []

    # Explicit operator override: uncalibrated estimate allowed, flagged.
    adb2, send2 = FakeADB(), FakeSend()
    cfg2 = ExecutorConfig(
        verify_timeout_s=0.15, verify_poll_s=0.01,
        calibration=TapCalibration(), require_calibration=False,
    )
    ex2 = make_executor(adb=adb2, send=send2, config=cfg2)
    result2 = await ex2.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result2.status == "verified"
    assert result2.calibrated is False
    assert len(send2.calls) == 1


# ── dead-player guard on the new route ───────────────────────────


@pytest.mark.parametrize(
    "status",
    [POVPlayerStatus.DEAD, POVPlayerStatus.KNOCKED,
     POVPlayerStatus.UNKNOWN, None, "dead"],
)
async def test_dead_guard_blocks_non_alive_target_scrcpy(status):
    adb, send = FakeADB(), FakeSend()
    ex = make_executor(
        adb=adb, send=send,
        status_provider=lambda slot, src, idx: status,
    )
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_dead_target"
    assert result.taps_sent == 0
    assert send.calls == [] and adb.calls == []


async def test_dead_guard_allows_alive_and_rechecks_before_retry():
    send = FakeSend()
    statuses = iter([POVPlayerStatus.ALIVE, POVPlayerStatus.DEAD])
    ex = make_executor(
        send=send,
        reader=ScriptedReader([0]),  # first verify fails -> retry gate
        status_provider=lambda slot, src, idx: next(statuses),
    )
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_dead_target"
    assert result.taps_sent == 1  # first tap sent, retry refused
    assert len(send.calls) == 1


async def test_dead_guard_provider_failure_blocks():
    send = FakeSend()

    def boom(slot, src, idx):
        raise RuntimeError("state gone")

    ex = make_executor(send=send, status_provider=boom)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_dead_target"
    assert send.calls == []


# ── QA Batch B: per-route coordinate semantics ───────────────────
# scrcpy rescales by the declared screen size, so frame-space coords
# are correct on that route at any frame size. ADB `input tap` is
# ABSOLUTE device pixels: a 960-wide analysis frame on a 2400px phone
# must be scaled to the device resolution, or refused when that
# resolution is unknown — never tapped at frame coords.


def analysis_calibration(**kwargs) -> TapCalibration:
    """Calibrated fraction profile for a 960x432 analysis frame."""
    return TapCalibration(
        profiles={"960x432": [TapPoint(0.5, 0.5)] * 4},
        calibrated_profiles={"960x432"},
        **kwargs,
    )


async def test_adb_fallback_scales_analysis_frame_to_device_resolution():
    adb = FakeADB()
    send = FakeSend(error=ControlChannelUnavailable("not connected"))
    ex = make_executor(
        adb=adb, send=send, width=960, height=432,
        calibration=analysis_calibration(
            device_resolutions={SERIAL: (2400, 1080)}
        ),
    )
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified"
    assert result.route == "adb"
    # scrcpy attempt declared the FRAME size (server rescales)...
    assert send.calls[0][1] == build_tap_payload(
        x=480, y=216, screen_width=960, screen_height=432
    )
    # ...ADB got absolute DEVICE pixels: (0.5, 0.5) of 2400x1080.
    assert adb.calls == [(SERIAL, 1200, 540)]


async def test_adb_fallback_scales_fixed_device_points():
    # Fixed points measured at 1920x1080, phone actually 3840x2160:
    # the ADB fallback scales the measured point, exactly x2.
    adb = FakeADB()
    send = FakeSend(error=ControlChannelUnavailable("down"))
    cal = TapCalibration(
        device_points={(SERIAL, 1920, 1080): list(DEVICE_POINTS)},
        device_resolutions={SERIAL: (3840, 2160)},
    )
    ex = make_executor(adb=adb, send=send, calibration=cal)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified" and result.route == "adb"
    assert adb.calls == [(SERIAL, 1000, 1900)]


async def test_adb_fallback_refuses_unknown_device_resolution():
    # scrcpy wired (strict mode), analysis frame, no device resolution
    # configured anywhere: ADB must refuse, not tap frame coords.
    adb = FakeADB()
    send = FakeSend(error=ControlChannelUnavailable("not connected"))
    ex = make_executor(
        adb=adb, send=send, width=960, height=432,
        calibration=analysis_calibration(),
    )
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_unknown_resolution"
    assert result.taps_sent == 0
    assert adb.calls == []
    assert "device resolution" in result.reason


async def test_adb_refusal_falls_through_to_scrcpy_route():
    # ADB first in order but cannot scale: zero bytes sent, so the
    # scrcpy route (which rescales server-side) still taps.
    adb, send = FakeADB(), FakeSend()
    cfg = ExecutorConfig(
        verify_timeout_s=0.15, verify_poll_s=0.01,
        calibration=analysis_calibration(),
        tap_route_order=("adb", "scrcpy"),
    )
    ex = make_executor(
        adb=adb, send=send, config=cfg, width=960, height=432
    )
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified" and result.route == "scrcpy"
    assert adb.calls == []
    assert len(send.calls) == 1


async def test_adb_only_analysis_tier_frame_refuses_unknown_resolution():
    # No scrcpy, but the frame itself declares analysis tier: frame
    # size is provably NOT device size, so legacy assumption is void.
    adb = FakeADB()
    tiered = SimpleNamespace(image=frame(960, 432), capture_tier="analysis")
    ex = make_executor(
        adb=adb, calibration=analysis_calibration(), frame_override=tiered
    )
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_unknown_resolution"
    assert result.taps_sent == 0
    assert adb.calls == []


async def test_adb_program_tier_frame_is_not_device_size():
    # RE-QA: a program-tier frame is capped at --max-size 1920, so a
    # 2400px phone yields a 1920-wide frame that is NOT device-size.
    # Treating it as device-size tapped at 80% of the intended x.
    # Without a configured device resolution the ADB route refuses;
    # with one, it scales frame coords to absolute device pixels.
    adb = FakeADB()
    tiered = SimpleNamespace(image=frame(1920, 864), capture_tier="program")
    cal = TapCalibration(
        profiles={"1920x864": [TapPoint(0.25, 0.5)] * 4},
        calibrated_profiles={"1920x864"},
    )
    ex = make_executor(adb=adb, calibration=cal, frame_override=tiered)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "blocked_unknown_resolution"
    assert result.taps_sent == 0
    assert adb.calls == []

    cal.device_resolutions[SERIAL] = (2400, 1080)
    ex = make_executor(adb=adb, calibration=cal, frame_override=tiered)
    result = await ex.execute_target(SLOT, SOURCE, 2, "switch", NOW)
    assert result.status == "verified" and result.route == "adb"
    assert adb.calls == [(SERIAL, 600, 540)]  # (0.25, 0.5) of 2400x1080


def test_device_resolutions_config_parse_and_validation(tmp_path):
    path = tmp_path / "cal.json"
    path.write_text(json.dumps({
        "device_resolutions": {
            SERIAL: "2400x1080",
            "SER2": [1920, 1080],
            "BAD": "junk",
            "BAD2": [0, 1080],
            "BAD3": "2400",
        }
    }))
    cal = TapCalibration.load(str(path))
    assert cal.device_resolution(SERIAL) == (2400, 1080)
    assert cal.device_resolution("SER2") == (1920, 1080)
    assert cal.device_resolution("BAD") is None
    assert cal.device_resolution("BAD2") is None
    assert cal.device_resolution("BAD3") is None
    assert cal.device_resolution("UNKNOWN") is None
    with pytest.raises(ValueError):
        TapCalibration(device_resolutions={SERIAL: (0, 1080)})
    with pytest.raises(ValueError):
        TapCalibration(device_resolutions={SERIAL: (2400,)})


def test_device_points_single_entry_implies_device_resolution():
    # Measured fixed pixels exist at exactly one resolution for the
    # serial: that IS the device resolution they were measured on.
    cal = TapCalibration(
        device_points={(SERIAL, 1920, 1080): list(DEVICE_POINTS)}
    )
    assert cal.device_resolution(SERIAL) == (1920, 1080)
    # Two resolutions for one serial: ambiguous, never guessed.
    cal2 = TapCalibration(device_points={
        (SERIAL, 1920, 1080): list(DEVICE_POINTS),
        (SERIAL, 1280, 720): [(10, 10), (20, 10), (30, 10), (40, 10)],
    })
    assert cal2.device_resolution(SERIAL) is None
    # Explicit config always wins over the implication.
    cal3 = TapCalibration(
        device_points={(SERIAL, 1920, 1080): list(DEVICE_POINTS)},
        device_resolutions={SERIAL: (2400, 1080)},
    )
    assert cal3.device_resolution(SERIAL) == (2400, 1080)


def test_resolved_tap_point_carries_source_resolution():
    from app.services.observer_pilot.config import ResolvedTapPoint

    point = ResolvedTapPoint(x=480, y=216, source_width=960, source_height=432)
    assert point.for_scrcpy() == (480, 216, 960, 432)
    assert point.for_device(2400, 1080) == (1200, 540)
    # Same size: exact source pixels, no float round-trip drift.
    exact = ResolvedTapPoint(x=500, y=950, source_width=1920, source_height=1080)
    assert exact.for_device(1920, 1080) == (500, 950)
    # Scaling clamps inside the device screen.
    edge = ResolvedTapPoint(x=959, y=431, source_width=960, source_height=432)
    dx, dy = edge.for_device(2400, 1080)
    assert 0 <= dx < 2400 and 0 <= dy < 1080


# ── QA Batch B: socket cancellation must drop the connection ─────


async def test_socket_transport_cancellation_drops_writer_and_reconnects():
    writers = []

    class HangingWriter(FakeWriter):
        async def drain(self) -> None:
            await asyncio.sleep(3600)

    async def connect(host, port):
        writer = HangingWriter() if not writers else FakeWriter()
        writers.append(writer)
        return object(), writer

    transport = SocketControlTransport(
        {SERIAL: ("127.0.0.1", 27183)}, connect=connect
    )
    task = asyncio.create_task(transport.send(SERIAL, b"payload"))
    await asyncio.sleep(0.05)  # write done, drain hanging
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Partial payload may be on the wire: cached writer MUST be
    # dropped/closed, never reused for the next tap.
    assert writers[0].closed is True
    await transport.send(SERIAL, b"next")
    assert len(writers) == 2  # reconnected
    assert writers[1].data == b"next"


# ── QA Batch B: legacy uncalibrated mode is loud, not silent ─────


def test_legacy_uncalibrated_mode_flagged_on_executor_and_status():
    from app.services.observer_pilot.service import ObserverPilotService

    legacy = make_executor(calibration=TapCalibration())  # ADB-only
    assert legacy.require_calibration is False
    assert legacy.uncalibrated_taps_allowed is True
    status = ObserverPilotService._calibration(
        SimpleNamespace(_executor=legacy)
    )
    assert status["require_calibration"] is False
    assert status["uncalibrated_taps_allowed"] is True
    assert "device_resolutions" in status

    strict = make_executor(send=FakeSend(), calibration=TapCalibration())
    assert strict.require_calibration is True
    assert strict.uncalibrated_taps_allowed is False
