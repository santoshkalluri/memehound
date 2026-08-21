#!/usr/bin/env python
"""Train the offline learned scorer from shadow-mark evidence.

Reads entry-kind marks (green, fresh-green, copy-taken, convergence) with a
settled p240 from data/shadow-scored.jsonl; label = p240/p0 >= 3.0 (a 3x
within 4h — the move worth catching), with the house corrupt-print guard:
rows moving >50x inside the window are fake prints and are dropped, not
labeled. Fits logistic regression on the f{} snapshot features: sklearn when
importable, else full-batch gradient descent (this is hundreds-to-thousands
of rows — a few hundred iterations converge).

Cross-validation is MINT-GROUPED: one coin can contribute up to ~90 marks,
and row-shuffled folds put the same coin on both sides of the split — the
2026-08-03 autopsy measured 0.619 row-shuffled vs 0.566 honest on the same
data. All of a mint's rows stay in one fold, so the 0.60 gate is judged on
an honest ruler.

Writes data/learned-scorer.json ATOMICALLY with coefficients folded back to
the raw feature scale (memehound/learnscore.py scores without means/stds),
plus the training medians used for imputation.

REFUSES to write when n < MIN_N or 5-fold CV AUC < MIN_CV_AUC — a thin or
uninformative model must not reach the daemon. Refusal exits 0: it is an
expected outcome on thin data, not a unit failure for systemd to alert on.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time

# keep the runtime scorer importable when run as a script from the repo root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from memehound.shadow_store import unique_export_row  # noqa: E402

FEATURES = ["score", "safety", "mom", "liq", "vol5", "age", "br", "trip",
            "tape", "rug", "src", "whale_net", "large_buyers", "meta", "trend"]
ENTRY_KINDS = {"green", "fresh-green", "copy-taken", "convergence"}
LABEL_MULT = 3.0
X_CAP = 50.0        # corrupt-print guard, same as every study: >50x in 4h
                    # is near-always a fake print — drop the row, don't label
MIN_N = 300
MIN_CV_AUC = 0.60
GD_ITERS = 400
GD_LR = 0.5
GD_L2 = 1e-3


def _num(v):
    """Feature value -> float or None (bools are 0/1, junk is missing)."""
    if isinstance(v, bool):
        return float(v)
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def load_rows(path):
    """(raw feature dicts, labels, mints) from the shadow evidence file."""
    feats, labels, mints = [], [], []
    seen_ids = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not unique_export_row(r, seen_ids):
                continue
            if r.get("kind") not in ENTRY_KINDS:
                continue
            p0, p240 = _num(r.get("p0")), _num(r.get("p240"))
            if p240 is None or not p0 or p0 <= 0:
                continue        # unsettled or unpriceable mark
            x = p240 / p0
            if x > X_CAP:
                continue        # corrupt print: not a real 50x, not a label
            f = r.get("f")
            if not isinstance(f, dict):
                continue
            feats.append({k: _num(f.get(k)) for k in FEATURES})
            labels.append(1 if x >= LABEL_MULT else 0)
            # mintless rows (shouldn't happen) each become their own group
            mints.append(str(r.get("mint") or f"row-{len(mints)}"))
    return feats, labels, mints


def medians(feats):
    """Per-feature median over PRESENT values (0.0 when a feature is never
    seen); these ship in the model JSON so runtime imputes identically."""
    med = {}
    for k in FEATURES:
        vals = sorted(f[k] for f in feats if f[k] is not None)
        if not vals:
            med[k] = 0.0
            continue
        mid = len(vals) // 2
        med[k] = (vals[mid] if len(vals) % 2
                  else (vals[mid - 1] + vals[mid]) / 2.0)
    return med


def matrix(feats, med):
    return [[f[k] if f[k] is not None else med[k] for k in FEATURES]
            for f in feats]


def standardize(X):
    """means/stds per column (std 0 -> 1 so constants zero out, not blow up)."""
    n, d = len(X), len(X[0])
    means = [sum(row[j] for row in X) / n for j in range(d)]
    stds = []
    for j in range(d):
        var = sum((row[j] - means[j]) ** 2 for row in X) / n
        stds.append(math.sqrt(var) or 1.0)
    Xs = [[(row[j] - means[j]) / stds[j] for j in range(d)] for row in X]
    return Xs, means, stds


def _sigmoid(z):
    z = max(-60.0, min(60.0, z))
    return 1.0 / (1.0 + math.exp(-z))


def fit_standardized(Xs, y):
    """Weights + intercept on standardized features. sklearn when the venv
    has it; else deterministic full-batch gradient descent from zero init."""
    try:
        from sklearn.linear_model import LogisticRegression
        clf = LogisticRegression(max_iter=1000, C=1.0 / max(GD_L2, 1e-9))
        clf.fit(Xs, y)
        return list(map(float, clf.coef_[0])), float(clf.intercept_[0])
    except ImportError:
        pass
    n, d = len(Xs), len(Xs[0])
    w, b = [0.0] * d, 0.0
    for _ in range(GD_ITERS):
        gw, gb = [0.0] * d, 0.0
        for row, yi in zip(Xs, y):
            err = _sigmoid(b + sum(wj * xj for wj, xj in zip(w, row))) - yi
            gb += err
            for j in range(d):
                gw[j] += err * row[j]
        b -= GD_LR * gb / n
        for j in range(d):
            w[j] -= GD_LR * (gw[j] / n + GD_L2 * w[j])
    return w, b


def unfold(w, b, means, stds):
    """Standardized weights -> raw-scale coef/intercept: z stays identical,
    runtime needs no means/stds."""
    coef = [wj / sj for wj, sj in zip(w, stds)]
    intercept = b - sum(wj * mj / sj for wj, mj, sj in zip(w, means, stds))
    return coef, intercept


def auc(y, p):
    """Rank-based (Mann-Whitney) AUC with tie-averaged ranks; None when a
    class is absent."""
    pos = sum(y)
    neg = len(y) - pos
    if not pos or not neg:
        return None
    order = sorted(range(len(y)), key=lambda i: p[i])
    ranks = [0.0] * len(y)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and p[order[j + 1]] == p[order[i]]:
            j += 1
        r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = r
        i = j + 1
    rank_sum = sum(ranks[i] for i in range(len(y)) if y[i])
    return (rank_sum - pos * (pos + 1) / 2.0) / (pos * neg)


def _predict(X, coef, intercept):
    return [_sigmoid(intercept + sum(c * x for c, x in zip(coef, row)))
            for row in X]


def mint_folds(mints, y, k=5, seed=7):
    """Deal whole mints to k folds — every row of a coin lands in exactly
    one fold, so no coin sits on both sides of a split. Mints holding a
    positive row are dealt round-robin first (the mint-level analogue of
    stratification: ~3% positives, and a fold without positives has an
    undefined AUC)."""
    rng = random.Random(seed)
    groups = {}
    for i, m in enumerate(mints):
        groups.setdefault(m, []).append(i)
    pos = [m for m, idxs in groups.items() if any(y[i] for i in idxs)]
    pos_set = set(pos)
    neg = [m for m in groups if m not in pos_set]
    rng.shuffle(pos)
    rng.shuffle(neg)
    folds = [[] for _ in range(k)]
    for j, m in enumerate(pos):
        folds[j % k].extend(groups[m])
    for j, m in enumerate(neg):
        folds[j % k].extend(groups[m])
    return folds


def cv_auc(X, y, mints, k=5, seed=7):
    """Mint-grouped stratified k-fold CV AUC (mean over folds). Grouped
    because one coin can contribute dozens of near-duplicate marks: row
    shuffling leaks the coin across the split and inflates the score
    (0.619 row-shuffled vs 0.566 honest, per the 2026-08-03 autopsy)."""
    folds = mint_folds(mints, y, k, seed)
    scores = []
    for held in folds:
        held_set = set(held)
        tr = [i for i in range(len(y)) if i not in held_set]
        Xs, means, stds = standardize([X[i] for i in tr])
        w, b = fit_standardized(Xs, [y[i] for i in tr])
        coef, intercept = unfold(w, b, means, stds)
        a = auc([y[i] for i in held], _predict([X[i] for i in held],
                                               coef, intercept))
        if a is not None:
            scores.append(a)
    return sum(scores) / len(scores) if scores else None


def write_atomic(path, model):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(model, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default="data/shadow-scored.jsonl")
    ap.add_argument("--out", default="data/learned-scorer.json")
    ap.add_argument("--min-n", type=int, default=MIN_N)
    ap.add_argument("--min-auc", type=float, default=MIN_CV_AUC)
    args = ap.parse_args(argv)

    try:
        feats, y, mints = load_rows(args.data)
    except OSError as e:
        print(f"refusing to train: cannot read {args.data}: {e}")
        return 0
    n, positives = len(y), sum(y)
    print(f"loaded n={n} entry marks with settled p240 across "
          f"{len(set(mints))} mints "
          f"({positives} positives at >= {LABEL_MULT}x, corrupt prints "
          f">{X_CAP:.0f}x dropped)")
    if n < args.min_n:
        print(f"REFUSED: n={n} < min {args.min_n} — model file not written")
        return 0
    if not positives or positives == n:
        print("REFUSED: single-class labels — model file not written")
        return 0

    med = medians(feats)
    X = matrix(feats, med)
    cv = cv_auc(X, y, mints)
    Xs, means, stds = standardize(X)
    w, b = fit_standardized(Xs, y)
    coef, intercept = unfold(w, b, means, stds)
    train = auc(y, _predict(X, coef, intercept))
    print(f"train AUC={train:.3f}  5-fold mint-grouped CV AUC="
          f"{'n/a' if cv is None else f'{cv:.3f}'}")
    if cv is None or cv < args.min_auc:
        print(f"REFUSED: CV AUC {'undefined' if cv is None else f'{cv:.3f}'}"
              f" < min {args.min_auc} — model file not written")
        return 0

    model = {"features": FEATURES, "coef": coef, "intercept": intercept,
             "medians": med, "trained_at": time.time(), "n": n,
             "positives": positives, "auc": cv, "train_auc": train,
             "cv": "mint-grouped-5fold",
             "label": f"p240/p0 >= {LABEL_MULT} (x<={X_CAP:.0f} guard)"}
    write_atomic(args.out, model)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
