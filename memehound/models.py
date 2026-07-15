"""Core data models."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
QUOTE_MINTS = {SOL_MINT, USDC_MINT, USDT_MINT}  # the "money" side of a swap

# launchpad bonding-curve "dexes": tradeable from birth, but pair sources
# report their liquidity as 0/None until the coin graduates to a real pool
# (HOPIUM 2026-07-14: rejected "low-liquidity" on a false zero for its whole
# curve life, then "age" 2.6min after graduating — structurally unbuyable)
CURVE_DEXES = frozenset({"pumpfun", "pump"})


def is_curve_dex(dex: str | None) -> bool:
    return (dex or "").lower() in CURVE_DEXES


@dataclass
class Token:
    """A memecoin candidate, merged from all sources + on-chain enrichment."""
    mint: str
    symbol: str = "?"
    name: str = ""
    price_usd: float = 0.0
    liquidity_usd: float = 0.0
    fdv: float = 0.0
    market_cap_usd: float = 0.0
    vol_m5: float = 0.0
    vol_h1: float = 0.0
    vol_h24: float = 0.0
    buys_m5: int = 0
    sells_m5: int = 0
    buys_h1: int = 0
    sells_h1: int = 0
    chg_m5: float = 0.0
    chg_m30: float | None = None
    chg_h1: float = 0.0
    chg_h24: float = 0.0
    pair_created_ms: int = 0
    pair_address: str = ""
    dex: str = ""
    graduated_at: float = 0.0  # when the scanner SAW the curve→pool flip
                               # (0 = never observed; coins first seen already
                               # graduated keep birth-age semantics)
    sources: set = field(default_factory=set)
    socials: int = 0
    websites: int = 0
    boosts: int = 0
    first_seen: float = field(default_factory=time.time)
    seen_at: float = 0.0      # last time market fields were refreshed from a feed
    first_seen_price: float | None = None  # first price memehound EVER saw for
                              # this mint (persisted by the scanner) — the
                              # anchor the first-seen momentum dock reads

    # on-chain / third-party enrichment (None = not checked yet)
    mint_renounced: bool | None = None
    freeze_renounced: bool | None = None
    decimals: int = 6
    supply: float = 0.0
    top10_pct: float | None = None      # excludes largest account (usually the pool)
    rug_score: float | None = None      # RugCheck normalised risk, 0 good .. 100 bad
    rug_risks: list = field(default_factory=list)
    roundtrip_pct: float | None = None  # honeypot probe: % of SOL retained buy+sell
    tape_organic: float | None = None   # tape forensics: 0 manufactured .. 100 organic
    tape_src: str | None = None         # which transport scored it: stream|gecko
    token2022: bool | None = None
    t22_traps: list = field(default_factory=list)  # seizure/hook/soulbound extensions
    xfer_fee_bps: int = 0               # Token-2022 on-chain transfer tax
    smart_buyers: set = field(default_factory=set)
    inflow_proven: dict = field(default_factory=dict)  # proven wallet -> USD bought (tape window)
    inflow_promising: int = 0
    inflow_dumb: int = 0      # proven losers buying = exit liquidity arriving
    whale_buy: float = 0.0    # largest single buy (USD) in the tape window
    phase: str = "unknown"    # market-structure phase (spec 2026-07-08):
                              # quiet-accum|ignition|markup|distribution|decline
    whale_net_sol: float = 0.0    # net whale flow in the tape window (SOL)
    dolphin_net_sol: float = 0.0
    large_buyers: int = 0         # distinct whale/dolphin buyers (deduped)
    flow_breadth: int = 0         # distinct buyers, all sizes
    shakeout: str = "unknown" # pre | dipping | reclaiming — first-dip state
    meta_heat: int = 0        # name matches the running winner narrative
    confluence: int = 0       # distinct signal families active now (whale/
                              # wave/kol/tghot — confluence.py); recorded
                              # feature, never a gate until the ledger says so
    confl: str = ""           # the families themselves, e.g. "whale+kol"

    # GMGN enrichment. These are normalized signals only; raw provider payloads
    # stay out of the model and the audit trail.
    gmgn_rank: int = 0
    gmgn_hot_level: int = 0
    gmgn_visiting_count: int = 0
    gmgn_smart_degen_count: int = 0
    gmgn_renowned_count: int = 0
    gmgn_smart_buyers: int = 0
    gmgn_kol_buyers: int = 0
    gmgn_smart_buy_count: int = 0
    gmgn_kol_buy_count: int = 0
    gmgn_smart_buy_usd: float = 0.0
    gmgn_kol_buy_usd: float = 0.0
    gmgn_last_buy_at: float = 0.0
    gmgn_holder_count: int = 0
    gmgn_signal_count: int = 0
    gmgn_signal_types: set = field(default_factory=set)
    gmgn_last_signal_at: float = 0.0
    gmgn_rug_ratio: float | None = None
    gmgn_top10_holder_rate: float | None = None
    gmgn_bundler_rate: float | None = None
    gmgn_insider_rate: float | None = None
    gmgn_sniper_count: int = 0
    gmgn_is_wash_trading: bool | None = None
    gmgn_is_honeypot: bool | None = None
    gmgn_creator_token_status: str = ""
    gmgn_launchpad: str = ""
    gmgn_pool_exchange: str = ""
    gmgn_kline_trend_pct: float | None = None
    gmgn_kline_volume_usd: float | None = None
    gmgn_kline_volatility_pct: float | None = None

    # SolanaTracker first-buyer evidence (copy-path opens only; audit +
    # ledger material, deliberately NOT read by any entry/exit gate yet)
    st_first_buyers: int | None = None
    st_first_buyers_holding: int | None = None
    st_first_buyers_sold_pct: float | None = None

    # scoring output
    safety: float = 0.0
    momentum: float = 0.0
    score: float = 0.0
    verdict: str = "🔴"
    trend: float = 0.0        # score change across recent scans (velocity)
    spark: str = ""           # unicode sparkline of score history (display)

    @property
    def age_min(self) -> float | None:
        if not self.pair_created_ms:
            return None
        return max(0.0, (time.time() - self.pair_created_ms / 1000) / 60)

    @property
    def trade_age_min(self) -> float | None:
        """Age since the coin became a graduated, properly-priced market.
        Falls back to birth age when no graduation was observed — a coin
        first seen post-graduation keeps its (older) birth age, so this can
        loosen the fresh gate only for migrations we actually watched."""
        if self.graduated_at:
            return max(0.0, (time.time() - self.graduated_at) / 60)
        return self.age_min

    @property
    def on_curve(self) -> bool:
        return is_curve_dex(self.dex)

    @property
    def buy_ratio_m5(self) -> float:
        total = self.buys_m5 + self.sells_m5
        return self.buys_m5 / total if total else 0.5


@dataclass
class WalletEvent:
    """A swap detected on a tracked wallet."""
    wallet: str
    side: str            # BUY | SELL
    mint: str
    token_amount: float
    sol_amount: float    # money-leg size in SOL equivalent
    sig: str
    ts: float
    symbol: str = "?"

    def as_dict(self):
        return asdict(self)


# hands-grade thresholds (leader-keep policy, 2026-07-14): patience must be
# PROVEN before any rule borrows it, and impatience must be a real record,
# not a thin one
HANDS_DIAMOND_BAGS = 1
HANDS_DIAMOND_MULT = 5.0
HANDS_PAPER_MIN_TRADES = 5
HANDS_PAPER_MAX_MULT = 2.0


@dataclass
class WalletGrade:
    """Scout verdict on a wallet's recent performance."""
    wallet: str
    closed_trades: int = 0
    wins: int = 0
    net_sol: float = 0.0
    best_multiple: float = 0.0
    median_hold_min: float = 0.0
    open_positions: int = 0
    swaps_seen: int = 0
    graded_at: float = field(default_factory=time.time)
    # moonbag evidence: median_hold_min counts only CLOSED round-trips, so a
    # wallet that scalps ten coins and quietly keeps three for days still
    # reads "1-minute trader" (measured 2026-07-14: 35% of fast-graded
    # wallets held >=25% of some coin for days). Bags make the keep side of
    # their behavior visible to the slow lane.
    bags_held: int = 0          # mints with >=25% of bought qty kept >=2h
    oldest_bag_h: float = 0.0   # age of the oldest such kept position

    @property
    def win_rate(self) -> float:
        return self.wins / self.closed_trades if self.closed_trades else 0.0

    @property
    def hands(self) -> str:
        """diamond / paper / mid — the HOLD temperament of a wallet.

        Diamond = proven patience (keeps a real bag, or has ridden a win
        past 5x); paper = a real record of never letting a winner run
        (>=5 closed, best under 2x, zero bags). Everything else — including
        thin records — is mid, and mid is treated like paper wherever the
        grade drives behavior: when unsure, we don't borrow patience
        (roster split measured 2026-07-14: 15 diamond / 2 paper / 23 mid)."""
        if self.bags_held >= HANDS_DIAMOND_BAGS or \
                self.best_multiple >= HANDS_DIAMOND_MULT:
            return "diamond"
        if (self.closed_trades >= HANDS_PAPER_MIN_TRADES
                and self.best_multiple < HANDS_PAPER_MAX_MULT
                and self.bags_held == 0):
            return "paper"
        return "mid"

    def as_dict(self):
        d = asdict(self)
        d["win_rate"] = round(self.win_rate, 3)
        d["hands"] = self.hands
        return d


