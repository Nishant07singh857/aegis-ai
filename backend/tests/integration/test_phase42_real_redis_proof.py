# backend/tests/integration/test_phase42_real_redis_proof.py
"""Phase 42 (B4) — REAL-Redis proof for the C-1 residual.

Phase 41 ledger §6: "Real-Redis unproven (C-1): fake-client coverage
only; closure needs one boot + publish + recovery cycle against a
real Redis." The fake-client tests (test_phase38_w1_c1_redis_fallback,
fakeredis lifespan) prove the CODE paths; they cannot prove that a
real ``redis-server`` accepts our Streams/Pub/Sub writes, that the
health loop really notices a dead server, or that recovery really
upgrades the bus back. This module is that proof — against a real
``redis-server`` binary the test spawns itself on a nonstandard port
with its data dir under a tmp path, then kills and restarts.

fakeredis does NOT count and is never used here.

Discovery / skip contract (CI without Redis stays green):
* binary = ``$AEGIS_REDIS_SERVER_BIN`` if set, else
  ``shutil.which("redis-server")``;
* if neither exists every test SKIPS with the reason (and a pointer
  to docs/REDIS_RIG_PROOF.md) — no fake, no silent pass;
* the server is spawned per test on a free localhost port, bound to
  127.0.0.1 only, AOF on, and always terminated in teardown.

What is asserted (the code's own claims, event_bus.py header):
1. Boot/connect on real Redis -> transport "redis", health
   healthy/mode=redis.
2. Publish -> local subscriber delivery AND a real Pub/Sub message on
   ``match:{id}:kill`` AND a real Stream entry in
   ``stream:match:{id}`` carrying the same event_id.
3. publish_batch -> real Stream entries via pipeline.
4. Kill Redis: a publish attempted while transport is still "redis"
   FAILS honestly (returns None, events_failed +1, dead-letter +1,
   local subscriber NOT called — delivery is not faked). Then the
   health loop notices, connect() exhausts retries, and the bus
   enters REAL memory mode: health degraded/mode=memory and publish
   delivers in-process again.
5. Restart Redis on the same port/dir: the pre-kill Stream entry is
   still there (AOF persistence), the health loop probes and
   upgrades the bus back to transport "redis" with NO duplicate
   background tasks, health is healthy again, and publish writes
   Stream + Pub/Sub again.
6. CacheManager round-trip (set/get/exists/increment/delete)
   against the same real server.

Honest limits: single-node, no AUTH/TLS, graceful SIGTERM restart
(not SIGKILL / power loss), bus+cache level (the full-app lifespan
boot against real Redis is covered on the rig per
docs/REDIS_RIG_PROOF.md; the Redis-DOWN app boot is already proven by
test_phase38_w1_c1_redis_fallback Section D). The connect backoff is
shrunk via the documented CONNECT_RETRY_DELAY_S test knob; the 10 s
health-loop tick is NOT shrunk — recovery timing is measured real.

Run (from backend/):
  AEGIS_REDIS_SERVER_BIN=/path/to/redis-server \
    python -m pytest tests/integration/test_phase42_real_redis_proof.py \
      -q -o addopts='' -p no:cacheprovider -s
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import redis.asyncio as aioredis

from app.config import settings
from app.core.cache import CacheManager
from app.core.event_bus import EventBus, EventPriority

# app/core/__init__.py binds the name ``event_bus`` to the global
# instance, shadowing the submodule — take the module from sys.modules
# (same note as test_phase38_w1_c1_redis_fallback).
event_bus_module = sys.modules["app.core.event_bus"]

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _redis_server_bin() -> str:
    env_bin = os.environ.get("AEGIS_REDIS_SERVER_BIN", "").strip()
    if env_bin:
        return env_bin
    return shutil.which("redis-server") or ""


@pytest.fixture(scope="module")
def redis_bin() -> str:
    binary = _redis_server_bin()
    if not binary or not Path(binary).is_file():
        pytest.skip(
            "real redis-server binary not available "
            "(set AEGIS_REDIS_SERVER_BIN or put redis-server on PATH; "
            "fakeredis does not count) — see docs/REDIS_RIG_PROOF.md"
        )
    return binary


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _RealRedis:
    """One spawned real redis-server; kill/restart on same port+dir."""

    def __init__(self, binary: str, data_dir: Path):
        self.binary = binary
        self.data_dir = data_dir
        self.port = _free_port()
        self.url = f"redis://127.0.0.1:{self.port}/0"
        self.proc: subprocess.Popen | None = None
        self._log = None

    def start(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._log = open(self.data_dir / "redis-server.log", "ab")
        self.proc = subprocess.Popen(
            [
                self.binary,
                "--port", str(self.port),
                "--bind", "127.0.0.1",
                "--protected-mode", "yes",
                "--dir", str(self.data_dir),
                "--dbfilename", "dump.rdb",
                "--appendonly", "yes",
                "--save", "",
                "--daemonize", "no",
            ],
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    async def wait_ready(self, timeout_s: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout_s
        last_exc: Exception | None = None
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(
                    f"redis-server exited early rc={self.proc.returncode}; "
                    f"log: {self.data_dir / 'redis-server.log'}"
                )
            client = aioredis.Redis.from_url(
                self.url, socket_timeout=1, decode_responses=True
            )
            try:
                await client.ping()
                info = await client.info("server")
                return info
            except Exception as exc:  # not up yet
                last_exc = exc
                await asyncio.sleep(0.1)
            finally:
                await client.close()
        raise RuntimeError(f"redis-server never became ready: {last_exc}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self.proc = None
        if self._log is not None:
            self._log.close()
            self._log = None


@pytest.fixture
def real_redis(redis_bin, tmp_path):
    server = _RealRedis(redis_bin, tmp_path / "redis-data")
    yield server
    server.stop()


async def _wait_until(predicate, timeout_s: float, what: str) -> float:
    """Poll predicate (sync) until true; return seconds waited."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        if predicate():
            return time.monotonic() - t0
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out after {timeout_s}s waiting for: {what}")


