"""Phase 45 chunk c2: services second half — failing-test-first fixes."""
import asyncio
import json
from types import SimpleNamespace

import pytest


# --- observer_pilot executor: kill-switch must gate the retry tap too ---
async def test_executor_kill_switch_blocks_retry_tap():
    from app.services.observer_pilot.config import ExecutorConfig, TapCalibration
    from app.services.observer_pilot.executor import PilotControl, POVTapExecutor

    control = PilotControl()
    taps = []

    class Adb:
        async def tap(self, serial, x, y):
            taps.append((serial, x, y))

    frame = SimpleNamespace(shape=(1080, 1920))

    def reader(_img):
        control.set_enabled(False)  # operator flips switch during verify
        return 0

    ex = POVTapExecutor(
        adb=Adb(),
        config=ExecutorConfig(verify_timeout_s=0.02, verify_poll_s=0.005,
                              calibration=TapCalibration.defaults()),
        control=control,
        device_resolver=lambda s, src: "serial-1",
        frame_provider_for=lambda s, src: frame,
        spectated_reader=reader,
    )
    result = await ex.execute_target(1, "src", 1, "test", now=100.0)
    assert len(taps) == 1
    assert result.taps_sent == 1
    assert result.status == "blocked_kill_switch"


# --- observer_pilot service: concurrent approve must execute once ---
async def test_concurrent_approve_executes_once():
    from app.services.observer_pilot.executor import PilotControl
    from app.services.observer_pilot.service import ObserverPilotService

    calls = []

    class Executor:
        control = PilotControl()

        async def execute(self, decision, now):
            calls.append(decision)
            await asyncio.sleep(0.02)
            return SimpleNamespace(status="verified", taps_sent=1,
                                   verified_index=decision.to_index,
                                   calibrated=False, reason="ok")

    journal = SimpleNamespace(record=lambda e: None, status=lambda: {})
    svc = ObserverPilotService(executor=Executor(), journal=journal,
                               clock=lambda: 1000.0)
    svc._pending[1] = {
        "id": "s1", "slot_number": 1, "source_id": "src", "team_id": "t",
        "from_index": 0, "to_index": 2, "rule": "R3", "reason": "r",
        "decision": {"slot_number": 1, "source_id": "src", "from_index": 0,
                     "to_index": 2, "rule": "R3", "reason": "r",
                     "evidence": {}, "decided_at": 999.0},
        "mode": "semi_auto", "created_at": 999.0, "expires_at": 2000.0,
        "status": "pending",
    }
    results = await asyncio.gather(
        svc.approve_suggestion("s1"), svc.approve_suggestion("s1"),
        return_exceptions=True,
    )
    assert len(calls) == 1
    assert sum(isinstance(r, KeyError) for r in results) == 1


# --- pov_journal: caller id must not override assigned id; persist snapshot ---
async def test_pov_journal_id_and_snapshot():
    from app.services.observer_pilot.pov_journal import POVJournal

    saved = {}

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def add(self, row):
            saved["row"] = row

        async def commit(self):
            pass

    journal = POVJournal(session_factory=lambda: FakeSession())
    entry = {"id": "caller-id", "slot_number": 1, "fate": "shadow",
             "evidence": {"x": 1}, "ts": 100.0}
    row_id = journal.record(entry)  # sync: no running loop? we are in one
    entry["evidence"]["x"] = 999
    entry["fate"] = "executed"
    await journal.drain()
    assert journal.recent_sync()[0]["id"] == row_id != "caller-id"
    assert saved["row"].id == row_id
    assert saved["row"].evidence == {"x": 1}
    assert saved["row"].fate == "shadow"


# --- rules: future killfeed is not fresh evidence ---
def test_rules_future_killfeed_not_fresh():
    from app.services.observer_pilot.rules import PilotSignals, POVPilotRules
    from app.services.observer_pilot.types import (
        FeedPOVState, PlayerPOV, POVPlayerStatus)

    players = tuple(
        PlayerPOV(roster_index=i, player_id=str(i), name=f"P{i}",
                  status=POVPlayerStatus.ALIVE, hp_fraction=1.0)
        for i in range(4))
    state = FeedPOVState(slot_number=1, source_id="s", team_id="t",
                         observed_at=100.0, spectated_index=0,
                         players=players, identity_known=True,
                         identity_source="both")
    signals = PilotSignals(killfeed_involvements=[(1, "killer", 10_000.0)],
                           fight_active_on_feed=False, phase="mid_game",
                           now=100.0)
    decision, _note = POVPilotRules().decide_with_note(state, signals, None, None)
    # No R3 from a future timestamp (R5 return-primary also cannot fire:
    # spectated is primary). So no decision at all.
    assert decision is None


