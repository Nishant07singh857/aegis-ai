# AEGIS Phase 40 — Final Ledger

**Date:** 2026-12-17. **Base:** local HEAD `cb76e26` (Phase 39);
remote `main` `0eb7340d`. **Scope:** backlog closure per the Phase 40
brief (Items A–D) + Track A (best.onnx registry flip). Coordinator +
workers + independent QA gates per batch; no commit/push by the team.
SPECTATOR MODE ONLY. ZERO API spend. No secret values reproduced.

**Headline:** the full backend suite is **green — measured, not
claimed**: **2688 passed, 0 failed, 14 skipped, 0 errors** (fresh
full run, §2). That closes the 40 documented failures carried since
Phase 38/39. It does **not** close live proof: no scrim has run, and
the DoD table in §7 says so plainly.

---

## 1. Headline numbers (Batch 4 inventory freeze, re-verified Batch 5)

| Metric | Count |
|---|---|
| Backend LOC (`backend/app/**/*.py`, tracked, working tree) | **129,673** |
| Backend tests collected (`--collect-only`, dossier file ignored for comparability) | **2689 collected** |
| API endpoints (AST count, 210 HTTP + 2 WebSocket) | **212** |
| Docs (top-level tracked `docs/*.md`, this ledger included) | **53** |

Method: LOC/endpoints counted from working-tree contents of tracked
files (`git ls-files`), not `git archive HEAD` (the Phase 37 trap).
LOC 129,522 → 129,673 (+151 = the uncommitted `backend/app` diff);
tests 2683 → 2689 (+6 net test functions); docs 52 → 53 (+1, this
ledger, staged as a placeholder before the count was taken).
Everything else re-measured unchanged (461 backend Python files,
31,437 frontend LOC, 41 agents, 34 tables, 15 migrations, 16
detectors / 10 wired, 34 page routes, 55 components, 16+9 graphics,
2 Piper voices, 5 commentary modes, 17 feed event types, 14
anti-cheat checks, 5 notebooks). Full method in
`docs/PROJECT_INVENTORY.md`.

**QA D-4 closed:** the inventory guard
(`test_inventory_counts_match_remeasurement`) now asserts headline
LOC by true remeasurement, endpoints by AST count, and tests by
literal pin. Honest limit, stated in the test: the tests pin is
doc-to-constant, not doc-to-reality — running `--collect-only`
inside a unit test would be recursive and env-dependent; a true
check belongs in a CI/collect step. Any `backend/app` edit moves LOC
and breaks the guard until inventory + constants update in the same
change — that is the guard working as designed.

## 2. Full-suite proof (Batch 5)

Environment: `~/.venvs/aegis-test/bin/python -m pytest -o addopts='' -q`
from `backend/`, **no ignores**.

**The dossier-file question, answered:** earlier recounts ignored
`tests/unit/test_dossier_pdf.py` because `fpdf`/`fpdf2` was absent in
the then-current (system) Python, so the file errored at collection.
In the Phase 40 venv, `fpdf2` 2.9.0 is installed (it is a declared
dependency in `backend/pyproject.toml`): the file collects **12
tests and all 12 pass**. It was therefore included in both Batch 5
full runs; nothing was silently ignored. The 2689 headline count
keeps the ignore only for comparability with prior recounts
(2689 + 12 dossier = 2701 collected; 2702 outcomes including the
module-level fakeredis skip).

**Run 1 (before Batch 5 fixes):** 2665 passed, **18 failed, 9
errors**, 10 skipped, pytest 726.22 s (wall 730 s), `/tmp` peak
18 MB, `/tmp/*.mp4` = 0 after. Triage of all 27 non-pass outcomes —
**none was one of the original 40** (those were already closed by
Batches 1–3); every one was an environment delta of the new venv or
a genuine small defect it exposed:

