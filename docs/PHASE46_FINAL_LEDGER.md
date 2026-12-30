# AEGIS Phase 46 — Final Ledger (root-cause sweep)

**Date:** 2026-12-29. **Base:** HEAD `9d50127`; Phase 46 is the
uncommitted working tree on top of it (batches A–F, then an
independent adversarial QA gate that returned **FAIL**, fixes, and
a re-QA that returned **PASS** — §4 records that history, it is not
erased). **Originating user directive** (2026-12-29, verbatim):
"ab tum complete root cause dundo apne project choti si choti
problem fix karo" — find the complete root cause, fix even the
smallest problem in the project. The sweep targeted the known
problem areas carried out of Phase 45 and the 2026-12-27
free-solutions research: feed/capture tiers, AI-autonomous player
switching, OCR/vision, Phase 44/45 ledger residuals, and the small
items (skipped tests, warnings, stale config, docs/code mismatch).
SPECTATOR MODE ONLY. ZERO API spend. No secret values reproduced.
Nothing committed, pushed, or stashed by the team (new files
`git add`-staged only, for the inventory count, as in
Phases 40–45).

**Headline:** the silent 960/15 capture default that capped the
on-air program feed below the 1080p60 target is gone (tiered
capture, program tier promoted on-air, caps reported never
silent); player switching gained a scrcpy control-channel route
with measured-calibration refusal instead of guessed taps;
RapidOCR sits behind the OCR engine seam with roster-constrained
name matching (UNKNOWN, never a wrong name); the Phase 44/45
ledger residuals in services/core/api/registry were fixed
failing-test-first; dead pytest config that never took effect was
removed and the blanket warning filters narrowed; and the
cross-batch seams (schemas dropping tier fields, MJPEG fps,
undeclared deps, dead `.dockerignore`, 720p streaming default
against the 1080p decision) were closed. 186 new tests in 6 new
test files. The fresh full suite, a fresh branch-coverage run and
`tsc --noEmit` are green at freeze (§2, §5). It does **not** close
live proof: no practice scrim has run, no real phone has been
tapped by the new route, and the DoD table in §7 says so plainly.
**Green tests are not "complete"; the project is not called
complete.**

---

## 1. Headline numbers (inventory freeze)

| Metric | Count |
|---|---|
| Backend Python files (`backend/app/`) | **468** (+2 new modules) |
| Backend LOC (`backend/app/**/*.py`, tracked, working tree) | **136,719** |
| Frontend TS/TSX LOC (app+components+lib) | **31,230** (unchanged) |
| Backend tests collected (`--collect-only`, dossier file ignored for comparability) | **3706 collected** |
| API endpoints (AST count, 210 HTTP + 2 WebSocket) | **212** (unchanged) |
| Agent classes (BaseAgent subclasses; 6 production-executed, 35 dormant library) | **41** (unchanged) |
| DB tables (30 explicit `__tablename__` + 4 auto-named) | **34** (unchanged) |
| Alembic migrations | **15** (unchanged) |
| Vision detector modules on disk (10 wired live) | **17** (+1 `rapidocr_engine.py`, behind the OCR seam — not a new wired detector) |
| Docs (top-level tracked `docs/*.md`, this ledger included) | **60** |

Method: LOC/endpoints counted from working-tree contents of
tracked files (`git ls-files`), not `git archive HEAD` (the
Phase 37 trap). The two new `backend/app` modules
(`services/observer_pilot/scrcpy_control.py`,
`vision/detectors/rapidocr_engine.py`), the six new Phase 46 test
files, the five per-Dockerfile `.dockerignore` files and this
ledger (as a placeholder) were staged (`git add`, no commit)
before counting, so the counts match the final committed state.
Deltas vs Phase 45: backend Python files 466 → 468; backend LOC
133,387 → 136,719 (+3,332); tests 3516 → 3706 collected (+190 =
186 in the six new test files + 4 net in modified test files);
docs 59 → 60 (+1 this ledger); detector modules 16 → 17.
Everything else re-measured unchanged (31,230 frontend LOC, 212
endpoints, 41 agents, 34 tables, 15 migrations, 34 page routes,
51 components, 16+9 graphics, 2 Piper voices, 5 commentary
modes, 17 feed event types, 14 anti-cheat checks = 3 live + 11
disabled, 5 notebooks). Full method in
`docs/PROJECT_INVENTORY.md`; the inventory guard
(`test_inventory_counts_match_remeasurement`) pins the new LOC /
endpoints / tests constants and passes at freeze (verified
standalone with the one-liner census guard: 2 passed).

