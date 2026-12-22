# ⚠️ tests/e2e — SCRIPTED DEMOS, PLUS ONE REAL PATH (Phase 42)

**With one Phase 42 exception, nothing in this directory verifies the
production pipeline.** Each demo file is a *scripted demo*: it wires mocks
and in-memory components together, feeds them events it invents itself, and
(where it asserts at all) asserts on the test's own scripted state. A green
run of a demo means "the demo script ran", never "the real
broadcast/match/highlight pipeline works". Do not cite the demo files as
e2e coverage — see `docs/FULL_PROJECT_INSPECTION.md` §5
("All 3 e2e files are scripted theater").

The exception is `test_phase42_spectator_to_broadcast.py`: one real path
(spectator frames → multi-feed monitor → killfeed heuristic → vision
adapter → event bus → vision intelligence/FightDetector → LiveDirector →
DirectorService broadcast payload) with assertions on actual payloads. Its
docstring lists exactly which external boundaries are stubbed (OCR engine,
Redis transport, frame capture, HP-reader output, clock, and injected
configuration seams) and the honest
gap it pins (killfeed team attribution is Unknown, so the director switch
comes from corroborating HUD signals, not the killfeed line alone). It is
still not live proof: no phone capture, no real OCR, no scrim.

Per file:

- `test_broadcast_pipeline.py` — The director "decision" under test is a
  dict literal invented inside the test itself (the code comment admits:
  "In production, this is handled by the actual agent"). OBS and the
  overlay server are mocks; only the mock-backed `SceneManager`'s scene
  bookkeeping is asserted. The dormant `app.broadcast` / `app.overlays`
  packages it exercises have zero production callers (inspection H8).
- `test_full_match_flow.py` — Phases 2–6 contain **zero assertions**; each
  phase builds a fresh `EventBus`/`AgentOrchestrator` state, so no state
  flows between phases and the "complete match flow" is fictional. Only
  phase 1 (orchestrator initialisation) and phase 7 (points/leaderboard/
  report arithmetic on hand-fed results) assert anything.
- `test_highlight_generation.py` —
  `test_detect_all_highlight_types` warns instead of failing when a
  detection is missed, and `test_content_publishing_pipeline` has **zero
  assertions** (it only prints; `ContentPublisher` never publishes anywhere
  — inspection §5). The agents it drives are dormant in production (H5).

Beyond that one Phase 42 path, real verification lives in the
unit/integration suites for Phases 23–29 (measured vision harnesses,
LiveDirector, replay contract, 16-feed monitor). The inspection's
prioritized fix list (§8, item 12) asked for e2e rebuilt around one real
pipeline path; `test_phase42_spectator_to_broadcast.py` is that first
path, with its stubbed boundaries and pinned attribution gap documented
in its docstring. The three demo files above remain scripted theater and
still must not be cited as e2e coverage; extending the real path (real
OCR, capture, Redis, live scrim) remains open live-proof work, not
something this directory claims.
