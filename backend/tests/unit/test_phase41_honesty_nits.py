# backend/tests/unit/test_phase41_honesty_nits.py
"""Phase 41 honesty nits (docs/header wording guards).

- docs/VISION_MODEL.md must state the Phase-42 packaging truth:
  onnxruntime==1.20.1 is declared as an optional dependency in the
  backend `ml` extra and present in poetry.lock, while the
  Dockerfiles still install the single pinned wheel because the
  images are built without extras. It must not revive the pre-Phase-42
  "named in the extra but not declared" wording. OpenCV is a core
  dependency, not an extra.
- app/broadcast/replay_controller.py header must not carry the old
  aspirational capability claims (multi-angle selection, slow-motion
  timing, OBS export — none implemented), and its counter semantics
  must not claim RecordingManager's count convention: RecordingManager
  increments only after OBS confirms recording started, while
  total_replays counts at trigger time regardless of OBS outcome.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.unit
class TestVisionModelDocWording:
    def test_onnxruntime_declared_and_locked_wording(self):
        text = (REPO_ROOT / "docs" / "VISION_MODEL.md").read_text()
        assert "both in\nthe backend `ml` extra" not in text
        assert "pip install '.[ml]'" not in text
        assert "never declared as a dependency" not in text
        assert "onnxruntime==1.20.1" in text
        assert "poetry.lock" in text
        assert "core backend dependency" in text


@pytest.mark.unit
class TestReplayControllerHeader:
    def test_no_aspirational_capabilities_or_wrong_analogy(self):
        text = (
            REPO_ROOT / "backend" / "app" / "broadcast" / "replay_controller.py"
        ).read_text()
        header = text.split('"""', 2)[1]
        for claim in (
            "multi-angle replay selection",
            "slow-motion timing",
            "replay export for OBS",
            "same count-at-start convention as RecordingManager",
        ):
            assert claim not in header
        assert "only after" in header
        assert "OBS confirms the recording actually started" in header
        assert "DORMANT" in header