| Cluster | n | Verdict | Resolution |
|---|---|---|---|
| `passlib.exc.MissingBackendError: bcrypt` (users/auth/kill-switch tests + setup errors) | 11 failed + 9 errors | **Env**: `bcrypt` is a declared dependency (`pyproject.toml`) missing from the venv | Installed `bcrypt` 4.3.0 into the venv (env repair, no repo change); affected files re-run green |
| fpdf stub-teardown proofs asserting `fpdf` absent after import | 3 failed | **Stale env assumption**: with real fpdf2 installed the stub never engages and `app.main` legitimately imports real fpdf | Tests now `skipif` real fpdf present, with reason; proof still runs where fpdf is absent |
| Collection-order identity (W2 + dossier, both orders) | 1 failed | **Flaky exact-string compare** (duration/warning count in the compared summary) + stale "both die at collection" expectation | Summary normalised (duration/warnings stripped); expectation is env-aware (collection error only when fpdf absent) |
| `create_task_safe` secret-scrub tests | 2 failed | **Genuine defect**: scrubbed-surrogate `exc_info` still hands the renderer the original frames; a locals-printing renderer (structlog dev/rich) leaks frame-local values verbatim | `async_utils` now logs a pre-formatted, fully scrubbed traceback string — no frames, no locals (§5) |
| Killfeed frag-grenade real-crop entry | 1 failed | **Env**: `pytesseract`/tesseract binary absent, layout OCR honestly returns None | Test skips with reason when OCR unavailable (siblings already allow honest null) |

**Run 2 (final, fresh full run after the fixes):**

- **2688 passed, 0 failed, 14 skipped, 0 errors** (1174 warnings)
- pytest **752.08 s**, wall **755 s** — vs baseline 1078–1095 s
  (Dec 8 / Phase 39 QA), i.e. ~5.5 minutes faster; no
  `trigger_replay`/Redis-retry sleep blowup materialised
- `/tmp` peak **18 MB** of 512 MB tmpfs (4%) — vs Dec 8 peak 41 MB;
  Item B cleanup works. `/tmp/*.mp4` = **0** after the run; the only
  `.mp4` files anywhere under `/tmp` are two 5-byte storage-test
  fixtures in pytest's retained `tmp_path`, not rendered media
- Baseline comparison: Dec 8 **41 failed** / 2634 passed / 9 skipped;
  Phase 39 QA **40 failed** / 2641 passed / 3 skipped; Phase 40
  **0 failed** / 2688 passed / 14 skipped. The 14 skips are
  reason-carrying env skips (fakeredis module skip, fpdf-stub proofs
  where real fpdf is present, OCR-absent killfeed crop, and
  pre-existing reasoned skips) — no skip hides a failure.

Guard re-run after this ledger was written:
`test_phase36_w5_low_backlog.py` green (see §8 note).

## 3. Track A — best.onnx smoke test + registry flip

The separate best.onnx track landed inside Phase 40's working tree:

- Real `best.onnx` smoke-tested 2026-12-17: 107,641,697 B, fp32,
  opset 17, input `[1,3,384,384]`, outputs `dets (1,300,4)` +
  `labels (1,300,2)`. **The dataset is single class** —
  `labels` = `killfeed_entry` + background; the earlier
  `(1,Q,3)` panel+entry+bg contract was wrong, and class_id 0 is
  the entry row, not the panel. There is no panel output; panel
  localisation remains the heuristic OCR region's job.
- **Registry flipped:** `killfeed` now selects `decode_mode="rfdetr"`,
  classes `["killfeed_entry"]`, `normalize_imagenet=True`,
  `input_size=(384,384)`. The yolov8 2-class panel/entry decode
  remains for a YOLO export via explicit override. Still inert while
  `VISION_MODEL_PATH` is unset/missing — heuristic OCR fallback
  unchanged. No `best.onnx` in the repo (`.gitignore` now covers
  `backend/models/*.onnx`).
- **Stretch preprocess:** RF-DETR path does a direct stretch-resize
  to 384×384 + ImageNet norm, no letterbox. Measured on real entry
  frames: letterbox max score ~0.005 (grey bars are
  out-of-distribution for this model); stretch max logit 1.38
  (sigmoid ~0.80) with correct entry-row boxes. Per-axis scales map
  boxes back to frame coordinates. Other decode modes keep letterbox
  unchanged.
- **Decode hardening:** labels width must equal `len(classes)+1` and
  dets/labels query counts must match, else a named `ValueError` —
  a wrong classes config can no longer silently mislabel every entry
  box as `killfeed_panel`.
- **Real-model measurement:** 43/63 entry frames detected at
  threshold 0.25 on the phase-23 entry set; latency ~0.8–2.0 s/frame
  on this VM (fp32, CPU). Honest limits: 360p recall is the ceiling
  here, not the model contract; 720p re-measurement is still pending
  (§7), and per-frame latency on production hardware is unmeasured.

