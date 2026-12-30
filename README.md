# AEGIS AI — Autonomous Esports Operating System

Broadcast-production system for BGMI esports, built **spectator-mode
only**: everything is derived from spectator screen capture (killfeed
OCR/icon matching, HUD reading, observer feeds) — there is no game
API/telemetry feed, and none is assumed. AI does the technical work
(fight detection, camera switching suggestions, graphics data,
replays); humans keep the emotion (casters, director's final call,
spotter backup).

## Status — honest, not "complete"

The code base is large and the backend test suite is green
(current counts live in `docs/PROJECT_INVENTORY.md` and the latest
`docs/PHASE*_FINAL_LEDGER.md` — they are not duplicated here, so this
file cannot go stale against them), and the killfeed entry model
(RF-DETR, single class `killfeed_entry`) is integrated behind
`VISION_MODEL_PATH` (see `docs/VISION_MODEL.md`). It is **not yet
proven live**: no practice scrim with real phone feeds has been run,
1080p vision re-measurement is pending (720p is fallback only), and
no real RTMP push has been demonstrated from the dev environment. Do not read this README
as a claim that a live show has been produced end-to-end.

## Layout

- `backend/` — FastAPI application (REST + WebSocket `/ws/live`),
  vision pipeline, director/observer services. Poetry-managed
  (`backend/pyproject.toml`, Python ≥3.11,<3.12).
- `frontend/` — Next.js dashboard + director panel; OBS overlay
  pages are routes inside it (`frontend/app/overlays/...`). The
  top-level `overlays/` directory is empty — it is not a second app;
  there is nothing to install or run in it.
- `docs/` — design/ledger documentation. Start with
  `docs/STREAMING.md` §0 (supported streaming topology),
  `docs/PROJECT_INVENTORY.md` (code-verified counts),
  `docs/SPECTATOR_COVERAGE.md` (what spectator mode can/can't see),
  and the latest `docs/PHASE*_FINAL_LEDGER.md`.

## Run (local dev)

Backend:

```bash
cd backend
poetry install
poetry run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Frontend:

```bash
cd frontend
npm ci
npm run dev   # http://localhost:3000
```

Or the whole dev stack (postgres, redis, backend, frontend) via
`make up` — that needs `backend/.env.development` to exist (copy
`backend/.env.example` and fill it in) and Docker; see
`infrastructure/docker/docker-compose.dev.yml`.

## Honesty defaults you will hit immediately

- **No live feed, no fake data.** By default (`DEMO_MODE` off) the
  match simulator does not run and endpoints report that no live
  feed is connected instead of inventing events. Set `DEMO_MODE=1`
  only for demo/simulator data, which is labelled as demo in
  payloads.
- **Vision model is opt-in.** Without `VISION_MODEL_PATH` pointing
  at a real `.onnx`, killfeed detection is heuristic OCR only —
  a supported configuration, reported as `"mode": "heuristic"`.
- **Secrets stay out of the repo.** Configuration comes from the
  environment (see `backend/.env.example`); never commit a real
  `.env`, stream key, or model binary.
