# backend/tests/unit/test_phase41_b3b_live_path.py
"""Phase 41 Batch 3B — live-path small fixes (L-6, L-2, L-7).

L-6 (highest value): simulator/demo events must NEVER accumulate into
an open real match. The leak shapes covered here are the real
publishers, not just the triage wording:

* ``app/main.py`` match simulator publishes ``kill_event`` /
  ``knock_event`` with bus ``source="simulator"`` and NO ``source`` /
  ``match_id`` inside ``data`` — ``live_stats.handle_record`` used to
  fall back to ``_current_match_id`` and credit the open real match.
* Feed-adapter ingest stamps bus ``source="feed_adapter:simulator"``
  and (kill/knock only) ``data["source"]="simulator"``; a simulator
  ``team_wipe_event`` payload carries no data source at all.
* A simulator ``match_end`` must not seal/end the real match, and a
  simulator ``match_start`` must not become the current match.

Real spectator sources (vision killfeed, spotter) must still count —
the filter is a non-live denylist, not an allowlist.

L-2: pilot kill-switch unknown (``None`` — no PilotControl wired)
reads fail-CLOSED, never as enabled: ``behaviour_for`` returns
``off_kill_switch`` for every mode, and the approve/override gate
(``_control_allows``) plus ``set_kill_switch`` agree.

L-7: HP-drop fight-signal confidence is a named heuristic weight
(not a measured probability); values/behaviour unchanged.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from app.agents.base_agent import AgentConfig
from app.agents.fight_agents import fight_detector as fd_module
from app.agents.fight_agents.fight_detector import FightDetector
from app.analytics.points_calculator import PointsCalculator
from app.services.live_stats import LiveStatsService
from app.services.observer_pilot.service import ObserverPilotService

pytestmark = pytest.mark.unit

MATCH = "real-match-1"
T0 = 1_000.0


# ── L-6 fakes ────────────────────────────────────────────────────


class FakeBus:
    """Captures the live_stats subscription; deliver() invokes it."""

    def __init__(self) -> None:
        self.subs: Dict[str, Any] = {}

    def subscribe(self, subscriber_id, callback, event_types, **kwargs):
        self.subs[subscriber_id] = (callback, list(event_types))
        return subscriber_id

    def unsubscribe(self, subscriber_id):
        self.subs.pop(subscriber_id, None)
        return True

    async def deliver(
        self,
        event_type: str,
        data: Dict[str, Any],
        *,
        match_id: Optional[str] = MATCH,
        source: Optional[str] = "system",
    ) -> None:
        record = SimpleNamespace(
            event=SimpleNamespace(
                event_id=str(uuid.uuid4()),
                event_type=event_type,
                data=data,
                match_id=match_id,
                source=source,
                timestamp_ms=int(T0 * 1000),
            )
        )
        for callback, types in list(self.subs.values()):
            if event_type in types:
                await callback(record)


class SpyFlusher:
    def __init__(self) -> None:
        self.calls: List[Any] = []

    async def __call__(self, match_id: str, rows: List[Dict[str, Any]]) -> str:
        self.calls.append((match_id, [dict(r) for r in rows]))
        return "written"


def make_live_stats():
    bus = FakeBus()
    spy = SpyFlusher()
    calculator = PointsCalculator()
    calculator.configure_from_tournament(
        {"id": "tour-test", "points_per_kill": 1, "placement_points": {"1": 10}}
    )
    svc = LiveStatsService(
        bus=bus, points_calculator=calculator, flusher=spy, flush_every=10
    )
    svc.start()
    return svc, bus, spy


def real_kill(eid: str, killer: str = "RealPlayer") -> Dict[str, Any]:
    return {
        "id": eid,
        "timestamp": T0 + 100,
        "match_id": MATCH,
        "killer": killer,
        "killerTeam": "team-real",
        "victim": "RealVictim",
        "victimTeam": "team-other",
        "weapon": "M416",
        "isKnock": False,
        "source": "vision_killfeed",
    }


async def open_real_match(bus: FakeBus) -> None:
    await bus.deliver(
        "match_start",
        {"id": "ms-1", "timestamp": T0, "match_id": MATCH},
        source="feed_adapter:vision",
    )


def finishes(svc: LiveStatsService, player: str) -> int:
    for row in svc.player_snapshot(MATCH):
        if row["player_id"] == player:
            return row["finishes"]
    return 0


@pytest.mark.asyncio
async def test_l6_simulator_bus_source_kill_does_not_leak_into_open_real_match():
    """The main.py shape: bus source='simulator', data has neither
    source nor match_id — the _current_match_id fallback leak."""
    svc, bus, _spy = make_live_stats()
    await open_real_match(bus)
    await bus.deliver("kill_event", real_kill("real-1"),
                      source="feed_adapter:vision")
    assert finishes(svc, "RealPlayer") == 1
    counted_before = svc.stats.counted

    await bus.deliver(
        "kill_event",
        {  # exactly the simulator kill_event shape (no source/match_id)
            "id": "sim-1",
            "killer": "SimPlayer",
            "killerTeam": "team-sim",
            "victim": "SimVictim",
            "victimTeam": "team-other",
            "weapon": "AKM",
            "isKnock": False,
            "timestamp": T0 + 101,
        },
        match_id=None,
        source="simulator",
    )

    assert finishes(svc, "SimPlayer") == 0
    assert finishes(svc, "RealPlayer") == 1
    assert svc.stats.counted == counted_before
    assert svc.stats.non_live_source_dropped == 1
    assert svc.snapshot()["stats"]["non_live_source_dropped"] == 1
    # The simulator team never enters the real standings.
    team_ids = {r["team_id"] for r in svc.live_standings(MATCH)["standings"]}
    assert "team-sim" not in team_ids


@pytest.mark.asyncio
async def test_l6_data_source_and_feed_adapter_prefix_variants_dropped():
    svc, bus, _spy = make_live_stats()
    await open_real_match(bus)

    # Feed-adapter simulator kill: data source + prefixed bus source,
    # explicit REAL match_id (hybrid DEMO + real feed).
    data = real_kill("sim-2", killer="SimPlayer")
    data["source"] = "simulator"
    await bus.deliver("kill_event", data, source="feed_adapter:simulator")
    # Demo-marked knock.
    data = real_kill("demo-1", killer="DemoPlayer")
    data["source"] = "demo"
    data["isKnock"] = True
    await bus.deliver("knock_event", data, source="demo")
    # Simulator team_wipe: payload carries NO data source; only the
    # prefixed bus source identifies it.
    await bus.deliver(
        "team_wipe_event",
        {"id": "sim-wipe", "team": "team-real", "timestamp": T0 + 102},
        source="feed_adapter:simulator",
    )

    assert finishes(svc, "SimPlayer") == 0
    assert svc.player_snapshot(MATCH) == []
    standings = svc.live_standings(MATCH)["standings"]
    assert all(not r["eliminated"] for r in standings)
    assert svc.stats.non_live_source_dropped == 3


@pytest.mark.asyncio
async def test_l6_simulator_match_end_does_not_seal_real_match():
    svc, bus, spy = make_live_stats()
    await open_real_match(bus)
    await bus.deliver("kill_event", real_kill("real-1"),
                      source="feed_adapter:vision")

    await bus.deliver(
        "match_end",
        {"id": "sim-end", "timestamp": T0 + 200},
        match_id=None,
        source="simulator",
    )
    assert svc.live_standings(MATCH)["match_ended"] is False
    assert spy.calls == []  # no final flush triggered by the simulator

    # Real stream still accumulates afterwards (not sealed).
    await bus.deliver("kill_event", real_kill("real-2"),
                      source="feed_adapter:vision")
    assert finishes(svc, "RealPlayer") == 2
    assert svc.stats.non_live_source_dropped == 1


@pytest.mark.asyncio
async def test_l6_simulator_match_start_never_becomes_current_match():
    svc, bus, _spy = make_live_stats()
    await bus.deliver(
        "match_start",
        {"id": "sim-start", "timestamp": T0},
        match_id=None,
        source="simulator",
    )
    assert svc.snapshot()["current_match_id"] is None
    assert svc.snapshot()["matches_tracked"] == 0
    assert svc.stats.non_live_source_dropped == 1


@pytest.mark.asyncio
async def test_l6_real_sources_still_count():
    """Denylist, not allowlist: vision + spotter events still count."""
    svc, bus, _spy = make_live_stats()
    await open_real_match(bus)
    await bus.deliver("kill_event", real_kill("real-1"),
                      source="feed_adapter:vision")
    spotter = real_kill("real-2", killer="SpotterSeen")
    spotter["source"] = "spotter"
    await bus.deliver("kill_event", spotter, source="feed_adapter:vision")
    assert finishes(svc, "RealPlayer") == 1
    assert finishes(svc, "SpotterSeen") == 1
    assert svc.stats.non_live_source_dropped == 0


# ── L-2 pilot kill-switch fail-closed ────────────────────────────


@pytest.mark.parametrize(
    "mode,grabbed",
    [
        ("full_auto", False),
        ("clone", False),
        ("clone", True),
        ("semi_auto", False),
        ("manual", False),
        ("unknown_mode", False),
    ],
)
def test_l2_unknown_kill_switch_is_off_for_every_mode(mode, grabbed):
    assert ObserverPilotService.behaviour_for(mode, grabbed, None) == (
        "off_kill_switch"
    )


def test_l2_known_kill_switch_states_unchanged():
    assert ObserverPilotService.behaviour_for("full_auto", False, True) == (
        "auto_execute"
    )
    assert ObserverPilotService.behaviour_for("semi_auto", False, True) == "suggest"
    assert ObserverPilotService.behaviour_for("manual", False, True) == "shadow"
    assert ObserverPilotService.behaviour_for("full_auto", False, False) == (
        "off_kill_switch"
    )


def test_l2_service_without_control_fails_closed_everywhere():
    service = ObserverPilotService(mode_provider=lambda: ("full_auto", False))
    assert service.kill_switch_enabled() is None  # still reported honestly
    status = service.status()
    assert status["behaviour"] == "off_kill_switch"
    assert status["kill_switch"] == {
        "enabled": None,
        "disabled_slots": [],
        "control_wired": False,
    }
    # Approve/override gate agrees with behaviour_for.
    assert service._control_allows(1) is False
    # Nothing to flip: enabling must not report enabled.
    assert service.set_kill_switch(True) is False
    assert service.set_kill_switch(False) is False


@pytest.mark.asyncio
async def test_l2_override_blocked_when_control_unwired():
    service = ObserverPilotService(mode_provider=lambda: ("full_auto", False))
    result = await service.override(1, 1, by="operator")
    assert result["status"] == "blocked_kill_switch"
    assert result["executed"] is False
    assert result["taps_sent"] == 0


# ── L-7 HP-drop confidence constants ─────────────────────────────


def _detector() -> FightDetector:
    bus = AsyncMock()
    bus.publish = AsyncMock(return_value="test-event-id")
    bus.subscribe = Mock(return_value="subscriber-id")
    bus.unsubscribe = Mock(return_value=True)
    return FightDetector(
        config=AgentConfig(agent_id="fight_detector", agent_type="fight_detector"),
        event_bus=bus,
    )


def test_l7_hp_drop_confidence_named_heuristic_weights():
    assert fd_module.HP_DROP_CONFIDENCE_ATTRIBUTED == 0.9
    assert fd_module.HP_DROP_CONFIDENCE_UNATTRIBUTED == 0.5


def test_l7_hp_drop_signal_confidence_behaviour_unchanged():
    detector = _detector()
    captured = []
    detector.process_signal = lambda signal: captured.append(signal) or None

    detector.process_hp_change(
        player_id="p1", team_id="team-a", old_hp=100, new_hp=60,
        source_player_id="p9", source_team_id="team-b", timestamp=T0,
    )
    detector.process_hp_change(
        player_id="p2", team_id="team-a", old_hp=100, new_hp=60,
        timestamp=T0,
    )
    assert [s.confidence for s in captured] == [0.9, 0.5]
