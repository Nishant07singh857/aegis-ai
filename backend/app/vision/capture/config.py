# backend/app/vision/capture/config.py
"""
AEGIS AI - Vision Capture Configuration

Env-based configuration for the Phase 14 vision capture pipeline.
Every value has a sane default; the pipeline runs with zero env vars
set (and honestly reports "no feed" until a device is reachable).

Stdlib only -- no dependency on pydantic or the app settings module,
so this module can be imported by lightweight tooling and tests.

Environment variables
---------------------
General capture:
    AEGIS_CAPTURE_BACKEND      adb_poll | scrcpy | mss | none   (default: adb_poll)
                               adb_poll: loop `adb exec-out screencap` (5-10 FPS)
                               scrcpy:   persistent scrcpy H.264 stream (higher FPS)
                               mss:      local PC screen capture via the mss package
                               none:     capture disabled (honest "no feed")

Android device:
    AEGIS_ADB_SERIAL           ADB serial or tcp address, e.g. "192.168.1.50:5555"
                               (default: "" -- pipeline waits honestly)
    AEGIS_ADB_PATH             adb binary (default: "adb")
    AEGIS_SCRCPY_PATH          scrcpy binary (default: "scrcpy")
    AEGIS_SCRCPY_MAX_SIZE      LEGACY alias for the ANALYSIS tier
                               --max-size in px (default: 960). It does
                               NOT cap the program tier (Phase 46).
    AEGIS_SCRCPY_MAX_FPS       LEGACY alias for the ANALYSIS tier
                               --max-fps (default: 15)
    AEGIS_SCRCPY_TURN_SCREEN_OFF 1/0 -- scrcpy --turn-screen-off
                               (default: 0; screen stays visible for the
                               operator/spotter during setup and scrim
                               checks -- enable for battery/heat once
                               the feed is proven)

Capture tiers (Phase 46): the on-air PROGRAM feed and the AI-ANALYSIS
feeds are separate profiles. Before Phase 46 one silent 960/15
default served both, capping program output below the 1080p60
target with nothing in status/logs saying so.
    AEGIS_PROGRAM_MAX_SIZE     program --max-size px (default: 1920)
    AEGIS_PROGRAM_MAX_FPS      program --max-fps (default: 60)
    AEGIS_PROGRAM_VIDEO_BIT_RATE program --video-bit-rate bps
                               (default: 16000000)
    AEGIS_ANALYSIS_MAX_SIZE    analysis --max-size px (default: 960;
                               beats the legacy AEGIS_SCRCPY_* alias)
    AEGIS_ANALYSIS_MAX_FPS     analysis --max-fps (default: 15)
    AEGIS_ANALYSIS_VIDEO_BIT_RATE analysis --video-bit-rate bps
                               (default: 4000000)
An explicit program override below 1920/60 is honoured but logged as
a warning and reported as meets_1080p60=False in
``CaptureConfig.effective_tier_summary()`` -- never silent.

Frame pacing / preprocessing:
    AEGIS_CAPTURE_FPS          target frames per second (default: 8)
    AEGIS_CAPTURE_WIDTH        preprocess width in px (default: 960)
    AEGIS_CAPTURE_HEIGHT       preprocess height in px (default: 540)
    AEGIS_CAPTURE_GRAYSCALE    1/0 -- convert frames to grayscale (default: 1)
    AEGIS_FRAME_QUEUE_SIZE     per-source latest-frame buffer depth (default: 2,
                               drop-oldest semantics -- detectors never see stale frames)

Per-detector region of interest:
    AEGIS_ROI_<DETECTOR_NAME>  "x,y,w,h" as relative 0..1 floats of the
                               preprocessed frame, e.g. AEGIS_ROI_kill_feed_ocr="0.0,0.0,1.0,0.25"
                               Detector names match BaseDetector.name
                               (e.g. kill_feed_ocr, minimap_reader, zone_detector).
                               Unset = no override; the detector's own
                               get_detection_regions() is used.

Resilience:
    AEGIS_RECONNECT_DELAY_S    initial reconnect backoff in seconds (default: 2.0)
    AEGIS_MAX_RECONNECT_ATTEMPTS attempts before the delay is capped (default: 5;
                               retries continue with capped backoff -- the server
                               never gives up and never crashes)
    AEGIS_FEED_TIMEOUT_S       seconds without a frame before state becomes
                               NO_FEED (default: 5.0)

Per-detector frame-skip intervals (Phase 21 CV wiring):
    AEGIS_DETECTOR_INTERVAL_<DETECTOR_NAME>  run this detector every Nth
                               pipeline frame instead of every frame, e.g.
                               AEGIS_DETECTOR_INTERVAL_minimap_reader=5.
                               Detector names match BaseDetector.name and are
                               lowercased. Unset = the built-in default for the
                               Phase 21 CV detectors, 1 (every frame) for the
                               four Phase 14 detectors. Any value < 1 is
                               clamped to 1.

Multi-feed cheap-reader monitoring (Phase 25, W2 — see
``app/vision/multi_feed_monitor.py`` for the full design):
    AEGIS_MONITOR_ENABLED      1/0 -- enable the parallel per-feed monitors
                               (default: 1; with no extra feeds registered
                               the monitor is an honest no-op)
    AEGIS_MONITOR_TICK_S       scheduler tick in seconds (default: 0.5).
                               Each tick samples at most
                               AEGIS_MONITOR_BATCH_SIZE feeds, round-robin.
    AEGIS_MONITOR_BATCH_SIZE   feeds sampled per tick (default: 4)
    AEGIS_MONITOR_STALE_AFTER_S seconds a feed may deliver unchanged frames
                               before it is reported "stale_frames"
                               (default: 6.0)
    AEGIS_MONITOR_NO_SIGNAL_AFTER_S seconds without any frame before a feed
                               is reported "no_signal" (default: 6.0)
    AEGIS_MONITOR_VOTE_WINDOW  killfeed voting window in sampled frames
                               (default: 3)
    AEGIS_MONITOR_VOTE_THRESHOLD sightings inside the window required
                               before a killfeed entry is emitted
                               (default: 2 — the "2 of 3" rule)
    AEGIS_MONITOR_DEDUP_TTL_S  cross-feed kill/knock dedup TTL in seconds
                               (default: 30.0, matching KillFeedDetector)

CPU BUDGET (explicit, Phase 25): the full 10-detector pipeline on the
primary feed sustains ~2.3 FPS on the target CPU class. A monitor sample
runs ONLY the three cheap UI readers and ONLY on their HUD crops
(killfeed band ~9.5% of frame pixels; alive/zone crops <1% each), and
the killfeed read reuses the detector's band-hash cache, so a sample of
an unchanged band costs ~10 ms measured on this VM class (alive ~4 ms +
zone ~4 ms + ~1 ms cache hit). A CHANGED band costs one full killfeed
parse (~34 ms clean band; pathological noise frames spike far higher —
see multi_feed_monitor.py's docstring for the measured worst case).
With the defaults (tick 0.5 s, batch 4) the scheduler performs at most
8 samples/s total, spread round-robin: 1 feed is sampled every 0.5 s,
4 feeds every 0.5 s, 8 feeds every 1.0 s, 16 feeds every 2.0 s. Sixteen
feeds therefore do NOT each get the primary feed's rate — they get one
cheap sample every ~2 s, which is inside the ~5 s on-screen lifetime of
a killfeed entry, so the 2-of-3 vote still completes before the entry
fades. The effective per-feed interval for the CURRENT feed count is
computed by ``CaptureConfig.monitor_effective_interval_s()`` and
surfaced verbatim in the monitor status — never rounded up into a
claim it is not.
"""

