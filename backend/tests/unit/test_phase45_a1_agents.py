"""Phase 45 A1: agents first-half complete-read audit regression tests."""
import asyncio, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import pytest
from app.agents.base_agent import AgentConfig, AgentMetrics, BaseAgent
from app.agents.agent_registry import AgentRegistry

def bus():
    b = AsyncMock(); b.publish = AsyncMock(return_value="x")
    b.subscribe = Mock(return_value="s"); b.unsubscribe = Mock(return_value=True)
    return b
def mk(cls, **kw):
    return cls(config=AgentConfig(agent_id="a1", agent_type="t"), event_bus=bus(), **kw)

# base / registry
def test_metrics_success_resets_consecutive_errors():
    m = AgentMetrics(); m.record_error("x"); m.record_error("y")
    m.record_tick(1.0, success=True)
    assert m.consecutive_errors == 0

class _Agent(BaseAgent):
    async def setup(self): pass
    async def tick(self): pass
    async def handle_event(self, event): raise RuntimeError("boom")
    async def cleanup(self): pass

def test_process_pending_events_counts_failures_and_task_done():
    a = mk(_Agent)
    async def run():
        for i in range(15): a._event_queue.put_nowait(i)
        await a._process_pending_events()
        assert a._event_queue.qsize() == 5  # max 10 per tick even on failure
        assert a._event_queue._unfinished_tasks == 5
    asyncio.run(run())

def test_on_event_received_drops_when_full_not_blocks():
    a = mk(_Agent); a._event_queue = asyncio.Queue(maxsize=1); a._event_queue.put_nowait(1)
    asyncio.run(asyncio.wait_for(a._on_event_received(2), timeout=1))
    assert a.metrics.events_dropped == 1

def test_registry_mark_active_idempotent_and_heartbeat_grace():
    reg = AgentRegistry(bus()); a = mk(_Agent)
    reg.register("a1", "t", a); reg.mark_active("a1"); reg.mark_active("a1")
    reg.mark_inactive("a1"); reg.mark_inactive("a1")
    assert reg._total_started == 1 and reg._total_stopped == 1
    reg.mark_active("a1")
    assert reg.get_unhealthy_agents(max_heartbeat_age=10) == []
    assert reg.get_agent_ids_by_type("t") is not reg.agents_by_type["t"]

# analytics
def test_mvp_alias_none_falls_back_and_no_zero_fragger_award():
    from app.agents.analytics_agents.mvp_calculator import compute_mvp_score_from_stats, MVPCalculator, MVPCategory
    assert compute_mvp_score_from_stats({"kills": None, "finishes": 2, "damage": None, "damage_dealt": 100}) == 15.0
    calc = mk(MVPCalculator)
    res = calc.calculate_mvp([{"player_name": "P", "kills": 0}], {})
    assert MVPCategory.BEST_FRAGGER not in res[0].awards
    calc.update_player_averages("p", {"x": 1}); calc.reset()
    assert calc.player_averages == {} and calc.get_top_players(0) == []

def test_performance_recent_limit_and_unknown_no_create_and_reset():
    from app.agents.analytics_agents.performance_tracker import PerformanceTracker
    t = mk(PerformanceTracker)
    t.record_match("p", "P", "tm", "T", {"kills": 1})
    assert t.get_recent_matches("p", limit=0) == []
    assert t.get_recent_matches("unknown") == [] and "unknown" not in t.player_records
    t.team_records["tm"].append(object()); t.reset(); assert len(t.team_records) == 0

def test_profiler_first_match_average_and_zero_kills_and_clutch_rate():
    from app.agents.analytics_agents.player_profiler import PlayerProfiler
    p = mk(PlayerProfiler)
    prof = p.analyze_player("p", "P", "t", "T", {"kills": 4, "damage": 800, "survival_time": 600,
        "headshots": 1, "clutch_attempts": 2, "clutch_wins": 1, "weapons_used": ["M416"]})
    assert prof.avg_kills == 4 and prof.avg_damage == 800 and prof.clutch_rate == 0.5
    prof2 = p.analyze_player("q", "Q", "t", "T", {"kills": 0, "headshots": 0})
    assert prof2.avg_kills == 0

