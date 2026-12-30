# backend/app/vision/capture/multi_device.py
"""
AEGIS AI - Multi-Device Capture Manager (Phase 17, W4).

Manages up to 16 observer phones feeding the director: one ADB device
(or scrcpy instance) per observer slot 1-16, each slot bound to the team
assigned in the observer-slot mapping (Phase 12 / Phase 16 DB rows --
labels are READ FROM THE DATABASE, never hardcoded).

This module does NOT reimplement capture: every frame flows through the
Phase 14 ``FrameGrabber`` (``adb_poll`` or ``scrcpy`` backend) and device
discovery goes through the Phase 14 ``ADBController``. This manager adds:

  * deterministic slot <-> device (ADB serial) mapping,
  * per-slot feed status: connected / disconnected / reconnecting / no_feed,
  * supervisor loop with auto-reconnect using the same capped-exponential
    backoff formula as Phase 14 (``FrameGrabber._next_backoff``),
  * team labels pulled from ``ObserverMappingService`` (DB),
  * director "on air" selection, broadcast over the WS fan-out via the
    same listener pattern ``director_service`` uses
    (``app/main.py`` wires ``ConnectionManager.broadcast``),
  * JPEG thumbnails of the latest frame per slot for the director view.

Coordination note (W2): the video layer should NOT talk to the grabber
directly. Read ``GET /api/v1/video/status`` and subscribe to the WS
events ``video.feeds`` / ``video.on_air`` documented below.

Honesty note: nothing here can be tested against 16 real phones in this
VM. The unit tests exercise this manager against a FAKE adb binary
(canned ``devices -l`` + generated PNG screenshots), which is stated
plainly in the test file and in docs/OBSERVER_SETUP.md.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import structlog

from .adb_controller import ADBController
from .config import CaptureConfig, CaptureTier, load_capture_config
from .frame_grabber import (
    FrameGrabber,
    FrameSource,
    SourceState,
    StreamConfig,
)
from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.vision.multi_device")

# ────────────────────────────────────────────────────────────────
# Constants
# ────────────────────────────────────────────────────────────────

MAX_OBSERVER_SLOTS = 16
"""A tournament runs exactly 16 observer slots (Phase 12 contract)."""

BACKUP_POOL_SIZE = 2
"""Phase 22 (W3, M1): spare devices held ready for auto-failover.

The PRD's 8-device backup fleet is out of scope for the 1-PC product;
1–2 spares cover the realistic failure (one phone dies mid-match).
Devices discovered beyond the 16 slots fill this pool first."""

FAILOVER_MISS_THRESHOLD = 3
"""Consecutive supervisor ADB misses before a slot fails over to a
spare. At the default 10 s supervisor interval that is ~30 s of a
genuinely missing device — a cable bump (1–2 misses) never triggers
a failover."""

DEFAULT_SUPERVISOR_INTERVAL_S = 10.0
"""How often the supervisor re-discovers devices and refreshes labels."""

DEFAULT_THUMBNAIL_WIDTH = 320
"""Thumbnail width in px for the director wall (16-up view)."""

DEFAULT_DISCOVERY_CACHE_TTL_S = 5.0
"""How long ``adb devices`` results are cached for status reads.

