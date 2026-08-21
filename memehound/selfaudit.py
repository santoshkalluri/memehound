"""Nightly self-audit — check our own numbers against reality we do not control.

WHY THIS EXISTS. Two bugs survived for weeks in 2026 and both were found the
same way, by hand, late:

  * the month-long pricing bug (research/audit-2026-08-03/pricing-truth-
    verification.md) — entries booked a stale aggregator print while the
    routed Jupiter price was fetched and discarded. It was exposed by ONE
    comparison: our booked entry price against the leader's actual on-chain
    fill for the same mint seconds earlier. Median gap: copy -6.6%,
    convergence -11.8%. The bug destroyed its own audit trail for a month.
  * the bag-staleness bug (CHANGELOG 2026-08-05) — 56% of bag value rested on
    prints older than six hours because Jupiter's batch price endpoint does
    not index micro-caps. AFAO was shown at $77.44 and was actually worth
    $0.10. It was exposed by ONE comparison: our stored mark against a fresh
    independent quote.

Every bug found that week was found by comparing OUR number to an INDEPENDENT
source. This module automates that method and runs it every night.

RULES THIS MODULE OBEYS.

  * READ-ONLY. It opens the events DB with mode=ro + query_only, never writes
    to any store the trader owns, and only ever creates files under
    data/self-audit/. It changes nothing; it only reports.
  * Every check names the source it compares against, states its own SAMPLE
    and its own TOLERANCE, and prints the number and the evidence behind any
    alarm. A check that cannot get a sample says so and does not alarm — a
    silent pass and an unmeasured pass must never look the same.
  * Only ledger generations with a NUMERIC suffix are summed. The `data/`
    directory holds trap files (`ledger.jsonl.pre-wynn-remove-*` alone holds
    +$23,388 of closes that no production reader counts). Every production
    reader applies `suffix.isdigit()`; so does this one, and it reports the
    excluded files by name so the trap stays visible.

Run:  python -m memehound.selfaudit --data data
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from datetime import date, datetime

from . import eras

OUT_DIR = "self-audit"
LATEST = "latest.json"

# --------------------------------------------------------------------------
# Tolerances. Every one of these is printed in the report next to its result,
# so a reader never has to open this file to know what "ok" meant.
# --------------------------------------------------------------------------

# 1. ENTRY PRICE TRUTH
ENTRY_SAMPLE_DAYS = 7.0
# how far back a leader's chain fill may sit before our open and still count
# as "the fill we were copying". 180s for copy (the research window), 120s for
# convergence (anchor = last tracked-wallet fill before the open).
ENTRY_COPY_WINDOW_S = 180.0
ENTRY_CONV_WINDOW_S = 120.0
ENTRY_AFTER_S = 5.0
ENTRY_GAP_TOL_PCT = 3.0
ENTRY_MIN_N = 20

# 2. MARK TRUTH
MARK_GAP_TOL_PCT = 10.0
MARK_MIN_N = 5
# A pool this thin makes a mark SUSPECT and earns it a route probe. It does
# NOT convict it: a pump.fun curve-phase pair reads $0 liquidity from pair
# sources because no pool reserve exists yet, and that zero is UNKNOWN, not
# thin (audit.radar_gate says so in as many words). Measured 2026-08-05: a
# literal liquidity-floor rule flagged 48 of 74 live holdings, nearly all of
# them perfectly routable. The router decides; the pool reading only nominates.
GHOST_LIQ_FLOOR_USD = 250.0
# A mark is ghost-backed when the router will actually hand us less than this
# share of it. AFAO: shown at $77.44, routable $0.10.
GHOST_ROUTE_SHORTFALL = 0.5
GHOST_VALUE_TOL_USD = 25.0
# Route quotes are per-mint where prices are batched. The nightly audit quotes
# every meaningful holding at its exact full size; only sub-$1 bag dust is
# excluded from the network sample and is counted explicitly in coverage.
#
# MEASURED 2026-08-05: an unpaced pass fired ~200 quotes at the keyless
# lite-api and earned a 429 for the control quote, so the run could not tell
# "no route" from "we are rate-limited" and honestly convicted nothing. The
# free tier is about a request a second and the live bot is spending from the
# same bucket (bag probes, 25 per 10 minutes), so the nightly paces itself.
PROBE_PACE_S = 1.0
CONTROL_RETRIES = 3
CONTROL_BACKOFF_S = 5.0
# "above-threshold bag": worth spending a quote on. 258 live bags are mostly
# dust. This rations the NETWORK sample only — checks that weigh the book by
# value see every bag.
BAG_MIN_VALUE_USD = 1.0

# 3. LEDGER RECOMPUTE
LEDGER_TOL_USD = 0.01
# journal() writes pnl_usd=round(realized, 2) while the RAM accumulator adds
# the unrounded value, so the accumulator drifts up to half a cent per close.
# That drift is known and harmless; anything beyond it is not.
LEDGER_ROUND_BUDGET_USD = 0.005

# 4. COUNTER TRUTH
# graded.json is a bounded pool (5,000) that evicts, so a few roster wallets
# legitimately age out of it. A large share missing means the roster was built
# from something other than the graded pool.
ROSTER_UNGRADED_TOL = 0.25

# 5. STALENESS
STALE_AGE_S = 6 * 3600.0
STALE_VALUE_SHARE_TOL = 0.10

# 6. EXPERIMENT INTEGRITY
ARM_MIN_N = 20
ARM_MIN_SHARE = 0.35
STAMP_SILENT_S = 24 * 3600.0
VERDICT_OVERDUE_S = 24 * 3600.0

# 7. FEE SIMULATION HEALTH
# The unsigned-build probe failed on 28 of 28 live attempts and nothing said
# so: Jupiter answers a failed build with HTTP 200 and the reason in the
# body, so the usage meter counted every one as "ok". The meter can now say
# "error" (jupiter_meter.OUTCOMES) — this check is what READS it. A failure
# written to a JSON file nobody opens is still a silent failure.
FEE_SIM_MIN_SAMPLE = 5
FEE_SIM_ERROR_SHARE = 0.5
JUPITER_METER_FILE = "jupiter-spent-v2.json"


# --------------------------------------------------------------------------
# result type
# --------------------------------------------------------------------------

@dataclass
class Check:
    """One comparison of our claim against an outside source.

    `alarm` is the only field the morning brief reads. `ok` is False for a
    check that could not run at all (no sample, no DB) — that is NOT an alarm,
    but it must never read as a pass.
    """
    name: str
    title: str
    claim: str
    source: str
    ok: bool = True
    alarm: bool = False
    sample: str = ""
    tolerance: str = ""
    result: str = ""
    alarm_text: str = ""
    evidence: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"name": self.name, "title": self.title, "claim": self.claim,
                "source": self.source, "ok": self.ok, "alarm": self.alarm,
                "sample": self.sample, "tolerance": self.tolerance,
                "result": self.result, "alarm_text": self.alarm_text,
                "evidence": list(self.evidence), "detail": self.detail}


# --------------------------------------------------------------------------
# loading (read-only, fail-soft — a missing store degrades one check, never
# the whole run)
# --------------------------------------------------------------------------

def _read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def load_state(data_dir: str) -> dict:
    return _read_json(os.path.join(data_dir, "trader_state.json"), {}) or {}


def ledger_rows(data_dir: str) -> list[dict]:
    """Every row of every SUMMABLE ledger generation (numeric suffixes only).

    Mirrors eras.ledger_paths / trader._ledger_paths deliberately: a `.bak`,
    `.old` or `.pre-*` generation must never be summed.
    """
    out: list[dict] = []
    for path in eras.ledger_paths(data_dir):
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(row, dict):
                        out.append(row)
        except OSError:
            continue
    out.sort(key=lambda r: float(r.get("t") or 0.0))
    return out


def excluded_ledger_files(data_dir: str) -> list[dict]:
    """Ledger generations deliberately NOT summed, with what they hold.

    Reported (never alarmed) so the $23k trap file stays visible instead of
    being rediscovered by the next person with a calculator.
    """
    keep = set(eras.ledger_paths(data_dir))
    prefix = "ledger.jsonl."
    out = []
    try:
        names = sorted(os.listdir(data_dir))
    except OSError:
        return out
    for name in names:
        if not name.startswith(prefix):
            continue
        path = os.path.join(data_dir, name)
        if path in keep:
            continue
        closes = 0
        pnl = 0.0
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if '"close"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if row.get("kind") != "close":
                        continue
                    try:
                        pnl += float(row.get("pnl_usd"))
                    except (TypeError, ValueError):
                        continue
                    closes += 1
        except OSError:
            continue
        out.append({"file": name, "closes": closes, "pnl_usd": round(pnl, 2)})
    return out


def open_events_db(data_dir: str, db_file: str = "memehound.db"):
    """Read-only handle on the events DB, or None. Never opens read-write."""
    path = os.path.join(data_dir, db_file)
    if not os.path.exists(path):
        return None
    try:
        con = sqlite3.connect("file:" + os.path.abspath(path) + "?mode=ro",
                              uri=True, timeout=10.0)
        con.execute("pragma query_only = on")
        return con
    except sqlite3.Error:
        return None


def _median(values) -> float:
    return statistics.median(values) if values else 0.0


def _pct(a: float, b: float) -> float:
    """(a - b) / b as a percentage. b must be non-zero."""
    return (a - b) / b * 100.0


# --------------------------------------------------------------------------
# 1. ENTRY PRICE TRUTH
# --------------------------------------------------------------------------

def _sol_price_from_open(row: dict) -> float:
    """SOL/USD implied by the open row itself: qty * price / sol.

    Taken from the row rather than from a price feed on purpose — it is the
    exact rate the booking used, so the comparison cannot be blamed on a
    different SOL price. Same derivation the pricing-truth audit used.
    """
    try:
        sol = float(row.get("sol") or 0.0)
        qty = float(row.get("qty") or 0.0)
        price = float(row.get("price") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if sol <= 0 or qty <= 0 or price <= 0:
        return 0.0
    return qty * price / sol


def leader_chain_fill(con, mint: str, at: float, window_s: float,
                      prefix: str | None) -> tuple[float, str] | None:
    """The leader's own on-chain fill price, in SOL per token, plus its sig.

    Independent of anything we compute: it is sol_amount / token_amount off
    the wallet event that carries the transaction signature. For a copy entry
    the wallet must match the leader prefix booked in `reason` (`copy:XXXXXX`)
    — otherwise we would be comparing against a stranger who happened to buy
    the same coin. For convergence there is no single leader, so the anchor is
    the last tracked-wallet fill inside the window, exactly as the audit did.

    Slow-leader wallet rows carry `sol_amount` but no `token_amount`, and
    deduped rows carry neither; both are skipped rather than guessed.
    """
    if con is None:
        return None
    try:
        cur = con.execute(
            "select t, wallet, payload_json from events "
            "where stage='wallet' and action='event' and mint=? "
            "and side='BUY' and t between ? and ? order by t desc limit 60",
            (mint, at - window_s, at + ENTRY_AFTER_S))
    except sqlite3.Error:
        return None
    for _t, wallet, payload in cur:
        if prefix and not str(wallet or "").startswith(prefix):
            continue
        try:
            evidence = (json.loads(payload) or {}).get("evidence") or {}
        except (TypeError, ValueError):
            continue
        sol_amount = evidence.get("sol_amount")
        token_amount = evidence.get("token_amount")
        try:
            sol_amount = float(sol_amount)
            token_amount = float(token_amount)
        except (TypeError, ValueError):
            continue
        if sol_amount <= 0 or token_amount <= 0:
            continue
        return sol_amount / token_amount, str(evidence.get("sig") or "")
    return None


def check_entry_price_truth(rows: list[dict], con, now: float) -> Check:
    """Our booked entry vs the leader's actual on-chain fill, same mint,
    seconds apart. This is the exact comparison that exposed the month-long
    pricing bug; it now runs every night."""
    chk = Check(
        name="entry_price_truth",
        title="Entry price truth",
        claim="the entry price we booked (ledger open rows, era 2)",
        source="the leader's on-chain fill (sol_amount/token_amount off the "
               "wallet event that triggered the copy, events DB)")
    since = now - ENTRY_SAMPLE_DAYS * 86400.0
    opens = [r for r in rows
             if r.get("kind") == "open"
             and int(r.get("pricing_era") or 0) == eras.HONEST_ERA
             and float(r.get("t") or 0.0) >= since
             and (str(r.get("reason") or "").startswith("copy:")
                  or str(r.get("reason") or "") == "convergence")]
    chk.tolerance = (f"median |booked - leader fill| <= "
                     f"{ENTRY_GAP_TOL_PCT:.1f}% (needs n >= {ENTRY_MIN_N})")
    if con is None:
        chk.ok = False
        chk.sample = f"{len(opens)} era-2 copy/convergence opens"
        chk.result = "NOT RUN — no events DB to read leader fills from"
        return chk

    gaps: list[float] = []
    per_lane: dict[str, list[float]] = {"copy": [], "convergence": []}
    worst: list[tuple[float, dict, float, str]] = []
    unmatched = 0
    for row in opens:
        sol_usd = _sol_price_from_open(row)
        booked = float(row.get("price") or 0.0)
        if sol_usd <= 0 or booked <= 0:
            unmatched += 1
            continue
        reason = str(row.get("reason") or "")
        if reason.startswith("copy:"):
            lane, window, prefix = "copy", ENTRY_COPY_WINDOW_S, reason[5:]
        else:
            lane, window, prefix = "convergence", ENTRY_CONV_WINDOW_S, None
        hit = leader_chain_fill(con, str(row.get("mint") or ""),
                                float(row.get("t") or 0.0), window, prefix)
        if hit is None:
            unmatched += 1
            continue
        fill_usd = hit[0] * sol_usd
        if fill_usd <= 0:
            unmatched += 1
            continue
        gap = _pct(booked, fill_usd)
        gaps.append(gap)
        per_lane[lane].append(gap)
        worst.append((abs(gap), row, gap, hit[1]))

    chk.sample = (f"n={len(gaps)} matched of {len(opens)} era-2 "
                  f"copy/convergence opens in the last "
                  f"{ENTRY_SAMPLE_DAYS:.0f}d ({unmatched} had no leader fill "
                  f"on record)")
    chk.detail = {
        "opens_sampled": len(opens), "matched": len(gaps),
        "unmatched": unmatched,
        "median_gap_pct": round(_median(gaps), 3) if gaps else None,
        "by_lane": {k: {"n": len(v),
                        "median_gap_pct": round(_median(v), 3) if v else None}
                    for k, v in per_lane.items()},
    }
    if len(gaps) < ENTRY_MIN_N:
        chk.ok = False
        chk.result = (f"NOT RUN — only {len(gaps)} matched entries, "
                      f"below the n >= {ENTRY_MIN_N} floor")
        return chk

    median = _median(gaps)
    lane_txt = " · ".join(
        f"{k} n={len(v)} median {_median(v):+.2f}%"
        for k, v in per_lane.items() if v)
    chk.result = f"median gap {median:+.2f}% ({lane_txt})"
    if abs(median) > ENTRY_GAP_TOL_PCT:
        chk.alarm = True
        chk.alarm_text = f"entry gap {median:+.1f}% (n={len(gaps)})"
        # sort on the magnitude alone: equal gaps would otherwise fall through
        # to comparing the row dicts, which raises
        worst.sort(key=lambda item: item[0], reverse=True)
        for _a, row, gap, sig in worst[:5]:
            chk.evidence.append(
                f"{row.get('symbol')} {row.get('mint')} booked "
                f"${float(row.get('price') or 0):.10g} vs leader fill "
                f"{gap:+.1f}% away, {row.get('reason')}, "
                f"leader tx {sig[:16] or 'n/a'}")
    return chk


# --------------------------------------------------------------------------
# 2. MARK TRUTH
# --------------------------------------------------------------------------

def _token_decimals(value) -> int:
    if value is None:
        return -1
    if isinstance(value, bool):
        return -1
    try:
        numeric = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return -1
    if (not numeric.is_finite() or
            numeric != numeric.to_integral_value() or
            not 0 <= numeric <= 18):
        return -1
    return int(numeric)


def _holding_id(holding: dict) -> str:
    return str(holding.get("holding_id") or
               f"{holding.get('kind')}:{holding.get('mint')}")


def marked_holdings(state: dict, now: float,
                    min_bag_value_usd: float = 0.0) -> list[dict]:
    """Every holding the book carries: open positions and micro bags.

    A position's mark is path[-1] (there is no last_px on a position); a bag's
    is last_px/last_px_t. Both carry their own age, which is what check 5
    weighs.

    A holding with NO mark at all keeps its cost basis as its value and an
    age of None. Valuing it at zero would quietly delete it from every
    denominator — the never-priced holding would vanish from the staleness
    share instead of dominating it, which is backwards: no print is worse
    than an old print, not better.

    `min_bag_value_usd` exists only to ration the network sample in check 2
    (258 live bags are mostly dust and each quote costs a call). Checks that
    weigh the book by value pass 0.0 and see everything.
    """
    out: list[dict] = []
    for mint, pos in (state.get("positions") or {}).items():
        path = pos.get("path") or []
        mark = age = None
        if path and isinstance(path[-1], (list, tuple)) and len(path[-1]) >= 2:
            try:
                age = now - float(path[-1][0])
                mark = float(path[-1][1]) or None
            except (TypeError, ValueError):
                mark = age = None
        try:
            qty = float(pos.get("qty") or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        try:
            basis = float(pos.get("usd_in") or 0.0)
        except (TypeError, ValueError):
            basis = 0.0
        out.append({"holding_id": f"position:{mint}", "mint": mint,
                    "symbol": pos.get("symbol") or "?",
                    "kind": "position", "qty": qty, "mark": mark,
                    "age_s": age,
                    "value_usd": (qty * mark) if mark else basis,
                    "valued_at_cost": mark is None,
                    "decimals": _token_decimals(pos.get("decimals")),
                    "decimals_source": ("state" if pos.get("decimals") is not None
                                        else "unknown")})
    for mint, bag in (state.get("micro_bags") or {}).items():
        try:
            qty = float(bag.get("qty") or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        try:
            mark = float(bag.get("last_px") or 0.0) or None
        except (TypeError, ValueError):
            mark = None
        try:
            stamp = float(bag.get("last_px_t") or 0.0)
        except (TypeError, ValueError):
            stamp = 0.0
        try:
            entry = float(bag.get("entry_price") or 0.0)
        except (TypeError, ValueError):
            entry = 0.0
        value = (qty * mark) if mark else (qty * entry)
        if value < min_bag_value_usd:
            continue
        out.append({"holding_id": f"bag:{mint}", "mint": mint,
                    "symbol": bag.get("symbol") or "?",
                    "kind": "bag", "qty": qty, "mark": mark,
                    "age_s": (now - stamp) if stamp else None,
                    "value_usd": value, "valued_at_cost": mark is None,
                    "decimals": _token_decimals(bag.get("decimals")),
                    "decimals_source": ("state" if bag.get("decimals") is not None
                                        else "unknown"),
                    "route": bag.get("route") or ""})
    return out


def meaningful_holdings(holdings: list[dict], quotes: dict) -> list[dict]:
    """Positions always qualify; bag threshold uses fresh Price V3 if known."""
    out = []
    for holding in holdings:
        if holding.get("kind") == "position":
            out.append(holding)
            continue
        fresh = (quotes or {}).get(holding.get("mint"))
        try:
            displayed = float(fresh) * float(holding.get("qty") or 0.0)
        except (TypeError, ValueError):
            displayed = 0.0
        value = displayed if displayed > 0 else holding.get("value_usd", 0.0)
        if value >= BAG_MIN_VALUE_USD:
            out.append(holding)
    return out


async def resolve_holding_decimals(holdings: list[dict], rpc) -> None:
    """Fill missing token decimals from authoritative parsed mint accounts."""
    unresolved = sorted({h["mint"] for h in holdings
                         if not 0 <= _token_decimals(h.get("decimals")) <= 18})
    if not unresolved or rpc is None:
        return
    params = [[mint, {"encoding": "jsonParsed"}] for mint in unresolved]
    try:
        results = await rpc.batch_call("getAccountInfo", params, chunk_size=20)
    except Exception as exc:                         # pragma: no cover
        print(f"self-audit: mint decimals fetch failed: {exc}", file=sys.stderr)
        return
    from .rpc import parse_mint_account
    resolved = {}
    for mint, result in zip(unresolved, results):
        info = parse_mint_account(result)
        decimals = _token_decimals((info or {}).get("decimals"))
        if 0 <= decimals <= 18:
            resolved[mint] = decimals
    for holding in holdings:
        if holding["mint"] in resolved:
            holding["decimals"] = resolved[holding["mint"]]
            holding["decimals_source"] = "rpc-mint-account"


def suspect_marks(holdings: list[dict], quotes: dict,
                  liquidity: dict) -> list[dict]:
    """Which marks have earned a route probe: no fresh batch price, or a pool
    under the floor / no indexed pool at all.

    Both nominators are known to be wrong on their own, which is exactly why
    neither convicts. Jupiter's batch /price/v3 does not index most micro-caps
    (it returned nothing for all 26 dark bags on 2026-08-05 while the router
    sold every one of them), and DexScreener reads $0 on a curve-phase pair
    that has no pool reserve yet. Suspicion is cheap; the verdict costs a
    quote.
    """
    out = []
    for h in holdings:
        if not h.get("mark"):
            continue
        liq = (liquidity or {}).get(h["mint"])
        if not (quotes or {}).get(h["mint"]):
            out.append(h)
        elif liq is None or liq < GHOST_LIQ_FLOOR_USD:
            out.append(h)
    return out


def check_mark_truth(state: dict, quotes: dict, liquidity: dict, now: float,
                     routed: dict | None = None,
                     jupiter_up: bool = True,
                     quote_observed_at: float | None = None,
                     sol_price: float | None = None,
                     sol_price_at: float | None = None,
                     route_control: dict | None = None) -> Check:
    """Stored/Price-V3 marks versus exact executable value of every holding.

    Price V3 remains visible as the displayed mark, but it is not treated as
    evidence of executable value. Every position and every bag worth at least
    ``BAG_MIN_VALUE_USD`` needs an exact full-quantity token->SOL quote. A
    transport/server/rate-limit failure is UNKNOWN. A provider-classified
    no-route is worth zero only after a SOL->USDC control proves Jupiter route
    reachability. Its numeric output is discarded; USD conversion separately
    uses fresh SOL Price V3.
    """
    chk = Check(
        name="mark_truth",
        title="Mark truth",
        claim="the Price V3 displayed value of every open position and "
              "above-threshold bag",
        source="an exact-size Jupiter token-to-SOL route quote for each "
               "holding, converted with a fresh SOL/USD Price V3 observation")
    chk.tolerance = (
        f"median |stored mark - fresh Price V3| <= {MARK_GAP_TOL_PCT:.0f}% "
        f"(needs n >= {MARK_MIN_N}) · ghost-backed value "
        f"<= ${GHOST_VALUE_TOL_USD:.0f}, where a mark is ghost-backed when "
        f"the exact full-size route hands back less than "
        f"{GHOST_ROUTE_SHORTFALL:.0%} of displayed value (or a control-proven "
        f"no-route). UNKNOWN never means zero · bags under "
        f"${BAG_MIN_VALUE_USD:.2f} are counted but not quoted")
    all_holdings = marked_holdings(state, now)
    if quotes is None:
        holdings = meaningful_holdings(all_holdings, {})
        selected = {_holding_id(h) for h in holdings}
        dust = [h for h in all_holdings if _holding_id(h) not in selected]
        chk.ok = False
        chk.sample = (f"{len(holdings)} meaningful holdings; "
                      f"{len(dust)} sub-${BAG_MIN_VALUE_USD:.2f} dust bags")
        chk.result = "NOT RUN — no fresh quotes fetched"
        return chk
    holdings = meaningful_holdings(all_holdings, quotes)
    selected = {_holding_id(h) for h in holdings}
    dust = [h for h in all_holdings if _holding_id(h) not in selected]

    gaps: list[float] = []
    outliers: list[tuple[float, dict, float, float]] = []
    quoted = 0
    total_value = sum(h["value_usd"] for h in holdings)
    for h in holdings:
        quote = quotes.get(h["mint"])
        if h["mark"] and quote:
            quoted += 1
            gap = _pct(h["mark"], quote)
            gaps.append(gap)
            outliers.append((abs(gap), h, gap, quote))

    suspects = suspect_marks(holdings, quotes, liquidity)
    routed = {} if routed is None else routed
    ghosts: list[dict] = []
    ghost_marked = ghost_routable = 0.0
    route_rows: list[dict] = []
    attempted = decided = unknown = missing = not_attempted = 0
    display_total = 0.0
    executable_total = 0.0
    executable_display_total = 0.0
    for h in holdings:
        fresh = quotes.get(h["mint"])
        display_value = h["qty"] * fresh if fresh else None
        if display_value is not None:
            display_total += display_value

        raw_observation = routed.get(_holding_id(h),
                                     routed.get(h["mint"], ...))
        if raw_observation is ...:
            observation = {"outcome": "missing", "provider_outcome": "missing",
                           "executable_value_usd": None}
            missing += 1
        elif isinstance(raw_observation, dict):
            observation = dict(raw_observation)
            if observation.get("attempted", True):
                attempted += 1
            else:
                not_attempted += 1
        else:
            # Compatibility for saved/manual inputs from the original auditor.
            attempted += 1
            if raw_observation is None:
                control_healthy = bool(
                    (route_control or {}).get("healthy") is True)
                observation = {
                    "outcome": ("no_route" if control_healthy else "unknown"),
                    "provider_outcome": ("no_route" if control_healthy
                                         else "transport"),
                    "executable_value_usd": (0.0 if control_healthy else None),
                }
            else:
                observation = {"outcome": "ok", "provider_outcome": "ok",
                               "executable_value_usd": float(raw_observation)}

        outcome = str(observation.get("outcome") or "unknown")
        executable = observation.get("executable_value_usd")
        observed_decimals = _token_decimals(observation.get("decimals"))
        route_decimals = (observed_decimals if 0 <= observed_decimals <= 18
                          else _token_decimals(h.get("decimals")))
        expected_raw = _raw_token_amount(h["qty"], route_decimals)
        observed_raw = observation.get("amount_raw")
        size_matches = (observed_raw is None or
                        (expected_raw > 0 and observed_raw == expected_raw))
        try:
            executable = float(executable) if executable is not None else None
        except (TypeError, ValueError):
            executable = None
            outcome = "unknown"
        if not size_matches:
            executable = None
            outcome = "unknown"
            observation["provider_outcome"] = "size_mismatch"
        if outcome in {"ok", "no_route"} and executable is not None:
            decided += 1
            executable_total += executable
            if display_value is not None:
                executable_display_total += executable
        elif outcome != "missing":
            unknown += 1

        retention = None
        if display_value and executable is not None:
            retention = executable / display_value * 100.0
        quote_at = observation.get("quoted_at")
        try:
            quote_at = float(quote_at) if quote_at is not None else None
        except (TypeError, ValueError):
            quote_at = None
        route_row = {
            "mint": h["mint"], "symbol": h["symbol"], "kind": h["kind"],
            "qty": h["qty"], "decimals": route_decimals,
            "decimals_source": (observation.get("decimals_source")
                                or h.get("decimals_source") or "unknown"),
            "amount_raw": observation.get("amount_raw"),
            "stored_mark_usd": h.get("mark"),
            "stored_value_usd": h["value_usd"],
            "display_price_usd": fresh,
            "displayed_value_usd": display_value,
            "display_price_observed_at": (quote_observed_at
                                          if fresh is not None else None),
            "display_price_age_s": (max(0.0, now - quote_observed_at)
                                    if (fresh is not None and
                                        quote_observed_at is not None) else None),
            "executable_sol": observation.get("executable_sol"),
            "executable_value_usd": executable,
            "retention_pct": retention,
            "quoted_at": quote_at,
            "quote_age_s": (max(0.0, now - quote_at)
                            if quote_at is not None else None),
            "outcome": outcome,
            "provider_outcome": observation.get("provider_outcome") or outcome,
            "conversion_outcome": observation.get("conversion_outcome"),
            "size_matches": size_matches,
            "status": observation.get("status"),
            "error_code": observation.get("error_code"),
        }
        route_rows.append(route_row)

        comparison_value = (display_value if display_value is not None
                            else h["value_usd"])
        if (comparison_value > 0 and executable is not None
                and (outcome == "no_route"
                     or executable < comparison_value * GHOST_ROUTE_SHORTFALL)):
            liq = (liquidity or {}).get(h["mint"])
            pool = ("no indexed pool" if liq is None else f"pool ${liq:,.2f}")
            why = ("the exact full-size route is a control-proven no-route"
                   if outcome == "no_route" else
                   f"the exact full-size route offers ${executable:.4g}")
            ghosts.append({**h, "displayed_value_usd": display_value,
                           "comparison_value_usd": comparison_value,
                           "routable_usd": executable,
                           "why": f"{why} ({pool})"})
            ghost_marked += comparison_value
            ghost_routable += executable
    shortfall = ghost_marked - ghost_routable
    control_detail = dict(route_control or {})
    try:
        control_at = float(control_detail.get("checked_at"))
    except (TypeError, ValueError):
        control_at = None
    control_detail["age_s"] = (max(0.0, now - control_at)
                               if control_at is not None else None)

    chk.sample = (f"{len(holdings)} meaningful holdings "
                  f"({sum(1 for h in holdings if h['kind'] == 'position')} "
                  f"positions + "
                  f"{sum(1 for h in holdings if h['kind'] == 'bag')} bags "
                  f">= ${BAG_MIN_VALUE_USD:.2f}) stored at ${total_value:,.2f}; "
                  f"{quoted} got a fresh Price V3 display and {attempted} got "
                  f"an exact full-size route; {len(dust)} dust bags excluded")
    chk.detail = {
        "holdings": len(holdings), "quoted": quoted,
        "median_gap_pct": round(_median(gaps), 3) if gaps else None,
        "book_value_usd": round(total_value, 2),
        "displayed_value_usd": round(display_total, 6),
        "executable_value_usd": round(executable_total, 6),
        "executable_displayed_value_usd": round(executable_display_total, 6),
        "display_price_observed_at": quote_observed_at,
        "display_price_age_s": (max(0.0, now - quote_observed_at)
                                if quote_observed_at is not None else None),
        "sol_price_usd": sol_price,
        "sol_price_observed_at": sol_price_at,
        "sol_price_age_s": (max(0.0, now - sol_price_at)
                            if sol_price_at is not None else None),
        "suspect_marks": len(suspects), "unverified": unknown + missing,
        "route_coverage": {"eligible": len(holdings), "attempted": attempted,
                           "decided": decided, "unknown": unknown,
                           "missing": missing, "not_attempted": not_attempted},
        "route_control": control_detail,
        "dust_excluded": {"holdings": len(dust),
                          "stored_value_usd": round(
                              sum(h["value_usd"] for h in dust), 6)},
        "holdings_detail": route_rows,
        "jupiter_up": bool(jupiter_up),
        "ghost_marks": len(ghosts),
        "ghost_marked_usd": round(ghost_marked, 2),
        "ghost_routable_usd": round(ghost_routable, 2),
        "ghost_shortfall_usd": round(shortfall, 2),
        "ghost_share_of_book": (round(ghost_marked / total_value, 4)
                                if total_value > 0 else None),
    }
    bits = []
    if len(gaps) >= MARK_MIN_N:
        median = _median(gaps)
        bits.append(f"median mark gap {median:+.2f}% (n={len(gaps)})")
        if abs(median) > MARK_GAP_TOL_PCT:
            chk.alarm = True
            chk.alarm_text = f"mark gap {median:+.0f}% (n={len(gaps)})"
            outliers.sort(key=lambda item: item[0], reverse=True)
            for _a, h, gap, quote in outliers[:5]:
                chk.evidence.append(
                    f"{h['symbol']} {h['mint']} {h['kind']} marked "
                    f"${h['mark']:.10g} vs fresh ${quote:.10g} ({gap:+.0f}%), "
                    f"${h['value_usd']:,.2f} of book")
    else:
        chk.ok = False
        bits.append(f"mark gap NOT RUN — only {len(gaps)} quotes, "
                    f"below the n >= {MARK_MIN_N} floor")
    bits.append(f"exact route coverage {attempted}/{len(holdings)} "
                f"({decided} decided, {unknown} UNKNOWN, {missing} missing, "
                f"{not_attempted} invalid/not attempted)")
    if not jupiter_up:
        bits.append("Jupiter unreachable; unresolved outcomes remain UNKNOWN")
    bits.append(f"{len(ghosts)} ghost-backed marks: shown at "
                f"${ghost_marked:,.2f}, routable ${ghost_routable:,.2f} "
                f"(${shortfall:,.2f} of the ${total_value:,.2f} book is not "
                f"there)")
    if unknown or missing:
        chk.ok = False
        bits.append(f"{unknown + missing} holding(s) have UNKNOWN executable "
                    "value; none were treated as zero")
    chk.result = " · ".join(bits)
    if shortfall > GHOST_VALUE_TOL_USD:
        chk.alarm = True
        ghost_txt = f"{len(ghosts)} ghost marks ${shortfall:,.0f}"
        chk.alarm_text = (f"{chk.alarm_text} · {ghost_txt}"
                          if chk.alarm_text else ghost_txt)
    ghosts.sort(key=lambda g: -g["value_usd"])
    for g in ghosts[:5]:
        fresh = quotes.get(g["mint"])
        if fresh:
            shown = (f"Price V3 displays ${g['displayed_value_usd']:,.2f} "
                     f"({g['qty']:,.8g} x ${fresh:.10g})")
        else:
            shown = (f"Price V3 display UNKNOWN; stored book shows "
                     f"${g['comparison_value_usd']:,.2f}")
        chk.evidence.append(
            f"{g['symbol']} {g['mint']} {g['kind']} {shown} — {g['why']}")
    return chk


# --------------------------------------------------------------------------
# 3. LEDGER RECOMPUTE
# --------------------------------------------------------------------------

def recompute_pnl(rows: list[dict], now: float) -> dict:
    """Lifetime + today's realized P&L, rebuilt from raw ledger rows.

    Deliberately independent of the trader's accumulators, of eras.py's
    per-file cache and of brief.lane_split: it walks the rows itself. `today`
    is local-midnight, matching brief.py.
    """
    midnight = time.mktime(date.fromtimestamp(now).timetuple())
    era2 = exact = pre = day = 0.0
    era2_n = exact_n = pre_n = day_n = 0
    lanes: dict[str, dict] = {}
    for row in rows:
        if row.get("kind") != "close":
            continue
        try:
            pnl = float(row.get("pnl_usd"))
        except (TypeError, ValueError):
            continue
        try:
            era = int(row.get("pricing_era") or 0)
        except (TypeError, ValueError):
            era = 0
        if era == eras.HONEST_ERA:
            era2 += pnl
            era2_n += 1
        elif era == eras.EXACT_ROUTE_ERA:
            exact += pnl
            exact_n += 1
        else:
            pre += pnl
            pre_n += 1
        stamp = float(row.get("t") or 0.0)
        if stamp >= midnight:
            day += pnl
            day_n += 1
    return {"honest_usd": round(era2 + exact, 2),
            "honest_closes": era2_n + exact_n,
            "era2_usd": round(era2, 2), "era2_closes": era2_n,
            "exact_route_usd": round(exact, 2),
            "exact_route_closes": exact_n,
            "pre_usd": round(pre, 2), "pre_closes": pre_n,
            "lifetime_usd": round(era2 + exact + pre, 2),
            "lifetime_closes": era2_n + exact_n + pre_n,
            "day_usd": round(day, 2), "day_closes": day_n,
            "lanes": lanes}


def recompute_lanes(rows: list[dict], now: float) -> dict:
    """Per-lane lifetime/today P&L, joining each close to the open before it.

    Mirrors what brief.lane_split reports but walks the rows independently:
    a close inherits the lane of the open it retires, and a full close (the
    remaining fraction hitting zero) retires that open.
    """
    midnight = time.mktime(date.fromtimestamp(now).timetuple())
    live: dict[str, list[str]] = {}
    out: dict[str, dict] = {}
    for row in rows:
        kind = row.get("kind")
        mint = row.get("mint")
        if not mint:
            continue
        if kind == "open":
            live.setdefault(mint, []).append(
                str(row.get("reason") or "unknown").split(":")[0])
        elif kind == "close":
            stack = live.get(mint) or []
            lane = stack[-1] if stack else "unknown"
            try:
                pnl = float(row.get("pnl_usd"))
            except (TypeError, ValueError):
                pnl = 0.0
            slot = out.setdefault(lane, {"closes": 0, "pnl_usd": 0.0,
                                         "day_pnl_usd": 0.0})
            slot["closes"] += 1
            slot["pnl_usd"] += pnl
            if float(row.get("t") or 0.0) >= midnight:
                slot["day_pnl_usd"] += pnl
            if float(row.get("fraction") or 1.0) >= 1.0 and stack:
                stack.pop()
    for slot in out.values():
        slot["pnl_usd"] = round(slot["pnl_usd"], 2)
        slot["day_pnl_usd"] = round(slot["day_pnl_usd"], 2)
    return out


def check_ledger_recompute(data_dir: str, rows: list[dict], state: dict,
                           now: float) -> Check:
    """Rebuild the money from raw rows and see whether the surfaces agree.

    Three comparisons, three different failure modes: a stale era cache, a
    drifting lane table, and a broken RAM accumulator.
    """
    chk = Check(
        name="ledger_recompute",
        title="Ledger recompute",
        claim="the P&L the dashboard, the brief and the trader's own "
              "accumulator report",
        source="an independent walk of the raw ledger rows (this module's "
               "own sum, no caches, no accumulators)")
    mine = recompute_pnl(rows, now)
    my_lanes = recompute_lanes(rows, now)
    day_closes = mine["day_closes"]
    day_tol = LEDGER_TOL_USD + LEDGER_ROUND_BUDGET_USD * day_closes
    chk.tolerance = (
        f"era split and lane table must match to ${LEDGER_TOL_USD:.2f} · "
        f"today's accumulator to ${day_tol:.2f} "
        f"(${LEDGER_TOL_USD:.2f} + ${LEDGER_ROUND_BUDGET_USD:.3f} x "
        f"{day_closes} closes: journal() rounds pnl_usd to the cent while the "
        f"accumulator adds the unrounded value)")
    chk.sample = (f"{mine['lifetime_closes']} closes across "
                  f"{len(eras.ledger_paths(data_dir))} summable ledger "
                  f"generations; {day_closes} of them today")

    misses: list[str] = []

    # (a) the era split every screen shows, against a cold recompute.
    shown = eras.realized_split(data_dir) or {}
    for key in ("era2_usd", "exact_route_usd", "pre_usd"):
        theirs = float(shown.get(key) or 0.0)
        gap = theirs - mine[key]
        if abs(gap) > LEDGER_TOL_USD:
            misses.append(f"eras.{key} reports ${theirs:+,.2f}, raw rows say "
                          f"${mine[key]:+,.2f} (${gap:+,.2f})")

    # (b) the lane table the brief prints, against a cold recompute.
    try:
        from . import brief as _brief
        theirs_lanes = _brief.lane_split(os.path.join(data_dir,
                                                      "ledger.jsonl"))
    except Exception:                                # pragma: no cover
        theirs_lanes = None
    lane_gaps = []
    if theirs_lanes is not None:
        for lane in sorted(set(theirs_lanes) | set(my_lanes)):
            theirs = float((theirs_lanes.get(lane) or {}).get("pnl_usd", 0.0))
            ours = float((my_lanes.get(lane) or {}).get("pnl_usd", 0.0))
            if abs(theirs - ours) > LEDGER_TOL_USD:
                lane_gaps.append(f"{lane} brief ${theirs:+,.2f} vs raw "
                                 f"${ours:+,.2f}")
    if lane_gaps:
        misses.append("lane table disagrees: " + " · ".join(lane_gaps[:5]))

    # (c) today's RAM accumulator, against a cold recompute.
    acc_day = state.get("day_realized_usd")
    acc_note = ""
    if acc_day is None:
        acc_note = "no day_realized_usd in trader_state.json"
    elif str(state.get("day") or "") != date.fromtimestamp(now).isoformat():
        acc_note = (f"accumulator belongs to {state.get('day')}, not "
                    f"{date.fromtimestamp(now).isoformat()} — not compared "
                    f"(the daemon rolls it over at local midnight)")
    else:
        gap = float(acc_day) - mine["day_usd"]
        if abs(gap) > day_tol:
            misses.append(f"day_realized_usd reports ${float(acc_day):+,.2f}, "
                          f"raw rows say ${mine['day_usd']:+,.2f} "
                          f"(${gap:+,.2f}, budget ${day_tol:.2f})")

    excluded = excluded_ledger_files(data_dir)
    chk.detail = {"recomputed": mine, "shown_era_split": shown,
                  "lanes": my_lanes, "day_accumulator": acc_day,
                  "day_tolerance_usd": round(day_tol, 4),
                  "excluded_generations": excluded}
    chk.result = (f"lifetime ${mine['lifetime_usd']:+,.2f} "
                  f"(era 2 ${mine['era2_usd']:+,.2f} / exact-route era 3 "
                  f"${mine['exact_route_usd']:+,.2f} / prior "
                  f"${mine['pre_usd']:+,.2f}), today "
                  f"${mine['day_usd']:+,.2f}")
    if acc_note:
        chk.evidence.append(acc_note)
    for item in excluded:
        chk.evidence.append(
            f"not summed by anyone (non-numeric suffix, by design): "
            f"{item['file']} holds {item['closes']} closes worth "
            f"${item['pnl_usd']:+,.2f}")
    if misses:
        chk.alarm = True
        chk.alarm_text = f"P&L mismatch x{len(misses)}"
        chk.evidence = misses + chk.evidence
    return chk


# --------------------------------------------------------------------------
# 4. COUNTER TRUTH
# --------------------------------------------------------------------------

def check_counter_truth(data_dir: str, state: dict, rows: list[dict],
                        cfg=None) -> Check:
    """Every count the dashboard shows, recomputed from its own source.

    The `c 744` bug: the header segment labelled `roster` was fed
    len(tracker.wallets) — roster + the 600-wallet watch tier + sensors +
    slow, about 744 — and the operator read it as a roster of 744 against a
    1,000 cap. The class is a label pointing at the wrong collection, so each
    counter below is checked against something that is NOT its own file.
    """
    chk = Check(
        name="counter_truth",
        title="Counter truth",
        claim="the six counts on the dashboard header and books "
              "(roster, watch tier, sensors, positions, bags, radar)",
        source="each count's own source file, plus a cross-check that does "
               "not come from that file")
    chk.tolerance = (
        f"roster/watch: no duplicate or mislabelled entries, roster within "
        f"its configured cap, <= {ROSTER_UNGRADED_TOL:.0%} of the roster "
        f"missing from the graded pool (graded.json evicts) · sensors: the "
        f"tier count the header renders must equal an independent tier "
        f"recount · positions/bags: every one must reconcile against the "
        f"ledger · radar: the parsed row count must equal the raw row count")

    tracked = _read_json(os.path.join(data_dir, "tracked.json"), {}) or {}
    graded = _read_json(os.path.join(data_dir, "graded.json"), {}) or {}
    sensors = _read_json(os.path.join(data_dir, "sensors.json"), {}) or {}
    watch_blob = _read_json(os.path.join(data_dir, "watch-tier.json"), {}) or {}
    watch = list(watch_blob.get("watch") or [])
    radar_blob = _read_json(os.path.join(data_dir, "radar.json"), {}) or {}
    radar_rows = list(radar_blob.get("rows") or [])
    positions = state.get("positions") or {}
    bags = state.get("micro_bags") or {}

    counters: list[dict] = []
    misses: list[str] = []

    # -- roster ------------------------------------------------------------
    dupes = len(tracked) - len(set(tracked))
    mislabelled = sum(1 for w, r in tracked.items()
                      if isinstance(r, dict) and r.get("wallet")
                      and r["wallet"] != w)
    ungraded = sum(1 for w in tracked if w not in graded)
    cap = 0
    try:
        cap = int(getattr(getattr(cfg, "scout", None), "max_wallets", 0) or 0)
    except (TypeError, ValueError):
        cap = 0
    streamed = len(tracked) + len(watch) + len(sensors)
    counters.append({"counter": "roster", "source": "tracked.json",
                     "count": len(tracked), "cap": cap or None,
                     "everything_streamed": streamed,
                     "ungraded": ungraded})
    if mislabelled:
        misses.append(f"roster: {mislabelled} record(s) whose `wallet` field "
                      f"does not match their key in tracked.json")
    if cap and len(tracked) > cap:
        misses.append(f"roster: {len(tracked)} wallets over the configured "
                      f"cap of {cap}")
    if tracked and ungraded / len(tracked) > ROSTER_UNGRADED_TOL:
        misses.append(f"roster: {ungraded} of {len(tracked)} roster wallets "
                      f"are absent from the graded pool "
                      f"({ungraded / len(tracked):.0%}) — the roster is not "
                      f"being drawn from graded.json")

    # -- watch tier --------------------------------------------------------
    watch_dupes = len(watch) - len(set(watch))
    overlap = len(set(watch) & set(tracked))
    counters.append({"counter": "watch tier",
                     "source": "watch-tier.json['watch']",
                     "count": len(watch), "duplicates": watch_dupes,
                     "overlap_with_roster": overlap})
    if watch_dupes:
        misses.append(f"watch tier: {watch_dupes} duplicate wallet(s) inflate "
                      f"the count of {len(watch)}")
    if overlap:
        misses.append(f"watch tier: {overlap} wallet(s) are counted in BOTH "
                      f"the watch tier and the roster")

    # -- sensors (header tiers come from graded.json, not sensors.json) -----
    header_proven = None
    try:
        from . import traderdb
        header_proven = traderdb.TraderDB(graded).counts().get("proven")
    except Exception:                                # pragma: no cover
        header_proven = None
    mine_proven = _independent_proven(graded)
    counters.append({"counter": "sensors",
                     "source": "graded.json (proven tier)",
                     "count": header_proven, "independent": mine_proven,
                     "sensors_json": len(sensors)})
    if header_proven is None:
        misses.append("sensors: the header's tier count could not be computed")
    elif header_proven != mine_proven:
        misses.append(f"sensors: header renders {header_proven} proven, an "
                      f"independent tier recount says {mine_proven}")

    # -- positions: every one must be explained by the ledger ---------------
    pos_bad, pos_missing = _reconcile_positions(positions, rows)
    counters.append({"counter": "positions", "source": "trader_state.json",
                     "count": len(positions), "no_open_row": len(pos_missing),
                     "ledger_says_sold": len(pos_bad)})
    if pos_missing:
        misses.append(f"positions: {len(pos_missing)} open position(s) have "
                      f"no `open` row in the ledger: "
                      + ", ".join(pos_missing[:3]))
    if pos_bad:
        misses.append(f"positions: {len(pos_bad)} position(s) the ledger says "
                      f"were fully sold are still counted open: "
                      + ", ".join(pos_bad[:3]))

    # -- bags --------------------------------------------------------------
    bag_missing = _reconcile_bags(bags, rows)
    counters.append({"counter": "bags",
                     "source": "trader_state.json['micro_bags']",
                     "count": len(bags), "no_bag_kept_row": len(bag_missing)})
    if bag_missing:
        misses.append(f"bags: {len(bag_missing)} bag(s) have no `bag_kept` "
                      f"row in the ledger: " + ", ".join(bag_missing[:3]))

    # -- radar: the parser must not silently drop rows ----------------------
    parsed = None
    try:
        from .app import load_radar
        parsed = len(load_radar(os.path.join(data_dir, "radar.json"))[0])
    except Exception:                                # pragma: no cover
        parsed = None
    counters.append({"counter": "radar", "source": "radar.json['rows']",
                     "count": len(radar_rows), "parsed": parsed})
    if parsed is not None and parsed != len(radar_rows):
        misses.append(f"radar: the file holds {len(radar_rows)} rows but the "
                      f"reader the viewer uses parses {parsed}")

    chk.sample = " · ".join(
        f"{c['counter']} {c['count']}" for c in counters)
    chk.detail = {"counters": counters}
    chk.result = (f"{len(counters) - len(misses)} of {len(counters)} counters "
                  f"reconcile" if misses else
                  f"all {len(counters)} counters reconcile with their sources")
    if misses:
        chk.alarm = True
        chk.alarm_text = f"{len(misses)} counter mismatch"
        chk.evidence = misses
    chk.evidence.append(
        f"note: the header word `sensors` is fed by graded.json tiers "
        f"({header_proven} proven of {len(graded)} graded), NOT by "
        f"data/sensors.json ({len(sensors)} entries) — two different things "
        f"sharing one word")
    chk.evidence.append(
        f"note: everything streamed (roster {len(tracked)} + watch "
        f"{len(watch)} + sensors {len(sensors)}) = {streamed}; the roster "
        f"count alone is {len(tracked)}. A roster reading near {streamed} is "
        f"the `c 744` bug returning")
    return chk


def _independent_proven(graded: dict) -> int:
    """Proven-tier count, recomputed here rather than asked of TraderDB.

    A longhand copy of the rule TraderDB documents: a wash-farmed wallet
    (>= 4 closes, win rate >= 0.9, median hold under 2 minutes) never tiers;
    otherwise proven means `passed`, or >= 4 closes with win rate >= 0.55 and
    net >= 0.5 SOL. Reading graded.json straight off disk catches the failure
    modes the header cannot see: a stale 60-second tier cache, a TraderDB
    holding a reference to the wrong dict, or a count drawn from a different
    store than the one it names.

    TRIPWIRE: this copy of the rule is deliberate duplication. If the tiering
    rule in traderdb.py is changed on purpose, change it here too — the check
    firing after such a change is the tripwire working, not a false alarm.
    """
    n = 0
    for row in graded.values():
        if not isinstance(row, dict):
            continue
        try:
            closed = int(row.get("closed_trades") or 0)
            rate = float(row.get("win_rate") or 0.0)
            net = float(row.get("net_sol") or 0.0)
            hold = float(row.get("median_hold_min") or 0.0)
        except (TypeError, ValueError):
            continue
        if closed >= 4 and rate >= 0.9 and 0 < hold < 2.0:
            continue                      # wash-farmed bait never tiers
        if row.get("passed") or (closed >= 4 and rate >= 0.55 and net >= 0.5):
            n += 1
    return n


def _reconcile_positions(positions: dict, rows: list[dict]):
    """Which open positions the ledger cannot explain.

    A close's `fraction` applies to what is LEFT, not to the original size
    (0.25 then 0.5 then 0.25 leaves 0.28125, not zero), so the remaining share
    is multiplicative. Summing fractions instead reads three ordinary trims as
    a fully sold position.
    """
    by_mint: dict[str, list[dict]] = {}
    for row in rows:
        mint = row.get("mint")
        if mint and row.get("kind") in ("open", "close"):
            by_mint.setdefault(mint, []).append(row)
    sold: list[str] = []
    missing: list[str] = []
    for mint, pos in positions.items():
        try:
            opened = float(pos.get("opened") or 0.0)
        except (TypeError, ValueError):
            opened = 0.0
        mine = [r for r in by_mint.get(mint, [])
                if float(r.get("t") or 0.0) >= opened - 2.0]
        if not any(r.get("kind") == "open" for r in mine):
            missing.append(f"{pos.get('symbol') or '?'} {mint}")
            continue
        remaining = 1.0
        for row in mine:
            if row.get("kind") != "close":
                continue
            try:
                frac = float(row.get("fraction") or 1.0)
            except (TypeError, ValueError):
                frac = 1.0
            remaining *= max(0.0, 1.0 - frac)
        if remaining <= 1e-9:
            sold.append(f"{pos.get('symbol') or '?'} {mint}")
    return sold, missing


def _reconcile_bags(bags: dict, rows: list[dict]) -> list[str]:
    kept: dict[str, list[float]] = {}
    for row in rows:
        if row.get("kind") == "bag_kept" and row.get("mint"):
            kept.setdefault(row["mint"], []).append(float(row.get("t") or 0.0))
    missing = []
    for mint, bag in bags.items():
        try:
            stamp = float(bag.get("t") or 0.0)
        except (TypeError, ValueError):
            stamp = 0.0
        if not any(abs(k - stamp) <= 5.0 for k in kept.get(mint, [])):
            missing.append(f"{bag.get('symbol') or '?'} {mint}")
    return missing


# --------------------------------------------------------------------------
# 5. STALENESS
# --------------------------------------------------------------------------

def check_staleness(state: dict, now: float) -> Check:
    """How much of the book's value rests on an old print.

    Weighted by value, not by count: 200 stale dust bags matter less than one
    stale $80 bag. The 2026-08-05 bug was exactly this shape — 56% of bag
    value on prints over six hours old, and the top one 21 hours old.
    """
    chk = Check(
        name="staleness",
        title="Mark staleness",
        claim="that the marks behind our book are current",
        source="the age of each stored print (position path[-1], bag "
               "last_px_t) against the wall clock")
    chk.tolerance = (f"at most {STALE_VALUE_SHARE_TOL:.0%} of book value may "
                     f"rest on prints older than {STALE_AGE_S / 3600:.0f}h or "
                     f"on no print at all (every bag counts here, not just "
                     f"the ones worth quoting)")
    holdings = [h for h in marked_holdings(state, now) if h["value_usd"] > 0]
    total = sum(h["value_usd"] for h in holdings)
    chk.sample = (f"{len(holdings)} marked holdings worth ${total:,.2f}")
    if not holdings or total <= 0:
        chk.ok = False
        chk.result = "NOT RUN — nothing marked to weigh"
        return chk

    unknown = [h for h in holdings if h["age_s"] is None]
    aged = [h for h in holdings if h["age_s"] is not None]
    stale = [h for h in aged if h["age_s"] >= STALE_AGE_S]
    stale_value = sum(h["value_usd"] for h in stale)
    unknown_value = sum(h["value_usd"] for h in unknown)
    at_risk = stale_value + unknown_value
    share = at_risk / total
    ages = sorted(h["age_s"] for h in aged)
    p50 = _median(ages) if ages else 0.0
    p90 = ages[min(len(ages) - 1, int(len(ages) * 0.9))] if ages else 0.0
    chk.detail = {
        "book_value_usd": round(total, 2),
        "stale_holdings": len(stale), "stale_value_usd": round(stale_value, 2),
        "unpriced_holdings": len(unknown),
        "unpriced_value_usd": round(unknown_value, 2),
        "stale_share_of_value": round(share, 4),
        "age_p50_h": round(p50 / 3600, 2), "age_p90_h": round(p90 / 3600, 2),
    }
    chk.result = (f"{share:.0%} of ${total:,.2f} rests on prints older than "
                  f"{STALE_AGE_S / 3600:.0f}h or with no print at all "
                  f"(${at_risk:,.2f} across {len(stale) + len(unknown)} "
                  f"holdings); mark age p50 {p50 / 3600:.1f}h, "
                  f"p90 {p90 / 3600:.1f}h")
    if share > STALE_VALUE_SHARE_TOL:
        chk.alarm = True
        chk.alarm_text = f"{share:.0%} of book on stale marks ${at_risk:,.0f}"
        worst = sorted(stale + unknown, key=lambda h: -h["value_usd"])
        for h in worst[:5]:
            age = ("never priced" if h["age_s"] is None
                   else f"{h['age_s'] / 3600:.1f}h old")
            chk.evidence.append(
                f"{h['symbol']} {h['mint']} {h['kind']} shown at "
                f"${h['value_usd']:,.2f} on a mark {age}")
    return chk


# --------------------------------------------------------------------------
# 6. EXPERIMENT INTEGRITY
# --------------------------------------------------------------------------

# name -> (clock file, how its stamps are found)
CLOCK_FILES = {
    "ag-stamps": "ag-stamps-started.json",
    "dev-stamps": "dev-stamps-started.json",
    "x-first": "x-first-started.json",
    "relook-ab": "relook-ab-started.json",
    "whale-ab": "whale-ab-started.json",
}
# experiments that split traffic: (ledger field, the row kind that assigns an
# arm, the two arm values)
ARMED = {
    "relook-ab": ("relook_arm", "open", ("a", "b")),
    "whale-ab": ("whale_arm", "whale_qualify", ("w", "c")),
}
# record-only stamps: the evidence-card key each one writes on an entry
EVIDENCE_STAMPS = {"ag-stamps": "ag", "dev-stamps": "dev",
                   "x-first": "x_first"}


def _clock(data_dir: str, name: str) -> dict:
    blob = _read_json(os.path.join(data_dir, CLOCK_FILES[name]), {}) or {}
    try:
        started = float(blob.get("started_at") or 0.0)
    except (TypeError, ValueError):
        started = 0.0
    try:
        days = float(blob.get("verdict_days") or 7)
    except (TypeError, ValueError):
        days = 7.0
    return {"started_at": started, "verdict_days": days,
            "verdict_date": blob.get("verdict_date")}


def _verdict_epoch(clock: dict) -> float:
    if clock.get("verdict_date"):
        try:
            return time.mktime(datetime.strptime(
                str(clock["verdict_date"]), "%Y-%m-%d").timetuple())
        except ValueError:
            pass
    if not clock["started_at"]:
        return 0.0
    return clock["started_at"] + clock["verdict_days"] * 86400.0


def check_experiment_integrity(data_dir: str, rows: list[dict], state: dict,
                               now: float) -> Check:
    """Is each running experiment actually running?

    Three ways a fortnight gets wasted: the clock runs past its verdict and
    nobody looks; the arms drift so far apart the comparison is worthless; or
    the stamps never land at all and the experiment has been measuring
    nothing. A silent experiment looks exactly like a healthy one from
    outside, which is why this check exists.
    """
    chk = Check(
        name="experiment_integrity",
        title="Experiment integrity",
        claim="that every running experiment is collecting what it claims",
        source="each experiment's own clock file and the rows its stamps "
               "actually land in")
    chk.tolerance = (
        f"a started experiment must have landed a stamp within "
        f"{STAMP_SILENT_S / 3600:.0f}h · an A/B with n >= {ARM_MIN_N} "
        f"assignments must give each arm at least {ARM_MIN_SHARE:.0%} · a "
        f"verdict may not be more than {VERDICT_OVERDUE_S / 3600:.0f}h overdue")

    report: list[dict] = []
    misses: list[str] = []

    # last time each armed experiment stamped a row
    last_seen: dict[str, float] = {}
    arm_counts: dict[str, dict] = {}
    for row in rows:
        for name, (fieldname, kind, arms) in ARMED.items():
            value = str(row.get(fieldname) or "")
            if not value:
                continue
            stamp = float(row.get("t") or 0.0)
            last_seen[name] = max(last_seen.get(name, 0.0), stamp)
            if row.get("kind") == kind and value in arms:
                arm_counts.setdefault(name, {a: 0 for a in arms})
                arm_counts[name][value] += 1

    # Last time each record-only stamp landed on an entry.
    #
    # BOTH books, not just the open one. Looking only at open positions read
    # x-first as "never landed" on 2026-08-05 when it had in fact stamped two
    # entries four hours earlier — both had since closed. Absence in the place
    # you happened to look is not absence.
    entries = list((state.get("positions") or {}).values())
    entries += list(state.get("closed") or [])
    for name, key in EVIDENCE_STAMPS.items():
        newest = 0.0
        landed = 0
        for pos in entries:
            evidence = (pos or {}).get("evidence") or {}
            if evidence.get(key) in (None, {}, "", []):
                continue
            landed += 1
            try:
                newest = max(newest, float(pos.get("opened") or 0.0))
            except (TypeError, ValueError):
                pass
        if newest:
            last_seen[name] = newest
        report.append({"experiment": name, "stamped_entries": landed,
                       "entries_inspected": len(entries)})

    # rulings recorded in the experiment registry's persisted ledger
    # (data/experiments-registry.json): a ruled experiment is finished,
    # not overdue
    try:
        from . import experiments
        ruled = set(experiments.recorded_verdicts(data_dir))
    except Exception:
        ruled = set()            # a registry defect must not kill this check

    for name in CLOCK_FILES:
        clock = _clock(data_dir, name)
        entry = next((r for r in report if r["experiment"] == name), None)
        if entry is None:
            entry = {"experiment": name}
            report.append(entry)
        entry.update({
            "started_at": clock["started_at"] or None,
            "running_h": (round((now - clock["started_at"]) / 3600, 1)
                          if clock["started_at"] else None),
            "verdict_date": (clock.get("verdict_date")
                             or (date.fromtimestamp(
                                 _verdict_epoch(clock)).isoformat()
                                 if _verdict_epoch(clock) else None)),
            "last_stamp_h_ago": (round((now - last_seen[name]) / 3600, 1)
                                 if last_seen.get(name) else None),
            "arms": arm_counts.get(name),
        })
        if not clock["started_at"]:
            entry["state"] = "not started"
            continue
        if name in ruled:
            # The registry RULED on this one: it is finished, and its
            # leftover clock file must not cry zombie forever (relook-ab
            # was GRADUATED 2026-08-12 and this check alarmed "verdict
            # overdue" for days after — there was nowhere to record the
            # ruling until the registry existed).
            entry["state"] = "verdicted"
            continue
        entry["state"] = "running"

        # clock past its verdict
        verdict = _verdict_epoch(clock)
        if verdict and now - verdict > VERDICT_OVERDUE_S:
            misses.append(f"{name}: verdict was due "
                          f"{date.fromtimestamp(verdict).isoformat()}, "
                          f"{(now - verdict) / 86400:.1f} days ago, and the "
                          f"experiment is still running")

        # silent experiment
        seen = last_seen.get(name)
        if not seen:
            misses.append(f"{name}: started "
                          f"{(now - clock['started_at']) / 3600:.0f}h ago and "
                          f"has NEVER landed a stamp — it is measuring "
                          f"nothing")
        elif now - seen > STAMP_SILENT_S:
            misses.append(f"{name}: last stamp landed "
                          f"{(now - seen) / 3600:.0f}h ago (silent for more "
                          f"than {STAMP_SILENT_S / 3600:.0f}h)")

        # arm balance
        counts = arm_counts.get(name)
        if counts:
            total = sum(counts.values())
            entry["arm_total"] = total
            if total >= ARM_MIN_N:
                low = min(counts.values())
                if low / total < ARM_MIN_SHARE:
                    split = " / ".join(f"{a} {n}" for a, n in
                                       sorted(counts.items()))
                    misses.append(f"{name}: arms are lopsided ({split}) — the "
                                  f"smaller arm holds {low / total:.0%}, "
                                  f"under the {ARM_MIN_SHARE:.0%} floor")

    running = [r for r in report if r.get("state") == "running"]
    chk.sample = (f"{len(running)} running of {len(CLOCK_FILES)} clocked "
                  f"experiments; arm assignments read from every summable "
                  f"ledger generation, record-only stamps from the "
                  f"{len(entries)} entries trader_state still holds (open "
                  f"positions + its 200-close archive)")
    chk.detail = {"experiments": report}
    chk.result = (f"{len(running) - len(misses)} of {len(running)} running "
                  f"experiments are healthy" if misses
                  else f"all {len(running)} running experiments are healthy")
    if misses:
        chk.alarm = True
        chk.alarm_text = f"{len(misses)} experiment fault"
        chk.evidence = misses
    return chk


def check_experiment_registry(data_dir: str, now: float) -> Check:
    """Does every experiment in THE REGISTRY actually run, and has every
    passed verdict date produced a recorded ruling?

    check_experiment_integrity above watches the clocked A/B machinery
    (stamps, arms, clock files). This check watches THE STANDARD
    (memehound/experiments.py): every registered ACTIVE experiment must show
    a live instrument — >=1 new row/stamp inside 24h unless its entry
    pre-declares quiet as expected — with state files that exist and parse,
    and a verdict date that passes stays an ALARM until the ruling lands in
    data/experiments-registry.json. x-first v1 measured nothing for ten
    days because nobody asked "did the instrument record anything today?";
    this is that question, asked nightly, for every experiment at once.
    """
    chk = Check(
        name="experiment_registry",
        title="Experiment standard (registry)",
        claim="that every registered ACTIVE experiment is collecting data "
              "and no verdict date has passed without a recorded ruling",
        source="memehound/experiments.py registry, each experiment's own "
               "instrument files, and the rulings ledger "
               "data/experiments-registry.json")
    # imported here so a registry defect degrades this one check to NOT RUN
    # instead of taking the whole audit module down with it
    from . import experiments
    chk.tolerance = (
        f"an active instrument must land >=1 row/stamp within "
        f"{experiments.FRESH_WINDOW_S / 3600:.0f}h (unless the registry "
        f"pre-declares quiet as expected) · state files must exist and "
        f"parse · a verdict may not be more than "
        f"{experiments.VERDICT_GRACE_S / 3600:.0f}h past its date without "
        f"a recorded ruling")
    try:
        report = experiments.health(data_dir, now)
    except Exception as exc:
        chk.ok = False           # could not run — never a silent pass
        chk.result = f"registry health unreadable: {exc!r}"
        return chk
    active = report["active"]
    dated = [e for e in active if e.get("verdict_date")]
    ruled = [e for e in active if e["status"] == "verdicted"]
    chk.sample = (f"{len(active)} registered active experiments "
                  f"({len(dated)} with verdict dates, {len(ruled)} already "
                  f"ruled), {len(report['graveyard'])} in the graveyard")
    chk.detail = {"active": active,
                  "graveyard": [e["name"] for e in report["graveyard"]]}
    faults = report["faults"]
    faulted = {f.split(":", 1)[0] for f in faults}
    chk.result = (f"{len(active) - len(faulted)} of {len(active)} "
                  f"registered experiments are healthy" if faults else
                  f"all {len(active)} registered experiments are healthy")
    if faults:
        chk.alarm = True
        chk.alarm_text = f"{len(faults)} experiment-standard fault"
        chk.evidence = list(faults)
    return chk


# --------------------------------------------------------------------------
# 7. fee simulation health
# --------------------------------------------------------------------------

def _counter(blob: dict, key: str) -> int:
    """One meter counter, never raising on a hand-edited or truncated file."""
    try:
        value = int(blob.get(key) or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def check_fee_simulation_health(data_dir: str) -> Check:
    """Is the fee MEASUREMENT working, or silently falling back?

    The whole point of this check is that the previous answer was
    unobservable. `swap: {"failed": 0, "ok": 8}` was the only thing on
    offer while 8 of 8 builds were failing, because a body-level error
    inside an HTTP 200 had no counter to land in. It does now; this reads
    it, so a persistent failure reaches the morning brief as an ALARM
    instead of sitting in a JSON file.
    """
    chk = Check(
        name="fee_simulation_health",
        title="Fee simulation health",
        claim="PAPER fills that price their chain fee from a real Jupiter "
              "swap build are actually getting one",
        source=f"data/{JUPITER_METER_FILE} — the day's Jupiter usage meter, "
               f"counted at the call site in sources.jup_swap")
    chk.tolerance = (
        f"alarm when at least {FEE_SIM_MIN_SAMPLE} swap builds are attempted "
        f"in a day and at least {FEE_SIM_ERROR_SHARE:.0%} of them come back "
        f"as a body-level error (HTTP 200 carrying a failure)")

    meter = _read_json(os.path.join(data_dir, JUPITER_METER_FILE))
    if not isinstance(meter, dict):
        chk.ok = False           # could not run — never a silent pass
        chk.result = f"no {JUPITER_METER_FILE} on disk yet"
        return chk

    purposes = meter.get("purposes")
    swap = (purposes or {}).get("swap") if isinstance(purposes, dict) else {}
    swap = swap if isinstance(swap, dict) else {}
    calls = _counter(swap, "calls")
    errors = _counter(swap, "error")
    ok_builds = _counter(swap, "ok")
    unreachable = _counter(swap, "failed")
    chk.sample = f"{calls} Jupiter swap build(s) recorded today"
    chk.detail = {"calls": calls, "ok": ok_builds, "error": errors,
                  "failed": unreachable}

    if calls <= 0:
        # the shipped default: the probe is off, fees come from the
        # measured constant, and there is nothing here that can fail.
        chk.result = ("no swap builds attempted — the unsigned-build probe "
                      "is off and every leg is charged the measured "
                      "constant")
        return chk

    share = errors / calls
    chk.result = (
        f"{errors} of {calls} swap build(s) returned a body-level error "
        f"({share:.0%}); {ok_builds} usable, {unreachable} unreachable")
    if errors >= FEE_SIM_MIN_SAMPLE and share >= FEE_SIM_ERROR_SHARE:
        chk.alarm = True
        chk.alarm_text = (f"fee simulation failing — {errors}/{calls} "
                          f"Jupiter swap builds returned an error")
        chk.evidence.append(
            "every failed build still charges the measured constant, so "
            "P&L is not wrong; the MEASUREMENT is dead and each attempt "
            "spends a Developer-lane actual_trade POST")
        chk.evidence.append(
            "turn fees.paper_fee_simulate off to stop paying for it, or "
            "fund fees.paper_fee_payer so a build can succeed")
    return chk


# --------------------------------------------------------------------------
# fetching the independent quotes (the only network this module does)
# --------------------------------------------------------------------------

def _raw_token_amount(qty: float, decimals: int) -> int:
    """Recover one sellable raw amount from a persisted legacy quantity.

    ROUND_DOWN is explicit, but rounding never grants certainty: the result is
    accepted only when that raw integer uniquely round-trips through the float
    representation used by Trader. Ambiguous or fractional-base-unit legacy
    quantities remain UNKNOWN instead of being quoted at a made-up size.
    """
    try:
        places = _token_decimals(decimals)
        if places < 0:
            return 0
        amount = Decimal(str(qty)) * (Decimal(10) ** places)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0
    if not amount.is_finite() or amount <= 0:
        return 0
    try:
        raw = int(amount.to_integral_value(rounding=ROUND_DOWN))
    except (ValueError, OverflowError):
        return 0
    if not 0 < raw <= 2**64 - 1:
        return 0
    try:
        qty_float = float(qty)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(qty_float):
        return 0
    scale = 10 ** places
    if raw / scale != qty_float:
        return 0
    if raw > 1 and (raw - 1) / scale == qty_float:
        return 0
    if raw < 2**64 - 1 and (raw + 1) / scale == qty_float:
        return 0
    return raw


def _strict_positive_raw(value) -> int | None:
    """Positive u64 from Jupiter JSON, without Python's bool/int coercion."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 0 < value <= 2 ** 64 - 1 else None
    if (isinstance(value, str) and len(value) <= 20
            and value.isascii() and value.isdigit()):
        parsed = int(value)
        return parsed if 0 < parsed <= 2 ** 64 - 1 else None
    return None


