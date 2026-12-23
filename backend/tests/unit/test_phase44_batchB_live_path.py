"""Phase 44 Batch B — live-path logic audit regression tests.

Each test was written against a demonstrated bug (failing first), then
the fix landed in the owned dirs (broadcast/vision/ml/api/core).
"""
import asyncio
import time
from types import SimpleNamespace

import jwt as pyjwt
import numpy as np
import pytest

from app.config import settings


def _mint_raw(payload):
    base = {
        "sub": "u1", "username": "u1", "is_superuser": False,
        "scopes": [], "type": "access",
        "exp": int(time.time()) + 3600, "iat": int(time.time()),
    }
    base.update(payload)
    return pyjwt.encode(
        base, settings.SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )


# ── A. security.decode_token claim validation ────────────────────────

class TestDecodeTokenClaims:
    def test_scopes_string_substring_is_not_admin(self):
        from app.core.security import security_manager
        # scopes as a STRING: "admin" in "notadmin" is True (substring)
        tok = _mint_raw({"scopes": "notadmin"})
        payload = security_manager.decode_token(tok)
        assert payload is None or payload.role != "admin"

    def test_missing_exp_rejected_not_crash(self):
        from app.core.security import security_manager
        tok = _mint_raw({})
        # rebuild without exp
        import jwt as j
        payload = {"sub": "u1", "username": "u1", "type": "access"}
        tok = j.encode(payload, settings.SECRET_KEY.get_secret_value(),
                       algorithm=settings.JWT_ALGORITHM)
        assert security_manager.decode_token(tok) is None

    def test_string_is_superuser_not_admin(self):
        from app.core.security import security_manager
        tok = _mint_raw({"is_superuser": "false"})
        payload = security_manager.decode_token(tok)
        assert payload is None or (payload.role != "admin"
                                   and not payload.is_superuser)

    def test_rate_limit_invalid_window_and_prune(self):
        from app.core.security import SecurityManager
        sm = SecurityManager.__new__(SecurityManager)
        sm._rate_limits = {}
        import threading; sm._rate_limit_lock = threading.Lock()
        # window 0 must not mean unlimited
        assert sm.check_rate_limit("k", max_requests=1, window_seconds=0) in (True, False)
        assert sm.check_rate_limit("k", max_requests=1, window_seconds=0) is False
        assert sm.check_rate_limit("k2", max_requests=0, window_seconds=60) is False


# ── B. deps: API-key break-glass + stale bearer + kill-switch ───────

@pytest.mark.asyncio
async def test_api_key_break_glass_with_stale_bearer_and_killswitch(monkeypatch):
    from fastapi.security import HTTPAuthorizationCredentials
    from app.api import deps
    monkeypatch.setattr(deps.settings, "ADMIN_API_KEYS", ["batchb-key"])
    monkeypatch.setattr(deps.settings, "OPERATOR_LOGIN_DISABLED", True,
                        raising=False)
    bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials="stale.invalid.token")
    payload = await deps.authenticate_checked(bearer, "batchb-key")
    assert payload is not None and payload.role == "admin"


# ── C. ws_sessions user_id 0 ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_ws_sessions_zero_user_id_revoked():
    from app.api import ws_sessions
    ws_sessions.reset_for_tests()
    closed = []
    class WS:
        async def close(self, code=None):
            closed.append(code)
    ws = WS()
    ws_sessions.register(ws, 0)
    assert ws_sessions.user_id_for(ws) == "0"
    n = await ws_sessions.revoke_users([0])
    assert n == 1 and closed == [4403]
    ws_sessions.reset_for_tests()


# ── D. feed token robustness ─────────────────────────────────────────

class TestFeedToken:
    def test_verify_non_ascii_never_raises(self):
        from app.api.v1.video.feed_token import verify_feed_token
        assert verify_feed_token("ft1.éé.sig", secret="s") is False
        assert verify_feed_token("ft1.abc.éé", secret="s") is False

    def test_token_expiry_garbage_returns_none(self):
        from app.api.v1.video.feed_token import token_expiry_iso
        assert token_expiry_iso("ft1.eyJleHAiOiAiYmFkIn0.sig") is None


# ── E. rate-limit exact rules with trailing slash ────────────────────

def test_rate_limit_trailing_slash_auth():
    from app.core.rate_limit_middleware import _match_rule
    assert _match_rule("POST", "/api/v1/auth/token/") == (5, "auth_token")
    assert _match_rule("POST", "/api/v1/video/feed-token/") == (30, "feed_token_mint")


