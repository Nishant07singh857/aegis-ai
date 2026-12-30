# backend/app/services/observer_pilot/config.py
"""Phase 29 (W3) — Observer Auto-Pilot tap calibration + executor config.

This module owns the ONLY numbers the tap executor may use:

  * WHERE to tap on an observer phone (screen-fraction tap points for
    roster indices 0..3), and
  * HOW LONG verification may poll after a tap
    (``ExecutorConfig.verify_timeout_s`` / ``verify_poll_s``).

Tap points are FRACTIONS of the screen (0..1), never raw pixels in any
default or file: the same calibration must survive a phone swapping
resolution, and pixels are derived at tap time from the actual frame
shape (``TapPoint.to_pixels``).

HONEST LIMIT — the built-in "default" profile is UNCALIBRATED:
  The four default fractions are the centres of the four team-bar
  cards (``TeamStatusReader.DEFAULT_REGION`` in
  ``app.vision.detectors.hud``: x=0.015, y=0.800, w=0.270, h=0.170,
  split into 4 equal cards). Tapping a spectated teammate's card is
  the expected spectator-mode POV-switch gesture, so the card centres
  are the best available ESTIMATE — but no real BGMI spectator
  player-list frame has been measured in this environment. These
  points MUST be set per device in a scrim before production relies
  on them; until then ``TapCalibration.resolve()`` reports
  ``calibrated=False`` for them and the executor stamps that flag on
  every ``TapResult`` so the lie can never travel downstream.

Calibration file (optional):
  Env ``AEGIS_POV_CALIBRATION_PATH`` points at a JSON file::

      {
        "profiles": {
          "default":    [[fx, fy], [fx, fy], [fx, fy], [fx, fy]],
          "1920x1080":  [{"fx": 0.05, "fy": 0.88}, ...]
        },
        "per_serial": {"<adb-serial>": [[fx, fy], ...]},
        "calibrated_profiles": ["1920x1080", "<adb-serial>"],
        "device_points": {
          "<adb-serial>": {"1920x1080": [[x, y], [x, y], ...]}
        },
        "device_resolutions": {"<adb-serial>": "2400x1080"}
      }

  ``device_points`` (Phase 46) is the per-device FIXED-COORDINATE
  calibration: player-button pixels measured on that exact phone at
  that exact resolution. It outranks every fraction profile, is
  calibrated by construction (only measured points belong in it),
  and is NEVER reused at a different resolution — fixed pixels from
  a 1920x1080 rig are a guess on a 1280x720 frame. Invalid entries
  (out of bounds, duplicates, empty) are dropped at load with a
  warning; constructing them in code raises instead.

  Coordinate semantics (Phase 46 QA): a resolved tap point CARRIES
  its source resolution (:class:`ResolvedTapPoint`) because the two
  tap routes interpret pixels differently — the scrcpy control
  channel rescales by the screen size declared in the message, so
  frame-space pixels are correct at any frame size, while ADB
  ``input tap`` is ABSOLUTE device pixels, so an analysis-tier
  frame (e.g. 960 wide) on a 2400px phone must be scaled to the
  device resolution first. ``device_resolutions`` in the JSON
  (``{"<adb-serial>": "2400x1080"}``) declares that resolution per
  phone; a serial with ``device_points`` at exactly one resolution
  implies it (measured pixels were measured on that device size).
  When the device resolution is unknown the executor refuses the
  ADB route rather than tap frame coordinates on the wrong grid
  (see executor.py for the exact refusal conditions and the loud
  legacy exception).

  ``calibrated_profiles`` lists the profile keys (resolution string,
  "default") or serials whose points were REALLY measured on a rig —
  it is the honesty ledger for ``resolve()``'s calibrated flag, not a
  decorative list. A missing or corrupt file yields the built-in
  defaults plus a warning log; it never crashes the pilot.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import structlog

from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.observer_pilot.config")

#: Env var naming the optional tap-calibration JSON file.
CALIBRATION_PATH_ENV = "AEGIS_POV_CALIBRATION_PATH"

#: Key of the fallback profile in ``TapCalibration.profiles``.
DEFAULT_PROFILE_KEY = "default"


@dataclass(frozen=True)
class TapPoint:
    """One tap target as fractions of the screen (0..1 on both axes).

    Fractions, never pixels: pixel coordinates are derived from the
    live frame shape at tap time by :meth:`to_pixels`.
    """

    fx: float
    fy: float

    def __post_init__(self) -> None:
        if not 0.0 <= float(self.fx) <= 1.0:
            raise ValueError(f"TapPoint fx must be in 0..1, got {self.fx}")
        if not 0.0 <= float(self.fy) <= 1.0:
            raise ValueError(f"TapPoint fy must be in 0..1, got {self.fy}")

    def to_pixels(self, width: int, height: int) -> Tuple[int, int]:
        """Pixel coordinates for a ``width`` x ``height`` screen.

        Truncating (not rounding) keeps a fraction's pixel inside the
        card it names; the result is clamped to the screen so an
        fx/fy of exactly 1.0 lands on the last pixel, never outside.
        """
        w, h = int(width), int(height)
        if w <= 0 or h <= 0:
            raise ValueError(f"invalid screen size {width}x{height}")
        x = max(0, min(w - 1, int(float(self.fx) * w)))
        y = max(0, min(h - 1, int(float(self.fy) * h)))
        return x, y


#: UNCALIBRATED best-estimate default tap points for roster 0..3:
#: the centres of the four team-bar cards. TeamStatusReader's bar
#: region is x=0.015, y=0.800, w=0.270, h=0.170 split into 4 equal
#: cards, so card i's centre is
#:   fx = 0.015 + (i + 0.5) * (0.270 / 4),  fy = 0.800 + 0.170 / 2.
#: These are ESTIMATES (see the module docstring) — a scrim must set
#: real per-device points before production trusts a tap.
DEFAULT_TAP_POINTS: Tuple[TapPoint, ...] = (
    TapPoint(0.04875, 0.885),
    TapPoint(0.11625, 0.885),
    TapPoint(0.18375, 0.885),
    TapPoint(0.25125, 0.885),
)


@dataclass(frozen=True)
class ResolvedTapPoint:
    """One tap point WITH the resolution its pixels belong to.

    The source resolution is part of the point, never ambient frame
    state, because the routes disagree about pixels (Phase 46 QA):
    scrcpy rescales ``(x, y)`` by the declared screen size, ADB
    ``input tap`` takes absolute device pixels. Converting per
    route from this one value is what keeps a 960-wide analysis
    frame from tapping at 960-grid coordinates on a 2400px phone.
    """

    x: int
    y: int
    source_width: int
    source_height: int

    def __post_init__(self) -> None:
        w, h = int(self.source_width), int(self.source_height)
        if w <= 0 or h <= 0:
            raise ValueError(f"invalid source size {w}x{h}")
        if not (0 <= int(self.x) < w and 0 <= int(self.y) < h):
            raise ValueError(
                f"tap point ({self.x}, {self.y}) outside source {w}x{h}"
            )

    def for_scrcpy(self) -> Tuple[int, int, int, int]:
        """``(x, y, screen_width, screen_height)`` for the control
        channel: source pixels + source size; the scrcpy server
        rescales to the real display, so no device size is needed."""
        return (
            int(self.x), int(self.y),
            int(self.source_width), int(self.source_height),
        )

    def for_device(self, device_width: int, device_height: int) -> Tuple[int, int]:
        """Absolute device pixels for ADB ``input tap``.

        Same size as the source -> the exact source pixels (no float
        round-trip drift on measured device points). Different size
        -> scale by the resolution ratio, rounded to the nearest
        device pixel and clamped inside the screen."""
        dw, dh = int(device_width), int(device_height)
        if dw <= 0 or dh <= 0:
            raise ValueError(f"invalid device size {device_width}x{device_height}")
        if (dw, dh) == (int(self.source_width), int(self.source_height)):
            return int(self.x), int(self.y)
        dx = round(int(self.x) * dw / int(self.source_width))
        dy = round(int(self.y) * dh / int(self.source_height))
        return max(0, min(dw - 1, dx)), max(0, min(dh - 1, dy))


def _parse_points(raw: object) -> Optional[List[TapPoint]]:
    """Parse one profile's point list from calibration-file JSON.

    Accepts ``[fx, fy]`` pairs or ``{"fx": .., "fy": ..}`` dicts.
    Returns None when the value is not a usable non-empty list — the
    caller then keeps the built-in profile instead of a broken one.
    """
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    points: List[TapPoint] = []
    for item in raw:
        try:
            if isinstance(item, dict):
                points.append(
                    TapPoint(fx=float(item["fx"]), fy=float(item["fy"]))
                )
            else:
                fx, fy = item  # type: ignore[misc]
                points.append(TapPoint(fx=float(fx), fy=float(fy)))
        except (KeyError, TypeError, ValueError):
            return None
    return points


def _parse_profile_map(raw: object) -> Dict[str, List[TapPoint]]:
    """Parse a ``{key: [points]}`` map (profiles or per_serial)."""
    out: Dict[str, List[TapPoint]] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        points = _parse_points(value)
        if points:
            out[str(key)] = points
    return out


#: (serial, width, height) -> fixed player-button pixels, roster order.
DevicePoints = Dict[Tuple[str, int, int], List[Tuple[int, int]]]


def _validate_device_points(device_points: DevicePoints) -> DevicePoints:
    """Validate + normalize fixed-coordinate calibration.

    Raises ValueError on any entry that cannot be a real measured
    layout: bad resolution, empty point list, a point outside its
    own resolution, or duplicate points (two roster buttons at the
    same pixel is a measurement error, not a layout)."""
    out: DevicePoints = {}
    for key, raw_points in (device_points or {}).items():
        try:
            serial, width, height = key
            width, height = int(width), int(height)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid device_points key {key!r}") from exc
        serial = str(serial).strip()
        if not serial or width <= 0 or height <= 0:
            raise ValueError(f"invalid device_points key {key!r}")
        points: List[Tuple[int, int]] = []
        for raw in raw_points or []:
            try:
                x, y = int(raw[0]), int(raw[1])  # type: ignore[index]
            except (TypeError, ValueError, IndexError, KeyError) as exc:
                raise ValueError(
                    f"invalid device point {raw!r} for {serial} {width}x{height}"
                ) from exc
            if not (0 <= x < width and 0 <= y < height):
                raise ValueError(
                    f"device point ({x}, {y}) outside {width}x{height} "
                    f"for {serial}"
                )
            points.append((x, y))
        if not points:
            raise ValueError(f"device_points for {serial} {width}x{height} is empty")
        if len(set(points)) != len(points):
            raise ValueError(
                f"duplicate device points for {serial} {width}x{height}: {points}"
            )
        out[(serial, width, height)] = points
    return out


#: serial -> (width, height) of the phone's real display, for
#: scaling frame-space tap points to ADB absolute device pixels.
DeviceResolutions = Dict[str, Tuple[int, int]]


def _validate_device_resolutions(
    device_resolutions: DeviceResolutions,
) -> DeviceResolutions:
    """Validate + normalize per-serial device resolutions.

    Raises ValueError on any entry that cannot be a real display
    size — a wrong resolution here scales every ADB tap to the
    wrong place, so constructing one in code must fail loudly."""
    out: DeviceResolutions = {}
    for serial, raw in (device_resolutions or {}).items():
        serial = str(serial).strip()
        try:
            width, height = int(raw[0]), int(raw[1])  # type: ignore[index]
            if len(raw) != 2:  # type: ignore[arg-type]
                raise ValueError("not a pair")
        except (TypeError, ValueError, IndexError, KeyError) as exc:
            raise ValueError(
                f"invalid device resolution {raw!r} for {serial!r}"
            ) from exc
        if not serial or width <= 0 or height <= 0:
            raise ValueError(
                f"invalid device resolution {raw!r} for {serial!r}"
            )
        out[serial] = (width, height)
    return out


def _parse_device_resolutions(raw: object) -> DeviceResolutions:
    """Parse ``{serial: "WxH" | [w, h]}`` from calibration JSON.

    Lenient per entry (broken entry logged + dropped, valid
    siblings survive) — a dropped entry honestly resolves as
    unknown, and the executor then refuses the ADB route instead
    of scaling by a guessed size."""
    out: DeviceResolutions = {}
    if not isinstance(raw, dict):
        return out
    for serial, value in raw.items():
        try:
            if isinstance(value, str):
                width_raw, height_raw = value.lower().split("x", 1)
                candidate = {str(serial): (int(width_raw), int(height_raw))}
            else:
                candidate = {
                    str(serial): (int(value[0]), int(value[1]))  # type: ignore[index]
                }
                if len(value) != 2:  # type: ignore[arg-type]
                    raise ValueError("not a pair")
            out.update(_validate_device_resolutions(candidate))
        except (TypeError, ValueError, IndexError, KeyError) as exc:
            logger.warning(
                "pov_device_resolution_entry_invalid_skipped",
                serial=str(serial),
                error=scrub_db_error_text(exc)[:160],
            )
    return out


def _parse_device_points(raw: object) -> DevicePoints:
    """Parse ``{serial: {"WxH": [[x, y], ...]}}`` from calibration JSON.

    Lenient per entry (a broken entry is logged + dropped, valid
    siblings survive) — the file loader must never crash the pilot,
    and a dropped entry honestly resolves as uncalibrated."""
    out: DevicePoints = {}
    if not isinstance(raw, dict):
        return out
    for serial, by_resolution in raw.items():
        if not isinstance(by_resolution, dict):
            logger.warning(
                "pov_device_points_entry_invalid_skipped", serial=str(serial)
            )
            continue
        for resolution, raw_points in by_resolution.items():
            try:
                width_raw, height_raw = str(resolution).lower().split("x", 1)
                candidate = {
                    (str(serial), int(width_raw), int(height_raw)): [
                        (int(p[0]), int(p[1])) for p in raw_points  # type: ignore[index]
                    ]
                }
                out.update(_validate_device_points(candidate))
            except (TypeError, ValueError, IndexError, KeyError) as exc:
                logger.warning(
                    "pov_device_points_entry_invalid_skipped",
                    serial=str(serial),
                    resolution=str(resolution),
                    error=scrub_db_error_text(exc)[:160],
                )
    return out


@dataclass
class TapCalibration:
    """Tap-point calibration: resolution profiles + per-device overrides.

    ``profiles`` is keyed by resolution string ``"WxH"`` plus a
    ``"default"`` profile used for any unlisted resolution.
    ``per_serial`` overrides either, keyed by ADB serial (one phone's
    measured layout beats the generic resolution profile for that
    phone). ``calibrated_profiles`` is the honesty ledger: the set of
    profile keys / serials whose points were really measured on a
    rig. The built-in default profile is NOT in it.
    """

    profiles: Dict[str, List[TapPoint]] = field(
        default_factory=lambda: {DEFAULT_PROFILE_KEY: list(DEFAULT_TAP_POINTS)}
    )
    per_serial: Dict[str, List[TapPoint]] = field(default_factory=dict)
    calibrated_profiles: Set[str] = field(default_factory=set)
    #: Phase 46 fixed-coordinate calibration, keyed (serial, w, h).
    device_points: DevicePoints = field(default_factory=dict)
    #: Phase 46 QA: real display size per serial, for scaling tap
    #: points to ADB absolute device pixels (see module docstring).
    device_resolutions: DeviceResolutions = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.device_points = _validate_device_points(self.device_points)
        self.device_resolutions = _validate_device_resolutions(
            self.device_resolutions
        )

    def device_resolution(
        self, serial: Optional[str]
    ) -> Optional[Tuple[int, int]]:
        """The phone's real display size, or None when unknown.

        Sources, in order: explicit ``device_resolutions`` config;
        else ``device_points`` measured at exactly ONE resolution
        for this serial (those pixels were measured on that device
        size). Multiple device_points resolutions are ambiguous and
        resolve to None — a guessed size scales taps wrong."""
        if not serial:
            return None
        explicit = self.device_resolutions.get(str(serial))
        if explicit is not None:
            return explicit
        implied = {
            (width, height)
            for (entry_serial, width, height) in self.device_points
            if entry_serial == str(serial)
        }
        if len(implied) == 1:
            return next(iter(implied))
        return None

    # ── resolution ───────────────────────────────────────────────

    def resolve_device(
        self, serial: Optional[str], width: int, height: int
    ) -> Optional[List[Tuple[int, int]]]:
        """Fixed player-button pixels for exactly this serial +
        resolution, or None. No cross-resolution reuse, ever."""
        if not serial:
            return None
        points = self.device_points.get((str(serial), int(width), int(height)))
        return list(points) if points else None

    def resolve(
        self, serial: Optional[str], width: int, height: int
    ) -> Tuple[List[TapPoint], bool]:
        """(tap points, calibrated?) for one device + frame size.

        Priority: fixed device points (serial+resolution) >
        per-serial override > ``"WxH"`` resolution profile
        > ``"default"`` profile > built-in defaults. ``calibrated``
        is True for fixed device points (measured by construction)
        or when the supplying source is named in
        ``calibrated_profiles`` — using fraction points that merely
        exist is never, by itself, evidence they were calibrated.
        Fixed pixels are returned here as fractions of their own
        resolution (within one pixel after ``to_pixels`` truncation);
        the executor taps :meth:`resolve_device` pixels directly so
        the measured coordinate is used exactly.
        """
        fixed = self.resolve_device(serial, width, height)
        if fixed:
            w, h = int(width), int(height)
            return [TapPoint(x / w, y / h) for x, y in fixed], True
        if serial and serial in self.per_serial and self.per_serial[serial]:
            return list(self.per_serial[serial]), serial in self.calibrated_profiles
        key = f"{int(width)}x{int(height)}"
        if key in self.profiles and self.profiles[key]:
            return list(self.profiles[key]), key in self.calibrated_profiles
        if self.profiles.get(DEFAULT_PROFILE_KEY):
            return (
                list(self.profiles[DEFAULT_PROFILE_KEY]),
                DEFAULT_PROFILE_KEY in self.calibrated_profiles,
            )
        return list(DEFAULT_TAP_POINTS), False

    def resolve_tap_point(
        self,
        serial: Optional[str],
        width: int,
        height: int,
        target_index: int,
    ) -> Tuple[Optional[ResolvedTapPoint], bool, int]:
        """``(tap point with source resolution, calibrated?, count)``.

        Fixed device points are used EXACTLY (source = their measured
        resolution, which equals the frame size by the exact-match
        rule); fraction points derive source pixels from the frame
        shape. ``count`` is the profile's point count so the caller
        can refuse an out-of-profile target index honestly; the
        point is None exactly when the index is out of range."""
        w, h = int(width), int(height)
        fixed = self.resolve_device(serial, w, h)
        if fixed:
            if not 0 <= int(target_index) < len(fixed):
                return None, True, len(fixed)
            x, y = fixed[int(target_index)]
            return ResolvedTapPoint(x, y, w, h), True, len(fixed)
        points, calibrated = self.resolve(serial, w, h)
        if not 0 <= int(target_index) < len(points):
            return None, calibrated, len(points)
        x, y = points[int(target_index)].to_pixels(w, h)
        return ResolvedTapPoint(x, y, w, h), calibrated, len(points)

    # ── loading ──────────────────────────────────────────────────

    @classmethod
    def defaults(cls) -> "TapCalibration":
        """Built-in calibration: default profile only, nothing calibrated."""
        return cls()

    @classmethod
    def load(cls, path: Optional[str] = None) -> "TapCalibration":
        """Calibration from the JSON file at ``path`` (or the
        ``AEGIS_POV_CALIBRATION_PATH`` env var when ``path`` is None).

        File entries are merged OVER the built-in defaults (a file
        ``"default"`` profile replaces the built-in one). A missing
        file, unreadable file, invalid JSON, or a top level that is
        not an object all yield the built-in defaults with a warning
        log — never an exception: a broken calibration file must not
        take the pilot down, and the defaults honestly report
        ``calibrated=False``.
        """
        effective = path if path is not None else os.getenv(CALIBRATION_PATH_ENV, "")
        effective = (effective or "").strip()
        if not effective:
            return cls.defaults()
        try:
            with open(effective, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:
            logger.warning(
                "pov_calibration_load_failed_using_defaults",
                path=effective,
                error=scrub_db_error_text(exc)[:200],
            )
            return cls.defaults()
        if not isinstance(data, dict):
            logger.warning(
                "pov_calibration_not_an_object_using_defaults", path=effective
            )
            return cls.defaults()

        calibration = cls.defaults()
        file_profiles = _parse_profile_map(data.get("profiles"))
        calibration.profiles.update(file_profiles)
        calibration.per_serial.update(_parse_profile_map(data.get("per_serial")))
        calibration.device_points.update(_parse_device_points(data.get("device_points")))
        calibration.device_resolutions.update(
            _parse_device_resolutions(data.get("device_resolutions"))
        )
        raw_calibrated = data.get("calibrated_profiles")
        if isinstance(raw_calibrated, (list, tuple, set)):
            # Honesty ledger (Phase 45): a key only counts as calibrated
            # when the file actually supplied usable points for it —
            # otherwise the built-in estimates would inherit the flag.
            supplied = set(file_profiles) | set(calibration.per_serial)
            calibration.calibrated_profiles = {
                str(k) for k in raw_calibrated if str(k) in supplied
            }
        logger.info(
            "pov_calibration_loaded",
            path=effective,
            profiles=sorted(calibration.profiles),
            per_serial=sorted(calibration.per_serial),
            calibrated_profiles=sorted(calibration.calibrated_profiles),
            device_points=sorted(
                f"{serial}@{w}x{h}"
                for serial, w, h in calibration.device_points
            ),
            device_resolutions=sorted(
                f"{serial}@{w}x{h}"
                for serial, (w, h) in calibration.device_resolutions.items()
            ),
        )
        return calibration


def load_tap_calibration(path: Optional[str] = None) -> TapCalibration:
    """Module-level loader (see :meth:`TapCalibration.load`)."""
    return TapCalibration.load(path)


#: Alias for callers that reach for the shorter name.
load_calibration = load_tap_calibration


#: Tap routes the executor can send through, in preference order.
TAP_ROUTES = ("scrcpy", "adb")


@dataclass
class ExecutorConfig:
    """The tap executor's tunables, in ONE place (PilotConfig pattern).

    ``verify_timeout_s`` / ``verify_poll_s`` bound the post-tap
    verification window; ``calibration`` carries the tap points. When
    ``calibration`` is omitted it is loaded from
    ``AEGIS_POV_CALIBRATION_PATH`` (built-in defaults when no file is
    configured) — see :class:`TapCalibration`.

    Phase 46: ``tap_route_order`` is the route preference
    (``"scrcpy"`` control channel first by default, ``"adb"`` shell
    tap as fallback; either may be listed alone). Routes whose
    transport is not wired are skipped. ``require_calibration``:
    True = refuse (``blocked_uncalibrated``, zero taps) when no
    measured calibration covers this serial+resolution instead of
    tapping the uncalibrated estimate; False = operator explicitly
    accepts the estimate (still flagged ``calibrated=False``);
    None (default) = strict exactly when a scrcpy transport is
    wired (the fast route must never fire a guessed tap).

    ⚠ LEGACY DEFAULT, DELIBERATE AND LOUD (Phase 46 QA decision):
    with NO scrcpy transport wired and no explicit setting, the
    ADB-only route still taps the UNCALIBRATED built-in estimate
    (``calibrated=False`` on every result, and
    ``uncalibrated_taps_allowed=True`` on the pilot status
    surface). Strict-always was evaluated and rejected for now: it
    silently disables the entire pre-Phase-46 ADB-only pilot on
    every rig that has not measured calibration yet. The estimate
    is never presented as calibrated; wiring scrcpy, or setting
    ``require_calibration=True``, turns refusal on. Note False
    waives only the calibration ESTIMATE — it never waives
    coordinate geometry: an ADB tap whose device resolution is
    unknown is still refused whenever the frame is not provably
    device-size (see executor.py).
    """

    verify_timeout_s: float = 2.0
    verify_poll_s: float = 0.4
    calibration: Optional[TapCalibration] = None
    tap_route_order: Tuple[str, ...] = TAP_ROUTES
    require_calibration: Optional[bool] = None

    def __post_init__(self) -> None:
        if float(self.verify_timeout_s) <= 0:
            raise ValueError(
                f"verify_timeout_s must be > 0, got {self.verify_timeout_s}"
            )
        if float(self.verify_poll_s) <= 0:
            raise ValueError(f"verify_poll_s must be > 0, got {self.verify_poll_s}")
        self.verify_timeout_s = float(self.verify_timeout_s)
        self.verify_poll_s = float(self.verify_poll_s)
        order = tuple(str(r).strip().lower() for r in (self.tap_route_order or ()))
        if not order or any(r not in TAP_ROUTES for r in order) or len(set(order)) != len(order):
            raise ValueError(
                f"tap_route_order must be a non-empty duplicate-free "
                f"subset of {TAP_ROUTES}, got {self.tap_route_order!r}"
            )
        self.tap_route_order = order
        if self.require_calibration is not None:
            self.require_calibration = bool(self.require_calibration)
        if self.calibration is None:
            self.calibration = load_tap_calibration()


__all__ = [
    "CALIBRATION_PATH_ENV",
    "DEFAULT_PROFILE_KEY",
    "DEFAULT_TAP_POINTS",
    "TAP_ROUTES",
    "DevicePoints",
    "DeviceResolutions",
    "ExecutorConfig",
    "ResolvedTapPoint",
    "TapCalibration",
    "TapPoint",
    "load_calibration",
    "load_tap_calibration",
]
