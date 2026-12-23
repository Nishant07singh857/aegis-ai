# AEGIS Phase 44 — Final Ledger

**Date:** 2026-12-23. **Base:** local HEAD `367f622` (Phase 42+43
pushed; remote main verified `64fec6f8` on 2026-12-22); Phase 44 is
the uncommitted working tree on top of it. **Scope:** Google/Apple-
style deep audit on the user's directive — dummy/dead-code sweep,
line-by-line live-path logic audit (bugs proven by a failing test
before the fix), code-quality cleanup of duplicate/AI-style code
without behaviour change, coverage re-measurement, static analysis,
independent QA per batch, and an honest ledger of what was read,
sampled, or not touched. Coordinator + workers (Batches A–E) +
independent QA gates per batch; no commit/push by the team (new
files `git add`-staged only, for the inventory count, as in
Phases 40–43). SPECTATOR MODE ONLY. ZERO API spend. No secret
values reproduced.

**Headline:** five audit batches, all QA PASS (Batch B after a
FAIL → fix → re-QA round). Real bugs were found and fixed in the
live auth/vision/killfeed/event-bus paths (§4), dead code and
duplication were measured and reduced, coverage was re-measured
honestly (§5), and static analysis classified 9,221 ruff findings
down to the bug-class subset (§4, Batch E). It does **not** close
live proof: no practice scrim has run, and the DoD table in §7
says so plainly. **The project is not called complete.**

---

## 1. Headline numbers (inventory freeze)

| Metric | Count |
|---|---|
| Backend Python files (`backend/app/`) | **466** |
| Backend LOC (`backend/app/**/*.py`, tracked, working tree) | **131,943** |
| Frontend TS/TSX LOC (app+components+lib) | **30,849** |
| Backend tests collected (`--collect-only`, dossier file ignored for comparability) | **3292 collected** |
| API endpoints (AST count, 210 HTTP + 2 WebSocket) | **212** |
| Agent classes (BaseAgent subclasses; 6 production-executed, 35 dormant library) | **41** |
| DB tables (30 explicit `__tablename__` + 4 auto-named) | **34** |
| Alembic migrations | **15** |
| Docs (top-level tracked `docs/*.md`, this ledger included) | **58** |

Method: LOC/endpoints counted from working-tree contents of
tracked files (`git ls-files`), not `git archive HEAD` (the
Phase 37 trap). The three new `backend/app` modules
(`env_utils.py`, `services/journal_scheduling.py`,
`vision/feed_schemas.py`), the four new Phase 44 test files and
this ledger (as a placeholder) were staged (`git add`, no commit)
before counting, so the counts match the final committed state.
Deltas vs Phase 43: backend Python files 463 → 466 (+3 new
modules); LOC 131,687 → 131,943 (+256 = the uncommitted
`backend/app` diff, 682 added / 571 deleted, +145 lines in the
3 new modules); tests 3205 → 3292 collected (+87 net, including
the four new Phase 44 test files); docs 57 → 58 (+1 this ledger);
frontend LOC 30,853 → 30,849 (−4). Everything else re-measured
unchanged (212 endpoints, 41 agents, 34 tables, 15 migrations,
16 detectors / 10 wired, 34 page routes, 51 components, 16+9
graphics, 2 Piper voices, 5 commentary modes, 17 feed event
types, 14 anti-cheat checks, 5 notebooks). Full method in
`docs/PROJECT_INVENTORY.md`; the inventory guard
(`test_inventory_counts_match_remeasurement`) pins the new LOC /
endpoints / tests constants (LOC by true remeasurement, endpoints
by AST count, tests by literal pin — the Phase 40 honest limit on
the tests pin still applies) and passes at freeze.

## 2. Full-suite proof (fresh run at freeze)

Environment: `~/.venvs/aegis-test/bin/python -m pytest
-o addopts='' -p no:warnings -q` from `backend/`, **no ignores**
(the dossier file's 12 tests are included, as in Phases 40–43;
the 3292 headline count keeps the ignore only for comparability),
and **`AEGIS_REDIS_SERVER_BIN` deliberately unset** — the default
contract, so the 2 real-Redis proof tests skip.

**Fresh full run (freeze): 3288 passed, 0 failed, 17 skipped,
0 errors** (pytest 599.21 s, wall 602 s, exit code 0, no hang, no
collection errors). Outcomes reconcile exactly: 3288 + 17 = 3305
= 3292 collected (dossier ignored) + 12 dossier + 1 module-level
fakeredis skip. The +87 passed vs Phase 43 are the net new Phase
44 tests; the skip count is unchanged — no skip hides a failure.

