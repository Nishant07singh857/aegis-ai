# AEGIS Phase 42 — Final Ledger

**Date:** 2026-12-20. **Base:** local HEAD `7f9e609` (Phase 41;
remote main `a5952673`); Phase 42 is the uncommitted working tree on
top of it (48 files in `git status` at freeze, including this
ledger). **Scope:** the Phase 41 ledger §6 residuals — the 22
excluded scrub sites + scrubber tail leak, the two auth LOW
residuals, the broken `ml` extra, the real-Redis proof (C-1), the
M-8 guard hole, and one real spectator→broadcast e2e path.
Coordinator + workers + independent QA gates per batch; no
commit/push by the team. SPECTATOR MODE ONLY. ZERO API spend. No
secret values reproduced.

**Headline:** the full backend suite is **green — measured, not
claimed: 3118 passed, 0 failed, 17 skipped, 0 errors** (fresh full
run, §2; the first freeze attempt hung on a pre-existing flaky
TestClient test and is recorded in §2, not hidden), every Phase 41
§6 code residual is closed or honestly re-scoped (§4, §6), and
real Redis is now proven at EventBus + CacheManager level against
a real `redis-server` 7.4.2 (§4, Batch D). It does **not** close
live proof: no scrim has run, the docker build has still never
executed, and the DoD table in §7 says so plainly.

---

## 1. Headline numbers (inventory freeze)

| Metric | Count |
|---|---|
| Backend LOC (`backend/app/**/*.py`, tracked, working tree) | **131,448** |
| Backend tests collected (`--collect-only`, dossier file ignored for comparability) | **3122 collected** |
| API endpoints (AST count, 210 HTTP + 2 WebSocket) | **212** |
| Docs (top-level tracked `docs/*.md`, this ledger + `REDIS_RIG_PROOF.md` included) | **56** |

Method: LOC/endpoints counted from working-tree contents of tracked
files (`git ls-files`), not `git archive HEAD` (the Phase 37 trap).
`docs/REDIS_RIG_PROOF.md` and this ledger (as a placeholder) were
staged before counting, so the counts match the final committed
state. Deltas vs Phase 41: LOC 130,974 → 131,448 (+474 = the
uncommitted Phase 42 `backend/app` diff, 637 added / 163 deleted);
tests 2871 → 3122 collected (+251 net: 160 tests in the 5 new
Phase 42 test files + 91 net in the modified test files, chiefly
the M-8 guard expansion); docs 54 → 56 (+1 `REDIS_RIG_PROOF.md`,
+1 this ledger). Everything else re-measured unchanged (462 backend
Python files, 30,853 frontend LOC, 212 endpoints, 41 agents,
34 tables = 30 explicit `__tablename__` + 4 auto-named,
15 migrations, 16 detectors / 10 wired, 34 page routes, 51
components, 16+9 graphics, 2 Piper voices, 5 commentary modes,
17 feed event types, 14 anti-cheat checks, 5 notebooks). Full
method in `docs/PROJECT_INVENTORY.md`; the inventory guard
(`test_inventory_counts_match_remeasurement`) pins the new LOC /
endpoints / tests constants (LOC by true remeasurement, endpoints
by AST count, tests by literal pin — the Phase 40 honest limit on
the tests pin still applies).

## 2. Full-suite proof (fresh run at freeze)

Environment: `~/.venvs/aegis-test/bin/python -m pytest -o addopts=''
-q` from `backend/`, **no ignores** (the dossier file's 12 tests are
included, as in Phase 40/41; the 3122 headline count keeps the
ignore only for comparability), and **`AEGIS_REDIS_SERVER_BIN`
deliberately unset** — the default contract. The 2 real-Redis proof
tests therefore skip in this run (expected; the binary exists at
`~/workspace/.redis-proof-bin/redis-server`, outside the repo, and
the proof run with it set is recorded in Batch D / §4 and
`docs/REDIS_RIG_PROOF.md`).

**First freeze attempt — hung, recorded honestly.** The first full
run froze at ~1,278 outcomes flushed (39%): zero CPU, all threads in
futex/epoll, app logs frozen. A faulthandler stack dump (SIGABRT
after 32 min) showed the main thread deadlocked in Starlette
TestClient `__exit__` → anyio blocking-portal join inside
`test_phase32_ws_dossier_auth.py::test_ws_live_action_fails_closed_after_deactivation`
— the TestClient hang class Phase 41 record-closed as "never
reproduced since Phase 38; reopen on recurrence". **It has
recurred; the record is reopened.** Evidence it is pre-existing
and flaky, not Phase 42-caused: the same single test hung
(>120 s timeout) on a clean HEAD `7f9e609` worktree with no
Phase 42 changes, then passed alone twice (5.04 s / 5.07 s), its
whole file passed 5/5 in 11.49 s, and the fresh full rerun below
passed it in sequence. No fix was attempted in the freeze; a
portal-join deadlock fix is a follow-up, not a freeze edit.

