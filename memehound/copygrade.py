"""The copy grade (Category 3 part 4a/4b, 2026-09-25): did copying this
leader make US money?

The scout grade reads the leader's own chain record and does not predict
our result (plan, 09-25 data: passers lost 4.0% per copy, failers 3.5%).
Our own copy history does (123 leaders copied 10+ times: first half
predicts second half, spearman +0.42; best third about -1% per trade,
worst third about -11%). So every leader gets a second grade built from
OUR fills on their signals, across every lane that puts their name on an
open row (solo copy, convergence, pile-in / conviction, second-look,
slow-copy; the re-look lane books with no leader and is not counted):

    closes          fully retired positions in the window
    usd_per_close   realized $ per retired position
    pct_per_close   mean realized % of the stake per retired position
    win_rate        share of retired positions that made money
    leader_hold_s   the leader's own median hold (scout grade), seconds;
                    None when no grade holds one (0.0 = unknown too)
    passed          True / False / None (small sample: the scout grade rules)
    why             "" | pct-per-close | fast-flipper | loss-under-floor |
                    small-sample
    since           where the window starts (now - window, or the last
                    comeback, whichever is later)

The bars (config.copy, defaults in config.py; config.yaml untouched):
    copy_grade_min_closes 10     fewer copies = small sample, scout grade rules
    copy_grade_fail_pct  -5.0    fail at or below this mean %/close: the
                                 30-day median of graded leaders (94 with
                                 10+ closes: thirds cut at -8.3 / -2.1,
                                 median -4.7) and the midpoint of the
                                 plan's thirds (-1 / -11)
    copy_grade_fail_pct_fast -2.0  the bar for fast flippers (leader median
                                 hold under copy_grade_fast_hold_min): we
                                 are too slow to follow them (30d: leaders
                                 holding under 5 min lost 6-13% per copy,
                                 5 min and over about broke even)
    copy_grade_min_loss_usd 10   the transfer test's bar: a loss smaller
                                 than this in the window never fails the
                                 grade (tiny stakes are noise)
    copy_grade_window_d 30
    copy_grade_demote True       4b: a failing LEADER moves to sensor
    copy_grade_comeback_marks 10 the way back: this many scored shadow
                                 marks since the demotion whose p60 result
                                 would have passed the same bar

The replay is the 4c method: open/close rows in time order, one retired
position per full close, realized from the exact figures then rounded
once (trader.close keeps pos.realized_usd the same way; the tails match
trader_state leader_stats to the cent). The bot runs `run_once` every
copy_grade_every_min; `python run.py copy-grade --dry-run` recomputes
the same grades from the ledger and prints them against the roster's
rows — the first check in the plan.
"""
from __future__ import annotations

import json
import os
import statistics
import time

from . import eras

SHADOW_SCORED_FILE = "shadow-scored.jsonl"
SHADOW_TAIL_BYTES = 64 * 1024 * 1024
COMEBACK_RULE = "copy-grade:comeback"
RULE_PREFIX = "copy-grade:"

DEFAULTS = {
    "copy_grade_window_d": 30.0,
    "copy_grade_min_closes": 10,
    "copy_grade_fail_pct": -5.0,
    "copy_grade_fail_pct_fast": -2.0,
    "copy_grade_fast_hold_min": 5.0,
    "copy_grade_min_loss_usd": 10.0,
    "copy_grade_every_min": 60,
    "copy_grade_demote": True,
    "copy_grade_comeback_marks": 10,
}


def knob(cfg, name: str):
    c = getattr(cfg, "copy", None)
    v = getattr(c, name, None) if c is not None else None
    return DEFAULTS[name] if v is None else v


# ------------------------------------------------------------- the replay

def trade_rows(data_dir: str) -> list[dict]:
    """Open and close rows of every summable ledger generation (numeric
    suffixes only, like eras.ledger_paths), in time order."""
    out: list[dict] = []
    for path in eras.ledger_paths(data_dir):
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("kind") in ("open",
                                                                     "close"):
                        out.append(row)
        except OSError:
            continue
    out.sort(key=lambda r: float(r.get("t") or 0.0))
    return out


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _lane(reason) -> str:
    return str(reason or "").split(":", 1)[0]