Baseline comparison: Phase 43 **3201 passed / 0 failed /
17 skipped**. Batch D's coverage run on the pre-freeze tree
(before Batch D's own 28 tests and before this freeze's pin
update) measured 3,259 passed / 1 failed / 17 skipped, the single
failure being the known LOC-inventory pin drift that this freeze
re-measures and closes.

**Frontend:** `tsc --noEmit` (TypeScript 5.9.3, strict) at freeze:
**exit 0, 0 errors**. Batch A additionally left
`tsc --noUnusedLocals --noUnusedParameters` clean.

## 3. Audit coverage — what was actually read

Honest coverage of the audit itself. "Read" means line-by-line;
"sampled" means grep/AST-audited or spot-read; anything not listed
was not touched and no claim is made for it.

| Area | Coverage |
|---|---|
| Principal live decision paths (24 modules, ~11,905 lines at HEAD): `core/security.py`, `api/ws_sessions.py`, `api/v1/feed/router.py`, `api/v1/director/router.py`, `api/deps.py`, `ml/fallback_chain.py`, `ml/detection_result.py`, `ml/registry.py`, `ml/vision_wiring.py`, `vision/detectors/killfeed.py`, `vision/detectors/base_detector.py`, `ml/trained_detector.py`, `core/rate_limit_middleware.py`, `api/http_errors.py`, `core/event_bus.py`, `vision/runtime.py`, `vision/capture/pipeline.py`, `vision/multi_feed_monitor.py`, `api/v1/video/feed_token.py`, `core/cache.py`, `core/service_cache.py`, `core/event_names.py`, `api/v1/stream/router.py`, `api/v1/observers/router.py` | **Read line-by-line** (Batch B) |
| Live/dormant mapping of Batch B's owned dirs (broadcast, vision, ml, api, core): all-imports AST graph rooted at `app.main` | **Mapped**: 127 live/reachable modules (29,125 lines), 80 dormant/unreachable (23,218 lines), 207 owned modules / 52,343 lines total (splitlines method, post-fix tree). Remaining live modules beyond the 24 above were mapped, **not** read line-by-line |
| `app/broadcast` package | **Sampled / grep-audited only** — the whole package is dormant (no live import from `main`); NOT read line-by-line |
| Dormant library (35 agent classes, deprecated `production/` OBS stack, ML training/datasets/RL, legacy PaddleOCR detectors) | **Sampled**: Batch A sweep classified it (labels verified), Batch C measured duplication in it, Batch D measured its coverage; it was not line-by-line audited and mostly not edited |
| Whole `backend/app` (463 py at HEAD) + frontend app/components/lib (135 ts/tsx) | **Swept** (Batch A: AST markers, pass/ellipsis bodies, NotImplementedError, mock/fake/dummy words, unreachable code, unused imports, orphan modules; `tsc --noUnusedLocals`) |
| `backend/app/{api,core,vision,ml,broadcast,services}` (288 py) | **Measured** (Batch C: AST-normalized duplicate bodies, 8-line windows, comment ratio) |
| `backend/app` + `backend/tests` (598 files at HEAD) | **Static-analysed** (Batch E: ruff 0.17.8 default + `--select F,B,E9`, compileall, tsc) |
| Not touched | Live behaviour on real hardware/feeds (no scrim, no phone feed, no RTMP/Chromium capture proof); 720p killfeed re-measurement; docker build execution; the dormant library's internal logic beyond classification; frontend beyond tsc + Batch A sweep; anything requiring secrets or paid APIs (zero-spend policy) |

## 4. Batches — findings fixed vs ledgered, QA verdicts

### Batch A — dummy/dead/placeholder sweep — QA PASS

Sweep of `backend/app` + frontend: 1,019 initial hits classified
(real defect / honest dormant / false positive), plus 5 tsc
unused and 17 orphan modules. **Fixed:** 18 unused imports in
Batch A scope (corrected count — the guard docstring first said
15, the draft said 17; 18 is right, total real unused-import
defects 33 including the 15 report-only in other workers' dirs,
which Batch B then fixed); `__all__` added to 5 re-export
`__init__.py` files that lacked it (exact AST-derived name lists);
5 frontend tsc-unused items removed (including a dead
`stateError` in `DirectorOutputView` — error stored, never
rendered); honest DORMANT headers on
`live_production_integration.py` (orphan script with a hardcoded
simulated registry and a simulation fallback — nothing imports
it), 4 training orphans and `db/base_repository.py`;
`exceptions.py` docstring corrected (nothing imports it).
**Verified honest, left alone:** the 4 fabricator agents'
"DORMANT — NEVER WIRE WITHOUT CALIBRATION" headers (orchestrator
does not import/construct them), DEMO_MODE-gated simulators
(default off, payloads marked), deprecated `production/` stack,
~317 mock-word hits that are honesty comments / HTML attributes /
warmup inputs, 595 `__init__.py` re-export "unused imports".
**No fabricator fake-data found in any live path.** Guard test
`test_phase44_batchA_dead_code_guard.py` added. **Ledgered:**
dormant deletion decisions (§6).

