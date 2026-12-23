"""Phase 45 C4: ml/ + training/ + ai/ complete-read audit regression tests.

Each test pins a bug found reading the chunk line by line. Written
failing-first against HEAD 4ca5909.
"""
import json
import math
import os

import pytest


# ---------------------------------------------------------------- ai layer
class _Wrapper:
    pass


def _registered(tmp_path, metadata):
    from app.ai.model_registry import ModelRegistry, SelfTrainedModel

    class W(SelfTrainedModel):
        def load(self, path):
            pass

        def generate(self, prompt, **kwargs):
            return "ok"

        def metadata(self):
            if isinstance(metadata, Exception):
                raise metadata
            return metadata

    ckpt = tmp_path / "m.pt"
    ckpt.write_bytes(b"x")
    reg = ModelRegistry()
    reg.register("m", str(ckpt), W())
    return reg.as_provider("m")


def test_self_trained_translation_not_claimed_by_default(tmp_path):
    # No capabilities declared -> must NOT claim translation ability.
    assert _registered(tmp_path, {}).supports_translation is False
    assert _registered(tmp_path, {"capabilities": {"translation": True}}).supports_translation is True


def test_self_trained_translation_survives_bad_metadata(tmp_path):
    assert _registered(tmp_path, RuntimeError("boom")).supports_translation is False
    assert _registered(tmp_path, None).supports_translation is False
    assert _registered(tmp_path, {"capabilities": None}).supports_translation is False


# ------------------------------------------------------- commentary context
def test_context_prompt_has_no_fabricated_hp_armor():
    from app.ml.commentary.prompt_templates.context_builder import CommentaryContext

    ctx = CommentaryContext().to_prompt_context()
    assert ctx["hp"] != 100
    assert ctx["armor"] != 100


def test_context_builder_no_fabricated_defaults():
    from app.ml.commentary.prompt_templates.context_builder import ContextBuilder

    b = ContextBuilder()
    ctx = b.build_context("clutch_start", {})
    assert ctx.clutch_type == ""          # was fabricated "1v4"
    assert ctx.enemies_remaining == 0     # was fabricated 4
    assert ctx.teams_alive == 0           # unknown, was fabricated 16
    assert ctx.players_alive == 0         # was teams_alive * 4
    fight = b.build_context("fight_start", {})
    assert fight.fight_intensity == 0     # was fabricated 50
    zone = b.build_context("zone_update", {})
    assert zone.kill_count == 0           # was 1 for every event type


# ------------------------------------------------------------ datasets W1
def test_load_timestamps_rejects_nonfinite_and_nonzero_start(tmp_path):
    from app.ml.datasets.auto_labeler import load_timestamps

    p = tmp_path / "ts.csv"
    p.write_text("frame_idx,epoch_ts\n0,100.0\n1,nan\n")
    with pytest.raises(ValueError):
        load_timestamps(str(p))
    p.write_text("frame_idx,epoch_ts\n5,100.0\n6,100.1\n")
    with pytest.raises(ValueError):
        load_timestamps(str(p))


def test_load_events_rejects_bool_nan_ts_and_nondict_payload(tmp_path):
    from app.ml.datasets.auto_labeler import load_events

    p = tmp_path / "ev.jsonl"
    p.write_text("\n".join([
        json.dumps({"event_type": "kill", "ts": True}),
        json.dumps({"event_type": "kill", "ts": float("nan")}),
        json.dumps({"event_type": "kill", "ts": 1.0, "payload": "oops"}),
        json.dumps({"event_type": "kill", "ts": 2.0, "payload": {}}),
    ]))
    events, bad = load_events(str(p))
    assert len(events) == 1
    assert bad == 3


def test_join_rejects_negative_window():
    from app.ml.datasets.auto_labeler import join_events_to_frames

    with pytest.raises(ValueError):
        join_events_to_frames([], [(0, 1.0)], window_s=-1.0)


def test_recorder_empty_source_preserves_existing_files(tmp_path):
    from app.ml.datasets.recorder import record_match

    video = tmp_path / "match_M1.mp4"
    ts = tmp_path / "timestamps.csv"
    video.write_bytes(b"previous recording")
    ts.write_text("frame_idx,epoch_ts\n0,1.0\n")
    with pytest.raises(RuntimeError):
        record_match("M1", str(tmp_path), frame_source=iter([]))
    assert video.read_bytes() == b"previous recording"
    assert "0,1.0" in ts.read_text()


# ---------------------------------------------------------- player profiling
def test_elo_self_match_rejected_and_overflow_safe():
    from app.ml.player_profiling.skill_rating import RatingStore, expected_score, update_rating

    store = RatingStore()
    with pytest.raises(ValueError):
        store.record_match("p1", "p1", 1.0)
    assert expected_score(0.0, 1_000_000.0) == pytest.approx(0.0)
    assert expected_score(1_000_000.0, 0.0) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        update_rating(1000, 1000, 1.0, k_factor=float("nan"))
    store.record_match("a", "b", 1.0)
    assert store.leaderboard(top_n=0) == []
    assert store.leaderboard(top_n=-1) == []