# --- state: duplicate exact names are ambiguous; out-of-order HP ignored ---
def test_match_name_duplicate_exact_is_ambiguous():
    from app.services.observer_pilot.state import match_name_to_roster
    roster = [("1", "Viper"), ("2", "Viper"), ("3", "Ghost")]
    assert match_name_to_roster("Viper", roster) is None


def test_velocity_out_of_order_sample_does_not_rewrite_history():
    from app.services.observer_pilot.state import POVStateTracker
    from app.services.observer_pilot.types import POVPlayerStatus

    tracker = POVStateTracker(1, "s", roster_provider=lambda slot: (
        "t", [("1", "Alpha"), ("2", "Bravo")]))
    card = lambda hp: SimpleNamespace(status=POVPlayerStatus.ALIVE, hp_fraction=hp)
    raw = lambda hp, ts: SimpleNamespace(
        cards=[card(hp), card(1.0)], highlight_index=None,
        nameplate_text=None, observed_at=ts)
    tracker.update(raw(1.0, 10.0))
    tracker.update(raw(0.5, 9.0))   # stale/out-of-order
    state = tracker.update(raw(0.5, 11.0))
    # Slope must be from the t=10 sample: (0.5-1.0)/1 = -0.5
    assert state.players[0].hp_velocity == -0.5


# --- config: calibrated flag needs points actually supplied ---
def test_calibration_flag_requires_supplied_points(tmp_path):
    from app.services.observer_pilot.config import TapCalibration
    path = tmp_path / "cal.json"
    path.write_text(json.dumps({
        "profiles": {"default": [[2.0, 0.5]]},  # invalid -> rejected
        "calibrated_profiles": ["default"],
    }))
    cal = TapCalibration.load(str(path))
    _points, calibrated = cal.resolve(None, 1920, 1080)
    assert calibrated is False


# --- phase_tracker: landed + unknown elapsed is unknown, not mid_game ---
def test_phase_tracker_unknown_elapsed_not_mid_game():
    from app.services.phase_tracker import PhaseTracker
    from app.vision.parachute import DropPhase

    clock = SimpleNamespace(state="live", match_id="m",
                            elapsed_s=lambda: None)
    detector = SimpleNamespace(detect_phase=lambda **kw: SimpleNamespace(
        phase=DropPhase.LANDED, reason="landed"))
    tracker = PhaseTracker(match_clock=clock, detector=detector)
    tracker.set_alive(40)
    assert tracker.derive_phase()["phase"] == "unknown"


# --- pip: partial update validation is atomic ---
async def test_pip_invalid_update_is_atomic():
    from app.services.pip.pip_service import PiPService, PiPStateError
    svc = PiPService()
    before = svc.snapshot()
    with pytest.raises(PiPStateError):
        await svc.set(inset_position="top_left", main_source="bogus")
    assert svc.snapshot()["inset_position"] == before["inset_position"]


# --- poi: second file for same map must not leave stale by_name entries ---
def test_poi_duplicate_map_file_no_stale_names(tmp_path):
    from app.services.poi.poi_database import POIDatabase
    (tmp_path / "a.json").write_text(json.dumps({"map": "erangel", "pois": [
        {"name": "OldTown", "x": 0.1, "y": 0.1, "tier": 1}]}))
    (tmp_path / "b.json").write_text(json.dumps({"map": "erangel", "pois": [
        {"name": "NewTown", "x": 0.2, "y": 0.2, "tier": 1}]}))
    db = POIDatabase(tmp_path)
    assert [p["name"] for p in db.all_pois("erangel")] == ["NewTown"]
    assert db.by_name("erangel", "OldTown") is None


# --- preshow/zone: one bad listener must not block others or the write ---
async def test_preshow_listener_failure_isolated():
    from app.services.preshow.service import PreshowService
    svc = PreshowService()
    seen = []

    async def bad(_msg):
        raise RuntimeError("boom")

    async def good(msg):
        seen.append(msg)

    svc.add_listener(bad)
    svc.add_listener(good)
    svc.add_listener(good)  # duplicate registration
    state = await svc.set_step("desk_intro")
    assert state["step"] == "desk_intro"
    assert len(seen) == 1


# --- replay buffer: recent(0) empty; prune drops out-of-order old events ---
def test_buffer_recent_zero_and_prune_out_of_order():
    from app.services.replay.buffer import ReplayBuffer
    buf = ReplayBuffer(window_seconds=300)
    buf.record("kill_event", {}, ts=1000.0)
    buf.record("kill_event", {}, ts=100.0)  # old, behind a fresh head
    assert buf.recent(limit=0, now=1000.0) == []
    assert len(buf) == 1


