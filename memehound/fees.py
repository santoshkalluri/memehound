"""Priority-fee calibration: Helius getPriorityFeeEstimate on paper fills.

Live fills will one day pay a real priority fee; recording the RECOMMENDED
fee on every paper open/close builds the calibration series now, for free
(1 credit/call on the existing paid key, verified
https://www.helius.dev/docs/priority-fee-api — see
docs/data-source-research-2026-07-11.md). A 30s cache means a burst of
fills costs one credit, and a probe failure is a None in the ledger row,
never a stalled fill.
"""
from __future__ import annotations

import time

# fills route through Jupiter; the recommended fee for accounts writing
# through the aggregator is what a live fill would actually bid
JUPITER_V6_PROGRAM = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"


class PriorityFees:
    """30s-cached getPriorityFeeEstimate (recommended level, micro-lamports
    per compute unit). Failures are cached too — a dead endpoint must not
    add a probe to every fill."""

    def __init__(self, rpc, ttl_s: float = 30.0,
                 account: str = JUPITER_V6_PROGRAM):
        self.rpc = rpc
        self.ttl_s = max(1.0, float(ttl_s))
        self.account = account
        self.calls = 0
        self._at = 0.0
        self._value: float | None = None

    async def recommended(self, now: float | None = None) -> float | None:
        now = time.time() if now is None else now
        if now - self._at < self.ttl_s:
            return self._value
        self._at = now                    # set BEFORE the await: concurrent
        self.calls += 1                   # fills ride one probe, not N
        value = None
        try:
            res = await self.rpc.call(
                "getPriorityFeeEstimate",
                [{"accountKeys": [self.account],
                  "options": {"recommended": True}}])
            if isinstance(res, dict):
                raw = res.get("priorityFeeEstimate")
                if isinstance(raw, (int, float)):
                    value = float(raw)
        except Exception:
            value = None
        self._value = value
        return value

    def stats(self) -> dict:
        return {"calls": self.calls, "last": self._value,
                "age_s": round(time.time() - self._at, 1) if self._at else None}


# ------------------------------------------------------- PAPER network fees
# What one PAPER leg is charged, and why that number and not another.
#
# MEASURED 2026-08-11 from this repo's own data/, two independent proxies:
#
#   data/jito-tips.jsonl — 5,943 landed-tip snapshots, 2026-07-11..08-01.
#     These are amounts traders actually paid to land, so they are the
#     closest thing to ground truth available here. Median of the p50
#     series = 3,546 lamports; p75 = 5,516; p90 = 8,701; p95 = 10,556.
#
#   ledger `prio_fee` — 14,648 Helius getPriorityFeeEstimate samples
#     (recommended level, µ-lamports/CU) over 31.6 days. 99.6% of samples
#     sit exactly on the 10,000 µlamport/CU floor: p10 through p99 are all
#     10,000, so percentiles within this series carry no information. At a
#     realistic Jupiter swap of 200k-600k CU that is 2,000-6,000 lamports
#     of priority fee — agreeing with the Jito median to within a factor
#     of two, from a completely different measurement.
#
# CHOICE — 10,000 lamports of priority fee, 15,000 total.
#   A cost estimate that under-charges flatters paper P&L, so the median is
#   the wrong default. Three independent readings of the data all land on
#   ~10,000 lamports, which is why that is the number:
#
#     1. p95 of the p50 series = 10,556. Bid the typical median tip and this
#        is what a congested moment costs you.
#     2. Median of the p75 series = 9,838. This is the more decision-relevant
#        framing: a bot that bids the MEDIAN tip lands about half its
#        attempts, so the honest cost of *landing* is a bid above the median,
#        and 9,838 is what that costs at a typical moment.
#     3. Helius floor 10,000 µlamports/CU across a 1M-CU budget = 10,000
#        lamports (equivalently 25,000 µlamports/CU — 2.5x the recommended
#        floor — across a 400k-CU swap), so it also covers a compute-heavy
#        multi-hop route.
#
#   Two of these are properties of landed tips, one is a compute-unit
#   argument from a different provider, and they agree to within 8%. The
#   result is ~2.8x the median cost of landing (deliberately conservative)
#   and 7x cheaper than the 105,000 it replaces.
#
# NOT CARRIED FORWARD: the 0.0005 SOL / 500,000-lamport figure asserted in
# research/fix-verify-2026-08-11-entry.md:346. It has no citation, appears
# nowhere in data/, and is ~140x the measured median. The old 100,000
# lamport priority default traced to it and was labelled a "conservative
# upper bound"; 100,000 lamports is not an upper bound on anything measured
# here, it is a different number.
#
# This bot has never signed or sent a transaction (0 LIVE rows, 0
# operation_ids, empty live_booked_ops), so there are no real paid fees in
# this repo to measure against. Anything quoted as an "observed fee" from
# this dataset would be fabricated. These are the best available proxies,
# and they are labelled as proxies in every row they produce.