**Working-tree diff at freeze:** 94 files vs HEAD,
+8,056 / −875 (78 modified, 14 staged new files, 2 deleted —
the dead root `.dockerignore` files) before this ledger's prose
replaced its staged placeholder. **No binary files in the diff;
no `best.onnx`** (git-ignored, untracked, not in the diff).
**Secret scan of all added lines:** 0 AWS keys, 0 private keys,
0 long Bearer tokens, 0 GitHub tokens, 0 `sk-` keys, 0
password/secret/api-key assignments with literal values, 0
32+-hex strings, 0 URL-credential patterns. `.env.example`
changes add variable names, comments and placeholder markers
only.

## 2. Full-suite proof (fresh runs at freeze)

Environment: `~/.venvs/aegis-test/bin/python -m pytest
-o addopts='' -p no:warnings -q` from `backend/`, **no ignores**
(the dossier file's 12 tests are included; the 3706 headline
count keeps the ignore only for comparability), and
**`AEGIS_REDIS_SERVER_BIN` unset** — the default contract, so
the 2 real-Redis proof tests skip.

**First freeze run: 3705 passed, 1 failed, 13 skipped**
(pytest 824.07 s, wall 13m47s, exit 1). The single failure was
Phase 46-caused and trivial: the Phase 44 unused-import guard
(`test_no_unused_imports_in_batch_a_scope`) flagged `Tuple` in
`services/feed_adapter/base.py` — the Phase 46 ingest-idempotency
code used it only inside a quoted annotation
(`"OrderedDict[str, Tuple[str, str]]"`), which the guard's AST
scan does not count as a use. Fix: unquote the annotation (safe
under `from __future__ import annotations`); no LOC change, no
assertion weakened. The guard plus the Phase 46 residuals/QA
files then pass standalone (64 passed).

**Coverage run (same suite, §5): 3706 passed, 0 failed,
13 skipped** (pytest 904.84 s, wall 15m09s, exit 0).

**Final exact-command re-run: **3706 passed, 0 failed,
13 skipped** (pytest 646.70 s, wall 10m50s, exit 0, no hang,
no collection errors).**

Outcomes reconcile: 3706 + 13 = 3719 = 3706 collected
(dossier ignored) + 12 dossier + 1 module-level fakeredis skip.
Baseline: Phase 45 **3512 passed / 0 failed / 17 skipped**.
Skips fell 17 → 13: the three fpdf-absence `skipif` proofs now
run unconditionally (absence is simulated in-probe with a
meta-path blocker, so they no longer skip when fpdf2 is
installed) and a fourth test that used to skip whenever
pytest-cov WAS installed now asserts the honest state either way
instead of skipping; no skip hides a failure, and the remaining
skips are the honest environment ones (2 real-Redis proofs
without `AEGIS_REDIS_SERVER_BIN`, the module-level `fakeredis`
collection skip — declared in pyproject in Batch F but not
installed in this venv — and tesseract-dependent OCR tests,
whose skip reason now states both missing halves: the
`pytesseract` package and the tesseract binary).

**Frontend:** `tsc --noEmit` (TypeScript 5.9.3) at freeze:
**exit 0, 0 errors**.

## 3. Root-cause table (problem → root cause → fix → test evidence)

Every fix was pinned failing-test-first. Test counts are
collected counts per file at freeze.

### Batch A — capture tiers, screen-off, feed watchdog
(`test_phase46_capture_tiers.py`, 26 tests)

