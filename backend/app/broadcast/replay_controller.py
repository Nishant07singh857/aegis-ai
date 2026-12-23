# backend/app/broadcast/replay_controller.py
"""
AEGIS AI - Replay Controller

DORMANT (Phase 41 Batch 2): zero production callers — production
replay is app/production/replay_controller.py (wired in
app/production/obs_manager.py). This module is kept importable for
its tests/demo only; do not wire it into production. Deletion is
M-8/M-10 territory, not done here.

Counter semantics (fixed Phase 41 — previously _total_replays and
_completed_replays were never written after __init__, so get_stats()
reported total=0/completed=0 forever while pending grew):
- total_replays: lifetime count of clips triggered (queued),
  counted at trigger time regardless of OBS outcome — unlike
  RecordingManager._total_recordings, which increments only after
  OBS confirms the recording actually started.
- pending_replays: triggered clips not yet successfully executed
  via OBS (includes every clip when obs_client is None, and clips
  whose OBS execution raised).
- completed_replays: bounded history (last _max_completed) of clips
  whose OBS execution finished; a clip moves pending -> completed
  only on successful execution, so total may exceed
  pending + completed once the completed history is trimmed.

Known dormant quirks, documented not fixed (fixing them would mean
building the aspirational queue/export API this module never had):
- No queue drain: pending clips are never played later; with no OBS
  client they stay pending forever.
- trigger_replay while PLAYING logs "queueing" but, given an OBS
  client, executes immediately anyway.
- ReplayState.BUFFERING / EXPORTING are never entered, and
  ReplayClip.excitement_score is never populated.
"""

import asyncio
import time
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field
from enum import Enum
import structlog
from ..db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.broadcast.replay")


class ReplayState(str, Enum):
    IDLE = "idle"
    BUFFERING = "buffering"
    PLAYING = "playing"
    EXPORTING = "exporting"


@dataclass
class ReplayClip:
    """A single replay clip"""
    clip_id: str
    start_timestamp: float
    end_timestamp: float
    source_feed: str          # Which spectator feed
    fight_id: Optional[str] = None
    highlight_type: str = "general"
    slow_motion_factor: float = 1.0
    excitement_score: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)


