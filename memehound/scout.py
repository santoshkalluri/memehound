"""The scout: discover wallets trading the hot pairs, grade their recent
realized PnL from raw chain data, keep only provable winners.

No lists, no APIs, no trust — a wallet earns "smart" status by showing
profitable round-trips in its own transaction history.

Two discovery channels, strongest prior first:
  winner-sellers — wallets taking profit *right now* on tokens that already
                   pumped. Selling into strength proves both entry timing and
                   the discipline to realize; random hot-pair signers prove
                   neither (measured: 25/26 graded had zero closed trades).
  hot-pair       — the old channel, kept as padding when winners are scarce.
"""
from __future__ import annotations

import contextlib

import asyncio
import json
import os
import statistics
import time

from . import sources as S
from . import bench as benchmod
from . import roster as roster_mod
from . import wallet_discovery
from . import career
from . import gradegovernor
from . import insider
from . import revalpool
from .audit import NullAudit, wallet_grade_snapshot
from .forensics import funding_source
from .models import (Token, WalletEvent, WalletGrade, hands_for_row,
                     wallet_tier)
from .rpc import Rpc, parse_swaps
from .tracker import transactions_for_signatures, wallet_history
from . import supplybook
from . import walletcache
from .marketstructure import wallet_class

TRACKED_FILE = "tracked.json"
GRADED_FILE = "graded.json"
SENSORS_FILE = "sensors.json"
SLOW_FILE = "slow-tracked.json"
# append-only wallet-verdict history: graded.json keeps only the 5,000
# freshest verdicts, so cap eviction used to destroy grading history
# (the Dune provenance study needed backup archaeology). Every grade and
# revalidation appends here; nothing ever deletes it. ~1-2 MB/day.
GRADED_HISTORY_FILE = "graded-history.jsonl"
GRADE_PARALLEL = 4
MIN_TAKE_SOL = 0.05          # smaller sells are dust/bot noise, not profit-taking
MIN_WINNER_TAPE = 35         # wash-traded "winners" only yield the operator's wallets
MAX_WINNER_CHG_PCT = 2000    # beyond ~20x the "gain" is a launch-tick artifact and the
                             # tape is all snipers (measured: 3/3 tokens >2700% gave zero
                             # profit-takers; 3/3 in 110-470% gave 4-7)
BAG_KEEP_FRAC = 0.25         # a moonbag = this much of the bought qty still held…
BAG_MIN_AGE_H = 2.0          # …this long after the first buy (dust filtered by cost)
_last_birdeye = 0.0          # module-level cadence guard (CU budget is monthly)
_last_gmgn = 0.0             # GMGN smart/KOL nomination cadence
BLEED_SOL = -1.0             # re-grade this deep in the red = demoted on the spot


def _tx_signer(tx) -> str | None:
    try:
        keys = tx["transaction"]["message"]["accountKeys"]
    except (TypeError, KeyError):
        return None
    return next((k["pubkey"] for k in keys
                 if isinstance(k, dict) and k.get("signer")), None)


async def discover(rpc: Rpc, pair_addrs: list[str], per_pair: int = 12,
                   progress=None) -> list[str]:
    """Signers of recent successful txs on the given pairs, most active first."""
    seen: dict[str, int] = {}
    for pair in pair_addrs:
        sigs = await rpc.signatures(pair, limit=40)
        good = [r["signature"] for r in sigs if r.get("err") is None][:per_pair]
        if progress:
            progress(f"pair {pair[:8]}…: sampling {len(good)} txs")
        for tx in await transactions_for_signatures(rpc, good):
            signer = _tx_signer(tx)
            if signer:
                seen[signer] = seen.get(signer, 0) + 1
    return [w for w, _ in sorted(seen.items(), key=lambda kv: -kv[1])]


def pick_winners(tokens: dict[str, Token], scfg) -> list[Token]:
    """Tokens that already pumped and still have real liquidity + a live tape —
    proof, not promise. Their sellers are the wallets worth grading.

    Re-aim (flag scout.hunt_reaim, C3 of the 2026-08-11 grader overhaul —
    gate PASSED, research/hunt-band-backtest-2026-08-12.md): the legacy
    rule sorts by biggest gain and so fishes the +1,830–2,000% top of the
    book — a measured dead zone (3.2% pass rate vs 6.4% in the 100–500%
    band; >2,000% graded 0-for-42). Armed, the channel samples coins whose
    gain (max(chg_h1, chg_h24) — the exact number the backtest banded) sits
    inside [scout.hunt_band_min_pct, scout.hunt_band_max_pct], smallest
    gain first (the gradient is monotone: 100–300% graded 9.5% vs 300–500%
    4.9%), fresh h1 pumps still ahead. The 2,000% cap stays a HARD wall
    whatever the knob says. Approved fallback if the channel starves:
    widen hunt_band_max_pct 500 → 1,000 (500–1,000% measured 6.2%)."""
    reaim = bool(getattr(scfg, "hunt_reaim", False))
    if reaim:
        lo = float(getattr(scfg, "hunt_band_min_pct", 100) or 100)
        hi = min(float(getattr(scfg, "hunt_band_max_pct", 500) or 500),
                 MAX_WINNER_CHG_PCT)
        ws = [t for t in tokens.values()
              if t.pair_address
              and t.liquidity_usd >= scfg.winner_min_liq_usd
              and t.vol_h1 >= 1000
              and (t.tape_organic is None
                   or t.tape_organic >= MIN_WINNER_TAPE)
              and lo <= max(t.chg_h1, t.chg_h24) <= hi]
        ws.sort(key=lambda t: (t.chg_h1 >= lo / 2,
                               -max(t.chg_h1, t.chg_h24)), reverse=True)
        return ws[: scfg.winners_to_sample]
    ws = [t for t in tokens.values()
          if t.pair_address
          and t.liquidity_usd >= scfg.winner_min_liq_usd
          and t.vol_h1 >= 1000
          and (t.tape_organic is None or t.tape_organic >= MIN_WINNER_TAPE)
          and max(t.chg_h1, t.chg_h24) <= MAX_WINNER_CHG_PCT
          and (t.chg_h1 >= scfg.winner_min_chg_pct / 2
               or t.chg_h24 >= scfg.winner_min_chg_pct)]
    # fresher pumps first: whoever is selling a +40% h1 move is sharper signal
    # than a late exiter on a pump that ended hours ago
    ws.sort(key=lambda t: (t.chg_h1 >= scfg.winner_min_chg_pct / 2,
                           max(t.chg_h1 * 2, t.chg_h24)), reverse=True)
    return ws[: scfg.winners_to_sample]


def select_watch_tier(graded: dict, already: set, n: int, *,
                      active_map: dict | None = None, now: float | None = None,
                      active_days: float = 0.0, trial_days: float = 7.0,
                      max_churn: int = 0,
                      incumbents: list[str] | None = None,
                      near_only: bool = False,
                      evict_margin: float = 0.25) -> list:
    """Pick the watch-tier seats: profitable graded wallets worth live ears.

    Legacy rule (active_days<=0 or no activity data): top-n by lifetime
    net_sol. That rule filled 70% of seats with wallets that had stopped
    trading once the mining/import waves flooded graded.json with
    historically-great-but-retired wallets (measured 2026-08-04) — the live
    ear ended up pointed at legends instead of workers.

    Activity rule (active_days>0): wallets PROVEN active (newest walked
    event within active_days) rank first, then fair-trial newcomers (graded
    within trial_days but no walk history yet — a fresh import must get
    seated and observed before the activity test can judge it); dormant
    legends only fill leftover seats. Within each band, net_sol still ranks.
    A stale walk is NOT proof of dormancy — but with the active pool alone
    measured at 2-5x the seat count, unknowns waiting in the leftover band
    until their next re-grade is the honest cheap ordering.

    Sticky incumbency (max_churn>0, needs the previous seat list): a seated
    wallet that still qualifies for the live band keeps its seat; at most
    max_churn better-ranked newcomers may displace the weakest incumbents
    per selection. Seats freed by wallets that went dormant or lost their
    grade never count against the churn budget — that turnover is the cure,
    not the thrash.

    Near-miss door (near_only, flag scout.watch_near_miss_only, 2026-08-11
    overhaul A4): admission narrows from "every profitable graded reject"
    to wallets whose grade record carries the existing `near` verdict
    (2 of 3 bars). Everyone below near-miss: not watched, not streamed.
    The RANKING KEY IS UNCHANGED (net_sol; owner ruling 08-11 — the fixed-
    window replacement backtested no better), and one anti-churn guard is
    added: an incumbent seat falls only to a challenger whose score beats
    it by >= evict_margin (default 25%), so window noise alone can't flip
    seats. With the door on, stickiness applies whenever an incumbent list
    exists (max_churn>0 additionally bounds the swap count).
    """
    now = time.time() if now is None else now

    def _quality(kv):
        w, g = kv
        return (w not in already
                and float(g.get("net_sol") or 0) > 0
                and int(g.get("closed_trades") or 0) >= 3)

    pool = [kv for kv in graded.items() if _quality(kv)]
    if near_only:
        pool = [kv for kv in pool if kv[1].get("near")]
    key = lambda kv: float(kv[1].get("net_sol") or 0)   # noqa: E731
    if active_days <= 0 or active_map is None:
        ranked = sorted(pool, key=key, reverse=True)
        live = ranked            # no activity data: nobody reads as dormant
        if not near_only:        # legacy path: no stickiness in this mode
            return ranked[:n]
    else:
        horizon = now - active_days * 86400.0
        trial_floor = now - trial_days * 86400.0

        def _live(kv):
            w, g = kv
            ts = active_map.get(w)
            if ts is not None and float(ts) >= horizon:
                return True                               # proven active
            return ts is None and float(g.get("at") or 0) >= trial_floor

        live = sorted((kv for kv in pool if _live(kv)), key=key, reverse=True)
        rest = sorted((kv for kv in pool if not _live(kv)), key=key,
                      reverse=True)
        ranked = live + rest
    if not incumbents or (max_churn <= 0 and not near_only):
        return ranked[:n]

    rank = {kv[0]: i for i, kv in enumerate(ranked)}
    by_w = dict(ranked)
    live_set = {kv[0] for kv in live}
    # incumbents keep a seat only while they still make the live band
    kept = sorted((w for w in dict.fromkeys(incumbents)
                   if w in by_w and w in live_set), key=rank.__getitem__)[:n]
    seated = list(kept)
    newcomers = [w for w, _ in ranked if w not in set(seated)]
    vacancies = max(0, n - len(seated))
    seated += newcomers[:vacancies]                    # free fills, not churn
    challengers = newcomers[vacancies:]
    swaps = 0
    budget = max_churn if max_churn > 0 else len(ranked)
    while challengers and kept and swaps < budget:
        cand, worst = challengers[0], kept[-1]
        if rank[cand] >= rank[worst]:
            break
        if near_only and evict_margin > 0 and \
                key((cand, by_w[cand])) < key((worst, by_w[worst])) * (
                    1.0 + evict_margin):
            # anti-churn margin: the best remaining challenger can't clear
            # the weakest seat by the required margin — nobody behind it
            # can either (rank order = score order within the live band)
            break
        kept.pop(); seated.remove(worst)
        seated.append(cand); challengers.pop(0)
        swaps += 1
    return [(w, by_w[w]) for w in sorted(seated, key=rank.__getitem__)][:n]