Full ADB discovery costs ~3 getprop subprocesses per device (48 for 16
phones); the director wall polls GET /video/status every ~2s, so status
reads reuse the last discovery for a few seconds instead of hammering
ADB. ``discover_and_map()`` always refreshes the cache immediately.
"""

#: Async listener signature, same as DirectorService.BroadcastListener.
BroadcastListener = Callable[[Dict[str, Any]], Awaitable[None]]

#: Async callable returning {slot_number: (team_id, team_name)}.
#: Wired to ObserverMappingService (DB) by the video router; defaults to
#: empty so slots are honestly reported as "Unassigned" without a DB.
LabelProvider = Callable[[], Awaitable[Dict[int, Tuple[Optional[str], Optional[str]]]]]

#: WS message types this manager broadcasts to its listeners.
WS_FEEDS_TYPE = "video.feeds"
WS_ON_AIR_TYPE = "video.on_air"


# ────────────────────────────────────────────────────────────────
# Status
# ────────────────────────────────────────────────────────────────

class FeedStatus(str, Enum):
    """Per-slot feed status exposed by GET /video/status."""

    CONNECTED = "connected"        # ADB device present, frames flowing
    DISCONNECTED = "disconnected"  # no device assigned, or ADB lost the serial
    RECONNECTING = "reconnecting"  # device seen but capture is (re)connecting
    NO_FEED = "no_feed"            # device present but no frames arriving


def _map_source_state(
    source_state: Optional[SourceState], device_seen: bool, assigned: bool
) -> FeedStatus:
    """Translate Phase 14 grabber state + ADB discovery into FeedStatus."""
    if not assigned:
        return FeedStatus.DISCONNECTED
    if not device_seen:
        return FeedStatus.DISCONNECTED
    if source_state == SourceState.LIVE:
        return FeedStatus.CONNECTED
    if source_state == SourceState.NO_FEED:
        return FeedStatus.NO_FEED
    # CONNECTING / STOPPED / RECONNECTING / None -> trying (again)
    return FeedStatus.RECONNECTING


def _next_backoff(backoff: float) -> float:
    """Exponential backoff capped at 60s (bounded retry rate).

    Same formula as ``FrameGrabber._next_backoff``; non-finite or
    non-positive seeds are sanitised so backoff can never become
    NaN/inf and park (or hammer) the supervisor.
    """
    import math

    try:
        value = float(backoff)
    except (TypeError, ValueError):
        value = 1.0
    if math.isnan(value) or value <= 0:
        value = 1.0
    value = min(60.0, value)
    return min(60.0, value * 1.5 if value >= 1.0 else value + 1.0)


#: Grabber polling cap for the adb_poll backend. `adb exec-out
#: screencap` cannot sustain 60fps (or 15) per phone; pacing faster
#: only hammers the shared adb server across 16 devices. scrcpy
#: sources poll at their tier fps (program 60 / analysis 15).
ADB_POLL_TARGET_FPS = 10


# ────────────────────────────────────────────────────────────────
# Data
# ────────────────────────────────────────────────────────────────

@dataclass
class SlotFeed:
    """One observer slot's capture assignment."""

    slot_number: int  # 1..16
    serial: str = ""  # ADB serial; "" = no device assigned to this slot
    device_name: str = ""
    model: str = ""
    connection_type: str = ""  # "usb" | "tcpip" (from ADBController)
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    # Phase 46 capture tier for this slot: "program" only while the
    # slot is on air, "analysis" otherwise.
    capture_tier: str = CaptureTier.ANALYSIS.value
    # Backoff state for the supervisor when the device disappears from ADB.
    backoff_s: float = 1.0
    next_check_at: float = 0.0
    consecutive_misses: int = 0

    @property
    def source_id(self) -> str:
        return f"aegis-observer-slot-{self.slot_number:02d}"

    @property
    def display_label(self) -> str:
        """Director-wall label: 'Slot 3 — TeamName' (never hardcoded)."""
        team = self.team_name or "Unassigned"
        return f"Slot {self.slot_number} — {team}"


# ────────────────────────────────────────────────────────────────
# Manager
# ────────────────────────────────────────────────────────────────