**Fresh full run (freeze rerun, unbuffered):**
- **3118 passed, 0 failed, 17 skipped, 0 errors** (1278 warnings)
- pytest **849.51 s** (0:14:09), wall **14m13.593s**, exit code 0.
  No timeouts, no collection errors.
- Outcomes reconcile exactly: 3118 + 17 = 3135 = 3122 collected
  (dossier ignored) + 12 dossier + 1 module-level fakeredis skip.

Baseline comparison: Phase 41 **2869 passed / 0 failed /
15 skipped** (1051.53 s). The +2 skips are exactly the real-Redis
proof tests under the default no-binary contract; no skip hides a
failure.

**Coverage:** not re-measured in Phase 42. The last measured
figure stands: **62.89% line coverage** (Phase 41 Batch G,
33,033 / 52,528 statements, 454 files), gate floor 60, target 70
not met. Phase 42 added tests but no coverage claim is made from
that; re-measurement is a follow-up, not an assumption.

## 3. What Phase 42 was scoped to close

Phase 41 ledger §6, item by item: (i) 22 unscrubbed log sites in
`main.py` / `core/security.py` + the scrubber's double-quoted
space-credential tail leak + other raw `error=str(exc)` local
sites; (ii) auth LOW residuals — collision-suffix username lockout
bypass, `ADMIN_EMAIL` changed after seeding; (iii) M-8 guard hole —
package-import / dynamic-import evasion; (iv) `ml` extra naming
onnxruntime without declaring it (absent from `poetry.lock`);
(v) real-Redis unproven (C-1); (vi) e2e demo-level. Items (i)–(v)
are closed in code with the honest limits in §6; (vi) is narrowed
to one real spectator→broadcast path with stubbed boundaries named
exactly. The remaining §6 items (docker build never executed, 360p
recall, coverage) are live-proof / measurement items code cannot
close and stay open in §6–§7.

## 4. Batches — results and QA verdicts

Each batch cleared its independent QA gate before the next started
(worker implements → QA re-runs the proving tests and checks diff
scope → PASS required). FAIL → fix → re-QA cycles are recorded, not
smoothed over.

- **Batch A — scrub sweep. QA PASS.** All 22 Phase 41 excluded
  sites closed (20 bare `{e}` + 1 `error=str(e)` in `main.py`, 1
  bare `{e}` in `core/security.py` — the last via Batch B) plus the
  raw `error=str(exc)` local sites outside the Phase 41 swept set,
  across the owned files (`main.py`, audio, replay, ml, vision,
  training, observer-pilot, storyteller, derivations). The scrubber
  itself was hardened: the double-quoted (and single-quoted)
  space-credential tail leak is fixed (quoted values redact
  wholesale, unterminated quotes fail closed), and QA rounds added
  digit-suffix credential keys, container-wrapped quoted values,
  and URL-family keys redacted wholesale, with false-positive
  shapes pinned untouched and long-value cost bounded. An AST guard
  over every owned file pins no bare `{e}`/`{exc}`/`{err}` and no
  `str(e)`/`str(exc)`/`str(err)` remains (one individually justified
  internal comparison that is never emitted is allow-listed).
  New test file `test_phase42_b1_scrub_sweep.py`, **104 tests**.
  Honest residual (§6): benign bare sites remain outside the owned
  set in vision/ML/utils, and `detail=str(...)` HTTP sites were
  not in this batch's scope.
- **Batch B — auth residuals. QA PASS (after F1/F2 fix cycle).**
  Collision-suffix lockout bypass closed: the whole canonical
  `<derived>-N` family (N ≥ 2, no leading zeros — the exact shapes
  the seed loop can mint) is treated as operator identity, a
  reserved namespace, so a collision-suffixed seeded admin is gated
  by the lockout and the `OPERATOR_LOGIN_DISABLED` kill-switch
  exactly like the base identity (`<derived>-1` / `<derived>-02`
  can never be minted and stay ordinary users; the tradeoff — an
  unrelated legit `<derived>-2` account is gated like a legit
  `<derived>` already was — is documented in the test header).
  `ADMIN_EMAIL` changed after seeding is now re-validated: checked
  token paths re-validate the seeded superuser row's email against
  the configured `ADMIN_EMAIL` and fail closed + log loudly on
  mismatch; `validate_seeded_admin_email()` is the startup/seed
  validator. The `core/security.py` invalid-token bare `{e}` is
  scrubbed. QA found two real issues, both fixed and re-gated:
  **F1** — a distinct legit `<derived>-2` account's successful
  login reset the operator failure counter (reset keyed on identity
  shape; now only the actual seeded row may reset it, the distinct
  account still logs in); **F2** — a no-email-claim legacy token
  whose username was a merely learned identity skipped the
  seeded-row mismatch check (cheap exit now covers configured
  identities only). New test file `test_phase42_auth_residuals.py`,
  **42 tests**.
