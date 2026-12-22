# AEGIS Phase 43 — Final Ledger

**Date:** 2026-12-22. **Base:** local HEAD `d12f019` (Phase 42
committed locally; the Phase 42 push to remote is still pending the
user's approval — see §7); Phase 43 is the uncommitted working tree
on top of it (66 files in `git status` at freeze, including this
ledger, the inventory recount and the guard-pin update). **Scope:**
the Phase 42 ledger §6 code residuals — the 31 `detail=str(...)`
HTTP error sites, the 84 benign bare `{e}`/`{exc}`/`{err}` log sites
outside Batch A's owned set, and the reopened flaky TestClient
portal-join hang. Coordinator + workers + independent QA gates per
batch; no commit/push by the team (new files `git add`-staged only,
for the inventory count, as in Phases 40–42). SPECTATOR MODE ONLY.
ZERO API spend. No secret values reproduced.

**Headline:** the full backend suite is **green — measured, not
claimed: 3201 passed, 0 failed, 17 skipped, 0 errors** (fresh full
run, §2, no hang this time), every Phase 42 §6 code residual in
scope is closed or honestly re-scoped (§4, §6), and the TestClient
hang is root-caused with the trigger path fixed (§4, Batch C). It
does **not** close live proof: no scrim has run, the docker build
has still never executed, and the DoD table in §7 says so plainly.

---

## 1. Headline numbers (inventory freeze)

| Metric | Count |
|---|---|
| Backend LOC (`backend/app/**/*.py`, tracked, working tree) | **131,687** |
| Backend tests collected (`--collect-only`, dossier file ignored for comparability) | **3205 collected** |
| API endpoints (AST count, 210 HTTP + 2 WebSocket) | **212** |
| Docs (top-level tracked `docs/*.md`, this ledger included) | **57** |

Method: LOC/endpoints counted from working-tree contents of tracked
files (`git ls-files`), not `git archive HEAD` (the Phase 37 trap).
The new `backend/app/api/http_errors.py`, the two new Phase 43 test
files and this ledger (as a placeholder) were staged (`git add`, no
commit) before counting, so the counts match the final committed
state. Deltas vs Phase 42: backend Python files 462 → 463 (+1
`http_errors.py`); LOC 131,448 → 131,687 (+239 = the uncommitted
Phase 43 `backend/app` diff, 266 added / 130 deleted, +103 lines new
`http_errors.py`); tests 3122 → 3205 collected (+83 = 61
`test_phase43_http_detail_scrub.py` + 22
`test_phase43_bare_log_scrub_guard.py`; the Batch C
`test_phase32_ws_dossier_auth.py` fix added no net test functions);
docs 56 → 57 (+1 this ledger). Everything else re-measured unchanged
(30,853 frontend LOC, 212 endpoints, 41 agents, 34 tables = 30
explicit `__tablename__` + 4 auto-named, 15 migrations, 16 detectors
/ 10 wired, 34 page routes, 51 components, 16+9 graphics, 2 Piper
voices, 5 commentary modes, 17 feed event types, 14 anti-cheat
checks, 5 notebooks). Full method in `docs/PROJECT_INVENTORY.md`;
the inventory guard (`test_inventory_counts_match_remeasurement`)
pins the new LOC / endpoints / tests constants (LOC by true
remeasurement, endpoints by AST count, tests by literal pin — the
Phase 40 honest limit on the tests pin still applies).

## 2. Full-suite proof (fresh run at freeze)

Environment: `~/.venvs/aegis-test/bin/python -m pytest -o addopts=''
-q` from `backend/`, **no ignores** (the dossier file's 12 tests are
included, as in Phase 40/41/42; the 3205 headline count keeps the
ignore only for comparability), and **`AEGIS_REDIS_SERVER_BIN`
deliberately unset** — the default contract. The 2 real-Redis proof
tests therefore skip in this run (expected; see Phase 42 Batch D /
`docs/REDIS_RIG_PROOF.md`).

**Fresh full run (freeze):**
- **3201 passed, 0 failed, 17 skipped, 0 errors** (1280 warnings)
- pytest **851.79 s** (0:14:11), wall **855 s**, exit code 0.
  No timeouts, no collection errors, **no hang** — the Phase 42
  freeze hang did not recur in this run (Batch C, §4, is the fix
  for its root cause; one green run is not by itself proof, the
  Batch C stress numbers are the evidence).
- Outcomes reconcile exactly: 3201 + 17 = 3218 = 3205 collected
  (dossier ignored) + 12 dossier + 1 module-level fakeredis skip.

Baseline comparison: Phase 42 **3118 passed / 0 failed /
17 skipped** (849.51 s). The +83 passed are exactly the two new
Phase 43 test files; the skip count is unchanged — no skip hides a
failure.

**Coverage:** not re-measured in Phase 43. The last measured figure
stands: **62.89% line coverage** (Phase 41 Batch G, 33,033 / 52,528
statements, 454 files), gate floor 60, target 70 not met. Phase 43
added tests but no coverage claim is made from that; re-measurement
is a follow-up, not an assumption.

## 3. What Phase 43 was scoped to close

Phase 42 ledger §6, item by item: (i) 31 `detail=str(...)` HTTP
error sites returning raw exception text to clients; (ii) 84 benign
bare `{e}`/`{exc}`/`{err}` f-string sites outside Phase 42 Batch A's
owned set (vision 42, ml 20, utils 12, agents 6, services 3, ai 1);
(iii) the reopened flaky TestClient portal-join hang. All three are
closed in code with the honest limits in §6. The remaining §6 items
(M-8 non-literal limit, docker build never executed, Redis full-app
boot, e2e stubbed boundaries, 360p recall, coverage) are live-proof /
measurement / static-analysis-limit items code cannot close and stay
open in §6–§7.

## 4. Batches — results and QA verdicts

Each batch cleared its independent QA gate before the next started
(worker implements → QA re-runs the proving tests and checks diff
scope → PASS required). FAIL → fix → re-QA cycles are recorded, not
smoothed over.

- **Batch A — HTTP detail scrub. QA PASS after FAIL → fix → re-QA.**
  All 35 raw-detail lines removed: the 31 `detail=str(...)` sites
  (28 `detail=str(exc)` + 3 `detail=str(e)`) plus 2 alias-form sites
  (rundown, anti-cheat), 1 replay dict-form detail and 1 audio
  `result.get(...)` error passthrough. New helper
  `backend/app/api/http_errors.py` with three explicit choices per
  call site: `client_error_detail` (known domain/validation error —
  message preserved after credential scrubbing, 512-char cap,
  generic fallback when empty), `internal_error_detail` (unexpected
  internal error — client gets only the generic fallback, scrubbed
  exception text logged server-side; used for the feed-ingest /
  vision-start / feed-token 503s) and `scrubbed_client_text` (raw
  error strings, e.g. a subprocess stderr tail; the audio producer
  in `game_audio` scrubs its stderr tail at source). Guard
  `test_phase43_http_detail_scrub.py`, **61 tests**: AST scan of 463
  files / 138 HTTPException detail sites, 0 violations, with
  taint/allowlist-shape checks so a raw exception cannot reach a
  detail through a renamed variable. Honest residuals (§6): guard
  hypothetical evasions, a scrubber prose-password gap, `main.py`
  JSONResponse details scrubbed but outside the guard, own-id
  f-string echo by design.
- **Batch B — bare log scrub, tree-wide. QA PASS.** All 84/84 bare
  `{e}`/`{exc}`/`{err}` f-string sites scrubbed through
  `scrub_db_error_text` (vision 42, ml 20, utils 12, agents 6,
  services 3, ai 1), 41 files touched, plus 6 raise-chains converted
  to `scrubbed_exception` so a re-raised message cannot carry the
  raw text either. Guard `test_phase43_bare_log_scrub_guard.py`,
  **22 tests**: AST bare-interpolation count is 0 tree-wide, for any
  except-variable name, not just `e`/`exc`/`err`; allowlist empty by
  design (every site was an emission channel). QA re-ran 126 tests
  (guard + Phase 42 scrub suite) green. Honest residuals (§6): 21
  `str(...)`/`repr(...)` exception sites and 5 %-format sites remain
  app-wide, the guard docstring does not name %-format /
  `logger.exception` as out of scope, and one timing test is a
  load-flake risk.
- **Batch C — TestClient hang root cause + fix. QA PASS.** Root
  cause, finally pinned: a frame arriving inside the 0.5 s
  revocation-poll window after deactivation started
  `authenticate_websocket`'s DB lookup for a revoked principal; the
  disconnecting client then cancelled that DB connect mid-flight,
  and SQLAlchemy's shielded aiosqlite graceful-close orphaned a task
  that wedged Starlette TestClient's anyio blocking-portal join on
  `__exit__` — the exact stack in the Phase 42 freeze hang. Pre-fix
  reproduction under load: author **8 hangs / 23 runs** in total
  (the in-code comment records two of the run series as 4/6 and
  1/11; both figures are reported here rather than reconciled into
  one). Fix: `main.py` re-checks revocation (`_ws_revoked`) after
  receive, before any processing, so a post-revocation frame fails
  closed immediately and never starts the DB lookup; the test
  (`test_phase32_ws_dossier_auth.py`) now asserts the 4403 close on
  receive, disposes its engine, and carries a 90 s faulthandler
  guard so any recurrence fails loud instead of freezing silently.
  Post-fix: author **30/30** stress runs clean; QA **10/10** stress
  + the whole file (5) + a Phase 41 subset (12) green. Honest
  residual (§6): the upstream orphan itself is not fixed — a
  cancel-during-connect elsewhere can still wedge; the faulthandler
  guard covers only this file, and its `exit=True` kills the suite
  process loud rather than freezing it silent.
- **Freeze (this ledger).** Inventory re-measured and guard
  constants updated (§1); fresh full suite (§2); guard + Phase 43
  test files + Phase 42 scrub re-run green after freeze (§8).

## 5. Decisions taken

- **Three explicit detail choices, no blanket generic** (Batch A) —
  domain/validation messages are operator- and client-useful and
  survive scrubbed + capped; only unexpected internal errors go
  fully generic, with the scrubbed text logged server-side. Blanket
  generic details would have destroyed debuggability to fix a
  credential-leak class that scrubbing already closes.
- **Own-id f-string echo kept by design** (Batch A) — a detail that
  echoes the caller's own supplied id back to that caller is not a
  leak; the guard allowlists that shape explicitly rather than
  pretending it does not exist.
- **Bare-scrub guard allowlist empty** (Batch B) — all 84 sites were
  emission channels (log, stderr, returned warning, raised message),
  so none qualified for an exemption; adding one now requires a
  `(path, line)` key and a never-emitted justification.
- **Hang fixed at the trigger, guarded at the symptom** (Batch C) —
  the revocation re-check removes the post-revocation DB work that
  created the orphan; the faulthandler guard converts any residual
  wedge in that file from a silent freeze into a loud failure. The
  upstream SQLAlchemy/aiosqlite orphan is documented, not patched
  around invisibly.
- **Batch B guard docstring gap recorded, not silently edited at
  freeze** — the %-format / `logger.exception` out-of-scope note is
  a §6 residual; freeze does not make drive-by edits to QA-passed
  test files.

## 6. Residuals (known, owned, not hidden)

- **Batch A guard hypothetical evasions:** the HTTP-detail guard
  does not catch `f"{message}"` parameter interpolation, dict-form
  `exc.message` / `__dict__` access, nested-closure taint,
  tuple-unpack taint, an `HE = HTTPException` alias, or a shadowed
  helper name. None of these shapes exist in the tree today
  (QA-verified); they are ways a future edit could evade the guard,
  recorded so the guard is not over-trusted.
- **Scrubber prose-password gap:** a credential written as prose
  ("password is hunter2") is not redacted — the scrubber matches
  key=value / quoted / URL shapes, not natural-language disclosure.
  Applies to every scrubbed channel (logs and HTTP details alike).
- **`main.py` JSONResponse details** are scrubbed in code but sit
  outside the Batch A guard's HTTPException-detail scan; a future
  raw JSONResponse detail would not be caught.
- **Own-id f-string echo by design** (Batch A, §5): details may echo
  the caller's own supplied id; that is a deliberate, allowlisted
  shape, not an oversight.
- **Remaining exception-text sites (Batch B):** 21
  `str(e|exc|err)` / `repr(...)` sites and 5 %-format sites remain
  app-wide (AST-counted by Batch B QA). They are outside the
  bare-f-string guard; if any carries a credential-bearing error it
  will emit raw. Recorded, not rounded to zero.
- **Batch B guard docstring** does not name %-format interpolation
  or `logger.exception(...)` as out of scope — a reader could
  over-trust the guard's coverage. Doc fix is a follow-up.
- **Timing-test load-flake risk:** `test_scrub_long_dash_token_fast`
  measures 1.33–1.45 s against a 2.0 s threshold; under heavy load
  it can flake red without any code change.
- **TestClient hang — trigger fixed, upstream orphan not** (Batch
  C): cancel-during-connect on any other path can still orphan the
  shielded aiosqlite close and wedge a portal join. The 90 s
  faulthandler guard covers only
  `test_phase32_ws_dossier_auth.py`, and its `exit=True` kills the
  whole suite process — loud, but still a dead run.
- **M-8 non-literal dynamic-import limit** (carried from Phase 42):
  a computed module name, `eval`/`exec`/`compile` code strings,
  pickle payloads, subprocess `python -c` strings, computed
  `spec_from_file_location` paths, and aliasing through
  `globals()`/dict mutation, attribute storage, or higher-order
  calls other than `partial`/`map` are not caught by static
  analysis. The existing non-literal dynamic imports in the tree
  name no superseded module today.
- **Docker build still never executed** (carried) — no docker on
  this VM; Dockerfile/compose verification is static only. The
  first real build happens on the rig.
- **Redis full-app boot unproven** (carried): bus + CacheManager
  cycle proven against real Redis 7.4.2 (Phase 42); full-app
  lifespan boot against real Redis, AUTH/TLS, Cluster/Sentinel,
  cluster-registry / rate-limiter Redis paths, SIGKILL/power-loss
  durability, and the compose topology are not proven
  (`docs/REDIS_RIG_PROOF.md`).
- **E2E stubbed boundaries** (carried, Phase 42): OCR engine, Redis
  transport, frame capture, HP-bar reader output, clock. The chain
  between those boundaries is real; OCR accuracy, phone/ADB capture,
  and RTMP are not proven by it. The older e2e demos remain
  demo-level.
- **360p recall limit** (unchanged): killfeed threshold/detection
  numbers are 360p proxy measurements (43/63 detected @0.25,
  negatives 0/15, Phase 41 §3); production requires ≥720p input;
  **720p re-measurement pending** (DoD 3). Training-overlap of the
  eval frames unknown; heuristic OCR fallback stays.
- **Coverage 62.89%** (Phase 41 measurement, not re-measured in
  Phase 42 or 43) with 37 zero-coverage files (dormant mass) — the
  70 target is not met; the floor is 60.

## 7. DoD 7 — restated honestly (no fake closure)

| # | Criterion | Status after Phase 43 |
|---|---|---|
| 1 | First practice scrim + defect log (0 wrong weapon names, 0 dead-player taps) | **NOT MET** — no date, no run, no log. Live-proof only |
| 2 | Scrim defects fixed + re-verified | **NOT MET** (depends on 1) |
| 3 | 720p re-measurement in a ledger | **NOT MET** — all numbers 360p (§6); ≥720p is a hypothesis, not a result |
| 4 | best.onnx → RF-DETR flip + smoke test, or written fallback | **MET in code** — Phase 40 flip stands; Phase 41 threshold evaluation + compose wiring; Phase 42 declared/relocked onnxruntime so the model path's runtime is actually installable via the `ml` extra. Live-path proof on a real feed still belongs to the scrim |
| 5 | 5 secrets rotated + purge decision | **NOT MET / user-only** — rotation and any history purge are the user's actions, never the team's |
| 6 | 84 PNG + 4 workflows on remote, or written accepted gap | **NOT MET** per last verified record — needs the user's PAT/manual upload or a written accepted gap; neither is in the repo |
| 7 | Full suite green, or failures documented pre-existing/env | **MET — green**: 3201 passed, 0 failed, 17 reasoned skips (incl. the 2 redis proof tests skipping under the default no-binary contract), fresh full run, no hang (§2). The Phase 42 hung freeze run is now root-caused and its trigger fixed (Batch C, §4), with the upstream-orphan residual in §6 |

Live-proof items that code cannot close, unchanged: practice scrim
+ defect log, real phone feeds / 16-feed production cadence, 720p
re-measurement, RTMP push + Chromium capture, docker build on the
rig, full-app boot against real Redis. User-only items, unchanged:
secret rotation + purge decision, PNG/workflow upload. Push state,
plainly: **the Phase 42 push is still pending the user's approval,
and Phase 43 is uncommitted on top of local HEAD `d12f019`** —
nothing in this phase has been committed or pushed by the team.
Phase 43 closes the Phase 42 §6 code-residual backlog it was scoped
for; it does not make the build "complete" — that word still waits
for a passing practice scrim.

## 8. Verification notes

- Full-suite log: freeze run **3201 passed / 0 failed / 17 skipped,
  851.79 s pytest / 855 s wall, exit 0** (§2). No hang; the Batch C
  stress evidence (pre-fix author 8/23 hangs; post-fix author 30/30,
  QA 10/10 + file 5 + Phase 41 subset 12) is in §4.
- Inventory guard (`test_phase36_w5_low_backlog.py`) and the Phase
  43 test files re-run green after this ledger replaced the freeze
  placeholder in place; docs count stays 57. Post-freeze re-run:
  guard file `test_phase36_w5_low_backlog.py` + both Phase 43 test
  files + Phase 42 scrub `test_phase42_b1_scrub_sweep.py` =
  **225 passed, 1 skipped** (the pytest-cov-absent proof, by design) in 43.73 s.
- Working tree at ledger time: Phase 43 batches A–C + freeze
  uncommitted on HEAD `d12f019` (the 3 new code/test files and this
  ledger staged for the inventory count; no commit, no push);
  commit/push is the main agent's step after QA sign-off on this
  ledger and the run log.
