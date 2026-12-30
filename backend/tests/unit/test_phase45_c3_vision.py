"""Phase 45 C3 vision complete-read audit: regression tests (failing-first)."""
import asyncio
import time

import numpy as np
import pytest


# --- capture/resolution_scaler -------------------------------------------
def test_scaler_interpolation_does_not_compound(monkeypatch):
    from app.vision.capture.resolution_scaler import PriorityLevel, ResolutionScaler
    s = ResolutionScaler()
    s.register_feed("a", PriorityLevel.MEDIUM)  # 1280x720
    t = [1000.0]
    monkeypatch.setattr("app.vision.capture.resolution_scaler.time.time", lambda: t[0])
    s.set_priority("a", PriorityLevel.CRITICAL)  # ->1920x1080, 500ms transition
    t[0] += 0.25  # halfway
    first = s.get_current_resolution("a")
    second = s.get_current_resolution("a")  # same instant: must not move
    assert first == second == (1600, 900)


def test_scaler_bitrate_only_priority_change_applies():
    from app.vision.capture.resolution_scaler import PriorityLevel, ResolutionScaler
    s = ResolutionScaler()
    s.register_feed("a", PriorityLevel.CRITICAL)  # bitrate 8
    s.set_priority("a", PriorityLevel.HIGH)  # same res/fps, bitrate 6
    assert s.get_current_bitrate("a") == 6


def test_scaler_optimize_downgrades_lowest_priority_first_and_stops():
    from app.vision.capture.resolution_scaler import (
        PriorityLevel, ResolutionScaler, ScalerConfig)
    cfg = ScalerConfig(total_bandwidth_budget=8.5)
    s = ResolutionScaler(cfg)
    s.register_feed("crit", PriorityLevel.CRITICAL)  # bw 8
    s.register_feed("low", PriorityLevel.LOW)        # bw ~0.21
    s.register_feed("med", PriorityLevel.MEDIUM)     # bw ~1.33 -> total >9
    s.optimize_for_budget()
    # critical feed must be untouched; only enough downgrades to fit
    assert s.allocations["crit"].target_width == 1920
    assert s.allocations["crit"].priority == PriorityLevel.CRITICAL


# --- capture/feed_health_monitor -----------------------------------------
def test_feed_health_latency_average_uses_latency_samples():
    from app.vision.capture.feed_health_monitor import FeedHealthMonitor
    m = FeedHealthMonitor()
    m.register_feed("f")
    m.record_frame_drop("f"); m.record_frame_drop("f"); m.record_frame_drop("f")
    m.record_latency("f", 100.0)
    m.record_latency("f", 300.0)
    assert m.feeds["f"].avg_latency_ms == pytest.approx(200.0)


def test_feed_health_recent_alerts_limit_zero():
    from app.vision.capture.feed_health_monitor import FeedHealthMonitor
    m = FeedHealthMonitor()
    m.alerts.append({"x": 1})
    assert m.get_recent_alerts(0) == []


# --- capture/device_manager ----------------------------------------------
def test_device_manager_needs_restart_clears_when_bgmi_running():
    from app.vision.capture.device_manager import DeviceManager, DeviceStatus
    dm = DeviceManager()
    d = dm.register_device("d1", "phone")
    d.status = DeviceStatus.ONLINE
    d.is_bgmi_running = False
    asyncio.run(dm._check_device_health(d))
    assert d.needs_restart is True
    d.is_bgmi_running = True
    d.current_fps = 30
    asyncio.run(dm._check_device_health(d))
    assert d.needs_restart is False


def test_device_manager_usb_hub_no_duplicate_or_stale_membership():
    from app.vision.capture.device_manager import DeviceManager
    dm = DeviceManager()
    dm.register_device("d1", "phone")
    assert dm.assign_to_usb_hub("d1", "hub1", "1")
    assert dm.assign_to_usb_hub("d1", "hub1", "1")
    assert dm.usb_hubs["hub1"] == ["d1"]
    assert dm.assign_to_usb_hub("d1", "hub2", "2")
    assert dm.usb_hubs["hub1"] == []
    assert dm.usb_hubs["hub2"] == ["d1"]


