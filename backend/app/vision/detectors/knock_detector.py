# backend/app/vision/detectors/knock_detector.py
"""
AEGIS AI - Knock Detector
Detects knock vs kill events from the BGMI kill feed and HUD.
Distinguishes between knockdowns and eliminations.
"""

import time
from typing import List, Optional
from dataclasses import dataclass, field
import numpy as np
import structlog

from .base_detector import BaseDetector, DetectionResult, DetectionBox, DetectionStatus
from .hud import select_ocr_engine
from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.vision.knock")


@dataclass
class KnockInfo:
    """Knock/Kill event information"""
    event_id: str = ""
    timestamp: float = field(default_factory=time.time)
    
    # Event type
    event_type: str = ""  # "knock", "kill", "finish", "team_wipe"
    
    # Participants
    attacker_id: str = ""
    attacker_name: str = ""
    attacker_team: str = ""
    victim_id: str = ""
    victim_name: str = ""
    victim_team: str = ""
    
    # Details
    weapon: str = ""
    damage: int = 0
    headshot: bool = False
    distance: float = 0.0
    
    # Context
    is_team_wipe: bool = False
    is_clutch_situation: bool = False
    remaining_teammates: int = 4
    
    # Feed position
    feed_position: int = 0
    feed_text: str = ""
    
    # Detection
    confidence: float = 0.0
    source: str = ""  # "ocr", "hud", "combined"


