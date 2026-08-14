"""THE EXPERIMENT STANDARD — one registry for every experiment this repo runs.

WHY THIS EXISTS. Every experiment shipped before this module broke in some
basic way, and every break had the same root cause: nothing forced an
experiment to state what it measures, where its data lands, and when it will
be judged — so nothing could notice when the honest answer was "nothing,
nowhere, never":

  * x-first v1 measured NOTHING for ten days — RAM-only cap/dedupe, stamp
    null on all 228 entries ever (rebuilt durable 2026-08-14; v1 buried
    below);
  * the mooner learned scorer trained on labels where 49.3% of rows carried
    a fabricated zero (accounting audit 2026-08-10);
  * the mooner-capture counter called a buy 4.9 days after the mooner a
    "catch" (re-based 2026-08-14);
  * the second-chance arm rule counted RUNS as DAYS (fixed 2026-08-14);
  * the ghost vault's scoreboard published +22.9% while the honest number
    was -49.5% — survivorship;
  * relook-ab was GRADUATED on 2026-08-12 and the self-audit alarmed
    "verdict overdue" for days after, because there was nowhere to RECORD
    a verdict.

THE STANDARD. An experiment exists only if it is registered here with:
name, hypothesis (one sentence), instrument (the files/rows that carry its
data, as machine-checkable probes), pre-registered verdict criteria
(metric + bar + minimum n), verdict date, and owner-visible status.

Three consequences, enforced nightly by selfaudit.check_experiment_registry:

  1. an ACTIVE experiment whose instrument landed no new row/stamp in 24h
     is an ALARM — unless its registry entry pre-declares why quiet is
     expected (a quiet instrument and a dead one must never look the same);
  2. an instrument state file that is missing or does not parse is an ALARM;
  3. a verdict date that passes without a ruling recorded in
     data/experiments-registry.json is an ALARM that does not stop until
     the ruling is recorded:

         python -m memehound.experiments verdict <name> "<one-line ruling>" \
             --by owner

Dead experiments move to GRAVEYARD with their verdicts, so nothing is ever
re-run out of amnesia.

READ-ONLY over every store the trader owns. The only file this module ever
writes is data/experiments-registry.json (the rulings ledger), and only
through record_verdict().

Run:  python -m memehound.experiments show --data data
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import date, datetime

from . import eras

REGISTRY_FILE = "experiments-registry.json"

# Instrument freshness: an active experiment must land >=1 row/stamp per day.
FRESH_WINDOW_S = 24 * 3600.0
# Verdict grace mirrors selfaudit.VERDICT_OVERDUE_S: the alarm starts at the
# midnight AFTER the verdict day, giving the sitting its whole calendar day.
VERDICT_GRACE_S = 24 * 3600.0
# Ledger probes only need "did a stamp land lately", so only generations
# young enough to possibly hold one are parsed.
LEDGER_SCAN_MAX_AGE_S = 3 * 86400.0
# jsonl instruments are tail-read; 64 KiB comfortably holds the newest rows
# of every registered instrument without pulling a 100 MB file into RAM.
TAIL_BYTES = 65536
# time-field names the registered instruments actually use, tried in order
# (x-first-log rows carry "t"/"noted_at" on nominations and "at" on
# examinations; the second-chance scoreboard carries "t").
TIME_FIELDS = ("t", "at", "noted_at", "t0")


# --------------------------------------------------------------------------
# the registry — ACTIVE
#
# Every entry: name, hypothesis (one sentence), instrument (where the data
# lands, in words), probes (the same instrument, machine-checkable),
# criteria {metric, bar, min_n} pre-registered, verdict_date (None only for
# tripwires/informals/scoreboards, and then `kind` says so), brief (the one
# compact line the morning brief renders), quiet_ok (None, or one line
# explaining why a quiet instrument is expected and not an alarm).
#
# Probe kinds:
#   json      file must exist AND parse; mtime feeds freshness when fresh=True
#   jsonl     file must exist AND its tail must parse; newest TIME_FIELDS
#             value feeds freshness (mtime fallback)
#   file      file must exist; mtime feeds freshness (no parse demanded)
#   dir       directory must exist; newest child mtime feeds freshness
#   ledger    newest summable-ledger row whose `field` is set feeds freshness
#   evidence  newest trader_state entry (open positions + close archive)
#             whose evidence[`key`] is set feeds freshness
# fresh=False marks a probe that must exist/parse but is not expected to
# move (clock files).
# --------------------------------------------------------------------------

ACTIVE = (
    {
        "name": "whale-ab",
        "kind": "experiment",
        "hypothesis": "Positions that earn promotion (mooner score >= 4, or "
                      "the B whale-tape/holder-growth key, while priced above "
                      "entry) make more per qualifying position under the "
                      "whale contract than under normal exits.",
        "instrument": "whale_arm w|c stamps on whale_qualify and close "
                      "ledger rows (promotion key a|b stamped alongside); "
                      "clock data/whale-ab-started.json",
        "probes": (
            {"kind": "ledger", "field": "whale_arm"},
            {"kind": "json", "path": "whale-ab-started.json", "fresh": False},
        ),
        "criteria": {"metric": "net $ per qualifying position, W vs C, "
                               "stratified per promotion key a|b",
                     "bar": "W > C", "min_n": "30 per arm; thin n = extend, "
                                              "owner decides at the sitting"},
        "verdict_date": "2026-08-18",
        "brief": "net $/qualifying position W vs C, n>=30/arm",
        "quiet_ok": None,
    },
    {
        "name": "x-first",
        "kind": "experiment",
        "hypothesis": "A KOL's first-ever call on a coin unknown to the "
                      "radar, force-examined within 24h, surfaces runners "
                      "the roster cannot see.",
        "instrument": "fsync'd nominate/examined/expired rows in "
                      "data/x-first-log.jsonl; day governor "
                      "data/x-first-spent.json; durable x_first stamps on "
                      "ledger open/close rows; clock data/x-first-started.json "
                      "(rebuild 2, pinned verdict)",
        "probes": (
            {"kind": "jsonl", "path": "x-first-log.jsonl"},
            # the day governor must exist and parse, but its mtime must not
            # vouch for the experiment: the fsync'd log is the instrument
            {"kind": "json", "path": "x-first-spent.json", "fresh": False},
            {"kind": "json", "path": "x-first-started.json", "fresh": False},
        ),
        "criteria": {"metric": "shadow-mark outcomes (p60/p240) of forced "
                               "examinations, plus any stamped entries, vs "
                               "base rate",
                     "bar": "owner rules at the sitting — rebuild 2 must "
                            "first prove 3 days of durable collection",
                     "min_n": "3 days at the 20 looks/day cap"},
        "verdict_date": "2026-08-17",
        "brief": "durable rebuild 2 — 3 days at 20 looks/day",
        "quiet_ok": None,
    },
    {
        "name": "grader-cohort",
        "kind": "experiment",
        "hypothesis": "Wallets admitted by the overhauled grader (plan "
                      "cohort) out-earn the 126 incumbents per copy under "
                      "identical market, fees and pricing.",
        "instrument": "cohort plan|incumbent|other stamps on close ledger "
                      "rows (stamped at write time, never archaeology); "
                      "incumbent freeze data/plan-deploy-marker.json",
        "probes": (
            {"kind": "ledger", "field": "cohort"},
            {"kind": "json", "path": "plan-deploy-marker.json",
             "fresh": False},
        ),
        "criteria": {"metric": "$/copy, plan cohort vs incumbent cohort "
                               "(cohort-stamped close rows only)",
                     "bar": "plan >= incumbent",
                     "min_n": "pre-registered clock: checkpoint deploy+14d, "
                              "verdict deploy+28d"},
        "checkpoint_date": "2026-08-26",
        "verdict_date": "2026-09-09",
        "brief": "$/copy plan vs incumbent",
        "quiet_ok": None,
    },
    {
        "name": "ag-stamps",
        "kind": "experiment",
        "hypothesis": "AG fresh-call attention stamped on entries predicts "
                      "outcomes well enough to earn an evidence/sizing role.",
        "instrument": "ag evidence stamps on entries in trader_state "
                      "(open positions + close archive); clock "
                      "data/ag-stamps-started.json",
        "probes": (
            {"kind": "evidence", "key": "ag"},
            {"kind": "json", "path": "ag-stamps-started.json",
             "fresh": False},
        ),
        "criteria": {"metric": "clean-era outcome split of fresh-call vs "
                               "non-fresh-call convergence marks",
                     "bar": "a reproducible fresh-call edge (2026-08-06 "
                            "audit: EXTEND through 7 clean pricing-era "
                            "days first)",
                     "min_n": "7 clean pricing-era days of stamped marks"},
        "verdict_date": "2026-08-11",
        "brief": "fresh-call edge on stamped entries",
        "quiet_ok": None,
    },
    {
        "name": "dev-stamps",
        "kind": "experiment",
        "hypothesis": "Minute-zero full dev-sell events stamped on entries "
                      "mark a tradable outcome difference.",
        "instrument": "dev evidence stamps on entries in trader_state "
                      "(open positions + close archive); clock "
                      "data/dev-stamps-started.json",
        "probes": (
            {"kind": "evidence", "key": "dev"},
            {"kind": "json", "path": "dev-stamps-started.json",
             "fresh": False},
        ),
        "criteria": {"metric": "outcome split of dev-capitulation-stamped "
                               "vs unstamped entries",
                     "bar": "a reproducible edge (2026-08-06 audit: no "
                            "verdict possible yet — sample too thin)",
                     "min_n": "pre-register a minimum before any evidence "
                              "role"},
        "verdict_date": "2026-08-11",
        "brief": "dev-capitulation edge on stamped entries",
        "quiet_ok": None,
    },
    {
        "name": "second-chance",
        "kind": "tripwire",
        "hypothesis": "A lane buying soft-rug-blocked coins that survive "
                      "30min with liq >= $15k would have positive harsh "
                      "expectancy.",
        "instrument": "nightly offline scorer rows in "
                      "data/second-chance-scoreboard.jsonl; watermark state "
                      "data/second-chance-scorer-state.json",
        "probes": (
            {"kind": "jsonl", "path": "second-chance-scoreboard.jsonl"},
            # the watermark must exist and parse; only scoreboard rows
            # prove the scorer actually ran
            {"kind": "json", "path": "second-chance-scorer-state.json",
             "fresh": False},
        ),
        "criteria": {"metric": "rolling-14d harsh pooled mean",
                     "bar": "ARM after 7 consecutive green DAILY readings "
                            "(mean > 0, n >= 100); PARK after 5 red — "
                            "ARMED is a recommendation, never an action",
                     "min_n": "100 entries in the rolling window"},
        "verdict_date": None,       # event-driven tripwire, by design
        "brief": "tripwire, no date — arm on 7 green daily readings",
        "quiet_ok": None,
    },
    {
        "name": "dune-transfer",
        "kind": "informal",
        "hypothesis": "Dune-mined wallets transfer: their copied episodes "
                      "earn at least what incumbent discovery channels earn.",
        "instrument": "weekly pull artifacts in data/dune-pulls/ and "
                      "data/dune-wallets.txt; dune-* provenance tags on "
                      "graded wallets; copy P&L attribution by leader",
        "probes": (
            {"kind": "dir", "path": "dune-pulls"},
            {"kind": "file", "path": "dune-wallets.txt"},
        ),
        "criteria": {"metric": "realized $/episode of dune-sourced copies",
                     "bar": "INFORMAL, NO BAR — registered for visibility "
                            "(2026-08-06 audit: +$4.60 over 17 episodes, "
                            "far too thin; no clock, no automatic verdict)",
                     "min_n": "none pre-registered"},
        "verdict_date": None,
        "brief": "informal, no bar — visibility only",
        "quiet_ok": "weekly Dune pull cadence — days of quiet between "
                    "pulls are expected",
    },
    {
        "name": "mooner-capture",
        "kind": "scoreboard",
        "hypothesis": "NOT an experiment — the daily mooner-net scoreboard "
                      "(caught X/Y seen-mooners within the catch window), "
                      "re-based 2026-08-14 after it counted 4.9-day-late "
                      "buys as catches.",
        "instrument": "shadow marks in data/shadow-scored.jsonl joined to "
                      "first ledger buys; rendered daily by "
                      "moonernet.brief_lines",
        "probes": (
            {"kind": "file", "path": "shadow-scored.jsonl"},
        ),
        "criteria": {"metric": "caught/seen within "
                               "moonernet.catch_window_min of the mark",
                     "bar": "SCOREBOARD, NOT AN EXPERIMENT — it measures, "
                            "it never rules",
                     "min_n": "n/a"},
        "verdict_date": None,
        "brief": "scoreboard, not an experiment",
        "quiet_ok": None,
    },
)

# --------------------------------------------------------------------------
# the registry — GRAVEYARD. Ruled, buried, never re-run out of amnesia.
# --------------------------------------------------------------------------

GRAVEYARD = (
    {
        "name": "x-first-v1",
        "buried": "2026-08-14",
        "ruled_by": "owner ultimatum + accounting audit B2b",
        "hypothesis": "(same as x-first) first-ever KOL calls surface "
                      "radar-invisible runners.",
        "verdict": "measured NOTHING: RAM-only cap/dedupe reset >=17 times "
                   "(40-180 looks/day instead of 20), x_first stamp null on "
                   "all 228 entries ever; rebuilt durable as rebuild 2 "
                   "(active above).",
    },
    {
        "name": "relook-ab",
        "buried": "2026-08-12",
        "ruled_by": "owner ('go' on graduating)",
        "hypothesis": "re-look/second-look entries earn more under a wide "
                      "stop (arm B) than the book stop (arm A).",
        "verdict": "GRADUATED: B-A ~= +$43 on the lane (A -$51.67/40 "
                   "stop-outs, B +$4.30); -40 is the lane's stop "
                   "(exits.relook_stop_pct); the arm-B 4h box was dead "
                   "weight (-$0.85 over 6 fires) and died with it.",
    },
    {
        "name": "wallet-day-grader",
        "buried": "2026-08-09",
        "ruled_by": "owner ('stop that shit')",
        "hypothesis": "a shadow wallet-day grader can replace the live "
                      "grader's keep/kick calls.",
        "verdict": "failed its own pre-registered gates: coverage 19.7% vs "
                   "the 40% bar, 50 actionable wallet-days vs 100, never "
                   "beat the all-bad null (81.3%); units removed, ~2,000 "
                   "Helius calls/day stopped.",
    },
    {
        "name": "ghost-stage-ladder",
        "buried": "2026-08-11",
        "ruled_by": "owner-approved after the study verdicts",
        "hypothesis": "stage-laddered ghost exits beat the real book on the "
                      "same entries.",
        "verdict": "-$167.16 over 269 matched pairs ($200.81 vs the real "
                   "book's $367.97); ghost.stage_ladder off.",
    },
    {
        "name": "ghost-moonshot-ladder",
        "buried": "2026-08-11",
        "ruled_by": "owner-approved after the study verdicts",
        "hypothesis": "a moonshot ladder retains more of runners than the "
                      "real exits.",
        "verdict": "-$38.03 over 151 matched pairs (-$84.96 vs -$46.93); "
                   "ghost.moonshot_ladder off.",
    },
    {
        "name": "ghost-diamond-vault",
        "buried": "2026-08-11",
        "ruled_by": "owner-approved after the study verdicts",
        "hypothesis": "diamond-handing a vault of kept bags outruns selling.",
        "verdict": "-49.5% honest vs the +22.9% its own scoreboard published "
                   "— survivorship (terminal bags realized $43.22 of $529.81 "
                   "bankable); ghost.diamond_bag off. Owner caveat: the "
                   "handling was wrong, not necessarily the idea.",
    },
    {
        "name": "mooner-composite",
        "buried": "2026-08-14",
        "ruled_by": "accounting audit 2026-08-10 + owner mandate 2026-08-14",
        "hypothesis": "a trained composite scorer predicts mooners well "
                      "enough to drive decisions.",
        "verdict": "trained on fabricated labels — 49.3% of training rows "
                   "carried a fabricated zero; prospective AUC 0.5875 ~= "
                   "coin flip; the registered incremental tiebreak test was "
                   "never run. No decision authority, never a standalone "
                   "driver.",
    },
)


# --------------------------------------------------------------------------
# persisted rulings — data/experiments-registry.json
# --------------------------------------------------------------------------

def state_path(data_dir: str) -> str:
    return os.path.join(data_dir, REGISTRY_FILE)


def load_state(data_dir: str) -> dict:
    """The rulings ledger. Missing or corrupt reads as empty — a lost file
    means overdue alarms come back, which is the safe direction."""
    try:
        with open(state_path(data_dir), encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, ValueError):
        return {"verdicts": {}}
    if not isinstance(blob, dict) or not isinstance(blob.get("verdicts"),
                                                    dict):
        return {"verdicts": {}}
    return blob


def save_state(data_dir: str, blob: dict) -> None:
    path = state_path(data_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(blob, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def known_names() -> set[str]:
    return ({e["name"] for e in ACTIVE} | {e["name"] for e in GRAVEYARD})


def record_verdict(data_dir: str, name: str, verdict: str,
                   by: str = "owner", note: str = "",
                   now: float | None = None) -> dict:
    """Record a ruling. This is the ONLY thing that clears an overdue-verdict
    alarm — and a typo'd name must never silently clear nothing."""
    if name not in known_names():
        raise ValueError(f"unknown experiment {name!r} — registered names: "
                         f"{', '.join(sorted(known_names()))}")
    if not str(verdict).strip():
        raise ValueError("a verdict needs the one-line ruling itself")
    now = time.time() if now is None else now
    blob = load_state(data_dir)
    entry = {"verdict": str(verdict).strip(), "ruled_by": str(by).strip(),
             "note": str(note).strip(), "t": now,
             "date": date.fromtimestamp(now).isoformat()}
    blob.setdefault("verdicts", {})[name] = entry
    save_state(data_dir, blob)
    return entry


