"""Phase 45 C5 (API/core complete-read audit) regression tests.

Each test pins a bug found by reading the assigned chunk line by line;
all were written failing-first against the pre-fix code.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# ── core/match_state ──────────────────────────────────────────────────


def test_match_finishes_from_final_circle():
    from app.core.match_state import MatchPhase, MatchStateMachine

    m = MatchStateMachine("m1")
    m.transition_to(MatchPhase.LIVE)
    m.state.update_zone(phase=8, center_x=0, center_y=0, radius=10)
    m.state.update_teams_alive(1)
    m.check_auto_transitions()
    # One team left in the final circle: the match is over, not stuck
    # in FINAL_CIRCLE forever.
    assert m.state.phase == MatchPhase.FINISHED


def test_kill_event_extra_cannot_override_identity_fields():
    from app.core.match_state import MatchState

    s = MatchState(match_id="m1")
    ev = s.add_kill_event(
        "killer", "victim", "M416", event_id="forged", timestamp=0
    )
    assert ev["timestamp"] != 0
    assert ev["killer_id"] == "killer"
    assert ev["event_id"] != "forged"


# ── analytics/points_calculator ───────────────────────────────────────


def test_most_kills_bonus_counts_in_team_totals():
    from app.analytics.points_calculator import PointsCalculator

    calc = PointsCalculator()
    breakdown = calc.calculate_match_points(
        "match-1",
        [
            {"team_id": "a", "team_name": "A", "placement": 2, "kills": 10},
            {"team_id": "b", "team_name": "B", "placement": 1, "kills": 1,
             "players_lost": 2},
        ],
    )
    # Breakdown awards the most-kills bonus to A...
    assert breakdown["a"]["bonus_points"] >= 3
    # ...so the standings totals must include it too.
    tp = calc.get_team_points("a")
    assert tp.total_bonus_points == breakdown["a"]["bonus_points"]
    assert tp.grand_total == breakdown["a"]["total"]


def test_first_ranking_has_no_fabricated_rank_drop():
    from app.analytics.points_calculator import PointsCalculator

    calc = PointsCalculator()
    calc.calculate_match_points(
        "match-1",
        [
            {"team_id": "a", "placement": 1, "kills": 5, "players_lost": 1},
            {"team_id": "b", "placement": 2, "kills": 1},
            {"team_id": "c", "placement": 3, "kills": 0},
        ],
    )
    for team in calc.get_rankings():
        assert team.rank_change == 0


# ── analytics/leaderboard_generator ───────────────────────────────────


def test_leaderboard_first_appearance_no_rank_drop():
    from app.analytics.leaderboard_generator import LeaderboardGenerator

    gen = LeaderboardGenerator()
    lb = gen.generate_overall(
        {
            "a": {"team_name": "A", "grand_total": 30},
            "b": {"team_name": "B", "grand_total": 20},
            "c": {"team_name": "C", "grand_total": 10},
            "d": {"team_name": "D", "grand_total": 5},
        }
    )
    for entry in lb.entries:
        assert entry.rank_change == 0
        assert entry.is_highlighted is False


# ── analytics/trend_analyzer ──────────────────────────────────────────


def test_trend_keeps_subject_identity_and_placement_direction():
    from app.analytics.trend_analyzer import TrendAnalyzer, TrendType

    ta = TrendAnalyzer()
    # Placement improves: 6 -> 3 (lower is better).
    for i, placement in enumerate([6, 6, 6, 6, 6, 3, 3, 3, 3, 3]):
        ta.record_performance(
            subject_id="team-9",
            subject_name="Soul",
            subject_type="team",
            match_id=f"m{i}",
            stats={"placement": placement},
        )
    trend = ta.analyze("team-9", metric="placement", window=5)
    assert trend is not None
    assert trend.subject_name == "Soul"
    assert trend.subject_type == "team"
    assert trend.trend_type in (TrendType.IMPROVING, TrendType.BREAKOUT, TrendType.PEAKING)


def test_get_trends_limit_zero_returns_nothing():
    from app.analytics.trend_analyzer import TrendAnalyzer

    ta = TrendAnalyzer()
    for i in range(6):
        ta.record_performance("t", "T", "team", f"m{i}", {"kills": i})
    ta.analyze("t", metric="kills")
    assert ta.get_trends("t", limit=0) == []


# ── analytics/comparative_analysis ────────────────────────────────────


def test_missing_placement_does_not_win_comparison():
    from app.analytics.comparative_analysis import ComparativeAnalyzer

    comp = ComparativeAnalyzer().compare_teams(
        {"team_id": "a", "team_name": "A"},  # no avg_placement recorded
        {"team_id": "b", "team_name": "B", "avg_placement": 3.0},
    )
    placement = comp.metrics["Placement"]
    assert placement["advantage"] not in ("a",)
    assert "Placement" not in comp.subject_a_advantages


# ── analytics/zone_efficiency ─────────────────────────────────────────


def test_zone_efficiency_survives_invalid_distance_and_danger():
    from app.analytics.zone_efficiency import compute_zone_efficiency

    # distance -200 used to divide by zero; danger 500 is out of range.
    score = compute_zone_efficiency(
        [{"in_zone": False, "distance_to_edge": -200, "danger_level": 500}]
    )
    assert score is not None
    assert 0.0 <= score <= 100.0


# ── env_utils / storage ───────────────────────────────────────────────


def test_env_positive_float_rejects_infinity(monkeypatch):
    from app.env_utils import env_positive_float

    monkeypatch.setenv("AEGIS_TEST_KNOB", "inf")
    assert env_positive_float("AEGIS_TEST_KNOB") is None


def test_storage_unknown_backend_is_not_silently_local(monkeypatch):
    from app.storage.base import get_storage

    monkeypatch.setenv("STORAGE_BACKEND", "s3-typo")
    with pytest.raises(ValueError):
        get_storage()


def test_storage_empty_key_rejected(tmp_path):
    from app.storage.base import LocalDiskStorage

    store = LocalDiskStorage(base_dir=tmp_path)
    with pytest.raises(ValueError):
        store.exists("")


# ── analysis: zone ingest source spoofing ─────────────────────────────


async def test_zone_ingest_extra_cannot_spoof_source():
    from app.analysis.schemas import ZoneIngestRequest
    from app.analysis.service import ZoneService

    db = MagicMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    payload = ZoneIngestRequest(
        match_id="m1",
        phase_number=1,
        center_x=0,
        center_y=0,
        radius=100,
        timestamp_ms=0,
        source="simulator",
        extra={"source": "feed"},
    )
    await ZoneService(db).record_zone_phase(payload)
    row = db.add.call_args[0][0]
    assert row.meta["source"] == "simulator"


# ── anti-cheat: tournament_id persistence ─────────────────────────────


async def test_anti_cheat_flag_keeps_tournament_id():
    from app.api.v1.anti_cheat.service import AntiCheatFlagService

    db = MagicMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    row = await AntiCheatFlagService(db).record_flag(
        {
            "match_id": "m1",
            "tournament_id": "tour-1",
            "check_name": "aim",
            "confidence_score": "not-a-number",
            "evidence": ["not", "a", "dict"],
        }
    )
    assert row.tournament_id == "tour-1"
    assert row.confidence_score == 0.0
    assert row.evidence == {}


# ── predictions: delta across per-request service instances ───────────


class _FakeProvider:
    def __init__(self):
        self.teams = [
            {"team_id": "t1", "team_name": "A", "alive_count": 4,
             "kills": 0, "in_zone": True},
            {"team_id": "t2", "team_name": "B", "alive_count": 4,
             "kills": 0, "in_zone": True},
        ]

    async def get_live_teams(self, match_id):
        return [dict(t) for t in self.teams]

    async def get_team_match_results(self, team_id, limit=5):
        return None

    async def get_head_to_head(self, a, b, kind="team"):
        return None

    async def get_zone_context(self, match_id):
        return None


async def test_prediction_delta_survives_new_service_instance():
    from app.api.v1.predictions.service import PredictionService

    provider = _FakeProvider()
    match_id = "phase45-c5-delta-match"
    first = await PredictionService(provider=provider).win_probability(match_id)
    assert first is not None
    assert all(t["delta"] is None for t in first["teams"])

    provider.teams[0]["kills"] = 20  # t1 surges
    # The router builds a NEW service per request; delta must still work.
    second = await PredictionService(provider=provider).win_probability(match_id)
    assert second is not None
    deltas = {t["team_id"]: t["delta"] for t in second["teams"]}
    assert deltas["t1"] is not None and deltas["t1"] > 0
    assert deltas["t2"] is not None and deltas["t2"] < 0


# ── dossiers: unknown player not duplicated under every team ──────────


def test_fight_detail_unknown_player_appears_once():
    from app.dossiers.service import FightService

    fight = SimpleNamespace(
        id="f1", match_id="m1", map_name="Erangel",
        start_timestamp_ms=0, end_timestamp_ms=60_000,
        team_ids=["ta", "tb"], player_ids=["ghost"],
        location_x=None, location_y=None, intensity_score=0.5,
        winner_team_id=None, total_kills=0, total_knocks=0,
        utility_used={},
    )
    detail = FightService(db=MagicMock())._detail(fight, {}, {}, [])
    appearances = sum(
        1 for team in detail.teams for p in team.players
        if p.player_id == "ghost"
    )
    assert appearances == 1


# ── tournament: exactly one active ────────────────────────────────────


async def test_creating_active_tournament_demotes_others():
    from app.api.v1.tournament.schemas import TournamentCreate
    from app.api.v1.tournament.service import TournamentService

    created = SimpleNamespace(
        id="new", name="Cup", slug="cup", description=None, status="active",
        start_date=None, end_date=None, total_matches=0, points_per_kill=1,
        placement_points={}, rules={}, prize_pool=None, organizer=None,
        is_public=True,
    )
    repo = MagicMock()
    repo.get_by_slug = AsyncMock(return_value=None)
    repo.create = AsyncMock(return_value=created)
    repo.deactivate_others = AsyncMock(return_value=1)
    service = TournamentService(db=MagicMock(), repo=repo)
    await service.create_tournament(
        TournamentCreate(name="Cup", status="active")
    )
    repo.deactivate_others.assert_awaited_once_with("new")


# ── users: whitespace email / password-reset session revocation ──────


def test_whitespace_email_falls_back_to_synthetic():
    from app.api.v1.users.service import UserService

    row = UserService(db=MagicMock())._build_user_row(
        username="obs01",
        password_hash="x",
        role="observer",
        tournament_id=None,
        team_id="t1",
        email="   ",
        full_name=None,
        created_by=None,
    )
    assert row.email == "obs01@aegis.local"


async def test_password_reset_revokes_live_sessions(monkeypatch):
    from app.api.v1.users import service as users_service

    user = SimpleNamespace(
        id="u1", hashed_password="old", failed_login_attempts=3,
        locked_until=None, is_active=True,
    )
    svc = users_service.UserService(db=MagicMock())
    svc.db.flush = AsyncMock()
    svc.get_user = AsyncMock(return_value=user)
    revoke = AsyncMock()
    monkeypatch.setattr(users_service.ws_sessions, "revoke_user", revoke)
    monkeypatch.setattr(
        users_service.security_manager, "hash_password", lambda pw: "new-hash"
    )
    await svc.patch_user("u1", password="brand-new-password")
    revoke.assert_awaited_once_with("u1")


# ── stories: invalid-only settings PUT must not wipe existing ─────────


async def test_story_settings_invalid_only_does_not_wipe():
    from fastapi import HTTPException

    from app.api.v1.stories.service import StoryService

    db = MagicMock()
    existing = [SimpleNamespace(story_type="comeback")]
    result = MagicMock()
    result.scalars.return_value.all.return_value = existing
    db.execute = AsyncMock(return_value=result)
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    with pytest.raises(HTTPException):
        await StoryService(db).upsert_settings(
            None,
            [{"story_type": "not-a-real-type", "template": "x",
              "animation_style": "y"}],
        )
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


# ── cluster: register failure degrades to standalone, never raises ────


async def test_cluster_start_register_failure_is_standalone(monkeypatch):
    import redis.asyncio as redis_lib

    from app.cluster.registry import NodeRegistry

    client = MagicMock()
    client.ping = AsyncMock(return_value=True)
    pipe = MagicMock()
    pipe.execute = AsyncMock(side_effect=ConnectionError("boom"))
    client.pipeline = MagicMock(return_value=pipe)
    monkeypatch.setattr(redis_lib, "from_url", lambda *a, **k: client)

    registry = NodeRegistry(redis_url="redis://localhost:6379/0", roles=["api"])
    await registry.start()  # docstring: never raises
    assert registry.standalone is True
    nodes = await registry.list_nodes()
    assert len(nodes) == 1 and nodes[0]["standalone"] is True


# ── teams router: observer scope applied before pagination ────────────


async def test_observer_team_list_not_emptied_by_pagination():
    from app.api.v1.teams import router as teams_router
    from app.api.v1.teams.schemas import TeamResponse

    all_teams = [
        TeamResponse(id=f"t{i}", name=f"Team {i}") for i in range(10)
    ]

    class FakeService:
        async def list_teams(self, skip=0, limit=100):
            return all_teams[skip:skip + limit]

    # Observer assigned t9 asks for the first page of 2: their own team
    # must still be visible (scope first, then paginate).
    result = await teams_router.list_teams(
        skip=0, limit=2, service=FakeService(), scope="t9"
    )
    assert [t.id for t in result["data"]] == ["t9"]
