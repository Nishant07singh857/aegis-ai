# VISION_MODEL.md — Trained Vision Model Integration (Phase 15, W3)

How the optional trained ONNX models plug into the Phase-14 heuristic
vision pipeline, and exactly what happens when they aren't there.

> **Phase 40 update (2026-12-18, Phase 41 docs-honesty batch):** the
> shipped killfeed default is now **RF-DETR** (`decode_mode="rfdetr"`,
> single class `killfeed_entry`), flipped in Phase 40 after the real
> `best.onnx` was smoke-tested (`docs/PHASE40_FINAL_LEDGER.md` §3).
> Earlier revisions of this doc described only the YOLOv8
> panel/entry layout — that decode remains available by explicit
> override, but it is no longer the default. The model is still
> **inert while `VISION_MODEL_PATH` is unset/missing**: the heuristic
> OCR fallback is then the whole story, exactly as below.

Two models are supported:

| model | pipeline | classes | backs |
|---|---|---|---|
| fight model | `app/ml/fight_detection/` | 7 fight classes | `fight_detector`, `knock_detector` (generic chain) |
| kill-feed model | `app/ml/killfeed_detection/` | `killfeed_entry` (single class, RF-DETR default) | `killfeed` (hybrid: model localises, OCR reads) |

## The honest summary

**Without a trained model the system is 100% heuristic.** That is a
supported, first-class configuration — not a degraded error state.
The registry logs it, health checks report `"mode": "heuristic"`,
and every detection still works through the Phase-14 heuristic
detectors. No invented accuracy numbers exist anywhere in this
integration; mAP/precision/recall are measured by the training
pipelines (`app/ml/*/evaluator.py`) and live in the training reports,
not here.

## Where the .onnx file goes

### Fight model

1. Train and export with the Phase-15 pipeline:
   `app/ml/fight_detection/trainer.py` → `ModelExporter.export()`
   produces `<model_name>.onnx` (input `input`, outputs
   `output_p3/p4/p5`, opset 17, see
   `app/ml/fight_detection/export.py`).
2. Copy the file somewhere the backend can read it, e.g.
   `backend/models/fight_detector.onnx` (create the directory; it is
   intentionally not committed — models are large binaries).
3. Point the backend at it (step 3 below).

### Kill-feed model (shipped default: RF-DETR, Phase 40)

