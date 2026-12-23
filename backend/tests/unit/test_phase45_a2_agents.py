"""Phase 45 A2 — agents second half (files 30-58) complete-read audit.

Each test pins a real logic bug found reading the chunk line by line;
all were written failing-first against HEAD 4ca5909.
"""

import asyncio
import time

import pytest

from app.agents.base_agent import AgentConfig


def _cfg():
    return AgentConfig(agent_type="phase45_test")


# ---------------------------------------------------------------- live path

def test_utility_healing_not_double_counted():
    from app.agents.team_agents.utility_tracker import UtilityTracker, UtilityType

    ut = UtilityTracker(_cfg(), None, team_id="t1")
    ut.record_healing("p1", "P1", UtilityType.FIRST_AID, 75, 0.0, 0.0)
    assert ut.team_stats.total_healing == 75
    assert ut.player_stats["p1"].healing_done == 75


def test_win_probability_missing_in_zone_gets_no_zone_bonus():
    from app.agents.prediction_agents.win_probability import (
        score_live_win_probability,
    )

    scored = score_live_win_probability([
        {"team_id": "a", "team_name": "A", "alive_count": 4, "kills": 0},
        {"team_id": "b", "team_name": "B", "alive_count": 4, "kills": 0,
         "in_zone": True},
    ])
    by_id = {s["team_id"]: s for s in scored}
    # Unknown zone status must not fabricate the +5 in-zone bonus
    # (storyteller heuristic treats missing in_zone as no bonus).
    assert by_id["a"]["breakdown"]["base"] == 12.0
    assert by_id["b"]["breakdown"]["base"] == 17.0


def test_win_probability_missing_team_id_skipped_not_none_string():
    from app.agents.prediction_agents.win_probability import (
        score_live_win_probability,
    )

    scored = score_live_win_probability([
        {"team_name": "Ghost", "alive_count": 4, "kills": 9, "in_zone": True},
        {"team_id": "b", "team_name": "B", "alive_count": 4, "kills": 0,
         "in_zone": True},
    ])
    assert [s["team_id"] for s in scored] == ["b"]


def test_team_tracker_alive_count_matches_roster():
    from app.agents.team_agents.team_tracker import TeamTracker, PlayerState

    tt = TeamTracker(_cfg(), None, "t1", "Team", "TM", player_names=["A", "B"])
    assert tt.team.alive_count == 2
    for p in list(tt.team.players):
        tt.update_player_state(p.player_id, PlayerState.DEAD)
    assert tt.team.alive_count == 0
    assert tt.team.is_eliminated() is True


# ---------------------------------------------------------------- narrative

def test_comeback_missing_data_does_not_fabricate():
    from app.agents.narrative_agents.comeback_detector import ComebackDetector

    cd = ComebackDetector(_cfg(), None)
    # No placements supplied: must not invent #16 -> #1.
    assert cd.detect_comeback("placement_improvement", {}, {}) is None
    # No enemy count supplied: must not invent a 1v4 clutch.
    assert cd.detect_comeback("clutch_win", {}, {}) is None
    # Real data still detects.
    story = cd.detect_comeback(
        "placement_improvement",
        {"previous_placement": 14, "current_placement": 3, "team_name": "X"},
        {},
    )
    assert story is not None


def test_rivalry_swapped_order_and_unknown_winner():
    from app.agents.narrative_agents.rivalry_tracker import RivalryTracker

    rt = RivalryTracker(_cfg(), None)
    rt.record_encounter("a", "b", "A", "B", winner="a")
    # Same pair, arguments swapped, b wins: record must be 1-1, streak -1.
    r = rt.record_encounter("b", "a", "B", "A", winner="b")
    assert (r.team_a_wins, r.team_b_wins) == (1, 1)
    assert r.streak == -1
    # Unknown winner (draw / third party) must not flip the streak to b.
    r = rt.record_encounter("a", "b", "A", "B", winner="someone_else")
    assert (r.team_a_wins, r.team_b_wins) == (1, 1)
    assert r.streak == -1


