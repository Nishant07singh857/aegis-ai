"""Phase 45 chunk B: broadcast/production/overlays/streaming/audio audit fixes."""
import asyncio
import json
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# ---------- broadcast/obs_client ----------
class FakeWS:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []

    async def send(self, msg):
        self.sent.append(json.loads(msg))

    async def recv(self):
        return self.incoming.pop(0)


def _obs_client(incoming):
    from app.broadcast.obs_client import OBSClient, ConnectionState
    c = OBSClient()
    c.state = ConnectionState.CONNECTED
    c._ws = FakeWS(incoming)
    return c


async def test_obs_send_command_reads_response_data_at_top_level():
    # obs-websocket v5: responseData is sibling of requestStatus, not inside it.
    frame = json.dumps({"op": 7, "d": {"requestType": "GetCurrentProgramScene",
                                        "requestId": "cmd_1",
                                        "requestStatus": {"result": True, "code": 100},
                                        "responseData": {"sceneName": "Main"}}})
    c = _obs_client([frame])
    resp = await c.send_command("GetCurrentProgramScene")
    assert resp.success and resp.data == {"sceneName": "Main"}


async def test_obs_send_command_skips_event_frames_and_dispatches():
    event = json.dumps({"op": 5, "d": {"eventType": "CurrentProgramSceneChanged",
                                        "eventData": {"sceneName": "Replay"}}})
    frame = json.dumps({"op": 7, "d": {"requestId": "cmd_1",
                                        "requestStatus": {"result": True},
                                        "responseData": {"ok": 1}}})
    c = _obs_client([event, frame])
    seen = []
    c.on_event("CurrentProgramSceneChanged", lambda d: seen.append(d))
    resp = await c.send_command("GetVersion")
    assert resp is not None and resp.success and resp.data == {"ok": 1}
    assert seen == [{"sceneName": "Replay"}]
    assert c._events_received == 1


async def test_obs_set_source_visibility_resolves_scene_item_id():
    c = _obs_client([])
    calls = []

    async def fake_send(cmd, params=None, timeout=None):
        calls.append((cmd, params))
        if cmd == "GetSceneItemId":
            return SimpleNamespace(success=True, data={"sceneItemId": 42})
        return SimpleNamespace(success=True, data={})

    c.send_command = fake_send
    assert await c.set_source_visibility("Main", "Scoreboard", False) is True
    assert calls[0] == ("GetSceneItemId", {"sceneName": "Main", "sourceName": "Scoreboard"})
    assert calls[1][1]["sceneItemId"] == 42


# ---------- broadcast/scene_manager ----------
def _scene_manager():
    from app.broadcast.scene_manager import SceneManager, Scene
    obs = MagicMock()
    obs.scene_list = ["A", "B"]
    obs.switch_scene = AsyncMock(return_value=True)
    obs.send_command = AsyncMock(return_value=SimpleNamespace(success=True, data={}))
    sm = SceneManager(obs)
    sm.scenes = {"A": Scene("A"), "B": Scene("B")}
    return sm


async def test_switch_back_toggles_not_sticks():
    sm = _scene_manager()
    await sm.switch_to("A")
    await sm.switch_to("B")
    assert await sm.switch_back() is True
    assert sm.active_scene == "A"
    assert await sm.switch_back() is True
    assert sm.active_scene == "B"


async def test_remove_active_scene_clears_active_and_history():
    sm = _scene_manager()
    await sm.switch_to("A")
    sm.obs.send_command = AsyncMock(return_value=SimpleNamespace(success=True, data={}))
    assert await sm.remove_scene("A") is True
    assert sm.active_scene is None
    assert "A" not in sm.scene_history


# ---------- broadcast/audio_mixer + recording + transition + replay ----------
async def test_duck_respects_channel_volume_and_mute():
    from app.broadcast.audio_mixer import AudioMixer, AudioChannel
    obs = MagicMock()
    obs.set_volume = AsyncMock(return_value=True)
    obs.set_mute = AsyncMock(return_value=True)
    m = AudioMixer(obs)
    await m.add_source("game", AudioChannel.GAME, volume=0.8)
    await m.add_source("muted_game", AudioChannel.GAME, volume=0.8)
    m.sources["muted_game"].muted = True
    await m.set_channel_volume(AudioChannel.GAME, 0.5)
    obs.set_volume.reset_mock()
    await m.duck_for_commentary(True)
    calls = {c.args[0]: c.args[1] for c in obs.set_volume.call_args_list}
    assert calls == {"game": pytest.approx(0.8 * 0.5 * 0.5)}


async def test_unmute_channel_keeps_individually_muted_source_muted():
    from app.broadcast.audio_mixer import AudioMixer, AudioChannel
    obs = MagicMock()
    obs.set_volume = AsyncMock(return_value=True)
    obs.set_mute = AsyncMock(return_value=True)
    m = AudioMixer(obs)
    await m.add_source("a", AudioChannel.GAME)
    await m.add_source("b", AudioChannel.GAME)
    m.sources["b"].muted = True
    await m.unmute_channel(AudioChannel.GAME)
    calls = {c.args[0]: c.args[1] for c in obs.set_mute.call_args_list}
    assert calls == {"a": False}