async def route_observation(mint: str, qty: float, decimals: int,
                            sol_price: float | None) -> dict:
    """One exact full-stack quote, with failure provenance preserved."""
    from . import sources as S
    places = _token_decimals(decimals)
    raw = _raw_token_amount(qty, places)
    valid_raw = 0 < raw <= 2**64 - 1
    observed = {
        "qty": qty, "decimals": places, "amount_raw": raw,
        "quoted_at": None, "attempted": False, "outcome": "unknown",
        "provider_outcome": "transport" if valid_raw else "invalid_amount",
        "status": None, "error_code": None, "executable_sol": None,
        "executable_value_usd": None, "conversion_outcome": "not_attempted",
    }
    if not valid_raw:
        return observed
    outcome: dict = {}
    observed["attempted"] = True
    observed["quoted_at"] = time.time()
    try:
        quote = await S.jup_quote(
            mint, S.SOL_MINT, raw, outcome=outcome)
    except Exception as exc:                         # pragma: no cover
        print(f"self-audit: route probe failed for {mint}: {exc}",
              file=sys.stderr)
        quote = None
        outcome = {"kind": "transport", "detail": str(exc)}
    observed["quoted_at"] = time.time()
    observed["provider_outcome"] = outcome.get("kind") or "transport"
    observed["status"] = outcome.get("status")
    observed["error_code"] = outcome.get("error_code")
    if quote is None:
        # A no-route remains pending until the separate control quote passes.
        if observed["provider_outcome"] == "no_route":
            observed["outcome"] = "pending_no_route"
        return observed
    quoted_in = _strict_positive_raw((quote or {}).get("inAmount"))
    out_raw = _strict_positive_raw((quote or {}).get("outAmount"))
    if quoted_in != raw or out_raw is None:
        observed["provider_outcome"] = "bad_payload"
        return observed
    out_sol = out_raw / 1e9
    observed["executable_sol"] = out_sol
    if sol_price is None or sol_price <= 0:
        observed["conversion_outcome"] = "sol_price_unavailable"
        return observed
    observed["conversion_outcome"] = "ok"
    observed["outcome"] = "ok"
    observed["executable_value_usd"] = out_sol * sol_price
    return observed


