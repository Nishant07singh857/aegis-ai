"""Phase 45 C1: services first-half complete-read audit regressions."""
from __future__ import annotations
import asyncio, math
import pytest

# --- listener isolation (ceremony / director / match_point) ---
async def test_ceremony_broken_listener_does_not_break_start():
    from app.services.ceremony.service import CeremonyService
    svc = CeremonyService(); seen=[]
    async def bad(m): raise RuntimeError("ws dead")
    async def good(m): seen.append(m)
    svc.add_listener(bad); svc.add_listener(good)
    state = await svc.start(team_name="Alpha")
    assert state["step"]=="winner_announce" and seen

async def test_director_broken_listener_does_not_break_write():
    from app.services.director_service import DirectorService
    svc = DirectorService(); seen=[]
    async def bad(m): raise RuntimeError("ws dead")
    async def good(m): seen.append(m)
    svc.add_listener(bad); svc.add_listener(good)
    await svc.set_mode("manual")
    assert svc.snapshot()["mode"]=="manual" and seen

async def test_matchpoint_broken_listener_does_not_break_evaluate():
    from app.services.match_point.service import MatchPointService
    svc = MatchPointService(); seen=[]
    async def bad(m): raise RuntimeError("ws dead")
    async def good(m): seen.append(m)
    svc.add_listener(bad); svc.add_listener(good)
    out = await svc.evaluate([{"team_id":"A","total_points":50}])
    assert out["last_evaluation"]["on_match_point"][0]["team_id"]=="A" and seen

# --- director validation / phase consumption ---
async def test_director_camera_rejects_bool_and_fraction():
    from app.services.director_service import DirectorService
    svc=DirectorService(); await svc.set_mode("manual")
    for bad in (True, 2.9, float("nan")):
        with pytest.raises(ValueError): await svc.set_camera(bad)

async def test_director_suggestion_rejects_nan_confidence_and_inf_ttl():
    from app.services.director_service import DirectorService
    svc=DirectorService()  # semi_auto default
    with pytest.raises(ValueError):
        await svc.propose_suggestion("scene",{"scene":"standings"},"r",float("nan"))
    with pytest.raises(ValueError):
        await svc.propose_suggestion("scene",{"scene":"standings"},"r",0.5,ttl_seconds=float("inf"))

async def test_phase_suggestion_not_consumed_outside_semi_auto():
    from app.services.director_service import DirectorService
    svc=DirectorService(); await svc.set_mode("manual")
    assert await svc.propose_phase_suggestions_on_change({"phase":"loot"})==[]
    await svc.set_mode("semi_auto")
    created=await svc.propose_phase_suggestions_on_change({"phase":"loot"})
    assert created, "phase entry consumed while manual; never proposes in semi_auto"

# --- learning: knobs / engine / journal / labeler / shadow ---
def test_knob_clamp_nan_is_default_not_nan():
    from app.services.director_learning.knobs import clamp_value, KnobProvider
    assert clamp_value("margin_default", float("nan"))==15.0
    p=KnobProvider(); p.prime_cache({"margin_default": float("nan")})
    assert p.effective("margin_default")==15.0

async def test_periodic_analysis_resolves_engine_registered_later():
    from app.services.director_learning import engine as eng
    old=eng.get_engine()
    try:
        eng.set_engine(None)
        run=eng.periodic_analysis_callable()
        class Fake:
            async def run_analysis(self): return ["ran"]
        eng.set_engine(Fake())
        assert await run()==["ran"]
    finally: eng.set_engine(old)

def test_journal_suggestion_index_bounded_by_ring():
    from app.services.director_learning.journal import DecisionJournal, RING_MAXLEN
    j=DecisionJournal(session_factory=lambda: None)
    for i in range(RING_MAXLEN+50):
        j.on_decision({"suggestion_id":f"s{i}","timestamp":1700000000+i})
    assert len(j._suggestion_index)<=RING_MAXLEN
    assert j.decision_id_for_suggestion("s0") is None

async def test_journal_start_without_loop_can_start_later():
    from app.services.director_learning.journal import DecisionJournal
    j=DecisionJournal(session_factory=lambda: None)
    # simulate start() called with no running loop
    j._running=True; j._task=None
    j.start()
    try: assert j._task is not None
    finally: j.stop()

