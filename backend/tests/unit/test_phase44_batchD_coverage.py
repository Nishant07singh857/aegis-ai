"""Phase 44 Batch D — coverage-gap tests for live-path branches.

Targets branches the full-suite coverage run (2026-12-23) showed untested
in high-risk live modules: rate-limit Redis-success path, feed-token
fail-closed paths, security helpers, cache delete/disconnect/stats,
event-bus dispatch/replay/circuit-breaker/dead-letter, the trained ->
heuristic fallback chain, WS revocation edges, principal-role fallback,
and killfeed event construction. Every test asserts behaviour, not
mere line execution.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta

import numpy as np
import pytest


# ───────────────────────── rate limit: Redis success ─────────────────────────

class _FakeRedisEval:
    def __init__(self, count):
        self.count = count
        self.calls = []

    async def eval(self, script, numkeys, key, window):
        self.calls.append((key, window))
        return self.count


async def test_rate_limit_redis_success_boundary_and_key(monkeypatch):
    """Redis path (previously only the Redis-down path was tested):
    count == max is allowed, max+1 denied, key is namespaced."""
    from app.core import rate_limit_middleware as rl

    fake = _FakeRedisEval(5)
    monkeypatch.setattr(rl, "_get_redis", lambda: fake)
    assert await rl.check_rate_limit("auth_token:1.2.3.4", 5) is True
    assert fake.calls == [("aegis:ratelimit:auth_token:1.2.3.4", 60)]

    fake.count = 6
    assert await rl.check_rate_limit("auth_token:1.2.3.4", 5) is False


async def test_rate_limit_redis_none_result_degrades_to_memory(monkeypatch):
    """A None from the Redis check must degrade to the in-memory
    limiter (still limiting), never admit unconditionally."""
    from app.core import rate_limit_middleware as rl

    async def _none(key, max_requests, window_seconds):
        return None

    monkeypatch.setattr(rl, "_check_rate_limit_redis", _none)
    key = f"batchd-none-{time.time_ns()}"
    assert await rl.check_rate_limit(key, 1) is True
    assert await rl.check_rate_limit(key, 1) is False


# ───────────────────────── feed token fail-closed ─────────────────────────

def _signed_feed_token(payload_obj, secret="batchd-secret"):
    raw = json.dumps(payload_obj, separators=(",", ":")).encode()
    enc = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    sig = hmac.new(secret.encode(), f"ft1.{enc}".encode(), hashlib.sha256).digest()
    return f"ft1.{enc}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


def test_feed_token_empty_and_unset_secret_fail_closed(monkeypatch):
    from app.api.v1.video import feed_token as ft

    with pytest.raises(ft.FeedTokenError):
        ft.mint_feed_token(600, secret="")
    token = ft.mint_feed_token(600, secret="batchd-secret", now=1000)
    assert ft.verify_feed_token(token, secret="", now=1001) is False

    def _raise():
        raise RuntimeError("unset")

    monkeypatch.setattr(ft, "_signing_secret", _raise)
    with pytest.raises(ft.FeedTokenError):
        ft.mint_feed_token(600)
    assert ft.verify_feed_token(token, now=1001) is False


def test_feed_token_signed_but_malformed_payload_rejected():
    """Valid HMAC is not enough: non-dict payload, bool exp, and a
    non-JSON payload must all fail closed."""
    from app.api.v1.video.feed_token import verify_feed_token

    assert verify_feed_token(
        _signed_feed_token(["video-feed"]), secret="batchd-secret", now=1000
    ) is False
    assert verify_feed_token(
        _signed_feed_token({"scope": "video-feed", "exp": True}),
        secret="batchd-secret", now=1000,
    ) is False
    # signed non-JSON payload
    enc = base64.urlsafe_b64encode(b"not json").rstrip(b"=").decode()
    sig = hmac.new(b"batchd-secret", f"ft1.{enc}".encode(), hashlib.sha256).digest()
    tok = f"ft1.{enc}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"
    assert verify_feed_token(tok, secret="batchd-secret", now=1000) is False


def test_feed_token_expiry_boundary_is_strict():
    from app.api.v1.video.feed_token import mint_feed_token, token_expiry_iso, verify_feed_token

    token = mint_feed_token(60, secret="batchd-secret", now=1000)  # exp=1060
    assert verify_feed_token(token, secret="batchd-secret", now=1059) is True
    assert verify_feed_token(token, secret="batchd-secret", now=1060) is False
    assert token_expiry_iso(token) is not None
    assert token_expiry_iso(_signed_feed_token({"exp": True})) is None
    assert token_expiry_iso("garbage") is None


# ───────────────────────── security manager ─────────────────────────

def test_security_invalid_role_rejected_and_explicit_expiry_honoured():
    from app.core.security import security_manager

    with pytest.raises(ValueError):
        security_manager.create_access_token("u1", "alice", role="superadmin")
    token = security_manager.create_access_token(
        "u1", "alice", role="operator", expires_delta=timedelta(minutes=5)
    )
    payload = security_manager.decode_token(token)
    assert payload is not None and payload.role == "operator"
    assert 0 < (payload.exp.timestamp() - time.time()) <= 5 * 60 + 5


def test_security_token_without_subject_rejected():
    """A correctly-signed token with no sub must not authenticate."""
    import jwt as pyjwt

    from app.config import settings
    from app.core.security import security_manager

    token = pyjwt.encode(
        {"username": "alice", "type": "access", "exp": int(time.time()) + 600},
        settings.SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )
    assert security_manager.decode_token(token) is None


def test_security_api_key_lifecycle():
    from app.core.security import security_manager

    raw, hashed = security_manager.generate_api_key()
    assert raw.startswith("aegis_") and raw not in hashed
    assert security_manager.verify_api_key(raw, hashed) is True
    assert security_manager.verify_api_key(raw + "x", hashed) is False
    assert security_manager.verify_api_key(raw, "") is False
    assert security_manager.verify_api_key(raw, None) is False
    assert security_manager.get_api_key_prefix(raw) == raw[:12] + "..."


def test_security_encrypt_roundtrip_and_tamper_detected():
    from app.core.security import security_manager

    cipher = security_manager.encrypt_data("sensitive-value")
    assert "sensitive-value" not in cipher
    assert security_manager.decrypt_data(cipher) == "sensitive-value"
    tampered = cipher[:-4] + ("AAAA" if not cipher.endswith("AAAA") else "BBBB")
    with pytest.raises(Exception):
        security_manager.decrypt_data(tampered)


def test_security_rate_limit_remaining_counts_and_prunes():
    from app.core.security import SecurityManager

    sm = SecurityManager.__new__(SecurityManager)
    import threading

    sm._rate_limits = {}
    sm._rate_limit_lock = threading.Lock()
    assert sm.get_rate_limit_remaining("k", max_requests=0) == 0
    assert sm.get_rate_limit_remaining("k", max_requests=3) == 3
    assert sm.check_rate_limit("k", max_requests=3) is True
    assert sm.get_rate_limit_remaining("k", max_requests=3) == 2
    # stale entries are pruned, not counted forever
    sm._rate_limits["k"] = [time.time() - 3600]
    assert sm.get_rate_limit_remaining("k", max_requests=3, window_seconds=60) == 3
    assert "k" not in sm._rate_limits


# ───────────────────────── cache / service cache ─────────────────────────

class _FakeCacheRedis:
    def __init__(self, fail=False):
        self.fail = fail
        self.deleted = []
        self.closed = False

    async def delete(self, key):
        if self.fail:
            raise ConnectionError("down")
        self.deleted.append(key)
        return 1

    async def close(self):
        self.closed = True


async def test_cache_delete_success_failure_and_disconnect():
    from app.core.cache import CacheManager

    cm = CacheManager()
    fake = _FakeCacheRedis()
    cm._redis = fake
    assert await cm.delete("teams") is True
    assert fake.deleted == ["aegis:cache:teams"]
    assert cm.get_stats()["deletes"] == 1

    cm._redis = _FakeCacheRedis(fail=True)
    assert await cm.delete("teams") is False  # fail closed, no raise

    cm._redis = fake
    await cm.disconnect()
    assert fake.closed is True and cm._redis is None
    await cm.disconnect()  # idempotent when never connected


def test_cache_stats_hit_rate():
    from app.core.cache import CacheManager

    cm = CacheManager()
    assert cm.get_stats()["hit_rate"] == 0
    cm._stats.update(hits=3, misses=1)
    stats = cm.get_stats()
    assert stats["hit_rate"] == 0.75 and stats["total_operations"] == 4


async def test_service_cache_redis_hit_deserializes_and_local_expiry(monkeypatch):
    from app.core import service_cache as sc

    async def fake_get(key):
        return {"n": 41}

    monkeypatch.setattr(sc.cache_manager, "get", fake_get)
    cache = sc.ServiceCache("batchd", ttl=60, deserialize=lambda v: v["n"] + 1)
    hit, value = await cache.get("thing", "1")
    assert (hit, value) == (True, 42)

    async def fake_miss(key):
        return None

    monkeypatch.setattr(sc.cache_manager, "get", fake_miss)
    cache._local[cache._key("thing", "2")] = (time.time() - 1, "stale")
    hit, value = await cache.get("thing", "2")
    assert (hit, value) == (False, None)  # expired local entry evicted
    assert cache._key("thing", "2") not in cache._local


# ───────────────────────── event bus ─────────────────────────

def _memory_bus():
    from app.core.event_bus import EventBus

    bus = EventBus()
    bus._running = True
    bus._transport = "memory"
    return bus


async def test_event_bus_wildcard_sync_inactive_and_filter():
    bus = _memory_bus()
    seen = []
    bus.subscribe("wild", lambda record: seen.append(record.event.event_type), "*")
    bus.subscribe("filtered", lambda r: seen.append("filtered"), "kill",
                  filter_func=lambda e: False)
    bus.subscribe("inactive", lambda r: seen.append("inactive"), "kill")
    bus._subscribers["inactive"].is_active = False
    event_id = await bus.publish("kill", {"x": 1}, match_id="m1")
    assert event_id is not None
    assert seen == ["kill"]  # wildcard sync callback only


async def test_event_bus_batch_get_and_replay_filters():
    bus = _memory_bus()
    count = await bus.publish_batch(
        [("kill", {"a": 1}), ("zone", {"b": 2}), ("kill", {"c": 3})],
        match_id="m9",
    )
    assert count == 3
    events = await bus.get_match_events("m9", event_type="kill")
    assert len(events) == 2
    found = await bus.get_event(events[0]["event_id"])
    assert found["event_id"] == events[0]["event_id"]
    assert await bus.get_event("no-such-id") is None
    replayed = [e async for e in bus.replay_events("m9", event_types=["zone"], speed=0)]
    assert [e["event_type"] for e in replayed] == ["zone"]
    assert all(e["status"] == "replayed" for e in replayed)


def test_event_bus_circuit_breaker_opens_and_half_opens():
    bus = _memory_bus()
    assert bus._check_circuit_breaker("svc") is False
    for _ in range(bus.circuit_breaker_threshold):
        bus._record_failure("svc")
    assert bus._check_circuit_breaker("svc") is True  # open
    bus._circuit_open_time["svc"] = time.time() - bus.circuit_breaker_reset_seconds - 1
    assert bus._check_circuit_breaker("svc") is False  # half-open resets
    assert bus._failure_count["svc"] == 0


async def test_event_bus_process_failure_retries_then_dead_letters(monkeypatch):
    from app.core.event_bus import BaseEvent, EventRecord, EventStatus

    bus = _memory_bus()

    async def boom(event):
        raise RuntimeError("db down")

    monkeypatch.setattr(bus, "_persist_event", boom)
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    record = EventRecord(event=BaseEvent(event_type="kill", data={}))
    record.max_retries = 1
    await bus._process_event(record)  # retry path: re-queued with backoff
    assert record.retry_count == 1 and sleeps == [2]
    assert bus._processing_queue.qsize() == 1
    await bus._process_event(record)  # exhausted: dead letter
    assert record.status == EventStatus.DEAD_LETTER
    assert bus._dead_letter_queue == [record]


async def test_event_bus_redis_publish_failure_degrades_to_local_dispatch():
    # Phase 46 contract (supersedes the Phase 44 expectation that a
    # Redis-stage failure dead-lettered and returned None): the Redis
    # stage is persistence/broadcast only, local dispatch is the live
    # path. Dead-lettering + returning None made callers retry and
    # duplicate an event local subscribers had never seen. Now the
    # event dispatches locally exactly once, publish returns its id,
    # the degradation is counted in events_failed, and nothing is
    # dead-lettered for a Redis-stage-only failure.
    from redis.exceptions import RedisError

    bus = _memory_bus()
    bus._transport = "redis"
    seen = []

    async def _record(record):
        seen.append(record.event.event_type)

    bus.subscribe("local", _record, "kill")

    class _BoomRedis:
        async def xadd(self, *a, **k):
            raise RedisError("connection lost")

    bus._redis = _BoomRedis()
    result = await bus.publish("kill", {"x": 1}, match_id="m1")
    assert result is not None
    assert seen == ["kill"]  # local dispatch exactly once
    assert bus._stats["events_failed"] == 1  # degradation counted
    assert bus._stats["events_published"] == 1
    assert bus._dead_letter_queue == []


def test_event_bus_dead_letter_cap_trims_oldest():
    from app.core.event_bus import BaseEvent, EventRecord

    bus = _memory_bus()
    bus.max_dead_letter_queue = 2
    records = [EventRecord(event=BaseEvent(event_type=f"e{i}", data={}))
               for i in range(3)]
    for r in records:
        bus._add_to_dead_letter(r, "err")
    assert bus._dead_letter_queue == records[1:]
    assert bus._stats["dead_letter_size"] == 2


# ───────────────────────── fallback chain ─────────────────────────

def _result(name, boxes=1):
    from app.ml.detection_result import DetectionBox, DetectionResult

    return DetectionResult(
        detector_name=name,
        boxes=[DetectionBox(x=0, y=0, width=1, height=1, confidence=0.9,
                            label="killfeed_entry")] * boxes,
        labels=["killfeed_entry"] * boxes,
        confidences=[0.9] * boxes,
    )


class _StubDetector:
    def __init__(self, result=None, exc=None):
        self.result, self.exc = result, exc
        self.calls = 0
        self.reset_called = False

    async def detect(self, frame, **kwargs):
        self.calls += 1
        if self.exc:
            raise self.exc
        return self.result

    def reset(self):
        self.reset_called = True


async def test_fallback_chain_trained_success_short_circuits():
    from app.ml.fallback_chain import ChainedDetector

    heuristic = _StubDetector(_result("heur"))
    chain = ChainedDetector(trained=_StubDetector(_result("model")),
                            heuristic=heuristic)
    out = await chain.detect(np.zeros((10, 10, 3), dtype=np.uint8))
    assert out.detector_name == "model"
    assert out.extra_data["chain_source"] == "trained_model"
    assert heuristic.calls == 0 and chain.last_source == "trained"
    assert chain.model_available and chain.heuristic_available


async def test_fallback_chain_empty_model_falls_to_heuristic_unless_allowed():
    from app.ml.fallback_chain import ChainedDetector

    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    chain = ChainedDetector(trained=_StubDetector(_result("model", boxes=0)),
                            heuristic=_StubDetector(_result("heur")))
    out = await chain.detect(frame)
    assert out.detector_name == "heur" and chain.last_source == "heuristic"

    chain2 = ChainedDetector(trained=_StubDetector(_result("model", boxes=0)),
                             heuristic=_StubDetector(_result("heur")),
                             require_model_boxes=False)
    out2 = await chain2.detect(frame)
    assert out2.detector_name == "model"  # empty model accepted by config


async def test_fallback_chain_both_links_fail_gives_honest_unknown():
    from app.ml.detection_result import DetectionStatus
    from app.ml.fallback_chain import ChainedDetector

    chain = ChainedDetector(trained=_StubDetector(exc=RuntimeError("bad model")),
                            heuristic=_StubDetector(result=None))
    out = await chain.detect(np.zeros((720, 1280, 3), dtype=np.uint8))
    assert out.status == DetectionStatus.NOT_FOUND and out.count == 0
    assert out.extra_data["unknown"] is True
    assert len(out.extra_data["reasons"]) == 2
    assert (out.frame_width, out.frame_height) == (1280, 720)
    assert chain.last_source == "none" and chain.get_last_result() is out

    bare = ChainedDetector()
    out2 = await bare.detect(object())  # no shape: defaults, still honest
    assert (out2.frame_width, out2.frame_height) == (1920, 1080)
    assert any("no trained" in r for r in out2.extra_data["reasons"])


def test_fallback_chain_regions_config_stats_reset_isolation():
    from app.ml.fallback_chain import ChainedDetector

    class _Bad:
        def get_detection_regions(self, w, h):
            raise RuntimeError("nope")

        def get_config(self):
            raise RuntimeError("nope")

        def get_stats(self):
            raise RuntimeError("nope")

        def reset(self):
            raise RuntimeError("nope")

    good = _StubDetector(_result("heur"))
    chain = ChainedDetector(trained=_Bad(), heuristic=good)
    # heuristic has no regions method, trained raises -> full frame
    regions = chain.get_detection_regions(800, 600)
    assert len(regions) == 1 and regions[0].label == "full_frame"
    assert regions[0].width == 800 and regions[0].height == 600
    cfg = chain.get_config()
    assert cfg["trained"] == "unavailable" and cfg["heuristic"] is None
    stats = chain.get_stats()
    assert "error" in stats["trained"] and stats["heuristic"] is None
    chain.reset()  # bad link raising must not block the good link
    assert good.reset_called is True and chain.last_source == "none"


# ───────────────────────── ws sessions / deps ─────────────────────────

async def test_ws_sessions_empty_ids_and_close_error_swallowed():
    from app.api import ws_sessions

    ws_sessions.reset_for_tests()
    try:
        assert ws_sessions.is_revoked(None) is False
        assert ws_sessions.is_revoked("") is False
        ws_sessions.clear_revocation("")  # no-op, no raise
        assert await ws_sessions.revoke_users([]) == 0
        assert await ws_sessions.revoke_users([None, ""]) == 0

        class _BadSocket:
            async def close(self, code=None):
                raise RuntimeError("already gone")

        sock = _BadSocket()
        ws_sessions.register(sock, "user-7")
        assert ws_sessions.user_id_for(sock) == "user-7"
        assert await ws_sessions.revoke_user("user-7") == 1
        assert ws_sessions.user_id_for(sock) is None  # unregistered first
        assert ws_sessions.is_revoked("user-7") is True
        ws_sessions.clear_revocation("user-7")
        assert ws_sessions.is_revoked("user-7") is False
    finally:
        ws_sessions.reset_for_tests()


def test_principal_role_legacy_fallbacks_fail_closed():
    from app.api.deps import principal_role
    from app.core.security import TokenPayload

    assert principal_role(TokenPayload("1", "a", is_superuser=True, role="bogus")) == "admin"
    assert principal_role(TokenPayload("1", "a", scopes=["operator"], role="")) == "operator"
    # string scopes must not substring-match into admin
    assert principal_role(TokenPayload("1", "a", scopes="admin", role="bogus")) == "viewer"
    assert principal_role(TokenPayload("1", "a", role="director")) == "director"


# ───────────────────────── killfeed pipeline ─────────────────────────

def test_killfeed_entries_to_events_skips_invalid_and_dedups():
    from app.vision.detectors.killfeed import KillFeedDetector, KillFeedEntry

    det = KillFeedDetector()
    valid = KillFeedEntry(killer="Alpha", victim="Bravo", event_type="kill",
                          is_valid=True, confidence=80.0,
                          weapon_abstained=True, weapon_margin=0.05,
                          icon_family="ar_a")
    invalid = KillFeedEntry(killer="X", victim="Y", is_valid=False)
    events = det._entries_to_events([None, invalid, valid, valid], "m1", now=1000.0)
    assert len(events) == 1  # invalid skipped, duplicate deduped
    ev = events[0]
    assert ev.player == "Alpha" and ev.victim == "Bravo"
    assert ev.weapon is None  # abstained: never guess a gun
    assert ev.payload["weapon_abstained"] is True
    assert ev.payload["headshot_source"] == "vision_icon"


def test_killfeed_legacy_low_confidence_and_ocr_failure_emit_nothing(monkeypatch):
    from app.vision.detectors.killfeed import KillFeedDetector

    det = KillFeedDetector()
    region = np.zeros((40, 400, 3), dtype=np.uint8)
    monkeypatch.setattr(det, "_preprocess", lambda r: np.zeros((10, 10), dtype=np.uint8))
    monkeypatch.setattr(det, "_ocr_lines",
                        lambda img: [("Alpha eliminated Bravo", 5.0)])
    assert det._legacy_region_to_events(region, "m1", now=1000.0) == []

    def boom(img):
        raise RuntimeError("ocr died")

    monkeypatch.setattr(det, "_ocr_lines", boom)
    assert det._legacy_region_to_events(region, "m1", now=1000.0) == []


def test_killfeed_set_config_invalidates_band_caches_and_bad_crop():
    from app.vision.detectors.killfeed import KillFeedDetector

    det = KillFeedDetector()
    det._band_cache_key = "abc"
    det._band_negative_key = "def"
    det._band_negative_at = 123.0
    det.set_config(min_word_confidence=40.0)
    assert det.config["min_word_confidence"] == 40.0
    assert det._band_cache_key is None and det._band_negative_key is None
    assert det._layout_entries_for_crop(None) == []
    assert det._layout_entries_for_crop(np.zeros((10, 10), dtype=np.uint8)) == []
