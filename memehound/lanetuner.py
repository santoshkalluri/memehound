"""THE LANE TUNER — the standing factory that learns each lane's best exit
playbook from its own honest-era receipts. Report-only: it changes nothing
by itself, it writes data/lane-tuner/report-YYYYMMDD.md + latest.json and
prints one line for the journal.

Method is the stop-loss audit's counterfactual grid, generalized
(research/audit-2026-08-03/stop-loss-per-lane-audit.md is the template;
relook-buy-vs-exit-study.md the precedent):

- INPUT: era-2 rows ONLY (pricing_era == HONEST_ERA). Era-1 and exact-route
  era-3 rows never
  enter — their entry prints ran 7-13% rich (pricing-truth-verification),
  so any playbook tuned on them would be tuned on fiction. Episodes are
  open->close joins per mint, exactly brief.lane_split's pop-before-parse
  discipline; post-pop micro-bag closes attach to their episode's actual
  P&L (the re-look study's episode convention).
- PATHS: every era-2 ledger print for the mint + the shadow scorer's
  p0/p15/p60/p240 checkpoints. Corrupt-print guard: prints capped at
  50x entry (winsorized, the audits' x<=50 rule).
- THE GRID per lane: stop x hold-cap x first-bank x trail (180 combos,
  bounded by construction). Each of the lane's real entries is replayed
  under each combo WITH the lane's real rug-class/route-stop exits —
  those always fire at their actual time and fill (price-independent,
  non-negotiable; a playbook may never pretend it would have dodged a rug).
- HARSH FILLS (audit conventions): stop/trail fill = gap-through crossing
  print (never better than the level) x 0.9; scheduled sells (first-bank,
  hold-cap, terminal mark) = observed print x 0.97. MORTALITY RULE: a
  position the sim still holds when the coin stopped printing within 30
  minutes of the real book's final exit, with a falling last ratio, is
  DEAD — it rides to zero. (The stop audit's first pass without this rule
  flattered wide stops badly; dead coins stop printing.)
- EXCLUSIONS: whale-contract A/B episodes (either arm) are experimental
  exits — tuning on them double-dips; they are tagged and skipped. The
  re-look exit A/B stays IN (both arms, it is the lane's deployed
  contract) but the report names the arm split so nobody reads arm-B rows
  as the old ladder.
- CONFIDENCE: n < THIN_N is "thin" and NEVER a candidate no matter the
  delta; delta below 20% of |actual| (with a $10 floor) is "noise";
  everything else is a CANDIDATE for a paper A/B — a report line, not a
  config change.

The report states its own sample window. Dollars use the ledger's own
pnl_usd for the actual column and sol x SOL_USD for sim basis (stated
assumption, same as the re-look study).
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import date

from .eras import HONEST_ERA, ledger_paths
from .shadow_store import unique_export_row

# ---- conventions (all pinned by tests) ---------------------------------
SOL_USD = 74.0            # stated basis assumption (relook study convention)
WINSOR_X = 50.0           # corrupt-print guard: cap path prints at 50x entry
STOP_FILL = 0.90          # harsh: stop/trail fills at crossing print x 0.9
SELL_HAIRCUT = 0.97       # scheduled sells (bank / hold-cap / terminal mark)
MORTALITY_GAP_S = 1800.0  # no prints >=30min past the real final exit -> dead
THIN_N = 30               # below this a lane is "thin", never CANDIDATE
NOISE_PCT = 0.20          # delta under 20% of |actual| is "noise"
NOISE_FLOOR_USD = 10.0    # ...with a $10 floor so $0-lanes can't be candidates
BANK_FRACTION = 0.25      # first-bank sells a quarter (the ladder's early_tp)
S_TIER_SOL = 0.26         # copy stake above this = s-tier copy (stop audit)

# the grid — bounded by construction (5 x 4 x 3 x 3 = 180 combos)
STOPS = (-20, -30, -40, -50, None)
HOLD_CAPS_H = (1, 4, 12, None)
FIRST_BANKS = (30, 40, 60)
TRAILS = (35, 45, 55)
COMBOS = [(s, h, b, tr) for s in STOPS for h in HOLD_CAPS_H
          for b in FIRST_BANKS for tr in TRAILS]

# rug-class exits always fire in every counterfactual (trader.py
# RUG_EXIT_REASONS + manual owner action)
ALWAYS_FIRE = frozenset({"rug-risk", "liquidity-rug", "warden-rug",
                         "dead-token", "dev-sold", "route-stop"})

# current deployed rules, for the report's "current" column context
CURRENT_RULES = ("global stop -20 / 6h max-hold / +40 bank-quarter / "
                 "30 trail; re-look+second-look A/B arm B: -40 stop + 4h box")


def lane_of(open_row: dict) -> str:
    """Lane key from the open's reason prefix; copy splits by stake into
    s-tier (the stop audit's >0.26 SOL cut — S-tier copies never stop out,
    they deserve their own playbook row)."""
    lane = (open_row.get("reason") or "unknown").split(":")[0]
    if lane == "copy":
        try:
            if float(open_row.get("sol") or 0.0) > S_TIER_SOL:
                return "s-tier-copy"
        except (TypeError, ValueError):
            pass
    return lane


def iter_era2_rows(paths):
    """Yield honest-era ledger rows only. THE era gate: era-1 rows (no
    stamp, or stamp < HONEST_ERA) never enter the tuner."""
    for path in paths:
        try:
            fh = open(path, encoding="utf-8")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                try:
                    era = int(row.get("pricing_era") or 0)
                except (TypeError, ValueError):
                    era = 0
                if era == HONEST_ERA:
                    yield row


def build_episodes(rows) -> tuple[list[dict], dict]:
    """open->close episodes from honest-era rows. Returns (episodes,
    stats). Whale-contract A/B episodes (whale_arm on any of their rows,
    or a whale_contract/whale_qualify row while held) are tagged excluded
    and counted in stats — never tuned on."""
    episodes: list[dict] = []
    live: dict[str, dict] = {}       # mint -> episode being built
    last_ep: dict[str, dict] = {}    # mint -> last finished episode
    stats = {"whale_excluded": 0, "orphan_closes": 0,
             "relook_arm_a": 0, "relook_arm_b": 0}
    for row in rows:
        kind = row.get("kind")
        mint = row.get("mint")
        if not mint:
            continue
        if kind == "open":
            try:
                entry = float(row.get("price") or 0.0)
                sol = float(row.get("sol") or 0.0)
            except (TypeError, ValueError):
                continue
            ep = {"mint": mint, "lane": lane_of(row), "t0": float(row["t"]),
                  "entry": entry, "sol": sol, "closes": [],
                  "pnl_actual": 0.0, "whale": bool(row.get("whale_arm")),
                  "relook_arm": row.get("relook_arm") or "",
                  "final_close_t": None, "fully_closed": False}
            live[mint] = ep
            episodes.append(ep)
        elif kind == "close":
            ep = live.get(mint)
            if ep is None:
                # post-pop micro-bag rows belong to the episode they trail
                ep = last_ep.get(mint)
                if ep is not None:
                    stats["orphan_closes"] += 1
                    try:
                        ep["pnl_actual"] += float(row.get("pnl_usd"))
                    except (TypeError, ValueError):
                        pass
                continue
            if row.get("whale_arm"):
                ep["whale"] = True
            # pop-before-parse (brief.py lesson): a junk-pnl full close
            # must still retire its open
            try:
                frac = float(row.get("fraction") or 1.0)
            except (TypeError, ValueError):
                frac = 1.0
            if frac >= 1.0:
                ep["fully_closed"] = True
                ep["final_close_t"] = float(row.get("t") or ep["t0"])
                live.pop(mint, None)
                last_ep[mint] = ep
            try:
                pnl = float(row.get("pnl_usd"))
            except (TypeError, ValueError):
                continue
            ep["pnl_actual"] += pnl
            try:
                price = float(row.get("price") or 0.0)
            except (TypeError, ValueError):
                price = 0.0
            ep["closes"].append((float(row.get("t") or 0.0), price, frac,
                                 row.get("reason") or ""))
        elif kind in ("whale_contract", "whale_qualify") or \
                row.get("whale_arm"):
            ep = live.get(mint)
            if ep is not None:
                ep["whale"] = True
    kept = []
    for ep in episodes:
        if ep["whale"]:
            stats["whale_excluded"] += 1
            continue
        kept.append(ep)
        if ep["relook_arm"] == "a":
            stats["relook_arm_a"] += 1
        elif ep["relook_arm"] == "b":
            stats["relook_arm_b"] += 1
    return kept, stats


def build_paths(rows, mints: set, shadow_path: str | None = None) -> dict:
    """mint -> sorted [(t, price)] from every honest-era ledger print plus
    the shadow scorer's 4 checkpoints per scoring row."""
    paths: dict[str, list] = {}
    for row in rows:
        mint = row.get("mint")
        if mint not in mints:
            continue
        try:
            t = float(row.get("t"))
            p = float(row.get("price"))
        except (TypeError, ValueError):
            continue
        if p > 0:
            paths.setdefault(mint, []).append((t, p))
    if shadow_path:
        seen_ids = set()
        try:
            fh = open(shadow_path, encoding="utf-8")
        except OSError:
            fh = None
        if fh is not None:
            with fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not unique_export_row(row, seen_ids):
                        continue
                    mint = row.get("mint")
                    if mint not in mints:
                        continue
                    try:
                        t0 = float(row.get("t0"))
                    except (TypeError, ValueError):
                        continue
                    for key, dt in (("p0", 0.0), ("p15", 900.0),
                                    ("p60", 3600.0), ("p240", 14400.0)):
                        try:
                            p = float(row.get(key))
                        except (TypeError, ValueError):
                            continue
                        if p > 0:
                            paths.setdefault(mint, []).append((t0 + dt, p))
    for pts in paths.values():
        pts.sort()
    return paths