def test_kmeans_rejects_degenerate_input():
    from app.ml.player_profiling.clustering import fit, normalize

    with pytest.raises(ValueError):
        fit([[0.0], [1.0]], k=1, max_iter=0)   # was: labels [-1,-1], fake inertia
    with pytest.raises(ValueError):
        fit([[], []], k=1)
    with pytest.raises(ValueError):
        fit([[float("nan")], [1.0]], k=1)
    with pytest.raises(ValueError):
        normalize([[], []])


def test_playstyle_top10_rate_in_per_match_mode():
    from app.ml.player_profiling.playstyle_classifier import extract_features

    # No matches_played => per-match values; top10 given as a rate.
    feat = extract_features({"kills": 1.0, "avg_survival_min": 25.0, "top10": 0.5})
    assert feat.top10_rate == pytest.approx(0.5)
    feat = extract_features({"matches_played": 10, "top10": 25})
    assert feat.top10_rate <= 1.0
    with pytest.raises(ValueError):
        extract_features({"matches_played": -3})


# --------------------------------------------------------------- prediction
def test_ensemble_weighted_average_actually_averages():
    from app.ml.prediction.ensemble import EnsembleConfig, ModelEnsemble

    ens = ModelEnsemble(EnsembleConfig(min_models_required=2))
    ens.add_model("a", lambda f: 10.0, weight=1.0)
    ens.add_model("b", lambda f: 20.0, weight=3.0)
    pred = ens.predict(None)
    assert pred.prediction == pytest.approx(17.5)


def test_ensemble_probabilities_from_any_model_and_fallback_fn():
    from types import SimpleNamespace

    from app.ml.prediction.ensemble import EnsembleConfig, ModelEnsemble

    class M:
        def __init__(self, probs):
            self._p = probs

        def predict(self, f):
            return SimpleNamespace(confidence=0.9, probabilities=self._p)

    ens = ModelEnsemble(EnsembleConfig(min_models_required=2))
    ens.add_model("a", M(None))
    ens.add_model("b", M({"x": 0.8, "y": 0.2}))
    pred = ens.predict(None)
    assert pred.probabilities is not None
    assert pred.prediction == "x"

    # Fallback (below min models) must honour predict_fn, not call model().
    ens2 = ModelEnsemble(EnsembleConfig(min_models_required=2))
    ens2.add_model("only", M({"x": 1.0}))
    pred2 = ens2.predict(None)
    assert pred2.models_used == 1
    assert pred2.prediction is not None


def test_ensemble_unsupported_method_not_silently_weighted():
    from app.ml.prediction.ensemble import EnsembleConfig, EnsembleMethod, ModelEnsemble

    ens = ModelEnsemble(EnsembleConfig(method=EnsembleMethod.STACKING, min_models_required=1))
    ens.add_model("a", lambda f: 1.0)
    with pytest.raises(ValueError):
        ens.predict(None)


def test_survival_probabilities_coherent_and_labelled():
    from app.ml.prediction.survival_model import SurvivalFeatures, SurvivalModel

    model = SurvivalModel()
    pred = model.predict(SurvivalFeatures(
        players_alive=1, hp_percent=5.0, in_zone=False, nearby_enemies=8,
        is_fighting=True, teams_alive=2,
    ))
    assert pred.win_probability <= pred.top3_probability <= pred.top5_probability <= pred.top10_probability
    assert 1 <= pred.estimated_placement <= 2
    assert 0.0 <= pred.confidence <= 1.0
    assert "heuristic" in pred.model_name  # honest label, no fake Cox/XGBoost


def test_safe_ratio_finite_and_unknown_normalizer_raises():
    import numpy as np

    from app.ml.prediction.feature_engineering import FeatureConfig, FeatureEngineer

    fe = FeatureEngineer()
    assert math.isfinite(fe._safe_ratio(10.0, 0.0))
    bad = FeatureEngineer(FeatureConfig(normalization_method="bogus"))
    with pytest.raises(ValueError):
        bad.fit_normalizer(np.zeros((2, 2)))


def test_fight_outcome_top_factors_team_b_high_ground_and_bad_probs():
    from app.ml.prediction.fight_outcome_model import (
        FightFeatures,
        FightOutcomeModel,
        FightOutcomeUnavailable,
    )

    model = FightOutcomeModel()
    pred = model.predict(FightFeatures(team_b_has_high_ground=True))
    assert any(f["advantage"] == "Team B" for f in pred.top_factors)

    class BadModel:
        def predict_proba(self, X):
            return [[float("nan"), 0.5, 0.0]]

    model.model = BadModel()
    with pytest.raises(FightOutcomeUnavailable):
        model.predict(FightFeatures(fight_id="f1"))