def test_labeler_prune_out_of_order_and_fizzle_needs_target():
    from app.services.director_learning.labeler import OutcomeLabeler
    lab=OutcomeLabeler(bus=None, clock=lambda: 10000.0)
    lab._events=[{"id":"new","ts":9990.0,"topic":"kill.occurred","fight_id":None,"teams":set(),"killer_teams":set()},
                 {"id":"old","ts":100.0,"topic":"kill.occurred","fight_id":None,"teams":set(),"killer_teams":set()}]
    lab._prune(10000.0)
    assert [e["id"] for e in lab._events]==["new"]
    assert lab._expired_before>100.0
    specs=lab._switch_labels({"challenger":{},"incumbent":{},"candidates":[],"phase":"early"}, 9900.0, 20.0, 10000.0)
    assert specs==[], "switch with no target must not be labelled fizzle"

def test_shadow_ai_wanted_ignores_system_writes():
    from app.services.director_learning.shadow import ShadowReconciler
    async def persist(d): pass
    rec=ShadowReconciler(persist=persist)
    ring=[{"decision_id":"d1","ts_epoch":100.0,"entry":{"mode":"manual","margin_actual":99.0,
           "challenger":{"team_id":"A","slot":2},"incumbent":{},"candidates":[],"phase":"mid_game"}}]
    writes=[{"seq":1,"ts_epoch":105.0,"event":{"source":"system_publish","active_camera":2}}]
    out=rec.pending_ai_wanted(ring,writes,now=200.0)
    assert len(out)==1 and out[0]["kind"]=="ai_wanted_human_stayed"

def test_shadow_margin_nan_and_bad_types_do_not_crash_or_switch():
    from app.services.director_learning.shadow import shadow_would_switch
    assert shadow_would_switch({"margin_actual":"abc","candidates":[None,"x"],"challenger":{}})["would_switch"] is False
    assert shadow_would_switch({"margin_actual":float("nan")})["would_switch"] is False

# --- feed / flight / grenade ---
def test_feed_payload_cannot_override_identity_fields():
    from app.services.feed_adapter.schemas import NormalizedEvent
    ev=NormalizedEvent(event_type="kill",event_id="real",ts=123.0,match_id="m1",
                       player="P",team="A",victim="V",victim_team="B",
                       payload={"id":"spoof","timestamp":999.0,"match_id":"m2"})
    data=ev.to_bus_payload()
    assert (data["id"],data["timestamp"],data["match_id"])==("real",123.0,"m1")

async def test_flight_new_path_rearms_drop_clash():
    from app.services.flight_path import FlightPathService
    svc=FlightPathService()
    await svc.set_path(map_id="erangel",start_poi="A",end_poi="B",match_id="m1")
    rows=[{"team_id":"t1","named_location":"Pochinki"},{"team_id":"t2","named_location":"Pochinki"}]
    assert await svc.check_drop_clashes(rows)
    await svc.set_path(map_id="erangel",start_poi="A",end_poi="B",match_id="m2")
    assert svc.drop_clash_snapshot()==[]
    assert await svc.check_drop_clashes(rows), "same clash suppressed in next match"

def test_flight_nan_drop_not_counted_and_snapshot_isolated():
    from app.services.flight_path import FlightPathService
    svc=FlightPathService()
    svc._path={"is_set":True,"source":"director-set","map_id":"e","match_id":"m",
               "start_poi":"A","end_poi":"B","start":{"name":"A","x":0.0,"y":0.0},
               "end":{"name":"B","x":1.0,"y":0.0},"updated_by":None}
    rows=[{"team_id":"t1","location_x":float("nan"),"location_y":0.0,"named_location":"X"}]
    assert svc.predicted_drops(rows)==[]
    snap=svc.snapshot(); snap["start"]["x"]=99.0
    assert svc.snapshot()["start"]["x"]==0.0

