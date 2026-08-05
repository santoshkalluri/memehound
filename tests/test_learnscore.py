"""Learned scorer (offline track): pure-python scoring math, the trainer's
gate discipline, and the Shadow.mark wiring that pairs prediction with
reality on every mark."""
import importlib.util
import json
import math
import os
import random

from memehound import learnscore
from memehound.models import Token
from memehound.trader import Shadow

_SPEC = importlib.util.spec_from_file_location(
    "train_scorer",
    os.path.join(os.path.dirname(__file__), "..", "scripts", "train-scorer.py"))
train_scorer = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(train_scorer)


def model_dict(**over):
    m = {"features": ["a", "b"], "coef": [0.5, -0.25], "intercept": 0.1,
         "medians": {"a": 2.0, "b": 4.0}, "trained_at": 0, "n": 500,
         "auc": 0.7}
    m.update(over)
    return m


# ---------------------------------------------------------------- scoring

def test_score_matches_hand_computed_sigmoid():
    # z = 0.1 + 0.5*1 - 0.25*2 = 0.1 -> sigmoid(0.1)
    p = learnscore.score({"a": 1.0, "b": 2.0}, model_dict())
    assert abs(p - 1.0 / (1.0 + math.exp(-0.1))) < 1e-12


def test_score_imputes_missing_with_medians_and_coerces_bools():
    # a missing -> median 2.0; b=True -> 1.0: z = 0.1 + 1.0 - 0.25 = 0.85
    p = learnscore.score({"b": True}, model_dict())
    assert abs(p - 1.0 / (1.0 + math.exp(-0.85))) < 1e-12
    # junk value counts as missing, same imputation path
    assert learnscore.score({"a": "n/a", "b": True},
                            model_dict()) == p


def test_score_rejects_malformed_models():
    assert learnscore.score({"a": 1}, None) is None
    assert learnscore.score({"a": 1}, model_dict(coef=[0.5])) is None  # shape
    assert learnscore.score({"a": 1}, model_dict(medians=None)) is None
    assert learnscore.score({"a": 1}, model_dict(intercept="x")) is None


def test_probability_missing_and_malformed_file(tmp_path):
    path = str(tmp_path / "learned-scorer.json")
    assert learnscore.probability({"a": 1.0}, path) is None    # missing
    assert learnscore.probability({"a": 1.0}, None) is None    # unconfigured
    (tmp_path / "learned-scorer.json").write_text("{not json")
    assert learnscore.probability({"a": 1.0}, path) is None    # malformed


def test_probability_cache_reloads_on_mtime_change(tmp_path):
    path = str(tmp_path / "learned-scorer.json")
    (tmp_path / "learned-scorer.json").write_text(json.dumps(model_dict()))
    p1 = learnscore.probability({"a": 1.0, "b": 2.0}, path)
    assert p1 is not None
    (tmp_path / "learned-scorer.json").write_text(
        json.dumps(model_dict(intercept=2.1)))
    os.utime(path, (1e9, 1e9))          # force a distinct mtime
    p2 = learnscore.probability({"a": 1.0, "b": 2.0}, path)
    assert p2 > p1                      # new intercept picked up, no restart


# ---------------------------------------------------------------- trainer

def synth_jsonl(path, n=600, seed=11):
    """Deterministic synthetic shadow marks: win probability driven by
    score and br so a working trainer must find AUC >> 0.6."""
    rng = random.Random(seed)
    with open(path, "w", encoding="utf-8") as fh:
        for i in range(n):
            score = rng.uniform(0, 100)
            br = rng.uniform(0, 1)
            z = 0.08 * (score - 50) + 2.0 * (br - 0.5) - 1.0
            win = rng.random() < 1.0 / (1.0 + math.exp(-z))
            f = {"score": score, "br": br, "liq": rng.uniform(1e3, 9e4),
                 "mom": rng.uniform(0, 100), "safety": 50.0,
                 "trip": None if i % 3 else 5.0}   # exercise imputation
            fh.write(json.dumps({
                "mint": f"M{i}", "kind": "green", "p0": 1.0,
                "p240": 4.0 if win else 1.1, "f": f}) + "\n")


def test_training_produces_usable_model(tmp_path):
    data = str(tmp_path / "shadow.jsonl")
    out = str(tmp_path / "learned-scorer.json")
    synth_jsonl(data)
    assert train_scorer.main(["--data", data, "--out", out]) == 0
    model = json.load(open(out))
    assert model["features"] == train_scorer.FEATURES
    assert len(model["coef"]) == len(model["features"])
    assert model["n"] == 600 and model["auc"] >= 0.6
    assert "medians" in model and model["medians"]["trip"] == 5.0
    # the runtime scorer must rank an obviously strong row above a weak one
    hi = learnscore.score({"score": 95, "br": 0.9}, model)
    lo = learnscore.score({"score": 5, "br": 0.1}, model)
    assert hi > lo