async def discover_sellers(rpc: Rpc, winners: list[Token],
                           txs_per_winner: int = 15,
                           progress=None) -> list[str]:
    """Wallets realizing profit on already-pumped tokens, biggest takers first.

    Pure sells only: a tx that also buys is an arb/MEV bot, and sells below
    MIN_TAKE_SOL are dust. A wallet cashing out on two different winners ranks
    above one lucky exit.
    """
    say = progress or (lambda *_: None)
    solp = await S.sol_price()
    taken: dict[str, float] = {}                    # wallet -> SOL realized
    for tok in winners:
        sigs = await rpc.signatures(tok.pair_address, limit=50)
        good = [r["signature"] for r in sigs
                if r.get("err") is None][:txs_per_winner]
        found = 0
        for tx in await transactions_for_signatures(rpc, good):
            signer = _tx_signer(tx)
            if not signer:
                continue
            events = parse_swaps(tx, signer, solp)
            if any(e["side"] == "BUY" for e in events):
                continue
            sold = sum(e["sol_amount"] for e in events
                       if e["side"] == "SELL" and e["mint"] == tok.mint)
            if sold >= MIN_TAKE_SOL:
                taken[signer] = taken.get(signer, 0.0) + sold
                found += 1
        say(f"{tok.symbol} +{max(tok.chg_h1, tok.chg_h24):.0f}%: "
            f"{found} profit-taker(s) in {len(good)} recent txs")
    return [w for w, _ in sorted(taken.items(), key=lambda kv: -kv[1])]


def grade(events: list[WalletEvent], wallet: str) -> WalletGrade:
    """Reconstruct realized PnL in SOL from a wallet's swap events.

    A mint counts as a closed round-trip once ≥90% of the bought quantity is
    sold. Sells of tokens never bought (airdrops) are ignored.
    """
    per: dict[str, dict] = {}
    for ev in sorted(events, key=lambda e: e.ts):
        d = per.setdefault(ev.mint, {"bq": 0.0, "bs": 0.0, "sq": 0.0, "ss": 0.0,
                                     "t_buy": 0.0, "t_sell": 0.0})
        # sides normalized: parse_swaps emits "BUY"/"SELL" but cached rows
        # from other writers have shown up lowercase — a case mismatch here
        # silently zeroes every metric (2026-07-14 measurement bug)
        if (ev.side or "").upper() == "BUY":
            d["bq"] += ev.token_amount
            d["bs"] += ev.sol_amount
            d["t_buy"] = d["t_buy"] or ev.ts
        elif d["bq"] > 0:
            d["sq"] += ev.token_amount
            d["ss"] += ev.sol_amount
            d["t_sell"] = d["t_sell"] or ev.ts

    g = WalletGrade(wallet=wallet, swaps_seen=len(events))
    holds: list[float] = []
    now = time.time()
    for d in per.values():
        if d["bq"] <= 0 or d["bs"] <= 0:
            continue
        # moonbag: a meaningful buy where >=25% of the quantity is still kept
        # 2h+ later. This is the HOLD half of a wallet's behavior — invisible
        # to closed-trade stats by construction (the "1-minute trader" who
        # keeps winners for weeks, measured 2026-07-14: 10/40 roster wallets
        # held live bags their grades never showed).
        kept = 1.0 - min(d["sq"], d["bq"]) / d["bq"]
        bag_age_h = (now - d["t_buy"]) / 3600 if d["t_buy"] else 0.0
        if kept >= BAG_KEEP_FRAC and bag_age_h >= BAG_MIN_AGE_H and d["bs"] >= 0.05:
            g.bags_held += 1
            g.oldest_bag_h = round(max(g.oldest_bag_h, bag_age_h), 1)
        # only MATCHED quantity counts: proceeds from tokens the wallet never
        # bought (airdrops, plain transfers) are excluded, or a wallet could
        # manufacture a perfect record by dumping transferred stacks — the
        # exact fake-track-record attack the scout exists to catch
        matched = min(d["sq"], d["bq"])
        frac = matched / d["bq"]
        cost = d["bs"] * frac
        proceeds = d["ss"] * (matched / d["sq"]) if d["sq"] > 0 else 0.0
        pnl = proceeds - cost
        if frac >= 0.9 or (frac >= 0.25 and cost >= 0.05):
            # full exits AND meaningful partials count: a wallet that banks
            # half of ten winners has a track record, not zero trades.
            # Measured 2026-07-11: with partials + a 30d window, 20% of
            # rejected-but-active wallets turn out to pass (8/40, one at
            # +36.7 SOL realized) vs 2% under full-close-only grading.
            g.closed_trades += 1
            g.wins += pnl > 0
            g.net_sol += pnl
            if cost > 0:
                g.best_multiple = max(g.best_multiple, proceeds / cost)
            if d["t_sell"] and d["t_buy"] and d["t_sell"] > d["t_buy"]:
                holds.append((d["t_sell"] - d["t_buy"]) / 60)
        elif frac <= 0.1:
            g.open_positions += 1
        else:
            g.net_sol += pnl    # sub-25% trim: count the realized part only
    g.net_sol = round(g.net_sol, 3)
    g.best_multiple = round(g.best_multiple, 2)
    g.median_hold_min = round(statistics.median(holds), 1) if holds else 0.0
    return g


PUMP_SUPPLY = 1_000_000_000    # pump.fun family fixed supply → price × supply

def early_entry_mcap(events: list[WalletEvent], screener,
                     solp: float | None = None,
                     supply_of=None) -> float | None:
    """The wallet's typical entry market cap, from cached history only.

    For each mint the wallet bought, estimate the mcap at its FIRST buy
    (price there × the pump-family fixed supply) and take the median. None
    when fewer than 3 mints are resolvable — unknown, never zero, so an
    unmeasurable wallet is ranked neutrally rather than penalized.

    `solp` = SOL→USD for the estimate. The old inline 160.0 claimed "the
    RANKING only needs relative size" — false: the number flows into
    earliness_mult's ABSOLUTE $50k/$150k buckets, and at a real ~$74 the
    fixed $160 misfiled ~1/3 of measurable wallets (audit 2026-08-10
    -grading §3). Callers pass the live price when
    scout.grade_live_sol_price is on; None/0 keeps the legacy constant
    (flag off, or no price fetched yet). The bucket thresholds themselves
    stay fixed dollar amounts.

    `supply_of` (mint -> supply | None) replaces the blanket pump.fun 1e9:
    ~half the graded events are on non-pump mints whose real supplies span
    998M to 88.9T, which fabricated entry mcaps up to $58.8B and destroyed
    rank order (audit §2). With scout.grade_real_supply on, callers pass
    supplybook.supply_for — real supply where the repo knows it, 1e9 ONLY
    for …pump mints, None otherwise. A mint with unknown supply resolves
    nothing (unknown is never fabricated); a wallet left with <3 resolvable
    mints reads None, and every consumer already ranks None neutrally."""
    first: dict[str, tuple] = {}
    for e in sorted(events, key=lambda e: e.ts):
        if (e.side or "").upper() != "BUY" or e.mint in first:
            continue
        if e.token_amount > 0 and e.sol_amount > 0:
            first[e.mint] = (e.sol_amount / e.token_amount, e.ts)
    if not solp:
        solp = 160.0    # legacy constant: pre-flag behavior / cold-start
    if supply_of is None:               # legacy: 1e9 assumed for every mint
        mcaps = [px * PUMP_SUPPLY * solp for px, _ in first.values() if px > 0]
    else:
        mcaps = []
        for mint, (px, _) in first.items():
            if px <= 0:
                continue
            sup = supply_of(mint)
            if sup:
                mcaps.append(px * sup * solp)
    if len(mcaps) < 3:
        return None
    return round(statistics.median(mcaps), 0)


def earliness_mult(entry_mcap_med: float | None) -> float:
    """Mild rank preference for wallets that habitually buy CHEAP.

    Unknown profile (None) is neutral (1.0) — never penalized."""
    if not entry_mcap_med:
        return 1.0
    if entry_mcap_med <= 50_000:
        return 1.5
    if entry_mcap_med <= 150_000:
        return 1.25
    return 1.0


def looks_farmed(g: WalletGrade) -> bool:
    """Cielo/GMGN doctrine: >90% win rate on sub-2-minute holds is bait —
    wash-farmed records built to attract copiers as exit liquidity."""
    return (g.closed_trades >= 4 and g.win_rate >= 0.9
            and 0 < g.median_hold_min < 2.0)


def passes(g: WalletGrade, scfg) -> bool:
    return (g.closed_trades >= scfg.min_closed_trades
            and g.win_rate >= scfg.min_win_rate
            and g.net_sol >= scfg.min_net_sol
            and not looks_farmed(g))


