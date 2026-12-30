"""Phase 46 Batch D — ledger residuals (services/core/api/registry).

Each test was written failing-first against the Phase 44/45 ledger item
it covers; see the Phase 46 Batch D report for the root-cause table.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

# ── 1. Feed-ingest partial failure ────────────────────────────────────


class _FakeAdapter:
    adapter_id = "fake"

    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    async def ingest(self, event):
        self.calls.append(event.event_id)
        if self.fail_at is not None and len(self.calls) - 1 == self.fail_at:
            raise RuntimeError("bus down")
        return f"bus-{event.event_id}"


def _ingest_body(ids):
    from app.api.v1.feed.router import IngestRequest
    from app.services.feed_adapter import NormalizedEvent

    return IngestRequest(events=[
        NormalizedEvent(event_id=i, event_type="kill", team="T1") for i in ids
    ])


def _operator():
    from app.core.security import TokenPayload

    return TokenPayload(user_id="u1", username="op", role="operator")


async def test_feed_ingest_partial_failure_returns_published_ids(monkeypatch):
    from app.api.v1.feed import router as feed_router

    adapter = _FakeAdapter(fail_at=1)
    monkeypatch.setattr(feed_router.feed_service, "_active", adapter, raising=False)
    monkeypatch.setattr(
        type(feed_router.feed_service), "active",
        property(lambda self: adapter), raising=False,
    )
    with pytest.raises(HTTPException) as exc:
        await feed_router.ingest_events(
            _ingest_body(["e1", "e2", "e3"]), user=_operator(), db=None
        )
    assert exc.value.status_code == 503
    detail = exc.value.detail
    assert isinstance(detail, dict), detail
    assert detail["event_ids"] == ["bus-e1"]
    assert detail["ingested"] == 1
    assert detail["failed_event_id"] == "e2"
    assert detail["failed_index"] == 1


async def test_feed_adapter_ingest_is_idempotent_per_event_id():
    from app.services.feed_adapter import NormalizedEvent
    from app.services.feed_adapter.base import BaseFeedAdapter

    published = []

    class _Bus:
        async def publish(self, **kw):
            published.append(kw)
            return f"bus-{len(published)}"

    class _Adapter(BaseFeedAdapter):
        adapter_id = "test"

        async def connect(self):
            self._connected = True

        async def disconnect(self):
            self._connected = False

    adapter = _Adapter(bus=_Bus())
    ev = NormalizedEvent(event_id="dup-1", event_type="kill", team="T1")
    first = await adapter.ingest(ev)
    # Client retry of the same event (same event_id) must not re-publish.
    second = await adapter.ingest(
        NormalizedEvent(event_id="dup-1", event_type="kill", team="T1")
    )
    assert first == second
    assert len(published) == 1
    # A different event still publishes.
    third = await adapter.ingest(
        NormalizedEvent(event_id="dup-2", event_type="kill", team="T1")
    )
    assert third != first
    assert len(published) == 2


# ── 2. Vision-intelligence state reset ────────────────────────────────


def _vi_service():
    from app.services.vision_intelligence.service import VisionIntelligenceService

    bus = SimpleNamespace(subscribe=lambda **kw: None, unsubscribe=lambda sid: None)
    return VisionIntelligenceService(
        bus=bus,
        slot_resolver=SimpleNamespace(),
        fight_detector=SimpleNamespace(),
        tracker_provider=lambda tid, name: SimpleNamespace(),
    )


def test_vi_stop_resets_per_match_state():
    svc = _vi_service()
    svc.zone_state.update_zone(
        {"zone_phase": 8, "safe_center": (10, 10), "safe_radius": 5}, ts=100.0
    )
    svc.derivations.zone_clock.observe({"zone_phase": 8}, ts=100.0)
    svc._team_alive["T1"] = 2
    svc._known_fight_ids.add("f1")
    svc._last_zone_pull_ts = 100.0
    svc.start()
    svc.stop()
    assert svc.zone_state.phase is None
    assert svc.zone_state.safe_center is None
    assert svc.derivations.zone_clock.phase is None
    assert svc._team_alive == {}
    assert svc._known_fight_ids == set()
    assert svc._last_zone_pull_ts is None


async def test_vi_next_match_resets_state():
    from app.core.event_bus import BaseEvent, EventRecord

    svc = _vi_service()
    svc.zone_state.update_zone({"zone_phase": 8}, ts=100.0)
    svc._team_alive["T1"] = 2
    for match_id in ("match-1", "match-2"):
        rec = EventRecord(event=BaseEvent(
            event_type="unknown_type", data={}, match_id=match_id))
        await svc.handle_record(rec)
        if match_id == "match-1":
            assert svc.zone_state.phase == 8  # first match: no reset
    # New match: previous match's zone/alive state must not suppress it.
    assert svc.zone_state.phase is None
    assert svc._team_alive == {}


# ── 3. Director set_on_air rollback ───────────────────────────────────


async def test_director_camera_rolls_back_when_set_on_air_fails(monkeypatch):
    import importlib

    director_router = importlib.import_module("app.api.v1.director.router")
    from app.api.v1.director.schemas import CameraRequest

    state = {"active_camera": 3}

    class _Director:
        def snapshot(self):
            return dict(state)

        async def set_camera(self, slot, updated_by=None):
            state["active_camera"] = slot
            return dict(state)

    class _Manager:
        async def set_on_air(self, slot, set_by=None):
            raise RuntimeError("capture manager down")

    stub = types.ModuleType("app.api.v1.video.router")
    stub.multi_device_manager = _Manager()
    monkeypatch.setitem(sys.modules, "app.api.v1.video.router", stub)
    monkeypatch.setattr(director_router, "director_service", _Director())

    with pytest.raises(HTTPException) as exc:
        await director_router.set_director_camera(
            CameraRequest(slot=7), user=_operator()
        )
    assert exc.value.status_code == 503
    assert state["active_camera"] == 3  # rolled back, not diverged at 7


# ── 4. ServiceCache bounded LRU + copy-on-read ────────────────────────


async def test_service_cache_local_tier_is_bounded_lru():
    from app.core.service_cache import ServiceCache

    cache = ServiceCache("t46", ttl=60, max_local_entries=2)
    await cache.set("k", "a", "a")
    await cache.set("k", "b", "b")
    assert (await cache.get("k", "a")) == (True, "a")  # touch a -> MRU
    await cache.set("k", "c", "c")  # evicts b (LRU), not a
    assert (await cache.get("k", "b"))[0] is False
    assert (await cache.get("k", "a")) == (True, "a")
    assert (await cache.get("k", "c")) == (True, "c")
    assert len(cache._local) <= 2


async def test_service_cache_mutable_values_are_copied():
    from app.core.service_cache import ServiceCache

    cache = ServiceCache("t46copy", ttl=60)
    original = [{"id": 1}]
    await cache.set("k", original, "x")
    original.append({"id": 2})  # caller mutation after set
    hit, value = await cache.get("k", "x")
    assert hit and value == [{"id": 1}]
    value.append({"id": 99})  # reader mutation
    hit, again = await cache.get("k", "x")
    assert again == [{"id": 1}]


# ── 5. Event bus partial failure / dead letter / stale queue ─────────


def _bus():
    from app.core.event_bus import EventBus

    bus = EventBus()
    bus._running = True
    return bus


async def test_event_bus_redis_partial_failure_still_dispatches_once():
    from redis.exceptions import RedisError

    bus = _bus()
    bus._transport = "redis"
    xadded = []

    class _Redis:
        async def xadd(self, *a, **kw):
            xadded.append(a)

    class _PubSub:
        async def publish(self, *a, **kw):
            raise RedisError("pubsub down")

    bus._redis = _Redis()
    bus._pubsub_redis = _PubSub()
    received = []
    bus.subscribe("s1", lambda rec: received.append(rec), ["kill_event"])

    event_id = await bus.publish("kill_event", {"k": 1}, match_id="m1")
    # Local dispatch is the live path: caller gets the id (no retry
    # duplicate), subscriber got it exactly once, nothing dead-lettered
    # for a later duplicate re-persist.
    assert event_id is not None
    assert len(received) == 1
    assert bus._dead_letter_queue == []


async def test_event_bus_publish_batch_counts_only_actual_successes():
    from redis.exceptions import RedisError

    bus = _bus()
    bus._transport = "redis"

    class _Pipe:
        def __init__(self):
            self.n = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def xadd(self, *a, **kw):
            self.n += 1

        async def execute(self, raise_on_error=True):
            assert raise_on_error is False
            return ["1-0", RedisError("boom"), "2-0"]

    bus._redis = SimpleNamespace(pipeline=lambda: _Pipe())
    count = await bus.publish_batch(
        [("kill_event", {}), ("kill_event", {}), ("kill_event", {})]
    )
    assert count == 2
    assert bus._stats["events_published"] == 2
    assert len(bus._dead_letter_queue) == 1


async def test_dead_letter_retry_failure_is_not_logged_recovered(caplog):
    import logging

    from app.core.event_bus import BaseEvent, EventRecord, EventStatus

    bus = _bus()
    record = EventRecord(event=BaseEvent(event_type="kill_event", data={}))
    record.retry_count = record.max_retries  # next failure re-dead-letters
    bus._dead_letter_queue = [record]
    record.status = EventStatus.DEAD_LETTER

    async def _boom(event):
        raise RuntimeError("db down")

    bus._persist_event = _boom
    with caplog.at_level(logging.INFO):
        recovered = await bus._retry_dead_letter_once()
    assert recovered == 0
    assert "recovered" not in caplog.text
    # Exactly one dead-letter entry remains (no duplicate append).
    assert bus._dead_letter_queue == [record]


async def test_event_bus_disconnect_drains_stale_processing_queue():
    from app.core.event_bus import BaseEvent, EventRecord

    bus = _bus()
    bus._enqueue_for_processing(
        2, EventRecord(event=BaseEvent(event_type="kill_event", data={})))
    assert bus._processing_queue.qsize() == 1
    await bus.disconnect()
    assert bus._processing_queue.qsize() == 0


# ── 6. verify_feed_token never raises ─────────────────────────────────


def test_verify_feed_token_never_raises_on_non_str():
    from app.api.v1.video.feed_token import mint_feed_token, verify_feed_token

    token = mint_feed_token(secret="s3cret-test")
    assert verify_feed_token(token, secret="s3cret-test") is True
    for bad in (123, 4.5, b"ft1.x.y", ["ft1"], {"t": 1}, object(), True):
        assert verify_feed_token(bad, secret="s3cret-test") is False
    assert verify_feed_token(token, secret=12345) is False
    assert verify_feed_token(token, secret=b"s3cret-test") is False


# ── 7. DTZ003 utcnow ──────────────────────────────────────────────────


def test_base_event_timestamp_is_timezone_aware():
    from app.core.event_bus import BaseEvent

    ev = BaseEvent(event_type="kill_event", data={})
    parsed = datetime.fromisoformat(ev.timestamp_iso)
    assert parsed.tzinfo is not None


def test_no_utcnow_in_batch_d_scope():
    root = Path(__file__).resolve().parents[2] / "app"
    scoped = [root / "services", root / "core", root / "api"]
    offenders = []
    for base in scoped:
        for path in base.rglob("*.py"):
            if "observer_pilot" in path.parts:
                continue
            if "datetime.utcnow" in path.read_text():
                offenders.append(str(path.relative_to(root)))
    assert offenders == []


async def test_end_match_with_naive_stored_start_time():
    from app.services.match_service import MatchService

    match = SimpleNamespace(
        status="live",
        actual_start_time=datetime.now(timezone.utc).replace(tzinfo=None)
        - timedelta(seconds=90),
        actual_end_time=None,
        duration_seconds=None,
    )

    class _Result:
        def scalar_one_or_none(self):
            return match

    class _Session:
        async def execute(self, stmt):
            return _Result()

        async def commit(self):
            pass

        async def refresh(self, obj):
            pass

    svc = MatchService(_Session())
    ended = await svc.end_match("m1")
    assert ended.actual_end_time.tzinfo is not None
    assert 85 <= ended.duration_seconds <= 95


# ── 8. Ruff select pinning ────────────────────────────────────────────


def test_ruff_config_pins_select_with_documented_ignores():
    import tomllib

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    cfg = tomllib.loads(pyproject.read_text())
    lint = cfg["tool"]["ruff"]["lint"]
    assert set(lint["select"]) >= {"E9", "F", "B"}
    # FastAPI Depends() defaults and deliberate raise-in-except sites.
    assert "B008" in lint["ignore"]
    assert "B904" in lint["ignore"]


# ── 9. Registry races / explicit session ──────────────────────────────


def test_registry_explicit_session_served_when_env_unset(monkeypatch, tmp_path):
    from app.ml.registry import VisionModelRegistry

    monkeypatch.delenv("VISION_MODEL_PATH", raising=False)
    reg = VisionModelRegistry()
    reg._session = object()  # explicitly loaded session
    reg._model_path = tmp_path / "best.onnx"
    detector = reg.get_detector("killfeed")
    assert detector is not None
    # refresh() must not unload an explicit session just because the
    # env var is unset.
    reg.refresh()
    assert reg.is_loaded()


def test_registry_concurrent_load_constructs_one_session(monkeypatch, tmp_path):
    from app.ml import registry as registry_mod

    model = tmp_path / "best.onnx"
    model.write_bytes(b"fake")
    constructions = []

    class _Session:
        def __init__(self, path, providers=None):
            constructions.append(path)
            threading.Event().wait(0.05)  # widen the race window

        def get_inputs(self):
            return [SimpleNamespace(name="in")]

        def get_outputs(self):
            return [SimpleNamespace(name="out")]

    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.InferenceSession = _Session
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setenv("VISION_MODEL_PATH", str(model))

    reg = registry_mod.VisionModelRegistry()
    reg._onnxruntime_available = True
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(reg.load_model()))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [True] * 8
    assert len(constructions) == 1


def test_registry_failed_reload_keeps_previous_session(monkeypatch, tmp_path):
    from app.ml.registry import VisionModelRegistry

    monkeypatch.delenv("VISION_MODEL_PATH", raising=False)
    good = tmp_path / "good.onnx"
    good.write_bytes(b"x")
    reg = VisionModelRegistry()
    sentinel = object()
    reg._session = sentinel
    reg._model_path = good
    reg._onnxruntime_available = True
    bad = tmp_path / "bad.onnx"
    bad.write_bytes(b"y")
    fake_ort = types.ModuleType("onnxruntime")

    def _raise(path, providers=None):
        raise RuntimeError("corrupt")

    fake_ort.InferenceSession = _raise
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    assert reg.load_model(str(bad)) is False
    assert reg._session is sentinel  # working session survives


# ── 10. Stories service behaviour ─────────────────────────────────────


def test_parse_standings_tolerates_shapes_and_skips_garbage():
    from app.api.v1.stories.service import _parse_standings

    assert _parse_standings({"standings": [
        {"team_id": "t1", "placement": 1},
        {"team": "t2", "rank": "2"},
        {"id": 3, "place": 3},
        {"team_id": "t4"},                 # no placement -> skip
        {"placement": 5},                  # no team -> skip
        {"team_id": "t6", "placement": "x"},  # unparseable -> skip
        "garbage",
    ]}) == [
        {"team_id": "t1", "placement": 1},
        {"team_id": "t2", "placement": 2},
        {"team_id": "3", "placement": 3},
    ]
    assert _parse_standings({"results": [{"team_id": "a", "position": 4}]}) == [
        {"team_id": "a", "placement": 4}]
    assert _parse_standings({"standings": "nope"}) == []
    assert _parse_standings({}) == []


class _FakeScalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _FakeScalars(self._rows)


class _FakeDB:
    """Queue-backed AsyncSession stub for StoryService."""

    def __init__(self, objects=None, execute_rows=None):
        self.objects = objects or {}
        self.execute_rows = list(execute_rows or [])
        self.added = []
        self.deleted = []
        self.commits = 0

    async def get(self, model, key):
        return self.objects.get(key)

    async def execute(self, stmt):
        rows = self.execute_rows.pop(0) if self.execute_rows else []
        return _FakeResult(rows)

    def add(self, obj):
        self.added.append(obj)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj):
        pass


def _story(**kw):
    base = dict(id="s1", story_type="comeback", title="T", body="B",
                data={}, match_id="m1", status="generated",
                triggered_by=None, triggered_at_utc=None)
    base.update(kw)
    return SimpleNamespace(**base)


async def test_story_trigger_and_dismiss_lifecycle(monkeypatch):
    from app.api.v1.stories import service as stories

    story = _story()
    svc = stories.StoryService(_FakeDB(objects={"s1": story}))
    published = []

    async def _pub(event_type, story_obj, extra=None):
        published.append((event_type, extra))

    monkeypatch.setattr(svc, "_publish_bus_event", _pub)
    out = await svc.trigger("s1", "op", template_id="tpl", animation_style="fade")
    assert out.status == "triggered"
    assert out.triggered_by == "op"
    assert out.triggered_at_utc.tzinfo is not None
    assert published == [(stories.STORY_TRIGGER_EVENT,
                          {"template_id": "tpl", "animation_style": "fade"})]

    out = await svc.dismiss("s1", "op")
    assert out.status == "dismissed"
    assert published[-1][0] == stories.STORY_DISMISS_EVENT

    assert await svc.trigger("missing", "op") is None
    assert await svc.dismiss("missing", "op") is None


async def test_story_settings_global_fallback_and_upsert_guards():
    from app.api.v1.stories.service import StoryService

    global_row = SimpleNamespace(story_type="comeback", template="t",
                                 animation_style="a")
    # Tournament has none -> global defaults served.
    svc = StoryService(_FakeDB(execute_rows=[[], [global_row]]))
    assert await svc.get_settings("tour-1") == [
        {"story_type": "comeback", "template": "t", "animation_style": "a"}]
    # No tournament -> no second query, empty is honest.
    svc = StoryService(_FakeDB(execute_rows=[[]]))
    assert await svc.get_settings(None) == []

    # All-invalid upsert refuses (422) instead of wiping settings.
    svc = StoryService(_FakeDB())
    with pytest.raises(HTTPException) as exc:
        await svc.upsert_settings("tour-1", [
            {"story_type": "bogus", "template": "x", "animation_style": "y"}])
    assert exc.value.status_code == 422
    assert svc.db.deleted == [] and svc.db.added == []

    # Duplicate story_type: last wins, one row inserted.
    svc = StoryService(_FakeDB(execute_rows=[[], []]))
    await svc.upsert_settings("tour-1", [
        {"story_type": "comeback", "template": "old", "animation_style": "a"},
        {"story_type": "comeback", "template": "new", "animation_style": "b"},
        {"story_type": "bogus", "template": "x", "animation_style": "y"},
    ])
    assert len(svc.db.added) == 1
    assert svc.db.added[0].template == "new"


async def test_story_generate_persists_agent_output(monkeypatch):
    from app.api.v1.stories.service import StoryService

    match = SimpleNamespace(id="m1", tournament_id="tour-9")
    svc = StoryService(_FakeDB(objects={"m1": match}))

    class _Agent:
        async def generate_stories(self, match_id, types_, context):
            return [{"type": "comeback", "title": "T", "body": "B",
                     "data": {"x": 1}, "confidence": 0.9}]

    monkeypatch.setattr(svc, "_agent", lambda: _Agent())
    stories = await svc.generate("m1", ["comeback"], {})
    assert len(stories) == 1
    assert stories[0].tournament_id == "tour-9"  # resolved from match
    assert stories[0].status == "generated"
    assert svc.db.commits == 1

    # Unknown match: story kept, match_id nulled, no invented tournament.
    svc2 = StoryService(_FakeDB(objects={}))
    monkeypatch.setattr(svc2, "_agent", lambda: _Agent())
    stories2 = await svc2.generate("ghost", ["comeback"], {})
    assert stories2[0].match_id is None
    assert stories2[0].tournament_id is None


async def test_story_provider_identity_lookups():
    from app.api.v1.stories.service import DBStoryDataProvider

    team = SimpleNamespace(id="t1", name="Alpha", tag="ALP")
    player = SimpleNamespace(id="p1", name="N", ign="IGN", team_id="t1")
    orphan = SimpleNamespace(id="p2", name="O", ign="ORP", team_id="gone")
    provider = DBStoryDataProvider(
        _FakeDB(objects={"t1": team, "p1": player, "p2": orphan}))
    assert await provider.get_team("t1") == {"id": "t1", "name": "Alpha", "tag": "ALP"}
    assert await provider.get_team("nope") is None
    assert (await provider.get_player("p1"))["team_name"] == "Alpha"
    assert (await provider.get_player("p2"))["team_name"] is None
    assert await provider.get_player("nope") is None
