"""Shadow lab: the offline honesty harness for the shadow ledger.

Doctrine imported from stock-predictor (2026-06), the house equity
engine whose own report said "do not trade this" about itself:

- purged walk-forward: every claim is tested on marks the fit never
  saw, with a time gap so no outcome window leaks across the split
- isotonic calibration: the composite score becomes an honest
  P(up at 60m), not a vibe
- the cost grid: "if the edge only exists at 0 bps, it does not
  exist" — memecoin round trips are expensive; each signal kind gets
  a net read at several cost assumptions and a 'dies at' line

Runs OUTSIDE the daemon (python -m memehound.shadowlab): reads
data/shadow-scored.jsonl, prints the verdict, optionally writes
markdown. Zero new dependencies — PAVA and rank-AUC are stdlib math.
This is the phase-2 review gate for the market-structure spec: no
knob earns a weight without surviving this report.
"""
from __future__ import annotations

import argparse
import bisect
import copy
import json
import math
import os
import statistics
import time

from .shadow_outcomes import DEAD, PRICED, normalize_mark, outcome_status
from .shadow_store import unique_export_row

BASELINE_KIND = "green"          # every kind is judged against this bar
MIN_KIND_N = 30                  # below this a kind has no record, just luck
MIN_TRAIN = 80                   # marks required before the first test fold
N_FOLDS = 4
GAP_S = 4 * 3600.0               # outcome windows span 4h: purge that much
COST_GRID_BPS = (0.0, 50.0, 100.0, 300.0)   # round-trip, charged on notional
CLIP = 1e-3                      # calibrated probs stay honest, never 0/1


# ------------------------------------------------------------------ data

def _normalized_rows(path: str):
    """Yield valid ledger rows normalized without mutating their source."""
    try:
        fh = open(path, encoding="utf-8")
    except OSError:
        return
    seen_ids = set()
    with fh:
        for line in fh:
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    continue
                if not unique_export_row(row, seen_ids):
                    continue
                p0 = float(row.get("p0"))
                t0 = float(row.get("t0"))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if not (p0 > 0 and math.isfinite(p0) and math.isfinite(t0)):
                continue
            normalized = copy.deepcopy(row)
            normalized["p0"] = p0
            normalized["t0"] = t0
            yield normalize_mark(normalized)


def load_marks(path: str) -> list[dict]:
    """Resolved p60 marks only, time-ordered."""
    out = [row for row in _normalized_rows(path)
           if outcome_status(row, "p60") in {PRICED, DEAD}]
    out.sort(key=lambda m: m["t0"])
    return out


def coverage(path: str) -> dict:
    """Count p60 outcome states across valid ledger rows."""
    counts = {"total": 0, "resolved": 0, "priced": 0,
              "dead": 0, "unknown": 0, "pending": 0}
    for row in _normalized_rows(path):
        status = outcome_status(row, "p60")
        counts["total"] += 1
        counts[status] += 1
        counts["resolved"] += status in {PRICED, DEAD}
    return counts


def ret60(m: dict) -> float:
    return gross60(m) - 1.0


def gross60(m: dict) -> float:
    """p60 multiple, treating a verified death as a genuine zero."""
    if outcome_status(m, "p60") == DEAD:
        return 0.0
    return m["p60"] / m["p0"]


def hit60(m: dict) -> bool:
    return m["p60"] > m["p0"]


# ---------------------------------------------------- walk-forward splits

