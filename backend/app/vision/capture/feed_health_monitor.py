# backend/app/vision/capture/feed_health_monitor.py
"""
AEGIS AI - Feed Health Monitor
Monitors quality of video feeds from all spectator devices.
Detects frame drops, artifacts, lag, and feed degradation.
"""

import time
from typing import Dict, List, Optional, Any
from dataclasses import dataclass, field
from enum import Enum
from collections import deque
import structlog
from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.vision.feed_health")

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# ENUMS & DATA MODELS
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class HealthStatus(str, Enum):
    """Feed health status"""
    EXCELLENT = "excellent"     # Perfect feed
    GOOD = "good"              # Minor issues
    FAIR = "fair"              # Noticeable issues
    POOR = "poor"              # Significant degradation
    CRITICAL = "critical"      # Feed unusable
    OFFLINE = "offline"        # No feed

@dataclass
class FeedHealth:
    """Health status of a single feed"""
    source_id: str
    status: HealthStatus = HealthStatus.GOOD
    health_score: float = 100.0  # 0-100
    
    # Frame metrics
    expected_fps: float = 30.0
    actual_fps: float = 30.0
    fps_stability: float = 100.0  # How stable FPS is (0-100)
    frame_drops_last_minute: int = 0
    total_frame_drops: int = 0
    
    # Latency
    avg_latency_ms: float = 0.0
    max_latency_ms: float = 0.0
    latency_spikes: int = 0
    latency_samples: int = 0
    
    # Quality
    resolution_match: bool = True
    bitrate_adequate: bool = True
    artifact_count: int = 0
    black_frame_count: int = 0
    frozen_frame_count: int = 0
    
    # Connection
    reconnect_count: int = 0
    last_error: str = ""
    last_error_time: float = 0.0
    
    # Timing
    registered_at: float = field(default_factory=time.time)
    last_frame_time: float = 0.0
    last_health_check: float = field(default_factory=time.time)
    uptime_seconds: float = 0.0
    # Phase 46: per-minute counters roll over on a real 60s window,
    # not on every update_health() call (the grabber calls it per
    # frame, which wiped drop/artifact counts before they could
    # ever affect the score).
    window_started_at: float = field(default_factory=time.time)
    errors_last_minute: int = 0
    last_alert_at: float = 0.0
    
    def get_status_color(self) -> str:
        """Get color code for status"""
        colors = {
            HealthStatus.EXCELLENT: "🟢",
            HealthStatus.GOOD: "🟢",
            HealthStatus.FAIR: "🟡",
            HealthStatus.POOR: "🟠",
            HealthStatus.CRITICAL: "🔴",
            HealthStatus.OFFLINE: "⚫",
        }
        return colors.get(self.status, "⚪")