# --- detectors/healing ----------------------------------------------------
def test_healing_energy_drink_reachable():
    from app.vision.detectors.healing_detector import HealingDetector
    det = HealingDetector()
    # BGR pixel: b=0, g=255, r=255 -> yellow energy drink branch
    assert det._identify_heal_type(np.array([0, 255, 255], dtype=np.uint8)) == "energy_drink"


# --- detectors/hp_bar -----------------------------------------------------
def test_hp_bar_percentage_scales_with_region_not_absolute_200px():
    from app.vision.detectors.hp_bar_detector import HPBarDetector
    det = HPBarDetector()
    # 360p-ish region: width 51px (0.08*640), full-width green bar
    region = np.zeros((216, 51, 3), dtype=np.uint8)
    region[10:16, 0:51] = (0, 255, 0)
    infos = det._detect_hp_bars(region, 0, 0)
    assert infos and infos[0].hp_percentage > 90


def test_hp_knock_threshold_counts_pixels_not_byte_sum():
    from app.vision.detectors.hp_bar_detector import HPBarDetector, HPBarInfo
    det = HPBarDetector()
    region = np.zeros((40, 100, 3), dtype=np.uint8)
    region[0:10, 0:100] = (0, 255, 0)       # green bar
    region[0:1, 0:5] = (0, 0, 255)          # tiny red speck (0.5% of bar)
    info = HPBarInfo(bar_x=0, bar_y=0, bar_width=100, bar_height=10)
    det._detect_knock_state(region, [info], 0, 0)
    assert info.is_knocked is False


# --- detectors/vehicle ----------------------------------------------------
def test_vehicle_coco_mapping():
    from app.vision.detectors.vehicle_detector import VehicleDetector
    det = VehicleDetector()
    assert det._map_class_to_vehicle(8) == "boat"    # COCO 8 = boat
    assert det._map_class_to_vehicle(5) != "boat"    # COCO 5 = bus
    assert det._map_class_to_vehicle(7) == "uaz"     # COCO 7 = truck


def test_vehicle_tracking_speed_and_direction():
    from app.vision.detectors.vehicle_detector import VehicleDetector, VehicleInfo
    det = VehicleDetector()
    v1 = VehicleInfo(vehicle_type="uaz", position_x=100.0, position_y=100.0)
    det._update_tracking([v1])
    det.active_vehicles[v1.tracking_id].timestamp = time.time() - 1.0
    v2 = VehicleInfo(vehicle_type="uaz", position_x=160.0, position_y=100.0)
    det._update_tracking([v2])
    assert v2.speed == pytest.approx(60.0, rel=0.05)
    assert v2.direction == pytest.approx(0.0, abs=1.0)
    assert v2.is_moving is True
    # stationary next frame resets moving
    det.active_vehicles[v1.tracking_id].timestamp = time.time() - 1.0
    v3 = VehicleInfo(vehicle_type="uaz", position_x=160.0, position_y=100.0)
    det._update_tracking([v3])
    assert v3.is_moving is False and v3.speed == pytest.approx(0.0, abs=0.1)


# --- detectors/knock ------------------------------------------------------
def test_knock_substring_names_and_garbage_not_events():
    from app.vision.detectors.knock_detector import KnockDetector
    det = KnockDetector()
    assert det._parse_event("Scout M416 Downtown") is None  # 'out'/'down' substrings
    assert det._parse_event("random ocr garbage") is None
    ev = det._parse_event("Alpha knocked Bravo")
    assert ev is not None and ev.event_type == "knock"


# --- models/yolo_service --------------------------------------------------
class _FakeBoxes:
    def __init__(self):
        self.xywh = [np.array([320.0, 180.0, 128.0, 72.0])]  # center x,y,w,h px
        self.xyxy = [np.array([256.0, 144.0, 384.0, 216.0])]
        self.cls = [0]
        self.conf = [0.9]
    def __len__(self):
        return 1