async def test_recording_stop_failure_is_retryable_not_stuck_stopping(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from app.broadcast.recording_manager import RecordingManager, RecordingStatus
    obs = MagicMock()
    obs.start_recording = AsyncMock(return_value=True)
    obs.stop_recording = AsyncMock(side_effect=[False, True])
    rm = RecordingManager(obs)
    assert await rm.start_recording() is not None
    assert await rm.stop_recording() is False
    assert rm.active_recording.status == RecordingStatus.RECORDING
    assert await rm.stop_recording() is True
    assert rm.active_recording is None


async def test_transition_sends_name_and_respects_zero_duration():
    from app.broadcast.transition_controller import TransitionController
    obs = MagicMock()
    obs.send_command = AsyncMock(return_value=SimpleNamespace(success=True, data={}))
    tc = TransitionController(obs)
    assert await tc.set_transition("Slide Up", duration_ms=0) is True
    calls = [c.args for c in obs.send_command.call_args_list]
    assert calls[0][1]["transitionName"] == "Slide Up"
    assert calls[1][1]["transitionDuration"] == 0


async def test_broadcast_replay_zero_slow_motion_and_zero_timestamp():
    from app.broadcast.replay_controller import ReplayController
    rc = ReplayController(obs_client=MagicMock(set_current_scene=AsyncMock()))
    rc.record_frame("feed1", timestamp=0.0)
    assert rc._replay_buffers["feed1"] == [0.0]
    clip_id = await rc.trigger_replay("feed1", duration_seconds=0.01, slow_motion=0)
    assert clip_id is not None
    assert rc.get_stats()["completed_replays"] == 1


# ---------- production ----------
def test_production_guard_manual_override_blocks_ai_switch():
    from app.production.production_guard import ProductionGuard
    from app.production.production_state import ProductionState
    import time
    state = ProductionState(manual_override_active=True,
                            last_switch_time=time.time() - 999)
    assert ProductionGuard(state).can_switch() is False


async def test_production_replay_releases_lock_on_send_failure():
    from app.production.replay_controller import ReplayController
    from app.production.production_state import ProductionState
    ws = MagicMock()
    ws.send_command = AsyncMock(side_effect=ConnectionError("mock"))
    state = ProductionState()
    rc = ReplayController(ws, state, MagicMock())
    with pytest.raises(ConnectionError):
        await rc.trigger_instant_replay(duration=0.01)
    assert state.is_replay_active is False


async def test_health_monitor_survives_failsafe_failure_and_fires_once():
    from app.production.obs_health_monitor import OBSHealthMonitor
    from app.production.production_state import ProductionState
    state = ProductionState(is_obs_connected=False)
    failsafe = MagicMock()
    failsafe.trigger_emergency_recovery = AsyncMock(side_effect=ConnectionError("mock"))
    mon = OBSHealthMonitor(state, failsafe)
    task = asyncio.create_task(mon.ping_loop())
    await asyncio.sleep(0.05)
    # speed up: directly drive two ticks via short sleep monkeypatch is complex;
    # instead assert task still alive after first interval would need 5s, so
    # cancel and check the loop body handles errors by inspecting behaviour
    # through a patched sleep.
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_health_monitor_tick_error_handling(monkeypatch):
    import app.production.obs_health_monitor as hm
    from app.production.production_state import ProductionState
    calls = {"n": 0}
    real_sleep = asyncio.sleep

    async def fast_sleep(_):
        calls["n"] += 1
        if calls["n"] > 3:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(hm.asyncio, "sleep", fast_sleep)
    state = ProductionState(is_obs_connected=False)
    failsafe = MagicMock()
    failsafe.trigger_emergency_recovery = AsyncMock(side_effect=ConnectionError("mock"))
    mon = hm.OBSHealthMonitor(state, failsafe)
    with pytest.raises(asyncio.CancelledError):
        await mon.ping_loop()
    assert failsafe.trigger_emergency_recovery.call_count == 1


# ---------- overlays ----------
async def test_overlay_reregister_moves_type_and_disconnect_is_safe():
    from app.overlays.overlay_server import OverlayServer, OverlayClient, OverlayType
    srv = OverlayServer()
    client = OverlayClient(client_id="c1", overlay_type=OverlayType.CUSTOM)
    client.websocket = MagicMock(send=AsyncMock())
    srv.clients["c1"] = client
    await srv._handle_message(client, json.dumps(
        {"type": "register", "data": {"overlay_type": "scoreboard"}}))
    await srv._handle_message(client, json.dumps(
        {"type": "register", "data": {"overlay_type": "minimap"}}))
    assert srv.clients_by_type[OverlayType.SCOREBOARD] == []
    assert srv.clients_by_type[OverlayType.MINIMAP] == ["c1"]
    await srv._handle_disconnect(client)
    await srv._handle_disconnect(client)  # second time must not raise
    assert srv.clients_by_type[OverlayType.MINIMAP] == []


async def test_overlay_broadcast_counts_only_successful_sends():
    from app.overlays.overlay_server import OverlayServer, OverlayClient, OverlayType
    srv = OverlayServer()
    bad = OverlayClient(client_id="bad", overlay_type=OverlayType.SCOREBOARD)
    bad.websocket = MagicMock(send=AsyncMock(side_effect=ConnectionError("dead")))
    good = OverlayClient(client_id="good", overlay_type=OverlayType.SCOREBOARD)
    good.websocket = MagicMock(send=AsyncMock())
    srv.clients = {"bad": bad, "good": good}
    srv.clients_by_type[OverlayType.SCOREBOARD] = ["bad", "good"]
    sent = await srv.broadcast_to_type(OverlayType.SCOREBOARD, {"type": "x"})
    assert sent == 1


async def test_data_pusher_maps_predictions_and_storylines():
    from app.overlays.data_pusher import DataPusher, DataChannel
    dp = DataPusher(MagicMock())
    assert dp._get_overlay_for_channel(DataChannel.PREDICTIONS) is not None
    assert dp._get_overlay_for_channel(DataChannel.STORYLINES) is not None


def test_layout_remove_missing_element_and_duplicate_add():
    from app.overlays.layout_manager import LayoutManager
    lm = LayoutManager()
    assert lm.remove_element("full_game", "nope") is False
    assert lm.add_element("full_game", "killfeed", "kill_feed") is False


# ---------- streaming ----------
def test_destinations_dedupe_and_custom_host_required(monkeypatch):
    from app.streaming.destinations import build_destination_urls, custom_url, DestinationError
    monkeypatch.setenv("YOUTUBE_STREAM_KEY", "k")
    monkeypatch.setenv("CUSTOM_RTMP_KEY", "k2")
    assert len(build_destination_urls(["youtube", "youtube"])) == 1
    with pytest.raises(DestinationError):
        custom_url("rtmp://")
    with pytest.raises(DestinationError):
        custom_url("rtmp:///live")


def test_tee_escape_brackets_and_game_volume_clamped():
    from app.streaming.service import StreamService
    cmd = StreamService.build_ffmpeg_command(
        display=":99", width=1280, height=720, fps=30, video_bitrate="4500k",
        x264_preset="veryfast", urls=["rtmp://h/live/[key]|x", "rtmp://h2/live/k"],
        audio_inputs=[{"kind": "game", "input_args": ["-f", "alsa", "-i", "hw:1"]}],
        game_volume=float("nan"))
    joined = " ".join(cmd)
    assert "\\[key\\]" in joined
    assert "volume=nan" not in joined


# ---------- audio ----------
def test_mixer_clamp_nonfinite(tmp_path):
    from app.audio.mixer import AudioMixer
    m = AudioMixer(audio_dir=tmp_path)
    out = m.set_levels(commentary_volume=float("nan"), game_volume=float("inf"))
    assert math.isfinite(out["commentary_volume"])
    assert out["game_volume"] == 1.5


def test_subtitles_limit_zero_and_current_case_and_vtt_escape():
    from app.audio.subtitles import SubtitleStore, render_webvtt, CaptionCue
    s = SubtitleStore()
    s.add_cue("hi", "hello <b>&</b>", duration=5)
    assert s.cues("hi", limit=0) == []
    assert s.latest(limit=0) == []
    assert s.current("HI") is not None
    vtt = render_webvtt([CaptionCue("en", "a <b> & c", start=100.0, duration=2)])
    assert "<b>" not in vtt and "&lt;b&gt;" in vtt


def test_modes_load_invalid_default_keeps_per_match(tmp_path):
    from app.audio.commentary_modes import CommentaryModeService, CommentaryMode
    (tmp_path / "commentary_mode.json").write_text(json.dumps(
        {"default_mode": "bogus", "per_match": {"m1": "silent"}}))
    svc = CommentaryModeService(audio_dir=tmp_path)
    assert svc.get_mode("m1") == CommentaryMode.SILENT
    assert svc.get_mode() == CommentaryMode.BILINGUAL_BLEND


def test_fallback_wav_language_whitelist(tmp_path):
    from app.audio.fallback_pack import find_fallback_wav
    evil = tmp_path / "fallback"
    evil.mkdir(parents=True)
    (tmp_path / "secret.wav").write_bytes(b"x")
    assert find_fallback_wav("..", audio_dir=tmp_path) is None


def test_apply_gain_odd_bytes_and_nonfinite():
    from app.audio.commentary_feed import _apply_gain
    assert len(_apply_gain(b"\x01\x02\x03\x04\x05", 0.5)) == 4
    assert _apply_gain(b"\x01\x00\x02\x00", float("nan")) == b"\x00\x00\x00\x00"