The registry (`backend/app/ml/registry.py`, `DETECTOR_MODEL_CONFIG`)
defaults `killfeed` to `decode_mode="rfdetr"`, classes
`["killfeed_entry"]`, `normalize_imagenet=True`,
`input_size=(384, 384)`. The verified export (`best.onnx`,
smoke-tested 2026-12-17, Phase 40 ledger §3): 107,641,697 B, fp32,
opset 17, input `[1,3,384,384]`, outputs `dets (1,300,4)` +
`labels (1,300,2)` — **single class**, so `labels` is
`killfeed_entry` + background and there is no panel output (panel
localisation remains the heuristic OCR region's job). Preprocess is
a direct **stretch-resize to 384×384 + ImageNet norm, no letterbox**
(letterbox measured max score ~0.005 on real entry frames; stretch
measured max logit 1.38, sigmoid ~0.80, with correct entry boxes).
Measured real-model recall: **43/63 entry frames detected at
threshold 0.25** on the Phase-23 360p entry set; 720p
re-measurement is still pending, so the heuristic fallback stays.

The Phase-15 YOLOv8 pipeline (`docs/TRAINING.md`:
`backend/app/ml/training/train.py` → `evaluate.py` → `export.py`,
single output `(1, 4+2, 8400)`, 2-class `killfeed_panel` /
`killfeed_entry`, `decode_mode="yolov8"`) remains supported for a
YOLO export via explicit override — it is not the shipped default.

1. Copy the verified file somewhere the backend can read it, e.g.
   `backend/models/best.onnx` (versioned names when you iterate).
   No model file is committed (`.gitignore` covers
   `backend/models/*.onnx`).
2. Point the backend at it:

```bash
export VISION_MODEL_PATH=/opt/aegis/models/best.onnx
# or relative to AEGIS_MODEL_DIR (default: backend/models):
export VISION_MODEL_PATH=best.onnx
```

Also see the `VISION_MODEL_PATH` / `AEGIS_MODEL_DIR` entries in
`backend/.env.example`. No secrets are involved — it is a local file
path, not a credential. Never commit a model file; never commit a
`.env` with real paths if you consider them sensitive.

### Docker / compose (the supported stack)

Every compose file that defines a backend service (dev, staging, prod,
and both cluster nodes) bind-mounts the host model directory
**read-only** at `/app/models` and defaults
`VISION_MODEL_PATH=/app/models/best.onnx` with `AEGIS_MODEL_DIR=/app/models`.
So for `make up` (dev) — and staging/prod alike — the whole procedure is:

1. Put the trained file at `backend/models/best.onnx` on the host
   (see `backend/models/README.md`; gitignored, never committed).
2. Start the stack. No env editing needed.

The model is deliberately **not** baked into the backend image (the
Dockerfiles copy only `app/` + `alembic/`). Overrides, all from the
shell environment before `docker compose up`:

- Different filename: `VISION_MODEL_PATH=/app/models/<name>.onnx`
  (this is the *container-side* path).
- Model directory elsewhere on the host (staging/prod):
  `AEGIS_MODEL_HOST_DIR=/opt/aegis/models`.

If `best.onnx` is absent the backend still boots: the registry logs
`no_trained_model` and vision runs 100% heuristic, exactly as on bare
metal with the env var unset. Two container specifics: the backend
runs as uid 10001, so the file must be world-readable
(`chmod a+r backend/models/best.onnx`); and both backend Dockerfiles
install a pinned `onnxruntime` wheel (only that — not the full `ml`
extra with torch/ultralytics/paddle, which the ONNX path never
imports). `onnxruntime==1.20.1` is declared in `backend/pyproject.toml`
as an optional dependency in the `ml` extra and present in
`backend/poetry.lock` (Phase 42; before that it was named in the extra
without a declaration, so the extra did not provide it), but the
images are built without extras, so they add the single pinned wheel
directly. The Dockerfiles' `ONNXRUNTIME_VERSION` default (1.20.1) must
stay in sync with the pyproject pin; no compose file overrides it.

## Configuration reference

| Setting | Source | Default | Meaning |
|---|---|---|---|
| `VISION_MODEL_PATH` | env | *(unset)* | ONNX model file. Unset/empty/missing → heuristic-only mode. |
| `AEGIS_MODEL_DIR` | env | `backend/models` | Base dir for relative `VISION_MODEL_PATH`. |
| `conf_threshold` | detector config / `detect()` kwarg | `0.25` | Min class confidence kept after decode. |
| `nms_iou` | detector config / `detect()` kwarg | `0.45` | Per-class NMS IoU threshold. |
| `class_filter` | detector config / `detect()` kwarg | `None` (all) | e.g. `["player_knocked"]` to keep only some classes. |
| `max_detections` | detector config | `300` | Cap after NMS, highest-confidence first. |

Runtime deps (all free, CPU-only): `onnxruntime` + OpenCV, both
imported lazily; importing `app.ml` without them works fine. OpenCV
(`opencv-python-headless`) is a core backend dependency.
`onnxruntime==1.20.1` is declared as an optional dependency in the
`ml` extra and locked in `backend/poetry.lock` (Phase 42), so on bare
metal `poetry install --extras ml` provides it (along with the heavy
torch/paddle stack). The Dockerfiles still install the single pinned
`onnxruntime` wheel directly because the images are built without
extras (see Docker / compose above).

## Fallback chain

```
                    ┌─────────────────────────────┐
  BGR frame ───────▶│      ChainedDetector        │
                    │        .detect()            │
                    └──────────────┬──────────────┘
                                   │ 1. trained model
                    ┌──────────────▼──────────────┐
                    │ TrainedDetector (ONNX)      │── boxes found ──▶ return (source=trained_model)
                    │ via VisionModelRegistry     │
                    └──────────────┬──────────────┘
                                   │ missing / raised / found nothing
                    ┌──────────────▼──────────────┐
                    │ Heuristic detector (Phase-14│── result ──▶ return (source=heuristic)
                    │ BaseDetector, injected)     │
                    └──────────────┬──────────────┘
                                   │ missing / raised
                    ┌──────────────▼──────────────┐
                    │ "unknown" empty result      │
                    │ status=NOT_FOUND, count=0,  │
                    │ extra_data.reasons explains │
                    │ which links failed and why  │
                    └─────────────────────────────┘
```

Rules:
- `VisionModelRegistry.has_model()` is a cheap env-var + file check.
  `get_detector(name)` returns a `TrainedDetector` or `None`
  (unknown name or no model) — the caller then uses heuristics.
- `ChainedDetector` never performs worse than heuristics alone: a
  model exception is logged and falls through; a model that finds
  nothing still lets the heuristic run (`require_model_boxes=True`
  by default).
- Every result's `extra_data` records its provenance
  (`chain_source`: `trained_model` | `heuristic` | `none`), so the
  broadcast layer can show which engine answered.

### Which detector names the model backs

`VisionModelRegistry.MODEL_DETECTOR_MAP`:

| name | model classes used | decode |
|---|---|---|
| `fight_detector` | all 7 (`player_shooting`, `player_knocked`, `explosion`, `muzzle_flash`, `blood_effect`, `damage_indicator`, `knock_animation`) | `yolov5` |
| `knock_detector` | `player_knocked`, `knock_animation`, `blood_effect`, `damage_indicator` (the `MODEL_DETECTOR_MAP` class_filter; the config label list is all 7 `DEFAULT_CLASSES`, output is filtered to these 4) | `yolov5` |
| `killfeed` | `killfeed_entry` (single class) | `rfdetr` (shipped default; `yolov8` 2-class panel/entry by explicit override) |

Any other name → `get_detector()` returns `None` (heuristic path).

### The kill-feed hybrid (why not a plain chain)

The kill-feed model is a REGION LOCALISER (boxes), while the
Phase-14 `KillFeedDetector` is a NAME READER (Tesseract OCR). A plain
`ChainedDetector` would be wrong here: a trained box carries no
killer/victim names, so "trained wins" would suppress the OCR events
the broadcast needs.

`app/ml/vision_wiring.py` builds the hybrid instead
(`build_killfeed_detector()`, used by `vision/runtime.py`):

```
  BGR frame ──▶ trained killfeed model (FIRST)
                  │ entry boxes found
                  ▼
              OCR each entry crop (same parse/confidence/dedup
              machinery as the heuristic) ──▶ named events
                  │ model absent / raised / found nothing /
                  │ crops yielded no named events
                  ▼
              plain heuristic whole-region OCR parse (unchanged)
```

The hybrid is a `KillFeedDetector` subclass: same `name`
(`"killfeed"`), same `async detect()` contract, same
`extra_data["events"]` NormalizedEvents — `runtime.py` needs no
contract changes. `extra_data["chain_source"]` records
`"trained_model+ocr"` vs the heuristic path, so operators can see
which engine answered. A real model now exists and is measured
(43/63 @ 0.25 on 360p entry frames, Phase 40 ledger §3), but that
recall is not high enough to drop the whole-region heuristic
fallback, and the model is inert until `VISION_MODEL_PATH` points
at it — the hybrid never trusts the model blindly.

## Result shape contract

`TrainedDetector.detect()` returns `app.ml.detection_result.DetectionResult`,
which mirrors the Phase-14 `vision` result type method-for-method
(`count`, `is_successful`, `get_best_detection()`,
`filter_by_confidence()`, `to_dict()`, plus `DetectionBox` with
`x1/y1/x2/y2/center/area`, `to_tuple()`, `to_xyxy()`, `iou()`,
`contains_point()`). Status follows Phase-14 convention: `SUCCESS`
when ≥1 box, `NOT_FOUND` when empty. The types are defined in
`app/ml` (not imported from `app.vision`) because the vision package
was under concurrent development — same shape, zero import coupling.

## Model-format contract (what the decoder expects)

### Fight model (`decode_mode="yolov5"`)

Produced by `ModelExporter` in this repo; other models must match or
reconfigure `TrainedDetectorConfig`:

- Input: `(1, 3, 640, 640)`, RGB, float32, `/255`, name `input`
  (any name works — the first session input is used).
- Outputs: `output_p3/p4/p5` = `(1, 3*(4+7), H, W)` raw logits,
  strides 8/16/32, anchors from `FightDetectionModel` config.
- Decode: YOLOv5-style — `xy = (sigmoid*2 − 0.5 + grid) * stride`,
  `wh = (sigmoid*2)² * anchor`; confidence = max sigmoid class score
  (no separate objectness head in this model).
- Preprocess letterboxes the BGR frame (keeps aspect ratio, gray
  padding) and maps boxes back to original frame pixels.

### Kill-feed model, shipped default (`decode_mode="rfdetr"`)

RF-DETR export layout (verified against the real `best.onnx`,
Phase 40 ledger §3; decoder in `backend/app/ml/trained_detector.py`):

- Input: `(1, 3, 384, 384)`, RGB, float32, **direct stretch-resize**
  (no letterbox/gray padding) + **ImageNet normalisation**; boxes
  map back to frame coordinates with per-axis scales.
- Outputs: TWO tensors — `dets (1,300,4)` (normalised cxcywh) +
  `labels (1,300,2)` raw logits, background in the last slot.
  Single foreground class `killfeed_entry` (class_id 0); a labels
  width ≠ `len(classes)+1`, or a dets/labels query-count mismatch,
  raises a named `ValueError` instead of silently mislabelling.
- Decode: sigmoid over foreground logits, confidence threshold +
  NMS as configured. Inert while `VISION_MODEL_PATH` is
  unset/missing — heuristic OCR fallback unchanged.

### Kill-feed model, override (`decode_mode="yolov8"`)

Produced by `KillFeedExporter` (`model.export(format="onnx")` on an
ultralytics YOLOv8 model); verified against ultralytics 8.4.182, the
version pinned in `training/requirements-train.txt`:

- Input: `(1, 3, 640, 640)`, RGB, float32, `/255` (first session
  input is used, any name).
- Output: ONE tensor `(1, 4+num_classes, N)` — rows 0..3 are the
  DECODED xyxy box corners in model-input pixels, rows 4.. are the
  sigmoided class scores (ultralytics bakes the DFL box decode and the
  sigmoid into the exported graph). A `(1, N, 4+num_classes)`
  transposed layout is accepted too.
- Decode: confidence = max class score; per-class NMS. No objectness
  head exists in YOLOv8. Classes default to
  `killfeed_panel` / `killfeed_entry` (order = `DatasetConfig.class_names`).

A wrongly-configured decode produces *wrong boxes*, not silence —
visually verify against real frames when swapping models
(`decode_mode="direct"` exists for pre-decoded `(N,6)` outputs).

## Wiring it up (for the integrator)

```python
from app.ml.registry import get_registry
from app.ml.fallback_chain import ChainedDetector
from app.vision.detectors.knock_detector import KnockDetector  # Phase-14

registry = get_registry()
if registry.load_model():          # False + logged when unconfigured
    logger.info("trained vision online", **registry.get_status())

detector = ChainedDetector(
    name="knock",
    trained=registry.get_detector("knock_detector"),  # None → heuristic only
    heuristic=KnockDetector(),
)
result = await detector.detect(frame)   # DetectionResult-shaped, always
```

Health: `GET` some endpoint → `get_registry().get_status()` →
`{"has_model": bool, "mode": "trained"|"heuristic", ...}`.

## What this integration does NOT do

- No training, no dataset handling, no metric computation — that is
  W1/W2's territory (`app/ml/killfeed_detection/`,
  `app/ml/fight_detection/`).
- No accuracy claims. If anyone asks "how accurate is the model",
  the answer lives in the evaluator report, never in this doc.
- No paid APIs, no network calls, no credentials. CPU-only local
  inference.
- No writes outside `app/ml/` + the two config lines above.
