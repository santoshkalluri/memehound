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
    # 2H src:market — which provider last wrote market fields through the
    # merge authority ("" = none ever did). Written ONLY inside
    # apply_market_observation on an actual market apply; a refused or
    # evidence-only row can never claim the snapshot it never wrote.
    market_src: str = ""
    first_seen_price: float | None = None  # first price memehound EVER saw for
                              # this mint (persisted by the scanner) — the
                              # anchor the first-seen momentum dock reads

    # on-chain / third-party enrichment (None = not checked yet)
    mint_renounced: bool | None = None
    freeze_renounced: bool | None = None
    # 2H ts:mint_config — when the mint account was actually READ from
    # chain (None = never). The enricher's mint cache is immutable, so
    # this is the first fetch time forever: a re-land from the permanent
    # cache must never look freshly observed.
    mint_config_at: float | None = None
    decimals: int = 6
    supply: float = 0.0
    top10_pct: float | None = None      # excludes largest account (usually the pool)
    # 2H src:top10_pct — "rpc" (holder read) | "gmgn-deep" (rate
    # fallback) | "" (unknown value). Follows the value exactly: wiped
    # with it, never a stamp without its reading. Scout hotspot 5.
    top10_src: str = ""
    rug_score: float | None = None      # RugCheck normalised risk, 0 good .. 100 bad
    # 2H ts:rug_score — the FETCH time the enricher's rug cache records
    # (cache hits re-land the old reading; the stamp rides with it)
    rug_score_at: float | None = None
    rug_risks: list = field(default_factory=list)
    roundtrip_pct: float | None = None  # honeypot probe: % of SOL retained buy+sell
    # 2H ts:roundtrip_pct — the probe's fetch time, same cache law; None
    # whenever roundtrip_pct is unknown
    roundtrip_at: float | None = None
    tape_organic: float | None = None   # tape forensics: 0 manufactured .. 100 organic
    tape_src: str | None = None         # which transport scored it: stream|gecko
    token2022: bool | None = None
    t22_traps: list = field(default_factory=list)  # seizure/hook/soulbound extensions
    xfer_fee_bps: int = 0               # Token-2022 on-chain transfer tax
    smart_buyers: set = field(default_factory=set)
    # daemon-stamped roster-vs-watch split of OUR wallets seen in the coin:
    # in_roster = copy-roster wallets (tracked.json), in_watch = every other
    # tracked wallet (watch tier / sensors / slow / graded proven off tape).
    # Unlike smart_buyers (tape-proven only, never shrinks), these also count
    # live streamed buys and drop a streamed wallet once it fully exits.
    # None = pre-fix radar snapshot (viewer falls back to smart_buyers).
    in_roster: int | None = None
    in_watch: int | None = None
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
    # Category 3 part 2b (owner 2026-09-24): KOL / insider presence is
    # EVIDENCE only — [{wallet, name, bought_at, still_in}] from the GMGN
    # KOL buy feed + our tracker; never read by any entry or sizing path
    kol_in: list = field(default_factory=list)
    insider_in: object = "not available"   # list of wallets once a
                                           # source carries the tag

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
    # "" = live fetch; "cache" = gmgn_cache served it during a GMGN outage
    # (gmgn_rug_age_h then says how old the cached verdict is)
    gmgn_rug_src: str = ""
    gmgn_rug_age_h: float | None = None
    gmgn_top10_holder_rate: float | None = None
    gmgn_bundler_rate: float | None = None
    gmgn_insider_rate: float | None = None
    gmgn_sniper_count: int = 0
    gmgn_is_wash_trading: bool | None = None
    gmgn_is_honeypot: bool | None = None
    # who/when for the verdict-veto family above (honeypot/wash/top10/
    # bundler/insider) — same shape as the rug ladder's src/age stamps.
    # "" = no veto evidence has landed; age counts from the deep FETCH,
    # so a cached row re-applied later never looks freshly observed.
    gmgn_risk_src: str = ""
    gmgn_risk_age_h: float | None = None
    gmgn_creator_token_status: str = ""
    gmgn_launchpad: str = ""
    gmgn_pool_exchange: str = ""
    gmgn_kline_trend_pct: float | None = None
    gmgn_kline_volume_usd: float | None = None
    gmgn_kline_volatility_pct: float | None = None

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
    source: str = "chain"
    source_lag_s: float | None = None
    # event-age gate (1C late events, 2026-09-01): the tracker sets this
    # when chain age exceeds tracker.max_event_age_s. The event still flows
    # (holdings bookkeeping stays truthful); the trader refuses to act on it.
    stale: bool = False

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
    # early-entry profile (2026-07-15): the wallet's typical entry mcap. The
    # cheapest buyers (the ones who catch $8k→$380k moves) are what recruiting
    # should prefer. None = fewer than 3 resolvable mints (unknown, not zero).
    entry_mcap_med: float | None = None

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


