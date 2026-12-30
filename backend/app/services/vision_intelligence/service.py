# backend/app/services/vision_intelligence/service.py
"""Vision -> intelligence loop subscriber (Phase 22).

Phase 21 wired the CV detectors into ``vision/runtime.py``, which
publishes NormalizedEvents to the event bus (``hp_update``,
``utility_event``, ``position_update``, ``zone_event``,
``healing_event``, ``loot_event`` — plus the Phase 14
``alive_count_update`` / ``team_status_update``). NOBODY consumed them:
the fight detector, team trackers, analytics, storyteller and
anti-cheat never saw a single vision observation.

This service is that consumer. It subscribes to the vision event types
on the bus and, for each event:

  1. ATTRIBUTES it to a team through the observer-slot mapping
     (``attribution.py``). Unmapped / slotless events are dropped with
     a logged reason — a team is never guessed.
  2. FEEDS the fight detector (HP velocity via ``process_hp_change``,
     utility, proximity at the PRD 50 m threshold when a calibrated
     minimap scale exists, squad-size delta and down-count signals),
     the per-team trackers (HP, player states, utility/healing event
     records, loot counters) and the zone analytics state.
  3. OFFERS storyline candidates to the narrative auto-flagger
     (``story_flagger.py``) and observations to the vision anti-cheat
     checks (``anti_cheat.py``); raised anti-cheat flags go to the
     flag sink (DB persistence in production) for human review.

Everything is defensive: a malformed event or a failing collaborator
is logged and counted, never propagated — the subscriber must not be
able to break the bus dispatch for other consumers.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

import structlog

from app.core.event_bus import EventBus, EventPriority, EventRecord
from app.env_utils import env_positive_float as _env_float

from .anti_cheat import VisionAntiCheatAnalyzer
from .attribution import SlotResolver, TeamAttribution, extract_slot_number
from .derivations import DirectorDerivations, compute_team_shape
from .story_flagger import StoryAutoFlagger
from .zone_state import ZoneAnalyticsState
from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.vision_intelligence")

#: Bus event types this service consumes. The first six are the
#: Phase 21 vision types; alive_count_update / team_status_update are
#: the Phase 14 vision types the squad-delta + down-count signals are
#: derived from; kill_event / knock_event feed the anti-cheat kill-rate
#: check and milestone candidates.
VISION_EVENT_TYPES = [
    "hp_update",
    "utility_event",
    "position_update",
    "zone_event",
    "healing_event",
    "loot_event",
    "alive_count_update",
    "team_status_update",
    "kill_event",
    "knock_event",
    # Phase 24: spotter airdrop tag (W3 adds the button concurrently;
    # subscribed defensively by event-type string).
    "airdrop_spotted",
]

SUBSCRIBER_ID = "vision_intelligence"

#: async callable receiving one anti-cheat flag dict for persistence.
FlagSink = Callable[[Dict[str, Any]], Awaitable[None]]

_PLAYER_SLOT_RE = re.compile(r"(\d+)\s*$")


@dataclass
class TeamTrackers:
    """The per-team agents the subscriber feeds (either may be None)."""

    team_tracker: Any = None
    utility_tracker: Any = None


#: (team_id, team_name) -> TeamTrackers
TrackerProvider = Callable[[str, Optional[str]], TeamTrackers]


class LazyTrackerProvider:
    """Builds real TeamTracker/UtilityTracker agents on first use.

    The agents are never ``start()``ed — they are driven by direct
    method calls, the same pattern the referee agents document. Player
    rows are created on demand from screen slots (``player_1`` ->
    ``<team>_player_1``) because the vision layer knows squad slots,
    not DB player ids.
    """

    def __init__(self, bus: EventBus):
        self._bus = bus
        self._cache: Dict[str, TeamTrackers] = {}

    def reset(self) -> None:
        """Drop cached per-team trackers (Phase 46: next match)."""
        self._cache.clear()

    def __call__(self, team_id: str, team_name: Optional[str]) -> TeamTrackers:
        cached = self._cache.get(team_id)
        if cached is not None:
            return cached
        from app.agents.base_agent import AgentConfig
        from app.agents.team_agents.team_tracker import TeamTracker
        from app.agents.team_agents.utility_tracker import UtilityTracker

        name = team_name or team_id
        team_tracker = TeamTracker(
            config=AgentConfig(
                agent_id=f"vision_team_{team_id}", agent_type="team_agent"
            ),
            event_bus=self._bus,
            team_id=team_id,
            team_name=name,
            short_name=name[:4].upper(),
            player_names=[],
        )
        utility_tracker = UtilityTracker(
            config=AgentConfig(
                agent_id=f"vision_utility_{team_id}",
                agent_type="utility_tracker",
            ),
            event_bus=self._bus,
            team_id=team_id,
        )
        trackers = TeamTrackers(
            team_tracker=team_tracker, utility_tracker=utility_tracker
        )
        self._cache[team_id] = trackers
        return trackers


def _env_int(name: str) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if 1 <= value <= 16 else None




@dataclass
class SubscriberStats:
    received: int = 0
    attributed: int = 0
    dropped_unmapped: int = 0
    dropped_no_slot: int = 0
    handler_errors: int = 0
    by_type: Dict[str, int] = field(default_factory=dict)
    flags_raised: int = 0


class VisionIntelligenceService:
    """Event-bus subscriber closing the vision -> intelligence loop."""

    def __init__(
        self,
        bus: EventBus,
        slot_resolver: SlotResolver,
        fight_detector: Any = None,
        tracker_provider: Optional[TrackerProvider] = None,
        story_flagger: Optional[StoryAutoFlagger] = None,
        anti_cheat: Optional[VisionAntiCheatAnalyzer] = None,
        flag_sink: Optional[FlagSink] = None,
        default_slot: Optional[int] = None,
        px_per_meter: Optional[float] = None,
        clock: Callable[[], float] = time.time,
        derivations: Optional[DirectorDerivations] = None,
    ):
        self._bus = bus
        self._slot_resolver = slot_resolver
        self._clock = clock
        # Vision capture slot config: the single-device rig's slot, used
        # when an event payload carries no slot of its own.
        self.default_slot = (
            default_slot if default_slot is not None
            else _env_int("AEGIS_VISION_OBSERVER_SLOT")
        )
        # Calibrated minimap scale (px per meter) for proximity meters.
        # Unset = uncalibrated: proximity stays in explicit pixel units
        # and is NOT fed to the meter-threshold fight detector.
        self.px_per_meter = (
            px_per_meter if px_per_meter is not None
            else _env_float("AEGIS_VISION_MINIMAP_PX_PER_METER")
        )

        if fight_detector is None:
            from app.agents.base_agent import AgentConfig
            from app.agents.fight_agents.fight_detector import FightDetector

            fight_detector = FightDetector(
                config=AgentConfig(
                    agent_id="vision_fight_detector",
                    agent_type="fight_detector",
                ),
                event_bus=bus,
            )
        self.fight_detector = fight_detector
        self._tracker_provider = tracker_provider or LazyTrackerProvider(bus)
        self.story_flagger = story_flagger
        self.anti_cheat = anti_cheat or VisionAntiCheatAnalyzer(
            px_per_meter=self.px_per_meter, clock=clock
        )
        self._flag_sink = flag_sink
        #: Flags raised while no sink is wired (in-memory review buffer).
        self.unsaved_flags: List[Dict[str, Any]] = []

        self.zone_state = ZoneAnalyticsState(px_per_meter=self.px_per_meter)
        # Phase 24 director derivations (rotations, fight forecasting,
        # airdrops, knock sessions) — spectator-observable inputs only.
        self.derivations = derivations or DirectorDerivations(
            px_per_meter=self.px_per_meter, clock=clock
        )
        self.stats = SubscriberStats()
        self._started = False
        # Phase 24 state: previous team-status slots per team (knock
        # transition detection), last emitted zone-pull timestamp,
        # per-team shape alert edge state, latest map label seen, and
        # the observed-slot status snapshot (task 8).
        self._team_status_prev: Dict[str, List[str]] = {}
        self._last_zone_pull_ts: Optional[float] = None
        self._shape_alert_state: Dict[str, Dict[str, Any]] = {}
        self._map_id: Optional[str] = None
        self._observed: Dict[str, Any] = {
            "team_id": None,
            "team_name": None,
            "slot_number": None,
            "hp": {},
            "boost": {},
            "alive_count": None,
            "team_status": None,
            "updated_at": None,
        }

        # Per-team live state for delta derivation.
        self._team_alive: Dict[str, int] = {}
        self._team_downs: Dict[str, int] = {}
        self._known_fight_ids: set = set()
        # Phase 31: last emitted confidence per not-yet-promoted
        # PotentialFight id (first sight + >=0.1 rises only, so the
        # director hears about a converging fight without per-tick
        # spam; promoted fights leave potential_fights and are
        # pruned here).
        self._potential_fight_emitted: Dict[str, float] = {}
        # Per-team counters the trackers don't model (loot episodes,
        # healing events — amounts are never invented, counts are real).
        self._team_counters: Dict[str, Dict[str, int]] = {}
        self._last_error = ""
        # Phase 46: match this state belongs to; a different match_id
        # on the stream means a new match — reset before handling it.
        self._current_match_id: Optional[str] = None

    # ── lifecycle ────────────────────────────────────────────────

    def start(self) -> None:
        """Subscribe to the vision event types on the bus. Idempotent."""
        if self._started:
            return
        self._bus.subscribe(
            subscriber_id=SUBSCRIBER_ID,
            callback=self.handle_record,
            event_types=list(VISION_EVENT_TYPES),
        )
        self._started = True
        logger.info(
            "vision_intelligence_subscribed",
            event_types=VISION_EVENT_TYPES,
            default_slot=self.default_slot,
            px_per_meter=self.px_per_meter,
        )

    def reset_match_state(self) -> None:
        """Drop ALL per-match state (Phase 46).

        stop()/restart and a match_id change both land here: zone
        phase/geometry, derivations, anti-cheat windows, per-team
        alive/down/counters and transition edge-state from a finished
        match otherwise suppress or corrupt the next match (e.g. a
        stale late-zone phase making early-zone events look like
        regressions). Config and wiring are kept.
        """
        self.zone_state.reset()
        self.derivations.reset()
        try:
            self.anti_cheat.reset()
        except Exception:  # pragma: no cover - defensive
            pass
        reset_trackers = getattr(self._tracker_provider, "reset", None)
        if callable(reset_trackers):
            reset_trackers()
        reset_flagger = getattr(self.story_flagger, "reset", None)
        if callable(reset_flagger):
            reset_flagger()
        self.unsaved_flags = []
        self.stats = SubscriberStats()
        self._team_status_prev = {}
        self._last_zone_pull_ts = None
        self._shape_alert_state = {}
        self._map_id = None
        self._observed = {
            "team_id": None, "team_name": None, "slot_number": None,
            "hp": {}, "boost": {}, "alive_count": None,
            "team_status": None, "updated_at": None,
        }
        self._team_alive = {}
        self._team_downs = {}
        self._known_fight_ids = set()
        self._potential_fight_emitted = {}
        self._team_counters = {}
        self._current_match_id = None

    def stop(self) -> None:
        if self._started:
            try:
                self._bus.unsubscribe(SUBSCRIBER_ID)
            except Exception:  # pragma: no cover - defensive
                pass
            self._started = False
        # Even when never started, stop() is the lifecycle boundary:
        # a later start() must begin from clean per-match state.
        self.reset_match_state()

    @property
    def running(self) -> bool:
        return self._started

    # ── dispatch ─────────────────────────────────────────────────

    async def handle_record(self, record: EventRecord) -> None:
        """Bus callback: route one event record. Never raises."""
        event = getattr(record, "event", None)
        event_type = getattr(event, "event_type", "") if event else ""
        data = getattr(event, "data", None) if event else None
        if not isinstance(data, dict):
            return
        match_id = getattr(event, "match_id", None) or data.get("match_id")
        if match_id:
            match_id = str(match_id)
            if self._current_match_id is None:
                self._current_match_id = match_id
            elif match_id != self._current_match_id:
                # Next match on the same process: previous match's
                # state must not suppress/corrupt this one.
                self.reset_match_state()
                self._current_match_id = match_id
        ts = None
        raw_ts = data.get("timestamp")
        if isinstance(raw_ts, (int, float)) and raw_ts > 0:
            ts = float(raw_ts)

        self.stats.received += 1
        self.stats.by_type[event_type] = self.stats.by_type.get(event_type, 0) + 1
        try:
            handler = self._handlers().get(event_type)
            if handler is not None:
                await handler(data, match_id, ts)
            # Flush any fight.detected events the detector queued and
            # surface newly promoted fights to the story flagger.
            await self._after_signals(match_id)
        except Exception as exc:
            self.stats.handler_errors += 1
            self._last_error = scrub_db_error_text(exc)[:300]
            logger.error(
                "vision_intelligence_handler_error",
                event_type=event_type,
                error=self._last_error,
            )

    def _handlers(self) -> Dict[str, Any]:
        return {
            "hp_update": self._on_hp_update,
            "utility_event": self._on_utility,
            "position_update": self._on_position_update,
            "zone_event": self._on_zone_update,
            "healing_event": self._on_healing,
            "loot_event": self._on_loot,
            "alive_count_update": self._on_alive_count,
            "team_status_update": self._on_team_status,
            "kill_event": lambda d, m, t: self._on_kill(d, m, t, "kill"),
            "knock_event": lambda d, m, t: self._on_kill(d, m, t, "knock"),
            "airdrop_spotted": self._on_airdrop_spotted,
        }

    # ── attribution ──────────────────────────────────────────────

    async def _attribute(
        self, data: Dict[str, Any], event_type: str
    ) -> Optional[TeamAttribution]:
        """Resolve the event's team via the observer-slot mapping.

        Returns None (and counts/logs the drop) when the event carries
        no slot or the slot is unmapped. NEVER guesses a team.
        """
        slot = extract_slot_number(data, self.default_slot)
        if slot is None:
            self.stats.dropped_no_slot += 1
            logger.info(
                "vision_event_dropped_no_slot",
                event_type=event_type,
                reason="event carries no observer_slot and no default "
                "vision slot is configured (AEGIS_VISION_OBSERVER_SLOT)",
            )
            return None
        attribution = await self._slot_resolver.resolve(slot)
        if attribution is None:
            self.stats.dropped_unmapped += 1
            logger.info(
                "vision_event_dropped_unmapped_slot",
                event_type=event_type,
                slot_number=slot,
                reason="observer slot has no team assigned in "
                "observer_slots; refusing to guess attribution",
            )
            return None
        self.stats.attributed += 1
        return attribution

    def _trackers(self, attribution: TeamAttribution) -> TeamTrackers:
        return self._tracker_provider(attribution.team_id, attribution.team_name)

    # ── Phase 24 helpers ─────────────────────────────────────────

    def _now(self, ts: Optional[float]) -> float:
        return float(ts) if ts is not None else self._clock()

    @staticmethod
    def _clean_team(value: Any) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text if text and text != "Unknown" else None

    async def _emit_bus(
        self, event_type: str, payload: Dict[str, Any], match_id: Optional[str]
    ) -> None:
        """Publish a derived event; never let bus failures propagate."""
        try:
            await self._bus.publish(
                event_type=event_type,
                data=payload,
                priority=EventPriority.HIGH,
                source=SUBSCRIBER_ID,
                match_id=match_id,
            )
        except Exception:  # pragma: no cover - defensive
            pass

    async def _emit_intel_alert(
        self, alert: Dict[str, Any], match_id: Optional[str]
    ) -> None:
        alert = {**alert, "match_id": match_id}
        self.derivations.add_alert(alert)
        await self._emit_bus("intel_alert", alert, match_id)

    def _rotation_event_extras(
        self,
        team_id: str,
        centroid: Any,
        map_id: Optional[str],
        coordinate_space: Optional[str],
        now: float,
    ) -> Dict[str, Any]:
        """Phase 31 enrichment for a rotation-start bus event.

        Adds only what the tracker already measured: rotation mode
        (vehicle/on_foot, inferred), bearing, speed in px/s, the
        rotating team's current area POI (normalized map coordinates
        only — minimap-region pixels never name a POI), and, when
        another team's latest known position context resolves to the
        SAME area POI, ``occupied_by`` + ``occupancy_basis``.

        Honest limits, stated not hidden: the rotation's DESTINATION
        is not observed, so occupancy is shared-current-area
        convergence, not a measured arrival; and position contexts
        carry no timestamp, so no staleness bound can be claimed for
        the other team's context — the director-side PRE_COMBAT TTL
        bounds the effect instead. Any failure here degrades to an
        unenriched (still valid) rotation event, never to a crash.
        """
        extras: Dict[str, Any] = {}
        try:
            state = self.derivations.rotations.teams.get(team_id)
            if state is not None:
                mode = self.derivations.rotations.rotation_mode(state, now)
                if mode:
                    extras["rotation_mode"] = mode
                bearing = self.derivations.rotations.current_bearing(state)
                if bearing is not None:
                    extras["bearing_deg"] = round(float(bearing), 1)
                speed = self.derivations.rotations.current_speed(state)
                if speed is not None:
                    extras["speed_px_s"] = round(float(speed), 2)
        except Exception:
            pass
        poi: Optional[str] = None
        try:
            poi = self.derivations.poi_name_for(
                map_id,
                float(centroid[0]),
                float(centroid[1]),
                coordinate_space,
            )
        except Exception:
            poi = None
        if not poi:
            return extras
        extras["poi"] = poi
        contexts = getattr(self.derivations, "_position_context", None) or {}
        for other_id in sorted(str(k) for k in contexts):
            if other_id == team_id:
                continue
            ctx = contexts.get(other_id) or {}
            ctx_map = ctx.get("map_id")
            if map_id and ctx_map and str(ctx_map) != str(map_id):
                continue  # same POI name on another map is not occupancy
            try:
                other_poi = self.derivations.poi_name_for(
                    ctx_map or map_id,
                    float(ctx["x"]),
                    float(ctx["y"]),
                    ctx.get("coordinate_space"),
                )
            except Exception:
                other_poi = None
            if other_poi and other_poi == poi:
                extras["occupied_by"] = other_id
                extras["occupancy_basis"] = "shared_current_area_poi"
                break
        return extras

    async def _emit_potential_fights(self, match_id: Optional[str]) -> None:
        """Phase 31: surface not-yet-promoted PotentialFight readings.

        The fight detector's potential fights previously never left
        the detector, so ``LiveDirector.note_potential_fight()`` — the
        PRE_COMBAT convergence intake — had no production caller.
        Each new potential fight is emitted once as a ``potential_fight``
        bus event (teams + the detector's own fight_probability as
        confidence), then again only when its probability rises by
        >= 0.1, so the director hears convergence build without
        per-tick spam. Promoted fights are popped from
        ``potential_fights`` by the detector itself and pruned here.
        The director's own threshold decides PRE_COMBAT; this method
        never filters by confidence and never invents a team.
        """
        try:
            state = getattr(self.fight_detector, "detection_state", None)
            fights = (
                getattr(state, "potential_fights", None)
                if state is not None
                else None
            )
        except Exception:
            return
        if not isinstance(fights, dict):
            return
        live_ids = set()
        for fight_id, fight in list(fights.items()):
            live_ids.add(fight_id)
            teams = [
                str(t)
                for t in (getattr(fight, "teams_involved", None) or [])
                if t
            ]
            if not teams:
                continue
            try:
                conf = float(getattr(fight, "fight_probability", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            last = self._potential_fight_emitted.get(str(fight_id))
            if last is not None and conf - last < 0.1:
                continue
            self._potential_fight_emitted[str(fight_id)] = conf
            signal_types = getattr(fight, "signal_types", None) or []
            try:
                signals = [str(s) for s in signal_types]
            except TypeError:
                signals = []
            await self._emit_bus(
                "potential_fight",
                {
                    "fight_id": str(fight_id),
                    "teams": teams,
                    "confidence": conf,
                    "signals": signals,
                    "signal_count": getattr(fight, "signal_count", None),
                    "source": "fight_detector_potential_fight",
                    "match_id": match_id,
                },
                match_id,
            )
        for fid in list(self._potential_fight_emitted):
            if fid not in live_ids:
                del self._potential_fight_emitted[fid]

    def _note_observed(
        self,
        attribution: TeamAttribution,
        ts: Optional[float],
        hp: Optional[Dict[str, Any]] = None,
        boost: Optional[Dict[str, Any]] = None,
        alive_count: Any = ...,
        team_status: Optional[List[str]] = None,
    ) -> None:
        obs = self._observed
        obs["team_id"] = attribution.team_id
        obs["team_name"] = attribution.team_name
        obs["slot_number"] = attribution.slot_number
        if hp:
            obs["hp"].update(hp)
        if boost:
            obs["boost"].update(boost)
        if alive_count is not ...:
            obs["alive_count"] = alive_count
        if team_status is not None:
            obs["team_status"] = list(team_status)
        obs["updated_at"] = self._now(ts)

    async def _check_bleed_alerts(
        self, ts: Optional[float], match_id: Optional[str]
    ) -> None:
        for alert in self.derivations.knocks.urgency_alerts(self._now(ts)):
            await self._emit_intel_alert(alert, match_id)

    async def _evaluate_gatekeep(
        self, ts: Optional[float], match_id: Optional[str]
    ) -> None:
        """Gatekeep: observed team on the zone edge + a fight team
        with a labelled position outside. Missing legs -> no call."""
        observed_id = self._observed.get("team_id")
        if not observed_id:
            return
        recent_teams = {
            t
            for e in self.derivations.fights.events
            for t in (e.get("killer_team"), e.get("victim_team"))
            if t
        }
        if not recent_teams:
            return
        alert = self.derivations.fights.evaluate_gatekeep(
            ts=self._now(ts),
            observed_team_id=observed_id,
            observed_distances=self.zone_state.team_zone_distances(observed_id),
            fight_team_distances={
                name: self.zone_state.team_zone_distances(name)
                for name in recent_teams
            },
        )
        if alert is not None:
            alert["team_name"] = self._observed.get("team_name")
            await self._emit_intel_alert(alert, match_id)

    def _counters(self, team_id: str) -> Dict[str, int]:
        return self._team_counters.setdefault(
            team_id, {"healing_events": 0, "loot_events": 0, "utility_events": 0}
        )

    @staticmethod
    def _player_key(team_id: str, raw_player_id: Any) -> str:
        """Map a vision screen slot ('player_1') to a tracker player id."""
        raw = str(raw_player_id or "")
        match = _PLAYER_SLOT_RE.search(raw)
        if match:
            return f"{team_id}_player_{int(match.group(1))}"
        return raw or f"{team_id}_player_1"

    def _ensure_player(self, trackers: TeamTrackers, player_key: str, label: Any) -> None:
        tracker = trackers.team_tracker
        if tracker is None:
            return
        if tracker.get_player(player_key) is None:
            tracker.add_player(player_key, str(label or player_key))

    # ── hp_update ────────────────────────────────────────────────

    async def _on_hp_update(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        attribution = await self._attribute(data, "hp_update")
        hp_pct = data.get("hp_pct")
        prev_pct = data.get("previous_hp_pct")
        if attribution is None or hp_pct is None or prev_pct is None:
            return
        team_id = attribution.team_id
        player_key = self._player_key(team_id, data.get("player_id"))
        trackers = self._trackers(attribution)
        self._ensure_player(trackers, player_key, data.get("slot_label"))

        # Fight detector: REAL HP with previous sample -> velocity math.
        self.fight_detector.process_hp_change(
            player_id=player_key,
            team_id=team_id,
            old_hp=int(round(float(prev_pct))),
            new_hp=int(round(float(hp_pct))),
            timestamp=ts,
        )
        # Team tracker: honest HP (its damage_taken derives from drops).
        if trackers.team_tracker is not None:
            trackers.team_tracker.update_player_hp(
                player_key, int(round(float(hp_pct)))
            )
            if data.get("is_knocked"):
                from app.agents.team_agents.team_tracker import PlayerState

                trackers.team_tracker.update_player_state(
                    player_key, PlayerState.KNOCKED
                )
        # Down-count signal: a fresh knock transition on this slot.
        if data.get("is_knocked") and not data.get("was_knocked"):
            self.fight_detector.process_down_count(team_id, 1, timestamp=ts)
        # Phase 24: observed-slot status snapshot (latest real values).
        raw_player = str(data.get("player_id") or "")
        if raw_player:
            boost = data.get("boost")
            self._note_observed(
                attribution,
                ts,
                hp={raw_player: hp_pct},
                boost={raw_player: boost} if boost is not None else None,
            )
        # Phase 24: an HP knock transition opens a knock session for
        # this slot (closed by team-status transitions / kill events).
        if data.get("is_knocked") and not data.get("was_knocked"):
            self.derivations.knocks.start(
                key=player_key,
                ts=self._now(ts),
                team_id=team_id,
                team_name=attribution.team_name,
                player_label=player_key,
                source="hp_update",
            )
        await self._check_bleed_alerts(ts, match_id)
        # Anti-cheat: HP returning from exactly 0.
        await self._raise_flags(
            self.anti_cheat.on_hp_update(
                player_key,
                hp_pct,
                ts=ts,
                match_id=match_id,
                team_id=team_id,
                team_name=attribution.team_name,
            )
        )

    # ── utility ──────────────────────────────────────────────────

    async def _on_utility(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        attribution = await self._attribute(data, "utility_event")
        if attribution is None:
            return
        team_id = attribution.team_id
        utility_type = str(data.get("utility_type") or "")
        if not utility_type:
            return
        position = data.get("position") or (0.0, 0.0)
        try:
            pos_x, pos_y = float(position[0]), float(position[1])
        except (TypeError, ValueError, IndexError):
            pos_x, pos_y = 0.0, 0.0

        # The detector saw utility on this team's screen; per the
        # attribution contract the event belongs to that slot's team.
        # hit_enemy is unknown (the detector cannot tell) -> False, and
        # the fight detector weights it as the weaker signal it is.
        self.fight_detector.process_utility(
            player_id=f"{team_id}:observer_screen",
            team_id=team_id,
            utility_type=utility_type,
            target_x=pos_x,
            target_y=pos_y,
            source_x=pos_x,
            source_y=pos_y,
            hit_enemy=False,
        )
        self._counters(team_id)["utility_events"] += 1

        trackers = self._trackers(attribution)
        if trackers.utility_tracker is not None:
            from app.agents.team_agents.utility_tracker import UtilityType

            try:
                utype = UtilityType(utility_type)
            except ValueError:
                utype = None
            if utype is not None:
                trackers.utility_tracker.record_utility_use(
                    event_id=f"vision-{team_id}-{int(self._clock() * 1000)}",
                    player_id="observer_screen",
                    player_name="Observer feed (thrower unidentified)",
                    utility_type=utype,
                    location_x=pos_x,
                    location_y=pos_y,
                )

    # ── position_update ──────────────────────────────────────────

    async def _on_position_update(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        attribution = await self._attribute(data, "position_update")
        if attribution is None:
            return
        team_id = attribution.team_id
        positions = data.get("player_positions") or {}

        snapshot = self.zone_state.update_team_positions(team_id, positions, ts=ts)

        # Anti-cheat: per-marker jump check (marker identity is scoped
        # to the observing slot so two devices never share a track).
        for key, pos in positions.items():
            try:
                x, y = float(pos[0]), float(pos[1])
            except (TypeError, ValueError, IndexError):
                continue
            await self._raise_flags(
                self.anti_cheat.on_position(
                    f"slot{attribution.slot_number}:{key}",
                    x,
                    y,
                    ts=ts,
                    match_id=match_id,
                    team_id=team_id,
                    team_name=attribution.team_name,
                )
            )

        # Proximity: nearest enemy marker vs the observed team's
        # centroid. Meters ONLY with a calibrated scale — otherwise the
        # pixel distance stays in the zone analytics (units explicit)
        # and the meter-threshold detector is not fed fake meters.
        nearest_px = snapshot.get("nearest_enemy_px")
        centroid = snapshot.get("centroid")
        if nearest_px is not None and centroid is not None:
            if self.px_per_meter:
                distance_m = nearest_px / self.px_per_meter
                self.fight_detector.process_proximity(
                    team_id=team_id,
                    other_team_id=None,  # enemy marker's team is unknown
                    distance=distance_m,
                    location_x=float(centroid[0]),
                    location_y=float(centroid[1]),
                )
            else:
                logger.debug(
                    "proximity_kept_in_pixels",
                    team_id=team_id,
                    nearest_enemy_px=round(float(nearest_px), 1),
                    reason="minimap scale uncalibrated "
                    "(AEGIS_VISION_MINIMAP_PX_PER_METER unset); not "
                    "feeding pixel distances as meters",
                )

        # ── Phase 24 derivations ─────────────────────────────────
        now = self._now(ts)
        self._note_observed(attribution, ts)
        map_id = data.get("map_name") or data.get("map") or self._map_id
        if data.get("map_name") or data.get("map"):
            self._map_id = str(data.get("map_name") or data.get("map"))
        coordinate_space = data.get("coordinate_space")

        # Team-LABELLED positions, when a source stream supplies them
        # (the label is the source's own claim — never derived from
        # anonymous markers). MinimapReader declares team_positions
        # but does not populate it today, so this is normally empty.
        labelled = data.get("team_positions")
        if isinstance(labelled, dict):
            for label, pos in labelled.items():
                try:
                    lx, ly = float(pos[0]), float(pos[1])
                except (TypeError, ValueError, IndexError):
                    continue
                team_label = str(label)
                self.zone_state.update_labelled_position(
                    team_label, lx, ly, ts=now, team_name=team_label,
                    coordinate_space=coordinate_space,
                )
                self.derivations.rotations.add_position(
                    team_label, lx, ly, now, source="team_labelled",
                    team_name=team_label, map_id=map_id,
                    coordinate_space=coordinate_space,
                )
                self.derivations.note_position_context(
                    team_label, lx, ly, map_id, coordinate_space
                )

        # Observed team: own-marker centroid -> rotation history.
        centroid = snapshot.get("centroid")
        if centroid is not None:
            started = self.derivations.rotations.add_position(
                team_id,
                float(centroid[0]),
                float(centroid[1]),
                now,
                source="observed_minimap",
                team_name=attribution.team_name,
                map_id=map_id,
                coordinate_space=coordinate_space,
            )
            if started is not None:
                # Phase 31: enrich the rotation start for the director
                # intake (mode / bearing / speed px/s / current area
                # POI / shared-area occupancy). Without this the
                # director's note_rotation() could never derive
                # PRE_COMBAT from a rotation — the raw start event
                # carries no occupancy at all.
                payload = {**started, "match_id": match_id}
                payload.update(
                    self._rotation_event_extras(
                        team_id, centroid, map_id, coordinate_space, now
                    )
                )
                await self._emit_bus("rotation_event", payload, match_id)
            self.derivations.note_position_context(
                team_id, float(centroid[0]), float(centroid[1]),
                map_id, coordinate_space,
            )
        # Vehicle-marker count series (was ignored before Phase 24).
        self.derivations.rotations.add_vehicle_markers(
            team_id, data.get("vehicle_markers"), now
        )

        # Team shape from per-marker coordinates (own markers only).
        own_markers = {}
        for key, pos in positions.items():
            if str(key).startswith("enemy"):
                continue
            try:
                own_markers[str(key)] = (float(pos[0]), float(pos[1]))
            except (TypeError, ValueError, IndexError):
                continue
        shape = compute_team_shape(own_markers, px_per_meter=self.px_per_meter)
        if shape is not None:
            if centroid is not None:
                shape["area_poi"] = self.derivations.poi_name_for(
                    map_id,
                    float(centroid[0]),
                    float(centroid[1]),
                    coordinate_space,
                )
            shape["team_id"] = team_id
            shape["team_name"] = attribution.team_name
            self.derivations.rotations.set_shape(team_id, shape)
            prev_shape_state = self._shape_alert_state.setdefault(
                team_id, {"split": False, "isolated": None}
            )
            if shape["is_split"] and not prev_shape_state["split"]:
                await self._emit_intel_alert(
                    {
                        "kind": "split",
                        "team_id": team_id,
                        "team_name": attribution.team_name,
                        "spread_px": shape["spread_px"],
                        "threshold_px": shape["split_threshold_px"],
                        "inferred": False,
                        "source": "minimap_marker_spread",
                        "timestamp": now,
                    },
                    match_id,
                )
            prev_shape_state["split"] = bool(shape["is_split"])
            iso = shape.get("isolated")
            iso_marker = iso.get("marker") if iso else None
            if iso_marker and iso_marker != prev_shape_state["isolated"]:
                await self._emit_intel_alert(
                    {
                        "kind": "isolated",
                        "team_id": team_id,
                        "team_name": attribution.team_name,
                        "marker": iso_marker,
                        "distance_to_squad_px": iso["distance_to_squad_px"],
                        # Phase 31: join the isolated marker to the
                        # nearest ENEMY marker (minimap px, team-level
                        # only). The marker key is anonymous — it is
                        # never a named player — and the director's
                        # existing team-level precombat weight for
                        # "isolated" now carries this proximity
                        # context. No metre conversion: the calibrated
                        # scale is unset unless the operator sets it.
                        "nearest_enemy_px": snapshot.get("nearest_enemy_px"),
                        "nearest_enemy_units": "minimap_pixels",
                        "inferred": False,
                        "source": "minimap_marker_positions",
                        "timestamp": now,
                    },
                    match_id,
                )
            prev_shape_state["isolated"] = iso_marker

        await self._evaluate_gatekeep(ts, match_id)

        if snapshot.get("zone_swing") and self.story_flagger is not None:
            await self.story_flagger.on_zone_swing(
                match_id, snapshot.get("favoured_team_id")
            )

    # ── zone_update ──────────────────────────────────────────────

    async def _on_zone_update(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        # Zone state is match-global: it needs no team attribution and
        # is the one event type never dropped for a missing slot.
        changed = self.zone_state.update_zone(data, ts=ts)
        # Phase 24: zone clock (phase timing + countdown) and the
        # zone-pull winners/losers snapshot taken on a NEW reveal.
        self.derivations.zone_clock.observe(data, self._now(ts))
        pull = self.zone_state.last_zone_pull
        if (
            pull is not None
            and pull.get("timestamp") != self._last_zone_pull_ts
        ):
            self._last_zone_pull_ts = pull.get("timestamp")
            await self._emit_intel_alert(
                {
                    "kind": "zone_pull",
                    "phase": pull.get("phase"),
                    "winners": pull.get("winners"),
                    "losers": pull.get("losers"),
                    "teams": pull.get("teams"),
                    "inferred": False,
                    "source": "zone_geometry+team_positions",
                    "timestamp": pull.get("timestamp"),
                },
                match_id,
            )
            # Phase 31 (H4 producer): centre-compound holds. Only
            # teams with a NORMALIZED position can resolve a POI
            # (poi_name_for rejects minimap-region pixels, correctly
            # — naming a POI from pixels would name a wrong place).
            # Missing POI / zone entry / tracker state -> no alert.
            try:
                from app.services.live_director.center_hold import (
                    evaluate_center_hold,
                    stationary_dwell_from_tracker,
                )
                _contexts = getattr(
                    self.derivations, "_position_context", None) or {}
                for _entry in pull.get("teams") or []:
                    if not isinstance(_entry, dict):
                        continue
                    _tid = _entry.get("team_id")
                    if not _tid:
                        continue
                    _ctx = _contexts.get(str(_tid)) or {}
                    _poi = None
                    try:
                        _db = self.derivations.poi_database()
                        if _ctx.get("map_id") and _ctx.get("x") is not None \
                                and _ctx.get("y") is not None:
                            from app.services.vision_intelligence.geometry import (  # noqa: E501
                                is_normalized_map_space,
                            )
                            if is_normalized_map_space(
                                    _ctx.get("coordinate_space")):
                                _poi = _db.nearest(
                                    _ctx["map_id"], float(_ctx["x"]),
                                    float(_ctx["y"]))
                    except Exception:
                        _poi = None
                    # NOTE: team_zone_distances entries carry NO
                    # safe_radius key (verified against zone_state),
                    # so the radius comes from zone_state itself —
                    # the from_zone_entry wrapper would read None
                    # and silently return no alert.
                    _zentry = self.zone_state.team_zone_distances(
                        str(_tid)) or {}
                    _alert = evaluate_center_hold(
                        team_id=str(_tid),
                        distance_to_centre_px=_zentry.get(
                            "distance_to_centre_px"),
                        distance_to_edge_px=_zentry.get(
                            "distance_to_edge_px"),
                        inside_zone=_zentry.get("inside_zone"),
                        safe_radius_px=self.zone_state.safe_radius,
                        dwell_s=stationary_dwell_from_tracker(
                            self.derivations.rotations.teams.get(str(_tid)),
                            self._now(ts)),
                        poi=_poi,
                        favoured_team_id=self.zone_state.favoured_team_id,
                    )
                    if _alert is not None:
                        await self._emit_intel_alert(_alert, match_id)
            except Exception:  # pragma: no cover - defensive
                pass
        if changed and self.story_flagger is not None:
            await self.story_flagger.on_zone_swing(
                match_id, self.zone_state.favoured_team_id
            )

    # ── healing / loot ───────────────────────────────────────────

    async def _on_healing(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        attribution = await self._attribute(data, "healing_event")
        if attribution is None:
            return
        team_id = attribution.team_id
        self._counters(team_id)["healing_events"] += 1
        # Fight-signal context: healing after damage is a (weak) fight
        # context signal in the detector's own vocabulary.
        trackers = self._trackers(attribution)
        if trackers.utility_tracker is not None and data.get("completed"):
            from app.agents.team_agents.utility_tracker import UtilityType

            heal_map = {
                "first_aid": UtilityType.FIRST_AID,
                "medkit": UtilityType.MEDKIT,
                "bandage": UtilityType.BANDAGE,
                "boost": UtilityType.BOOST,
            }
            utype = heal_map.get(str(data.get("heal_type") or ""))
            if utype is not None:
                # Amount healed is NOT observed by the detector, so the
                # recorded amount is 0: the event (a completed heal) is
                # real, the HP number would be invented.
                trackers.utility_tracker.record_healing(
                    player_id="observer_screen",
                    player_name="Observer feed (player unidentified)",
                    heal_type=utype,
                    amount=0,
                    location_x=0.0,
                    location_y=0.0,
                )

    async def _on_loot(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        attribution = await self._attribute(data, "loot_event")
        if attribution is None:
            return
        # Loot episodes are counted per team (the loot detector confirms
        # a persistent crate on this team's screen). No per-player claim:
        # the detector cannot say who looted it.
        self._counters(attribution.team_id)["loot_events"] += 1
        # Phase 24: air-drop crates go to the airdrop log with honest
        # "spotted on this team's feed" semantics.
        if str(data.get("loot_type") or "") == "air_drop":
            self.derivations.airdrops.record_crate(
                ts=self._now(ts),
                slot_number=attribution.slot_number,
                team_id=attribution.team_id,
                team_name=attribution.team_name,
                source="loot_detector",
                loot_type="air_drop",
                position=data.get("position"),
            )

    async def _on_airdrop_spotted(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        """Spotter ``airdrop_spotted`` events (Phase 24, defensive).

        W3 adds the spotter button concurrently; the payload shape is
        not final, so every field is read defensively. A present slot
        must resolve through the observer mapping (same hard rule as
        vision events); a team label supplied by the spotter payload
        itself is used as-is; with neither, the spotting is still a
        real human log and is recorded without any team claim.
        """
        slot = extract_slot_number(data)
        team_id = self._clean_team(data.get("team_id") or data.get("team"))
        team_name = self._clean_team(
            data.get("team_name") or data.get("team")
        )
        if slot is not None:
            attribution = await self._slot_resolver.resolve(slot)
            if attribution is None:
                self.stats.dropped_unmapped += 1
                logger.info(
                    "airdrop_spotted_dropped_unmapped_slot", slot_number=slot
                )
                return
            team_id = attribution.team_id
            team_name = attribution.team_name
        self.derivations.airdrops.record_crate(
            ts=self._now(ts),
            slot_number=slot,
            team_id=team_id,
            team_name=team_name,
            source="spotter",
            loot_type=str(data.get("loot_type") or "air_drop"),
            position=data.get("position"),
            location_name=(
                data.get("location_name")
                or data.get("location")
                or data.get("poi")
            ),
        )

    # ── alive_count / team_status ────────────────────────────────

    async def _on_alive_count(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        players_alive = data.get("players_alive")
        if players_alive is None:
            return
        await self._raise_flags(
            self.anti_cheat.on_global_alive_count(
                players_alive, ts=ts, match_id=match_id
            )
        )
        if self.story_flagger is not None:
            await self.story_flagger.on_alive_count(match_id, players_alive)

    async def _on_team_status(
        self, data: Dict[str, Any], match_id: Optional[str], ts: Optional[float]
    ) -> None:
        attribution = await self._attribute(data, "team_status_update")
        if attribution is None:
            return
        team_id = attribution.team_id
        slots = data.get("slots") or []
        # Phase 31 (B hook D): feed the FightDetector's clutch
        # derivation the RAW per-slot statuses. The combined
        # alive_count below counts alive+knocked and must NEVER be
        # passed as an alive-only count (a knocked-only team would
        # read as a lone survivor). Unknown slots fail closed inside
        # note_team_roster (stored count -> None).
        if slots:
            _fd = getattr(self, "fight_detector", None)
            _note = getattr(_fd, "note_team_roster", None)
            if callable(_note):
                _note(team_id, [str(s) for s in slots])
        alive_count = data.get("alive_count")
        if alive_count is None and slots:
            alive_count = sum(1 for s in slots if s in ("alive", "knocked"))

        trackers = self._trackers(attribution)
        if trackers.team_tracker is not None and slots:
            from app.agents.team_agents.team_tracker import PlayerState

            state_map = {
                "alive": PlayerState.ALIVE,
                "knocked": PlayerState.KNOCKED,
                "dead": PlayerState.DEAD,
            }
            for idx, status in enumerate(slots, start=1):
                state = state_map.get(str(status))
                if state is None:
                    continue  # "unknown" is never guessed into a state
                player_key = f"{team_id}_player_{idx}"
                self._ensure_player(trackers, player_key, None)
                trackers.team_tracker.update_player_state(player_key, state)

        # Phase 24: observed-slot status snapshot.
        if slots:
            self._note_observed(
                attribution,
                ts,
                alive_count=int(alive_count),
                team_status=[str(s) for s in slots],
            )
        # Phase 24: knock sessions from KNOCKED transitions (gap rows
        # 16/17). Only real transitions count — a slot first SEEN
        # knocked has no known start, so no session is invented.
        now = self._now(ts)
        prev_slots = self._team_status_prev.get(team_id)
        if slots:
            current_slots = [str(s) for s in slots]
            if prev_slots is not None:
                for idx, (prev_s, cur_s) in enumerate(
                    zip(prev_slots, current_slots), start=1
                ):
                    player_key = f"{team_id}_player_{idx}"
                    if cur_s == "knocked" and prev_s != "knocked":
                        self.derivations.knocks.start(
                            key=player_key,
                            ts=now,
                            team_id=team_id,
                            team_name=attribution.team_name,
                            player_label=player_key,
                            source="team_status_transition",
                        )
                    elif prev_s == "knocked" and cur_s == "alive":
                        closed = self.derivations.knocks.close(
                            player_key, now, "revived",
                            inferred=True, source="team_status_transition",
                        )
                        if closed is not None:
                            await self._emit_bus(
                                "revive_event",
                                {
                                    "inferred": True,
                                    "source": "team_status_transition",
                                    "team_id": team_id,
                                    "team_name": attribution.team_name,
                                    "player": player_key,
                                    "slot_index": idx,
                                    "knock_duration_s": closed.get("duration_s"),
                                    "timestamp": now,
                                    "match_id": match_id,
                                },
                                match_id,
                            )
                            # Wire the previously caller-less
                            # record_revive. The reviver is NOT
                            # observed, so no reviver is credited:
                            # an unknown id resolves to no player in
                            # the tracker and only the revived side
                            # is recorded.
                            tracker = trackers.team_tracker
                            record_revive = getattr(
                                tracker, "record_revive", None
                            )
                            if callable(record_revive):
                                self._ensure_player(trackers, player_key, None)
                                try:
                                    record_revive("", player_key)
                                except Exception as exc:
                                    logger.debug(
                                        "record_revive_failed",
                                        error=scrub_db_error_text(exc)[:120],
                                    )
                    elif prev_s == "knocked" and cur_s == "dead":
                        # KNOCKED -> DEAD with no kill event naming
                        # this slot's player: bled out (inferred).
                        self.derivations.knocks.close(
                            player_key, now, "bled_out",
                            inferred=True, source="team_status_transition",
                        )
            self._team_status_prev[team_id] = current_slots
        await self._check_bleed_alerts(ts, match_id)

        if alive_count is not None:
            alive_count = int(alive_count)
            # Anti-cheat: a team's alive count cannot rise.
            await self._raise_flags(
                self.anti_cheat.on_team_alive_count(
                    team_id,
                    attribution.team_name,
                    alive_count,
                    ts=ts,
                    match_id=match_id,
                )
            )
            # Squad-size-delta fight signal (M4).
            previous = self._team_alive.get(team_id)
            self._team_alive[team_id] = alive_count
            if previous is not None and alive_count != previous:
                self.fight_detector.process_squad_size_delta(
                    team_id, previous, alive_count, timestamp=ts
                )
            # Down-count signal: knocked slots now vs before.
            downs_now = sum(1 for s in slots if s == "knocked")
            downs_prev = self._team_downs.get(team_id, 0)
            self._team_downs[team_id] = downs_now
            if downs_now > downs_prev:
                self.fight_detector.process_down_count(
                    team_id, downs_now - downs_prev, timestamp=ts
                )

    # ── kill / knock (anti-cheat + milestone candidates) ─────────

    async def _on_kill(
        self,
        data: Dict[str, Any],
        match_id: Optional[str],
        ts: Optional[float],
        kind: str = "kill",
    ) -> None:
        killer = data.get("killer") or data.get("killer_id") or ""
        killer_team = data.get("killerTeam") or data.get("killer_team_id")
        # Kill-rate anti-cheat counts KILLS only (Phase 45): a knock
        # is not an elimination and must not inflate the rate.
        if kind == "kill" and killer and killer != "Unknown":
            await self._raise_flags(
                self.anti_cheat.on_kill(
                    str(killer),
                    ts=ts,
                    match_id=match_id,
                    killer_name=str(killer),
                    team_name=(
                        str(killer_team)
                        if killer_team and killer_team != "Unknown"
                        else None
                    ),
                )
            )
        if self.story_flagger is not None:
            player_id = data.get("killer_player_id") or data.get("killer_id")
            await self.story_flagger.on_kill(
                match_id, str(player_id) if player_id else None
            )

        # ── Phase 24: fight forecasting inputs ───────────────────
        now = self._now(ts)
        killer_team = self._clean_team(
            data.get("killerTeam") or data.get("killer_team_id")
        )
        victim_team = self._clean_team(
            data.get("victimTeam") or data.get("victim_team_id")
        )
        victim = self._clean_team(data.get("victim"))
        # Same-slot combat marks recent airdrop crates contested. The
        # slot must be IN the payload — the configured default slot is
        # never borrowed for a feed/spotter kill.
        raw_slot = extract_slot_number(data)
        if raw_slot is not None:
            self.derivations.airdrops.note_combat(raw_slot, now)
        # Fight-heat area: only when this event's own slot resolves to
        # a team (the area is that team's vicinity / POI). Unresolvable
        # -> no area is claimed and no heat is recorded.
        area_label = None
        if raw_slot is not None:
            heat_attribution = await self._slot_resolver.resolve(raw_slot)
            if heat_attribution is not None:
                area_label = self.derivations.area_label_for(
                    heat_attribution.team_id, heat_attribution.team_name
                )
        alert = self.derivations.fights.record_combat(
            ts=now,
            kind=kind,
            killer_team=killer_team,
            victim_team=victim_team,
            area_label=area_label,
        )
        if alert is not None:
            await self._emit_intel_alert(alert, match_id)
        # Knock sessions for killfeed-named victims (real names from
        # the killfeed — never mapped onto observer slots by guessing).
        if kind == "knock" and victim:
            self.derivations.knocks.start(
                key=f"name:{victim}",
                ts=now,
                team_id=victim_team,
                team_name=victim_team,
                player_label=victim,
                source="knock_event",
            )
        elif kind == "kill" and victim:
            self.derivations.knocks.finish_by_kill(victim, now)
        await self._evaluate_gatekeep(ts, match_id)

    # ── shared post-signal work ──────────────────────────────────

    async def _after_signals(self, match_id: Optional[str]) -> None:
        """Flush detector output + surface new fights to the flagger."""
        try:
            await self.fight_detector.tick()
        except Exception:  # pragma: no cover - defensive
            pass
        try:
            active = self.fight_detector.get_active_fights()
        except Exception:  # pragma: no cover - defensive
            active = []
        # Phase 24: a promoted fight already spanning >=3 real teams
        # is a third-party situation, whatever signal promoted it.
        tp_alert = self.derivations.fights.check_active_fights(
            active, self._clock()
        )
        if tp_alert is not None:
            await self._emit_intel_alert(tp_alert, match_id)
        # Phase 31: surface not-yet-promoted potential fights so the
        # director's PRE_COMBAT intake has a production caller.
        await self._emit_potential_fights(match_id)
        if self.story_flagger is None:
            return
        for fight in active:
            fight_id = fight.get("fight_id")
            if not fight_id or fight_id in self._known_fight_ids:
                continue
            self._known_fight_ids.add(fight_id)
            await self.story_flagger.on_fight_promoted(
                match_id,
                [str(t) for t in fight.get("teams", [])],
                team_alive=dict(self._team_alive),
            )

    async def _raise_flags(self, flag: Optional[Dict[str, Any]]) -> None:
        if flag is None:
            return
        self.stats.flags_raised += 1
        if self._flag_sink is not None:
            try:
                await self._flag_sink(flag)
            except Exception as exc:
                logger.error(
                    "anti_cheat_flag_persist_failed", error=scrub_db_error_text(exc)[:200]
                )
                self.unsaved_flags.append(flag)
        else:
            self.unsaved_flags.append(flag)
        try:
            await self._bus.publish(
                event_type="anti_cheat.flagged",
                data=flag,
                priority=EventPriority.HIGH,
                source=SUBSCRIBER_ID,
                match_id=flag.get("match_id"),
            )
        except Exception:  # pragma: no cover - defensive
            pass

    # ── status ───────────────────────────────────────────────────

    def snapshot(self) -> Dict[str, Any]:
        fights = []
        try:
            fights = self.fight_detector.get_active_fights()
        except Exception:  # pragma: no cover - defensive
            pass
        return {
            "running": self._started,
            "subscriber_id": SUBSCRIBER_ID,
            "event_types": list(VISION_EVENT_TYPES),
            "default_slot": self.default_slot,
            "px_per_meter": self.px_per_meter,
            "proximity_units": (
                "meters (calibrated scale)" if self.px_per_meter
                else "minimap_pixels (uncalibrated — proximity not fed "
                "to the fight detector)"
            ),
            "stats": {
                "received": self.stats.received,
                "attributed": self.stats.attributed,
                "dropped_unmapped_slot": self.stats.dropped_unmapped,
                "dropped_no_slot": self.stats.dropped_no_slot,
                "handler_errors": self.stats.handler_errors,
                "by_type": dict(self.stats.by_type),
                "flags_raised": self.stats.flags_raised,
                "last_error": self._last_error,
            },
            "active_fights": fights,
            "team_alive": dict(self._team_alive),
            "team_counters": self._team_counters,
            # Phase 24 (task 8): latest observed-slot status — real
            # values from hp_update / team_status_update, null when
            # unknown. W3's frontend consumes exactly this shape.
            "observed": {
                "team_id": self._observed["team_id"],
                "team_name": self._observed["team_name"],
                "slot_number": self._observed["slot_number"],
                "hp": dict(self._observed["hp"]) or None,
                "boost": dict(self._observed["boost"]) or None,
                "alive_count": self._observed["alive_count"],
                "team_status": self._observed["team_status"],
                "updated_at": self._observed["updated_at"],
            },
            "zone": self.zone_state.snapshot(),
            "story_flagger": (
                self.story_flagger.snapshot() if self.story_flagger else None
            ),
            "anti_cheat_flags_buffered": len(self.unsaved_flags),
        }

    # ── Phase 24 intel queries (API surface) ─────────────────────

    def intel_rotations(self) -> Dict[str, Any]:
        return self.derivations.rotations.snapshot(
            self._clock(), self.zone_state.team_zone_distances
        )

    def intel_fights(self) -> Dict[str, Any]:
        now = self._clock()
        try:
            active = self.fight_detector.get_active_fights()
        except Exception:  # pragma: no cover - defensive
            active = []
        return {
            "heat": self.derivations.fights.heat_snapshot(now),
            "alerts": self.derivations.recent_alerts(
                {"third_party", "gatekeep"}
            ),
            "active_fights": active,
        }

    def intel_airdrops(self) -> Dict[str, Any]:
        return {"airdrops": self.derivations.airdrops.snapshot()}

    def intel_knocks(self) -> Dict[str, Any]:
        return self.derivations.knocks.snapshot(self._clock())

    def intel_zones(self) -> Dict[str, Any]:
        return self.zone_state.zone_pull_snapshot()


# ── production wiring ────────────────────────────────────────────

_service: Optional[VisionIntelligenceService] = None


def get_vision_intelligence_service() -> Optional[VisionIntelligenceService]:
    """The process-wide service built by build_vision_intelligence_service."""
    return _service


def build_vision_intelligence_service(
    bus: EventBus,
) -> VisionIntelligenceService:
    """Build the production service (DB slot resolver, DB flag sink,
    DB-backed story flagger) and register it as the process singleton.

    Called from app/main.py's lifespan after the event bus connects.
    Every collaborator degrades honestly: no DB -> slot resolution
    fails closed (events dropped as unmapped); story generation uses
    the real StoryService over short-lived sessions.
    """
    global _service
    from app.db.session import AsyncSessionLocal

    from .attribution import DbSlotResolver

    async def _flag_sink(flag: Dict[str, Any]) -> None:
        from app.api.v1.anti_cheat.service import AntiCheatFlagService

        async with AsyncSessionLocal() as session:
            await AntiCheatFlagService(session).record_flag(flag)

    async def _story_generator(match_id, types, context):
        from app.api.v1.stories.service import StoryService

        async with AsyncSessionLocal() as session:
            stories = await StoryService(session).generate(
                match_id=match_id,
                types=types,
                context=context,
                tournament_id=context.get("tournament_id"),
            )
        return [
            {
                "id": s.id,
                "type": s.story_type,
                "title": s.title,
                "body": s.body,
                "data": s.data or {},
            }
            for s in stories
        ]

    async def _story_trigger(story_id: str, username: str):
        from app.api.v1.stories.service import StoryService

        async with AsyncSessionLocal() as session:
            return await StoryService(session).trigger(story_id, username=username)

    def _director_mode() -> str:
        from app.services.director_service import director_service

        return str(director_service.snapshot().get("mode") or "manual")

    async def _publish(event_type: str, data: Dict[str, Any]) -> None:
        if getattr(bus, "_running", False):
            await bus.publish(
                event_type=event_type,
                data=data,
                source="vision_intelligence",
                match_id=data.get("match_id"),
            )

    flagger = StoryAutoFlagger(
        generator=_story_generator,
        trigger=_story_trigger,
        mode_provider=_director_mode,
        publish=_publish,
    )
    _service = VisionIntelligenceService(
        bus=bus,
        slot_resolver=DbSlotResolver(AsyncSessionLocal),
        story_flagger=flagger,
        flag_sink=_flag_sink,
    )
    return _service