async def jupiter_control_price(pace: float = CONTROL_BACKOFF_S) -> dict:
    """Exact SOL->USDC control used for both reachability and USD conversion.

    Retried with a backoff because a single 429 straight after a run of
    probes proves nothing about the token — it only proves we asked too fast.
    Getting this wrong in either direction is expensive: a false "up" books a
    live coin as a ghost, a false "down" hides a real one.
    """
    import asyncio
    from . import sources as S
    from .models import SOL_MINT, USDC_MINT
    for attempt in range(CONTROL_RETRIES):
        try:
            outcome: dict = {}
            control = await S.jup_quote(
                SOL_MINT, USDC_MINT, 10 ** 9, outcome=outcome)
        except Exception as exc:                     # pragma: no cover
            print(f"self-audit: control quote failed: {exc}", file=sys.stderr)
            control = None
        control_in = _strict_positive_raw(
            (control or {}).get("inAmount"))
        control_out = _strict_positive_raw(
            (control or {}).get("outAmount"))
        if control_in == 10 ** 9 and control_out is not None:
            return {"healthy": True, "in_amount_raw": control_in,
                    "out_amount_raw": control_out,
                    "usd_per_sol": control_out / 10 ** 6,
                    "checked_at": time.time()}
        if attempt < CONTROL_RETRIES - 1 and pace > 0:
            await asyncio.sleep(pace)
    return {"healthy": False, "in_amount_raw": None,
            "out_amount_raw": None, "usd_per_sol": None,
            "checked_at": time.time()}