class MultiDeviceCaptureManager:
    """Capture manager for the 16 observer feeds.

    One shared :class:`FrameGrabber` holds 16 ``ADB_DEVICE`` sources
    (``source_id = aegis-observer-slot-NN``); one :class:`ADBController`
    handles discovery. The supervisor loop keeps the slot <-> device map
    in sync with ``adb devices`` and refreshes team labels from the DB.
    """

    def __init__(
        self,
        adb_path: Optional[str] = None,
        capture_backend: Optional[str] = None,
        max_slots: int = MAX_OBSERVER_SLOTS,
        supervisor_interval_s: float = DEFAULT_SUPERVISOR_INTERVAL_S,
        thumbnail_width: int = DEFAULT_THUMBNAIL_WIDTH,
        discovery_cache_ttl_s: float = DEFAULT_DISCOVERY_CACHE_TTL_S,
        label_provider: Optional[LabelProvider] = None,
        adb_controller: Optional[ADBController] = None,
        frame_grabber: Optional[FrameGrabber] = None,
        capture_config: Optional[CaptureConfig] = None,
    ) -> None:
        # Phase 46: tier profiles / turn-screen-off / backend come
        # from CaptureConfig (env-overridable) unless explicitly
        # passed. Defaults are unchanged with no env set:
        # adb_poll backend, "adb" path, program 1920/60, analysis
        # 960/15.
        self.capture_config = capture_config or load_capture_config()
        self.adb_path = adb_path or self.capture_config.adb_path
        backend = (capture_backend or self.capture_config.backend
                   or "adb_poll").strip().lower()
        if backend not in ("adb_poll", "scrcpy"):
            logger.warning(
                "invalid capture backend %r; falling back to 'adb_poll'",
                backend)
            backend = "adb_poll"
        self.capture_backend = backend
        self.max_slots = max_slots
        self.supervisor_interval_s = supervisor_interval_s
        self.thumbnail_width = thumbnail_width
        self.discovery_cache_ttl_s = discovery_cache_ttl_s
        self._seen_cache: Tuple[float, frozenset] = (0.0, frozenset())
        self._label_provider: LabelProvider = (
            label_provider or self._empty_label_provider
        )
        # Dependency injection seams exist for tests (fake adb binary +
        # canned label provider). Production passes nothing.
        self._adb = adb_controller or ADBController(adb_path=self.adb_path)
        self._grabber = frame_grabber or FrameGrabber()

        self._slots: Dict[int, SlotFeed] = {
            n: SlotFeed(slot_number=n) for n in range(1, max_slots + 1)
        }
        # Phase 22 (W3, M1): backup device pool (serials, in the order
        # they were discovered) + an audit trail of failovers.
        self._backup_serials: List[str] = []
        self._backup_info: Dict[str, Any] = {}
        self.failover_events: List[Dict[str, Any]] = []
        self._on_air_slot: Optional[int] = None
        self._listeners: List[BroadcastListener] = []
        self._lock = asyncio.Lock()
        # Phase 46 QA: serialises whole on-air transitions
        # (demote -> promote -> restart -> broadcast). _lock alone
        # only covered the payload snapshot, so two concurrent
        # set_on_air calls interleaved restarts and could leave
        # both slots at program tier. Separate from _lock so status
        # reads are not blocked for a restart's duration. Lock
        # order: _on_air_lock before _lock, never the reverse.
        self._on_air_lock = asyncio.Lock()
        self._running = False
        self._supervisor_task: Optional[asyncio.Task] = None
        self._log = logger.bind(component="multi_device_capture")

    # ── listeners (same pattern as DirectorService) ──────────────

    def add_listener(self, listener: BroadcastListener) -> None:
        """Register an async callback for video.feeds / video.on_air."""
        if listener not in self._listeners:
            self._listeners.append(listener)

    def remove_listener(self, listener: BroadcastListener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    async def _broadcast(self, message: Dict[str, Any]) -> None:
        for listener in list(self._listeners):
            try:
                await listener(message)
            except Exception as exc:  # a dead listener must not kill capture
                self._log.warning(f"broadcast listener failed: {scrub_db_error_text(exc)}")

    @staticmethod
    def _utcnow_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    async def _empty_label_provider() -> Dict[int, Tuple[Optional[str], Optional[str]]]:
        return {}

    # ── lifecycle ────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return self._running

    async def start(self) -> Dict[str, Any]:
        """Discover devices, map them to slots, start capture + supervisor.

        Idempotent: calling twice keeps existing capture running.
        """
        if self._running:
            self._log.info("capture already running")
            return await self.get_status()

        self._log.info(
            "starting multi-device capture",
            backend=self.capture_backend,
            slots=self.max_slots,
        )
        await self.discover_and_map()
        await self.refresh_labels()
        self._running = True
        self._supervisor_task = asyncio.create_task(self._supervisor_loop())
        await self._broadcast_feeds(reason="capture_started")
        return await self.get_status()

    async def stop(self) -> None:
        """Stop the supervisor and every capture source."""
        self._running = False
        if self._supervisor_task:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass
            self._supervisor_task = None
        await self._grabber.stop_all()
        self._log.info("multi-device capture stopped")

    # ── discovery & mapping ──────────────────────────────────────

    async def discover_and_map(self) -> Dict[str, Any]:
        """Reconcile slots with ``adb devices``.

        * New serials are assigned to the lowest free slot (stable: existing
          assignments are never shuffled).
        * Serials that vanished keep their slot reserved (cable bump) but
          report DISCONNECTED with a capped-exponential backoff before the
          supervisor stops probing them every tick.
        * A capture source is created + started for every newly mapped slot.
        """
        devices = await self._discover_devices()
        seen_serials = {d.serial for d in devices}
        self._seen_cache = (time.time(), frozenset(seen_serials))
        now = time.time()

        async with self._lock:
            # 1. Mark misses / recoveries for already-mapped slots.
            for slot in self._slots.values():
                if not slot.serial:
                    continue
                if slot.serial in seen_serials:
                    if slot.consecutive_misses:
                        self._log.info(
                            f"slot {slot.slot_number}: device {slot.serial} "
                            "reappeared on ADB"
                        )
                    slot.consecutive_misses = 0
                    slot.backoff_s = 1.0
                    slot.next_check_at = 0.0
                else:
                    slot.consecutive_misses += 1
                    slot.backoff_s = _next_backoff(slot.backoff_s)
                    slot.next_check_at = now + slot.backoff_s
                    self._log.warning(
                        f"slot {slot.slot_number}: device {slot.serial} missing "
                        f"from ADB (miss {slot.consecutive_misses}), next "
                        f"probe in {slot.backoff_s:.0f}s"
                    )

            # 2. Map brand-new serials to free slots, lowest slot first.
            #    Serials beyond the 16 slots fill the BACKUP POOL
            #    (Phase 22): they are spares, not a 17th team feed.
            assigned = {s.serial for s in self._slots.values() if s.serial}
            free_slots = sorted(
                n for n, s in self._slots.items() if not s.serial
            )
            newly_mapped: List[Dict[str, Any]] = []
            for device in sorted(devices, key=lambda d: d.serial):
                if device.serial in assigned or device.serial in self._backup_serials:
                    continue
                if not free_slots:
                    if len(self._backup_serials) < BACKUP_POOL_SIZE:
                        self._backup_serials.append(device.serial)
                        self._backup_info[device.serial] = device
                        self._log.info(
                            f"backup pool <- device {device.serial} "
                            f"({len(self._backup_serials)}/{BACKUP_POOL_SIZE})"
                        )
                    else:
                        self._log.warning(
                            f"no free observer slot and backup pool full "
                            f"for device {device.serial}"
                        )
                    continue
                slot_no = free_slots.pop(0)
                slot = self._slots[slot_no]
                slot.serial = device.serial
                slot.device_name = device.model or device.serial
                slot.model = device.model
                slot.connection_type = getattr(device, "connection_type", "")
                slot.consecutive_misses = 0
                slot.backoff_s = 1.0
                slot.next_check_at = 0.0
                newly_mapped.append(
                    {"slot_number": slot_no, "serial": device.serial}
                )
                self._log.info(
                    f"slot {slot_no} <- device {device.serial}",
                    model=device.model,
                )

            # 3. Auto-failover (Phase 22): a slot whose device has been
            #    missing for FAILOVER_MISS_THRESHOLD consecutive probes
            #    takes a live spare from the backup pool.
            failover_slots: List[int] = []
            for slot in self._slots.values():
                if (
                    slot.serial
                    and slot.serial not in seen_serials
                    and slot.consecutive_misses >= FAILOVER_MISS_THRESHOLD
                    and self._backup_serials
                ):
                    spare = next(
                        (s for s in self._backup_serials if s in seen_serials),
                        None,
                    )
                    if spare is None:
                        break
                    self._backup_serials.remove(spare)
                    device = self._backup_info.pop(spare, None)
                    old_serial = slot.serial
                    slot.serial = spare
                    slot.device_name = (
                        getattr(device, "model", "") or spare if device else spare
                    )
                    slot.model = getattr(device, "model", "") if device else ""
                    slot.connection_type = (
                        getattr(device, "connection_type", "") if device else ""
                    )
                    slot.consecutive_misses = 0
                    slot.backoff_s = 1.0
                    slot.next_check_at = 0.0
                    event = {
                        "slot_number": slot.slot_number,
                        "team_id": slot.team_id,
                        "from_serial": old_serial,
                        "to_serial": spare,
                        "reason": "slot_failure_auto_failover",
                        "at": self._utcnow_iso(),
                    }
                    self.failover_events.append(event)
                    failover_slots.append(slot.slot_number)
                    self._log.warning(
                        f"slot {slot.slot_number}: FAILOVER {old_serial} -> {spare}",
                        team_id=slot.team_id,
                    )

        # 4. Ensure a capture source exists + runs for every mapped
        #    slot whose device is present (outside the lock). Phase
        #    46 watchdog: this used to run only for newly mapped
        #    slots, so a source that existed but whose capture task
        #    had died -- or whose config had drifted (stale serial /
        #    tier) -- was never restarted by the supervisor.
        for slot in list(self._slots.values()):
            if not slot.serial or slot.serial not in seen_serials:
                continue
            if slot.slot_number in failover_slots:
                continue  # handled below (source swap)
            drifted = self._ensure_source(slot)
            if drifted and self._source_running(slot):
                await self._restart_source(slot)
            elif not self._source_running(slot):
                ok = await self._grabber.start_capture(slot.source_id)
                if not ok:
                    self._log.error(
                        f"failed to start capture for {slot.source_id}")

        # 5. Failover slots: swap the grabber source to the spare device.
        for slot_no in failover_slots:
            slot = self._slots[slot_no]
            await self._grabber.stop_capture(slot.source_id)
            self._grabber.remove_source(slot.source_id)
            self._ensure_source(slot)
            ok = await self._grabber.start_capture(slot.source_id)
            if not ok:
                self._log.error(f"failover capture failed for {slot.source_id}")
        if failover_slots:
            await self._broadcast_feeds(reason="failover")

        return {
            "devices_seen": len(seen_serials),
            "slots_mapped": sum(1 for s in self._slots.values() if s.serial),
            "newly_mapped": newly_mapped,
            "backup_pool": list(self._backup_serials),
            "failovers": failover_slots,
        }

    async def _discover_devices(self) -> List[Any]:
        """ADB discovery via the Phase 14 controller (async)."""
        return await self._adb.discover_devices()

    async def _seen_serials(self) -> frozenset:
        """Serials currently on the ADB bus, cached for a few seconds.

        Status reads (director wall polling) must not pay for 48 getprop
        subprocesses on every call; ``discover_and_map()`` bypasses the
        cache and refreshes it.
        """
        now = time.time()
        cached_at, serials = self._seen_cache
        if now - cached_at < self.discovery_cache_ttl_s:
            return serials
        devices = await self._discover_devices()
        serials = frozenset(d.serial for d in devices)
        self._seen_cache = (now, serials)
        return serials

    # ── capture tiers (Phase 46) ─────────────────────────────────

    def _desired_tier(self, slot: SlotFeed) -> CaptureTier:
        """Program tier only for the on-air slot; analysis for all else."""
        if self._on_air_slot == slot.slot_number:
            return CaptureTier.PROGRAM
        return CaptureTier.ANALYSIS

    def _target_fps_for(self, tier: CaptureTier) -> int:
        profile = self.capture_config.tier_profile(tier)
        if self.capture_backend == "scrcpy":
            return profile.max_fps
        return ADB_POLL_TARGET_FPS

    def _apply_tier(self, slot: SlotFeed, tier: CaptureTier) -> bool:
        """Point the slot (and its grabber config, if any) at ``tier``.

        Returns True when the effective config changed, meaning a
        running scrcpy source must restart to pick it up (scrcpy
        parameters are fixed at process launch).
        """
        profile = self.capture_config.tier_profile(tier)
        changed = slot.capture_tier != tier.value
        slot.capture_tier = tier.value
        config = self._grabber.captures.get(slot.source_id)
        if config is not None:
            before = config.effective_tier()
            config.apply_tier_profile(profile)
            config.target_fps = self._target_fps_for(tier)
            config.capture_backend = self.capture_backend
            config.scrcpy_path = self.capture_config.scrcpy_path
            changed = changed or before != config.effective_tier()
            # Health scoring must expect the new tier's rate, not
            # the rate the source was first registered with.
            health = getattr(self._grabber, "health", None)
            if health is not None:
                health.register_feed(
                    slot.source_id, expected_fps=float(config.target_fps))
        return changed

    def _source_running(self, slot: SlotFeed) -> bool:
        tasks = getattr(self._grabber, "capture_tasks", None)
        if tasks is None:
            return False  # fake grabber: start_capture is the probe
        task = tasks.get(slot.source_id)
        return task is not None and not task.done()

    async def _restart_source(self, slot: SlotFeed) -> None:
        """Restart a slot's capture so new tier/serial params apply."""
        if slot.source_id not in self._grabber.captures:
            return
        await self._grabber.stop_capture(slot.source_id)
        ok = await self._grabber.start_capture(slot.source_id)
        if not ok:
            self._log.error(f"failed to restart capture for {slot.source_id}")

    def _ensure_source(self, slot: SlotFeed) -> bool:
        """Register/refresh the slot's source with the grabber.

        Returns True when an existing source's config drifted
        (serial/tier/backend) and a restart is required. Before
        Phase 46 this returned early for existing sources, so a
        stale serial or the silent 960/15 default could never be
        corrected, and every slot -- including on-air program --
        ran the analysis defaults with reconnect_attempts=10**9
        (dead handles were never recycled).
        """
        tier = self._desired_tier(slot)
        existing = self._grabber.captures.get(slot.source_id)
        if existing is not None:
            drifted = (
                existing.device_id != slot.serial
                or existing.capture_backend != self.capture_backend
            )
            existing.device_id = slot.serial
            existing.team_id = slot.team_id or ""
            existing.adb_path = self.adb_path
            return self._apply_tier(slot, tier) or drifted
        profile = self.capture_config.tier_profile(tier)
        slot.capture_tier = tier.value
        config = StreamConfig(
            source_id=slot.source_id,
            source_type=FrameSource.ADB_DEVICE,
            device_id=slot.serial,
            team_id=slot.team_id or "",
            capture_backend=self.capture_backend,
            adb_path=self.adb_path,
            scrcpy_path=self.capture_config.scrcpy_path,
            target_fps=self._target_fps_for(tier),
            # Bounded miss threshold + feed-timeout watchdog in the
            # grabber recycle dead handles; retries continue forever
            # at capped (60s) backoff. 10**9 disabled recycling.
            reconnect_attempts=5,
            reconnect_delay=2.0,
            feed_timeout_s=8.0,
        )
        config.apply_tier_profile(profile)
        self._grabber.add_source(config)
        return False

    # ── labels (DB, never hardcoded) ─────────────────────────────

    async def refresh_labels(self) -> Dict[int, str]:
        """Pull slot -> team labels from the DB via the label provider."""
        try:
            labels = await self._label_provider()
        except Exception as exc:
            self._log.error(f"label provider failed: {scrub_db_error_text(exc)}")
            return {}
        updated: Dict[int, str] = {}
        async with self._lock:
            for slot_no, (team_id, team_name) in labels.items():
                slot = self._slots.get(slot_no)
                if slot is None:
                    continue
                slot.team_id = team_id
                slot.team_name = team_name
                config = self._grabber.captures.get(slot.source_id)
                if config is not None:
                    config.team_id = team_id or ""
                updated[slot_no] = slot.display_label
        return updated

    # ── on-air selection (drives W2's video layer) ───────────────

    async def set_on_air(
        self, slot_number: int, set_by: str = "director"
    ) -> Dict[str, Any]:
        """Director picks which observer slot is on air.

        Any slot 1..16 may be selected (a disconnected slot can be
        pre-armed); the response always includes the slot's current feed
        status so the director UI can warn honestly. Broadcasts
        ``video.on_air`` to all listeners (WS fan-out via main.py wiring).
        """
        if not 1 <= slot_number <= self.max_slots:
            raise ValueError(
                f"slot_number must be 1..{self.max_slots}, got {slot_number}"
            )
        async with self._on_air_lock:
            async with self._lock:
                previous = self._on_air_slot
                self._on_air_slot = slot_number
                slot = self._slots[slot_number]
                payload = {
                    "slot_number": slot_number,
                    "team_id": slot.team_id,
                    "team_name": slot.team_name,
                    "label": slot.display_label,
                    "feed_status": self._slot_status_locked(slot, set(self._seen_cache[1])).value,
                    "set_by": set_by,
                    "at": self._utcnow_iso(),
                    # Phase 46: effective program tier, verifiable.
                    "capture_tier": CaptureTier.PROGRAM.value,
                    "tier_profile": self.capture_config.tier_profile(
                        CaptureTier.PROGRAM).as_dict(),
                    "capture_backend": self.capture_backend,
                }
            # Phase 46: promote the new on-air feed to the program tier
            # and demote the previous one to analysis. Config alone is
            # not enough for a running scrcpy source (params fixed at
            # launch), so a changed, running source restarts. A slot
            # with no source yet picks the tier up in _ensure_source.
            if previous is not None and previous != slot_number:
                prev_slot = self._slots[previous]
                if self._apply_tier(prev_slot, CaptureTier.ANALYSIS) \
                        and self._source_running(prev_slot):
                    await self._restart_source(prev_slot)
            if self._apply_tier(slot, CaptureTier.PROGRAM) \
                    and self._source_running(slot):
                await self._restart_source(slot)
            await self._broadcast({"type": WS_ON_AIR_TYPE, "data": payload})
            self._log.info(
                f"on-air -> slot {slot_number}", label=slot.display_label,
                capture_tier=payload["capture_tier"],
                tier_profile=payload["tier_profile"],
            )
            return payload

    def get_on_air(self) -> Optional[int]:
        return self._on_air_slot

    # ── status & thumbnails ──────────────────────────────────────

    def _slot_status_locked(
        self, slot: SlotFeed, seen_serials: set
    ) -> FeedStatus:
        source_state = self._grabber.get_source_state(slot.source_id)
        return _map_source_state(
            source_state,
            device_seen=bool(slot.serial) and slot.serial in seen_serials,
            assigned=bool(slot.serial),
        )

    async def slot_status(self, slot_number: int) -> Dict[str, Any]:
        """Public per-slot status dict (also used by GET /video/status)."""
        slot = self._slots.get(slot_number)
        if slot is None:
            raise ValueError(f"unknown slot {slot_number}")
        seen = await self._seen_serials()
        status = self._slot_status_locked(slot, seen)
        return self._slot_dict(slot, status)

    async def on_team_eliminated(self, team_id: str) -> Optional[Dict[str, Any]]:
        """Auto role reassignment on team elimination (Phase 22, M1).

        The eliminated team's slot no longer needs a dedicated feed:
        its device returns to the backup pool (ready to fail over onto
        a failed slot) and the slot is freed. Returns the reassignment
        record, or None when the team had no slot. The director's
        POV selector already skips eliminated teams for broadcast;
        this releases the HARDWARE role to match.
        """
        # Serialised with set_on_air: freeing the on-air slot
        # must not interleave with a promotion restart.
        async with self._on_air_lock:
            async with self._lock:
                slot = next(
                    (s for s in self._slots.values() if s.team_id == team_id), None
                )
                if slot is None or not slot.serial:
                    return None
                serial = slot.serial
                record = {
                    "slot_number": slot.slot_number,
                    "team_id": team_id,
                    "serial": serial,
                    "reason": "team_eliminated_device_to_backup_pool",
                    "at": self._utcnow_iso(),
                }
                if len(self._backup_serials) < BACKUP_POOL_SIZE and serial not in self._backup_serials:
                    self._backup_serials.append(serial)
                slot.serial = ""
                slot.team_id = None
                slot.team_name = None
                slot.consecutive_misses = 0
                slot.backoff_s = 1.0
                slot.next_check_at = 0.0
                slot.capture_tier = CaptureTier.ANALYSIS.value
            await self._grabber.stop_capture(slot.source_id)
            self._grabber.remove_source(slot.source_id)
            if self._on_air_slot == slot.slot_number:
                self._on_air_slot = None
            self.failover_events.append(record)
            await self._broadcast_feeds(reason="team_eliminated_reassignment")
            self._log.info(
                f"slot {slot.slot_number}: team {team_id} eliminated — "
                f"device {serial} returned to backup pool"
            )
            return record

    def _slot_dict(self, slot: SlotFeed, status: FeedStatus) -> Dict[str, Any]:
        stats = self._grabber.get_stats().get("sources", {}).get(
            slot.source_id, {}
        )
        health = stats.get("health") or {}
        sync = stats.get("sync") or {}
        # Phase 46: effective tier for this slot. Prefer the live
        # grabber config; fall back to the desired profile when no
        # source exists yet (pre-armed on-air slot).
        config = self._grabber.captures.get(slot.source_id)
        tier_profile = (
            config.effective_tier() if config is not None
            else self.capture_config.tier_profile(
                self._desired_tier(slot)).as_dict()
        )
        return {
            "slot_number": slot.slot_number,
            "team_id": slot.team_id,
            "team_name": slot.team_name,
            "label": slot.display_label,
            "status": status.value,
            "serial": slot.serial or None,
            "model": slot.model or None,
            "connection_type": slot.connection_type or None,
            "on_air": self._on_air_slot == slot.slot_number,
            "thumbnail_url": (
                f"/api/v1/video/thumbnail/{slot.slot_number}"
                if status == FeedStatus.CONNECTED
                else None
            ),
            "fps_target": stats.get("fps_target"),
            "capture_tier": tier_profile["tier"],
            "tier_profile": tier_profile,
            # Honest program-quality claim: only a program-tier
            # scrcpy feed at 1920/60 counts. adb_poll is native-res
            # but screencap-paced (~10fps), never 1080p60.
            "program_quality_met": bool(
                tier_profile["tier"] == CaptureTier.PROGRAM.value
                and tier_profile["meets_1080p60"]
                and self.capture_backend == "scrcpy"
            ),
            "frames_captured": stats.get("frames_captured", 0),
            "last_frame_age_s": stats.get("last_frame_age_s"),
            "last_error": stats.get("last_error") or None,
            "adb_misses": slot.consecutive_misses,
            # Phase 22 (W3, M1): live feed-health score + latency-sync
            # offset for this slot (None until frames have flowed).
            "health_score": health.get("health_score"),
            "health_status": health.get("status"),
            "frame_drops": (health.get("quality") or {}).get("frame_drops"),
            "sync_offset_ms": sync.get("offset_ms"),
            "sync_within_tolerance": sync.get("within_tolerance"),
        }

    async def get_status(self) -> Dict[str, Any]:
        """Full director-wall payload for GET /video/status."""
        seen = await self._seen_serials()
        async with self._lock:
            slots = [
                self._slot_dict(self._slots[n], self._slot_status_locked(self._slots[n], seen))
                for n in range(1, self.max_slots + 1)
            ]
        counts: Dict[str, int] = {}
        for s in slots:
            counts[s["status"]] = counts.get(s["status"], 0) + 1
        return {
            "capture_running": self._running,
            "capture_backend": self.capture_backend,
            "on_air_slot": self._on_air_slot,
            "generated_at": self._utcnow_iso(),
            "counts": counts,
            "slots": slots,
            # Phase 22 (W3, M1): backup pool + latency alignment summary
            # for the whole fleet (the ±500 ms framework surface).
            "backup_pool": {
                "capacity": BACKUP_POOL_SIZE,
                "serials": list(self._backup_serials),
            },
            "recent_failovers": self.failover_events[-5:],
            "latency_sync": self._grabber.sync.alignment_report(),
            # Phase 46: both tier profiles, so the program feed's
            # 1080p60 claim is verifiable from status.
            "tier_summary": self.capture_config.effective_tier_summary(),
        }

    def _live_frame(self, slot: SlotFeed):
        """Latest frame only if it is still live (Phase 46).

        A dropped feed's last frame used to be served indefinitely
        as the program/thumbnail image. Age limit is the source's
        feed_timeout_s (default 8s).
        """
        frame = self._grabber.get_latest_frame(slot.source_id)
        if frame is None or frame.image is None:
            return None
        config = self._grabber.captures.get(slot.source_id)
        max_age = config.feed_timeout_s if config is not None else 8.0
        if time.time() - frame.timestamp > max_age:
            return None
        return frame

    async def thumbnail_jpeg(self, slot_number: int) -> Optional[bytes]:
        """Latest frame for a slot, downscaled, JPEG-encoded.

        Returns None when there is no live frame -- the router answers 404
        (honest "no feed", never a placeholder image).
        """
        slot = self._slots.get(slot_number)
        if slot is None:
            raise ValueError(f"unknown slot {slot_number}")
        frame = self._live_frame(slot)
        if frame is None:
            return None

        def _encode() -> bytes:
            import cv2

            img = frame.image
            h, w = img.shape[:2]
            if w > self.thumbnail_width:
                scale = self.thumbnail_width / w
                img = cv2.resize(
                    img, (self.thumbnail_width, max(1, int(h * scale))),
                    interpolation=cv2.INTER_AREA,
                )
            ok, buf = cv2.imencode(
                ".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70]
            )
            if not ok:
                raise RuntimeError("cv2.imencode failed")
            return bytes(buf)

        return await asyncio.to_thread(_encode)

    async def program_jpeg(
        self, slot_number: int, quality: int = 80
    ) -> Optional[bytes]:
        """Latest frame for a slot at FULL capture resolution, JPEG-encoded.

        Phase 17 W2: the program feed (/video/feed/{slot} MJPEG) needs the
        full game image, not the downscaled director-wall thumbnail.
        Returns None when there is no live frame (router serves an honest
        NO FEED slate, never a placeholder image).
        """
        slot = self._slots.get(slot_number)
        if slot is None:
            raise ValueError(f"unknown slot {slot_number}")
        frame = self._live_frame(slot)
        if frame is None:
            return None

        def _encode() -> bytes:
            import cv2

            ok, buf = cv2.imencode(
                ".jpg",
                frame.image,
                [cv2.IMWRITE_JPEG_QUALITY, max(30, min(95, quality))],
            )
            if not ok:
                raise RuntimeError("cv2.imencode failed")
            return bytes(buf)

        return await asyncio.to_thread(_encode)

    # ── supervisor ───────────────────────────────────────────────

    async def _supervisor_loop(self) -> None:
        """Periodic reconcile: ADB discovery, label refresh, change events."""
        self._log.info("supervisor loop started")
        try:
            while self._running:
                try:
                    before = self._status_signature()
                    await self.discover_and_map()
                    await self.refresh_labels()
                    after = self._status_signature()
                    if before != after:
                        await self._broadcast_feeds(reason="feeds_changed")
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    self._log.error(f"supervisor tick failed: {scrub_db_error_text(exc)}")
                await asyncio.sleep(self.supervisor_interval_s)
        finally:
            self._log.info("supervisor loop stopped")

    def _status_signature(self) -> Tuple:
        """Cheap change detector: (serial, team, grabber-state) per slot."""
        sig = []
        for n in range(1, self.max_slots + 1):
            slot = self._slots[n]
            state = self._grabber.get_source_state(slot.source_id)
            sig.append(
                (slot.serial, slot.team_id, state.value if state else None)
            )
        return tuple(sig)

    async def _broadcast_feeds(self, reason: str) -> None:
        status = await self.get_status()
        status["reason"] = reason
        await self._broadcast({"type": WS_FEEDS_TYPE, "data": status})


# ────────────────────────────────────────────────────────────────
# W2 coordination contract (read this before touching the video layer)
# ────────────────────────────────────────────────────────────────
# * Source of truth for "which slot is on air": this manager.
#   ``GET /api/v1/video/status`` returns ``on_air_slot`` + per-slot status.
# * WS events on /ws/live (wired in app/main.py lifespan):
#     {"type": "video.on_air", "data": {slot_number, team_name, ...}}
#     {"type": "video.feeds",  "data": {<full status payload>}}
# * Thumbnails: GET /api/v1/video/thumbnail/{slot} (JPEG, 404 = no feed).
# * Do NOT create FrameGrabber sources directly -- ask the manager
#   (or the video router) so slot mapping stays consistent.