import logging
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Optional, Tuple, Union

logger = logging.getLogger("aegis.vision.capture.config")


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        # Env fallback must never be silent: a typo'd value otherwise
        # looks exactly like the operator's setting being honoured.
        logger.warning(
            "invalid %s=%r; falling back to default %s", name, raw, default)
        return default


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "invalid %s=%r; falling back to default %s", name, raw, default)
        return default


def parse_roi(value: str) -> Optional[Tuple[float, float, float, float]]:
    """
    Parse an "x,y,w,h" region-of-interest string into relative 0..1 floats.

    Returns None when the string is malformed (never raises).
    """
    try:
        parts = [float(p.strip()) for p in value.split(",")]
        if len(parts) != 4:
            return None
        x, y, w, h = parts
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            return None
        if not (0.0 < w <= 1.0 and 0.0 < h <= 1.0):
            return None
        if x + w > 1.0 + 1e-9 or y + h > 1.0 + 1e-9:
            return None
        return (x, y, w, h)
    except (ValueError, AttributeError):
        return None


class CaptureTier(str, Enum):
    """Which job a feed is doing (Phase 46).

    PROGRAM: the single on-air feed -- full 1080p60 target.
    ANALYSIS: every other feed (AI detectors, director wall) --
    deliberately cheaper so 15 phones do not drown the server.
    """

    PROGRAM = "program"
    ANALYSIS = "analysis"

    @classmethod
    def coerce(cls, value: Union["CaptureTier", str, None]) -> "CaptureTier":
        """Resolve a tier, raising on unknown values (Phase 46 QA).

        ``None`` means "no tier requested" and defaults to ANALYSIS
        (bare ScrcpyCapture/StreamConfig construction). Any other
        unknown value -- e.g. the typo ``"progrm"`` -- raises
        ValueError: silently mapping it to ANALYSIS demoted the
        on-air program feed to 960/15 with nothing saying so.
        Boundaries that must not crash (env parsing, stored strings
        read back in status paths) use :meth:`coerce_or_default`.
        """
        if value is None:
            return cls.ANALYSIS
        if isinstance(value, cls):
            return value
        try:
            return cls(str(value).strip().lower())
        except ValueError:
            raise ValueError(
                f"unknown capture tier {value!r}; "
                f"expected one of {[t.value for t in cls]}"
            ) from None

    @classmethod
    def coerce_or_default(
        cls,
        value: Union["CaptureTier", str, None],
        default: "CaptureTier" = None,
        source: str = "capture tier",
    ) -> "CaptureTier":
        """coerce() for env/stored-string boundaries: fall back to
        ``default`` (ANALYSIS) with a warning log instead of raising,
        so a bad env var or corrupted stored value cannot crash the
        status path -- but is never silent either."""
        try:
            return cls.coerce(value)
        except ValueError:
            fallback = default if default is not None else cls.ANALYSIS
            logger.warning(
                "invalid %s %r; falling back to %s tier",
                source, value, fallback.value)
            return fallback