### Batch B — live-path logic audit — QA FAIL → fix → re-QA PASS

Method: each finding proven by a failing test first, then fix,
then pass. New `test_phase44_batchB_live_path.py`: **41 tests**
(pre-fix 32 failed / 2 passed on the first 34; Batch E fold-in
+3, all failing pre-fix; QA round +4, 3 failing pre-fix, the
priority test mutation-verified). QA's first verdict was FAIL —
it caught a `cache.exists()` fix that had been claimed but not
made, an `exp=1e30` JWT still escaping as `OverflowError`, and a
scope-blind F401 guard that let one unused import through. All
three were fixed in the QA round and re-QA passed.

**Fixed, HIGH:** JWT `scopes` as a string enabled substring
privilege checks (`"admin" in "notadmin"`); non-bool truthy
`is_superuser` implied admin; missing/invalid `exp`/`sub`/non-list
scopes now fail closed cleanly, `exp` range-checked to the
representable datetime span; API-key break-glass denied when a
stale Bearer header was also present under the operator
kill-switch; `gpu_manager.can_allocate` was `@property` with a
parameter (every call raised TypeError); killfeed evaluator
backslash-in-f-string was a SyntaxError on the declared py311
target (regression test parses with `feature_version=(3,11)`).

**Fixed, MEDIUM (selection):** WS revocation ignored `user_id=0`;
feed-token verify crashed on non-ASCII/bad `exp`; rate-limit
exact rules missed trailing-slash spellings and the in-memory
limiter had no locking / degenerate-window / unbounded-bucket
faults; killfeed dedup not scoped by `match_id`, duplicate-check
after cap eviction re-emitted, all-negative crop sliced ~the
whole frame, hybrid entry-crop failure (incl. NaN boxes) crashed
`detect()` instead of heuristic OCR fallback; runtime temporal
confirmation counted duplicate boxes in one pass as multiple
sightings; trained detector accepted negative/fractional class
ids, non-finite confidence, `max_detections<0` = all-but-last,
unknown `decode_mode` silently YOLOv5; fallback-chain config
failure in one link blocked the heuristic config; registry served
a stale session after `VISION_MODEL_PATH` changed; event-bus
re-subscribe accumulated stale types, priority ordering ignored,
raising filter aborted dispatch, zero caps retained everything;
multi-feed gate committed before ingest (ingest failure
permanently suppressed the fact), unanchored observer-slot regex;
director camera writes unserialized (asyncio.Lock added).

**Fixed, LOW:** cache `get_or_set()` cached un-awaited coroutines;
`exists()`/`increment()` now fail closed (QA round); Batch E
fold-in F401×15 + F541×2 in owned dirs (ruff `--select F401,F541`
on owned dirs now 0; scope-aware guard test added);
`demo_data.py` stale docstring corrected (DEMO_MODE-only, never a
live fallback). Batch E's discarded-`POVCandidate` item was
confirmed vestigial, not a behaviour bug — ledgered (§6).
**Ledgered:** contract/owner-decision residuals (§6).

### Batch C — code quality / duplication — QA PASS

Measured before touching anything: comment-only ≈ 7.0% of lines
(not comment-spam; high-ratio heuristic modules carry calibration
rationale); exact duplicate function bodies 14 groups / 32
functions / ~163 redundant lines; renamed-normalized 65 groups /
~772 lines (mostly idiomatic CRUD shapes — not churned).
**Fixed (13 files incl. 3 new shared modules):** DetectionBox/
DetectionResult/DetectionStatus were defined twice and had
already diverged (Batch B's filter fixes existed in only one
copy; `isinstance` never matched across the seam) — unified on
canonical `ml/detection_result.py`, vision re-exports (−~150
lines); `_feed_schemas()` lazy loader copied 3× (three distinct
NormalizedEvent classes in one process) — single
`vision/feed_schemas.py`; journal scheduling copied between
director_learning and observer_pilot — shared
`services/journal_scheduling.py` mixin; env parsing copied —
shared `app/env_utils.py`, match_point's identical twin function
aliased. Batch A QA minors (guard count 18, `__all__` junk,
dormant-wording corrections) and Batch E QA minor (optional_paid
find_spec hardening; zero-spend gate unchanged) also closed.
**After:** exact dup groups 14 → 7 (~163 → ~87 redundant lines),
renamed 65 → 57 groups, cross-file 8-line windows 119 → 51
literal / 223 → 95 renamed. New
`test_phase44_batchC_quality.py`: 15 tests. **Ledgered:**
report-only duplications (§6).