- **Batch C — `ml` extra. QA PASS.** `onnxruntime==1.20.1` declared
  as an optional dependency in the `ml` extra and relocked, so it
  is present in `backend/poetry.lock` and `poetry install --extras
  ml` provides it. The Dockerfiles keep installing the single
  pinned wheel directly (images are built without extras);
  `docs/VISION_MODEL.md` corrected to say so. Tests pin the
  three-way sync (pyproject pin == lock entry == Dockerfiles'
  `ONNXRUNTIME_VERSION` default, no compose override) and the QA
  regression guard: `opencv-python-headless` is a core dependency
  and must NOT be listed in the `ml` extra (doing so stamped its
  lock entry with an `extra == "ml"` marker, so `--only main`
  skipped it and the image had no cv2 provider). New test file
  `test_phase42_ml_extra_onnxruntime.py`, **10 tests**. Honest
  limit: **the docker build was still NOT executed — no docker on
  this VM; verification is static only** (§6).
- **Batch D — real-Redis proof (C-1). QA PASS.** A real
  `redis-server` 7.4.2 (built from the official source tarball
  outside the repo; binary at `~/workspace/.redis-proof-bin/`,
  never committed) was spawned by the test itself on a free
  localhost port, AOF on: boot/connect → transport `redis`;
  publish → local delivery + real Pub/Sub + real Stream entry,
  same `event_id`; `publish_batch` pipeline writes; kill Redis → a
  publish in `redis` transport fails honestly (returns `None`,
  dead-letter +1, local subscriber NOT called — delivery is not
  faked), health loop notices, bus enters real memory mode
  (measured 10.7 s); restart → pre-kill Stream entry survives
  (AOF), health loop auto-upgrades back to `redis` (measured
  9.8 s) with no duplicate background tasks; CacheManager
  round-trip. Proof run: **2 passed in 26.32 s** with
  `AEGIS_REDIS_SERVER_BIN` set; with no binary discoverable the
  same file reports **2 skipped** with the reason (verified) — the
  default contract the §2 full run uses. fakeredis was not used
  and does not count as proof. Procedure + measured result +
  honest residual in `docs/REDIS_RIG_PROOF.md`. New test file
  `test_phase42_real_redis_proof.py`, **2 tests**. Honest limit:
  bus + cache level only — **full-app lifespan boot against real
  Redis is still unproven** (§6).
- **E2E — spectator→broadcast. QA PASS.** One production chain
  driven end to end with real components and payload assertions at
  each stage: rendered 1280×720 spectator frames → multi-feed
  monitor (real 2-of-3 killfeed voter, cross-feed gate) →
  KillFeedDetector heuristic path (real crop/structure
  gate/preprocess/parse) → VisionFeedAdapter → EventBus →
  VisionIntelligence + FightDetector (real attribution,
  HP-velocity/down-count, fight promotion) → LiveDirector (real
  scoring/decision log) → DirectorService broadcast payload
  (scene / active camera / overlays / graphics / PVW preview).
  Stubbed boundaries, exactly these and named in the test header:
  the OCR engine (returns the rendered line only when the real
  preprocessed crop contains text-stroke pixels; OCR accuracy is
  NOT proven here), Redis transport of the bus, frame capture
  (in-memory rendered frames; no phone/ADB/RTMP proven), HP-bar
  reader output (injected `hp_update` payloads, shape differences
  from production documented field by field), and the clock. New
  test file `test_phase42_spectator_to_broadcast.py`, **2 tests**;
  `backend/tests/e2e/README.md` updated to distinguish this path
  from the scripted demos.
