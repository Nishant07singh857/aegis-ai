"""Phase 41 Batch 5b — trained-model deployment wiring guard.

Regression: the dev compose backend mounted only app/ + alembic/ and no
compose file passed VISION_MODEL_PATH, so `make up` silently ran the
heuristic fallback and the trained best.onnx never loaded in a container
(the Dockerfiles copy only app + alembic, by design — the 107 MB model
must not be baked into the image).

These tests pin the fix for every stack that defines a backend service:
read-only models bind mount at /app/models + VISION_MODEL_PATH defaulting
to /app/models/best.onnx + AEGIS_MODEL_DIR=/app/models.

No PyYAML in the test venv, so services are extracted structurally by
indentation — enough to prove each backend service block carries the
mount and env, and honest about not being a full YAML parse. (Compose
syntax itself is validated with `docker compose config` / a YAML parser
outside the suite; see the Batch 5b report.)
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_DIR = REPO_ROOT / "infrastructure" / "docker"

# compose file -> backend services that must carry the model wiring.
# docker-compose.streaming.yml defines only the streamer and overlays a
# base stack, so it intentionally has no backend service (asserted below).
BACKEND_SERVICES = {
    "docker-compose.dev.yml": ["backend"],
    "docker-compose.prod.yml": ["backend"],
    "docker-compose.staging.yml": ["backend"],
    "docker-compose.cluster.yml": ["backend-api-2", "backend-streamer"],
}

MOUNT_RE = re.compile(r"-\s+\S*backend/models\}?:/app/models:ro\s*$")
ENV_RE = re.compile(
    r"VISION_MODEL_PATH:\s*\$\{VISION_MODEL_PATH:-/app/models/best\.onnx\}"
)
MODEL_DIR_RE = re.compile(r"AEGIS_MODEL_DIR:\s*/app/models\s*$")


def _service_blocks(compose_path: Path) -> dict:
    """Map service name -> its raw YAML block (indentation-scoped)."""
    lines = compose_path.read_text().splitlines()
    blocks, current, in_services = {}, None, False
    for line in lines:
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if in_services and re.match(r"^\S", line):  # dedent out of services:
            break
        if not in_services:
            continue
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            current = m.group(1)
            blocks[current] = []
        elif current is not None:
            blocks[current].append(line)
    return {name: "\n".join(body) for name, body in blocks.items()}


@pytest.mark.parametrize(
    "compose_file,service",
    [(f, s) for f, svcs in BACKEND_SERVICES.items() for s in svcs],
)
def test_backend_service_mounts_models_readonly_and_sets_env(compose_file, service):
    blocks = _service_blocks(COMPOSE_DIR / compose_file)
    assert service in blocks, f"{compose_file}: service {service!r} not found"
    block = blocks[service]
    assert any(MOUNT_RE.search(l) for l in block.splitlines()), (
        f"{compose_file}:{service} lacks read-only /app/models bind mount"
    )
    assert ENV_RE.search(block), (
        f"{compose_file}:{service} lacks VISION_MODEL_PATH passthrough "
        "defaulting to /app/models/best.onnx"
    )
    assert any(MODEL_DIR_RE.search(l) for l in block.splitlines()), (
        f"{compose_file}:{service} lacks AEGIS_MODEL_DIR=/app/models "
        "(registry's relative-path base must be the container mount, "
        "not backend/models under the /app workdir)"
    )


def test_streaming_overlay_defines_no_backend_service():
    blocks = _service_blocks(COMPOSE_DIR / "docker-compose.streaming.yml")
    assert "backend" not in blocks  # inherits the base stack's wiring


@pytest.mark.parametrize("dockerfile", ["backend/Dockerfile", "backend/Dockerfile.dev"])
def test_model_is_not_baked_into_image(dockerfile):
    text = (REPO_ROOT / dockerfile).read_text()
    for line in text.splitlines():
        if line.strip().upper().startswith("COPY"):
            assert "models" not in line and ".onnx" not in line, (
                f"{dockerfile} bakes the model into the image: {line}"
            )


@pytest.mark.parametrize("dockerfile", ["backend/Dockerfile", "backend/Dockerfile.dev"])
def test_image_installs_onnxruntime(dockerfile):
    # QA F-1: mount+env alone still logs onnxruntime_missing. Since
    # Phase 42 onnxruntime==1.20.1 is declared (optional, `ml` extra)
    # and locked, but both images are built without extras, so they
    # must still install the single pinned wheel directly (not the
    # full extra). Pin sync is guarded by
    # test_phase42_ml_extra_onnxruntime.py.
    text = (REPO_ROOT / dockerfile).read_text()
    assert "ONNXRUNTIME_VERSION" in text
    assert re.search(r"pip install[^\n]*\n?\s*\"onnxruntime==", text), (
        f"{dockerfile} does not pip-install pinned onnxruntime"
    )
    # ...without dragging the heavy training stack into the image.
    for heavy in ("torch", "ultralytics", "paddlepaddle"):
        assert not re.search(rf"pip install[^\n]*{heavy}", text)


def test_dev_frontend_api_url_is_lan_configurable():
    # QA F-2: hardcoded localhost breaks spotter/director phones on LAN.
    blocks = _service_blocks(COMPOSE_DIR / "docker-compose.dev.yml")
    assert re.search(
        r"NEXT_PUBLIC_API_URL:\s*\$\{NEXT_PUBLIC_API_URL:-http://localhost:8000\}",
        blocks["frontend"],
    )


def test_models_drop_zone_is_tracked():
    # backend/models/*.onnx is gitignored; the README keeps the directory
    # present on a fresh clone so the bind mount has a host path.
    assert (REPO_ROOT / "backend" / "models" / "README.md").is_file()
