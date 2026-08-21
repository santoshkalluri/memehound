"""Shadow wallet grading experiment.

RETIRED 2026-08-09 (owner-approved). The experiment failed its own
pre-registered gates: forward actionable_coverage ~19.7% vs a 40% floor and
sample_size below the 100 actionable-wallet-day floor, and it never beat the
trivial "assume every wallet is bad" null. The daily driver
(``memehound-wallet-grader-shadow.timer``/``.service``) and its entrypoint
(``scripts/wallet-grader-shadow.py``) were removed, so this module is no longer
scheduled or invoked by anything at runtime. It is kept, inert, only because the
dashboards (``projectmap/logic_pages.py``, ``purpose.py``, ``topology.py``) and
the wallet-grading logic page still cite it, and to preserve the code behind the
"rehabilitation lane" idea (re-watching recently-DEMOTED wallets to see if they
recover) written up in ``research/wallet-grader-rehabilitation-lane.md``. Do not
re-schedule it without a new pre-registered evaluation.

This module never edits the live copy roster.  It builds a wallet population,
grades cached 24h trade windows with the existing scout grader, and writes
recommendations under a shadow output directory for later review.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .models import WalletEvent, WalletGrade
from .rpc import Rpc
from .scout import grade as scout_grade
from .tracker import wallet_history
from .walletcache import WalletCache

WATCH_MIN_CLOSED = 3
GOOD_MIN_CLOSED = 4
GOOD_MIN_WIN_RATE = 0.60
BAD_MAX_WIN_RATE = 0.40
DEFAULT_WINDOW_HOURS = 24.0
DEFAULT_WATCH_LIMIT = 500
DEFAULT_DEMOTED_DAYS = 7
DEFAULT_MAX_SWAPS = 500
DEFAULT_MAX_TX = 250
PASS_MIN_ACCURACY = 0.65
PASS_MIN_LIFT = 0.05
PASS_MIN_ACTIONABLE = 100
PASS_MIN_NOT_USEFUL = 25
PASS_MIN_COVERAGE = 0.40


@dataclass(frozen=True)
class PopulationWallet:
    wallet: str
    groups: tuple[str, ...]


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _wallets_from_json(value) -> set[str]:
    if isinstance(value, dict):
        return {str(k) for k in value.keys() if k}
    if isinstance(value, list):
        out = set()
        for item in value:
            if isinstance(item, dict):
                w = item.get("wallet") or item.get("address")
            else:
                w = item
            if w:
                out.add(str(w))
        return out
    return set()


def _read_roster(data_dir: Path, name: str) -> set[str]:
    return _wallets_from_json(_read_json(data_dir / name, {}))


def _connect_readonly(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    uri = "file:" + str(path.resolve()) + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True)
        con.execute("pragma query_only = on")
        return con
    except sqlite3.Error:
        return None


def _event_wallet(row_wallet, payload_json: str | None) -> str | None:
    if row_wallet:
        return str(row_wallet)
    if not payload_json:
        return None
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError:
        return None
    wallet = payload.get("wallet")
    return str(wallet) if wallet else None


def _recent_demoted(db_path: Path, since_ts: float) -> set[str]:
    con = _connect_readonly(db_path)
    if con is None:
        return set()
    try:
        rows = con.execute(
            """
            select wallet, payload_json
            from events
            where t >= ?
              and stage = 'scout'
              and action = 'revalidate'
              and decision = 'demoted'
            """,
            (float(since_ts),),
        ).fetchall()
    except sqlite3.Error:
        return set()
    finally:
        con.close()
    return {w for w in (_event_wallet(r[0], r[1]) for r in rows) if w}


def build_population(
    data_dir: str | os.PathLike,
    *,
    as_of: float | None = None,
    watch_limit: int = DEFAULT_WATCH_LIMIT,
    demoted_days: int = DEFAULT_DEMOTED_DAYS,
) -> list[PopulationWallet]:
    """Return copy roster + watch tier + recent demotions, deduped by wallet."""
    root = Path(data_dir)
    now = float(as_of if as_of is not None else time.time())
    grouped: dict[str, list[str]] = {}

    def add(wallets: Iterable[str], group: str) -> None:
        for wallet in wallets:
            if not wallet:
                continue
            groups = grouped.setdefault(str(wallet), [])
            if group not in groups:
                groups.append(group)

    copy = _read_roster(root, "tracked.json")
    sensors = _read_roster(root, "sensors.json")
    slow = _read_roster(root, "slow-tracked.json")
    add(copy, "copy")

    graded = _read_json(root / "graded.json", {})
    already_streamed = set(copy) | sensors | slow
    if isinstance(graded, dict) and watch_limit > 0:
        ranked = sorted(
            (
                (str(w), float(meta.get("net_sol") or 0.0))
                for w, meta in graded.items()
                if isinstance(meta, dict)
                and str(w) not in already_streamed
                and float(meta.get("net_sol") or 0.0) > 0.0
                and int(meta.get("closed_trades") or 0) >= WATCH_MIN_CLOSED
            ),
            key=lambda kv: kv[1],
            reverse=True,
        )
        add((w for w, _ in ranked[: int(watch_limit)]), "watch")

    since = now - float(demoted_days) * 86400.0
    add(_recent_demoted(root / "memehound.db", since), "demoted")

    order = {"copy": 0, "watch": 1, "demoted": 2}
    return [
        PopulationWallet(wallet=w, groups=tuple(groups))
        for w, groups in sorted(
            grouped.items(),
            key=lambda kv: (min(order[g] for g in kv[1]), kv[0]),
        )
    ]


def stream_active_wallets(
    db_path: str | os.PathLike,
    wallets: Iterable[str],
    start_ts: float,
    end_ts: float,
) -> set[str]:
    wanted = {str(w) for w in wallets}
    if not wanted:
        return set()
    con = _connect_readonly(Path(db_path))
    if con is None:
        return set()
    try:
        rows = con.execute(
            """
            select wallet, payload_json
            from events
            where t >= ? and t < ?
              and stage = 'wallet'
              and action = 'event'
            """,
            (float(start_ts), float(end_ts)),
        ).fetchall()
    except sqlite3.Error:
        return set()
    finally:
        con.close()
    active = set()
    for row in rows:
        wallet = _event_wallet(row[0], row[1])
        if wallet in wanted:
            active.add(wallet)
    return active


def stream_has_coverage(
    db_path: str | os.PathLike,
    start_ts: float,
    end_ts: float,
) -> bool:
    con = _connect_readonly(Path(db_path))
    if con is None:
        return False
    try:
        row = con.execute(
            """
            select 1
            from events
            where t >= ? and t < ?
              and stage = 'wallet'
              and action = 'event'
            limit 1
            """,
            (float(start_ts), float(end_ts)),
        ).fetchone()
    except sqlite3.Error:
        return False
    finally:
        con.close()
    return row is not None


def read_cached_events(
    cache_path: str | os.PathLike,
    wallet: str,
    start_ts: float,
    end_ts: float,
    *,
    min_sol: float = 0.02,
    max_swaps: int = DEFAULT_MAX_SWAPS,
) -> list[WalletEvent]:
    con = _connect_readonly(Path(cache_path))
    if con is None:
        return []
    try:
        rows = con.execute(
            """
            select sig, mint, side, token_amount, sol_amount, ts
            from wallet_events
            where wallet = ?
              and ts >= ?
              and ts < ?
              and sol_amount >= ?
            order by ts asc
            limit ?
            """,
            (str(wallet), float(start_ts), float(end_ts), float(min_sol), int(max_swaps)),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return [
        WalletEvent(
            wallet=str(wallet),
            sig=str(r[0]),
            mint=str(r[1]),
            side=str(r[2]),
            token_amount=float(r[3]),
            sol_amount=float(r[4]),
            ts=float(r[5]),
        )
        for r in rows
    ]


def grade_bucket(g: WalletGrade | None) -> str:
    if g is None or int(g.closed_trades or 0) < GOOD_MIN_CLOSED:
        return "unknown"
    if g.win_rate >= GOOD_MIN_WIN_RATE and g.net_sol > 0:
        return "good"
    if g.win_rate <= BAD_MAX_WIN_RATE and g.net_sol <= 0:
        return "bad"
    return "mixed"


def outcome_bucket(g: WalletGrade | None, *, coverage_known: bool = True) -> str:
    if not coverage_known:
        return "unknown"
    return "useful" if grade_bucket(g) == "good" else "not_useful"


def _grade_dict(g: WalletGrade | None) -> dict:
    if g is None:
        return {
            "closed_trades": 0,
            "wins": 0,
            "win_rate": 0.0,
            "net_sol": 0.0,
            "swaps_seen": 0,
        }
    return {
        "closed_trades": int(g.closed_trades),
        "wins": int(g.wins),
        "win_rate": round(float(g.win_rate), 6),
        "net_sol": float(g.net_sol),
        "best_multiple": float(g.best_multiple),
        "median_hold_min": float(g.median_hold_min),
        "open_positions": int(g.open_positions),
        "swaps_seen": int(g.swaps_seen),
    }


def outcome_detail(g: WalletGrade | None, active: bool, coverage_known: bool) -> str:
    if not coverage_known:
        return "needs_backfill" if active else "coverage_gap"
    if not active and (g is None or g.swaps_seen == 0):
        return "dormant"
    bucket = grade_bucket(g)
    if bucket == "unknown":
        return "thin"
    return bucket


def build_wallet_day_rows(
    population: Iterable[PopulationWallet],
    *,
    stream_db: str | os.PathLike,
    cache_paths: Iterable[str | os.PathLike],
    start_ts: float,
    end_ts: float,
) -> list[dict]:
    pop = list(population)
    wallet_day = time.strftime("%Y-%m-%d", time.gmtime(end_ts))
    stream_covered = stream_has_coverage(stream_db, start_ts, end_ts)
    active = stream_active_wallets(stream_db, (p.wallet for p in pop), start_ts, end_ts)
    rows = []
    for item in pop:
        events: list[WalletEvent] = []
        source = "missing"
        for cache_path in cache_paths:
            events = read_cached_events(cache_path, item.wallet, start_ts, end_ts)
            if events:
                source = str(cache_path)
                break
        g = scout_grade(events, item.wallet) if events else None
        bucket = grade_bucket(g)
        active_stream = item.wallet in active
        groups = set(item.groups)
        coverage_known = bool(events) or (
            stream_covered and not active_stream and "copy" in groups
        )
        out = outcome_bucket(g, coverage_known=coverage_known)
        detail = outcome_detail(g, active_stream, coverage_known)
        rows.append(
            {
                "wallet": item.wallet,
                "wallet_day": wallet_day,
                "groups": list(item.groups),
                "window_start": float(start_ts),
                "window_end": float(end_ts),
                "active_stream": active_stream,
                "coverage_known": coverage_known,
                "history_source": source,
                "cached_events": len(events),
                "bucket": bucket,
                "outcome": out,
                "outcome_detail": detail,
                **_grade_dict(g),
            }
        )
    return rows


def reduce_predictions(predictions: Iterable[dict]) -> list[dict]:
    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in predictions:
        wallet = str(row.get("wallet") or "")
        if not wallet:
            continue
        wallet_day = str(
            row.get("wallet_day")
            or row.get("evaluation_day")
            or row.get("window_start")
            or ""
        )
        grouped.setdefault((wallet, wallet_day), []).append(dict(row))

    reduced = []
    for (wallet, wallet_day), rows in sorted(grouped.items()):
        buckets = {str(r.get("bucket") or r.get("prediction") or "unknown") for r in rows}
        actionable = buckets & {"good", "bad"}
        if "good" in actionable and "bad" in actionable:
            bucket = "mixed"
        elif actionable:
            bucket = next(iter(actionable))
        elif "mixed" in buckets:
            bucket = "mixed"
        else:
            bucket = "unknown"
        out = dict(rows[-1])
        out.update({"wallet": wallet, "wallet_day": wallet_day, "bucket": bucket, "prediction_count": len(rows)})
        reduced.append(out)
    return reduced


def _is_correct(pred_bucket: str, outcome: str) -> bool | None:
    if pred_bucket not in {"good", "bad"}:
        return None
    if pred_bucket == "good":
        return outcome == "useful"
    return outcome == "not_useful"


def _outcome_for_prediction(pred: dict, outcomes: dict) -> dict | None:
    wallet = str(pred.get("wallet") or "")
    wallet_day = str(pred.get("wallet_day") or pred.get("evaluation_day") or "")
    if wallet_day:
        tuple_key = (wallet, wallet_day)
        if tuple_key in outcomes:
            return outcomes[tuple_key]
        text_key = f"{wallet}@{wallet_day}"
        if text_key in outcomes:
            return outcomes[text_key]
        return None
    return outcomes.get(wallet)


def score_predictions(predictions: list[dict], outcomes: dict[str, dict]) -> dict:
    rows = []
    actionable = correct = baseline_correct = not_useful_actionable = 0
    abstained = evaluable = 0
    for pred in predictions:
        wallet = str(pred.get("wallet") or "")
        outcome_row = _outcome_for_prediction(pred, outcomes)
        if outcome_row is None:
            continue
        outcome = str(outcome_row.get("outcome") or "")
        if outcome not in {"useful", "not_useful"}:
            continue
        wallet_day = str(pred.get("wallet_day") or pred.get("evaluation_day") or "")
        evaluable += 1
        bucket = str(pred.get("bucket") or pred.get("prediction") or "unknown")
        row = {
            "wallet": wallet,
            "wallet_day": wallet_day,
            "prediction": bucket,
            "outcome": outcome,
            "outcome_detail": outcome_row.get("outcome_detail"),
        }
        c = _is_correct(bucket, outcome)
        row["correct"] = c
        if c is None:
            abstained += 1
        else:
            actionable += 1
            correct += int(c)
            baseline_correct += int(outcome == "useful")
            not_useful_actionable += int(outcome == "not_useful")
        rows.append(row)
    accuracy = correct / actionable if actionable else 0.0
    baseline = baseline_correct / actionable if actionable else 0.0
    coverage = actionable / evaluable if evaluable else 0.0
    return {
        "evaluable_wallet_days": evaluable,
        "actionable_wallet_days": actionable,
        "abstained_wallet_days": abstained,
        "not_useful_actionable_wallet_days": not_useful_actionable,
        "actionable_correct": correct,
        "actionable_accuracy": accuracy,
        "baseline_all_good_accuracy": baseline,
        "lift_vs_baseline": accuracy - baseline,
        "actionable_coverage": coverage,
        "rows": rows,
    }


def load_prior_predictions(out_dir: str | os.PathLike,
                           current_start_ts: float,
                           *, min_gap_s: float = 0.0) -> tuple[list[dict], Path | None]:
    """Newest earlier run whose window closed before this one opened.

    THE POINT OF THE WHOLE EXPERIMENT. A prediction and its outcome must come
    from DIFFERENT windows. Scoring a run's `bucket` against its own `outcome`
    is asking whether a number equals itself -- MEASURED 2026-08-03, that
    scored 134/134 = 100.0% and meant nothing.

    `window_end <= current_start_ts` guarantees no shared trade contributes to
    both sides. Returns ([], None) on the first run, which is correct: there is
    nothing to score yet.
    """
    root = Path(out_dir)
    if not root.is_dir():
        return [], None
    best_rows: list[dict] = []
    best_path: Path | None = None
    best_end = -1.0
    for path in root.glob("*-wallet-days.jsonl"):
        rows = []
        end_ts = None
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    rows.append(row)
                    if end_ts is None:
                        end_ts = float(row.get("window_end") or 0.0)
        except OSError:
            continue
        if not rows or end_ts is None:
            continue
        if end_ts > current_start_ts - min_gap_s:
            continue                      # overlaps this window: not evidence
        if end_ts > best_end:
            best_end, best_rows, best_path = end_ts, rows, path
    return best_rows, best_path


def score_prior_run(prior_rows: list[dict], today_rows: list[dict],
                    today_day: str) -> dict:
    """Score yesterday's calls against what the wallets did since.

    Today's realised label IS the outcome for the earlier prediction. The
    prediction's own `wallet_day` is re-stamped as `evaluation_day` so the
    lookup joins on the day being *judged*, not the day it was made.
    """
    outcomes = {(str(r.get("wallet") or ""), today_day): r for r in today_rows}
    preds = []
    for row in prior_rows:
        pred = dict(row)
        pred.pop("wallet_day", None)
        pred["evaluation_day"] = today_day
        preds.append(pred)
    return score_predictions(preds, outcomes)


def gate_result(score: dict) -> dict:
    checks = {
        "accuracy_floor": score.get("actionable_accuracy", 0.0) >= PASS_MIN_ACCURACY,
        "baseline_lift": score.get("lift_vs_baseline", 0.0) >= PASS_MIN_LIFT,
        "sample_size": score.get("actionable_wallet_days", 0) >= PASS_MIN_ACTIONABLE,
        "bad_sample_size": score.get("not_useful_actionable_wallet_days", 0) >= PASS_MIN_NOT_USEFUL,
        "coverage_floor": score.get("actionable_coverage", 0.0) >= PASS_MIN_COVERAGE,
    }
    return {"passed": all(checks.values()), "checks": checks}


def recommend_actions(rows: Iterable[dict]) -> list[dict]:
    recs = []
    priority = {
        "warn_copy_wallet": 0,
        "promote_candidate": 1,
        "rehabilitation_candidate": 2,
        "keep_copy_wallet": 3,
        "no_action": 4,
    }
    for row in rows:
        groups = set(row.get("groups") or ())
        bucket = str(row.get("bucket") or "unknown")
        action = "no_action"
        if "copy" in groups and bucket == "bad":
            action = "warn_copy_wallet"
        elif "copy" in groups and bucket == "good":
            action = "keep_copy_wallet"
        elif "watch" in groups and bucket == "good":
            action = "promote_candidate"
        elif "demoted" in groups and bucket == "good":
            action = "rehabilitation_candidate"
        rec = {
            "wallet": row.get("wallet"),
            "groups": list(row.get("groups") or ()),
            "action": action,
            "bucket": bucket,
            "outcome": row.get("outcome"),
            "closed_trades": row.get("closed_trades", 0),
            "win_rate": row.get("win_rate", 0.0),
            "net_sol": row.get("net_sol", 0.0),
        }
        recs.append(rec)
    recs.sort(key=lambda r: (priority.get(r["action"], 99), str(r["wallet"])))
    return recs


def write_shadow_report(
    out_dir: str | os.PathLike,
    run_id: str,
    summary: dict,
    wallet_rows: Iterable[dict],
    recommendations: Iterable[dict],
) -> list[Path]:
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    summary_path = root / f"{run_id}-summary.json"
    rows_path = root / f"{run_id}-wallet-days.jsonl"
    recs_path = root / f"{run_id}-recommendations.jsonl"
    summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with rows_path.open("w", encoding="utf-8") as fh:
        for row in wallet_rows:
            fh.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
    with recs_path.open("w", encoding="utf-8") as fh:
        for rec in recommendations:
            fh.write(json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n")
    return [summary_path, rows_path, recs_path]


def _under_shadow_namespace(data_dir: Path, out_dir: Path) -> bool:
    root = (data_dir / "wallet-grader").resolve()
    target = out_dir.resolve()
    return target == root or root in target.parents


def load_spare_helius_url(keyring_path: str | os.PathLike, key_name: str | None = None) -> str:
    data = _read_json(Path(keyring_path), {})
    entries = data.get("keys", data) if isinstance(data, dict) else {}
    if not isinstance(entries, dict):
        raise ValueError("rpc keyring must be a dict of named keys")
    names = [key_name] if key_name else sorted(entries)
    for name in names:
        entry = entries.get(name)
        if not isinstance(entry, dict):
            continue
        if str(entry.get("provider") or "").lower() != "helius":
            continue
        if entry.get("assigned_to") not in (None, "", "wallet-grader-shadow"):
            continue
        key = entry.get("key")
        if not key:
            continue
        # record the claim (claim-race gap, 08-03 audit): another tool
        # scanning the keyring must see this key is taken
        if entry.get("assigned_to") in (None, ""):
            entry["assigned_to"] = "wallet-grader-shadow"
            try:
                tmp = str(keyring_path) + ".tmp"
                with open(tmp, "w") as fh:
                    json.dump(data, fh, indent=2)
                os.replace(tmp, keyring_path)
            except OSError:
                pass                      # label is hygiene, never a blocker
        return f"https://mainnet.helius-rpc.com/?api-key={key}"
    raise ValueError("no unassigned Helius key found in keyring")


async def backfill_shadow_cache(
    wallets: Iterable[str],
    *,
    rpc_url: str,
    shadow_cache_path: str | os.PathLike,
    shadow_meter_path: str | os.PathLike,
    window_hours: float = DEFAULT_WINDOW_HOURS,
    max_swaps: int = DEFAULT_MAX_SWAPS,
    max_tx: int = DEFAULT_MAX_TX,
    day_call_budget: int = 0,
) -> dict:
    wallets = [str(w) for w in wallets]
    cache = WalletCache(str(shadow_cache_path))
    rpc = Rpc(
        rpc_url,
        fallback_url=None,
        day_call_budget=int(day_call_budget or 0),
        persist_path=str(shadow_meter_path),
    )
    seen = failed = 0
    for wallet in wallets:
        try:
            events = await wallet_history(
                rpc,
                str(wallet),
                max_swaps=int(max_swaps),
                max_tx=int(max_tx),
                max_age_s=float(window_hours) * 3600.0,
                cache=cache,
            )
            seen += int(bool(events))
        except Exception:
            failed += 1
    stats = cache.stats()
    cache.close()
    stats.update({"wallets_requested": len(wallets), "wallets_with_events": seen, "failures": failed})
    return stats


def _run_snapshot(args) -> int:
    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)
    if not _under_shadow_namespace(data_dir, out_dir):
        print(
            f"refusing --out-dir outside {data_dir / 'wallet-grader'}",
            file=os.sys.stderr,
        )
        return 2
    as_of = float(args.as_of or time.time())
    start = as_of - float(args.window_hours) * 3600.0
    population = build_population(
        data_dir,
        as_of=as_of,
        watch_limit=int(args.watch_limit),
        demoted_days=int(args.demoted_days),
    )
    live_cache = data_dir / "wallet-events.db"
    shadow_cache = out_dir / "wallet-events.db"
    cache_paths = [live_cache]

    backfill_stats = None
    if args.allow_helius:
        rpc_url = load_spare_helius_url(args.keyring, args.key_name)
        active = stream_active_wallets(data_dir / "memehound.db", (p.wallet for p in population), start, as_of)
        have_cache = {
            p.wallet
            for p in population
            if read_cached_events(live_cache, p.wallet, start, as_of)
        }
        missing = sorted(active - have_cache)
        backfill_stats = asyncio.run(
            backfill_shadow_cache(
                missing,
                rpc_url=rpc_url,
                shadow_cache_path=shadow_cache,
                shadow_meter_path=out_dir / "rpc-calls-today.json",
                window_hours=float(args.window_hours),
                max_swaps=int(args.max_swaps),
                max_tx=int(args.max_tx),
                day_call_budget=int(args.day_call_budget),
            )
        )
        cache_paths.append(shadow_cache)

    rows = build_wallet_day_rows(
        population,
        stream_db=data_dir / "memehound.db",
        cache_paths=cache_paths,
        start_ts=start,
        end_ts=as_of,
    )
    recs = recommend_actions(rows)
    run_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime(as_of))
    today_day = time.strftime("%Y-%m-%d", time.gmtime(as_of))
    # score the EARLIER run's calls against what happened since -- never this
    # run's own rows against themselves (see load_prior_predictions)
    prior_rows, prior_path = load_prior_predictions(out_dir, start)
    forward = score_prior_run(prior_rows, rows, today_day) if prior_rows else None
    gate = gate_result(forward) if forward else None
    summary = {
        "run_id": run_id,
        "window_hours": float(args.window_hours),
        "population": len(population),
        "copy_wallets": sum("copy" in r["groups"] for r in rows),
        "watch_wallets": sum("watch" in r["groups"] for r in rows),
        "demoted_wallets": sum("demoted" in r["groups"] for r in rows),
        "active_stream": sum(bool(r["active_stream"]) for r in rows),
        "coverage_known": sum(bool(r["coverage_known"]) for r in rows),
        "cache_graded": sum(r["history_source"] != "missing" for r in rows),
        "good": sum(r["bucket"] == "good" for r in rows),
        "bad": sum(r["bucket"] == "bad" for r in rows),
        "mixed": sum(r["bucket"] == "mixed" for r in rows),
        "unknown": sum(r["bucket"] == "unknown" for r in rows),
        "useful_outcomes": sum(r["outcome"] == "useful" for r in rows),
        "not_useful_outcomes": sum(r["outcome"] == "not_useful" for r in rows),
        "unknown_outcomes": sum(r["outcome"] == "unknown" for r in rows),
        "needs_backfill": sum(r["outcome_detail"] == "needs_backfill" for r in rows),
        "coverage_gap": sum(r["outcome_detail"] == "coverage_gap" for r in rows),
        "dormant": sum(r["outcome_detail"] == "dormant" for r in rows),
        "recommendations": {
            "warn_copy_wallet": sum(r["action"] == "warn_copy_wallet" for r in recs),
            "promote_candidate": sum(r["action"] == "promote_candidate" for r in recs),
            "rehabilitation_candidate": sum(r["action"] == "rehabilitation_candidate" for r in recs),
        },
        "backfill": backfill_stats,
        "shadow_only": True,
        # forward_score is the ONLY honest accuracy here. The per-row `outcome`
        # is this window's realised label; pairing it with this window's own
        # `bucket` is self-scoring and always reads 100%.
        "forward_score": ({k: v for k, v in forward.items() if k != "rows"}
                          if forward else None),
        "forward_gate": gate,
        "forward_source": str(prior_path) if prior_path else None,
    }
    written = write_shadow_report(out_dir, run_id, summary, rows, recs)
    if forward:
        opath = Path(out_dir) / f"{run_id}-outcomes.jsonl"
        with opath.open("w", encoding="utf-8") as fh:
            for row in forward["rows"]:
                fh.write(json.dumps(row, separators=(",", ":"),
                                    sort_keys=True) + "\n")
        written.append(opath)
    for path in written:
        print(path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="shadow wallet grader")
    sub = ap.add_subparsers(dest="cmd", required=True)
    snap = sub.add_parser("snapshot", help="write one shadow wallet-day snapshot")
    snap.add_argument("--data-dir", default="data")
    snap.add_argument("--out-dir", default="data/wallet-grader")
    snap.add_argument("--as-of", type=float, default=0.0)
    snap.add_argument("--window-hours", type=float, default=DEFAULT_WINDOW_HOURS)
    snap.add_argument("--watch-limit", type=int, default=DEFAULT_WATCH_LIMIT)
    snap.add_argument("--demoted-days", type=int, default=DEFAULT_DEMOTED_DAYS)
    snap.add_argument("--allow-helius", action="store_true")
    snap.add_argument("--keyring", default="data/rpc-keyring.json")
    snap.add_argument("--key-name", default=None)
    snap.add_argument("--day-call-budget", type=int, default=0)
    snap.add_argument("--max-swaps", type=int, default=DEFAULT_MAX_SWAPS)
    snap.add_argument("--max-tx", type=int, default=DEFAULT_MAX_TX)
    snap.set_defaults(func=_run_snapshot)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