def recorded_verdicts(data_dir: str) -> dict[str, dict]:
    """name -> ruling, from the persisted rulings ledger ONLY. selfaudit
    consults this: a name in here is a FINISHED experiment and must never
    alarm as a zombie. The code GRAVEYARD is the human record; the act
    that clears an alarm is recording the ruling in the ledger (the CLI),
    so there is exactly one mechanism and one file to audit."""
    return dict(load_state(data_dir).get("verdicts") or {})


# --------------------------------------------------------------------------
# instrument probes
# --------------------------------------------------------------------------

def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _tail_lines(path: str) -> list[str]:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - TAIL_BYTES))
        chunk = fh.read()
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    # a mid-file seek lands inside a row; drop the partial first line
    return lines[1:] if len(lines) > 1 else lines


def _row_time(row: dict) -> float:
    for key in TIME_FIELDS:
        try:
            value = float(row.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0.0


def _ledger_newest(data_dir: str, field: str, now: float) -> float:
    """Newest summable-ledger row time whose `field` is set. Only
    generations young enough to possibly hold a recent stamp are parsed."""
    newest = 0.0
    for path in eras.ledger_paths(data_dir):
        if _mtime(path) < now - LEDGER_SCAN_MAX_AGE_S:
            continue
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
                if isinstance(row, dict) and row.get(field) not in (
                        None, "", {}, []):
                    try:
                        newest = max(newest, float(row.get("t") or 0.0))
                    except (TypeError, ValueError):
                        pass
    return newest


def _evidence_newest(data_dir: str, key: str) -> tuple[float, bool]:
    """(newest opened stamp, state file parses) over BOTH books — open
    positions and the close archive (absence in the place you happened to
    look is not absence; selfaudit learned that on 2026-08-05)."""
    path = os.path.join(data_dir, "trader_state.json")
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return 0.0, False
    entries = list((state.get("positions") or {}).values())
    entries += list(state.get("closed") or [])
    newest = 0.0
    for pos in entries:
        evidence = (pos or {}).get("evidence") or {}
        if evidence.get(key) in (None, {}, "", []):
            continue
        try:
            newest = max(newest, float(pos.get("opened") or 0.0))
        except (TypeError, ValueError):
            pass
    return newest, True


def probe_health(data_dir: str, probe: dict, now: float) -> dict:
    """One probe -> {desc, ok, fresh_t, fault}. `fault` is None or one
    plain sentence; `fresh_t` is 0.0 for probes that carry no freshness
    (fresh=False, or a fault)."""
    kind = probe.get("kind")
    counts = probe.get("fresh", True)

    if kind == "ledger":
        desc = f"ledger rows with {probe['field']!r}"
        t = _ledger_newest(data_dir, probe["field"], now)
        return {"desc": desc, "ok": True,
                "fresh_t": t if counts else 0.0, "fault": None}

    if kind == "evidence":
        desc = f"trader_state evidence {probe['key']!r}"
        t, parses = _evidence_newest(data_dir, probe["key"])
        if not parses:
            return {"desc": desc, "ok": False, "fresh_t": 0.0,
                    "fault": "data/trader_state.json is missing or does "
                             "not parse"}
        return {"desc": desc, "ok": True,
                "fresh_t": t if counts else 0.0, "fault": None}

    path = os.path.join(data_dir, probe["path"])
    desc = f"data/{probe['path']}"
    if kind == "dir":
        if not os.path.isdir(path):
            return {"desc": desc, "ok": False, "fresh_t": 0.0,
                    "fault": f"{desc} is missing"}
        newest = max((_mtime(os.path.join(path, n))
                      for n in os.listdir(path)), default=_mtime(path))
        return {"desc": desc, "ok": True,
                "fresh_t": newest if counts else 0.0, "fault": None}

    if not os.path.isfile(path):
        return {"desc": desc, "ok": False, "fresh_t": 0.0,
                "fault": f"{desc} is missing"}

    if kind == "json":
        try:
            with open(path, encoding="utf-8") as fh:
                json.load(fh)
        except (OSError, ValueError):
            return {"desc": desc, "ok": False, "fresh_t": 0.0,
                    "fault": f"{desc} does not parse"}
        return {"desc": desc, "ok": True,
                "fresh_t": _mtime(path) if counts else 0.0, "fault": None}

    if kind == "jsonl":
        newest = 0.0
        parsed = False
        try:
            for line in _tail_lines(path):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    parsed = True
                    newest = max(newest, _row_time(row))
        except OSError:
            return {"desc": desc, "ok": False, "fresh_t": 0.0,
                    "fault": f"{desc} is unreadable"}
        if not parsed:
            return {"desc": desc, "ok": False, "fresh_t": 0.0,
                    "fault": f"{desc} tail holds no parseable row"}
        return {"desc": desc, "ok": True,
                "fresh_t": (newest or _mtime(path)) if counts else 0.0,
                "fault": None}

    # kind == "file" (and any future unknown kind degrades to existence)
    return {"desc": desc, "ok": True,
            "fresh_t": _mtime(path) if counts else 0.0, "fault": None}


# --------------------------------------------------------------------------
# health — the daily "is the experiment actually running" question
# --------------------------------------------------------------------------

def _verdict_epoch(date_str: str | None) -> float:
    if not date_str:
        return 0.0
    try:
        return time.mktime(datetime.strptime(
            str(date_str), "%Y-%m-%d").timetuple())
    except ValueError:
        return 0.0


def experiment_health(data_dir: str, exp: dict, now: float,
                      ruled: dict | None = None) -> dict:
    """One registered experiment -> health dict with a `faults` list.
    Empty faults = healthy. A recorded ruling ends the experiment: its
    instruments may legitimately go quiet, so only the ruling is reported."""
    ruled = recorded_verdicts(data_dir) if ruled is None else ruled
    name = exp["name"]
    out = {"name": name, "kind": exp.get("kind", "experiment"),
           "verdict_date": exp.get("verdict_date"),
           "checkpoint_date": exp.get("checkpoint_date"),
           "status": "running", "last_activity_t": None, "age_h": None,
           "faults": [], "probes": []}

    ruling = ruled.get(name)
    if ruling:
        out["status"] = "verdicted"
        out["ruling"] = ruling
        return out

    newest = 0.0
    for probe in exp.get("probes") or ():
        ph = probe_health(data_dir, probe, now)
        out["probes"].append(ph)
        if ph["fault"]:
            out["faults"].append(f"{name}: {ph['fault']}")
        newest = max(newest, ph["fresh_t"])

    if newest:
        out["last_activity_t"] = newest
        out["age_h"] = round((now - newest) / 3600.0, 1)
    if now - newest > FRESH_WINDOW_S:
        if exp.get("quiet_ok"):
            out["status"] = "quiet (expected)"
            out["quiet_ok"] = exp["quiet_ok"]
        else:
            ago = (f"{(now - newest) / 3600.0:.0f}h ago"
                   if newest else "NEVER")
            out["faults"].append(
                f"{name}: instrument recorded nothing in the last "
                f"{FRESH_WINDOW_S / 3600.0:.0f}h (last row/stamp {ago}) — "
                f"a silent experiment is measuring nothing")

    epoch = _verdict_epoch(exp.get("verdict_date"))
    if epoch and now - epoch > VERDICT_GRACE_S:
        overdue_d = (now - epoch) / 86400.0
        out["status"] = "OVERDUE"
        out["overdue_days"] = round(overdue_d, 1)
        out["faults"].append(
            f"{name}: verdict was due {exp['verdict_date']}, "
            f"{overdue_d:.1f} days ago, and no ruling is recorded — record "
            f"one: python -m memehound.experiments verdict {name} "
            f"\"<ruling>\" --by owner")
    return out


def health(data_dir: str, now: float | None = None) -> dict:
    """Every registered active experiment, checked. The selfaudit check
    renders this; faults are the alarm."""
    now = time.time() if now is None else now
    ruled = recorded_verdicts(data_dir)
    active = [experiment_health(data_dir, exp, now, ruled=ruled)
              for exp in ACTIVE]
    faults = [f for entry in active for f in entry["faults"]]
    return {"active": active, "faults": faults,
            "graveyard": [dict(e) for e in GRAVEYARD]}


# --------------------------------------------------------------------------
# the morning brief's compact block
# --------------------------------------------------------------------------

def brief_lines(data_dir: str, now: float | None = None) -> list[str]:
    """The Experiments block, rendered FROM the registry — cheap on purpose
    (dates and rulings only; instrument freshness is the nightly self-audit
    check's job and reaches the brief through the self-audit line)."""
    now = time.time() if now is None else now
    ruled = recorded_verdicts(data_dir)
    lines = ["**Experiments** (registry — python -m memehound.experiments):"]
    for exp in ACTIVE:
        name = exp["name"]
        ruling = ruled.get(name)
        if ruling:
            lines.append(f"- {name}: VERDICTED {ruling.get('date', '?')} — "
                         f"{ruling.get('verdict', '')}")
            continue
        vdate = exp.get("verdict_date")
        epoch = _verdict_epoch(vdate)
        if epoch and now - epoch > VERDICT_GRACE_S:
            status = (f"verdict OVERDUE since {vdate} "
                      f"({(now - epoch) / 86400.0:.1f}d) — record a ruling")
        elif vdate and exp.get("checkpoint_date"):
            status = (f"checkpoint {exp['checkpoint_date']}, "
                      f"verdict {vdate}")
        elif vdate:
            status = f"verdict {vdate}"
        else:
            # tripwire/informal/scoreboard: the brief text already names
            # what it is — no status prefix to stutter
            lines.append(f"- {name}: {exp['brief']}")
            continue
        lines.append(f"- {name}: {status} · {exp['brief']}")
    names = ", ".join(e["name"] for e in GRAVEYARD)
    lines.append(f"- graveyard: {len(GRAVEYARD)} ruled — {names}")
    return lines


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _show(data_dir: str) -> None:
    now = time.time()
    report = health(data_dir, now)
    print("ACTIVE")
    for entry in report["active"]:
        age = (f"last activity {entry['age_h']}h ago"
               if entry.get("age_h") is not None else "no activity found")
        print(f"  {entry['name']:<16} {entry['status']:<18} "
              f"verdict {entry.get('verdict_date') or '—':<12} {age}")
        for fault in entry["faults"]:
            print(f"    FAULT {fault}")
        if entry.get("ruling"):
            r = entry["ruling"]
            print(f"    ruling ({r.get('ruled_by', '?')}, "
                  f"{r.get('date', '?')}): {r.get('verdict', '')}")
    print("GRAVEYARD")
    for entry in report["graveyard"]:
        print(f"  {entry['name']:<20} buried {entry['buried']} "
              f"({entry['ruled_by']})")
        print(f"    {entry['verdict']}")
    if report["faults"]:
        print(f"{len(report['faults'])} FAULT(S)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="the experiment standard: registry, health, rulings")
    ap.add_argument("--data", default="data", help="data directory")
    sub = ap.add_subparsers(dest="command")
    sub.add_parser("show", help="print the registry with live health")
    rec = sub.add_parser("verdict", help="record a ruling (clears the "
                                         "overdue alarm)")
    rec.add_argument("name")
    rec.add_argument("ruling", help="the one-line verdict itself")
    rec.add_argument("--by", default="owner", help="who ruled")
    rec.add_argument("--note", default="", help="optional context")
    args = ap.parse_args(argv)
    if args.command == "verdict":
        try:
            entry = record_verdict(args.data, args.name, args.ruling,
                                   by=args.by, note=args.note)
        except ValueError as exc:
            print(f"refused: {exc}")
            return 2
        print(f"recorded: {args.name} — {entry['verdict']} "
              f"(by {entry['ruled_by']}, {entry['date']})")
        return 0
    _show(args.data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