def _is_full(row: dict) -> bool:
    full = row.get("booked_full")
    if full is not None:
        return bool(full)
    rq = row.get("remaining_qty")
    if rq is not None:
        return _f(rq) <= 0.0
    return _f(row.get("fraction"), 1.0) >= 1.0


def retired_positions(rows: list[dict]) -> list[dict]:
    """One row per fully retired position: {leader, lane, mint, t_open,
    t_close, usd_in, realized_usd, closes}. A close joins the latest
    prior open on its mint; realized sums the exact pnl of every close
    of the position and is rounded once at the end."""
    open_by_mint: dict[str, dict] = {}
    out: list[dict] = []
    for r in rows:
        mint = str(r.get("mint") or "")
        if r.get("kind") == "open":
            open_by_mint[mint] = {
                "leader": str(r.get("leader") or ""),
                "lane": _lane(r.get("reason")), "mint": mint,
                "t_open": _f(r.get("t")),
                "usd_in": _f(r.get("price")) * _f(r.get("qty")),
                "_realized": 0.0, "closes": 0}
            continue
        p = open_by_mint.get(mint)
        if p is None:
            continue
        exact = r.get("pnl_usd_exact")
        p["_realized"] += _f(exact if exact is not None else r.get("pnl_usd"))
        p["closes"] += 1
        if _is_full(r):
            p["t_close"] = _f(r.get("t"))
            p["realized_usd"] = round(p.pop("_realized"), 2)
            out.append(open_by_mint.pop(mint))
    return out


# -------------------------------------------------------------- the grade

def bar_for(cfg, hold_min) -> tuple[float, bool]:
    """(the %/close bar this leader must clear, is it a fast flipper).
    0.0 / None hold = no hold on file (the scout's own bait rule reads
    hold the same way): the normal bar."""
    fast = (hold_min is not None
            and 0.0 < float(hold_min) < float(knob(cfg, "copy_grade_fast_hold_min")))
    return (float(knob(cfg, "copy_grade_fail_pct_fast")) if fast
            else float(knob(cfg, "copy_grade_fail_pct"))), fast


def grade_leader(positions: list[dict], *, cfg, hold_min, since: float = 0.0,
                 now: float | None = None) -> dict:
    """The copy grade of one leader from its retired positions."""
    now = time.time() if now is None else float(now)
    window_d = float(knob(cfg, "copy_grade_window_d"))
    since = max(float(since or 0.0), now - window_d * 86400.0)
    rows = [p for p in positions if float(p.get("t_close") or 0.0) >= since]
    n = len(rows)
    total = round(sum(p["realized_usd"] for p in rows), 2)
    pcts = [p["realized_usd"] / p["usd_in"] * 100.0 for p in rows
            if p.get("usd_in", 0.0) > 0]
    pct = round(statistics.mean(pcts), 2) if pcts else 0.0
    wins = sum(1 for p in rows if p["realized_usd"] > 0)
    lanes: dict[str, int] = {}
    for p in rows:
        lanes[p["lane"]] = lanes.get(p["lane"], 0) + 1
    hold_s = None
    if hold_min is not None:
        try:
            hold_s = round(float(hold_min) * 60.0, 1)
        except (TypeError, ValueError):
            hold_s = None
    bar, fast = bar_for(cfg, hold_min)
    min_closes = int(knob(cfg, "copy_grade_min_closes"))
    floor = float(knob(cfg, "copy_grade_min_loss_usd"))
    g = {"ts": now, "window_d": window_d, "since": since, "closes": n,
         "usd_per_close": round(total / n, 2) if n else 0.0,
         "pct_per_close": pct, "total_usd": total,
         "win_rate": round(wins / n, 3) if n else 0.0,
         "leader_hold_s": hold_s, "fast": fast, "bar_pct": bar,
         "lanes": lanes, "small_sample": n < min_closes}
    if n < min_closes:
        g.update(passed=None, why="small-sample",
                 reason=f"{n} copies in {window_d:.0f}d, under {min_closes}: "
                        f"the scout grade rules")
        return g
    text = (f"{pct:+.1f}%/close over {n} closes in {window_d:.0f}d "
            f"(${total:+.2f}, win {g['win_rate']:.0%}, bar {bar:+.0f}%"
            f"{', fast flipper' if fast else ''})")
    if pct > bar:
        g.update(passed=True, why="", reason=text)
    elif total > -floor:
        g.update(passed=True, why="loss-under-floor",
                 reason=text + f"; loss under ${floor:.0f}, not judged")
    else:
        g.update(passed=False, why="fast-flipper" if fast else "pct-per-close",
                 reason=text)
    return g


