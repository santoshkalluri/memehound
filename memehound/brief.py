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

from .shadow_store import unique_export_row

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


SECOND_CHANCE_MATURE_S = 14 * 86400


def _second_chance(cfg, liq_min: float = 15000.0,
                   age_min_m: float = 30.0) -> list[str]:
    """Daily scoreboard for the WIFARG question. The 08-03 adversarial
    study exposed that this section had measured slip/chase skips while
    LABELED "safety-rejected" (the reject path wrote no marks from 07-02
    to 08-04). Truly safety-rejected marks exist from 08-04; this section
    switches to them once that cohort is >=14 days old, and until then
    says plainly which cohort it is reading. Hard-leg refusals
    (honeypot/roundtrip/authorities) never count — mechanical scams are
    not second-chance material."""
    path = os.path.join(cfg.data_dir, "shadow-scored.jsonl")
    now = time.time()
    day_cut = now - 86400
    skips, rejected = [], []
    seen_ids = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if not unique_export_row(m, seen_ids):
                    continue
                kind = m.get("kind")
                if kind not in ("copy-skipped", "safety-rejected"):
                    continue
                f = m.get("f") or {}
                if not (m.get("p0") and m.get("p240") is not None):
                    continue
                if (f.get("liq") or 0) < liq_min or (f.get("age") or 0) < age_min_m:
                    continue
                if kind == "copy-skipped":
                    skips.append(m)
                elif not f.get("hard"):
                    rejected.append(m)
    except OSError:
        return []
    mature = (rejected
              and now - min(m.get("t0", now) for m in rejected)
              >= SECOND_CHANCE_MATURE_S)
    cohort = rejected if mature else skips
    header = ("## Second chance (safety-rejected, liq>=15k, age>=30m)"
              if mature else
              "## Second chance (slip/chase skips — NOT safety-rejected; "
              f"safety-rejected cohort maturing, {len(rejected)} marks so far)")
    lines = _second_chance_scorer(cfg)
    if not cohort:
        return lines

    def stats(ms):
        outs = sorted(m["p240"] / m["p0"] for m in ms)
        med = outs[len(outs) // 2]
        win = sum(1 for x in outs if x >= 1.5)
        rug = sum(1 for x in outs if x <= 0.5)
        return len(outs), med, win, rug

    n, med, win, rug = stats(cohort)
    body = ["", header, "",
            f"- lifetime: {n} would-be entries | median 4h {med:.2f}x | "
            f">=1.5x: {win} ({win / n * 100:.0f}%) | halved: {rug} "
            f"({rug / n * 100:.0f}%)"]
    day = [m for m in cohort if m.get("t0", 0) >= day_cut]
    if day:
        dn, dmed, dwin, drug = stats(day)
        body.append(f"- last 24h: {dn} | median {dmed:.2f}x | >=1.5x {dwin} "
                    f"| halved {drug}")
    body.append("- gate stays CLOSED until this cohort proves positive "
                "expectancy (evidence first)")
    return body + lines


def _second_chance_scorer(cfg) -> list[str]:
    """One line from the nightly offline scorer (Phase 0): the
    pre-registered arm/park status and its rolling numbers. ARMED is a
    recommendation to the owner, never an action. The rug-band sub-line
    (08-04) pools the same 14d window per creator rug-ratio band —
    information only, the arm rule stays pooled."""
    path = os.path.join(cfg.data_dir, "second-chance-scoreboard.jsonl")
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    if not rows:
        return []
    last = rows[-1]
    arm = last.get("arm") or {}
    mean = arm.get("harsh_14d_mean")
    mean_s = f"{mean * 100:+.1f}%" if mean is not None else "n/a"
    out = ["", f"- offline scorer: **{arm.get('status', 'PARKED')}** | "
               f"harsh 14d mean {mean_s} on {arm.get('n_14d', 0)} entries "
               f"| green {arm.get('green_streak', 0)}/7 to arm, "
               f"red {arm.get('red_streak', 0)}/5 to park"]
    cut = float(last.get("t") or 0) - SECOND_CHANCE_MATURE_S
    pool: dict[str, dict] = {}
    for r in rows:
        if float(r.get("t") or 0) < cut:
            continue
        for name, b in (r.get("bands") or {}).items():
            agg = pool.setdefault(name, {"n": 0, "harsh_sum": 0.0})
            agg["n"] += int(b.get("n") or 0)
            agg["harsh_sum"] += float(b.get("harsh_sum") or 0.0)
    if pool:
        parts = []
        for name in ("borderline", "flagrant", "low", "unknown"):
            agg = pool.get(name)
            if not agg:
                continue
            m = (f"{agg['harsh_sum'] / agg['n'] * 100:+.1f}%"
                 if agg["n"] else "n/a")
            parts.append(f"{name} n={agg['n']} harsh {m}")
        out.append("  - by creator rug band (14d, info only — arm rule "
                   "stays pooled): " + " · ".join(parts))
    return out


def _bags_line(cfg) -> list[str]:
    """One line splitting the two bag classes — the third-strike bag is a
    2026-08-04 experiment and gets judged on its OWN realized number, never
    blended into the micro-bag record. Reads the daemon's persisted state
    (the brief runs out-of-process)."""
    try:
        with open(os.path.join(cfg.data_dir, "trader_state.json"),
                  encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return []
    bags = list((st.get("micro_bags") or {}).values())
    strikes = sum(1 for b in bags
                  if (b or {}).get("kind") == "third-strike")
    micro = max(0, len(bags) - strikes)
    total = float(st.get("bag_realized_total") or 0.0)
    ts_real = float(st.get("bag_realized_third_strike") or 0.0)
    return ["", f"**Bags**: micro {micro} held "
                f"(${total - ts_real:+.2f} realized lifetime) · "
                f"third-strike {strikes} held (${ts_real:+.2f})"]


def _graveyard_line(cfg) -> list[str]:
    """Live write-offs leave real tokens stranded in the wallet BY DESIGN
    (owner 2026-08-04: free dead-cat lottery, never auto-retried) — the
    brief keeps the corpse pile visible so a revived one gets claimed.
    Absent file = paper mode / no write-offs = no line."""
    path = os.path.join(cfg.data_dir, "token-graveyard.jsonl")
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(r, dict):
                    rows.append(r)
    except OSError:
        return []
    if not rows:
        return []
    booked = sum(float(r.get("booked_usd") or 0.0) for r in rows)
    return [f"**Graveyard**: {len(rows)} written-off coin(s), tokens still "
            f"in the wallet (booked ${booked:+.2f}) · last: "
            f"{rows[-1].get('symbol') or rows[-1].get('mint', '?')[:8]}"]


def experiments_block(cfg, now: float | None = None) -> list[str]:
    """The compact Experiments block, rendered FROM the registry (THE
    EXPERIMENT STANDARD, memehound/experiments.py, 2026-08-14) — replaces
    the ad-hoc experiments_line in the rendered brief, which listed retired
    experiments forever and could not show a recorded verdict.
    experiments_line stays below for direct callers and as the fallback:
    a registry defect must degrade to the old line, never take the whole
    brief down."""
    try:
        from . import experiments
        lines = experiments.brief_lines(cfg.data_dir, now)
        if lines:
            return lines
    except Exception:
        pass
    return [experiments_line(cfg, now)]


def experiments_line(cfg, now: float | None = None) -> str:
    """One line: the running experiments and their verdict dates, derived
    from each system's own artifacts (never hardcoded): verdict = the
    experiment's first recorded run + 7 days (the owner's 1-week clocks,
    2026-08-03/04). An experiment with no artifact reads 'not started'."""
    now = now or time.time()
    data_dir = cfg.data_dir

    def _verdict(start_t: float | None) -> str:
        if not start_t:
            return "not started"
        return "verdict " + date.fromtimestamp(start_t + 7 * 86400).isoformat()

    def _grader_start():
        # earliest run stamp in data/wallet-grader/ (YYYYMMDD-HHMMSS-*.json)
        try:
            names = sorted(n for n in os.listdir(
                os.path.join(data_dir, "wallet-grader"))
                if n.endswith("-summary.json"))
            ts = time.strptime(names[0].split("-summary")[0],
                               "%Y%m%d-%H%M%S")
            return time.mktime(ts)
        except (OSError, ValueError, IndexError):
            return None

    def _refined_start():
        try:
            with open(os.path.join(data_dir, "v2",
                                   "refined-signals-runs.jsonl"),
                      encoding="utf-8") as fh:
                return float(json.loads(fh.readline()).get("started_at"))
        except (OSError, ValueError, TypeError):
            return None

    def _clock_start(name):
        # exp3/4/5 clock files share one shape: {"started_at": epoch}
        try:
            with open(os.path.join(data_dir, name), encoding="utf-8") as fh:
                return float(json.load(fh).get("started_at"))
        except (OSError, ValueError, TypeError):
            return None

    def _pinned_verdict(name):
        # clocks that carry a PINNED calendar verdict ({"verdict_date"}) —
        # whale-ab's is the mooner re-run date, not started_at + 7d
        try:
            with open(os.path.join(data_dir, name), encoding="utf-8") as fh:
                d = json.load(fh)
            if not d.get("started_at"):
                return "not started"
            pinned = d.get("verdict_date")
            return ("verdict " + str(pinned) if pinned
                    else _verdict(float(d["started_at"])))
        except (OSError, ValueError, TypeError):
            return "not started"
    return (f"**Experiments**: wallet-grader {_verdict(_grader_start())} · "
            f"refined first-finder {_verdict(_refined_start())} · "
            f"ag-stamps {_verdict(_clock_start('ag-stamps-started.json'))} · "
            f"dev-stamps {_verdict(_clock_start('dev-stamps-started.json'))}"
            f" · x-first {_pinned_verdict('x-first-started.json')}"
            f" · relook-ab {_verdict(_clock_start('relook-ab-started.json'))}"
            f" · whale-ab {_pinned_verdict('whale-ab-started.json')}")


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


def bench_line(cfg, now: float | None = None) -> str | None:
    """One compact line: the bench at a glance (B4, grader overhaul
    2026-08-11) — size, benched veterans, comebacks this week
    (bench→roster/watch promotions), and how many re-tests fall due in the
    next 24h. Reads data/bench.json directly (the brief runs
    out-of-process); no file = the bench is dark (scout.bench_enabled off)
    = no line — the brief needs no flag of its own to stay inert."""
    now = now or time.time()
    try:
        with open(os.path.join(cfg.data_dir, "bench.json"),
                  encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    wallets = d.get("wallets") or {}
    week = now - 7 * 86400

    def _f(v):
        try:
            return float(v or 0.0)
        except (TypeError, ValueError):
            return 0.0

    rows = [r for r in wallets.values() if isinstance(r, dict)]
    vets = sum(1 for r in rows if r.get("veteran"))
    comebacks = sum(1 for c in d.get("comebacks") or []
                    if isinstance(c, dict) and _f(c.get("t")) >= week
                    and c.get("to") in ("roster", "watch"))
    due = sum(1 for r in rows if _f(r.get("next_due")) <= now + 86400)
    return (f"**Bench**: {len(wallets)} benched ({vets} veterans) · "
            f"{comebacks} comeback(s) this week · {due} due in 24h")


def governor_line(cfg, now: float | None = None) -> str | None:
    """One compact line: where the master grading budget went today (C1,
    grader overhaul plan §7 verification — "grading spend visible per
    line"). Reads data/grading-spent.json directly (the brief runs
    out-of-process); no file, a stale day, or an empty book = no line —
    inert while scout.master_grading_governor ships DISARMED."""
    now = now or time.time()
    try:
        with open(os.path.join(cfg.data_dir, "grading-spent.json"),
                  encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) \
            or d.get("day") != time.strftime("%Y-%m-%d", time.gmtime(now)):
        return None
    try:
        total = int(d.get("total") or 0)
    except (TypeError, ValueError):
        return None
    lines_book = d.get("lines") if isinstance(d.get("lines"), dict) else {}
    budget = int(getattr(getattr(cfg, "scout", object()),
                         "grading_day_call_budget", 100_000) or 100_000)

    def _n(v):
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    order = ("roster", "bench", "watch", "lists", "hunt", "miner")
    parts = [f"{ln} {_n(lines_book.get(ln)):,}" for ln in order
             if _n(lines_book.get(ln))]
    return (f"**Grading budget**: {total:,}/{budget:,} calls today"
            + (" · " + " · ".join(parts) if parts else ""))


def cohort_line(cfg, now: float | None = None) -> str | None:
    """$/copy, plan cohort vs incumbent cohort (C5 — the grader overhaul's
    PRE-REGISTERED verdict instrument: same weeks, same market, same fees,
    same pricing era; checkpoint deploy+14d, verdict deploy+28d).

    Reads only cohort-STAMPED close rows (stamped at write time by the
    trader — never archaeology). A copy = a close that fully retired its
    position (booked_full, falling back to fraction >= 1); partial-close
    P&L still sums into its cohort. Dark until the tagging flag arms and
    stamped closes exist — no flag needed here to stay inert."""
    per: dict[str, dict] = {}
    for path in _ledger_paths(os.path.join(cfg.data_dir, "ledger.jsonl")):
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
                if not isinstance(row, dict) or row.get("kind") != "close":
                    continue
                coh = row.get("cohort")
                if coh not in ("plan", "incumbent", "other"):
                    continue
                try:
                    pnl = float(row.get("pnl_usd"))
                except (TypeError, ValueError):
                    continue
                s = per.setdefault(coh, {"pnl": 0.0, "copies": 0})
                s["pnl"] += pnl
                full = row.get("booked_full")
                if full is None:
                    full = float(row.get("fraction") or 1.0) >= 1.0
                s["copies"] += bool(full)
    if not per:
        return None

    def _col(coh):
        s = per.get(coh, {"pnl": 0.0, "copies": 0})
        rate = s["pnl"] / s["copies"] if s["copies"] else 0.0
        return f"{coh} ${rate:+.2f}/copy ({s['copies']} copies)"

    line = f"**Cohorts**: {_col('plan')} vs {_col('incumbent')}"
    if per.get("other", {}).get("copies"):
        line += f" · other {per['other']['copies']}"
    return line


def self_audit_line(cfg, now: float | None = None) -> str:
    """One line: did last night's self-audit find our numbers disagreeing
    with the outside world? `OK`, or the alarms with their numbers.

    The two worst bugs of 2026 (the month-long entry-pricing bug and the
    bag-staleness bug) both survived because nothing compared our numbers to
    an independent source. `memehound.selfaudit` runs that comparison nightly
    at 04:40; this line is where it shouts. A missing or stale report reads as
    'no report' / 'STALE', never as a pass."""
    try:
        from .selfaudit import brief_line
        return brief_line(cfg.data_dir, now)
    except Exception:
        return "**self-audit**: no report"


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
    _gov = governor_line(cfg)
    if _gov:
        lines += [_gov, ""]
    _bench = bench_line(cfg)
    if _bench:
        lines += [_bench, ""]
    _cohorts = cohort_line(cfg)
    if _cohorts:
        lines += [_cohorts, ""]
    lines += experiments_block(cfg) + [""]
    lines += [self_audit_line(cfg), ""]
    from . import moonernet
    _mn = moonernet.brief_lines(cfg)
    if _mn:
        lines += _mn + [""]
    # ONE pnl number (owner ruling, final 2026-08-05): the era-2 running
    # total; the pre-cut book is one `prior book` sub-line. No dates, no
    # split phrasing — the why lives in CHANGELOG/research.
    from .eras import PNL_LABEL, PRIOR_LABEL, realized_split
    split = realized_split(data_dir)
    if split is not None:
        lines += [f"**{PNL_LABEL}**: ${split['honest_usd']:+.2f}",
                  f"_{PRIOR_LABEL}: ${split['pre_usd']:+.2f}_", ""]
    lines += [f"**Earning lanes** (proven-wallet entries): "
              f"today ${earn_day:+.2f}, lifetime ${earn_life:+.2f}", ""]
    lines += _lane_table(lanes, earning, status)
    lines += ["", f"**Experiment lanes** (paper R&D — tuition, not losses): "
              f"today ${exp_day:+.2f}, lifetime ${exp_life:+.2f}", ""]
    lines += _lane_table(lanes, experiment, status)
    lines += _leader_watch(cfg)
    lines += _second_chance(cfg)
    lines += _bags_line(cfg)
    lines += _graveyard_line(cfg)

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