def replay(ep: dict, path: list, stop, hold_h, bank, trail) -> float | None:
    """One episode under one combo. Returns sim pnl in USD, or None when
    the episode has no usable path. The lane's real rug-class exits always
    fire at their actual time and fill."""
    entry = ep["entry"]
    if not entry or entry <= 0:
        return None
    basis = ep["sol"] * SOL_USD
    cap = entry * WINSOR_X
    # merge prints (winsorized) with the episode's always-fire real exits
    events = [(t, 0, min(p, cap)) for (t, p) in path
              if t >= ep["t0"] and p > 0]
    for (t, price, _frac, reason) in ep["closes"]:
        if reason in ALWAYS_FIRE or reason.startswith("manual"):
            events.append((t, 1, price if price > 0 else 0.0))
    if not events:
        return None
    events.sort()
    rem, banked, peak, pnl = 1.0, False, 0.0, 0.0
    last_t = last_x = prev_x = None
    for (t, kind, p) in events:
        if kind == 1:                       # rug-class / manual: real fill
            pnl += rem * basis * ((p / entry) - 1.0)
            rem = 0.0
            break
        x = p / entry
        prev_x, last_x, last_t = last_x, x, t
        # harshest first: the stop is checked before anything kinder
        if stop is not None and x <= 1.0 + stop / 100.0:
            fill = min(p, entry * (1.0 + stop / 100.0)) * STOP_FILL
            pnl += rem * basis * ((fill / entry) - 1.0)
            rem = 0.0
            break
        if hold_h is not None and t >= ep["t0"] + hold_h * 3600.0:
            pnl += rem * basis * ((p * SELL_HAIRCUT / entry) - 1.0)
            rem = 0.0
            break
        if banked:
            peak = max(peak, p)
            if p <= peak * (1.0 - trail / 100.0):
                fill = p * STOP_FILL
                pnl += rem * basis * ((fill / entry) - 1.0)
                rem = 0.0
                break
        elif x >= 1.0 + bank / 100.0:
            pnl += BANK_FRACTION * basis * ((p * SELL_HAIRCUT / entry) - 1.0)
            rem -= BANK_FRACTION
            banked, peak = True, p
    if rem > 0.0:
        # mortality rule: the coin stopped printing right after the real
        # book left and was falling -> the sim's held remainder is DEAD
        dead = (ep["fully_closed"] and ep["final_close_t"] is not None
                and last_t is not None
                and last_t < ep["final_close_t"] + MORTALITY_GAP_S
                and (prev_x is None or last_x < prev_x or last_x < 1.0))
        if dead:
            pnl += rem * basis * (0.0 - 1.0)
        else:
            pnl += rem * basis * ((last_x * SELL_HAIRCUT) - 1.0)
    return pnl


