# backend/tests/e2e/test_phase42_spectator_to_broadcast.py
"""Phase 42 (B6) — ONE spectator-to-broadcast path, real components.

Unlike the scripted demos in this directory (see README.md), this test
drives the production chain end to end and asserts on the actual
payloads each stage emits:

    spectator frames (slot 2, rendered in-memory, 1280x720)
      -> MultiFeedMonitorService.sample_feed_once
           (real 2-of-3 KillfeedVoter, cross-feed gate, slot stamp)
      -> KillFeedDetector legacy heuristic path
           (real region crop, structure gate, Otsu preprocess,
            parse_text action-word parsing, _entry_to_event)
      -> VisionFeedAdapter.ingest (real NormalizedEvent -> bus payload)
      -> EventBus (real publish/subscribe/dispatch/alias resolution)
      -> VisionIntelligenceService + FightDetector
           (real slot attribution, HP-velocity/down-count signals,
            fight promotion -> fight.detected)
      -> LiveDirector (real scoring, margin grammar, decision log)
      -> DirectorService (real state + broadcast listener payload:
           scene / active_camera / overlays / graphics templates /
           PVW preview — the payload the broadcast output consumes)

STUBBED BOUNDARIES (exactly these, nothing else):

  1. OCR engine. ``pytesseract``/the tesseract binary are NOT installed
     in the test venv (verified: ``import pytesseract`` fails), and the
     RF-DETR model file must not be a test dependency, so the layout
     parser is disabled (``layout_parse=False``) and only
     ``KillFeedDetector._ocr_lines`` + ``ocr_available`` are replaced.
     The stub returns the rendered line ONLY when the real
     preprocessed crop actually contains text-stroke pixels, so the
     crop/structure-gate/preprocess plumbing is still exercised: a
     blank frame never reaches OCR (negative control below). This
     test therefore does NOT prove OCR accuracy — that stays with the
     Phase 14/23 suites and the scrim.
  2. Redis transport of the EventBus (AsyncMock xadd/publish), the
     same pattern as tests/unit/test_live_director.py. Dispatch is
     the real in-process code; no Redis server exists in the test env.
  3. Frame capture: frames are rendered in-memory (PIL) and handed to
     the monitor through the production ``frame_provider`` callable
     seam. No phone/ADB/RTMP capture is proven. (The repo's
     tests/fixtures/sample_frames/*.png are 0-byte placeholders, so
     there is no usable frame asset to reuse; nothing binary is added.)
  4. HP-bar reader output: the two ``hp_update`` payloads are injected
     directly on the bus, bypassing the feed adapter, because the
     primary-feed HP detector is not part of the monitor bundle. This
     is NOT exactly the production shape: ``slot_label`` is set to the
     player_id (production carries the detector's player_name),
     ``hp`` duplicates ``hp_pct``, an extra ``timestamp`` field is
     added, the production ``armor``/``armor_type``/``boost``/
     ``confidence``/``confidence_basis`` fields are omitted, and
     ``previous_hp_pct=100`` assumes a full-HP baseline sighting the
     test never renders. What IS faithful is every field
     VisionIntelligence actually consumes — ``observer_slot``,
     ``player_id``, ``hp_pct``, ``previous_hp_pct``, ``is_knocked``,
     ``was_knocked`` (plus ``slot_label`` presence) — so attribution,
     HP-velocity and down-count behaviour downstream are real.
  5. Clock: a fake clock drives monitor/LiveDirector/VI for
     determinism. (FightDetector still stamps fight_id/intensity
     duration from wall time internally; assertions avoid the exact
     id and the intensity value is duration-insensitive here.)
  6. Injected configuration seams (production-shaped, but chosen by
     the test, not read from a live match): ``phase_provider`` is a
     lambda pinning ``"mid_game"`` (no phase tracker), the VI
     ``tracker_provider`` returns empty ``TeamTrackers`` (per-team
     tracker agents not exercised), slot->team attribution is a
     ``StaticSlotResolver`` over three hand-mapped slots (no
     observer_slots DB), and the killfeed detector runs with
     ``layout_parse=False`` (legacy heuristic only; the Phase 23
     layout/icon path is not exercised — see boundary 1).

HONEST GAP THIS TEST PINS (not papered over): a vision killfeed event
carries killer/victim NAMES but team=None, so its bus payload has
killerTeam="Unknown" and LiveDirector DROPS it for combat heat
(``dropped_unknown_team``) — no roster/name->team enrichment exists in
production today. The director switch below is therefore caused by
the corroborating spectator HUD signals (HP drops + downs on slot 2)
promoting a real fight, NOT by the killfeed line alone. If team
enrichment lands later, the intermediate assertions here should be
updated to expect heat from the knock itself.

Deterministic, no network, no model file, no binary assets.
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import AsyncMock

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from app.core.event_bus import EventBus, EventPriority
from app.services.director_service import DirectorService
from app.services.feed_adapter.schemas import FeedEventType
from app.services.feed_adapter.vision_adapter import VisionFeedAdapter
from app.services.live_director import LiveDirector
from app.services.vision_intelligence.attribution import (
    StaticSlotResolver,
    TeamAttribution,
)
from app.services.vision_intelligence.service import (
    TeamTrackers,
    VisionIntelligenceService,
)
from app.vision.capture.config import CaptureConfig
from app.vision.capture.frame_grabber import CapturedFrame, FrameSource
from app.vision.detectors.killfeed import KillFeedDetector
from app.vision.multi_feed_monitor import (
    FeedReaderBundle,
    FeedSourceSpec,
    MultiFeedMonitorService,
)

pytestmark = pytest.mark.e2e

W, H = 1280, 720
MATCH_ID = "m-phase42-e2e"
SOURCE_ID = "aegis-observer-slot-02"
KILLFEED_LINE = "BravoOne knocked CharlieOne"

SLOTS = {
    1: TeamAttribution(slot_number=1, team_id="team-a", team_name="Team A"),
    2: TeamAttribution(slot_number=2, team_id="team-b", team_name="Team B"),
    3: TeamAttribution(slot_number=3, team_id="team-c", team_name="Team C"),
}


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _font(size: int = 24):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_frame(text: str | None, frame_id: int) -> CapturedFrame:
    """One synthetic spectator frame. ``text`` is drawn as white glyphs
    on the dark killfeed strip in the real top-left band
    (DEFAULT_KILL_FEED_REGION: x 0-0.34W, y 0.24-0.52H). A corner
    marker varies per frame_id so consecutive frames are 'fresh' to
    the monitor's frozen-feed signature, like a live spectator feed."""
    img = Image.new("RGB", (W, H), (26, 26, 26))
    draw = ImageDraw.Draw(img, "RGBA")
    if text:
        draw.rectangle(
            [0, int(H * 0.24), int(W * 0.34), int(H * 0.52)],
            fill=(0, 0, 0, 140),
        )
        draw.text(
            (12, int(H * 0.24) + 12), text, font=_font(), fill=(255, 255, 255, 255)
        )
    draw.rectangle(
        [W - 12 - frame_id, H - 12, W - 1, H - 1],
        fill=((frame_id * 40) % 255, 0, 0),
    )
    arr = np.asarray(img)[:, :, ::-1].copy()  # RGB -> BGR (detector input)
    return CapturedFrame(
        frame_id=frame_id,
        source_id=SOURCE_ID,
        source_type=FrameSource.ADB_DEVICE,
        image=arr,
        width=W,
        height=H,
    )