# --- highlights: Unknown killer is not one player; ids stable across runs ---
def _kill(eid, ts, killer="Viper", victim="Ghost", vteam="B", weapon=None):
    from app.services.replay.buffer import BufferedEvent
    payload = {"killer": killer, "victim": victim, "killerTeam": "A",
               "victimTeam": vteam}
    if weapon:
        payload["weapon"] = weapon
    return BufferedEvent(event_id=eid, ts=ts, type="kill_event", payload=payload)


def test_highlights_unknown_killer_not_grouped():
    from app.services.replay.highlights import HighlightDetector
    events = [_kill(f"e{i}", 100.0 + i, killer=None, victim=f"V{i}")
              for i in range(3)]
    kinds = [m.kind for m in HighlightDetector().score_events(events)]
    assert "multi_kill" not in kinds
    assert "clutch" not in kinds


def test_highlight_moment_ids_stable():
    from app.services.replay.highlights import HighlightDetector
    events = [_kill(f"e{i}", 100.0 + i, victim=f"V{i}") for i in range(3)]
    det = HighlightDetector()
    first = [h.moment_id for h in det.build_reel(events)]
    second = [h.moment_id for h in det.build_reel(events)]
    assert first and first == second


def test_sniper_trigger_reason_counts_three():
    from app.services.replay.highlight_triggers import trigger_registry
    events = [_kill(f"e{i}", 100.0 + i, victim=f"V{i}", weapon="Sniper")
              for i in range(5)]
    trig = [t for t in trigger_registry(events) if t.name == "sniper_triple"][0]
    moments = trig.run(events)
    assert moments and len(moments[0].event_ids) == 3


# --- replay queue: concurrent take airs once; malformed candidate dropped ---
async def test_queue_concurrent_take_airs_once():
    from app.services.replay.queue import ReplayQueue, ReplayTakeRefused

    broadcasts = []

    class Svc:
        async def play_clip(self, a, b):
            await asyncio.sleep(0.02)
            return SimpleNamespace(event_count=1)

        async def _broadcast(self, msg):
            broadcasts.append(msg)

    queue = ReplayQueue(Svc(), director_provider=lambda: {"mode": "manual"},
                        phase_provider=lambda: "mid_game",
                        fights_provider=lambda: [])
    entry = queue.enqueue_moment("multi_kill", 80, "r", 100.0, 110.0)
    results = await asyncio.gather(queue.take(entry.id), queue.take(entry.id),
                                   return_exceptions=True)
    assert sum(isinstance(r, ReplayTakeRefused) for r in results) == 1
    assert entry.state == "taken"


def test_queue_malformed_candidate_dropped_not_raised():
    from app.services.replay.queue import ReplayQueue
    queue = ReplayQueue(SimpleNamespace(), director_provider=lambda: {},
                        phase_provider=lambda: "mid_game",
                        fights_provider=lambda: [])
    assert queue.handle_candidate(
        {"kind": "fight", "window_start": "junk", "window_end": 10,
         "score": 50}) is None
    assert queue.handle_candidate(
        {"kind": "fight", "window_start": 1, "window_end": 10,
         "score": 50, "slot_number": "junk"}) is None
    assert queue.handle_candidate(
        {"kind": "fight", "window_start": 10, "window_end": 1,
         "score": 50}) is None


# --- recorder/renderer path traversal ---
def test_recorder_feed_id_traversal_rejected(tmp_path):
    from app.services.replay.recorder import ISORecorder
    rec = ISORecorder(recordings_dir=tmp_path)
    with pytest.raises(ValueError):
        rec.register_feed("../../etc/evil")
    assert rec.list_segments("no-such-feed") == []


def test_renderer_moment_id_traversal_rejected(tmp_path):
    from app.services.replay.renderer import HighlightRenderer
    renderer = HighlightRenderer(highlights_dir=tmp_path / "h",
                                 recordings_dir=tmp_path / "r")
    with pytest.raises(ValueError):
        renderer.render("../../evil", 0.0, 10.0)
    assert renderer.file_path("../../evil", "landscape") is None


# --- rundown: insert follows current segment; remove keeps segment clock ---
async def test_rundown_insert_and_remove_keep_current():
    from app.services.rundown.rundown_service import RundownService
    svc = RundownService()
    await svc.add_segment(title="A", planned_duration_s=60)
    await svc.add_segment(title="B", planned_duration_s=60)
    await svc.advance()  # current = A
    started = svc.snapshot()["segment_started_at"]
    await svc.add_segment(title="X", planned_duration_s=60, order=0)
    snap = svc.snapshot()
    assert snap["segments"][snap["current_index"]]["title"] == "A"
    # Removing a non-current segment must not restart the segment clock.
    x_id = snap["segments"][0]["id"]
    await svc.remove(x_id)
    assert svc.snapshot()["segment_started_at"] == started