def near_miss(g: WalletGrade, scfg) -> bool:
    """2 of 3 thresholds met: an active trader on the cusp. Worth re-checking
    at a fraction of the TTL instead of freezing with the zero-trade bots."""
    met = ((g.closed_trades >= scfg.min_closed_trades)
           + (g.win_rate >= scfg.min_win_rate)
           + (g.net_sol >= scfg.min_net_sol))
    return met == 2


def sensor_candidate(g: WalletGrade, scfg) -> bool:
    """Watch-only roster: useful signal, not copy-worthy yet."""
    if passes(g, scfg) or looks_farmed(g):
        return False
    return (near_miss(g, scfg)
            or (g.closed_trades >= 2 and g.net_sol > 0 and g.win_rate >= 0.5))


def hands_for(row: dict) -> str:
    """Hands grade for a STORED row — shared logic lives in models."""
    return hands_for_row(row)


def _mcap_short(mc: float | None) -> str:
    if not mc:
        return ""
    return (f", med-entry ${mc / 1e6:.1f}M" if mc >= 1e6
            else f", med-entry ${mc / 1e3:.0f}k")


def label_for(g: WalletGrade, via: str = "") -> str:
    tier = wallet_tier(g.net_sol, g.win_rate)
    tag = {"winner": "💰", "birdeye": "🐦", "launchwin": "🎓",
           "position": "🐳", "gmgn-smartmoney": "🧠",
           "gmgn-kol": "📣"}.get(via, "")
    hands = {"diamond": "💎", "paper": "🧻"}.get(g.hands, "")
    return (f"scout:{tier}{tag}{hands} {g.win_rate:.0%} wr, "
            f"{g.net_sol:+.1f} SOL, {g.closed_trades} trades"
            f"{_mcap_short(g.entry_mcap_med)}")


def sensor_label_for(g: WalletGrade, via: str = "") -> str:
    return "watch:" + label_for(g, via)


class Store:
    """data/tracked.json — the earned list. data/graded.json — everyone we've
    ever graded, so known losers are never re-graded before the TTL."""

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, TRACKED_FILE)
        self.graded_path = os.path.join(data_dir, GRADED_FILE)
        self.sensors_path = os.path.join(data_dir, SENSORS_FILE)
        self.slow_path = os.path.join(data_dir, SLOW_FILE)
        self.history_path = os.path.join(data_dir, GRADED_HISTORY_FILE)
        # cold attack F-1 (2026-09-21): a passive command beside the daemon
        # holds the book read-only — save()/history() write nothing. Its
        # snapshot of tracked/sensors/slow rolled the daemon's roster back
        # (last writer wins; the graded merge does not cover tracked.json).
        self.read_only = False
        self.wallets: dict[str, dict] = self._read(self.path)
        # Category 3 part 3: one roster row per wallet. The tier dicts
        # below stay the payload views; the roster says which tier a
        # wallet is in and why, and every tier change goes through
        # roster.move (the save reconciles and names anything missed).
        self.roster = roster_mod.Roster(data_dir)
        # Category 3 part 2: every wallet proposal and its one ending
        self.discovery = wallet_discovery.Ledger(data_dir)
        self.graded: dict[str, dict] = self._read(self.graded_path)
        self.sensors: dict[str, dict] = self._read(self.sensors_path)
        self.slow: dict[str, dict] = self._read(self.slow_path)
        self._sensor_cap: int | None = None
        self._early_bonus: bool = True     # roster ranking prefers earlier entries
        # slow-lane save-path enforcement, armed by adopt_slow_passers when
        # scout.slow_style_door is on (None/None = legacy: never pruned)
        self._slow_cap: int | None = None
        self._slow_gate = None             # row -> bool: may this seat stay?
        # entry-mcap merge (2026-08-11 overhaul B3, armed from
        # scout.preserve_entry_mcap by every cfg-holding caller): a re-grade
        # that computed NO entry profile keeps the stored one instead of
        # wiping it. False = legacy wipe, byte for byte.
        self._keep_entry_mcap = False
        # the bench (B1, armed from scout.bench_enabled by cfg-holding
        # callers): tier evictions on the save/add paths land there instead
        # of vanishing; a pass recorded anywhere is a comeback. None =
        # legacy drop-and-forget, byte for byte.
        self._bench: benchmod.Bench | None = None
        # cohort seat stamps (C5, armed from scout.cohort_tagging by
        # cfg-holding callers): seatings record seated_at + seat_origin
        # and record() keeps the sticky was_near breadcrumb, so the copy
        # ledger can stamp every leader's source cohort at write time.
        # False = no stamps, byte-identical rows.
        self._stamp_seats = False

    def _rank(self, row: dict) -> float:
        """Roster keep-priority: proven profit, tilted toward wallets that
        habitually enter cheap (earlier = more copyable upside)."""
        net = float(row.get("net_sol") or 0.0)
        if not self._early_bonus:
            return net
        return net * earliness_mult(row.get("entry_mcap_med"))

    @staticmethod
    def _read(path) -> dict:
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                pass
        return {}

    def save(self):
        if self.read_only:             # cold attack F-1: viewer never writes
            self.roster.read_only = True
            self.discovery.read_only = True
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        # merge-on-save: the daemon and a CLI one-shot (grade/scout) each
        # hold their own copy — per-wallet newest verdict wins, so neither
        # clobbers the other's fresh grades (in place: TraderDB holds a
        # live reference to this dict)
        for w, row in self._read(self.graded_path).items():
            mine = self.graded.get(w)
            if mine is None or row.get("at", 0) > mine.get("at", 0):
                self.graded[w] = row
        for w, row in self._read(self.sensors_path).items():
            if w in self.wallets:
                continue
            mine = self.sensors.get(w)
            if mine is None or row.get("at", 0) > mine.get("at", 0):
                self.sensors[w] = row
        for w, row in self._read(self.slow_path).items():
            if w in self.wallets:
                continue
            mine = self.slow.get(w)
            if mine is None or row.get("at", 0) > mine.get("at", 0):
                self.slow[w] = row
        for w in list(self.sensors):
            if w in self.wallets:
                del self.sensors[w]
        for w in list(self.slow):
            if w in self.wallets:      # fast roster owns it: no double-copy
                del self.slow[w]
        # slow-lane enforcement (2026-08-11 overhaul A3): this merge-read
        # loop restored `slow` from disk on EVERY save and nothing above or
        # below ever pruned it (sensors and graded both get capped) — which
        # is how 22 wallets sat in an 8-cap lane. When adopt_slow_passers
        # arms the gate (scout.slow_style_door), every save re-applies the
        # style door and the cap, so the current mismatches clean themselves
        # up on the next save; unarmed = legacy no-prune, byte for byte.
        if self._slow_gate is not None:
            for w in [w for w, row in self.slow.items()
                      if not self._slow_gate(row)]:
                del self.slow[w]
                if self._bench is not None:     # style-kicked = demoted (B1)
                    self._bench.add(w, "slow")
                self._demote(w, "slow-style-door")
        if self._slow_cap is not None and len(self.slow) > self._slow_cap:
            ranked = sorted(self.slow.items(),
                            key=lambda kv: kv[1].get("net_sol", 0),
                            reverse=True)
            keep = dict(ranked[:self._slow_cap])
            for w in self.slow:
                if w not in keep:               # cap-evicted = demoted (B1)
                    if self._bench is not None:
                        self._bench.add(w, "slow")
                    self._demote(w, "cap-evicted-slow")
            self.slow = keep
        if self._sensor_cap is not None and len(self.sensors) > self._sensor_cap:
            ranked = sorted(self.sensors.items(),
                            key=lambda kv: (kv[1].get("net_sol", 0),
                                            kv[1].get("closed_trades", 0)),
                            reverse=True)
            keep = dict(ranked[:self._sensor_cap])
            for w in self.sensors:
                if w not in keep:               # cap-evicted = demoted (B1)
                    if self._bench is not None:
                        self._bench.add(w, "sensors")
                    self._demote(w, "cap-evicted-sensor")
            self.sensors = keep
        # part 3: the roster must agree with the tier dicts after every
        # cap above; a difference no named site explained is moved here
        # and named "save-reconcile:*" (the daily line counts those)
        self.roster.reconcile(
            leader=self.wallets, sensor=self.sensors, slow=self.slow,
            bench=(self._bench.wallets if self._bench is not None else ()))
        if len(self.graded) > 5000:            # keep the freshest verdicts
            keep = dict(sorted(self.graded.items(),
                               key=lambda kv: kv[1].get("at", 0))[-5000:])
            # in place: TraderDB holds a live reference to this dict — a
            # rebind would freeze its tiers on the orphaned copy forever
            self.graded.clear()
            self.graded.update(keep)
        for path, payload in ((self.path, self.wallets),
                              (self.graded_path, self.graded),
                              (self.sensors_path, self.sensors),
                              (self.slow_path, self.slow)):
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, separators=(",", ":")))
            os.replace(tmp, path)
        if self._bench is not None:
            self._bench.save()      # batched: no-op unless something changed
        self.roster.save()          # batched too: no-op unless a row moved

    def _demote(self, wallet: str, rule: str) -> None:
        """A wallet leaving a Store tier: benched when the bench holds
        it (or will), else retired — through the one move function."""
        to = ("bench" if self._bench is not None and wallet in self._bench
              else "retired")
        self.roster.move(wallet, to, rule, by="store")

    def demote_leader_to_sensor(self, wallet: str, rule: str, *,
                                now: float | None = None) -> bool:
        """Part 4b: a leader whose copy grade fails keeps its seat as a
        SENSOR — still tracked, still counted in quorums, never booking an
        entry in its name — so its shadow marks keep scoring the way
        back. The tracked row moves whole; the roster names the rule.
        False when the wallet leads nothing."""
        row = self.wallets.pop(wallet, None)
        if row is None:
            return False
        label = str(row.get("label") or "")
        if not label.startswith("watch:"):
            label = "watch:" + label
        now = time.time() if now is None else float(now)
        self.sensors[wallet] = {**row, "at": now, "label": label}
        self.roster.move(wallet, "sensor", rule, by="store", now=now)
        return True

    def promote_sensor_to_leader(self, wallet: str, rule: str, *,
                                 max_wallets: int, now: float | None = None) -> bool:
        """The way back (part 4b): a sensor the copy grade demoted returns
        to leader with the rule named. Refused when the roster is full
        (the cap is `add`'s rule; a comeback never evicts a seat)."""
        row = self.sensors.get(wallet)
        if row is None or len(self.wallets) >= int(max_wallets):
            return False
        self.sensors.pop(wallet, None)
        label = str(row.get("label") or "")
        if label.startswith("watch:"):
            label = label[len("watch:"):]
        self.wallets[wallet] = {**{k: v for k, v in row.items() if k != "at"},
                                "label": label}
        self.roster.move(wallet, "leader", rule, by="store", now=now)
        return True

    def graded_recently(self, wallet: str, ttl_h: float) -> bool:
        row = self.graded.get(wallet)
        if not row:
            return False
        if row.get("near"):
            ttl_h /= 4                  # cusp wallets get re-checked sooner
        return time.time() - row.get("at", 0) < ttl_h * 3600

    def record(self, g: WalletGrade, passed: bool, via: str = "",
               near: bool = False):
        # first_via survives every regrade: `via` is the latest channel to
        # look, first_via is where the wallet actually came from — regrades
        # used to overwrite it and made source hit-rate studies unanswerable
        prev = self.graded.get(g.wallet) or {}
        first_via = prev.get("first_via") or prev.get("via") or via
        row = {"at": time.time(), "passed": passed,
               "via": via, "first_via": first_via,
               "near": near, **g.as_dict()}
        # entry-mcap merge (B3, audit 2026-08-10-grading §8): only run_scout's
        # grade_one ever computes an entry profile — imports, the ears, the
        # bench and revalidation demotions all record grades whose
        # entry_mcap_med is None, and this overwrite silently erased the
        # profile a discovery grade had paid for. Armed, a computed-nothing
        # re-grade keeps the stored value; a REAL new value still replaces.
        if self._keep_entry_mcap and row.get("entry_mcap_med") is None \
                and prev.get("entry_mcap_med") is not None:
            row["entry_mcap_med"] = prev["entry_mcap_med"]
        # C5 sticky near-miss breadcrumb (scout.cohort_tagging): the grade
        # that finally PASSES flips `near` off, but the seat stamp must
        # still know the wallet came through the watch candidate pool —
        # "newly-seated near-missers" are a plan cohort by definition.
        if self._stamp_seats and (prev.get("near") or prev.get("was_near")):
            row["was_near"] = True
        self.graded[g.wallet] = row
        self.roster.note_grade(g.wallet, ts=row["at"], passed=bool(passed),
                               via=via, numbers=roster_mod.grade_numbers(row))
        # bench landings (B1): ANY pass fully re-enters — a comeback toward
        # the adoption path, wherever the grade came from. A near-miss lands
        # in the watch-tier candidate pool (the `near` mark on this very
        # row is what A4's door consumes). Fails don't auto-bench here: the
        # explicit intake/demotion sites decide that, because record() also
        # runs BEFORE the sensor-seating decision in grade_one.
        if self._bench is not None:
            if passed:
                self._bench.promote(g.wallet, "roster")
            elif near:
                self._bench.promote(g.wallet, "watch")
        self.history({"ev": "grade", **self.graded[g.wallet]})

    def history(self, entry: dict) -> None:
        """Append one verdict event to the permanent history. Never raises —
        the live grading path must not depend on this file being writable."""
        if self.read_only:             # cold attack F-1: viewer never writes
            return
        try:
            with open(self.history_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(
                    {"t": time.time(), **entry},
                    separators=(",", ":"), default=str) + "\n")
        except (OSError, ValueError, TypeError):
            pass

    def add(self, g: WalletGrade, max_wallets: int, via: str = "",
            rule: str = "seat-leader"):
        was_sensor = g.wallet in self.sensors
        self.sensors.pop(g.wallet, None)
        was_benched = False
        if self._bench is not None:     # earning a seat is the bench's exit
            was_benched = self._bench.promote(g.wallet, "roster")
        row = {**g.as_dict(), "via": via, "label": label_for(g, via)}
        # C5 seat stamp (scout.cohort_tagging): record WHERE this seat came
        # from at the only moment the facts exist — the bench row it popped,
        # the via/first_via channel, the sticky was_near breadcrumb, or a
        # sensor seat it upgraded from. A wallet already seated keeps its
        # ORIGINAL stamp: re-adoption refreshes stats, not provenance.
        if self._stamp_seats:
            from . import cohort as cohort_mod
            prev_seat = self.wallets.get(g.wallet) or {}
            prevg = self.graded.get(g.wallet) or {}
            if prev_seat.get("seated_at"):
                row["seated_at"] = prev_seat["seated_at"]
                row["seat_origin"] = prev_seat.get("seat_origin", "other")
            else:
                row["seated_at"] = time.time()
                row["seat_origin"] = cohort_mod.seat_origin(
                    via, prevg.get("first_via"), was_benched,
                    was_sensor or bool(prevg.get("was_near")))
        self.wallets[g.wallet] = row
        prevg = self.graded.get(g.wallet) or {}
        self.roster.move(g.wallet, "leader", rule,
                         source=prevg.get("first_via") or via, by="store")
        self.roster.note_grade(g.wallet, ts=time.time(), passed=True, via=via,
                               numbers=roster_mod.grade_numbers(g))
        if len(self.wallets) > max_wallets:      # keep the best, drop the rest
            ranked = sorted(self.wallets.items(),
                            key=lambda kv: self._rank(kv[1]), reverse=True)
            keep = dict(ranked[:max_wallets])
            for w in self.wallets:
                if w not in keep:               # cap-evicted = demoted (B1)
                    if self._bench is not None:
                        self._bench.add(w, "roster")
                    self._demote(w, "cap-evicted-leader")
            self.wallets = keep
        self.save()

    def add_sensor(self, g: WalletGrade, max_sensors: int, via: str = "",
                   rule: str = "seat-sensor"):
        if g.wallet in self.wallets:
            return
        self._sensor_cap = max_sensors
        if self._bench is not None:     # a live tier seat ends the benching
            self._bench.promote(g.wallet, "sensor")
        self.sensors[g.wallet] = {**g.as_dict(), "via": via,
                                  "label": sensor_label_for(g, via),
                                  "at": time.time()}
        prevg = self.graded.get(g.wallet) or {}
        self.roster.move(g.wallet, "sensor", rule,
                         source=prevg.get("first_via") or via, by="store")
        if len(self.sensors) > max_sensors:
            ranked = sorted(self.sensors.items(),
                            key=lambda kv: (kv[1].get("net_sol", 0),
                                            kv[1].get("closed_trades", 0)),
                            reverse=True)
            keep = dict(ranked[:max_sensors])
            for w in self.sensors:
                if w not in keep:               # cap-evicted = demoted (B1)
                    if self._bench is not None:
                        self._bench.add(w, "sensors")
                    self._demote(w, "cap-evicted-sensor")
            self.sensors = keep
        self.save()


