# GAME_FEED.md — Game feed adapters (Phase 10)

How game data gets into AEGIS AI, and — honestly — what works today
versus what needs a real feed.

## The honest state of things

- **BGMI has no public observer API.** Krafton does not publish a live
  match-data API for Battlegrounds Mobile India. Any design that pretends
  otherwise is fiction.
- **The replay system is EVENT replay, not video.** AEGIS re-renders
  structured broadcast events (kills, knocks, fight windows). There is no
  video DVR; `replay.play` re-emits events over the WS fan-out, it never
  carries video frames (`Clip.is_video` is always `false` by design).
- **The vision pipeline is the real producer.** Observer-phone spectator
  capture + detectors (killfeed OCR/model, HUD readers) emit normalized
  events today (Phases 14/21/24); the replay buffer and highlight
  detector consume them. What is NOT proven yet is a live practice
  scrim with real phone feeds — see `docs/OBSERVER_SETUP.md`.

## The contract: NormalizedEvent

Every feed source speaks one schema —
`backend/app/services/feed_adapter/schemas.py::NormalizedEvent`:

```jsonc
{
  "event_id": "uuid (auto if omitted)",
  "event_type": "kill | knock | team_wipe | zone_update | match_start | match_end | standings_update | commentary | alive_count | team_status | hp_update | utility | position_update | healing | loot | airdrop_spotted | flare_used (17 types, FeedEventType)",
  "ts": 1729250000.0,          // epoch seconds, in-game time
  "match_id": "match-123",     // optional
  "player": "NinjaBoy",        // actor (killer)
  "team": "Team Soul",
  "victim": "Taurus",
  "victim_team": "Team XSpark",
  "weapon": "M416",
  "payload": { "damage": 412 } // anything else the source knows
}
```

Feed types map to bus event types (`kill` → `kill_event`, `knock` →
`knock_event`, …) so replay, highlights, and the kill feed consume them
identically no matter the source. Auth: `POST /api/v1/feed/ingest`
requires an operator-or-admin token (same `require_operator` gate as all
broadcast writes). Status: `GET /api/v1/feed/status` shows which adapter
is active.

## Real options for a REAL feed (in order of practicality)

1. **Observer-slot relay (recommended).** A tournament organizer (or the
   user, in a scrim) runs BGMI on an observer slot and a small relay
   process watches that client's match feed / screen state and POSTs
   `NormalizedEvent`s to `POST /api/v1/feed/ingest` with an operator API
   key. AEGIS does the rest — replay, highlights, director, overlays.
   This is how real esports productions ingest game data: the game
   client is the sensor, your relay is the adapter.
2. **Manual operator entry.** An operator in the control room logs kills
   via `POST /api/v1/feed/ingest` (or a future operator console page).
   Low-tech, works for scrims, scales badly — but it's real data, not a
   simulation.
3. **CV pipeline (built).** The vision pipeline reading observer-phone
   spectator screens (killfeed OCR + trained model, HUD/minimap readers)
   emits normalized events through this same contract — spectator
   capture only, no game API. Live-scrim proof is still pending.

## What works WITHOUT a real feed (today)

- **Simulator adapter** (`simulator.py`) — OFF by default. It runs only
  with `DEMO_MODE=1`, and its payloads are labelled demo. With DEMO_MODE
  off and no live feed connected, endpoints report that honestly
  instead of inventing events.
- Everything downstream is source-agnostic: swap the adapter, keep the
  consumers.

## Implementing a new adapter

```python
from app.services.feed_adapter import BaseFeedAdapter

class ObserverRelayAdapter(BaseFeedAdapter):
    adapter_id = "observer_relay"
    name = "Tournament observer relay"

    async def connect(self): ...      # open socket/file/watch
    async def disconnect(self): ...   # close cleanly
    # ingest(event) is inherited: validates + publishes to the event bus.

# then: feed_service.register(ObserverRelayAdapter(bus))
#       feed_service.set_active("observer_relay")
```

Keep adapter code free of credentials: stream keys, API tokens, and
relay endpoints live in env vars / the secure vault, never in source.