class FeedHealthMonitor:
    """
    Monitors health of all video feeds.
    
    Tracks:
    - Frame rate and stability
    - Feed latency and spikes
    - Resolution and bitrate adequacy
    - Frame artifacts and quality
    - Connection stability
    - Feed uptime
    
    Provides alerts for degraded feeds.
    """
    
    def __init__(self):
        # Feed health records
        self.feeds: Dict[str, FeedHealth] = {}
        
        # Frame timing history for FPS calculation
        self.frame_times: Dict[str, deque] = {}
        
        # Alert history
        self.alerts: deque = deque(maxlen=100)
        
        # Thresholds
        self.thresholds = {
            "min_acceptable_fps": 15,
            "max_acceptable_latency_ms": 500,
            "fps_stability_threshold": 80,
            "artifact_threshold_per_minute": 10,
            "max_reconnect_before_alert": 3,
            "frame_timeout_seconds": 5,  # No frame for this long = offline
        }
        
        self._log = logger.bind(component="feed_health")
    
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # HEALTH MONITORING
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    
    def register_feed(self, source_id: str, expected_fps: float = 30.0) -> FeedHealth:
        """Register a feed for monitoring (idempotent).

        Re-registering an existing feed updates expected_fps only;
        wiping counters/history on every re-register hid exactly the
        degradation this monitor exists to surface.
        """
        existing = self.feeds.get(source_id)
        if existing is not None:
            existing.expected_fps = expected_fps
            return existing
        health = FeedHealth(
            source_id=source_id,
            expected_fps=expected_fps,
        )
        self.feeds[source_id] = health
        self.frame_times[source_id] = deque(maxlen=100)
        self._log.info(f"Feed registered: {source_id}")
        return health
    
    def unregister_feed(self, source_id: str) -> bool:
        """Remove a feed from monitoring"""
        if source_id in self.feeds:
            del self.feeds[source_id]
            del self.frame_times[source_id]
            return True
        return False
    
    def record_frame(self, source_id: str, timestamp: float = None) -> None:
        """Record a frame received from a feed"""
        
        if source_id not in self.feeds:
            return
        
        ts = time.time() if timestamp is None else timestamp
        self.frame_times[source_id].append(ts)
        
        health = self.feeds[source_id]
        health.last_frame_time = ts
    
    def record_frame_drop(self, source_id: str) -> None:
        """Record a dropped frame"""
        if source_id in self.feeds:
            self.feeds[source_id].frame_drops_last_minute += 1
            self.feeds[source_id].total_frame_drops += 1
    
    def record_artifact(self, source_id: str) -> None:
        """Record a frame artifact"""
        if source_id in self.feeds:
            self.feeds[source_id].artifact_count += 1
    
    def record_latency(self, source_id: str, latency_ms: float) -> None:
        """Record frame latency"""
        if source_id in self.feeds:
            health = self.feeds[source_id]
            
            # Update average
            health.latency_samples += 1  # mean over latency samples, not frame drops
            n = health.latency_samples
            health.avg_latency_ms = (
                health.avg_latency_ms * (n - 1) + latency_ms
            ) / n
            
            # Track max
            health.max_latency_ms = max(health.max_latency_ms, latency_ms)
            
            # Track spikes (latency > 3x average)
            if latency_ms > health.avg_latency_ms * 3:
                health.latency_spikes += 1
    
    def record_error(
        self, source_id: str, error: str, now: Optional[float] = None
    ) -> None:
        """Record a feed error (total + per-minute window count)."""
        if source_id in self.feeds:
            health = self.feeds[source_id]
            health.last_error = scrub_db_error_text(error)[:300]
            health.last_error_time = time.time() if now is None else now
            health.reconnect_count += 1
            health.errors_last_minute += 1
    
    def _roll_window(self, health: FeedHealth, now: float) -> None:
        """Reset per-minute counters only when the minute rolls."""
        if now - health.window_started_at >= 60.0:
            health.frame_drops_last_minute = 0
            health.artifact_count = 0
            health.errors_last_minute = 0
            health.window_started_at = now

    def update_health(
        self, source_id: str, now: Optional[float] = None
    ) -> Optional[FeedHealth]:
        """Update health assessment for a feed (now injectable)."""
        health = self.feeds.get(source_id)
        if not health:
            return None
        now = time.time() if now is None else now
        health.last_health_check = now
        health.uptime_seconds = max(0.0, now - health.registered_at)
        self._roll_window(health, now)

        # Actual FPS over a trailing window ending NOW, so it decays
        # when frames stop instead of freezing at the last good rate
        # computed from the retained deque.
        window = float(self.thresholds["frame_timeout_seconds"])
        recent = [t for t in self.frame_times.get(source_id, [])
                  if now - window <= t <= now]
        if len(recent) >= 2:
            span = max(recent[-1] - recent[0], 1e-9)
            # Rate over the observed span, discounted by silence
            # since the last frame within the window.
            silence = max(0.0, now - recent[-1])
            health.actual_fps = (len(recent) - 1) / (span + silence)
            intervals = [b - a for a, b in zip(recent, recent[1:])]
            mean_iv = sum(intervals) / len(intervals)
            if mean_iv > 0:
                variance = sum((iv - mean_iv) ** 2 for iv in intervals) / len(intervals)
                cv = (variance ** 0.5) / mean_iv
                health.fps_stability = max(0.0, min(100.0, 100.0 * (1.0 - cv)))
        elif len(recent) == 1:
            health.actual_fps = 1.0 / window
        else:
            health.actual_fps = 0.0

        # Offline only after a full timeout with no frame, measured
        # from registration for a feed that has not framed yet -- a
        # just-registered feed is CONNECTING, not OFFLINE.
        reference = health.last_frame_time or health.registered_at
        if now - reference > self.thresholds["frame_timeout_seconds"]:
            health.status = HealthStatus.OFFLINE
            health.health_score = 0
            return health

        score = 100.0
        if health.last_frame_time > 0:
            if health.actual_fps < self.thresholds["min_acceptable_fps"]:
                score -= 30
            elif health.actual_fps < health.expected_fps * 0.7:
                score -= 15
            elif health.actual_fps < health.expected_fps * 0.9:
                score -= 5
        if health.avg_latency_ms > self.thresholds["max_acceptable_latency_ms"]:
            score -= 25
        elif health.avg_latency_ms > 200:
            score -= 10
        if health.frame_drops_last_minute > 30:
            score -= 25
        elif health.frame_drops_last_minute > 10:
            score -= 10
        if health.artifact_count > self.thresholds["artifact_threshold_per_minute"]:
            score -= 15
        # Recent reconnects only: a feed that recovered an hour ago
        # must not carry a permanent score penalty.
        if health.errors_last_minute > self.thresholds["max_reconnect_before_alert"]:
            score -= 20

        health.health_score = max(0, score)
        if score >= 90:
            health.status = HealthStatus.EXCELLENT
        elif score >= 70:
            health.status = HealthStatus.GOOD
        elif score >= 50:
            health.status = HealthStatus.FAIR
        elif score >= 30:
            health.status = HealthStatus.POOR
        else:
            health.status = HealthStatus.CRITICAL

        if health.status in [HealthStatus.POOR, HealthStatus.CRITICAL]:
            self._add_alert(source_id, health, now=now)
        return health

    def _add_alert(
        self, source_id: str, health: FeedHealth, now: Optional[float] = None
    ) -> None:
        """Add a health alert (throttled: update runs per frame)."""
        now = time.time() if now is None else now
        if now - health.last_alert_at < 30.0:
            return
        health.last_alert_at = now
        alert = {
            "source_id": source_id,
            "status": health.status.value,
            "health_score": round(health.health_score, 1),
            "actual_fps": round(health.actual_fps, 1),
            "latency_ms": round(health.avg_latency_ms, 1),
            "frame_drops": health.total_frame_drops,
            "timestamp": now,
        }

        self.alerts.append(alert)
        
        self._log.warning(
            f"Feed health alert: {source_id}",
            status=health.status.value,
            score=round(health.health_score, 1),
        )
    
    def update_all(self) -> Dict[str, FeedHealth]:
        """Update health for all feeds"""
        for source_id in self.feeds:
            self.update_health(source_id)
        return self.feeds
    
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # QUERIES
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    
    def get_feed_health(
        self, source_id: str, now: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """Get health report for a specific feed"""
        health = self.feeds.get(source_id)
        if not health:
            return None
        now = time.time() if now is None else now

        return {
            "source_id": health.source_id,
            "status": health.status.value,
            "health_score": round(health.health_score, 1),
            "fps": {
                "expected": health.expected_fps,
                "actual": round(health.actual_fps, 1),
                "stability": round(health.fps_stability, 1),
            },
            "latency": {
                "avg_ms": round(health.avg_latency_ms, 1),
                "max_ms": round(health.max_latency_ms, 1),
                "spikes": health.latency_spikes,
            },
            "quality": {
                "resolution_match": health.resolution_match,
                "bitrate_adequate": health.bitrate_adequate,
                "frame_drops": health.total_frame_drops,
                "artifacts": health.artifact_count,
            },
            "connection": {
                "reconnects": health.reconnect_count,
                "last_error": health.last_error,
                "last_frame_ago": (
                    round(now - health.last_frame_time, 2)
                    if health.last_frame_time else None
                ),
            },
            "status_color": health.get_status_color(),
        }
    
    def get_all_health(self) -> Dict[str, Any]:
        """Get health for all feeds"""
        return {
            source_id: self.get_feed_health(source_id)
            for source_id in self.feeds
        }
    
    def get_unhealthy_feeds(self) -> List[str]:
        """Get feeds that need attention"""
        return [
            source_id for source_id, health in self.feeds.items()
            if health.status in [HealthStatus.POOR, HealthStatus.CRITICAL, HealthStatus.OFFLINE]
        ]
    
    def get_recent_alerts(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Get recent health alerts"""
        return list(self.alerts)[-limit:] if limit > 0 else []
    
    def get_stats(self) -> Dict[str, Any]:
        """Get feed health monitor statistics"""
        self.update_all()
        
        feeds = list(self.feeds.values())
        
        return {
            "total_feeds": len(feeds),
            "healthy": len([f for f in feeds if f.status in [HealthStatus.EXCELLENT, HealthStatus.GOOD]]),
            "unhealthy": len([f for f in feeds if f.status in [HealthStatus.POOR, HealthStatus.CRITICAL]]),
            "offline": len([f for f in feeds if f.status == HealthStatus.OFFLINE]),
            "average_health": round(
                sum(f.health_score for f in feeds) / max(1, len(feeds)), 1
            ),
            "feeds": self.get_all_health(),
            "alerts": self.get_recent_alerts(5),
        }
    
    def reset(self) -> None:
        """Reset feed health monitor"""
        self.feeds.clear()
        self.frame_times.clear()
        self.alerts.clear()
        self._log.info("Feed health monitor reset")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# PHASE 25 (W2): PER-FEED MONITOR HEALTH
#
# The multi-feed cheap-reader monitor (app/vision/multi_feed_monitor.py)
# needs a small, honest state per OBSERVER FEED — deliberately separate
# from the FPS/latency scoring above (which describes the FrameGrabber's
# capture quality). A monitor feed is in exactly one of these states:
#
#   ok            fresh, CHANGING frames are arriving and the last
#                 sample completed without error
#   stale_frames  frames (or frame deliveries) keep arriving but the
#                 frame CONTENT has not changed for stale_after_s —
#                 a frozen game screen / wedged capture repeating the
#                 same frame. Reported, never disguised as "ok".
#   no_signal     no frame at all (provider returned None / never
#                 delivered) for no_signal_after_s, or never yet
#   error         the most recent sample raised (provider or reader)
#                 and no successful sample has happened since
#   stopped       the monitor for this feed is not running
#
# States are COMPUTED from recorded facts at read time (timestamps +
# content signatures), so a feed that silently dies flips state on the
# next status read without needing a watchdog write.
#
# Phase 41 (L-1): stale_frames / no_signal is no longer surfacing-only.
# The scheduler throttles such a feed to a slow recheck cadence (see
# ``should_throttle``) so a frozen feed stops consuming sampler cycles
# — and stops feeding events to the director — while recovery is
# still detected on the recheck. Scheduling throttle and stale-content
# suppression are SEPARATE predicates: ``should_throttle`` exempts an
# erroring feed (sample it every turn so the error/recovery surfaces),
# but ``should_suppress_stale`` does not — a transient provider error
# must never re-open emission from frozen pixels. Skipped turns and
# suppressed probe samples are counted here (``frozen_skips`` /
# ``frozen_suppressed_samples``), never silent.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class MonitorFeedState(str, Enum):
    """Health state of one feed's cheap-reader monitor (Phase 25)."""

    OK = "ok"
    STALE_FRAMES = "stale_frames"
    NO_SIGNAL = "no_signal"
    ERROR = "error"
    STOPPED = "stopped"


@dataclass
class MonitorFeedHealth:
    """Recorded facts for one monitored feed (state is derived)."""

    source_id: str
    observer_slot: Optional[int] = None
    running: bool = False
    samples: int = 0
    samples_ok: int = 0
    frames_seen: int = 0
    no_frame_samples: int = 0
    errors: int = 0
    consecutive_errors: int = 0
    reader_errors: int = 0
    events_emitted: int = 0
    duplicates_suppressed: int = 0
    # Phase 41 (L-1) frozen/no-signal throttling counters: scheduler
    # turns skipped outright, and recheck probe samples that found
    # the feed still frozen/silent and therefore ran no readers and
    # emitted nothing.
    frozen_skips: int = 0
    frozen_suppressed_samples: int = 0
    # Outcome of the most recent completed sample, so a throttled
    # frozen feed (probes deliver the same frame, then the scheduler
    # deliberately does not sample for a while) is not mislabelled
    # no_signal merely because the last probe ages past the
    # no-signal window between rechecks.
    last_sample_had_frame: bool = False
    first_sample_at: float = 0.0
    last_sample_at: float = 0.0
    last_frame_at: float = 0.0        # last time ANY frame was delivered
    last_fresh_at: float = 0.0        # last time frame CONTENT changed
    last_success_at: float = 0.0      # last error-free sample
    last_error_at: float = 0.0
    last_error: str = ""
    last_signature: str = ""
    last_sample_ms: float = 0.0


class MultiFeedHealthTracker:
    """Per-feed monitor health for the Phase 25 multi-feed monitor.

    Thread-affinity: the monitor service records from its scheduler
    (event-loop thread bookkeeping in to_thread workers is serialised
    by the service's per-feed locks); this tracker itself keeps plain
    dict state and is not internally locked.
    """

    def __init__(
        self,
        stale_after_s: float = 6.0,
        no_signal_after_s: float = 6.0,
    ) -> None:
        self.stale_after_s = max(0.5, float(stale_after_s))
        self.no_signal_after_s = max(0.5, float(no_signal_after_s))
        self.feeds: Dict[str, MonitorFeedHealth] = {}
        self._log = logger.bind(component="multi_feed_health")

    # ── registration ─────────────────────────────────────────────

    def register_feed(
        self, source_id: str, observer_slot: Optional[int] = None
    ) -> MonitorFeedHealth:
        health = self.feeds.get(source_id)
        if health is None:
            health = MonitorFeedHealth(
                source_id=source_id, observer_slot=observer_slot
            )
            self.feeds[source_id] = health
        elif observer_slot is not None:
            health.observer_slot = observer_slot
        return health

    def unregister_feed(self, source_id: str) -> bool:
        return self.feeds.pop(source_id, None) is not None

    def set_running(self, source_id: str, running: bool) -> None:
        health = self.feeds.get(source_id)
        if health is not None:
            health.running = running

    # ── recording ────────────────────────────────────────────────

    def record_sample_start(self, source_id: str, now: float) -> None:
        health = self.feeds.get(source_id)
        if health is None:
            return
        health.samples += 1
        if health.first_sample_at <= 0:
            health.first_sample_at = now
        health.last_sample_at = now

    def record_frame(
        self, source_id: str, signature: str, now: float
    ) -> bool:
        """Record a delivered frame. Returns True when content is FRESH
        (signature differs from the previous frame's)."""
        health = self.feeds.get(source_id)
        if health is None:
            return False
        health.frames_seen += 1
        health.last_frame_at = now
        health.last_sample_had_frame = True
        fresh = signature != health.last_signature
        if fresh:
            health.last_signature = signature
            health.last_fresh_at = now
        return fresh

    def record_no_frame(self, source_id: str, now: float) -> None:
        health = self.feeds.get(source_id)
        if health is None:
            return
        health.no_frame_samples += 1
        health.last_sample_had_frame = False
        # A no-frame sample that completes without raising is still a
        # completed sample: it clears a previous transient error state
        # (the feed then reports no_signal, which is the honest state).
        health.last_success_at = now
        health.consecutive_errors = 0

    def record_success(
        self, source_id: str, now: float, sample_ms: float = 0.0
    ) -> None:
        health = self.feeds.get(source_id)
        if health is None:
            return
        health.samples_ok += 1
        health.last_success_at = now
        health.consecutive_errors = 0
        health.last_sample_ms = round(float(sample_ms), 2)

    def record_error(self, source_id: str, error: str, now: float) -> None:
        health = self.feeds.get(source_id)
        if health is None:
            return
        health.errors += 1
        health.consecutive_errors += 1
        health.last_error_at = now
        health.last_error = scrub_db_error_text(error)[:300]

    def record_reader_error(self, source_id: str, error: str, now: float) -> None:
        """A single reader failed inside an otherwise completed sample
        (per-detector isolation): counted + surfaced, but the feed's
        state is driven by record_error only for sample-level failures."""
        health = self.feeds.get(source_id)
        if health is None:
            return
        health.reader_errors += 1
        health.last_error_at = now
        health.last_error = scrub_db_error_text(error)[:300]

    def record_events(self, source_id: str, emitted: int, suppressed: int = 0) -> None:
        health = self.feeds.get(source_id)
        if health is None:
            return
        health.events_emitted += int(emitted)
        health.duplicates_suppressed += int(suppressed)

    def record_frozen_skip(self, source_id: str) -> None:
        """Phase 41 (L-1): one scheduler turn skipped because the
        feed is stale_frames/no_signal and its recheck is not due."""
        health = self.feeds.get(source_id)
        if health is not None:
            health.frozen_skips += 1

    def record_frozen_suppressed(self, source_id: str) -> None:
        """Phase 41 (L-1): a recheck probe sample found the feed
        still frozen/silent, so no readers ran and nothing emitted."""
        health = self.feeds.get(source_id)
        if health is not None:
            health.frozen_suppressed_samples += 1

    # ── state derivation ─────────────────────────────────────────

    def feed_state(
        self, source_id: str, now: Optional[float] = None
    ) -> MonitorFeedState:
        health = self.feeds.get(source_id)
        if health is None or not health.running:
            return MonitorFeedState.STOPPED
        now = time.time() if now is None else now
        # Currently failing: an error more recent than any success.
        if (
            health.consecutive_errors > 0
            and health.last_error_at >= health.last_success_at
            and health.last_error_at > 0
        ):
            return MonitorFeedState.ERROR
        # Never delivered a frame.
        if health.last_frame_at <= 0:
            return MonitorFeedState.NO_SIGNAL
        # Frames arrive but the content is frozen. Phase 41 (L-1):
        # a throttled feed's last probe may age past the no-signal
        # window before its next recheck (probe interval can exceed
        # it at large fleet sizes) — while the last probe DID
        # deliver the frozen frame and probes are recent, the honest
        # label stays stale_frames, not no_signal. The recency bound
        # keeps a feed nobody is sampling any more from claiming
        # stale forever; past it, silence is silence.
        if health.last_fresh_at > 0 and now - health.last_fresh_at > self.stale_after_s:
            if now - health.last_frame_at <= self.no_signal_after_s:
                return MonitorFeedState.STALE_FRAMES
            if (
                health.last_sample_had_frame
                and health.frozen_suppressed_samples > 0
                and now - health.last_sample_at
                <= 4.0 * max(self.stale_after_s, self.no_signal_after_s)
            ):
                return MonitorFeedState.STALE_FRAMES
        if now - health.last_frame_at > self.no_signal_after_s:
            return MonitorFeedState.NO_SIGNAL
        return MonitorFeedState.OK

    def _is_frozen_or_silent(
        self, health: MonitorFeedHealth, now: float
    ) -> bool:
        """Frozen/silent from the recorded facts alone (no error or
        running-flag input). Two guards keep a feed from counting as
        frozen/silent before it has had a fair chance: a
        never-sampled feed never counts, and a feed that has never
        delivered a frame gets ``no_signal_after_s`` from its FIRST
        sample (device still connecting at boot) before it counts."""
        if health.samples <= 0:
            return False
        if health.last_frame_at > 0:
            if now - health.last_frame_at > self.no_signal_after_s:
                return True
            return (
                health.last_fresh_at > 0
                and now - health.last_fresh_at > self.stale_after_s
            )
        # Never delivered a frame: frozen/silent only once the feed
        # has been silent for the full no-signal window since
        # sampling began, not on the first empty sample.
        return (
            health.first_sample_at > 0
            and now - health.first_sample_at >= self.no_signal_after_s
        )

    def should_suppress_stale(
        self, source_id: str, now: Optional[float] = None
    ) -> bool:
        """Phase 41 (L-1) SUPPRESSION predicate: True when the feed's
        content is stale/silent, so a sample that does not deliver
        FRESH content must run no readers and emit nothing.

        This is a safety invariant, deliberately separate from the
        scheduling predicate ``should_throttle``: it applies
        regardless of the feed's error state. A transient
        frame-provider error on a frozen feed must not re-open
        emission from the same frozen pixels on the next sample
        (e.g. confirming a killfeed vote from a frozen screen).
        Only a fresh frame (content signature change) lifts it.
        """
        health = self.feeds.get(source_id)
        if health is None:
            return False
        now = time.time() if now is None else now
        return self._is_frozen_or_silent(health, now)

    def should_throttle(
        self, source_id: str, now: Optional[float] = None
    ) -> bool:
        """Phase 41 (L-1) SCHEDULING predicate: True when this feed
        is frozen/silent and the scheduler should sample it only at
        the slow recheck cadence instead of every round-robin turn.

        Derived from the recorded facts directly (not ``feed_state``)
        so it does not depend on the running flag, which mirrors
        service lifecycle rather than frame content. An erroring
        feed is not throttled here — ``error`` is a distinct,
        already-surfaced state and sampling it every turn surfaces
        recovery promptly (L-1 scheduling scope is
        stale_frames/no_signal only). That exemption is scheduling
        ONLY: suppression of stale content is governed by
        ``should_suppress_stale``, which has no error exemption.
        """
        health = self.feeds.get(source_id)
        if health is None or health.samples <= 0:
            return False
        now = time.time() if now is None else now
        if (
            health.consecutive_errors > 0
            and health.last_error_at >= health.last_success_at
            and health.last_error_at > 0
        ):
            return False
        return self._is_frozen_or_silent(health, now)

    def get_feed_health(
        self, source_id: str, now: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        health = self.feeds.get(source_id)
        if health is None:
            return None
        now = time.time() if now is None else now
        return {
            "source_id": health.source_id,
            "observer_slot": health.observer_slot,
            "state": self.feed_state(source_id, now).value,
            "running": health.running,
            "samples": health.samples,
            "samples_ok": health.samples_ok,
            "frames_seen": health.frames_seen,
            "no_frame_samples": health.no_frame_samples,
            "errors": health.errors,
            "consecutive_errors": health.consecutive_errors,
            "reader_errors": health.reader_errors,
            "events_emitted": health.events_emitted,
            "duplicates_suppressed": health.duplicates_suppressed,
            "frozen_skips": health.frozen_skips,
            "frozen_suppressed_samples": health.frozen_suppressed_samples,
            "throttled": self.should_throttle(source_id, now),
            "last_error": health.last_error or None,
            "last_sample_ago_s": (
                round(now - health.last_sample_at, 2)
                if health.last_sample_at else None
            ),
            "last_frame_ago_s": (
                round(now - health.last_frame_at, 2)
                if health.last_frame_at else None
            ),
            "last_fresh_frame_ago_s": (
                round(now - health.last_fresh_at, 2)
                if health.last_fresh_at else None
            ),
            "last_sample_ms": health.last_sample_ms,
        }

    def get_all_health(
        self, now: Optional[float] = None
    ) -> Dict[str, Dict[str, Any]]:
        return {
            source_id: self.get_feed_health(source_id, now)
            for source_id in self.feeds
        }

    def summary(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if now is None else now
        counts: Dict[str, int] = {}
        for source_id in self.feeds:
            state = self.feed_state(source_id, now).value
            counts[state] = counts.get(state, 0) + 1
        return {"total_feeds": len(self.feeds), "by_state": counts}