def test_chemistry_tick_does_not_recount_and_reset_clears_inputs():
    from app.agents.analytics_agents.team_chemistry import TeamChemistryAnalyzer
    c = mk(TeamChemistryAnalyzer)
    players = [{"player_id": "a", "player_name": "A"}, {"player_id": "b", "player_name": "B"}]
    events = [{"type": "kill", "damagers": ["a", "b"]}]
    s = c.analyze_team_chemistry("t", "T", players, events, {})
    assert s.player_pairs["a_b"].player_a_name == "A"
    c._last_periodic_refresh = 0
    asyncio.run(c.tick()); asyncio.run(c.tick())
    # second tick is cadence-gated; force another refresh window
    c._last_periodic_refresh = 0; asyncio.run(c.tick())
    assert s.matches_analyzed == 1 and s.player_pairs["a_b"].shared_kills == 1
    c.reset(); assert c._last_analysis_inputs == {}

def test_scouting_projected_peak_clamped_and_reset_db():
    from app.agents.analytics_agents.scouting_reporter import ScoutingReporter
    s = mk(ScoutingReporter); s.player_database["x"] = {}
    hist = [{"kills": 10, "placement": 1}] * 3 + [{"kills": 0, "placement": 16}] * 3
    r = s.generate_report("p", "P", "T", hist)
    assert 0 <= r.projected_peak <= 99
    s.reset(); assert s.player_database == {}

# commentary
def test_caster_memory_updates_and_unknown_placement():
    from app.agents.commentary_agents.caster_memory import CasterMemory, TournamentStoryline
    c = mk(CasterMemory)
    c.remember_player("p", "Old", "T1", kills=2); c.remember_player("p", "New", "T2", kills=3)
    ctx = c.get_player_context("p"); assert ctx["name"] == "New" and ctx["team"] == "T2"
    assert c.player_memory["p"].tournament_kills == 5
    c.remember_team("t", "T", placement=0); assert c.team_memory["t"].recent_form == "unknown"
    st = TournamentStoryline("s", "S", "d", ["t"], [], is_active=False)
    c.remember_storyline(st); c.remember_storyline(st)
    assert len(c.context.storylines) == 1 and c.get_stats()["active_storylines"] == 0
    c.mark_mentioned("x"); assert c.get_recently_mentioned(0) == []

def test_emotion_negative_dt_and_transition_trap():
    from app.agents.commentary_agents.emotion_engine import EmotionEngine, EmotionalState
    e = mk(EmotionEngine)
    e.update(-5, {"phase": "early", "teams_alive": 16}, [])
    assert 0 <= e.profile.energy_level <= 100
    e2 = mk(EmotionEngine); e2.profile.energy_level = 30
    st = e2.update(10, {"phase": "match_end", "active_fights": 5, "has_clutch": True,
                        "recent_kills": 5, "teams_alive": 2}, [{"type": "clutch_win"}])
    assert st != EmotionalState.CALM

def test_hype_intensity_zero_preserved_and_cooldown():
    from app.agents.commentary_agents.hype_detector import HypeDetector
    h = mk(HypeDetector)
    m = h._moment_from_fight({"teams_involved": ["A", "B"], "intensity": 0})
    assert m.hype_score == 0
    m2 = h._moment_from_fight({"teams_involved": ["A"], "intensity": 250})
    assert m2.hype_score == 100
    first = h.detect_hype("grenade_kill", {"player_name": "P", "victims": 1}, {})
    second = h.detect_hype("grenade_kill", {"player_name": "P", "victims": 1}, {})
    assert first is not None and second is None  # cooldown, non-legendary
    assert h.get_recent_hype(0) == []

def test_language_phrase_no_raw_placeholder_and_cache_key_source():
    from app.agents.commentary_agents.language_manager import LanguageManager, Language
    lm = mk(LanguageManager)
    out = lm.get_phrase("kill", {}, Language.ENGLISH)
    assert "{player}" not in out
    # Hindi has no multi_kill; Hinglish does — fallback should find it
    out2 = lm.get_phrase("multi_kill", {"player": "P", "count": 3, "time": 5}, Language.HINDI)
    assert "P" in out2

def test_script_missing_context_returns_none_not_raise():
    from app.agents.commentary_agents.script_generator import ScriptGenerator, CommentaryTrigger
    s = mk(ScriptGenerator)
    # disable mode service influence by giving explicit style/language
    from app.agents.commentary_agents.script_generator import CommentaryStyle
    line = asyncio.run(s.generate_commentary(CommentaryTrigger.KILL, {}, style=CommentaryStyle.HYPE, language="en"))
    assert line is None
    assert s._is_repetitive("") is False