class ReplayController:
    """
    Dormant instant-replay controller (see module docstring).

    Actually implemented: rolling per-feed frame-timestamp buffer
    (last 30 s), trigger/auto-trigger queueing of ReplayClips, and
    inline OBS scene switch + timed playback when an OBS client is
    given. Multi-angle selection, clutch detection, and export were
    never implemented here.
    """

    def __init__(self, obs_client=None):
        self.obs_client = obs_client
        self.state = ReplayState.IDLE

        # Replay buffer: feed_id -> list of frame timestamps
        self._replay_buffers: Dict[str, List[float]] = {}
        self._buffer_duration_seconds: int = 30  # Keep last 30s per feed

        # Pending and completed replays
        self._pending_replays: List[ReplayClip] = []
        self._completed_replays: List[ReplayClip] = []
        self._max_completed = 50

        # Stats
        self._total_replays = 0
        self._log = logger.bind(component="replay_controller")

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # REPLAY BUFFER
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def record_frame(self, feed_id: str, timestamp: Optional[float] = None) -> None:
        """Record a frame timestamp into the replay buffer"""
        ts = timestamp if timestamp is not None else time.time()
        if feed_id not in self._replay_buffers:
            self._replay_buffers[feed_id] = []

        self._replay_buffers[feed_id].append(ts)

        # Trim old frames
        cutoff = ts - self._buffer_duration_seconds
        self._replay_buffers[feed_id] = [
            t for t in self._replay_buffers[feed_id] if t >= cutoff
        ]

    def get_buffer_duration(self, feed_id: str) -> float:
        """Get how much replay buffer is available for a feed"""
        buf = self._replay_buffers.get(feed_id, [])
        if len(buf) < 2:
            return 0.0
        return buf[-1] - buf[0]

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # REPLAY TRIGGER
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    async def trigger_replay(
        self,
        feed_id: str,
        duration_seconds: float = 8.0,
        slow_motion: float = 0.5,
        fight_id: Optional[str] = None,
        highlight_type: str = "clutch",
    ) -> Optional[str]:
        """
        Trigger an instant replay.

        Args:
            feed_id: Which spectator feed to replay
            duration_seconds: How many seconds of footage to replay
            slow_motion: Replay speed (0.5 = half speed)
            fight_id: Related fight ID
            highlight_type: Type of highlight

        Returns:
            clip_id if successful, None otherwise
        """
        if self.state == ReplayState.PLAYING:
            self._log.info("Replay already playing, queueing")
            # Queue it
        
        clip_id = f"replay_{int(time.time()*1000)}"

        duration_seconds = max(0.0, duration_seconds)
        # slow_motion<=0 would divide-by-zero in playback timing.
        slow_motion = slow_motion if slow_motion and slow_motion > 0 else 1.0
        clip = ReplayClip(
            clip_id=clip_id,
            start_timestamp=time.time() - duration_seconds,
            end_timestamp=time.time(),
            source_feed=feed_id,
            fight_id=fight_id,
            highlight_type=highlight_type,
            slow_motion_factor=slow_motion,
        )

        self._pending_replays.append(clip)
        # Lifetime triggered count (see module docstring). Counted at
        # queue time, before OBS execution, so total >= pending holds
        # even with no OBS client or a failed execution.
        self._total_replays += 1
        self._log.info(
            "Replay triggered",
            clip_id=clip_id,
            feed=feed_id,
            duration=duration_seconds,
            slow_mo=slow_motion,
        )

        # Execute replay via OBS if available
        if self.obs_client:
            await self._execute_obs_replay(clip)

        return clip_id

    async def _execute_obs_replay(self, clip: ReplayClip) -> None:
        """Execute replay through OBS WebSocket"""
        try:
            self.state = ReplayState.PLAYING

            # Switch to replay scene
            if hasattr(self.obs_client, 'set_current_scene'):
                await self.obs_client.set_current_scene("Replay_Scene")

            # Play for calculated duration
            play_duration = (
                (clip.end_timestamp - clip.start_timestamp) / clip.slow_motion_factor
            )
            await asyncio.sleep(min(play_duration, 15.0))  # Cap at 15s

            # Successful execution: move pending -> completed, keeping
            # only the last _max_completed clips as history. On the
            # exception path below the clip stays pending instead.
            if clip in self._pending_replays:
                self._pending_replays.remove(clip)
            self._completed_replays.append(clip)
            while len(self._completed_replays) > self._max_completed:
                self._completed_replays.pop(0)

            self.state = ReplayState.IDLE
            self._log.info("Replay complete", clip_id=clip.clip_id)

        except asyncio.CancelledError:
            self.state = ReplayState.IDLE
            raise
        except Exception as e:
            self._log.error(f"OBS replay error: {scrub_db_error_text(e)}")
            self.state = ReplayState.IDLE

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # AUTO REPLAY DETECTION
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    async def auto_replay_if_worthy(
        self,
        fight_score: float,
        feed_id: str,
        fight_id: Optional[str] = None,
    ) -> bool:
        """
        Automatically trigger replay if the fight is worthy.

        Args:
            fight_score: 0-100 excitement score
            feed_id: Which feed
            fight_id: Fight identifier

        Returns:
            True if replay was triggered
        """
        if fight_score >= 80:
            clip_id = await self.trigger_replay(
                feed_id=feed_id,
                duration_seconds=10.0,
                slow_motion=0.4,
                fight_id=fight_id,
                highlight_type="clutch" if fight_score >= 90 else "squad_wipe",
            )
            return clip_id is not None

        return False

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # STATUS / STATS
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def get_stats(self) -> Dict[str, Any]:
        """Get replay controller statistics"""
        return {
            "state": self.state.value,
            "total_replays": self._total_replays,
            "pending_replays": len(self._pending_replays),
            "completed_replays": len(self._completed_replays),
            "buffer_feeds": len(self._replay_buffers),
            "buffer_durations": {
                feed_id: round(self.get_buffer_duration(feed_id), 1)
                for feed_id in self._replay_buffers
            },
        }