class KnockDetector(BaseDetector):
    """
    Detects knock and kill events from BGMI.
    
    Distinguishes between:
    - Knock (player down but revivable)
    - Kill (player eliminated from match)
    - Finish (knocked player finished off)
    - Team wipe (last player eliminated)
    
    Uses kill feed OCR and HUD indicators.
    """
    
    def __init__(self, ocr=None):
        super().__init__(name="knock_detector")
        self._ocr_engine = ocr
        self._ocr_tried = ocr is not None
        
        # Kill feed region
        self.feed_region = DetectionBox(
            x=0.75, y=0.05, width=0.23, height=0.40
        )
        
        # Knock indicators in kill feed
        self.knock_keywords = [
            "knocked", "knock", "down", "dnbo",
        ]
        
        self.kill_keywords = [
            "eliminated", "elim", "killed", "finished",
            "frag", "out",
        ]
        
        self.headshot_indicators = [
            "headshot", "hs", "head", "helmet",
        ]
        
        # Recent events for deduplication
        self.recent_events: List[KnockInfo] = []
        
        self._log = logger.bind(detector=self.name)
    
    async def detect(self, frame: np.ndarray, **kwargs) -> DetectionResult:
        """
        Detect knock/kill events from frame.
        
        Args:
            frame: Full game frame
            **kwargs: known_players, kill_feed_text
        """
        
        start_time = time.time()
        h, w = frame.shape[:2]
        
        # Get kill feed text from OCR (or passed directly)
        feed_entries = kwargs.get("kill_feed_entries", [])
        
        if not feed_entries:
            feed_entries = self._extract_feed_text(frame)
        
        # Parse events
        events = []
        for entry_text in feed_entries:
            event = self._parse_event(entry_text)
            if event:
                events.append(event)
        
        # Deduplicate
        events = self._deduplicate_events(events)
        
        result = DetectionResult(
            detector_name=self.name,
            status=DetectionStatus.SUCCESS if events else DetectionStatus.NOT_FOUND,
            frame_width=w,
            frame_height=h,
            processing_time_ms=self._time_detection(start_time),
            extra_data={
                "events_detected": len(events),
                "events": [
                    {
                        "type": e.event_type,
                        "attacker": e.attacker_name,
                        "victim": e.victim_name,
                        "weapon": e.weapon,
                        "headshot": e.headshot,
                        "team_wipe": e.is_team_wipe,
                        "confidence": round(e.confidence, 3),
                    }
                    for e in events
                ],
            },
        )
        
        self._last_result = result
        return result
    
    def _extract_feed_text(self, frame: np.ndarray) -> List[str]:
        """Extract kill feed text via the shared OCR engine.

        NOTE: the OCREngine contract returns one joined string, not
        per-line boxes, so this yields at most one entry per frame
        (the old PaddleOCR path yielded one per line but paddleocr is
        not in the production image, so it yielded nothing at all).
        _parse_event still requires a knock/kill keyword, so digit-
        template fallback output can never fabricate an event.
        """
        try:
            h, w = frame.shape[:2]
            x1 = int(self.feed_region.x * w)
            y1 = int(self.feed_region.y * h)
            x2 = int((self.feed_region.x + self.feed_region.width) * w)
            y2 = int((self.feed_region.y + self.feed_region.height) * h)
            feed_region = frame[y1:y2, x1:x2]
            read = self._ocr_read(
                feed_region,
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_ ",
            )
            if read is None:
                return []
            text = read[0].strip()
            return [text] if text else []
        except Exception as e:
            self._log.error(f"Feed extraction error: {scrub_db_error_text(e)}")
            return []

    def _get_engine(self):
        """Lazily selected OCR engine (Phase 46 F).

        Was: direct PaddleOCR instantiation (use_gpu=True) — paddleocr
        is an optional ml-extra dep, absent from the production image,
        so these readers always degraded to nothing. Now the shared
        select_ocr_engine chain (RapidOCR if installed, else
        Tesseract, else digit templates) with honest None when no
        engine is available. ``ocr=`` injection is the test seam.
        """
        if self._ocr_engine is None and not self._ocr_tried:
            self._ocr_tried = True
            try:
                self._ocr_engine = select_ocr_engine(prefer="rapidocr")
            except Exception as e:  # no engine at all: honest UNKNOWN
                self._log.warning(f"OCR engine unavailable: {scrub_db_error_text(e)}")
        return self._ocr_engine

    def _ocr_read(self, region, whitelist):
        """(text, confidence) or None; zero confidence is UNKNOWN."""
        engine = self._get_engine()
        if engine is None or not getattr(engine, "available", False):
            return None
        if region is None or getattr(region, "size", 0) == 0:
            return None
        result = engine.read_text(region, whitelist)
        if not result:
            return None
        text, confidence = result
        if not text or not confidence or confidence <= 0:
            return None
        return text, float(confidence)

    def _parse_event(self, text: str) -> Optional[KnockInfo]:
        """Parse kill feed text into event. Unknown text -> None."""
        import re
        text = text.strip()
        if not text:
            return None
        event = KnockInfo(feed_text=text)
        text_lower = text.lower()

        def _has(words) -> bool:
            return any(re.search(rf"\b{re.escape(w)}\b", text_lower) for w in words)

        if _has(self.knock_keywords):
            event.event_type = "knock"
        elif _has(self.kill_keywords):
            event.event_type = "kill"
        else:
            return None  # was: default "kill" for any OCR garbage
        event.headshot = _has(self.headshot_indicators)
        event.is_team_wipe = _has(["squad", "team", "wipe"])
        parts = text.split()
        if len(parts) >= 3:
            event.attacker_name = parts[0]
            event.weapon = parts[1]
            event.victim_name = parts[-1]
            event.confidence = 0.6
        elif len(parts) >= 2:
            event.attacker_name = parts[0]
            event.victim_name = parts[-1]
            event.confidence = 0.4
        else:
            event.confidence = 0.2
        return event

    def _deduplicate_events(self, events: List[KnockInfo]) -> List[KnockInfo]:
        """Remove duplicate events"""
        
        current_time = time.time()
        unique_events = []
        
        for event in events:
            is_duplicate = False
            
            for recent in self.recent_events:
                # Same attacker, victim, and type within 2 seconds
                if (event.attacker_name == recent.attacker_name and
                    event.victim_name == recent.victim_name and
                    event.event_type == recent.event_type and
                    current_time - recent.timestamp < 2.0):
                    is_duplicate = True
                    break
            
            if not is_duplicate:
                unique_events.append(event)
                self.recent_events.append(event)
        
        # Keep recent events list manageable
        self.recent_events = [
            e for e in self.recent_events
            if current_time - e.timestamp < 10.0
        ]
        
        return unique_events
    
    def get_detection_regions(self, frame_width: int, frame_height: int) -> List[DetectionBox]:
        """Get knock detection regions"""
        return [self.feed_region]