# ---------------------------------------------------------- killfeed dataset
def _kf_dataset(tmp_path, rows, class_names=("killfeed_entry",)):
    from app.ml.killfeed_detection.dataset import DatasetConfig, KillFeedDataset

    root = tmp_path / "ds"
    (root / "frames").mkdir(parents=True)
    from PIL import Image

    for name in {r[0] for r in rows}:
        Image.new("RGB", (200, 100)).save(root / "frames" / name)
    lines = ["image_path,x_min,y_min,x_max,y_max,class_name,split,width,height"]
    for name, box, split in rows:
        coords = ",".join(str(v) for v in box) if box else ",,,"
        lines.append(f"frames/{name},{coords},killfeed_entry,{split},200,100")
    (root / "manifest.csv").write_text("\n".join(lines) + "\n")
    ds = KillFeedDataset(DatasetConfig(class_names=list(class_names)))
    return ds, str(root)


def test_killfeed_box_fully_outside_frame_dropped(tmp_path):
    ds, root = _kf_dataset(tmp_path, [("a.jpg", (-100, 10, -10, 50), "train"),
                                      ("b.jpg", (10, 10, 60, 50), "train")])
    records, _ = ds.load(root)
    assert len(records) == 1
    assert records[0].image_path.endswith("b.jpg")


def test_killfeed_same_image_conflicting_splits_rejected(tmp_path):
    ds, root = _kf_dataset(tmp_path, [("a.jpg", (10, 10, 60, 50), "train"),
                                      ("a.jpg", (70, 10, 120, 50), "val")])
    with pytest.raises(Exception):
        ds.load(root)


def test_killfeed_background_overlapping_boxed_image_not_leaked(tmp_path):
    ds, root = _kf_dataset(tmp_path, [("a.jpg", (10, 10, 60, 50), "train"),
                                      ("a.jpg", None, "train"),
                                      ("b.jpg", (10, 10, 60, 50), "val")])
    ds.load(root)
    assert not any(p.endswith("a.jpg") for p in ds.background_images)


def test_killfeed_prepare_reloads_for_new_root(tmp_path):
    ds, root1 = _kf_dataset(tmp_path / "one", [("a.jpg", (10, 10, 60, 50), "train"),
                                               ("b.jpg", (10, 10, 60, 50), "val")])
    ds.load(root1)
    ds2_root = tmp_path / "two"
    ds_b, root2 = _kf_dataset(ds2_root, [("c.jpg", (10, 10, 60, 50), "train"),
                                         ("d.jpg", (10, 10, 60, 50), "val")])
    out = ds.prepare_yolo_dataset(root2, str(tmp_path / "out"))
    written = []
    for split in ("train", "val", "test"):
        d = os.path.join(out["yolo_root"], "images", split)
        written += os.listdir(d)
    assert any("c.jpg" in w for w in written)
    assert not any("a.jpg" in w for w in written)


# --------------------------------------------------------- killfeed evaluator
def test_evaluator_rejects_train_case_insensitive_and_bad_split(tmp_path):
    from app.ml.killfeed_detection.evaluator import EvalConfig, KillFeedEvaluator

    for split in ("Train", "TRAIN", "bogus"):
        ev = KillFeedEvaluator(EvalConfig(weights="x.pt", data_yaml="y.yaml", split=split))
        with pytest.raises(ValueError):
            ev.evaluate()


def test_evaluator_conf_default_does_not_truncate_map():
    from app.ml.killfeed_detection.evaluator import EvalConfig

    assert EvalConfig().conf <= 0.001


# ------------------------------------------------------------- fine-tuning
def test_dataset_builder_export_empty_list_exports_nothing(tmp_path):
    from app.ml.commentary.prompt_templates.fine_tuning.dataset_builder import (
        CommentaryExample,
        DatasetBuilder,
    )

    b = DatasetBuilder()
    b.examples.append(CommentaryExample(example_id="1", commentary_text="hello world"))
    out = tmp_path / "empty.jsonl"
    b.export_to_jsonl(str(out), examples=[])
    assert out.read_text() == ""
    # bare filename (no directory part) must not crash
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        b.export_to_jsonl("bare.jsonl")
        assert (tmp_path / "bare.jsonl").exists()
    finally:
        os.chdir(cwd)
    with pytest.raises(ValueError):
        b.split_dataset(train_ratio=0.9, val_ratio=0.9, test_ratio=0.9)


# ------------------------------------------------------------ app/training
def test_training_auto_labeler_val_split_validated(tmp_path):
    from app.training.auto_labeler import run_auto_labeler

    frames = tmp_path / "frames"
    frames.mkdir()
    (frames / "a.jpg").write_bytes(b"x")
    with pytest.raises(ValueError):
        run_auto_labeler(str(frames), str(tmp_path / "out"), val_split=1.5)