async def jupiter_reachable(pace: float = CONTROL_BACKOFF_S) -> bool:
    """Compatibility wrapper for callers that need only provider health."""
    return bool((await jupiter_control_price(pace)).get("healthy"))


async def fetch_independent(holdings: list[dict], *, rpc=None) -> dict:
    """Everything this module asks the outside world for, in one place.

    ``routed`` contains one outcome-aware exact-size observation per holding.
    Price V3 and SOL/USD timestamps are retained so report ages are auditable.

    Read-only over the network too: these are quotes, nothing is signed and
    nothing is traded.
    """
    from . import sources as S
    from .jupiter_priority import DEVELOPER
    out = {"quotes": {}, "quote_observed_at": None, "liquidity": {},
           "jupiter_liquidity": {},
           "routed": {}, "jupiter_up": True, "sol_price": None,
           "sol_price_at": None,
           "route_control": {"needed": False, "healthy": None,
                             "checked_at": None}}
    mints = sorted({h["mint"] for h in holdings})
    if not mints:
        return out
    price_fetch_started = time.time()
    try:
        out["quotes"] = dict(await S.jup_fresh_prices(
            list(mints), lane=DEVELOPER))
        if out["quotes"]:
            out["quote_observed_at"] = time.time()
    except Exception as exc:                         # pragma: no cover
        print(f"self-audit: jupiter batch price failed: {exc}",
              file=sys.stderr)
    eligible = meaningful_holdings(holdings, out["quotes"])
    await resolve_holding_decimals(eligible, rpc)
    eligible_mints = sorted({h["mint"] for h in eligible})
    for mint in mints:
        meta = S.jup_price_metadata(mint, max_age_s=10.0)
        if float(meta.get("observed_at") or 0.0) < price_fetch_started:
            continue
        value = meta.get("liquidity_usd")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out["jupiter_liquidity"][mint] = float(value)
            out["liquidity"][mint] = float(value)
    try:
        pairs = await S.dex_token_pairs(eligible_mints)
        for mint, fields in (pairs or {}).items():
            value = (fields or {}).get("liquidity_usd")
            if (mint not in out["liquidity"]
                    and isinstance(value, (int, float))
                    and not isinstance(value, bool)):
                out["liquidity"][mint] = float(value)
    except Exception as exc:                         # pragma: no cover
        print(f"self-audit: dexscreener fetch failed: {exc}", file=sys.stderr)

    import asyncio
    for i, h in enumerate(eligible):
        if i and PROBE_PACE_S > 0:
            await asyncio.sleep(PROBE_PACE_S)
        observation = await route_observation(
            h["mint"], h["qty"], _token_decimals(h.get("decimals")),
            None)
        observation["decimals_source"] = h.get("decimals_source") or "unknown"
        out["routed"][_holding_id(h)] = observation
    # One numeric SOL->USDC control is both the independent conversion and
    # the provider-health proof for typed no-route outcomes.
    control = await jupiter_control_price(CONTROL_BACKOFF_S)
    out["route_control"].update(control)
    out["route_control"]["needed"] = True
    out["jupiter_up"] = bool(control.get("healthy"))
    sol_price = float(control.get("usd_per_sol") or 0.0)
    if sol_price > 0:
        out["sol_price"] = sol_price
        out["sol_price_at"] = control.get("checked_at")
    if sol_price > 0:
        for row in out["routed"].values():
            if row.get("executable_sol") is None:
                continue
            row["outcome"] = "ok"
            row["conversion_outcome"] = "ok"
            row["executable_value_usd"] = row["executable_sol"] * sol_price
    pending = [row for row in out["routed"].values()
               if row.get("outcome") == "pending_no_route"]
    if pending:
        healthy = bool(control.get("healthy"))
        for row in pending:
            row["outcome"] = "no_route" if healthy else "unknown"
            row["executable_value_usd"] = 0.0 if healthy else None
            row["executable_sol"] = 0.0 if healthy else None
    return out


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------

