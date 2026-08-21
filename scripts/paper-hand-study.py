"""Paper-hand study: does a leader's FULL EXIT predict the coin is done?

Offline, read-only, zero API calls. For every cached wallet's full exit
(>=90% of bought quantity sold) on a mint the radar also scored, join the
exit to shadow marks anchored near the sell (t0 in [sell-10min, sell+1h])
and ask: did the coin still do >=2x from the mark anchor afterwards
(max(p60, p240)/p0)? A high rate = the wallet sells coins that keep
running — a measured paper hand, whatever their own PnL says.

Validates/refutes the hands-grade thresholds (models.py, 2026-07-14):
if the grade means anything, "paper" wallets should show a higher
sold-too-early rate than "diamond" ones.

Usage: .venv/bin/python scripts/paper-hand-study.py [--out docs/...]
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from memehound.scout import hands_for  # noqa: E402
from memehound.shadow_store import unique_export_row  # noqa: E402

JOIN_BEFORE_S = 600          # mark may anchor this long before the sell
JOIN_AFTER_S = 3600          # ...or this long after it
TOO_EARLY_X = 2.0            # coin >=2x'd after the exit anchor
FULL_EXIT_FRAC = 0.90
MIN_COST_SOL = 0.05          # ignore dust round-trips


def full_exits(db_path: str):
    """(wallet, mint, t_last_sell) for every >=90%-sold round trip."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    acc: dict = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])  # bq, sq, bs, t_sell
    for w, m, side, tq, sol, ts in con.execute(
            "SELECT wallet, mint, UPPER(side), token_amount, sol_amount, ts "
            "FROM wallet_events ORDER BY ts"):
        a = acc[(w, m)]
        if side == "BUY":
            a[0] += tq or 0.0
            a[2] += sol or 0.0
        else:
            a[1] += tq or 0.0
            a[3] = ts
    con.close()
    for (w, m), (bq, sq, bs, t_sell) in acc.items():
        if bq > 0 and bs >= MIN_COST_SOL and sq >= FULL_EXIT_FRAC * bq:
            yield w, m, t_sell


def load_marks(path: str):
    by_mint = defaultdict(list)
    seen_ids = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if not unique_export_row(r, seen_ids):
                    continue
                if r.get("p0"):
                    by_mint[r["mint"]].append(r)
    except OSError:
        pass
    return by_mint


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.join(REPO, "data"))
    ap.add_argument("--out", default=os.path.join(
        REPO, "docs", f"paper-hand-study-{time.strftime('%Y-%m-%d')}.md"))
    args = ap.parse_args()

    marks = load_marks(os.path.join(args.data, "shadow-scored.jsonl"))
    graded = {}
    try:
        graded = json.load(open(os.path.join(args.data, "graded.json")))
    except (OSError, ValueError):
        pass

    per_wallet = defaultdict(lambda: [0, 0])       # wallet -> [joined, early]
    for w, mint, t_sell in full_exits(
            os.path.join(args.data, "wallet-events.db")):
        best = None
        for r in marks.get(mint, ()):
            dt = r["t0"] - t_sell
            if -JOIN_BEFORE_S <= dt <= JOIN_AFTER_S:
                if best is None or abs(dt) < abs(best["t0"] - t_sell):
                    best = r
        if best is None:
            continue
        after = max(best.get("p60") or 0.0, best.get("p240") or 0.0)
        per_wallet[w][0] += 1
        per_wallet[w][1] += after >= TOO_EARLY_X * best["p0"]

    by_hands = defaultdict(lambda: [0, 0])
    rows = []
    for w, (n, early) in per_wallet.items():
        h = hands_for(graded.get(w) or {})
        by_hands[h][0] += n
        by_hands[h][1] += early
        rows.append((w, h, n, early))
    rows.sort(key=lambda r: (-(r[3] / r[2]), -r[2]))

    lines = [f"# Paper-hand study — {time.strftime('%Y-%m-%d %H:%M')}",
             "",
             "Question: after a wallet FULLY exits a coin the radar also",
             f"scored, how often does the coin still do >={TOO_EARLY_X:.0f}x",
             "(max of the mark's 60m/240m prints vs its anchor)? High rate =",
             "measured paper hand: their sells are bad HOLD advice even when",
             "their own PnL is good. Joins are anchor-based, so rates are",
             "comparable BETWEEN wallets, not absolute truths.",
             "", "## By hands grade", "",
             "| hands | exits joined | coin 2x'd after | rate |",
             "|---|---|---|---|"]
    for h in ("diamond", "mid", "paper"):
        n, early = by_hands.get(h, (0, 0))
        rate = f"{early / n:.0%}" if n else "—"
        lines.append(f"| {h} | {n} | {early} | {rate} |")
    lines += ["", "## Per wallet (joined >= 3)", "",
              "| wallet | hands | exits joined | 2x after | rate |",
              "|---|---|---|---|---|"]
    for w, h, n, early in rows:
        if n >= 3:
            lines.append(f"| {w[:8]}… | {h} | {n} | {early} | {early/n:.0%} |")
    total_n = sum(n for n, _ in by_hands.values())
    total_e = sum(e for _, e in by_hands.values())
    lines += ["", f"Joined exits total: {total_n}; sold-too-early overall: "
              f"{total_e} ({total_e/total_n:.0%})." if total_n else
              "No joinable exits — radar/wallet overlap too thin.", "",
              "## Verdict", "",
              "The hands grade measures HOLD temperament (bags, ridden",
              "multiples), and this study asks a different question — exit",
              "quality. If the by-grade rates above are flat, the grade does",
              "NOT predict sold-too-early at the population level, and the",
              "ghost leader-keep A/B (which tests holding WITH a leader, not",
              "selling with them) stays the deciding measurement. Wallets at",
              "the top of the per-wallet table are measured paper hands",
              "regardless of grade — candidates for a per-wallet exit-quality",
              "feature if leader-keep proves out.", ""]
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print(f"wrote {args.out}  (exits joined: {total_n})")
    for h in ("diamond", "mid", "paper"):
        n, early = by_hands.get(h, (0, 0))
        print(f"  {h:8s} {early}/{n}" + (f" = {early/n:.0%}" if n else ""))


if __name__ == "__main__":
    main()
