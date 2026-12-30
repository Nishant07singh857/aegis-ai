# backend/app/vision/detectors/minimap_reader.py
"""
AEGIS AI - Minimap Reader
Extracts player positions, zone information, and team locations
from the BGMI minimap in spectator mode.
"""

import time
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field
import numpy as np
import structlog

from .base_detector import BaseDetector, DetectionResult, DetectionBox, DetectionStatus
from ...db.error_scrub import scrub_db_error_text

logger = structlog.get_logger("aegis.vision.minimap")


@dataclass
class MinimapData:
    """Data extracted from the minimap"""
    timestamp: float = field(default_factory=time.time)
    
    # Map info
    map_name: str = "erangel"
    map_scale: float = 1.0  # pixels per meter
    
    # Minimap position on screen
    minimap_x: float = 0.0
    minimap_y: float = 0.0
    minimap_width: float = 0.0
    minimap_height: float = 0.0
    minimap_center: Tuple[float, float] = (0.0, 0.0)
    
    # Player positions (relative to minimap)
    player_positions: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    
    # Team positions
    team_positions: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    
    # Zone info
    safe_zone_center: Optional[Tuple[float, float]] = None
    safe_zone_radius: float = 0.0
    blue_zone_center: Optional[Tuple[float, float]] = None
    blue_zone_radius: float = 0.0
    
    # Player direction (where they're looking)
    player_directions: Dict[str, float] = field(default_factory=dict)
    
    # Vehicle indicators
    vehicles: List[Tuple[float, float]] = field(default_factory=list)
    
    # Air drop markers
    air_drops: List[Tuple[float, float]] = field(default_factory=list)
    
    # Death markers
    death_markers: List[Tuple[float, float]] = field(default_factory=list)
    
    # Detection quality
    confidence: float = 0.0
    # What the confidence number actually IS: the fraction of the
    # element categories this reader looks for that were actually
    # found on this frame (player markers / safe zone / blue zone) —
    # a coverage fraction, NOT a calibrated probability (never
    # measured in the Phase 23 programme; H20).
    confidence_basis: str = "element_coverage_fraction"


