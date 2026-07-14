"""Morning brief: the numbers a human needs, written where a human looks.

The autopsy timer computes recall/capture daily and the ledger holds the
lane truth, but both land in journald/JSON no one reads (the 07-12 bleed
ran 20h before the lane split was computed by hand). This module renders
data/briefs/<date>.md from what already exists — no new measurements.
"""
from __future__ import annotations

import json
import os
import time
from datetime import date

# lanes whose entries come from proven-wallet actions; everything else is
# a paper experiment buying evidence, and their P&L must never blend
EARNING_LANES = ("copy", "convergence")


def _lane_key(reason: str) -> str:
    return (reason or "unknown").split(":")[0]


def _ledger_paths(ledger_path: str) -> list[str]:
    """The live ledger plus its rotated generations (ledger.jsonl.<ts>),
    oldest first so open->close joins stay chronological. Mirrors
    Trader._ledger_paths; 'lifetime' must not silently start at the last
    20MB rotation."""
    d = os.path.dirname(ledger_path) or "."
    base = os.path.basename(ledger_path)
    prefix = base + "."
    rotated = []
    try:
        for name in sorted(os.listdir(d)):
            if name.startswith(prefix) and name[len(prefix):].isdigit():
                rotated.append(os.path.join(d, name))
    except OSError:
        pass
    return rotated + [ledger_path]


def lane_split(ledger_path: str) -> dict[str, dict]:
    """Per-lane lifetime P&L from the ledger (all generations), joining
    closes to the open that created the position (close rows don't carry
    the entry lane)."""
    lanes: dict[str, dict] = {}
    live: dict[str, dict] = {}          # mint -> open row
    day_start = time.mktime(date.today().timetuple())
    for path in _ledger_paths(ledger_path):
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
                kind = row.get("kind")
                if kind == "open":
                    live[row.get("mint")] = row
                elif kind == "close":
                    o = live.get(row.get("mint"))
                    lane = _lane_key(o.get("reason") if o else "unknown")
                    s = lanes.setdefault(lane, {"closes": 0, "pnl_usd": 0.0,
                                                "day_pnl_usd": 0.0})
                    # pop-before-parse: a close with junk pnl must still
                    # retire its open, or every later close of that mint
                    # mis-joins to the stale lane
                    if float(row.get("fraction") or 1.0) >= 1.0:
                        live.pop(row.get("mint"), None)
                    try:
                        pnl = float(row.get("pnl_usd"))
                    except (TypeError, ValueError):
                        continue
                    s["closes"] += 1
                    s["pnl_usd"] += pnl
                    if float(row.get("t") or 0.0) >= day_start:
                        s["day_pnl_usd"] += pnl
    for s in lanes.values():
        s["pnl_usd"] = round(s["pnl_usd"], 2)
        s["day_pnl_usd"] = round(s["day_pnl_usd"], 2)
    return lanes


def lane_status(cfg) -> dict[str, str]:
    c = cfg.copy
    return {
        "copy": "on",
        "convergence": "on",
        "inflow": "on" if getattr(c, "smart_inflow_paper", False) else "PARKED",
        "whale-fomo": "on" if getattr(c, "whale_fomo_paper", False) else "PARKED",
        "fresh-green": "on" if getattr(c, "fresh_green_paper", False) else "PARKED",
        "launch": "on" if getattr(cfg.launch, "enabled", False) else "PARKED",
    }


def _lane_table(lanes: dict[str, dict], names: list[str],
                status: dict[str, str]) -> list[str]:
    out = ["| lane | closes | today | lifetime | status |",
           "|---|---|---|---|---|"]
    for name in names:
        s = lanes.get(name, {"closes": 0, "pnl_usd": 0.0, "day_pnl_usd": 0.0})
        out.append(f"| {name} | {s['closes']} | ${s['day_pnl_usd']:+.2f} "
                   f"| ${s['pnl_usd']:+.2f} | {status.get(name, 'on')} |")
    return out


def render_brief(cfg, today: str | None = None) -> str:
    today = today or date.today().isoformat()
    data_dir = cfg.data_dir
    lanes = lane_split(os.path.join(data_dir, "ledger.jsonl"))
    status = lane_status(cfg)
    earning = [n for n in EARNING_LANES]
    experiment = sorted(n for n in set(lanes) | set(status)
                        if n not in EARNING_LANES)

    def total(names):
        return (sum(lanes.get(n, {}).get("pnl_usd", 0.0) for n in names),
                sum(lanes.get(n, {}).get("day_pnl_usd", 0.0) for n in names))

    earn_life, earn_day = total(earning)
    exp_life, exp_day = total(experiment)
    lines = [f"# memehound brief — {today}", ""]
    lines += [f"**Earning lanes** (proven-wallet entries): "
              f"today ${earn_day:+.2f}, lifetime ${earn_life:+.2f}", ""]
    lines += _lane_table(lanes, earning, status)
    lines += ["", f"**Experiment lanes** (paper R&D — tuition, not losses): "
              f"today ${exp_day:+.2f}, lifetime ${exp_life:+.2f}", ""]
    lines += _lane_table(lanes, experiment, status)

    autopsy_path = os.path.join(data_dir, "v2", f"autopsy-{today}.json")
    try:
        with open(autopsy_path, encoding="utf-8") as f:
            a = json.load(f)
    except (OSError, ValueError):
        a = None
    lines += ["", "## Mooner autopsy (yesterday's runners)", ""]
    if a:
        gb = a.get("giveback") or {}
        va = a.get("vault") or {}
        lines += [
            f"- recall {a.get('recall')} — saw {a.get('seen')} of "
            f"{a.get('runners')} runners; captured {a.get('captured')} "
            f"(participation ${a.get('participation_pnl_usd')})",
            f"- giveback: banked ${gb.get('banked_usd')} of "
            f"${gb.get('peak_profit_usd')} peak "
            f"(capture ratio {gb.get('capture_ratio')})",
            f"- vault: {va.get('held')} moonbags, cost ${va.get('cost_usd')},"
            f" marked ${va.get('value_usd')}",
        ]
        best = va.get("best") or {}
        if best.get("symbol"):
            lines.append(f"- best bag: {best['symbol']} "
                         f"${best.get('value_usd')}")
    else:
        lines.append(f"- no autopsy file for {today} "
                     f"(expected {autopsy_path})")
    lines.append("")
    return "\n".join(lines)


def write_brief(cfg, today: str | None = None) -> str:
    today = today or date.today().isoformat()
    out_dir = os.path.join(cfg.data_dir, "briefs")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{today}.md")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(render_brief(cfg, today))
    os.replace(tmp, path)
    return path
