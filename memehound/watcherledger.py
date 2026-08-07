"""Conservative watcher-ledger attribution and fixed-rule evaluation.

Historical event reconstruction is descriptive evidence only.  Exact wallet
roles and funding clusters become authoritative only when they were frozen in
the mark at decision time.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import sqlite3
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable


RESOLVED = {"priced", "dead"}
UNRESOLVED = {"unknown", "pending"}
MAX_GROSS = 50.0
MIN_RESOLVED = 300
CONCENTRATION_MAX = 0.25


@dataclass(frozen=True)
class Attribution:
    wallets: tuple[str, ...]
    roles: dict[str, str]
    cluster_ids: tuple[str, ...]
    independent_count: int | None
    minimum_independent_count: int
    threshold_verified: bool
    nonroster_verified: bool
    roles_verified: bool
    clusters_verified: bool
    source: str


@dataclass(frozen=True)
class AnalysisRow:
    mark: dict
    attribution: Attribution


def _finite(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _threshold_authorized(row: AnalysisRow) -> bool:
    attribution = row.attribution
    return (
        row.mark.get("kind") == "convergence-sensor-only"
        and attribution.threshold_verified
        and attribution.nonroster_verified
        and attribution.minimum_independent_count >= 2
    )


def _quality_at_least(row: AnalysisRow, key: str, minimum: float) -> bool:
    features = row.mark.get("f")
    if not isinstance(features, dict):
        return False
    value = _finite(features.get(key))
    return value is not None and value >= minimum


RULES = {
    "two-independent": _threshold_authorized,
    "three-independent": lambda row: (
        _threshold_authorized(row)
        and row.attribution.roles_verified
        and row.attribution.clusters_verified
        and row.attribution.independent_count is not None
        and row.attribution.independent_count >= 3),
    "quality-two": lambda row: (
        _threshold_authorized(row)
        and _quality_at_least(row, "score", 75)
        and _quality_at_least(row, "safety", 80)
        and _quality_at_least(row, "liq", 15000)),
}

RULE_REQUIRES_EXACT_ATTRIBUTION = {
    "two-independent": False,
    "three-independent": True,
    "quality-two": False,
}


def _nonempty_strings(values) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(sorted({value for value in values
                         if isinstance(value, str) and value}))


def associate_wallets(
    mark: dict, connection: sqlite3.Connection, window_s: float = 1800,
) -> Attribution:
    """Use frozen mark-time identities, otherwise reconstruct a bounded set.

    Reconstruction proves only that the audited sensor-only path had reached
    its two-independent, no-roster invariant.  It never claims exact roles,
    clusters, or an exact independent count.
    """
    features = mark.get("f") if isinstance(mark.get("f"), dict) else {}
    wallets = _nonempty_strings(features.get("quorum_wallets"))
    if wallets:
        raw_roles = (features.get("quorum_roles")
                     if isinstance(features.get("quorum_roles"), dict) else {})
        roles = {wallet: raw_roles[wallet] for wallet in wallets
                 if raw_roles.get(wallet) in {"watcher", "sensor", "roster"}}
        raw_clusters = (
            features.get("quorum_clusters")
            if isinstance(features.get("quorum_clusters"), dict) else {})
        clusters_by_wallet = {
            wallet: raw_clusters[wallet] for wallet in wallets
            if isinstance(raw_clusters.get(wallet), str)
            and raw_clusters.get(wallet)
        }
        clusters = tuple(sorted(set(clusters_by_wallet.values())))
        raw_count = features.get("independent_count")
        independent = None
        if isinstance(raw_count, int) and not isinstance(raw_count, bool):
            independent = raw_count if raw_count >= 0 else None
        roles_verified = len(roles) == len(wallets)
        clusters_verified = len(clusters_by_wallet) == len(wallets)
        nonroster = (roles_verified
                     and all(role in {"watcher", "sensor"}
                             for role in roles.values()))
        count_consistent = (
            independent is not None
            and clusters_verified
            and independent == len(clusters)
            and independent <= len(wallets)
        )
        minimum = independent if count_consistent else 0
        return Attribution(
            wallets=wallets,
            roles=roles,
            cluster_ids=clusters,
            independent_count=independent,
            minimum_independent_count=minimum,
            threshold_verified=count_consistent and independent >= 2,
            nonroster_verified=nonroster,
            roles_verified=roles_verified,
            clusters_verified=clusters_verified,
            source="frozen-mark",
        )

    t0 = _finite(mark.get("t0"))
    window = _finite(window_s)
    mint = mark.get("mint")
    if t0 is None or window is None or window < 0 or not isinstance(mint, str):
        reconstructed = ()
    else:
        rows = connection.execute(
            """select distinct wallet from events
               where mint = ? and side = 'BUY'
                 and wallet is not null and wallet != ''
                 and t >= ? and t <= ?
               order by wallet""",
            (mint, t0 - window, t0),
        ).fetchall()
        reconstructed = tuple(str(row[0]) for row in rows)
    return Attribution(
        wallets=reconstructed,
        roles={},
        cluster_ids=(),
        independent_count=None,
        minimum_independent_count=2,
        threshold_verified=True,
        nonroster_verified=True,
        roles_verified=False,
        clusters_verified=False,
        source="reconstructed-events",
    )


def _status(row: AnalysisRow) -> str:
    outcomes = row.mark.get("outcomes")
    p60 = outcomes.get("p60") if isinstance(outcomes, dict) else None
    if not isinstance(p60, dict):
        return "unknown"
    status = p60.get("status")
    return status if status in RESOLVED | UNRESOLVED else "unknown"


def _return(row: AnalysisRow, cost: float) -> tuple[float | None, bool]:
    status = _status(row)
    if status not in RESOLVED:
        return None, False
    meta = row.mark["outcomes"]["p60"]
    entry = _finite(meta.get("entry_price")) or _finite(row.mark.get("p0"))
    if entry is None or entry <= 0:
        return None, False
    if status == "dead":
        gross = 0.0
    else:
        price = _finite(row.mark.get("p60"))
        if price is None or price < 0:
            return None, False
        gross = price / entry
    if gross > MAX_GROSS:
        return None, True
    return round(min(3.0, max(-1.0, gross - 1.0 - cost)), 12), False


def _metrics(returns: list[float]) -> dict:
    if not returns:
        return {"mean": None, "median": None, "win_rate": None,
                "compounded_return": None, "max_drawdown": None}
    equity = peak = 1.0
    max_drawdown = 0.0
    for value in returns:
        equity *= 1.0 + value
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
    return {
        "mean": sum(returns) / len(returns),
        "median": statistics.median(returns),
        "win_rate": sum(value > 0 for value in returns) / len(returns),
        "compounded_return": equity - 1.0,
        "max_drawdown": max_drawdown,
    }


def _time_folds(rows: list[AnalysisRow], folds: int, gap_s: float,
                cost: float) -> list[dict]:
    if not rows:
        return []
    count = max(1, int(folds))
    start = float(rows[0].mark["t0"])
    end = float(rows[-1].mark["t0"])
    width = (end - start) / count if count else 0.0
    out = []
    for index in range(count):
        left = start + width * index
        right = end if index == count - 1 else start + width * (index + 1)
        members = []
        for row in rows:
            timestamp = float(row.mark["t0"])
            inside = (left <= timestamp <= right if index == count - 1
                      else left <= timestamp < right)
            if not inside:
                continue
            if index > 0 and timestamp < left + gap_s:
                continue
            members.append(row)
        fold_returns = []
        corrupt = 0
        unresolved = {"unknown": 0, "pending": 0}
        for row in members:
            status = _status(row)
            value, bad = _return(row, cost)
            corrupt += bad
            if status in UNRESOLVED:
                unresolved[status] += 1
            elif value is not None:
                fold_returns.append(value)
        out.append({
            "index": index + 1,
            "left_t": left,
            "right_t": right,
            "includes_right_boundary": index == count - 1,
            "purge_after_left_s": gap_s if index > 0 else 0.0,
            "n_resolved": len(fold_returns),
            "n_unknown": unresolved["unknown"],
            "n_pending": unresolved["pending"],
            "n_corrupt_excluded": corrupt,
            **_metrics(fold_returns),
        })
    return out


def _concentrations(
    rows_and_returns: list[tuple[AnalysisRow, float]],
) -> tuple[float | None, float | None]:
    day_profit: dict[str, float] = defaultdict(float)
    wallet_profit: dict[str, float] = defaultdict(float)
    total = 0.0
    for row, value in rows_and_returns:
        if value <= 0:
            continue
        total += value
        timestamp = float(row.mark["t0"])
        day = datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()
        day_profit[day] += value
        wallets = tuple(sorted(set(row.attribution.wallets)))
        if wallets:
            share = value / len(wallets)
            for wallet in wallets:
                wallet_profit[wallet] += share
    if total <= 0:
        return None, None
    day_share = max(day_profit.values(), default=0.0) / total
    wallet_share = max(wallet_profit.values(), default=0.0) / total
    return day_share, wallet_share


def _append_once(values: list[str], value: str) -> None:
    if value not in values:
        values.append(value)


def evaluate_rule(
    rows: Iterable[AnalysisRow], predicate: Callable[[AnalysisRow], bool],
    cost: float = 0.03, folds: int = 5, gap_s: float = 14400,
    require_exact_attribution: bool = False,
) -> dict:
    """Evaluate one fixed rule without searching or tuning its thresholds."""
    selected = sorted((row for row in rows if predicate(row)),
                      key=lambda row: float(row.mark["t0"]))
    returns: list[float] = []
    resolved_rows: list[tuple[AnalysisRow, float]] = []
    unresolved = {"unknown": 0, "pending": 0}
    corrupt = 0
    by_mint: dict[str, list[float]] = defaultdict(list)
    for row in selected:
        status = _status(row)
        value, bad = _return(row, cost)
        if bad:
            corrupt += 1
            continue
        if status in UNRESOLVED or value is None:
            unresolved[status if status in UNRESOLVED else "unknown"] += 1
            continue
        returns.append(value)
        resolved_rows.append((row, value))
        by_mint[str(row.mark.get("mint") or "")].append(value)

    metrics = _metrics(returns)
    mint_means = [sum(values) / len(values) for values in by_mint.values()]
    mint_mean = (sum(mint_means) / len(mint_means)
                 if mint_means else None)
    fold_rows = _time_folds(selected, folds, float(gap_s), float(cost))
    day_share, wallet_share = _concentrations(resolved_rows)
    reconstructed = any(row.attribution.source == "reconstructed-events"
                        for row in selected)
    exact_missing = any(
        not row.attribution.roles_verified
        or not row.attribution.clusters_verified
        for row in selected)
    threshold_missing = any(not _threshold_authorized(row)
                            for row in selected)

    n_resolved = len(returns)
    n_unknown = unresolved["unknown"] + unresolved["pending"]
    denominator = n_resolved + n_unknown
    if denominator:
        resolved_sum = sum(returns)
        lower = (resolved_sum - n_unknown) / denominator
        upper = (resolved_sum + 3.0 * n_unknown) / denominator
    else:
        lower = upper = None

    failures: list[str] = []
    if any(fold["n_resolved"] and fold["mean"] < 0
           for fold in fold_rows[1:]):
        _append_once(failures, "negative-recent-fold")
    if wallet_share is not None and wallet_share > CONCENTRATION_MAX:
        _append_once(failures, "wallet-profit-concentration")
    if day_share is not None and day_share > CONCENTRATION_MAX:
        _append_once(failures, "day-profit-concentration")
    if reconstructed:
        _append_once(failures, "unverified-wallet-profit-concentration")
    if require_exact_attribution and exact_missing:
        _append_once(failures, "unverified-historical-attribution")
    if threshold_missing:
        _append_once(failures, "unverified-threshold-attribution")
    if lower is not None and lower <= 0 < upper:
        _append_once(failures, "unknown-coverage-reverses-sign")
    if n_resolved < MIN_RESOLVED:
        _append_once(failures, "resolved-sample-below-300")
    if (metrics["mean"] is not None and metrics["mean"] > 0
            and mint_mean is not None and mint_mean <= 0):
        _append_once(failures, "duplicate-mint-dependence")
    if metrics["mean"] is None or metrics["mean"] <= 0:
        _append_once(failures, "nonpositive-resolved-mean")

    return {
        "n_selected": len(selected),
        "n_resolved": n_resolved,
        "n_unknown": unresolved["unknown"],
        "n_pending": unresolved["pending"],
        "n_corrupt_excluded": corrupt,
        "returns": returns,
        **metrics,
        "folds": fold_rows,
        "unique_mints": len(by_mint),
        "mint_clustered_mean": mint_mean,
        "day_profit_concentration": day_share,
        "wallet_profit_concentration": wallet_share,
        "wallet_concentration_authority": (
            "descriptive" if reconstructed else "verified"),
        "unknown_sensitivity": {"lower_mean": lower, "upper_mean": upper},
        "failures": failures,
        "passed": bool(metrics["mean"] is not None
                       and metrics["mean"] > 0 and not failures),
    }


def cohort_breakdown(rows: Iterable[AnalysisRow]) -> dict[str, dict]:
    """Descriptive wallet and wallet-pair results for cohorts with n >= 30."""
    buckets: dict[str, list[float]] = defaultdict(list)
    for row in sorted(rows, key=lambda item: float(item.mark["t0"])):
        value, corrupt = _return(row, 0.03)
        if corrupt or value is None:
            continue
        wallets = tuple(sorted(set(row.attribution.wallets)))
        for wallet in wallets:
            buckets[f"wallet:{wallet}"].append(value)
        for first, second in itertools.combinations(wallets, 2):
            buckets[f"pair:{first}+{second}"].append(value)
    result = {}
    for name, values in sorted(buckets.items()):
        if len(values) < 30:
            continue
        metrics = _metrics(values)
        result[name] = {
            "n": len(values),
            "win_rate": metrics["win_rate"],
            "median": metrics["median"],
            "capped_mean": metrics["mean"],
            "max_drawdown": metrics["max_drawdown"],
            "authority": "descriptive",
        }
    return result


def _load_analysis(path: Path, connection: sqlite3.Connection) -> list[AnalysisRow]:
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            mark = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(mark, dict):
            continue
        if _finite(mark.get("t0")) is None or not isinstance(mark.get("mint"), str):
            continue
        rows.append(AnalysisRow(mark=mark,
                                attribution=associate_wallets(mark, connection)))
    return rows


def _fmt(value, digits: int = 4) -> str:
    return "unavailable" if value is None else f"{value:.{digits}f}"


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def render_markdown(source: Path, source_sha256: str,
                    rows: list[AnalysisRow], results: dict[str, dict],
                    cohorts: dict[str, dict]) -> str:
    lines = [
        "# Watcher Ledger Walk-Forward Verdict",
        "",
        "## Source",
        "",
        f"- Derived ledger: `{source}`",
        f"- SHA-256: `{source_sha256}`",
        f"- Derived rows loaded: **{len(rows)}**",
        "- Rule thresholds were fixed before evaluation; no threshold search was run.",
        "- Reconstructed historical wallets are descriptive only. They cannot manufacture PASS.",
        "",
        "## Rule Verdicts",
        "",
    ]
    for name, result in results.items():
        evidence_blocked = any(failure in result["failures"] for failure in (
            "resolved-sample-below-300",
            "unverified-wallet-profit-concentration",
            "unverified-historical-attribution",
            "unknown-coverage-reverses-sign",
        ))
        verdict = "PASS" if result["passed"] else (
            "UNJUDGEABLE" if evidence_blocked else "FAIL")
        lines += [
            f"### {name}: {verdict}",
            "",
            (f"Coverage: selected {result['n_selected']}, resolved "
             f"{result['n_resolved']}, unknown {result['n_unknown']}, "
             f"pending {result['n_pending']}, corrupt excluded "
             f"{result['n_corrupt_excluded']}.") ,
            (f"Return: mean {_fmt(result['mean'])}, median "
             f"{_fmt(result['median'])}, win rate {_fmt(result['win_rate'])}, "
             f"compounded {_fmt(result['compounded_return'])}, maximum "
             f"drawdown {_fmt(result['max_drawdown'])}."),
            (f"Concentration: wallet "
             f"{_fmt(result['wallet_profit_concentration'])} "
             f"({result['wallet_concentration_authority']}), day "
             f"{_fmt(result['day_profit_concentration'])}."),
            (f"Mint sensitivity: {result['unique_mints']} unique mints, "
             f"clustered mean {_fmt(result['mint_clustered_mean'])}."),
            ("Unknown sensitivity: ["
             f"{_fmt(result['unknown_sensitivity']['lower_mean'])}, "
             f"{_fmt(result['unknown_sensitivity']['upper_mean'])}]."),
            "Failures: " + (", ".join(result["failures"])
                              if result["failures"] else "none"),
            "",
            "| Fold | UTC period | Purge | Resolved | Unknown | Mean | Median | Win rate | Compound |",
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for fold in result["folds"]:
            closing = "]" if fold["includes_right_boundary"] else ")"
            period = f"[{_iso(fold['left_t'])}, {_iso(fold['right_t'])}{closing}"
            lines.append(
                f"| {fold['index']} | {period} | "
                f"{fold['purge_after_left_s'] / 3600:g}h | "
                f"{fold['n_resolved']} | "
                f"{fold['n_unknown'] + fold['n_pending']} | "
                f"{_fmt(fold['mean'])} | {_fmt(fold['median'])} | "
                f"{_fmt(fold['win_rate'])} | "
                f"{_fmt(fold['compounded_return'])} |"
            )
        lines.append("")

    lines += ["## Descriptive Cohorts", ""]
    if not cohorts:
        lines.append("No wallet or wallet-pair cohort has 30 resolved observations.")
    else:
        lines += [
            "These cohorts are descriptive and never authorize trading.",
            "",
            "| Cohort | n | Win rate | Median | Capped mean | Max drawdown |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for name, row in cohorts.items():
            lines.append(
                f"| {name} | {row['n']} | {_fmt(row['win_rate'])} | "
                f"{_fmt(row['median'])} | {_fmt(row['capped_mean'])} | "
                f"{_fmt(row['max_drawdown'])} |"
            )
    lines += [
        "",
        "## What Remains Unjudgeable",
        "",
        "Historical database reconstruction cannot prove exact mark-time wallet roles, funding-cluster membership, or the complete contributing wallet set across restarts. Rules remain unauthorized until frozen mark-time evidence and the required resolved sample cover their selected cohort.",
        "",
    ]
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evaluate fixed watcher rules on the corrected ledger.")
    parser.add_argument("--marks", type=Path, required=True)
    parser.add_argument("--events-db", type=Path, required=True)
    parser.add_argument("--cost", type=float, default=0.03)
    parser.add_argument("--folds", type=int, default=5)
    parser.add_argument("--gap-h", type=float, default=4.0)
    parser.add_argument("--md", type=Path, required=True)
    return parser


def _paths_alias(left: Path, right: Path) -> bool:
    if left.expanduser().resolve(strict=False) == right.expanduser().resolve(
            strict=False):
        return True
    try:
        return left.samefile(right)
    except FileNotFoundError:
        return False


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for source in (args.marks, args.events_db):
        if _paths_alias(args.md, source):
            raise ValueError("--md must not alias --marks or --events-db")
    source_bytes = args.marks.read_bytes()
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    uri = f"file:{args.events_db.resolve()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        rows = _load_analysis(args.marks, connection)
    finally:
        connection.close()
    results = {
        name: evaluate_rule(
            rows, predicate, cost=args.cost, folds=args.folds,
            gap_s=args.gap_h * 3600,
            require_exact_attribution=RULE_REQUIRES_EXACT_ATTRIBUTION[name],
        )
        for name, predicate in RULES.items()
    }
    markdown = render_markdown(
        args.marks, source_sha, rows, results, cohort_breakdown(rows))
    args.md.parent.mkdir(parents=True, exist_ok=True)
    args.md.write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