def apply_revalidation(row: dict, g: WalletGrade, scfg) -> str:
    """One re-grade against a tracked wallet's row (mutated in place).

    kept    — passes the full bar again: stats refreshed, strikes wiped
    strike  — below the bar but not bleeding: hysteresis, not execution
    demoted — bleeding hard, or a second strike: the spot is un-earned
    """
    # B3 (flag scout.preserve_entry_mcap, audit 2026-08-10-grading §8):
    # revalidate never computes early_entry_mcap, so this update wiped
    # entry_mcap_med to None on EVERY re-check — 152/152 roster rows had
    # lost their profile and the earliness multiplier sat at a permanent
    # 1.0 (A1/A2's honest mcap never reached roster ranking). Armed, a
    # re-grade that computed no entry profile PRESERVES the stored value;
    # off = the legacy wipe, byte for byte.
    kept_mcap = row.get("entry_mcap_med")
    row.update(g.as_dict())
    if bool(getattr(scfg, "preserve_entry_mcap", False)) \
            and row.get("entry_mcap_med") is None and kept_mcap is not None:
        row["entry_mcap_med"] = kept_mcap
    row["revalidated_at"] = time.time()
    row["label"] = label_for(g, row.get("via", ""))
    if passes(g, scfg):
        row["strikes"] = 0
        return "kept"
    if g.net_sol <= BLEED_SOL:
        return "demoted"
    row["strikes"] = row.get("strikes", 0) + 1
    return "demoted" if row["strikes"] >= scfg.demote_strikes else "strike"