### Batch D — coverage gaps — QA PASS

Fresh full-suite coverage on the pre-Batch-D tree (branch mode,
`--cov-branch` passed explicitly; the ini coverage keys are inert
for pytest-cov): **combined 60.46%** (40,276 / 66,613),
**line 64.48%** (33,988 / 52,713), **branch 45.24%**
(6,288 / 13,900). Live-path subset (180 files as defined in the
Batch D report): line 77.98%, branch 63.00%, combined 74.71%.
Phase 41's 62.89% is not directly comparable unless line-only;
branch coverage at 45.24% is the honest weak spot. **Added:**
`test_phase44_batchD_coverage.py`, 28 behaviour-asserting tests
on the highest-risk untested branches (rate-limit Redis-success
boundary, fallback-chain core, feed-token fail-closed, auth
helpers, event bus, cache fallback, WS revocation edges, killfeed
abstention) — no getter-padding; 2 mutation spot-checks, both
killed. **Bug found by the new tests and fixed:**
`EventBus.replay_events` crashed on any non-empty replay
(`status` set on the pydantic event instead of the record).
**Projected** line coverage after Batch D: 64.48% → **64.86%**
(+199 previously-missed lines newly covered; a projection from a
targeted re-measure, labelled as such — not a full re-run).
**Ledgered:** worst modules (§6).

### Batch E — static analysis — QA PASS

Ruff 0.17.8, TypeScript 5.9.3, compileall. At clean HEAD:
**9,221 ruff findings** under the repo config (no explicit
`select`, so ruff's broad default set — ~7,800 are style/
modernisation noise, not churned); bug-class `--select F,B,E9`:
**501**; F821 undefined-name / F811 redefinition: **0 / 0**;
tsc `--noEmit` exit 0; compileall exit 0 (py3.12 — the py311
syntax bug below is exactly what that misses). **Fixed outside
the protected dirs: 54 findings** (corrected count; the Batch E
draft said 53) — F401 unused imports (availability probes in
`optional_paid.py` converted to `find_spec`, not deleted, so
`available()` semantics and the zero-spend gate are unchanged),
F541, and B023 loop-closure binding ×2 in tests. The two HIGH
findings in protected dirs (gpu_manager `@property` bug,
evaluator py311 syntax) and the protected F401×15/F541×2 were
reported to and fixed by Batch B. **Ledgered:** ruff gate
recommendation, DTZ003, and the classified residuals (§6).

## 5. Coverage — measured numbers only

| Measure | Value | Basis |
|---|---|---|
| Combined (line+branch) | **60.46%** | Batch D full run, pre-Batch-D tests, branch mode |
| Line | **64.48%** (33,988 / 52,713) | same run |
| Branch | **45.24%** (6,288 / 13,900) | same run |
| Live-path subset combined | **74.71%** (line 77.98%, branch 63.00%) | same run, 180-file definition in Batch D report |
| Line after Batch D tests | **64.86% projected** | targeted re-measure (+199 lines); projection, not a full re-run |

The ini `--cov-fail-under=60` ratchet floor is met by the
combined figure; the Phase 41 target of 70 is **not** met on any
basis. No coverage claim beyond the table is made.

## 6. Residuals (known, owned, not hidden)

