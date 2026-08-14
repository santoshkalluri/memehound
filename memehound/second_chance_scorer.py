"""Second-chance offline scorer — Phase 0 of the pre-registered plan
(research/audit-2026-08-03/second-chance-lane-plan.md).

Measures, nightly and with zero live risk, what a lane that buys
soft-rug-blocked coins after they prove themselves would have earned.
No lane exists; this is the honest ruler that decides whether one ever
should. All constants below are pre-registered from the 25-day study —
they are the experiment, not tuning knobs. Changing them mid-collection
invalidates the arm rule.

Cohort: first soft-leg refusal per mint (gmgn-rug-ratio /
rugcheck-high-risk / safety). Mints with ANY hard-leg refusal
(honeypot / bad-roundtrip / authorities) are permanently ineligible —
those are mechanical scams, not reputation judgments.

Trigger: first sighting >=30min after the block still alive with
liq >= $15k. Outcome: fdv at ~+4h vs entry, vanish = salvage.

Payoffs (both published; the HARSH one governs the arm rule):
- optimistic: stop floors at 0.8x, upside capped 10x
- harsh: gap-through-stop fills 0.10-0.75 (July measurement: rug-class
  stops fill -40..-96% through a -20% stop), ladder proxy banks half at
  1.4x with 75% trail retention on the rest, vanished = 0.3 salvage

Arm rule (pre-registered, hysteresis): ARMED after 7 consecutive daily
readings with rolling-14d harsh mean > 0 and n >= 100; PARKED after 5
consecutive readings with rolling-14d harsh mean < 0. ARMED is a
printed recommendation only — Phase 0 opens nothing.

2026-08-04 addition, INFORMATION ONLY: each nightly row also splits its
entries by the creator rug-ratio band stamped on the refusal mark
(borderline 0.3-0.5 vs flagrant >0.5; unknown tracked apart, never
guessed). The arm/park rule stays pooled and untouched — no constant,
cohort, trigger, or payoff changed, so pre-registration holds.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time

SOFT_REASONS = ("gmgn-rug-ratio", "rugcheck-high-risk", "safety")
HARD_REASONS = ("gmgn-honeypot", "honeypot", "bad-roundtrip",
                "authorities-unverified")

TRIGGER_WAIT_S = 30 * 60
TRIGGER_LIQ_MIN = 15_000.0
OUTCOME_S = 4 * 3600
# a block younger than this cannot have a matured +4h outcome yet
MATURITY_S = TRIGGER_WAIT_S + OUTCOME_S + 2 * 3600

OPT_STOP_FLOOR = 0.8
OPT_CAP = 10.0
HARSH_STOP_TRIP = 0.8
HARSH_FILL_LO, HARSH_FILL_HI = 0.10, 0.75
HARSH_BANK_AT = 1.4
HARSH_TRAIL_KEEP = 0.75
HARSH_CAP = 10.0            # +900% payoff cap from the study
VANISH_SALVAGE = 0.3

# print-sanity guard: a sighting >50x the series median with a thin pool,
# or a lone spike no neighbour confirms within 3x, is a corrupt print
SANITY_SPIKE_X = 50.0
SANITY_CONFIRM_X = 3.0

ARM_GREEN_READINGS = 7
ARM_MIN_N = 100
PARK_RED_READINGS = 5
ROLLING_S = 14 * 86400

# creator rug-ratio bands (info only — the arm rule never reads them).
# BORDERLINE_MIN mirrors safety.py's 0.3 red bar; a stamped ratio under
# it means the block came from another soft leg (rugcheck/safety) and
# lands in "low". No ratio stamped on the mark = "unknown", never guessed.
BAND_FLAGRANT_MIN = 0.5          # ratio > 0.5  => "flagrant"
BAND_BORDERLINE_MIN = 0.3        # 0.3..0.5     => "borderline"

SCOREBOARD = "second-chance-scoreboard.jsonl"
STATE = "second-chance-scorer-state.json"
STATE_MINT_TTL_S = 30 * 86400


# ------------------------------------------------------------------ bands

def rug_band(ratio: float | None) -> str:
    """Which creator rug-ratio band a blocked mint belongs to, from the
    ratio stamped on its refusal mark. None in, "unknown" out — a missing
    reading is tracked apart, never guessed into a band."""
    if ratio is None:
        return "unknown"
    if ratio > BAND_FLAGRANT_MIN:
        return "flagrant"
    if ratio >= BAND_BORDERLINE_MIN:
        return "borderline"
    return "low"


# ---------------------------------------------------------------- payoffs

def payoff_optimistic(out: float | None) -> float:
    if out is None:
        return OPT_STOP_FLOOR - 1.0
    return min(max(out, OPT_STOP_FLOOR), OPT_CAP) - 1.0


def payoff_harsh(out: float | None) -> float:
    if out is None:
        return VANISH_SALVAGE - 1.0
    if out <= HARSH_STOP_TRIP:
        return min(max(out, HARSH_FILL_LO), HARSH_FILL_HI) - 1.0
    if out >= HARSH_BANK_AT:
        capped = min(out, HARSH_CAP)
        bank = HARSH_BANK_AT - 1.0
        trail = bank + HARSH_TRAIL_KEEP * (capped - HARSH_BANK_AT)
        return 0.5 * bank + 0.5 * trail
    return out - 1.0


# ---------------------------------------------------------- sanity guard

def sane_series(sightings: list[tuple[float, float, float]]
                ) -> list[tuple[float, float, float]]:
    """Drop corrupt prints from a (t, fdv, liq) series. A sighting whose
    fdv is >SANITY_SPIKE_X the series median survives only when a
    neighbouring sighting confirms it within SANITY_CONFIRM_X (the study
    caught a fake 2,578x — flat series, one absurd row — this rule kills
    it while keeping a real sustained runner)."""
    if len(sightings) < 2:
        return sightings
    fdvs = sorted(f for _, f, _ in sightings if f)
    if not fdvs:
        return sightings
    med = fdvs[len(fdvs) // 2]
    out = []
    for i, (t, fdv, liq) in enumerate(sightings):
        if fdv and med and fdv / med > SANITY_SPIKE_X:
            neigh = [sightings[j][1] for j in (i - 1, i + 1)
                     if 0 <= j < len(sightings) and sightings[j][1]]
            if not any(max(fdv, nf) / max(min(fdv, nf), 1e-9)
                       <= SANITY_CONFIRM_X for nf in neigh):
                continue
        out.append((t, fdv, liq))
    return out


# ------------------------------------------------------------ simulation

def simulate(block_t: float,
             sightings: list[tuple[float, float, float]]) -> dict | None:
    """One mint through the pre-registered experiment. Returns None when
    the trigger never fires (died/thin/never re-sighted — the filter
    doing its job costs nothing), else the entry with both payoffs."""
    series = sane_series(sorted(sightings))
    entry = None
    for t, fdv, liq in series:
        if t >= block_t + TRIGGER_WAIT_S and fdv and (liq or 0) >= TRIGGER_LIQ_MIN:
            entry = (t, fdv)
            break
    if entry is None:
        return None
    et, efdv = entry
    after = [(t, f) for t, f, _ in series if t >= et + OUTCOME_S and f]
    out = after[0][1] / efdv if after else None      # None = vanished
    peak = max((f / efdv for t, f, _ in series if t > et and f), default=None)
    return {"entry_t": et, "entry_fdv": efdv, "out4h": out, "peak": peak,
            "opt": payoff_optimistic(out), "harsh": payoff_harsh(out)}


# ------------------------------------------------------------- arm rule

def _row_day(row: dict) -> str:
    """The reading's calendar day: the stamped "d" (what run_once writes),
    falling back to the row time — a hand-inserted row without "d" must
    still land in a day instead of becoming its own phantom reading."""
    d = row.get("d")
    if d:
        return str(d)
    return time.strftime("%Y-%m-%d", time.gmtime(float(row.get("t") or 0.0)))


def arm_status(rows: list[dict]) -> dict:
    """Pre-registered arm/park with hysteresis over daily scoreboard rows.
    A reading is green when its rolling-14d harsh pooled mean > 0 with
    n >= ARM_MIN_N, red when the pooled mean < 0. Status starts PARKED;
    7 consecutive greens arm, 5 consecutive reds park.

    A READING IS A DAY, NOT A RUN (fixed 2026-08-14). The scoreboard gains
    a row per RUN, and re-runs inside one day (three Aug 4 rows, one of
    them a zero-sample manual row — experiment-verdict audit 2026-08-06)
    each counted toward the 7-green/5-red streaks, so a streak could be
    bought with re-runs instead of days. Rows are grouped by their day and
    each day contributes exactly ONE reading, evaluated at the day's last
    row; the rolling-14d pool still sums every row inside the window
    (re-runs are honest increments of n/harsh_sum — only the STREAK must
    count days)."""
    status, green, red = "PARKED", 0, 0
    roll_mean, roll_n = None, 0
    last_row_of_day: dict[str, int] = {}
    for i, row in enumerate(rows):
        last_row_of_day[_row_day(row)] = i
    readings = set(last_row_of_day.values())
    for i, row in enumerate(rows):
        if i not in readings:
            continue
        cut = row["t"] - ROLLING_S
        window = [r for r in rows[: i + 1] if r["t"] >= cut]
        n = sum(r["n"] for r in window)
        tot = sum(r["harsh_sum"] for r in window)
        roll_mean = (tot / n) if n else None
        roll_n = n
        if roll_mean is not None and roll_mean > 0 and n >= ARM_MIN_N:
            green, red = green + 1, 0
        elif roll_mean is not None and roll_mean < 0:
            green, red = 0, red + 1
        else:
            green, red = 0, 0
        if green >= ARM_GREEN_READINGS:
            status = "ARMED"
        elif red >= PARK_RED_READINGS:
            status = "PARKED"
    return {"status": status, "harsh_14d_mean": roll_mean, "n_14d": roll_n,
            "green_streak": green, "red_streak": red}


# ------------------------------------------------------------- db pulls

def _chunks(seq, size=400):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def collect_blocks(con, since_t: float, until_t: float
                   ) -> dict[str, tuple[float, float | None]]:
    """mint -> (first soft-leg block time inside the window, creator
    rug-ratio stamped on that mark's evidence — None when it carried
    none), hard-leg mints excluded forever. The ratio is read off the
    refusal event itself, never re-fetched later."""
    q_soft = ("select t, mint, payload_json from events where "
              "decision='reject' "
              f"and reason in ({','.join('?' * len(SOFT_REASONS))}) "
              "and t >= ? and t < ? and mint is not null order by t")
    soft: dict[str, tuple[float, float | None]] = {}
    for t, mint, payload in con.execute(q_soft,
                                        (*SOFT_REASONS, since_t, until_t)):
        if mint in soft:                 # first refusal per mint wins
            continue
        try:
            ev = (json.loads(payload).get("evidence") or {})
            r = ev.get("gmgn_rug_ratio")
            ratio = float(r) if r is not None else None
        except (ValueError, TypeError, AttributeError):
            ratio = None
        soft[mint] = (t, ratio)
    if not soft:
        return {}
    hard: set[str] = set()
    for chunk in _chunks(sorted(soft)):
        q_hard = ("select distinct mint from events where "
                  f"reason in ({','.join('?' * len(HARD_REASONS))}) "
                  f"and mint in ({','.join('?' * len(chunk))})")
        hard.update(m for (m,) in con.execute(q_hard, (*HARD_REASONS, *chunk)))
    return {m: t for m, t in soft.items() if m not in hard}


def collect_sightings(con, mints: list[str], since_t: float
                      ) -> dict[str, list[tuple[float, float, float]]]:
    """(t, fdv, liq) series per mint from any event row carrying price
    evidence (radar candidates are hourly-deduped upstream)."""
    out: dict[str, list] = {m: [] for m in mints}
    for chunk in _chunks(mints):
        q = ("select t, mint, payload_json from events where "
             f"mint in ({','.join('?' * len(chunk))}) and t >= ?")
        for t, mint, payload in con.execute(q, (*chunk, since_t)):
            try:
                ev = (json.loads(payload).get("evidence") or {})
            except (ValueError, AttributeError):
                continue
            fdv = ev.get("fdv") or ev.get("market_cap_usd")
            if not fdv:
                continue
            out[mint].append((t, float(fdv),
                              float(ev.get("liquidity_usd") or 0.0)))
    return out


# ------------------------------------------------------------------ run

def run_once(db_path: str, data_dir: str, now: float | None = None) -> dict:
    now = now or time.time()
    board = os.path.join(data_dir, SCOREBOARD)
    state_path = os.path.join(data_dir, STATE)
    try:
        with open(state_path, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    watermark = float(state.get("watermark") or (now - 2 * 86400))
    scored = {m: t for m, t in (state.get("scored") or {}).items()
              if now - t < STATE_MINT_TTL_S}

    until = now - MATURITY_S
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.execute("pragma query_only=1")
    try:
        blocks = {m: v for m, v in
                  collect_blocks(con, watermark, until).items()
                  if m not in scored}
        sightings = collect_sightings(con, sorted(blocks),
                                      min(t for t, _ in blocks.values())
                                      if blocks else now)
        entries = []
        band_blocked: dict[str, int] = {}
        for mint, (bt, ratio) in blocks.items():
            band = rug_band(ratio)
            band_blocked[band] = band_blocked.get(band, 0) + 1
            sim = simulate(bt, sightings.get(mint) or [])
            scored[mint] = bt
            if sim:
                sim["mint"] = mint
                sim["band"] = band
                entries.append(sim)
    finally:
        con.close()

    row = {"d": time.strftime("%Y-%m-%d", time.gmtime(now)), "t": now,
           "window": [watermark, until],
           "n_blocked": len(blocks), "n": len(entries),
           "vanished": sum(1 for e in entries if e["out4h"] is None),
           "opt_sum": round(sum(e["opt"] for e in entries), 4),
           "harsh_sum": round(sum(e["harsh"] for e in entries), 4)}
    row["opt_mean"] = round(row["opt_sum"] / row["n"], 4) if row["n"] else None
    row["harsh_mean"] = (round(row["harsh_sum"] / row["n"], 4)
                         if row["n"] else None)
    harsh = sorted(e["harsh"] for e in entries)
    row["harsh_median"] = (round(harsh[len(harsh) // 2], 4)
                           if harsh else None)
    row["win"] = sum(1 for e in entries
                     if e["out4h"] is not None and e["out4h"] >= 1.5)
    # per-band split (info only, arm rule stays pooled): n_blocked from the
    # cohort, n/harsh from the triggered entries of that band
    bands: dict[str, dict] = {}
    for name, nb in band_blocked.items():
        bands[name] = {"n_blocked": nb, "n": 0, "harsh_sum": 0.0}
    for e in entries:
        b = bands[e["band"]]
        b["n"] += 1
        b["harsh_sum"] += e["harsh"]
    for b in bands.values():
        b["harsh_sum"] = round(b["harsh_sum"], 4)
        b["harsh_mean"] = (round(b["harsh_sum"] / b["n"], 4)
                           if b["n"] else None)
    row["bands"] = bands

    rows = read_scoreboard(board) + [row]
    row["arm"] = arm_status(rows)
    with open(board, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    tmp = state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"watermark": until, "scored": scored}, fh)
    os.replace(tmp, state_path)
    return row


def read_scoreboard(path: str) -> list[dict]:
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default="data/memehound.db")
    ap.add_argument("--data", default="data")
    args = ap.parse_args(argv)
    row = run_once(args.db, args.data)
    arm = row["arm"]
    print(f"second-chance scorer: {row['n']} entries of {row['n_blocked']} "
          f"blocked | harsh mean {row['harsh_mean']} | "
          f"{arm['status']} (14d {arm['harsh_14d_mean']} on {arm['n_14d']})")


if __name__ == "__main__":
    main()
