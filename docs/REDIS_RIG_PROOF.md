# Real-Redis Proof (C-1) — procedure + measured result

Phase 41 ledger §6 residual: *"Real-Redis unproven (C-1): fake-client
coverage only; closure needs one boot + publish + recovery cycle
against a real Redis."*

**Status: cycle PROVEN against a real `redis-server` on 2026-12-20**
(Phase 42, worker B4) at EventBus + CacheManager level. fakeredis was
not used and does not count as proof. What remains unproven is listed
honestly at the bottom — this doc is also the rig procedure for
repeating the proof (and the full-app variant) anywhere.

## Measured result (2026-12-20, this VM)

Environment evidence:

- No system Redis: `which redis-server` → nothing;
  `ls /usr/bin/redis*` → No such file; no `docker`/`podman`;
  `apt-get download redis-server` → *Unable to locate package*
  (empty apt lists). `fakeredis` is not installed in the test venv;
  `redis-py` is 8.2.0.
- Real binary obtained WITHOUT a system install, by building the
  official source tarball under `/tmp`:
  `redis-7.4.2.tar.gz` from `download.redis.io/releases/`
  (sha256 `4ddebbf09061cbb589011786febdb34f29767dd7f89dbe712d2b68e808af6a1f`),
  `make -j2 MALLOC=libc BUILD_TLS=no` (first parallel make hit an
  install-copy race — `install: cannot stat 'redis-server'` — a
  second `make` invocation completed the link). Binary copied to
  `~/workspace/.redis-proof-bin/redis-server` (outside the repo,
  never committed): `Redis server v=7.4.2 malloc=libc bits=64`.

Proof run:

```
cd backend
AEGIS_REDIS_SERVER_BIN=$HOME/workspace/.redis-proof-bin/redis-server \
  ~/.venvs/aegis-test/bin/python -m pytest \
  tests/integration/test_phase42_real_redis_proof.py \
  -q -o addopts='' -p no:cacheprovider -s
# → 2 passed in 26.32s
#   REAL REDIS: version=7.4.2
#   MEMORY-MODE ENTRY after kill: 10.7s
#   REDIS RECOVERY after restart: 9.8s
#   REAL-REDIS CYCLE OK
```

Verified against the real server (spawned by the test on a free
localhost port, data dir under tmp, AOF on):

1. **Boot/connect** — `EventBus.connect()` → transport `redis`,
   `health_check()` = healthy / mode `redis` / redis_connected True.
2. **Publish** — local subscriber delivery AND a real Pub/Sub message
   on `match:{id}:kill` AND a real Stream entry in
   `stream:match:{id}`, all carrying the same `event_id`.
3. **publish_batch** — pipeline Stream writes (`XLEN` 1 → 3).
4. **Kill Redis** — a publish attempted while transport is still
   `redis` fails honestly: returns `None`, `events_failed` +1,
   dead-letter +1, local subscriber NOT called (delivery is not
   faked). The health loop (real 10 s tick, not shrunk) then notices,
   connect retries exhaust, and the bus enters real memory mode
   (measured 10.7 s after kill): health degraded / mode `memory`,
   publish delivers in-process again.
5. **Restart Redis** (same port + dir) — the pre-kill Stream entry is
   still there (AOF persistence, `XLEN` still 3); the health loop
   probes and auto-upgrades the bus to transport `redis` (measured
   9.8 s) with no duplicate background tasks; health healthy again;
   publish writes Stream + Pub/Sub again (`XLEN` 4). Measured
   consumer-side fact: a Pub/Sub subscriber's old connection dies
   with the server (`ConnectionError: Connection closed by server`)
   — a real cross-process consumer must resubscribe after restart.
   No such consumer exists in this codebase today.
6. **CacheManager** — set/get/exists/increment/delete round-trip
   against the same real server.

Skip contract (CI without Redis stays green): with no binary
discoverable the same file reports **2 skipped** with the reason
(verified). The in-memory fallback suite stays green:
`test_phase38_w1_c1_redis_fallback.py` + `test_event_bus.py` →
**23 passed**.

## Rig procedure (repeat anywhere)

Get a real binary — any ONE of:

```bash
# a) already installed
which redis-server
# b) distro package (rig machine, your call)
sudo apt-get install redis-server   # or brew install redis
# c) build from source, no system install (what was done here)
curl -fsSLO https://download.redis.io/releases/redis-7.4.2.tar.gz
tar xzf redis-7.4.2.tar.gz && cd redis-7.4.2
make -j2 MALLOC=libc BUILD_TLS=no    # rerun make once if the
                                     # parallel install-copy races
./src/redis-server --version         # expect: Redis server v=7.4.2 ...
```

Run the proof (from `backend/`):

```bash
AEGIS_REDIS_SERVER_BIN=/path/to/redis-server \
  python -m pytest tests/integration/test_phase42_real_redis_proof.py \
  -q -o addopts='' -p no:cacheprovider -s
```

Pass criteria: `2 passed`; stdout shows `REAL REDIS: version=...`,
`MEMORY-MODE ENTRY after kill: ~10s` (one health tick + retries),
`REDIS RECOVERY after restart: ≤ ~11s`, `REAL-REDIS CYCLE OK`.
A `2 skipped` result means no binary was found — that is NOT a pass.

Full-app variant on the rig (not run here): start Redis on 6379
(`redis-server --port 6379 --appendonly yes`), boot the app with
`REDIS_URL=redis://127.0.0.1:6379/0`, expect
`GET /api/v1/system/status` → `event_bus="connected"`,
`live_spine="ready"`; stop Redis, wait ~25 s (health tick + real
15 s connect backoff), expect `event_bus="memory"`,
`live_spine="degraded"` and the spine still serving; restart Redis,
wait ≤ ~11 s, expect `connected`/`ready` again without an app
restart.

## Honest residual (still NOT proven)

- Full-app lifespan boot against real Redis (bus + cache level is
  proven; the Redis-DOWN app boot is proven by
  `test_phase38_w1_c1_redis_fallback` Section D).
- AUTH/TLS, Redis Cluster/Sentinel, and the cluster-registry /
  rate-limiter Redis paths (only EventBus + CacheManager here).
- Abrupt loss: restart was graceful SIGTERM with AOF; SIGKILL /
  power-loss durability and `appendfsync` tuning are unmeasured.
- Production topology (compose service, persistence volume, memory
  limits) — the compose file was not executed here.
- The connect backoff was shrunk via the documented
  `CONNECT_RETRY_DELAY_S` test knob; the 10 s health tick was real.