def test_voice_cache_key_emotion_and_no_mutation():
    from app.agents.commentary_agents.voice_synthesizer import VoiceSynthesizer, SynthesizedAudio
    v = mk(VoiceSynthesizer)
    assert v._get_cache_key("hi", "p", None, {"energy": 10}) != v._get_cache_key("hi", "p", None, {"energy": 90})
    v.cache_max_size = 0; v._add_to_cache("k", SynthesizedAudio(audio_id="1", text="hi"))  # no crash

# fight
def test_clutch_second_detect_and_kill_progress():
    from app.agents.fight_agents.clutch_detector import ClutchDetector
    c = mk(ClutchDetector)
    cid = c.detect_clutch("player1", "P", "t", "T", alive_teammates=0, knocked_teammates=0, enemy_players=4)
    assert cid
    cid2 = c.detect_clutch("player1", "P", "t", "T", alive_teammates=0, knocked_teammates=0, enemy_players=3, player_hp=80)
    assert cid2 == cid and c.active_clutches[cid].enemy_players == 3
    for _ in range(3):
        c.update_clutch_progress(cid, "enemy_killed", {"damage": 50})
    assert c.active_clutches[cid].phase.value == "won"
    assert c.active_clutches[cid].enemy_players == 0

def test_clutch_probability_history_bonus_order_and_reset():
    from app.agents.fight_agents.clutch_detector import ClutchDetector, ClutchHistory
    c = mk(ClutchDetector)
    c.player_history["p"] = ClutchHistory(player_id="p", total_attempts=10, successful=6, success_rate=0.6)
    cid = c.detect_clutch("p", "P", "t", "T", 0, 0, 2)
    # 1v2 base .30 + history .10 (not .05) + small adjustments
    assert c.active_clutches[cid].adjusted_probability >= 0.40
    c.reset(); assert c.player_history == {} and c.team_clutch_attempts == {}

def test_engagement_range_kills_only_kills_and_role_team_filter():
    from app.agents.fight_agents.engagement_analyzer import EngagementAnalyzer
    e = mk(EngagementAnalyzer)
    e.record_engagement("1", "p1", "A", "team1", "x", "team2", "M416", 10, 10, is_kill=False)
    assert e.player_stats["p1"].close_range_kills == 0
    e.record_engagement("2", "p2", "B", "team2", "y", "team1", "AWM", 10, 200, is_kill=True, headshot=True)
    roles = e._analyze_role_distribution("team1")
    assert "B" not in [n for names in roles.values() for n in names]
    assert e.player_stats["p2"].headshot_percentage <= 100

def test_fight_resolution_empty_players_not_immediate_and_peak():
    from app.agents.fight_agents.fight_detector import FightDetector, DetectedFight
    d = mk(FightDetector)
    d.detection_state.active_fights["f1"] = DetectedFight(fight_id="f1", teams_involved={"A", "B"})
    assert d.check_fight_resolution("f1") is False
    assert d.process_proximity("A", "B", distance=-10) is None

def test_fight_active_signal_updates_activity():
    from app.agents.fight_agents.fight_detector import FightDetector, DetectedFight, FightSignalData, FightSignal
    d = mk(FightDetector)
    f = DetectedFight(fight_id="f1", teams_involved={"A", "B"}, last_activity_at=time.time() - 100)
    d.detection_state.active_fights["f1"] = f
    d.detection_state.team_fight_cooldowns["A"] = time.time()  # in cooldown
    sig = FightSignalData(signal_type=FightSignal.KILL_FEED, timestamp=time.time(),
                          source_team_id="A", target_team_id="B", value=100, damage=100)
    assert d.process_signal(sig) is None  # not a NEW fight
    assert f.total_kills == 1 and time.time() - f.last_activity_at < 5

def test_intensity_scaling_not_saturated_and_decay_idempotent():
    from app.agents.fight_agents.intensity_scorer import IntensityScorer, FightScore
    s = mk(IntensityScorer)
    small = s.calculate_intensity(total_damage=10, damage_window_seconds=10, total_kills=0,
        total_knocks=0, duration_seconds=60, players_involved=2, utility_used=0)
    big = s.calculate_intensity(total_damage=800, damage_window_seconds=10, total_kills=4,
        total_knocks=2, duration_seconds=20, players_involved=8, utility_used=4)
    assert 0 <= small < 50 < big <= 100
    assert s.calculate_entertainment(is_clutch=True, clutch_odds=0.5) < 100
    sc = FightScore(fight_id="f", intensity_score=50, scored_at=time.time() - 10)
    s.apply_score_decay(sc); first = sc.intensity_score
    s.apply_score_decay(sc); assert sc.intensity_score == pytest.approx(first, abs=0.01)