# ── F. killfeed dedup ────────────────────────────────────────────────

class TestKillfeedDedup:
    def _det(self, **cfg):
        from app.vision.detectors.killfeed import KillFeedDetector
        return KillFeedDetector(**cfg)

    def _entry(self, killer="A", victim="B"):
        from app.vision.detectors.killfeed import KillFeedEntry
        return KillFeedEntry(killer=killer, victim=victim,
                             event_type="kill", is_valid=True)

    def test_dedup_scoped_by_match(self):
        det = self._det()
        e = self._entry()
        ev1 = det._entries_to_events([e], "match-1", 1000.0)
        ev2 = det._entries_to_events([e], "match-2", 1001.0)
        assert len(ev1) == 1 and len(ev2) == 1
        # same match still deduped
        assert det._entries_to_events([e], "match-2", 1002.0) == []

    def test_dedup_cap_does_not_evict_duplicate_being_checked(self):
        det = self._det(dedup_max_keys=2)
        assert det._remember(self._entry("A", "B"), 1000.0)
        assert det._remember(self._entry("C", "D"), 1001.0)
        # duplicate of oldest at cap: must stay suppressed
        assert det._remember(self._entry("A", "B"), 1002.0) is False

    def test_dedup_max_keys_zero_no_crash(self):
        det = self._det(dedup_max_keys=0)
        assert det._remember(self._entry(), 1000.0) is True

    def test_crop_region_negative_fractions_clamped(self):
        det = self._det(kill_feed_region=(-0.5, -0.5, -0.1, -0.1))
        frame = np.zeros((100, 100, 3), dtype=np.uint8)
        assert det._crop_region(frame) is None

    def test_reset_clears_dedup(self):
        det = self._det()
        assert det._remember(self._entry(), 1000.0)
        det.reset()
        assert det._remember(self._entry(), 1001.0) is True


# ── G. trained detector decode guards ────────────────────────────────

class TestTrainedDecode:
    def _det(self, **cfg):
        from app.ml.trained_detector import TrainedDetector, TrainedDetectorConfig
        config = TrainedDetectorConfig(decode_mode="direct",
                                       classes=["a", "b"], **cfg)
        return TrainedDetector(config=config)

    def _decode(self, det, rows, **kw):
        out = np.array([rows], dtype=np.float64)
        return det._decode_outputs(
            [out], (1.0, 1.0), (0.0, 0.0), frame_width=640,
            frame_height=360, conf_threshold=0.25, nms_iou=0.45,
            class_filter=kw.get("class_filter"))

    def test_negative_class_id_not_last_class(self):
        boxes, labels, _ = self._decode(self._det(), [[10, 10, 50, 50, 0.9, -1]])
        assert boxes == [] and labels == []

    def test_nan_box_and_inf_conf_dropped(self):
        boxes, _, _ = self._decode(self._det(), [
            [np.nan, 10, 50, 50, 0.9, 0],
            [10, 10, 50, 50, np.inf, 0],
            [10, 10, 50, 50, 0.9, 1],
        ])
        assert len(boxes) == 1

    def test_max_detections_negative_is_zero(self):
        boxes, _, _ = self._decode(
            self._det(max_detections=-1),
            [[10, 10, 50, 50, 0.9, 0], [100, 100, 150, 150, 0.8, 0]])
        assert boxes == []

    def test_empty_class_filter_keeps_none(self):
        boxes, _, _ = self._decode(
            self._det(), [[10, 10, 50, 50, 0.9, 0]], class_filter=[])
        assert boxes == []

    def test_unknown_decode_mode_raises(self):
        det = self._det()
        det.config.decode_mode = "yolov9-typo"
        with pytest.raises(ValueError):
            self._decode(det, [[10, 10, 50, 50, 0.9, 0]])

    def test_yolov8_empty_no_crash(self):
        from app.ml.trained_detector import TrainedDetector, TrainedDetectorConfig
        det = TrainedDetector(config=TrainedDetectorConfig(
            decode_mode="yolov8", classes=["a", "b"]))
        boxes, labels, confs = det._decode_outputs(
            [np.zeros((1, 6, 0))], (1.0, 1.0), (0.0, 0.0),
            frame_width=640, frame_height=360, conf_threshold=0.25,
            nms_iou=0.45, class_filter=None)
        assert boxes == []

    def test_rfdetr_named_dets_wrong_width_raises(self):
        from app.ml.trained_detector import TrainedDetector, TrainedDetectorConfig
        det = TrainedDetector(config=TrainedDetectorConfig(
            decode_mode="rfdetr", classes=["killfeed_entry"]))
        det._output_names = ["dets", "labels"]
        with pytest.raises(ValueError):
            det._decode_rfdetr([np.zeros((1, 3, 5)), np.zeros((1, 3, 2))])