async def revalidate(cfg, rpc: Rpc, store: Store,
                     progress=None, audit=None) -> list[tuple[str, str, str]]:
    """Tracked wallets must KEEP earning their spot: re-grade everyone past
    the revalidation age at winner-channel depth. Wallet performance decays
    in hours (measured: an A-tier pass went cold within 4h) and a stale list
    feeds the copy engine losses. Returns [(wallet, action, label)]."""
    scfg = cfg.scout
    say = progress or (lambda *_: None)
    audit = audit or NullAudit()
    # B3: revalidation is the wipe site the audit measured — arm the merge
    store._keep_entry_mcap = bool(getattr(scfg, "preserve_entry_mcap", False))
    # C5: seatings record their provenance while cohort tagging is on
    store._stamp_seats = bool(getattr(scfg, "cohort_tagging", False))
    # B1: demotions land on the bench (None when scout.bench_enabled is off)
    store._bench = benchmod.for_cfg(cfg)
    store.roster.audit = audit
    now = time.time()
    pool = revalpool.for_cfg(cfg)
    eff_h = (pool.effective_reval_h(scfg.revalidate_after_h,
                                    len(store.wallets))
             if pool else float(scfg.revalidate_after_h))
    if pool and eff_h > float(scfg.revalidate_after_h):
        say(f"⏲ reval interval stretched {scfg.revalidate_after_h}h→"
            f"{eff_h:.0f}h — {len(store.wallets)} wallets must fit the "
            f"month-paced key rations")
    due = [w for w, row in store.wallets.items()
           if now - row.get("revalidated_at", row.get("graded_at", 0))
           > eff_h * 3600]
    out: list[tuple[str, str, str]] = []
    cache = walletcache.for_cfg(cfg)
    # C1 (scout.master_grading_governor): every grading line shares one
    # 100k/day budget. Roster re-checks are the TOP priority line — they
    # shed last, so a refusal here means the whole day is truly spent.
    gov = gradegovernor.for_cfg(cfg)
    for w in due:
        if gov is not None and not gov.allow("roster"):
            say("⛔ master grading governor: day ration spent — roster "
                "re-checks resume when the hourly allowance re-accrues")
            break
        depth = scfg.swaps_per_wallet * 2
        # same 30-day ruler as grading — revalidating a tracked wallet on a
        # 3-day window would demote every patient trader we just admitted
        grpc = (pool.pick() if pool else None) or rpc
        # charged per call SENT, as the walk sends it (Category 3 part 1)
        with (gov.walk("roster", grpc) if gov is not None
              else contextlib.nullcontext()):
            events = await wallet_history(grpc, w, depth, max_tx=depth + 10,
                                          max_age_s=30 * 86400, cache=cache)
        g = grade(events, w)
        row = store.wallets[w]
        row["size_class"] = wallet_class(events)
        action = apply_revalidation(row, g, scfg)
        out.append((w, action, row["label"]))
        store.history({"ev": "revalidate", "action": action,
                       **g.as_dict()})
        audit.write(
            "scout", "revalidate",
            wallet=w,
            decision=action,
            reason=row.get("via", ""),
            evidence=wallet_grade_snapshot(g, events),
        )
        say(f"revalidate {w[:6]}…: {g.closed_trades}cl {g.win_rate:.0%} "
            f"{g.net_sol:+.2f} SOL → {action}")
        if action == "demoted":
            del store.wallets[w]
            store.record(g, False, row.get("via", ""), near=near_miss(g, scfg))
            if store._bench is not None:
                # B1: demotion stops being a one-way door — the wallet keeps
                # a scheduled re-test on the bench. Benched even when the
                # demoting grade reads `near`: a demotion outranks the
                # watch-pool landing (its own bench re-test can still route
                # it there in 3-4 days). B2: a career wallet (stored history
                # proves net ≥ +10 SOL over ≥ 30 closes lifetime) arrives
                # tagged veteran — never dropped, never anything harsher.
                store._bench.add(w, "roster",
                                 veteran=career.is_career(cfg, w,
                                                          cache=cache))
            store._demote(w, "revalidate-demoted")
    if due:
        store.save()
    return out


BENCH_SWEEP_CHUNK = 25          # per-sweep ceiling: with a 15-min loop this
                                # paces ~2,400/day max — the persisted daily
                                # ration (scout.bench_grades_per_day) binds
                                # long before it, so a post-downtime backlog
                                # never becomes one giant sweep


async def bench_sweep(cfg, store: Store, progress=None, audit=None,
                      limit: int | None = None) -> dict:
    """Re-test due benched wallets (B1, plan item 1). Returns counts.

    Landing after a re-test:
      full pass  -> the EXISTING adoption path: record() lands passed=True
                    in graded.json and pops the bench row (comeback); the
                    adoption sweeps seat it next scout cycle under the
                    unchanged bars + insider screen (import/dune first_via
                    rows keep their stricter A-bar in adopt_import_passers).
      near-miss  -> the watch-tier candidate pool: record() lands the
                    `near` mark A4's door consumes, bench row pops.
      fail       -> stays benched; strike counted (10 straight -> monthly).

    Spend rides ONLY the reval-pool spare keys (revalpool claim/ration
    machinery) under the bench's own persisted daily ration — governor,
    not meter (house rule): pool dry or ration spent = the sweep stops.
    It NEVER rides the paid key; the plan's priority order sheds the bench
    before roster re-checks by construction (revalpool rations first).
    Benched wallets get no tracking/streaming/votes — nothing here touches
    the tracker; only graded.json rows and the bench file move."""
    scfg = cfg.scout
    say = progress or (lambda *_: None)
    audit = audit or NullAudit()
    out = {"checked": 0, "passed": 0, "near": 0, "failed": 0}
    b = benchmod.for_cfg(cfg)
    if b is None:
        return out
    store._bench = b
    store.roster.audit = audit
    store.discovery.audit = audit
    ledger = store.discovery
    store._keep_entry_mcap = bool(getattr(scfg, "preserve_entry_mcap", False))
    # C5: seatings record their provenance while cohort tagging is on
    store._stamp_seats = bool(getattr(scfg, "cohort_tagging", False))
    pool = revalpool.for_cfg(cfg)
    if pool is None:
        say("bench: no spare-key pool (grade.spare_keys=0) — sweep idles, "
            "the paid key is never an option here")
        return out
    now = time.time()
    per_day = int(getattr(scfg, "bench_grades_per_day", 400) or 0)
    ration = b.ration_left(per_day, now)
    chunk = min(ration, BENCH_SWEEP_CHUNK if limit is None else int(limit))
    if chunk <= 0:
        return out
    due = b.due(now, limit=chunk)
    cache = walletcache.for_cfg(cfg)
    # C1: the bench rides the master governor one rung below roster
    # re-checks — it goes quiet before they do, never after
    gov = gradegovernor.for_cfg(cfg)
    props = {w: ledger.propose(w, "bench", via="bench") for w in due}
    for w in due:
        if gov is not None and not gov.allow("bench"):
            say("bench: master grading governor out of ration — sweep "
                "waits for the allowance to re-accrue")
            for left in due[due.index(w):]:   # stays benched, own clock
                ledger.settle(props[left], "dropped", "governor")
            break
        grpc = pool.pick()
        if grpc is None:
            say("bench: spare-key rations dry — sweep waits for tomorrow")
            for left in due[due.index(w):]:
                ledger.settle(props[left], "dropped", "spare-pool-dry")
            break
        depth = scfg.swaps_per_wallet * 2
        # charged per call SENT, as the walk sends it (Category 3 part 1)
        with (gov.walk("bench", grpc) if gov is not None
              else contextlib.nullcontext()):
            events = await wallet_history(grpc, w, depth, max_tx=depth + 10,
                                          max_age_s=30 * 86400, cache=cache)
        g = grade(events, w)
        ok = passes(g, scfg)
        near = near_miss(g, scfg)
        veteran = bool(b.wallets.get(w, {}).get("veteran"))
        b.spend(1, now=time.time())     # persisted BEFORE the verdict lands
        store.record(g, ok, "bench", near=near)   # pops the row on pass/near
        ledger.settle(props[w], "graded",
                      "passed" if ok else "near-miss" if near else "below-bar",
                      passed=ok)
        row_g = store.graded.get(g.wallet)
        if row_g is not None:
            row_g["size_class"] = wallet_class(events)
        if ok:
            out["passed"] += 1
        elif near:
            out["near"] += 1
        else:
            # B2 veteran rule: a career wallet failing its re-test STAYS on
            # the bench tagged veteran — the strike clock still runs (10
            # straight = monthly cadence, which is still the bench, never a
            # drop), and the brief surfaces the benched veterans
            if not veteran and career.is_career(cfg, w, cache=cache):
                b.tag_veteran(w)
                veteran = True
            b.fail(w)
            out["failed"] += 1
        out["checked"] += 1
        audit.write(
            "scout", "bench-regrade",
            wallet=w,
            decision="pass" if ok else "near" if near else "fail",
            reason="bench-due",
            evidence={"veteran": veteran,
                      **wallet_grade_snapshot(g, events)},
        )
        say(f"bench {w[:6]}…: {g.closed_trades}cl {g.win_rate:.0%} "
            f"{g.net_sol:+.2f} SOL → "
            + ("comeback (adoption path)" if ok else
               "watch pool" if near else "stays benched"))
    if out["checked"]:
        store.save()
    b.save()
    ledger.flush()
    return out


