"""Phase 46 Batch C: RapidOCR behind OCREngine, roster-constrained names,
resolution-relative detector thresholds.

RapidOCR is NOT installed in the test venv: every RapidOCR test uses an
injected fake engine or a fake module in sys.modules, proving the import
guard + fallback paths. Real-engine accuracy needs labelled frames.
"""
import sys
import types

import cv2
import numpy as np
import pytest

pytestmark = [pytest.mark.unit, pytest.mark.vision]

ROI = np.zeros((40, 160, 3), dtype=np.uint8)


# ---------------------------------------------------------------------------
# RapidOCR engine (fake engine injected; package absent in venv)
# ---------------------------------------------------------------------------

class _FakeRapid:
    """rapidocr_onnxruntime-shaped callable: (result, elapse)."""

    def __init__(self, result):
        self._result = result
        self.seen = None

    def __call__(self, img):
        self.seen = img
        return self._result, [0.01]


def _box(x, y, w=40, h=12):
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


def test_rapidocr_unavailable_without_package():
    from app.vision.detectors.rapidocr_engine import RapidOCREngine
    eng = RapidOCREngine()
    assert eng.name == "rapidocr"
    assert eng.available is False  # not installed in test venv
    assert eng.read_text(ROI, whitelist="abc") is None


def test_rapidocr_reads_lines_in_reading_order_with_mean_confidence():
    from app.vision.detectors.rapidocr_engine import RapidOCREngine
    fake = _FakeRapid([
        [_box(60, 20), "SCOUT", 0.90],
        [_box(5, 2), "Team", 0.80],
    ])
    eng = RapidOCREngine(engine=fake)
    assert eng.available is True
    text, conf = eng.read_text(ROI, whitelist="")
    assert text == "Team SCOUT"
    assert conf == pytest.approx(0.85)


def test_rapidocr_whitelist_filters_digits_and_rejects_empty():
    from app.vision.detectors.rapidocr_engine import RapidOCREngine
    eng = RapidOCREngine(engine=_FakeRapid([[_box(0, 0), "8B7", 0.9]]))
    assert eng.read_text(ROI, whitelist="0123456789") == ("87", pytest.approx(0.9))
    eng2 = RapidOCREngine(engine=_FakeRapid([[_box(0, 0), "ABC", 0.9]]))
    assert eng2.read_text(ROI, whitelist="0123456789") is None


def test_rapidocr_none_result_and_engine_exception_are_none_not_raise():
    from app.vision.detectors.rapidocr_engine import RapidOCREngine
    assert RapidOCREngine(engine=_FakeRapid(None)).read_text(ROI, "") is None

    def boom(img):
        raise RuntimeError("onnx exploded")
    assert RapidOCREngine(engine=boom).read_text(ROI, "") is None


def test_rapidocr_nan_or_out_of_range_confidence_never_promoted():
    from app.vision.detectors.rapidocr_engine import RapidOCREngine
    eng = RapidOCREngine(engine=_FakeRapid([[_box(0, 0), "SCOUT", float("nan")]]))
    assert eng.read_text(ROI, "") is None
    eng2 = RapidOCREngine(engine=_FakeRapid([[_box(0, 0), "SCOUT", 1.7]]))
    text, conf = eng2.read_text(ROI, "")
    assert text == "SCOUT" and conf == 1.0


def test_rapidocr_new_package_result_object_shape():
    from app.vision.detectors.rapidocr_engine import RapidOCREngine
    result = types.SimpleNamespace(
        txts=("Alpha",), scores=(0.75,), boxes=np.array([_box(0, 0)], dtype=float))
    eng = RapidOCREngine(engine=lambda img: result)
    assert eng.read_text(ROI, "") == ("Alpha", pytest.approx(0.75))


def test_select_ocr_engine_rapidocr_falls_back_when_unavailable():
    from app.vision.detectors.hud import select_ocr_engine
    eng = select_ocr_engine(prefer="rapidocr")
    assert eng.name in ("tesseract", "template_digits")  # current OCR fallback
    assert eng.available


def test_select_ocr_engine_rejects_unknown_preference():
    from app.vision.detectors.hud import select_ocr_engine
    with pytest.raises(ValueError):
        select_ocr_engine(prefer="cloud-ocr")


