# backend/models — trained vision model drop zone

Put the trained killfeed model here as **`best.onnx`** (107 MB RF-DETR
export; gitignored — never commit model weights).

Every compose stack (dev / staging / prod / cluster) bind-mounts this
directory **read-only** at `/app/models` in the backend container and
defaults `VISION_MODEL_PATH=/app/models/best.onnx`, so `make up` picks
the model up with no further configuration. The model is deliberately
not baked into the Docker image.

- Different filename: `VISION_MODEL_PATH=/app/models/<name>.onnx`
  in the shell environment before `docker compose up`.
- Model directory elsewhere on the host (prod/staging):
  `AEGIS_MODEL_HOST_DIR=/opt/aegis/models`.
- No file here: the backend logs `no_trained_model` and runs the
  heuristic OCR fallback. That is a supported configuration, not a
  crash — see `docs/VISION_MODEL.md`.
- **Permissions:** the container runs as user `aegis` (uid 10001), so
  the model file must be world-readable: `chmod a+r backend/models/best.onnx`.
  A `0600` file mounts fine but cannot be opened in the container.
- `onnxruntime` (pinned wheel, not the full `ml` extra) is installed
  into the backend image by both Dockerfiles, so the mounted model
  actually loads instead of logging `onnxruntime_missing`.
