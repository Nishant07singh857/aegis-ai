# backend/app/services/observer_pilot/scrcpy_control.py
"""Phase 46 (Batch B) — scrcpy control-channel tap transport.

Root cause this removes: every player switch spawned
``adb shell input tap`` (a fresh adb client + shell + input process
chain per tap, 100-350 ms class). The scrcpy server already running
on the observer phone accepts touch injection over its persistent
control socket (research figure 5-33 ms class) — but nothing in
observer_pilot could speak to it.

What is implemented here, exactly:
  * :func:`build_inject_touch_event` / :func:`build_tap_payload` —
    the scrcpy ``INJECT_TOUCH_EVENT`` control message (type 2),
    big-endian: action(1) pointer_id(8) x(4) y(4) screen_w(2)
    screen_h(2) pressure u16 fixed-point(2) action_button(4)
    buttons(4) = 32 bytes (current framing, upstream
    ``app/src/control_msg.c``). Older servers (pre-action_button)
    take the 28-byte framing — ``variant="legacy28"``. The variant
    MUST match the installed scrcpy server: a wrong-length message
    desyncs the control stream, so it is explicit config, never
    probed or guessed.
  * :class:`ScrcpyControlTapper` — turns one tap into ONE send of
    DOWN+UP over an injected ``send(serial, payload)`` callable
    (the mockable socket abstraction; tests need no hardware).
  * :class:`SocketControlTransport` — the production ``send``:
    one cached asyncio TCP connection per serial to an
    already-forwarded scrcpy control endpoint (e.g.
    ``adb forward tcp:27183 localabstract:scrcpy_<scid>`` set up by
    the capture layer / operator).

Error taxonomy (the executor's fallback safety depends on it):
  * :class:`ControlChannelUnavailable` — provably ZERO bytes were
    written (no endpoint, connect refused). Safe to fall back to
    ADB inside the same attempt: no tap can have happened.
  * :class:`ControlChannelError` — bytes MAY have been written
    (write/drain failed mid-send). The tap may have landed; the
    executor must NOT immediately re-tap via ADB (double switch),
    it verifies first and only retries on the other route.

HONEST LIMIT — live proof is scrim-gated: no real phone, scrcpy
server, or forwarded control socket exists in this environment, so
nothing here is verified against hardware. In particular the
connection handshake/ordering (video socket first, then control)
is owned by whoever launches the scrcpy server (capture layer);
this module only writes control messages to an endpoint it is
given. First live test: 1 phone, measure tap latency + verify the
camera actually switches, both framings checked against the
installed scrcpy version.
"""

from __future__ import annotations

import asyncio
import struct
from typing import Awaitable, Callable, Dict, Optional, Tuple

import structlog

from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.observer_pilot.scrcpy_control")

#: scrcpy control message type for touch injection.
TYPE_INJECT_TOUCH_EVENT = 2
#: Android MotionEvent actions.
ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2
#: scrcpy well-known pointer ids (control_msg.h): mouse is -1,
#: generic finger is -2 (uint64). A finger, never the mouse: the
#: server maps mouse ids to TOOL_TYPE_MOUSE, which games may ignore.
POINTER_ID_MOUSE = (1 << 64) - 1
POINTER_ID_GENERIC_FINGER = (1 << 64) - 2
#: Android MotionEvent.BUTTON_PRIMARY.
BUTTON_PRIMARY = 1

#: Framing variants: "current" (32 B, with action_button) and
#: "legacy28" (28 B, pre-action_button servers).
VARIANT_CURRENT = "current"
VARIANT_LEGACY28 = "legacy28"
_VARIANTS = (VARIANT_CURRENT, VARIANT_LEGACY28)

#: Env var: "serial=host:port,serial2=host:port" control endpoints.
CONTROL_ENDPOINTS_ENV = "AEGIS_SCRCPY_CONTROL_ENDPOINTS"
#: Env var: framing variant override ("current" | "legacy28").
CONTROL_VARIANT_ENV = "AEGIS_SCRCPY_CONTROL_VARIANT"

SendCallable = Callable[[str, bytes], Awaitable[None]]


class ControlChannelUnavailable(Exception):
    """Zero bytes written — the tap provably did not happen."""


class ControlChannelError(Exception):
    """Bytes may have been written — the tap may have landed."""


def _pressure_u16(pressure: float) -> int:
    """scrcpy ``sc_float_to_u16fp``: 1.0 -> 0xFFFF, else f * 0x10000."""
    value = float(pressure)
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"pressure must be in 0..1, got {pressure}")
    if value >= 1.0:
        return 0xFFFF
    return int(value * 0x10000)