- **M-8 guard hardening. QA PASS.** The Phase 41 §6 guard hole is
  closed for every statically literal form: package imports
  (absolute and relative), trailing components after a superseded
  module, literal dynamic imports (`importlib.import_module` /
  `__import__`, positional or keyword, aliased imports, alias
  bindings via assignment/annotated assignment/tuple unpacking/
  walrus/literal-container subscript, `functools.partial` and
  `map` over literal names, names folded from constant
  concatenation / f-string / `%`-formatting / `str.format` /
  literal `join`/`chr`/bytes-decode/slicing), relative names with
  literal/`__package__` package, `__import__` fromlist/level,
  literal `spec_from_file_location` / file-loader / `find_spec` /
  `runpy` names and paths, literal `sys.modules[...]` keys,
  literal `getattr`/`__getattribute__`/`operator.attrgetter`
  access, `vars()`/`__dict__` subscripting, and attribute access
  to the `observer_agents` package itself unless the chain
  continues only to the permitted `CinematicController` crossing.
  `test_phase41_3d_dormant_pruning.py` now collects **98 tests**
  (synthetic snippets pin the guard logic itself). Honest remaining
  hole (§6): a dynamic import whose module name is **not
  statically literal** cannot be caught by static analysis — that
  limit is pinned by allowed-form tests, not hidden.
- **Freeze (this ledger).** Inventory re-measured and guard
  constants updated (§1); fresh full suite (§2, including the
  hung first attempt and its evidence); guard + Phase 42 test
  files re-run green after freeze (§8).

## 5. Decisions taken

- **Collision-suffix family is a reserved namespace** (Batch B) —
  the sync login gate cannot know which suffix the seed loop took
  without a DB lookup, so the whole mintable `<derived>-N` family
  is operator identity; the tradeoff for a legit unrelated account
  of that shape is documented, and QA's F1 fix keeps such an
  account from resetting the operator counter.
- **Seeded-admin email mismatch fails closed** (Batch B) — an
  orphaned seeded superuser is a silent privilege path; loud
  failure beats silent reachability.
- **Scrubber fails closed on unterminated quotes and redacts
  URL-family keys wholesale** (Batch A) — over-redaction of a
  credential-shaped value is the safe direction; benign sibling
  params and false-positive key shapes are pinned untouched so the
  cost is measured, not assumed.
- **onnxruntime declared + relocked, Dockerfiles unchanged in
  approach** (Batch C) — the extra now works on bare metal; images
  still add the single pinned wheel because they build without
  extras, and a test pins the three-way sync so it cannot drift.
- **Redis proof skips without a binary, never fakes** (Batch D) —
  CI without Redis stays green with a reasoned skip; a `2 skipped`
  result is explicitly not a pass.
- **M-8 guard catches literal forms, documents the non-literal
  limit** — static analysis cannot see a computed module name;
  the allowed-form tests pin exactly where the guard ends.
- **The hung first freeze run is recorded, not rerun into
  silence** (§2) — the TestClient hang record Phase 41 closed is
  reopened on this recurrence, with the pre-existing/flaky
  evidence stated.

## 6. Residuals (known, owned, not hidden)

- **Flaky TestClient portal-join hang — REOPENED** (§2): one full
  freeze run deadlocked in TestClient `__exit__`; reproduced once
  on clean HEAD, then passed repeatedly. Root cause not fixed;
  any future full run can hit it again.
- **Benign bare `{e}` sites remain outside Batch A's owned set:**
  74 AST-counted bare `{e}`/`{exc}`/`{err}` f-string sites in
  `vision` (42) + `ml` (20) + `utils` (12), classified benign in
  QA (no credential-bearing exception reaches them), plus 10 more
  tree-wide in `agents` (6) / `services` (3) / `ai` (1) — 84
  total. They are not scrubbed; if any of those paths ever carries
  a credential-bearing error, it will log raw. Recorded, not
  rounded to zero.
- **`detail=str(...)` HTTP error sites: 31** (28 `detail=str(exc)`
  + 3 `detail=str(e)`, grep-verified at freeze) across API routers
  return raw exception text to clients. Outside Batch A's log-site
  scope; a follow-up sweep, not silently claimed fixed.
- **M-8 non-literal dynamic-import limit:** a computed module name
  (variable, config/env value, non-constant interpolation/join),
  `eval`/`exec`/`compile` code strings, pickle payloads,
  subprocess `python -c` strings, computed
  `spec_from_file_location` paths, and aliasing through
  `globals()`/dict mutation, attribute storage, or higher-order
  calls other than `partial`/`map` are not caught. The existing
  non-literal dynamic imports in the tree (`app/ml`, `app/vision`
  lazy loaders) name no superseded module today.
- **Docker build still never executed** (Batch C) — no docker on
  this VM; Dockerfile/compose verification is static only. The
  first real build happens on the rig.