class _FakeResult:
    boxes = _FakeBoxes()


def test_yolo_parse_center_to_topleft_and_model_names():
    from app.vision.models.yolo_service import YOLOService
    svc = YOLOService()
    svc.model = type("M", (), {"names": {0: "killfeed_entry"}})()
    dets = svc._parse_results([_FakeResult()], (360, 640, 3))
    d = dets[0]
    assert d.class_name == "killfeed_entry"
    assert d.bbox == pytest.approx((256 / 640, 144 / 360, 128 / 640, 72 / 360))
    assert d.bbox_pixels == (256, 144, 128, 72)
    assert d.center == pytest.approx((0.5, 0.5))


# --- inference/gpu_manager ------------------------------------------------
def test_gpu_free_memory_evicts_lowest_priority_first():
    from app.vision.inference.gpu_manager import GPUManager
    gm = GPUManager([0])
    dev = gm.devices[0]
    dev.total_memory_mb = 1000.0; dev.used_memory_mb = 900.0; dev.free_memory_mb = 100.0
    from app.vision.inference.gpu_manager import MemoryAllocation
    dev.allocations["hi"] = MemoryAllocation("hi", "paddleocr", 450.0, priority=90)
    dev.allocations["lo"] = MemoryAllocation("lo", "efficientnet", 450.0, priority=40)
    gm._free_memory(dev, 400.0)
    assert "hi" in dev.allocations and "lo" not in dev.allocations


# --- inference/worker -----------------------------------------------------
def test_worker_pool_wait_returns_completed_task():
    from app.vision.inference.worker import InferenceTask, WorkerPool
    pool = WorkerPool(num_workers=1)
    pool._running = True
    task = InferenceTask(task_id="t1", task_type="detection")
    pool._pending_tasks["t1"] = task

    async def drive():
        collector = asyncio.create_task(pool._collect_results())
        pool.output_queue.put(("t1", {"ok": 1}))
        got = await pool.wait_for_task("t1", timeout=5.0)
        pool._running = False
        collector.cancel()
        return got
    got = asyncio.run(drive())
    assert got is not None and got.result == {"ok": 1} and got.is_complete


def test_worker_submit_all_queues_full_raises_not_silent_drop():
    from app.vision.inference.worker import InferenceTask, WorkerPool
    import multiprocessing as mp
    pool = WorkerPool(num_workers=1)
    pool._running = True
    pool.input_queues = [mp.Queue(maxsize=1)]
    pool.input_queues[0].put_nowait("filler")
    time.sleep(0.2)
    with pytest.raises(RuntimeError):
        asyncio.run(pool.submit_task(InferenceTask(task_id="t2", task_type="detection")))
    assert "t2" not in pool._pending_tasks


# --- post_processors/bbox_utils -------------------------------------------
def test_bbox_aspect_ratio_normalized_and_clip_outside():
    from app.vision.post_processors.bbox_utils import BBoxOperations
    assert BBoxOperations.box_aspect_ratio((0.0, 0.0, 0.2, 0.1)) == pytest.approx(2.0)
    x, y, w, h = BBoxOperations.clip_box((-100.0, 10.0, 50.0, 20.0), 640, 360)
    assert w <= 0 or x + w <= 0  # fully left of frame: no invented in-frame box


def test_bbox_soft_nms_empty():
    from app.vision.post_processors.bbox_utils import BBoxOperations
    assert BBoxOperations.soft_nms([], []) == ([], [])


def test_bbox_merge_chain_uses_grown_box():
    from app.vision.post_processors.bbox_utils import BBoxOperations
    boxes = [(0.0, 0.0, 10.0, 10.0), (5.0, 0.0, 10.0, 10.0), (11.0, 0.0, 10.0, 10.0)]
    merged = BBoxOperations.merge_boxes(boxes, iou_threshold=0.15)
    assert len(merged) == 1