def tag_for(n: int, actual_usd: float, delta_usd: float) -> str:
    """Confidence tag. Thin samples are NEVER candidates — the whole
    point of a standing weekly factory is that it can afford to wait."""
    if n < THIN_N:
        return "thin"
    if delta_usd < max(NOISE_PCT * abs(actual_usd), NOISE_FLOOR_USD):
        return "noise"
    return "CANDIDATE"


def combo_name(combo) -> str:
    s, h, b, tr = combo
    return "stop %s / hold %s / bank +%d / trail %d" % (
        ("none" if s is None else str(s)),
        ("none" if h is None else "%dh" % h), b, tr)


def tune(episodes: list, paths: dict) -> dict:
    """Per-lane grid: actual net vs best combo's net over the SAME
    replayable episodes (apples to apples)."""
    lanes: dict[str, dict] = {}
    by_lane: dict[str, list] = {}
    for ep in episodes:
        by_lane.setdefault(ep["lane"], []).append(ep)
    for lane, eps in sorted(by_lane.items()):
        # replayable = has entry + at least one usable event
        replayable = [ep for ep in eps
                      if replay(ep, paths.get(ep["mint"], []),
                                *COMBOS[0]) is not None]
        n = len(replayable)
        actual = sum(ep["pnl_actual"] for ep in replayable)
        best_combo, best_net = None, None
        for combo in COMBOS:
            net = 0.0
            for ep in replayable:
                r = replay(ep, paths.get(ep["mint"], []), *combo)
                if r is not None:
                    net += r
            if best_net is None or net > best_net:
                best_combo, best_net = combo, net
        if best_net is None:
            best_net = 0.0
        delta = best_net - actual
        lanes[lane] = {
            "n": n, "n_opens": len(eps),
            "actual_usd": round(actual, 2),
            "best_combo": combo_name(best_combo) if best_combo else "-",
            "best": (None if best_combo is None else
                     {"stop": best_combo[0], "hold_h": best_combo[1],
                      "bank": best_combo[2], "trail": best_combo[3]}),
            "best_usd": round(best_net, 2),
            "delta_usd": round(delta, 2),
            "tag": tag_for(n, actual, delta),
        }
    return lanes