# --- vision service: knocks are not kills for kill-rate anti-cheat ---
async def test_vision_knock_not_counted_as_kill():
    from app.services.vision_intelligence.service import VisionIntelligenceService

    anti = SimpleNamespace(kills=0)
    anti.on_kill = lambda *a, **kw: anti.__setattr__("kills", anti.kills + 1)
    svc = VisionIntelligenceService.__new__(VisionIntelligenceService)
    svc.anti_cheat = anti
    svc.story_flagger = None
    svc._clock = lambda: 1000.0
    svc.derivations = SimpleNamespace(
        airdrops=SimpleNamespace(note_combat=lambda *a: None),
        fights=SimpleNamespace(record_combat=lambda **kw: None),
        knocks=SimpleNamespace(start=lambda **kw: None,
                               finish_by_kill=lambda *a: None),
    )
    svc._slot_resolver = SimpleNamespace(resolve=lambda slot: None)
    svc._observed = {"team_id": None}
    await svc._on_kill({"killer": "Viper", "victim": "Ghost"}, "m", 1000.0,
                       "knock")
    assert anti.kills == 0


# --- story flagger: head-to-head is exactly two distinct teams ---
async def test_story_h2h_requires_exactly_two_teams():
    from app.services.vision_intelligence.story_flagger import StoryAutoFlagger
    calls = []

    async def gen(match_id, types, context):
        calls.append(types)
        return [{"id": "1", "type": types[0], "title": "t"}]

    flagger = StoryAutoFlagger(generator=gen, trigger=lambda *a: None,
                               mode_provider=lambda: "manual",
                               clock=lambda: 10_000.0)
    assert await flagger.on_fight_promoted("m", ["A", "B", "C"]) is None
    assert await flagger.on_fight_promoted("m", ["A", "A"]) is None
    assert calls == []


# --- attribution: invalid explicit slot must not fall back to default ---
def test_extract_slot_invalid_explicit_no_default():
    from app.services.vision_intelligence.attribution import extract_slot_number
    assert extract_slot_number({"observer_slot": 99}, default_slot=3) is None
    assert extract_slot_number({"observer_slot": True}, default_slot=3) is None
    assert extract_slot_number({}, default_slot=3) == 3


# --- anti-cheat: out-of-order / NaN sightings do not poison the track ---
def test_anti_cheat_out_of_order_position_ignored():
    from app.services.vision_intelligence.anti_cheat import VisionAntiCheatAnalyzer
    ac = VisionAntiCheatAnalyzer(px_per_meter=1.0)
    ac.on_position("m", 0.0, 0.0, ts=10.0)
    ac.on_position("m", 500.0, 0.0, ts=9.0)   # stale: must not overwrite
    ac.on_position("m", float("nan"), 0.0, ts=10.5)
    flag = ac.on_position("m", 10.0, 0.0, ts=11.0)
    assert flag is None


# --- derivations: pending rotation resets when team settles back ---
def test_rotation_pending_resets_on_return():
    from app.services.vision_intelligence.derivations import (
        RotationTracker, ZoneClock)
    tracker = RotationTracker(ZoneClock())
    tracker.add_position("t", 0.0, 0.0, 0.0, source="s")
    tracker.add_position("t", 10.0, 0.0, 10.0, source="s")   # pending
    tracker.add_position("t", 1.0, 0.0, 20.0, source="s")    # back at anchor
    event = tracker.add_position("t", 30.0, 0.0, 100.0, source="s")
    assert event is not None
    assert event["started_at"] == 100.0


def test_zone_clock_timer_not_carried_into_new_phase():
    from app.services.vision_intelligence.derivations import ZoneClock
    clock = ZoneClock()
    clock.observe({"zone_phase": 1, "timer_seconds": 60}, ts=0.0)
    clock.observe({"zone_phase": 2}, ts=30.0)  # new phase, no timer read
    assert clock.time_to_close(35.0) is None


# --- zone_state: normalized labelled position is not minimap pixels ---
def test_zone_state_labelled_normalized_not_pixel_distances():
    from app.services.vision_intelligence.zone_state import ZoneAnalyticsState
    state = ZoneAnalyticsState()
    state.update_zone({"safe_center": [250, 150], "safe_radius": 100}, ts=0.0)
    state.update_labelled_position("t", 0.5, 0.5, ts=1.0,
                                   coordinate_space="map_normalized")
    assert state.team_zone_distances("t") is None