def test_pov_reader_default_prefers_rapidocr_then_tesseract(monkeypatch):
    from app.vision.detectors.pov_reader import POVReader
    # No rapidocr in venv -> current Tesseract default preserved.
    assert POVReader().ocr.name == "tesseract"
    fake_mod = types.ModuleType("rapidocr_onnxruntime")
    fake_mod.RapidOCR = lambda: _FakeRapid([[_box(0, 0), "Alpha", 0.9]])
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", fake_mod)
    assert POVReader().ocr.name == "rapidocr"


# ---------------------------------------------------------------------------
# Roster-constrained name matching: UNKNOWN on mismatch, never a guess
# ---------------------------------------------------------------------------

ROSTER = ["SCOUT", "Alpha", "Bravo", "Delta"]


@pytest.mark.parametrize("ocr,expected", [
    ("SCOUT", "SCOUT"),
    ("scout", "SCOUT"),          # case-insensitive, canonical roster spelling
    ("SC0UT", "SCOUT"),          # one OCR substitution, unique + clear margin
    ("Alph a", "Alpha"),         # whitespace noise
    ("Zulu", None),              # not registered -> UNKNOWN
    ("", None),
    (None, None),
    ("Al", None),                # too short to fuzzy-match safely
])
def test_match_roster_name(ocr, expected):
    from app.vision.detectors.rapidocr_engine import match_roster_name
    assert match_roster_name(ocr, ROSTER) == expected


def test_match_roster_name_ambiguous_is_unknown():
    from app.vision.detectors.rapidocr_engine import (
        UNKNOWN_NAME, match_roster_name, resolve_roster_name)
    # Equidistant from two roster names: never pick one.
    assert match_roster_name("Alphx", ["Alpha", "Alpho"]) is None
    assert resolve_roster_name("Zulu", ROSTER) == UNKNOWN_NAME == "UNKNOWN"
    # Duplicate roster entries are ambiguous even on exact match.
    assert match_roster_name("Alpha", ["Alpha", "alpha"]) is None


def test_pov_reader_roster_constrained_nameplate():
    from app.vision.detectors.pov_reader import POVReader

    class FakeOCR:
        name = "fake"
        available = True

        def __init__(self, text):
            self._text = text

        def read_text(self, roi, whitelist):
            return self._text, 0.95

    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    hit = POVReader(ocr=FakeOCR("SC0UT"), roster_names=ROSTER).read(frame)
    assert hit.nameplate_text == "SCOUT"  # canonical registered name
    miss = POVReader(ocr=FakeOCR("Zulu"), roster_names=ROSTER).read(frame)
    assert miss.nameplate_text is None  # UNKNOWN, never the raw wrong name
    assert miss.detail["nameplate_roster"] == "UNKNOWN"
    # Without a roster the raw read is unchanged (downstream binding).
    raw = POVReader(ocr=FakeOCR("Zulu")).read(frame)
    assert raw.nameplate_text == "Zulu"


# ---------------------------------------------------------------------------
# Resolution-relative thresholds: same relative scene at 360p/720p/1080p
# ---------------------------------------------------------------------------

SCALES = [(360, 640), (720, 1280), (1080, 1920)]  # (h, w)