def test_storyline_resolve_stays_resolved():
    from app.agents.narrative_agents.storyline_builder import (
        StoryArc, StorylineBuilder, StorylineStatus,
    )

    sb = StorylineBuilder(_cfg(), None)
    s = sb.create_storyline(StoryArc.UNDERDOG_RISING, "TeamX")
    sb.resolve_storyline(s.storyline_id, "Won the final")
    assert s.status == StorylineStatus.RESOLVED
    assert sb.storyline_history[-1].status == StorylineStatus.RESOLVED


# ---------------------------------------------------------------- observer (dormant stack)

def test_cinematic_hard_cut_shows_current_not_previous():
    from app.agents.observer_agents.cinematic_controller import (
        CinematicController, TransitionType,
    )

    cc = CinematicController(_cfg(), None)
    cc.camera.position_x = 10.0
    asyncio.run(cc.apply_transition(TransitionType.CUT))
    cc.camera.position_x = 99.0  # cut target
    state = cc.get_current_camera_state()
    assert state["position"]["x"] == 99.0
    assert state["transition_progress"] == 1.0


class _FakeBus:
    def __init__(self):
        self.published = []

    def subscribe(self, **kwargs):
        pass

    async def publish(self, **kwargs):
        self.published.append(kwargs)


def test_director_team_eliminated_event_does_not_crash():
    from app.agents.observer_agents.director_ai import ObserverDirector
    from app.core.event_bus import BaseEvent, EventRecord

    d = ObserverDirector(_cfg(), _FakeBus())
    assert d.director_state.teams_alive == 16
    record = EventRecord(event=BaseEvent(
        event_type="team_eliminated", data={"team_id": "t9"}))
    asyncio.run(d.handle_event(record))
    assert d.director_state.teams_alive == 15


def test_director_playbook_cinematic_shot_action_handled():
    from app.agents.observer_agents.director_ai import ObserverDirector

    d = ObserverDirector(_cfg(), _FakeBus())
    asyncio.run(d._execute_playbook_action(
        {"type": "cinematic_shot", "reason": "final circle"}))
    assert d.director_state.current_scene is not None
    assert d.director_state.current_scene.feed_type.value == "cinematic"


def test_safety_lock_never_shortened_by_later_shorter_lock():
    from app.agents.observer_agents.safety_controller import SafetyController

    sc = SafetyController(_cfg(), None)
    sc._apply_lock(12.0, "final zone")
    until = sc.safety_state.locked_until
    sc._apply_lock(6.0, "fight")
    assert sc.safety_state.locked_until >= until


def test_pov_select_best_is_idempotent():
    from types import SimpleNamespace

    from app.agents.observer_agents.pov_selector import (
        FeedType, POVCandidate, POVSelector,
    )

    sel = POVSelector(_cfg(), None)
    state = SimpleNamespace(zone_phase=0, teams_alive=16, active_fights={})
    cand = POVCandidate(feed_type=FeedType.FIGHT, priority_score=50.0,
                        is_fight=True, entertainment_score=50.0)
    first = sel.select_best_candidate([cand], state).priority_score
    second = sel.select_best_candidate([cand], state).priority_score
    assert first == second


# ---------------------------------------------------------------- referee

def test_rule_enforcer_map_and_device_checks_reachable():
    from app.agents.referee_agents.rule_enforcer import (
        RuleEnforcer, TournamentRules, ViolationType,
    )

    re_ = RuleEnforcer(_cfg(), None)
    re_.set_rules(TournamentRules(tournament_id="t", tournament_name="T"))
    v = re_.check_violation(
        ViolationType.MAP_EXPLOIT,
        {"player_id": "p1", "position": {"x": 99999, "y": 0},
         "map_bounds": {"min_x": 0, "max_x": 8000, "min_y": 0, "max_y": 8000}},
        {},
    )
    assert v is not None and v.violation_type == ViolationType.MAP_EXPLOIT
    v2 = re_.check_violation(
        ViolationType.DEVICE_TAMPERING,
        {"player_id": "p1", "tampering_type": "modified_client"}, {},
    )
    assert v2 is not None
    # AFK is tracked as delay abuse.
    v3 = re_.check_violation(
        ViolationType.DELAY_ABUSE,
        {"player_id": "p1", "inactivity_seconds": 999}, {},
    )
    assert v3 is not None