**Batch B — contract/owner decisions, not fixed:**
`verify_feed_token(123)` raises despite the documented
never-raises contract (typed `Optional[str]`, no live caller hits
it); feed-ingest batch partial failure publishes earlier events
then 503s without their IDs (client retry duplicates — API
contract decision); hybrid killfeed partial recall (model hit +
OCR success skips heuristic whole-region parse); vision runtime
concurrent start/stop races, no emission-baseline reset on
restart/match transition, repeated identical frames feed temporal
confirmation before frozen-feed detection; multi-feed state not
reset on stop/restart/next-match (zone monotonicity can suppress
a new match's early phases), voter marks emitted before
`make_event()` succeeds, duplicate slot numbers allowed; event-bus
Redis-write/dispatch partial failure (retry duplicates),
dead-letter retry logs "recovered" on internal failure,
disconnect/reconnect retains stale queue/history; director
`set_on_air()` failure after `set_camera()` has no rollback;
registry explicit-session + unset env var → `get_detector()`
None, concurrent load/get races; cache local tier unbounded,
key-part ambiguity, mutable shared values; discarded
`POVCandidate` construction in `director_ai.py` (vestigial —
delete it or wire a real candidate queue, owner call).

**Batch A — dormant deletion decisions pending:**
`live_production_integration.py` + deprecated `production/` stack
deletion blocked on a migration decision (now labelled, not
removed); `exceptions.py` / `db/base_repository.py`
adoption-or-delete; dormant library (35 agents etc.) untouched
by design; `api/v1/stories/__init__.py` re-export without
`__all__` (1 name); orphan debug/test scripts in the app tree
(`vision/{debug_ocr,live_device_test,multicore_runner,
test_video_pipeline}.py`, `ml/{datasets/selftest,training/train,
training/evaluate}.py`, `vision/ingestion_manager.py`) labelled
or report-only, not deleted.

**Batch C — report-only duplication:** CRUD router/service shapes
(players/teams/tournament), 5× identical `stop()`, OBS wrappers
(idiomatic; extraction would obscure FastAPI signatures); POI
lazy lookup ×3; `_clean_name`/`_clean_team`; `_first` ×2;
`_default_phase` ×2; clamp helpers in lull/zone_beat (different
bounds semantics — verify before merging); remaining exact dups
are this idiomatic set.

**Batch D — worst live-path modules (pre-Batch-D combined %):**
stories service 10.80% (CRUD surface), knock_detector 20.44% /
alive_counter 26.61% / weapon_detector 27.19% (legacy PaddleOCR
paths, dormant — not live risk), core/monitoring 25.17%,
resolution_scaler 29.15%, vehicle_detector 31.09%, replay router
35.44%, device_manager 36.13%, killfeed detector 47.99%
(OCR/layout internals need labelled frames, not unit mocks),
live_director service 79.56% with beat/intel branch gaps,
`main.py` 66.73%. Branch coverage 45.24% overall remains the
weakest metric.

**Batch E — static-analysis residuals:** pin an explicit ruff
`select` in `backend/pyproject.toml` (suggested: E9,F,B minus
B008/B904 with documented reasons, or `extend-immutable-calls`
for FastAPI `Depends`) — today 9,221 default-config findings
means no gate; the ~7,800 UP/I style findings are one mechanical
`--fix` commit if wanted, or ignore-list them. **DTZ003**
`datetime.utcnow()` ×26 (incl. `core/security.py` auth
timestamps — naive-UTC risk; recommend
`datetime.now(timezone.utc)`). BLE001 blind `except Exception`
×630 and S110/S112 silent-swallow ×138 are largely deliberate
broadcast resilience, but are the biggest masking risk — spot
audit, not a sweep. B904 (96) deliberately not fixed (explicit
`from err` re-attaches `__context__`, against the Phase 43 scrub
design); B905 zip-strict (39) not fixed (lengths intentionally
differ); F841 dead stores (37) classified benign and left
visible; RUF012 mutable class defaults (14), PLW1510 (22),
TRY002 (9), ASYNC230/251 (5), RUF013 (15) ledgered.

## 7. DoD 7 — restated honestly (no fake closure)

Unchanged by Phase 44. #4/#7 met in code; #1/#2/#3 await live
proof (practice scrim / 720p / real feed — "complete" awaits a
passing scrim); #5/#6 user-only (rotate the 5 exposed credentials
and purge history only with the user's explicit approval; 84 PNG
icons + 4 workflows absent from remote). Phase 44 hardened the
code the scrim will exercise; it is not a substitute for the
scrim. **The project is not complete.**

## 8. Verification notes

- Inventory guard test passes at freeze with the re-measured
  constants (§1); full-suite and tsc results in §2.
- QA verdicts: A PASS, B FAIL → fix → re-QA PASS, C PASS, D PASS,
  E PASS. Batch B's FAIL round is recorded in §4, not erased.
- Source reports: `~/workspace/drafts/phase44-batchA-hits.md`,
  `phase44-batchB-audit.md`, `phase44-batchC-quality.md`,
  `phase44-batchD-coverage.md`, `phase44-batchE-static.md`
  (working drafts outside the repo; this ledger is the durable
  record). Count corrections applied here: Batch A unused-import
  removals 18 (total 33), Batch E findings fixed 54.
- Nothing committed or pushed by the team; new files staged with
  `git add` only for the inventory count. No `git stash`, zero
  API spend, spectator mode only, no secret values reproduced.