| Problem | Root cause | Fix | Evidence |
|---|---|---|---|
| On-air program feed capped at 960/15, below the 1080p60 live decision, with nothing in status/logs saying so | One silent scrcpy default (960/15) served BOTH the AI-analysis feed and the program feed; `set_on_air` never promoted the chosen feed's capture tier | Tiered capture config: program tier 1920/60 @ 16 Mbps for the on-air slot only, analysis tier 960/15 @ 4 Mbps for every other slot; on-air switch promotes/demotes tiers; legacy `AEGIS_SCRCPY_MAX_SIZE/MAX_FPS` alias the analysis tier only and can never cap program; an env cap below 1920/60 is honoured but reported (`meets_1080p60: false`) and warned, never silent | `test_default_tiers_separate_program_from_analysis`, `test_legacy_env_overrides_analysis_only_never_program`, `test_program_env_override_is_explicit_and_warned`, `test_scrcpy_explicit_cap_on_program_tier_is_visible_not_silent` |
| Phone screens stay lit during capture (battery/heat); no bitrate control | scrcpy command had no `--turn-screen-off` / `--video-bit-rate` | Both flags built from the tier profile; screen-off is env opt-in (default off so the operator can see the phone during setup/scrim checks) | `test_scrcpy_program_tier_and_turn_screen_off` |
| A dropped feed was never reconnected | Multi-device set `reconnect_attempts=10**9` and the grabber only recycled a dead handle after that many misses; the supervisor likewise never restarted a source that existed but was not capturing | Bounded reconnect policy with capped, sanitised backoff; supervisor restarts non-capturing sources; stale frames are not served as live | `test_ensured_source_reconnect_policy_is_bounded`, `test_backoff_is_capped_and_sanitised`, `test_scrcpy_stale_frame_not_served_as_live` |
| Feed-health state stale/false: instant OFFLINE on register, per-minute counters reset on every per-frame update, fps never decaying, permanent reconnect penalty, alert spam | Health monitor recomputed/reset state per frame instead of ageing it | Counters survive per-frame updates and re-register; fps decays; reconnect penalty expires; alerts throttled; no instant OFFLINE on register | `test_health_not_offline_immediately_after_register`, `test_health_per_minute_counters_survive_per_frame_updates`, `test_health_fps_decays_and_reconnect_penalty_expires`, `test_health_alerts_are_throttled`, `test_health_reregister_preserves_counters` |

### Batch B — scrcpy control-channel player switching
(`test_phase46_scrcpy_control.py`, 45 tests;
new module `services/observer_pilot/scrcpy_control.py`)

| Problem | Root cause | Fix | Evidence |
|---|---|---|---|
| Every player-switch tap spawned `adb shell input tap` (100–350 ms class) | No persistent control channel existed in observer_pilot | scrcpy control channel is the primary tap route (INJECT_TOUCH_EVENT wire framing, 32-byte current / 28-byte legacy, exact-byte pinned against the upstream protocol layout); ADB remains the fallback; route order is validated config | `test_inject_touch_down_exact_wire_bytes_current_framing`, `test_inject_touch_up_and_legacy28_framing`, `test_route_order_validation` |
| Uncalibrated default tap fractions still produced a physical tap — a guessed tap | Calibration was a flag stamped on the decision, not a precondition | Missing measured calibration (`device_points` for that serial at that exact resolution) is an honest refusal, not a tap; points are never reused at a different resolution; the legacy uncalibrated mode is loud in executor state and status, never silent | `test_device_points_priority_and_resolution_exactness`, missing-calibration refusal tests, `test_legacy_uncalibrated_mode_flagged_on_executor_and_status` |
| A player dying between decision and tap could still be tapped | The dead-player guard lived only at rules/service decision time | Guard re-checked at tap time against fresh ALIVE state on the new route (freshness/binding hardened further in QA, §4) | dead-player-guard-on-new-route tests |
| ADB fallback could tap frame-grid coordinates on the wrong grid | A capture frame (analysis 960 wide, program capped 1920) was treated as proof of device size | `device_resolutions` declares each phone's real display size; unknown device resolution + non-device-size frame = ADB route refuses; a single-resolution `device_points` entry implies that resolution; the scrcpy route needs no entry (server rescales) | `test_device_resolutions_config_parse_and_validation`, `test_device_points_single_entry_implies_device_resolution`, `test_resolved_tap_point_carries_source_resolution` |

### Batch C — RapidOCR, roster-constrained names, resolution-relative thresholds
(`test_phase46_ocr_vision.py`, 38 tests;
new module `vision/detectors/rapidocr_engine.py`)