def test_audio_timestamp_zero_preserved():
    from app.agents.fight_agents.audio_signal import GunshotReading, AudioGunshotProvider, poll_audio_signal
    class P(AudioGunshotProvider):
        def poll(self): return GunshotReading(team_id="t", intensity=10, confidence=0.5, timestamp=0.0)
    assert poll_audio_signal(P()).timestamp == 0.0

# highlight
def test_day_reel_match_ids_only_segments_and_inf_score():
    from app.agents.highlight.day_reel import DayReelMoment, compile_day_reel
    ms = [DayReelMoment(moment_id="1", match_id="m1", score=90, duration_ms=10000),
          DayReelMoment(moment_id="2", match_id="m2", score=float("inf"), duration_ms=10000)]
    reel = compile_day_reel(ms, max_duration_ms=10000)
    assert reel.match_ids == ["m1"] and len(reel.segments) == 1

def test_clip_excitement_clamped_ids_unique_reset_sniper():
    from app.agents.highlight_agents.clip_detector import ClipDetector
    c = mk(ClipDetector)
    a = c.detect_clip("multi_kill", {"player_name": "P", "kill_count": 10, "time_span": 4}, {})
    b = c.detect_clip("multi_kill", {"player_name": "P", "kill_count": 10, "time_span": 4}, {})
    assert a.excitement_score <= 100 and a.clip_id != b.clip_id and len(c.clips) == 2
    assert c.get_top_clips(0) == []
    c.check_weapon_highlight({"killer": "P", "weapon": "sniper"}, {}, now=1000.0)
    c.reset(); assert c._sniper_kill_times == {}

def test_publisher_unique_jobs_deterministic_hashtags():
    from app.agents.highlight_agents.content_publisher import ContentPublisher, Platform
    p = mk(ContentPublisher)
    clip = {"clip_id": "clip1234", "title": "T", "duration_seconds": 10, "hashtags": ["#B", "#A", "#B"]}
    ids1 = p.queue_publish(clip, [Platform.TIKTOK]); ids2 = p.queue_publish(clip, [Platform.TIKTOK])
    assert ids1 != ids2 and len(p.jobs) == 2
    assert p.jobs[ids1[0]].hashtags[:2] == ["#B", "#A"]

def test_montage_does_not_mutate_caller_and_unique_ids():
    from app.agents.highlight_agents.montage_generator import MontageGenerator
    m = mk(MontageGenerator)
    clips = [{"clip_id": "c1", "excitement_score": 10}, {"clip_id": "c2", "excitement_score": 90}]
    orig = list(clips)
    a = m.generate_montage(clips); b = m.generate_montage(list(clips))
    assert clips == orig and a.montage_id != b.montage_id

def test_replay_no_available_angles_and_timeline():
    from app.agents.highlight_agents.replay_director import ReplayDirector, ReplayAngle
    r = mk(ReplayDirector)
    seq = r.create_replay({"clip_id": "c1", "category": "clutch_win", "duration_seconds": 10}, [])
    assert all(s.angle in [] for s in seq.shots) and seq.is_ready is False
    seq2 = r.create_replay({"clip_id": "c2", "category": "clutch_win", "duration_seconds": 12},
                           [ReplayAngle.PLAYER_POV, ReplayAngle.ENEMY_POV, ReplayAngle.OVERHEAD, ReplayAngle.SPLIT_SCREEN])
    action = [s for s in seq2.shots if "action" in s.shot_id]
    assert len(action) == 3
    # total = intro + sum(shot duration * speed multiplier) + outro, offsets monotonic
    offsets = [s.start_offset_ms for s in seq2.shots]
    assert offsets == sorted(offsets) and offsets[0] >= 0
    assert r.advance_shot() is False  # nothing playing

def test_fight_signal_credited_to_fight_with_both_teams():
    # QA: two active fights share team A; a C->A kill belongs to the
    # A-C fight, not the first fight matching either side (A-B).
    from app.agents.fight_agents.fight_detector import FightDetector, DetectedFight, FightSignalData, FightSignal
    d = mk(FightDetector)
    f1 = DetectedFight(fight_id="f1", teams_involved={"A", "B"})
    f2 = DetectedFight(fight_id="f2", teams_involved={"A", "C"})
    d.detection_state.active_fights = {"f1": f1, "f2": f2}
    sig = FightSignalData(signal_type=FightSignal.KILL_FEED, timestamp=time.time(),
                          source_team_id="C", target_team_id="A", value=100, damage=100)
    assert d.process_signal(sig) is None
    assert f1.total_kills == 0 and f2.total_kills == 1
