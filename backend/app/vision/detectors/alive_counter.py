# backend/app/vision/detectors/alive_counter.py
"""
AEGIS AI - Alive Counter
Detects the number of alive players/teams from the BGMI HUD.
Reads the alive counter display in spectator mode.
"""

import time
from typing import List, Optional, Tuple
from dataclasses import dataclass, field
import numpy as np
import structlog

from .base_detector import BaseDetector, DetectionResult, DetectionBox, DetectionStatus
from .hud import select_ocr_engine
from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.vision.alive_counter")


@dataclass
class AliveCountInfo:
    """Alive count information"""
    timestamp: float = field(default_factory=time.time)
    
    # Counts
    total_players_alive: int = 64
    total_teams_alive: int = 16
    players_remaining: int = 64
    teams_remaining: int = 16
    
    # Changes
    players_changed: bool = False
    teams_changed: bool = False
    last_players_count: int = 64
    last_teams_count: int = 16
    
    # Display location
    display_x: float = 0.0
    display_y: float = 0.0
    
    # Detection confidence
    confidence: float = 0.0


class AliveCounter(BaseDetector):
    """
    Reads the alive player/team counter from the BGMI HUD.
    
    The counter shows "ALIVE: X" or "REMAINING: X" 
    in the top-right area of the screen in spectator mode.
    
    Uses OCR to read the number and tracks changes over time.
    """
    
    def __init__(self, ocr=None):
        super().__init__(name="alive_counter")
        self._ocr_engine = ocr
        self._ocr_tried = ocr is not None
        
        # Counter display region (top-right area)
        self.counter_region = DetectionBox(
            x=0.85, y=0.02, width=0.12, height=0.06
        )
        
        # Track previous counts for change detection
        self._previous_players = 64
        self._previous_teams = 16
        self._count_history: List[Tuple[int, int, float]] = []
        
        # Known total players per map
        self.map_totals = {
            "erangel": 64,
            "miramar": 64,
            "sanhok": 64,
            "vikendi": 64,
            "livik": 52,
            "karakin": 64,
        }
        
        self._log = logger.bind(detector=self.name)
    
    async def detect(self, frame: np.ndarray, **kwargs) -> DetectionResult:
        """
        Read alive counter from frame.
        
        Args:
            frame: Full game frame
            **kwargs: map_name, expected_players
        """
        
        start_time = time.time()
        h, w = frame.shape[:2]
        
        # Extract counter region
        x1 = int(self.counter_region.x * w)
        y1 = int(self.counter_region.y * h)
        x2 = int((self.counter_region.x + self.counter_region.width) * w)
        y2 = int((self.counter_region.y + self.counter_region.height) * h)
        
        counter_region = frame[y1:y2, x1:x2]
        
        if counter_region.size == 0:
            return DetectionResult(
                detector_name=self.name,
                status=DetectionStatus.FAILED,
                frame_width=w,
                frame_height=h,
            )
        
        # Read counter using OCR
        info = self._read_counter(counter_region, x1, y1)
        
        if info:
            # Check for changes
            if info.players_remaining != self._previous_players:
                info.players_changed = True
                info.last_players_count = self._previous_players
                self._previous_players = info.players_remaining
            
            if info.teams_remaining != self._previous_teams:
                info.teams_changed = True
                info.last_teams_count = self._previous_teams
                self._previous_teams = info.teams_remaining
            
            # Track history
            self._count_history.append(
                (info.players_remaining, info.teams_remaining, time.time())
            )
            
            # Keep last 100 entries
            if len(self._count_history) > 100:
                self._count_history = self._count_history[-100:]
        
        result = DetectionResult(
            detector_name=self.name,
            status=DetectionStatus.SUCCESS if info else DetectionStatus.NOT_FOUND,
            frame_width=w,
            frame_height=h,
            processing_time_ms=self._time_detection(start_time),
            extra_data={
                "alive_count": {
                    "players": info.players_remaining if info else 0,
                    "teams": info.teams_remaining if info else 0,
                    "players_changed": info.players_changed if info else False,
                    "teams_changed": info.teams_changed if info else False,
                    "confidence": round(info.confidence, 3) if info else 0,
                },
            },
        )
        
        self._last_result = result
        return result
    
    def _read_counter(
        self,
        region: np.ndarray,
        offset_x: int,
        offset_y: int,
    ) -> Optional[AliveCountInfo]:
        """Read alive counter using the shared OCR engine."""
        try:
            read = self._ocr_read(region, "0123456789 ")
            if read is None:
                return None
            text, confidence = read
            import re

            numbers = [int(n) for n in re.findall(r"\d+", text)]
            if not numbers:
                return None
            # First number is usually players alive; second, teams.
            players = numbers[0]
            teams = numbers[1] if len(numbers) > 1 else 0  # 0=unknown, never invent players//4
            if not (0 < players <= 100) or teams > 16 or (teams and teams > players):
                return None
            return AliveCountInfo(
                players_remaining=players,
                teams_remaining=teams,
                display_x=offset_x,
                display_y=offset_y,
                confidence=confidence,
            )
        except Exception as e:
            self._log.error(f"Counter OCR error: {scrub_db_error_text(e)}")
        return None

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

    def get_players_remaining(self) -> int:
        """Get current players remaining"""
        return self._previous_players
    
    def get_teams_remaining(self) -> int:
        """Get current teams remaining"""
        return self._previous_teams
    
    def get_detection_regions(self, frame_width: int, frame_height: int) -> List[DetectionBox]:
        """Get counter detection region"""
        return [self.counter_region]