# ── H. fallback chain ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fallback_set_config_isolated_and_tag_fresh():
    from app.ml.fallback_chain import ChainedDetector
    from app.ml.detection_result import DetectionResult, DetectionBox

    class Bad:
        def set_config(self, **kw):
            raise RuntimeError("boom")
    seen = {}
    class Good:
        def set_config(self, **kw):
            seen.update(kw)
        async def detect(self, frame, **kw):
            return DetectionResult(
                detector_name="g", boxes=[DetectionBox(0, 0, 1, 1)],
                labels=["x"], confidences=[0.9],
                extra_data={"chain_source": "stale"})
    chain = ChainedDetector(trained=Bad(), heuristic=Good())
    chain.set_config(conf_threshold=0.5)  # must not raise / must reach Good
    assert seen == {"conf_threshold": 0.5}
    # trained Bad has no detect -> AttributeError -> heuristic wins,
    # and its stale chain_source is overwritten with the truth
    result = await chain.detect(None)
    assert result.extra_data["chain_source"] == "heuristic"


# ── I. registry stale session ────────────────────────────────────────

def test_registry_reloads_when_env_path_changes(tmp_path, monkeypatch):
    from app.ml.registry import VisionModelRegistry
    a = tmp_path / "a.onnx"; a.write_bytes(b"a")
    b = tmp_path / "b.onnx"; b.write_bytes(b"b")
    reg = VisionModelRegistry(model_dir=str(tmp_path))
    monkeypatch.setenv("VISION_MODEL_PATH", str(a))
    loaded = []
    def fake_load(path=None, **kw):
        loaded.append(str(path or reg.resolve_model_path()))
        reg._session = object()
        reg._model_path = reg.resolve_model_path()
        return True
    monkeypatch.setattr(reg, "load_model", fake_load)
    assert reg.get_detector("killfeed") is not None
    monkeypatch.setenv("VISION_MODEL_PATH", str(b))
    det = reg.get_detector("killfeed")
    assert det is not None and det.model_path == str(b)
    assert len(loaded) == 2


# ── J. vision wiring hybrid crop robustness ──────────────────────────

@pytest.mark.asyncio
async def test_hybrid_nan_box_falls_back_to_heuristic():
    from app.ml.vision_wiring import build_killfeed_detector
    from app.ml.detection_result import DetectionResult, DetectionBox

    class Trained:
        async def detect(self, frame, **kw):
            return DetectionResult(
                detector_name="t",
                boxes=[DetectionBox(float("nan"), 0, 100, 20,
                                    confidence=0.9, label="killfeed_entry")],
                labels=["killfeed_entry"], confidences=[0.9])
    det = build_killfeed_detector(trained=Trained())
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    result = await det.detect(frame)  # must not raise
    assert result is not None


# ── K. event bus ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_event_bus_resubscribe_replaces_types_and_filter_isolation():
    from app.core.event_bus import EventBus
    bus = EventBus()
    bus._running = True
    bus._transport = "memory"
    got = []
    async def cb(record):
        got.append(record.event.event_type)
    bus.subscribe("s1", cb, ["kill_event"])
    bus.subscribe("s1", cb, ["zone_event"])  # replace, not accumulate
    await bus.publish("kill_event", {})
    assert got == []
    await bus.publish("zone_event", {})
    assert got == ["zone_event"]
    # a raising filter must not block other subscribers / publish
    def bad_filter(event):
        raise RuntimeError("filter boom")
    bus.subscribe("s2", cb, ["zone_event"], filter_func=bad_filter)
    got.clear()
    eid = await bus.publish("zone_event", {})
    assert eid is not None and got == ["zone_event"]


@pytest.mark.asyncio
async def test_event_bus_caps_and_pagination_boundaries():
    from app.core.event_bus import EventBus, BaseEvent, EventRecord
    bus = EventBus()
    bus.max_dead_letter_queue = 0
    bus._add_to_dead_letter(EventRecord(event=BaseEvent(event_type="x")), "e")
    assert bus._dead_letter_queue == []
    bus.max_history_per_match = 0
    bus._add_to_history("m", EventRecord(event=BaseEvent(event_type="x")))
    assert bus._event_history.get("m", []) == []
    bus._event_history["m"] = [
        EventRecord(event=BaseEvent(event_type="x")) for _ in range(3)]
    assert await bus.get_match_events("m", limit=-1) == []
    assert len(await bus.get_match_events("m", limit=2, offset=-5)) == 2