def build_inject_touch_event(
    *,
    action: int,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    pressure: Optional[float] = None,
    pointer_id: int = POINTER_ID_GENERIC_FINGER,
    variant: str = VARIANT_CURRENT,
) -> bytes:
    """One scrcpy INJECT_TOUCH_EVENT message, exact wire bytes.

    ``pressure`` defaults to 1.0 on DOWN/MOVE and 0.0 on UP (what
    the scrcpy client sends for a finger tap). Coordinates must be
    inside the screen the message declares — the server rescales
    (x, y) by (screen_width, screen_height), so an out-of-range
    point would land somewhere other than intended: refuse, never
    clamp-and-guess.
    """
    if variant not in _VARIANTS:
        raise ValueError(f"unknown scrcpy control variant {variant!r}")
    if int(action) not in (ACTION_DOWN, ACTION_UP, ACTION_MOVE):
        raise ValueError(f"unsupported touch action {action}")
    width, height = int(screen_width), int(screen_height)
    if not (0 < width <= 0xFFFF and 0 < height <= 0xFFFF):
        raise ValueError(f"invalid screen size {screen_width}x{screen_height}")
    px, py = int(x), int(y)
    if not (0 <= px < width and 0 <= py < height):
        raise ValueError(
            f"tap point ({px}, {py}) outside screen {width}x{height}"
        )
    if pressure is None:
        pressure = 0.0 if int(action) == ACTION_UP else 1.0
    pressure_raw = _pressure_u16(pressure)
    buttons = BUTTON_PRIMARY if int(action) != ACTION_UP else 0
    head = struct.pack(
        ">BBQiiHHH",
        TYPE_INJECT_TOUCH_EVENT,
        int(action),
        int(pointer_id) & ((1 << 64) - 1),
        px,
        py,
        width,
        height,
        pressure_raw,
    )
    if variant == VARIANT_LEGACY28:
        return head + struct.pack(">I", buttons)
    return head + struct.pack(">II", buttons, buttons)


def build_tap_payload(
    *,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    pointer_id: int = POINTER_ID_GENERIC_FINGER,
    variant: str = VARIANT_CURRENT,
) -> bytes:
    """A complete tap: DOWN immediately followed by UP, same point.

    Sent as ONE write by the tapper so the pair cannot be split by
    a reconnect between DOWN and UP (a stuck-down finger)."""
    return build_inject_touch_event(
        action=ACTION_DOWN, x=x, y=y,
        screen_width=screen_width, screen_height=screen_height,
        pointer_id=pointer_id, variant=variant,
    ) + build_inject_touch_event(
        action=ACTION_UP, x=x, y=y,
        screen_width=screen_width, screen_height=screen_height,
        pointer_id=pointer_id, variant=variant,
    )


class ScrcpyControlTapper:
    """Tap route over an injected async ``send(serial, payload)``.

    The executor-facing contract (duck-typed): ``name == "scrcpy"``
    and ``async tap(serial, x, y, screen_width, screen_height)``
    raising :class:`ControlChannelUnavailable` (zero bytes, safe
    ADB fallback) or :class:`ControlChannelError` (ambiguous).
    """

    name = "scrcpy"

    def __init__(
        self,
        send: SendCallable,
        *,
        variant: str = VARIANT_CURRENT,
        pointer_id: int = POINTER_ID_GENERIC_FINGER,
    ) -> None:
        if variant not in _VARIANTS:
            raise ValueError(f"unknown scrcpy control variant {variant!r}")
        self._send = send
        self.variant = variant
        self.pointer_id = int(pointer_id)

    async def tap(
        self, serial: str, x: int, y: int,
        screen_width: int, screen_height: int,
    ) -> None:
        payload = build_tap_payload(
            x=x, y=y, screen_width=screen_width,
            screen_height=screen_height,
            pointer_id=self.pointer_id, variant=self.variant,
        )
        try:
            await self._send(str(serial), payload)
        except (ControlChannelUnavailable, ControlChannelError):
            raise
        except Exception as exc:
            # Unknown failure from the transport: bytes may or may
            # not have been written — report the ambiguous kind.
            raise ControlChannelError(
                f"scrcpy control send failed for {serial}: "
                f"{scrub_db_error_text(exc)[:160]}"
            ) from exc