| Problem | Root cause | Fix | Evidence |
|---|---|---|---|
| OCR accuracy path depended on Tesseract only; RapidOCR (free, Apache-2.0) had no seam | No engine abstraction for a second OCR backend | RapidOCR behind the `OCREngine` seam with lazy import + honest fallback (package absent in the test venv — every test uses an injected fake engine/module, proving import-guard and fallback paths); malformed/NaN/out-of-range results degrade to None, never crash, never invent; unknown engine preference rejected | `test_rapidocr_unavailable_without_package`, `test_rapidocr_nan_or_out_of_range_confidence_never_promoted`, `test_select_ocr_engine_rapidocr_falls_back_when_unavailable`, `test_select_ocr_engine_rejects_unknown_preference` |
| OCR nameplate reads could return a plausible wrong player name | Raw OCR text was trusted as a name | Roster-constrained matching: a read must match a pre-registered in-game name; ambiguous/no match = UNKNOWN, never a wrong name | `test_match_roster_name`, `test_match_roster_name_ambiguous_is_unknown`, `test_pov_reader_roster_constrained_nameplate` |
| Detector thresholds were absolute pixels, so the same HUD element measured differently at 360p/720p/1080p (icon shrinkage, not colour wash) | Pixel constants baked in at one resolution | Resolution-relative thresholds (minimap markers/zone ring, loot, healing bar, template-digit segment noise, POV highlight border) — same relative size at all scales, pure noise still yields no markers | `test_minimap_marker_same_relative_size_all_scales`, `test_loot_same_relative_size_all_scales`, `test_healing_bar_same_relative_size_all_scales`, `test_minimap_pure_noise_no_markers_all_scales` |

### Batch D — Phase 44/45 ledger residuals (services/core/api/registry)
(`test_phase46_residuals.py`, 24 tests)

| Problem | Root cause | Fix | Evidence |
|---|---|---|---|
| Feed-ingest partial failure: a retry duplicated already-published events on the bus (double kills in standings/replay); a reused event_id with a different payload silently dropped the second event | No ingest idempotency; then (QA) idempotency keyed on event_id alone | Check+publish atomic under lock with a bounded seen-id map; true retry returns the original bus id; payload mismatch raises `IngestConflictError` → HTTP 409 (payload fingerprinted with a type-tagged canonical form) | feed-ingest partial-failure tests + QA idempotency-conflict tests (§4) |
| Vision-intelligence per-match state leaked into the next match | `stop()` did not reset per-match state | Stop resets per-match state (baseline resets) | `test_vi_stop_resets_per_match_state` |
| Director `set_on_air` failure could leave state claiming a switch that never happened | No rollback on partial failure | Rollback on failure; rollback honesty hardened in QA (§4) | director set_on_air rollback tests |
| ServiceCache unbounded / copy-on-read could mutate shared state | No bound, shallow copies | Bounded LRU + copy-on-read; copy preserves ORM object identity inside containers (QA) | ServiceCache tests, `test_service_cache_copy_preserves_object_identity_in_containers` |
| Event-bus partial failure lost events silently; stale queue entries lingered | No dead-letter path, no stale handling | Dead-letter with counted explicit drops at the cap; failed stages struck as they succeed on retry (re-QA) so a partial success is never re-reported as full failure | event-bus partial-failure/dead-letter tests, `test_dead_letter_cap_trim_is_counted_explicit_drop` |
| `verify_feed_token` could raise on non-string input | Type assumptions at the boundary | Never raises; returns a refusal | `test_verify_feed_token_never_raises_on_non_str` |
| Naive-UTC timestamps (DTZ003 class) across models/services | `datetime.utcnow` defaults | Timezone-aware defaults; no `utcnow` left in Batch D scope (whole-`app` proof in Batch F) | `test_base_event_timestamp_is_timezone_aware`, `test_no_utcnow_in_batch_d_scope` |
| "Ruff clean" meant different things on different machines | No pinned rule set; defaults drift between ruff versions | `[tool.ruff.lint] select = ["E9", "F", "B"]` pinned with two documented ignores (B008 FastAPI `Depends()` idiom, B904 deliberate error scrubbing). Ruff itself was not executed in the venv (§6) | `test_ruff_config_pins_select_with_documented_ignores` |
| Model registry races: concurrent loads constructed multiple sessions; a failed reload could drop the working session; an explicit session was ignored when the env var was unset | No load lock / no keep-previous on failure / env-only session selection | One session under concurrency; failed reload keeps the previous session; explicit session served when env unset; same-path replaced file reloads (QA) | `test_registry_concurrent_load_constructs_one_session`, `test_registry_failed_reload_keeps_previous_session`, `test_registry_explicit_session_served_when_env_unset`, `test_registry_same_path_replaced_file_reloads` |
| Stories service choked on unexpected standings shapes | Shape assumptions in parsing | Tolerant parse: known shapes read, garbage skipped, never invented | `test_parse_standings_tolerates_shapes_and_skips_garbage` |