def configure_jupiter_for_audit(cfg) -> None:
    """Give the standalone nightly the same Jupiter lanes as the main app."""
    if cfg is None:
        return
    from . import sources as S
    from .jupiter_priority import (
        DEVELOPER, FREE_CANDIDATES, FREE_DUST_A, FREE_DUST_B)

    S.JUPITER_KEY = str(getattr(cfg, "jupiter_key", "") or "")
    S.JUPITER_KEY_2 = str(getattr(cfg, "jupiter_key_2", "") or "")
    jcfg = getattr(cfg, "jupiter", object())
    free_keys = list(getattr(jcfg, "free_keys", []) or [])[:3]
    free_keys += [""] * (3 - len(free_keys))
    developer_key = str(getattr(jcfg, "developer_key", "") or "")
    S.configure_jupiter({
        DEVELOPER: developer_key,
        FREE_CANDIDATES: str(free_keys[0] or ""),
        FREE_DUST_A: str(free_keys[1] or ""),
        FREE_DUST_B: str(free_keys[2] or ""),
    }, developer_rps=float(getattr(jcfg, "developer_rps", 9.0)),
        free_rps=float(getattr(jcfg, "free_rps", 1.0)),
        max_in_flight=int(getattr(jcfg, "max_in_flight", 16)))
    if not developer_key and S.JUPITER_KEY and S.JUPITER_KEY_2:
        from .http import HOST_RPS
        HOST_RPS["api.jup.ag"] = 1.8