BASE_FEE_LAMPORTS = 5_000            # 1 signature; fixed by the runtime
DEFAULT_PRIORITY_FEE_LAMPORTS = 10_000
DEFAULT_TOTAL_FEE_LAMPORTS = BASE_FEE_LAMPORTS + DEFAULT_PRIORITY_FEE_LAMPORTS

# the measured landed-tip distribution the default is justified against
MEASURED_MEDIAN_LANDED_LAMPORTS = 3_546
MEASURED_P75_LANDED_LAMPORTS = 5_516
MEASURED_P90_LANDED_LAMPORTS = 8_701
MEASURED_P95_LANDED_LAMPORTS = 10_556
# the two proxies do NOT share a window; one key for both said they did.
# Counts re-derived 2026-08-11: jito-tips.jsonl is a closed file (5,943 rows,
# 20.5 days); the Helius count is read from a live ledger and keeps growing,
# so it is recorded as "at least" with the date it was last counted.
MEASURED_SAMPLE = {"jito_tip_snapshots": 5_943,
                   "jito_window": "2026-07-11..2026-08-01",
                   "helius_estimates_min": 14_650,
                   "helius_window": "2026-07-11..2026-08-12",
                   "counted_at": "2026-08-11"}

# Bumped whenever the charged amount changes meaning. Stamped on every
# ledger row written while the fee model is active, so a reader never has
# to infer "was this row charged a fee" from pricing_era (which is 86%
# wrong for the purpose) or from the absence of a key.
FEE_MODEL = 2

SOURCE_MEASURED = "measured-default"      # the constant above
SOURCE_BUILD = "jupiter-swap-build"       # a real, simulated Jupiter build
SIMULATION_BROKEN_AFTER = 5

_sim_health = {"attempts": 0, "failures": 0, "consecutive_failures": 0,
               "last_error": "", "last_failure_at": 0.0}


def reset_simulation_health() -> None:
    _sim_health.update(attempts=0, failures=0, consecutive_failures=0,
                       last_error="", last_failure_at=0.0)


def simulation_health() -> dict:
    """Snapshot of the unsigned-build probe. `broken` is the owner-visible
    signal: the probe failed 30/30 times in production for six hours and
    nothing said so, because Jupiter answers a failed build with HTTP 200
    and the meter had no outcome for that."""
    out = dict(_sim_health)
    out["broken"] = (out["consecutive_failures"] >= SIMULATION_BROKEN_AFTER)
    return out


def _note_simulation(ok: bool, error: str = "") -> None:
    _sim_health["attempts"] += 1
    if ok:
        _sim_health["consecutive_failures"] = 0
        return
    _sim_health["failures"] += 1
    _sim_health["consecutive_failures"] += 1
    _sim_health["last_error"] = error[:200]
    _sim_health["last_failure_at"] = time.time()