def last_comeback_ts(row: dict | None) -> float:
    if not row:
        return 0.0
    return max((float(m.get("ts") or 0.0) for m in (row.get("moves") or ())
                if m.get("rule") == COMEBACK_RULE), default=0.0)


def hold_min_of(row: dict | None, fallback: dict | None = None):
    """The leader's own median hold from the roster row's last grade,
    else a tier / graded row."""
    for src in ((row or {}).get("last_grade") or {}).get("numbers"), fallback:
        if isinstance(src, dict) and src.get("median_hold_min") is not None:
            return src.get("median_hold_min")
    return None


def leader_inputs(roster, tiers=("leader",), extra_holds: dict | None = None) -> dict:
    """{wallet: {hold_min, since}} for every roster row in `tiers` — the
    snapshot the grading thread works from."""
    out = {}
    for w, row in roster.rows.items():
        if row.get("tier") not in tiers:
            continue
        out[w] = {"hold_min": hold_min_of(row, (extra_holds or {}).get(w)),
                  "since": last_comeback_ts(row)}
    return out


def grade_all(data_dir: str, inputs: dict, *, cfg, now: float | None = None,
              rows: list[dict] | None = None) -> dict[str, dict]:
    """Grades for every wallet in `inputs` ({wallet: {hold_min, since}}),
    from the ledger. A wallet with no copies gets a small-sample row."""
    now = time.time() if now is None else float(now)
    positions = retired_positions(trade_rows(data_dir) if rows is None
                                  else rows)
    by_leader: dict[str, list[dict]] = {}
    for p in positions:
        if p["leader"]:
            by_leader.setdefault(p["leader"], []).append(p)
    out = {}
    for w, inp in inputs.items():
        out[w] = grade_leader(by_leader.get(w, []), cfg=cfg,
                              hold_min=(inp or {}).get("hold_min"),
                              since=(inp or {}).get("since") or 0.0, now=now)
    return out


def grades_from_roster(roster) -> dict[str, dict]:
    """The rows' last copy grades — seeds the trader's gate at start,
    before the first ledger walk."""
    out = {}
    for w, row in roster.rows.items():
        g = row.get("last_copy_grade")
        if isinstance(g, dict):
            out[w] = g
    return out


# ------------------------------------------------------------ the way back

def _read_tail(path: str, max_bytes: int = SHADOW_TAIL_BYTES) -> list[dict]:
    try:
        size = os.stat(path).st_size
        with open(path, "rb") as fh:
            offset = max(0, size - max_bytes)
            fh.seek(offset)
            blob = fh.read()
    except OSError:
        return []
    lines = blob.split(b"\n")
    if offset > 0 and lines:
        lines = lines[1:]
    out = []
    for line in lines:
        line = line.replace(b"\x00", b"").strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def shadow_marks(data_dir: str, wallets: dict[str, float],
                 rows: list[dict] | None = None) -> dict[str, list[float]]:
    """{wallet: [p60 % per scored copy-muted mark since its ts]} from
    data/shadow-scored.jsonl (bounded tail). A mark whose p60 is priced
    counts p60/p0 - 1; a verified-dead p60 counts -100."""
    if rows is None:
        rows = _read_tail(os.path.join(data_dir, SHADOW_SCORED_FILE))
    out: dict[str, list[float]] = {w: [] for w in wallets}
    for m in rows:
        if m.get("kind") != "copy-muted":
            continue
        f = m.get("f") if isinstance(m.get("f"), dict) else {}
        w = str(f.get("leader") or "")
        if w not in wallets or _f(m.get("t0")) < float(wallets[w]):
            continue
        p0 = _f(m.get("p0"))
        status = ((m.get("outcomes") or {}).get("p60") or {}).get("status")
        p60 = m.get("p60")
        if p60 is not None and p0 > 0 and status in (None, "priced"):
            out[w].append((_f(p60) / p0 - 1.0) * 100.0)
        elif status == "dead":
            out[w].append(-100.0)
    return out