async def run_scout(cfg, rpc: Rpc, pair_addrs: list[str], store: Store,
                    progress=None,
                    winners: list[Token] | None = None,
                    launch_buyers: list[str] | None = None,
                    audit=None
                    ) -> list[WalletGrade]:
    """Discover (winner-sellers first, hot-pair signers as padding) -> grade
    (parallel) -> persist. Known wallets inside the regrade TTL are skipped,
    so every run spends its budget on new blood."""
    scfg = cfg.scout
    say = progress or (lambda *_: None)
    audit = audit or NullAudit()
    screener = insider.Screener(cfg)
    store._early_bonus = bool(getattr(scfg, "early_profile_bonus", True))
    # B3 (scout.preserve_entry_mcap): record() must not wipe a stored entry
    # profile when a path that never computes one re-grades the wallet
    store._keep_entry_mcap = bool(getattr(scfg, "preserve_entry_mcap", False))
    # C5: seatings record their provenance while cohort tagging is on
    store._stamp_seats = bool(getattr(scfg, "cohort_tagging", False))
    # B1 (scout.bench_enabled): judged-and-rejected wallets and tier
    # evictions keep a scheduled re-test instead of vanishing
    store._bench = benchmod.for_cfg(cfg)
    store.roster.audit = audit
    store.discovery.audit = audit
    ledger = store.discovery
    # flag-gated (scout.grade_live_sol_price): entry-mcap conversions use
    # the live SOL/USD the app already maintains, one read per run — the
    # daemon's price marks keep sources' cache warm. None = legacy $160.
    live_solp: float | None = None
    if bool(getattr(scfg, "grade_live_sol_price", False)):
        live_solp = (await S.sol_price()) or None
    # flag-gated (scout.grade_real_supply): entry-mcap uses each mint's
    # REAL supply where the disk already knows it (supply book, harvested
    # from radar snapshots); pump.fun's 1e9 only for …pump mints; unknown
    # supply resolves nothing. None = legacy blanket 1e9.
    supply_of = None
    if bool(getattr(scfg, "grade_real_supply", False)):
        book = supplybook.for_dir(getattr(cfg, "data_dir", "data"))
        book.harvest_radar(os.path.join(getattr(cfg, "data_dir", "data"),
                                        "radar.json"))
        book.save()
        supply_of = book.supply_for
    via: dict[str, str] = {}
    cands: list[str] = []
    # wide grader (alchemy key 4, approved 2026-07-11): overflow candidates
    # ride a free key, so grading throughput stops being capped by the hos
    # credit pool - same channels, same bar, just more of the funnel graded
    _alch = getattr(cfg, "alchemy", None)
    _wide_url = getattr(_alch, "grader_url", "") or ""
    wide_n = int(getattr(scfg, "wide_per_run", 0) or 0) if _wide_url else 0
    budget = scfg.grade_per_run + wide_n
    # C2 (scout.grade_on_spares): discovery grading walks ride the
    # reval-pool spare keys (free Helius — the gTFA fast path still
    # applies) with the Alchemy grader key as overflow (classic walk).
    # The paid key is NEVER routine for discovery work: pool dry and no
    # overflow = the wallet sheds instead. Off = today's routing exactly.
    spares = bool(getattr(scfg, "grade_on_spares", False))
    spare_pool = revalpool.for_cfg(cfg) if spares else None
    # 2026-07-31: metered for VISIBILITY — this rode grader_url uncounted
    # before (day_call_budget defaulted to 0). Alchemy bills CU, not calls;
    # budget is deliberately generous (see config.yaml alchemy: comment) so
    # it never binds and pushes wide-grading traffic onto the public RPC.
    # C2 builds it even at wide_per_run 0: it is the spares' overflow rung.
    wide_rpc = Rpc(
        _wide_url,
        day_call_budget=int(getattr(
            _alch, "grader_wide_day_call_budget", 0) or 0),
        persist_path=os.path.join(getattr(cfg, "data_dir", "data"),
                                  "alchemy-grader-wide-spent.json"),
    ) if (wide_n or (spares and _wide_url)) else None
    if winners:
        say(f"hunting profit-takers on {len(winners)} recent winner(s): "
            + ", ".join(t.symbol for t in winners))
        for w in await discover_sellers(rpc, winners, scfg.txs_per_winner,
                                        progress):
            via[w] = "winner"
            cands.append(w)
    if launch_buyers and len(cands) < budget:
        # nominated by the launch tape: they bought a token BEFORE it
        # graduated — early pickers, a profile winner-sellers can't surface
        fresh = [w for w in launch_buyers if w not in via]
        if fresh:
            say(f"{len(fresh)} early buyer(s) of graduated launches nominated")
        for w in fresh:
            via[w] = "launchwin"
            cands.append(w)
    global _last_birdeye
    if (S.BIRDEYE_KEY and len(cands) < budget
            and time.time() - _last_birdeye > scfg.birdeye_every_min * 60):
        _last_birdeye = time.time()
        bd = list(await S.birdeye_gainers())
        if winners:                        # their view of our freshest winner
            bd += await S.birdeye_top_traders(winners[0].mint)
        fresh = [w for w in bd if w not in via]
        say(f"birdeye nominates {len(fresh)} wallet(s) — chain grader decides")
        for w in fresh:
            # birdeye surfaces BIG gainers — position traders whose round
            # trips don't exist on the 3-day scalper ruler (0/9 all-time on
            # it). They get the 30-day ruler and grade-only status instead.
            via[w] = "position"
            cands.append(w)
    global _last_gmgn
    gcfg = getattr(cfg, "gmgn", None)
    if (getattr(gcfg, "enabled", False) and len(cands) < budget
            and time.time() - _last_gmgn > scfg.gmgn_every_min * 60):
        _last_gmgn = time.time()
        gmgn_refused: list = []
        rows = await S.gmgn_track_wallets(gcfg, refused=gmgn_refused)
        for w, src, why in gmgn_refused:      # part 2: a rule's no is a row
            ledger.propose_and_settle(w, roster_mod.source_of_via(src),
                                      "refused", why, via=src)
        fresh = [(w, src) for w, src in rows if w not in via]
        say(f"gmgn nominates {len(fresh)} smart/KOL wallet(s) — "
            "chain grader decides")
        for w, src in fresh:
            via[w] = src
            cands.append(w)
    if pair_addrs and len(cands) < budget:
        say(f"padding with traders on {len(pair_addrs)} hot pairs…")
        for w in await discover(rpc, pair_addrs, scfg.traders_per_pair,
                                progress):
            if w not in via:
                via[w] = "hot-pair"
                cands.append(w)
    skipped = 0
    # part 2: one proposal row per nomination; a known wallet is refused
    # (named), the tail past the run budget is dropped (named), and the
    # rest end in grade_one — nothing leaves without an ending
    props: dict[str, dict] = {}
    for w in cands:
        props[w] = ledger.propose(w, roster_mod.source_of_via(via.get(w)),
                                  via=via.get(w, ""))
        known = w in store.wallets or store.graded_recently(
            w, scfg.regrade_after_h)
        skipped += int(known)
        audit.write(
            "scout", "nomination",
            wallet=w,
            decision="skip" if known else "grade",
            reason="already-known" if known else via.get(w, ""),
            evidence={"via": via.get(w, ""),
                      "already_tracked": w in store.wallets},
        )
        if known:
            ledger.settle(props[w], "refused",
                          "already-tracked" if w in store.wallets
                          else "graded-recently")
    fresh_cands = [w for w in cands
                   if w not in store.wallets
                   and not store.graded_recently(w, scfg.regrade_after_h)]
    for w in fresh_cands[budget:]:
        ledger.settle(props[w], "dropped", "over-budget")
    cands = fresh_cands[: budget]
    wide_set = set(cands[scfg.grade_per_run:])
    say(f"grading {len(cands)} candidates in parallel "
        f"({skipped} already known)…")

    sem = asyncio.Semaphore(GRADE_PARALLEL)
    done = 0
    # C1 (scout.master_grading_governor): discovery grading shares the one
    # day budget. Line mapping: the hunt (winner-sellers, launch buyers,
    # hot-pair padding) sheds before nothing else here does; every list-fed
    # nomination (gmgn smart/KOL, birdeye) rides the "lists" line.
    gov = gradegovernor.for_cfg(cfg)

    async def grade_one(w: str) -> WalletGrade | None:
        nonlocal done
        line = ("hunt" if via.get(w) in ("winner", "launchwin", "hot-pair")
                else "lists")
        if gov is not None and not gov.allow(line):
            audit.write("scout", "nomination", wallet=w, decision="skip",
                        reason="grading-governor",
                        evidence={"line": line, "via": via.get(w, "")})
            _park_dropped(store, w, "governor", via.get(w, ""))
            ledger.settle(props[w], "dropped", "governor",
                          evidence={"line": line, "retry": "bench-next-day"})
            done += 1
            say(f"[{done}/{len(cands)}] {w[:6]}… ({via.get(w, '?')}) "
                f"shed by the master grading governor ({line})")
            return None
        # a winner-seller or graduated-launch buyer earned a deeper read:
        # same bar, enough sample to judge a selective trader (2 closed
        # in 20 swaps ≠ evidence)
        slow = via.get(w) == "position"
        depth = scfg.swaps_per_wallet * (
            3 if slow or via.get(w) in ("winner", "launchwin") else 2)
        async with sem:
            # 30-day horizon for EVERYONE: a 3-day ruler only measures
            # hyperactive bots — patient traders' round-trips simply didn't
            # exist on it (2026-07-11 false-negative experiment)
            grpc = wide_rpc if w in wide_set else rpc
            if spares:
                # C2: spare rung first, alchemy overflow second, the paid
                # key NEVER — discovery is not roster-priority work, so a
                # dry pool sheds the wallet (plan §7 last-resort rule)
                grpc = (spare_pool.pick() if spare_pool else None) or wide_rpc
                if grpc is None:
                    audit.write("scout", "nomination", wallet=w,
                                decision="skip", reason="spare-pool-dry",
                                evidence={"via": via.get(w, "")})
                    _park_dropped(store, w, "spare-pool-dry",
                                  via.get(w, ""))
                    ledger.settle(props[w], "dropped", "spare-pool-dry",
                                  evidence={"retry": "bench-next-day"})
                    done += 1
                    say(f"[{done}/{len(cands)}] {w[:6]}… "
                        f"({via.get(w, '?')}) shed — spare grading keys "
                        f"dry, the paid key is never routine")
                    return None
            # charged per call SENT, as the walk sends it (Category 3
            # part 1): a warm wallet costs one call, not the old 30
            with (gov.walk(line, grpc) if gov is not None
                  else contextlib.nullcontext()):
                events = await wallet_history(
                    grpc, w, depth, max_tx=depth + 10,
                    max_age_s=30 * 86400,
                    cache=walletcache.for_cfg(cfg))
        g = grade(events, w)
        # early-entry profile: how cheap does this wallet typically get in?
        g.entry_mcap_med = early_entry_mcap(events, screener, solp=live_solp,
                                            supply_of=supply_of)
        # position wallets are grade-only: their tiers feed the smart-money
        # signals, but the copy lane's 6h exits would scratch a day-scale
        # thesis every time — no roster spot until a position lane exists
        ok = passes(g, scfg) and not slow
        # insider screen: a passing record earns a LEADER spot only if it
        # isn't a manufactured insider book. Walk the wallet's own funder
        # (best-effort, one hop) so the lineage check can fire; run only for
        # bar-passers (cheap gate ordering).
        verdict = "clean"
        if ok and screener.enabled:
            funder = None
            try:
                funder = await funding_source(grpc, w)
            except Exception:
                funder = None
            verdict, vdetail = screener.verdict(w, events=events,
                                                wallet_funder=funder)
        near = near_miss(g, scfg)
        store.record(g, ok and not insider.is_reject(verdict),
                     via.get(w, ""), near=near)
        # market-structure spec §1: size identity rides every grade record
        row_g = getattr(store, "graded", {}).get(g.wallet)
        if row_g is not None:
            row_g["size_class"] = wallet_class(events)
            if verdict != "clean":
                insider.stamp(row_g, verdict, vdetail)
        rostered = ok and verdict == "clean"
        if rostered:
            store.add(g, scfg.max_wallets, via.get(w, ""), rule="grade-pass")
        elif ok and insider.is_sensor_only(verdict):
            # sniper: an informative eye we can never fill behind — sensor,
            # never a leader
            store.add_sensor(g, scfg.max_sensors, via.get(w, ""),
                             rule="sensor-insider-only")
        elif not ok and (sensor_candidate(g, scfg)
                         or (slow and passes(g, scfg))):
            store.add_sensor(g, scfg.max_sensors, via.get(w, ""),
                             rule=("sensor-position-grade" if slow
                                   else "sensor-near-miss"))
        # bench intake (B1): a wallet that failed the bar and seated no tier
        # keeps a scheduled re-test instead of vanishing. Near-misses are
        # NOT benched — they live in the watch-tier candidate pool (the
        # `near` mark A4's door consumes), and benched wallets are barred
        # from watch seats, so benching them would starve the very pool
        # they feed. Bar-passers rejected by the insider screen aren't
        # bench material either: they didn't fail grading, the screen
        # holds its own line at every adoption.
        if (store._bench is not None and not passes(g, scfg) and not near
                and g.wallet not in store.wallets
                and g.wallet not in store.sensors
                and g.wallet not in store.slow):
            store._bench.add(g.wallet, "grade")
            store.roster.move(g.wallet, "bench", "grade-fail-benched",
                              source=via.get(w, ""), by="store")
        decision = ("track" if rostered else
                    "reject" if ok and insider.is_reject(verdict) else
                    "sensor" if g.wallet in store.sensors else
                    "reject")
        reason = ("passed" if rostered else
                  verdict if ok and verdict != "clean" else
                  "position-grade-only" if slow and passes(g, scfg) else
                  "near-miss" if g.wallet in store.sensors else
                  "below-bar")
        audit.write(
            "scout", "grade",
            wallet=w,
            decision=decision,
            reason=reason,
            evidence={"via": via.get(w, ""),
                      **wallet_grade_snapshot(g, events)},
        )
        ledger.settle(props[w], "graded", reason, passed=passes(g, scfg))
        done += 1
        say(f"[{done}/{len(cands)}] {w[:6]}… ({via.get(w, '?')}) "
            f"{g.closed_trades} closed, "
            f"{g.win_rate:.0%} wr, {g.net_sol:+.2f} SOL "
            f"{'→ TRACKING 🧠' if ok else '→ SENSOR 👁' if g.wallet in store.sensors else ''}")
        return g

    grades = [g for g in await asyncio.gather(*(grade_one(w) for w in cands))
              if g is not None]        # None = shed by the master governor
    # per-cycle adoption ceiling (0 = no ceiling — the legacy code never
    # counted adoptions either; the old 1-2/cycle pace was the loop shape,
    # not a number). One budget spans both adoption sweeps.
    per_cycle = int(getattr(scfg, "adopt_per_cycle", 0) or 0)
    seats = per_cycle if per_cycle > 0 else None
    adopted = adopt_import_passers(store, scfg, say=say, audit=audit,
                                   screen=screener, limit=seats)
    if seats is not None:
        seats = max(0, seats - adopted)
    adopt_graded_passers(store, scfg, say=say, audit=audit, screen=screener,
                         limit=seats)
    adopt_slow_passers(store, scfg, say=say, audit=audit, screen=screener)
    sweep_roster_insiders(store, scfg, say=say, audit=audit, screen=screener)
    store.save()
    ledger.flush()
    return grades