# ---- evidence card (2026-07-14): everything the bot knew at entry, in one
# blob (Position.evidence), rendered red-flags-FIRST by two renderers (top
# viewer + Discord). Born from the csdncijsnd post-mortem: the kill list
# existed in our own records at entry time, unread (phase=distribution,
# first buyers 100% out, quorum 1/2, entry 3.6x off the dip).

EVID_ORGANIC_BAR = 40.0   # tape below this at entry = manufactured-pump risk
EVID_FB_HOLD_BAR = 0.25   # first buyers holding under 25% = insiders gone
EVID_ANCHOR_X = 3.0       # entry >3x above first sight = chasing the move


def _eget(p, key, default=None):
    """Duck-typed read: a live Position or its persisted state dict."""
    if isinstance(p, dict):
        return p.get(key, default)
    return getattr(p, key, default)


def _evd(p) -> dict:
    ev = _eget(p, "evidence") or {}
    return ev if isinstance(ev, dict) else {}


def _fmt_px(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "·unknown"
    if not v:
        return "·unknown"
    return f"${v:,.8f}".rstrip("0").rstrip(".") if v < 1 else f"${v:,.4f}"


def _unk(v) -> str:
    return "·unknown" if v is None else str(v)


def evidence_flags(p) -> list[str]:
    """Red flags the entry evidence supports — [] means none FIRED, not that
    nothing is wrong: unknown fields never flag and never clear."""
    ev = _evd(p)
    flags = []
    phase = ev.get("phase")
    if phase in ("distribution", "decline"):
        flags.append(f"phase: {phase}")
    fb_t, fb_h = ev.get("fb_total"), ev.get("fb_holding")
    if fb_t and fb_h is not None and fb_h / fb_t < EVID_FB_HOLD_BAR:
        flags.append(f"buyers-in {fb_h}/{fb_t}")
    q = ev.get("quorum")
    if q is not None and q < 2:
        flags.append(f"quorum {q}/2")
    fs = ev.get("first_seen_px")
    entry = float(_eget(p, "entry_price", 0.0) or 0.0)
    if fs and entry and entry / fs > EVID_ANCHOR_X:
        flags.append(f"entry {entry / fs:.1f}x above first sight")
    org = ev.get("organic")
    if org is not None and float(org) < EVID_ORGANIC_BAR:
        flags.append(f"organic {float(org):.0f}<{EVID_ORGANIC_BAR:.0f}")
    flow = ev.get("insider_flow")
    if flow in ("distributing", "shell-exit", "shell-exit-selling"):
        flags.append(f"insiders {flow}")
    return flags


def evidence_compact(p) -> str:
    """One Discord-sized line: the flags, or an honest 'nothing known'."""
    flags = evidence_flags(p)
    if flags:
        return "⚠ " + " · ".join(flags)
    known = any(v is not None for v in _evd(p).values())
    return "✓ no flags at entry" if known else "evidence ·unknown"


def evidence_card(p, price: float | None = None) -> list[str]:
    """Plain-text card lines, red flags first. Styling belongs to the
    renderer; missing data reads ·unknown and never implies 'fine'."""
    ev = _evd(p)
    lines = [evidence_compact(p)]
    mult = float(_eget(p, "size_mult", 1.0) or 1.0)
    sensor = " +sensor" if _eget(p, "sensor_assisted") else ""
    ldr = str(_eget(p, "leader", "") or "")
    confl = str(_eget(p, "entry_confl", "") or "") or "—"
    lines.append(f"lane {_eget(p, 'reason', '?') or '?'} ×{mult:g}{sensor}"
                 f" · leader {ldr[:6] + '…' if ldr else '—'} · confl {confl}")
    entry = float(_eget(p, "entry_price", 0.0) or 0.0)
    bits = [f"entry {_fmt_px(entry)}"]
    if price and entry:
        bits.append(f"now {(float(price) / entry - 1) * 100:+.0f}%")
    age = ev.get("age_min")
    bits.append("age@entry " + (f"{age:.0f}m" if age is not None
                                else "·unknown"))
    fs = ev.get("first_seen_px")
    bits.append(f"seen@ {_fmt_px(fs)} ({entry / fs:.1f}x)" if fs and entry
                else "seen@ ·unknown")
    org = ev.get("organic")
    bits.append("organic " + (f"{float(org):.0f}" if org is not None
                              else "·unknown"))
    fb_t, fb_h = ev.get("fb_total"), ev.get("fb_holding")
    bits.append("in " + (f"{fb_h}/{fb_t}" if fb_t and fb_h is not None
                         else "·unknown"))
    bits.append("quorum " + _unk(ev.get("quorum")))
    # part 2b: who of the KOL list is in (name or wallet; in / out / ?)
    kols = ev.get("kol_in")
    if kols is None:
        bits.append("kol ·unknown")
    elif not kols:
        bits.append("kol none")
    else:
        def _k(r):
            if not isinstance(r, dict):
                return str(r)[:6] + "…"
            who = ("@" + r["name"]) if r.get("name") else \
                str(r.get("wallet") or "?")[:5] + "…"
            state = ("in" if r.get("still_in") is True
                     else "out" if r.get("still_in") is False else "?")
            return f"{who} {state}"
        bits.append(f"kol {len(kols)} (" + ", ".join(_k(r) for r in
                                                      kols[:3]) + ")")
    ins = ev.get("insider_in")
    if ins is not None:
        bits.append("insider " + (ins if isinstance(ins, str)
                                  else f"{len(ins)}" if ins else "none"))
    lines.append(" · ".join(bits))
    return lines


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
    feed_price: float = 0.0      # the aggregator print at entry (pricing era 2:
                                 # the BOOKED entry is jup-routed; this keeps
                                 # the old print beside it so the divergence
                                 # stays auditable forever)
    price_src: str = ""          # "jup" | "feed-fallback" | "live-fill";
                                 # "" = pre-era-2 position (entry booked feed)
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
    evidence: dict = field(default_factory=dict)  # what the bot knew at entry
                                 # (phase/organic/quorum/first-seen/first-
                                 # buyers/age) — the evidence-card blob; old
                                 # positions load with {} and render ·unknown
    hold: bool = False           # operator HOLD: judgment exits stand down;
                                 # only rug reflexes / reaper / manual sells
                                 # may close (h key, run.py hold <mint>)
    relook_arm: str = ""         # re-look exit A/B (2026-08-04): "a"=control
                                 # exits, "b"=wide-stop+time-box contract;
                                 # "" = not a re-look entry / A/B off
    contract: str = ""           # two-contract exit system (2026-08-05):
                                 # "" = NORMAL (today's exits, bit-identical);
                                 # "whale" = promoted contract (leader exits
                                 # take half, entry-floor ratchet after 2x,
                                 # wide remainder trail). Flips live; every
                                 # flip is stamped in the ledger + audit.
    whale_arm: str = ""          # paper A/B arm, stamped once at the
                                 # QUALIFYING moment (score>=bar AND price
                                 # above entry): "w" = whale contract runs,
                                 # "c" = control (qualifies, stays normal);
                                 # "" = never qualified / experiment off
    whale_score: int = 0         # mooner FULL score at first qualification
    whale_at: float = 0.0        # first-qualification timestamp
    whale_key: str = ""          # which key opened the CURRENT promotion /
                                 # latest qualification (b-key-design
                                 # 2026-08-05): "a" = mooner score >= bar,
                                 # "b" = the B-key (whale tape net-buy OR
                                 # holder growth, at mid-cap); "" = never
                                 # qualified / experiment off. Stamped on
                                 # close rows, bag rows and marks so the
                                 # 08-18 verdict judges the keys separately.
    cohort: str = ""             # leader's source cohort at entry (C5,
                                 # scout.cohort_tagging): "incumbent" =
                                 # seated before the overhaul deployed,
                                 # "plan" = bench-comeback / miner-find /
                                 # near-miss door, "other" = post-deploy
                                 # legacy pipe; "" = tagging off / no
                                 # leader. Stamped once at open, rides
                                 # every close row of the position.
    x_first: bool = False        # exp 5 REBUILD (2026-08-14): the coin was
                                 # an x-first nomination inside its 24h
                                 # window at entry. Stamped once at open,
                                 # rides every close row — a LEDGER field,
                                 # because v1 stamped only the evidence
                                 # card and archive churn nulled all 228.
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
