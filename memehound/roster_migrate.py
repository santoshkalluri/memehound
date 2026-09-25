"""`python run.py roster-migrate [--dry-run|--write] [--force]` — build the
first data/roster.json (Category 3 part 3) from the files that hold
membership today, one row per wallet.

Sources and precedence when a wallet sits in more than one (the tracker's
own priority order: the copy roster wins):
    tracked.json               leader   by store
    manual-wallets.json        leader   by app   (source manual)
    config tracked_wallets     leader   by app   (source config)
    slow-tracked.json          slow     by store
    sensors.json               sensor   by store
    data/v2/own-ws-wallets.txt own-ws   by app
    watch-tier.json            watch    by app
    bench.json                 bench    by store
Origin (`source`) is the channel of the wallet's EARLIEST grade row in
graded-history.jsonl (first_via, else via), so a Dune wallet the seat
stamped `via: import` reads "dune". Wallets graded before the history
began fall back to the tier row's tag, else "unknown". last_grade comes
from graded.json or the tier row; cursor_state from wallet-cursors.json.

Dry-run (the default) prints what it would write and touches nothing.
`--write` refuses while the daemon runs (it owns the tier files and would
overwrite the roster on its next save) and refuses to replace an existing
roster.json without `--force`.
"""
from __future__ import annotations

import json
import os
import time

from . import roster as R

HISTORY_FILE = "graded-history.jsonl"
GRADED_FILE = "graded.json"
CURSOR_FILE = "wallet-cursors.json"

# (file, tier, by, source-when-the-file-is-the-origin)
_ORDER = (
    ("tracked.json", "leader", "store", None),
    ("manual-wallets.json", "leader", "app", "manual"),
    ("<config>", "leader", "app", "config"),
    ("slow-tracked.json", "slow", "store", None),
    ("sensors.json", "sensor", "store", None),
    ("v2/own-ws-wallets.txt", "own-ws", "app", None),
    ("watch-tier.json", "watch", "app", None),
    ("bench.json", "bench", "store", None),
)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _members(data_dir: str, name: str, tracked_wallets) -> dict[str, dict]:
    """{wallet: row-or-{}} for one membership file."""
    if name == "<config>":
        return {str(w): {} for w in (tracked_wallets or ())}
    path = os.path.join(data_dir, name)
    if name.endswith(".txt"):
        try:
            with open(path, encoding="utf-8") as fh:
                return {ln.strip(): {} for ln in fh
                        if ln.strip() and len(ln.strip()) > 30}
        except OSError:
            return {}
    doc = _read_json(path)
    if not isinstance(doc, dict):
        return {}
    if name == "watch-tier.json":
        return {str(w): {} for w in (doc.get("watch") or [])}
    if name == "bench.json":
        rows = doc.get("wallets")
        return ({str(w): (r if isinstance(r, dict) else {})
                 for w, r in rows.items()} if isinstance(rows, dict) else {})
    return {str(w): (r if isinstance(r, dict) else {}) for w, r in doc.items()}


