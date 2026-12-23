# backend/app/vision/detectors/base_detector.py
"""
AEGIS AI - Base Detector
Abstract base class for all computer vision detectors.
Provides common detection interface, result formatting, and utilities.

DetectionBox / DetectionResult / DetectionStatus are defined ONCE in
``app.ml.detection_result`` (Phase 44 Batch C: the two copies had
already diverged — the vision copy zip-truncated short
labels/confidences in filter_by_confidence). Re-exported here so
existing ``from .base_detector import DetectionResult`` imports and
isinstance checks share one class identity.
"""

import time
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Any

import numpy as np
import structlog

from ...ml.detection_result import (
    DetectionBox,
    DetectionResult,
    DetectionStatus,
)

__all__ = [
    "BaseDetector",
    "DetectionBox",
    "DetectionResult",
    "DetectionStatus",
]

logger = structlog.get_logger("aegis.vision.detectors")


class BaseDetector(ABC):
    """
    Abstract base class for all computer vision detectors.
    
    All detectors must implement:
    - detect(frame) → DetectionResult
    - get_detection_regions() → List[DetectionBox]
    
    Provides:
    - Frame preprocessing
    - Result formatting
    - Performance timing
    - Error handling
    - Configuration management
    """
    
    def __init__(self, name: str = "base_detector"):
        self.name = name
        self.config: Dict[str, Any] = {}
        self._total_detections = 0
        self._total_processing_time = 0.0
        self._last_result: Optional[DetectionResult] = None
        self._log = logger.bind(detector=name)
    
    @abstractmethod
    async def detect(self, frame: np.ndarray, **kwargs) -> DetectionResult:
        """
        Run detection on a frame.
        
        Args:
            frame: Input image (BGR format)
            **kwargs: Additional parameters
            
        Returns:
            DetectionResult with detections
        """
        pass
    
    @abstractmethod
    def get_detection_regions(self, frame_width: int, frame_height: int) -> List[DetectionBox]:
        """
        Get regions of interest for this detector.
        
        Args:
            frame_width: Frame width in pixels
            frame_height: Frame height in pixels
            
        Returns:
            List of DetectionBox regions to scan
        """
        pass
    
    def preprocess(self, frame: np.ndarray) -> np.ndarray:
        """
        Preprocess frame before detection.
        Override in subclass for custom preprocessing.
        """
        return frame
    
    def postprocess(
        self,
        raw_detections: Any,
        frame_width: int,
        frame_height: int,
    ) -> DetectionResult:
        """
        Postprocess raw detections into standard format.
        Override in subclass for custom postprocessing.
        """
        return DetectionResult(
            detector_name=self.name,
            frame_width=frame_width,
            frame_height=frame_height,
        )
    
    def set_config(self, **kwargs) -> None:
        self.config.update(kwargs)
    
    def get_config(self) -> Dict[str, Any]:
        return self.config.copy()
    
    def get_last_result(self) -> Optional[DetectionResult]:
        return self._last_result
    
    def get_stats(self) -> Dict[str, Any]:
        """Get detector statistics"""
        avg_time = (
            self._total_processing_time / max(1, self._total_detections)
            if self._total_detections > 0 else 0
        )
        
        return {
            "detector": self.name,
            "total_detections": self._total_detections,
            "avg_processing_time_ms": round(avg_time, 2),
            "last_result": self._last_result.to_dict() if self._last_result else None,
        }
    
    def _time_detection(self, start_time: float) -> float:
        elapsed = (time.time() - start_time) * 1000
        self._total_detections += 1
        self._total_processing_time += elapsed
        return elapsed
    
    def reset(self) -> None:
        """Reset detector state"""
        self._total_detections = 0
        self._total_processing_time = 0.0
        self._last_result = None
        self._log.debug(f"Detector reset: {self.name}")