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


def leader_pnl(ledger_path: str) -> dict[str, dict]:
    """Per-leader copy P&L keyed by the wallet short-code that appears in a
    copy:XXXX reason. Joins closes to their opening lane (which carries the
    leader), summing lifetime and trailing-7d realized P&L + close counts."""
    out: dict[str, dict] = {}
    live: dict[str, dict] = {}
    week_start = time.time() - 7 * 86400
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
                    reason = (o or {}).get("reason") or ""
                    if float(row.get("fraction") or 1.0) >= 1.0:
                        live.pop(row.get("mint"), None)
                    if not reason.startswith("copy:"):
                        continue
                    short = reason.split(":", 1)[1]
                    try:
                        pnl = float(row.get("pnl_usd"))
                    except (TypeError, ValueError):
                        continue
                    s = out.setdefault(short, {"pnl_usd": 0.0, "closes": 0,
                                               "pnl_7d": 0.0})
                    s["pnl_usd"] += pnl
                    s["closes"] += 1
                    if float(row.get("t") or 0.0) >= week_start:
                        s["pnl_7d"] += pnl
    return out


def _leader_watch(cfg, min_closes: int = 5, top: int = 12) -> list[str]:
    """A worst-first table of roster leaders we've actually copied, with the
    insider verdict beside our realized P&L on them — the evidence a human
    reviews to make kick/keep calls. Below it, the count of flagged leaders
    with no copy history yet (transfer test pending)."""
    from . import insider
    from .models import leader_badge, hands_for_row
    data_dir = cfg.data_dir
    pnl = leader_pnl(os.path.join(data_dir, "ledger.jsonl"))
    try:
        with open(os.path.join(data_dir, "tracked.json"),
                  encoding="utf-8") as f:
            roster = json.load(f)
    except (OSError, ValueError):
        roster = {}

    def verdict_of(row):
        ins = (row or {}).get("insider")
        return ins.get("verdict") if isinstance(ins, dict) else "clean"

    # map short-code -> full roster row (via matches the leading chars)
    def row_for(short):
        for w, r in roster.items():
            if w.startswith(short):
                return r
        return None

    rows = []
    for short, s in pnl.items():
        if s["closes"] < min_closes:
            continue
        r = row_for(short)
        badge = leader_badge(r, hands_for_row(r)) if r else "?"
        # a leader no longer on the roster has no current verdict — say so,
        # don't imply "clean"
        verdict = verdict_of(r) if r else "—"
        rows.append((s["pnl_usd"], short, badge, verdict,
                     s["closes"], s["pnl_7d"]))
    if not rows:
        return []
    rows.sort(key=lambda x: x[0])            # worst first
    lines = ["", "## Leader watch (copied leaders, worst first)", "",
             "| leader | badge | insider | copy P&L | closes | 7d |",
             "|---|---|---|---|---|---|"]
    for pnl_usd, short, badge, verdict, closes, pnl_7d in rows[:top]:
        lines.append(f"| {short} | {badge} | {verdict} | ${pnl_usd:+.2f} "
                     f"| {closes} | ${pnl_7d:+.2f} |")

    # flagged-but-uncopied: rings/inconclusive with no copy record yet
    copied = set(pnl)
    pending = 0
    for w, r in roster.items():
        v = verdict_of(r)
        if v in ("insider-ring", "insider-lineage", "sniper-profile"):
            if not any(w.startswith(s) for s in copied):
                pending += 1
    if pending:
        lines += ["", f"_{pending} flagged leaders have no copy history yet "
                  f"— transfer test pending._"]
    return lines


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


def _second_chance(cfg, liq_min: float = 15000.0,
                   age_min_m: float = 30.0) -> list[str]:
    """Daily scoreboard for the WIFARG question: inside the safety-rejected
    copy cohort (already shadow-marked as copy-skipped), how does the
    deep-liquidity + settled-age subset perform? Measured 2026-07-15:
    the filter cut the halving rate 59%->21% at ~same winner rate — this
    section watches whether that holds before any gate is loosened."""
    path = os.path.join(cfg.data_dir, "shadow-scored.jsonl")
    day_cut = time.time() - 86400
    cohort, day = [], []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m.get("kind") != "copy-skipped":
                    continue
                f = m.get("f") or {}
                if not (m.get("p0") and m.get("p240") is not None):
                    continue
                if (f.get("liq") or 0) < liq_min or (f.get("age") or 0) < age_min_m:
                    continue
                cohort.append(m)
                if m.get("t0", 0) >= day_cut:
                    day.append(m)
    except OSError:
        return []
    if not cohort:
        return []

    def stats(ms):
        outs = sorted(m["p240"] / m["p0"] for m in ms)
        med = outs[len(outs) // 2]
        win = sum(1 for x in outs if x >= 1.5)
        rug = sum(1 for x in outs if x <= 0.5)
        return len(outs), med, win, rug

    n, med, win, rug = stats(cohort)
    lines = ["", "## Second chance (safety-rejected, liq>=15k, age>=30m)", "",
             f"- lifetime: {n} would-be entries | median 4h {med:.2f}x | "
             f">=1.5x: {win} ({win / n * 100:.0f}%) | halved: {rug} "
             f"({rug / n * 100:.0f}%)"]
    if day:
        dn, dmed, dwin, drug = stats(day)
        lines.append(f"- last 24h: {dn} | median {dmed:.2f}x | >=1.5x {dwin} "
                     f"| halved {drug}")
    lines.append("- gate stays CLOSED until this cohort proves positive "
                 "expectancy (evidence first)")
    return lines


def grading_line(cfg, now: float | None = None) -> str:
    """One line of grading throughput: the roster fills only as fast as the
    grader runs, so the daily brief shows the pipe (graded/passed last 24h)
    next to the seats it feeds (roster/sensors) — all from files that
    already exist, no new measurements."""
    now = now or time.time()
    data_dir = cfg.data_dir

    def _read(name):
        try:
            with open(os.path.join(data_dir, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    graded = _read("graded.json")
    day = [r for r in graded.values()
           if now - float(r.get("graded_at") or 0) <= 86400]
    passed = sum(1 for r in day if r.get("passed"))
    scfg = getattr(cfg, "scout", object())
    roster_cap = int(getattr(scfg, "max_wallets", 0) or 0)
    sensor_cap = int(getattr(scfg, "max_sensors", 0) or 0)
    return (f"**Grading**: {len(day)} graded / {passed} passed last 24h · "
            f"roster {len(_read('tracked.json'))}/{roster_cap} · "
            f"sensors {len(_read('sensors.json'))}/{sensor_cap} · "
            f"graded pool {len(graded)}")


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
    lines += [grading_line(cfg), ""]
    lines += [f"**Earning lanes** (proven-wallet entries): "
              f"today ${earn_day:+.2f}, lifetime ${earn_life:+.2f}", ""]
    lines += _lane_table(lanes, earning, status)
    lines += ["", f"**Experiment lanes** (paper R&D — tuition, not losses): "
              f"today ${exp_day:+.2f}, lifetime ${exp_life:+.2f}", ""]
    lines += _lane_table(lanes, experiment, status)
    lines += _leader_watch(cfg)
    lines += _second_chance(cfg)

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