def first_via_by_wallet(history_path: str, wanted: set[str]) -> dict[str, str]:
    """One pass over the permanent grade log: the earliest channel per
    wanted wallet (first_via, else via). Torn lines are skipped."""
    out: dict[str, str] = {}
    try:
        fh = open(history_path, encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            if not line.startswith("{"):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            w = row.get("wallet")
            if not w or w in out or w not in wanted:
                continue
            via = row.get("first_via") or row.get("via")
            if via:
                out[w] = str(via)
    return out


def build(data_dir: str, *, tracked_wallets=(), now: float | None = None,
          ) -> tuple[dict[str, dict], dict]:
    """The rows the migration would write, plus a summary."""
    now = time.time() if now is None else float(now)
    rows: dict[str, dict] = {}
    seen_in: dict[str, list[str]] = {}
    summary: dict = {"tiers": {t: 0 for t in R.TIERS}, "sources": {},
                     "by_tier_source": {}, "overlaps": 0,
                     "origin_from_history": 0, "origin_from_row": 0,
                     "origin_unknown": 0, "files": {}}
    for name, tier, by, fixed_source in _ORDER:
        members = _members(data_dir, name, tracked_wallets)
        summary["files"][name] = len(members)
        for w, meta in members.items():
            seen_in.setdefault(w, []).append(name)
            if w in rows:
                summary["overlaps"] += 1
                continue
            rows[w] = {"tier": tier, "since": now, "reason": f"migrate:{name}",
                       "source": fixed_source, "by": by, "last_grade": None,
                       "last_copy_grade": None, "last_event_ts": None,
                       "cursor_state": None,
                       "moves": [{"ts": now, "from": None, "to": tier,
                                  "rule": f"migrate:{name}"}],
                       "_row": meta}
    history = first_via_by_wallet(os.path.join(data_dir, HISTORY_FILE),
                                  set(rows))
    graded = _read_json(os.path.join(data_dir, GRADED_FILE)) or {}
    cursors = ((_read_json(os.path.join(data_dir, CURSOR_FILE)) or {})
               .get("wallets") or {})
    for w, row in rows.items():
        meta = row.pop("_row") or {}
        grow = graded.get(w) if isinstance(graded, dict) else None
        grow = grow if isinstance(grow, dict) else {}
        if row["source"] is None:
            via = history.get(w)
            if via:
                summary["origin_from_history"] += 1
            else:
                via = (grow.get("first_via") or grow.get("via")
                       or meta.get("first_via") or meta.get("via"))
                if via:
                    summary["origin_from_row"] += 1
                else:
                    summary["origin_unknown"] += 1
            row["source"] = R.source_of_via(via)
        gsrc = grow or meta
        ts = gsrc.get("graded_at") or gsrc.get("at")
        if ts and (gsrc.get("closed_trades") is not None
                   or gsrc.get("passed") is not None):
            row["last_grade"] = {"ts": float(ts),
                                 "passed": bool(gsrc.get("passed", False)),
                                 "via": str(gsrc.get("via") or ""),
                                 "numbers": R.grade_numbers(gsrc)}
        cur = cursors.get(w) if isinstance(cursors, dict) else None
        if isinstance(cur, dict):
            row["cursor_state"] = {"sig": cur.get("sig"),
                                   "block_time": cur.get("block_time"),
                                   "updated_at": cur.get("updated_at"),
                                   "owed": len(cur.get("owed") or ())}
            if cur.get("block_time"):
                row["last_event_ts"] = float(cur["block_time"])
        summary["tiers"][row["tier"]] += 1
        summary["sources"][row["source"]] = (
            summary["sources"].get(row["source"], 0) + 1)
        bts = summary["by_tier_source"].setdefault(row["tier"], {})
        bts[row["source"]] = bts.get(row["source"], 0) + 1
    summary["wallets"] = len(rows)
    return rows, summary


def render(summary: dict) -> list[str]:
    lines = [f"roster-migrate: {summary['wallets']} wallet(s) from "
             + ", ".join(f"{k} {v}" for k, v in summary["files"].items()
                         if v),
             f"  overlaps resolved by precedence: {summary['overlaps']}",
             "  per tier: " + ", ".join(
                 f"{t} {n}" for t, n in summary["tiers"].items() if n),
             "  per source: " + ", ".join(
                 f"{s} {n}" for s, n in sorted(summary["sources"].items(),
                                              key=lambda kv: -kv[1])),
             f"  origin from graded-history {summary['origin_from_history']}"
             f", from the tier row {summary['origin_from_row']}, unknown "
             f"{summary['origin_unknown']}"]
    for tier, srcs in summary["by_tier_source"].items():
        lines.append(f"  {tier}: " + ", ".join(
            f"{s} {n}" for s, n in sorted(srcs.items(), key=lambda kv: -kv[1])))
    return lines


def main(cfg, *, dry_run: bool = True, force: bool = False,
         daemon_check=None, out=print, now: float | None = None) -> int:
    """0 done (or dry-run printed), 1 bad input/failed write, 2 refused."""
    data_dir = getattr(cfg, "data_dir", "data")
    rows, summary = build(data_dir,
                          tracked_wallets=getattr(cfg, "tracked_wallets",
                                                  None) or (), now=now)
    for line in render(summary):
        out(line)
    path = os.path.join(data_dir, R.ROSTER_FILE)
    if dry_run:
        out(f"  dry-run: nothing written (would write {path})")
        return 0
    if daemon_check is None:
        from .replay_irrecoverable import daemon_active
        daemon_check = daemon_active
    who = daemon_check(data_dir)
    if who:
        out(f"  refused: the daemon runs ({who}); it owns the tier files "
            f"and would overwrite the roster on its next save — stop it, "
            f"migrate, then start it")
        return 2
    if os.path.exists(path) and not force:
        out(f"  refused: {path} exists; pass --force to replace it")
        return 2
    ro = R.Roster(data_dir)
    ro.rows = rows
    ro.meta = {"migrated_at": now or time.time(), "summary": {
        "tiers": summary["tiers"], "sources": summary["sources"]}}
    try:
        ro.save(force=True)
    except OSError as exc:
        out(f"  write failed: {exc}")
        return 1
    out(f"  wrote {path}: {len(rows)} row(s)")
    return 0