def run_audit(data_dir: str, *, now: float | None = None,
              quotes: dict | None = None, liquidity: dict | None = None,
              routed: dict | None = None, jupiter_up: bool = True,
              quote_observed_at: float | None = None,
              sol_price: float | None = None,
              sol_price_at: float | None = None,
              route_control: dict | None = None,
              state_snapshot: dict | None = None,
              cfg=None) -> dict:
    """Run every check. Pure over its inputs: hand it the outside-world
    readings and it touches no network at all (that is how the tests drive
    it, and why every check is reproducible from a saved report)."""
    now = time.time() if now is None else now
    state = load_state(data_dir) if state_snapshot is None else state_snapshot
    rows = ledger_rows(data_dir)
    con = open_events_db(data_dir)
    try:
        checks = [
            check_entry_price_truth(rows, con, now),
            check_mark_truth(state, quotes, liquidity or {}, now,
                             routed=routed, jupiter_up=jupiter_up,
                             quote_observed_at=quote_observed_at,
                             sol_price=sol_price, sol_price_at=sol_price_at,
                             route_control=route_control),
            check_ledger_recompute(data_dir, rows, state, now),
            check_counter_truth(data_dir, state, rows, cfg),
            check_staleness(state, now),
            check_experiment_integrity(data_dir, rows, state, now),
            check_experiment_registry(data_dir, now),
            check_fee_simulation_health(data_dir),
        ]
    finally:
        if con is not None:
            con.close()
    alarms = [c for c in checks if c.alarm]
    not_run = [c for c in checks if not c.ok and not c.alarm]
    return {
        "t": now,
        "date": date.fromtimestamp(now).isoformat(),
        "alarms": len(alarms),
        "checks_run": len(checks),
        "not_run": [c.name for c in not_run],
        "summary": summary_line(checks),
        "checks": [c.to_dict() for c in checks],
    }