def comeback_verdict(pcts: list[float], *, cfg, hold_min) -> dict:
    need = int(knob(cfg, "copy_grade_comeback_marks"))
    bar, fast = bar_for(cfg, hold_min)
    mean = round(statistics.mean(pcts), 2) if pcts else 0.0
    return {"marks": len(pcts), "pct_per_mark": mean, "bar_pct": bar,
            "need": need, "would_pass": len(pcts) >= need and mean > bar}


# ------------------------------------------------------- the bot's own run

def run_once(cfg, store, trader, tracker, sensor_wallets: set, *,
             now: float | None = None, say=None, rows: list[dict] | None = None,
             shadow_rows: list[dict] | None = None) -> dict:
    """One pass: grade every leader from the ledger, keep the grade on its
    roster row, hand every grade to the trader's gate, move a failing
    leader to sensor (copy_grade_demote) and a demoted sensor that earned
    its way back to leader. Returns the summary the log line prints."""
    now = time.time() if now is None else float(now)
    say = say or (lambda _s: None)
    roster = store.roster
    demote = bool(knob(cfg, "copy_grade_demote"))
    inputs = leader_inputs(roster, extra_holds=store.wallets)
    grades = grade_all(cfg.data_dir, inputs, cfg=cfg, now=now, rows=rows)
    out = {"graded": len(grades), "failing": 0, "small_sample": 0,
           "demoted": [], "comebacks": [], "watched": {}}
    moved = False
    for w, g in grades.items():
        roster.note_copy_grade(w, g)
        trader.copy_grades[w] = g
        if g["passed"] is None:
            out["small_sample"] += 1
        if g["passed"] is False:
            out["failing"] += 1
            if demote and store.demote_leader_to_sensor(
                    w, RULE_PREFIX + g["why"], now=now):
                moved = True
                out["demoted"].append(w)
                sensor_wallets.add(w)
                if tracker is not None:
                    tracker.track(w, "copy-grade sensor", priority=50)
                say(f"🧊 copy-grade: {w[:6]}… leader → sensor — {g['reason']}"
                    f" — copies stop; shadow keeps scoring the way back")
    # the way back: demoted sensors with enough scored shadow marks that
    # would have passed the same bar
    demoted = {w: float(row.get("since") or 0.0)
               for w, row in roster.rows.items()
               if row.get("tier") == "sensor"
               and str(row.get("reason") or "").startswith(RULE_PREFIX)
               and row.get("reason") != COMEBACK_RULE}
    if demoted:
        marks = shadow_marks(cfg.data_dir, demoted, rows=shadow_rows)
        max_wallets = int(getattr(getattr(cfg, "scout", None), "max_wallets",
                                  0) or 0) or 10 ** 6
        for w, since in demoted.items():
            row = roster.get(w)
            v = comeback_verdict(marks.get(w, []), cfg=cfg,
                                 hold_min=hold_min_of(row, store.sensors.get(w)))
            out["watched"][w] = v
            if not v["would_pass"]:
                continue
            if not store.promote_sensor_to_leader(w, COMEBACK_RULE,
                                                  max_wallets=max_wallets,
                                                  now=now):
                say(f"copy-grade: {w[:6]}… earned its way back but the "
                    f"roster is full ({max_wallets}) — stays a sensor")
                continue
            moved = True
            out["comebacks"].append(w)
            sensor_wallets.discard(w)
            if tracker is not None:
                tracker.track(w, "copy-grade comeback", priority=0)
            # the live window starts now: the old losses are not re-judged
            g = grade_leader([], cfg=cfg,
                             hold_min=hold_min_of(roster.get(w)), since=now,
                             now=now)
            g["comeback"] = v
            roster.note_copy_grade(w, g)
            trader.copy_grades[w] = g
            say(f"🔁 copy-grade: {w[:6]}… sensor → leader — {v['marks']} shadow "
                f"marks at {v['pct_per_mark']:+.1f}%/mark cleared the bar")
    if moved:
        store.save()
    else:
        roster.save()
    return out


# ------------------------------------------------ check 1: the recompute