class MinimapReader(BaseDetector):
    """
    Reads the BGMI minimap to extract game state.
    
    Extracts:
    - Player positions and directions
    - Team locations
    - Safe zone (white circle)
    - Blue zone (blue circle)
    - Vehicle markers
    - Air drop markers
    - Death crate markers
    
    Uses template matching and color detection
    to locate and interpret minimap elements.
    """
    
    def __init__(self):
        super().__init__(name="minimap_reader")
        
        # Minimap region (bottom-right corner)
        self.minimap_region = DetectionBox(
            x=0.72, y=0.70, width=0.26, height=0.28
        )
        
        # Player marker colors — HSV. (These used to be BGR triples
        # applied via cv2.inRange to an HSV image — the same bug class
        # as hp_bar_detector's H20 defect: e.g. the "self" white range
        # (255,255,255)-(255,255,255) can never match any HSV pixel.)
        # Hue anchors: green H60, red H0, yellow H30, blue H120;
        # white = low saturation, high value. Saturation/value floors
        # are HIGH because minimap markers are neon UI dots — muted
        # terrain (and random colour noise) must not read as markers.
        self.player_colors = {
            "teammate": ((35, 180, 150), (85, 255, 255)),   # Green
            "enemy": ((0, 180, 150), (10, 255, 255)),       # Red
            "self": ((0, 0, 220), (180, 40, 255)),          # White
            "knocked": ((20, 180, 150), (34, 255, 255)),    # Yellow
        }

        # Zone colors — HSV
        self.zone_colors = {
            "safe_zone": ((0, 0, 200), (180, 60, 255)),      # White circle
            "blue_zone": ((100, 150, 120), (130, 255, 255)),  # Blue circle
        }

        # Vehicle marker color (yellow) — HSV
        self.vehicle_color = ((20, 180, 150), (34, 255, 255))
        
        # Marker sizes (in pixels at 1080p; gates scale with crop, Phase 46 C)
        self.player_marker_size = 4
        self.vehicle_marker_size = 6
        
        self._log = logger.bind(detector=self.name)
    
    async def detect(self, frame: np.ndarray, **kwargs) -> DetectionResult:
        """
        Read minimap from frame.
        
        Args:
            frame: Full game frame
            **kwargs: map_name, known_positions
        """
        
        start_time = time.time()
        h, w = frame.shape[:2]
        
        # Extract minimap region
        x1 = int(self.minimap_region.x * w)
        y1 = int(self.minimap_region.y * h)
        x2 = int((self.minimap_region.x + self.minimap_region.width) * w)
        y2 = int((self.minimap_region.y + self.minimap_region.height) * h)
        
        minimap = frame[y1:y2, x1:x2]
        
        if minimap.size == 0:
            return DetectionResult(
                detector_name=self.name,
                status=DetectionStatus.FAILED,
                frame_width=w,
                frame_height=h,
            )
        
        # Parse minimap
        minimap_data = self._parse_minimap(minimap, x1, y1, w, h)
        
        result = DetectionResult(
            detector_name=self.name,
            status=DetectionStatus.SUCCESS,
            frame_width=w,
            frame_height=h,
            processing_time_ms=self._time_detection(start_time),
            extra_data={
                "minimap": {
                    "center": minimap_data.minimap_center,
                    "size": (minimap_data.minimap_width, minimap_data.minimap_height),
                    "players": len(minimap_data.player_positions),
                    "teams": len(minimap_data.team_positions),
                    "zone": {
                        "safe": minimap_data.safe_zone_center,
                        "safe_radius": minimap_data.safe_zone_radius,
                        "blue": minimap_data.blue_zone_center,
                        "blue_radius": minimap_data.blue_zone_radius,
                    },
                    "vehicles": len(minimap_data.vehicles),
                    "air_drops": len(minimap_data.air_drops),
                },
                "player_positions": minimap_data.player_positions,
                "confidence": round(minimap_data.confidence, 3),
                "confidence_basis": minimap_data.confidence_basis,
            },
        )
        
        self._last_result = result
        return result
    
    def _parse_minimap(
        self,
        minimap: np.ndarray,
        offset_x: int,
        offset_y: int,
        frame_w: int,
        frame_h: int,
    ) -> MinimapData:
        """Parse all information from the minimap image"""
        
        data = MinimapData(
            minimap_x=offset_x,
            minimap_y=offset_y,
            minimap_width=minimap.shape[1],
            minimap_height=minimap.shape[0],
            minimap_center=(offset_x + minimap.shape[1] / 2, offset_y + minimap.shape[0] / 2),
        )
        
        try:
            import cv2
            
            # Convert to HSV
            hsv = cv2.cvtColor(minimap, cv2.COLOR_BGR2HSV)
            
            # Detect player markers
            data.player_positions = self._detect_markers(
                hsv, self.player_colors, self.player_marker_size
            )
            
            # Detect zone circles
            safe_zone = self._detect_circle(hsv, self.zone_colors["safe_zone"])
            if safe_zone:
                data.safe_zone_center = safe_zone[0]
                data.safe_zone_radius = safe_zone[1]
            
            blue_zone = self._detect_circle(hsv, self.zone_colors["blue_zone"])
            if blue_zone:
                data.blue_zone_center = blue_zone[0]
                data.blue_zone_radius = blue_zone[1]
            
            # Detect vehicles
            data.vehicles = list(
                self._detect_markers(hsv, {"vehicle": self.vehicle_color}, self.vehicle_marker_size).values()
            )
            
            # Confidence derived from evidence: the fraction of the
            # element categories sought that were actually found on
            # this frame (players / safe zone / blue zone). The old
            # 0.7-base-plus-0.1-increments constant presented an
            # invented number as a measurement (H20).
            categories_found = sum([
                bool(data.player_positions),
                data.safe_zone_center is not None,
                data.blue_zone_center is not None,
            ])
            data.confidence = round(categories_found / 3.0, 3)
            
        except ImportError:
            self._log.warning("OpenCV not available")
        except Exception as e:
            self._log.error(f"Minimap parsing error: {scrub_db_error_text(e)}")
        
        return data
    
    def _detect_markers(
        self,
        hsv: np.ndarray,
        color_ranges: Dict[str, Tuple[Tuple[int, int, int], Tuple[int, int, int]]],
        min_size: int = 3,
    ) -> Dict[str, Tuple[float, float]]:
        """Detect small colored markers (players, vehicles)"""
        
        markers = {}
        # Resolution-relative gates (Phase 46 C): area/bbox/solid-pixel
        # thresholds below were absolute pixels calibrated on the 1080p
        # minimap crop (~500x300). The same marker at 360p (crop
        # ~167x100) has ~1/9 the area and was rejected by solid_px<8;
        # at higher resolutions oversized blobs passed. Scale by crop
        # size, with small quantization floors (a marker cannot be
        # smaller than a few pixels however low the resolution).
        mh, mw = hsv.shape[:2]
        unit = max(0.05, min(mw / 500.0, mh / 300.0))
        max_area = 50 * unit * unit
        max_bbox = max(3.0, 14 * unit)
        min_solid = max(3.0, 8 * unit * unit)
        min_area = min_size * unit * unit
        
        for name, (lower, upper) in color_ranges.items():
            try:
                import cv2
                lower = np.array(lower, dtype=np.uint8)
                upper = np.array(upper, dtype=np.uint8)
                
                mask = cv2.inRange(hsv, lower, upper)

                # Density gate (Phase 46 C): markers are dots. If a
                # marker colour covers >1% of the minimap it is
                # terrain/noise, not markers -- at 360p a real marker
                # is ~5 solid px, indistinguishable by size alone from
                # noise clusters (measured: uniform noise gives
                # teammate-mask density 11.6%, enemy 2.4%, knocked
                # 3.3%, vs <0.1% for drawn markers). Rejecting the
                # whole colour yields UNKNOWN, never 100s of fakes.
                if float(np.mean(mask > 0)) > 0.01:
                    continue

                # Find small contours. RETR_LIST (not EXTERNAL): a
                # white "self" dot INSIDE the white safe-zone ring is
                # an inner contour and EXTERNAL would suppress it
                # entirely; the compactness gates below reject the
                # ring's own oversized contours.
                contours, _ = cv2.findContours(
                    mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE
                )
                
                for i, contour in enumerate(contours):
                    area = cv2.contourArea(contour)
                    if area < min_area or area > max_area:
                        continue

                    # Compactness gate (H20 regression guard): a real
                    # minimap marker is a small SOLID dot. Random colour
                    # noise forms ragged sparse clusters that pass a
                    # pure area test — with honest HSV ranges they
                    # produced 100+ fake "markers" on pure-noise frames
                    # (caught by test_blank_and_noise_emit_no_cv_events).
                    # Require solid mask pixels (8 at 1080p crop,
                    # scaled) in a dot-sized bbox filled >= 50%
                    # (a filled disc fills ~52-100%).
                    bx, by, bw, bh = cv2.boundingRect(contour)
                    if bw > max_bbox or bh > max_bbox:
                        continue
                    blob = mask[by:by + bh, bx:bx + bw]
                    solid_px = float(cv2.countNonZero(blob))
                    if solid_px < min_solid:
                        continue
                    fill = solid_px / float(bw * bh) if bw > 0 and bh > 0 else 0.0
                    if fill < 0.5:
                        continue

                    M = cv2.moments(contour)
                    if M["m00"] > 0:
                        cx = int(M["m10"] / M["m00"])
                        cy = int(M["m01"] / M["m00"])
                        markers[f"{name}_{i}"] = (float(cx), float(cy))
                        
            except ImportError:
                pass
        
        return markers
    
    def _detect_circle(
        self,
        hsv: np.ndarray,
        color_range: Tuple[Tuple[int, int, int], Tuple[int, int, int]],
    ) -> Optional[Tuple[Tuple[float, float], float]]:
        """Detect a circle (safe zone, blue zone)"""
        
        try:
            import cv2
            lower = np.array(color_range[0], dtype=np.uint8)
            upper = np.array(color_range[1], dtype=np.uint8)
            
            mask = cv2.inRange(hsv, lower, upper)

            # Find circles using Hough transform. Distances/radii are
            # resolution-relative (Phase 46 C): the absolute 50/30/200
            # were calibrated on the 1080p crop (~500x300); a zone ring
            # at 360p has radius ~27 and fell under minRadius=30, so it
            # could never be found.
            mh, mw = mask.shape[:2]
            unit = max(0.05, min(mw / 500.0, mh / 300.0))
            circles = cv2.HoughCircles(
                mask, cv2.HOUGH_GRADIENT, dp=1,
                minDist=max(5.0, 50 * unit),
                # param2 is an accumulator-vote threshold: a smaller
                # ring has proportionally fewer votes, so it scales
                # too (the >=50% ring-support gate below is what
                # rejects noise hallucinations, at every scale).
                param1=50, param2=max(10.0, 30 * unit),
                minRadius=max(5, int(round(30 * unit))),
                maxRadius=max(10, int(round(200 * unit))),
            )

            if circles is not None and len(circles) > 0:
                # Ring-support verification (H20 regression guard):
                # HoughCircles hallucinates circles in random point
                # masks (it fired on pure-noise frames). A real zone
                # circle is a DRAWN ring: most of its circumference
                # must actually be mask pixels. Noise support is ~the
                # mask density (a few %), a drawn ring is >= 50%.
                mh, mw = mask.shape[:2]
                angles = np.linspace(0, 2 * np.pi, 72, endpoint=False)
                cos_a, sin_a = np.cos(angles), np.sin(angles)
                for circle in circles[0][:5]:
                    cx, cy, r = float(circle[0]), float(circle[1]), float(circle[2])
                    # Hough's radius estimate can sit a couple of px
                    # off a thin drawn ring (2px at 1080p crop, scaled
                    # with resolution): a sample counts as supported
                    # if ANY radius within that tolerance has a mask
                    # pixel at that angle.
                    tol = max(2, int(round(2 * unit)))  # floor: Hough radius bias ~2px even at 360p
                    supported = np.zeros(len(angles), dtype=bool)
                    for rr in range(int(r) - tol, int(r) + tol + 1):
                        xs = np.clip((cx + rr * cos_a).astype(int), 0, mw - 1)
                        ys = np.clip((cy + rr * sin_a).astype(int), 0, mh - 1)
                        supported |= mask[ys, xs] > 0
                    if float(supported.mean()) >= 0.5:
                        return ((cx, cy), r)
                return None

        except ImportError:
            pass
        except Exception as e:
            self._log.debug(f"Circle detection error: {scrub_db_error_text(e)}")
        
        return None
    
    # NOTE: no minimap_to_world() here — the old implementation divided
    # by the normalized region size ((x/0.26)*8000), which is
    # dimensionally wrong, and had zero production callers. Calibrated
    # minimap->world conversion lives in
    # app.vision.post_processors.coordinate_mapper.CoordinateMapper.

    def get_detection_regions(self, frame_width: int, frame_height: int) -> List[DetectionBox]:
        """Get minimap region"""
        return [self.minimap_region]