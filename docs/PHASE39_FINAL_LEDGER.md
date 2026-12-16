# Phase 39 Final Ledger — Inventory Remeasurement + N-5 Closure Record

**Base:** local HEAD `18b6d70` (Phase 38 commit, QA PASS-WITH-NOTES) =
remote `be02313b`.
**Date:** 2026-12-08. **Pattern:** coordinator + specialist worker
(remeasurement + inventory update) + independent QA (sign-off gates
completion).
**Source:** Dec 8 2026 full-suite run, log
`~/workspace/goals/aegis-ai-industry-ready-build/hidden_files/n5-investigation/full-suite-2026-12-08.log`
(lines 1024–1045; baseline **41 failed / 2634 passed / 9 skipped**,
collected 2683), and the N-5 investigation findings
`~/workspace/goals/aegis-ai-industry-ready-build/hidden_files/n5-investigation/n5-findings-2026-12-08.md`.
**Scope:** (1) full remeasurement of `docs/PROJECT_INVENTORY.md` at HEAD
`18b6d70` + guard-test green; (2) N-5 CLOSED as explained (record only, no
code fix); (3) leaked `.mp4` files in `/tmp` recorded as a Low backlog item,
NOT fixed here.
**Not in scope:** H-1 (user-only secrets), H-3/H-4 (dormant-agent honesty),
DoD 1–6 user/live-proof items, PNG/workflows, Kaggle `best.onnx`, scrim date,
any code change, any test edit.

## 0. Verdict

- Inventory re-measured at HEAD `18b6d70` with the methods in the inventory's
  own "How verified" column; the same extraction method reproduces the Phase 38
  baseline exactly at `8f3d33a` (129,085 LOC), so the deltas below are real,
  not method drift.