# --- post_processors/coordinate_mapper ------------------------------------
def test_coordinate_mapper_calibration_uses_known_screen_point():
    from app.vision.post_processors.coordinate_mapper import CoordinateMapper
    m = CoordinateMapper()
    assert m.calibrate("erangel", 1920, 1080, (4000.0, 5000.0), (1500, 400))
    sx, sy = m.world_to_screen(4000.0, 5000.0)
    assert (sx, sy) == pytest.approx((1500, 400), abs=2)
    # same world point at half resolution lands at half screen coords
    sx2, sy2 = m.world_to_screen(4000.0, 5000.0, screen_width=960, screen_height=540)
    assert (sx2, sy2) == pytest.approx((750, 200), abs=2)


# --- post_processors/event_extractor --------------------------------------
def test_event_extractor_kill_type_and_recent_limit():
    from app.vision.post_processors.event_extractor import EventExtractor, EventType
    ex = EventExtractor()
    ev = ex.extract_kill_event({"killer_name": "A", "victim_name": "B",
                                "kill_type": "finished", "confidence": 0.9})
    assert ev.event_type == EventType.KILL
    assert ex.extract_kill_event({"killer_name": "A", "victim_name": "C",
                                  "kill_type": "banana", "confidence": 0.9}) is None
    assert ex.get_recent_events(limit=0) == []


def test_event_extractor_position_y_validated_and_recorded():
    from app.vision.post_processors.event_extractor import EventExtractor
    ex = EventExtractor()
    bad = ex.extract_position_event({"player_id": "p1", "world_x": 100.0,
                                     "world_y": 99999.0, "confidence": 0.9})
    assert bad.is_valid is False
    good = ex.extract_position_event({"player_id": "p1", "world_x": 100.0,
                                      "world_y": 200.0, "confidence": 0.9})
    assert good.is_valid and len(ex.recent_events) == 1


# --- inference/batch_processor --------------------------------------------
def test_batch_optimizer_zero_time_no_crash():
    from app.vision.inference.batch_processor import BatchOptimizer
    opt = BatchOptimizer()
    opt.record_batch("m", 4, 0.0)
    assert opt.get_optimal_batch_size("m") >= 1


# --- models/model_registry --------------------------------------------------
def test_model_registry_load_order_cycle_and_missing():
    from app.vision.models.model_registry import ModelRegistry
    reg = ModelRegistry()
    reg.register("a", "yolo"); reg.register("b", "yolo")
    reg.models["a"].depends_on = ["b", "ghost"]
    reg.models["b"].depends_on = ["a"]
    order = reg.get_load_order(["a"])
    assert set(order) == {"a", "b"}


# --- models/bytetrack_service ---------------------------------------------
def test_bytetrack_simple_track_ages_and_single_match():
    from app.vision.models.bytetrack_service import ByteTrackService
    svc = ByteTrackService()
    det = {"bbox_pixels": [100, 100, 50, 50], "confidence": 0.9, "class_name": "player"}
    r1 = svc.update([det, dict(det)])  # same spot twice = two objects, not one twice
    assert len({t.track_id for t in r1.tracked_objects}) == 2
    for _ in range(35):
        svc.update([])
    assert svc.get_active_tracks() == []


# --- models/paddleocr_service ---------------------------------------------
def test_paddle_roi_bbox_offset_to_full_image():
    from app.vision.models.paddleocr_service import PaddleOCRService
    svc = PaddleOCRService()
    svc._is_loaded = True
    class _FakeOCR:
        def ocr(self, img, cls=True):
            return [[[[[10, 5], [60, 5], [60, 25], [10, 25]], ("hello", 0.9)]]]
    svc.ocr = _FakeOCR()
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    res = svc.recognize(img, roi=(100, 50, 200, 100), use_cache=False)
    assert res.lines and res.lines[0].bbox[:2] == (110.0, 55.0)
    # QA: cached result must not leak the first ROI's offset to another
    # ROI with identical crop content.
    svc.recognize(img, roi=(100, 50, 200, 100))
    res2 = svc.recognize(img, roi=(300, 50, 200, 100))
    assert res2.lines[0].bbox[:2] == (310.0, 55.0)