### Batch E — small items: skips, warnings, stale config, docs/code mismatch

| Problem | Root cause | Fix | Evidence |
|---|---|---|---|
| `pytest.ini` claimed branch coverage, a 60 s timeout and test env vars that never took effect | `cov_branch`/`cov_source` are not pytest-cov ini options; `pytest-timeout`/`pytest-env` are not declared dependencies — all five keys were unknown-option warnings, silently inert | Keys removed with the reason recorded in the file; branch coverage stays an explicit `--cov-branch` freeze decision (§5), not a silent config flip; test env defaults live in `tests/conftest.py`; per-test hang guards are explicit where needed | config diff + full-suite green; §5 method note |
| Blanket `DeprecationWarning` ignore hid test-side `utcnow`/`get_event_loop` deprecations; "coroutine was never awaited" ignore hid real async bugs | Warning filters broader than the known pending items | Test-side deprecations fixed (aware datetimes, no `get_event_loop`, session `event_loop` fixture override removed); filters narrowed to the two known pending items by message (pydantic class-based `Config`, `pythonjsonlogger` module move) so NEW deprecations surface | modified test files + conftest; full-suite green |
| Three fpdf-absence proofs skipped whenever fpdf2 was installed (i.e. always, it is a declared dep) — permanent skips proving nothing | `skipif` gated on real absence | Absence simulated in-probe (meta-path blocker); proofs run unconditionally (skips 17 → 13, §2) | `test_phase35_w5_pollution_proof.py`, `test_phase36_w3_pollution.py` |
| Docs/README counts and defaults drifted from code (stale Phase 44 counts in README, 720p described as the streaming default, tier-less capture docs) | Numbers duplicated in prose | README points at the inventory/ledger instead of duplicating counts; OBSERVER_SETUP/VISION/STREAMING rewritten for tiers, calibration file and the 1080p default; `.env.example` documents every Phase 46 knob | docs diff; inventory guard green |

### Batch F — cross-batch integration seams
(`test_phase46_integration.py`, 16 tests)

| Problem | Root cause | Fix | Evidence |
|---|---|---|---|
| Video API schemas silently dropped the new tier fields | Response models predated tiers | `SlotFeedStatus`/status/on-air responses carry tier fields through | `test_slot_feed_status_keeps_tier_fields`, `test_video_status_and_on_air_keep_tier_fields` |
| MJPEG program feed fps did not follow the slot's tier (and unbounded `?fps=` was a CPU/DoS surface) | Fixed fps in the MJPEG path | MJPEG follows tier fps (program 60 / analysis 15); `?fps=` may only lower it; pacing always yields even when encode overruns (QA) | `test_mjpeg_fps_follows_program_tier_analysis_capped`, `test_mjpeg_pacing_always_yields_even_when_encode_overruns` |
| Vision runtime did not forward scrcpy tier knobs | Runtime built its stream config without tier fields | Runtime stream config carries the analysis-tier knobs | `test_runtime_stream_config_carries_analysis_tier_knobs` |
| `pytesseract` imported in the live vision path but undeclared — a clean install silently fell back to digit templates; `fakeredis` undeclared, hidden as a permanent skip | Missing dependency declarations | Both declared (`pytesseract` main, `fakeredis` dev) and present in `poetry.lock`; tesseract binary installed in backend Dockerfiles; RapidOCR deliberately NOT declared yet (§6) | `test_pyproject_declares_pytesseract_and_fakeredis`, `test_poetry_lock_contains_declared_pytesseract_and_fakeredis` |
| `datetime.utcnow` anywhere in `backend/app` | Leftover naive defaults outside Batch D scope | Whole-tree proof: none left, defaults aware | `test_no_datetime_utcnow_in_app_and_defaults_are_aware` |
| Streaming default was 720p30 against the 1080p live decision | Compose/entrypoint/docs defaults predated the decision | Default 1080p30 @ 8000k everywhere (compose caps raised to 8 CPUs); 720p is an explicit, documented fallback, never the silent default | `test_streaming_defaults_1080p30_coherent_bitrate`, `test_streamer_entrypoint_and_compose_defaults_1080p30` |
| Root `.dockerignore` files were dead under the root build context (secrets/binaries could enter the context) | `.dockerignore` must sit adjacent to the Dockerfile for these builds | Per-Dockerfile `.dockerignore` files added (backend, backend-dev, frontend, frontend-dev, streamer); dead root ones deleted; COPY paths kept | `test_backend_dockerignore_adjacent_and_keeps_copy_paths` |
| Legacy detectors instantiated PaddleOCR directly (not installed; untruthful if wired) | Detectors bypassed the OCR engine seam | Legacy alive/weapon/zone-timer/knock detectors read via the injected `select_ocr_engine`; zero confidence = UNKNOWN | `test_legacy_detectors_have_no_direct_paddleocr`, `test_legacy_detectors_zero_confidence_is_unknown` |