- **Changed headline counts (3):** backend LOC **129,085 → 129,522** (+437 —
  exactly Phase 38's own diff: 523 added / 86 deleted across 6 files);
  backend tests **2639 → 2683 collected** (+44 — exactly the Phase 38 new
  tests: W1 15 + W3 20 + W4 9); docs **50 → 52 top-level tracked** (+1
  `PHASE38_FINAL_LEDGER.md` at the Phase 38 commit, +1 this ledger).
  All other headline counts verified **unchanged**.
- Guard test `TestL10DocsReissue::test_inventory_counts_match_remeasurement`
  was 1 FAILED in the Dec 8 full-suite run (`assert '51 top-level tracked' in
  inventory`); full `TestL10DocsReissue` class **6/6 pass** after this
  remeasurement (§1). **No test file edited.**
- **N-5 CLOSED as explained** (§2): environmental /tmp tmpfs exhaustion
  pre-fix, fixed by the Phase 37 W3 teardown unlink (commit `8f3d33a`), holding
  across 3 consecutive full-suite runs at 0 occurrences including a fresh
  post-reboot window. No code fix needed; none made.
- **Leaked `.mp4` files in /tmp recorded as a Low backlog item** (§3), NOT
  fixed here.

## 1. Inventory remeasurement — old vs new (HEAD `18b6d70`)

Every number below was re-measured at HEAD `18b6d70` with the method the
inventory's "How verified" column states. "Unchanged" means the re-measured
value equals the Phase 38 value exactly.

| Metric | Phase 38 (HEAD `8f3d33a`) | Phase 39 (HEAD `18b6d70`) | Delta / evidence |
|---|---|---|---|
| Backend Python files (`backend/app/`) | 461 | **461** | Unchanged. `git ls-tree -r --name-only HEAD -- backend/app` filtered to `*.py`. |
| Backend LOC (`backend/app/**/*.py`) | 129,085 | **129,522** | **+437.** `git archive HEAD backend/app` extracted + `wc -l` over `*.py`. Same method at `8f3d33a` reproduces 129,085 exactly. Delta = Phase 38's own diff: 523 added / 86 deleted across 6 files (`event_bus.py`, `main.py`, `async_utils.py`, `base_agent.py`, `clip_detector.py`, `multi_feed_monitor.py`). |
| Frontend TS/TSX LOC (app+components+lib) | ~31,437 | **31,437** | Unchanged. `wc -l` over `frontend/{app,components,lib}/**/*.{ts,tsx}` — exact same total, so the `~` is now confirmed exact. |
| API endpoints | **212** (210 HTTP + 2 WS) | **212** (210 HTTP + 2 WS) | Unchanged. Grep gives 213 `@router`/`@app` method decorators; the 213th is the same known false positive — `@app.get("/items")` inside the `get_db()` docstring in `backend/app/db/base.py:643`. WS decorators counted separately: 2; HTTP method decorators: 211. |
| Agent classes (BaseAgent subclasses) | **41** in 9 families | **41** in 9 families | Unchanged. `grep -rhE 'class [A-Za-z0-9_]+\(BaseAgent\)'` — 41 unique class names, same set as §2. |
| DB tables | **34** (30 `__tablename__` + 4 auto-named) | **34** (30 + 4) | Unchanged. 30 unique `__tablename__` values grepped across `backend/app`; the 4 auto-named model classes (User, ApiKey, AuditLog, RevokedApiKey) unchanged. |
| Alembic migrations | **15 files** (001, 005–018) | **15 files** (001, 005–018) | Unchanged. `ls backend/alembic/versions/` — same 15 migration files; no new migration in Phase 38. |
| Vision detectors on disk / wired | 16 modules; **10 wired live** | 16 modules; **10 wired live** | Unchanged. 18 `.py` files in `vision/detectors/` including `__init__.py` and `base_detector.py` (base class, not a detector) = 16 detector modules; `git diff 8f3d33a HEAD -- backend/app/vision/detectors/` is empty. Wired imports in `runtime.py` still the same 10 (KillFeedDetector, 3 HUD readers, HPBarDetector, UtilityDetector, MinimapReader, ZoneDetector, HealingDetector, LootDetector). |
| Frontend page routes | **34** | **34** | Unchanged. `find frontend/app -name page.tsx` = 34. |
| Frontend component files | 55 | **55** | Unchanged. `find frontend/components -name '*.tsx'` = 55. |
| Graphics templates | **16 registered + 9 animated**; templates/ 20 files (16 + 4 helpers); 35 files under `components/graphics/` | **16 registered + 9 animated**; templates/ 20 files (16 + 4 helpers); 35 files | Unchanged. Registry `id: '…'` matches = 16; `templates/` = 20 files, 4 `_`-helpers; `animated/*.tsx` = 9; `find components/graphics -type f` = 35. Frontend `lib/` = 18 files, unchanged. |
| Backend tests | **2639 collected** | **2683 collected** | **+44.** `PYTHONPATH=$HOME/.local/lib/python3.12/site-packages python3 -m pytest tests --collect-only -q -o addopts='' --ignore=tests/unit/test_dossier_pdf.py` from `backend/` — "2683 tests collected in 5.68s", 0 collection errors. 2639 + 44 Phase 38 tests (W1 15 + W3 20 + W4 9) = 2683 exact. Consistent with the Dec 8 full-suite outcome total (2684 outcomes = 2683 collected + 1 fakeredis module skip). |
| Docs | 50 top-level tracked `docs/*.md` | **52 top-level tracked** | **+2.** `git ls-files ":(glob)docs/*.md"` = 51 before this ledger was staged (50 + `PHASE38_FINAL_LEDGER.md`), **52 after `git add docs/PHASE39_FINAL_LEDGER.md`** — the ordering trap from Phase 37/38: the inventory was written only after the ledger was staged, so the count matches the final committed state. |
| Piper voices installed | 2 (Hindi `hi_IN-pratham-medium`, English `en_US-amy-medium`) | **2** | Unchanged. `.local-voices/` holds the same 2 voice pairs (`.onnx` + `.onnx.json`). |
| Commentary modes | 5 | **5** | Unchanged. `CommentaryMode` enum members: HINDI_MAIN, ENGLISH_MAIN, BILINGUAL_BLEND, SILENT, HUMAN_ASSIST. |
| Feed event types (NormalizedEvent) | 17 | **17** | Unchanged. AST count of `FeedEventType` members in `feed_adapter/schemas.py` = 17. |
| Anti-cheat checks registered | 14 (**3 live**, 11 disabled-with-reason) | **14** (**3 live**, 11 disabled) | Unchanged. AST count: `LIVE_CHECKS` = 3, `DISABLED_CHECKS` = 11 in `services/vision_intelligence/anti_cheat.py`. |
| Training notebooks | 5 | **5** | Unchanged. `ls notebooks/` — 5 `.ipynb` (RF-DETR-nano, YOLO26-nano, 2 "best" variants, Qwen3-VL director) + README.md + upload script. |

- `docs/PROJECT_INVENTORY.md` updated: headline table re-measured rows +
  "Phase 39 recount (2026-12-08, HEAD `18b6d70`)" header note; §9 tests line
  (2683, Phase 39) and docs line (52, with `PHASE38_FINAL_LEDGER` and
  `PHASE39_FINAL_LEDGER` added to the named list). Per-section snapshots
  (§1/§5/§7/§9) otherwise kept — no other section line was individually
  re-measured.
- **Guard test:** `backend/tests/unit/test_phase36_w5_low_backlog.py::TestL10DocsReissue`
  — **6/6 pass** (same pytest invocation as the Dec 8 run). Before: the
  inventory-guard test FAILED in the Dec 8 full-suite run; after: green.
  **No test file edited.** The guard test does not assert headline LOC /
  tests / endpoints numbers (known gap, QA D-4 from Phase 38 — still open,
  not a Phase 39 fix).
- **Residuals:** per-module endpoint table in §1 still sums to the 2026-10-20
  snapshot (169), stated in the doc; fpdf uninstalled so dossier-PDF tests
  are uncollectable here (pre-existing env limit, same handling as the gate).

## 2. N-5 CLOSED as explained (record only — no code fix)

N-5 was the moving band of 122–129 SQLite disk I/O setup errors seen in
pre-Phase-37 full-suite runs. The Dec 8 investigation
(`n5-findings-2026-12-08.md`) establishes the mechanism with measured
evidence; this ledger records the closure. **The historical verification
report's record of N-5 is NOT rewritten** — the closure lives here and in
the findings note.

- **Mechanism (established):** pre-fix, every test left a ~370 KB
  `isolated.db` in `/tmp` (a 512 MB tmpfs). The conftest itself records the
  measurement: **1,320 files / 489 MB before the unlink existed** — 95% of
  the tmpfs. Once `/tmp` filled, the next test's `create_all` on a fresh
  `isolated.db` failed with a SQLite disk I/O error at fixture setup. This
  explains every recorded property: moving bands (the fill point shifts with
  test order/timing), pass-standalone (empty `/tmp` never fills), post-reboot
  (fresh empty tmpfs fills during the run).
- **Fix (already landed, Phase 37 W3):** the teardown unlink in
  `backend/tests/conftest.py` (`db_path.unlink()` after each test), commit
  `8f3d33a` (2026-11-04). Post-fix, live `/tmp` usage stays ~1 DB file.
- **Proof (3 consecutive full-suite runs at 0 occurrences):** verifier
  Nov 4 (0), Phase 38 QA (0), Dec 8 run (0) — the Dec 8 run in a fresh
  post-reboot window (VM up 10 min at run start, the exact condition of the
  QA3b runs). Dec 8 log markers all zero: "disk I/O error" 0,
  "OperationalError" 0, "unable to open database file" 0, "ERROR at setup" 0,
  pytest setup ERRORs 0. **0 `isolated.db` files remain** after the run;
  /tmp peak **41 MB (8%)** during the suite.
- **One link not pinned by the records:** whether the two QA3b runs predated
  `8f3d33a` — that ordering is not proven from the drafts. It does not block
  closure: the mechanism evidence (measured 489 MB accumulation + 3
  consecutive post-fix runs at 0, including a post-reboot window) is strong
  enough to close the mechanism question. No strace / retry-on-IOERR needed.
- **Status: N-5 CLOSED as explained.** No code change in this phase for N-5.

## 3. Leaked `.mp4` files in /tmp — Low backlog item (NOT fixed here)

- **Observation (from the Dec 8 run):** the 41 MB /tmp peak is leaked `.mp4`
  files from broadcast/highlight tests writing recordings into `tmp_path`
  without cleanup (e.g. `test_unknown_epoch_window_fail0/recordings/m.mp4`).
  pytest keeps 3 runs' basetemp dirs, so worst case ≈ **123 MB** — still far
  from the 512 MB tmpfs. Not a threat at current scale.
- **Disposition:** recorded as a **Low backlog item** — cleanup by the owning
  tests is optional hygiene, not a fix for N-5. NOT fixed in Phase 39 (no
  test touched, no behaviour changed). If the suite grows or basetemp
  retention changes, re-measure before treating it as a threat.

## 4. Files changed (total)

2 files, both docs; no code, no tests touched; no commit by this worker
(coordinator commits after QA):

- Modified: `docs/PROJECT_INVENTORY.md` (headline table re-measured at HEAD
  `18b6d70` + Phase 39 recount note + §9 tests/docs lines)
- New: `docs/PHASE39_FINAL_LEDGER.md` (this file)

## 5. Backlog — what remains open (with reasons)

1. **QA D-4 (Phase 38, carried):** strengthen
   `test_inventory_counts_match_remeasurement` to assert headline LOC
   (129,522), tests (2683), endpoints (212) — later phase, not Phase 39.
2. **Leaked `.mp4` in /tmp (§3):** Low backlog item; optional test-cleanup
   hygiene, not a threat at ~41 MB/run vs 512 MB tmpfs.
3. **40 pre-existing/env failures from the Dec 8 run** (19 OBS integration,
   6 commentary agent, 4 observer agent, 4 highlight e2e, 2 minimap,
   2 broadcast-pipeline e2e, 1 player tracker, 1 team agent, 1 full-match-flow,
   1 inventory guard — the last now fixed by §1) — not Phase 39's to fix
   wholesale.
4. **Out of scope, untouched:** H-1 (user-only secrets), H-3/H-4
   (dormant-agent honesty, docs-only follow-up), DoD 1–6 user/live-proof
   items, PNG/workflows, Kaggle `best.onnx`, scrim date.