def one_liner(lanes: dict) -> str:
    cands = [(k, v) for k, v in lanes.items() if v["tag"] == "CANDIDATE"]
    thin = sum(1 for v in lanes.values() if v["tag"] == "thin")
    if cands:
        inner = ", ".join("%s %s +$%.0f" % (k, v["best_combo"],
                                            v["delta_usd"])
                          for k, v in cands)
        head = "lane tuner: %d candidate%s (%s)" % (
            len(cands), "s" if len(cands) != 1 else "", inner)
    else:
        head = "lane tuner: 0 candidates"
    return "%s · %d lane%s thin-n" % (head, thin,
                                      "s" if thin != 1 else "")


def render(lanes: dict, stats: dict, window: tuple | None,
           today: str) -> str:
    """The weekly report. It states its own sample window — a reader must
    never have to guess what era or days produced a verdict."""
    if window:
        w0 = time.strftime("%Y-%m-%d %H:%M", time.gmtime(window[0]))
        w1 = time.strftime("%Y-%m-%d %H:%M", time.gmtime(window[1]))
        days = (window[1] - window[0]) / 86400.0
        win_line = ("**Sample window: %s -> %s UTC (%.1f days of era-2 "
                    "entries; pricing_era == %d only — era-1 and exact-route "
                    "era-3 rows never enter).**" %
                    (w0, w1, days, HONEST_ERA))
        if days < 7.0:
            win_line += ("\n\nWindow is under a week — any CANDIDATE "
                         "below is provisional until a full week of "
                         "receipts backs it.")
    else:
        win_line = ("**Sample window: empty — no era-2 episodes yet "
                    "(pricing_era == %d only)." % HONEST_ERA)
    lines = [
        "# Lane tuner — %s" % today,
        "",
        "Report-only. The standing weekly factory replays each lane's "
        "honest-era entries through the exit grid "
        "(stop x hold-cap x first-bank x trail, %d combos) with the "
        "lane's real rug-class/route-stop exits always firing. "
        "Method: stop-loss-per-lane-audit's counterfactual grid — harsh "
        "fills (stop/trail = crossing print x %.1f, scheduled sells x "
        "%.2f), corrupt prints capped at %.0fx, mortality rule (a coin "
        "that stopped printing <=30min after the real exit while falling "
        "rides to zero). Sim basis sol x $%.0f; the actual column is the "
        "ledger's own pnl_usd." % (len(COMBOS), STOP_FILL, SELL_HAIRCUT,
                                   WINSOR_X, SOL_USD),
        "",
        win_line,
        "",
        "Current deployed rules: %s." % CURRENT_RULES,
        "",
        "Exclusions: %d whale-contract A/B episode(s) skipped (both arms "
        "— experimental exits, tuning on them double-dips). Re-look exit "
        "A/B stays in: arm A %d / arm B %d episodes (arm B already runs "
        "-40 + 4h box; its rows are the deployed contract, not the old "
        "ladder)." % (stats.get("whale_excluded", 0),
                      stats.get("relook_arm_a", 0),
                      stats.get("relook_arm_b", 0)),
        "",
        "| lane | n | actual $ | best combo | best $ | delta $ | tag |",
        "|---|---|---|---|---|---|---|",
    ]
    for lane, v in sorted(lanes.items(),
                          key=lambda kv: -abs(kv[1]["delta_usd"])):
        lines.append("| %s | %d | %+.2f | %s | %+.2f | %+.2f | %s |" % (
            lane, v["n"], v["actual_usd"], v["best_combo"],
            v["best_usd"], v["delta_usd"], v["tag"]))
    if not lanes:
        lines.append("| (no era-2 episodes yet) | | | | | | |")
    lines += [
        "",
        "Tags: n<%d = thin (never a candidate); delta under %d%% of "
        "|actual| (floor $%d) = noise; else CANDIDATE — a paper-A/B "
        "candidate, not a config change. The report matures as era-2 "
        "receipts accumulate." % (THIN_N, int(NOISE_PCT * 100),
                                  int(NOISE_FLOOR_USD)),
        "",
        "`%s`" % one_liner(lanes),
        "",
    ]
    return "\n".join(lines)