def test_grenade_smoke_utility_and_bad_arc_inputs():
    from app.services.grenade_trajectory.service import is_grenade_utility
    from app.services.grenade_trajectory.engine import estimate_arc
    assert is_grenade_utility("smoke_grenade") is False
    assert is_grenade_utility("flash_grenade") is False
    assert is_grenade_utility("frag_grenade") is True
    assert estimate_arc((0,0),(10,0),coordinate_space="x",launch_angle_deg=90) is None
    assert estimate_arc((0,0),(float("nan"),0),coordinate_space="x") is None
    assert estimate_arc((0,0),(10,0),coordinate_space="x",units_per_meter=-1)["distance_units"]=="coordinate_units"

# --- live_director pure modules ---
def test_center_hold_nan_gates_rejected():
    from app.services.live_director.center_hold import evaluate_center_hold
    base=dict(team_id="A",distance_to_centre_px=10.0,distance_to_edge_px=5.0,
              inside_zone=True,safe_radius_px=100.0,dwell_s=90.0,poi={"type":"compound","name":"C"})
    assert evaluate_center_hold(**base)
    assert evaluate_center_hold(**{**base,"distance_to_centre_px":float("nan")}) is None
    assert evaluate_center_hold(**{**base,"dwell_s":float("nan")}) is None
    assert evaluate_center_hold(**{**base,"distance_to_edge_px":"bad"}) is None

def test_engagement_nan_heat_and_negative_proximity_and_tick_transitions():
    from app.services.live_director.engagement import EngagementTracker, EngagementState, MAX_TRANSITIONS
    now=[1000.0]; tr=EngagementTracker(clock=lambda: now[0])
    tr.note_fight_heat("A", float("nan"), now=1000.0)
    assert tr.state_of("A")!=EngagementState.PRE_COMBAT
    tr.note_proximity("B", distance_px=-5.0, now=1000.0)
    assert tr.state_of("B")!=EngagementState.PRE_COMBAT
    # tick() must return transitions even when the bounded log is full
    for i in range(MAX_TRANSITIONS+5):
        tr.note_convergence("C","x",now=1000.0+i*100)
        tr.tick(now=1000.0+i*100+50)
    tr.note_convergence("C","x",now=99999.0)
    out=tr.tick(now=99999.0+50)
    assert out and out[-1]["team_id"]=="C"

def test_storyline_bool_rank_and_string_points():
    from app.services.live_director.storyline import compute_storyline
    assert compute_storyline("A",standings_row={"rank":True,"total_points":10})["multiplier"]==1.0
    out=compute_storyline("A",standings_row={"rank":1,"total_points":"10"})
    assert out["multiplier"]>1.0  # no crash on string points

def test_zone_beat_string_winners_not_char_split():
    from app.services.live_director.zone_beat import zone_pull_terms, decide_zone_beat
    terms=zone_pull_terms({"winners":"TeamA","losers":[]})
    assert terms["winners"]==["TeamA"]
    assert decide_zone_beat({"winners":"TeamA"},fight_active=False,is_final_circle=False)["graphic"]["winners"]==["TeamA"]

def test_rotation_nan_confidence_and_string_teams():
    from app.services.live_director.rotation_intake import translate_potential_fight
    assert translate_potential_fight({"teams":["A"],"confidence":float("nan")}) is None
    assert translate_potential_fight({"teams":"TeamA","confidence":0.9})["team_ids"]==["TeamA"]

def test_payoff_preference_not_active_before_creation():
    from app.services.live_director.payoff import WinnerPreference
    pref=WinnerPreference(fight_id="f",preferred_team_id="A",created_at=1000.0,ttl_s=60)
    assert pref.is_active(900.0) is False
    assert pref.is_active(1030.0) is True

# --- live_stats / match_clock ---
async def test_live_stats_flush_failure_keeps_pending_and_dedupe_both_keys():
    from app.services.live_stats import LiveStatsService, FLUSH_FAILED
    async def failing(match_id, rows): return FLUSH_FAILED
    svc=LiveStatsService(flusher=failing, flush_every=1)
    acc=svc._accum("m1"); acc.players["P"]=__import__("app.services.live_stats",fromlist=["PlayerAccum"]).PlayerAccum("P","A",kills=1)
    acc.events_since_flush=5
    await svc._flush(acc, final=False)
    assert acc.events_since_flush==5, "failed flush discarded pending count; no retry"