## 4. Batches 1–4 — results and QA verdicts

Each batch cleared its independent QA gate before the next started
(worker implements → QA re-runs the proving tests and checks diff
scope → PASS required).

- **Batch 1 — small stale-test fixes (test-only). QA PASS.**
  Commentary novelty/hype (real `_is_repetitive` mechanism; real
  `HypeCategory` members), player-tracker centre coordinates,
  team-agent `under_attack` signal, full-match `activity` field,
  minimap boundary assert (`>= 0.7`, the calibrated HUD position).
  10 of the 40 failures closed, zero source risk.
- **Batch 2 — real-defect fixes + their tests. QA PASS.**
  `scene_manager`: pre-existing OBS scenes now register locally
  (stats/switch bookkeeping no longer blind to them).
  `director_ai`: `BroadcastScene` carries `is_clutch` +
  `priority_score` from the candidate and uses the POV selector's
  `CameraMode` (the cinematic `CameraMovement` enum was the wrong
  type in the scene); clutch switch sets `CameraMode.CLUTCH`.
  Minimap: dimensionally-wrong dead `minimap_to_world` deleted
  (calibrated path is `CoordinateMapper`), test replaced.
- **Batch 3 — big rewrites + hygiene + honesty. QA PASS.**
  17 OBS `ReplayController` tests rewritten against the real API
  (`record_frame` / `trigger_replay` / `auto_replay_if_worthy` /
  real stats keys; sleep guard so the suite gains no minutes) — the
  aspirational API was **not** resurrected in dormant code. E2E
  demos cheap-fixed and labelled (§5). Item B mp4 cleanup:
  highlight-renderer/replay-recorder teardown deletes rendered
  media, vision-capture test uses `tmp_path` instead of the leaked
  fixed `/tmp/aegis_test_src.mp4`. Item D H-3/H-4 (§5).
- **Batch 4 — inventory freeze (last code-touching batch). QA PASS**
  (including the mutation check: break a guard constant → guard
  fails → revert). Numbers in §1; D-4 guard strengthening; this
  ledger staged before the docs count.

## 5. Decisions taken

- **E2E demos: cheap-fix, labelled demo-level.** The highlight /
  broadcast-pipeline / full-match e2e files are scripted demos over
  dormant agents. They were fixed to the real constructor/API
  signatures so they run green, and their headers now say plainly
  that green is demo-level only — **not** real e2e coverage. A real
  e2e rebuild remains future work; nobody should cite these files as
  coverage.
- **H-4 exclusion: authorised and done.** The dormant orchestrator
  no longer constructs FightPredictor, SurvivalPredictor,
  WinnerPredictor, or CheatingDetector — starting it can no longer
  activate uncalibrated fabricators as a side-effect. Modules stay
  importable with their "DORMANT — NEVER WIRE WITHOUT CALIBRATION"
  headers; a test asserts none of the four is constructed. H-3
  closed in docs: inventory now reads "41 in 9 families; **6
  production-executed, 35 dormant library**" with the live six
  named. (Gate numbering: H-1 = secrets, H-3 = dormant-agent count,
  H-4 = dormant fabricators, per the 2026-11-04 gate report.)
- **Emotion threshold: exact-delta assert.** `on_clutch_start` adds
  +30 tension / +20 energy (capped 100); the test asserts that exact
  relative jump instead of an arbitrary absolute >50. Production
  constants were not tuned to fit a test.
- **`data_pusher` PriorityQueue fix.** Queue items are now
  `(priority, seq, message)` with a monotonic sequence tiebreaker —
  equal-priority pushes previously raised `TypeError` comparing
  non-orderable `PushMessage`s (exposed by the e2e demo).
- **pandas lazy import.** pandas is not a declared dependency;
  `feature_engineering` imports it lazily in the two DataFrame
  methods only, raising a clear `ImportError` naming the feature.
  Importing `app.ml.prediction` works without pandas; no silent
  fallback, no fabricated result.
- **Voice exact-contract test.** The synthesizer test asserts the
  honest contract for the actual environment: live Piper audio when
  piper-tts + voice are present, labelled `cached_fallback`
  (requested text preserved) or `None` when they are not, `None`
  when synthesis is explicitly disabled. Never a fake pass.