@pytest.mark.parametrize("h,w", SCALES)
def test_minimap_marker_same_relative_size_all_scales(h, w):
    from app.vision.detectors.minimap_reader import MinimapReader
    reader = MinimapReader()
    mh, mw = round(0.28 * h), round(0.26 * w)  # minimap crop
    minimap = np.zeros((mh, mw, 3), dtype=np.uint8)
    r = max(1, round(3 * h / 1080))  # r=3 marker at 1080p, scaled
    cv2.circle(minimap, (mw // 2, mh // 2), r, (255, 255, 255), -1)
    data = reader._parse_minimap(minimap, 0, 0, w, h)
    assert data.player_positions, f"marker missed at {h}p (r={r})"


@pytest.mark.parametrize("h,w", SCALES)
def test_minimap_zone_ring_same_relative_size_all_scales(h, w):
    from app.vision.detectors.minimap_reader import MinimapReader
    reader = MinimapReader()
    mh, mw = round(0.28 * h), round(0.26 * w)
    minimap = np.zeros((mh, mw, 3), dtype=np.uint8)
    r = round(80 * h / 1080)  # r=80 ring at 1080p crop, scaled
    cv2.circle(minimap, (mw // 2, mh // 2), r, (255, 255, 255),
               max(1, round(3 * h / 1080)))
    data = reader._parse_minimap(minimap, 0, 0, w, h)
    assert data.safe_zone_center is not None, f"ring missed at {h}p (r={r})"
    assert data.safe_zone_radius == pytest.approx(r, abs=max(3, 0.08 * r))


@pytest.mark.parametrize("h,w", SCALES)
def test_loot_same_relative_size_all_scales(h, w):
    from app.vision.detectors.loot_detector import LootDetector
    det = LootDetector()
    s = h / 720  # loot gates were calibrated around the 720p test scene
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    cv2.circle(frame, (w // 4, h // 2), max(1, round(10 * s)), (0, 255, 0), -1)
    assert len(det._detect_death_boxes(frame)) == 1, f"death box missed at {h}p"
    frame2 = np.zeros((h, w, 3), dtype=np.uint8)
    cv2.circle(frame2, (w // 2, h // 3), max(1, round(12 * s)), (0, 0, 255), -1)
    assert len(det._detect_air_drops(frame2)) == 1, f"air drop missed at {h}p"


@pytest.mark.parametrize("h,w", SCALES)
def test_healing_bar_same_relative_size_all_scales(h, w):
    from app.vision.detectors.healing_detector import HealingDetector
    det = HealingDetector()
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    # Heal region x 40-60%, y 50-55%: bar = half region width, 1/6 region height.
    x1, y1 = int(0.40 * w), int(0.50 * h)
    bw, bh = int(0.10 * w), max(2, int(0.05 * h / 6))
    cv2.rectangle(frame, (x1 + 2, y1 + 1), (x1 + 2 + bw, y1 + 1 + bh),
                  (255, 255, 255), -1)
    events = det._detect_heal_progress(frame)
    assert len(events) == 1, f"heal bar missed at {h}p (bw={bw}, bh={bh})"


def test_template_digit_segment_noise_speck_scales_with_roi():
    from app.vision.detectors.hud import TemplateDigitEngine
    eng = TemplateDigitEngine()
    # Same relative glyph (5% x 50% of ROI height) at ROI h=80 and h=240.
    for roi_h, gw, gh in ((80, 4, 40), (240, 12, 120)):
        binary = np.zeros((roi_h, roi_h), dtype=np.uint8)
        cv2.rectangle(binary, (10, 10), (10 + gw, 10 + gh), 255, -1)
        assert len(eng._segment(binary)) == 1
    # A 6x20 speck in a 240px ROI is relatively tiny noise, not a glyph:
    # the old absolute area<25 gate accepted it (120 >= 25).
    binary = np.zeros((240, 240), dtype=np.uint8)
    cv2.rectangle(binary, (10, 10), (15, 29), 255, -1)
    assert eng._segment(binary) == []


@pytest.mark.parametrize("h,w", SCALES)
def test_pov_highlight_border_same_relative_thickness(h, w):
    from app.vision.detectors.pov_reader import POVReader
    # Team-bar card: bar 0.27w x 0.17h, 4 slots. Border 3px at 720p scaled.
    cw, ch = int(0.27 * w / 4), int(0.17 * h)
    card = np.full((ch, cw, 3), 28, dtype=np.uint8)
    t = max(1, round(3 * h / 720))
    cv2.rectangle(card, (0, 0), (cw - 1, ch - 1), (255, 255, 255), t)
    score = POVReader._highlight_score(card)
    assert score > 200, f"highlight diluted at {h}p (t={t}, score={score:.0f})"


@pytest.mark.parametrize("h,w", SCALES)
def test_minimap_pure_noise_no_markers_all_scales(h, w):
    # Relative gates must not reopen the fake-marker flood at low res:
    # the mask-density gate rejects noise colours wholesale.
    from app.vision.detectors.minimap_reader import MinimapReader
    reader = MinimapReader()
    rng = np.random.default_rng(99)
    frame = rng.integers(0, 255, (h, w, 3), dtype=np.uint8)
    mh, mw = round(0.28 * h), round(0.26 * w)
    crop = frame[int(0.70 * h):int(0.70 * h) + mh, int(0.72 * w):int(0.72 * w) + mw]
    data = reader._parse_minimap(crop, 0, 0, w, h)
    assert data.player_positions == {}