- **Redis full-app boot unproven** (Batch D): bus + CacheManager
  cycle proven against real Redis 7.4.2; full-app lifespan boot
  against real Redis, AUTH/TLS, Cluster/Sentinel,
  cluster-registry / rate-limiter Redis paths, SIGKILL/power-loss
  durability, and the compose topology are not proven
  (`docs/REDIS_RIG_PROOF.md`).
- **E2E stubbed boundaries** (§4): OCR engine, Redis transport,
  frame capture, HP-bar reader output, clock. The chain between
  those boundaries is real; OCR accuracy, phone/ADB capture, and
  RTMP are not proven by it. The older e2e demos remain demo-level.
- **360p recall limit** (unchanged): killfeed threshold/detection
  numbers are 360p proxy measurements (43/63 detected @0.25,
  negatives 0/15, Phase 41 §3); production requires ≥720p input;
  **720p re-measurement pending** (DoD 3). Training-overlap of the
  eval frames unknown; heuristic OCR fallback stays.
- **Coverage 62.89%** (Phase 41 measurement, not re-measured in
  Phase 42) with 37 zero-coverage files (dormant mass) — the 70
  target is not met; the floor is 60.

## 7. DoD 7 — restated honestly (no fake closure)

| # | Criterion | Status after Phase 42 |
|---|---|---|
| 1 | First practice scrim + defect log (0 wrong weapon names, 0 dead-player taps) | **NOT MET** — no date, no run, no log. Live-proof only |
| 2 | Scrim defects fixed + re-verified | **NOT MET** (depends on 1) |
| 3 | 720p re-measurement in a ledger | **NOT MET** — all numbers 360p (§6); ≥720p is a hypothesis, not a result |
| 4 | best.onnx → RF-DETR flip + smoke test, or written fallback | **MET in code** — Phase 40 flip stands; Phase 41 threshold evaluation + compose wiring; Phase 42 declared/relocked onnxruntime so the model path's runtime is actually installable via the `ml` extra. Live-path proof on a real feed still belongs to the scrim |
| 5 | 5 secrets rotated + purge decision | **NOT MET / user-only** — rotation and any history purge are the user's actions, never the team's |
| 6 | 84 PNG + 4 workflows on remote, or written accepted gap | **NOT MET** per last verified record — needs the user's PAT/manual upload or a written accepted gap; neither is in the repo |
| 7 | Full suite green, or failures documented pre-existing/env | **MET — green**: 3118 passed, 0 failed, 17 reasoned skips (incl. the 2 redis proof tests skipping under the default no-binary contract), fresh full run (§2). The hung first attempt is documented pre-existing/flaky with HEAD-reproduction evidence (§2, §6) |

Live-proof items that code cannot close, unchanged: practice scrim
+ defect log, real phone feeds / 16-feed production cadence, 720p
re-measurement, RTMP push + Chromium capture, docker build on the
rig, full-app boot against real Redis. User-only items, unchanged:
secret rotation + purge decision, PNG/workflow upload. Phase 42
closes the Phase 41 §6 code-residual backlog it was scoped for; it
does not make the build "complete" — that word still waits for a
passing practice scrim.

## 8. Verification notes

- Full-suite logs: first freeze attempt hung at
  `test_ws_live_action_fails_closed_after_deactivation` (§2);
  freeze rerun **3118 passed / 0 failed / 17 skipped, 849.51 s**.
  Redis proof run (Batch D): 2 passed in 26.32 s against real
  redis-server 7.4.2 with `AEGIS_REDIS_SERVER_BIN` set; 2 skipped
  without it (`docs/REDIS_RIG_PROOF.md`).
- Inventory guard (`test_phase36_w5_low_backlog.py`) and the Phase
  42 test files re-run green after this ledger replaced the freeze
  placeholder in place; docs count stays 56 and the file stays
  staged. Post-freeze re-run: guard file `test_phase36_w5_low_backlog.py` + all 5 Phase 42 test files + `test_phase41_3d_dormant_pruning.py` (M-8) + `test_compose_model_wiring.py` = **306 passed, 3 skipped** (2 redis proof tests under the default no-binary contract + the pytest-cov-absent proof, by design) in 56.60 s.
- Working tree at ledger time: Phase 42 batches A–D + e2e + M-8 +
  freeze uncommitted on HEAD `7f9e609` (`docs/REDIS_RIG_PROOF.md`
  and this ledger staged for the inventory count); commit/push is
  the main agent's step after QA sign-off on this ledger and the
  run log.