class OcrBoundaryDetector(KillFeedDetector):
    """Real KillFeedDetector with ONLY the OCR engine replaced (see
    module docstring, boundary 1). The stub reads the real
    preprocessed crop: it returns its line only when the crop holds a
    plausible fraction of bright text-stroke pixels, so blank/garbage
    plumbing behaviour stays production-shaped."""

    def __init__(self, line: str = KILLFEED_LINE):
        super().__init__(layout_parse=False)
        self.stub_line = line
        self.ocr_calls = 0

    def ocr_available(self) -> bool:  # tesseract binary absent in test env
        return True

    def _ocr_lines(self, image):
        self.ocr_calls += 1
        arr = np.asarray(image)
        bright = float((arr > 128).mean()) if arr.size else 0.0
        if 0.001 < bright < 0.5:
            return [(self.stub_line, 92.0)]
        return []


def _real_bus() -> EventBus:
    """Real EventBus; only the Redis transport is mocked (boundary 2)."""
    bus = EventBus()
    bus._redis = AsyncMock()
    bus._redis.xadd = AsyncMock(return_value="1-0")
    bus._pubsub_redis = AsyncMock()
    bus._pubsub_redis.publish = AsyncMock(return_value=1)
    bus._consumer_redis = AsyncMock()
    bus._running = True
    return bus