# ── L. multi-feed gate commit-after-ingest + slot regex ─────────────

@pytest.mark.asyncio
async def test_multi_feed_gate_not_committed_on_ingest_failure():
    from app.vision.multi_feed_monitor import MultiFeedMonitorService
    calls = {"n": 0}
    async def flaky_ingest(event):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("bus down")
        return "id"
    svc = MultiFeedMonitorService(ingest=flaky_ingest)
    ev = SimpleNamespace(event_type="kill",
                         payload={"dedup_key": "k1"}, player="A", victim="B")
    assert await svc._emit_events("src", [ev], 1000.0) == []
    # retry of the same fact must NOT be suppressed as duplicate
    emitted = await svc._emit_events("src", [ev], 1001.0)
    assert len(emitted) == 1


def test_slot_from_source_id_anchored():
    from app.vision.multi_feed_monitor import slot_from_source_id
    assert slot_from_source_id("aegis-observer-slot-03") == 3
    assert slot_from_source_id("aegis-observer-slot-123") is None
    assert slot_from_source_id("x-aegis-observer-slot-3junk") is None


# ── M. runtime same-pass confirmation + healing throttle ─────────────

def _runtime_service():
    from app.vision.runtime import VisionCaptureService
    async def ingest(event):
        return "id"
    return VisionCaptureService(ingest=ingest)


def _result(name, extra):
    from app.vision.capture.pipeline import PipelineResult, DetectorOutcome
    res = PipelineResult(frame_id=1, source_id="s")
    res.outcomes[name] = DetectorOutcome(
        detector_name=name, status="success",
        result_dict={"status": "success", "extra": extra})
    return res


def test_runtime_loot_same_pass_duplicates_do_not_confirm():
    svc = _runtime_service()
    from app.vision.runtime import _feed_schemas
    schemas = _feed_schemas()
    obj = {"type": "crate", "position": [100.0, 100.0], "confidence": 0.9}
    events = svc._extract_loot_events(
        schemas, _result(svc._loot.name, {"objects": [obj, dict(obj)]}))
    assert events == []  # one pass, however many duplicate boxes


def test_runtime_utility_same_pass_duplicates_do_not_confirm():
    svc = _runtime_service()
    from app.vision.runtime import _feed_schemas
    schemas = _feed_schemas()
    det = {"type": "smoke", "position": [100.0, 100.0], "confidence": 0.9}
    events = svc._extract_utility_events(
        schemas, _result(svc._utility.name, {"events": [det, dict(det)]}))
    assert events == []


def test_runtime_healing_throttle_per_type():
    svc = _runtime_service()
    from app.vision.runtime import _feed_schemas
    schemas = _feed_schemas()
    events = svc._extract_healing_events(schemas, _result(
        svc._healing.name, {"events": [
            {"type": "bandage", "progress": 0.1, "confidence": 0.9},
            {"type": "medkit", "progress": 0.1, "confidence": 0.9},
        ]}))
    assert {e.payload["heal_type"] for e in events} == {"bandage", "medkit"}


# ── N. director camera serialization ─────────────────────────────────

@pytest.mark.asyncio
async def test_director_camera_writes_serialized(monkeypatch):
    import importlib
    dmod = importlib.import_module('app.api.v1.director.router')
    from app.api.v1.director.schemas import CameraRequest
    order = []
    async def set_camera(slot, updated_by=None):
        order.append(("cam-start", slot))
        await asyncio.sleep(0.02)
        order.append(("cam-end", slot))
        return {"active_camera": slot}
    async def set_on_air(slot, set_by=None):
        order.append(("onair", slot))
        return {}
    monkeypatch.setattr(dmod.director_service, "set_camera", set_camera)
    import app.api.v1.video.router as vmod
    monkeypatch.setattr(vmod.multi_device_manager, "set_on_air", set_on_air)
    user = SimpleNamespace(username="op")
    await asyncio.gather(
        dmod.set_director_camera(CameraRequest(slot=3), user=user),
        dmod.set_director_camera(CameraRequest(slot=5), user=user),
    )
    # pairs must not interleave: cam+onair of one request stay together
    assert order in (
        [("cam-start", 3), ("cam-end", 3), ("onair", 3),
         ("cam-start", 5), ("cam-end", 5), ("onair", 5)],
        [("cam-start", 5), ("cam-end", 5), ("onair", 5),
         ("cam-start", 3), ("cam-end", 3), ("onair", 3)],
    )