def walk_forward(marks: list[dict], n_folds: int = N_FOLDS,
                 gap_s: float = GAP_S,
                 min_train: int = MIN_TRAIN) -> list[tuple[list, list]]:
    """Expanding-window folds over time-ordered marks.

    Train marks older than (test start - gap_s) only: a mark's outcome
    window runs 4h past its t0, so without the purge a train label
    could overlap — and leak — the test period.
    """
    n = len(marks)
    avail = n - min_train
    if avail < n_folds * 10:
        n_folds = max(1, avail // 10)
    if n_folds < 1 or avail <= 0:
        return []
    test_size = avail // n_folds
    folds = []
    for i in range(n_folds):
        start = n - (n_folds - i) * test_size
        test = marks[start:start + test_size]
        if not test:
            continue
        cut = test[0]["t0"] - gap_s
        train = [m for m in marks[:start] if m["t0"] <= cut]
        if len(train) >= min_train // 2:
            folds.append((train, test))
    return folds


# ------------------------------------------------ stdlib isotonic + AUC

def pava(xs: list[float], ys: list[float],
         min_count: int = 1) -> list[tuple[float, float]]:
    """Pool-adjacent-violators: (x, mean) steps, non-decreasing in x.

    min_count > 1 then merges under-sized adjacent blocks — raw isotonic
    on a few hundred binary outcomes memorizes noise steps and calibrates
    WORSE than the base rate; pooling neighbors keeps monotonicity (a
    merged mean always lands between its parts) while smoothing it.
    """
    pts = sorted(zip(xs, ys))
    # blocks of (x_max, sum_y, count)
    blocks: list[list[float]] = []
    for x, y in pts:
        blocks.append([x, float(y), 1.0])
        while (len(blocks) > 1
               and blocks[-2][1] / blocks[-2][2] >= blocks[-1][1] / blocks[-1][2]):
            x2, s2, c2 = blocks.pop()
            blocks[-1][0] = x2
            blocks[-1][1] += s2
            blocks[-1][2] += c2
    if min_count > 1:
        merged: list[list[float]] = []
        for b in blocks:
            if merged and merged[-1][2] < min_count:
                merged[-1][0] = b[0]
                merged[-1][1] += b[1]
                merged[-1][2] += b[2]
            else:
                merged.append(b)
        if len(merged) > 1 and merged[-1][2] < min_count:
            tail = merged.pop()
            merged[-1][0] = tail[0]
            merged[-1][1] += tail[1]
            merged[-1][2] += tail[2]
        blocks = merged
    return [(b[0], b[1] / b[2]) for b in blocks]


class Calibrator:
    """Isotonic map from a raw score to an honest probability."""

    def __init__(self):
        self._x: list[float] = []
        self._p: list[float] = []

    def fit(self, scores: list[float], ys: list[float]) -> "Calibrator":
        # blocks need ~30+ outcomes before their mean outruns its own
        # noise (std ~0.09); tiny fits get one honest block = base rate
        steps = pava(scores, ys, min_count=max(10, len(ys) // 8))
        self._x = [s[0] for s in steps]
        self._p = [min(1 - CLIP, max(CLIP, s[1])) for s in steps]
        return self

    def __call__(self, score: float) -> float:
        if not self._x:
            return 0.5
        i = bisect.bisect_left(self._x, score)
        return self._p[min(i, len(self._p) - 1)]


def auc(ys: list[float], scores: list[float]) -> float | None:
    """Rank AUC (Mann-Whitney), tie-aware. None when one-class."""
    npos = sum(1 for y in ys if y > 0.5)
    nneg = len(ys) - npos
    if not npos or not nneg:
        return None
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        r = (i + j) / 2 + 1          # average rank, 1-based
        for k in range(i, j + 1):
            ranks[order[k]] = r
        i = j + 1
    rpos = sum(r for r, y in zip(ranks, ys) if y > 0.5)
    return (rpos - npos * (npos + 1) / 2) / (npos * nneg)


def brier(ys: list[float], ps: list[float]) -> float:
    return sum((p - y) ** 2 for p, y in zip(ps, ys)) / len(ys)


# ------------------------------------------------------------- the report

def kind_table(marks: list[dict],
               folds: list[tuple[list, list]]) -> list[dict]:
    """Per kind: pooled hit/median, and hit60 per test fold (stability)."""
    kinds = sorted({m["kind"] for m in marks})
    rows = []
    for k in kinds:
        ms = [m for m in marks if m["kind"] == k]
        rets = sorted(ret60(m) for m in ms)
        per_fold = []
        for _, test in folds:
            t = [m for m in test if m["kind"] == k]
            per_fold.append(round(sum(hit60(m) for m in t) / len(t), 2)
                            if len(t) >= 5 else None)
        rows.append({
            "kind": k, "n": len(ms),
            "hit60": round(sum(hit60(m) for m in ms) / len(ms), 3),
            "med60_pct": round(rets[len(rets) // 2] * 100, 1),
            "fold_hit60": per_fold,
            "judged": len(ms) >= MIN_KIND_N,
        })
    rows.sort(key=lambda r: -r["hit60"])
    return rows


HOUR_BLOCKS = (("early 0-3", range(0, 4)), ("dawn 4-5", range(4, 6)),
               ("morning 6-9", range(6, 10)),
               ("late-morn 10-12", range(10, 13)),
               ("afternoon 13-15", range(13, 16)),
               ("evening 16-18", range(16, 19)),
               ("night 19-23", range(19, 24)))
LOCAL_UTC_OFFSET_H = -7          # user's clock; UTC midnight = 17:00 local


def hour_table(marks: list[dict]) -> list[dict]:
    """hit60 by LOCAL hour block (2026-07-08 user observation: profit
    clusters by time of day; the 13-15 block is the live engine, 16-18
    bleeds). Recording cut only — hour gating needs this to hold up."""
    byb = {name: [] for name, _ in HOUR_BLOCKS}
    for m in marks:
        uh = (m.get("f") or {}).get("utc_h")
        if uh is None:
            continue
        lh = (int(uh) + LOCAL_UTC_OFFSET_H) % 24
        for name, rng in HOUR_BLOCKS:
            if lh in rng:
                byb[name].append(ret60(m))
    rows = []
    for name, _ in HOUR_BLOCKS:
        rets = sorted(byb[name])
        if len(rets) < 5:
            continue
        rows.append({"block": name, "n": len(rets),
                     "hit60": round(sum(1 for r in rets if r > 0)
                                    / len(rets), 3),
                     "med60_pct": round(rets[len(rets) // 2] * 100, 1)})
    return rows


def cost_table(marks: list[dict],
               grid_bps=COST_GRID_BPS) -> list[dict]:
    """Net median/mean ret60 per kind under each round-trip cost."""
    rows = []
    for k in sorted({m["kind"] for m in marks}):
        grosses = [gross60(m) for m in marks if m["kind"] == k]
        rets = [gross - 1.0 for gross in grosses]
        row = {"kind": k, "n": len(rets), "dies_at_bps": None}
        capped = {}
        for bps in grid_bps:
            net = sorted(r - bps / 1e4 for r in rets)
            med = net[len(net) // 2]
            row[f"med_{bps:g}bps_pct"] = round(med * 100, 1)
            row[f"mean_{bps:g}bps_pct"] = round(
                sum(net) / len(net) * 100, 1)
            capped[bps] = round(sum(
                min(3.0, max(-1.0, gross - 1.0 - bps / 1e4))
                for gross in grosses) / len(grosses), 6)
            if row["dies_at_bps"] is None and sum(net) / len(net) <= 0:
                row["dies_at_bps"] = bps
        row["capped_mean_300pct"] = capped
        rows.append(row)
    return rows


def calibration_oos(marks: list[dict], folds: list[tuple[list, list]],
                    score_key: str = "score") -> dict | None:
    """Fit score->P(hit60) on each train, judge on its test: pooled OOS."""
    ys: list[float] = []
    ps: list[float] = []
    ss: list[float] = []
    for train, test in folds:
        tr = [(m["f"].get(score_key), float(hit60(m))) for m in train
              if isinstance(m.get("f"), dict)
              and m["f"].get(score_key) is not None]
        te = [(m["f"].get(score_key), float(hit60(m))) for m in test
              if isinstance(m.get("f"), dict)
              and m["f"].get(score_key) is not None]
        if len(tr) < MIN_TRAIN // 2 or len(te) < 10:
            continue
        cal = Calibrator().fit([t[0] for t in tr], [t[1] for t in tr])
        for s, y in te:
            ys.append(y)
            ss.append(s)
            ps.append(cal(s))
    if len(ys) < 30:
        return None
    base = sum(ys) / len(ys)
    return {
        "n_oos": len(ys),
        "base_rate": round(base, 3),
        "auc": (round(auc(ys, ss), 3) if auc(ys, ss) is not None else None),
        "brier": round(brier(ys, ps), 4),
        "brier_base": round(brier(ys, [base] * len(ys)), 4),
    }


def report(marks: list[dict], n_folds: int = N_FOLDS, gap_s: float = GAP_S,
           grid_bps=COST_GRID_BPS, coverage_counts: dict | None = None) -> dict:
    source_marks = marks
    if coverage_counts is None:
        coverage_counts = {
            "total": len(source_marks), "resolved": len(source_marks),
            "priced": sum(outcome_status(m, "p60") == PRICED
                          for m in source_marks),
            "dead": sum(outcome_status(m, "p60") == DEAD
                        for m in source_marks),
            "unknown": 0, "pending": 0,
        }
    marks = [m for m in source_marks if gross60(m) <= 50]
    n_corrupt_excluded = len(source_marks) - len(marks)
    folds = walk_forward(marks, n_folds, gap_s)
    kinds = kind_table(marks, folds)
    costs = cost_table(marks, grid_bps)
    cal = calibration_oos(marks, folds)
    base = next((r for r in kinds if r["kind"] == BASELINE_KIND), None)
    verdict = []
    if base:
        for r in kinds:
            if r["kind"] == BASELINE_KIND or not r["judged"]:
                continue
            beat = r["hit60"] > base["hit60"]
            verdict.append(
                f"{r['kind']}: hit60 {r['hit60']:.2f} "
                f"{'BEATS' if beat else 'does NOT beat'} "
                f"{BASELINE_KIND} ({base['hit60']:.2f}) on n={r['n']}")
    if cal:
        lift = cal["brier_base"] - cal["brier"]
        verdict.append(
            f"score calibration OOS: AUC {cal['auc']}, brier "
            f"{cal['brier']} vs base {cal['brier_base']} "
            f"({'real lift' if lift > 0.005 else 'NO lift — the score '
             'does not rank outcomes yet'})")
    for r in costs:
        if r["n"] >= MIN_KIND_N and r["dies_at_bps"] is not None:
            verdict.append(
                f"{r['kind']}: mean edge dies at {r['dies_at_bps']:g} bps "
                f"round-trip")
    return {"generated_at": time.time(), "n_marks": len(marks),
            "n_corrupt_excluded": n_corrupt_excluded,
            "n_folds": len(folds), "kinds": kinds, "costs": costs,
            "hours": hour_table(marks), "calibration": cal,
            "coverage": coverage_counts, "verdict": verdict}


def render_md(rep: dict) -> str:
    L = [f"# Shadow lab — {rep['n_marks']} scored marks, "
         f"{rep['n_folds']} walk-forward folds", ""]
    if rep.get("coverage"):
        c = rep["coverage"]
        L += ["## Coverage", "",
              f"- total={c['total']}, resolved={c['resolved']} "
              f"(priced={c['priced']}, dead={c['dead']}), "
              f"unknown={c['unknown']}, pending={c['pending']}",
              f"- analysis cohort={rep['n_marks']}, excluded "
              f"{rep.get('n_corrupt_excluded', 0)} corrupt >50x rows", ""]
    L += ["## Kinds (pooled + per-fold hit60)", "",
          "| kind | n | hit60 | med60% | folds |", "|---|---|---|---|---|"]
    for r in rep["kinds"]:
        tag = "" if r["judged"] else " (n<30: no record)"
        f = " ".join("-" if x is None else f"{x:.2f}"
                     for x in r["fold_hit60"])
        L.append(f"| {r['kind']}{tag} | {r['n']} | {r['hit60']:.2f} "
                 f"| {r['med60_pct']:+.1f} | {f} |")
    L += ["", "## Cost grid (mean ret60 %, net of round-trip)", ""]
    bps = [k.split("_")[1].replace("bps", "")
           for k in rep["costs"][0] if k.startswith("mean_")] \
        if rep["costs"] else []
    L += ["| kind | n | " + " | ".join(f"{b} bps" for b in bps)
          + " | dies at |",
          "|---|---|" + "---|" * (len(bps) + 1)]
    for r in rep["costs"]:
        cells = " | ".join(f"{r[f'mean_{b}bps_pct']:+.1f}" for b in bps)
        d = ("-" if r["dies_at_bps"] is None
             else f"{r['dies_at_bps']:g} bps")
        L.append(f"| {r['kind']} | {r['n']} | {cells} | {d} |")
    if rep["costs"]:
        L += ["", "## Capped returns (mean %, gross <=50x)", "",
              "| kind | n | " + " | ".join(f"{b} bps" for b in bps)
              + " |",
              "|---|---|" + "---|" * len(bps)]
        for r in rep["costs"]:
            cells = " | ".join(
                f"{r['capped_mean_300pct'][float(b)] * 100:+.1f}"
                for b in bps)
            L.append(f"| {r['kind']} | {r['n']} | {cells} |")
    if rep.get("hours"):
        L += ["", "## Local hour blocks (UTC%+d)" % LOCAL_UTC_OFFSET_H, "",
              "| block | n | hit60 | med60% |", "|---|---|---|---|"]
        for r in rep["hours"]:
            L.append(f"| {r['block']} | {r['n']} | {r['hit60']:.2f} "
                     f"| {r['med60_pct']:+.1f} |")
    if rep["calibration"]:
        c = rep["calibration"]
        L += ["", "## Score calibration (out-of-sample)", "",
              f"- n={c['n_oos']}, base rate {c['base_rate']}, "
              f"AUC {c['auc']}, brier {c['brier']} "
              f"(base {c['brier_base']})"]
    L += ["", "## Verdict", ""] + [f"- {v}" for v in rep["verdict"]] + [""]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--path", default="data/shadow-scored.jsonl")
    ap.add_argument("--folds", type=int, default=N_FOLDS)
    ap.add_argument("--gap-h", type=float, default=GAP_S / 3600)
    ap.add_argument("--costs", default=",".join(
        f"{c:g}" for c in COST_GRID_BPS))
    ap.add_argument("--md", default="",
                    help="also write the markdown report here")
    a = ap.parse_args(argv)
    marks = load_marks(a.path)
    if not marks:
        print(f"no scored marks at {a.path}")
        return 1
    rep = report(marks, a.folds, a.gap_h * 3600,
                 tuple(float(c) for c in a.costs.split(",")),
                 coverage_counts=coverage(a.path))
    md = render_md(rep)
    print(md)
    if a.md:
        tmp = a.md + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(md)
        os.replace(tmp, a.md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