def summary_line(checks) -> str:
    """The one line the morning brief carries. Alarms name their number."""
    dicts = [c if isinstance(c, dict) else c.to_dict() for c in checks]
    alarms = [c for c in dicts if c["alarm"]]
    if not alarms:
        blocked = [c["name"] for c in dicts if not c["ok"]]
        if blocked:
            return f"OK ({len(blocked)} check(s) could not run: " \
                   f"{', '.join(blocked)})"
        return "OK"
    parts = " · ".join(c["alarm_text"] or c["name"] for c in alarms)
    word = "ALARM" if len(alarms) == 1 else "ALARMS"
    return f"{len(alarms)} {word} — {parts}"


def _route_coverage_markdown(detail: dict) -> list[str]:
    rows = detail.get("holdings_detail") or []
    if not rows:
        return []

    def money(value) -> str:
        if value is None:
            return "UNKNOWN"
        return f"${float(value):,.6g}"

    def number(value, suffix="") -> str:
        if value is None:
            return "n/a"
        return f"{float(value):,.2f}{suffix}"

    def stamp(value, age) -> str:
        if value is None:
            return "UNKNOWN"
        text = datetime.fromtimestamp(float(value)).isoformat(timespec="seconds")
        return f"{text} ({number(age, 's')} old)"

    coverage = detail.get("route_coverage") or {}
    dust = detail.get("dust_excluded") or {}
    control = detail.get("route_control") or {}
    control_state = ("healthy" if control.get("healthy") is True else
                     "unhealthy/unknown" if control.get("needed") else
                     "not needed")
    lines = ["", "### Executable route coverage", "",
             (f"Coverage: {coverage.get('attempted', 0)}/"
              f"{coverage.get('eligible', len(rows))} exact route calls; "
              f"{coverage.get('decided', 0)} decided, "
              f"{coverage.get('unknown', 0)} UNKNOWN, "
              f"{coverage.get('not_attempted', 0)} invalid/not attempted; "
              f"{dust.get('holdings', 0)} dust bags excluded."),
             (f"Price V3 observed "
              f"{stamp(detail.get('display_price_observed_at'), detail.get('display_price_age_s'))}; "
              f"SOL/USD {money(detail.get('sol_price_usd'))} observed "
              f"{stamp(detail.get('sol_price_observed_at'), detail.get('sol_price_age_s'))}; "
              f"route control {control_state} at "
              f"{stamp(control.get('checked_at'), control.get('age_s'))}."), "",
             "| holding | size | Price V3 displayed | price age | executable | retention | route quote | outcome |",
             "|---|---:|---:|---:|---:|---:|---:|---|"]
    for row in rows:
        symbol = str(row.get("symbol") or "?").replace("|", "/")
        mint = str(row.get("mint") or "?").replace("|", "/")
        raw = row.get("amount_raw")
        raw_text = f"{int(raw):,}" if isinstance(raw, int) else "n/a"
        size = (f"{float(row.get('qty') or 0):,.8g} @ "
                f"{int(row.get('decimals') if row.get('decimals') is not None else -1)}d "
                f"[{row.get('decimals_source') or 'unknown'}] ({raw_text})")
        retention = number(row.get("retention_pct"), "%")
        outcome = str(row.get("outcome") or "unknown").upper()
        lines.append(
            f"| {row.get('kind')} {symbol} `{mint}` | {size} | "
            f"{money(row.get('displayed_value_usd'))} | "
            f"{number(row.get('display_price_age_s'), 's')} | "
            f"{money(row.get('executable_value_usd'))} | {retention} | "
            f"{stamp(row.get('quoted_at'), row.get('quote_age_s'))} | "
            f"{outcome} |")
    return lines