# ── O. cache decorator with async func ───────────────────────────────

@pytest.mark.asyncio
async def test_cache_decorator_async_function():
    from app.core.cache import CacheManager
    cm = CacheManager()
    store = {}
    class FakeRedis:
        async def get(self, k):
            return store.get(k)
        async def setex(self, k, ttl, v):
            store[k] = v
    cm._redis = FakeRedis()
    calls = {"n": 0}
    @cm.cached(ttl=60)
    async def fetch(x):
        calls["n"] += 1
        return {"x": x}
    assert await fetch(7) == {"x": 7}
    assert await fetch(7) == {"x": 7}
    assert calls["n"] == 1


# ── P. detection result helpers (ml + vision copies) ─────────────────

def test_detection_result_filter_and_best_mismatched_lists():
    from app.ml.detection_result import (
        DetectionResult, DetectionBox, DetectionStatus)
    res = DetectionResult(
        detector_name="d", status=DetectionStatus.SUCCESS,
        boxes=[DetectionBox(0, 0, 1, 1, confidence=0.2, label="a"),
               DetectionBox(0, 0, 1, 1, confidence=0.95, label="b")],
        labels=["a"], confidences=[0.2])
    assert res.get_best_detection().label == "b"
    filtered = res.filter_by_confidence(0.5)
    assert [b.label for b in filtered.boxes] == ["b"]
    empty = res.filter_by_confidence(0.99)
    assert empty.boxes == [] and empty.status == DetectionStatus.NOT_FOUND


# ── Q. Batch E fold-in: gpu_manager / evaluator py311 / F401+F541 guard ──

def test_gpu_device_can_allocate_is_callable_method():
    # Load the module file directly: app.vision.__init__ chains into
    # inference.worker -> torch, absent from the test venv.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "gpu_manager_under_test", "app/vision/inference/gpu_manager.py")
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "app.vision.inference"
    spec.loader.exec_module(mod)
    GPUDevice, MemoryAllocation = mod.GPUDevice, mod.MemoryAllocation
    dev = GPUDevice(device_id=0, total_memory_mb=1000.0, free_memory_mb=1000.0)
    assert dev.can_allocate(100.0) is True       # 10% buffer: 110 <= 1000
    assert dev.can_allocate(1000.0) is False     # 1100 > 1000
    alloc = MemoryAllocation(allocation_id="a1", model_name="m", memory_mb=100.0)
    assert dev.allocate(alloc) is True
    assert dev.used_memory_mb == 100.0


def test_killfeed_evaluator_parses_on_py311_and_markdown_warnings():
    import ast
    from pathlib import Path
    src = Path("app/ml/killfeed_detection/evaluator.py").read_text()
    ast.parse(src, feature_version=(3, 11))  # declared runtime target
    from app.ml.killfeed_detection.evaluator import EvalReport
    rep = EvalReport(weights="w.pt", split="val", num_images=3, classes=[],
                     mean_map50=0.0, mean_map50_95=0.0, mean_precision=0.0,
                     mean_recall=0.0, total_tp=0, total_fp=0, total_fn=0,
                     inference_ms_per_image=1.0, fps=1000.0, eval_seconds=0.1,
                     warnings=["careful"])
    md = rep.to_markdown()
    assert "**Warnings:**\n- careful\n" in md