def _park_dropped(store: Store, wallet: str, why: str, via: str) -> None:
    """Category 3 part 2: a wallet the governor (or a dry key pool)
    shed is not lost — it is parked on the bench with a NEXT-DAY clock
    and re-proposed by the bench sweep. No bench (flag off) = today's
    drop-and-forget, byte for byte."""
    b = getattr(store, "_bench", None)
    if b is None or wallet in store.wallets or wallet in store.sensors \
            or wallet in store.slow:
        return
    now = time.time()
    b.add(wallet, why, now=now, next_due=now + 86400.0)
    store.roster.move(wallet, "bench", f"dropped-{why}", source=via,
                      by="store")


IMPORT_VIAS = ("import", "tg-ear")
                                        # batch-graded nomination channels:
                                        # wallet files and the TG/Cielo ears
                                        # ride the same adoption path (the
                                        # chain grader already judged)


def _is_import_via(row: dict) -> bool:
    """Batch-graded channels also include the weekly Dune pulls, whose
    provenance tags are dated (`dune-YYYYMMDD`) — prefix-match so every
    future batch qualifies without enumeration. `first_via` is checked
    too: a later regrade flips `via` to the newest channel to look, but
    the wallet still came from the batch drop and keeps its claim."""
    for v in (row.get("via"), row.get("first_via")):
        if v in IMPORT_VIAS or (isinstance(v, str)
                                and v.startswith("dune-")):
            return True
    return False


def ear_candidates(path: str, store: Store, regrade_after_h: float,
                   cap: int) -> list[str]:
    """Never-judged wallets from the bridge's ear-ungraded export.

    The file is newest-first; junk lines and anything the scout already
    knows (roster or fresh grade) are dropped, so every slot in `cap` is
    spent on genuinely new blood."""
    try:
        with open(path, encoding="utf-8") as fh:
            rows = [ln.strip() for ln in fh]
    except OSError:
        return []
    out: list[str] = []
    for w in rows:
        if not w or len(w) < 30 or w.startswith("#"):
            continue
        if w in store.wallets or store.graded_recently(w, regrade_after_h):
            continue
        out.append(w)
        if len(out) >= cap:
            break
    return out


def slow_candidate(row: dict, scfg) -> bool:
    """Day-scale trader worth copying with day-scale exits.

    Slow = patient closed round-trips (median hold) OR meaningful moonbag
    keeping (bags) — the two ways patience shows up on chain. The normal
    profit bar still applies, recomputed from the row's own stats because
    position-channel rows carry passed=False by design (grade-only until a
    slow lane existed; it exists now)."""
    closed = int(row.get("closed_trades") or 0)
    wins = int(row.get("wins") or 0)
    net = float(row.get("net_sol") or 0.0)
    wr = wins / closed if closed else 0.0
    bar = (closed >= scfg.min_closed_trades and wr >= scfg.min_win_rate
           and net >= scfg.min_net_sol)
    if not bar:
        return False
    patient = (float(row.get("median_hold_min") or 0.0)
               >= float(getattr(scfg, "slow_min_hold_min", 180)))
    baggy = (int(row.get("bags_held") or 0)
             >= int(getattr(scfg, "slow_min_bags", 2)))
    if bool(getattr(scfg, "slow_style_door", False)):
        # style door (flag-gated, 2026-08-11 overhaul A3): bags evidence
        # alone certified 24-second scalpers as day-scale traders — 14 of
        # the lane's 22 seats, 8 with sub-5-minute median holds, copied on
        # a 72h clock (audit 2026-08-10-grading §4). Bags still count as
        # patience evidence, but only when the wallet's own CLOSED record
        # isn't scalper-speed (existing fields; no new metric).
        baggy = baggy and (float(row.get("median_hold_min") or 0.0)
                           >= float(getattr(scfg, "slow_bag_min_hold_min",
                                            30)))
    return patient or baggy


def adopt_slow_passers(store: Store, scfg, say=None, audit=None,
                       screen=None) -> int:
    """Fill the slow roster (data/slow-tracked.json) from graded evidence.

    Separate small roster: the fast roster keeps its 40 slots, and a wallet
    the fast lane already copies never joins (its entries would double-fire).
    Full-roster floor skip mirrors adopt_import_passers — the adopt/evict
    churn lesson from 2026-07-14."""
    say = say or (lambda *_: None)
    audit = audit or NullAudit()
    cap = int(getattr(scfg, "slow_max_wallets", 8))
    if bool(getattr(scfg, "slow_style_door", False)):
        # arm the save-path enforcement: from here on every Store.save()
        # re-applies the style door + cap to the slow lane (the one-time
        # cleanup of today's over-cap scalper seats rides the next save)
        store._slow_cap = cap
        store._slow_gate = lambda row: slow_candidate(row, scfg)
    adopted = 0
    for w, row in list(getattr(store, "graded", {}).items()):
        if w in store.wallets or w in store.slow:
            continue
        if not slow_candidate(row, scfg):
            continue
        # a slow leader is still a leader — insider records don't ride the
        # slow roster either (snipers can't be slow-copied: they scalp)
        if insider.is_reject(_screen_for_adopt(store, w, row, screen, audit,
                                               say, "slow")) or \
                insider.is_sensor_only(insider.fresh_verdict(row) or "clean"):
            continue
        net = float(row.get("net_sol") or 0.0)
        if len(store.slow) >= cap:
            floor = min((float(v.get("net_sol") or 0.0)
                         for v in store.slow.values()), default=0.0)
            if net <= floor:
                continue
        # C5 seat stamp (scout.cohort_tagging): a slow-lane seat is a seat
        # — same provenance rules as Store.add, original stamp preserved
        _stamp = {}
        if getattr(store, "_stamp_seats", False):
            from . import cohort as cohort_mod
            _prev_seat = store.slow.get(w) or {}
            if _prev_seat.get("seated_at"):
                _stamp = {"seated_at": _prev_seat["seated_at"],
                          "seat_origin": _prev_seat.get("seat_origin",
                                                        "other")}
            else:
                _stamp = {"seated_at": time.time(),
                          "seat_origin": cohort_mod.seat_origin(
                              row.get("via"), row.get("first_via"), False,
                              bool(row.get("was_near")))}
        store.slow[w] = {**row, **_stamp, "wallet": w, "at": time.time(),
                         "label": "slow:" + label_for(
                             WalletGrade(wallet=w,
                                         closed_trades=int(row.get("closed_trades") or 0),
                                         wins=int(row.get("wins") or 0),
                                         net_sol=net,
                                         # hands marker in the label must be
                                         # faithful — a partial reconstruction
                                         # reads 🧻 for a bag-holder
                                         best_multiple=float(row.get("best_multiple") or 0.0),
                                         bags_held=int(row.get("bags_held") or 0)),
                             row.get("via", ""))}
        store.roster.move(w, "slow", "adopt-slow",
                          source=row.get("first_via") or row.get("via"),
                          by="store")
        if len(store.slow) > cap:
            ranked = sorted(store.slow.items(),
                            key=lambda kv: kv[1].get("net_sol", 0),
                            reverse=True)
            keep = dict(ranked[:cap])
            for lost in store.slow:
                if lost not in keep:
                    store._demote(lost, "cap-evicted-slow")
            store.slow = keep
        if w not in store.slow:
            continue
        adopted += 1
        audit.write("scout", "adopt-slow", wallet=w, decision="track",
                    reason="slow-candidate",
                    evidence={"net_sol": net,
                              "median_hold_min": row.get("median_hold_min"),
                              "bags_held": row.get("bags_held"),
                              "via": row.get("via", "")})
        say(f"🐢 slow trader {w[:6]}… joins the slow roster "
            f"({store.slow[w]['label']})")
    return adopted