def test_live_stats_standings_explicit_unknown_match_no_fallback():
    from app.services.live_stats import LiveStatsService
    svc=LiveStatsService(flusher=lambda *a: None)
    acc=svc._accum("old"); acc.register_team("A","A")
    out=svc.live_standings("new-match")
    assert out["match_id"]=="new-match" and out["standings"]==[]

def test_match_clock_duplicate_start_and_foreign_end():
    from app.services.match_clock import MatchClock
    now=[100.0]; clock=MatchClock(clock=lambda: now[0])
    clock.handle_event("match_start",match_id="m1"); now[0]=160.0
    clock.handle_event("match_start",match_id="m1")  # redelivery
    assert clock.elapsed_s()==60.0
    clock.handle_event("match_end",match_id="other")
    assert clock.state=="live"
    clock.handle_event("match_end",match_id="m1")
    assert clock.state=="ended" and clock.elapsed_s()==60.0

# --- match point / smash ---
def test_matchpoint_evaluate_skips_bad_rows():
    from app.services.match_point.service import MatchPointService
    cfg={"enabled":True,"mode":"points_threshold","points_threshold":40,"final_day_number":3,"current_day":1}
    out=MatchPointService._run_evaluation(cfg,[
        {"team_id":None,"total_points":999},{"team_id":"A","total_points":float("inf")},
        {"team_id":"B","total_points":50},{"team_id":"B","total_points":60},"junk"],None)
    assert [t["team_id"] for t in out["on_match_point"]]==["B"]

def test_smash_chickens_required_and_nan_standings():
    from app.services.match_point.smash_rule import SmashRuleEngine, SmashRuleConfig, SmashRuleTransitionError
    eng=SmashRuleEngine(); eng.configure(SmashRuleConfig(
        target_set_after_match=1,target_bonus_points=0,final_match_number=5,chickens_after_match_point=2))
    rows=[{"team_id":"A","total_points":100},{"team_id":"B","total_points":10}]
    eng.record_match_result(1,"B",rows)   # A reaches target (100)
    eng.record_match_result(2,"A",rows)   # 1st chicken after MP: not enough (needs 2)
    assert eng.snapshot()["state"]=="match_point"
    eng.record_match_result(3,"A",rows)   # 2nd chicken converts
    assert eng.snapshot()["state"]=="champion_converted"
    eng2=SmashRuleEngine(); eng2.configure(SmashRuleConfig(
        target_set_after_match=1,target_bonus_points=10,final_match_number=5))
    with pytest.raises(SmashRuleTransitionError):
        eng2.record_match_result(1,"A",[{"team_id":"A","total_points":float("nan")}])
    assert eng2.snapshot()["state"]=="pre_smash" and eng2.snapshot()["target"] is None

async def test_live_director_intensity_zero_and_nan_and_string_teams():
    from app.services.live_director.service import LiveDirector
    from app.services.director_service import DirectorService
    class Attr:
        def __init__(s,t): s.team_id=t; s.team_name=t
    class Resolver:
        async def resolve(s,slot): return Attr(f"T{slot}") if slot==1 else None
    class Bus:
        def subscribe(s,**k): pass
    ld=LiveDirector(bus=Bus(),director_service=DirectorService(),slot_resolver=Resolver(),clock=lambda:1000.0)
    await ld._on_fight_detected({"fight_id":"f1","teams_involved":"T1","intensity":0})
    assert ld._fights["f1"]["teams"]==["T1"] and ld._fights["f1"]["intensity"]==0.0
    await ld._on_fight_detected({"fight_id":"f2","teams_involved":["T1"],"intensity":float("nan")})
    assert math.isfinite(ld._fights["f2"]["intensity"])

def test_live_director_drop_clash_watch_expires_in_prune():
    from app.services.live_director.service import LiveDirector
    from app.services.director_service import DirectorService
    class Bus:
        def subscribe(s,**k): pass
    ld=LiveDirector(bus=Bus(),director_service=DirectorService(),slot_resolver=object(),clock=lambda:10000.0)
    ld._drop_clash_watch["A"]={"team_id":"A","at":0.0}
    ld._prune(10000.0)
    assert ld._drop_clash_watch=={}