def wallet_tier(net_sol: float, win_rate: float) -> str:
    """S/A/B roster tier — the one formula, shared by labels and badges."""
    return ("S" if net_sol >= 10 and win_rate >= 0.7 else
            "A" if net_sol >= 3 and win_rate >= 0.6 else "B")


def hands_for_row(row: dict) -> str:
    """Hands grade for a STORED roster row (fresh rows carry `hands`; rows
    graded before 2026-07-14 don't — recompute from the same fields)."""
    h = row.get("hands")
    if h in ("diamond", "paper", "mid"):
        return h
    return WalletGrade(wallet=row.get("wallet", ""),
                       closed_trades=int(row.get("closed_trades") or 0),
                       best_multiple=float(row.get("best_multiple") or 0.0),
                       bags_held=int(row.get("bags_held") or 0)).hands


HANDS_EMOJI = {"diamond": "💎", "paper": "🧻"}


def leader_badge(row: dict | None, hands: str = "") -> str:
    """'S💎' / 'A🧻' / 'B' — tier + hands for a leader named in a position's
    via. `hands` (e.g. the grade frozen on the position at entry) beats the
    row's; unknown/rotated-off leaders read '?' so the via stays honest."""
    if not row:
        return "?"
    h = hands if hands in ("diamond", "paper", "mid") else hands_for_row(row)
    tier = wallet_tier(float(row.get("net_sol") or 0.0),
                       float(row.get("win_rate") or 0.0))
    return tier + HANDS_EMOJI.get(h, "")