# --- zone service: sub-second / NaN durations are invalid ---
async def test_zone_invalid_durations():
    from app.services.zone.service import InvalidZoneStateError, ZoneService
    svc = ZoneService()
    with pytest.raises(InvalidZoneStateError):
        await svc.set_phases([{"name": "p", "duration_seconds": 0.5}])
    with pytest.raises(InvalidZoneStateError):
        await svc.set_phases([{"name": "p", "duration_seconds": float("nan")}])


# --- QA additions: kill-switch flip during pre-tap awaits; blocked
# approve keeps suggestion pending; ceremony dedupe; queue slot/opponents ---
async def test_executor_kill_switch_flip_before_first_tap_blocks():
    from app.services.observer_pilot.config import ExecutorConfig, TapCalibration
    from app.services.observer_pilot.executor import PilotControl, POVTapExecutor
    control = PilotControl(); taps = []
    class Adb:
        async def tap(self, serial, x, y): taps.append((serial, x, y))
    def frame_provider(_s, _src):
        control.set_enabled(False)  # flipped while fetching the frame
        return SimpleNamespace(shape=(1080, 1920))
    ex = POVTapExecutor(
        adb=Adb(),
        config=ExecutorConfig(verify_timeout_s=0.02, verify_poll_s=0.005,
                              calibration=TapCalibration.defaults()),
        control=control, device_resolver=lambda s, src: "serial-1",
        frame_provider_for=frame_provider, spectated_reader=lambda _i: 0)
    result = await ex.execute_target(1, "src", 1, "test", now=100.0)
    assert taps == [] and result.status == "blocked_kill_switch"

async def test_approve_blocked_by_kill_switch_stays_pending():
    from app.services.observer_pilot.executor import PilotControl
    from app.services.observer_pilot.service import ObserverPilotService
    class Executor:
        control = PilotControl()
        async def execute(self, decision, now):
            return SimpleNamespace(status="blocked_kill_switch", taps_sent=0,
                                   verified_index=None, calibrated=False,
                                   reason="blocked")
    journal = SimpleNamespace(record=lambda e: None, status=lambda: {})
    svc = ObserverPilotService(executor=Executor(), journal=journal,
                               clock=lambda: 1000.0)
    svc._pending[1] = {
        "id": "s1", "slot_number": 1, "source_id": "src", "team_id": "t",
        "from_index": 0, "to_index": 2, "rule": "R3", "reason": "r",
        "decision": {"slot_number": 1, "source_id": "src", "from_index": 0,
                     "to_index": 2, "rule": "R3", "reason": "r",
                     "evidence": {}, "decided_at": 999.0},
        "mode": "semi_auto", "created_at": 999.0, "expires_at": 2000.0,
        "status": "pending"}
    out = await svc.approve_suggestion("s1")
    assert out["status"] == "blocked_kill_switch"
    assert svc.pending_for_slot(1)["id"] == "s1"

async def test_ceremony_duplicate_listener_notified_once():
    from app.services.ceremony.service import CeremonyService
    svc = CeremonyService(); seen = []
    async def good(m): seen.append(m)
    svc.add_listener(good); svc.add_listener(good)
    await svc.start(team_name="Alpha")
    assert len(seen) == 1

def test_queue_candidate_slot_and_opponents_not_coerced():
    from app.services.replay.queue import ReplayQueue
    queue = ReplayQueue(SimpleNamespace(), director_provider=lambda: {},
                        phase_provider=lambda: "mid_game",
                        fights_provider=lambda: [])
    base = {"kind": "fight", "window_start": 1, "window_end": 10, "score": 50}
    assert queue.handle_candidate({**base, "slot_number": True}) is None
    assert queue.handle_candidate({**base, "slot_number": 1.9}) is None
    entry = queue.handle_candidate({**base, "opponents": "TeamB"})
    assert entry is not None and entry.opponents == ["TeamB"]

def test_qa_bad_samples_and_int_event_ids_do_not_crash():
    from app.services.grenade_trajectory.engine import estimate_arc
    assert estimate_arc((0, 0), (10, 0), coordinate_space="x",
                        samples=float("nan")) is None
    from app.services.replay.buffer import BufferedEvent
    from app.services.replay.highlights import HighlightDetector
    evs = [BufferedEvent(event_id=i, ts=100.0 + i, type="kill_event",
                         payload={"killer": "V", "victim": f"X{i}",
                                  "killerTeam": "A", "victimTeam": "B"})
           for i in range(3)]
    assert HighlightDetector().score_events(evs)