async def _next_pubsub_message(pubsub, timeout_s: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        msg = await pubsub.get_message(
            ignore_subscribe_messages=True, timeout=0.5
        )
        if msg is not None:
            return msg
    raise AssertionError("no Pub/Sub message received in time")


class TestRealRedisEventBusCycle:
    async def test_boot_publish_kill_memory_restart_recovery(
        self, real_redis, monkeypatch
    ):
        match_id = "phase42_redis_proof"
        stream = f"stream:match:{match_id}"
        channel = f"match:{match_id}:kill"

        # ── 1. Boot a REAL redis-server + connect the real bus ──────
        real_redis.start()
        info = await real_redis.wait_ready()
        redis_version = info.get("redis_version", "?")
        print(f"\nREAL REDIS: version={redis_version} url={real_redis.url}")
        assert redis_version != "?", "INFO server gave no redis_version"

        monkeypatch.setattr(settings, "REDIS_URL", real_redis.url)
        # Documented test knob: shrink connect backoff only. The 10 s
        # health-loop tick below stays real.
        monkeypatch.setattr(event_bus_module, "CONNECT_RETRY_DELAY_S", 0.05)

        raw = aioredis.Redis.from_url(
            real_redis.url, socket_timeout=5, decode_responses=True
        )
        pubsub = raw.pubsub()
        bus = EventBus()
        received: list[str] = []

        async def _handler(record):
            received.append(record.event.event_id)

        try:
            await pubsub.subscribe(channel)
            await bus.connect()
            assert bus._running is True
            assert bus._transport == "redis"
            health = await bus.health_check()
            assert health["status"] == "healthy", health
            assert health["mode"] == "redis"
            assert health["redis_connected"] is True
            assert len(bus._listener_tasks) == 2

            bus.subscribe(
                subscriber_id="phase42_probe",
                callback=_handler,
                event_types=["kill"],
            )

            # ── 2. Publish: local + Pub/Sub + Stream, same event_id ─
            event_id = await bus.publish(
                event_type="kill",
                data={"killer_id": "p1", "victim_id": "p2"},
                priority=EventPriority.MEDIUM,
                match_id=match_id,
            )
            assert event_id is not None
            assert received == [event_id]

            msg = await _next_pubsub_message(pubsub)
            assert msg["channel"] == channel
            assert json.loads(msg["data"])["event_id"] == event_id

            entries = await raw.xrange(stream)
            assert len(entries) == 1
            _entry_id, fields = entries[0]
            assert fields["event_id"] == event_id
            assert fields["event_type"] == "kill"
            assert fields["match_id"] == match_id

            # ── 3. publish_batch: pipeline Stream writes ────────────
            count = await bus.publish_batch(
                [("kill", {"n": 1}), ("kill", {"n": 2})],
                match_id=match_id,
            )
            assert count == 2
            assert await raw.xlen(stream) == 3

            # ── 4. Kill Redis ────────────────────────────────────────
            failed_before = bus._stats["events_failed"]
            dead_before = len(bus._dead_letter_queue)
            received_before = list(received)
            real_redis.stop()
            with pytest.raises(Exception):
                await raw.ping()

            # Publish while transport is still "redis": honest
            # failure — None, counted, dead-lettered, NOT delivered.
            dropped_id = await bus.publish(
                event_type="kill",
                data={"killer_id": "p3", "victim_id": "p4"},
                priority=EventPriority.MEDIUM,
                match_id=match_id,
            )
            assert dropped_id is None
            assert bus._stats["events_failed"] == failed_before + 1
            assert len(bus._dead_letter_queue) == dead_before + 1
            assert received == received_before

            # Health loop (real 10 s tick) notices -> retries exhaust
            # -> REAL memory mode. Spine keeps delivering in-process.
            waited = await _wait_until(
                lambda: bus._transport == "memory",
                timeout_s=30.0,
                what="bus to enter memory mode after Redis kill",
            )
            print(f"MEMORY-MODE ENTRY after kill: {waited:.1f}s")
            health = await bus.health_check()
            assert health["status"] == "degraded", health
            assert health["mode"] == "memory"
            assert health["redis_connected"] is False

            memory_event_id = await bus.publish(
                event_type="kill",
                data={"killer_id": "p5", "victim_id": "p6"},
                priority=EventPriority.MEDIUM,
                match_id=match_id,
            )
            assert memory_event_id is not None
            assert received[-1] == memory_event_id

            # ── 5. Restart Redis (same port + dir): AOF persistence
            #       + health-loop auto-recovery back to Redis ───────
            real_redis.start()
            await real_redis.wait_ready()
            entries_after = await raw.xrange(stream)
            persisted_ids = [f["event_id"] for _id, f in entries_after]
            assert event_id in persisted_ids, (
                "pre-kill Stream entry lost across restart"
            )
            assert await raw.xlen(stream) == 3

            waited = await _wait_until(
                lambda: bus._transport == "redis",
                timeout_s=30.0,
                what="bus to auto-recover to Redis after restart",
            )
            print(f"REDIS RECOVERY after restart: {waited:.1f}s")
            # Recovery must not duplicate background tasks.
            assert len(bus._listener_tasks) == 2
            assert bus._health_check_task is not None
            health = await bus.health_check()
            assert health["status"] == "healthy", health
            assert health["mode"] == "redis"
            assert health["redis_connected"] is True

            # A real cross-process Pub/Sub subscriber must
            # resubscribe after a server restart — its old
            # connection died with the server (measured: the stale
            # pubsub raises ConnectionError "Connection closed by
            # server"). No such consumer exists in this codebase;
            # this resubscribe is the test acting as that consumer.
            try:
                await pubsub.close()
            except Exception:
                pass
            pubsub = raw.pubsub()
            await pubsub.subscribe(channel)

            recovered_id = await bus.publish(
                event_type="kill",
                data={"killer_id": "p7", "victim_id": "p8"},
                priority=EventPriority.MEDIUM,
                match_id=match_id,
            )
            assert recovered_id is not None
            assert received[-1] == recovered_id
            msg = await _next_pubsub_message(pubsub)
            assert json.loads(msg["data"])["event_id"] == recovered_id
            assert await raw.xlen(stream) == 4
            print(
                "REAL-REDIS CYCLE OK: boot/publish/batch/kill/"
                "memory/restart/recovery all verified"
            )
        finally:
            await bus.disconnect()
            try:
                await pubsub.close()
            except Exception:
                pass
            await raw.close()


class TestRealRedisCacheManager:
    async def test_cache_roundtrip_against_real_redis(
        self, real_redis, monkeypatch
    ):
        real_redis.start()
        info = await real_redis.wait_ready()
        print(
            f"\nREAL REDIS (cache): version={info.get('redis_version')} "
            f"url={real_redis.url}"
        )
        monkeypatch.setattr(settings, "REDIS_URL", real_redis.url)

        cache = CacheManager()
        await cache.connect()
        try:
            assert await cache.set("phase42", {"proof": True}, ttl=60)
            assert await cache.get("phase42") == {"proof": True}
            assert await cache.exists("phase42") is True
            assert await cache.increment("phase42_counter", 3) == 3
            assert await cache.increment("phase42_counter", 2) == 5
            assert await cache.delete("phase42") is True
            assert await cache.get("phase42") is None
            assert await cache.exists("phase42") is False
        finally:
            await cache.disconnect()