class Rig:
    """Monitor + adapter + bus + VI/FightDetector + LiveDirector +
    DirectorService, wired as in app/main.py lifespan (monitor ingest
    = vision adapter ingest; VI and LiveDirector subscribe to the bus;
    DirectorService broadcast goes to a listener, as ConnectionManager
    does in production)."""

    def __init__(self):
        self.clock = FakeClock()
        self.bus = _real_bus()
        resolver = StaticSlotResolver(SLOTS)

        self.director_service = DirectorService()
        self.broadcasts: List[Dict[str, Any]] = []

        async def _listener(message: Dict[str, Any]) -> None:
            self.broadcasts.append(message)

        self.director_service.add_listener(_listener)

        self.live = LiveDirector(
            bus=self.bus,
            director_service=self.director_service,
            slot_resolver=resolver,
            phase_provider=lambda: "mid_game",
            clock=self.clock,
        )
        self.live.start()

        # tracker_provider returns empty TeamTrackers: the per-team
        # tracker agents are not on the director path under test and
        # VI already treats them as optional collaborators.
        self.vi = VisionIntelligenceService(
            bus=self.bus,
            slot_resolver=resolver,
            clock=self.clock,
            tracker_provider=lambda team_id, name: TeamTrackers(),
        )
        self.vi.start()

        self.bus_events: List[tuple] = []

        async def _collect(record) -> None:
            self.bus_events.append(
                (record.event.event_type, dict(record.event.data))
            )

        self.bus.subscribe(
            subscriber_id="phase42_collector",
            callback=_collect,
            event_types=["knock_event", "fight.detected"],
        )

        self.adapter = VisionFeedAdapter(bus=self.bus)
        self.detector = OcrBoundaryDetector()
        self.frame_holder: Dict[str, Any] = {"frame": None}
        config = CaptureConfig(
            backend="none",
            monitor_batch_size=4,
            monitor_vote_window=3,
            monitor_vote_threshold=2,
        )
        self.monitor = MultiFeedMonitorService(
            ingest=self.adapter.ingest,
            config=config,
            match_id=MATCH_ID,
            clock=self.clock,
            detector_factory=lambda slot, sid: FeedReaderBundle(
                killfeed=self.detector
            ),
        )
        self.monitor.add_feed(
            FeedSourceSpec(2, SOURCE_ID, lambda: self.frame_holder["frame"])
        )

    async def sample(self, frame: CapturedFrame):
        self.frame_holder["frame"] = frame
        emitted = await self.monitor.sample_feed_once(SOURCE_ID)
        self.clock.advance(1.0)
        return emitted

    async def publish_hp(self, player_id: str, hp_pct: int, knocked: bool):
        """Inject one hp_update directly on the bus, bypassing the
        feed adapter. Not exactly the production
        vision/runtime.py _extract_hp_events shape — see module
        docstring boundary 4 for the deltas; the fields VI consumes
        are faithful."""
        await self.bus.publish(
            event_type="hp_update",
            data={
                "player_id": player_id,
                "slot_label": player_id,
                "hp": hp_pct,
                "hp_pct": hp_pct,
                "previous_hp_pct": 100,
                "hp_delta_pct": float(hp_pct - 100),
                "is_knocked": knocked,
                "was_knocked": False,
                "detector": "hp_bar_detector",
                "observer_slot": 2,
                "timestamp": self.clock(),
            },
            priority=EventPriority.HIGH,
            source="vision",
            match_id=MATCH_ID,
        )
        self.clock.advance(1.0)