- **Batch 5 scrub hardening** (§2): formatted-and-scrubbed traceback
  text instead of `exc_info` frames in `create_task_safe`. The same
  surrogate-`exc_info` pattern remains at other sites
  (`app/db/base.py`, `app/api/deps.py`, `app/core/event_bus.py`,
  `app/main.py:1521`) — recorded as a residual (§6), not silently
  claimed fixed.

## 6. Residuals (known, owned, not hidden)

- **Dormant `ReplayController` quirks** (`app/broadcast/`): zero
  production callers; production replay is
  `app/production/replay_controller.py`. Tests now pin the real
  dormant behaviour; the module itself was not improved or wired.
- **E2E is demo-level** (§5). Green ≠ verified end-to-end.
- **360p recall limit:** killfeed/icon numbers are 360p measurements;
  compression kills icons by sampling (~7 px at 360p). Production
  requires ≥720p input; **720p re-measurement pending** (DoD 3).
- **Surrogate-`exc_info` locals channel** at the remaining sites
  (§5: `app/db/base.py`, `app/api/deps.py`, `app/core/event_bus.py`,
  `app/main.py:1521`): a locals-printing renderer could leak frame
  values there the same way Batch 5 measured in `async_utils`. The
  fix pattern is proven; applying it repo-wide is a small follow-up
  batch.
- **Deferred beyond Phase 40** (from the brief §5, nothing silently
  dropped): M-2, M-6, M-8, M-9, M-10, M-12 remainder (pytest-cov
  still uninstalled; suite-green half now closed), 18 Lows, and
  C-1/M-3/M-1/M-4/M-5 residuals (TestClient hang mechanism,
  lifespan monitor/pilot stop, memory-mode persistence loss,
  real-Redis unproven, bare-`{e}` log sweep remainder).

## 7. DoD 7 — restated honestly (no fake closure)

| # | Criterion | Status after Phase 40 |
|---|---|---|
| 1 | First practice scrim + defect log (0 wrong weapon names, 0 dead-player taps) | **NOT MET** — no date, no run, no log. Live-proof only; checklist exists, a checklist is not a run |
| 2 | Scrim defects fixed + re-verified | **NOT MET** (depends on 1) |
| 3 | 720p re-measurement in a ledger | **NOT MET** — all numbers 360p; ≥720p is a hypothesis, not a result |
| 4 | best.onnx → RF-DETR flip + smoke test, or written fallback | **MET in code** — smoke-tested on the real model, registry flipped, stretch preprocess measured (§3). Live-path proof with the model on a real feed still belongs to the scrim |
| 5 | 5 secrets rotated + purge decision | **NOT MET / user-only** — tracked `.env.development` still at HEAD; rotation and any history purge are the user's actions, never the team's |
| 6 | 84 PNG + 4 workflows on remote, or written accepted gap | **NOT MET** per last verified record — needs the user's PAT/manual upload or a written accepted gap; neither is in the repo |
| 7 | Full suite green, or failures documented pre-existing/env | **MET — green**: 2688 passed, 0 failed, 14 reasoned skips, fresh full run (§2) |

Live-proof items that code cannot close, unchanged: practice scrim
+ defect log, real phone feeds / 16-feed production cadence, 720p
re-measurement, RTMP push + Chromium capture (stub-argv proof only).
User-only items, unchanged: secret rotation + purge decision,
PNG/workflow upload. Phase 40 closes the code-side backlog it was
scoped for; it does not make the build "complete" — that word waits
for the scrim.

## 8. Verification notes

- Full-suite logs: Batch 5 run 1 (18 failed / 9 errors, triaged in
  §2) and run 2 (2688 passed / 0 failed / 14 skipped, 752.08 s).
  Affected-file re-runs between the two runs were green before the
  fresh full run was used to claim the improvement.
- Inventory guard (`test_phase36_w5_low_backlog.py`) re-run green
  after this ledger replaced the Batch 4 placeholder in place;
  docs count stays 53 and the file stays tracked/staged.
- Working tree at ledger time: Track A + Batches 1–5 uncommitted on
  HEAD `cb76e26`; commit/push is the main agent's step after QA
  sign-off on this ledger and the run log.