# Program-tier quality bar: 1080p60 means scrcpy may send a frame whose
# long edge is 1920 at up to 60 fps. Anything below is a capped program
# feed and must be visible as such, never claimed as 1080p.
PROGRAM_MIN_MAX_SIZE = 1920
PROGRAM_MIN_MAX_FPS = 60


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(value)))


@dataclass(frozen=True)
class CaptureTierProfile:
    """Resolved scrcpy parameters for one capture tier."""

    tier: CaptureTier
    max_size: int
    max_fps: int
    video_bit_rate: int
    turn_screen_off: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier", CaptureTier.coerce(self.tier))
        object.__setattr__(self, "max_size", _clamp(self.max_size, 320, 3840))
        object.__setattr__(self, "max_fps", _clamp(self.max_fps, 1, 120))
        object.__setattr__(
            self, "video_bit_rate", _clamp(self.video_bit_rate, 100_000, 100_000_000)
        )
        object.__setattr__(self, "turn_screen_off", bool(self.turn_screen_off))

    @property
    def meets_1080p60(self) -> bool:
        return (
            self.max_size >= PROGRAM_MIN_MAX_SIZE
            and self.max_fps >= PROGRAM_MIN_MAX_FPS
        )

    def as_dict(self) -> Dict[str, object]:
        return {
            "tier": self.tier.value,
            "max_size": self.max_size,
            "max_fps": self.max_fps,
            "video_bit_rate": self.video_bit_rate,
            "turn_screen_off": self.turn_screen_off,
            "meets_1080p60": self.meets_1080p60,
        }


#: Built-in profiles. Program bitrate 16 Mbps: 1080p60 game motion over
#: USB/LAN without starving the encoder; analysis 4 Mbps is ample for
#: 960px HUD reading and keeps 15 background feeds cheap.
DEFAULT_TIER_PROFILES: Dict[CaptureTier, CaptureTierProfile] = {
    CaptureTier.PROGRAM: CaptureTierProfile(
        CaptureTier.PROGRAM, max_size=1920, max_fps=60,
        video_bit_rate=16_000_000,
    ),
    CaptureTier.ANALYSIS: CaptureTierProfile(
        CaptureTier.ANALYSIS, max_size=960, max_fps=15,
        video_bit_rate=4_000_000,
    ),
}