def test_no_unused_imports_or_placeholderless_fstrings_in_owned_dirs():
    """F401/F541 guard extended to broadcast/vision/ml/api/core (Batch E).

    Scope-aware (Phase 44 QA round): a name used in one scope no longer
    masks an unused import of the same name in another. Module-level
    imports may be used anywhere; function-local imports must be used
    inside that function (nested closures included); imports inside an
    ``if __name__ == "__main__":`` block must be used inside that block
    (nested def/class bodies excluded — they have their own scope).
    Remaining limit, honestly: name-based within a scope, so a same-name
    local/parameter assignment can still mask an unused import, and
    attribute-only re-export via ``__init__`` is exempt by design.
    """
    import ast
    import re
    from pathlib import Path
    problems = []

    def names_in(node, prune_defs=False):
        out, stack = set(), [node]
        while stack:
            n = stack.pop()
            if prune_defs and n is not node and isinstance(
                    n, (ast.FunctionDef, ast.AsyncFunctionDef,
                        ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(n, ast.Name):
                out.add(n.id)
            stack.extend(ast.iter_child_nodes(n))
        return out

    def is_main_block(node):
        return (isinstance(node, ast.If)
                and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name)
                and node.test.left.id == "__name__")

    for root in ("broadcast", "vision", "ml", "api", "core"):
        for path in sorted(Path("app", root).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            text = path.read_text()
            tree = ast.parse(text)
            noqa_lines = {i for i, ln in enumerate(text.splitlines(), 1)
                          if "noqa: F401" in ln}  # deliberate availability probes
            strings = [n.value for n in ast.walk(tree)
                       if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            fmt_specs = {id(n.format_spec) for n in ast.walk(tree)
                         if isinstance(n, ast.FormattedValue) and n.format_spec}
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr) and id(node) not in fmt_specs \
                        and node.values and all(
                            isinstance(v, ast.Constant) for v in node.values):
                    problems.append(f"{path}:{node.lineno} F541")
            if path.name == "__init__.py":
                continue  # re-export surface

            def check(node, used):
                if node.lineno in noqa_lines:
                    return
                if isinstance(node, ast.Import):
                    pairs = [((a.asname or a.name).split(".")[0], a.name)
                             for a in node.names]
                elif isinstance(node, ast.ImportFrom) \
                        and node.module != "__future__":
                    pairs = [(a.asname or a.name, a.name)
                             for a in node.names if a.name != "*"]
                else:
                    return
                for name, shown in pairs:
                    if name not in used and not any(
                            re.search(rf"\b{name}\b", s) for s in strings):
                        problems.append(f"{path}:{node.lineno} F401 {shown}")

            def visit(node, used):
                # used = names visible to imports directly in this scope
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, (ast.FunctionDef,
                                          ast.AsyncFunctionDef)):
                        visit(child, names_in(child))
                    elif isinstance(child, ast.ClassDef):
                        visit(child, names_in(child))
                    elif is_main_block(child):
                        visit(child, names_in(child, prune_defs=True))
                    elif isinstance(child, (ast.Import, ast.ImportFrom)):
                        check(child, used)
                    else:
                        visit(child, used)

            visit(tree, names_in(tree))
    assert problems == []


# ── R. Phase 44 QA round: cache fail-closed, exp overflow, priority ──

@pytest.mark.asyncio
async def test_cache_exists_and_increment_fail_closed_when_redis_down():
    from app.core.cache import CacheManager
    cm = CacheManager()  # _redis is None: never connected / Redis down
    assert await cm.exists("k") is False
    assert await cm.increment("k") == 0

    class DownRedis:
        async def exists(self, k):
            raise ConnectionError("redis down")
        async def incrby(self, k, amount):
            raise ConnectionError("redis down")
    cm._redis = DownRedis()
    assert await cm.exists("k") is False
    assert await cm.increment("k", 5) == 0


class TestDecodeTokenExpOverflow:
    def test_huge_future_exp_rejected_not_crash(self):
        from app.core.security import security_manager
        tok = _mint_raw({"exp": 1e30})
        assert security_manager.decode_token(tok) is None

    def test_huge_negative_exp_rejected_not_crash(self):
        from app.core.security import security_manager
        tok = _mint_raw({"exp": -1e30})
        assert security_manager.decode_token(tok) is None


@pytest.mark.asyncio
async def test_event_bus_higher_priority_subscriber_runs_first():
    """Priority, not registration order or subscriber name, decides.

    Names and registration order are both arranged so the OLD dispatch
    (registration order) would run lo first; removing the priority
    sort in _dispatch_to_subscribers must fail this test.
    """
    from app.core.event_bus import EventBus
    for event_type, registrations in (
        # lo registered first, alphabetically first name, lowest priority
        ("zone_event", [("aaa_lo", -5), ("mmm_mid", 0), ("zzz_hi", 10)]),
        # reverse registration order, names inverted vs priority
        ("kill_event", [("aaa_hi", 10), ("mmm_mid", 0), ("zzz_lo", -5)]),
    ):
        bus = EventBus()
        bus._running = True
        bus._transport = "memory"
        order = []

        def make_cb(label):
            async def cb(record):
                order.append(label)
            return cb

        for sid, priority in registrations:
            bus.subscribe(sid, make_cb(sid), [event_type],
                          priority=priority)
        await bus.publish(event_type, {})
        expected = [sid for sid, _ in sorted(
            registrations, key=lambda r: -r[1])]
        assert order == expected