async def test_spectator_frame_to_director_broadcast_payload():
    rig = Rig()
    # Operator has put the director in full_auto (real mode API);
    # team A (slot 1) starts on program.
    await rig.director_service.set_mode("full_auto", updated_by="operator")
    assert rig.director_service.snapshot()["active_camera"] == 1

    # ── 1. Spectator frames -> killfeed detection (2-of-3 vote) ──
    first = await rig.sample(render_frame(KILLFEED_LINE, frame_id=1))
    assert first == []  # one sighting is a flicker, not a fact
    second = await rig.sample(render_frame(KILLFEED_LINE, frame_id=2))
    assert len(second) == 1
    event = second[0]
    assert event.event_type == FeedEventType.KNOCK
    assert event.player == "BravoOne"
    assert event.victim == "CharlieOne"
    assert event.weapon is None  # icons are never guessed
    assert event.source == "vision_killfeed"
    assert event.match_id == MATCH_ID
    assert event.payload["observer_slot"] == 2
    assert event.payload["source_id"] == SOURCE_ID
    assert event.payload["vision_monitor"] == "multi_feed"
    assert event.payload["raw_text"] == KILLFEED_LINE
    assert event.payload["ocr_confidence"] == 92.0
    # OCR ran on the first sample; the second identical band is served
    # from the detector's real band cache, and the voter still needs
    # that second sighting before emitting.
    assert rig.detector.ocr_calls == 1
    assert rig.adapter.status()["ingested_events"] == 1
    assert rig.monitor.status()["events_emitted"] == 1
    assert rig.monitor.status()["ingest_errors"] == 0

    # ── 2. Bus payload: names yes, teams honestly Unknown ──
    knock_payloads = [d for t, d in rig.bus_events if t == "knock_event"]
    assert len(knock_payloads) == 1
    knock = knock_payloads[0]
    assert knock["killer"] == "BravoOne"
    assert knock["victim"] == "CharlieOne"
    assert knock["killerTeam"] == "Unknown"
    assert knock["victimTeam"] == "Unknown"
    assert knock["isKnock"] is True
    assert knock["weapon"] == "Unknown"
    assert knock["source"] == "vision_killfeed"
    assert knock["headshot_confirmed"] is False
    assert knock["observer_slot"] == 2
    assert knock["match_id"] == MATCH_ID

    # ── 3. Killfeed alone does NOT move the director (pinned gap) ──
    assert rig.live.status()["stats"]["dropped_unknown_team"] == 1
    assert rig.live.decision_log() == []
    snap = rig.director_service.snapshot()
    assert snap["active_camera"] == 1
    assert snap["preview"] is None

    # ── 4. Corroborating spectator HUD signals promote a real fight ──
    # Two slot-2 (team B) players take heavy damage and go down:
    # HP_DROP + KNOCK/down signals -> FightDetector promotion.
    await rig.publish_hp("player_1", hp_pct=20, knocked=True)
    await rig.publish_hp("player_2", hp_pct=30, knocked=True)

    fight_payloads = [d for t, d in rig.bus_events if t == "fight.detected"]
    assert len(fight_payloads) == 1
    fight = fight_payloads[0]
    assert fight["teams_involved"] == ["team-b"]
    assert fight["intensity"] == 80.0
    assert fight["is_clutch"] is False
    assert fight["fight_id"].endswith("_team-b")
    assert rig.vi.stats.attributed == 2
    assert rig.vi.stats.handler_errors == 0

    # ── 5. Director decision: switch to team B's slot, with margin ──
    decisions = rig.live.decision_log()
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision["trigger"] == "fight.detected"
    assert decision["outcome"] == "switch"
    assert decision["rule"] == "margin_default_15"
    assert decision["margin_required"] == 15.0
    assert decision["margin_actual"] == 30.0
    assert decision["incumbent"]["team_id"] == "team-a"
    assert decision["incumbent"]["slot"] == 1
    assert decision["incumbent"]["score"] == 50.0
    assert decision["challenger"]["team_id"] == "team-b"
    assert decision["challenger"]["slot"] == 2
    assert decision["challenger"]["score"] == 80.0
    assert decision["candidates"][0]["breakdown"]["active_combat"] == 80.0

    # ── 6. Graphics/broadcast payload the output consumes ──
    snap = rig.director_service.snapshot()
    assert snap["active_camera"] == 2
    assert snap["scene"] == "main"
    assert snap["preview"]["slot"] == 2
    assert snap["preview"]["team_id"] == "team-b"
    assert snap["preview"]["score"] == 80.0
    assert snap["preview"]["fight_id"] == fight["fight_id"]

    switch_frames = [
        m for m in rig.broadcasts if m["data"]["active_camera"] == 2
    ]
    assert len(switch_frames) == 1
    frame_msg = switch_frames[0]
    assert frame_msg["type"] == "director.state"
    data = frame_msg["data"]
    assert data["mode"] == "full_auto"
    assert data["scene"] == "main"
    assert data["active_camera"] == 2
    assert data["overlays"] == {"scorebug": True, "killfeed": True}
    assert data["graphics"] == {
        "scorebug_template_id": "scorebug-classic",
        "lowerthird_template_id": "lowerthird-slide",
        "standings_template_id": "standings-table",
        "killfeed_template_id": "killfeed-ticker",
    }
    assert data["preview"]["team_id"] == "team-b"
    assert data["preview"]["slot"] == 2
    assert data["updated_by"] == "live_director"


async def test_blank_and_garbage_frames_emit_nothing():
    """Negative control: no text -> OCR never runs; garbage OCR text ->
    real parse_text rejects it. Nothing reaches the bus either way."""
    rig = Rig()
    await rig.director_service.set_mode("full_auto", updated_by="operator")

    assert await rig.sample(render_frame(None, frame_id=1)) == []
    assert await rig.sample(render_frame(None, frame_id=2)) == []
    # Blank band is gated by the real structure/blank checks before OCR.
    assert rig.detector.ocr_calls == 0

    rig.detector.stub_line = "### !!! ###"
    assert await rig.sample(render_frame("garbage glyphs here", frame_id=3)) == []
    assert await rig.sample(render_frame("garbage glyphs here", frame_id=4)) == []
    # First garbage band reached OCR once and parse_text rejected it;
    # the identical second band is negative-cached by the monitor path.
    assert rig.detector.ocr_calls == 1

    assert rig.bus_events == []
    assert rig.adapter.status()["ingested_events"] == 0
    assert rig.live.decision_log() == []
    assert rig.director_service.snapshot()["active_camera"] == 1