## 4. QA history — FAIL → fix → re-QA PASS (recorded, not erased)

The independent adversarial QA gate attacked batches A–F and
returned **FAIL**. Its defects were pinned in
`test_phase46_qa.py` (37 tests, each failed before its fix) plus
QA sections inside the Batch B file, fixed, and re-attacked;
re-QA returned **PASS**, including a further round attacking the
QA fixes themselves ("RE-QA: holes found attacking the QA
fixes"). The FAIL round found, among others:

- **Batch A:** explicit scrcpy params could disagree with the
  reported `effective_tier` (now clamped to it); a frame-grabber
  orphan open (stop during a blocking open) could install a
  stale old-tier handle the next start silently reused; start
  did not clear the stale frame buffer; unknown tier values
  silently coerced to analysis (now raise; a bad stored value
  falls back loudly); invalid capture env values fell back
  silently (now warned).
- **Batch B:** calibration parse could crash on a dict-shaped
  point (now dropped, valid kept); the dead-player guard accepted
  stale ALIVE state (now freshness-checked), then — re-QA —
  future/NaN timestamps and unbound state (now refused), and
  source/slot mismatch (binding is exact, not approximate); ADB
  route could tap on an unproven device grid (now refuses, §3B);
  socket cancellation must drop the control connection.
- **Batch C:** malformed RapidOCR results could crash or invent
  (now degrade to None).
- **Batch D:** ingest idempotency conflict (§3D), event-bus
  dead-letter cap drops uncounted (now counted explicit drops),
  director rollback dishonesty, service-cache copy breaking ORM
  identity, registry same-path replaced file not reloading.
- **Batch F:** the HTTP detail-scrub guard was sneakable (now
  rejects sneaks, incl. container-wrapped and structured-field
  shapes); MJPEG pacing could starve the event loop when encode
  overran (now always yields); MJPEG DoS/CPU bounds.

Non-blocking QA residuals are listed in §6, not hidden.

## 5. Coverage — measured numbers only

Fresh full-suite coverage at freeze, measured **the same way as
Phase 45** for comparability: pytest-cov present in the venv,
`--cov=app --cov-branch` with branch mode explicit on the
command line. Note the Batch E config change: `pytest.ini`'s
`cov_branch = true` key was removed because pytest-cov never
registered it — branch coverage was therefore never on via
config, in Phase 45 or now; both freezes measured it via the
explicit flag, so the numbers below are directly comparable.
Enabling `--cov-branch` in `addopts` (which would lower the
default-run number and interact with the `--cov-fail-under=60`
ratchet) remains a freeze/gate decision, not a silent config
fix.

| Measure | Phase 46 freeze | Phase 45 freeze |
|---|---|---|
| Combined (line+branch) | **67.91%** (47,648 / 70,164) | 66.87% (45,730 / 68,388) |
| Line | **71.61%** (39,585 / 55,282) | 70.68% (38,134 / 53,952) |
| Branch | **54.18%** (8,063 / 14,882) | 52.62% (7,596 / 14,436) |

Denominators grew with the code (+1,330 statements, +446
branches vs the Phase 45 run), so the gains are not denominator
shrinkage: +1,451 covered lines and +467 covered branches,
driven by the 186 new tests. Branch coverage at 54.18% remains
the honest weak spot; the Phase 41 target of 70 is met on line
coverage only, not combined. No coverage claim beyond the table
is made.

## 6. Residuals (known, owned, not hidden)

**Live-hardware residuals — code-complete, proof pending a real
rig/scrim:**

- scrcpy control-channel player switching is proven against a
  fake transport recording exact wire bytes, never against a
  real phone: tap latency, coordinate rescaling, socket
  behaviour and the dead-player guard on a live feed are
  unproven until the 1-phone bench/scrim.
- `device_points` / `device_resolutions` calibration values do
  not exist yet — they must be measured per phone on the real
  rig (`adb shell wm size` + tap-test each roster point,
  `docs/OBSERVER_SETUP.md` §4b). Until then the pilot honestly
  refuses uncalibrated taps instead of guessing.
- 1080p re-measurement pending: killfeed recall (43/63 @0.25 at
  360p), OCR accuracy and detector thresholds are not yet
  measured on real 1080p frames (720p fallback likewise);
  resolution-relative thresholds remove the known scaling root
  cause but are not a substitute for labelled-frame measurement.
- Docker build still never executed end-to-end (Dockerfiles,
  per-Dockerfile `.dockerignore`, compose and the tesseract-ocr
  apt install were read/corrected/pinned by tests, not built).
- MJPEG program-feed CPU at tier fps (60) on the real rig is
  unmeasured; pacing/yield behaviour is unit-proven only.
- RapidOCR is deliberately not pinned/declared: the current
  rapidocr 3.x onnxruntime floor vs the exact
  `onnxruntime==1.20.1` pin, its bundled model files, and its
  accuracy vs Tesseract on labelled frames (A/B) are all
  unverified. Pinning blind could break the `ml` extra resolve;
  add it (optional, in `ml`) only after that measurement. Until
  then the engine lazy-imports and falls back honestly.
- Ruff rule set is pinned (`E9,F,B`) but ruff was **not executed**
  in the test venv (not installed there); "ruff clean" is not
  claimed. The unused-import guard test covers part of F in the
  meantime (and caught the one freeze failure, §2).

**Owner/contract decisions, not fixed in Phase 46** (carried
from Phase 45, unchanged): auth scope decisions in `main.py`
WebSocket handling and the video router (which roles may open
which live surfaces is a product decision, not a bug fix); the
production data-wiring gap — several endpoints remain
DEMO_MODE-gated because no real producer feeds them yet, so with
DEMO_MODE off (the default) they honestly return empty/no-data
rather than fabricated rows; dormant delete candidates
(`live_production_integration.py`, deprecated `production/` OBS
stack, `exceptions.py` / `db/base_repository.py`
adoption-or-delete, 35 dormant agent classes) — labelled, not
deleted, pending the owner's call.

**Non-blocking QA residuals** (from the §4 gate, accepted as
known limits, not silently dropped): calibration/HP thresholds
still need labelled-frame calibration at 1080p; director-learning
labeler starvation until scrims produce labelled decisions;
torch-dependent ML paths pinned by unit tests around the logic,
not by a training run (no GPU in this VM, zero-spend); no RTMP
push or Chromium capture proven; spectator delay unpublished and
unmeasured; BGMI "unauthorized programs" ban risk stands —
dedicated observer accounts + written organiser permission
before any live use.

**User-only items** (§7 #5/#6): rotate the 5 exposed
credentials and purge history only with the user's explicit
approval; 84 PNG icons + 4 workflows absent from remote.

## 7. DoD 7 — restated honestly (no fake closure)

Unchanged by Phase 46. #4/#7 met in code; #1/#2/#3 await live
proof (practice scrim / 1080p / real feed — "complete" awaits a
passing scrim); #5/#6 user-only (rotate the 5 exposed
credentials and purge history only with the user's explicit
approval; 84 PNG icons + 4 workflows absent from remote).
Phase 46 removed the known root causes that would have made the
scrim fail silently — a capped program feed, guessed taps, wrong
names, inert config — it is not a substitute for the scrim.
**The project is not complete.**

## 8. Verification notes

- Inventory guard + one-liner census pins pass at freeze with
  the re-measured constants (§1–§2); full-suite, coverage, and
  tsc results in §2/§5.
- QA verdicts: batches A–F → independent QA **FAIL** → fixes →
  re-QA **PASS** (including attacking the QA fixes); the FAIL
  round is recorded in §4, not erased.
- Freeze-worker limits, stated plainly: per-batch worker/QA
  prose reports were not on disk for the freeze worker, so §3's
  table is reconstructed from the diff, the 6 new test files
  (their headers state the root causes), and the handed-over QA
  verdicts — file/test counts are measured, bug-class summaries
  are from the regression tests themselves, and no worker claim
  beyond those was relied on.
- Nothing committed or pushed; no `git stash`; new files staged
  with `git add` only for the inventory count. Zero API spend,
  spectator mode only, no secret values reproduced.