def test_dispute_appeal_does_not_duplicate_history():
    from app.agents.referee_agents.dispute_resolver import (
        DisputeResolver, DisputeType, ResolutionType,
    )

    dr = DisputeResolver(_cfg(), None)
    case = dr.file_dispute(DisputeType.POINTS_DISPUTE, "team1", "T1",
                           "title", "desc")
    assert dr.resolve_case(case.case_id, ResolutionType.UPHELD, "no")
    assert dr.appeal_case(case.case_id, "new evidence")
    # Appealed case is active again, not simultaneously in history.
    assert case.case_id in dr.active_cases
    assert all(c.case_id != case.case_id for c in dr.case_history)
    assert dr.get_stats()["total_cases"] == 1


# ---------------------------------------------------------------- team analysis

def test_positioning_formation_not_always_diamond():
    from app.agents.team_agents.positioning_analyzer import (
        FormationType, PositioningAnalyzer,
    )

    pa = PositioningAnalyzer(_cfg(), None, team_id="t1")
    # Three players clustered east, one far west: angles ~0,0,0,180 —
    # average angle diff is always 90 for 4 players, so the old check
    # called every 4-player formation a diamond.
    pa.update_player_position("p1", "P1", 30.0, 0.0)
    pa.update_player_position("p2", "P2", 31.0, 1.0)
    pa.update_player_position("p3", "P3", 29.0, -1.0)
    pa.update_player_position("p4", "P4", -30.0, 0.0)
    assert pa.positioning.formation != FormationType.DIAMOND


def test_rotation_second_point_average_speed():
    from app.agents.team_agents.rotation_analyzer import RotationPath

    path = RotationPath(team_id="t1")
    path.add_point(0.0, 0.0, 1000.0)
    path.add_point(30.0, 40.0, 1005.0)  # 50m in 5s = 10 m/s
    assert path.average_speed == pytest.approx(10.0)
    assert path.points[-1].speed == pytest.approx(10.0)


def test_team_memory_rotation_merge_weighted_average():
    from app.agents.team_agents.team_memory import TeamMemory

    tm = TeamMemory(_cfg(), None, team_id="t1", team_name="T1")
    tm.record_rotation(0, 0, 1000, 1000, speed=10.0, zone_phase=1,
                       was_successful=True)
    tm.record_rotation(10, 10, 1010, 1010, speed=20.0, zone_phase=1,
                       was_successful=False)
    patterns = list(tm.memory.rotation_patterns)
    assert len(patterns) == 1
    assert patterns[0].frequency == 2
    assert patterns[0].average_speed == pytest.approx(15.0)
    assert patterns[0].success_rate == pytest.approx(0.5)


def test_team_memory_fight_averages_across_fights():
    from app.agents.team_agents.team_memory import TeamMemory

    tm = TeamMemory(_cfg(), None, team_id="t1", team_name="T1")
    tm.record_fight(50.0, 10.0, {}, won=True)
    tm.record_fight(150.0, 30.0, {}, won=False)
    fp = tm.memory.fight_pattern
    assert fp.win_rate == pytest.approx(0.5)
    assert fp.average_duration == pytest.approx(20.0)
    assert fp.engagement_distance == pytest.approx(100.0)


def test_team_memory_player_averages_across_matches():
    from app.agents.team_agents.team_memory import TeamMemory

    tm = TeamMemory(_cfg(), None, team_id="t1", team_name="T1")
    tm.update_player_memory("p1", "P1", survival_time=100.0)
    tm.update_player_memory("p1", "P1", survival_time=300.0)
    pm = tm.memory.player_memories["p1"]
    assert pm.average_survival_time == pytest.approx(200.0)
    assert pm.matches_analyzed == 2


# ---------------------------------------------------------------- dormant predictors (logic only)

def test_fight_predictor_zone_advantage_symmetric():
    from app.agents.prediction_agents.fight_predictor import FightPredictor

    fp = FightPredictor(_cfg(), None)
    a_in_b_out = fp._calculate_positioning_advantage(
        {"in_zone": True}, {"in_zone": False}, {})
    a_out_b_in = fp._calculate_positioning_advantage(
        {"in_zone": False}, {"in_zone": True}, {})
    assert a_in_b_out == -a_out_b_in
    assert a_in_b_out > 0
