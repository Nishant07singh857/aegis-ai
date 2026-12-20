# backend/tests/unit/test_phase41_honesty_nits.py
"""Phase 41 honesty nits (docs/header wording guards).

- docs/VISION_MODEL.md must not claim onnxruntime comes from the
  backend `ml` extra: it is named in the extra but never declared as
  a dependency (absent from poetry.lock); the Dockerfiles install a
  pinned wheel and bare metal installs it directly. OpenCV is a core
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
    def test_onnxruntime_not_claimed_from_ml_extra(self):
        text = (REPO_ROOT / "docs" / "VISION_MODEL.md").read_text()
        assert "both in\nthe backend `ml` extra" not in text
        assert "pip install '.[ml]'" not in text
        assert "never declared as a dependency" in text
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