# --- capture/frame_grabber --------------------------------------------------
def test_frame_grabber_reset_reinitialises_counters():
    from app.vision.capture.frame_grabber import (
        FrameGrabber, FrameSource, StreamConfig)
    g = FrameGrabber()
    g.add_source(StreamConfig(source_id="s1", source_type=FrameSource.WEBCAM))
    g.reset()
    assert g._frame_counter["s1"] == 0
    assert g._capture_errors["s1"] == 0


def test_captured_frame_roi_negative_clamped():
    from app.vision.capture.frame_grabber import CapturedFrame, FrameSource
    f = CapturedFrame(frame_id=1, source_id="s", source_type=FrameSource.WEBCAM,
                      image=np.zeros((100, 100, 3), dtype=np.uint8))
    roi = f.get_roi(-50, -50, 60, 60)
    assert roi is not None and roi.shape[:2] == (10, 10)


# --- ingestion_manager ------------------------------------------------------
def test_ingestion_latest_frame_drains_stale():
    from app.vision.ingestion_manager import FrameIngestionManager
    mgr = FrameIngestionManager(source=0, queue_size=10)
    for i in range(5):
        mgr.frame_queue.put({"frame_id": i})
    assert mgr.get_latest_frame()["frame_id"] == 4


# --- detectors/utility ------------------------------------------------------
def test_utility_same_frame_duplicates_do_not_confirm_smoke():
    from app.vision.detectors.utility_detector import UtilityDetector, UtilityInfo
    det = UtilityDetector()
    cand = lambda: UtilityInfo(utility_type="smoke", landing_position=(300.0, 300.0))
    assert det._confirm_smoke([cand(), cand()], now=1000.0) == []


# --- detectors/loot ---------------------------------------------------------
def test_loot_matching_requires_same_type():
    from app.vision.detectors.loot_detector import LootDetector, LootInfo
    det = LootDetector()
    det._update_objects([LootInfo(event_id="a", loot_type="death_box",
                                  position_x=100.0, position_y=100.0)])
    det._update_objects([LootInfo(event_id="b", loot_type="air_drop",
                                  position_x=105.0, position_y=100.0)])
    assert len(det.active_objects) == 2


# --- second wave ------------------------------------------------------------
def test_adb_disconnect_syntax_and_battery_parse():
    from app.vision.capture.adb_controller import ADBController
    ctrl = ADBController()
    cmds = []
    async def fake_run(cmd):
        cmds.append(cmd)
        return "level: 85\ntemperature: 312\nvoltage: abc\n"
    ctrl._run_adb = fake_run
    asyncio.run(ctrl.disconnect_device("192.168.1.5:5555"))
    assert cmds[0] == "disconnect 192.168.1.5:5555"
    info = asyncio.run(ctrl.get_battery_info("s"))
    assert info["level"] == 85 and info["temperature"] == pytest.approx(31.2)


def test_multi_device_thumbnail_tiny_height_and_on_air_status():
    from app.vision.capture.multi_device import MultiDeviceCaptureManager
    mgr = MultiDeviceCaptureManager(max_slots=2)
    mgr._slots[1].serial = "dev1"
    mgr._seen_cache = (time.time(), frozenset({"dev1"}))
    payload = asyncio.run(mgr.set_on_air(1))
    assert payload["feed_status"] != "disconnected"
    # thumbnail of a very wide/short frame must not resize to height 0
    from app.vision.capture.frame_grabber import CapturedFrame, FrameSource
    frame = CapturedFrame(frame_id=1, source_id="x", source_type=FrameSource.ADB_DEVICE,
                          image=np.zeros((10, 10000, 3), dtype=np.uint8))
    mgr._grabber.frame_buffers[mgr._slots[1].source_id] = __import__("collections").deque([frame])
    assert asyncio.run(mgr.thumbnail_jpeg(1))