def _uint(value, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    return out if out >= 0 else default


class PaperFeeModel:
    """Config-resolved paper network-fee policy for ONE quote.

    Holds every decision in one place so the hot path carries no literals
    of its own — two defaults meant one of them was always a lie.
    """

    __slots__ = ("enabled", "base", "priority", "payer", "simulate")

    def __init__(self, cfg=None):
        fcfg = getattr(cfg, "fees", None)
        self.enabled = bool(getattr(fcfg, "paper_network_fees", False))
        self.base = _uint(getattr(fcfg, "paper_base_fee_lamports", None),
                          BASE_FEE_LAMPORTS)
        self.priority = _uint(
            getattr(fcfg, "paper_priority_fee_fallback_lamports", None),
            DEFAULT_PRIORITY_FEE_LAMPORTS)
        self.payer = str(getattr(fcfg, "paper_fee_payer", "") or "").strip()
        # OFF by default: the probe cannot work. See simulation_payload().
        self.simulate = (bool(getattr(fcfg, "paper_fee_simulate", False))
                         and bool(self.payer))

    @property
    def total(self) -> int:
        return self.base + self.priority

    def simulation_payload(self, quote) -> dict | None:
        """The unsigned-build request, or None when no call should be made.

        Returning None is the normal case. The probe asks Jupiter to build a
        swap for `paper_fee_payer`, and that account holds neither the SOL
        nor the tokens, so the simulation cannot succeed — this is
        structural, not transient, and it failed on 30 of 30 live attempts
        (evidence preserved in research/fee-evidence-2026-08-11/). Each
        attempt spent a Developer-lane `actual_trade` POST — the same
        reserved slot real quotes use — to learn nothing. Funding a payer
        with SOL *and* the exact token balance for every mint the bot might
        exit is not something a paper trader can do, so the honest outcome
        is to not make the call and charge the measured constant instead.
        """
        if not (self.enabled and self.simulate and isinstance(quote, dict)):
            return None
        return {"quoteResponse": quote,
                "userPublicKey": self.payer,
                "wrapAndUnwrapSol": True,
                "dynamicComputeUnitLimit": True,
                "prioritizationFeeLamports": "auto"}

    def charge(self, built=None, *, attempted: bool = False):
        """(lamports, evidence) for one leg. `evidence` is None only when
        the fee model is off, so the absence of a `network_fee` block keeps
        its historical meaning: no fee model was in force."""
        if not self.enabled:
            return 0, None
        priority = None
        compute_limit = None
        sim_state = "disabled"
        sim_error = ""
        if attempted:
            ok, priority, compute_limit, sim_error = _read_build(built)
            sim_state = "ok" if ok else "failed"
            _note_simulation(ok, sim_error)
        source = SOURCE_BUILD if priority is not None else SOURCE_MEASURED
        if priority is None:
            priority = self.priority
        total = self.base + priority
        evidence = {
            "source": source,
            "fee_model": FEE_MODEL,
            "charged": total > 0,
            "base_fee_lamports": self.base,
            "priority_fee_lamports": priority,
            "total_fee_lamports": total,
            "fee_sol": total / 1e9,
            "simulation": sim_state,
        }
        if compute_limit is not None:
            evidence["compute_unit_limit"] = compute_limit
        if sim_state == "failed":
            # kept for continuity with the 30 preserved production rows
            evidence["simulation_error"] = True
            if sim_error:
                evidence["simulation_error_detail"] = sim_error[:200]
        return total, evidence


def _read_build(built):
    """(ok, priority_lamports, compute_unit_limit, error) from a Jupiter
    /swap/v1/swap response. A response is only usable when it carries a
    transaction AND an explicitly null simulationError — Jupiter reports a
    failed build in the body of an HTTP 200."""
    if not isinstance(built, dict):
        return False, None, None, "no-response"
    compute_limit = _optional_uint(built.get("computeUnitLimit"))
    error = built.get("simulationError")
    if error is not None:
        return False, None, compute_limit, str(error)
    if "simulationError" not in built:
        return False, None, compute_limit, "no-simulation-result"
    transaction = built.get("swapTransaction")
    if not (isinstance(transaction, str) and transaction):
        return False, None, compute_limit, "no-transaction"
    priority = _optional_uint(built.get("prioritizationFeeLamports"))
    if priority is None:
        return False, None, compute_limit, "no-priority-fee"
    return True, priority, compute_limit, ""


def _optional_uint(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None