@dataclass
class CaptureConfig:
    """Resolved capture configuration (see module docstring for env vars)."""

    backend: str = "adb_poll"
    adb_serial: str = ""
    adb_path: str = "adb"
    scrcpy_path: str = "scrcpy"
    # Legacy single-knob fields == ANALYSIS tier (backward compatible:
    # existing callers such as the single-feed vision runtime are
    # analysis consumers). They must never cap the program tier.
    scrcpy_max_size: int = 960
    scrcpy_max_fps: int = 15
    scrcpy_video_bit_rate: int = 4_000_000
    # Default OFF: operator/spotter must see the phone screen during
    # setup and scrim verification; enable via env for battery/heat
    # once the feed is proven (--turn-screen-off keeps mirroring).
    scrcpy_turn_screen_off: bool = False
    # Program tier (Phase 46): full 1080p60 target by default.
    program_max_size: int = 1920
    program_max_fps: int = 60
    program_video_bit_rate: int = 16_000_000

    target_fps: float = 8.0
    preprocess_width: int = 960
    preprocess_height: int = 540
    grayscale: bool = True
    frame_queue_size: int = 2

    reconnect_delay_s: float = 2.0
    max_reconnect_attempts: int = 5
    feed_timeout_s: float = 5.0

    # detector name -> (x, y, w, h) relative ROI override
    detector_rois: Dict[str, Tuple[float, float, float, float]] = field(
        default_factory=dict
    )

    # detector name -> run every Nth pipeline frame. The Phase 14
    # detectors (kill feed, alive count, zone timer, team status) run
    # every frame (1); the heavier Phase 21 CV detectors are staggered
    # so the ~2.3 FPS CPU budget is not blown on every pass.
    detector_intervals: Dict[str, int] = field(
        default_factory=lambda: {
            "hp_bar_detector": 2,
            "utility_detector": 3,
            "healing_detector": 3,
            "minimap_reader": 5,
            "zone_detector": 5,
            "loot_detector": 5,
        }
    )

    # --- Phase 25 (W2): multi-feed cheap-reader monitor budget --------
    # See the module docstring's CPU BUDGET paragraph. These values gate
    # the round-robin scheduler in app/vision/multi_feed_monitor.py; the
    # primary VisionCaptureService pipeline does NOT read them.
    monitor_enabled: bool = True
    monitor_tick_s: float = 0.5
    monitor_batch_size: int = 4
    monitor_stale_after_s: float = 6.0
    monitor_no_signal_after_s: float = 6.0
    monitor_vote_window: int = 3
    monitor_vote_threshold: int = 2
    monitor_dedup_ttl_s: float = 30.0

    def __post_init__(self) -> None:
        program = self.tier_profile(CaptureTier.PROGRAM)
        if not program.meets_1080p60:
            # Explicit override honoured, but never silent: program
            # output is capped below the 1080p60 target until raised.
            logger.warning(
                "program capture tier capped below 1080p60: "
                "max_size=%s max_fps=%s (AEGIS_PROGRAM_MAX_SIZE/"
                "AEGIS_PROGRAM_MAX_FPS); program output will NOT be "
                "1080p60",
                program.max_size, program.max_fps,
            )

    # --- Phase 46: capture tiers -------------------------------------

    def tier_profile(
        self, tier: Union[CaptureTier, str, None]
    ) -> CaptureTierProfile:
        """Resolved profile for a tier (env overrides already applied)."""
        resolved = CaptureTier.coerce(tier)
        if resolved is CaptureTier.PROGRAM:
            return CaptureTierProfile(
                resolved,
                max_size=self.program_max_size,
                max_fps=self.program_max_fps,
                video_bit_rate=self.program_video_bit_rate,
                turn_screen_off=self.scrcpy_turn_screen_off,
            )
        return CaptureTierProfile(
            resolved,
            max_size=self.scrcpy_max_size,
            max_fps=self.scrcpy_max_fps,
            video_bit_rate=self.scrcpy_video_bit_rate,
            turn_screen_off=self.scrcpy_turn_screen_off,
        )

    def effective_tier_summary(self) -> Dict[str, object]:
        """Both tiers as data, so a 1080p claim is verifiable.

        ``program.meets_1080p60`` is False whenever an explicit env
        override caps the program tier below 1920/60.
        """
        return {
            "program": self.tier_profile(CaptureTier.PROGRAM).as_dict(),
            "analysis": self.tier_profile(CaptureTier.ANALYSIS).as_dict(),
            "turn_screen_off": bool(self.scrcpy_turn_screen_off),
        }

    # --- Phase 25 (W2): monitor budget helpers -------------------------

    def monitor_effective_interval_s(self, num_feeds: int) -> float:
        """Seconds between two samples of the SAME feed under round-robin.

        Honest arithmetic, no rounding up: with ``batch`` feeds sampled
        per ``tick``, a fleet of N feeds cycles in ceil(N / batch)
        ticks. Zero feeds -> 0.0 (nothing is sampled at all).
        """
        if num_feeds <= 0:
            return 0.0
        batch = max(1, int(self.monitor_batch_size))
        ticks_per_cycle = -(-int(num_feeds) // batch)  # ceil division
        return round(ticks_per_cycle * float(self.monitor_tick_s), 3)

    def monitor_budget_summary(self, num_feeds: int) -> Dict[str, object]:
        """The monitor CPU budget as data (surfaced in runtime status)."""
        interval = self.monitor_effective_interval_s(num_feeds)
        return {
            "enabled": bool(self.monitor_enabled),
            "tick_s": float(self.monitor_tick_s),
            "batch_size": int(self.monitor_batch_size),
            "feeds": int(num_feeds),
            "max_samples_per_s": round(
                int(self.monitor_batch_size) / max(0.05, float(self.monitor_tick_s)), 2
            ),
            "effective_interval_s_per_feed": interval,
            "effective_samples_per_s_per_feed": (
                round(1.0 / interval, 3) if interval > 0 else 0.0
            ),
            "vote_window_frames": int(self.monitor_vote_window),
            "vote_threshold": int(self.monitor_vote_threshold),
            "assumption": (
                "cheap UI readers on HUD crops only; full 10-detector "
                "pipeline stays on the primary feed (~2.3 FPS CPU class)"
            ),
        }

    def get_roi(self, detector_name: str) -> Optional[Tuple[float, float, float, float]]:
        """ROI override for a detector, or None when unset."""
        return self.detector_rois.get(detector_name)

    def detector_interval(self, detector_name: str) -> int:
        """Frame-skip interval for a detector (every Nth frame)."""
        return max(1, int(self.detector_intervals.get(detector_name, 1) or 1))

    def roi_to_pixels(
        self,
        detector_name: str,
        frame_width: int,
        frame_height: int,
    ) -> Optional[Tuple[int, int, int, int]]:
        """ROI override converted to pixel coordinates for a given frame size."""
        roi = self.get_roi(detector_name)
        if roi is None or frame_width <= 0 or frame_height <= 0:
            return None
        x, y, w, h = roi
        px = int(x * frame_width)
        py = int(y * frame_height)
        pw = max(1, int(w * frame_width))
        ph = max(1, int(h * frame_height))
        # Clamp inside the frame.
        px = min(px, frame_width - 1)
        py = min(py, frame_height - 1)
        pw = min(pw, frame_width - px)
        ph = min(ph, frame_height - py)
        return (px, py, pw, ph)


def load_capture_config(env: Optional[Dict[str, str]] = None) -> CaptureConfig:
    """
    Build a CaptureConfig from the environment.

    ``env`` is an optional mapping used for tests; when None, os.environ
    is used.
    """
    if env is not None:
        original = dict(os.environ)
        os.environ.clear()
        os.environ.update(original)
        os.environ.update(env)
        try:
            return _load_from_os_environ()
        finally:
            os.environ.clear()
            os.environ.update(original)
    return _load_from_os_environ()


def _load_from_os_environ() -> CaptureConfig:
    backend = os.getenv("AEGIS_CAPTURE_BACKEND", "adb_poll").strip().lower()
    if backend not in ("adb_poll", "scrcpy", "mss", "none"):
        logger.warning(
            "invalid AEGIS_CAPTURE_BACKEND=%r; falling back to 'adb_poll'",
            backend)
        backend = "adb_poll"

    target_fps = _get_float("AEGIS_CAPTURE_FPS", 8.0)
    target_fps = max(0.5, min(60.0, target_fps))

    # Collect per-detector ROI overrides: AEGIS_ROI_<DETECTOR_NAME>
    rois: Dict[str, Tuple[float, float, float, float]] = {}
    # Collect per-detector frame-skip interval overrides:
    # AEGIS_DETECTOR_INTERVAL_<DETECTOR_NAME> (over the built-in defaults)
    intervals: Dict[str, int] = dict(
        CaptureConfig.__dataclass_fields__["detector_intervals"].default_factory()
    )
    for key, value in os.environ.items():
        if key.startswith("AEGIS_ROI_"):
            detector_name = key[len("AEGIS_ROI_"):].strip().lower()
            if not detector_name:
                continue
            roi = parse_roi(value)
            if roi is not None:
                rois[detector_name] = roi
        elif key.startswith("AEGIS_DETECTOR_INTERVAL_"):
            detector_name = key[len("AEGIS_DETECTOR_INTERVAL_"):].strip().lower()
            if not detector_name:
                continue
            try:
                intervals[detector_name] = max(1, int(value))
            except (TypeError, ValueError):
                continue

    config = CaptureConfig(
        backend=backend,
        adb_serial=os.getenv("AEGIS_ADB_SERIAL", "").strip(),
        adb_path=os.getenv("AEGIS_ADB_PATH", "adb").strip() or "adb",
        scrcpy_path=os.getenv("AEGIS_SCRCPY_PATH", "scrcpy").strip() or "scrcpy",
        # Analysis tier: AEGIS_ANALYSIS_* beats the legacy
        # AEGIS_SCRCPY_* alias; neither touches the program tier.
        scrcpy_max_size=_clamp(
            _get_int(
                "AEGIS_ANALYSIS_MAX_SIZE",
                _get_int("AEGIS_SCRCPY_MAX_SIZE", 960),
            ), 320, 3840),
        scrcpy_max_fps=_clamp(
            _get_int(
                "AEGIS_ANALYSIS_MAX_FPS",
                _get_int("AEGIS_SCRCPY_MAX_FPS", 15),
            ), 1, 120),
        scrcpy_video_bit_rate=_clamp(
            _get_int("AEGIS_ANALYSIS_VIDEO_BIT_RATE", 4_000_000),
            100_000, 100_000_000),
        scrcpy_turn_screen_off=_get_bool("AEGIS_SCRCPY_TURN_SCREEN_OFF", False),
        program_max_size=_clamp(
            _get_int("AEGIS_PROGRAM_MAX_SIZE", 1920), 320, 3840),
        program_max_fps=_clamp(
            _get_int("AEGIS_PROGRAM_MAX_FPS", 60), 1, 120),
        program_video_bit_rate=_clamp(
            _get_int("AEGIS_PROGRAM_VIDEO_BIT_RATE", 16_000_000),
            100_000, 100_000_000),
        target_fps=target_fps,
        preprocess_width=_get_int("AEGIS_CAPTURE_WIDTH", 960),
        preprocess_height=_get_int("AEGIS_CAPTURE_HEIGHT", 540),
        grayscale=_get_bool("AEGIS_CAPTURE_GRAYSCALE", True),
        frame_queue_size=max(1, _get_int("AEGIS_FRAME_QUEUE_SIZE", 2)),
        # Backoff is capped at 60s in the grabber; clamp the seed too
        # so a huge env value cannot park reconnect for hours.
        reconnect_delay_s=min(
            60.0, max(0.1, _get_float("AEGIS_RECONNECT_DELAY_S", 2.0))),
        max_reconnect_attempts=max(1, _get_int("AEGIS_MAX_RECONNECT_ATTEMPTS", 5)),
        feed_timeout_s=max(1.0, _get_float("AEGIS_FEED_TIMEOUT_S", 5.0)),
        detector_rois=rois,
        detector_intervals=intervals,
        # Phase 25 (W2): multi-feed monitor budget (see module docstring).
        monitor_enabled=_get_bool("AEGIS_MONITOR_ENABLED", True),
        monitor_tick_s=max(0.05, _get_float("AEGIS_MONITOR_TICK_S", 0.5)),
        monitor_batch_size=max(1, _get_int("AEGIS_MONITOR_BATCH_SIZE", 4)),
        monitor_stale_after_s=max(
            0.5, _get_float("AEGIS_MONITOR_STALE_AFTER_S", 6.0)
        ),
        monitor_no_signal_after_s=max(
            0.5, _get_float("AEGIS_MONITOR_NO_SIGNAL_AFTER_S", 6.0)
        ),
        monitor_vote_window=max(1, _get_int("AEGIS_MONITOR_VOTE_WINDOW", 3)),
        monitor_vote_threshold=min(
            max(1, _get_int("AEGIS_MONITOR_VOTE_THRESHOLD", 2)),
            max(1, _get_int("AEGIS_MONITOR_VOTE_WINDOW", 3)),
        ),
        monitor_dedup_ttl_s=max(
            1.0, _get_float("AEGIS_MONITOR_DEDUP_TTL_S", 30.0)
        ),
    )
    return config