def test_training_refuses_thin_data(tmp_path):
    data = str(tmp_path / "shadow.jsonl")
    out = str(tmp_path / "learned-scorer.json")
    synth_jsonl(data, n=50)
    assert train_scorer.main(["--data", data, "--out", out]) == 0
    assert not os.path.exists(out)      # refusal = no model file, exit 0


def test_training_refuses_uninformative_features(tmp_path):
    """Labels independent of features -> CV AUC ~0.5 -> refusal."""
    rng = random.Random(3)
    data = str(tmp_path / "shadow.jsonl")
    out = str(tmp_path / "learned-scorer.json")
    with open(data, "w", encoding="utf-8") as fh:
        for i in range(600):
            fh.write(json.dumps({
                "mint": f"M{i}", "kind": "copy-taken", "p0": 1.0,
                "p240": 4.0 if rng.random() < 0.1 else 1.0,
                "f": {"score": rng.uniform(0, 100),
                      "br": rng.uniform(0, 1)}}) + "\n")
    assert train_scorer.main(["--data", data, "--out", out]) == 0
    assert not os.path.exists(out)


def test_load_rows_drop_corrupt_prints_from_labels(tmp_path):
    """House rule x<=50: a >50x-in-4h row is a fake print — dropped, not
    labeled positive."""
    data = str(tmp_path / "shadow.jsonl")
    rows = [
        {"mint": "A", "kind": "green", "p0": 1.0, "p240": 4.0,
         "f": {"score": 60}},                       # real 4x -> positive
        {"mint": "B", "kind": "green", "p0": 1.0, "p240": 60.0,
         "f": {"score": 60}},                       # corrupt print -> dropped
        {"mint": "C", "kind": "green", "p0": 1.0, "p240": 1.1,
         "f": {"score": 40}},                       # loser -> negative
    ]
    with open(data, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    feats, y, mints = train_scorer.load_rows(data)
    assert mints == ["A", "C"] and y == [1, 0]
    assert len(feats) == 2


def test_mint_folds_never_split_a_coin():
    """Grouped CV: every row of a mint lands in exactly one fold, and every
    fold gets positive mints (the stratification analogue)."""
    # 20 mints x 5 rows each; mints 0..4 are positive coins
    mints, y = [], []
    for m in range(20):
        for _ in range(5):
            mints.append(f"M{m}")
            y.append(1 if m < 5 else 0)
    folds = train_scorer.mint_folds(mints, y, k=5, seed=7)
    assert sorted(i for f in folds for i in f) == list(range(100))
    for fold in folds:
        held = {mints[i] for i in fold}
        outside = {mints[i] for i in range(100) if i not in set(fold)}
        assert not held & outside          # no coin on both sides
        assert any(y[i] for i in fold)     # positives in every fold


def test_auc_hand_checked():
    # perfect separation -> 1.0; reversed -> 0.0; coin flip ordering -> 0.5
    assert train_scorer.auc([0, 0, 1, 1], [0.1, 0.2, 0.8, 0.9]) == 1.0
    assert train_scorer.auc([1, 1, 0, 0], [0.1, 0.2, 0.8, 0.9]) == 0.0
    assert train_scorer.auc([0, 1], [0.5, 0.5]) == 0.5   # tie-averaged ranks
    assert train_scorer.auc([1, 1], [0.5, 0.6]) is None  # single class


# ------------------------------------------------------------ shadow wiring

def tok(price=1.0):
    return Token(mint="MINT1", symbol="T", price_usd=price,
                 liquidity_usd=50_000)


def test_shadow_mark_records_mlp_none_without_model(tmp_path):
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    sh.mark("green", tok())
    assert sh.marks and "mlp" in sh.marks[0]["f"]
    assert sh.marks[0]["f"]["mlp"] is None


def test_shadow_mark_records_model_probability(tmp_path):
    model = {"features": ["score"], "coef": [0.0], "intercept": 0.4,
             "medians": {"score": 50.0}}
    (tmp_path / "learned-scorer.json").write_text(json.dumps(model))
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    sh.mark("green", tok())
    mlp = sh.marks[0]["f"]["mlp"]
    assert abs(mlp - 1.0 / (1.0 + math.exp(-0.4))) < 1e-12