def run(data_dir: str, out_dir: str, shadow: str | None = None,
        today: str | None = None) -> str:
    """Build everything, write report + latest.json, return the one-liner."""
    rows = list(iter_era2_rows(ledger_paths(data_dir)))
    episodes, stats = build_episodes(rows)
    mints = {ep["mint"] for ep in episodes}
    if shadow is None:
        shadow = os.path.join(data_dir, "shadow-scored.jsonl")
    paths = build_paths(rows, mints, shadow)
    lanes = tune(episodes, paths)
    window = None
    if episodes:
        ts = [ep["t0"] for ep in episodes]
        window = (min(ts), max(ts))
    today = today or date.today().strftime("%Y%m%d")
    report = render(lanes, stats, window, today)
    line = one_liner(lanes)
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "report-%s.md" % today), "w",
              encoding="utf-8") as fh:
        fh.write(report)
    payload = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "era": HONEST_ERA,
        "window": (None if window is None else
                   {"start": window[0], "end": window[1],
                    "days": round((window[1] - window[0]) / 86400.0, 2)}),
        "grid_combos": len(COMBOS),
        "excluded": {"whale_ab_episodes": stats.get("whale_excluded", 0)},
        "relook_ab": {"arm_a": stats.get("relook_arm_a", 0),
                      "arm_b": stats.get("relook_arm_b", 0)},
        "lanes": lanes,
        "candidates": [k for k, v in lanes.items()
                       if v["tag"] == "CANDIDATE"],
        "line": line,
    }
    tmp = os.path.join(out_dir, ".latest.json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=1)
    os.replace(tmp, os.path.join(out_dir, "latest.json"))
    return line


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="memehound lane tuner "
                                 "(report-only exit-grid factory)")
    ap.add_argument("--data", default="data")
    ap.add_argument("--out", default=None,
                    help="default <data>/lane-tuner")
    args = ap.parse_args(argv)
    out = args.out or os.path.join(args.data, "lane-tuner")
    print(run(args.data, out))
    return 0


if __name__ == "__main__":              # pragma: no cover
    raise SystemExit(main())