def _screen_for_adopt(store: Store, w: str, row: dict, screen, audit,
                      say, lane: str) -> str:
    """Insider verdict for a wallet about to be adopted as a LEADER.

    Cache-only (no RPC) — the lineage check needs a funder walk we don't do
    in the sync adopt path, so this catches rings and snipers. A stored fresh
    verdict is reused; a new one is stamped so the wallet isn't re-screened
    every scout cycle. Returns the verdict string."""
    if screen is None or not getattr(screen, "enabled", False):
        return "clean"
    cached = insider.fresh_verdict(row)
    if cached is not None:
        return cached
    verdict, detail = screen.verdict(w)
    insider.stamp(row, verdict, detail)
    if verdict != "clean":
        audit.write("scout", "insider-screen", wallet=w, decision="reject",
                    reason=verdict,
                    evidence={"lane": lane, "via": row.get("via", ""), **detail})
        say(f"⛔ {lane} candidate {w[:6]}… screened out: {verdict}")
    return verdict


def adopt_import_passers(store: Store, scfg, say=None, audit=None,
                         screen=None, limit: int | None = None) -> int:
    """Import-channel passers with an A-tier-or-better record earn roster
    spots through the SAME Store.add path as discovery passers - same cap,
    same 6h revalidation, same demotion (approved 2026-07-11). Runs inside
    the daemon's scout loop, so there is no CLI-vs-daemon state race.
    `limit` caps adoptions this run (scout.adopt_per_cycle; None = no cap,
    the legacy behavior)."""
    say = say or (lambda *_: None)
    audit = audit or NullAudit()
    adopted = 0
    for w, row in list(getattr(store, "graded", {}).items()):
        if limit is not None and adopted >= limit:
            break
        if (not row.get("passed") or not _is_import_via(row)
                or w in store.wallets):
            continue
        closed = int(row.get("closed_trades") or 0)
        wins = int(row.get("wins") or 0)
        net = float(row.get("net_sol") or 0.0)
        wr = wins / closed if closed else 0.0
        if not (net >= 3.0 and wr >= 0.6):       # A tier or better
            continue
        if len(store.wallets) >= int(scfg.max_wallets):
            # full roster: a candidate at-or-below the floor would be
            # adopted and instantly cap-evicted by Store.add — every scout
            # run, forever (measured: 53 such passers x ~46 runs/day of
            # save+audit churn). Skip until it actually outranks someone.
            floor = min((store._rank(v)
                         for v in store.wallets.values()), default=0.0)
            if store._rank(row) <= floor:
                continue
        # insider screen: a manufactured import record must not become a leader
        verdict = _screen_for_adopt(store, w, row, screen, audit, say, "import")
        if insider.is_reject(verdict):
            continue
        if insider.is_sensor_only(verdict):
            g_s = WalletGrade(wallet=w, closed_trades=closed, wins=wins,
                              net_sol=net)
            store.add_sensor(g_s, scfg.max_sensors, row.get("via", "import"),
                             rule="adopt-import-sensor-only")
            continue
        g = WalletGrade(wallet=w, closed_trades=closed, wins=wins,
                        net_sol=net,
                        best_multiple=float(row.get("best_multiple") or 0.0),
                        median_hold_min=float(row.get("median_hold_min")
                                              or 0.0),
                        bags_held=int(row.get("bags_held") or 0),
                        oldest_bag_h=float(row.get("oldest_bag_h") or 0.0),
                        entry_mcap_med=row.get("entry_mcap_med"),
                        swaps_seen=int(row.get("swaps_seen") or 0))
        # part 3 (2026-09-25): the seat keeps the wallet's ORIGIN tag —
        # a Dune passer used to be stamped `via: import` here, which
        # read as 0 Dune leaders on the roster against 70 by origin
        origin = row.get("first_via") or row.get("via") or "import"
        store.add(g, scfg.max_wallets, origin, rule="adopt-import")
        adopted += 1
        audit.write("scout", "adopt-import", wallet=w, decision="track",
                    reason="import-passer-a-tier",
                    evidence={"via": origin, **wallet_grade_snapshot(g)})
        say(f"import passer {w[:6]} joins the roster "
            f"({label_for(g, origin)})")
    return adopted


def adopt_graded_passers(store: Store, scfg, say=None, audit=None,
                         screen=None, limit: int | None = None) -> int:
    """Discovery-channel passers stranded in the graded book earn their
    roster spot every cycle, not only in the run that graded them.

    THIS loop shape was the roster throttle (2026-08-04 owner flag: +1-2
    wallets/cycle against a 1,000 cap): Store.add fired for a discovery
    passer (winner / gmgn / launchwin / hot-pair) only inside grade_one,
    in the one run that graded it. A passer cap-evicted in the 40/80/500
    era — or graded while the roster was full — sat in graded.json as
    passed=True forever with no path back in. This sweep re-seats every
    such wallet each cycle under the UNCHANGED bars: the stored chain
    grader verdict (`passed`), the insider screen, and the full-roster
    floor skip from the 2026-07-14 churn lesson. Import-channel rows keep
    their stricter A-bar in adopt_import_passers; slow-roster leaders are
    skipped (the slow lane already copies them — re-seating one here would
    strip it from slow-tracked.json on save and put day-scale exits on a
    6h clock). `limit` is the shared scout.adopt_per_cycle remainder."""
    say = say or (lambda *_: None)
    audit = audit or NullAudit()
    adopted = 0
    # strongest record first: when a ceiling applies, it buys the best
    cands = sorted(
        ((w, row) for w, row in getattr(store, "graded", {}).items()
         if row.get("passed") and not _is_import_via(row)
         and w not in store.wallets and w not in store.slow),
        key=lambda kv: store._rank(kv[1]), reverse=True)
    for w, row in cands:
        if limit is not None and adopted >= limit:
            break
        if len(store.wallets) >= int(scfg.max_wallets):
            # full-roster floor skip: an at-or-below-floor candidate would
            # be adopted and instantly cap-evicted, every cycle, forever
            floor = min((store._rank(v)
                         for v in store.wallets.values()), default=0.0)
            if store._rank(row) <= floor:
                continue
        verdict = _screen_for_adopt(store, w, row, screen, audit, say,
                                    "graded")
        if insider.is_reject(verdict):
            continue
        g = WalletGrade(wallet=w,
                        closed_trades=int(row.get("closed_trades") or 0),
                        wins=int(row.get("wins") or 0),
                        net_sol=float(row.get("net_sol") or 0.0),
                        best_multiple=float(row.get("best_multiple") or 0.0),
                        median_hold_min=float(row.get("median_hold_min")
                                              or 0.0),
                        bags_held=int(row.get("bags_held") or 0),
                        oldest_bag_h=float(row.get("oldest_bag_h") or 0.0),
                        entry_mcap_med=row.get("entry_mcap_med"),
                        swaps_seen=int(row.get("swaps_seen") or 0))
        if insider.is_sensor_only(verdict):
            # sniper: an informative eye we can never fill behind
            store.add_sensor(g, scfg.max_sensors, row.get("via", ""),
                             rule="adopt-graded-sensor-only")
            continue
        store.add(g, scfg.max_wallets, row.get("via", ""),
                  rule="adopt-graded")
        adopted += 1
        audit.write("scout", "adopt-graded", wallet=w, decision="track",
                    reason="stranded-passer",
                    evidence=wallet_grade_snapshot(g))
        say(f"graded passer {w[:6]} joins the roster "
            f"({label_for(g, row.get('via', ''))})")
    return adopted


def sweep_roster_insiders(store: Store, scfg, say=None, audit=None,
                          screen=None) -> int:
    """One-time-per-wallet insider label sweep over the CURRENT roster.

    Screens (cache-only) any roster wallet lacking a fresh insider verdict,
    stamps the label + audits findings — but never evicts. Eviction of an
    already-earned leader is a human decision; this just surfaces who trips
    the tells so the user can act."""
    say = say or (lambda *_: None)
    audit = audit or NullAudit()
    if screen is None or not getattr(screen, "enabled", False):
        return 0
    flagged = 0
    for w, row in list(store.wallets.items()):
        if insider.fresh_verdict(row) is not None:
            continue
        verdict, detail = screen.verdict(w)
        insider.stamp(row, verdict, detail)
        if verdict != "clean":
            flagged += 1
            audit.write("scout", "insider-sweep", wallet=w, decision="flag",
                        reason=verdict, evidence={"via": row.get("via", ""),
                                                  **detail})
            say(f"⚠ roster wallet {w[:6]}… flagged {verdict} "
                f"(kept — eviction is your call)")
    return flagged
