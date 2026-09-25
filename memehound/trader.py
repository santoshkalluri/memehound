"""The trading engine: copy entries, convergence detection, risk-managed
sizing, layered exits, circuit breakers, and the shadow ledger that scores
memehound's own signals.

Paper mode simulates fills with a configurable haircut. Live mode goes through
the executor (live.py) — same logic, real fills.
"""
from __future__ import annotations

import json
import math
import os
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from datetime import date
from enum import Enum

from .audit import NullAudit, token_snapshot
from . import decision_trace as DT
from . import learnscore
from . import moonerscore
from . import sources as S
from . import fees as FeesModule
from .launch import launch_taint
from .conviction import LIQ_RUG_RATIO, ConvictionEngine
from .ghost import BLOWOFF_BR, BLOWOFF_TREND, BLOWOFF_VOL5, FEAT_FRESH_S
from .jupiter_priority import DEVELOPER
from .models import (Position, SOL_MINT, Token, USDC_MINT, WalletEvent,
                     hands_for_row, is_curve_dex, wallet_tier)
from .shadow_outcomes import (CHECKPOINTS, DEAD, LIVE_MAX_LATE_S, PENDING,
                              PRICED, UNKNOWN, mark_terminal, normalize_mark,
                              outcome_status, set_outcome,
                              valid_dead_provenance, valid_price)
from .shadow_store import (ACTIVE_EVIDENCE_ERA, TERMINAL_RETENTION_S,
                           ShadowEvidenceStore, load_export_tail)
from .v2gate import BlockedGate

LEDGER = "ledger.jsonl"
STATE = "trader_state.json"
BOOKED_EVENTS_MAX = 2000        # A3.2 belt: chain events remembered as taken
BAG_PROBE_CHECKPOINTS = "bag-probe-checkpoints.jsonl"
# the exit sweep's floor: _exit_sweep_budget clamps a broken knob up to
# this, and the epoch soft-deadline governor never composes the sweep's
# effective budget below it — a late-starting sweep always serves a few
# least-recently-served positions before the save
EXIT_SWEEP_FLOOR_S = 5.0


class BagProbeCheckpointUncertain(OSError):
    """The checkpoint append and its rollback could not be made durable."""


class TraderStateStatus(Enum):
    VALID = "VALID"
    MISSING = "MISSING"
    CORRUPT = "CORRUPT"
    PARTIAL = "PARTIAL"


@dataclass(frozen=True)
class TraderStateLoad:
    status: TraderStateStatus
    detail: str = ""
    dropped_rows: int = 0
    quarantine_path: str = ""


class PaperExitKind(Enum):
    """What Jupiter proved for one exact PAPER sell quantity."""

    QUOTE = "quote"
    NO_ROUTE = "no_route"
    UNKNOWN = "unknown"
    INVALID = "invalid"


@dataclass(frozen=True)
class PaperExitQuote:
    kind: PaperExitKind
    requested_raw: int = 0
    sold_qty: float = 0.0
    out_lamports: int = 0
    proceeds_usd: float = 0.0
    fill_price: float = 0.0
    fee_debit_usd: float = 0.0
    reason: str = ""
    evidence: dict | None = None
# Generic pricing/accounting events remain era 2. Era 3 is component-specific:
# only a successful PAPER open backed by an exact-size Jupiter quote carries
# PAPER_ENTRY_PRICING_ERA. Exits, bags, LIVE and non-pricing journal events
# must not be relabeled by an entry-only change.
PRICING_ERA = 2
PAPER_ENTRY_PRICING_ERA = 3
PAPER_EXIT_PRICING_ERA = 3
PAPER_EXIT_PROBE_FRACS = (1, 8, 64, 512)
PAPER_EXIT_RETRY_BASE_S = 30.0
PAPER_EXIT_RETRY_MAX_S = 15 * 60.0
LIVE_EXIT_RETRY_BASE_S = 30.0
LIVE_EXIT_RETRY_MAX_S = 15 * 60.0
LIVE_EXIT_RETRY_MAX_ATTEMPTS = 8
SHADOW_MAX = 1000
# Bag route-probe (money-path fix, 2026-08-05 — Jupiter `/price/v3` does not
# index most micro-caps, so an absent price was being read as a dead coin and
# booking live bags at ZERO). The probe asks the ROUTER instead, in a slice
# small enough for a thin pool to answer.
BAG_PROBE_FRACS = (1.0, 1 / 8, 1 / 64, 1 / 512)   # stack fractions to try
BAG_VERDICT_TTL_S = 2 * 3600   # a no-route verdict older than this cannot
                               # zero a bag on its own (outage protection)
REENTRY_COOLDOWN_S = 3600      # never rebuy a mint within an hour of closing it
# fade-churn breaker: N losing momentum-fade closes on ONE mint inside this
# window = the experiment lanes stop entering that mint until the window
# rolls off (TripleT 2026-07-14: 17 whale-print entries, 15 fade losses,
# -$1.50 by paper cuts on a coin that never ran)
FADE_CHURN_WINDOW_S = 24 * 3600
# third-strike bag: opens counted over a WEEK, not the 24h the churn
# breakers use — CATE (20 opens) and YOTS (13) accumulated their opens
# across ~9 days; a day-window would never see the tell forming
STRIKE_WINDOW_S = 7 * 86400
LEADER_EXIT_FRAC = 0.50         # leader-keep: a >=50% sell of what the leader
                               # bought since our entry = "leader exited"
                               # (mirrors ghost.LEADER_EXIT_FRAC)
# STALLED MARKET (measured 2026-08-11, the wedged book: 40/40 seats full, no
# entry in 3h, 382 `no-evictable-slot` refusals). 30 of the 40 positions had
# ONE distinct price across every sample taken since the daemon came up.
# Jupiter `/price/v3` returned those exact figures on a read-only check, with
# `blockId` up to ~10 days behind head and no `priceChange24h` field at all:
# the pools had genuinely stopped trading. Every judgment exit in the ladder
# is a function of price, so on a price that cannot move, none of them can
# ever fire — the 6h max-hold clock removed on 2026-08-09 had been the only
# thing recycling those seats.
#
# This is NOT that clock coming back. An AMM price is a function of the pool's
# reserves and every swap moves them, so two observations at the IDENTICAL
# price are evidence that no trade happened in between, exactly as a moving
# price is evidence that one did. A coin that still trades never accumulates a
# window here no matter how long it is held; a coin abandoned an hour after we
# bought it accumulates one immediately. The exit is on the market's death.
#
# 12h: the longest quiet spell among the ten positions in that same book whose
# price WAS still moving was 5.7h (MANLET), so the default sits at ~2.1x the
# longest observed silence on a coin that later traded. Set exits.stall_exit_h
# to 0 to switch the rule off entirely.
STALL_EXIT_H = 12.0
STALL_EXIT_MIN_SAMPLES = 12     # a proven window needs real observations, not
                               # two lonely reads either side of a long dark
STALL_EXIT_MAX_GAP_H = 6.0      # an observation gap wider than this ends the
                               # walk: past it the silence may be ours, not
                               # the market's (daemon down, feed lost)
MAX_UNVALIDATED_EXIT_PRICE_RATIO = 20.0
GMGN_RUG_RATIO_SOFT = 0.3
RUGCHECK_SOFT_SCORE = 60.0
# second-look window: entries only inside [min_wait, 60m] — the 14 graded
# 2x+ skips had all reclaimed the leader's fill inside the hour; past 90m
# the "too late" theory is stale either way and the watch expires
SECOND_LOOK_ENTRY_MAX_S = 60 * 60
SECOND_LOOK_EXPIRE_S = 90 * 60
# whale-FOMO thresholds: whale flow was measured on every token but zero
# entry rules used it, and phase alone graded 0.40 hit — so the lane demands
# net whale SOL + buyer breadth + organic tape TOGETHER
WHALE_FOMO_MIN_LARGE_BUYERS = 2     # distinct whales/dolphins, cluster-deduped
WHALE_FOMO_MIN_NET_SOL = 8.0        # net whale flow in the tape window
WHALE_FOMO_MIN_BREADTH = 12         # distinct buyers, all sizes
WHALE_FOMO_MIN_ORGANIC = 40         # tape must be known AND organic (None fails)

# B-key bars (b-key-design 2026-08-05): the second whale-contract promotion
# condition, for big coins met mid-run. Whale leg: net tape flow >=
# exits.whale_b_min SOL AND >= WHALE_B_LB_MIN deduped large buyers (the
# whale-fomo bars — measured 17/44 class runners lit, 11/17 confirmed >=1.5x
# legs, 2/45 control FPs). Holder leg: >= +25% AND >= +100 holders vs a
# reading 1.5-3h back, current reading fresh (6/44 lit, 4/6 legs, med 5.0x).
# The mid-cap floor keeps B off the A-key's small-cap turf (band < $100k).
WHALE_B_LB_MIN = 2                  # distinct whale/dolphin buyers
WHALE_B_MCAP_MIN = 150_000.0        # "met mid-run" context floor
WHALE_B_HOLDER_FRAC = 1.25          # holder growth: >= +25% ...
WHALE_B_HOLDER_ABS = 100            # ... AND >= +100 holders
WHALE_B_HOLDER_FRESH_S = 2700.0     # current reading <= 45 min old
WHALE_B_HOLDER_LOOK_S = (5400.0, 10800.0)   # prev reading 1.5-3h back
# exits allowed to close an operator-HELD position: rug reflexes and the
# reaper (a dead route is a fact, not a judgment); manual-* passes by prefix
HOLD_EXEMPT_REASONS = {"rug-risk", "liquidity-rug", "warden-rug",
                       "dead-token", "dev-sold", "route-stop"}
# rug-class exits — every close(why=...) reason that means "the coin is
# dying", grep-verified across trader.py + positionwarden.py. The micro-bag
# keep must never trail a remainder of one of these (audit 2026-07-24:
# warden-rug and rug-risk exits were keeping 12% bags of rugging coins).
RUG_EXIT_REASONS = frozenset({"rug-risk", "liquidity-rug", "warden-rug",
                              "dead-token", "dev-sold", "route-stop"})
# MAX-AGE sweep (owner rule 2026-09-03: max hold 20 days). Age closes keep
# no bag: the point is to clear the seat, not to trail a remainder of a
# coin that sat for three weeks.
MAX_AGE_EXIT_REASONS = frozenset({"max-age", "max-age-unquotable"})
# A pending paper exit may only be RETIRED as unquotable when every attempt
# was Jupiter's failure to answer (typed by http.py / _paper_exit_quote).
# Our own failures (intent fsync, bag eviction) are not the coin's.
UNQUOTABLE_PENDING_DETAILS = frozenset({
    "client_error", "transport", "rate_limited", "server_error",
    "bad_json", "not_found", "quote-unavailable",
    "control-unhealthy-or-invalid"})
UNQUOTABLE_PRICE_SRC = "unquotable"

# LIVE full-close partial fills: a remainder below this share of the
# pre-sell stack is dust rounding and closes as before; above it, the
# tokens are real money and the position stays alive to govern them
PARTIAL_REMAINDER_MIN_FRAC = 0.005


def _strict_uint(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) \
        and value >= 0 else None


def _strict_positive_u64(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        parsed = value
    elif (isinstance(value, str) and value.isascii() and value.isdigit()
          and len(value) <= 20):
        parsed = int(value)
    else:
        return None
    return parsed if 0 < parsed <= 2 ** 64 - 1 else None


def _raw_token_qty(qty: float, decimals: int, *, full: bool = True) -> int:
    """Convert a held token quantity to the integer Jupiter actually sells."""
    if (not isinstance(decimals, int) or isinstance(decimals, bool)
            or not 0 <= decimals <= 18):
        return 0
    try:
        amount = Decimal(str(qty)) * (Decimal(10) ** decimals)
        if not amount.is_finite() or amount <= 0:
            return 0
        rounding = None if full else ROUND_DOWN
        raw = int(amount.to_integral_value(rounding=rounding))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0
    return raw if 0 < raw <= 2 ** 64 - 1 else 0


def _unique_legacy_raw(qty: float, decimals: int) -> int:
    """Recover raw units only when one integer can encode the legacy float."""
    raw = _raw_token_qty(qty, decimals)
    if raw <= 0:
        return 0
    try:
        qty_float = float(qty)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(qty_float):
        return 0
    scale = 10 ** decimals
    if raw / scale != qty_float:
        return 0
    # Near the IEEE-754 precision boundary, multiple adjacent raw integers
    # collapse to the same stored quantity. No choice between them is truth.
    if raw > 1 and (raw - 1) / scale == qty_float:
        return 0
    if raw < 2 ** 64 - 1 and (raw + 1) / scale == qty_float:
        return 0
    return raw


def _paper_exit_urgency(why: str, fraction: float) -> tuple[int, float]:
    """Order pending PAPER exits without weakening single-flight closes."""
    try:
        fraction = float(fraction)
    except (TypeError, ValueError, OverflowError):
        return (0, 0.0)
    if not math.isfinite(fraction) or fraction <= 0:
        return (0, 0.0)
    why = str(why or "")
    full = fraction >= 1.0
    if full and why.startswith("manual-"):
        return (4, 1.0)
    if full and (why in RUG_EXIT_REASONS or why == "micro-bag-dead"):
        return (3, 1.0)
    if full and why == "stop-loss":
        return (2, 1.0)
    return (1 if full else 0, min(1.0, fraction))


def _paper_exit_supersedes(pending: dict, why: str, fraction: float) -> bool:
    if not isinstance(pending, dict):
        return True
    return _paper_exit_urgency(why, fraction) > _paper_exit_urgency(
        str(pending.get("reason") or ""), pending.get("fraction") or 0.0)


def relook_arm_for(mint: str) -> str:
    """Re-look exit A/B (relook-buy-vs-exit study 2026-08-04): deterministic
    50/50 arm by mint content — stable across restarts and replays (no RNG,
    no clock). Arm "b" got the wide-stop + time-box exit contract; the
    study's fault split showed the book -20/-35% stop killed 94% of the
    lane's runner money on revival-class shakeouts.

    GRADUATED 2026-08-12 (verdict read 2026-08-11, B-A ~ +$43): no live
    code deals arms anymore — the wide stop is the lane's stop
    (exits.relook_stop_pct). The function stays as the record of how the
    historical relook_arm stamps on ledger rows were dealt."""
    import hashlib
    return "b" if int(hashlib.sha256(mint.encode()).hexdigest(), 16) & 1 \
        else "a"


def whale_arm_for(mint: str) -> str:
    """Two-contract exit system A/B (mooner-filter study + third-strike
    strength-condition law + CATE ladder autopsy, 2026-08-05): deterministic
    50/50 among QUALIFYING positions, by mint content — stable across
    restarts and replays, and decorrelated from relook_arm_for by the salt
    (a different SHA-256 input, hence an independent bit). "w" = the whale
    contract runs; "c" = control (qualifies, stamped, stays normal)."""
    import hashlib
    return "w" if int(hashlib.sha256((mint + ":whale").encode())
                      .hexdigest(), 16) & 1 else "c"


def trade_label(symbol: str, mint: str) -> str:
    sym = symbol or (mint[:8] if mint else "?")
    return f"{sym}@{mint[:8]}" if mint else sym


PATH_MIN_GAP_S = 20.0
PATH_MAX_SAMPLES = 300


def monster_conditions(pos, tok, wave_verdict: str | None) -> tuple[int, bool]:
    """Count the live monster-mode conditions for a position (0-5) and
    whether the narrative VETOES adds. Strict by design: unknown never
    counts (arming is a sizing event — pnl-strategy spec 2026-07-07)."""
    cond = 0
    if pos.entry_liq > 0 and tok.liquidity_usd >= pos.entry_liq:
        cond += 1                                   # liquidity deepening
    if (tok.vol_m5 or 0) > 0 and tok.buy_ratio_m5 >= 0.5:
        cond += 1                                   # buyers still arriving
    if (tok.tape_organic or 0) >= 40:
        cond += 1                                   # organic tape (unknown≠pass)
    if (tok.meta_heat or 0) > 0:
        cond += 1                                   # riding the meta
    if wave_verdict == "real_theme":
        cond += 1                                   # narrative confirmed
    veto = wave_verdict in ("spam", "avoid", "exit_risk")
    return cond, veto


def record_path(pos, now: float, price: float):
    """Sparse price-path sampling on every priced tick: new-peak prints
    always land; otherwise one sample per PATH_MIN_GAP_S. At the cap the
    series is uniformly halved — old history coarsens, never truncates."""
    p = pos.path
    if not p or now - p[-1][0] >= PATH_MIN_GAP_S or price > pos.peak_price:
        p.append((round(now, 1), price))
        if len(p) > PATH_MAX_SAMPLES:
            p[:] = p[::2]


class Shadow:
    """Phantom-tracks every signal so the tool can prove (or disprove) itself."""

    def __init__(self, persist_path: str | None = None, *, persist: bool = True):
        self.persist_path = persist_path
        self.persist = bool(persist)
        self.passive = bool(persist_path and not self.persist)
        self.db_path = (os.path.join(os.path.dirname(persist_path),
                                     "shadow-evidence.sqlite")
                        if persist_path else None)
        self.store = (ShadowEvidenceStore(self.db_path, persist_path,
                                          writable=True)
                      if persist_path and self.persist else None)
        self.marks: list[dict] = (
            self.store.recent_marks(SHADOW_MAX) if self.store
            else load_export_tail(persist_path, SHADOW_MAX)
            if self.passive else [])
        # optional Token -> dict provider (Trader.coin_stamps): composite
        # record-only stamps merged into every mark's features. Fail-open —
        # a stamper error must never cost the mark itself.
        self.stamper = None
        # offline learned scorer (scripts/train-scorer.py output) lives next
        # to the evidence file; learnscore's cache makes a missing model cost
        # one failed os.stat per mark — no model is ever in the hot path
        self.learn_path = (os.path.join(os.path.dirname(persist_path),
                                        "learned-scorer.json")
                           if persist_path else None)

    def _persist(self, m: dict, **extra):
        """Append a finished mark to the evidence file. The RAM window spans
        ~9h at live volume (SHADOW_MAX) — without this, every non-launch
        kind's track record evaporated before weekly reviews could read it."""
        if self.store is not None:
            self.store.flush_exports()
            return
        if not self.persist_path or m.get("_saved"):
            return
        m["_saved"] = 1
        try:
            with open(self.persist_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({**m, **extra}) + "\n")
        except OSError:
            pass                    # evidence write never blocks trading

    def mark(self, kind: str, tok: Token,
             extra: dict | None = None,
             observed_at: float | None = None) -> dict | None:
        """Returns the appended mark, or None (dedupe / no price). Callers
        must use the return value — `len(self.marks)` is NOT a success
        signal, because a full window evicts one row per append and the
        length never grows (the kolbook lost every attribution to that)."""
        if self.passive:
            return None
        now = time.time() if observed_at is None else float(observed_at)
        if self.store is not None:
            if not self.persist or self.store.is_duplicate(tok.mint, kind, now):
                return None
        else:
            for m in self.marks:
                if (m["mint"] == tok.mint and m["kind"] == kind
                        and now - m["t0"] < 6 * 3600):
                    return None
        if tok.price_usd:
            # full feature snapshot rides along: this is the training data the
            # learned scorer fits on — recorded from day one
            f = {"score": tok.score, "safety": tok.safety,
                 "mom": tok.momentum,
                 "liq": round(tok.liquidity_usd),
                 "vol5": round(tok.vol_m5),
                 "age": round(tok.age_min or -1, 1),
                 # graduation-aware age rides along so next week's numbers
                 # can compare birth-age vs graduation-age cohorts
                 "trade_age": round(tok.trade_age_min or -1, 1),
                 "age_src": "grad" if tok.graduated_at else "birth",
                 "br": round(tok.buy_ratio_m5, 3),
                 "trip": tok.roundtrip_pct,
                 "tape": tok.tape_organic,
                 "tape_src": tok.tape_src,
                 "rug": tok.rug_score,
                 "src": len(tok.sources),
                 "shake": tok.shakeout,
                 "whale": tok.whale_buy,
                 "phase": tok.phase,
                 "whale_net": tok.whale_net_sol,
                 "large_buyers": tok.large_buyers,
                 "meta": tok.meta_heat,
                 "utc_h": time.gmtime(now).tm_hour,
                 "confl": tok.confluence,   # sure-shot moment reading
                 "trend": tok.trend}
            if extra:
                f.update(extra)     # caller-specific evidence rides along
            if self.stamper is not None:
                try:
                    f.update(self.stamper(tok) or {})
                except Exception:
                    pass            # stamps never cost the mark
            # the offline model's prediction rides along too (None until a
            # model exists) so every mark pairs prediction with reality —
            # the model-vs-scorer comparison reads straight off the ledger
            f["mlp"] = learnscore.probability(f, self.learn_path)
            m = {"mint": tok.mint, "symbol": tok.symbol,
                 "kind": kind, "t0": now, "p0": tok.price_usd,
                 "p15": None, "p60": None, "p240": None,
                 "f": f}
            normalize_mark(m)
            if self.store is not None:
                m = self.store.insert_mark(m)
                if m is None:
                    return None
            self.marks.append(m)
            self._evict_if_full()
            return m
        return None

    def mark_price(self, kind: str, mint: str, symbol: str, price: float,
                   extra: dict | None = None,
                   observed_at: float | None = None) -> dict | None:
        """Bare mark for post-exit paths (no Token in hand): p0 is the given
        price, so p15/p60/p240 vs p0 read directly as 'what happened after
        we sold'. Same dedupe, eviction and return contract as mark()."""
        if self.passive or not price:
            return None
        now = time.time() if observed_at is None else float(observed_at)
        if self.store is not None:
            if not self.persist or self.store.is_duplicate(mint, kind, now):
                return None
        else:
            for m in self.marks:
                if (m["mint"] == mint and m["kind"] == kind
                        and now - m["t0"] < 6 * 3600):
                    return None
        m = {"mint": mint, "symbol": symbol, "kind": kind,
             "t0": now, "p0": price,
             "p15": None, "p60": None, "p240": None,
             "f": dict(extra or {})}
        normalize_mark(m)
        if self.store is not None:
            m = self.store.insert_mark(m)
            if m is None:
                return None
        self.marks.append(m)
        self._evict_if_full()
        return m

    def rebase_entry_mark(self, mint: str, jup_price: float,
                          window_s: float = 120.0):
        """Entry-class honesty (pricing era 2): a mark minted moments before
        an actual entry re-bases its p0 to the routed Jupiter price the entry
        booked, so lane studies compare against the same honest mark the book
        uses. The old feed p0 rides along as f.p0_feed with f.p0_src stamped;
        marks never rebased carry no p0_src (absence = feed print, same
        labeling convention as the era stamp). Checkpoint fills (p15/p60/
        p240) stay feed-based — they are comparative, all kinds share them."""
        if self.passive or not jup_price:
            return 0
        now = time.time()
        if self.store is not None:
            changed = self.store.rebase(mint, jup_price, now, window_s)
            changed_set = set(changed)
            for idx, mark in enumerate(self.marks):
                if mark.get("mark_id") in changed_set:
                    refreshed = self.store.get_mark(mark["mark_id"])
                    mark.clear()
                    mark.update(refreshed)
                    self.marks[idx] = mark
            return len(changed)
        changed = 0
        for m in self.marks:
            if (m["mint"] == mint and now - m["t0"] <= window_s
                    and m["p15"] is None
                    and not m["f"].get("p0_src")):
                m["f"]["p0_feed"] = m["p0"]
                m["f"]["p0_src"] = "jup"
                m["p0"] = jup_price
                changed += 1
        return changed

    def _evict_if_full(self):
        if len(self.marks) > SHADOW_MAX:
            if self.store is not None:
                # SQLite owns every pending checkpoint. RAM is only a recent
                # compatibility view, so count eviction cannot lose evidence.
                del self.marks[0]
                return
            # evict fully-scored oldest first — an unscored mark is the
            # ledger's future evidence and must reach +4h before dropping
            done = [i for i, m in enumerate(self.marks)
                    if mark_terminal(m)]
            if done:
                del self.marks[done[0]]
            else:
                self._persist(self.marks[0], evicted_unscored=1)
                del self.marks[0]

    def pending_mints(self) -> set[str]:
        if self.store is not None:
            return self.store.pending_mints()
        return {m["mint"] for m in self.marks
                if any(outcome_status(m, key) == PENDING
                       for key in CHECKPOINTS)}

    def fill(self, prices: dict[str, float], *, attempted_mints=None,
             dead_mints=None, source="scanner", observed_at=None) -> int:
        if self.passive:
            return 0
        now = time.time() if observed_at is None else float(observed_at)
        attempted = set(prices if attempted_mints is None else attempted_mints)
        dead = set(dead_mints or ())
        if dead and not valid_dead_provenance(source, "verified-no-route"):
            raise ValueError("dead outcomes require verified router provenance")
        if self.store is not None:
            if not self.persist:
                return 0
            changed = self.store.fill(
                prices, attempted_mints=attempted, dead_mints=dead,
                source=source, observed_at=now)
            self.marks = self.store.recent_marks(SHADOW_MAX)
            if changed:
                self.store.flush_exports()
            return changed
        changed = 0
        for m in self.marks:
            normalize_mark(m)
            mint = m["mint"]
            for key, delay in CHECKPOINTS.items():
                target = m["t0"] + delay
                if outcome_status(m, key) != PENDING or now < target:
                    continue
                price = valid_price(prices.get(mint))
                late = now > target + LIVE_MAX_LATE_S
                if late:
                    set_outcome(
                        m, key, UNKNOWN, source=source, observed_at=now,
                        reason=("provider-missing" if mint in attempted
                                else "fill-backlog"))
                    changed += 1
                elif price is not None:
                    set_outcome(m, key, PRICED, price=price,
                                source=source, observed_at=now)
                    changed += 1
                elif mint in dead:
                    set_outcome(m, key, DEAD, source=source,
                                observed_at=now, reason="verified-no-route")
                    changed += 1
            if mark_terminal(m) and not m.get("_saved"):
                self._persist(m)
        return changed

    def recent_hit_rate(self, kinds=("green", "fresh-green"),
                        lookback: int = 12,
                        path_aware: bool = False) -> tuple[float, int]:
        """Hit rate over the most recent `lookback` scored signals — the live
        market-regime reading. Returns (rate, sample_count).

        A verified dead p60 is a MISS; unknown outcomes stay out of the gate.

        path_aware: a hit needs p60 AND p240 above entry. A p60 point-sample
        lands on the spike of a spike-then-dump and held the fresh-green gate
        open at "75%" through the 2026-07-12 relaunch bleed; requiring the 4h
        checkpoint too costs sample lag but reads the path, not the instant."""
        if self.store is not None:
            return self.store.recent_hit_rate(kinds, lookback, path_aware)
        rows = sorted((m for m in self.marks
                       if m["kind"] in kinds
                       and (not self.passive or m.get("evidence_era")
                            == ACTIVE_EVIDENCE_ERA)
                       and outcome_status(m, "p60") in (PRICED, DEAD)
                       and (not path_aware or outcome_status(m, "p240")
                            in (PRICED, DEAD))),
                      key=lambda m: m["t0"])[-lookback:]
        if not rows:
            return 0.5, 0
        if path_aware:
            hits = sum(1 for m in rows
                       if m["p60"] > m["p0"] and m["p240"] > m["p0"])
        else:
            hits = sum(1 for m in rows if m["p60"] > m["p0"])
        return hits / len(rows), len(rows)

    def stats(self) -> dict:
        if self.store is not None:
            return self.store.stats()
        out = {}
        eligible = [m for m in self.marks
                    if not self.passive or m.get("evidence_era")
                    == ACTIVE_EVIDENCE_ERA]
        for kind in sorted({m["kind"] for m in eligible}):
            rows = [m for m in eligible
                    if m["kind"] == kind
                    and outcome_status(m, "p60") in (PRICED, DEAD)]
            if not rows:
                out[kind] = {"n": 0}
                continue
            rets = sorted((m["p60"] / m["p0"] - 1) * 100 for m in rows)
            out[kind] = {
                "n": len(rows),
                "hit_rate_60m": round(sum(r > 0 for r in rets) / len(rows), 2),
                "median_60m_pct": round(rets[len(rets) // 2], 1),
            }
        return out

    def amend(self, mark: dict | str | None, extra: dict) -> bool:
        if self.passive or mark is None:
            return False
        mark_id = mark if isinstance(mark, str) else mark.get("mark_id")
        if self.store is None:
            if isinstance(mark, dict):
                mark.setdefault("f", {}).update(extra)
                return True
            return False
        if not mark_id or not self.store.amend(mark_id, extra):
            return False
        for idx, cached in enumerate(self.marks):
            if cached.get("mark_id") == mark_id:
                refreshed = self.store.get_mark(mark_id)
                self.marks[idx] = refreshed
                if isinstance(mark, dict):
                    mark.clear()
                    mark.update(refreshed)
                break
        return True

    def get_mark(self, mark_id: str) -> dict | None:
        if self.store is not None:
            return self.store.get_mark(mark_id)
        return next((m for m in self.marks if m.get("mark_id") == mark_id), None)

    def get_latest(self, mint: str, kind: str) -> dict | None:
        if self.store is not None:
            return self.store.get_latest(mint, kind)
        rows = [m for m in self.marks
                if m.get("mint") == mint and m.get("kind") == kind]
        return max(rows, key=lambda m: m.get("t0", 0)) if rows else None

    def has_recent(self, mint: str, kind: str, since: float) -> bool:
        if self.store is not None:
            return self.store.has_recent(mint, kind, since)
        return any(m.get("mint") == mint and m.get("kind") == kind
                   and float(m.get("t0") or 0) >= since
                   and (not self.passive or m.get("evidence_era")
                        == ACTIVE_EVIDENCE_ERA)
                   for m in self.marks)

    def migrate_state(self, marks: list[dict]) -> int:
        if self.passive:
            return 0
        if self.store is None:
            self.marks = [normalize_mark(m) for m in marks][-SHADOW_MAX:]
            return len(self.marks)
        if not self.persist:
            return 0
        inserted = self.store.migrate_state(marks)
        self.marks = self.store.recent_marks(SHADOW_MAX)
        return inserted

    def claim_due(self, *, now: float | None = None, limit: int = 50,
                  lane: str = "shadow"):
        if self.store is None:
            return None
        return self.store.claim_due(time.time() if now is None else now,
                                    limit=limit, lane=lane)

    def fill_claim(self, claim_id: str, prices: dict[str, float], *,
                   attempted_mints=None, dead_mints=None, source="scanner",
                   observed_at=None) -> int:
        if self.store is None or not self.persist:
            return 0
        now = time.time() if observed_at is None else float(observed_at)
        changed = self.store.fill_claim(
            claim_id, prices, attempted_mints=attempted_mints,
            dead_mints=dead_mints, source=source, observed_at=now)
        self.marks = self.store.recent_marks(SHADOW_MAX)
        if changed:
            self.store.flush_exports()
        if changed:
            self.store.prune_terminal(now, TERMINAL_RETENTION_S,
                                      daily_throttle=True)
        return changed

    def expire_unattempted(self, *, now: float | None = None) -> int:
        if self.store is None or not self.persist:
            return 0
        now = time.time() if now is None else float(now)
        changed = self.store.expire_unattempted(now)
        if changed:
            self.marks = self.store.recent_marks(SHADOW_MAX)
            self.store.flush_exports()
        return changed

    def force_outcome(self, mark: dict | str, checkpoint: str, *, price: float,
                      observed_at: float) -> bool:
        if self.passive:
            return False
        mark_id = mark if isinstance(mark, str) else mark.get("mark_id")
        if self.store is None or not mark_id:
            if isinstance(mark, dict):
                set_outcome(mark, checkpoint, PRICED, price=price,
                            source="test", observed_at=observed_at)
                return True
            return False
        ok = self.store.force_outcome(mark_id, checkpoint, price=price,
                                      observed_at=observed_at)
        self.marks = self.store.recent_marks(SHADOW_MAX)
        return ok

    def flush_exports(self) -> int:
        return self.store.flush_exports() if self.store is not None else 0

    def prune_terminal(self, *, now: float | None = None,
                       retention_s: float = TERMINAL_RETENTION_S) -> int:
        if self.store is None or not self.persist:
            return 0
        return self.store.prune_terminal(
            time.time() if now is None else float(now), retention_s)

    def close(self):
        if self.store is not None:
            self.store.close()


class Trader:
    def __init__(self, cfg, data_dir: str, executor=None,
                 resolve_token=None, log=None, clusters=None, audit=None,
                 *, persist: bool = True):
        self.cfg = cfg
        # Must be known BEFORE _load(): a passive dashboard may observe crash
        # intents, but only the watch daemon is allowed to reconcile or write.
        self.persist = bool(persist)
        self.executor = executor            # None = paper trading
        self.resolve_token = resolve_token  # async mint -> Token (deep check)
        # App wires Rpc.mint_info. Legacy bags without a captured decimals
        # stamp must resolve this authoritatively; guessing 6 can quote the
        # wrong quantity by 1,000x.
        self.mint_info = None
        # App wires Rpc.get_accounts_b64 (1A breach fix 2026-08-30): the
        # legacy-decimals BACKLOG resolves through ONE batched account
        # read (100 mints per protocol call) at the top of every
        # maintenance refresh — 163 missing decimals cost 163 sequential
        # paced mint_info calls and no epoch could ever fit them (live:
        # 6 starts, 5 timeouts, 0 completions). mint_info stays the
        # single-bag path for user-initiated closes only.
        self.batch_accounts = None
        # one-shot soft deadline the app arms before a maintenance
        # refresh (attribute seam: nine test doubles keep their 3-arg
        # refresh signature); consumed at refresh start
        self.maintenance_deadline_s = None
        # one-shot EPOCH soft deadline (absolute time.monotonic instant,
        # same attribute seam): the always-reach-the-save governor. Past
        # it refresh skips its pre-sweep phases by name and the exit
        # sweep composes down to the time left (floored); None = ungoverned
        self.maintenance_soft_deadline_mono = None
        self.last_maintenance_remainder: dict = {}
        # hang-hunt breadcrumb (2026-08-30): app wires MaintenancePhase;
        # refresh marks each phase and labels each cheap await so a
        # timeout row can name what was running
        self.maintenance_phase = None
        self.price_observer = None       # daemon-only passive candle sink
        self.log = log or (lambda *_: None)
        self.clusters = clusters            # Clusters or None
        self.audit = audit or NullAudit()
        self.data_dir = data_dir
        self.positions: dict[str, Position] = {}
        self.closed: list[Position] = []
        self.shadow = Shadow(os.path.join(data_dir, "shadow-scored.jsonl"),
                             persist=self.persist)
        from .insiderflow import InsiderFlow     # holder-table flow tracker
        self.insiderflow = InsiderFlow(
            os.path.join(data_dir, "insider-flow.json"))
        # daemon appends 1 JSON line per held-coin flow-alert edge; the
        # discord pusher tails it alongside the ledger
        self._alerts_path = os.path.join(data_dir, "discord-alerts.jsonl")
        self._flow_alert_at: dict[str, float] = {}   # mint -> last alert ts
        from .ghost import Ghost                 # paper-on-paper A/B sidecar
        self.ghost = Ghost(cfg, data_dir, self.log)
        from .waves import WaveBook              # narrative verdicts (LLM-fed)
        self.wavebook = WaveBook(os.path.join(data_dir, "wave-book.json"))
        from .ag_stamps import AgStamps          # experiment 3: record-only
        self.ag = AgStamps(data_dir)             # app seeds it before loops
        from .devintel import DevIntel           # experiment 4: record-only
        self.devintel = DevIntel(data_dir)       # app seeds + wires launches
        self.x_first = None                      # experiment 5: app wires
                                                 # KolBook.x_first_state
        from .x_heat import XHeat                # x_heat evidence field:
        self.xheat = XHeat()                     # mention-velocity top-marker
                                                 # sample (app seeds, kolbook
                                                 # feeds; record-only)
        from .proregistry import ProRegistry     # named unfair-player lists
        self.proreg = ProRegistry(data_dir)      # (record-only pro stamp)
        self.launches = None                     # app wires launchlane
                                                 # .launches.get for the
                                                 # taint/pro stamps
        # every shadow mark of every kind carries the composite stamps
        # (mooner_score / whale_flow / launch_taint / pro_buyers_30m) —
        # one injection point instead of touching each mark call site
        self.shadow.stamper = self.coin_stamps
        if self.persist and getattr(cfg.exits, "whale_contract", False):
            # two-contract exit system clock: starts the first time the
            # daemon runs with the flag on. The verdict date is FIXED at
            # 2026-08-18 — aligned with the pre-registered mooner re-run
            # (the score that promotes is the score under re-test), so
            # verdict_days is whatever remains from first light.
            p = os.path.join(data_dir, "whale-ab-started.json")
            if not os.path.exists(p):
                try:
                    os.makedirs(data_dir, exist_ok=True)
                    _v = time.mktime(time.strptime("2026-08-18", "%Y-%m-%d"))
                    with open(p, "w", encoding="utf-8") as fh:
                        json.dump({"experiment": "whale-ab",
                                   "started_at": time.time(),
                                   "verdict_date": "2026-08-18",
                                   "verdict_days": max(1, round(
                                       (_v - time.time()) / 86400))}, fh)
                except OSError:
                    pass                         # clock is telemetry, never fatal
        self._symbol_words: dict[str, list] = {}
        self.conviction = ConvictionEngine(cfg)
        # seam #1, off unless v2.blocked_gate; log wired so a stale/missing
        # blocked.json alerts loudly instead of failing open in silence
        # (08-04 hardening — behavior unchanged, visibility only)
        self.v2gate = BlockedGate(cfg, log=self.log)
        # mint -> wallet -> (ts, sol): the buy's SOL rides in the tuple so
        # crowd-in sizing can read the window's tracked-SOL sum without a
        # parallel structure (per wallet the LATEST in-window buy is kept)
        self.recent_buys: dict[str, dict[str, tuple[float, float]]] = {}
        # sensor (watch-only) buys in the same quorum window — they can
        # COMPLETE a convergence pair alongside a roster leader, but never
        # trigger a solo copy (copy.sensor_quorum). mint -> wallet -> (ts, sol)
        self.sensor_buys: dict[str, dict[str, tuple[float, float]]] = {}
        self.sensor_roles: dict[str, dict[str, str]] = {}
        # throttle the sensor-only-quorum shadow mark to once per mint/window
        self._sensor_only_marked: dict[str, float] = {}
        # wide-window convergence bookkeeping (measurement only, feature-flag
        # copy.convergence_window_wide_min) — same shape as recent_buys
        self.recent_buys_wide: dict[str, dict[str, float]] = {}
        # slip/chase skips under watch for a second look (RAM only — a
        # restart mid-watch just forfeits that one re-entry)
        self.second_look: dict[str, dict] = {}    # mint -> {leader_px, t, wallet}
        self.last_price_at: dict[str, float] = {}            # mint -> ts (reaper)
        # Category 3 part 6a: the provenance of the mark a tick is running
        # the exit ladder on (set by tick(), cleared after) — the close row
        # and the trade/exit-mark audit row name the source that fired
        self._mark_fired: dict[str, dict] = {}
        self.taps_stats = None                               # app wires (part 6)
        self.last_route_check: dict[str, float] = {}         # mint -> ts (route stop)
        self.route_strikes: dict[str, int] = {}              # mint -> consecutive thin quotes
        # mint -> (realizable $/token, ts): the route-stop check's own-size
        # Jupiter quote, cached so an event-driven close moments later reuses
        # the freshest realizable price instead of a second fetch (era 2)
        self._route_px: dict[str, tuple[float, float]] = {}
        # Whole-position quotes supplied by the Jupiter priority loop. The
        # route-stop consumes these only when quantity and age still match.
        self._primed_route_quotes: dict[str, tuple[int, dict, float]] = {}
        # mint -> monotonic ts of its last completed-or-skipped maintenance
        # exit pass; orders the sweep least-recently-served so a budget
        # stop can never starve the tail of the book (RAM only)
        self._exit_pass_served: dict[str, float] = {}
        # mint -> monotonic ts of its last attempted (admitted-or-
        # skipped) maintenance bag probe; orders the budgeted probe loop
        # least-recently-probed so a budget stop can never starve the
        # tail of the bag book (RAM only, GC'd when a bag closes)
        self._bag_probe_served: dict[str, float] = {}
        self.recently_closed: dict[str, float] = {}
        # post-rug re-buy ban: mint -> [close_ts, exit_reason]. A rug-class
        # exit (RUG_EXIT_REASONS) bans re-buying the mint for
        # exits.rug_reentry_ban_h hours across EVERY lane — including the
        # pile-in override, which bypasses the 1h cooldown above (GE
        # 2026-07-28: liquidity-rug exit re-bought by convergence 6 min
        # later, -$18.96). Persisted: a restart must not lift a safety ban.
        self.rug_banned: dict[str, list] = {}
        # ticker-level relaunch guard: fresh-green LOSSES block the SYMBOL,
        # not just the mint — relaunch waves mint a fresh address every time
        self.fresh_symbol_block: dict[str, float] = {}
        # mint -> [loss timestamps]: losing momentum-fade closes inside
        # FADE_CHURN_WINDOW_S; at fade_churn_max_losses the mint is blocked
        # for the experiment lanes (proven-wallet lanes are exempt)
        self.fade_losses: dict[str, list[float]] = {}
        self.leader_stats: dict[str, list] = {}   # leader -> [[ts, pnl_usd] x8]
        # part 4a: the copy grade per leader (copygrade.grade_leader rows),
        # set by the app from the roster at start and after every walk of
        # the ledger; the gate refuses a row whose `passed` is False
        self.copy_grades: dict[str, dict] = {}
        # slow lane: wallets from data/slow-tracked.json (app syncs the set);
        # their buys route to on_slow_event, never the fast copy path
        self.slow_leaders: set[str] = set()
        self._slow_regime_ok = True               # log transitions once
        # leader-keep (ghost A/B): app wires a live hands lookup over the
        # scout store; default "unknown" never grades diamond. The trigger
        # buy's token size seeds the ghost's leader-flow bookkeeping —
        # recorded here because the wallet event is gone by open() time.
        self.hands_lookup = lambda w: ""
        # concentration sizing: app wires a live roster-row lookup (same store
        # as hands_lookup) so lane_size_mult can read tier + hands; default
        # None -> every leader sizes 1x (no behavior change unwired).
        self._leader_row = None
        # C5 cohort tagging (scout.cohort_tagging): app wires a leader ->
        # cohort lookup ("incumbent"/"plan"/"other") over the live store +
        # deploy marker; every copy open/close row then carries its
        # leader's source cohort — the overhaul's pre-registered verdict
        # instrument. None = unwired = no stamp, rows byte-identical.
        self.cohort_lookup = None
        self._leader_buy_tokens: dict[tuple, tuple] = {}  # (mint,w) -> (qty,ts)
        self._inflight: set[str] = set()          # mints mid-open/close
        self._opening: set[str] = set()           # entries in flight (slot cap)
        self.fees = None            # PriorityFees (fees.priority_estimate):
                                    # recommended fee recorded on every fill
        self.launch_birth = None    # callable mint -> create-time epoch from
                                    # the launch lane's LIVE watch map (app
                                    # wires it) — the newborn gate's clock
        self.day_reserved_sol = 0.0               # budget held by in-flight buys
        self._budget_refusals: dict[str, float] = {}  # mint -> last audit ts
        self._ledger_totals_cache: dict[str, tuple] = {}  # per-file P&L sums
        self._ledger_rows_cache: dict[str, tuple] = {}    # per-file trade rows
        self._day_lane_cache: tuple | None = None         # (stamp, lanes)
        self._log_once_at: dict[tuple, float] = {}        # feed line dedupe
        self.micro_bags: dict[str, dict] = {}   # trailed remainders (paper)
        # lifetime realized P&L from closed micro-bags: bags leave the
        # position book at keep time, so their money lives NOWHERE in
        # positions/closed — without this accumulator the retained
        # fallback and the equity curve silently drop every bag close
        self.bag_realized_total = 0.0
        # third-strike: mint -> [open ts, STRIKE_WINDOW_S rolling]. The bot's
        # own repeated attraction is the strongest runner tell on record
        # (miss audit 08-04: 5+ opens = 21.4% runners vs 0.3% single-open;
        # CATE 20 opens/$4.50 taken on a 2,468x, YOTS 13 opens/+$24 on 14.8x)
        self.strike_opens: dict[str, list[float]] = {}
        # B-key holder ledger: per-HELD-mint rolling (t, holders) readings
        # so the growth leg can read +25%/+100 over 1.5-3h at any exit
        # tick. Fed free from the token's GMGN holder count; persisted so
        # a restart keeps the trend readable within one refresh.
        self.holder_hist: dict[str, list] = {}
        # split of bag_realized_total so reports can judge the two bag
        # classes separately (total keeps carrying BOTH for equity math)
        self.bag_realized_third_strike = 0.0
        self._hold_flow: dict[str, dict] = {}   # mint -> wallet -> [bought, net]
        # Stable live-operation IDs already reflected in trader_state.json.
        # This is the exactly-once fence for a restart after state save but
        # before the operation journal's final `booked` fsync.
        self._live_booked_ops: set[str] = set()
        # cold attack A3.2 (2026-09-21, round 4): the belt under the
        # tracker's seen window — a chain event this trader already took
        # (wallet, sig, mint, side) is never evaluated twice, in one
        # process or across a restart that replays a stale window.
        # Bounded, newest last, persisted with the state.
        self._booked_events: OrderedDict[str, None] = OrderedDict()
        self._regime_ok = True                                # log transitions once
        self.conv_scores: dict[str, float] = {}              # mint -> live conviction
        self.equity: list = []                                # [(ts, total pnl usd)]
        self._last_eq = 0.0
        # re-look lane (4th trigger) + exploration probes: per-day counters,
        # reset with the trading day; relook_last enforces one entry per mint
        # per 24h. Persisted (a restart must not refill the daily budget).
        self.relook_count = 0
        self.relook_last: dict[str, float] = {}   # mint -> last re-look entry ts
        self.accum_count = 0                      # accum-confluence lane/day
        self.accum_last: dict[str, float] = {}
        # pile-in override (the Jimothy fix): rolling 60-min book of every
        # proven-wallet buy per mint — roster AND sensor — so accumulated
        # team evidence can punch through the ops gates that refuse each
        # buy one at a time. Counters persist (restart must not refill).
        self.conviction_buys: dict[str, dict[str, tuple[float, bool]]] = {}
        self.conviction_last: dict[str, float] = {}  # mint -> last override ts
        self.conviction_count = 0                    # overrides fired today
        self.explore_counts: dict[str, int] = {}  # lane -> probes taken today
        # mints a copy/strategy path refused for safety/authorities — the
        # re-look "cleaned" branch re-enters them if they later green with
        # authorities burned (RAM: a re-look missed on restart is not money)
        self.authority_rejects: dict[str, float] = {}
        self.day = str(date.today())
        self.day_spent_sol = 0.0
        self.day_realized_usd = 0.0
        # Included in PAPER reporting, excluded from the LIVE loss breaker.
        self.day_paper_bag_realized_usd = 0.0
        self.overall_spent_sol = 0.0
        self.overall_spent_usd = 0.0
        self.consec_losses = 0
        self.cooldown_until = 0.0
        # `_load()` may save while healing a separate close journal. Bag
        # checkpoints cannot be folded until their own replay has run.
        self._bag_probe_replay_ready = False
        self.state_load = self._load()
        if (self.persist
                and self.state_load.status is TraderStateStatus.VALID):
            self._replay_bag_probe_checkpoints()
        self._bag_probe_replay_ready = True

    # ------------------------------------------------------------ persistence

    def _log_once(self, key: tuple, msg: str, every_s: float = 300.0):
        """Rate-limit repeat-y feed lines (same mint, same story) to one per
        window — the full detail always lands in the audit trail anyway."""
        now = time.time()
        if now - self._log_once_at.get(key, 0.0) < every_s:
            return
        self._log_once_at[key] = now
        if len(self._log_once_at) > 2000:
            cutoff = now - every_s
            self._log_once_at = {k: t for k, t in self._log_once_at.items()
                                 if t > cutoff}
        self.log(msg)

    def _transfer_test_failed(self, wallet: str) -> str:
        """Copyability is judged on OUR fills, not the leader's record: if
        copying this leader lost >= transfer_test_max_loss_usd over >=
        transfer_test_min_closes closes inside the trailing window, stop
        copying him entirely — no half-size, no redemption on one winner.
        (AGpLGB: -$104 over 40 closes in 7d while his own chain record
        kept him streamed.) Revalidation of HIS record stays untouched;
        shadow marks keep scoring him for a comeback case."""
        c = self.cfg.copy
        max_loss = float(getattr(c, "transfer_test_max_loss_usd", 0.0) or 0.0)
        if max_loss <= 0:
            return ""
        window_d = float(getattr(c, "transfer_test_window_d", 7.0))
        cutoff = time.time() - window_d * 86400
        rows = [(t, p) for t, p in (self.leader_stats.get(wallet) or [])
                if t >= cutoff]
        if len(rows) < int(getattr(c, "transfer_test_min_closes", 10)):
            return ""
        total = sum(p for _t, p in rows)
        if total > -max_loss:
            return ""
        return (f"copying lost ${-total:.0f} over {len(rows)} closes "
                f"in {window_d:.0f}d")

    def _leader_muted(self, wallet: str) -> str:
        """A leader whose last K copies ALL lost money is muted for a while:
        their fills may be profitable for them, but copyability is measured
        on OUR fills. Timed redemption; shadow marks keep collecting evidence."""
        c = self.cfg.copy
        k = int(c.mute_after_losses)
        rows = (self.leader_stats.get(wallet) or [])[-k:]
        if len(rows) < k or any(pnl >= 0 for _, pnl in rows):
            return ""
        if time.time() - rows[-1][0] >= c.mute_hours * 3600:
            return ""
        return f"{k} straight losing copies"

    def _leader_banned(self, wallet: str) -> bool:
        """Owner blocklist (approved 2026-08-14): copy.banned_leaders wallets
        are stripped of lead/booking/trigger rights for measured copy bleed
        (FVVazf/BbH4yD/7BNaxx — $307.12 of the $308 known bleeder dollars,
        license backtest 08-13). They stay tracked, watched, graded and
        QUORUM-COUNTED — only an entry in their name is refused. Unlike the
        timed mute, the ban is checked ABOVE the convergence fork, which the
        mute never sees (BbH4 led 23 convergence entries for −$125.71 AFTER
        its transfer-test fire). Empty list = legacy."""
        wallets = getattr(self.cfg.copy, "banned_leaders", None) or ()
        return bool(wallet) and wallet in wallets

    def _leader_copy_gate(self, wallet: str) -> tuple[str, str, float]:
        """ONE safety check for every lane that books an entry in a
        leader's name (Category 3 part 4c, owner 2026-09-25). Returns
        (reason, detail, size_mult): ("", "", 1.0) = clean;
        ("transfer-test", why, 0.0) = refuse, no size compromise;
        ("leader-muted", why, m) = ride at m (0 = refuse). Until 09-25 the
        transfer test and the mute ran only `if not convergence:` —
        convergence was 3,814 of 5,360 copied positions and 93% of the
        losses, at 3x stake, and only the hand-written banned_leaders list
        (the owner's manual override, still checked first) covered it."""
        graded = self._copy_grade_failed(wallet)
        if graded:
            return "copy-grade", graded, 0.0
        failed = self._transfer_test_failed(wallet)
        if failed:
            return "transfer-test", failed, 0.0
        muted = self._leader_muted(wallet)
        if muted:
            return ("leader-muted", muted,
                    float(getattr(self.cfg.copy, "muted_size_mult", 0.5)))
        return "", "", 1.0

    def _copy_grade_failed(self, wallet: str) -> str:
        """Part 4a: the report card built from OUR fills (copygrade.py).
        A row whose `passed` is False refuses the leader in every lane,
        demoted or not; a small sample (None) or a pass changes nothing."""
        g = self.copy_grades.get(wallet) if wallet else None
        if not isinstance(g, dict) or g.get("passed") is not False:
            return ""
        return str(g.get("reason") or g.get("why") or "copy grade failed")

    def _leader_can_book(self, wallet: str) -> bool:
        """A booking name a lane may pick when several roster wallets are
        in the window: not banned, not past the copy grade or the
        transfer test."""
        return (not self._leader_banned(wallet)
                and not self._copy_grade_failed(wallet)
                and not self._transfer_test_failed(wallet))

    async def _mark_copy_grade_shadow(self, ev) -> None:
        """A demoted leader is a sensor now: its buys never reach the gate,
        so the copy path leaves the shadow mark here that its way back is
        measured on (copygrade.shadow_marks reads f.leader)."""
        if self.resolve_token is None or ev.side != "BUY":
            return
        try:
            tok = await self.resolve_token(ev.mint)
        except Exception:
            return
        if tok is None:
            return
        self.shadow.mark("copy-muted", tok,
                         extra={"leader": ev.wallet, "gate": "copy-grade"})

    def _quarantine_state(self, path: str, detail: str,
                          status: TraderStateStatus,
                          dropped_rows: int = 0) -> TraderStateLoad:
        writer = self.persist
        stamp = time.strftime("%Y%m%d%H%M%S") + f"-{time.time_ns() % 1_000_000_000:09d}"
        quarantine = path + ".quarantine-" + stamp
        if writer:
            try:
                with open(path, "rb") as src:
                    payload = src.read()
                fd = os.open(quarantine,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    with os.fdopen(fd, "wb") as dst:
                        dst.write(payload)
                        dst.flush()
                        os.fsync(dst.fileno())
                except BaseException:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
                os.chmod(quarantine, 0o600)
            except OSError:
                quarantine = ""
        else:
            quarantine = ""
        self.persist = False
        warning = (f"STATE INTEGRITY {status.value}: {detail}; "
                   "PERSISTENCE DISABLED until deliberate acknowledgement")
        self.log(f"⛔ {warning}")
        if writer:
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                warning_path = os.path.join(
                    self.data_dir, "state-integrity-warnings.jsonl")
                fd = os.open(warning_path,
                             os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"t": round(time.time(), 3),
                                         "status": status.value,
                                         "detail": detail,
                                         "warning": warning,
                                         "quarantine": os.path.basename(
                                             quarantine) if quarantine else "",
                                         "persistence": "disabled"}) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(warning_path, 0o600)
            except OSError:
                pass
        return TraderStateLoad(status, detail, dropped_rows, quarantine)

    def _warn_missing_state(self) -> TraderStateLoad:
        detail = f"{STATE} is missing; paper mode starts fresh"
        warning = (f"STATE INTEGRITY MISSING: {detail}; live trading remains "
                   "blocked until deliberate initialization")
        self.log(f"⚠ {warning}")
        if self.persist:
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                path = os.path.join(self.data_dir,
                                    "state-integrity-warnings.jsonl")
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                             0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"t": round(time.time(), 3),
                                         "status": "MISSING",
                                         "detail": detail,
                                         "warning": warning,
                                         "persistence":
                                         "enabled-paper-only"}) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(path, 0o600)
            except OSError:
                pass
        return TraderStateLoad(TraderStateStatus.MISSING, detail)

    @staticmethod
    def _position_row_valid(row, *, closed: bool = False) -> bool:
        if not isinstance(row, dict):
            return False
        try:
            mint = str(row["mint"])
            entry = float(row["entry_price"])
            qty = float(row["qty"])
            sol = float(row["sol_in"])
            usd = float(row["usd_in"])
            decimals = int(row.get("decimals", 6))
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        return bool(mint and all(math.isfinite(value)
                                 for value in (entry, qty, sol, usd))
                    and entry > 0 and qty >= (0 if closed else 0)
                    and (closed or qty > 0) and sol >= 0 and usd >= 0
                    and 0 <= decimals <= 18)

    @staticmethod
    def _finite_state_number(value) -> bool:
        return (isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value)))

    @classmethod
    def _malformed_auxiliary_state(cls, st: dict) -> list[str]:
        """Validate persisted governor state before any of it is hydrated.

        These collections feed timestamp comparisons and arithmetic during
        construction. Treating one malformed nested value as a harmless
        default can retain a position while silently losing its safety state,
        so the whole snapshot is partial instead.
        """
        bad = []

        def values_are_numbers(name: str) -> None:
            value = st.get(name)
            if value is not None and any(
                    not cls._finite_state_number(item)
                    for item in value.values()):
                bad.append(name)

        for name in ("conv", "relook_last", "conviction_last",
                     "fresh_symbol_block"):
            values_are_numbers(name)

        explore = st.get("explore_counts")
        if explore is not None and any(
                not isinstance(value, int) or isinstance(value, bool)
                or value < 0 for value in explore.values()):
            bad.append("explore_counts")

        for name in ("strike_opens", "fade_losses"):
            groups = st.get(name)
            if groups is not None and any(
                    not isinstance(rows, list)
                    or any(not cls._finite_state_number(item) for item in rows)
                    for rows in groups.values()):
                bad.append(name)

        holder_hist = st.get("holder_hist")
        if holder_hist is not None and any(
                not isinstance(rows, list)
                or any(not isinstance(row, list) or len(row) != 2
                       or not cls._finite_state_number(row[0])
                       or not isinstance(row[1], int)
                       or isinstance(row[1], bool) or row[1] < 0
                       for row in rows)
                for rows in holder_hist.values()):
            bad.append("holder_hist")

        leader_stats = st.get("leader_stats")
        if leader_stats is not None and any(
                not isinstance(rows, list)
                or any(not isinstance(row, list) or len(row) != 2
                       or not cls._finite_state_number(row[0])
                       or not cls._finite_state_number(row[1])
                       for row in rows)
                for rows in leader_stats.values()):
            bad.append("leader_stats")

        rug_banned = st.get("rug_banned")
        if rug_banned is not None and any(
                not isinstance(row, list) or len(row) != 2
                or not cls._finite_state_number(row[0])
                or not isinstance(row[1], str)
                for row in rug_banned.values()):
            bad.append("rug_banned")

        live_ops = st.get("live_booked_ops")
        if live_ops is not None and any(
                not isinstance(operation_id, str) or not operation_id
                for operation_id in live_ops):
            bad.append("live_booked_ops")

        equity = st.get("equity")
        if equity is not None and any(
                not isinstance(row, list) or len(row) != 2
                or not cls._finite_state_number(row[0])
                or not cls._finite_state_number(row[1])
                for row in equity):
            bad.append("equity")

        shadow = st.get("shadow")
        if shadow is not None and any(not isinstance(row, dict)
                                      for row in shadow):
            bad.append("shadow")

        integer_fields = ("relook_count", "conviction_count", "accum_count",
                          "consec_losses")
        for name in integer_fields:
            value = st.get(name)
            if (value is not None
                    and (not isinstance(value, int) or isinstance(value, bool)
                         or value < 0)):
                bad.append(name)
        numeric_fields = ("day_spent_sol", "day_realized_usd",
                          "day_paper_bag_realized_usd",
                          "overall_spent_sol", "overall_spent_usd",
                          "cooldown_until", "bag_realized_total",
                          "bag_realized_third_strike")
        for name in numeric_fields:
            value = st.get(name)
            if value is not None and not cls._finite_state_number(value):
                bad.append(name)

        return sorted(set(bad))

    def _load(self) -> TraderStateLoad:
        path = os.path.join(self.data_dir, STATE)
        if not os.path.exists(path):
            return self._warn_missing_state()
        try:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
        except OSError as exc:
            return self._quarantine_state(
                path, f"state read failed: {exc}", TraderStateStatus.CORRUPT)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return self._quarantine_state(
                path, f"invalid JSON: {exc}", TraderStateStatus.CORRUPT)
        if not isinstance(st, dict):
            return self._quarantine_state(
                path, "state top-level value is not an object",
                TraderStateStatus.CORRUPT)
        if "positions" not in st or "closed" not in st:
            return self._quarantine_state(
                path, "state must explicitly contain positions and closed",
                TraderStateStatus.PARTIAL, 1)
        raw_positions = st["positions"]
        raw_closed = st["closed"]
        if not isinstance(raw_positions, dict) or not isinstance(raw_closed, list):
            return self._quarantine_state(
                path, "positions must be an object and closed must be an array",
                TraderStateStatus.PARTIAL, 1)
        dict_fields = ("conv", "explore_counts", "relook_last",
                       "conviction_last", "micro_bags", "strike_opens",
                       "holder_hist", "leader_stats", "fresh_symbol_block",
                       "fade_losses", "rug_banned")
        list_fields = ("shadow", "equity", "live_booked_ops")
        malformed_aux = [name for name in dict_fields
                         if name in st and not isinstance(st[name], dict)]
        malformed_aux += [name for name in list_fields
                          if name in st and not isinstance(st[name], list)]
        if not malformed_aux:
            malformed_aux = self._malformed_auxiliary_state(st)
        if malformed_aux:
            return self._quarantine_state(
                path, "malformed state field(s): " + ",".join(malformed_aux),
                TraderStateStatus.PARTIAL, len(malformed_aux))
        bad = 0
        for m, p in raw_positions.items():
            try:
                if not self._position_row_valid(p) or str(p.get("mint")) != str(m):
                    raise ValueError("invalid position row")
                self.positions[m] = Position.from_dict(p)
            except (TypeError, ValueError):
                bad += 1
        parsed_closed = []
        for p in raw_closed:
            try:
                if not self._position_row_valid(p, closed=True):
                    raise ValueError("invalid closed row")
                parsed_closed.append(Position.from_dict(p))
            except (TypeError, ValueError):
                bad += 1
        if bad:
            self.positions.clear()
            self.closed.clear()
            load = self._quarantine_state(
                path, f"{bad} unreadable position or closed row(s)",
                TraderStateStatus.PARTIAL, bad)
            return load
        else:
            self.closed.extend(parsed_closed[-200:])
            load = TraderStateLoad(TraderStateStatus.VALID,
                                   "state parsed with zero dropped rows")
        # SQLite is authoritative. Legacy state rows are imported once by
        # fingerprint; passive dashboards never migrate or write.
        self.shadow.migrate_state(st.get("shadow", []) or [])
        self.equity = st.get("equity", []) or []
        self.conv_scores = st.get("conv", {}) or {}
        self._live_booked_ops = set(st.get("live_booked_ops") or [])
        self._booked_events = OrderedDict(
            (str(k), None) for k in (st.get("booked_events") or [])
            if isinstance(k, str))
        day_bag_split_missing = (
            st.get("day") == str(date.today())
            and "day_paper_bag_realized_usd" not in st)
        if st.get("day") == str(date.today()):
            self.day_spent_sol = st.get("day_spent_sol", 0.0)
            self.day_realized_usd = st.get("day_realized_usd", 0.0)
            if "day_paper_bag_realized_usd" in st:
                self.day_paper_bag_realized_usd = float(
                    st.get("day_paper_bag_realized_usd") or 0.0)
            # daily probe budgets only carry over WITHIN the same day — a
            # fresh day resets them (handled in _rollover for a live roll)
            self.relook_count = int(st.get("relook_count", 0) or 0)
            self.explore_counts = dict(st.get("explore_counts", {}) or {})
            self.conviction_count = int(st.get("conviction_count", 0) or 0)
            self.accum_count = int(st.get("accum_count", 0) or 0)
        # per-mint 24h re-look guard survives restarts regardless of day
        cut24 = time.time() - 86400
        self.relook_last = {m: ts for m, ts in
                            (st.get("relook_last") or {}).items()
                            if ts > cut24}
        self.conviction_last = {m: ts for m, ts in
                                (st.get("conviction_last") or {}).items()
                                if ts > cut24}
        self.micro_bags = dict(st.get("micro_bags") or {})
        try:
            self.bag_realized_total = float(st.get("bag_realized_total")
                                            or 0.0)
        except (TypeError, ValueError):
            self.bag_realized_total = 0.0
        try:
            self.bag_realized_third_strike = float(
                st.get("bag_realized_third_strike") or 0.0)
        except (TypeError, ValueError):
            self.bag_realized_third_strike = 0.0
        # third-strike open counts survive restarts (the tell accumulates
        # over days); stale timestamps prune on load
        cut_strike = time.time() - STRIKE_WINDOW_S
        self.strike_opens = {m: keep for m, ts in
                             (st.get("strike_opens") or {}).items()
                             if (keep := [x for x in (ts or [])
                                          if x > cut_strike])}
        # B-key holder ledger survives restarts (the growth leg needs the
        # 1.5-3h-back reading); held mints only, stale readings prune
        cut_hold = time.time() - (WHALE_B_HOLDER_LOOK_S[1]
                                  + WHALE_B_HOLDER_FRESH_S)
        self.holder_hist = {
            m: keep for m, rs in (st.get("holder_hist") or {}).items()
            if m in self.positions
            and (keep := [(float(a), int(b)) for a, b in (rs or [])
                          if float(a) > cut_hold])}
        try:
            self.overall_spent_sol = float(st["overall_spent_sol"])
            self.overall_spent_usd = float(st["overall_spent_usd"])
        except (KeyError, TypeError, ValueError):
            self.overall_spent_sol, self.overall_spent_usd = (
                self._ledger_spent_totals() or self._retained_spent_totals()
            )
        self.consec_losses = st.get("consec_losses", 0)
        self.cooldown_until = st.get("cooldown_until", 0.0)
        self.leader_stats = st.get("leader_stats", {}) or {}
        self.fresh_symbol_block = st.get("fresh_symbol_block", {}) or {}
        # fade-churn history survives restarts (a deploy must not unblock a
        # churning mint); stale entries prune on load
        cut = time.time() - FADE_CHURN_WINDOW_S
        self.fade_losses = {m: keep for m, ts in
                            (st.get("fade_losses") or {}).items()
                            if (keep := [x for x in ts if x > cut])}
        # restored positions get fresh reaper grace: one transient price miss
        # right after a restart must not write a healthy position off at -100%
        now = time.time()
        self.last_price_at = {m: now for m in self.positions}
        # re-entry cooldowns rebuilt from the persisted close book — a deploy
        # restart must not let a leader rebuy walk us straight back into a
        # mint we stopped out of minutes ago
        for p in self.closed:
            ts = float(getattr(p, "closed", 0.0) or 0.0)
            if now - ts < REENTRY_COOLDOWN_S:
                self.recently_closed[p.mint] = ts
        # post-rug re-buy bans survive restarts (safety state is governor
        # state); expired entries prune on load
        self.rug_banned = {m: list(v) for m, v in
                           (st.get("rug_banned") or {}).items()
                           if len(v or []) == 2}
        self.rug_banned = {m: v for m, v in self.rug_banned.items()
                           if self.rug_ban_left_s(m) > 0}
        # heal any close that crashed between its ledger row and save()
        if self.persist and self.executor is None:
            self._reconcile_close_intents()
        if day_bag_split_missing:
            self.day_paper_bag_realized_usd = \
                self._paper_bag_realized_for_day(self.day)
        migrated = (self._migrate_legacy_paper_inventory()
                    if self.persist and self.executor is None else False)
        if (self.persist and self.executor is None
                and (migrated or day_bag_split_missing)):
            self.save(fold_bag_probe_checkpoints=False)
        return load

    def save(self, *, fold_bag_probe_checkpoints: bool = True):
        if not self.persist:
            return
        self._save_state()
        if (fold_bag_probe_checkpoints
                and self._bag_probe_replay_ready
                and self._bag_probe_checkpoints_pending()):
            self._fsync_data_dir()
            self._clear_bag_probe_checkpoints()
        self.insiderflow.save()         # holder-flow state, own file

    def _save_state(self):
        """Atomic: write tmp + rename, so a crash mid-write can never leave a
        half-JSON book behind."""
        if not self.persist:
            return
        os.makedirs(self.data_dir, exist_ok=True)
        st = {"positions": {m: p.as_dict() for m, p in self.positions.items()},
              "closed": [p.as_dict() for p in self.closed[-200:]],
              "equity": self.equity[-288:],
              "conv": self.conv_scores,
              "day": self.day, "day_spent_sol": self.day_spent_sol,
              "day_realized_usd": self.day_realized_usd,
              "day_paper_bag_realized_usd": self.day_paper_bag_realized_usd,
              "overall_spent_sol": self.overall_spent_sol,
              "overall_spent_usd": self.overall_spent_usd,
              "consec_losses": self.consec_losses,
              "cooldown_until": self.cooldown_until,
              "leader_stats": self.leader_stats,
              "fresh_symbol_block": self.fresh_symbol_block,
              "fade_losses": self.fade_losses,
              "relook_count": self.relook_count,
              "explore_counts": self.explore_counts,
              "relook_last": {m: ts for m, ts in self.relook_last.items()
                              if ts > time.time() - 86400},
              "conviction_count": self.conviction_count,
              "conviction_last": {m: ts for m, ts
                                  in self.conviction_last.items()
                                  if ts > time.time() - 86400},
              "micro_bags": self.micro_bags,
              "bag_realized_total": self.bag_realized_total,
              "bag_realized_third_strike": self.bag_realized_third_strike,
              "strike_opens": {m: [x for x in ts
                                   if x > time.time() - STRIKE_WINDOW_S]
                               for m, ts in self.strike_opens.items()
                               if any(x > time.time() - STRIKE_WINDOW_S
                                      for x in ts)},
              "accum_count": self.accum_count,
              "holder_hist": {m: v for m, v in self.holder_hist.items()
                              if m in self.positions and v},
              "live_booked_ops": sorted(self._live_booked_ops),
              "booked_events": list(self._booked_events)[-BOOKED_EVENTS_MAX:],
              "rug_banned": {m: v for m, v in self.rug_banned.items()
                             if self.rug_ban_left_s(m) > 0}}
        path = os.path.join(self.data_dir, STATE)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        try:
            dfd = os.open(self.data_dir, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    def _bag_probe_checkpoint_path(self) -> str:
        return os.path.join(self.data_dir, BAG_PROBE_CHECKPOINTS)

    def _bag_probe_checkpoints_pending(self) -> bool:
        if not self.persist:
            return False
        try:
            return os.path.getsize(self._bag_probe_checkpoint_path()) > 0
        except OSError:
            return False

    def _fsync_data_dir(self) -> None:
        dfd = os.open(self.data_dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _append_bag_probe_checkpoint(self, bag: dict) -> None:
        if not self.persist:
            return
        mint = str(bag.get("mint") or "")
        route = str(bag.get("route") or "")
        probe_t = float(bag.get("probe_t") or 0.0)
        if (not mint or route not in {"alive", "dead", "unknown"}
                or not math.isfinite(probe_t) or probe_t <= 0):
            raise ValueError("invalid bag route checkpoint")
        no_route_since = bag.get("no_route_since")
        if no_route_since is not None:
            no_route_since = float(no_route_since)
            if (route != "dead" or not math.isfinite(no_route_since)
                    or no_route_since <= 0 or no_route_since > probe_t):
                raise ValueError("invalid bag no-route checkpoint")
        elif route == "dead":
            raise ValueError("dead bag checkpoint needs no_route_since")
        row = {
            "v": 1,
            "mint": mint,
            "probe_t": probe_t,
            "route": route,
            "no_route_since": no_route_since,
        }
        from .route_evidence import BAG_PROBE_FIELD
        if BAG_PROBE_FIELD in bag:
            row[BAG_PROBE_FIELD] = bag[BAG_PROBE_FIELD]
        os.makedirs(self.data_dir, exist_ok=True)
        path = self._bag_probe_checkpoint_path()
        encoded = (json.dumps(row, separators=(",", ":")) + "\n").encode()
        with open(path, "a+b") as journal:
            # Make the journal name durable before any verdict bytes are
            # written. If this barrier fails, callers can roll RAM back with
            # certainty that no replayable row from this attempt exists.
            self._fsync_data_dir()
            journal.seek(0, os.SEEK_END)
            start = journal.tell()
            try:
                if start > 0:
                    journal.seek(-1, os.SEEK_END)
                    torn_tail = journal.read(1) != b"\n"
                    journal.seek(0, os.SEEK_END)
                    if torn_tail:
                        journal.write(b"\n")
                journal.write(encoded)
                journal.flush()
                os.fsync(journal.fileno())
            except Exception:
                try:
                    journal.seek(start)
                    journal.truncate()
                    journal.flush()
                    os.fsync(journal.fileno())
                except Exception as rollback_error:
                    raise BagProbeCheckpointUncertain(
                        "bag checkpoint append rollback failed") \
                        from rollback_error
                raise

    @staticmethod
    def _parse_bag_probe_checkpoint(value) -> dict | None:
        if (not isinstance(value, dict)
                or not isinstance(value.get("v"), int)
                or isinstance(value.get("v"), bool)
                or value.get("v") != 1):
            return None
        mint = value.get("mint")
        route = value.get("route")
        probe_t = value.get("probe_t")
        if (not isinstance(mint, str) or not mint
                or route not in {"alive", "dead", "unknown"}
                or isinstance(probe_t, bool)
                or not isinstance(probe_t, (int, float))):
            return None
        try:
            probe_t = float(probe_t)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(probe_t) or probe_t <= 0:
            return None
        no_route_since = value.get("no_route_since")
        if no_route_since is not None:
            if (route != "dead" or isinstance(no_route_since, bool)
                    or not isinstance(no_route_since, (int, float))):
                return None
            try:
                no_route_since = float(no_route_since)
            except (TypeError, ValueError, OverflowError):
                return None
            if (not math.isfinite(no_route_since)
                    or no_route_since <= 0 or no_route_since > probe_t):
                return None
        elif route == "dead":
            return None
        row = {
            "mint": mint,
            "probe_t": probe_t,
            "route": route,
            "no_route_since": (None if no_route_since is None
                               else no_route_since),
        }
        from .route_evidence import BAG_PROBE_FIELD, bag_probe_observation
        probe = value.get(BAG_PROBE_FIELD)
        if isinstance(probe, dict):
            normalized = bag_probe_observation(
                route, probe.get("price_usd"), probe_t)
            if probe == normalized and normalized["status"] == route:
                row[BAG_PROBE_FIELD] = normalized
        return row

    def _apply_bag_probe_checkpoint(self, row: dict) -> bool:
        bag = self.micro_bags.get(row["mint"])
        if bag is None:
            return False
        try:
            current_probe_t = float(bag.get("probe_t") or 0.0)
        except (TypeError, ValueError):
            current_probe_t = 0.0
        if (math.isfinite(current_probe_t)
                and current_probe_t >= row["probe_t"]):
            return False
        bag["probe_t"] = row["probe_t"]
        bag["route"] = row["route"]
        if row["no_route_since"] is None:
            bag.pop("no_route_since", None)
        else:
            bag["no_route_since"] = row["no_route_since"]
        from .route_evidence import BAG_PROBE_FIELD
        if BAG_PROBE_FIELD in row:
            bag[BAG_PROBE_FIELD] = dict(row[BAG_PROBE_FIELD])
        return True

    def _clear_bag_probe_checkpoints(self) -> None:
        if not self.persist:
            return
        path = self._bag_probe_checkpoint_path()
        if not os.path.exists(path):
            return
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as journal:
            journal.flush()
            os.fsync(journal.fileno())
        os.replace(tmp, path)
        self._fsync_data_dir()

    def _replay_bag_probe_checkpoints(self) -> int:
        path = self._bag_probe_checkpoint_path()
        try:
            with open(path, encoding="utf-8") as journal:
                lines = list(journal)
        except FileNotFoundError:
            return 0
        latest: dict[str, dict] = {}
        for line in lines:
            try:
                row = self._parse_bag_probe_checkpoint(json.loads(line))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if row is None:
                continue
            prior = latest.get(row["mint"])
            if prior is None or row["probe_t"] >= prior["probe_t"]:
                latest[row["mint"]] = row
        applied = 0
        for row in latest.values():
            if self._apply_bag_probe_checkpoint(row):
                applied += 1
        if applied:
            self._save_state()
            self._fsync_data_dir()
        self._clear_bag_probe_checkpoints()
        return applied


    def _retained_spent_totals(self) -> tuple[float, float]:
        positions = list(self.positions.values()) + list(self.closed)
        sol = sum(float(getattr(p, "sol_in", 0.0) or 0.0) for p in positions)
        usd = sum(float(getattr(p, "usd_in", 0.0) or 0.0) for p in positions)
        return sol, usd

    def _ledger_paths(self) -> list[str]:
        """CHRONOLOGICAL: rotated generations (ascending numeric suffix)
        first, the live file LAST — recent_trade_rows/recent_close_rows
        tail-slice the concatenation, so the live file must come last or
        'recent' silently reads the rotation's stale tail. Sum-style
        readers (_ledger_realized_totals) don't care, but they get the
        honest order for free. Mirrors brief._ledger_paths."""
        rotated: list[tuple[int, str]] = []
        prefix = LEDGER + "."
        try:
            for name in os.listdir(self.data_dir):
                if name.startswith(prefix) and name[len(prefix):].isdigit():
                    rotated.append((int(name[len(prefix):]),
                                    os.path.join(self.data_dir, name)))
        except OSError:
            pass
        return ([path for _, path in sorted(rotated)]
                + [os.path.join(self.data_dir, LEDGER)])

    def _iter_rows_of(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                rows = list(f)
        except OSError:
            return
        for line in rows:
            try:
                row = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(row, dict):
                yield row

    def _iter_ledger_rows(self):
        for path in self._ledger_paths():
            yield from self._iter_rows_of(path)

    def _ledger_spent_totals(self) -> tuple[float, float] | None:
        sol = 0.0
        usd = 0.0
        found = False
        for row in self._iter_ledger_rows():
            if row.get("kind") != "open":
                continue
            found = True
            try:
                sol += float(row.get("sol") or 0.0)
            except (TypeError, ValueError):
                pass
            try:
                usd += float(row.get("usd_in", row.get("usd")))
            except (TypeError, ValueError):
                try:
                    price = float(row.get("price") or 0.0)
                    qty = float(row.get("qty") or 0.0)
                    usd += price * qty
                except (TypeError, ValueError):
                    pass
        return (sol, usd) if found else None

    def _ledger_realized_totals(self) -> tuple[float, float] | None:
        """Lifetime + today realized P&L across ledger files.

        Cached per file on (mtime, size, day): the top viewer calls this
        every frame and was re-parsing ~24MB of JSON each time (48% of its
        CPU). Rotated files parse once; the live file re-parses only when
        a close lands; day rolls the cache so 'today' stays honest."""
        total = 0.0
        today_total = 0.0
        today = date.today()
        found = False
        for path in self._ledger_paths():
            try:
                stt = os.stat(path)
            except OSError:
                continue
            key = (stt.st_mtime, stt.st_size, str(today))
            hit = self._ledger_totals_cache.get(path)
            if hit and hit[0] == key:
                f_total, f_today, f_found = hit[1], hit[2], hit[3]
            else:
                f_total = f_today = 0.0
                f_found = False
                for row in self._iter_rows_of(path):
                    if row.get("kind") != "close":
                        continue
                    try:
                        pnl = float(row.get("pnl_usd"))
                    except (TypeError, ValueError):
                        continue
                    f_found = True
                    f_total += pnl
                    try:
                        ts = float(row.get("t") or 0.0)
                    except (TypeError, ValueError):
                        ts = 0.0
                    if ts and date.fromtimestamp(ts) == today:
                        f_today += pnl
                self._ledger_totals_cache[path] = (key, f_total, f_today,
                                                   f_found)
            total += f_total
            today_total += f_today
            found = found or f_found
        return (total, today_total) if found else None

    def _paper_bag_realized_for_day(self, day: str) -> float:
        """Recover the PAPER-bag share of a legacy mixed daily accumulator."""
        total = 0.0
        for row in self._iter_ledger_rows():
            if (row.get("kind") != "close" or row.get("mode") != "PAPER"
                    or not row.get("bag_kind")):
                continue
            try:
                ts = float(row.get("t") or 0.0)
                pnl = float(row.get("pnl_usd_exact",
                                    row.get("pnl_usd") or 0.0))
            except (TypeError, ValueError, OverflowError):
                continue
            if ts and time.strftime("%Y-%m-%d", time.localtime(ts)) == day:
                total += pnl
        return total

    def _ledger_trade_rows(self) -> list[dict]:
        """All open/close rows across ledger files, per-file cached on
        (mtime, size) — the dashboard asks for these every frame and was
        re-parsing every ledger file each time. Rotated files parse once;
        the live file re-parses only when a trade lands."""
        out: list[dict] = []
        for path in self._ledger_paths():
            try:
                stt = os.stat(path)
            except OSError:
                continue
            key = (stt.st_mtime, stt.st_size)
            hit = self._ledger_rows_cache.get(path)
            if hit and hit[0] == key:
                out.extend(hit[1])
                continue
            rows = [r for r in self._iter_rows_of(path)
                    if r.get("kind") in ("open", "close")]
            self._ledger_rows_cache[path] = (key, rows)
            out.extend(rows)
        return out

    def day_lane_pnl(self) -> dict[str, dict]:
        """Today's realized P&L per entry lane: {lane: {pnl_usd, closes}}.

        Attribution mirrors brief.lane_split: a close row carries no entry
        lane, so it joins the latest prior OPEN on its mint (pop-before-parse
        so a junk-pnl full close still retires its open). Rides the
        mtime-keyed _ledger_trade_rows cache and memoizes the walk on the
        file stamps + day — the top viewer asks every frame, and unchanged
        ledgers must cost neither a re-parse nor a re-walk (the 47%-CPU
        doctrine)."""
        rows = self._ledger_trade_rows()
        stamp = (str(date.today()),
                 tuple(sorted((p, hit[0]) for p, hit in
                              self._ledger_rows_cache.items())))
        if self._day_lane_cache and self._day_lane_cache[0] == stamp:
            return self._day_lane_cache[1]
        day_start = time.mktime(date.today().timetuple())
        live: dict[str, str] = {}          # mint -> opening reason
        lanes: dict[str, dict] = {}
        for row in rows:
            kind = row.get("kind")
            if kind == "open":
                live[row.get("mint")] = str(row.get("reason") or "")
            elif kind == "close":
                reason = live.get(row.get("mint"), "")
                if float(row.get("fraction") or 1.0) >= 1.0:
                    live.pop(row.get("mint"), None)
                try:
                    pnl = float(row.get("pnl_usd"))
                    ts = float(row.get("t") or 0.0)
                except (TypeError, ValueError):
                    continue
                if ts < day_start:
                    continue
                lane = (reason or "unknown").split(":", 1)[0]
                s = lanes.setdefault(lane, {"pnl_usd": 0.0, "closes": 0})
                s["pnl_usd"] += pnl
                s["closes"] += 1
        self._day_lane_cache = (stamp, lanes)
        return lanes

    def recent_close_rows(self, limit: int = 500) -> list[dict]:
        rows = [
            row for row in self._ledger_trade_rows()
            if row.get("kind") == "close"
        ]
        return rows[-max(1, int(limit or 1)):]

    def recent_trade_rows(self, limit: int = 40) -> list[dict]:
        """Last N buy+sell ledger rows, newest first — the page-2 trade
        ledger. Both opens and closes so the panel shows the full tape."""
        rows = self._ledger_trade_rows()
        return rows[-max(1, int(limit or 1)):][::-1]

    async def _journal_trade(self, kind: str, **fields):
        """Ledger row with best-effort priority fee. The row must reach disk
        even when a scan-cycle timeout cancels us on the fee await — the
        position is already booked, and a booked trade with no ledger row
        permanently undercounts lifetime realized P&L."""
        # A confirmed live fill has already changed the wallet.  From the first
        # local mutation through ledger + state + operation fence there may be
        # no await point where task cancellation can persist half the booking.
        # Priority-fee telemetry is optional; chain fee is already in the fill.
        if fields.get("operation_id"):
            self.journal(kind, prio_fee=None, **fields)
            return
        import asyncio
        try:
            fee = await self._prio_fee()
        except asyncio.CancelledError:
            self.journal(kind, prio_fee=None, **fields)
            self.save()
            raise
        self.journal(kind, prio_fee=fee, **fields)

    async def _prio_fee(self) -> float | None:
        """Helius recommended priority fee (µ-lamports/CU) for the ledger
        row — calibration data live fills will inherit. 30s-cached upstream;
        the timeout means a dead fee API can never stall a fill."""
        if self.fees is None:
            return None
        import asyncio
        try:
            return await asyncio.wait_for(self.fees.recommended(), timeout=2.5)
        except Exception:
            return None

    async def _paper_network_fee(self, quote: dict) -> tuple[int, dict | None]:
        """Chain fee for one PAPER leg. Policy lives in fees.PaperFeeModel.

        By default nothing is built and nothing is sent: the unsigned-build
        probe cannot succeed (the payer funds neither side of the swap) and
        failed on 30 of 30 live attempts, so the leg is charged the measured
        constant. The probe is still available behind
        `fees.paper_fee_simulate`, and a real build still wins when it works.
        """
        model = FeesModule.PaperFeeModel(self.cfg)
        payload = model.simulation_payload(quote)
        if payload is None:
            return model.charge()
        try:
            built = await S.jup_swap(payload)
        except Exception as exc:
            built = {"simulationError": f"{type(exc).__name__}: {exc}"}
        return model.charge(built, attempted=True)

    def _cohort_stamp(self, leader: str) -> str:
        """The leader's source cohort for the ledger row (C5), or "".

        Never raises and never blocks a fill: the stamp is evidence, and
        evidence must not cost trades. "" = tagging off / no leader /
        lookup failed — the row simply carries no cohort field."""
        if not leader or self.cohort_lookup is None:
            return ""
        try:
            return str(self.cohort_lookup(leader) or "")
        except Exception:
            return ""

    def journal(self, kind: str, **fields):
        if not self.persist:
            return
        if kind in {"open", "live_buy_merged", "live_buy_failed",
                    "entry_price_rejected"}:
            fields = {**DT.links(self, fields.get("mint")), **fields}
        os.makedirs(self.data_dir, exist_ok=True)
        path = os.path.join(self.data_dir, LEDGER)
        try:                                   # rotate a huge audit trail
            if os.path.getsize(path) > 20 * 2**20:
                os.replace(path, path + "." + time.strftime("%Y%m%d%H%M%S"))
        except OSError:
            pass
        # era boundary (2026-08-04): every row written after the honest-
        # pricing cut carries the era stamp; prior rows are labeled by its
        # absence. History is never rewritten.
        # fee stamp (2026-08-11): pricing_era was being read as the fee
        # discriminator and is 86% wrong for it — era 3 opened at 03:29 and
        # fees at 14:36, so 119 of 139 era-3 closes never paid one. Rows
        # written while the fee model is active say so themselves. Stamped
        # only when active, so rows from a fee-free deployment keep their
        # exact historical shape. History is never rewritten.
        row = {"t": round(time.time(), 1), "kind": kind,
               "pricing_era": PRICING_ERA,
               **({"fee_era": FeesModule.FEE_MODEL}
                  if FeesModule.PaperFeeModel(self.cfg).enabled else {}),
               **fields}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
            if (fields.get("operation_id")
                    or fields.get("exit_pricing_era")
                    == PAPER_EXIT_PRICING_ERA):
                f.flush()
                os.fsync(f.fileno())
        self.audit.write("trade", kind, decision=kind, **fields)

    # ------------------------------------------- close-intent crash journal

    def _intent_path(self) -> str:
        return os.path.join(self.data_dir, "close-intents.jsonl")

    def _intent_open(self, close_id: str, mint: str,
                     entity: str = "position") -> bool:
        """Durable marker BEFORE the ledger append (go-live gate #3): a
        crash between the ledger row and save() leaves this unresolved, and
        startup reconciles the close exactly-once instead of letting the
        stale position book a second time."""
        if not self.persist:
            return True
        try:
            with open(self._intent_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps({"id": close_id, "mint": mint,
                                    "entity": entity,
                                    "t": round(time.time(), 1)}) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return True
        except OSError:
            return False

    def _intent_done(self, close_id: str):
        if not self.persist:
            return
        try:
            with open(self._intent_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps({"id": close_id, "done": True}) + "\n")
        except OSError:
            pass

    def _reconcile_close_intents(self):
        """Startup healer for the append→save crash window. For every
        unresolved intent: the close row in the ledger + the position still
        in loaded state = the crash hit between the two writes — apply the
        row to state (once). No row = the close never booked, position is
        legitimately open. No position = save() made it, only the done
        marker was lost. Either way the file compacts to empty."""
        try:
            with open(self._intent_path(), encoding="utf-8") as f:
                lines = list(f)
        except OSError:
            return
        opened: dict[str, dict] = {}
        done: set[str] = set()
        for line in lines:
            try:
                row = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(row, dict):
                continue
            if row.get("done"):
                done.add(row.get("id"))
            elif row.get("id"):
                opened[str(row["id"])] = row
        unresolved = {i: r for i, r in opened.items() if i not in done}
        healed = 0
        if unresolved:
            rows_by_id: dict[str, dict] = {}
            for lp in self._ledger_paths()[-2:]:   # live file + last rotation
                for row in self._iter_rows_of(lp):
                    cid = row.get("close_id")
                    if cid in unresolved and row.get("kind") == "close":
                        rows_by_id[str(cid)] = row
            for cid, intent in unresolved.items():
                row = rows_by_id.get(cid)
                mint = intent.get("mint")
                if (row is not None and not row.get("operation_id")
                        and row.get("exit_pricing_era")
                        != PAPER_EXIT_PRICING_ERA):
                    # Exact PAPER replay begins at era 3. Older rows lack the
                    # raw-unit evidence needed to distinguish before/after
                    # state and must never mutate either positions or bags.
                    continue
                if intent.get("entity") == "bag":
                    if row is None:
                        continue
                    bag = self.micro_bags.get(mint)
                    remaining = float(row.get("remaining_qty") or 0.0)
                    pre_qty = float(row.get("pre_qty") or 0.0)
                    # Atomic state is either entirely before or entirely after
                    # the ledger row. A matching remainder proves save() won
                    # and only the done marker was lost.
                    if bag is None:
                        continue
                    current = float(bag.get("qty") or 0.0)
                    row_pre_raw = _strict_uint(row.get("pre_raw"))
                    row_remaining_raw = _strict_uint(row.get("remaining_raw"))
                    current_raw = _strict_uint(bag.get("qty_raw"))
                    already_applied = (
                        current_raw is not None and row_remaining_raw is not None
                        and current_raw == row_remaining_raw)
                    before_state = (
                        current_raw is not None and row_pre_raw is not None
                        and current_raw == row_pre_raw)
                    if already_applied or (
                            current_raw is None
                            and math.isclose(current, remaining, rel_tol=0,
                                             abs_tol=1e-12)):
                        continue
                    if not before_state and not (
                            current_raw is None
                            and math.isclose(current, pre_qty, rel_tol=0,
                                             abs_tol=1e-12)):
                        self.log(f"⛔ bag close reconcile mismatch {mint}: "
                                 f"state={current} pre={pre_qty} "
                                 f"remaining={remaining}")
                        continue
                    pnl = float(row.get("pnl_usd_exact",
                                        row.get("pnl_usd") or 0.0))
                    if remaining <= 0:
                        self.micro_bags.pop(mint, None)
                    else:
                        bag["qty"] = remaining
                        if row_remaining_raw is not None:
                            bag["qty_raw"] = row_remaining_raw
                        bag.pop("paper_exit_pending", None)
                    self.bag_realized_total += pnl
                    if row.get("bag_kind") == "third-strike":
                        self.bag_realized_third_strike += pnl
                    row_day = time.strftime(
                        "%Y-%m-%d", time.localtime(float(row.get("t") or 0)))
                    if row_day == self.day:
                        self.day_realized_usd += pnl
                        self.day_paper_bag_realized_usd += pnl
                    healed += 1
                    self.log(f"🩹 reconciled crashed bag close "
                             f"{row.get('symbol')} ({cid}): booked once")
                    continue
                pos = self.positions.get(mint)
                if row is None or pos is None:
                    continue
                operation_id = str(row.get("operation_id") or "")
                if operation_id and operation_id in self._live_booked_ops:
                    # State save won the race; only the non-fsynced done marker
                    # was lost. The durable operation fence proves this close is
                    # already reflected, so replaying it would double-sell.
                    continue
                if row.get("exit_pricing_era") == PAPER_EXIT_PRICING_ERA:
                    try:
                        pre_qty = float(row["pre_qty"])
                        remaining_qty = float(row["remaining_qty"])
                        current_qty = float(pos.qty)
                    except (KeyError, TypeError, ValueError, OverflowError):
                        self.log(f"⛔ PAPER close reconcile lacks exact "
                                 f"quantity evidence {mint} ({cid})")
                        continue
                    row_pre_raw = _strict_uint(row.get("pre_raw"))
                    row_remaining_raw = _strict_uint(row.get("remaining_raw"))
                    evidence = (pos.evidence
                                if isinstance(pos.evidence, dict) else {})
                    current_raw = _strict_uint(evidence.get("paper_qty_raw"))
                    already_applied = (
                        current_raw is not None and row_remaining_raw is not None
                        and current_raw == row_remaining_raw)
                    before_state = (
                        current_raw is not None and row_pre_raw is not None
                        and current_raw == row_pre_raw)
                    if already_applied or (
                            current_raw is None
                            and math.isclose(current_qty, remaining_qty,
                                             rel_tol=0, abs_tol=1e-12)):
                        # State save won; only the non-fsynced done marker was
                        # lost. Replaying filled_qty would sell it twice.
                        continue
                    if not before_state and not (
                            current_raw is None
                            and math.isclose(current_qty, pre_qty, rel_tol=0,
                                             abs_tol=1e-12)):
                        self.log(f"⛔ PAPER close reconcile mismatch {mint}: "
                                 f"state={current_qty} pre={pre_qty} "
                                 f"remaining={remaining_qty}")
                        continue
                pnl = float(row.get("pnl_usd_exact",
                                    row.get("pnl_usd") or 0.0))
                frac = float(row.get("fraction") or 1.0)
                fill = float(row.get("price") or 0.0)
                pos.realized_usd += pnl
                exact_qty = (row.get("filled_qty")
                             if (row.get("operation_id")
                                 or row.get("exit_pricing_era")
                                 == PAPER_EXIT_PRICING_ERA) else None)
                booked_full = row.get("booked_full")
                if booked_full is True or (exact_qty is None and frac >= 1.0):
                    pos.qty = 0.0
                    pos.closed = float(row.get("t") or time.time())
                    pos.exit_price = fill
                    pos.exit_reason = row.get("reason") or "reconciled"
                    self.closed.append(self.positions.pop(mint))
                    self.recently_closed[mint] = pos.closed
                elif exact_qty is not None:
                    pos.qty = max(0.0, pos.qty - float(exact_qty))
                    if (row.get("exit_pricing_era") == PAPER_EXIT_PRICING_ERA
                            and isinstance(pos.evidence, dict)):
                        remaining_raw = _strict_uint(row.get("remaining_raw"))
                        if remaining_raw is not None:
                            pos.evidence["paper_qty_raw"] = remaining_raw
                else:
                    pos.qty *= max(0.0, 1.0 - frac)
                bag_snapshot = row.get("bag_snapshot")
                if (row.get("exit_pricing_era") == PAPER_EXIT_PRICING_ERA
                        and isinstance(bag_snapshot, dict)
                        and bag_snapshot.get("mint") == mint):
                    self.micro_bags[mint] = dict(bag_snapshot)
                row_day = time.strftime(
                    "%Y-%m-%d", time.localtime(float(row.get("t") or 0)))
                if row_day == self.day:
                    self.day_realized_usd += pnl
                if operation_id:
                    self._live_booked_ops.add(operation_id)
                healed += 1
                self.log(f"🩹 reconciled crashed close "
                         f"{row.get('symbol')} ({cid}): booked once, "
                         f"not twice")
                self.audit.write("trade", "close_reconciled", mint=mint,
                                 decision="healed",
                                 reason=row.get("reason") or "",
                                 evidence={"close_id": cid, "pnl_usd": pnl,
                                           "fraction": frac,
                                           "filled_qty": exact_qty})
        # State must become durable BEFORE the only replay instruction is
        # removed. A second crash between heal and save must leave the intent
        # available for the next restart, never resurrect already-ledgered qty.
        if healed:
            self.save()
        if self.persist and (opened or done):
            try:                       # compact: everything above is handled
                with open(self._intent_path(), "w", encoding="utf-8") as f:
                    f.write("")
                    f.flush()
                    os.fsync(f.fileno())
            except OSError:
                pass

    def _ledger_has_operation(self, operation_id: str) -> bool:
        return any(row.get("operation_id") == operation_id
                   for row in self._iter_ledger_rows())

    async def recover_live_operation(self, operation: dict) -> bool:
        """Apply one confirmed chain fill to the book exactly once.

        The executor has already verified the signature and parsed wallet
        balance deltas from the confirmed transaction.  This method owns only
        the local ledger/state half of the transaction.
        """
        operation_id = str(operation.get("id") or "")
        if not operation_id or operation.get("state") != "confirmed":
            return False
        if operation_id in self._live_booked_ops:
            # A close-intent restart healer may have applied the ledger row to
            # state before the executor sees the still-confirmed operation.
            # Advance the immutable wallet post-state before it can be marked
            # booked; this is idempotent when the baseline already won.
            if (self.executor is not None
                    and hasattr(self.executor, "advance_integrity")):
                self.executor.advance_integrity(operation_id)
            return True
        fill = operation.get("observed_fill")
        context = operation.get("context")
        if not isinstance(fill, dict) or not isinstance(context, dict):
            return False
        try:
            qty = float(fill["qty"])
            sol = float(fill["sol"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if (fill.get("src") != "chain" or not math.isfinite(qty) or qty <= 0
                or not math.isfinite(sol) or sol < 0):
            return False
        if operation.get("side") == "SELL":
            mint = str(operation.get("mint") or "")
            pos = self.positions.get(mint)
            if pos is None:
                return False
            recovered_fill = {**fill, "operation_id": operation_id}
            if self._live_sell_fill_error(
                    recovered_fill, pos, operation, require_operation=True):
                return False
        if (self.executor is not None
                and hasattr(self.executor, "validate_integrity_transition")):
            self.executor.validate_integrity_transition(operation_id)
        if operation.get("side") == "BUY":
            return self._recover_live_buy(operation, qty, sol)
        if operation.get("side") == "SELL":
            return await self._close(
                mint, context.get("price"),
                str(context.get("why") or "live-recovery"),
                float(context.get("sol_price") or 0.0),
                float(context.get("fraction") or 1.0),
                bool(context.get("force", False)),
                str(context.get("price_src") or "chain"),
                _recovery_operation=operation)
        return False

    def _recover_live_buy(self, operation: dict, qty: float, sol: float) -> bool:
        operation_id = str(operation["id"])
        mint = str(operation.get("mint") or "")
        context = operation["context"]
        trace_ids = {key: context[key] for key in ("decision_id", "intent_id")
                     if isinstance(context.get(key), str) and context[key]}
        try:
            sol_price = float(context.get("sol_price") or 0.0)
            usd_in = sol * sol_price
            entry = usd_in / qty if qty else 0.0
            symbol = str(context.get("symbol") or mint[:8])
        except (TypeError, ValueError):
            return False
        if not mint or entry <= 0:
            return False
        existing = self.positions.get(mint)
        try:
            wallet_token_raw = _strict_uint(
                operation["observed_fill"]["wallet_post_token_raw"])
        except (KeyError, TypeError):
            return False
        if wallet_token_raw is None:
            return False
        if existing is not None:
            total = existing.qty + qty
            existing.entry_price = (
                existing.entry_price * existing.qty + usd_in) / total
            existing.qty = total
            existing.sol_in += sol
            existing.usd_in += usd_in
            existing.evidence["live_operation_id"] = operation_id
            existing.evidence["wallet_token_raw"] = wallet_token_raw
            if trace_ids:
                existing.evidence["last_entry"] = {
                    **trace_ids, "operation_id": operation_id}
        else:
            evidence = dict(context.get("evidence") or {})
            evidence.update(trace_ids)
            if trace_ids:
                evidence["last_entry"] = {**trace_ids, "operation_id": operation_id}
            evidence["live_operation_id"] = operation_id
            evidence["wallet_token_raw"] = wallet_token_raw
            self.positions[mint] = Position(
                mint=mint, symbol=symbol, entry_price=entry,
                feed_price=float(context.get("feed_price") or 0.0),
                price_src=str(context.get("price_src") or "live-fill"),
                qty=qty, sol_in=sol, usd_in=usd_in,
                opened=float(operation.get("created_at") or time.time()),
                reason=str(context.get("reason") or "live-recovery"),
                leader=str(context.get("leader") or ""), peak_price=entry,
                decimals=int(context.get("decimals") or 6),
                pair_address=str(context.get("pair_address") or ""),
                entry_liq=float(context.get("entry_liq") or 0.0),
                entry_score=float(context.get("entry_score") or 0.0),
                entry_confluence=int(context.get("entry_confluence") or 0),
                entry_confl=str(context.get("entry_confl") or ""),
                size_mult=float(context.get("size_mult") or 1.0),
                evidence=evidence,
                relook_arm=str(context.get("relook_arm") or ""))
        operation_t = float((operation.get("observed_fill") or {}).get(
                            "block_time")
                            or operation.get("confirmed_at")
                            or operation.get("created_at") or time.time())
        operation_day = time.strftime("%Y-%m-%d", time.localtime(operation_t))
        if operation_day == self.day:
            self.day_spent_sol += sol
        self.overall_spent_sol += sol
        self.overall_spent_usd += usd_in
        if not self._ledger_has_operation(operation_id):
            self.journal(
                "open", mint=mint, symbol=symbol, sol=sol, price=entry,
                qty=qty, reason=str(context.get("reason") or "live-recovery"),
                feed_price=float(context.get("feed_price") or 0.0),
                price_src="live-fill", mode="LIVE", fill_src="chain",
                signature=operation.get("signature") or "",
                operation_id=operation_id, recovered=True, t=operation_t,
                **trace_ids)
        self._live_booked_ops.add(operation_id)
        if (self.executor is not None
                and hasattr(self.executor, "advance_integrity")):
            self.executor.advance_integrity(operation_id)
        self.save()
        if trace_ids:
            DT._emit(self, "entry", "outcome", mint=mint, **trace_ids,
                     outcome="booked", reason="recovered-booking",
                     operation_id=operation_id, recovered=True)
        self.log(f"🩹 reconciled live BUY {symbol} ({operation_id[:8]}): "
                 "wallet, ledger and position now agree")
        return True

    def _graveyard_append(self, mint: str, symbol: str, qty: float,
                          booked_usd: float, why: str):
        """A live write-off left real tokens in the wallet (owner's call
        2026-08-04: keep them as a free dead-cat lottery, never auto-retry).
        The graveyard makes every corpse findable if it revives."""
        if not self.persist:
            return
        try:
            with open(os.path.join(self.data_dir, "token-graveyard.jsonl"),
                      "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "t": round(time.time(), 1), "mint": mint,
                    "symbol": symbol, "qty_stranded": qty,
                    "booked_usd": round(booked_usd, 2), "reason": why,
                }) + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------ breakers

    def _rollover(self):
        today = str(date.today())
        if today != self.day:
            self.day = today
            self.day_spent_sol = 0.0
            self.day_realized_usd = 0.0
            self.day_paper_bag_realized_usd = 0.0
            self.relook_count = 0          # daily probe budgets reset with
            self.explore_counts = {}       # the trading day
            self.conviction_count = 0
            self.accum_count = 0

    def live_breaker_status(self, sol_price: float) -> str | None:
        """Pure read: why live trading would be halted, or None.

        Paper mode keeps this as advisory telemetry; live mode enforces it.
        Pass a REAL SOL price (a $ amount divided by 1.0 reads as SOL and
        false-trips the daily limit).
        """
        self._rollover()
        b = self.cfg.breakers
        if time.time() < self.cooldown_until:
            return f"cooldown {int((self.cooldown_until - time.time()) / 60)}m left"
        if not sol_price:
            # fail CLOSED: no real SOL price means the daily-loss limit can't
            # be measured — halt entries instead of trading with the meter off
            # (feeds die during exactly the market stress that needs the limit)
            return "sol price unavailable"
        live_day_realized = (self.day_realized_usd
                             - self.day_paper_bag_realized_usd)
        if live_day_realized / sol_price <= -b.max_daily_loss_sol:
            return "daily loss limit hit"
        if self.consec_losses >= b.max_consecutive_losses:
            return "consecutive losses"
        return None

    def breaker_status(self, sol_price: float) -> str | None:
        """Pure read: why trading is halted, or None. In paper mode, loss
        breakers are advisory so the simulator keeps collecting evidence."""
        why = self.live_breaker_status(sol_price)
        return None if self.executor is None else why

    def breaker(self, sol_price: float) -> str | None:
        """Trade-path check: also arms the cooldown when a loss streak trips.
        Never call from a renderer — it mutates risk state."""
        why = self.live_breaker_status(sol_price)
        if self.executor is None:
            return None
        if why == "consecutive losses":
            self.cooldown_until = time.time() + self.cfg.breakers.cooldown_min * 60
            self.consec_losses = 0
            why = "consecutive losses -> cooldown"
        return why

    def _max_open(self) -> int:
        """Concurrent-position cap. On PAPER (executor is None) the cap is a
        pure API-cost proxy — and the streaming governors already bound that
        cost by shedding load — so paper runs a much wider cap so it can
        MEASURE every runner instead of dropping them on a full lot. Live
        keeps the disciplined capital cap."""
        c = self.cfg.copy
        live = int(getattr(c, "max_open_positions", 6))
        if self.executor is None:
            return min(live, int(getattr(c, "paper_max_open_positions", live)))
        return live

    # ------------------------------------------------------------ sizing

    def lane_size_mult(self, convergence: bool, leader: str = "") -> float:
        """Concentration sizing: bet bigger on the lanes that earn.
        Convergence (36 pos, 50% wr, +$12.89 win vs -$3.55 loss, 3.6:1) and
        S-tier diamond-led copies get a stake multiplier; every experiment
        lane stays 1x. Multiplier rides ON TOP of the score/vol scaling and is
        clipped by max_sol_per_trade + the daily budget like any other size."""
        c = self.cfg.copy
        if convergence:
            return float(getattr(c, "convergence_size_mult", 1.0) or 1.0)
        if leader:
            row = self._leader_row(leader) if self._leader_row else None
            if row and wallet_tier(float(row.get("net_sol") or 0.0),
                                   float(row.get("win_rate") or 0.0)) == "S" \
                    and hands_for_row(row) == "diamond":
                return float(getattr(c, "stier_diamond_size_mult", 1.0) or 1.0)
        return 1.0

    def _conviction_note_buy(self, mint: str, wallet: str, ts: float,
                             is_roster: bool) -> None:
        """Every proven-wallet buy feeds the pile-in book, gates or no gates."""
        win = float(getattr(self.cfg.copy, "conviction_window_min", 60)) * 60
        d = self.conviction_buys.setdefault(mint, {})
        d[wallet] = (ts, is_roster or d.get(wallet, (0, False))[1])
        cutoff = time.time() - win
        for w in [w for w, (t, _r) in d.items() if t < cutoff]:
            del d[w]
        if not d:
            self.conviction_buys.pop(mint, None)
        if len(self.conviction_buys) > 2000:      # bound RAM on spam waves
            oldest = sorted(self.conviction_buys,
                            key=lambda m: max(t for t, _r
                                              in self.conviction_buys[m]
                                              .values()))[:500]
            for m in oldest:
                del self.conviction_buys[m]

    def _conviction_state(self, mint: str,
                          now: float) -> tuple[bool, dict[str, float]]:
        """(override ready?, roster buys in window) for the pile-in check.

        Ready = the team piled in: >= conviction_min_wallets distinct
        (cluster-deduped) proven wallets bought inside the window, at least
        conviction_min_roster of them roster-grade (a sensor seconds, never
        leads). Measured on 10d of our own refusals: >=4 wallets ->
        median 1.36x at 4h, 46% reached 1.5x, 13% halved.
        """
        c = self.cfg.copy
        roster = {w: t for w, (t, r)
                  in self.conviction_buys.get(mint, {}).items() if r}
        if not getattr(c, "conviction_override", False):
            return False, roster
        win = float(getattr(c, "conviction_window_min", 60)) * 60
        d = {w: t for w, (t, _r) in self.conviction_buys.get(mint, {}).items()
             if t >= now - win}
        roster = {w: t for w, t in d.items()
                  if self.conviction_buys[mint][w][1]}
        need = int(getattr(c, "conviction_min_wallets", 4))
        if len(d) < need:
            return False, roster
        independent = (self.clusters.independent_count(d)
                       if self.clusters is not None else len(d))
        if independent < need:
            return False, roster        # N wallets, one entity = one opinion
        # burst veto (EPIK study 2026-07-27): piles whose buys land pairwise
        # within seconds are one bundle hitting one coin — measured 100%
        # halve-or-die. A real pile spreads over minutes.
        if getattr(c, "conviction_burst_veto", True):
            ts_sorted = sorted(d.values())
            gaps = [b - a for a, b in zip(ts_sorted, ts_sorted[1:])]
            if gaps and sum(1 for g in gaps if g <= 2.0) / len(gaps) >= 0.5:
                return False, roster
        # freshness: fire only near quorum formation (the need-th distinct
        # wallet's arrival), not on a stale pile rediscovered when a daily
        # cap resets (stale fires measured median 0.26x vs 0.58x fresh).
        fresh_min = float(getattr(c, "conviction_fresh_min", 15))
        if now - sorted(d.values())[need - 1] > fresh_min * 60:
            return False, roster
        if len(roster) < int(getattr(c, "conviction_min_roster", 2)):
            # sensor waiver (2026-07-24: the gate NEVER fired in 3 days —
            # looong had 21 distinct sensors in one hour and 0 roster
            # co-timing): a heavy independent sensor pile IS the signal
            waiver = int(getattr(c, "conviction_sensor_waiver", 0) or 0)
            if not waiver or independent < waiver:
                return False, roster
        if now - self.conviction_last.get(mint, 0.0) < 86400:
            return False, roster
        if self.conviction_count >= int(getattr(c, "conviction_max_per_day",
                                                6)):
            return False, roster
        return True, roster

    def _note_hold_flow(self, mint: str, wallet: str, side: str,
                        tokens: float) -> None:
        if not tokens:
            return
        d = self._hold_flow.setdefault(mint, {})
        cur = d.get(wallet, [0.0, 0.0])       # [bought, net]
        if (side or "").upper() == "BUY":
            cur = [cur[0] + tokens, cur[1] + tokens]
        else:
            cur = [cur[0], cur[1] - tokens]
        d[wallet] = cur
        d["_t"] = time.time()                 # mint-level recency stamp
        if len(self._hold_flow) > 2000:
            stale = sorted(self._hold_flow,
                           key=lambda m: self._hold_flow[m].get("_t", 0))[:500]
            for m in stale:
                self._hold_flow.pop(m, None)

    def hold_share(self, mint: str) -> tuple[float, int]:
        """(share of tracked buyers still net-holding >10% of what they
        bought, buyer count) — the 'are they STILL in it' reading."""
        d = self._hold_flow.get(mint) or {}
        rows = [(v[0], v[1]) for w, v in d.items()
                if isinstance(v, list) and v[0] > 0]
        if not rows:
            return 0.0, 0
        holding = sum(1 for b, n in rows if n > 0.1 * b)
        return holding / len(rows), len(rows)

    def coin_stamps(self, tok) -> dict:
        """The composite record-only stamps (2026-08-04 studies): mooner
        score + whale flow + launch taint + pro-buyer counts, computed from
        what is knowable right now. Rides on every shadow mark (via
        Shadow.stamper) and every entry's evidence card. Nothing reads any
        of these for decisions; unknowns stamp nothing. Fail-open per part."""
        out: dict = {}
        launch = None
        if self.launches is not None:
            try:
                launch = self.launches(tok.mint)
            except Exception:
                launch = None
        try:
            taint = launch_taint(launch)
            if taint is not None:
                out["launch_taint"] = taint
        except Exception:
            pass
        try:
            if launch is not None and getattr(launch, "buyers", None):
                early = [w for w, b in launch.buyers.items()
                         if (b.get("t") or 1e9) <= 1800]
                pro = self.proreg.counts(early)
                if pro:
                    out["pro_buyers_30m"] = pro
        except Exception:
            pass
        try:
            wf = self.insiderflow.whale_flow(tok.mint)
            if wf is not None:
                out["whale_flow"] = wf
        except Exception:
            pass
        try:
            share, holders_n = self.hold_share(tok.mint)
            out["mooner"] = moonerscore.compute(
                tok, hold_share=share, holders_n=holders_n,
                dev=self.devintel.state(tok.mint),
                ag=self.ag.attention(tok.mint),
                x_first_state=(self.x_first(tok.mint)
                               if self.x_first is not None else None),
                x_first_wired=self.x_first is not None,
                x_heat=self.xheat.snapshot(tok.mint))
        except Exception:
            pass
        try:
            # two-contract A/B: a held, QUALIFIED mint stamps its arm +
            # live contract on every mark, so mark-side readouts split
            # W-vs-C exactly like the ledger does
            p = self.positions.get(tok.mint)
            if p is not None and getattr(p, "whale_arm", ""):
                out["whale"] = {"arm": p.whale_arm,
                                "contract": p.contract or "normal",
                                "key": getattr(p, "whale_key", "")}
        except Exception:
            pass
        return out

    def _note_budget_refusal(self, tok: Token, reason: str) -> None:
        """Audit an entry the daily budget refused — one row per mint per
        hour so a hot signal retrying every scan can't flood the trail."""
        now = time.time()
        if now - self._budget_refusals.get(tok.mint, 0.0) < 3600:
            return
        self._budget_refusals[tok.mint] = now
        if len(self._budget_refusals) > 500:
            cutoff = now - 3600
            self._budget_refusals = {m: t for m, t
                                     in self._budget_refusals.items()
                                     if t > cutoff}
        self.audit.write(
            "trade", "budget-refused",
            mint=tok.mint,
            decision="skip",
            reason=reason,
            evidence={"day_spent_sol": round(self.day_spent_sol, 3),
                      "allowance": round(self._day_budget_allowance(), 3),
                      "symbol": tok.symbol})

    def _day_budget_allowance(self) -> float:
        """SOL the daily budget allows spending as of NOW.

        With copy.paper_budget_ration "hourly" the paper budget accrues
        pro-rata through the local day (1-hour headstart) — before this,
        the whole budget burned out by ~06:00 and the bot spectated for
        the remaining 18 hours. Live mode and ration "none" keep the
        flat cap.

        paper_ration_borrow_h (2026-07-28): the lane rode the accrual
        line PINNED from 00:00 to 12:00 local (slack 0.1-1.2 SOL for 13
        straight hours, 165 size-too-small skips, morning stakes ~half
        the evening's) while the day closed at only 58/75 SOL — flow
        peaks before the budget does. Borrowing N hours ahead smooths
        spend INSIDE the same daily total instead of raising it.
        """
        c = self.cfg.copy
        if self.executor is not None:
            return float(c.daily_sol_budget)
        budget = float(getattr(c, "paper_daily_sol_budget",
                               c.daily_sol_budget))
        if str(getattr(c, "paper_budget_ration", "none")) != "hourly":
            return budget
        lt = time.localtime()          # _rollover() keys on the LOCAL day
        hours = lt.tm_hour + lt.tm_min / 60.0
        borrow = float(getattr(c, "paper_ration_borrow_h", 0.0) or 0.0)
        return budget * min(1.0, (hours + 1.0 + borrow) / 24.0)

    def _size_sol(self, tok: Token, convergence: bool, sol_price: float,
                  leader: str = "", conv_mult: float = 1.0) -> float:
        c = self.cfg.copy
        budget = self._day_budget_allowance()
        sol = c.base_sol * (0.5 + tok.score / 100.0)
        if convergence:
            sol *= c.convergence_boost
            # crowd-in half / width-3 boost (on_wallet_event) — applied
            # HERE so the vol/pool/ceiling/budget caps below still bind
            sol *= conv_mult
        sol *= self.lane_size_mult(convergence, leader)
        if sol_price and tok.vol_m5:
            vol_cap = (tok.vol_m5 * c.max_pct_of_m5_vol / 100.0) / sol_price
            sol = min(sol, vol_cap)
        # pool-depth cap: conviction says HOW MUCH we believe, the pool says
        # HOW MUCH we can carry back out. Binds AFTER every conviction
        # multiplier on purpose — the 3x convergence boost is exactly the
        # lane that built the stakes we could not exit (BLACKJIM class).
        # A curve-phase liquidity of 0 is UNKNOWN, not thin (HOPIUM
        # 2026-07-14) — skip the cap there and let the m5-volume cap bind
        # instead. Sizing to zero on a false zero would be the worse bug.
        pool_pct = float(getattr(c, "max_pct_of_pool", 0.0) or 0.0)
        if pool_pct > 0 and sol_price:
            liq = float(getattr(tok, "liquidity_usd", 0.0) or 0.0)
            if liq > 0:
                sol = min(sol, (liq * pool_pct / 100.0) / sol_price)
        # lane-aware per-trade ceiling: the global cap was clipping the
        # concentration boost back down (convergence 3x -> effective ~1.5x).
        # Convergence and S-diamond copies get a higher ceiling; every other
        # lane keeps the global cap. 0 = fall back to global. The daily-budget
        # reservation below is unchanged — a bigger stake reserves like any.
        cap = float(c.max_sol_per_trade)
        if convergence:
            cap = float(getattr(c, "max_sol_per_trade_convergence", 0.0)
                        or 0.0) or cap
        elif leader and self.lane_size_mult(False, leader) > 1.0:
            cap = float(getattr(c, "max_sol_per_trade_stier", 0.0)
                        or 0.0) or cap
        sol = min(sol, cap,
                  max(0.0, budget - self.day_spent_sol
                      - self.day_reserved_sol))
        return round(sol, 4)

    def hard_rug_reasons(self, tok: Token | None) -> list[str]:
        if tok is None:
            return []
        reasons: list[str] = []
        if getattr(tok, "gmgn_is_honeypot", None) is True:
            reasons.append("gmgn-honeypot")
        trip = getattr(tok, "roundtrip_pct", None)
        if trip is not None and trip < self.cfg.honeypot.min_roundtrip_pct:
            reasons.append("bad-roundtrip")
        return reasons

    def soft_rug_reasons(self, tok: Token | None) -> list[str]:
        if tok is None:
            return []
        reasons: list[str] = []
        rug = getattr(tok, "gmgn_rug_ratio", None)
        if rug is not None and rug > GMGN_RUG_RATIO_SOFT:
            reasons.append("gmgn-rug-ratio")
        rug_score = getattr(tok, "rug_score", None)
        if rug_score is not None and rug_score >= RUGCHECK_SOFT_SCORE:
            reasons.append("rugcheck-high-risk")
        return reasons

    def active_rug_reasons(self, tok: Token | None) -> list[str]:
        return self.hard_rug_reasons(tok) + self.soft_rug_reasons(tok)

    def _mark_position_risk(self, pos: Position, reasons: list[str]) -> bool:
        if not reasons:
            return False
        flags = set(getattr(pos, "risk_flags", []) or [])
        before = set(flags)
        flags.update(reasons)
        pos.risk_flags = sorted(flags)
        return flags != before

    # ------------------------------------------------------------ entries

    def _watch_second_look(self, mint: str, leader_px: float, wallet: str):
        """Watch a slip/chase skip for a disproving move. 310 graded skips
        had median -34.8% @1h — the guards are right — but 14 went 2x+ with
        zero second look (febu): if the price holds at/above the leader's
        fill with whale flow behind it, the sweep re-enters at half size."""
        if not getattr(self.cfg.copy, "second_look", False) or not leader_px:
            return
        self.second_look[mint] = {"leader_px": leader_px,
                                  "t": time.time(), "wallet": wallet}

    async def _second_look_sweep(self, sol_price: float):
        """Second-look entries: a slip/chase skip said "too late". If 30-60
        min later a FRESH resolve shows price at/above the leader's fill —
        the coin disproved the theory — and whale flow is supportive, take
        the half-size entry. Safety/authority/roundtrip gates re-run here on
        the fresh token; open() re-applies v2 lineage, slots, budget and the
        price-sanity check downstream."""
        c = self.cfg.copy
        if (not getattr(c, "second_look", False) or not self.second_look
                or self.resolve_token is None):
            return
        now = time.time()
        min_wait_s = float(getattr(c, "second_look_min_wait_min", 30)) * 60
        for mint in list(self.second_look):
            rec = self.second_look[mint]
            age = now - rec["t"]
            if age > SECOND_LOOK_EXPIRE_S:
                del self.second_look[mint]
                continue
            if age < min_wait_s or age > SECOND_LOOK_ENTRY_MAX_S:
                continue
            if mint in self.positions:
                del self.second_look[mint]      # some other lane got there
                continue
            if (now - self.recently_closed.get(mint, 0) < REENTRY_COOLDOWN_S
                    or len(self.positions) >= self._max_open()
                    or self.breaker(sol_price)):
                continue                        # blocked now, retry next scan
            tok = await self.resolve_token(mint)
            if tok is None or not tok.price_usd:
                continue
            if tok.price_usd < rec["leader_px"]:
                continue        # still below the leader's fill: skip stands
            if not (tok.whale_net_sol > 0 or tok.large_buyers >= 2):
                continue        # no whale support: not disproved, keep waiting
            # same vetting as the copy lane: affirmative authorities, safety
            # floor, sell probe — a second look is not a second standard
            if (tok.verdict == "🔴" or tok.safety < c.require_safety
                    or tok.mint_renounced is not True
                    or tok.freeze_renounced is not True
                    or (tok.roundtrip_pct is not None and tok.roundtrip_pct
                        < self.cfg.honeypot.min_roundtrip_pct)):
                del self.second_look[mint]      # failed vetting: drop the watch
                self.audit.write(
                    "strategy", "second-look",
                    mint=mint,
                    decision="reject",
                    reason="safety",
                    evidence={"leader_px": rec["leader_px"],
                              "wait_min": round(age / 60, 1),
                              "token": token_snapshot(tok)},
                )
                continue
            del self.second_look[mint]
            # 4c: the entry books in the leader's name, so the leader's
            # copy gate applies here exactly as on the live copy path
            gate, detail, gate_mult = self._leader_copy_gate(rec["wallet"])
            if gate and gate_mult <= 0:
                self.shadow.mark("copy-muted", tok,
                                 extra={"leader": rec["wallet"], "gate": gate})
                self.audit.write(
                    "strategy", "second-look", mint=mint,
                    decision="shadow-only", reason=gate,
                    evidence={"detail": detail, "wallet": rec["wallet"],
                              "token": token_snapshot(tok)})
                continue
            self.shadow.mark("second-look", tok)
            sol = round(self._size_sol(tok, False, sol_price) * 0.5
                        * gate_mult, 4)
            if gate:
                self.shadow.mark("copy-muted", tok)
                self.audit.write(
                    "strategy", "second-look", mint=mint,
                    decision="reduce", reason=gate,
                    evidence={"detail": detail, "wallet": rec["wallet"],
                              "size_mult": gate_mult,
                              "token": token_snapshot(tok)})
            if sol < 0.01:
                self.audit.write(
                    "strategy", "second-look",
                    mint=mint,
                    decision="skip",
                    reason="size-too-small",
                    evidence={"size_sol": sol, "token": token_snapshot(tok)},
                )
                continue
            self.log(f"🔁 second look {tok.symbol}: price held above "
                     f"{rec['wallet'][:6]}…'s fill after {age / 60:.0f}m — "
                     f"half-size entry")
            ok = await self.open(tok, sol, "second-look", rec["wallet"],
                                 sol_price)
            self.audit.write(
                "strategy", "second-look",
                mint=mint,
                decision="enter" if ok else "blocked",
                reason="skip-disproved" if ok else "entry-gate",
                evidence={"leader_px": rec["leader_px"],
                          "wait_min": round(age / 60, 1),
                          "size_sol": sol, "token": token_snapshot(tok)},
            )

    async def run_second_look(self, sol_price: float) -> None:
        await self._second_look_sweep(sol_price)

    # ------------------------------------------ event-age gate (1C)

    def _event_age_verdict(self, ev: WalletEvent) -> tuple[bool, bool]:
        """(stale, age_unknown): the ONE event-age contract every lane
        reads (2026-09-09: the slow lane used to bypass it). The tracker
        marks an event stale when its chain time is older than
        tracker.max_event_age_s (0 = off: never marked, legacy byte for
        byte). blockTime missing = age unknown; while the gate is armed
        and tracker.missing_blocktime_is_stale holds, an unmarked ts=0
        event is refused here too — an unknown age never opens."""
        stale = bool(getattr(ev, "stale", False))
        age_unknown = not ev.ts
        if (age_unknown and not stale
                and float(getattr(self.cfg.tracker, "max_event_age_s", 0)
                          or 0) > 0
                and bool(getattr(self.cfg.tracker,
                                 "missing_blocktime_is_stale", True))):
            stale = True
        return stale, age_unknown

    def _note_stale_leader_flow(self, ev: WalletEvent) -> None:
        """Stale: leader flow is "since OUR entry" — a late event that
        happened AFTER we opened is real post-entry flow (a leader sell
        the WS missed and the poll net caught; leader-keep must not hold
        blind), one that predates the entry is not. No close fires from
        here either way — the kept clock simply resumes on the next
        ladder pass once _leader_exited reads true."""
        ev_ts = float(ev.ts or 0.0)
        pos = self.positions.get(ev.mint)
        if pos and ev_ts >= float(pos.opened or 0.0):
            self._note_leader_flow(ev.mint, ev.wallet, ev.side,
                                   ev.token_amount)
        gp = (getattr(self.ghost, "pos", None) or {}).get(ev.mint)
        if gp and ev_ts >= float(gp.get("opened") or 0.0):
            self.ghost.on_leader_event(ev.mint, ev.wallet, ev.side,
                                       ev.token_amount, ev.ts)

    def _audit_stale_skip(self, ev: WalletEvent, age_unknown: bool,
                          lane: str = "copy") -> None:
        """The typed refusal row (watch: copy/skip reason=stale-event or
        age-unknown; evidence.lane names the lane that refused)."""
        ev_ts = float(ev.ts or 0.0)
        self.audit.write(
            "copy", "skip", wallet=ev.wallet, mint=ev.mint, side=ev.side,
            decision="skip",
            reason="age-unknown" if age_unknown else "stale-event",
            evidence={"age_s": (round(time.time() - ev_ts, 1)
                                if ev_ts else None),
                      "age": "unknown" if age_unknown else "known",
                      "lane": lane,
                      "sig": ev.sig, "source": ev.source,
                      "sol_amount": ev.sol_amount,
                      "token_amount": ev.token_amount},
        )

    @DT.traced_lane("copy", buy_only=True)
    async def on_wallet_event(self, ev: WalletEvent, sol_price: float,
                              copy_allowed: bool = True,
                              observed_role: str | None = None):
        # cold attack A3.2 (round 4): one chain signature is booked once.
        # GMGN votes are not chain truth and keep their own cross-feed
        # dedupe (app.on_event); a chain event that raises mid-way is
        # un-booked so the tracker's owed-retry (A2) can deliver it again.
        key = None
        if ev.sig and ev.source != "gmgn_feed":
            key = f"{ev.wallet}|{ev.sig}|{ev.mint}|{ev.side}"
            if key in self._booked_events:
                self.audit.write(
                    "wallet", "event", wallet=ev.wallet, mint=ev.mint,
                    side=ev.side, decision="skip",
                    reason="duplicate-signature",
                    evidence={"sig": ev.sig, "source": ev.source,
                              "sol_amount": ev.sol_amount},
                )
                return
            self._booked_events[key] = None
            while len(self._booked_events) > BOOKED_EVENTS_MAX:
                self._booked_events.popitem(last=False)
        try:
            return await self._on_wallet_event_booked(
                ev, sol_price, copy_allowed=copy_allowed,
                observed_role=observed_role)
        except BaseException:
            if key is not None:
                self._booked_events.pop(key, None)
            raise

    async def _on_wallet_event_booked(self, ev: WalletEvent, sol_price: float,
                                      copy_allowed: bool = True,
                                      observed_role: str | None = None):
        c = self.cfg.copy
        gmgn_vote = ev.source == "gmgn_feed"
        if gmgn_vote:
            # GMGN is an indexed, secondhand feed. It may confirm a roster
            # leader's BUY, but it never supplies authority, size, or exits.
            copy_allowed = False
            observed_role = "watcher"
            if ev.side != "BUY":
                self.audit.write(
                    "wallet", "event", wallet=ev.wallet, mint=ev.mint,
                    side=ev.side, decision="skip", reason="gmgn-vote-buy-only",
                    evidence={"sig": ev.sig, "source": ev.source},
                )
                return
            ev = replace(ev, token_amount=0.0, sol_amount=0.0)
        self.audit.write(
            "wallet", "event",
            wallet=ev.wallet,
            mint=ev.mint,
            side=ev.side,
            decision="evaluate" if copy_allowed else "observe-only",
            reason="copy-allowed" if copy_allowed else "sensor-watch-only",
            evidence={"source": ev.source,
                      "source_lag_s": ev.source_lag_s,
                      "sol_amount": ev.sol_amount,
                      "token_amount": ev.token_amount,
                      "sig": ev.sig},
        )
        sensor_quorum = bool(getattr(c, "sensor_quorum", False))
        if gmgn_vote:
            if not sensor_quorum:
                self.audit.write(
                    "copy", "skip", wallet=ev.wallet, mint=ev.mint,
                    decision="skip", reason="gmgn-vote-disabled")
                return
            # Record the secondhand observation, then stop. A later chain-truth
            # roster BUY may consume this vote; this GMGN event itself can
            # never run token resolution, safety gates, sizing, or open().
            now = time.time()
            cutoff = now - c.convergence_window_min * 60
            sensors = self.sensor_buys.setdefault(ev.mint, {})
            sensors[ev.wallet] = (ev.ts or now, 0.0)
            sensors = {wallet: rec for wallet, rec in sensors.items()
                       if rec[0] >= cutoff}
            if sensors:
                self.sensor_buys[ev.mint] = sensors
                roles = self.sensor_roles.setdefault(ev.mint, {})
                roles[ev.wallet] = "watcher"
                self.sensor_roles[ev.mint] = {
                    wallet: roles.get(wallet, "watcher")
                    for wallet in sensors}
            else:
                self.sensor_buys.pop(ev.mint, None)
                self.sensor_roles.pop(ev.mint, None)
            self.audit.write(
                "copy", "observe", wallet=ev.wallet, mint=ev.mint,
                decision="record", reason="gmgn-vote-recorded")
            return
        # event-age gate (1C late events, 2026-09-01): the tracker marks an
        # event stale when its chain time is older than
        # tracker.max_event_age_s (0 = off: stale is never set and this
        # method runs exactly as before). A stale event is OLD information:
        # it may only update what is true regardless of when it arrived.
        stale, age_unknown = self._event_age_verdict(ev)
        if not stale:
            if ev.mint in self.positions:
                # every tracked wallet's move in a held mint feeds conviction —
                # not just the leader's
                self.conviction.note_event(ev.mint, ev.wallet, ev.side,
                                           ev.sol_amount, ev.ts)
            # leader-keep bookkeeping (ghost A/B): the ghost may still ride mints
            # the real book already closed — its leader-flow view must not stop
            # at self.positions. Buys are also remembered briefly so open() can
            # seed the ghost with the trigger buy's size.
            self.ghost.on_leader_event(ev.mint, ev.wallet, ev.side,
                                       ev.token_amount, ev.ts)
            # leader-keep bookkeeping (real book): track OUR leader's flow on the
            # held position so a >=50% sell releases a kept clock (_exit_ladder).
            self._note_leader_flow(ev.mint, ev.wallet, ev.side, ev.token_amount)
        else:
            self._note_stale_leader_flow(ev)
        # hold-share map (audit 2026-07-24): per-mint {wallet: net tokens} —
        # BUYS add, SELLS SUBTRACT (tok.smart_buyers only ever grew).
        # "smart wallets still HOLDING" lifted moon10 precision 15% -> 21%
        # on the same coins; convergence sizing reads this at entry.
        # Runs for stale events too: net tokens are net tokens whenever the
        # trade happened.
        self._note_hold_flow(ev.mint, ev.wallet, ev.side,
                             ev.token_amount or 0.0)
        if stale:
            # a stale event never seeds a trigger size, never votes in a
            # quorum/convergence window, never trips pile-in, never fires
            # leader-sold / leader-exit, never copies solo, never open()s.
            self._audit_stale_skip(ev, age_unknown)
            return
        if ev.side == "BUY" and ev.token_amount:
            self._leader_buy_tokens[(ev.mint, ev.wallet)] = (
                ev.token_amount, ev.ts or time.time())
            if len(self._leader_buy_tokens) > 500:
                cutoff = time.time() - 1800
                self._leader_buy_tokens = {
                    k: v for k, v in self._leader_buy_tokens.items()
                    if v[1] >= cutoff} or {}
        if ev.side == "SELL":
            pos = self.positions.get(ev.mint)
            mode = str(self.cfg.exits.follow_leader_sell).lower()
            if pos and mode in ("hard", "true") and pos.leader == ev.wallet:
                # era-2 exit truth: refresh the price AT close time — the
                # old resolve_token read returned the cache frozen at the
                # entry print (app.py's short-circuit) and booked flat closes
                price, src = await self._fresh_close_price(ev.mint)
                # whale rule (a): a scalper leader's sell takes HALF of a
                # promoted position; 💎 leaders keep full authority
                await self.close(ev.mint, price, "leader-sold", sol_price,
                                 self._whale_leader_frac(ev.mint, pos, price),
                                 price_src=src)
                return
            # leader-keep: we borrowed a 💎 leader's patience (the clock was
            # suppressed), so we leave when THEY do — a cumulative >=50% sell
            # of what they bought since our entry. Judgment exits already ran.
            if (pos and getattr(self.cfg.exits, "leader_keep", False)
                    and pos.leader == ev.wallet
                    and self._leader_exited(pos)):
                # era-2 exit truth: same refresh as leader-sold — 537 of
                # 1,081 leader-exit closes booked exactly exit == entry off
                # the frozen cache (pricing-truth-verification.md A.1)
                price, src = await self._fresh_close_price(ev.mint)
                # whale rule (a) applies here too: leader-exit takes half
                # of a whale position unless the leader grades 💎
                await self.close(ev.mint, price, "leader-exit", sol_price,
                                 self._whale_leader_frac(ev.mint, pos, price),
                                 price_src=src)
                return
            # soft mode: the flow note above is enough — the conviction ladder
            # reacts on the next refresh with full context, not a knee jerk
            return
        # third-buyer diary (record only): another proven wallet — roster or
        # sensor — buying a mint we ALREADY hold. Not a trade signal yet; we
        # record it to learn whether a 3rd independent buyer marks the runners
        # (a future add / hold-longer trigger).
        if ev.side == "BUY":
            self._note_extra_buyer(ev)

        if not copy_allowed and ev.side == "BUY" and self._copy_grade_failed(
                ev.wallet):
            # 4b: a sensor the copy grade demoted — comeback evidence
            await self._mark_copy_grade_shadow(ev)

        if not copy_allowed and not sensor_quorum:
            self.audit.write("copy", "skip", wallet=ev.wallet, mint=ev.mint,
                             decision="skip", reason="sensor-watch-only")
            return

        # BUY: convergence bookkeeping (cluster-aware — N wallets run by one
        # entity are one opinion, not N confirmations). Sensor (watch-only)
        # buys register in a PARALLEL window: they can COMPLETE a pair with a
        # roster leader, but never trigger a solo copy.
        window = c.convergence_window_min * 60
        now = time.time()
        cutoff = now - window
        dest = (self.recent_buys if copy_allowed
                else self.sensor_buys).setdefault(ev.mint, {})
        dest[ev.wallet] = (ev.ts or now, float(ev.sol_amount or 0.0))
        if not copy_allowed:
            role = (observed_role if observed_role in {"watcher", "sensor"}
                    else "sensor")
            self.sensor_roles.setdefault(ev.mint, {})[ev.wallet] = role
        self._conviction_note_buy(ev.mint, ev.wallet, ev.ts or now,
                                  copy_allowed)
        roster = {w: rec for w, rec in self.recent_buys.get(ev.mint, {}).items()
                  if rec[0] >= cutoff}
        if roster:
            self.recent_buys[ev.mint] = roster
        elif ev.mint in self.recent_buys:
            del self.recent_buys[ev.mint]
        sensors = {w: rec for w, rec in self.sensor_buys.get(ev.mint, {}).items()
                   if rec[0] >= cutoff}
        if sensors:
            self.sensor_buys[ev.mint] = sensors
        elif ev.mint in self.sensor_buys:
            del self.sensor_buys[ev.mint]
        if sensors:
            roles = self.sensor_roles.get(ev.mint, {})
            self.sensor_roles[ev.mint] = {
                wallet: roles.get(wallet, "sensor") for wallet in sensors}
        else:
            self.sensor_roles.pop(ev.mint, None)
        if self.clusters is not None:
            linked = self.clusters.add_buy(ev.wallet, ev.mint, ev.ts)
            if linked:
                self.log(f"🕸 cluster detected: {ev.wallet[:6]}… ↔ {linked[:6]}… "
                         f"(co-buying across mints — treating as one entity)")
                self.journal("cluster_link", a=ev.wallet, b=linked, mint=ev.mint)
        # combined quorum: roster leaders + sensors, deduped by funding
        # cluster. A valid pair still needs >=1 roster leader — a sensor is a
        # second opinion, never the whole thesis.
        combined = {**sensors, **roster}     # roster wins on key collision
        if self.clusters is not None:
            independent = self.clusters.independent_count(combined)
        else:
            independent = len(combined)
        roster_present = bool(roster)
        convergence = independent >= 2 and roster_present
        sensor_assisted = convergence and bool(sensors)
        # pile-in override (the Jimothy fix): when the team keeps piling
        # into one coin, accumulated evidence may punch through the OPS
        # gates below (slot caps, cooldown, sensor-only). Safety, rug,
        # breaker, slip and chase gates are NEVER overridden.
        conviction, conv_roster = self._conviction_state(ev.mint, now)
        conviction_used: list[str] = []       # ops gates actually bypassed
        if len(combined) >= 2 and not convergence and roster_present:
            self._log_once(("cluster", ev.mint),
                           f"🕸 {len(combined)} wallets on {ev.mint[:6]}… "
                           f"but same cluster — convergence discounted")

        # sensor-triggered events never copy solo. They ride a pair only when
        # it already contains a roster leader; otherwise they are recorded.
        leader_wallet = ev.wallet
        if not copy_allowed:
            if convergence:
                # copy under the roster leader's name so leader-keep and the
                # follow-out track a real proven wallet, not the sensor.
                # A banned or transfer-failed leader keeps its quorum vote
                # but never the booking: prefer a clean roster wallet when
                # one is here (none clean falls through to the gates below).
                pool = {w: rec for w, rec in roster.items()
                        if self._leader_can_book(w)} or roster
                leader_wallet = max(pool, key=pool.get)
            elif conviction and not gmgn_vote:
                # a sensor buy may TRIP the pile-in; the entry books under
                # the freshest roster leader when one is in the window. A
                # sensor-waiver pile (no roster co-timing) books under the
                # triggering sensor — its copies still feed leader stats
                # and the transfer test like any leader.
                if conv_roster:
                    pool = {w: rec for w, rec in conv_roster.items()
                            if self._leader_can_book(w)} or conv_roster
                    leader_wallet = max(pool, key=pool.get)
                conviction_used.append("sensor-watch-only")
            else:
                if (independent >= 2 and not roster_present
                        and not gmgn_vote):
                    await self._mark_sensor_only(ev, sensors)
                self.audit.write("copy", "skip", wallet=ev.wallet,
                                 mint=ev.mint, decision="skip",
                                 reason="sensor-watch-only")
                return

        buys = combined
        # wide-window convergence (measurement only): convergence is the only
        # above-coinflip signal on the book (0.67 hit, n=6). This scores
        # whether a wider window keeps that edge BEFORE any sizing trusts it.
        # Roster-triggered only, to keep the measurement comparable.
        independent_wide = 0
        if copy_allowed:
            wide_window = float(getattr(c, "convergence_window_wide_min",
                                        45)) * 60
            wide = self.recent_buys_wide.setdefault(ev.mint, {})
            wide[ev.wallet] = ev.ts or now
            wide_cutoff = now - wide_window
            for w in [w for w, t in wide.items() if t < wide_cutoff]:
                del wide[w]
            independent_wide = (self.clusters.independent_count(wide)
                                if self.clusters is not None else len(wide))

        # banned-leader gate (owner 2026-08-14): a banned wallet never
        # TRIGGERS an entry (ev.wallet) and never has one BOOKED in its
        # name (leader_wallet — they differ on sensor-triggered entries).
        # It sits ABOVE the convergence fork on purpose: the timed mute /
        # transfer test below run only `if not convergence`, the hole BbH4
        # rode for 23 convergence entries. The vote already registered
        # above, so a clean wallet's next buy still converges WITH the
        # banned wallet counted in the quorum — that right stays.
        banned_actor = next((w for w in (leader_wallet, ev.wallet)
                             if self._leader_banned(w)), "")
        if banned_actor:
            self._log_once(("banned-leader", ev.mint, banned_actor),
                           f"🚫 {banned_actor[:6]}… banned leader on "
                           f"{ev.mint[:6]}… — vote counted, no entry")
            self.audit.write("copy", "skip", wallet=banned_actor,
                             mint=ev.mint, decision="shadow-only",
                             reason="banned-leader",
                             evidence={"trigger": ev.wallet,
                                       "booking": leader_wallet,
                                       "convergence": convergence})
            return

        if not c.enabled:
            self.audit.write("copy", "skip", wallet=ev.wallet, mint=ev.mint,
                             decision="skip", reason="copy-disabled")
            return
        why = self.breaker(sol_price)
        if why:
            self.log(f"⛔ skip {ev.mint[:6]}…: {why}")
            self.audit.write("copy", "skip", wallet=ev.wallet, mint=ev.mint,
                             decision="skip", reason=why)
            return
        entry_reason = "convergence" if convergence else f"copy:{leader_wallet}"
        # per-leader concurrency cap: one wallet can't squat 3+ chairs (three
        # overnight copies from a single leader blocked the SOLdiers golden
        # entry). Convergence overrides — a multi-wallet signal is not "one
        # leader again".
        leader_cap = int(getattr(c, "max_positions_per_leader", 0))
        if (not convergence and leader_cap
                and ev.mint not in self.positions
                and self._leader_position_count(leader_wallet) >= leader_cap):
            if conviction:
                conviction_used.append("leader-slot-cap")
            else:
                self.audit.write(
                    "copy", "skip", wallet=ev.wallet, mint=ev.mint,
                    decision="skip", reason="leader-slot-cap",
                    evidence={"leader": leader_wallet,
                              "held":
                              self._leader_position_count(leader_wallet),
                              "cap": leader_cap},
                )
                return
        if ev.mint in self.positions or self._slot_full(entry_reason):
            # convergence never trips this: open() evicts a weak experiment
            # to seat it, so let it through to open() to do that. A pile-in
            # passes the seat gate the same way — but holding the coin
            # already is never a miss, so already-held always stands.
            if ev.mint in self.positions:
                self.audit.write("copy", "skip", wallet=ev.wallet,
                                 mint=ev.mint, decision="skip",
                                 reason="already-held",
                                 evidence={"open_positions":
                                           len(self.positions)})
                return
            if convergence:
                pass
            elif conviction:
                conviction_used.append("max-open-positions")
            else:
                self.audit.write(
                    "copy", "skip",
                    wallet=ev.wallet,
                    mint=ev.mint,
                    decision="skip",
                    reason="max-open-positions",
                    evidence={"open_positions": len(self.positions)},
                )
                return
        if time.time() - self.recently_closed.get(ev.mint, 0) < REENTRY_COOLDOWN_S:
            # the leader re-buying a mint we just stopped out of is how a
            # copy-bot martingales into a loser — same rule as every other
            # lane. Exception: the whole team re-buying is not one leader
            # martingaling, it is the pile-in signal itself.
            if conviction:
                conviction_used.append("reentry-cooldown")
            else:
                self.audit.write("copy", "skip", wallet=ev.wallet,
                                 mint=ev.mint,
                                 decision="skip", reason="reentry-cooldown")
                return

        tok = None
        if self.resolve_token:
            tok = await self.resolve_token(ev.mint)
        if tok is None:
            self.audit.write("copy", "skip", wallet=ev.wallet, mint=ev.mint,
                             decision="skip", reason="no-token-data")
            return
        if convergence:
            tok.smart_buyers |= set(buys)
            share, holders_n = self.hold_share(ev.mint)
            # experiment 3 (verdict 08-11): AG attention rides on every
            # convergence mark so the +$301/−$267 split re-measures itself
            # on fresh data — record-only, sizing/gates untouched
            ag = self.ag.attention(ev.mint)
            dev = self.devintel.state(ev.mint)   # exp 4 join key
            xh = self.xheat.snapshot(ev.mint)    # x_heat top-marker sample
            self.shadow.mark("convergence", tok, extra={
                "ag_called": ag.get("called"),
                "ag_min_ago": ag.get("first_call_min_ago"),
                "ag_calls": ag.get("calls", 0),
                "dev_exited_early": dev.get("exited_early"),
                "dev_still_holding": dev.get("still_holding"),
                "x_mentions_1h": xh.get("mentions_1h"),
                "x_authors_1h": xh.get("authors_1h"),
                "x_heat": xh.get("x_heat"),
                "hold_share": round(share, 2)})
            # ---- refusal-only entry gates (2026-07-29; knob 0 = off) ----
            # The mark above stays: the signal keeps being scored so the
            # gates' counterfactual is measurable against the audit skips.
            # RED-CANDLE: the team piling into a coin mid-dump is the
            # retrace-dip class (~$90/48h: KOSPI m5 -23 / Ciel -33 /
            # UNDERDOG -21, all 07-29, all stopped within minutes).
            red_bar = float(getattr(c, "convergence_red_candle_m5", 0.0)
                            or 0.0)
            if red_bar < 0 and tok.chg_m5 <= red_bar:
                self.log(f"🕯 red candle on {tok.symbol}: m5 "
                         f"{tok.chg_m5:+.0f}% <= {red_bar:.0f}% — "
                         f"convergence entry refused")
                self.audit.write(
                    "copy", "skip", wallet=ev.wallet, mint=ev.mint,
                    symbol=tok.symbol, decision="skip", reason="red-candle",
                    evidence={"m5": round(tok.chg_m5, 2),
                              "h1": round(tok.chg_h1, 2),
                              "fdv": round(tok.fdv, 2),
                              "red_candle_m5": red_bar,
                              "token": token_snapshot(tok)})
                return
            # NEWBORN: no convergence entries on coins BORN younger than the
            # knob (minihard 07-29: entered 35s after launch, -$31 in 46s).
            # tok.age_min alone was the wrong clock: pair sources reset
            # pair_created_ms to the NEW pool at graduation, which read
            # Cowsem (07-30, 130 min from birth) as "0.62 min old" and
            # refused graduated $1.5M-fdv majors as newborns — UNAWARE,
            # skipped at a false 1.34 min, did ~13x after. _birth_age_min
            # ranks the birth evidence; floors and unknowns never refuse
            # (refusal needs evidence — existing doctrine).
            min_age = float(getattr(c, "convergence_min_age_min", 0.0) or 0.0)
            if min_age > 0:
                age, exact, age_src = self._birth_age_min(tok)
                if exact and age is not None and age < min_age:
                    self.log(f"🐣 {tok.symbol} is {age:.1f} min from birth "
                             f"(< {min_age:g}, {age_src}) — convergence "
                             f"entry refused")
                    self.audit.write(
                        "copy", "skip", wallet=ev.wallet, mint=ev.mint,
                        symbol=tok.symbol, decision="skip",
                        reason="too-young",
                        evidence={"age_min": round(age, 2),
                                  "age_src": age_src,
                                  "min_age_min": min_age,
                                  "token": token_snapshot(tok)})
                    return
            # buyers STILL net-holding = the strongest version of the
            # signal (audit 2026-07-24: moon10 15% -> 21% on same coins);
            # applied to sizing below
            hold_boost = (float(getattr(c, "hold_share_boost", 1.0))
                          if holders_n >= 3 and share >= 0.5 else 1.0)
            # crowd-in sizing (backtest 2026-07-28, 190 post-fix entries):
            # (a) the tracked-SOL already piled into this window says how
            # LATE we are — >= crowd_in_sol_half SOL earned $0.35/pos vs
            # lane avg $3.24, so that cell rides at half stake (0 = off);
            # (b) an independent quorum EXACTLY 3 wide was the best cell
            # ($5.54/pos) — width3_boost sizes it up, and deliberately
            # never scales wider (4+ measured worse). Both apply inside
            # _size_sol so every cap still binds after them.
            crowd_sol = sum(rec[1] for rec in buys.values())
            half_at = float(getattr(c, "crowd_in_sol_half", 0.0) or 0.0)
            crowd_mult = 0.5 if half_at > 0 and crowd_sol >= half_at else 1.0
            width3_mult = (float(getattr(c, "width3_boost", 1.0) or 1.0)
                           if independent == 3 else 1.0)
        elif independent_wide >= 2:
            # ≥2 independent clusters inside the wide window but NOT the
            # normal one: shadow-score it, change nothing about the entry
            self.shadow.mark("convergence-wide", tok)
        trip_min = self.cfg.honeypot.min_roundtrip_pct
        # authorities must be affirmatively renounced (None = the RPC read
        # failed, not "probably fine") — paper obeys the same rule so paper
        # evidence keeps predicting live behavior
        authorities_ok = (tok.mint_renounced is True
                          and tok.freeze_renounced is True)
        if (tok.verdict == "🔴" or tok.safety < c.require_safety
                or not authorities_ok
                or (tok.roundtrip_pct is not None and tok.roundtrip_pct < trip_min)):
            self.log(f"⛔ won't copy {tok.symbol}: safety {tok.safety:.0f} "
                     f"verdict {tok.verdict}")
            self.journal("copy_rejected", mint=ev.mint, symbol=tok.symbol,
                         safety=tok.safety, wallet=ev.wallet)
            self._note_authority_reject(ev.mint)   # re-look 'cleaned' watch
            reject_reason = ("bad-roundtrip" if tok.roundtrip_pct is not None
                            and tok.roundtrip_pct < trip_min
                            else "authorities-unverified" if not authorities_ok
                            else "safety")
            self.audit.write(
                "copy", "skip",
                wallet=ev.wallet,
                mint=ev.mint,
                decision="reject",
                reason=reject_reason,
                evidence={"require_safety": c.require_safety,
                          "min_roundtrip_pct": trip_min,
                          "token": token_snapshot(tok)},
            )
            # the cohort this refusal creates was invisible from 07-02 to
            # 08-04 (returns wrote no mark; the brief's "safety-rejected"
            # panel was actually reading slip/chase skips). `hard` legs are
            # mechanical scams (honeypot/roundtrip/authorities) and stay
            # permanently ineligible for any second-chance math — soft legs
            # (reputation judgments) are the measurable cohort.
            self.shadow.mark("safety-rejected", tok, extra={
                "reject_reason": reject_reason,
                "rug_reasons": self.active_rug_reasons(tok),
                "hard": (reject_reason != "safety"
                         or bool(self.hard_rug_reasons(tok))),
            })
            return

        # ---- copyability guards: their PnL is not our PnL ----
        # the leader's exact fill rides in the parsed event; if the price has
        # already run past it, we would be buying the exit liquidity for the
        # very move we are copying
        lead_px = (ev.sol_amount / ev.token_amount * sol_price
                   if ev.token_amount else 0.0)
        if lead_px and tok.price_usd:
            slip = (tok.price_usd / lead_px - 1) * 100
            if slip > c.max_entry_slip_pct:
                self.log(f"🐢 too late on {tok.symbol}: +{slip:.0f}% over "
                         f"{ev.wallet[:6]}…'s fill — skipping")
                self.journal("copy_slip_skip", mint=ev.mint, wallet=ev.wallet,
                             slip_pct=round(slip, 1))
                self.shadow.mark("copy-skipped", tok)
                self._watch_second_look(ev.mint, lead_px, ev.wallet)
                self.audit.write(
                    "copy", "skip",
                    wallet=ev.wallet,
                    mint=ev.mint,
                    decision="skip",
                    reason="entry-slip",
                    evidence={"slip_pct": round(slip, 1),
                              "max_entry_slip_pct": c.max_entry_slip_pct,
                              "leader_price": lead_px,
                              "token": token_snapshot(tok)},
                )
                return
        if not convergence and tok.chg_m5 > c.max_chase_m5_pct:
            self._log_once(("chase", ev.mint),
                           f"🐢 {ev.wallet[:6]}… is chasing {tok.symbol} "
                           f"(+{tok.chg_m5:.0f}% m5) — not compounding "
                           f"lateness")
            self.journal("copy_chase_skip", mint=ev.mint, wallet=ev.wallet,
                         chg_m5=round(tok.chg_m5, 1))
            self.shadow.mark("copy-skipped", tok)
            self._watch_second_look(ev.mint, lead_px or tok.price_usd,
                                    ev.wallet)
            self.audit.write(
                "copy", "skip",
                wallet=ev.wallet,
                mint=ev.mint,
                decision="skip",
                reason="chasing-candle",
                evidence={"chg_m5": round(tok.chg_m5, 1),
                          "max_chase_m5_pct": c.max_chase_m5_pct,
                          "token": token_snapshot(tok)},
            )
            return
        size_mult = 1.0
        if (not convergence and not conviction_used
                and self.lane_size_mult(False, leader_wallet) <= 1.0):
            # solo scalp-copies leak by construction (measured 48h: leader
            # +14.6% median on his wins -> us -3.0% on the same coins; all
            # copy profit comes from runners). Plain solo copies ride at
            # reduced stake; convergence/pile-in/S💎-led keep full size.
            size_mult *= float(getattr(c, "solo_copy_size_mult", 1.0))
        # one safety check for EVERY lane (4c, owner 2026-09-25): solo copy,
        # convergence, pile-in and sensor-completed pairs all book in
        # leader_wallet's name, so leader_wallet is what is judged. Until
        # 09-25 this ran only `if not convergence:` — the hole the banned
        # list above was patching by hand.
        gate, detail, gate_mult = self._leader_copy_gate(leader_wallet)
        if gate in ("transfer-test", "copy-grade"):
            # hard stop — measured on our own money, so no override
            # (pile-in included) and no reduced-size compromise. The
            # copy grade (4a) is the durable report card; the transfer
            # test is its 7-day tripwire.
            self.shadow.mark("copy-muted", tok,          # comeback evidence
                             extra={"leader": leader_wallet, "gate": gate})
            self.log(f"🚫 {gate.replace('-', ' ')}: {leader_wallet[:6]}… "
                     f"({detail}) — not copying"
                     f"{' (convergence)' if convergence else ''}")
            self.audit.write("copy", "skip", wallet=leader_wallet,
                             mint=ev.mint, decision="shadow-only",
                             reason=gate,
                             evidence={"detail": detail,
                                       "convergence": convergence,
                                       "trigger": ev.wallet,
                                       "token": token_snapshot(tok)})
            return
        if gate == "leader-muted":
            # copy-muted outcomes graded IDENTICAL to copy-taken (hit 0.40
            # vs 0.42, median -3.2% vs -3.7%, n=129) — the mute filtered
            # nothing, so a muted leader now trades at reduced size
            # instead of not at all. muted_size_mult 0.0 restores the skip.
            self.shadow.mark("copy-muted", tok)   # evidence keeps accruing
            if gate_mult <= 0:
                self.log(f"🔇 {leader_wallet[:6]}… muted ({detail}) — "
                         f"shadow only")
                self.audit.write("copy", "skip", wallet=leader_wallet,
                                 mint=ev.mint, decision="shadow-only",
                                 reason="leader-muted",
                                 evidence={"muted": detail,
                                           "convergence": convergence,
                                           "trigger": ev.wallet,
                                           "token": token_snapshot(tok)})
                return
            size_mult *= gate_mult     # composes with the solo-copy discount
            self.log(f"🔇 {leader_wallet[:6]}… muted ({detail}) — copying "
                     f"at {gate_mult:.0%} size")
            self.audit.write("copy", "size", wallet=leader_wallet,
                             mint=ev.mint, decision="reduce",
                             reason="leader-muted",
                             evidence={"muted": detail,
                                       "size_mult": gate_mult,
                                       "convergence": convergence,
                                       "trigger": ev.wallet,
                                       "token": token_snapshot(tok)})
        self.shadow.mark("copy-taken", tok)   # same phantom basis as skips

        sol = round(self._size_sol(tok, convergence, sol_price,
                                   leader=leader_wallet,
                                   conv_mult=(crowd_mult * width3_mult
                                              if convergence else 1.0))
                    * size_mult
                    * (hold_boost if convergence else 1.0), 4)
        if sol < 0.01:
            self.audit.write("copy", "skip", wallet=ev.wallet, mint=ev.mint,
                             decision="skip", reason="size-too-small",
                             evidence={"size_sol": sol,
                                       "token": token_snapshot(tok)})
            return
        reason = ("convergence" if convergence
                  else f"conviction:{leader_wallet[:6]}" if conviction_used
                  else f"copy:{leader_wallet[:6]}")
        ok = await self.open(tok, sol, reason, leader_wallet, sol_price)
        if ok and convergence:
            # stamp the crowd-in sizing inputs on the position (size_mult
            # precedent) so the briefs can grade the change cell by cell
            pos = self.positions.get(ev.mint)
            if pos is not None:
                pos.evidence["crowd_in_mult"] = crowd_mult
                pos.evidence["width3_mult"] = width3_mult
                pos.evidence["crowd_sol_window"] = round(crowd_sol, 2)
                pos.evidence["quorum_width"] = independent
            if crowd_mult != 1.0 or width3_mult != 1.0:
                self.audit.write(
                    "copy", "size", wallet=leader_wallet, mint=ev.mint,
                    decision="size", reason="convergence-crowd-sizing",
                    evidence={"crowd_in_mult": crowd_mult,
                              "width3_mult": width3_mult,
                              "crowd_sol_window": round(crowd_sol, 2),
                              "width": independent})
        if ok and conviction_used:
            self.conviction_last[ev.mint] = now
            self.conviction_count += 1
            self.save()       # counter to disk NOW — a deploy restart
                              # must not refund the daily override cap
            book = self.conviction_buys.get(ev.mint, {})
            self.log(f"⚡ pile-in: {len(book)} proven wallets "
                     f"({len(conv_roster)} roster) piled into {tok.symbol} — "
                     f"forced entry past {', '.join(conviction_used)}")
            self.audit.write(
                "copy", "enter", wallet=leader_wallet, mint=ev.mint,
                decision="enter", reason="conviction-override",
                evidence={"bypassed": conviction_used,
                          "wallets": len(book),
                          "roster": len(conv_roster),
                          "leader": leader_wallet,
                          "count_today": self.conviction_count})
        if ok and sensor_assisted:
            # a sensor completed this pair — flag the position + audit so the
            # brief can grade sensor-assisted entries against pure-roster ones
            pos = self.positions.get(ev.mint)
            if pos is not None:
                pos.sensor_assisted = True
            self.audit.write("copy", "enter", wallet=leader_wallet,
                             mint=ev.mint, decision="enter",
                             reason="convergence",
                             evidence={"sensor_assisted": True,
                                       "sensors": list(sensors),
                                       "leader": leader_wallet})

    def _slow_open_count(self) -> int:
        return sum(1 for p in self.positions.values()
                   if p.reason.startswith("slow-copy"))

    @DT.traced_lane("slow-copy", buy_only=True)
    async def on_slow_event(self, ev: WalletEvent, sol_price: float):
        """Slow-copy lane: follow a day-scale wallet with day-scale exits.

        The copy lag that eats the fast lane (their fill -> our fill, 1-2s,
        ~8 cents/trade over 749 closes) rounds to zero on a hold measured in
        days. The leader IS the thesis, so their sell closes our position;
        between their buy and their sell only the rug reflexes, the stop and
        a wide trail interfere (exit overrides in _exit_ladder). PAPER only.
        """
        c = self.cfg.copy
        self.audit.write(
            "wallet", "event",
            wallet=ev.wallet, mint=ev.mint, side=ev.side,
            decision="evaluate", reason="slow-leader",
            evidence={"sol_amount": ev.sol_amount, "sig": ev.sig},
        )
        # event-age gate (1C parity, 2026-09-09): App routes slow-roster
        # events here, never through on_wallet_event, so the 09-01 gate
        # did not cover this lane — a day-old BUY booked a paper copy.
        # Same verdict, same bookkeeping split, same typed refusal row.
        stale, age_unknown = self._event_age_verdict(ev)
        pos = self.positions.get(ev.mint)
        if stale:
            self._note_stale_leader_flow(ev)
        else:
            if pos is not None:
                self.conviction.note_event(ev.mint, ev.wallet, ev.side,
                                           ev.sol_amount, ev.ts)
            # same leader-flow bookkeeping as the fast path: the ghost
            # mirrors slow copies too, and its leader-keep view must
            # survive our exit
            self.ghost.on_leader_event(ev.mint, ev.wallet, ev.side,
                                       ev.token_amount, ev.ts)
            self._note_leader_flow(ev.mint, ev.wallet, ev.side,
                                   ev.token_amount)
            if ev.side == "BUY" and ev.token_amount:
                self._leader_buy_tokens[(ev.mint, ev.wallet)] = (
                    ev.token_amount, ev.ts or time.time())
        if ev.side == "SELL":
            if (pos is not None and pos.reason.startswith("slow-copy")
                    and pos.leader == ev.wallet):
                price = None
                if self.resolve_token:
                    t = await self.resolve_token(ev.mint)
                    if t is not None and t.price_usd:
                        price = t.price_usd
                self.log(f"🐢 slow leader {ev.wallet[:6]}… sold "
                         f"{pos.symbol} — following out")
                await self.close(ev.mint, price, "slow-leader-sold", sol_price)
            return
        if stale:
            # never an entry: refused before the ban/cooldown/token/regime
            # gates so nothing downstream sees it. A stale leader SELL
            # above still follows out on purpose — this lane has no
            # leader-keep fallback, and the leader IS the thesis.
            self._audit_stale_skip(ev, age_unknown, lane="slow-copy")
            return
        if self._leader_banned(ev.wallet):
            # owner 2026-08-14: banned leaders never book — the slow lane
            # included (the roster refreshes at runtime, so a banned wallet
            # could be promoted here later). The SELL follow-out above still
            # manages any existing position; only a NEW entry is refused.
            self.audit.write("strategy", "slow-copy", mint=ev.mint,
                             decision="shadow-only", reason="banned-leader",
                             evidence={"wallet": ev.wallet})
            return
        if self.executor is not None or ev.mint in self.positions:
            DT.lane_skip(self, ev.mint, "slow-copy",
                         "live-mode" if self.executor is not None else "already-held")
            return
        if time.time() - self.recently_closed.get(ev.mint, 0) < REENTRY_COOLDOWN_S:
            self.audit.write("strategy", "slow-copy", mint=ev.mint,
                             decision="skip", reason="reentry-cooldown",
                             evidence={"wallet": ev.wallet})
            return
        tok = None
        if self.resolve_token:
            tok = await self.resolve_token(ev.mint)
        if tok is None:
            self.audit.write("strategy", "slow-copy", mint=ev.mint,
                             decision="skip", reason="no-token-data",
                             evidence={"wallet": ev.wallet})
            return
        # same vetting bar as the fast copy lane — patience is not a waiver
        trip_min = self.cfg.honeypot.min_roundtrip_pct
        if (tok.verdict == "🔴" or tok.safety < c.require_safety
                or tok.mint_renounced is not True
                or tok.freeze_renounced is not True
                or (tok.roundtrip_pct is not None
                    and tok.roundtrip_pct < trip_min)):
            self.audit.write(
                "strategy", "slow-copy",
                mint=ev.mint, decision="reject", reason="safety",
                evidence={"wallet": ev.wallet, "token": token_snapshot(tok)},
            )
            return
        # 4c: the slow lane books in the leader's name too — same copy gate
        # as every other lane (transfer test refuses; a mute reduces or
        # refuses per muted_size_mult)
        gate, gate_detail, gate_mult = self._leader_copy_gate(ev.wallet)
        if gate and gate_mult <= 0:
            self.shadow.mark("copy-muted", tok,
                             extra={"leader": ev.wallet, "gate": gate})
            self.audit.write("strategy", "slow-copy", mint=ev.mint,
                             decision="shadow-only", reason=gate,
                             evidence={"detail": gate_detail,
                                       "wallet": ev.wallet,
                                       "token": token_snapshot(tok)})
            return
        # signal is buyable from here: the mark rides every outcome below, so
        # a parked lane keeps building the evidence that re-arms it
        self.shadow.mark("slow-copy", tok)
        if not getattr(c, "slow_copy_paper", False):
            self.audit.write("strategy", "slow-copy", mint=ev.mint,
                             decision="skip", reason="disabled",
                             evidence={"wallet": ev.wallet,
                                       "token": token_snapshot(tok)})
            return
        rate, n = self.shadow.recent_hit_rate(kinds=("slow-copy",),
                                              lookback=c.regime_lookback,
                                              path_aware=True)
        min_samples = int(getattr(c, "min_regime_samples", 6))
        regime_ok = n >= min_samples and rate >= c.regime_min_hit
        # same doctrine as fresh-green: no entries before min evidence. The
        # lane starts parked and self-arms once its own marks (which accrue
        # while parked) clear the bar.
        if regime_ok != self._slow_regime_ok:
            self._slow_regime_ok = regime_ok
            self.log(f"{'☀️ regime clear' if regime_ok else '🌧 regime gate'}: "
                     f"{rate:.0%} hit over last {n} signals — slow-copy "
                     f"{'hunting' if regime_ok else 'parked'}")
        if not regime_ok:
            if await self._maybe_explore_probe("slow-copy", tok, sol_price):
                return
            self.audit.write("strategy", "slow-copy", mint=ev.mint,
                             decision="shadow-only", reason="regime-parked",
                             evidence={"hit_rate": round(rate, 3),
                                       "samples": n,
                                       "token": token_snapshot(tok)})
            return
        if (self._slow_open_count() >= int(getattr(c, "slow_max_open", 2))
                or len(self.positions) >= self._max_open()
                or self.breaker(sol_price)):
            self.audit.write(
                "strategy", "slow-copy",
                mint=ev.mint, decision="skip",
                reason=("slow-max-open"
                        if self._slow_open_count()
                        >= int(getattr(c, "slow_max_open", 2))
                        else "max-open-positions"
                        if len(self.positions) >= self._max_open()
                        else "breaker"),
                evidence={"slow_open": self._slow_open_count(),
                          "token": token_snapshot(tok)},
            )
            return
        sol = round(float(getattr(c, "slow_size_sol", 0.05)) * gate_mult, 4)
        if gate:
            self.shadow.mark("copy-muted", tok)
            self.audit.write("strategy", "slow-copy", mint=ev.mint,
                             decision="reduce", reason=gate,
                             evidence={"detail": gate_detail,
                                       "wallet": ev.wallet,
                                       "size_mult": gate_mult,
                                       "token": token_snapshot(tok)})
        if sol < 0.01:
            DT.lane_skip(self, ev.mint, "slow-copy", "size-too-small", size_sol=sol)
            return
        ok = await self.open(tok, sol, f"slow-copy:{ev.wallet[:6]}",
                             ev.wallet, sol_price)
        self.audit.write(
            "strategy", "slow-copy",
            mint=ev.mint,
            decision="enter" if ok else "blocked",
            reason="slow-leader-buy" if ok else "entry-gate",
            evidence={"wallet": ev.wallet, "size_sol": sol,
                      "token": token_snapshot(tok)},
        )
        if ok:
            self.log(f"🐢 slow copy {tok.symbol}: following "
                     f"{ev.wallet[:6]}… (day-scale exits)")

    def third_strike_flagged(self, mint: str) -> bool:
        """True from the mint's Nth booked open (exits.third_strike_min_opens)
        inside STRIKE_WINDOW_S. 0 = feature dark. The flag changes EXITS only
        — a flagged mint's normal full closes keep third_strike_bag_frac as a
        trailed bag instead of selling 100% (owner-approved 2026-08-04)."""
        n = int(getattr(self.cfg.exits, "third_strike_min_opens", 0) or 0)
        if n <= 0:
            return False
        cut = time.time() - STRIKE_WINDOW_S
        hits = [x for x in self.strike_opens.get(mint, []) if x > cut]
        if hits:
            self.strike_opens[mint] = hits
        else:
            self.strike_opens.pop(mint, None)
        return len(hits) >= n

    def _paper_bag_choice(self, pos: Position, why: str,
                          fraction: float) -> tuple[float, str] | None:
        """Choose a retained bag without mutating the position."""
        if (fraction < 1.0 or why in RUG_EXIT_REASONS
                or why in MAX_AGE_EXIT_REASONS
                or pos.mint in self.micro_bags or pos.qty <= 0):
            return None
        ecfg = self.cfg.exits
        bag_liq = float(getattr(ecfg, "micro_bag_liq_max", 0) or 0)
        micro_ok = (bag_liq > 0
                    and (getattr(pos, "entry_liq", 0) or 0) < bag_liq)
        ts_frac = float(getattr(ecfg, "third_strike_bag_frac", 0) or 0)
        strike_ok = (ts_frac > 0 and why != "stop-loss"
                     and self.third_strike_flagged(pos.mint))
        if not micro_ok and not strike_ok:
            return None
        micro_frac = float(getattr(ecfg, "micro_bag_frac", 0.12))
        if strike_ok and (not micro_ok or ts_frac >= micro_frac):
            frac, kind = ts_frac, "third-strike"
        else:
            frac, kind = micro_frac, "micro"
        return (frac, kind) if 0 < frac < 1 else None

    @staticmethod
    def _normalize_position_paper_raw(pos: Position) -> tuple[int, bool]:
        if (not isinstance(pos.decimals, int) or isinstance(pos.decimals, bool)
                or not 0 <= pos.decimals <= 18):
            return 0, False
        evidence = pos.evidence if isinstance(pos.evidence, dict) else {}
        exact = _strict_positive_u64(evidence.get("paper_qty_raw"))
        if exact is not None:
            normalized = exact / (10 ** pos.decimals)
            changed = pos.qty != normalized
            pos.qty = normalized
            return exact, changed
        raw = _raw_token_qty(pos.qty, pos.decimals, full=False)
        if raw <= 0:
            return 0, False
        if not isinstance(pos.evidence, dict):
            pos.evidence = {}
        pos.evidence["paper_qty_raw"] = raw
        pos.qty = raw / (10 ** pos.decimals)
        return raw, True

    @staticmethod
    def _normalize_bag_paper_raw(bag: dict, decimals: int) -> tuple[int, bool]:
        if (not isinstance(decimals, int) or isinstance(decimals, bool)
                or not 0 <= decimals <= 18):
            return 0, False
        exact = _strict_positive_u64(bag.get("qty_raw"))
        if exact is not None:
            normalized = exact / (10 ** decimals)
            changed = float(bag.get("qty") or 0.0) != normalized
            bag["qty"] = normalized
            return exact, changed
        raw = _raw_token_qty(float(bag.get("qty") or 0.0), decimals,
                             full=False)
        if raw <= 0:
            return 0, False
        bag["qty_raw"] = raw
        bag["qty"] = raw / (10 ** decimals)
        return raw, True

    def _migrate_legacy_paper_inventory(self) -> bool:
        if self.executor is not None:
            return False
        changed = False
        for pos in self.positions.values():
            evidence = pos.evidence if isinstance(pos.evidence, dict) else {}
            if (evidence.get("live_operation_id")
                    or _strict_uint(evidence.get("wallet_token_raw")) is not None):
                continue
            _raw, migrated = self._normalize_position_paper_raw(pos)
            changed = changed or migrated
        for bag in self.micro_bags.values():
            decimals = bag.get("decimals")
            if (not isinstance(decimals, int) or isinstance(decimals, bool)
                    or not 0 <= decimals <= 18):
                continue
            _raw, migrated = self._normalize_bag_paper_raw(bag, decimals)
            changed = changed or migrated
        return changed

    def _position_paper_raw(self, pos: Position) -> int:
        raw, migrated = self._normalize_position_paper_raw(pos)
        if migrated:
            self.save()
        return raw

    async def _evict_strike_bags_for(self, mint: str,
                                     sol_price: float) -> bool:
        """Cap the third-strike bag population before keeping a new one:
        at exits.third_strike_max_bags, the lowest-marked bag (tie: oldest)
        books out at its last print so the population can't balloon."""
        cap = int(getattr(self.cfg.exits, "third_strike_max_bags", 25) or 0)
        if cap <= 0:
            return True
        while True:
            strikes = [(m, b) for m, b in self.micro_bags.items()
                       if b.get("kind") == "third-strike" and m != mint]
            if len(strikes) < cap:
                return True
            m, b = min(strikes, key=lambda kv: (
                float(kv[1].get("qty") or 0.0)
                * float(kv[1].get("last_px") or 0.0),
                float(kv[1].get("t") or 0.0)))
            if not await self.close_micro_bag_fraction(
                    m, float(b.get("last_px") or 0.0),
                    "micro-bag-evicted", 1.0, sol_price=sol_price):
                return False

    def fade_churn_blocked(self, mint: str) -> bool:
        """True when this mint has eaten fade_churn_max_losses losing
        momentum-fade closes inside FADE_CHURN_WINDOW_S. Expires by itself
        as the losses age out of the window."""
        cut = time.time() - FADE_CHURN_WINDOW_S
        recent = [x for x in self.fade_losses.get(mint, []) if x > cut]
        return len(recent) >= int(getattr(self.cfg.exits,
                                          "fade_churn_max_losses", 3))

    def rug_ban_left_s(self, mint: str) -> float:
        """Seconds left on the post-rug re-buy ban (0 = none). The clock
        starts at the rug-class CLOSE itself, never at discovery time."""
        h = float(getattr(self.cfg.exits, "rug_reentry_ban_h", 0) or 0)
        if h <= 0:
            return 0.0
        rec = self.rug_banned.get(mint)
        if not rec:
            return 0.0
        return max(0.0, float(rec[0]) + h * 3600 - time.time())

    @staticmethod
    def _blowoff_reading(tok: Token | None, now: float) -> bool:
        """Winner-study blow-off tells (2026-07-11): a frenzy print while in
        profit is the top, not the start — vol5>=50k fired on 13 hit50 marks,
        0/24 winners continued to 3x. Thresholds are shared with the ghost's
        ladder (ghost.py) so the A/B and the real book read one definition.
        Unknowns never fire: a stale/absent token reading returns False, and
        the individual tells default below their bars (vol/trend 0, buy
        ratio 0.5 on an empty tape)."""
        if tok is None or now - getattr(tok, "seen_at", 0) >= FEAT_FRESH_S:
            return False
        return ((tok.vol_m5 or 0) >= BLOWOFF_VOL5
                or tok.buy_ratio_m5 >= BLOWOFF_BR
                or (tok.trend or 0) >= BLOWOFF_TREND)

    def _birth_age_min(self, tok: Token) -> tuple[float | None, bool, str]:
        """(minutes since token BIRTH, may-refuse?, evidence source).

        tok.age_min reads pair_created_ms, which merge_pair_fields overwrites
        with the NEW pool's stamp at graduation — after that it is POOL age,
        not birth age (Cowsem 07-30: 130 min from birth, read as "0.62 min
        old"; $1.5M-fdv majors first seen on a fresh pool read the same way).
        Birth evidence, in priority — existing records only, no new API calls:
          1. "launch": the launch lane's live create record (t0) — we saw the
             mint born (pump.fun creates, lane keeps ~15 min = exactly the
             newborn window);
          2. "birth-stream": a "birth:<venue>" source means the foreign-
             launchpad create stream named the mint at birth, so first_seen
             IS the birth (CURVE_DEXES doesn't know those venues);
          3. "birth-stamp": graduation observed and the pair stamp still
             predates it — the curve stamp survived the pool merge and is
             the birth (RETCATE 3.98 min); a stamp at/after graduation is
             the reset pool pair, leaving "grad-floor": birth predates
             graduation by an unknown margin, so it can only PASS a coin
             (Cowsem's 128.11 min floor), never refuse one;
          4. "birth-stamp": ungraduated curve coin — the curve pair IS the
             launch, its stamp is the birth (minihard 0.59 min);
          5. "pool-floor": non-curve with no observed graduation — first
             seen already graduated (birth unknown) or a direct pool
             listing; indistinguishable, so the stamp is a floor only.
        launches.jsonl is deliberately NOT read here: its `t` is OUTCOME
        time (birth + watch window), a floor at best — and floors cannot
        change a decision that only refuses on exact evidence."""
        now = time.time()
        if self.launch_birth is not None:
            try:
                birth = self.launch_birth(tok.mint)
            except Exception:
                birth = None
            if birth:
                return max(0.0, (now - birth) / 60), True, "launch"
        if any(str(s).startswith("birth:") for s in tok.sources):
            return max(0.0, (now - tok.first_seen) / 60), True, "birth-stream"
        if tok.graduated_at:
            floor = max(0.0, (now - tok.graduated_at) / 60)
            # 1s tolerance: the reset pool stamp sits AT graduated_at (merge
            # copies the pool's created stamp), so only a stamp meaningfully
            # older than the flip is curve-life evidence
            if tok.age_min is not None and tok.age_min > floor + 1 / 60:
                return tok.age_min, True, "birth-stamp"
            return floor, False, "grad-floor"
        if tok.on_curve:
            return tok.age_min, True, "birth-stamp"
        return tok.age_min, False, "pool-floor"

    def _fade_exempt(self, pos: Position) -> bool:
        """Golden entries (convergence, incl. sensor-assisted which books
        reason 'convergence') never fade — proven multi-wallet evidence
        overrides the twitchy launch-coin distribution cutter that cut a
        correct SOLdiers/brain entry at -2% before a 3x."""
        return (getattr(self.cfg.exits, "fade_exempt_convergence", False)
                and pos.reason == "convergence")

    def _fade_age_ok(self, tok: Token) -> bool:
        """Momentum-fade applies only to young coins (graduation-aware age
        when observed). Unknown age keeps the fade armed — the launch coins
        it protects are exactly the ones that can lack a birth stamp."""
        age = tok.trade_age_min
        if age is None or age < 0:
            return True
        max_h = float(getattr(self.cfg.exits, "momentum_fade_max_age_h", 24))
        return age <= max_h * 60

    @staticmethod
    def _proven_wallet_reason(reason: str) -> bool:
        """Entry reasons backed by proven-wallet evidence override the
        fade-churn breaker: a graded leader buying is information, a whale
        print on a churning mint is noise."""
        return (reason == "convergence"
                or reason.split(":", 1)[0] in ("copy", "conviction",
                                               "inflow", "slow-copy"))

    def _note_extra_buyer(self, ev) -> None:
        """Third-buyer diary (record only): a proven wallet — roster or
        sensor — buying a mint we ALREADY hold. Stamped once per wallet on the
        position (survives restart) so the brief can later test whether a 3rd
        independent buyer marks the runners. Changes no trading behaviour."""
        pos = self.positions.get(ev.mint)
        if pos is None or ev.wallet == pos.leader:
            return
        if ev.wallet in pos.extra_buyers:
            return
        pos.extra_buyers.append(ev.wallet)
        self.audit.write("strategy", "third-buyer", wallet=ev.wallet,
                         mint=ev.mint, decision="record",
                         reason="proven-wallet-added-to-held",
                         evidence={"n_extra": len(pos.extra_buyers),
                                   "leader": pos.leader})
        self.log(f"➕ third buyer on {pos.symbol or ev.mint[:6]}: "
                 f"{ev.wallet[:6]}… ({len(pos.extra_buyers)} extra)")

    async def _mark_sensor_only(self, ev, wallets) -> None:
        """Two independent sensors converged with NO roster leader — we
        decline (a sensor is never the whole thesis) but shadow-mark what we
        passed on, throttled to once per mint per window, so we learn whether
        sensor-only quorums would have paid."""
        now = time.time()
        window = self.cfg.copy.convergence_window_min * 60
        if now - self._sensor_only_marked.get(ev.mint, 0.0) < window:
            return
        self._sensor_only_marked[ev.mint] = now
        if self.resolve_token is None:
            return
        wallets = sorted(wallets)
        roles = self.sensor_roles.get(ev.mint, {})
        cluster_ids = {}
        for wallet in wallets:
            members = (self.clusters.cluster_of(wallet)
                       if self.clusters is not None else [wallet])
            cluster_ids[wallet] = min(members or [wallet])
        evidence = {
            "quorum_wallets": wallets,
            "quorum_roles": {wallet: roles.get(wallet, "sensor")
                             for wallet in wallets},
            "quorum_clusters": cluster_ids,
            "independent_count": len(set(cluster_ids.values())),
            "convergence_window_s": int(window),
        }
        tok = await self.resolve_token(ev.mint)
        if tok is None:
            return
        mark = self.shadow.mark(
            "convergence-sensor-only", tok, extra=evidence)
        if mark is not None:
            self.audit.write(
                "strategy", "convergence-sensor-only", mint=ev.mint,
                decision="record", reason="two-sensors-no-leader",
                evidence={**evidence, "token": token_snapshot(tok)})

    def _note_leader_flow(self, mint: str, wallet: str, side: str,
                          tokens: float) -> None:
        """Track OUR leader's observed token flow on a held position, for
        leader-keep. The trigger buy seeds ldr_bought at open(); adds and
        sells after that update the live position here."""
        pos = self.positions.get(mint)
        if not pos or not tokens or wallet != pos.leader:
            return
        if (side or "").upper() == "BUY":
            pos.ldr_bought += float(tokens)
        else:
            pos.ldr_sold += float(tokens)

    @staticmethod
    def _leader_exited(pos: Position) -> bool:
        return (pos.ldr_bought > 0
                and pos.ldr_sold >= LEADER_EXIT_FRAC * pos.ldr_bought)

    def _leader_keep_active(self, pos: Position) -> bool:
        """The max-hold CLOCK is suppressed on a copy of a 💎-hands leader
        while that leader observably still holds. Never blind: needs the
        flag, a copy/convergence lane, a diamond grade, a seeded (observed)
        leader buy, and the leader not yet >=50% out."""
        if not getattr(self.cfg.exits, "leader_keep", False):
            return False
        if not (pos.reason.startswith("copy:") or pos.reason == "convergence"):
            return False
        if pos.leader_hands != "diamond":
            return False
        if pos.ldr_bought <= 0:
            return False
        return not self._leader_exited(pos)

    @staticmethod
    def _is_golden(reason: str) -> bool:
        """Convergence (incl. sensor-assisted, which still books reason
        'convergence') is the golden signal that gets reserved seats. A
        pile-in carries the same weight: several proven wallets agreeing."""
        return (reason == "convergence"
                or reason.split(":", 1)[0] == "conviction")

    def _effective_max(self, reason: str) -> int:
        """Non-golden lanes cap at max-reserved so seats stay free for
        convergence; convergence itself may use every slot."""
        c = self.cfg.copy
        mx = self._max_open()
        if self._is_golden(reason):
            return mx
        reserved = int(getattr(c, "reserved_convergence_slots", 0))
        return max(1, mx - reserved)

    def _slot_full(self, reason: str) -> bool:
        return (len(self.positions) + len(self._opening)
                >= self._effective_max(reason))

    def _leader_position_count(self, leader: str) -> int:
        if not leader:
            return 0
        return sum(1 for p in self.positions.values()
                   if p.reason.startswith("copy:") and p.leader == leader)

    def _evictable(self, pos: Position) -> bool:
        """Only stale, non-locked EXPERIMENT positions may be bumped for a
        golden entry — never a copy/convergence/slow-copy, a HOLD, or a
        profit-locked winner."""
        lane = pos.reason.split(":", 1)[0]
        # manual = the operator's own money order (page-3 buy / b key):
        # never auto-evicted, same standing as golden/HOLD
        if lane in ("copy", "convergence", "conviction", "slow-copy",
                    "manual", "manual-ui"):
            return False
        if getattr(pos, "hold", False):
            return False
        last = pos.path[-1][1] if pos.path else pos.entry_price
        if pos.be_armed and pos.pnl_pct(last) > 0:
            return False   # past the breakeven lock and green — leave it
        return True

    async def _evict_for_convergence(self, sol_price: float) -> bool:
        """Free one seat for an arriving convergence entry by closing the
        weakest evictable experiment position (lowest unrealized pnl, then
        oldest). Books at last market print via close(price=None)."""
        cands = [p for p in self.positions.values() if self._evictable(p)]
        if not cands:
            self.audit.write("trade", "golden-full", decision="skip",
                             reason="no-evictable-slot",
                             evidence={"open": len(self.positions)})
            return False

        def _key(p: Position):
            last = p.path[-1][1] if p.path else p.entry_price
            return (p.pnl_pct(last), p.opened)

        victim = min(cands, key=_key)
        self.log(f"♻ evicting {victim.symbol} ({victim.reason}) — "
                 f"seat needed for convergence")
        self.audit.write("trade", "evicted-for-convergence",
                         mint=victim.mint, symbol=victim.symbol,
                         decision="close", reason=victim.reason,
                         evidence={"open": len(self.positions)})
        return await self.close(victim.mint, None, "evicted-for-convergence",
                                sol_price)

    @DT.traced_entry
    async def open(self, tok: Token, sol: float, reason: str,
                   leader: str, sol_price: float) -> bool:
        """Returns True when a position was actually booked (or a live race
        merged) — callers audit their `enter` on the RESULT, so a gate
        refusal in here can no longer print phantom enter rows."""
        if (self.executor is not None
                and getattr(self.executor, "integrity_verified", True) is False):
            self._log_once(("live-integrity-entry", tok.mint),
                           f"⛔ live entry blocked {tok.symbol}: state "
                           "integrity has not been verified")
            return DT.refuse(self, tok.mint, "live-integrity-unverified")
        # Category 3 part 6 pin: a price that is evidence alone decides
        # nothing. A coin with no record price (no Dex/Gecko print, hence
        # no Jupiter check either) that carries only an evidence-only
        # price never opens. The trader reads no evidence field itself.
        from .fomo_taps import evidence_only_price
        evidence_px = evidence_only_price(tok)
        if evidence_px is not None:
            self.audit.write(
                "trade", "entry_blocked_evidence_only_price", mint=tok.mint,
                decision="reject", reason="evidence-price-alone",
                evidence={**evidence_px, "entry_reason": reason,
                          "leader": leader})
            stats = self.taps_stats
            if stats is not None:
                try:
                    stats.note_fomo_only_open_refused()
                except Exception:
                    pass
            return DT.refuse(self, tok.mint, "evidence-price-alone")
        self._rollover()
        # post-rug re-buy ban — FIRST, above every override: a mint that
        # exited via a rug-class reason may not be re-bought by ANY lane
        # for exits.rug_reentry_ban_h hours, including the pile-in override
        # (which bypasses the 1h cooldown — that bypass is exactly how GE
        # was re-bought 6 min after its liquidity-rug exit for -$18.96).
        ban_left = self.rug_ban_left_s(tok.mint)
        if ban_left > 0:
            ban = self.rug_banned.get(tok.mint) or [0.0, "?"]
            self._log_once(("rug-ban", tok.mint),
                           f"⛔ rug-ban {trade_label(tok.symbol, tok.mint)}: "
                           f"{ban[1]} exit — no re-buy for "
                           f"{ban_left / 60:.0f}m more")
            self.audit.write("trade", "entry_blocked_rug_ban",
                             mint=tok.mint, decision="skip",
                             reason="rug-ban",
                             evidence={"entry_reason": reason,
                                       "exit_reason": ban[1],
                                       "remaining_min": round(ban_left / 60,
                                                              1)})
            return False
        c = self.cfg.copy
        # golden signals get a reserved seat: if convergence arrives and the
        # lot is full, bump the weakest drifting experiment before the cap
        # check below (SOLdiers: leader bought the bottom, all 8 seats
        # squatted, entry came 24min late at 6x the price).
        if (self._is_golden(reason) and tok.mint not in self.positions
                and tok.mint not in self._opening and self._slot_full(reason)):
            await self._evict_for_convergence(sol_price)
        if self.fade_churn_blocked(tok.mint) \
                and not self._proven_wallet_reason(reason):
            self.audit.write("trade", "entry_blocked_fade_churn",
                             mint=tok.mint, decision="skip",
                             reason="fade-churn-24h",
                             evidence={"entry_reason": reason,
                                       "losses": len(self.fade_losses
                                                     .get(tok.mint, []))})
            return False
        # re-check the gate here: an await ran between the caller's check and
        # now. Entries still in flight occupy slots and budget too — two
        # concurrent opens on DIFFERENT mints must not both pass caps that
        # were read before a multi-second buy completed.
        if tok.mint in self.positions:
            return DT.refuse(self, tok.mint, "already-held")
        if tok.mint in self._inflight:
            return DT.refuse(self, tok.mint, "already-inflight")
        if self._slot_full(reason):
            return DT.refuse(self, tok.mint, "slot-full",
                             open_positions=len(self.positions),
                             opening=len(self._opening))
        headroom = max(0.0, self._day_budget_allowance()
                       - self.day_spent_sol - self.day_reserved_sol)
        clipped = min(sol, headroom)
        if clipped < 0.01:
            if sol >= 0.01:
                # the budget (not the stake size) blocked this entry —
                # refusals used to vanish silently, so 18 idle hours a
                # day left no trace of what they cost
                self._note_budget_refusal(tok, reason)
            return DT.refuse(self, tok.mint,
                             "daily-budget" if sol >= 0.01 else "size-too-small",
                             requested_sol=sol, headroom_sol=headroom)
        sol = clipped
        self._inflight.add(tok.mint)
        self._opening.add(tok.mint)
        self.day_reserved_sol += sol
        try:
            return await self._open(tok, sol, reason, leader, sol_price)
        finally:
            self._inflight.discard(tok.mint)
            self._opening.discard(tok.mint)
            self.day_reserved_sol = max(0.0, self.day_reserved_sol - sol)

    async def _paper_entry_fill(self, tok: Token, sol: float,
                                sol_price: float) -> dict | None:
        """Price one PAPER buy from a fresh quote for its exact SOL size."""
        requested_raw = int(sol * 1e9)
        if requested_raw <= 0 or not sol_price:
            DT.refuse(self, tok.mint, "invalid-paper-quote-input",
                      requested_raw=requested_raw, sol_price=sol_price)
            return None
        outcome = {}
        quote = await S.jup_quote(
            SOL_MINT, tok.mint, requested_raw,
            self.cfg.copy.slippage_bps, lane=DEVELOPER,
            priority="actual_trade", outcome=outcome)
        if not isinstance(quote, dict):
            self.log(f"⛔ PAPER BUY skipped {tok.symbol}: exact Jupiter quote "
                     f"unavailable ({outcome.get('kind', 'unknown')})")
            self.audit.write(
                "trade", "paper_entry_quote_unavailable", mint=tok.mint,
                decision="skip", reason=outcome.get("kind", "unknown"),
                evidence={"requested_in_raw": requested_raw,
                          "requested_sol": sol})
            return None

        def raw_amount(value) -> int | None:
            if isinstance(value, int) and not isinstance(value, bool):
                return value if 0 < value <= 2 ** 64 - 1 else None
            if (isinstance(value, str) and len(value) <= 20
                    and value.isascii() and value.isdigit()):
                parsed = int(value)
                return parsed if 0 < parsed <= 2 ** 64 - 1 else None
            return None

        quoted_in = raw_amount(quote.get("inAmount"))
        out_raw = raw_amount(quote.get("outAmount"))
        decimals = tok.decimals
        if (quoted_in != requested_raw or out_raw is None
                or not isinstance(decimals, int) or isinstance(decimals, bool)
                or not 0 <= decimals <= 18):
            self.log(f"⛔ PAPER BUY skipped {tok.symbol}: invalid exact-quote "
                     "evidence")
            self.audit.write(
                "trade", "paper_entry_quote_invalid", mint=tok.mint,
                decision="skip", reason="invalid-quote-evidence",
                evidence={"requested_in_raw": requested_raw,
                          "quoted_in_raw": quoted_in,
                          "out_amount_raw": out_raw,
                          "decimals": decimals})
            return None

        fee_lamports, fee_evidence = await self._paper_network_fee(quote)
        qty = out_raw / (10 ** decimals)
        sol_in = sol + fee_lamports / 1e9
        usd_in = sol_in * sol_price
        entry = usd_in / qty if qty else 0.0
        if not qty or not entry or not math.isfinite(entry):
            DT.refuse(self, tok.mint, "invalid-paper-fill-arithmetic")
            return None

        route_labels = []
        for leg in quote.get("routePlan") or []:
            if not isinstance(leg, dict):
                continue
            swap = leg.get("swapInfo")
            if not isinstance(swap, dict):
                continue
            label = swap.get("label") or swap.get("ammKey")
            if isinstance(label, str) and label and label not in route_labels:
                route_labels.append(label[:128])
            if len(route_labels) >= 16:
                break

        evidence = {
            "source": "jupiter-swap-v1-quote",
            "quoted_at": round(time.time(), 3),
            "requested_in_raw": requested_raw,
            "requested_sol": sol,
            "out_amount_raw": out_raw,
            "out_decimals": decimals,
            "slippage_bps": self.cfg.copy.slippage_bps,
        }
        impact = quote.get("priceImpactPct")
        if isinstance(impact, (str, int, float)) and not isinstance(impact, bool):
            evidence["price_impact_pct"] = str(impact)[:64]
        if route_labels:
            evidence["route_labels"] = route_labels
        context_slot = quote.get("contextSlot")
        if isinstance(context_slot, int) and not isinstance(context_slot, bool):
            evidence["context_slot"] = context_slot
        time_taken = quote.get("timeTaken")
        if (isinstance(time_taken, (int, float))
                and not isinstance(time_taken, bool)
                and math.isfinite(float(time_taken))):
            evidence["time_taken"] = float(time_taken)
        if fee_evidence is not None:
            evidence["network_fee"] = fee_evidence
        return {"qty": qty, "sol_in": sol_in, "usd_in": usd_in,
                "entry_price": entry,
                "evidence": evidence}

    async def _open(self, tok: Token, sol: float, reason: str,
                    leader: str, sol_price: float) -> bool:
        # v2 seam #1: rug-lineage vetoes are token-level and shared by EVERY
        # buy path — a mint the launch/radar lane vetoed can no longer be
        # bought by the copy lane (the EVA -91% case)
        blocked = self.v2gate.reason(tok.mint)
        if blocked:
            self.log(f"⛔ v2 lineage block {tok.symbol or tok.mint}: {blocked}")
            self.audit.write("trade", "entry_blocked_lineage", mint=tok.mint,
                             decision="skip", reason=blocked,
                             evidence={"entry_reason": reason, "leader": leader})
            return False
        # ENTRY TRUTH (era 2, 2026-08-04): the entry BOOKS the routed Jupiter
        # price that was always fetched here — it used to be compared and
        # thrown away while the stale aggregator print became the entry
        # (7-13% below routable on fresh coins; the whole booked edge —
        # pricing-truth-verification.md B.1-B.6). The feed print stays for
        # the ±35% parasite guard and rides every open row as feed_price so
        # the divergence is never unauditable again. A failed/absent jup
        # fetch falls back to the feed with an honest src stamp — pricing
        # never blocks an entry.
        feed_price = tok.price_usd
        price = feed_price
        price_src = "feed-fallback"
        if not price and self.taps_stats is not None:
            # part 6 tripwire (must stay zero): an open reaching here with
            # only an evidence price would be a decision on nothing
            from .fomo_taps import evidence_only_price
            if evidence_only_price(tok) is not None:
                try:
                    self.taps_stats.note_fomo_only_open()
                except Exception:
                    pass
        if price:
            jup = (await S.jup_prices(
                [tok.mint], lane=DEVELOPER,
                priority="actual_trade")).get(tok.mint, 0.0)
            # parasite guard, unchanged: a parasite pool's fantasy tick must
            # never become an entry (observed: feed $1.43 vs real $0.0004 —
            # a 3600x phantom that booked a guaranteed "loss")
            if jup and abs(price / jup - 1) > 0.35:
                self.log(f"⛔ price print rejected for {tok.symbol}: "
                         f"feed ${price:.8f} vs jupiter ${jup:.8f}")
                self.journal("entry_price_rejected", mint=tok.mint,
                             feed=price, jup=jup, reason=reason)
                self.audit.write(
                    "trade", "entry_price_rejected",
                    mint=tok.mint,
                    decision="reject",
                    reason="jupiter-divergence",
                    evidence={"feed": price, "jup": jup,
                              "reason": reason,
                              "token": token_snapshot(tok)},
                )
                return False
            if jup:
                price = jup
                price_src = "jup"
                # entry-class shadow marks minted for this entry inherit the
                # same honest base (their src stamped; feed p0 kept beside)
                self.shadow.rebase_entry_mark(tok.mint, jup)
        fill = None
        wallet_post_raw = None
        if self.executor is not None:
            # fail CLOSED: real money never buys a mint whose authorities we
            # could not affirmatively verify — an RPC outage must not read as
            # "renounced" (None means unknown, not safe)
            if tok.mint_renounced is not True or tok.freeze_renounced is not True:
                self.log(f"⛔ live entry blocked {tok.symbol}: authorities "
                         f"unverified (mint={tok.mint_renounced} "
                         f"freeze={tok.freeze_renounced})")
                self.audit.write("trade", "entry_blocked_authorities",
                                 mint=tok.mint, decision="reject",
                                 reason="authorities-unverified",
                                 evidence={"entry_reason": reason,
                                           "token": token_snapshot(tok)})
                return False
            live_context = {
                **DT.links(self, tok.mint),
                "symbol": tok.symbol, "reason": reason, "leader": leader,
                "sol_price": sol_price, "feed_price": feed_price or 0.0,
                "price_src": price_src, "decimals": tok.decimals,
                "pair_address": tok.pair_address,
                "entry_liq": tok.liquidity_usd, "entry_score": tok.score,
                "entry_confluence": tok.confluence,
                "entry_confl": tok.confl,
                "size_mult": self.lane_size_mult(
                    reason == "convergence", leader),
                "evidence": {"token": token_snapshot(tok)},
            }
            if hasattr(self.executor, "journal"):
                ok, detail, fill = await self.executor.buy(
                    tok, sol, context=live_context)
            else:
                ok, detail, fill = await self.executor.buy(tok, sol)
            if not ok:
                self.log(f"❌ live buy failed {tok.symbol}: {detail}")
                self.journal("live_buy_failed", mint=tok.mint, error=str(detail))
                return DT.execution_result(self, tok.mint, "live-buy-failed",
                                           executor_detail=str(detail))
            operation_id = str((fill or {}).get("operation_id") or "")
            wallet_post_raw = _strict_uint(
                (fill or {}).get("wallet_post_token_raw"))
            if operation_id and wallet_post_raw is None:
                self.log(f"⛔ live buy evidence invalid {tok.symbol}: exact "
                         "post-token balance is required")
                return DT.execution_result(self, tok.mint, "live-post-balance-missing",
                                           operation_id=operation_id)
            if (operation_id
                    and hasattr(self.executor,
                                "validate_integrity_transition")):
                self.executor.validate_integrity_transition(operation_id)
            if tok.mint in self.positions:
                # lost a race during the buy (unreachable via open()'s
                # _inflight guard) — merge the real fill, never orphan tokens
                # that were actually bought
                pos = self.positions[tok.mint]
                px = sol_price or (pos.usd_in / pos.sol_in if pos.sol_in else 0.0)
                add_usd = fill["sol"] * px
                total = pos.qty + fill["qty"]
                if total > 0 and add_usd:
                    pos.entry_price = (pos.entry_price * pos.qty + add_usd) / total
                pos.qty = total
                pos.sol_in += fill["sol"]
                pos.usd_in += add_usd
                if wallet_post_raw is not None:
                    pos.evidence["wallet_token_raw"] = wallet_post_raw
                trace_ids = DT.links(self, tok.mint)
                if trace_ids:
                    pos.evidence["last_entry"] = {
                        **trace_ids, "operation_id": operation_id or None}
                if operation_id:
                    pos.evidence["live_operation_id"] = operation_id
                self.day_spent_sol += fill["sol"]
                self.overall_spent_sol += fill["sol"]
                self.overall_spent_usd += add_usd
                self.log(f"⚠️ duplicate {tok.symbol} entry race — merged fill "
                         f"into open position")
                self.journal("live_buy_merged", mint=tok.mint, sig=detail,
                             qty=fill["qty"], sol=fill["sol"],
                             **({"operation_id": fill.get("operation_id")}
                                if fill.get("operation_id") else {}))
                operation_id = str(fill.get("operation_id") or "")
                if operation_id:
                    self._live_booked_ops.add(operation_id)
                    if hasattr(self.executor, "advance_integrity"):
                        self.executor.advance_integrity(operation_id)
                self.save()
                if operation_id:
                    try:
                        self.executor.mark_booked(operation_id)
                    except Exception as exc:
                        self.log(f"⚠ live BUY merge booked but recovery "
                                 f"journal remains pending: {exc}")
                return True
        entry_quote = None
        if fill is not None:
            # LIVE: cost basis is the chain truth — what was actually paid for
            # what actually arrived. The feed print and sim haircut stay out
            # of real-money accounting.
            price_src = "live-fill"
            sol = fill["sol"]
            qty = fill["qty"]
            usd_in = sol * sol_price
            if not usd_in and price:      # SOL price feed down: routed price
                usd_in = qty * price      # is the best USD basis left
            entry = usd_in / qty if qty else 0.0
        elif self.executor is None:
            paper_fill = await self._paper_entry_fill(tok, sol, sol_price)
            if paper_fill is None:
                return False
            paper_sol_in = paper_fill.get("sol_in", sol)
            fee_sol = max(0.0, paper_sol_in - sol)
            projected = self.day_spent_sol + self.day_reserved_sol + fee_sol
            if projected > self._day_budget_allowance() + 1e-12:
                self.audit.write(
                    "trade", "paper_entry_fee_over_budget", mint=tok.mint,
                    decision="skip", reason="network-fee-exceeds-headroom",
                    evidence={"total_sol": paper_sol_in,
                              "projected_sol": projected,
                              "day_spent_sol": self.day_spent_sol,
                              "budget_sol": self._day_budget_allowance()})
                return False
            sol = paper_sol_in
            qty = paper_fill["qty"]
            usd_in = paper_fill["usd_in"]
            entry = paper_fill["entry_price"]
            entry_quote = paper_fill["evidence"]
            price_src = "jupiter-exact-quote"
        else:
            # A live executor returning success without a chain fill is not a
            # paper trade. The real executor rejects this before reaching here.
            return DT.execution_result(self, tok.mint, "live-fill-missing")
        if not qty or not entry:
            return DT.refuse(self, tok.mint, "invalid-entry-fill")
        # evidence-card blob: what was KNOWN at this moment, persisted so the
        # card never has to reconstruct history.
        proven = (set(tok.smart_buyers or ())
                  | set((tok.inflow_proven or {}).keys()))
        age_at = tok.trade_age_min
        evidence = {
            **DT.links(self, tok.mint),
            "phase": (tok.phase if tok.phase and tok.phase != "unknown"
                      else None),
            "organic": tok.tape_organic,
            "quorum": len(proven),
            "first_seen_px": tok.first_seen_price,
            "age_min": round(age_at, 1) if age_at is not None else None,
            "insider_flow": self.insiderflow.state(tok.mint),
            # experiment 3 (record-only): AG attention + market heat at
            # entry — every lane gets the stamp, the 08-11 readout joins
            # these against the ledger
            "ag": self.ag.attention(tok.mint),
            "ag_heat": self.ag.heat(),
            # experiments 4+5 (record-only, verdict = start+7d): the dev
            # stamp pair and the X-first flag — join keys for the one-week
            # readouts; nothing gates or sizes on either
            "dev": self.devintel.state(tok.mint),
            "x_first": (self.x_first(tok.mint)
                        if self.x_first is not None else None),
            # x_heat (record-only, no clock): mention velocity by CA —
            # >=10/hr is the study's proven top-marker; the stamp grows
            # that n=12 sample toward a possible exit-evidence leg
            "x_heat": self.xheat.snapshot(tok.mint) or None,
            # Category 3 part 2b (record-only): the KOL list and the
            # insider tag as the record knew them at entry
            "kol_in": list(getattr(tok, "kol_in", None) or ()),
            "insider_in": getattr(tok, "insider_in", "not available"),
        }
        if entry_quote is not None:
            evidence["entry_quote"] = entry_quote
            evidence["entry_pricing_era"] = PAPER_ENTRY_PRICING_ERA
            # Float qty is display/accounting convenience, not token-unit
            # authority. Preserve Jupiter's integer output for every future
            # partial, bag split, crash replay, and exact-size sell quote.
            evidence["paper_qty_raw"] = entry_quote["out_amount_raw"]
        operation_id = str((fill or {}).get("operation_id") or "")
        if operation_id:
            evidence["live_operation_id"] = operation_id
            evidence["wallet_token_raw"] = wallet_post_raw
        trace_ids = DT.links(self, tok.mint)
        if trace_ids:
            evidence["last_entry"] = {
                **trace_ids, "operation_id": operation_id or None}
        # composite record-only stamps (mooner score / whale flow / launch
        # taint / pro buyers) — same provider the shadow marks ride
        evidence.update(self.coin_stamps(tok))
        pos = Position(mint=tok.mint, symbol=tok.symbol, entry_price=entry,
                       feed_price=feed_price or 0.0, price_src=price_src,
                       qty=qty, sol_in=sol, usd_in=usd_in,
                       opened=float((fill or {}).get("block_time") or time.time()),
                       reason=reason, leader=leader, peak_price=entry,
                       decimals=tok.decimals, pair_address=tok.pair_address,
                       entry_liq=tok.liquidity_usd, entry_score=tok.score,
                       entry_confluence=tok.confluence, entry_confl=tok.confl,
                       size_mult=self.lane_size_mult(
                           reason == "convergence", leader),
                       evidence=evidence)
        self.positions[tok.mint] = pos
        # third-strike counter: every BOOKED open counts, whatever the lane
        # (re-look and accum re-entries are half the tell — CATE's 20 opens
        # came through five different lanes)
        _cut = time.time() - STRIKE_WINDOW_S
        _hits = [x for x in self.strike_opens.get(tok.mint, []) if x > _cut]
        _hits.append(time.time())
        self.strike_opens[tok.mint] = _hits
        if len(self.strike_opens) > 500:   # bound: drop the stalest mint
            _oldest = min(self.strike_opens,
                          key=lambda m: self.strike_opens[m][-1])
            del self.strike_opens[_oldest]
        seed = self._leader_buy_tokens.pop((tok.mint, leader), (0.0, 0.0))
        leader_hands = self.hands_lookup(leader) if leader else ""
        # leader-keep bookkeeping (real book): the trigger buy seeds the
        # leader's observed token flow; zero seed = unobservable = the clock
        # is never suppressed (never hold blind).
        pos.leader_hands = leader_hands
        pos.cohort = self._cohort_stamp(leader)
        # exp 5 REBUILD (2026-08-14): the x-first flag becomes a POSITION
        # field so it reaches the ledger — evidence cards evict, ledger
        # rows don't. The provider applies the 24h nomination window.
        pos.x_first = bool(evidence.get("x_first"))
        pos.ldr_bought = float(seed[0] or 0.0)
        self.ghost.on_open(tok.mint, tok.symbol, entry, usd_in,
                           entry_liq=tok.liquidity_usd,
                           leader=leader,
                           hands=leader_hands,
                           leader_tokens=seed[0])
        fill_t = float((fill or {}).get("block_time") or time.time())
        fill_day = time.strftime("%Y-%m-%d", time.localtime(fill_t))
        if fill is None or fill_day == self.day:
            self.day_spent_sol += sol
        self.overall_spent_sol += sol
        self.overall_spent_usd += usd_in
        mode = "LIVE" if self.executor else "PAPER"
        # convergence is the golden signal — make it unmistakable in the log,
        # the dashboard happenings feed, and anywhere else the line lands
        # (mirrors the gold Discord card).
        buy_mark = ("💎🔶 CONVERGENCE" if str(reason).startswith("convergence")
                    else "🟩")
        self.log(f"{buy_mark} {mode} BUY {trade_label(tok.symbol, tok.mint)} "
                 f"{sol:.3f} SOL @ ${entry:.8f} ({reason})")
        await self._journal_trade("open", mint=tok.mint, symbol=tok.symbol,
                                  sol=sol, price=entry, qty=qty, reason=reason,
                                  # Keep the feed/source audit pair; only a
                                  # proven PAPER exact quote overrides the
                                  # generic era with its entry component era.
                                  feed_price=feed_price or 0.0,
                                  price_src=price_src,
                                  **({"entry_quote": entry_quote,
                                      "entry_pricing_era":
                                      PAPER_ENTRY_PRICING_ERA,
                                      "pricing_era":
                                      PAPER_ENTRY_PRICING_ERA}
                                     if entry_quote is not None else {}),
                                  # C5: the leader's source cohort rides
                                  # every copy open row (verdict instrument)
                                  **({"leader": leader,
                                      "cohort": pos.cohort}
                                     if pos.cohort else {}),
                                  # exp 5 REBUILD: x-first rides the OPEN
                                  # row itself — archive churn can never
                                  # eat the experiment again
                                  **({"x_first": True} if pos.x_first
                                     else {}),
                                  mode=mode, fill_src=(fill or {}).get("src"),
                                  **({"operation_id": operation_id,
                                      "signature": detail,
                                      **({"t": fill_t}
                                         if (fill or {}).get("block_time")
                                         else {})}
                                     if operation_id else {}))
        if operation_id:
            self._live_booked_ops.add(operation_id)
            if hasattr(self.executor, "advance_integrity"):
                self.executor.advance_integrity(operation_id)
        self.save()
        if operation_id:
            try:
                self.executor.mark_booked(operation_id)
            except Exception as exc:
                self.log(f"⚠ live BUY booked but recovery journal remains "
                         f"pending: {exc}")
        return True

    # ------------------------------------------------------------ exits

    @staticmethod
    def _quote_route_evidence(quote: dict) -> dict:
        labels = []
        for leg in quote.get("routePlan") or []:
            swap = leg.get("swapInfo") if isinstance(leg, dict) else None
            if not isinstance(swap, dict):
                continue
            label = swap.get("label") or swap.get("ammKey")
            if isinstance(label, str) and label and label not in labels:
                labels.append(label[:128])
            if len(labels) >= 16:
                break
        evidence = {}
        if labels:
            evidence["route_labels"] = labels
        impact = quote.get("priceImpactPct")
        if isinstance(impact, (str, int, float)) and not isinstance(impact, bool):
            evidence["price_impact_pct"] = str(impact)[:64]
        slot = quote.get("contextSlot")
        if isinstance(slot, int) and not isinstance(slot, bool) and slot >= 0:
            evidence["context_slot"] = slot
        return evidence

    async def _paper_exit_quote(self, mint: str, qty: float, decimals: int,
                                sol_price: float, requested_raw: int | None = None,
                                *, trigger_price: float = 0.0) -> PaperExitQuote:
        """Return executable truth for exactly ``qty`` PAPER tokens.

        A smaller successful rung proves only that the coin is thin. It never
        prices the requested larger sale. Zero is allowed only after every
        descending rung returns Jupiter's typed no-route answer and a strict
        SOL->USDC control quote proves the service itself is healthy.
        """
        del trigger_price  # display/decision context, never execution truth
        try:
            sol_price = float(sol_price)
        except (TypeError, ValueError, OverflowError):
            sol_price = 0.0
        if (not isinstance(decimals, int) or isinstance(decimals, bool)
                or not 0 <= decimals <= 18):
            return PaperExitQuote(
                PaperExitKind.INVALID, reason="invalid-token-decimals",
                evidence={"qty": qty, "decimals": decimals})
        if requested_raw is None:
            requested_raw = _raw_token_qty(qty, decimals)
        else:
            requested_raw = _strict_positive_u64(requested_raw) or 0
        if (requested_raw <= 0 or not math.isfinite(sol_price)
                or sol_price <= 0):
            return PaperExitQuote(
                PaperExitKind.INVALID, requested_raw=requested_raw,
                reason="invalid-quantity-decimals-or-sol-price",
                evidence={"qty": qty, "decimals": decimals,
                          "sol_price": sol_price})

        attempted = []
        for divisor in PAPER_EXIT_PROBE_FRACS:
            raw = requested_raw if divisor == 1 else requested_raw // divisor
            if raw <= 0 or raw in attempted:
                continue
            attempted.append(raw)
            outcome = {}
            try:
                quote = await S.jup_quote(
                    mint, SOL_MINT, raw, self.cfg.copy.slippage_bps,
                    lane=DEVELOPER, priority="actual_trade", outcome=outcome)
            except Exception as exc:
                return PaperExitQuote(
                    PaperExitKind.UNKNOWN, requested_raw=requested_raw,
                    reason=f"quote-exception:{type(exc).__name__}",
                    evidence={"requested_raw": requested_raw,
                              "attempted_raw": attempted})

            if isinstance(quote, dict):
                quoted_in = _strict_positive_u64(quote.get("inAmount"))
                out = _strict_positive_u64(quote.get("outAmount"))
                if quoted_in != raw or out is None:
                    return PaperExitQuote(
                        PaperExitKind.INVALID, requested_raw=requested_raw,
                        reason="invalid-quote-evidence",
                        evidence={"requested_raw": requested_raw,
                                  "rung_raw": raw,
                                  "quoted_in_raw": quoted_in,
                                  "out_amount_lamports": out,
                                  "outcome": str(outcome.get("kind") or "")})
                fee_lamports, fee_evidence = \
                    await self._paper_network_fee(quote)
                sold_qty = raw / (10 ** decimals)
                net_out = out - fee_lamports
                proceeds = max(0, net_out) / 1e9 * sol_price
                fee_debit = max(0, -net_out) / 1e9 * sol_price
                fill = proceeds / sold_qty
                if (not math.isfinite(sold_qty) or sold_qty <= 0
                        or not math.isfinite(proceeds) or proceeds < 0
                        or not math.isfinite(fee_debit) or fee_debit < 0
                        or not math.isfinite(fill) or fill < 0):
                    return PaperExitQuote(
                        PaperExitKind.INVALID, requested_raw=requested_raw,
                        reason="nonfinite-derived-quote-values")
                evidence = {
                    "source": "jupiter-swap-v1-quote",
                    "quoted_at": round(time.time(), 3),
                    "requested_raw": raw,
                    "in_amount_raw": quoted_in,
                    "out_amount_lamports": out,
                    "net_out_lamports": net_out,
                    "fee_debit_usd": fee_debit,
                    "decimals": decimals,
                    "sol_price": sol_price,
                    "slippage_bps": self.cfg.copy.slippage_bps,
                    **self._quote_route_evidence(quote),
                }
                if fee_evidence is not None:
                    evidence["network_fee"] = fee_evidence
                if net_out <= 0:
                    # price 0.0 has meant "dead coin / no route" for the whole
                    # life of this ledger, and analysis reads it that way. A
                    # dust exit whose gross proceeds are below the fee books
                    # the same 0.0 for an unrelated reason — 3 of the first 20
                    # fee-bearing closes did, one on 10 lamports of gross. Say
                    # which is which in the row itself.
                    evidence["zero_price_reason"] = "fee-exceeds-proceeds"
                if raw != requested_raw:
                    evidence["original_requested_raw"] = requested_raw
                    evidence["partial_route"] = True
                    evidence["attempted_raw"] = attempted
                return PaperExitQuote(
                    PaperExitKind.QUOTE, requested_raw=raw,
                    sold_qty=sold_qty, out_lamports=out,
                    proceeds_usd=proceeds, fill_price=fill,
                    fee_debit_usd=fee_debit,
                    evidence=evidence)

            if outcome.get("kind") != "no_route":
                return PaperExitQuote(
                    PaperExitKind.UNKNOWN, requested_raw=requested_raw,
                    reason=str(outcome.get("kind") or "quote-unavailable"),
                    evidence={"requested_raw": requested_raw,
                              "attempted_raw": attempted})

        control_raw = 10 ** 9
        control_outcome = {}
        try:
            control = await S.jup_quote(
                SOL_MINT, USDC_MINT, control_raw,
                self.cfg.copy.slippage_bps, lane=DEVELOPER,
                priority="actual_trade", outcome=control_outcome)
        except Exception as exc:
            control = None
            control_outcome["kind"] = f"exception:{type(exc).__name__}"
        control_in = (_strict_positive_u64(control.get("inAmount"))
                      if isinstance(control, dict) else None)
        control_out = (_strict_positive_u64(control.get("outAmount"))
                       if isinstance(control, dict) else None)
        if control_in != control_raw or control_out is None:
            return PaperExitQuote(
                PaperExitKind.UNKNOWN, requested_raw=requested_raw,
                reason="control-unhealthy-or-invalid",
                evidence={"requested_raw": requested_raw,
                          "attempted_raw": attempted,
                          "control_kind": control_outcome.get("kind"),
                          "control_in_raw": control_in,
                          "control_out_raw": control_out})
        return PaperExitQuote(
            PaperExitKind.NO_ROUTE, requested_raw=requested_raw,
            sold_qty=requested_raw / (10 ** decimals),
            reason="verified-no-route",
            evidence={"source": "jupiter-verified-no-route",
                      "quoted_at": round(time.time(), 3),
                      "requested_raw": requested_raw,
                      "attempted_raw": attempted,
                      "decimals": decimals,
                      "control_in_raw": control_in,
                      "control_out_raw": control_out,
                      "proof": "all-rungs-no-route-control-ok"})

    @staticmethod
    def _quote_clears_its_fee(quote: PaperExitQuote) -> bool | None:
        """Did this quote's gross proceeds cover the fee to execute it?

        None when the question does not apply — a no-route or unknown answer
        carries no fee evidence to test. The comparison is always against the
        fee ON THIS QUOTE, never a lamport constant, so the floor keeps
        meaning the same thing as the fee model is retuned.
        """
        if quote.kind is not PaperExitKind.QUOTE:
            return None
        evidence = quote.evidence if isinstance(quote.evidence, dict) else {}
        net = evidence.get("net_out_lamports")
        if not isinstance(net, (int, float)) or isinstance(net, bool):
            return None
        return net > 0

    @staticmethod
    def _retired_below_fee(quote: PaperExitQuote, whole_raw: int,
                           decimals: int) -> PaperExitQuote:
        """The same quote, rewritten as a zero-proceeds retirement.

        The holding leaves the book without being sold: no fee is charged for
        a sale we did not make, and the whole stack is booked at the value the
        pool will actually return for it net of the cost of touching it, which
        is nothing. The observed gross and the negative net stay in the
        evidence, so the row still says exactly what was quoted.
        """
        evidence = dict(quote.evidence or {})
        evidence.update({"below_fee_floor": True,
                         "requested_raw": whole_raw,
                         "retired_raw": whole_raw})
        return PaperExitQuote(
            PaperExitKind.QUOTE, requested_raw=whole_raw,
            sold_qty=whole_raw / (10 ** decimals),
            out_lamports=quote.out_lamports, proceeds_usd=0.0,
            fill_price=0.0, fee_debit_usd=0.0, reason="below-fee-floor",
            evidence=evidence)

    def _invalidate_exit_quote(self, mint: str) -> None:
        self._route_px.pop(mint, None)
        self._primed_route_quotes.pop(mint, None)

    def _record_paper_exit_pending(self, holder: dict, *, why: str,
                                   fraction: float, trigger_price: float,
                                   trigger_src: str,
                                   outcome: PaperExitQuote,
                                   mint: str = "", symbol: str = "") -> None:
        now = time.time()
        old = holder.get("paper_exit_pending")
        old = old if isinstance(old, dict) else {}
        superseded = bool(old) and _paper_exit_supersedes(old, why, fraction)
        if superseded:
            old = {}
        try:
            attempts = max(0, int(old.get("attempts") or 0)) + 1
        except (TypeError, ValueError, OverflowError):
            attempts = 1
        delay = min(PAPER_EXIT_RETRY_MAX_S, PAPER_EXIT_RETRY_BASE_S
                    * (2 ** min(attempts - 1, 5)))
        try:
            last_alert_at = float(old.get("last_alert_at") or 0.0)
        except (TypeError, ValueError, OverflowError):
            last_alert_at = 0.0
        try:
            first_at = float(old.get("first_at") or now)
        except (TypeError, ValueError, OverflowError):
            first_at = now
        should_alert = not last_alert_at or now - last_alert_at >= 3600.0
        holder["paper_exit_pending"] = {
            "reason": str(why), "fraction": float(fraction),
            "trigger_price": float(trigger_price or 0.0),
            "trigger_src": str(trigger_src or ""),
            "outcome": outcome.kind.value, "detail": outcome.reason,
            "attempts": attempts,
            "first_at": first_at, "last_at": now,
            "retry_at": now + delay,
            "retry_exhausted": False,
            "last_alert_at": now if should_alert else last_alert_at,
        }
        if should_alert and self.persist:
            row = {
                "t": now, "kind": "paper-exit-pending", "mint": str(mint),
                "symbol": str(symbol), "reason": str(why),
                "error": str(outcome.reason or outcome.kind.value),
                "outcome": outcome.kind.value, "fraction": float(fraction),
                "attempts": attempts, "age_s": max(0.0, now - first_at),
                "retry_at": now + delay,
                "retry_exhausted": False,
            }
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                with open(self._alerts_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                pass
        self.save()

    async def _fresh_close_price(self, mint: str) -> tuple[float | None, str]:
        """Honest close mark for the event-driven leader exits (era 2).

        leader-sold/leader-exit used to price the close via resolve_token's
        frozen cache — 537 closes booked exit == entry off the same stale
        print that booked the entry (pricing-truth-verification.md A.1).
        Now the close REFRESHES at close time: the freshest route-stop quote
        wins when ≤60s old (already realizable, already paid for), else one
        live jup_prices call. (None, "") sends the caller into _close's
        last-resort ladder — pos.path[-1], then entry — with the src stamped
        on the row either way."""
        px, at = self._route_px.get(mint, (0.0, 0.0))
        if px > 0 and time.time() - at <= 60.0:
            return px, "route-quote"
        try:
            px = (await S.jup_prices(
                [mint], lane=DEVELOPER,
                priority="actual_trade")).get(mint, 0.0)
        except Exception:
            px = 0.0
        if px:
            return px, "jup"
        return None, ""

    def _record_live_exit_blocked(self, pos: Position, why: str, detail,
                                  fraction: float, force: bool) -> None:
        """Persist a failed LIVE exit without changing the held quantity.

        A failed swap means the wallet still owns the tokens.  The retry state
        therefore belongs on the open position, while the ledger and Discord
        alert make the operational failure visible.  Alerts are rate-limited
        per position so an exit ladder retry cannot flood the channel.
        """
        now = time.time()
        if not isinstance(pos.evidence, dict):
            pos.evidence = {}
        previous = pos.evidence.get("live_exit_blocked")
        previous = previous if isinstance(previous, dict) else {}
        error = str(detail or "live sell failed")
        try:
            first_at = float(previous.get("first_at") or now)
        except (TypeError, ValueError, OverflowError):
            first_at = now
        try:
            attempts = max(0, int(previous.get("attempts") or 0)) + 1
        except (TypeError, ValueError, OverflowError):
            attempts = 1
        try:
            last_alert_at = float(previous.get("last_alert_at") or 0.0)
        except (TypeError, ValueError, OverflowError):
            last_alert_at = 0.0
        retry_delay = min(LIVE_EXIT_RETRY_MAX_S,
                          LIVE_EXIT_RETRY_BASE_S
                          * (2 ** min(attempts - 1, 5)))
        exhausted = attempts >= LIVE_EXIT_RETRY_MAX_ATTEMPTS
        blocked = {
            "first_at": first_at,
            "last_at": now,
            "attempts": attempts,
            "reason": str(why or ""),
            "error": error,
            "fraction": float(fraction),
            "force": bool(force),
            "retry_at": 0.0 if exhausted else now + retry_delay,
            "retry_exhausted": exhausted,
            "last_alert_at": last_alert_at,
        }
        should_alert = (now - blocked["last_alert_at"] >= 3600.0
                        or (exhausted
                            and not previous.get("retry_exhausted")))
        if should_alert:
            blocked["last_alert_at"] = now
        pos.evidence["live_exit_blocked"] = blocked
        self.journal("live_exit_blocked", mint=pos.mint, symbol=pos.symbol,
                     reason=why, error=error, fraction=float(fraction),
                     force=bool(force), attempts=blocked["attempts"],
                     retry_exhausted=exhausted)
        if should_alert and self.persist:
            row = {"t": now, "kind": "live-exit-blocked", "mint": pos.mint,
                   "symbol": pos.symbol, "reason": why, "error": error,
                   "fraction": float(fraction), "force": bool(force),
                   "attempts": blocked["attempts"],
                   "retry_at": blocked["retry_at"],
                   "retry_exhausted": exhausted}
            try:
                os.makedirs(self.data_dir, exist_ok=True)
                with open(self._alerts_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                pass
        self.audit.write(
            "trade", "live_exit_blocked", mint=pos.mint,
            decision=("manual-required" if exhausted else "retry"),
            reason=why,
            evidence={"error": error, "fraction": float(fraction),
                      "force": bool(force), "attempts": blocked["attempts"],
                      "retry_at": blocked["retry_at"],
                      "retry_exhausted": exhausted},
        )
        self.save()
        action = ("automatic retry limit reached; manual action required"
                  if exhausted else "position retained for retry")
        self.log(f"⛔ live exit blocked {pos.symbol}: {error} — {action}")

    @staticmethod
    def _live_sell_fill_error(fill_info, pos: Position | None = None,
                              operation: dict | None = None,
                              *, require_operation: bool = False) -> str:
        """Return why LIVE sell evidence cannot mutate or recover the book."""
        if not isinstance(fill_info, dict):
            return "valid chain fill is required"
        operation_id = fill_info.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id.strip():
            return "nonempty operation_id is required for a live sell"
        if fill_info.get("src") != "chain":
            return "chain-sourced fill is required for a live sell"
        try:
            qty = float(fill_info.get("qty"))
            sol = float(fill_info.get("sol"))
        except (TypeError, ValueError, OverflowError):
            return "finite positive quantity and nonnegative proceeds are required"
        if (not math.isfinite(qty) or qty <= 0 or not math.isfinite(sol)
                or sol < 0):
            return "finite positive quantity and nonnegative proceeds are required"
        pre_raw = fill_info.get("wallet_pre_token_raw")
        post_raw = fill_info.get("wallet_post_token_raw")
        if (not isinstance(pre_raw, int) or isinstance(pre_raw, bool)
                or not isinstance(post_raw, int) or isinstance(post_raw, bool)
                or pre_raw < 0 or post_raw < 0 or post_raw >= pre_raw):
            return "exact decreasing pre/post token balances are required"
        filled_raw = pre_raw - post_raw
        if pos is not None:
            decimals = getattr(pos, "decimals", None)
            if (not isinstance(decimals, int) or isinstance(decimals, bool)
                    or not 0 <= decimals <= 18):
                return "valid position decimals are required"
            scale = 10 ** decimals
            expected_qty = filled_raw / scale
            tolerance = max(math.ulp(qty), math.ulp(expected_qty),
                            0.5 / scale)
            if not math.isclose(qty, expected_qty, rel_tol=0.0,
                                abs_tol=tolerance):
                return "live sell quantity does not match raw wallet delta"
            try:
                position_qty = float(pos.qty)
            except (TypeError, ValueError, OverflowError):
                return "finite position quantity is required"
            if not math.isfinite(position_qty) or position_qty <= 0:
                return "finite position quantity is required"
            expected_pre_qty = pre_raw / scale
            pre_tolerance = max(math.ulp(position_qty),
                                math.ulp(expected_pre_qty), 0.5 / scale)
            if not math.isclose(position_qty, expected_pre_qty, rel_tol=0.0,
                                abs_tol=pre_tolerance):
                return "position quantity does not match pre-sell wallet balance"
            evidence = pos.evidence if isinstance(pos.evidence, dict) else {}
            persisted_raw = _strict_uint(evidence.get("wallet_token_raw"))
            if persisted_raw is not None and persisted_raw != pre_raw:
                return "persisted wallet balance does not match sell pre-state"
            if require_operation and persisted_raw is None:
                return "persisted wallet balance is required for sell recovery"
        if operation is None:
            if require_operation:
                return "durable sell operation evidence is required"
            return ""
        requested_raw = _strict_uint(operation.get("requested_raw"))
        if requested_raw is None or requested_raw <= 0:
            return "positive requested_raw is required for a live sell"
        if filled_raw > requested_raw or requested_raw > pre_raw:
            return "raw sell delta exceeds the durable request or wallet balance"
        try:
            requested_fraction = float(operation.get("requested_fraction"))
            context_fraction = float(
                (operation.get("context") or {}).get("fraction"))
        except (TypeError, ValueError, OverflowError):
            return "finite requested sell fraction is required"
        if (not math.isfinite(requested_fraction)
                or not math.isfinite(context_fraction)
                or not 0 < requested_fraction <= 1
                or not 0 < context_fraction <= 1
                or not math.isclose(requested_fraction, context_fraction,
                                    rel_tol=0.0, abs_tol=1e-15)):
            return "durable and booking sell fractions do not agree"
        expected_request = int((Decimal(pre_raw)
                                * Decimal(str(requested_fraction)))
                               .to_integral_value(rounding=ROUND_DOWN))
        if requested_raw != expected_request:
            return "requested_raw does not match wallet balance and fraction"
        return ""

    async def close(self, mint: str, price: float | None, why: str,
                    sol_price: float, fraction: float = 1.0,
                    force: bool = False, price_src: str = "",
                    _pending_retry: bool = False,
                    _unquotable_retirement: bool = False) -> bool:
        try:
            fraction = float(fraction)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(fraction) or not 0 < fraction <= 1:
            return False
        pos = self.positions.get(mint)
        pending = (pos.evidence.get("paper_exit_pending")
                   if pos is not None and isinstance(pos.evidence, dict)
                   else None)
        if (self.executor is None and isinstance(pending, dict)
                and not _pending_retry
                and not _paper_exit_supersedes(pending, why, fraction)):
            return False
        live_blocked = (pos.evidence.get("live_exit_blocked")
                        if pos is not None and isinstance(pos.evidence, dict)
                        else None)
        if (self.executor is not None
                and not str(why or "").startswith("manual-")
                and isinstance(live_blocked, dict)):
            if live_blocked.get("retry_exhausted"):
                return False
            try:
                retry_at = float(live_blocked.get("retry_at") or 0.0)
            except (TypeError, ValueError, OverflowError):
                retry_at = 0.0
            if (time.time() < retry_at
                    and not _paper_exit_supersedes(
                        live_blocked, why, fraction)):
                return False
        if (self.executor is not None
                and getattr(self.executor, "integrity_verified", True) is False):
            self._log_once(("live-integrity-exit", mint),
                           f"⛔ live exit blocked {mint}: state integrity "
                           "has not been verified")
            return False
        if mint in self._inflight:            # tick + sweep can race a mint
            return False
        self._inflight.add(mint)
        try:
            return await self._close(
                mint, price, why, sol_price, fraction, force, price_src,
                _unquotable_retirement=_unquotable_retirement)
        finally:
            self._inflight.discard(mint)

    async def _close(self, mint: str, price: float | None, why: str,
                     sol_price: float, fraction: float = 1.0,
                     force: bool = False, price_src: str = "",
                     _recovery_operation: dict | None = None,
                     _unquotable_retirement: bool = False) -> bool:
        pos = self.positions.get(mint)
        if not pos:
            return False
        if (getattr(pos, "hold", False) and not force
                and _recovery_operation is None
                and why not in HOLD_EXEMPT_REASONS
                and not why.startswith("manual-")):
            return False    # operator HOLD: backstop for direct close()
                            # callers (leader-sold etc.), not just the ladder
        self._rollover()
        if price is None:
            # unknown price books at the LAST MARKET PRINT — never at peak
            # (flatters leader-sold exits) and never at entry (books a rugged
            # -80% as breakeven; warden-rug is exactly where paper P&L must
            # be ugliest). Entry only when no print was ever recorded.
            last = pos.path[-1][1] if pos.path else 0.0
            if last > 0:
                price = last
                price_src = "path-print"
            else:
                self.log(f"⚠ {pos.symbol} close({why}): no market print "
                         f"recorded — booking at entry")
                price = pos.entry_price
                price_src = "entry-fallback"
        fill_info = ((_recovery_operation or {}).get("observed_fill")
                     if _recovery_operation else None)
        pre_qty = pos.qty          # stack before this close touches anything
        trigger_price = float(price or 0.0)
        trigger_price_src = price_src
        if self.executor is not None and _recovery_operation is None:
            sell_context = {
                "why": why, "sol_price": sol_price, "fraction": fraction,
                "force": force, "price": price, "price_src": price_src,
            }
            try:
                if hasattr(self.executor, "journal"):
                    ok, detail, fill_info = await self.executor.sell(
                        pos, fraction, context=sell_context)
                else:
                    ok, detail, fill_info = await self.executor.sell(pos, fraction)
            except Exception as exc:
                self._record_live_exit_blocked(
                    pos, why, f"{type(exc).__name__}: {exc}", fraction, force)
                return False
            if not ok:
                self._record_live_exit_blocked(
                    pos, why, detail, fraction, force)
                return False
            operation = None
            if hasattr(self.executor, "journal"):
                try:
                    operation = self.executor.journal.operations().get(
                        str((fill_info or {}).get("operation_id") or ""))
                except Exception:
                    operation = None
            fill_error = self._live_sell_fill_error(
                fill_info, pos, operation,
                require_operation=hasattr(self.executor, "journal"))
            if fill_error:
                self._record_live_exit_blocked(
                    pos, why, fill_error, fraction, force)
                return False
            operation_id = str(fill_info["operation_id"]).strip()
            if (operation_id
                    and hasattr(self.executor,
                                "validate_integrity_transition")):
                try:
                    self.executor.validate_integrity_transition(operation_id)
                except Exception as exc:
                    self._record_live_exit_blocked(
                        pos, why, f"integrity transition rejected: {exc}",
                        fraction, force)
                    return False
        paper_exit = None
        paper_close_id = ""
        paper_bag_plan = self._paper_bag_choice(pos, why, fraction) \
            if (self.executor is None and _recovery_operation is None) else None
        paper_bag_qty = 0.0
        paper_pre_raw = 0
        paper_sold_raw = 0
        paper_remaining_raw = 0
        paper_bag_raw = 0
        if self.executor is None and _recovery_operation is None:
            decimals = getattr(pos, "decimals", None)
            paper_pre_raw = self._position_paper_raw(pos)
            if paper_pre_raw <= 0:
                paper_exit = PaperExitQuote(
                    PaperExitKind.INVALID,
                    reason="exact-position-raw-unavailable")
            else:
                if paper_bag_plan is not None:
                    bag_frac, _bag_kind = paper_bag_plan
                    paper_bag_raw = int(
                        Decimal(paper_pre_raw) * Decimal(str(bag_frac)))
                    paper_bag_raw = max(
                        0, min(paper_pre_raw - 1, paper_bag_raw))
                    paper_sold_raw = paper_pre_raw - paper_bag_raw
                    paper_bag_qty = paper_bag_raw / (10 ** decimals)
                    paper_remaining_raw = 0
                else:
                    paper_sold_raw = (
                        paper_pre_raw if fraction >= 1.0 else
                        int(Decimal(paper_pre_raw)
                            * Decimal(str(float(fraction)))))
                    paper_remaining_raw = paper_pre_raw - paper_sold_raw
                sold_qty = (paper_sold_raw / (10 ** decimals)
                            if paper_sold_raw > 0 else 0.0)
                if _unquotable_retirement:
                    # max-age RETIREMENT: no quote is asked — the pending
                    # already proved Jupiter would not answer for
                    # unquotable_after_h and the sweep's control quote
                    # proved Jupiter is up. The stack is written off.
                    paper_exit = self._unquotable_retirement_quote(
                        paper_sold_raw, decimals, pos.evidence)
                else:
                    paper_exit = await self._paper_exit_quote(
                        mint, sold_qty, decimals, sol_price,
                        requested_raw=paper_sold_raw,
                        trigger_price=trigger_price)
                if (paper_exit.kind is PaperExitKind.QUOTE
                        and paper_exit.requested_raw != paper_sold_raw):
                    # Jupiter proved a smaller rung. Sell exactly that rung and
                    # leave every other raw unit governed by this position.
                    paper_bag_plan = None
                    paper_bag_raw = 0
                    paper_bag_qty = 0.0
                    paper_sold_raw = paper_exit.requested_raw
                    paper_remaining_raw = paper_pre_raw - paper_sold_raw
                elif paper_exit.kind is PaperExitKind.NO_ROUTE:
                    # No route down to the smallest rung means the holding is
                    # dead, not merely the requested fraction. Never retain an
                    # "alive" bag or leave the other fraction on the book.
                    evidence = dict(paper_exit.evidence or {})
                    evidence["probe_requested_raw"] = paper_exit.requested_raw
                    evidence["dead_holding_raw"] = paper_pre_raw
                    evidence["requested_raw"] = paper_pre_raw
                    paper_bag_plan = None
                    paper_bag_raw = 0
                    paper_bag_qty = 0.0
                    paper_sold_raw = paper_pre_raw
                    paper_remaining_raw = 0
                    paper_exit = PaperExitQuote(
                        PaperExitKind.NO_ROUTE,
                        requested_raw=paper_pre_raw,
                        sold_qty=paper_pre_raw / (10 ** decimals),
                        reason=paper_exit.reason, evidence=evidence)
            # ECONOMIC FLOOR (2026-08-11): a sale whose gross proceeds are
            # below the fee to make it destroys value by executing. 3 of the
            # first 20 fee-bearing closes did exactly that — one sold 10
            # lamports of a coin to pay 105,000.
            if self._quote_clears_its_fee(paper_exit) is False:
                floor_evidence = {
                    "exit_reason": why,
                    "fraction": float(fraction),
                    "out_lamports": paper_exit.out_lamports,
                    "net_out_lamports": (paper_exit.evidence or {}).get(
                        "net_out_lamports"),
                    "holding_raw": paper_pre_raw,
                }
                if fraction < 1.0:
                    # A partial. Refuse: paying a fee to move dust off a
                    # position that stays open is the pure-loss case, and the
                    # position keeps every unit and every full-close rule.
                    self.audit.write(
                        "trade", "exit-below-fee-floor", mint=mint,
                        symbol=pos.symbol, decision="skip",
                        reason="fee-exceeds-proceeds",
                        evidence=floor_evidence)
                    return False
                # A full close. The seat still has to come back, so the
                # position leaves the book — it just is not SOLD. Refusing
                # here instead would make a bag that can never be sold
                # profitably immortal, which is precisely the disease the
                # stalled-market exit exists to cure.
                paper_bag_plan = None
                paper_bag_raw = 0
                paper_bag_qty = 0.0
                paper_sold_raw = paper_pre_raw
                paper_remaining_raw = 0
                paper_exit = self._retired_below_fee(
                    paper_exit, paper_pre_raw, decimals)
                self.log(f"🪙 {pos.symbol} retired unsold — the stack quotes "
                         f"below the fee to sell it ({why})")
                self.audit.write(
                    "trade", "exit-below-fee-floor", mint=mint,
                    symbol=pos.symbol, decision="retire",
                    reason="fee-exceeds-proceeds", evidence=floor_evidence)
            if paper_exit.kind not in (PaperExitKind.QUOTE,
                                       PaperExitKind.NO_ROUTE):
                if not isinstance(pos.evidence, dict):
                    pos.evidence = {}
                self._record_paper_exit_pending(
                    pos.evidence, why=why, fraction=fraction,
                    trigger_price=trigger_price,
                    trigger_src=trigger_price_src, outcome=paper_exit,
                    mint=mint, symbol=pos.symbol)
                self.audit.write(
                    "trade", "paper_exit_deferred", mint=mint,
                    decision="retry", reason=paper_exit.reason,
                    evidence={"exit_reason": why,
                              "outcome": paper_exit.kind.value,
                              "requested_raw": paper_exit.requested_raw})
                return False
            if paper_bag_plan is not None and paper_bag_plan[1] == "third-strike":
                if not await self._evict_strike_bags_for(mint, sol_price):
                    pending = PaperExitQuote(
                        PaperExitKind.UNKNOWN,
                        requested_raw=paper_exit.requested_raw,
                        reason="third-strike-cap-eviction-pending")
                    self._record_paper_exit_pending(
                        pos.evidence, why=why, fraction=fraction,
                        trigger_price=trigger_price,
                        trigger_src=trigger_price_src, outcome=pending,
                        mint=mint, symbol=pos.symbol)
                    return False
            paper_close_id = f"paper-{mint[:8]}-{time.time_ns()}"
            if not self._intent_open(paper_close_id, mint):
                pending = PaperExitQuote(
                    PaperExitKind.UNKNOWN,
                    requested_raw=paper_exit.requested_raw,
                    reason="close-intent-fsync-failed")
                self._record_paper_exit_pending(
                    pos.evidence, why=why, fraction=fraction,
                    trigger_price=trigger_price,
                    trigger_src=trigger_price_src, outcome=pending,
                    mint=mint, symbol=pos.symbol)
                return False
            if isinstance(pos.evidence, dict):
                pos.evidence.pop("paper_exit_pending", None)
        haircut = self.cfg.copy.sim_haircut_pct / 100.0
        raw_fill = None
        if fill_info is not None:
            pre_raw = fill_info.get("wallet_pre_token_raw")
            post_raw = fill_info.get("wallet_post_token_raw")
            if (not isinstance(pre_raw, int) or isinstance(pre_raw, bool)
                    or not isinstance(post_raw, int)
                    or isinstance(post_raw, bool) or pre_raw < 0
                    or post_raw < 0 or post_raw >= pre_raw):
                self.log(f"⛔ live sell evidence invalid {pos.symbol}: exact "
                         "pre/post token balances are required")
                return False
            raw_fill = {
                "wallet_pre_token_raw": pre_raw,
                "wallet_post_token_raw": post_raw,
                "filled_raw": pre_raw - post_raw,
            }
            if _recovery_operation is None and isinstance(pos.evidence, dict):
                pos.evidence.pop("live_exit_blocked", None)
            # LIVE: realized PnL is what the chain actually returned, not a
            # feed print minus a paper haircut — the daily-loss breaker reads
            # this number, so it must be real money
            sell_qty = min(fill_info["qty"], pos.qty)   # never oversell the book
            px = sol_price or (pos.usd_in / pos.sol_in if pos.sol_in else 0.0)
            proceeds_usd = fill_info["sol"] * px
            fill = proceeds_usd / sell_qty if sell_qty else pos.entry_price
        else:
            # Era 3 PAPER: the route output already includes route depth and
            # AMM/platform fees. Applying sim_haircut again would charge the
            # same execution friction twice.
            if paper_exit is not None:
                fill = (paper_exit.fill_price
                        if paper_exit.kind is PaperExitKind.QUOTE else 0.0)
            else:
                fill = price * (1 - haircut)
            # MICRO-BAG (backtest 2026-07-24: +28% book P&L, red rate ~flat):
            # a micro-cap full exit keeps a small trailed remainder — 14/106
            # sub-$25k-pool exits ran 3x+ AFTER we sold everything (max 283x).
            # Bags that just sit LOSE (-$111); the 40% peak-trail flips them
            # (+$144). Paper only; rug-reflex exits keep nothing.
            if paper_bag_plan is not None:
                frac, kind = paper_bag_plan
                bag_qty = paper_bag_qty
                pos.qty -= bag_qty
                now_t = time.time()
                self.micro_bags[mint] = {
                    "mint": mint, "symbol": pos.symbol, "qty": bag_qty,
                    "entry_price": pos.entry_price, "keep_px": fill,
                    "peak": fill, "last_px": fill, "last_px_t": now_t,
                    "t": now_t, "from": why, "kind": kind,
                    # the route probe quotes in raw units — it needs the
                    # Exact position decimals become authoritative bag
                    # evidence. Legacy bags without this field resolve RPC
                    # mint data before any later quote; they never guess 6.
                    "decimals": int(pos.decimals),
                    "qty_raw": paper_bag_raw,
                    # the pool address the position was tick-priced on: the
                    # bag inherits it, so a bag that earns the fast feed
                    # subscribes instantly instead of waiting on a lookup
                    "pair_address": getattr(pos, "pair_address", "") or "",
                    "route": "alive", "probe_t": 0.0,
                    # two-contract A/B: the bag is the position's money —
                    # it inherits the arm (and the key that opened the
                    # door) so its close row splits W-vs-C and A-vs-B
                    "whale_arm": getattr(pos, "whale_arm", ""),
                    "whale_key": getattr(pos, "whale_key", "")}
                label = ("micro-bag" if kind == "micro"
                         else "third-strike bag")
                self.log(f"🎒 {label}: keeping {frac:.0%} of "
                         f"{pos.symbol} to trail (entry pool "
                         f"${getattr(pos, 'entry_liq', 0):,.0f})")
                self.journal("bag_kept", mint=mint, symbol=pos.symbol,
                             qty=bag_qty, price=fill, exit_reason=why,
                             bag_kind=kind)
            sell_qty = (paper_exit.sold_qty if paper_exit is not None
                        else pos.qty * fraction)
        realized = (fill - pos.entry_price) * sell_qty
        if (paper_exit is not None
                and paper_exit.kind is PaperExitKind.QUOTE):
            realized -= paper_exit.fee_debit_usd
        pos.realized_usd += realized
        pos.qty -= sell_qty
        if paper_exit is not None:
            # Raw units are authoritative; chained float subtraction can
            # otherwise leave a tiny negative quantity after a full bag exit.
            pos.qty = paper_remaining_raw / (10 ** decimals)
        if (paper_exit is not None and mint in self.positions
                and isinstance(pos.evidence, dict)):
            pos.evidence["paper_qty_raw"] = paper_remaining_raw
        if fill_info is not None and pos.qty > 0:
            pos.evidence["wallet_token_raw"] = int(
                fill_info["wallet_post_token_raw"])
        recovery_t = float((fill_info or {}).get("block_time")
                           or (_recovery_operation or {}).get("confirmed_at")
                           or (_recovery_operation or {}).get("created_at")
                           or time.time())
        recovery_day = time.strftime("%Y-%m-%d", time.localtime(recovery_t))
        if ((_recovery_operation is None and recovery_day == self.day)
                or (_recovery_operation is not None
                    and recovery_day == self.day)):
            self.day_realized_usd += realized
        # LIVE partial fill on a full close: the chain sold LESS than the
        # stack. The remainder is real tokens and must stay a governed
        # position (stops/trails/reaper) — never orphaned in the wallet.
        # Paper can't hit this branch (fill_info is None → sell_qty is exact).
        live_partial = (fill_info is not None and fraction >= 1.0
                        and pos.qty > max(pre_qty * PARTIAL_REMAINDER_MIN_FRAC,
                                          1e-12))
        paper_partial = (paper_exit is not None
                         and paper_exit.kind is PaperExitKind.QUOTE
                         and paper_remaining_raw > 0)
        if why in RUG_EXIT_REASONS:
            # arm the post-rug re-buy ban; the clock starts at THIS close
            self.rug_banned[mint] = [time.time(), why]
            if len(self.rug_banned) > 100:
                oldest = min(self.rug_banned,
                             key=lambda m: self.rug_banned[m][0])
                del self.rug_banned[oldest]
        if ((fraction >= 1.0 or pos.qty < 1e-12)
                and not live_partial and not paper_partial):
            pos.closed = time.time()
            pos.exit_price = fill
            pos.exit_reason = why
            self.closed.append(self.positions.pop(mint))
            self.ghost.on_real_close(mint, pos.exit_price, reason=why)
            self.consec_losses = 0 if pos.realized_usd > 0 else self.consec_losses + 1
            self.conviction.forget(mint)
            self.conv_scores.pop(mint, None)
            self.last_price_at.pop(mint, None)
            self.recently_closed[mint] = time.time()
            if (pos.reason == "fresh-green" and pos.realized_usd < 0
                    and pos.symbol and pos.symbol != "?"):
                # relaunch waves reuse the TICKER with a fresh mint every
                # time (USOH x8 on 2026-07-12); a loss blocks the symbol
                self.fresh_symbol_block[pos.symbol.upper()] = time.time()
                if len(self.fresh_symbol_block) > 50:
                    oldest = min(self.fresh_symbol_block,
                                 key=self.fresh_symbol_block.get)
                    del self.fresh_symbol_block[oldest]
            if why == "dev-sold":
                # the bounce question, answered with paths not endpoints:
                # p0 = our booked exit, so p60/p240 vs p0 read directly as
                # "did it recover after the dev dumped and we left"
                self.shadow.mark_price(
                    "post-dev-sold", mint, pos.symbol, fill,
                    extra={"exit_pnl_usd": round(pos.realized_usd, 2)})
            if why == "momentum-fade" and pos.realized_usd < 0:
                cut = time.time() - FADE_CHURN_WINDOW_S
                hits = [x for x in self.fade_losses.get(mint, []) if x > cut]
                hits.append(time.time())
                self.fade_losses[mint] = hits
                if len(self.fade_losses) > 50:
                    stalest = min(self.fade_losses,
                                  key=lambda k: max(self.fade_losses[k]))
                    del self.fade_losses[stalest]
                if hits and len(hits) == int(getattr(
                        self.cfg.exits, "fade_churn_max_losses", 3)):
                    self.log(f"⛔ {pos.symbol}: {len(hits)} losing fades in "
                             f"24h — experiment lanes off this mint for 24h")
            if pos.leader:
                hist = self.leader_stats.setdefault(pos.leader, [])
                hist.append([round(time.time(), 1), round(pos.realized_usd, 2)])
                # 60 rows ≈ a heavy week of copies: enough for the 7d
                # transfer test (the old cap of 8 hid AGpLGB's 40-close
                # bleed); the streak mute still reads only the tail
                del hist[:-60]
            if len(self.recently_closed) > 100:
                oldest = min(self.recently_closed, key=self.recently_closed.get)
                del self.recently_closed[oldest]
        if live_partial:
            # position lives on with the unfilled remainder; the ledger row
            # below records the fraction that ACTUALLY filled
            self.log(f"⚠ {pos.symbol} live sell PARTIAL: {sell_qty:.6g} of "
                     f"{pre_qty:.6g} filled — remainder stays governed")
            self.journal("live_partial_fill", mint=mint, symbol=pos.symbol,
                         requested_qty=pre_qty, filled_qty=sell_qty,
                         remainder_qty=pos.qty, reason=why)
        operation_id = str((fill_info or {}).get("operation_id") or
                           (_recovery_operation or {}).get("id") or "")
        mode = "LIVE" if (self.executor or _recovery_operation) else "PAPER"
        pct = (fill / pos.entry_price - 1) * 100 if pos.entry_price else 0
        sell_part = f"{fraction:.0%}"
        if fraction < 1.0:
            sell_part += " of remaining"
        self.log(f"🟥 {mode} SELL {trade_label(pos.symbol, mint)} "
                 f"{sell_part} @ ${fill:.8f} "
                 f"({pct:+.0f}%, {why}) pnl ${realized:+.2f}")
        # honest fraction: live rows record what the chain filled; the paper
        # value passes through untouched (bit-identical paper ledger rows)
        filled_frac = fraction
        if fill_info is not None and pre_qty > 0:
            filled_frac = round(sell_qty / pre_qty, 4)
        elif paper_exit is not None and paper_pre_raw > 0:
            filled_frac = round(paper_sold_raw / paper_pre_raw, 4)
        # close-intent journal (go-live gate #3): durable intent BEFORE the
        # ledger append, resolved AFTER save() — a crash in between leaves
        # an unresolved intent that startup reconciles exactly-once
        close_id = (operation_id or paper_close_id
                    or f"{mint[:8]}-{int(time.time() * 1000)}")
        if not paper_close_id:
            self._intent_open(close_id, mint)
        if not operation_id or not self._ledger_has_operation(operation_id):
            await self._journal_trade(
                "close", mint=mint, symbol=pos.symbol, fraction=filled_frac,
                price=fill, pnl_usd=round(realized, 2), reason=why,
                entry_price=pos.entry_price,      # page-6 % column
                mode=mode, close_id=close_id,
                # part 6a: the mark that fired this close, by source and
                # age (only on a tick-fired close; other rows unchanged)
                **self._mark_fired_fields(mint),
                **({"operation_id": operation_id,
                    "signature": (_recovery_operation or {}).get(
                        "signature", "") or (
                            detail if (_recovery_operation is None
                                       and operation_id) else ""),
                    "pre_qty": pre_qty,
                    "filled_qty": sell_qty,
                    "booked_full": mint not in self.positions,
                    "pnl_usd_exact": realized,
                    **(raw_fill or {}),
                    **({"t": recovery_t}
                       if (fill_info or {}).get("block_time") else {})}
                   if operation_id else {}),
                **({"pricing_era": PAPER_EXIT_PRICING_ERA,
                    "exit_pricing_era": PAPER_EXIT_PRICING_ERA,
                    "pre_qty": pre_qty,
                    "filled_qty": sell_qty,
                    "remaining_qty": max(0.0, pos.qty),
                    "booked_full": mint not in self.positions,
                    "pnl_usd_exact": realized,
                    "pre_raw": paper_pre_raw,
                    "filled_raw": paper_sold_raw,
                    "remaining_raw": paper_remaining_raw,
                    "trigger_price": trigger_price,
                    "trigger_price_src": trigger_price_src,
                    "exit_quote": dict(paper_exit.evidence or {}),
                    **({"bag_snapshot": dict(self.micro_bags[mint])}
                       if mint in self.micro_bags else {})}
                   if paper_exit is not None else {}),
                # era-2 src stamp: how this close's price was sourced. "" =
                # caller-priced (the tick/sweep mark the exit ladder passed in)
                **({"price_src": (
                    "jupiter-exact-quote"
                    if paper_exit is not None
                    and paper_exit.kind is PaperExitKind.QUOTE
                    else UNQUOTABLE_PRICE_SRC
                    if paper_exit is not None
                    and paper_exit.reason == UNQUOTABLE_PRICE_SRC
                    else "jupiter-verified-no-route"
                    if paper_exit is not None else price_src)}
                   if (paper_exit is not None or price_src) else {}),
                # C5: the cohort stamped at open rides every close row of
                # the position — the $/copy split is a ledger filter, not
                # archaeology (the plan's pre-registered verdict metric)
                **({"leader": pos.leader, "cohort": pos.cohort}
                   if getattr(pos, "cohort", "") else {}),
                risk_flags=getattr(pos, "risk_flags", []) or [],
                # re-look exit A/B: the arm on every close row so the ledger
                # splits into control-vs-contract without position archaeology
                **({"relook_arm": pos.relook_arm}
                   if getattr(pos, "relook_arm", "") else {}),
                # exp 5 REBUILD: the x-first stamp from open rides every
                # close row — the 3-day readout is a ledger filter, not
                # position archaeology
                **({"x_first": True}
                   if getattr(pos, "x_first", False) else {}),
                # two-contract A/B: every close row of a QUALIFIED position
                # carries its arm + the contract in force at this close, so
                # the W-vs-C readout is a ledger filter, not archaeology
                **({"whale_arm": pos.whale_arm,
                    "contract": pos.contract or "normal",
                    "whale_key": getattr(pos, "whale_key", "")}
                   if getattr(pos, "whale_arm", "") else {}))
        if operation_id:
            self._live_booked_ops.add(operation_id)
            if (self.executor is not None
                    and hasattr(self.executor, "advance_integrity")):
                self.executor.advance_integrity(operation_id)
        self._note_exit_mark(mint, why, filled_frac, price_src)
        if paper_exit is not None:
            self._invalidate_exit_quote(mint)
        self.save()
        self._intent_done(close_id)
        if operation_id and _recovery_operation is None:
            try:
                self.executor.mark_booked(operation_id)
            except Exception as exc:
                self.log(f"⚠ live SELL booked but recovery journal remains "
                         f"pending: {exc}")
        return True

    def _wave_verdict(self, symbol: str, now: float) -> str | None:
        """Live wave-book verdict for this symbol's name-words, or None."""
        try:
            words = self._symbol_words.get(symbol)
            if words is None:
                from .scanner import MetaRadar
                words = self._symbol_words[symbol] = MetaRadar._tokenize(symbol)
                if len(self._symbol_words) > 500:
                    self._symbol_words.clear()
            for w in words:
                v = self.wavebook.lookup(w, now)
                if v:
                    return v.get("verdict")
        except Exception:
            pass
        return None

    # ------------------------------ two-contract exit system (2026-08-05)
    #
    # Every position starts NORMAL — today's exits, bit-identical (pinned
    # by test). A position whose live mooner FULL score reaches the bar
    # WHILE the price is above our booked entry QUALIFIES; the mint hash
    # deals it into arm W (whale contract) or arm C (control: qualifies,
    # stamped, stays normal). The whale contract changes exactly three
    # things: leader-exit/leader-sold take HALF (💎 leaders keep full
    # authority), the stop floor ratchets to entry once 2x has printed,
    # and the post-rungs remainder trails whale_trail_pct. Demotion is
    # instant on a score reading below the bar or price at/below entry.
    # Rug-class exits and the route stop always close full, both arms.
    # Basis: the classifier is real (score 4 = 36.5% >=5x, n=9,708) but
    # every blanket actuator failed — this is the strength-conditioned
    # actuator the third-strike backtest demanded, run as a paper A/B.

    def _mooner_full_now(self, tok) -> int | None:
        """Live mooner FULL score for promotion/demotion. None = not
        readable right now (no token in hand / a provider blew up) —
        unknown is not a reading: it never promotes and never demotes."""
        if tok is None:
            return None
        try:
            share, holders_n = self.hold_share(tok.mint)
            s = moonerscore.compute(
                tok, hold_share=share, holders_n=holders_n,
                dev=self.devintel.state(tok.mint),
                ag=self.ag.attention(tok.mint),
                x_first_state=(self.x_first(tok.mint)
                               if self.x_first is not None else None),
                x_first_wired=self.x_first is not None,
                x_heat=self.xheat.snapshot(tok.mint))
            return int(s["full"])
        except Exception:
            return None

    def _note_holders(self, mint: str, tok, now: float) -> None:
        """B-key holder ledger: record the token's holder count for a HELD
        mint (min-gap 120s, trimmed to the growth leg's lookback). Rides
        the exit ladder, so only live positions accumulate readings."""
        n = int(getattr(tok, "gmgn_holder_count", 0) or 0) if tok else 0
        if n <= 0:
            return
        hs = self.holder_hist.setdefault(mint, [])
        if hs and now - hs[-1][0] < 120.0:
            return
        hs.append((now, n))
        cut = now - (WHALE_B_HOLDER_LOOK_S[1] + WHALE_B_HOLDER_FRESH_S)
        while hs and hs[0][0] < cut:
            hs.pop(0)
        if len(self.holder_hist) > max(32, 3 * len(self.positions)):
            for m in list(self.holder_hist):     # closed mints fall away
                if m not in self.positions:
                    del self.holder_hist[m]

    def _whale_b_now(self, mint: str, tok) -> bool | None:
        """The B-key reading (b-key-design 2026-08-05). None = unreadable
        (no token in hand) — unknown is not a reading: it never promotes
        and never demotes, the same law the A score obeys.

        B = mid-cap context (mcap >= $150k) AND (whale tape net-buying
        >= whale_b_min SOL with >= 2 large buyers, OR holder count grown
        >= +25% and >= +100 over the trailing 1.5-3h)."""
        if tok is None:
            return None
        mcap = tok.market_cap_usd or tok.fdv
        if not mcap or mcap < WHALE_B_MCAP_MIN:
            return False
        net_min = float(getattr(self.cfg.exits, "whale_b_min", 8.0))
        if ((tok.whale_net_sol or 0.0) >= net_min
                and (tok.large_buyers or 0) >= WHALE_B_LB_MIN):
            return True
        hs = self.holder_hist.get(mint) or []
        if not hs:
            return False
        now = time.time()
        t1, n1 = hs[-1]
        if now - t1 > WHALE_B_HOLDER_FRESH_S:
            return False
        lo, hi = WHALE_B_HOLDER_LOOK_S
        prev = None
        for t0, n0 in reversed(hs):
            if t0 <= now - lo:
                prev = n0 if t0 >= now - hi else None
                break
        if not prev:
            return False
        return (n1 >= WHALE_B_HOLDER_FRAC * prev
                and n1 - prev >= WHALE_B_HOLDER_ABS)

    @staticmethod
    def _whale_ratchet_armed(pos: Position) -> bool:
        """Whale rule (b): once the position has SEEN 2x entry, the stop
        floor is the entry price (break-even), replacing the book stop.
        Peak only ever rises, so the ratchet never lowers."""
        return (pos.contract == "whale" and pos.entry_price > 0
                and pos.peak_price >= 2.0 * pos.entry_price)

    def _whale_flip(self, mint: str, pos: Position, to: str, price: float,
                    score: int | None, why: str) -> None:
        """Stamp a contract flip: position + ledger row + audit row."""
        frm = pos.contract or "normal"
        pos.contract = to
        label = to or "normal"
        mark = "🐋" if to == "whale" else "🐟"
        self.log(f"{mark} {pos.symbol} contract {frm} → {label} "
                 f"({why}, score {'?' if score is None else score}, "
                 f"arm {pos.whale_arm})")
        self.journal("whale_contract", mint=mint, symbol=pos.symbol,
                     frm=frm, to=label, why=why, price=price,
                     score=score, whale_arm=pos.whale_arm,
                     key=getattr(pos, "whale_key", ""))
        self.save()

    def _whale_eval(self, mint: str, pos: Position, tok: Token | None,
                    price: float) -> None:
        """Promotion / instant demotion, evaluated at every exit tick.

        Demotion nuance: price at/below entry with the ratchet ARMED is
        not a demotion — it is the ratchet's own close (the break-even
        floor), and the ladder fires it this same pass. Rug/route exits
        win regardless: they run in the ladder with full authority."""
        e = self.cfg.exits
        if not getattr(e, "whale_contract", False) or price <= 0:
            return
        bar = int(getattr(e, "whale_min_score", 4))
        score = self._mooner_full_now(tok)
        b_ok = (self._whale_b_now(mint, tok)
                if getattr(e, "whale_b_key", False) else None)
        if pos.contract == "whale":
            if (price <= pos.entry_price
                    and not self._whale_ratchet_armed(pos)):
                self._whale_flip(mint, pos, "", price, score, "price<=entry")
            elif getattr(pos, "whale_key", "") == "b":
                # B-demotion law: the door that opened is the door that
                # closes — a definite B fade demotes; unknown is not a
                # reading. (If the A score is lit, the next pass simply
                # re-promotes through key "a" — every flip is a ledger row.)
                if b_ok is False:
                    self._whale_flip(mint, pos, "", price, score, "b-fade")
            elif score is not None and score < bar:
                self._whale_flip(mint, pos, "", price, score, "score-drop")
            return
        a_ok = score is not None and score >= bar
        if price <= pos.entry_price or not (a_ok or b_ok):
            return
        key = "a" if a_ok else "b"      # A is the incumbent: it names the
        pos.whale_key = key             # key whenever both doors are lit
        # the QUALIFYING moment: the arm is dealt once, deterministically;
        # re-qualification after a demotion re-promotes but never re-deals
        if not pos.whale_arm:
            pos.whale_arm = whale_arm_for(mint)
            pos.whale_score = int(score or 0)
            pos.whale_at = time.time()
            self.journal("whale_qualify", mint=mint, symbol=pos.symbol,
                         whale_arm=pos.whale_arm, score=score, price=price,
                         entry_price=pos.entry_price, key=key)
        if pos.whale_arm == "w":
            self._whale_flip(mint, pos, "whale", price, score, "promotion")
        # arm "c" stays NORMAL despite qualifying — that is the control

    def _whale_leader_frac(self, mint: str, pos: Position,
                           price: float | None) -> float:
        """Whale rule (a): leader-exit/leader-sold take HALF of a whale
        position — a scalper leader's exit is one opinion on a promoted
        runner, not a command. 💎-handed leaders keep full authority (their
        patience is the graded article — the hands grade finally has its
        job). At/below entry the contract demotes first (instant-demotion
        law) and the trigger closes full as normal. Rug-class and
        route-stop closes never pass through here — always full."""
        if pos.contract != "whale":
            return 1.0
        if (pos.leader_hands or "") == "diamond":
            return 1.0
        if (price is not None and price <= pos.entry_price
                and not self._whale_ratchet_armed(pos)):
            self._whale_flip(mint, pos, "", price, None, "price<=entry")
            return 1.0
        return 0.5

    async def _retry_pending_exit(self, mint: str, pos: Position,
                                  sol_price: float, now: float) -> bool:
        """Re-offer one deferred PAPER exit that is due. True if it booked.

        A pending exit blocks every other close on the position, so a retry
        that never runs freezes it forever. This used to live inside
        `_exit_ladder`, which a position with no price never reaches — one
        live position sat 10.5h on a stop-loss with 626 `reaper_deferred`
        rows behind it. The sweep now calls this on the price-less path too.

        It re-offers the ORIGINAL decision's own trigger price and never
        invents one: the exit is re-priced from a fresh Jupiter quote inside
        `close`, so nothing here can book a mark we did not observe.
        """
        pending = (pos.evidence.get("paper_exit_pending")
                   if isinstance(pos.evidence, dict) else None)
        if not isinstance(pending, dict):
            return False
        try:
            due = float(pending.get("retry_at") or 0.0)
        except (TypeError, ValueError, OverflowError):
            return False
        if now < due:
            return False
        return await self.close(
            mint, float(pending.get("trigger_price") or 0.0),
            str(pending.get("reason") or "paper-exit-retry"),
            sol_price, float(pending.get("fraction") or 1.0),
            force=(str(pending.get("reason") or "") in RUG_EXIT_REASONS),
            price_src=str(pending.get("trigger_src") or ""),
            _pending_retry=True)

    async def _exit_ladder(self, mint: str, pos: Position, tok: Token | None,
                           price: float, sol_price: float, now: float,
                           allow_route_fetch: bool = True):
        """One position through the full exit decision — shared by the scan
        sweep (45s) and the tick feed (~2s on pool activity)."""
        if await self._retry_pending_exit(mint, pos, sol_price, now):
            return
        e = self.cfg.exits
        record_path(pos, now, price)
        cond = veto = feats = mcap = None
        if tok is not None:
            cond, veto = monster_conditions(pos, tok,
                                            self._wave_verdict(pos.symbol, now))
            # mark-time blow-off tells for the ghost's moonshot ladder
            # (winner study 2026-07-11): m5 volume, m5 buy ratio, trend
            feats = (tok.vol_m5, tok.buy_ratio_m5, tok.trend)
            # last-seen mcap rides along so a diamond bag can record its
            # mcap-at-vaulting (ghost.diamond_bag, vault.py floor reference)
            mcap = tok.market_cap_usd or tok.fdv
        self.ghost.on_price(mint, price, now, cond=cond, veto=veto,
                            feats=feats, mcap=mcap)
        pos.peak_price = max(pos.peak_price, price)
        # two-contract exit system: promotion / instant demotion decided
        # BEFORE any exit rule below reads the contract. The route stop and
        # every rug-class exit keep full authority in both contracts.
        self._note_holders(mint, tok, now)      # feeds the B-key holder leg
        self._whale_eval(mint, pos, tok, price)
        # route health runs BEFORE the price ladder: the whole point is to
        # leave while the door is still open, and every rule below waits on
        # a print that arrives after the liquidity is gone. Self-rate-limited
        # and a no-op unless exits.route_stop is on.
        if await self._route_stop_check(
                mint, pos, price, sol_price, now,
                allow_route_fetch=allow_route_fetch):
            return
        pnl = pos.pnl_pct(price)
        held_min = (now - pos.opened) / 60
        # slow-copy positions live on a day-scale clock: wide trail, long
        # max-hold, and no momentum-fade (a red 5-minute tape is noise on a
        # 2-day thesis, distribution on a scalp). Stops, rug reflexes and
        # the conviction ladder keep full authority.
        is_slow = pos.reason.startswith("slow-copy")
        trail_pct = (float(getattr(e, "slow_trail_pct", 45)) if is_slow
                     else e.trail_pct)
        if (pos.contract == "whale" and pos.took_profit
                and getattr(pos, "took_early", False)):
            # whale rule (c): both rungs banked (+40% quarter, +100% half,
            # themselves UNCHANGED) — the remainder trails WIDE instead of
            # the book trail. Strength-conditioned patience only: the
            # blanket wide trails the studies killed (-$697/-$1,104) never
            # ran under a live score + above-entry condition. The blow-off
            # tightener below keeps its authority (a frenzy top is a
            # reading, not a rung).
            trail_pct = float(getattr(e, "whale_trail_pct", 55))
        if getattr(pos, "blowoff_fired", False):
            # after a blow-off bank the top is in evidence — the remainder
            # trails tight (ghost keep 0.75), never wider than the lane trail
            trail_pct = min(trail_pct,
                            float(getattr(e, "blowoff_trail_pct", 25)))
        # max-hold CLOCK: 0 / None / absent => NO time limit (never exit on
        # the clock — a position leaves only on evidence). Any positive value
        # keeps the timer. slow lane is expressed in hours. The `_raw_hold and`
        # guard is load-bearing: without it, 0 would fall through to
        # `held_min >= 0` below and instantly close every position.
        _raw_hold = (getattr(e, "slow_max_hold_h", 72) if is_slow
                     else e.max_hold_min)
        max_hold_min = ((float(_raw_hold) * 60 if is_slow else float(_raw_hold))
                        if _raw_hold else 0.0)
        # revival-lane stop, GRADUATED 2026-08-12 from the re-look exit A/B
        # (armed 2026-08-04, verdict read 2026-08-11 READABLE-WITH-CAVEATS):
        # revival coins (re-look AND second-look — exactly the entries the
        # A/B stamped) shake out violently before running. Arm A died at
        # the tight book stop (40 stop-outs, -$51.67); arm B netted +$4.30
        # with its wide-stop leg the winner (B-A ~ +$43). The -40 stop is
        # now the LANE's stop — arm stamp or not — and ONLY the stop
        # differs from the book (profit rungs, trail, break-even,
        # conviction, fade and every rug reflex keep full authority). Arm
        # B's 4h time-box died with the experiment (6 fires, all
        # second-look, net -$0.85): revival positions leave on evidence,
        # like every other lane.
        stop_pct = e.stop_loss_pct
        if pos.reason.startswith(("re-look", "second-look")):
            stop_pct = -abs(float(getattr(e, "relook_stop_pct", 40)))
        if not pos.be_armed and pnl >= self.cfg.copy.breakeven_at_pct:
            pos.be_armed = True
            self.log(f"🛡 {pos.symbol} +{pnl:.0f}% — stop moved to break-even")

        v = (self.conviction.evaluate(pos, tok, price, now)
             if getattr(self.cfg.exits, "conviction", True) else None)
        if v is not None:
            self.conv_scores[mint] = v.score
            if v.action != "hold":
                self.log(f"🛰 {pos.symbol} conviction {v.score:.0f} — {v.why}")

        soft_rug = self.soft_rug_reasons(tok)
        hard_rug = self.hard_rug_reasons(tok)
        if self._mark_position_risk(pos, hard_rug + soft_rug):
            self.audit.write(
                "trade", "rug-risk-mark",
                mint=mint,
                symbol=pos.symbol,
                decision="mark",
                reason="rug-risk",
                evidence={"risk_flags": pos.risk_flags,
                          "hard": hard_rug,
                          "soft": soft_rug,
                          "token": token_snapshot(tok)},
            )
            self.save()

        if getattr(pos, "hold", False):
            # operator HOLD (h key / run.py hold): every judgment exit
            # stands down — stop, take-profits, trail, break-even,
            # conviction, max-hold, momentum-fade. Only the rug reflexes
            # stay armed here; the dead-token reaper and manual sells keep
            # working through their own paths.
            if hard_rug:
                self.audit.write(
                    "trade", "rug-risk-exit",
                    mint=mint,
                    symbol=pos.symbol,
                    decision="close",
                    reason="rug-risk",
                    evidence={"risk_flags": pos.risk_flags,
                              "hard": hard_rug, "hold": True,
                              "token": token_snapshot(tok)},
                )
                await self.close(mint, price, "rug-risk", sol_price)
            elif (v is not None and v.action == "rug-exit") or (
                    tok is not None and pos.entry_liq and tok.liquidity_usd
                    and tok.liquidity_usd / pos.entry_liq < LIQ_RUG_RATIO):
                await self.close(mint, price, "liquidity-rug", sol_price)
            return

        if hard_rug:
            self.audit.write(
                "trade", "rug-risk-exit",
                mint=mint,
                symbol=pos.symbol,
                decision="close",
                reason="rug-risk",
                evidence={"risk_flags": pos.risk_flags,
                          "hard": hard_rug,
                          "token": token_snapshot(tok)},
            )
            await self.close(mint, price, "rug-risk", sol_price)
        elif pnl <= stop_pct:
            await self.close(mint, price, "stop-loss", sol_price)
        elif (v is not None and v.action == "rug-exit") or (
                # the pool-drain reflex is a SAFETY exit — it must fire even
                # with exits.conviction disabled. Unknown liquidity (absent
                # tok / no reading) never triggers, same rule as conviction.
                tok is not None and pos.entry_liq and tok.liquidity_usd
                and tok.liquidity_usd / pos.entry_liq < LIQ_RUG_RATIO):
            await self.close(mint, price, "liquidity-rug", sol_price)
        elif self._whale_ratchet_armed(pos) and pnl <= 0:
            # whale rule (b): the position has seen 2x — the stop floor is
            # our entry, replacing the book stop. It books as what it
            # literally is: a break-even stop. Rug/route exits above and
            # the -20 stop (which can only fire first on a gap print, an
            # even earlier close) keep priority.
            await self.close(mint, price, "break-even-stop", sol_price)
        elif (getattr(e, "blowoff_bank", False) and not is_slow
              and not pos.blowoff_fired and not pos.took_profit
              and pnl >= float(getattr(e, "blowoff_min_pnl_pct", 40))
              and self._blowoff_reading(tok, now)):
            # sell INTO the frenzy (promoted from the ghost 2026-07-14): the
            # book banks at fixed heights and trails after the peak — nothing
            # sold AT the top until now. Slow-copy is excluded by lane
            # doctrine: a 5-minute tape reading never judges a 2-day thesis.
            if await self.close(mint, price, "blow-off-bank",
                                sol_price, 0.5):
                if mint in self.positions:
                    p = self.positions[mint]
                    p.blowoff_fired = True
                    p.took_profit = True     # arms the (tight) trail and
                    self.save()              # retires the fixed TP rungs
        elif not pos.took_profit and pnl >= e.take_profit_pct:
            if await self.close(mint, price, "take-profit-half",
                                sol_price, 0.5):
                pos.took_profit = True           # only after a booked fill
                self.save()
        elif (not pos.took_early and not pos.took_profit
              and getattr(e, "early_tp_pct", 0)
              and pnl >= e.early_tp_pct):
            # mid-size winners were banking NOTHING (capture-of-peak 0.15):
            # most peaks never reach the +100% half, so a quarter comes off
            # earlier — mechanical profit-taking is the family that earns
            if await self.close(mint, price, "take-profit-quarter",
                                sol_price, float(getattr(e, "early_tp_frac",
                                                         0.25))):
                if mint in self.positions:
                    self.positions[mint].took_early = True
                    self.save()
        elif (pos.took_profit
              and price <= pos.peak_price * (1 - trail_pct / 100)):
            await self.close(mint, price, "trailing-stop", sol_price)
        elif pos.be_armed and not pos.took_profit and pnl <= 2:
            await self.close(mint, price, "break-even-stop", sol_price)
        elif v is not None and v.action == "exit":
            await self.close(mint, price, "conviction-collapse", sol_price)
        elif (v is not None and v.action == "half"
              and (pnl > 0 or not getattr(e, "fade_in_profit_only", True))):
            # fading conviction may take profit, never lock in a noise loss —
            # red positions belong to the hard defenses (stop/rug/dev-sold/
            # momentum-fade), which keep full authority below
            if await self.close(mint, price, "conviction-fade",
                                sol_price, 0.5):
                if mint in self.positions:
                    self.positions[mint].conv_half = True
                    self.save()
        elif (v is not None and v.action == "trim"
              and (pnl > 0 or not getattr(e, "fade_in_profit_only", True))):
            if await self.close(mint, price, "conviction-trim",
                                sol_price, 0.25):
                if mint in self.positions:
                    self.positions[mint].conv_trim = True
                    self.save()
        elif max_hold_min and held_min >= max_hold_min:
            # `max_hold_min` truthy: a 0/None clock (max_hold_min disabled) can
            # never reach here, so it never exits on time.
            if self._leader_keep_active(pos):
                # borrowed patience: a 💎 leader still holds, so the CLOCK
                # stands down (every judgment exit above already ran). Log +
                # audit the suppressed exit once; then keep silently.
                if not pos.leader_kept:
                    pos.leader_kept = True
                    self.log(f"⏳ {pos.symbol} max-hold suppressed — "
                             f"diamond leader still in")
                    self.audit.write(
                        "strategy", "leader-keep",
                        mint=mint,
                        symbol=pos.symbol,
                        decision="hold",
                        reason="diamond-leader-holds",
                        evidence={"would_exit_price": price,
                                  "held_min": round(held_min),
                                  "pnl_pct": round(pnl, 1),
                                  "leader": pos.leader,
                                  "ldr_bought": pos.ldr_bought,
                                  "ldr_sold": pos.ldr_sold},
                    )
                    self.save()
            else:
                await self.close(mint, price, "max-hold", sol_price)
        elif (e.momentum_fade_exit and not is_slow and tok and pnl < 0
              and not self._fade_exempt(pos)
              # entry grace: the sim haircut makes pnl<0 at t=0, so a
              # sell-heavy tape closed positions ONE SECOND after open —
              # two haircuts paid for zero information (Cupsey 2026-07-12)
              and held_min >= float(getattr(e, "momentum_fade_grace_min", 3))
              # the fade is a LAUNCH-coin distribution cutter: on a
              # months-old coin, normal chop reads as "momentum died"
              # (TripleT, $18M mcap, faded out 17x on 2026-07-14). Old
              # coins keep the trail/stops/TP/safety exits untouched.
              and self._fade_age_ok(tok)
              and tok.sells_m5 > tok.buys_m5 * 1.5
              and tok.buys_m5 + tok.sells_m5 >= 10):
            await self.close(mint, price, "momentum-fade", sol_price)
        else:
            # STALLED MARKET — the last rung, so every rule above keeps the
            # priority it already had. The coin has not traded for
            # exits.stall_exit_h: no exit rule above can ever fire, because
            # each one reads a price that cannot move. See STALL_EXIT_H.
            #
            # This deliberately does NOT defer to leader-keep. Leader-keep
            # borrows patience from a 💎 leader who is observably still in,
            # and suppresses the CLOCK on that basis. Here there is no tape to
            # observe: nobody has traded this pool in half a day, so "the
            # leader still holds" is not evidence of conviction — it is the
            # only thing anyone in the pool can do. Operator HOLD still wins
            # (it returned above), and so does every rug reflex.
            stalled, stall_h, samples = self._market_stalled(pos, now)
            if stalled:
                self.log(f"🧊 {pos.symbol} market stalled — no trade in "
                         f"{stall_h:.1f}h, releasing the seat")
                self.audit.write(
                    "trade", "market-stalled",
                    mint=mint,
                    symbol=pos.symbol,
                    decision="close",
                    reason="no-trade-window",
                    evidence={"stall_h": round(stall_h, 2),
                              "samples": samples,
                              "price": price,
                              "pnl_pct": round(pnl, 1),
                              "held_min": round(held_min),
                              "lane": pos.reason.split(":", 1)[0]},
                )
                await self.close(mint, price, "market-stalled", sol_price)

    def _market_stall(self, pos: Position, now: float) -> tuple[float, int]:
        """(proven no-trade seconds, observations backing it) for one position.

        Walks back through the position's own recorded price path while the
        price is unchanged. Two samples at the identical price bracket a span
        in which the pool's reserves did not move, i.e. nobody traded; the
        walk stops at the first different price, and also at any observation
        gap wider than `exits.stall_exit_max_gap_h`, because across a gap that
        wide the silence may be our blindness rather than the market's.

        Returns (0.0, n) whenever nothing is proven — an empty path, a single
        sample, or a price of zero (which is an absence, not an observation).
        """
        path = getattr(pos, "path", None) or []
        if len(path) < 2:
            return 0.0, len(path)
        last_px = path[-1][1]
        if not last_px:
            return 0.0, 0
        try:
            max_gap = float(getattr(self.cfg.exits, "stall_exit_max_gap_h",
                                    STALL_EXIT_MAX_GAP_H)) * 3600.0
        except (TypeError, ValueError):
            max_gap = STALL_EXIT_MAX_GAP_H * 3600.0
        if now - path[-1][0] > max_gap:
            # The NEWEST sample is already older than one observation gap, so
            # the most recent stretch of this "no-trade window" is time we
            # simply were not watching. The walk below only rejects gaps
            # BETWEEN samples; without this, a position whose feed died would
            # have its own dark period credited to it as proven market
            # silence. Live callers price immediately before asking, so this
            # costs them nothing.
            return 0.0, 0
        i = len(path) - 1
        while i > 0:
            prev_t, prev_px = path[i - 1]
            if prev_px != last_px or path[i][0] - prev_t > max_gap:
                break
            i -= 1
        samples = len(path) - i
        if samples < 2:
            return 0.0, samples
        return max(0.0, now - path[i][0]), samples

    def _market_stalled(self, pos: Position,
                        now: float) -> tuple[bool, float, int]:
        """Has this coin's market demonstrably stopped? (verdict, hours, n)"""
        e = self.cfg.exits
        try:
            need_h = float(getattr(e, "stall_exit_h", STALL_EXIT_H))
            need_n = int(getattr(e, "stall_exit_min_samples",
                                 STALL_EXIT_MIN_SAMPLES))
        except (TypeError, ValueError):
            need_h, need_n = STALL_EXIT_H, STALL_EXIT_MIN_SAMPLES
        stall_s, samples = self._market_stall(pos, now)
        stall_h = stall_s / 3600.0
        if need_h <= 0:
            return False, stall_h, samples
        return (stall_h >= need_h and samples >= need_n), stall_h, samples

    def _fresh_feed_exit_price(self, pos: Position, tok: Token | None,
                               now: float) -> float:
        if not tok:
            return 0.0
        try:
            price = float(tok.price_usd)
            age = now - float(getattr(tok, "seen_at", 0.0))
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if (not math.isfinite(price) or price <= 0
                or not math.isfinite(age) or age < 0 or age >= 120):
            return 0.0
        if pos.entry_price:
            ratio = max(price / pos.entry_price, pos.entry_price / price)
            if ratio > MAX_UNVALIDATED_EXIT_PRICE_RATIO:
                self.audit.write(
                    "trade", "exit_price_rejected",
                    mint=pos.mint,
                    decision="reject",
                    reason="unvalidated-feed-spike",
                    evidence={
                        "feed": price,
                        "entry": pos.entry_price,
                        "ratio": round(ratio, 2),
                        "max_ratio": MAX_UNVALIDATED_EXIT_PRICE_RATIO,
                        "token": token_snapshot(tok),
                    },
                )
                return 0.0
        return price

    async def _probe_exit_route(self, mint: str, qty: float, decimals: int,
                                sol_price: float) -> tuple[str, float]:
        """Descending-fraction exit probe with TYPED transport failure — the
        single primitive behind the route stop, the reaper, and the bag reaper.

        Walks BAG_PROBE_FRACS from the whole stack down and takes the first
        size that routes: the largest fill the pool will actually give, which
        is also the most honest price. Returns:

          ("alive", $/token)  Jupiter routed a sell at some size
          ("dead", 0.0)       Jupiter ANSWERED no-route at every attempted size
                              AND the SOL/USDC control confirms Jupiter is up
          ("unknown", 0.0)    a transport / server / 429 / client failure hit a
                              size we could not clear, or the control itself
                              failed: NEVER book a total loss on our blindness

        This is the fix for the 2026-08-06 LARP write-off. A target 5xx used to
        collapse to the same `None` a genuine no-route returns; the live
        SOL/USDC control (the most liquid pair on Jupiter) answered, so a
        transient server error was booked as a dead route at $0. `jup_quote`
        now reports WHY it returned nothing (`outcome["kind"]`), so only a real
        `no_route`/`ok` answer can zero a position; any failure defers.

        WHY THE LADDER (measured 2026-08-05 on 26 dark bags, back-ported here
        from the bag path): a single whole-stack quote cannot tell "no route"
        from "not this much" — full stack alone calls a thin-but-live coin dead
        whenever the pool cannot eat the whole bag. 23/26 answered at full size,
        3 at no size at all, 1.35 quotes each on average, so the extra rungs are
        spent ONLY on the coins that fail at full size."""
        if sol_price <= 0:
            return "unknown", 0.0        # can't value anything: defer
        if qty <= 0:
            return "dead", 0.0           # nothing to sell (dust / vanished)
        saw_failure = False
        for frac in BAG_PROBE_FRACS:
            slice_qty = qty * frac
            raw = int(slice_qty * 10 ** decimals)
            if raw <= 0:
                continue
            oc: dict = {}
            admitted, quote = await self._admit(
                S.jup_quote(mint, SOL_MINT, raw,
                            self.cfg.copy.slippage_bps, outcome=oc))
            if not admitted:
                # maintenance admission timed out behind the shared
                # scheduler queue: the probe defers whole ("unknown"),
                # never books no-route, and the epoch proceeds
                return "unknown", 0.0
            out = float((quote or {}).get("outAmount") or 0) / 1e9
            if out > 0 and slice_qty > 0:
                return "alive", out * sol_price / slice_qty
            # Only Jupiter's documented 4xx no-route codes prove this rung has
            # no route. A 200 without a positive outAmount violates the quote
            # schema; it is blindness, just like a 5xx, timeout, 429 or client
            # error, and must never become a dead-token verdict.
            if oc.get("kind") != "no_route":
                saw_failure = True
        if saw_failure:
            return "unknown", 0.0
        # every attempted size got a clean no-route. Confirm Jupiter itself is
        # up before booking a total loss (a whole-market outage is not a dead
        # coin) — the reaper's original control probe, kept where it is correct.
        admitted, control = await self._admit(
            S.jup_quote(SOL_MINT, USDC_MINT, 10 ** 9))
        if not admitted or not (control or {}).get("outAmount"):
            return "unknown", 0.0
        return "dead", 0.0

    def _observe_existing_price(self, mint: str, price: float,
                                observed_at: float, *, instrument: str,
                                roles=(), context: str = "",
                                amount_raw: int | None = None) -> None:
        observer = self.price_observer
        if observer is None:
            return
        try:
            observer(mint=mint, price=price, observed_at=observed_at,
                     instrument=instrument, roles=roles, context=context,
                     amount_raw=amount_raw)
        except Exception:
            pass                        # research storage never affects exits

    async def _route_retention(self, pos: Position, price: float,
                               sol_price: float,
                               allow_fetch: bool = True) -> tuple[str, float]:
        """What fraction of the PRINTED mark the real exit route still returns.

        Quotes the exit out to SOL (whole stack, then a descending ladder if
        the whole stack will not route) and compares the realizable price
        against the feed print. Liquidity dies before price prints, so this
        sees the door shrinking while the tape still looks fine — the 31%
        of stop-outs already past -35% by the time price confirmed.

        ("quoted", pct)  — Jupiter answered; pct 0 means no route at ANY size
        ("unknown", 0.0) — Jupiter unreachable/failed: never judge on an outage
        """
        # snapshot the stack: tick, sweep and scan all run the exit ladder,
        # so a concurrent close can zero pos.qty while we await the quote
        # (live: ZeroDivisionError at the realizable division, 3 paths)
        qty = pos.qty
        if price <= 0 or sol_price <= 0 or qty <= 0:
            return "unknown", 0.0
        raw = int(qty * 10 ** pos.decimals)
        if raw <= 0:
            return "unknown", 0.0
        primed = self._primed_route_quotes.get(pos.mint)
        if primed and primed[0] == raw and time.time() - primed[2] <= 5.0:
            out_sol = float((primed[1] or {}).get("outAmount") or 0) / 1e9
            if out_sol > 0:
                return "quoted", 100.0 * (out_sol * sol_price / qty) / price
            # the primed WHOLE-STACK quote says zero. Only a live laddered
            # fetch can tell "gone" from "too big for the pool"; a mark-driven
            # check (no fetch) must not book on a whole-stack zero alone.
            if not allow_fetch:
                return "unknown", 0.0
        elif not allow_fetch:
            return "unknown", 0.0
        status, px = await self._probe_exit_route(
            pos.mint, qty, pos.decimals, sol_price)
        if status == "alive":
            return "quoted", 100.0 * px / price
        if status == "dead":
            return "quoted", 0.0
        return "unknown", 0.0

    def route_evidence(self, mint: str, now: float) -> dict:
        """Read existing route history without fetching or changing exits."""
        from .route_evidence import route_snapshot
        return route_snapshot(self, mint, now)

    def prime_route_quote(self, pos: Position, amount_raw: int,
                          quote: dict | None, sol_price: float,
                          observed_at: float) -> None:
        """Accept a fresh amount-specific quote from the rotation loop."""
        if self.positions.get(pos.mint) is not pos or amount_raw <= 0:
            return
        if not isinstance(quote, dict):
            return                            # transport failure stays unknown
        self._primed_route_quotes[pos.mint] = (
            amount_raw, quote, float(observed_at))
        out_sol = float(quote.get("outAmount") or 0.0) / 1e9
        if out_sol > 0 and sol_price > 0 and pos.qty > 0:
            route_price = out_sol * sol_price / pos.qty
            self._route_px[pos.mint] = (route_price, float(observed_at))
            self._observe_existing_price(
                pos.mint, route_price, float(observed_at),
                instrument="jupiter-route-position", roles=("position",),
                context="priority-scheduler", amount_raw=amount_raw)

    async def _route_stop_check(self, mint: str, pos: Position, price: float,
                                sol_price: float, now: float,
                                allow_route_fetch: bool = True) -> bool:
        """Route-health exit — fires when the exit door shrinks, before the
        price stop notices. Returns True when the position was closed.

        The price stop stays fully armed as the backstop; this only ever
        leaves EARLIER, never later.
        """
        e = self.cfg.exits
        if not getattr(e, "route_stop", False):
            return False
        # explicit 0 means "check every ladder call" — don't let `or 60`
        # silently resurrect the default on a deliberate zero
        interval = getattr(e, "route_check_interval_s", None)
        interval = 60.0 if interval is None else float(interval)
        if now - self.last_route_check.get(mint, 0.0) < interval:
            return False
        # dust is not worth a quote call (and its route is always thin)
        if price * pos.qty < float(getattr(e, "route_min_pos_usd", 5.0) or 0.0):
            return False
        if not allow_route_fetch:
            raw = int(pos.qty * 10 ** pos.decimals)
            primed = self._primed_route_quotes.get(mint)
            if (raw <= 0 or not primed or primed[0] != raw
                    or time.time() - primed[2] > 5.0):
                # Mark-driven checks share the position quote rotation. Do
                # not stamp a miss: the next mark retries after rotation has
                # supplied fresh, amount-specific route evidence.
                return False
        self.last_route_check[mint] = now
        status, retention = await self._route_retention(
            pos, price, sol_price, allow_fetch=allow_route_fetch)
        if self.positions.get(mint) is not pos or pos.qty <= 0:
            return False        # closed while we awaited the quote —
                                # nothing left to stop, log or strike
        if status == "unknown":
            self.audit.write("trade", "route_check_deferred", mint=mint,
                             decision="wait", reason="feed-outage")
            return False
        if retention > 0:
            # cache the realizable $/token so an event-driven close inside
            # the next 60s reuses this quote instead of fetching again
            self._route_px[mint] = (price * retention / 100.0, now)
        soft = float(getattr(e, "route_exit_retention_pct", 85.0))
        hard = float(getattr(e, "route_hard_retention_pct", 70.0))
        need = max(1, int(getattr(e, "route_confirm", 2) or 1))
        if retention >= soft:
            self.route_strikes.pop(mint, None)
            return False
        strikes = self.route_strikes.get(mint, 0) + 1
        self.route_strikes[mint] = strikes
        # a shallow degrade needs confirmation (one bad quote is noise); a
        # hard one does not — waiting is the exact latency we are buying out
        if retention > hard and strikes < need:
            self.audit.write("trade", "route_degraded", mint=mint,
                             decision="watch", reason="route-thin",
                             evidence={"retention_pct": round(retention, 1),
                                       "soft_pct": soft, "hard_pct": hard,
                                       "strikes": strikes, "need": need})
            return False
        self.log(f"🚪 route stop on {pos.symbol}: exit returns "
                 f"{retention:.0f}% of mark (floor {soft:.0f}%)")
        self.journal("route_stop", mint=mint, symbol=pos.symbol,
                     retention_pct=round(retention, 1), strikes=strikes)
        self.audit.write("trade", "route_stop", mint=mint, decision="exit",
                         reason="route-collapsed",
                         evidence={"retention_pct": round(retention, 1),
                                   "soft_pct": soft, "hard_pct": hard,
                                   "strikes": strikes, "price": price})
        self.route_strikes.pop(mint, None)
        # book at the price the ROUTE quoted, not the tape print — that
        # realizable number is the whole point of the check
        fill = price * retention / 100.0 if retention > 0 else 0.0
        return await self.close(mint, fill, "route-stop", sol_price,
                                force=True)

    async def _reaper_verdict(self, pos: Position,
                              sol_price: float) -> tuple[str, float]:
        """A dead-token verdict needs live evidence. Returns:
        ("alive", $/token or 0)  — Jupiter still quotes an exit at some size
        ("dead", 0)              — Jupiter answered no-route at every size:
                                   really dead (control confirms Jupiter is up)
        ("unknown", 0)           — Jupiter unreachable/failed: feed outage,
                                   never book a fake -100% on one of those.

        Now uses the descending-fraction probe (back-ported from the bag
        reaper): a coin the pool can still sell at a SMALLER size is NOT dead,
        and a transient server error no longer masquerades as a dead route."""
        raw = int(pos.qty * 10 ** pos.decimals)
        if raw <= 0:
            return "dead", 0.0
        return await self._probe_exit_route(
            pos.mint, pos.qty, pos.decimals, sol_price)

    async def tick(self, mint: str, price: float, tok: Token | None,
                   sol_price: float, *, allow_route_fetch: bool = True,
                   mark: dict | None = None):
        """Tick-path exit check: fired by on-chain pool activity within
        seconds, instead of waiting for the next scan.

        ``mark`` (part 6a) is the provenance of the price — source,
        receipt time, age, anchor — kept beside the position while the
        ladder runs so a close it fires names the source. Absent, the
        price is the Jupiter mark the 1 Hz cycle or the pool tick fetched."""
        pos = self.positions.get(mint)
        if not pos or not price:
            return
        now = time.time()
        self.last_price_at[mint] = now
        fired = dict(mark) if isinstance(mark, dict) else {"source": "jupiter"}
        fired.setdefault("source", "jupiter")
        fired.setdefault("value", price)
        self._mark_fired[mint] = fired
        try:
            await self._exit_ladder(
                mint, pos, tok, price, sol_price, now,
                allow_route_fetch=allow_route_fetch)
        finally:
            self._mark_fired.pop(mint, None)

    def _mark_fired_fields(self, mint: str) -> dict:
        """Ledger fields naming the mark that fired this close (part 6a):
        empty outside a tick, so every other close row is byte-identical."""
        fired = self._mark_fired.get(mint)
        if not fired:
            return {}
        out = {"mark_src": str(fired.get("source") or "jupiter")}
        age = fired.get("age_s")
        if isinstance(age, (int, float)) and not isinstance(age, bool):
            out["mark_age_s"] = round(float(age), 3)
        return out

    def _note_exit_mark(self, mint: str, why: str, fraction: float,
                        price_src: str) -> None:
        """The audit row that says which source produced the mark that
        fired an exit, and the taps' day counter (part 6a)."""
        fired = self._mark_fired.get(mint)
        if not fired:
            return
        source = str(fired.get("source") or "jupiter")
        from .fomo_taps import family
        stats = self.taps_stats
        mode = str(fired.get("mode") or (
            (getattr(stats, "modes", None) or {}).get("marks") or "shadow"))
        self.audit.write(
            "trade", "exit-mark", mint=mint, decision="close",
            reason=family(source),
            evidence={"mark": {k: v for k, v in fired.items() if k != "mode"},
                      "mode": mode, "why": why, "fraction": fraction,
                      "price_src": price_src})
        if stats is not None:
            try:
                stats.note_exit(mode, family(source))
            except Exception:
                pass

    async def _bag_route_price(self, b: dict,
                               sol_price: float) -> tuple[str, float]:
        """Price ONE bag off the routing layer. Returns:

        ("alive", $/token)  — Jupiter routes a sell, here is the price
        ("dead", 0)         — Jupiter reachable, no route at any size
        ("unknown", 0)      — Jupiter itself unreachable: never a verdict

        WHY A LADDER (measured 2026-08-05, not assumed): a single quote at
        one size cannot tell "no route" from "not this much". Full stack
        alone calls a live coin dead whenever the pool is too thin to eat
        the whole bag; one small slice alone goes to DUST on a collapsed
        coin and quotes zero for the same wrong reason. So the probe walks
        DOWN from the full stack and takes the first size that answers —
        the largest fill the pool will actually give, which is also the
        most honest price. On the 26 dark bags: 23 answered at full size,
        3 answered at no size at all, 1.35 quotes each on average.

        The rungs are FRACTIONS of the stack, never a notional derived
        from `last_px` — on exactly these bags `last_px` was the stale
        number under investigation, and sizing the probe by it turned a
        99%-collapsed coin's slice into dust and mislabelled 20 live
        coins `no-route`. The probe must not lean on the figure it exists
        to replace.

        Delegates to `_probe_exit_route`, the shared primitive the position
        route stop and the dead-token reaper now use too, so a transient
        Jupiter failure defers everywhere instead of zeroing a live coin."""
        decimals = await self._bag_decimals(b, persist=False,
                                            allow_rpc=False)
        if decimals is None:
            return "unknown", 0.0
        return await self._probe_exit_route(
            b["mint"], float(b.get("qty") or 0.0), decimals, sol_price)

    async def _fill_bag_prices(self, prices: dict, sol_price: float,
                               deadline_s: float | None = None) -> dict:
        """Every bag the feeds missed gets a ROUTE price attempt.

        Jupiter's `/price/v3` only carries tokens it indexes, and it drops
        low-liquidity memecoins — measured 2026-08-05 on the live book, it
        returned NOTHING for all 26 bags whose marks had gone dark, while
        `jup_quote` routed a sell for every one of them. Price-API silence
        was being read as "the coin is gone", which is how a live bag ends
        up booked at ZERO. So the sweep no longer trusts silence: it asks
        the router, which is the layer that actually knows.

        Rationed, because quotes are per-mint where prices are batched: a
        bag is re-probed at most every `bag_probe_interval_min`, and at most
        `bag_probe_max_per_scan` bags are probed per cycle, oldest-probe
        first so no bag can starve. Returns a NEW dict — the caller's
        `prices` is never mutated (other lanes read it)."""
        bags = getattr(self, "micro_bags", None) or {}
        self._probe_due_remaining = 0
        self._bag_probe_served_n = 0
        self._bag_probe_deferred_n = 0
        # the least-recently-probed map is GC'd with the bag book: a
        # closed bag leaves it here, so it never accretes over a run
        for m in list(self._bag_probe_served):
            if m not in bags:
                self._bag_probe_served.pop(m, None)
        if not bags:
            return prices
        e = self.cfg.exits
        try:
            every = float(getattr(e, "bag_probe_interval_min", 10)) * 60.0
        except (TypeError, ValueError):
            every = 600.0
        try:
            budget = int(getattr(e, "bag_probe_max_per_scan", 25))
        except (TypeError, ValueError):
            budget = 25
        now = time.time()
        due = [m for m, b in bags.items()
               if not prices.get(m)
               and now - float(b.get("probe_t") or 0.0) >= every]
        if not due or budget <= 0:
            self._probe_due_remaining = len(due) if budget <= 0 else 0
            return prices
        due.sort(key=lambda m: float(bags[m].get("probe_t") or 0.0))
        wall_budget_s = self._bag_probe_budget()
        if wall_budget_s > 0:
            # least-recently-probed order (2026-09-01: the probe phase
            # ate p50 81.6s of the epoch and starved the exit sweep):
            # never-attempted and longest-waiting bags go first, so a
            # bag deferred by the wall-clock budget below rises to the
            # front next epoch instead of never being reached. Stable
            # sort over the probe_t order above, so ties keep today's
            # oldest-probe-first cut. Off (0): the map is not consulted
            # and the list is byte-identical to today's.
            due.sort(key=lambda m: self._bag_probe_served.get(m, 0.0))
        out = dict(prices)
        probed = alive = no_route = served = 0
        deferred = False
        wall_deferred = 0
        probe_list = due[:budget]
        probe_start = time.monotonic()
        for i, mint in enumerate(probe_list):
            if deadline_s is not None and time.time() >= deadline_s:
                # soft budget spent (1A graceful epochs): the current
                # item finished, the rest carries to the next epoch as
                # an honest remainder — an epoch always ENDS
                deferred = True
                wall_deferred = len(probe_list) - i
                break
            if (wall_budget_s > 0
                    and time.monotonic() - probe_start >= wall_budget_s):
                # probe wall-clock budget: the deferred rest keeps its
                # last price, verdict, probe stamp and dead clock
                # exactly as they were (a deferral is OUR blindness and
                # never a verdict), and goes first next epoch
                deferred = True
                wall_deferred = len(probe_list) - i
                break
            served += 1
            b = bags.get(mint)
            if b is None:                 # closed mid-loop by another lane
                continue
            self._note_phase(label=f"jup-quote:{mint[:8]}")
            try:
                try:
                    verdict, px = await self._bag_route_price(
                        b, sol_price)
                except Exception:
                    continue              # a probe must never break the sweep
                probed += 1
                self._commit_bag_route_verdict(b, verdict, px)
            finally:
                # attempted is served — admitted, admission-skipped
                # (the probe returns "unknown") or raised: the front
                # spot must rotate rather than re-eat every budget
                self._bag_probe_served[mint] = time.monotonic()
            if verdict == "alive" and px > 0:
                alive += 1
                out[mint] = px
            elif verdict == "dead":
                no_route += 1
        self._probe_due_remaining = max(0, len(due) - served)
        self._bag_probe_served_n = served
        self._bag_probe_deferred_n = wall_deferred
        if probed:
            self.audit.write(
                "runtime", "bag-price-probe", decision="probe",
                reason="feeds-missed-bags",
                evidence={"bags": len(bags), "due": len(due),
                          "probed": probed, "alive": alive,
                          "no_route": no_route, "budget": budget,
                          "soft_deferred": deferred,
                          "remaining": self._probe_due_remaining,
                          # knob-gated so the flag-off row keeps its shape
                          **({"budget_s": wall_budget_s,
                              "served": served,
                              "budget_deferred": wall_deferred}
                             if wall_budget_s > 0 else {})})
        return out

    async def _sweep_micro_bags(self, prices: dict, sol_price: float):
        """Trail the kept remainders: sell a bag when it falls
        micro_bag_trail_pct off its post-keep peak; a bag whose SELL ROUTE
        has been verifiably gone for 24h books at ZERO (never rides blind,
        never books a rugged coin at its stale pre-rug print).

        The dead clock keys on a VERIFIED no-route, never on an absent
        price. Those are different facts and conflating them cost real
        money: `/price/v3` simply does not index most micro-caps, so
        "we have no price" was firing the -100% rule on coins that still
        routed a sell. `_fill_bag_prices` asks the router before this runs;
        only a bag the router itself refuses starts the clock, and a
        Jupiter outage ("unknown") clears it rather than advancing it."""
        now = time.time()
        for mint in list(self.micro_bags):
            await self._mark_bag(mint, prices.get(mint) or 0.0, now,
                                 sol_price)

    def _bag_rules(self) -> tuple[float, float]:
        """(trail fraction, dead-clock seconds) — read once so
        the sweep and the pool-tick path judge on identical numbers."""
        e = self.cfg.exits
        trail = float(getattr(e, "micro_bag_trail_pct", 40)) / 100.0
        try:
            dead_s = float(getattr(e, "bag_dead_after_h", 24)) * 3600.0
        except (TypeError, ValueError):
            dead_s = 24 * 3600.0
        return trail, dead_s

    async def _mark_bag(self, mint: str, px: float, now: float,
                        sol_price: float) -> bool:
        """Mark ONE bag on ONE price and run its trail / dead rule.

        This is the single copy of the bag verdict. The periodic sweep loops
        it over every bag; the pool-tick fast path (`bag_tick`) calls it with
        a seconds-old price the moment the coin trades. One body, so the two
        cadences can never drift into two different exit rules — the whole
        point of the fast feed is a trail that fires on the FRESH price in
        the same pass, not a second opinion about when to sell.

        Returns True if the bag closed on this mark."""
        b = self.micro_bags.get(mint)
        if b is None:
            return False
        pending = b.get("paper_exit_pending")
        if isinstance(pending, dict):
            if now >= float(pending.get("retry_at") or 0.0):
                retried = await self.close_micro_bag_fraction(
                    mint, float(pending.get("trigger_price") or px or 0.0),
                    str(pending.get("reason") or "bag-exit-retry"),
                    float(pending.get("fraction") or 1.0),
                    sol_price=sol_price, _pending_retry=True)
                if retried:
                    return True
        trail, dead_s = self._bag_rules()
        px = float(px or 0.0)
        if px > 0:
            b["peak"] = max(b["peak"], px)
            b["last_px"], b["last_px_t"] = px, now
            b["route"] = "alive"
            b.pop("no_route_since", None)
            if px <= b["peak"] * (1 - trail):
                return await self._close_micro_bag(
                    mint, px, "micro-bag-trail", sol_price)
        elif (b.get("route") == "dead"
              and b.get("no_route_since")
              and now - float(b["no_route_since"]) > dead_s
              # the verdict must also be FRESH: a stale "dead" stamp from
              # before a long outage may never be the thing that zeroes a
              # bag on its own
              and now - float(b.get("probe_t") or 0.0) <= BAG_VERDICT_TTL_S):
            # 24h of VERIFIED no route = the exit is gone — book at ZERO
            # (reaper semantics), never at the last print: a bag whose
            # coin rugged must not book its stale pre-rug price
            return await self._close_micro_bag(
                mint, 0.0, "micro-bag-dead", sol_price)
        return False

    async def bag_tick(self, mint: str, price: float,
                       sol_price: float) -> bool:
        """Fast-path bag mark, fired by on-chain pool activity within seconds
        — the bag half of `tick()`.

        A bag is the position's own money with the position's exit rule still
        running on it, but until 2026-08-05 it was the only held size priced
        by sweep alone: the 45s scan when Jupiter's batch API indexed the
        coin, the 10-minute route probe when it did not. A 40%-off-peak trail
        on a 10-minute price is not a trail. Bags above
        `exits.bag_fast_feed_min_usd` now ride the same pool subscription the
        positions ride, and this is where that tick lands.

        Returns True if the bag closed on this tick."""
        if mint not in self.micro_bags:
            return False
        return await self._mark_bag(mint, price, time.time(), sol_price)

    def _record_route_verdict(self, b: dict, verdict: str, px: float) -> None:
        """File one router verdict on a bag (probe stamp, route, dead clock).

        Shared by the rationed sweep probe and the fast-path probe so the
        no-route clock is written in exactly one place — it is the field
        that can book a bag at ZERO."""
        probe_t = time.time()
        try:
            previous_probe_t = float(b.get("probe_t") or 0.0)
        except (TypeError, ValueError, OverflowError):
            previous_probe_t = 0.0
        if (math.isfinite(previous_probe_t) and previous_probe_t > 0
                and probe_t <= previous_probe_t):
            probe_t = math.nextafter(previous_probe_t, math.inf)
        b["probe_t"] = probe_t
        if verdict == "alive" and px > 0:
            b.pop("no_route_since", None)
            b["route"] = "alive"
            self._observe_existing_price(
                str(b.get("mint") or ""), px, b["probe_t"],
                instrument="jupiter-route-bag", roles=("bag",),
                context="descending-size-unknown")
        elif verdict == "dead":
            b["route"] = "dead"
            # the clock starts at the FIRST verified no-route and keeps
            # running while the verdict holds
            b.setdefault("no_route_since", b["probe_t"])
        else:
            b["route"] = "unknown"        # outage: verdict withheld, clock
            b.pop("no_route_since", None)   # cannot run on our blindness

    def _commit_bag_route_verdict(
            self, b: dict, verdict: str, px: float) -> None:
        """Record one completed route verdict only after its journal lands."""
        prior_bag = dict(b)
        self._record_route_verdict(b, verdict, px)
        from .route_evidence import BAG_PROBE_FIELD, bag_probe_observation
        probe = bag_probe_observation(verdict, px, b["probe_t"])
        # Journal the complete observation without publishing it before fsync.
        checkpoint = dict(b)
        checkpoint[BAG_PROBE_FIELD] = probe
        try:
            self._append_bag_probe_checkpoint(checkpoint)
        except BagProbeCheckpointUncertain:
            raise
        except Exception:
            b.clear()
            b.update(prior_bag)
            raise
        b[BAG_PROBE_FIELD] = probe

    async def bag_route_price(self, mint: str, sol_price: float,
                              min_interval_s: float) -> float:
        """Fast-path price for a bag the batch price API does not index.

        The pool told us the coin just traded; Jupiter's `/price/v3` has no
        row for it (that is the normal state for a micro-cap bag). Asking the
        ROUTER is the only way to turn that event into a number, so the fast
        lane may spend one quote — throttled per mint by `min_interval_s`,
        because quotes are per-mint where prices are batched, and a coin that
        just started trading is exactly the coin whose pool fires often.

        Returns 0.0 when throttled, un-priceable, or route-dead."""
        b = self.micro_bags.get(mint)
        if b is None or min_interval_s < 0:
            return 0.0
        now = time.time()
        if now - float(b.get("probe_t") or 0.0) < min_interval_s:
            return 0.0
        try:
            verdict, px = await self._bag_route_price(b, sol_price)
        except Exception:
            return 0.0                # a probe must never break the tick
        try:
            self._commit_bag_route_verdict(b, verdict, px)
        except BagProbeCheckpointUncertain:
            raise
        except Exception:
            return 0.0                # no durable verdict, so retry next tick
        return px if (verdict == "alive" and px > 0) else 0.0

    async def _close_micro_bag(self, mint: str, px: float, why: str,
                               sol_price: float) -> bool:
        return await self.close_micro_bag_fraction(
            mint, px, why, 1.0, sol_price=sol_price)

    def _admission_timeout(self) -> float:
        return float(getattr(self.cfg, "maintenance_admission_timeout_s",
                             10.0) or 10.0)

    def _exit_sweep_budget(self) -> float:
        try:
            budget_s = float(getattr(
                self.cfg, "maintenance_exit_sweep_budget_s", 60.0))
        except (TypeError, ValueError):
            budget_s = 60.0
        # a broken knob must never mean 0s
        return max(EXIT_SWEEP_FLOOR_S, budget_s)

    def _bag_probe_budget(self) -> float:
        """Wall-clock budget for one epoch's bag-probe loop; 0 = off
        (today's exact probe list). Unlike the exit sweep there is no
        floor: off is a valid, and the shipped, state — garbage,
        negative, NaN and inf all mean off, never a runaway."""
        try:
            budget_s = float(getattr(
                self.cfg, "maintenance_bag_probe_budget_s", 0) or 0)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(budget_s) or budget_s <= 0:
            return 0.0
        return budget_s

    # ------------------------------------------------------ max-age sweep
    # Owner rule 2026-09-03: "max hold time is 20 days — no reason in having
    # dead bags more than 40 days". The ladder's max-hold rung only runs on
    # a FRESH mark, so a coin with no price (14 of 40 on 09-03) or a frozen
    # one (19 of 40) never reaches a clock exit; and a paper exit pending on
    # a Jupiter answer we could not type was retried forever (612 attempts
    # on one mint) while blocking every other close on it. This sweep runs
    # once per maintenance epoch, oldest first, through the normal paper
    # exit truth, bounded per epoch so Jupiter is not flooded. Dark unless
    # exits.max_age_days / bag_max_age_days is set.

    def _max_age_rules(self) -> tuple[float, float, int, float]:
        """(position cap s, bag cap s, per-epoch bound, unquotable s).
        0 = off for each cap; garbage / negative / non-finite = off."""
        e = self.cfg.exits

        def _secs(name: str, scale: float) -> float:
            try:
                value = float(getattr(e, name, 0) or 0)
            except (TypeError, ValueError):
                return 0.0
            return value * scale if (math.isfinite(value)
                                     and value > 0) else 0.0

        try:
            per_epoch = int(getattr(e, "max_age_per_epoch", 5))
        except (TypeError, ValueError):
            per_epoch = 5
        return (_secs("max_age_days", 86400.0),
                _secs("bag_max_age_days", 86400.0),
                max(0, per_epoch),
                _secs("unquotable_after_h", 3600.0))

    def _max_age_armed(self) -> bool:
        pos_s, bag_s, _n, _u = self._max_age_rules()
        return pos_s > 0 or bag_s > 0

    def _max_age_candidates(self, now: float) -> list[tuple[str, str, float]]:
        """(kind, mint, age_s) for every holding past its cap: positions
        first (they hold seats), then bags, each oldest first. A bag's age
        runs from the moment it was kept (`t`), the only clock it has."""
        pos_s, bag_s, _n, _u = self._max_age_rules()
        positions: list[tuple[float, str]] = []
        bags: list[tuple[float, str]] = []
        if pos_s > 0:
            for mint, pos in self.positions.items():
                try:
                    age = now - float(pos.opened or 0.0)
                except (TypeError, ValueError):
                    continue
                if age > pos_s:
                    positions.append((age, mint))
        if bag_s > 0:
            for mint, b in self.micro_bags.items():
                try:
                    kept = float(b.get("t") or 0.0)
                except (TypeError, ValueError):
                    continue
                if kept > 0 and now - kept > bag_s:
                    bags.append((now - kept, mint))
        positions.sort(reverse=True)
        bags.sort(reverse=True)
        return ([("position", m, a) for a, m in positions]
                + [("bag", m, a) for a, m in bags])

    def _max_age_skipped_counts(self, now: float) -> dict:
        """The phase was shed by the epoch soft deadline: nothing served,
        every eligible holding reported as deferred to next epoch."""
        return {"age_served": 0,
                "age_deferred": len(self._max_age_candidates(now)),
                "age_unquotable": 0, "age_pending": 0}

    @staticmethod
    def _pending_unquotable(pending: dict, now: float,
                            unquotable_s: float) -> bool:
        """Has this pending exit sat on JUPITER-side UNKNOWN answers
        (client_error / transport / 429 / 5xx — typed by http.py and
        `_paper_exit_quote`) for longer than the knob? A surviving pending
        record has never seen a quote or a no-route (either would have
        booked and removed it), so its last outcome speaks for all of
        them. Our own failures (intent fsync, bag eviction) never count."""
        if unquotable_s <= 0 or not isinstance(pending, dict):
            return False
        if str(pending.get("outcome") or "") != PaperExitKind.UNKNOWN.value:
            return False
        detail = str(pending.get("detail") or "")
        if (detail not in UNQUOTABLE_PENDING_DETAILS
                and not detail.startswith("quote-exception:")):
            return False
        try:
            first_at = float(pending.get("first_at") or 0.0)
        except (TypeError, ValueError):
            return False
        return first_at > 0 and now - first_at > unquotable_s

    async def _max_age_control_healthy(self) -> bool:
        """One strict SOL->USDC quote, the same control `_paper_exit_quote`
        uses before a $0 booking: Jupiter is up and pricing the most liquid
        pair RIGHT NOW. Under maintenance admission; a timeout, an
        exception or a malformed answer is 'not proven', never 'healthy'
        — a Jupiter outage is not a dead coin."""
        control_raw = 10 ** 9
        outcome: dict = {}
        try:
            admitted, control = await self._admit(S.jup_quote(
                SOL_MINT, USDC_MINT, control_raw,
                self.cfg.copy.slippage_bps, lane=DEVELOPER,
                priority="actual_trade", outcome=outcome))
        except Exception:
            return False
        if not admitted or not isinstance(control, dict):
            return False
        return (_strict_positive_u64(control.get("inAmount")) == control_raw
                and _strict_positive_u64(control.get("outAmount"))
                is not None)

    @staticmethod
    def _unquotable_retirement_quote(raw: int, decimals: int,
                                     holder: dict) -> PaperExitQuote:
        """The exit truth of a RETIREMENT: no sale, no fee, the whole stack
        written off at $0. Nothing was quoted for it — the row says so
        (`price_src` "unquotable") and carries the pending it retires."""
        pending = (holder.get("paper_exit_pending")
                   if isinstance(holder, dict) else None)
        pending = dict(pending) if isinstance(pending, dict) else {}
        return PaperExitQuote(
            PaperExitKind.NO_ROUTE, requested_raw=raw,
            sold_qty=raw / (10 ** decimals), reason=UNQUOTABLE_PRICE_SRC,
            evidence={"source": "max-age-unquotable",
                      "quoted_at": round(time.time(), 3),
                      "requested_raw": raw, "decimals": decimals,
                      "proof": "pending-unknown-beyond-unquotable_after_h-"
                               "control-ok",
                      "pending_reason": str(pending.get("reason") or ""),
                      "pending_outcome": str(pending.get("outcome") or ""),
                      "pending_detail": str(pending.get("detail") or ""),
                      "pending_attempts": pending.get("attempts"),
                      "pending_first_at": pending.get("first_at")})

    def _max_age_hold_audit(self, mint: str, pos: Position, age_s: float,
                            why: str) -> None:
        """Decision (2026-09-03): max-age IGNORES operator HOLD. HOLD
        exists so a judgment exit stands down on a coin the operator
        believes in; the owner's age rule is about seats held by coins
        nobody can price, and it is absolute. Written down, never silent."""
        self.audit.write(
            "trade", "max-age-hold-overridden", mint=mint,
            symbol=pos.symbol, decision="close", reason=why,
            evidence={"hold": True, "age_d": round(age_s / 86400.0, 2),
                      "policy": "owner rule 2026-09-03: max hold 20 days; "
                                "max-age ignores operator HOLD"})

    async def _retire_unquotable(self, kind: str, mint: str, pending: dict,
                                 sol_price: float, age_s: float) -> bool:
        """Write one immortal holding off the book. Books a TOTAL LOSS on a
        coin Jupiter would not price for unquotable_after_h while pricing
        SOL->USDC fine — the honest value of a stack nobody will buy."""
        if kind == "position":
            pos = self.positions.get(mint)
            if pos is None:
                return False
            why, symbol = "max-age-unquotable", pos.symbol
            if getattr(pos, "hold", False):
                self._max_age_hold_audit(mint, pos, age_s, why)
            admitted, booked = await self._admit(self.close(
                mint, 0.0, why, sol_price, 1.0, force=True,
                price_src=UNQUOTABLE_PRICE_SRC, _pending_retry=True,
                _unquotable_retirement=True))
        else:
            b = self.micro_bags.get(mint)
            if b is None:
                return False
            why, symbol = "micro-bag-unquotable", str(b.get("symbol") or "")
            admitted, booked = await self._admit(self.close_micro_bag_fraction(
                mint, 0.0, why, 1.0, sol_price=sol_price,
                _pending_retry=True, _unquotable_retirement=True))
        if not (admitted and booked):
            return False
        try:
            first_at = float(pending.get("first_at") or 0.0)
        except (TypeError, ValueError):
            first_at = 0.0
        self.log(f"🪦 {symbol} retired unquotable — {why}: Jupiter answered "
                 f"{pending.get('detail')} x{pending.get('attempts')} "
                 f"since {time.strftime('%m-%d %H:%M', time.localtime(first_at)) if first_at else '?'}"
                 f" ({pending.get('reason')}); written off at $0")
        self.audit.write(
            "trade", "max-age-unquotable", mint=mint, symbol=symbol,
            decision="retire", reason=why,
            evidence={"attempts": pending.get("attempts"),
                      "last_error": str(pending.get("detail") or ""),
                      "last_outcome": str(pending.get("outcome") or ""),
                      "pending_reason": str(pending.get("reason") or ""),
                      "pending_age_h": (round((time.time() - first_at)
                                              / 3600.0, 1)
                                        if first_at else None),
                      "age_d": round(age_s / 86400.0, 2),
                      "control": "sol-usdc-quote-ok",
                      "note": "total loss booked on a coin Jupiter cannot "
                              "price; the seat is cleared"})
        return True

    async def _max_age_sweep(self, sol_price: float, now: float,
                             soft_deadline: float | None) -> dict:
        """One epoch of age closes. Returns the remainder counters:
        age_served (closes attempted through the paper exit truth, booked
        or deferred to a pending), age_unquotable (retirements booked),
        age_pending (a pending of equal/higher urgency owns the mint —
        its own retry path runs it, no quote spent here), age_deferred
        (eligible but not touched: per-epoch bound, in-flight, soft
        deadline, or control quote unhealthy).

        Every touched holding costs one slot of `max_age_per_epoch`; the
        control quote for retirements is asked at most once per epoch."""
        _pos_s, _bag_s, per_epoch, unquotable_s = self._max_age_rules()
        counts = {"age_served": 0, "age_deferred": 0,
                  "age_unquotable": 0, "age_pending": 0}
        control_ok: bool | None = None
        slots = per_epoch
        for kind, mint, age_s in self._max_age_candidates(now):
            if (slots <= 0 or mint in self._inflight
                    or (soft_deadline is not None
                        and time.monotonic() >= soft_deadline)):
                counts["age_deferred"] += 1
                continue
            if kind == "position":
                pos = self.positions.get(mint)
                if pos is None:
                    continue
                if not isinstance(pos.evidence, dict):
                    pos.evidence = {}
                holder, why = pos.evidence, "max-age"
            else:
                b = self.micro_bags.get(mint)
                if b is None:
                    continue
                holder, why = b, "micro-bag-max-age"
            pending = holder.get("paper_exit_pending")
            if isinstance(pending, dict):
                if self._pending_unquotable(pending, now, unquotable_s):
                    if control_ok is None:
                        self._note_phase(label="max-age-control")
                        control_ok = await self._max_age_control_healthy()
                    if not control_ok:
                        counts["age_deferred"] += 1   # outage != dead coin
                        continue
                    slots -= 1
                    self._note_phase(label=f"max-age-retire:{mint[:8]}")
                    if await self._retire_unquotable(
                            kind, mint, pending, sol_price, age_s):
                        counts["age_unquotable"] += 1
                    else:
                        counts["age_deferred"] += 1
                    continue
                if not _paper_exit_supersedes(pending, why, 1.0):
                    counts["age_pending"] += 1       # its own retry owns it
                    continue
            slots -= 1
            counts["age_served"] += 1
            self._note_phase(label=f"max-age:{mint[:8]}")
            if kind == "position":
                if getattr(pos, "hold", False):
                    self._max_age_hold_audit(mint, pos, age_s, why)
                # the trigger is display context only: the close re-prices
                # from an exact quote; never invent a mark here
                last = pos.path[-1][1] if pos.path else 0.0
                await self._admit(self.close(
                    mint, float(last or 0.0), why, sol_price, 1.0,
                    force=True, price_src="path-print" if last else ""))
            else:
                await self._admit(self.close_micro_bag_fraction(
                    mint, float(b.get("last_px") or 0.0), why, 1.0,
                    sol_price=sol_price))
        return counts

    async def _admit(self, coro):
        """Maintenance-context bounded admission (no-op elsewhere)."""
        from .maintenance import admit_maintenance
        return await admit_maintenance(coro, self._admission_timeout(),
                                       self.maintenance_phase)

    def _note_phase(self, phase: str = "", label: str = "") -> None:
        """Hang-hunt breadcrumb: best-effort, never breaks maintenance."""
        recorder = self.maintenance_phase
        if recorder is None:
            return
        try:
            if phase:
                recorder.enter(phase, label)
            elif label:
                recorder.label(label)
        except Exception:
            pass

    @staticmethod
    def _mint_decimals_from_account(account) -> int | None:
        """Decimals from a base64 getMultipleAccounts row: SPL mint
        layout, u8 at byte offset 44 (after the 36-byte mint-authority
        COption and the u64 supply); token-2022 keeps the same base
        layout ahead of its extensions."""
        import base64
        if not isinstance(account, dict):
            return None
        data = account.get("data")
        if isinstance(data, (list, tuple)) and data:
            data = data[0]
        if not isinstance(data, str):
            return None
        try:
            raw = base64.b64decode(data)
        except Exception:
            return None
        if len(raw) < 45:
            return None
        decimals = raw[44]
        return decimals if 0 <= decimals <= 18 else None

    def _bags_missing_decimals(self) -> list[str]:
        """Bags whose stored decimals are absent or invalid — the batch
        resolver's work list, also countable without any network when
        the governor skips the decimals phase."""
        bags = getattr(self, "micro_bags", None) or {}
        return [
            mint for mint, b in bags.items()
            if not (isinstance(b.get("decimals"), int)
                    and not isinstance(b.get("decimals"), bool)
                    and 0 <= b["decimals"] <= 18)]

    async def _resolve_bag_decimals_backlog(self) -> int:
        """ONE batched account read for every bag missing decimals (1A
        breach fix): the whole 163-mint legacy backlog is 2 protocol
        calls through Rpc.get_accounts_b64 (100/call, riding the
        existing rpc day governor) instead of 163 sequential paced
        mint_info calls that no epoch could fit. Resolution persists
        decimals AND the qty_raw normalization durably in one save; the
        existing per-bag lazy-normalize stays the consumer of the batch
        result. A failed batch is skipped, audited, and retried next
        epoch — never degraded back into per-bag serial calls. Returns
        how many bags are STILL missing decimals."""
        bags = getattr(self, "micro_bags", None) or {}
        missing = self._bags_missing_decimals()
        if not missing or self.batch_accounts is None:
            return len(missing)
        try:
            accounts = await self.batch_accounts(missing)
        except Exception as exc:
            self.audit.write(
                "runtime", "bag-decimals", decision="defer",
                reason="batch-failed",
                evidence={"missing": len(missing),
                          "error": type(exc).__name__})
            return len(missing)
        resolved = 0
        for mint, account in zip(missing, accounts or ()):
            decimals = self._mint_decimals_from_account(account)
            if decimals is None:
                continue
            b = bags.get(mint)
            if b is None:
                continue                  # closed while the batch flew
            b["decimals"] = decimals
            self._normalize_bag_paper_raw(b, decimals)
            resolved += 1
        still_missing = len(missing) - resolved
        if resolved:
            self.save()                   # durable in ONE write
        self.audit.write(
            "runtime", "bag-decimals", decision="resolve",
            reason="batched-account-read",
            evidence={"missing": len(missing), "resolved": resolved,
                      "unresolved": still_missing,
                      "calls": (len(missing) + 99) // 100})
        return still_missing

    async def _bag_decimals(
            self, b: dict, *, persist: bool = True,
            allow_rpc: bool = True) -> int | None:
        value = b.get("decimals") if "decimals" in b else None
        if (isinstance(value, int) and not isinstance(value, bool)
                and 0 <= value <= 18):
            self._normalize_bag_paper_raw(b, value)
            return value
        if not allow_rpc or self.mint_info is None:
            # maintenance never pays per-bag serial reads (1A breach):
            # the batched backlog resolver owns missing decimals there
            return None
        try:
            info = await self.mint_info(str(b.get("mint") or ""))
        except Exception:
            return None
        value = info.get("decimals") if isinstance(info, dict) else None
        if (not isinstance(value, int) or isinstance(value, bool)
                or not 0 <= value <= 18):
            return None
        b["decimals"] = value
        self._normalize_bag_paper_raw(b, value)
        if persist:
            self.save()
        return value

    @staticmethod
    def _bag_paper_raw(b: dict, decimals: int) -> int:
        exact = _strict_positive_u64(b.get("qty_raw"))
        if exact is not None:
            return exact
        return 0

    async def close_micro_bag_fraction(
            self, mint: str, px: float, why: str, fraction: float, *,
            sol_price: float,
            _pending_retry: bool = False,
            _unquotable_retirement: bool = False) -> bool:
        """Serialize every bag sale from lookup through durable mutation."""
        bag = self.micro_bags.get(mint)
        if (isinstance(bag, dict)
                and isinstance(bag.get("paper_exit_pending"), dict)
                and not _pending_retry
                and not _paper_exit_supersedes(
                    bag["paper_exit_pending"], why, fraction)):
            return False
        if mint in self._inflight:
            return False
        self._inflight.add(mint)
        try:
            return await self._close_micro_bag_fraction(
                mint, px, why, fraction, sol_price=sol_price,
                _unquotable_retirement=_unquotable_retirement)
        finally:
            self._inflight.discard(mint)

    async def _close_micro_bag_fraction(
            self, mint: str, px: float, why: str, fraction: float, *,
            sol_price: float, _unquotable_retirement: bool = False) -> bool:
        """Book a manual or automatic sale of a riding bag.

        `fraction` is of the quantity held immediately before this sale. A
        partial sale leaves the remainder in `micro_bags`; a full sale removes
        it. The same realized-P&L accumulators and journal used by the automatic
        bag exit remain authoritative.
        """
        try:
            fraction = float(fraction)
            px = float(px)
        except (TypeError, ValueError):
            return False
        if not 0 < fraction <= 1 or px < 0:
            return False
        self._rollover()      # a bag closing after midnight books into the
                              # NEW day, same as every position close
        b = self.micro_bags.get(mint)
        if not b:
            return False
        qty_before = float(b.get("qty") or 0.0)
        if qty_before <= 0:
            return False
        decimals = await self._bag_decimals(b)
        if decimals is None:
            result = PaperExitQuote(PaperExitKind.INVALID,
                                    reason="bag-decimals-unavailable")
            self._record_paper_exit_pending(
                b, why=why, fraction=fraction, trigger_price=px,
                trigger_src="bag-trigger", outcome=result,
                mint=mint, symbol=str(b.get("symbol") or ""))
            return False
        pre_raw = self._bag_paper_raw(b, decimals)
        if pre_raw <= 0:
            result = PaperExitQuote(
                PaperExitKind.INVALID, reason="exact-bag-raw-unavailable")
            self._record_paper_exit_pending(
                b, why=why, fraction=fraction, trigger_price=px,
                trigger_src="bag-trigger", outcome=result,
                mint=mint, symbol=str(b.get("symbol") or ""))
            return False
        sold_raw = (pre_raw if fraction >= 1.0 else
                    int(Decimal(pre_raw) * Decimal(str(fraction))))
        sold_qty = sold_raw / (10 ** decimals) if sold_raw > 0 else 0.0
        if _unquotable_retirement:
            # max-age RETIREMENT (see _close): written off, never quoted
            result = self._unquotable_retirement_quote(sold_raw, decimals, b)
        else:
            result = await self._paper_exit_quote(
                mint, sold_qty, decimals, sol_price, requested_raw=sold_raw,
                trigger_price=px)
        if result.kind not in (PaperExitKind.QUOTE, PaperExitKind.NO_ROUTE):
            self._record_paper_exit_pending(
                b, why=why, fraction=fraction, trigger_price=px,
                trigger_src="bag-trigger", outcome=result,
                mint=mint, symbol=str(b.get("symbol") or ""))
            return False
        if result.kind is PaperExitKind.NO_ROUTE:
            if why == "micro-bag-max-age":
                # the age sweep asked for a sale and Jupiter proved there
                # is none at any rung: the bag is EXPIRED at $0 now, not
                # after the 24h dead clock (which needs a probe history a
                # legacy bag may never get)
                why = "micro-bag-expired"
            evidence = dict(result.evidence or {})
            evidence["probe_requested_raw"] = result.requested_raw
            evidence["dead_holding_raw"] = pre_raw
            evidence["requested_raw"] = pre_raw
            sold_raw = pre_raw
            result = PaperExitQuote(
                PaperExitKind.NO_ROUTE, requested_raw=pre_raw,
                sold_qty=pre_raw / (10 ** decimals), reason=result.reason,
                evidence=evidence)
        else:
            sold_raw = result.requested_raw
        # ECONOMIC FLOOR (2026-08-11) — the same rule `close` applies to a
        # position. Every one of the live value-destroying closes was a bag
        # trail: a micro stack quoting a few lamports, sold for a fee three
        # orders of magnitude larger. Judged on the fee ON THIS QUOTE, never a
        # lamport constant, so it keeps meaning the same thing as the fee model
        # is retuned.
        if self._quote_clears_its_fee(result) is False:
            floor_evidence = {
                "exit_reason": why,
                "fraction": float(fraction),
                "out_lamports": result.out_lamports,
                "net_out_lamports": (result.evidence or {}).get(
                    "net_out_lamports"),
                "holding_raw": pre_raw,
                "bag_kind": b.get("kind") or "micro",
            }
            if fraction < 1.0:
                # A partial trail. Refuse: the bag keeps every unit and every
                # full-close rule, and no fee is paid to move dust off a
                # holding that stays on the book.
                self.audit.write(
                    "trade", "exit-below-fee-floor", mint=mint,
                    symbol=str(b.get("symbol") or ""), decision="skip",
                    reason="fee-exceeds-proceeds", evidence=floor_evidence)
                return False
            # A full close. The bag still leaves the book — it just is not
            # SOLD. Refusing here would make a stack that can never be sold
            # profitably immortal, which is the wedge disease.
            sold_raw = pre_raw
            result = self._retired_below_fee(result, pre_raw, decimals)
            self.log(f"🪙 {b.get('symbol')} bag retired unsold — the stack "
                     f"quotes below the fee to sell it ({why})")
            self.audit.write(
                "trade", "exit-below-fee-floor", mint=mint,
                symbol=str(b.get("symbol") or ""), decision="retire",
                reason="fee-exceeds-proceeds", evidence=floor_evidence)
        remaining_raw = pre_raw - sold_raw
        effective_fraction = sold_raw / pre_raw
        close_id = f"bag-{mint[:8]}-{time.time_ns()}"
        if not self._intent_open(close_id, mint, entity="bag"):
            pending = PaperExitQuote(
                PaperExitKind.UNKNOWN, requested_raw=result.requested_raw,
                reason="close-intent-fsync-failed")
            self._record_paper_exit_pending(
                b, why=why, fraction=fraction, trigger_price=px,
                trigger_src="bag-trigger", outcome=pending,
                mint=mint, symbol=str(b.get("symbol") or ""))
            return False
        b.pop("paper_exit_pending", None)
        sold_qty = result.sold_qty
        remaining_qty = remaining_raw / (10 ** decimals)
        fill = (result.fill_price
                if result.kind is PaperExitKind.QUOTE else 0.0)
        realized = (fill - b["entry_price"]) * sold_qty
        if result.kind is PaperExitKind.QUOTE:
            realized -= result.fee_debit_usd
        self.day_realized_usd += realized
        self.day_paper_bag_realized_usd += realized
        self.bag_realized_total += realized
        kind = b.get("kind") or "micro"
        if kind == "third-strike":
            # split accumulator only — total above still carries every bag,
            # so equity math is untouched
            self.bag_realized_third_strike += realized
        mult = fill / b["keep_px"] if b["keep_px"] else 0
        if remaining_raw <= 0:
            self.micro_bags.pop(mint, None)
            verb = "close"
        else:
            b["qty"] = remaining_qty
            b["qty_raw"] = remaining_raw
            verb = f"sell {effective_fraction:.0%}"
        self.log(f"🎒 {kind} bag {verb} {b['symbol']}: ${realized:+.2f} "
                 f"({mult:.2f}x the kept price, {why})")
        self.journal("close", mint=mint, symbol=b["symbol"],
                     fraction=effective_fraction,
                     price=fill, pnl_usd=round(realized, 2), reason=why,
                     entry_price=b["entry_price"], mode="PAPER",
                     close_id=close_id,
                     pricing_era=PAPER_EXIT_PRICING_ERA,
                     exit_pricing_era=PAPER_EXIT_PRICING_ERA,
                     pre_qty=qty_before, filled_qty=sold_qty,
                     remaining_qty=remaining_qty,
                     booked_full=remaining_qty <= 0,
                     pnl_usd_exact=realized,
                     pre_raw=pre_raw, filled_raw=sold_raw,
                     remaining_raw=remaining_raw,
                     trigger_price=px,
                     trigger_price_src="bag-trigger",
                     price_src=("jupiter-exact-quote"
                                if result.kind is PaperExitKind.QUOTE
                                else UNQUOTABLE_PRICE_SRC
                                if result.reason == UNQUOTABLE_PRICE_SRC
                                else "jupiter-verified-no-route"),
                     exit_quote=dict(result.evidence or {}),
                     bag_kind=kind,
                     **({"whale_arm": b["whale_arm"]}
                        if b.get("whale_arm") else {}),
                     **({"whale_key": b["whale_key"]}
                        if b.get("whale_key") else {}))
        self.audit.write("trade", "micro-bag", mint=mint, decision="close",
                         reason=why,
                         evidence={"pnl_usd": round(realized, 2),
                                   "kept_at": b["keep_px"], "peak": b["peak"],
                                   "from": b.get("from"),
                                   "bag_kind": kind,
                                   "fraction": effective_fraction,
                                   "sold_qty": sold_qty,
                                   "remaining_qty": remaining_qty})
        self._invalidate_exit_quote(mint)
        self.save()           # a restart must not resurrect sold quantity
                              # and book its pnl twice
        self._intent_done(close_id)
        return True

    async def _refresh_position_pass(self, mint: str, pos, tokens: dict,
                                     prices: dict, sol_price: float,
                                     now: float) -> None:
        """One position's maintenance pass — extracted verbatim from the
        refresh loop so bounded admission can wrap it as ONE item."""
        e = self.cfg.exits
        tok = tokens.get(mint)
        price = prices.get(mint) or 0.0
        if not price:
            price = self._fresh_feed_exit_price(pos, tok, now)
        if not price:
            # A due retry must not be gated on having a price: the retry
            # used to live inside `_exit_ladder`, which the `continue`
            # below skips, so a position that needed one could never get
            # one. It re-offers the stored trigger price and re-quotes
            # through Jupiter — no price is invented here.
            if await self._retry_pending_exit(mint, pos, sol_price, now):
                return
            # dead-token reaper: no price/route for too long = the exit is
            # gone. But a feed outage is not a dead token — before booking
            # -100%, ask Jupiter directly whether an exit still routes.
            last = self.last_price_at.get(mint, pos.opened)
            if now - last >= e.dead_after_min * 60:
                verdict, px = await self._reaper_verdict(pos, sol_price)
                if verdict == "alive":
                    self.last_price_at[mint] = now
                    if px:
                        await self._exit_ladder(mint, pos, tok, px,
                                                sol_price, now)
                elif verdict == "dead":
                    await self.close(mint, 0.0, "dead-token", sol_price,
                                     force=True)
                else:               # Jupiter unreachable: nothing knowable
                    self.audit.write("trade", "reaper_deferred", mint=mint,
                                     decision="wait", reason="feed-outage")
            return
        self.last_price_at[mint] = now
        await self._exit_ladder(mint, pos, tok, price, sol_price, now)

    async def refresh(self, prices: dict[str, float],
                      tokens: dict[str, Token], sol_price: float):
        """Run the exit ladder over every open position.

        Budgeted graceful epochs (1A breach fix): the app arms a
        one-shot soft deadline (``maintenance_deadline_s``); only the
        BAG PROBE loop honors it — position exits and the bag mark sweep
        are priority work and always complete. When the budget is spent
        the epoch still ENDS normally with the leftover recorded in
        ``last_maintenance_remainder`` for the done-row telemetry; the
        hard worker timeout stays as the pathological backstop only.

        Epoch soft-deadline governor (2026-08-31 night 2): the app may
        also arm ``maintenance_soft_deadline_mono`` (absolute monotonic,
        one-shot). Past it the pre-sweep phases here are SKIPPED by name
        (``phases_skipped``) and the position-exit sweep runs on
        min(its own budget, the time left), floored — so refresh always
        returns in time for the epoch save."""
        e = self.cfg.exits
        now = time.time()
        deadline_s = self.maintenance_deadline_s
        self.maintenance_deadline_s = None          # one-shot
        soft_deadline = self.maintenance_soft_deadline_mono
        self.maintenance_soft_deadline_mono = None  # one-shot, same law
        soft_hit = False
        phases_skipped: list[str] = []
        # phase round-robin seam (2026-09-01 queue relief, app-armed
        # only when `maintenance_phase_round_robin` is on): the app may
        # hand the mark-sweep its turn — served past the soft deadline
        # while the hard-axe guard instant leaves room. Same one-shot
        # law; unarmed refreshes are untouched.
        rr_phase = getattr(self, "maintenance_rr_phase", None)
        rr_until = getattr(self, "maintenance_rr_until_mono", None)
        if rr_phase is not None or rr_until is not None:
            self.maintenance_rr_phase = None
            self.maintenance_rr_until_mono = None
        phases_served_rr: list[str] = []

        def soft_over(phase: str) -> bool:
            """Epoch soft-deadline gate (always-reach-the-save governor,
            2026-08-31 night 2): a phase ENTERED past the deadline is
            skipped by name — next-epoch work — while the position-exit
            sweep below is never skipped, only composed down to the
            time that remains."""
            nonlocal soft_hit
            if (soft_deadline is None
                    or time.monotonic() < soft_deadline):
                return False
            soft_hit = True
            if (rr_phase == phase and rr_until is not None
                    and time.monotonic() < rr_until):
                phases_served_rr.append(phase)     # its turn: runs
                return False
            phases_skipped.append(phase)
            return True

        # the legacy-decimals BACKLOG resolves in one batched read FIRST,
        # so the probes below never meet a bag they cannot quote
        self._note_phase("decimals-batch", "getMultipleAccounts")
        if soft_over("decimals-batch"):
            decimals_missing = len(self._bags_missing_decimals())
        else:
            decimals_missing = await self._resolve_bag_decimals_backlog()
        # bags the feeds missed get a ROUTE price before the sweep judges
        # them — the sweep must never read our own blindness as a dead coin
        self._note_phase("bag-probes")
        if soft_deadline is not None:
            # compose the probe loop's wall deadline with the epoch soft
            # deadline: past it the loop defers every due probe (zero
            # network) and still counts the honest probe_due remainder
            soft_wall = time.time() + max(
                0.0, soft_deadline - time.monotonic())
            deadline_s = (soft_wall if deadline_s is None
                          else min(deadline_s, soft_wall))
            soft_over("bag-probes")     # name the phase when already past
        bag_prices = await self._fill_bag_prices(prices, sol_price,
                                                 deadline_s=deadline_s)
        self._note_phase("mark-sweep")
        if not soft_over("mark-sweep"):
            await self._sweep_micro_bags(bag_prices, sol_price)
        recorder = self.maintenance_phase
        self.last_maintenance_remainder = {
            "probe_due": int(getattr(self, "_probe_due_remaining", 0)),
            "decimals_missing": int(decimals_missing),
            "admission_skips": dict(getattr(recorder, "skips", None) or {}),
            # bag-probe budget counters (knob-gated: the flag-off done
            # row keeps its exact shape), beside the exit counters below
            **({"bag_served": int(getattr(self, "_bag_probe_served_n", 0)),
                "bag_deferred": int(getattr(
                    self, "_bag_probe_deferred_n", 0))}
               if self._bag_probe_budget() > 0 else {}),
        }
        self._note_phase("position-exits")
        # least-recently-served order: never-served (new) and starved
        # mints go first, so a position deferred by the budget below
        # rises to the front next epoch instead of never being reached
        sweep_order = sorted(
            list(self.positions),
            key=lambda m: self._exit_pass_served.get(m, 0.0))
        sweep_budget_s = self._exit_sweep_budget()
        if soft_deadline is not None:
            # governor composition: a late-starting sweep gets only what
            # remains until the epoch soft deadline, floored so a few
            # least-recently-served positions are always served before
            # the save (the floor never exceeds the knob's own
            # >=EXIT_SWEEP_FLOOR_S-clamped budget)
            remaining_s = soft_deadline - time.monotonic()
            if remaining_s <= 0:
                soft_hit = True
            sweep_budget_s = min(
                sweep_budget_s,
                max(min(EXIT_SWEEP_FLOOR_S, sweep_budget_s), remaining_s))
        sweep_start = time.monotonic()
        exit_served = 0
        exit_deferred = 0
        for i, mint in enumerate(sweep_order):
            # sweep wall-clock budget (2026-08-31 live starvation: a
            # 40-position book x 10s admission bound outruns the 120s
            # epoch axe, which then always fell at the same depth); the
            # deferred rest stays covered by the primary exit engines
            # and goes first next sweep, and the epoch proceeds to save
            if time.monotonic() - sweep_start >= sweep_budget_s:
                exit_deferred = len(sweep_order) - i
                break
            pos = self.positions.get(mint)
            if pos is None:     # closed mid-sweep by tick/warden/manual —
                continue        # a KeyError here would abort the whole sweep
            self._note_phase(label=f"exit:{mint[:8]}")
            # bounded admission for the MAINTENANCE pass only (the live
            # 2026-08-30 hang died here at exit:E9YKkrxD): a skipped
            # pass leaves the position untouched and immediately
            # eligible for the primary exit engines — tick loop, 1Hz
            # priority marks, route-stop cadence — which never run in
            # maintenance context and never time out at admission
            await self._admit(self._refresh_position_pass(
                mint, pos, tokens, prices, sol_price, now))
            # admitted AND admission-skipped both count as served: a
            # skip is a deliberate defer, and the front spot must
            # rotate rather than re-eat every sweep's budget
            self._exit_pass_served[mint] = time.monotonic()
            exit_served += 1

        # max-age sweep (owner rule 2026-09-03; knob-gated, dark by
        # default: the flag-off epoch is byte-identical — no phase mark,
        # no soft-deadline entry, no remainder key). Runs AFTER the
        # exit sweep so it never eats the exit budget, and is shed by
        # name past the epoch soft deadline like the pre-sweep phases.
        age_counts = None
        if self._max_age_armed():
            self._note_phase("max-age")
            if soft_over("max-age"):
                age_counts = self._max_age_skipped_counts(now)
            else:
                age_counts = await self._max_age_sweep(
                    sol_price, now, soft_deadline)

        # position-exit skips land after the remainder snapshot above —
        # refresh the map so the done row carries the WHOLE epoch's skips
        if isinstance(self.last_maintenance_remainder, dict):
            self.last_maintenance_remainder["admission_skips"] = dict(
                getattr(self.maintenance_phase, "skips", None) or {})
            self.last_maintenance_remainder["exit_served"] = exit_served
            self.last_maintenance_remainder["exit_deferred"] = exit_deferred
            if age_counts is not None:
                self.last_maintenance_remainder.update(age_counts)
            # epoch soft-deadline governor verdict: which phases this
            # refresh shed, and whether the deadline was crossed at any
            # of its decision points (the app merges its own on top)
            self.last_maintenance_remainder["soft_deadline_hit"] = soft_hit
            self.last_maintenance_remainder["phases_skipped"] = \
                list(phases_skipped)
            if rr_phase is not None:
                # round-robin verdict, only when the app armed a turn
                self.last_maintenance_remainder["phases_served_rr"] = \
                    list(phases_served_rr)

        # route-stop bookkeeping is per-OPEN-position; drop closed mints so a
        # re-entry starts with a clean strike count
        for m in list(self.route_strikes):
            if m not in self.positions:
                self.route_strikes.pop(m, None)
        for m in list(self.last_route_check):
            if m not in self.positions:
                self.last_route_check.pop(m, None)
        for m in list(self._route_px):
            if m not in self.positions:
                self._route_px.pop(m, None)
        for m in list(self._primed_route_quotes):
            if m not in self.positions:
                self._primed_route_quotes.pop(m, None)
        for m in list(self._exit_pass_served):
            if m not in self.positions:
                self._exit_pass_served.pop(m, None)
        # GC the convergence windows so multi-day runs don't accrete mints
        cutoff = now - self.cfg.copy.convergence_window_min * 60
        for m in list(self.recent_buys):
            live = {w: rec for w, rec in self.recent_buys[m].items()
                    if rec[0] >= cutoff}
            if live:
                self.recent_buys[m] = live
            else:
                del self.recent_buys[m]
        for m in list(self.sensor_buys):
            live = {w: rec for w, rec in self.sensor_buys[m].items()
                    if rec[0] >= cutoff}
            if live:
                self.sensor_buys[m] = live
                roles = self.sensor_roles.get(m, {})
                self.sensor_roles[m] = {
                    wallet: roles.get(wallet, "sensor") for wallet in live}
            else:
                del self.sensor_buys[m]
                self.sensor_roles.pop(m, None)
        self._sensor_only_marked = {m: t for m, t
                                    in self._sensor_only_marked.items()
                                    if t >= cutoff}
        wide_cutoff = now - float(getattr(self.cfg.copy,
                                          "convergence_window_wide_min",
                                          45)) * 60
        for m in list(self.recent_buys_wide):
            live = {w: t for w, t in self.recent_buys_wide[m].items()
                    if t >= wide_cutoff}
            if live:
                self.recent_buys_wide[m] = live
            else:
                del self.recent_buys_wide[m]

        # equity curve sample (max 1/min): total realized + marked-to-market
        if now - self._last_eq >= 60:
            self._last_eq = now
            total = (sum(p.realized_usd for p in self.closed)
                     + sum(p.realized_usd for p in self.positions.values())
                     + sum(p.unrealized_usd(prices.get(m, p.entry_price))
                           for m, p in self.positions.items())
                     + self.bag_realized_total)   # bag money is real money
            self.equity.append([round(now, 1), round(total, 2)])
            del self.equity[:-288]
        self.shadow.fill(prices)
        # ghost rides the same sweep; open positions already got their
        # (condition-carrying) on_price from the exit ladder this cycle
        self.ghost.on_prices(prices, now, exclude=set(self.positions))
        self.ghost.reap(now)

    @DT.traced_lane("smart-inflow")
    async def maybe_smart_inflow(self, tok: Token, sol_price: float):
        """Paper lane: ≥N wallets from the trader DATABASE — every wallet the
        scout ever proved profitable, not just the copy roster — bought this
        token inside the current tape window. The discovery flagship: the
        database's live opinion, traded at full size. Never runs live."""
        c = self.cfg.copy
        if self.executor is not None or tok.mint in self.positions:
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="skip",
                reason=("live-mode" if self.executor is not None
                        else "already-held"),
                evidence=token_snapshot(tok),
            )
            return
        if (len(tok.inflow_proven) >= 1
                and len(tok.inflow_proven) + tok.inflow_promising >= 3):
            self.shadow.mark("inflow-lite", tok)   # looser quorum: measure only
        if len(tok.inflow_proven) < c.min_inflow_proven:
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="shadow-only",
                reason="below-proven-quorum",
                evidence=token_snapshot(tok),
            )
            return
        self.shadow.mark("smart-inflow", tok)   # measure the signal regardless
        if not c.smart_inflow_paper:
            # parked (2026-07-12 autopsy: signal arrives 10min-3h after the
            # proven wallets' buys — median entry -37% on m30). The quorum
            # keeps shadow-marking above so the rebuild has fresh evidence.
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="skip",
                reason="disabled",
                evidence=token_snapshot(tok),
            )
            return
        if tok.verdict == "🔴" or tok.safety < c.require_safety:
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="reject",
                reason="safety",
                evidence=token_snapshot(tok),
            )
            return
        if (tok.tape_organic is not None
                and tok.tape_organic < self.cfg.score.min_organic_green):
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="reject",
                reason="manufactured-tape",
                evidence=token_snapshot(tok),
            )
            return
        if (tok.roundtrip_pct is not None
                and tok.roundtrip_pct < self.cfg.honeypot.min_roundtrip_pct):
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="reject",
                reason="bad-roundtrip",
                evidence=token_snapshot(tok),
            )
            return
        if time.time() - self.recently_closed.get(tok.mint, 0) < REENTRY_COOLDOWN_S:
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="skip",
                reason="reentry-cooldown",
                evidence=token_snapshot(tok),
            )
            return
        if len(self.positions) >= self._max_open() or self.breaker(sol_price):
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="skip",
                reason=("max-open-positions" if len(self.positions) >= self._max_open()
                        else "breaker"),
                evidence={"open_positions": len(self.positions),
                          "token": token_snapshot(tok)},
            )
            return
        sol = self._size_sol(tok, False, sol_price)
        if sol < 0.01:
            self.audit.write(
                "strategy", "smart-inflow",
                mint=tok.mint,
                decision="skip",
                reason="size-too-small",
                evidence={"size_sol": sol, "token": token_snapshot(tok)},
            )
            return
        who = "+".join(w[:4] for w in list(tok.inflow_proven)[:3])
        ok = await self.open(tok, sol, f"inflow:{who}", "", sol_price)
        # audit AFTER the entry gates (BLUXEL printed 12 phantom "enter"
        # rows against a lineage-blocked mint, 2026-07-12)
        self.audit.write(
            "strategy", "smart-inflow",
            mint=tok.mint,
            decision="enter" if ok else "blocked",
            reason="proven-inflow" if ok else "entry-gate",
            evidence={"size_sol": sol, "token": token_snapshot(tok)},
        )

    @DT.traced_lane("fresh-green")
    async def maybe_fresh_green(self, tok: Token, sol_price: float):
        """Paper-only strategy: take brand-new 🟢 tokens at half size. Runs only
        without an executor — live mode never auto-buys off the radar."""
        c = self.cfg.copy
        if (self.executor is not None or tok.verdict != "🟢"
                or tok.mint in self.positions):
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason=("live-mode" if self.executor is not None
                        else "not-green" if tok.verdict != "🟢"
                        else "already-held"),
                evidence=token_snapshot(tok),
            )
            return
        if time.time() - self.recently_closed.get(tok.mint, 0) < REENTRY_COOLDOWN_S:
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="reentry-cooldown",
                evidence=token_snapshot(tok),
            )
            return                    # no martingale re-buys of a fresh loser
        # tape-unknown gate (2026-07-28): the 🟢 verdict lets tape_organic
        # None pass the manufactured-tape check (unknown-not-guilty is radar
        # doctrine and stays) — but this LANE gates on tape organics, and in
        # tape-starved hours "unknown" meant buying blind: starved fresh-green
        # entries measured -$72 net at 29% wr vs fed +$9 at 50% (z=+2.0).
        # score.organic_unknown_passes false = unknown is not-passed HERE
        # only; the radar verdict and every other consumer are untouched.
        if (not bool(getattr(self.cfg.score, "organic_unknown_passes", True))
                and tok.tape_organic is None):
            self.shadow.mark("fresh-green", tok)   # keep scoring the signal
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="tape-organic-unknown",
                evidence=token_snapshot(tok),
            )
            return
        # "fresh" is measured from when the coin became a real market, not
        # from token birth: a launchpad coin graduating after minute 30 was
        # structurally unbuyable (curve life = liq reads 0, post-graduation =
        # past the age gate; HOPIUM missed it by 2.6min on 2026-07-14).
        # graduation mode still uses birth age when no graduation was
        # observed, so it can only loosen the gate for watched migrations.
        age_mode = str(getattr(c, "fresh_green_age_from", "graduation"))
        age = tok.trade_age_min if age_mode == "graduation" else tok.age_min
        age_src = ("grad" if age_mode == "graduation" and tok.graduated_at
                   else "birth")
        # old-but-alive waiver, same bars the radar's age gate uses
        # (radar.old_alive_*): the radar keeps revival-class coins as
        # candidates since 07-21, but this wall still refused them all —
        # they green endlessly and no lane may buy (ORANGECOIN: 1,121 age
        # refusals in one day; 16 revival greens at liq>=25k + vol5>=2k
        # went median 1.55x in 4h, none below 1.0x). ONLY the age refusal
        # stands down; every other gate below still applies.
        old_alive = False
        if age is not None and age > c.fresh_green_max_age_min:
            r = self.cfg.radar
            waiver_liq = float(getattr(r, "old_alive_min_liq_usd", 0) or 0)
            waiver_v5 = float(getattr(r, "old_alive_min_vol5_usd", 0) or 0)
            old_alive = (bool(getattr(c, "fresh_green_old_alive", False))
                         and waiver_liq > 0
                         and tok.liquidity_usd >= waiver_liq
                         and tok.vol_m5 >= waiver_v5)
        if (age is None or age > c.fresh_green_max_age_min) and not old_alive:
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="age",
                evidence={"age_min": age,
                          "age_src": age_src,
                          "max_age_min": c.fresh_green_max_age_min,
                          "token": token_snapshot(tok)},
            )
            return
        # revival entries must stay separable from young fresh-greens in
        # every downstream measurement: marks, audit rows, position card
        fg_extra = {"old_alive": 1} if old_alive else None
        min_liq = float(getattr(self.cfg.radar, "min_liquidity_usd", 0) or 0)
        if tok.liquidity_usd < min_liq:
            # the radar now keeps curve-phase liq-unknown coins as candidates
            # instead of discarding them on a false zero — but spending still
            # requires a real liquidity reading. Never buy blind.
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="liquidity-unknown",
                evidence={"liquidity_usd": tok.liquidity_usd,
                          "min_liquidity_usd": min_liq,
                          "token": token_snapshot(tok)},
            )
            return
        if tok.shakeout == "dipping":
            # first-leg snipers are actively exiting — the doctrine entry is
            # the reclaim, never the falling knife. pre/reclaiming both pass.
            self.journal("fresh_green_dip_skip", mint=tok.mint,
                         symbol=tok.symbol)
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="shakeout-dipping",
                evidence={"token": token_snapshot(tok)},
            )
            return
        cd_h = float(getattr(c, "fresh_green_symbol_cooldown_h", 4))
        sym = (tok.symbol or "").upper()
        blocked_at = self.fresh_symbol_block.get(sym, 0.0)
        if cd_h > 0 and sym and time.time() - blocked_at < cd_h * 3600:
            # relaunch wave: same TICKER, fresh mint every time — the
            # per-mint cooldown is blind to it (USOH x8 cost -$32 in one
            # night). Keep scoring the signal; refuse the spend.
            self.shadow.mark("fresh-green", tok, extra=fg_extra)
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="ticker-cooldown",
                evidence={"symbol": sym,
                          "blocked_min_ago": round(
                              (time.time() - blocked_at) / 60, 1),
                          "cooldown_h": cd_h,
                          "token": token_snapshot(tok)},
            )
            return
        if not c.fresh_green_paper:
            # parked by flag: the signal still shadow-marks, so the regime
            # scoreboard keeps learning while the lane sits out (the 07-12
            # park returned before mark() and went evidence-blind)
            self.shadow.mark("fresh-green", tok, extra=fg_extra)
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="disabled",
                evidence=token_snapshot(tok),
            )
            return
        # regime gate: the lane's OWN recent hit rate decides whether it may
        # hunt — measured on fresh-green signals only, so a flood of unrelated
        # radar greens can't bench it. Age/shakeout filters run first, so the
        # parked scoreboard only accumulates signals the lane would take.
        # path_aware: a p60 point-sample read the 07-12 relaunch dumps as
        # "75% hits" (price sampled on the spike); the hit now needs the 4h
        # checkpoint above entry too
        rate, n = self.shadow.recent_hit_rate(kinds=("fresh-green",),
                                              lookback=c.regime_lookback,
                                              path_aware=True)
        min_samples = int(getattr(c, "min_regime_samples", 6))
        regime_ok = n >= min_samples and rate >= c.regime_min_hit
        if regime_ok != self._regime_ok:
            self._regime_ok = regime_ok
            self.log(f"{'☀️ regime clear' if regime_ok else '🌧 regime gate'}: "
                     f"{rate:.0%} hit over last {n} signals — fresh-green "
                     f"{'hunting' if regime_ok else 'parked'}")
        if not regime_ok:
            # keep measuring while parked
            self.shadow.mark("fresh-green", tok, extra=fg_extra)
            # exploration probe: a parked lane may still take a couple of real
            # samples a day so its gate re-arms from outcomes, not just marks
            if await self._maybe_explore_probe("fresh-green", tok, sol_price):
                return
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="shadow-only",
                reason="regime-parked",
                evidence={"hit_rate": round(rate, 3), "samples": n,
                          "min_samples": min_samples,
                          "token": token_snapshot(tok)},
            )
            return
        if len(self.positions) >= self._max_open() or self.breaker(sol_price):
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason=("max-open-positions" if len(self.positions) >= self._max_open()
                        else "breaker"),
                evidence={"open_positions": len(self.positions),
                          "token": token_snapshot(tok)},
            )
            return
        self.shadow.mark("fresh-green", tok, extra=fg_extra)
        sol = round(self._size_sol(tok, False, sol_price) * 0.5, 4)
        if sol >= 0.01:
            ok = await self.open(tok, sol, "fresh-green", "", sol_price)
            if ok and old_alive:
                pos = self.positions.get(tok.mint)
                if pos is not None and isinstance(pos.evidence, dict):
                    pos.evidence["old_alive"] = True   # rides the card + state
                    self.save()
            # audit AFTER the entry gates: a lineage/price/slot refusal used
            # to print "enter" every scan tick (BIRKIN x20, 2026-07-12)
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="enter" if ok else "blocked",
                reason="fresh-green" if ok else "entry-gate",
                evidence={"size_sol": sol, "old_alive": old_alive,
                          "hit_rate": round(rate, 3),
                          "samples": n, "token": token_snapshot(tok)},
            )
        else:
            self.audit.write(
                "strategy", "fresh-green",
                mint=tok.mint,
                decision="skip",
                reason="size-too-small",
                evidence={"size_sol": sol, "token": token_snapshot(tok)},
            )

    # ------------------------------------------------------- insider flow

    def record_flow(self, mint: str, snapshot: dict, symbol: str = "",
                    held: bool = False) -> str:
        """Feed a top-holder snapshot to the flow tracker. On a fresh edge
        INTO an alert state for a HELD coin, append one rate-limited alert
        line the discord pusher tails. Returns the new state."""
        prev = self.insiderflow.state(mint)
        state, detail = self.insiderflow.update(mint, snapshot, symbol,
                                                held=held)
        pos = self.positions.get(mint)      # reflect live flow on the card
        if pos is not None and isinstance(getattr(pos, "evidence", None), dict):
            pos.evidence["insider_flow"] = state
        if (held and state != prev
                and self.insiderflow.transitioned_to_alert(mint, prev, state)):
            self._flow_alert(mint, symbol or mint, state, detail)
        return state

    def _flow_alert(self, mint: str, symbol: str, state: str, detail: dict):
        now = time.time()
        if now - self._flow_alert_at.get(mint, 0) < 3600:   # 1/mint/hour
            return
        self._flow_alert_at[mint] = now
        row = {"t": now, "kind": "insider-flow", "mint": mint,
               "symbol": symbol, "state": state, "detail": detail}
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(self._alerts_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
        except OSError:
            pass                    # alert write never blocks the daemon
        frm = str(detail.get("from", ""))[:4]
        to = str(detail.get("to", ""))[:4]
        via = f" · {frm}…→ fresh {to}…" if frm and to else ""
        self.log(f"🚨 insider flow {symbol}: {state}{via}")

    # ------------------------------------------------------- re-look lane

    def _note_authority_reject(self, mint: str) -> None:
        """A copy/strategy path refused this mint for safety/authorities.
        The re-look 'cleaned' branch watches these: TrumpCoin was refused at
        minute 5 (dev un-renounced, serial-rugger creator) then greened at
        $268k with authorities burned, and no lane re-looked."""
        self.authority_rejects[mint] = time.time()
        if len(self.authority_rejects) > 200:
            oldest = min(self.authority_rejects,
                         key=self.authority_rejects.get)
            del self.authority_rejects[oldest]

    def _re_look_branch(self, tok: Token) -> str:
        """Which re-look branch (if any) a green token qualifies for. Order:
        cleaned > survivor > stack — a coin we actively refused then cleaned
        up is the strongest re-look, a plain confluence stack the weakest."""
        c = self.cfg.copy
        if tok.verdict != "🟢":
            return ""
        # cleaned: we refused it for safety/authorities, now green + burned
        cut = time.time() - 6 * 3600
        if (self.authority_rejects.get(tok.mint, 0) > cut
                and tok.mint_renounced is True
                and tok.freeze_renounced is True):
            return "cleaned"
        # survivor: a big-dev-buy launch we binned that outlived the rug
        # window (insider-survivor recorder) and is green now
        if self.shadow.has_recent(tok.mint, "insider-survivor", cut):
            return "survivor"
        # stack: several sure-shot families lit, still young, not distributing
        max_age_h = float(getattr(c, "re_look_stack_max_age_h", 6))
        age = tok.trade_age_min
        organic_ok = (tok.tape_organic is not None
                      and tok.tape_organic >= float(
                          getattr(c, "re_look_min_organic", 40)))
        if (tok.confluence >= 2 and age is not None and age <= max_age_h * 60
                and tok.phase not in ("distribution", "decline")
                and organic_ok):
            return "stack"
        return ""

    def _re_look_open_count(self) -> int:
        return sum(1 for p in self.positions.values()
                   if p.reason.startswith("re-look"))

    def _re_look_allowance(self, lt: time.struct_time | None = None) -> int:
        """Entries the re-look cap allows as of NOW.

        copy.re_look_ration "hourly" accrues the daily cap pro-rata through
        the LOCAL day (1-hour headstart) — mirrors _day_budget_allowance.
        Measured 2026-07-28: since the cap went 8->24 on 07-22, all 24
        entries were spent by 06:00-14:00 local every day (last three days
        by 07:00/09:00/07:00) — a flat cap makes re-look a US-night-only
        lane. "day" keeps the legacy flat cap."""
        c = self.cfg.copy
        cap = int(getattr(c, "re_look_per_day", 8))
        if str(getattr(c, "re_look_ration", "day")) != "hourly":
            return cap
        lt = time.localtime() if lt is None else lt   # _rollover() keys on
        hours = lt.tm_hour + lt.tm_min / 60.0         # the LOCAL day
        return int(cap * min(1.0, (hours + 1.0) / 24.0))

    @DT.traced_lane("re-look")
    async def maybe_re_look(self, tok: Token, sol_price: float):
        """The 4th trigger: re-enter a coin the memory book already knows —
        one we saw early and passed on (or refused), that has since proved
        itself green. NO regime gate (deliberate FAFO on paper); every safety
        gate still applies. Guess thresholds — the lane's own ledger tunes
        them. Paper only."""
        c = self.cfg.copy
        if self.executor is not None or tok.mint in self.positions:
            DT.lane_skip(self, tok.mint, "re-look",
                         "live-mode" if self.executor is not None else "already-held")
            return
        branch = self._re_look_branch(tok)
        if not branch:
            DT.lane_skip(self, tok.mint, "re-look", "no-relook-branch")
            return
        # insiders leaving = the weather is wrong; the memory book knowing a
        # coin means nothing if its holders are distributing or shelling out
        flow = self.insiderflow.state(tok.mint)
        # shadow-mark every eligible signal (even when we can't spend) so a
        # regime gate can be armed from this lane's own evidence later
        from .insiderflow import VETO_STATES
        self.shadow.mark("re-look", tok,
                         extra={"branch": branch, "flow": flow})
        if flow in VETO_STATES:
            self.audit.write("strategy", "re-look", mint=tok.mint,
                             decision="reject", reason=f"insider-flow:{flow}",
                             evidence={"branch": branch})
            return
        if not getattr(c, "re_look_paper", False):
            self.audit.write("strategy", "re-look", mint=tok.mint,
                             decision="shadow-only", reason="disabled",
                             evidence={"branch": branch,
                                       "token": token_snapshot(tok)})
            return
        now = time.time()
        if now - self.relook_last.get(tok.mint, 0) < 86400:
            DT.lane_skip(self, tok.mint, "re-look", "relook-cooldown",
                         eligible_at=self.relook_last.get(tok.mint, 0) + 86400)
            return                              # one re-look per mint per 24h
        if now - self.recently_closed.get(tok.mint, 0) < REENTRY_COOLDOWN_S:
            DT.lane_skip(self, tok.mint, "re-look", "reentry-cooldown",
                         eligible_at=self.recently_closed.get(tok.mint, 0)
                         + REENTRY_COOLDOWN_S)
            return
        self._rollover()
        cap_now = self._re_look_allowance()
        if self.relook_count >= cap_now:
            self.audit.write("strategy", "re-look", mint=tok.mint,
                             decision="skip", reason="daily-cap",
                             evidence={"branch": branch, "count":
                                       self.relook_count,
                                       "cap_now": cap_now})
            return
        if (self._re_look_open_count() >= int(getattr(c, "re_look_max_open", 2))
                or len(self.positions) >= self._max_open()
                or self.breaker(sol_price)):
            self.audit.write("strategy", "re-look", mint=tok.mint,
                             decision="skip", reason="capacity",
                             evidence={"branch": branch})
            return
        # same safety bar as every other lane — a re-look is not a lower
        # standard (open() adds v2 lineage + the jupiter price-sanity check)
        trip_min = self.cfg.honeypot.min_roundtrip_pct
        if (tok.safety < c.require_safety
                or tok.mint_renounced is not True
                or tok.freeze_renounced is not True
                or (tok.roundtrip_pct is not None
                    and tok.roundtrip_pct < trip_min)):
            self.audit.write("strategy", "re-look", mint=tok.mint,
                             decision="reject", reason="safety",
                             evidence={"branch": branch,
                                       "token": token_snapshot(tok)})
            return
        sol = round(float(getattr(c, "re_look_size_sol", 0.06)), 4)
        if sol < 0.01:
            DT.lane_skip(self, tok.mint, "re-look", "size-too-small", size_sol=sol)
            return
        ok = await self.open(tok, sol, f"re-look:{branch}", "", sol_price)
        if ok:
            self.relook_count += 1
            self.relook_last[tok.mint] = now
            # (exit-A/B arm is stamped inside open() at Position creation —
            # deterministic by mint, so shadow mark and position agree)
            self.save()       # counter to disk NOW — a deploy restart
                              # must not refund the daily re-look cap
            self.log(f"🔎 re-look ({branch}) {tok.symbol}: memory-book "
                     f"re-entry at ${tok.market_cap_usd:,.0f} mcap")
        self.audit.write(
            "strategy", "re-look", mint=tok.mint,
            decision="enter" if ok else "blocked",
            reason=branch if ok else "entry-gate",
            evidence={"branch": branch, "size_sol": sol,
                      "token": token_snapshot(tok)})

    @DT.traced_lane("accum")
    async def maybe_accum(self, tok: Token, sol_price: float):
        """Accum-confluence lane (audit 2026-07-24, 5,696 labeled coins):
        2+ hype families lit AND quiet-accumulation phase = 51.8% went 5x /
        39.3% went 10x (base 4.8%), ~4 signals/day. Paper, no regime gate;
        every safety gate applies; the lane's own ledger grades it."""
        c = self.cfg.copy
        if self.executor is not None or tok.mint in self.positions:
            DT.lane_skip(self, tok.mint, "accum",
                         "live-mode" if self.executor is not None else "already-held")
            return
        if tok.phase != "quiet-accum" or (tok.confluence or 0) < 2:
            DT.lane_skip(self, tok.mint, "accum", "accum-conditions-not-met",
                         phase=tok.phase, confluence=tok.confluence)
            return
        self.shadow.mark("accum-confluence", tok)
        if not getattr(c, "accum_paper", False):
            self.audit.write("strategy", "accum", mint=tok.mint,
                             decision="shadow-only", reason="disabled",
                             evidence={"token": token_snapshot(tok)})
            return
        now = time.time()
        if now - self.accum_last.get(tok.mint, 0) < 86400:
            DT.lane_skip(self, tok.mint, "accum", "accum-cooldown",
                         eligible_at=self.accum_last.get(tok.mint, 0) + 86400)
            return
        if now - self.recently_closed.get(tok.mint, 0) < REENTRY_COOLDOWN_S:
            DT.lane_skip(self, tok.mint, "accum", "reentry-cooldown",
                         eligible_at=self.recently_closed.get(tok.mint, 0)
                         + REENTRY_COOLDOWN_S)
            return
        self._rollover()
        if self.accum_count >= int(getattr(c, "accum_per_day", 6)):
            self.audit.write("strategy", "accum", mint=tok.mint,
                             decision="skip", reason="daily-cap",
                             evidence={"count": self.accum_count})
            return
        if len(self.positions) >= self._max_open() or self.breaker(sol_price):
            self.audit.write("strategy", "accum", mint=tok.mint,
                             decision="skip", reason="capacity")
            return
        # same safety bar as every other lane
        trip_min = self.cfg.honeypot.min_roundtrip_pct
        if (tok.safety < c.require_safety
                or tok.mint_renounced is not True
                or tok.freeze_renounced is not True
                or (tok.roundtrip_pct is not None
                    and tok.roundtrip_pct < trip_min)):
            self.audit.write("strategy", "accum", mint=tok.mint,
                             decision="reject", reason="safety",
                             evidence={"token": token_snapshot(tok)})
            return
        if tok.verdict == "🔴":
            self.audit.write("strategy", "accum", mint=tok.mint,
                             decision="reject", reason="red-verdict",
                             evidence={"token": token_snapshot(tok)})
            return
        # liquidity floor — radar_gate's exact rule: curve-phase pairs read
        # liquidity 0 from pair sources (no pool reserve exists yet); that
        # zero is UNKNOWN, not thin, so it passes like it does at the radar
        curve_liq_unknown = (tok.liquidity_usd <= 0
                             and is_curve_dex(getattr(tok, "dex", "")))
        if (tok.liquidity_usd < self.cfg.radar.min_liquidity_usd
                and not curve_liq_unknown):
            self.audit.write("strategy", "accum", mint=tok.mint,
                             decision="reject", reason="low-liquidity",
                             evidence={"liquidity_usd": tok.liquidity_usd,
                                       "token": token_snapshot(tok)})
            return
        sol = round(float(getattr(c, "accum_size_sol", 0.06)), 4)
        if sol < 0.01:
            DT.lane_skip(self, tok.mint, "accum", "size-too-small", size_sol=sol)
            return
        ok = await self.open(tok, sol, "accum", "", sol_price)
        if ok:
            self.accum_count += 1
            self.accum_last[tok.mint] = now
            self.save()       # counter to disk NOW — a deploy restart
                              # must not refund the daily accum cap
            self.log(f"🌱 accum-confluence entry {tok.symbol}: "
                     f"{tok.confluence} families lit while accumulating")
        self.audit.write("strategy", "accum", mint=tok.mint,
                         decision="enter" if ok else "blocked",
                         reason="accum-confluence" if ok else "entry-gate",
                         evidence={"size_sol": sol,
                                   "token": token_snapshot(tok)})

    async def _maybe_explore_probe(self, lane: str, tok: Token,
                                   sol_price: float) -> bool:
        """A regime-parked lane's one-off real probe: opens a min-size paper
        position tagged ':explore' so the lane's gate re-arms from a real
        outcome, not just passive marks. Respects every gate but the park.
        Returns True when a probe was actually booked."""
        c = self.cfg.copy
        self._rollover()
        cap = int(getattr(c, "explore_probes_per_day", 2))
        if cap <= 0 or self.explore_counts.get(lane, 0) >= cap:
            return False
        if len(self.positions) >= self._max_open() or self.breaker(sol_price):
            return False
        sol = round(float(getattr(c, "explore_size_sol", 0.05)), 4)
        if sol < 0.01:
            return False
        ok = await self.open(tok, sol, f"{lane}:explore", "", sol_price)
        if ok:
            self.explore_counts[lane] = self.explore_counts.get(lane, 0) + 1
            self.log(f"🧪 explore probe ({lane}) {tok.symbol}: parked lane "
                     f"taking a real sample ({self.explore_counts[lane]}/"
                     f"{cap} today)")
            self.audit.write("strategy", lane, mint=tok.mint,
                             decision="enter", reason="explore-probe",
                             evidence={"size_sol": sol,
                                       "token": token_snapshot(tok)})
        return ok

    @DT.traced_lane("whale-fomo")
    async def maybe_whale_fomo(self, tok: Token, sol_price: float):
        """Paper-only lane: NO smart wallets needed — big INDEPENDENT money
        piling in. Whale flow was measured on every token but zero entry
        rules used it, and the phase signal alone graded 0.40 hit — this
        lane requires whale-net + breadth + organic tape together, on a 🟢
        (which already implies affirmative authorities + a quoted sell
        probe). Half base size. Never runs live."""
        c = self.cfg.copy
        if self.executor is not None or tok.mint in self.positions:
            self.audit.write(
                "strategy", "whale-fomo",
                mint=tok.mint,
                decision="skip",
                reason=("live-mode" if self.executor is not None
                        else "already-held"),
                evidence=token_snapshot(tok),
            )
            return
        met = (tok.large_buyers >= WHALE_FOMO_MIN_LARGE_BUYERS  # cluster-deduped
               and tok.whale_net_sol >= WHALE_FOMO_MIN_NET_SOL
               and tok.flow_breadth >= WHALE_FOMO_MIN_BREADTH
               and tok.tape_organic is not None
               and tok.tape_organic >= WHALE_FOMO_MIN_ORGANIC
               and tok.verdict == "🟢"
               and tok.safety >= c.require_safety)
        if not met:
            self.audit.write(
                "strategy", "whale-fomo",
                mint=tok.mint,
                decision="skip",
                reason="conditions-not-met",
                evidence=token_snapshot(tok),
            )
            return
        # mark ALWAYS once the signal fires — blocked entries still accrue
        # hit rate, or the lane's evidence would be survivor-biased
        self.shadow.mark("whale-fomo", tok)
        if not getattr(c, "whale_fomo_paper", False):
            self.audit.write(
                "strategy", "whale-fomo",
                mint=tok.mint,
                decision="skip",
                reason="disabled",
                evidence=token_snapshot(tok),
            )
            return
        if time.time() - self.recently_closed.get(tok.mint, 0) < REENTRY_COOLDOWN_S:
            self.audit.write(
                "strategy", "whale-fomo",
                mint=tok.mint,
                decision="skip",
                reason="reentry-cooldown",
                evidence=token_snapshot(tok),
            )
            return
        if len(self.positions) >= self._max_open() or self.breaker(sol_price):
            self.audit.write(
                "strategy", "whale-fomo",
                mint=tok.mint,
                decision="skip",
                reason=("max-open-positions"
                        if len(self.positions) >= self._max_open()
                        else "breaker"),
                evidence={"open_positions": len(self.positions),
                          "token": token_snapshot(tok)},
            )
            return
        sol = round(self._size_sol(tok, False, sol_price) * 0.5, 4)
        if sol < 0.01:
            self.audit.write(
                "strategy", "whale-fomo",
                mint=tok.mint,
                decision="skip",
                reason="size-too-small",
                evidence={"size_sol": sol, "token": token_snapshot(tok)},
            )
            return
        ok = await self.open(tok, sol, "whale-fomo", "", sol_price)
        self.audit.write(
            "strategy", "whale-fomo",
            mint=tok.mint,
            decision="enter" if ok else "blocked",
            reason="whale-fomo" if ok else "entry-gate",
            evidence={"size_sol": sol, "token": token_snapshot(tok)},
        )

    # ------------------------------------------------------------ reporting

    def pnl_summary(self, prices: dict[str, float]) -> dict:
        self._rollover()
        open_unreal = sum(p.unrealized_usd(prices.get(m, p.entry_price))
                          for m, p in self.positions.items())
        open_banked = sum(p.realized_usd for p in self.positions.values())
        # banked profit on still-open positions (post take-profit-half) counts;
        # closed micro-bags live in neither book, so their accumulator rides
        # too — bag money must never go invisible when the ledger is unreadable
        retained_realized = (sum(p.realized_usd for p in self.closed)
                             + open_banked + self.bag_realized_total)
        ledger_realized = self._ledger_realized_totals()
        if ledger_realized:
            realized, day_realized = ledger_realized
        else:
            realized = retained_realized
            day_realized = self.day_realized_usd
        wins = sum(1 for p in self.closed if p.realized_usd > 0)
        return {"open": len(self.positions),
                "closed": len(self.closed),
                "win_rate": round(wins / len(self.closed), 2) if self.closed else None,
                "realized_usd": round(realized, 2),
                "unrealized_usd": round(open_unreal, 2),
                "open_banked_usd": round(open_banked, 2),
                "open_total_usd": round(open_banked + open_unreal, 2),
                "total_pnl_usd": round(realized + open_unreal, 2),
                "day_realized_usd": round(day_realized, 2),
                "overall_spent_sol": round(self.overall_spent_sol, 4),
                "overall_spent_usd": round(self.overall_spent_usd, 2),
                "day_spent_sol": round(self.day_spent_sol, 3),
                "shadow": self.shadow.stats()}