class SocketControlTransport:
    """Production ``send``: cached TCP connection per serial.

    ``endpoints`` maps adb serial -> (host, port) of an
    already-forwarded scrcpy control socket. ``connect`` is
    injectable for tests (defaults to ``asyncio.open_connection``).
    A failed write drops the cached connection: after a partial
    write the stream framing is unknowable, so the next send
    reconnects instead of appending to a desynced stream. The same
    drop happens on cancellation mid-drain (partial payload may be
    on the wire), with ``CancelledError`` re-raised unwrapped.
    """

    def __init__(
        self,
        endpoints: Dict[str, Tuple[str, int]],
        *,
        connect: Optional[Callable[..., Awaitable[Tuple[object, object]]]] = None,
    ) -> None:
        self.endpoints: Dict[str, Tuple[str, int]] = {
            str(serial): (str(host), int(port))
            for serial, (host, port) in (endpoints or {}).items()
        }
        self._connect = connect or asyncio.open_connection
        self._writers: Dict[str, object] = {}
        # Per-serial locks: one phone's slow drain must not block
        # taps to the other observer phones.
        self._locks: Dict[str, asyncio.Lock] = {}

    def _lock_for(self, serial: str) -> asyncio.Lock:
        lock = self._locks.get(serial)
        if lock is None:
            lock = self._locks[serial] = asyncio.Lock()
        return lock

    async def _writer_for(self, serial: str):
        writer = self._writers.get(serial)
        if writer is not None:
            return writer
        endpoint = self.endpoints.get(serial)
        if endpoint is None:
            raise ControlChannelUnavailable(
                f"no scrcpy control endpoint configured for {serial}"
            )
        try:
            _reader, writer = await self._connect(endpoint[0], endpoint[1])
        except Exception as exc:
            raise ControlChannelUnavailable(
                f"scrcpy control connect failed for {serial} "
                f"({endpoint[0]}:{endpoint[1]}): "
                f"{scrub_db_error_text(exc)[:160]}"
            ) from exc
        self._writers[serial] = writer
        return writer

    async def send(self, serial: str, payload: bytes) -> None:
        serial = str(serial)
        async with self._lock_for(serial):
            writer = await self._writer_for(serial)
            try:
                writer.write(payload)  # type: ignore[attr-defined]
                await writer.drain()  # type: ignore[attr-defined]
            except asyncio.CancelledError:
                # Cancelled mid-drain (Phase 46 QA): a partial
                # payload may already be on the wire, so the cached
                # connection is desynced exactly as after a write
                # error — drop it, then re-raise untouched (never
                # wrap cancellation as a transport error, or callers
                # would treat a cancelled task as an ambiguous tap
                # and keep going).
                self._drop(serial)
                raise
            except BaseException as exc:
                # Any other failure after write() began: bytes may
                # have been written — drop the connection; wrap
                # ordinary errors as the ambiguous kind, re-raise
                # anything else (KeyboardInterrupt etc.) as-is.
                self._drop(serial)
                if isinstance(exc, Exception):
                    raise ControlChannelError(
                        f"scrcpy control write failed for {serial}: "
                        f"{scrub_db_error_text(exc)[:160]}"
                    ) from exc
                raise

    def _drop(self, serial: str) -> None:
        writer = self._writers.pop(serial, None)
        if writer is not None:
            try:
                writer.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    async def close(self) -> None:
        for serial in list(self._writers):
            async with self._lock_for(serial):
                self._drop(serial)


def parse_control_endpoints(
    raw: Optional[str],
) -> Dict[str, Tuple[str, int]]:
    """Parse ``serial=host:port,...`` leniently: invalid entries are
    logged and skipped (one typo must not kill the pilot), valid
    entries keep their exact serial/host/port."""
    endpoints: Dict[str, Tuple[str, int]] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        serial, sep, hostport = entry.partition("=")
        host, colon, port_raw = hostport.rpartition(":")
        serial, host = serial.strip(), host.strip()
        try:
            port = int(port_raw)
        except ValueError:
            port = -1
        if not sep or not serial or not host or not colon or not 0 < port <= 0xFFFF:
            logger.warning(
                "scrcpy_control_endpoint_invalid_skipped", entry=entry[:80]
            )
            continue
        endpoints[serial] = (host, port)
    return endpoints


__all__ = [
    "ACTION_DOWN",
    "ACTION_MOVE",
    "ACTION_UP",
    "BUTTON_PRIMARY",
    "CONTROL_ENDPOINTS_ENV",
    "CONTROL_VARIANT_ENV",
    "POINTER_ID_GENERIC_FINGER",
    "POINTER_ID_MOUSE",
    "TYPE_INJECT_TOUCH_EVENT",
    "VARIANT_CURRENT",
    "VARIANT_LEGACY28",
    "ControlChannelError",
    "ControlChannelUnavailable",
    "ScrcpyControlTapper",
    "SendCallable",
    "SocketControlTransport",
    "build_inject_touch_event",
    "build_tap_payload",
    "parse_control_endpoints",
]
