"""Learned scorer, offline track: pure-python logistic scoring of shadow
feature snapshots.

The model lives in data/learned-scorer.json and is produced by
scripts/train-scorer.py (daily systemd timer). NOTHING here trains or
imports sklearn — the hot path only does a dot product + sigmoid on the
raw f{} feature dict, and returns None the moment anything is off
(missing file, malformed JSON, shape mismatch). Coefficients are stored
on the RAW feature scale (the trainer folds its standardization back
into coef/intercept), so scoring needs no means/stds at runtime.
"""
from __future__ import annotations

import json
import math
import os
import threading

MODEL_BASENAME = "learned-scorer.json"


def _valid(model) -> bool:
    """Shape check: features/coef aligned lists, numeric intercept/coef,
    medians dict for imputation. Anything else scores as no-model."""
    if not isinstance(model, dict):
        return False
    feats, coef = model.get("features"), model.get("coef")
    if not isinstance(feats, list) or not isinstance(coef, list):
        return False
    if not feats or len(feats) != len(coef):
        return False
    if not isinstance(model.get("medians"), dict):
        return False
    try:
        float(model.get("intercept"))
        for c in coef:
            float(c)
    except (TypeError, ValueError):
        return False
    return True


def load_model(path: str):
    """Parse a model file; None on missing/malformed — never raises."""
    try:
        with open(path, encoding="utf-8") as fh:
            model = json.load(fh)
    except (OSError, ValueError):
        return None
    return model if _valid(model) else None


def score(features, model) -> float | None:
    """P(win) via logistic regression on a raw feature dict.

    Missing/non-numeric feature values are imputed with the training
    medians stored in the model (bools coerce to 0/1 first). Returns
    None when the model or input is unusable."""
    if not _valid(model) or not isinstance(features, dict):
        return None
    medians = model["medians"]
    z = float(model["intercept"])
    for name, c in zip(model["features"], model["coef"]):
        v = features.get(name)
        if isinstance(v, bool):
            v = float(v)
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = None
        if v is None:
            try:
                v = float(medians.get(name, 0.0))
            except (TypeError, ValueError):
                v = 0.0
        z += float(c) * v
    z = max(-60.0, min(60.0, z))    # exp() overflow guard on wild inputs
    return 1.0 / (1.0 + math.exp(-z))


class _ModelCache:
    """Lazy singleton around the model file.

    One os.stat per call: a missing file costs a single failed stat and
    caches nothing, a present file is parsed once per mtime change (the
    daily retrain drops a new file without a daemon restart)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._path: str | None = None
        self._mtime: float | None = None
        self._model = None

    def get(self, path: str):
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            with self._lock:
                self._path = self._mtime = self._model = None
            return None
        with self._lock:
            if path != self._path or mtime != self._mtime:
                self._model = load_model(path)
                self._path, self._mtime = path, mtime
            return self._model


_cache = _ModelCache()


def probability(features, path: str | None) -> float | None:
    """Hot-path entry: model probability for a feature dict, or None when
    there is no usable model at `path`. Never raises, never trains."""
    if not path:
        return None
    model = _cache.get(path)
    if model is None:
        return None
    return score(features, model)