@dataclass
class Position:
    mint: str
    symbol: str
    entry_price: float           # USD per token at entry (after haircut)
    qty: float
    sol_in: float
    usd_in: float
    opened: float
    reason: str                  # copy:<wallet> | convergence | fresh-green
    leader: str = ""
    peak_price: float = 0.0
    took_profit: bool = False    # sold half at TP, trailing the rest
    took_early: bool = False     # banked the early quarter (mid-size winners)
    be_armed: bool = False       # hit +breakeven_at_pct once; never let it go red
    decimals: int = 6            # token decimals captured at entry (live sells)
    pair_address: str = ""       # pool address (tick-level exit subscription)
    entry_liq: float = 0.0       # pool depth at entry (conviction: rug watch)
    entry_score: float = 0.0     # token score at entry (conviction: thesis decay)
    entry_confluence: int = 0    # sure-shot reading at entry (confluence.py)
    entry_confl: str = ""        # ...and which families, e.g. "whale+kol"
    conv_trim: bool = False      # conviction ladder stages, each fires once
    conv_half: bool = False
    blowoff_fired: bool = False  # banked half INTO a frenzy once (winner-study
                                 # blow-off tell); trail runs tight from there
    size_mult: float = 1.0       # concentration multiplier applied at entry
                                 # (convergence 3x / S-diamond copy 1.5x / 1x)
                                 # so the brief can compare sized-up cohorts
    leader_hands: str = ""       # leader's hands grade at entry (leader-keep)
    ldr_bought: float = 0.0      # leader tokens observed bought since our entry
    ldr_sold: float = 0.0        # ...and sold; >=50% of bought = leader exited
    leader_kept: bool = False    # max-hold suppressed once already (log/audit
                                 # fire once, suppression continues silently)
    sensor_assisted: bool = False  # convergence quorum completed with a sensor
                                   # (watch-only) wallet, not two roster leaders
    extra_buyers: list = field(default_factory=list)  # proven wallets that
                                 # bought the mint AFTER our entry, inside the
                                 # window (third-buyer diary — record only)
    hold: bool = False           # operator HOLD: judgment exits stand down;
                                 # only rug reflexes / reaper / manual sells
                                 # may close (h key, run.py hold <mint>)
    closed: float = 0.0
    exit_price: float = 0.0
    exit_reason: str = ""
    realized_usd: float = 0.0    # cumulative realized PnL in USD
    risk_flags: list = field(default_factory=list)
    path: list = field(default_factory=list)   # sparse (t, price) samples so
                                               # exit-policy replays are
                                               # path-accurate, not bounded

    @property
    def is_open(self) -> bool:
        return self.closed == 0.0

    def unrealized_usd(self, price: float) -> float:
        return (price - self.entry_price) * self.qty

    def pnl_pct(self, price: float) -> float:
        if not self.entry_price:
            return 0.0
        return (price / self.entry_price - 1) * 100

    def as_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        from dataclasses import fields
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})