def compare(data_dir: str, *, cfg, now: float | None = None) -> dict:
    """Recompute every leader's grade from the ledger and set it against
    the roster row's last_copy_grade (the bot's number). Read-only."""
    from .roster import Roster
    now = time.time() if now is None else float(now)
    roster = Roster(data_dir)
    roster.read_only = True
    holds = {}
    try:
        with open(os.path.join(data_dir, "tracked.json"), encoding="utf-8") as fh:
            holds = json.load(fh) or {}
    except (OSError, ValueError):
        pass
    inputs = leader_inputs(roster, tiers=("leader", "sensor"), extra_holds=holds)
    positions = retired_positions(trade_rows(data_dir))
    by_leader: dict[str, list[dict]] = {}
    for p in positions:
        if p["leader"]:
            by_leader.setdefault(p["leader"], []).append(p)
    keys = ("closes", "usd_per_close", "pct_per_close", "total_usd",
            "win_rate", "passed", "why")
    out = {"at": now, "compared": 0, "differs": [], "ungraded": [],
           "grades": {}, "tiers": {}}
    for w, inp in inputs.items():
        row = roster.get(w) or {}
        g = grade_leader(by_leader.get(w, []), cfg=cfg,
                         hold_min=inp["hold_min"], since=inp["since"], now=now)
        out["grades"][w] = g
        out["tiers"][w] = row.get("tier")
        bot = row.get("last_copy_grade")
        if not isinstance(bot, dict):
            out["ungraded"].append(w)
            continue
        if row.get("tier") != "leader":
            continue                    # a sensor's row holds its old grade
        out["compared"] += 1
        # the bot graded at its own hour: the same window on both sides
        mine = grade_leader(by_leader.get(w, []), cfg=cfg,
                            hold_min=inp["hold_min"], since=inp["since"],
                            now=float(bot.get("ts") or now))
        diff = {k: (bot.get(k), mine.get(k)) for k in keys
                if bot.get(k) != mine.get(k)}
        if diff:
            out["differs"].append({"wallet": w, "diff": diff})
    return out


def main(cfg, *, dry_run: bool = True, now: float | None = None) -> int:
    """`python run.py copy-grade --dry-run`: print every leader's copy grade
    recomputed from the ledger, and whether the roster's row agrees.
    Always read-only (the bot writes its own grades)."""
    now = time.time() if now is None else float(now)
    rep = compare(cfg.data_dir, cfg=cfg, now=now)
    grades = rep["grades"]
    n_fail = sum(1 for g in grades.values() if g["passed"] is False)
    n_small = sum(1 for g in grades.values() if g["passed"] is None)
    print(f"copy-grade (read-only dry run): "
          f"{len(grades)} wallet(s) graded from the ledger, window "
          f"{knob(cfg, 'copy_grade_window_d'):.0f}d, bar "
          f"{knob(cfg, 'copy_grade_fail_pct'):+.0f}% "
          f"({knob(cfg, 'copy_grade_fail_pct_fast'):+.0f}% under "
          f"{knob(cfg, 'copy_grade_fast_hold_min'):.0f} min hold), floor "
          f"${knob(cfg, 'copy_grade_min_loss_usd'):.0f}, min closes "
          f"{knob(cfg, 'copy_grade_min_closes')}")
    print(f"  fail {n_fail}  small-sample {n_small}  pass "
          f"{len(grades) - n_fail - n_small}")
    order = sorted(grades.items(),
                   key=lambda kv: (kv[1]["passed"] is not False,
                                   kv[1]["total_usd"]))
    for w, g in order:
        if g["closes"] == 0:
            continue
        verdict = {True: "PASS", False: "FAIL", None: "small"}[g["passed"]]
        hold = (f"{g['leader_hold_s'] / 60:.1f}m" if g["leader_hold_s"]
                else "?")
        lanes = ",".join(f"{k} {v}" for k, v in sorted(g["lanes"].items()))
        print(f"  {verdict:5} {w[:8]}… {rep['tiers'].get(w) or '-':6} "
              f"closes {g['closes']:3} ${g['total_usd']:+8.2f} "
              f"(${g['usd_per_close']:+.2f}/close, {g['pct_per_close']:+.1f}%) "
              f"win {g['win_rate']:.0%} hold {hold} [{lanes}]"
              + (f" — {g['why']}" if g["why"] else ""))
    print(f"  vs roster rows: match {rep['compared'] - len(rep['differs'])} "
          f"differ {len(rep['differs'])} ungraded {len(rep['ungraded'])}")
    for d in rep["differs"]:
        print(f"    DIFFERS {d['wallet'][:8]}…: " + ", ".join(
            f"{k} bot {a} vs ledger {b}" for k, (a, b) in d["diff"].items()))
    return 1 if rep["differs"] else 0