def render_markdown(report: dict) -> str:
    lines = [f"# memehound self-audit — {report['date']}", ""]
    lines += [f"**self-audit: {report['summary']}**", ""]
    lines += [
        "Every check below compares one of our own numbers against a source "
        "we do not control, and states the sample it drew and the tolerance "
        "it applied. This program is read-only: it changes nothing.", ""]
    for i, check in enumerate(report["checks"], 1):
        if check["alarm"]:
            verdict = "ALARM"
        elif not check["ok"]:
            verdict = "NOT RUN"
        else:
            verdict = "ok"
        lines += [f"## {i}. {check['title']} — {verdict}", ""]
        lines += [f"- **our claim**: {check['claim']}"]
        lines += [f"- **checked against**: {check['source']}"]
        lines += [f"- **sample**: {check['sample'] or 'n/a'}"]
        lines += [f"- **tolerance**: {check['tolerance'] or 'n/a'}"]
        lines += [f"- **result**: {check['result'] or 'n/a'}"]
        if check["evidence"]:
            lines += ["", "  evidence:"]
            lines += [f"  - {e}" for e in check["evidence"]]
        lines += _route_coverage_markdown(check.get("detail") or {})
        lines += [""]
    lines += ["---", "",
              "Written by `memehound/selfaudit.py`. Tolerances are constants "
              "at the top of that file; every one of them is printed above "
              "next to the number it judged.", ""]
    return "\n".join(lines)


def write_report(data_dir: str, report: dict) -> tuple[str, str]:
    out_dir = os.path.join(data_dir, OUT_DIR)
    os.makedirs(out_dir, exist_ok=True)
    stamp = report["date"].replace("-", "")
    md_path = os.path.join(out_dir, f"report-{stamp}.md")
    tmp = md_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(render_markdown(report))
    os.replace(tmp, md_path)
    json_path = os.path.join(out_dir, LATEST)
    tmp = json_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1, sort_keys=True, default=str)
    os.replace(tmp, json_path)
    return md_path, json_path


def brief_line(data_dir: str, now: float | None = None) -> str:
    """The morning brief's one line. Never raises; a missing or stale report
    says so rather than reading as a pass."""
    now = time.time() if now is None else now
    blob = _read_json(os.path.join(data_dir, OUT_DIR, LATEST))
    if not isinstance(blob, dict) or not blob.get("summary"):
        return "**self-audit**: no report"
    try:
        age_h = (now - float(blob.get("t") or 0.0)) / 3600.0
    except (TypeError, ValueError):
        age_h = 0.0
    if age_h > 36.0:
        return (f"**self-audit**: STALE — last report {blob.get('date')} "
                f"({age_h / 24:.1f} days old)")
    return f"**self-audit**: {blob['summary']}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="nightly self-audit: our numbers vs outside reality "
                    "(read-only)")
    ap.add_argument("--data", default="data", help="data directory")
    ap.add_argument("--no-fetch", action="store_true",
                    help="skip the live quotes (mark truth then reports "
                         "NOT RUN rather than passing silently)")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--print", action="store_true",
                    help="print the report to stdout as well")
    args = ap.parse_args(argv)

    cfg = None
    try:
        from . import config as _config
        cfg = _config.load(args.config)
    except Exception:
        cfg = None
    configure_jupiter_for_audit(cfg)

    outside = {"quotes": None, "quote_observed_at": None,
               "liquidity": None, "routed": None, "jupiter_up": True,
               "sol_price": None, "sol_price_at": None,
               "route_control": None}
    audit_state = load_state(args.data)
    if not args.no_fetch:
        import asyncio
        from .http import HTTP
        from .rpc import Rpc
        # Batch Price V3 for every bag before applying the $1 route threshold;
        # a stale stored dust mark must not hide a freshly valuable holding.
        holdings = marked_holdings(audit_state, time.time())
        audit_rpc = None
        if cfg is not None:
            alchemy = getattr(cfg, "alchemy", None)
            audit_rpc = Rpc(
                cfg.rpc_url, fallback_url=(cfg.rpc_url_2 or None),
                extra_fallbacks=[getattr(alchemy, "failover_url", ""),
                                 getattr(alchemy, "failover_url_2", "")]
                if alchemy else None)

        async def _go():
            try:
                return await fetch_independent(holdings, rpc=audit_rpc)
            finally:
                await HTTP.close()
        outside = asyncio.run(_go())

    report = run_audit(args.data, quotes=outside["quotes"],
                       liquidity=outside["liquidity"],
                       routed=outside["routed"],
                       jupiter_up=outside["jupiter_up"],
                       quote_observed_at=outside["quote_observed_at"],
                       sol_price=outside["sol_price"],
                       sol_price_at=outside["sol_price_at"],
                       route_control=outside["route_control"],
                       state_snapshot=audit_state, cfg=cfg)
    md_path, json_path = write_report(args.data, report)
    print(f"self-audit: {report['summary']}")
    print(f"wrote {md_path} and {json_path}")
    if args.print:
        print()
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