def test_alive_counter_rejects_implausible_and_invents_no_teams():
    from app.vision.detectors.alive_counter import AliveCounter
    det = AliveCounter()
    class FakeOCR:
        # Phase 46 F: shared OCREngine contract, not PaddleOCR shape.
        name = "fake"
        available = True
        def __init__(self, text): self.text = text
        def read_text(self, roi, whitelist):
            return self.text, 0.9
    region = np.zeros((40, 120, 3), dtype=np.uint8)
    det._ocr_engine = FakeOCR("999")
    det._ocr_tried = True
    assert det._read_counter(region, 0, 0) is None
    det._ocr_engine = FakeOCR("64")
    info = det._read_counter(region, 0, 0)
    assert info is not None and info.players_remaining == 64
    assert info.teams_remaining == 0  # unknown, not players//4 invented


def test_icon_matcher_malformed_manifest_no_crash(tmp_path):
    from app.vision.detectors.icon_matcher import IconMatcher
    (tmp_path / "manifest.json").write_text("[1, 2, 3]")
    m = IconMatcher(icons_dir=str(tmp_path))
    assert m.available is False


def test_model_loader_warmup_shape_and_alloc_leak():
    from app.vision.inference.model_loader import ModelInfo, ModelLoader, ModelRegistry
    reg = ModelRegistry()
    reg.register(ModelInfo(model_name="ocr1", model_type="ocr", input_size=(1920, 1080)))
    shapes = []
    class FakeOCR:
        def ocr(self, img): shapes.append(img.shape)
    loader = ModelLoader(reg, gpu_manager=None)
    asyncio.run(loader._warmup_model("ocr1", FakeOCR(), reg.get("ocr1")))
    assert shapes == [(1080, 1920, 3)]  # input_size is (w, h)
    # allocation released when load fails
    class FakeGPU:
        devices = {}
        def __init__(self): self.deallocated = []
        def allocate_model(self, name, gpu_id=0): return "alloc1"
        def deallocate_model(self, alloc_id, gpu_id=0): self.deallocated.append(alloc_id); return True
    gpu = FakeGPU()
    loader2 = ModelLoader(reg, gpu_manager=gpu)
    loader2._load_by_format = lambda info, gpu_id: (_ for _ in ()).throw(RuntimeError("boom"))
    assert asyncio.run(loader2.load_model("ocr1")) is None
    assert gpu.deallocated == ["alloc1"]


def test_capture_config_roi_zero_frame_and_vote_clamp():
    from app.vision.capture.config import CaptureConfig, load_capture_config
    cfg = CaptureConfig(detector_rois={"d": (0.1, 0.1, 0.5, 0.5)})
    assert cfg.roi_to_pixels("d", 0, 0) is None
    cfg2 = load_capture_config({"AEGIS_MONITOR_VOTE_WINDOW": "3",
                                "AEGIS_MONITOR_VOTE_THRESHOLD": "9"})
    assert cfg2.monitor_vote_threshold <= cfg2.monitor_vote_window


def test_scrcpy_stale_frame_after_process_death():
    from app.vision.capture.scrcpy_capture import ScrcpyCapture
    cap = ScrcpyCapture(serial="s")
    cap._latest_frame = np.zeros((4, 4, 3), dtype=np.uint8)
    cap._process = type("P", (), {"poll": lambda self: 1})()
    assert cap.read_frame() is None


def test_parachute_invalid_inputs_unknown():
    from app.vision.parachute import DropPhase, ParachutePhaseDetector
    det = ParachutePhaseDetector()
    r = det.detect_phase(players_alive=64, kills_so_far=0, match_elapsed_s=-5)
    assert r.phase == DropPhase.UNKNOWN
    r = det.detect_phase(players_alive=999, kills_so_far=0, match_elapsed_s=10)
    assert r.phase == DropPhase.UNKNOWN


def test_hud_alive_nan_confidence_rejected():
    from app.vision.detectors.hud import AliveCountReader, ReadStatus
    class FakeOCR:
        name = "fake"; available = True
        def read_text(self, roi, whitelist): return ("42", float("nan"))
    reader = AliveCountReader(ocr=FakeOCR())
    read = reader.read(np.zeros((360, 640, 3), dtype=np.uint8))
    assert read.status == ReadStatus.UNKNOWN
