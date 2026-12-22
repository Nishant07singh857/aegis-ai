"""Phase 42 (B3) — `ml` extra onnxruntime declaration guard.

Regression (Phase 41 ledger §6): `onnxruntime` was named in the
backend `ml` extra but never declared as a dependency, so it was
absent from `poetry.lock` and `poetry install --extras ml` did not
provide it; the Dockerfiles worked around that with a pinned wheel.

Phase 42 declares `onnxruntime ==1.20.1` (optional, in the `ml`
extra) and relocks. These tests pin the three-way sync that must not
drift again: pyproject declaration == poetry.lock entry == the
Dockerfiles' `ONNXRUNTIME_VERSION` default, with no compose override.

QA B3 regression guard: `opencv-python-headless` is a core
(non-optional) dependency and must NOT be listed in the `ml` extra —
doing so made Poetry stamp its lock entry with an `extra == "ml"`
marker, so `poetry install --only main` (prod Dockerfile) skipped it
and the image had no cv2 provider.
"""

import re
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND = REPO_ROOT / "backend"
PIN = "1.20.1"


@pytest.fixture(scope="module")
def pyproject():
    with open(BACKEND / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)


@pytest.fixture(scope="module")
def lock():
    with open(BACKEND / "poetry.lock", "rb") as fh:
        return tomllib.load(fh)


@pytest.mark.unit
class TestOnnxruntimeDeclaration:
    def test_declared_optional_exact_pin(self, pyproject):
        deps = pyproject["tool"]["poetry"]["dependencies"]
        assert deps["onnxruntime"] == {"version": f"=={PIN}", "optional": True}

    def test_named_in_ml_extra(self, pyproject):
        extras = pyproject["tool"]["poetry"]["extras"]
        assert "onnxruntime" in extras["ml"]

    def test_python_constraint_admits_pin(self, pyproject):
        # The 1.20.1 wheel is the py3.11 build the Dockerfiles use;
        # the project constraint must stay on 3.11 for that pin.
        deps = pyproject["tool"]["poetry"]["dependencies"]
        assert deps["python"] == ">=3.11,<3.12"


@pytest.mark.unit
class TestOnnxruntimeLock:
    def test_locked_at_pin_as_optional_ml_extra(self, lock):
        pkgs = [p for p in lock["package"] if p["name"] == "onnxruntime"]
        assert len(pkgs) == 1
        (pkg,) = pkgs
        assert pkg["version"] == PIN
        assert pkg["optional"] is True
        assert pkg.get("markers") == 'extra == "ml"'

    def test_lock_ml_extra_includes_onnxruntime(self, lock):
        assert "onnxruntime" in lock["extras"]["ml"]


@pytest.mark.unit
class TestOpencvCoreNotExtraGated:
    """QA B3: core opencv must install under `--only main` (no extras)."""

    def test_opencv_core_declared_not_in_ml_extra(self, pyproject):
        deps = pyproject["tool"]["poetry"]["dependencies"]
        # Core dependency: plain version string, not optional.
        assert deps["opencv-python-headless"] == "^4.10.0"
        extras = pyproject["tool"]["poetry"]["extras"]
        assert "opencv-python-headless" not in extras["ml"]

    def test_lock_opencv_entry_has_no_extra_marker(self, lock):
        pkgs = [p for p in lock["package"] if p["name"] == "opencv-python-headless"]
        assert len(pkgs) == 1
        (pkg,) = pkgs
        assert pkg["optional"] is False
        assert 'extra == "ml"' not in (pkg.get("markers") or "")
        assert "opencv-python-headless" not in lock["extras"]["ml"]


@pytest.mark.unit
class TestDockerPinSync:
    @pytest.mark.parametrize(
        "dockerfile", ["backend/Dockerfile", "backend/Dockerfile.dev"]
    )
    def test_dockerfile_default_matches_pin(self, dockerfile):
        text = (REPO_ROOT / dockerfile).read_text()
        m = re.search(r"^ARG ONNXRUNTIME_VERSION=(\S+)$", text, re.MULTILINE)
        assert m is not None, f"{dockerfile} lacks ONNXRUNTIME_VERSION default"
        assert m.group(1) == PIN

    def test_no_compose_override(self):
        compose_dir = REPO_ROOT / "infrastructure" / "docker"
        for compose in sorted(compose_dir.glob("docker-compose*.yml")):
            assert "ONNXRUNTIME_VERSION" not in compose.read_text(), (
                f"{compose.name} overrides ONNXRUNTIME_VERSION; it must "
                "stay in sync with the pyproject pin"
            )
