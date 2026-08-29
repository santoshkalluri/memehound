"""The launch lane: pump.fun tokens at second zero, straight off the chain.

No pump.fun API (it blocks datacenters anyway) — we subscribe to the pump
program itself. `Create` instructions are filtered from the log stream
without fetching transactions; only actual launches cost an RPC read. Each
launch's bonding-curve account is derived mathematically from the mint, and
price/velocity are decoded from raw curve bytes — also the only way to price
pre-graduation tokens, which Jupiter cannot route.

Entry gates (v1): dev's initial buy in the sweet spot (skin in the game but
not a dump-sized stack) + SOL velocity into the curve after a settling
window. Creator forensics are RECORDED into every shadow mark for the future
learned scorer, but don't gate yet — burner creators are the norm here.

PAPER ONLY by construction: the lane refuses to run with a live executor.
This is the most casino-grade lane in the system; it earns trust through the
shadow ledger or it stays a phantom.
"""
from __future__ import annotations

import asyncio
import base64
import math
import struct
import time
from dataclasses import dataclass, field

from . import sources as S
from .audit import NullAudit
from .forensics import CreatorBook, classify_outcome, funding_source
from .models import Token
from .rpc import Rpc, parse_swaps

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
CURVE_LAYOUT = "<QQQQQ?"          # after the 8-byte discriminator
SETTLE_S = 90                     # velocity means nothing in the first moments
INSIDER_SURVIVOR_MIN_AGE_H = 2.0  # a big-dev-buy launch still green past this
                                  # age has outlived the rug window — record it
CREATE_FETCH_MIN_GAP = 1.2        # pacing for create-tx fetches (mania bursts)
# anchor event discriminators pump.fun emits as "Program data:" log lines —
# the create notification carries everything we used to fetch the tx for
CREATE_EVENT_DISC = bytes.fromhex("1b72a94ddeeb6376")
TRADE_EVENT_DISC = bytes.fromhex("bddb7fd34ee661ee")


def _pk(raw: bytes) -> str:
    from solders.pubkey import Pubkey
    return str(Pubkey(raw))


def parse_create_event(raw: bytes) -> dict | None:
    """CreateEvent: name, symbol, uri strings then mint/curve/creator pubkeys."""
    if raw[:8] != CREATE_EVENT_DISC:
        return None
    try:
        off = 8
        out = {}
        for field_name in ("name", "symbol", "uri"):
            n = int.from_bytes(raw[off:off + 4], "little")
            off += 4
            if n > 512:
                return None
            out[field_name] = raw[off:off + n].decode("utf-8", "replace")
            off += n
        out["mint"] = _pk(raw[off:off + 32])
        out["curve"] = _pk(raw[off + 32:off + 64])
        out["creator"] = _pk(raw[off + 64:off + 96])
        return out
    except Exception:
        return None


def parse_trade_event(raw: bytes) -> dict | None:
    """TradeEvent: mint, solAmount, tokenAmount, isBuy, user (tail ignored)."""
    if raw[:8] != TRADE_EVENT_DISC or len(raw) < 89:
        return None
    try:
        return {"mint": _pk(raw[8:40]),
                "sol": int.from_bytes(raw[40:48], "little") / 1e9,
                "tok": int.from_bytes(raw[48:56], "little") / 1e6,
                "is_buy": raw[56] == 1,
                "user": _pk(raw[57:89])}
    except Exception:
        return None


def decode_create_logs(logs: list[str]) -> dict | None:
    """Everything a launch needs, straight from the notification we already
    stream — the 16k/day create-tx fetches this replaces cost ~500k Helius
    credits a month."""
    import base64
    create, dev_buy = None, 0.0
    for ln in logs:
        if not ln.startswith("Program data: "):
            continue
        try:
            raw = base64.b64decode(ln[14:])
        except Exception:
            continue
        ev = parse_create_event(raw)
        if ev:
            create = ev
            continue
        tr = parse_trade_event(raw)
        if (tr and create and tr["is_buy"] and tr["mint"] == create["mint"]
                and tr["user"] == create["creator"]):
            dev_buy += tr["sol"]
    if not create:
        return None
    create["dev_buy_sol"] = dev_buy
    return create


def curve_address(mint: str) -> str:
    from solders.pubkey import Pubkey
    pda, _bump = Pubkey.find_program_address(
        [b"bonding-curve", bytes(Pubkey.from_string(mint))],
        Pubkey.from_string(PUMP_PROGRAM))
    return str(pda)


WSOL_MINT = "So11111111111111111111111111111111111111112"


def decode_migration_mint(tx: dict | None) -> str | None:
    """The mint a pump Migrate transaction graduates, or None.

    Category 1D gap replay: the live migration ear is PumpPortal's
    pre-parsed frame; replayed history only has the raw transaction. The
    Migrate instruction names itself in the log stream and the migrating
    mint is the non-SOL side of the transaction's token balances — no
    layout decode needed, and a non-migration transaction returns None."""
    if not isinstance(tx, dict):
        return None
    meta = tx.get("meta") or {}
    logs = meta.get("logMessages") or []
    if not any(isinstance(line, str) and "Instruction: Migrate" in line
               for line in logs):
        return None
    for row in (meta.get("postTokenBalances")
                or meta.get("preTokenBalances") or []):
        mint = (row or {}).get("mint")
        if isinstance(mint, str) and mint and mint != WSOL_MINT:
            return mint
    return None


def parse_curve(b64_data: str) -> dict | None:
    """Decode a bonding-curve account: reserves -> price + progress."""
    try:
        raw = base64.b64decode(b64_data)
        (v_tok, v_sol, r_tok, r_sol, supply, complete) = struct.unpack_from(
            CURVE_LAYOUT, raw, 8)
    except (ValueError, struct.error):
        return None
    if not v_tok:
        return None
    price_sol = (v_sol / 1e9) / (v_tok / 1e6)     # SOL per token
    return {"price_sol": price_sol,
            "sol_raised": r_sol / 1e9,
            "supply_tokens": supply / 1e6,
            "complete": bool(complete)}


def curve_sample(launch, state: dict, sol_usd: float | None,
                 observed_at: float | None = None) -> list:
    """Compact, self-describing-on-disk curve mark; never an execution quote."""
    observed_at = time.time() if observed_at is None else float(observed_at)
    try:
        sol_usd = float(sol_usd)
    except (TypeError, ValueError):
        sol_usd = None
    if sol_usd is not None and (not math.isfinite(sol_usd) or sol_usd <= 0):
        sol_usd = None
    price_sol = float(state["price_sol"])
    supply = float(state.get("supply_tokens") or 0.0)
    market_cap = (price_sol * supply * sol_usd
                  if sol_usd is not None and supply > 0 else None)
    return [
        round(observed_at, 3),
        max(0, round(observed_at - float(launch.t0))),
        float(state["sol_raised"]),
        price_sol,
        sol_usd,
        supply,
        round(market_cap, 2) if market_cap is not None else None,
        int(bool(state.get("complete"))),
    ]


@dataclass
class Launch:
    mint: str
    creator: str
    curve: str
    t0: float
    symbol: str = ""
    dev_buy_sol: float = 0.0
    sol_raised: float = 0.0
    price_sol: float = 0.0
    complete: bool = False
    creator_age_days: float | None = None
    creator_txs: int | None = None
    marked: bool = False
    checked: float = 0.0
    history: list = field(default_factory=list)   # (age_s, sol_raised)
    curve_history: list = field(default_factory=list)  # rich local evidence
    peak_sol: float = 0.0
    funder: str | None = None
    outcome_recorded: bool = False
    buyers: dict = field(default_factory=dict)  # first-100 wallets: net tok/sol/t
    dev_sold: bool = False
    dev_sold_age_s: float | None = None   # coin age at the dev's FIRST sell
    trades_seen: int = 0
    mayhem: bool = False    # pump's AI agent trades it for 24h: velocity and
                            # volume are partly synthetic; recorded, not gated
    smart_buyers: dict = field(default_factory=dict)  # wallet -> graded tier
    smart_sol: float = 0.0
    smart_marked: bool = False
    name_wave: float = 0.0  # same-word launches in the ~30min before this one

    @property
    def age_s(self) -> float:
        return time.time() - self.t0

    @property
    def velocity(self) -> float:
        """SOL flowing into the curve per minute, over the watch window."""
        if self.age_s <= 0:
            return 0.0
        return self.sol_raised / (self.age_s / 60.0)


def qualifies(launch: Launch, lcfg) -> bool:
    v1 = (SETTLE_S <= launch.age_s <= lcfg.watch_min * 60
          and not launch.complete
          and lcfg.min_dev_buy_sol <= launch.dev_buy_sol <= lcfg.max_dev_buy_sol
          and launch.sol_raised >= lcfg.min_sol_raised
          and launch.velocity >= lcfg.min_sol_velocity)
    if not v1 or not getattr(lcfg, "qualify_v2", False):
        return v1
    return not _v2_blocks(launch, lcfg)


def _v2_blocks(launch: Launch, lcfg) -> list[str]:
    """Organic-shape pre-conditions (qualify_v2). The review (2026-07-07)
    showed threshold-only qualification selects rugs: 366 taped+qualified
    launches -> 0 graduated, 56% rugged. Manufactured pumps are built to
    pass velocity/raise bars; they can't fake buyer breadth and diversity."""
    from collections import Counter
    reasons: list[str] = []
    if launch.velocity > getattr(lcfg, "max_sol_velocity", 10.0):
        reasons.append("velocity-hot")           # 10-20 SOL/min = 77% dead
    buys = [b for b in launch.buyers.values() if b["sol"] > 0]
    if len(buys) < int(getattr(lcfg, "q2_min_buyers", 12)):
        reasons.append("low-buyer-breadth")
    elif (Counter(round(b["sol"], 2) for b in buys).most_common(1)[0][1]
          / len(buys) > 0.5):
        reasons.append("bundle-shaped-sizes")
    veto = intel_veto(launch_intel(launch))
    if veto:
        reasons.append(veto)                     # snipers/bundles/dev-sell
    return reasons


def qualification_blocks(launch: Launch, lcfg) -> list[str]:
    reasons: list[str] = []
    if launch.age_s < SETTLE_S:
        reasons.append("too-fresh")
    if launch.age_s > lcfg.watch_min * 60:
        reasons.append("too-old")
    if launch.complete:
        reasons.append("graduated")
    if launch.dev_buy_sol < lcfg.min_dev_buy_sol:
        reasons.append("dev-buy-too-low")
    if launch.dev_buy_sol > lcfg.max_dev_buy_sol:
        reasons.append("dev-buy-too-high")
    if launch.sol_raised < lcfg.min_sol_raised:
        reasons.append("low-sol-raised")
    if launch.velocity < lcfg.min_sol_velocity:
        reasons.append("low-velocity")
    if not reasons and getattr(lcfg, "qualify_v2", False):
        reasons += _v2_blocks(launch, lcfg)
    return reasons


def pipeline_rows(launches: dict, lcfg, radar_by_mint: dict | None = None,
                  involved: dict | None = None, limit: int = 12) -> list[dict]:
    """One row per live launch describing its journey — birth → curve →
    qualify/veto → radar verdict → our action. Pure over the registry so the
    daemon can dump it and the passive viewer can render it. radar_by_mint maps
    mint -> {'verdict','score'}; involved maps mint -> our action string
    (e.g. 'BOUGHT re-look', 'stopped -43%', 'holding +12%')."""
    radar_by_mint = radar_by_mint or {}
    involved = involved or {}
    rows = []
    for mint, l in launches.items():
        blocks = qualification_blocks(l, lcfg)
        qualified = not blocks
        veto = next((b for b in blocks
                     if b not in ("too-fresh", "too-old", "graduated")), None)
        stage = ("graduated" if l.complete
                 else "qualified" if qualified
                 else "vetoed" if veto and veto != "too-fresh"
                 else "curve")
        r = radar_by_mint.get(mint) or {}
        rows.append({
            "mint": mint,
            "symbol": l.symbol or mint[:4],
            "age_s": l.age_s,
            "stage": stage,
            "raised": round(l.sol_raised, 1),
            "buyers": len([b for b in l.buyers.values() if b.get("sol", 0) > 0]),
            "dev_buy": round(l.dev_buy_sol, 2),
            "dev_sold": l.dev_sold,
            "qualified": qualified,
            "veto": veto,
            "verdict": r.get("verdict"),
            "score": r.get("score"),
            "action": involved.get(mint),
        })

    # priority: coins we acted on > qualified > graduated > vetoed > newest
    def rank(row):
        return (0 if row["action"] else 1,
                0 if row["qualified"] else 1,
                0 if row["stage"] == "graduated" else 1,
                0 if row["veto"] else 1,
                -row["age_s"])   # newest last within a tier
    rows.sort(key=rank)
    return rows[:max(1, int(limit or 1))]


CORRUPT_MC_LIQ = 2000.0     # mc/liq above this = corrupt-scale (mcap study
                            # 2026-07-11: 11.4% of sightings, fantasy prints)
DAY_PCT_SANE_CAP = 50000.0  # a +413209% "today" is a scale artifact, not a move
STALE_H = 2.0               # unseen this long → a dead spike, not today's mover


def growth_rows(tracked: dict, now: float, stage_by_mint: dict | None = None,
                involved: dict | None = None, window_h: float = 24.0,
                limit: int = 50) -> list[dict]:
    """TODAY'S GAINERS, any age — coins the registries know, ranked by today's
    move, LIVE first. A 6-month-old and a newborn compete on one board.
    Corrupt-scale rows (mc/liq>2000, or day_pct>50000%) are dropped — better a
    short honest board than a fantasy #1. Rows unseen >2h are stale (dimmed,
    sink below every live row) so the board isn't a wall of corpses. day_pct
    prefers the source chg_h24, else derives from our day-baseline (flagged
    day_approx '~'). age uses the coin's REAL age (age_real from the token);
    session first-seen is a marked fallback (age_approx). From-birth multiple
    renders only when we caught the birth."""
    stage_by_mint = stage_by_mint or {}
    involved = involved or {}
    rows = []
    for mint, e in tracked.items():
        last = float(e.get("last_mcap") or 0)
        if last <= 0:
            continue
        if (now - float(e.get("last_t") or 0)) > window_h * 3600:
            continue                     # not seen today → off the board
        liq = float(e.get("liq") or 0)
        if liq > 0 and last / liq > CORRUPT_MC_LIQ:
            continue                     # corrupt-scale: fantasy mcap vs pool
        chg24 = e.get("chg24")
        day_approx = chg24 is None
        if day_approx:
            base = float(e.get("day_base_mcap") or 0)
            day_pct = ((last / base - 1) * 100) if base > 0 else None
        else:
            day_pct = float(chg24)
        if day_pct is None:
            continue                     # nothing to rank this coin by
        if abs(day_pct) > DAY_PCT_SANE_CAP:
            continue                     # scale artifact, not a real move
        birth = float(e.get("birth_mcap") or 0)
        birth_known = birth > 0 and not e.get("approx")
        age_real = bool(e.get("age_real"))
        age_min = e.get("age_min")
        age_s = (float(age_min) * 60 if age_min is not None
                 else now - float(e.get("birth_t") or now))
        stale = (now - float(e.get("last_t") or now)) > STALE_H * 3600
        st = stage_by_mint.get(mint) or {}
        rows.append({
            "mint": mint,
            "symbol": e.get("symbol") or mint[:4],
            "age_s": age_s,
            "age_approx": not age_real,   # '~' — session first-seen, not real
            "birth_mcap": birth if birth_known else None,
            "cur_mcap": last,
            "peak_mcap": float(e.get("peak_mcap") or last),
            "day_pct": day_pct,
            "day_approx": day_approx,
            "mult": (last / birth) if birth_known else None,
            "approx": bool(e.get("approx")),
            "stale": stale,
            "last_known": stale,          # back-compat alias for the renderer
            "stage": st.get("stage"),
            "veto": st.get("veto"),
            "qualified": st.get("qualified"),
            "verdict": st.get("verdict"),
            "score": st.get("score"),
            "dev_sold": st.get("dev_sold"),
            "action": involved.get(mint),
            "smart_copy": int(e.get("smart_copy") or 0),   # 🧠 roster wallets
            "smart_watch": int(e.get("smart_watch") or 0),  # 👁 sensor wallets
        })
    # LIVE rows first (ranked by today's move), stale rows only fill the tail
    rows.sort(key=lambda r: (r["stale"], -r["day_pct"]))
    return rows[:max(1, int(limit or 1))]


def regime_allows(rate: float, n: int, lcfg, was_ok: bool) -> bool:
    min_samples = int(getattr(lcfg, "min_regime_samples", 10))
    if n < min_samples:
        return False
    bar = lcfg.regime_min_hit + (0.0 if was_ok else 0.05)
    return rate >= bar


SNIPE_WINDOW_S = 3.0
BUNDLE_BUCKET_S = 0.5           # ~one slot; same-bucket buys = orchestrated
TOTAL_SUPPLY = 1_000_000_000.0


def launch_intel(l: Launch) -> dict:
    """GMGN/trench.bot-style launch tape, from events we already stream:
    who sniped the first seconds, do they still hold, was it one entity."""
    snipers = {w: b for w, b in l.buyers.items() if b["t"] <= SNIPE_WINDOW_S}
    held = sum(max(0.0, b["tok"]) for b in snipers.values())
    buckets: dict[int, int] = {}
    for b in snipers.values():
        k = int(b["t"] / BUNDLE_BUCKET_S)
        buckets[k] = buckets.get(k, 0) + 1
    return {"snipers": len(snipers),
            "sniper_held_pct": round(100.0 * held / TOTAL_SUPPLY, 1),
            "bundle_wallets": max(buckets.values()) if buckets else 0,
            "buyers": len(l.buyers), "dev_sold": l.dev_sold,
            # pump.fun bonds at ~85 SOL raised: late-curve momentum is a
            # documented window; either way the model needs the coordinate
            "progress": round(min(1.0, l.sol_raised / 85.0), 3)}


def launch_taint(l: "Launch") -> dict | None:
    """Record-only birth-mechanics stamp (unfair-players study 2026-08-04):
    same-tx bundling / first-block sniping at BIRTH marks the 5-6x-worse
    cohort (bundle 1-2: 1.3% vs 7.7% up1.5, n=1,564). Known zeros are real
    zeros (a clean launch IS the base rate); no observed tape = None,
    unknown never stamps."""
    if l is None or not l.trades_seen:
        return None
    intel = launch_intel(l)
    return {"bundled": intel["bundle_wallets"],
            "snipers": intel["snipers"],
            "sniper_held_pct": intel["sniper_held_pct"]}


def intel_veto(intel: dict) -> str | None:
    """Only the documented-fatal patterns veto (everything is recorded):
    trench.bot: 3+ same-slot wallets is never chance; DeFade: >=15% supply
    held by the bundle = insiders control the launch. Dev selling = over."""
    if intel["dev_sold"]:
        return "dev sold"
    if intel["bundle_wallets"] >= 3 and intel["sniper_held_pct"] >= 15.0:
        return (f"bundled: {intel['bundle_wallets']} same-slot wallets "
                f"holding {intel['sniper_held_pct']:.0f}% of supply")
    return None


class LaunchLane:
    def __init__(self, cfg, rpc: Rpc, trader, log, tiers=None, tape=None,
                 audit=None):
        self.cfg = cfg
        self.rpc = rpc
        self.trader = trader
        self.log = log
        self.audit = audit or NullAudit()
        self.tiers = tiers            # wallet -> graded tier, or None
        self.tape = tape              # per-mint trade feed, or None
        from .v2gate import HotFeed
        from .waves import WaveRanker
        self.waveranker = WaveRanker(cfg.data_dir, log)
        self._wave_hot = HotFeed(cfg)   # TG-ignition map (empty if flag off)
        self.radar_tape_wants = None  # injected by app: () -> [mint] leaders
        from .freshminer import FreshMiner
        from .launch_history import LaunchHistoryStore
        miner_url = getattr(cfg.launch, "miner_rpc_url", "") or ""
        self.freshminer = FreshMiner(
            Rpc(miner_url) if miner_url else rpc, trader, log, self.audit,
            deep_per_hour=getattr(cfg.launch, "miner_deep_per_hour", 0))
        self.history_store = LaunchHistoryStore(cfg.data_dir, log)
        self._history_checkpoint_at = 0.0
        self.launches: dict[str, Launch] = {}
        self.book = CreatorBook(cfg.data_dir)
        self._lane_ok = False
        self._lane_flip_at = 0.0
        self.createq: asyncio.Queue = asyncio.Queue(maxsize=50)
        self.seen_creates = 0
        self.dropped = 0
        self._last_fetch = 0.0
        self._funders: dict[str, str | None] = {}   # creator -> funder cache
        self.winner_buyers: list[str] = []   # early buyers of graduated
                                             # launches -> scout nominations
        self._recheck: dict[str, float] = {}  # mint -> radar re-look due ts
        self._smartq: list[tuple[str, str]] = []  # (mint, wallet) pending
                                                  # funding-lineage vetting
        self._waves: dict[str, list] = {}    # word -> [weight, last_ts]:
                                             # the create stream IS social
                                             # data — deployers chase memes
                                             # in minutes; sign unknown, so
                                             # recorded into marks, not gated
        # insider-survivor watch (record-only): launches binned SOLELY for
        # dev-buy-too-high are the 9x-graduation cohort in our own corpus
        # (25+ SOL dev buys graduate 0.55% vs 0.06% base) — HBULL (dev 26.2
        # SOL, green at 2.2h, then 2.45x) fell in this exact crack. Survivors
        # get a shadow mark when they turn green at 2h+; nothing trades.
        self.insider_watch: dict[str, dict] = {}   # mint -> {t0, dev_buy, ...}

    def _insider_watch_note(self, launch: Launch, lcfg) -> None:
        """Record-only: a launch whose ONLY disqualification is a huge dev
        buy joins the survivor watch; a dev sell drops it (the thesis is
        'insiders still in'). Capped, RAM-only — losing the watch on restart
        forfeits recordings, never money."""
        if launch.dev_sold:
            self.insider_watch.pop(launch.mint, None)
            return
        if (launch.marked or launch.mint in self.insider_watch
                or launch.dev_buy_sol <= lcfg.max_dev_buy_sol):
            return
        if qualification_blocks(launch, lcfg) != ["dev-buy-too-high"]:
            return
        self.insider_watch[launch.mint] = {
            "t0": launch.t0,
            "dev_buy": round(launch.dev_buy_sol, 3),
            "raised": round(launch.sol_raised, 2),
            "sym": launch.symbol,
        }
        if len(self.insider_watch) > 50:
            oldest = min(self.insider_watch,
                         key=lambda m: self.insider_watch[m]["t0"])
            del self.insider_watch[oldest]

    def insider_survivor_check(self, tok) -> None:
        """Radar-side hook: a watched insider launch that turns 🟢 at 2h+
        is a survivor — mark it (evidence for a future entry lane; the
        thresholds get picked from these recordings, not anecdotes)."""
        info = self.insider_watch.get(tok.mint)
        if info is None:
            return
        age_h = (time.time() - info["t0"]) / 3600
        if age_h < INSIDER_SURVIVOR_MIN_AGE_H:
            return
        self.insider_watch.pop(tok.mint, None)      # one mark per launch
        self.trader.shadow.mark("insider-survivor", tok, extra={
            "dev_buy": info["dev_buy"],
            "raised": info["raised"],
            "age_at_mark_h": round(age_h, 2)})
        self.log(f"🏛 insider-survivor: {tok.symbol} dev "
                 f"{info['dev_buy']:.1f} SOL still standing at "
                 f"{age_h:.1f}h — recorded")
        self.audit.write("launch", "insider-survivor", mint=tok.mint,
                         decision="record", reason="green-after-2h",
                         evidence={"dev_buy_sol": info["dev_buy"],
                                   "raised": info["raised"],
                                   "age_h": round(age_h, 2),
                                   "confluence": tok.confluence,
                                   "liq": round(tok.liquidity_usd or 0)})

    def _tape_worthy(self, launch: Launch) -> bool:
        """Does this launch deserve a (metered) tape subscription?

        Gate OFF: every launch streams (legacy). Gate ON: only launches
        that could ever matter — dev-buy in the qualifying sweet spot,
        real SOL raised (late bloomers get picked up by the sweep), or a
        graded smart wallet already aboard. Most creates have dust dev
        buys and can never qualify; taping them bought nothing but bytes
        (894MB in the first budget hour, 2026-07-07)."""
        lcfg = self.cfg.launch
        if not getattr(lcfg, "tape_sub_gate", False):
            return True
        if launch.mint in self.trader.positions or launch.smart_buyers:
            return True
        if (lcfg.min_dev_buy_sol <= launch.dev_buy_sol
                <= lcfg.max_dev_buy_sol):
            return True
        return launch.sol_raised >= float(
            getattr(lcfg, "tape_sub_min_raise", 1.0))

    # ------------------------------------------------------------ intake

    def on_event(self, ev: dict):
        """The ingest seam: normalized create/trade events, any transport.
        A launch normally costs ZERO extra RPC — create events carry their
        own anchor data; create_sig is the decode-failure fallback that pays
        one tx fetch."""
        kind = ev.get("kind")
        if kind == "create":
            self.seen_creates += 1
            self._intake_create(ev)
        elif kind == "create_sig":
            self.seen_creates += 1
            try:
                self.createq.put_nowait(ev["sig"])
            except asyncio.QueueFull:
                self.dropped += 1
        elif kind == "trade":
            self._intake_trade(ev)

    def _wave_note(self, symbol: str) -> tuple[float, int]:
        """Score this name against the running launch-name waves, then add
        it. Returns (hottest matching wave weight BEFORE this launch, number
        of matching waves) — 'wave 14' means 14 recent same-word launches
        preceded this one: a narrative igniting, or already saturated."""
        from .scanner import MetaRadar
        now = time.time()
        words = MetaRadar._tokenize(symbol)
        hot, n = 0.0, 0
        for w in words:
            row = self._waves.setdefault(w, [0.0, now])
            row[0] *= 0.977 ** ((now - row[1]) / 60)   # ~30 min half-life
            row[1] = now
            if row[0] >= 2.0:
                n += 1
                hot = max(hot, row[0])
            row[0] += 1.0
        if len(self._waves) > 800:
            for w in sorted(self._waves, key=lambda k: self._waves[k][0])[:200]:
                del self._waves[w]
        return hot, n

    def _intake_create(self, ev: dict):
        if ev["mint"] in self.launches:
            return                       # duplicate create notification
        wave, _ = self._wave_note(ev.get("symbol") or "")
        try:
            from .scanner import MetaRadar
            self.waveranker.note(MetaRadar._tokenize(ev.get("symbol") or ""),
                                 ev["mint"])
        except Exception:
            pass                         # ranking never blocks intake
        self.launches[ev["mint"]] = Launch(
            mint=ev["mint"], creator=ev["creator"], curve=ev["curve"],
            t0=time.time(), symbol=(ev.get("symbol") or "")[:12],
            dev_buy_sol=ev["dev_buy_sol"], mayhem=bool(ev.get("mayhem")),
            name_wave=round(wave, 1))
        self.audit.write(
            "launch", "create",
            mint=ev["mint"],
            creator=ev["creator"],
            decision="watch",
            reason="new-launch",
            evidence={"symbol": ev.get("symbol") or "",
                      "dev_buy_sol": ev["dev_buy_sol"],
                      "name_wave": round(wave, 1),
                      "mayhem": bool(ev.get("mayhem"))},
        )
        lcfg = self.cfg.launch
        if (self.tape is not None and not self.tape.shedding
                and (self._lane_ok or getattr(lcfg, "tape_when_parked", False))
                and self._tape_worthy(self.launches[ev["mint"]])):
            # close the first-100 gap: subscribe the tape NOW — the very
            # first trades are where snipers/bundles show; sync reconciles
            self.tape.ws.want(ev["mint"])
        self.log(f"🚀 launch: {ev.get('symbol') or ev['mint']} "
                 f"dev buy {ev['dev_buy_sol']:.2f} SOL "
                 f"(watching {len(self.launches)})")

    def _intake_trade(self, tr: dict):
        """The launch tape (snipers/bundles/dev-sells), zero marginal RPC.

        ``backfill``-tagged trades (gap recovery) carry the tx blockTime as
        ``ts``: age math uses the REAL trade time, so a replayed
        block-second-5 dev sell records 5s, not the recovery delay. A
        tagged trade without a usable ts cannot be placed honestly and is
        refused — a replay must never masquerade as live tape."""
        l = self.launches.get(tr["mint"])
        if l is None:
            return
        if tr.get("backfill"):
            at = tr.get("ts")
            # nonpositive ts is unplaceable, same refusal as missing
            # (validator W4: ts=0 slipped the type check into age math)
            if isinstance(at, bool) or not isinstance(at, (int, float)) \
                    or at <= 0:
                return
            at = float(at)
        else:
            at = time.time()
        l.trades_seen += 1
        if tr["user"] == l.creator and not tr["is_buy"]:
            if not l.dev_sold:
                l.dev_sold = True
                l.dev_sold_age_s = max(0.0, at - l.t0)
            return
        b = l.buyers.get(tr["user"])
        if b is None:
            if len(l.buyers) >= 100:      # first-100 window is the signal
                return
            b = l.buyers[tr["user"]] = {"tok": 0.0, "sol": 0.0,
                                        "t": max(0.0, at - l.t0)}
        b["tok"] += tr["tok"] if tr["is_buy"] else -tr["tok"]
        if tr["is_buy"]:
            b["sol"] += tr["sol"]
            # smart money: a wallet the scout has ALREADY graded profitable
            # is buying this launch — the database becomes an entry signal
            if self.tiers is not None:
                tier = l.smart_buyers.get(tr["user"])
                if tier is None and tr["user"] not in l.smart_buyers:
                    tier = self.tiers(tr["user"])
                    if tier in ("proven", "promising"):
                        l.smart_buyers[tr["user"]] = tier
                        self._smartq.append((l.mint, tr["user"]))
                        self.log(f"🧲 {tier} wallet {tr['user']} bought "
                                 f"{l.symbol or l.mint} {tr['sol']:.2f} "
                                 f"SOL ({len(l.smart_buyers)} smart)")
                        self.audit.write(
                            "launch", "smart-buyer",
                            mint=l.mint,
                            wallet=tr["user"],
                            decision="note",
                            reason=tier,
                            evidence={"symbol": l.symbol,
                                      "sol": tr["sol"],
                                      "smart_buyers": len(l.smart_buyers)},
                        )
                    else:
                        tier = None
                if tier and tier != "insider":
                    l.smart_sol += tr["sol"]

    def on_program_log(self, _addr: str, sig: str, logs: list[str]):
        """Raw-log adapter (Helius logsSubscribe payloads) over on_event."""
        if not any("Instruction: Create" in ln for ln in logs):
            self.on_trade_logs(logs)
            return
        ev = decode_create_logs(logs)
        self.on_event({"kind": "create", **ev} if ev
                      else {"kind": "create_sig", "sig": sig})

    def on_trade_logs(self, logs: list[str]):
        import base64
        for ln in logs:
            if not ln.startswith("Program data: "):
                continue
            try:
                raw = base64.b64decode(ln[14:])
            except Exception:
                continue
            tr = parse_trade_event(raw)
            if tr:
                self.on_event({"kind": "trade", **tr})

    async def _handle_create(self, sig: str):
        tx = await self.rpc.transaction(sig)
        if not tx or (tx.get("meta") or {}).get("err") is not None:
            return
        msg = (tx.get("transaction") or {}).get("message") or {}
        keys = msg.get("accountKeys") or []
        creator = next((k["pubkey"] for k in keys
                        if isinstance(k, dict) and k.get("signer")), None)
        mints = {row.get("mint") for row in
                 ((tx.get("meta") or {}).get("postTokenBalances") or [])}
        mints = {m for m in mints if m and m.endswith("pump")} or mints
        if not creator or not mints:
            return
        mint = sorted(mints)[0]
        if mint in self.launches:
            return
        dev_buy = sum(e["sol_amount"] for e in
                      parse_swaps(tx, creator, await S.sol_price())
                      if e["side"] == "BUY" and e["mint"] == mint)
        try:
            curve = curve_address(mint)
        except Exception:
            return
        self.launches[mint] = Launch(
            mint=mint, creator=creator, curve=curve,
            t0=float(tx.get("blockTime") or time.time()), dev_buy_sol=dev_buy)
        self.audit.write(
            "launch", "create",
            mint=mint,
            creator=creator,
            decision="watch",
            reason="create-sig-fallback",
            evidence={"dev_buy_sol": round(dev_buy, 3), "sig": sig},
        )
        self.log(f"🚀 launch: {mint} dev buy {dev_buy:.2f} SOL "
                 f"(watching {len(self.launches)})")

    async def _creator_snapshot(self, launch: Launch) -> list:
        """Cheap forensics for the dataset: wallet age + activity count.
        Returns the signature page so the funder walk can reuse it."""
        sigs = await self.rpc.signatures(launch.creator, limit=25)
        launch.creator_txs = len(sigs)
        times = [s.get("blockTime") for s in sigs if s.get("blockTime")]
        if times:
            launch.creator_age_days = round(
                (time.time() - min(times)) / 86400, 2)
        return sigs

    async def _finalize(self, launch: Launch):
        """Book the launch's OUTCOME to its creator (and, for real rugs, walk
        one hop to the funder). This is how the lineage book learns."""
        if launch.outcome_recorded:
            return
        launch.outcome_recorded = True
        outcome = classify_outcome(launch.peak_sol, launch.sol_raised,
                                   launch.complete)
        if (outcome == "rugged" and launch.funder is None):
            try:                          # rugs are rare; the walk is bounded
                launch.funder = await funding_source(self.rpc, launch.creator)
            except Exception:
                pass
        self.book.record(launch.creator, outcome, launch.funder)
        self._record_outcome(launch, outcome)
        try:
            self.history_store.finalize(launch, outcome)
        except Exception as exc:
            # Evidence storage is deliberately outside the trading contract.
            self.log(f"launch history finalize failed: {exc}")
        if outcome == "graduated" and launch.buyers:
            # the tape's gift: wallets that bought BEFORE graduation —
            # early conviction, but not bundle-timed (t < 2s = sniper
            # infrastructure, not judgment) and not dust. The scout
            # grades them like any other candidate; this only nominates.
            early = sorted(((w, b) for w, b in launch.buyers.items()
                            if b["t"] >= 2.0 and b["sol"] >= 0.1),
                           key=lambda kv: kv[1]["t"])[:10]
            self.winner_buyers.extend(w for w, _ in early)
            del self.winner_buyers[:-200]     # bounded: newest wins

    def _record_outcome(self, launch: Launch, outcome: str):
        """Every finalized launch writes one row to data/launches.jsonl —
        the full feature set WITH its outcome. Shadow marks only snapshot
        the ~1% that qualify; this is the training corpus for the learned
        scorer, and it was being thrown away 29k times a day.

        `t` is OUTCOME time (when this row was written, i.e. when the
        launch resolved rugged/faded/graduated) — NOT creation time, despite
        insider.py having read it as `created_ts` for years (2026-07-31 bug:
        83.6% of first-buy events precede their mint's `t`). `t0` is the
        real creation time (Launch.t0: time.time() on the PumpPortal create
        path, on-chain blockTime on the RPC-fallback path — see :569/:686).
        Rows written before this change (2026-07-31) have no `t0`."""
        import json
        import os
        try:
            intel = launch_intel(launch)
            row = {"t": round(time.time()), "t0": round(launch.t0, 3),
                   "mint": launch.mint,
                   "sym": launch.symbol, "creator": launch.creator,
                   "funder": launch.funder, "outcome": outcome,
                   "mayhem": int(launch.mayhem), "wave": launch.name_wave,
                   "dev_buy": round(launch.dev_buy_sol, 3),
                   "peak_sol": round(launch.peak_sol, 2),
                   "raised": round(launch.sol_raised, 2),
                   "trades": launch.trades_seen, "buyers": len(launch.buyers),
                   "smart": len(launch.smart_buyers),
                   "insiders": sum(1 for v in launch.smart_buyers.values()
                                   if v == "insider"),
                   "qualified": launch.marked,
                   "creator_age_d": launch.creator_age_days,
                   "creator_txs": launch.creator_txs,
                   "snipers": intel["snipers"],
                   "bundle_wallets": intel["bundle_wallets"],
                   "sniper_held_pct": intel["sniper_held_pct"]}
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            with open(os.path.join(self.cfg.data_dir, "launches.jsonl"),
                      "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
            self.audit.write(
                "launch", "outcome",
                mint=launch.mint,
                creator=launch.creator,
                decision=outcome,
                reason=("qualified" if launch.marked else
                        ",".join(qualification_blocks(launch, self.cfg.launch))
                        or "not-qualified"),
                evidence=row,
            )
        except Exception:
            pass                     # the book must never die for the log

    # ------------------------------------------------------------ the loop

    async def _vet_smart(self):
        """Funding-lineage check on newly noted smart buyers: a 'smart'
        wallet funded by the launch's creator lineage is an insider whose
        buy is choreography, not conviction."""
        while self._smartq:
            mint, wallet = self._smartq.pop()
            l = self.launches.get(mint)
            if l is None:
                continue
            if wallet not in self._funders:
                try:
                    self._funders[wallet] = await funding_source(self.rpc,
                                                                 wallet)
                except Exception:
                    self._funders[wallet] = None
            funder = self._funders[wallet]
            linked = {l.creator, l.funder, self._funders.get(l.creator)}
            linked.discard(None)
            if wallet == l.creator or (funder and funder in linked):
                l.smart_buyers[wallet] = "insider"
                self.log(f"🕵 not smart, insider: {wallet} shares "
                         f"funding lineage with {l.symbol or l.mint} "
                         f"— 🧲 revoked")
                self.audit.write(
                    "launch", "smart-buyer",
                    mint=mint,
                    wallet=wallet,
                    decision="revoke",
                    reason="shared-funding-lineage",
                    evidence={"funder": funder, "linked": sorted(linked)},
                )

    def recheck_due(self, limit: int = 20) -> list[str]:
        """Mints whose post-watch radar look is due (drained once each)."""
        now = time.time()
        due = sorted((t, m) for m, t in self._recheck.items()
                     if t <= now)[:max(1, limit)]
        for _t, m in due:
            del self._recheck[m]
        return [m for _t, m in due]

    async def _sweep(self):
        """Read every watched curve in one RPC call; decide on qualifiers."""
        lcfg = self.cfg.launch
        now = time.time()
        await self._vet_smart()      # insiders lose 🧲 before probes fire
        # prune: too old, graduated, or dead
        horizon = lcfg.watch_min * 60 + 300
        recheck_min = float(getattr(lcfg, "recheck_min", 0) or 0)
        recheck_floor = float(getattr(lcfg, "recheck_min_sol_raised", 3.0))
        for m in [m for m, l in self.launches.items()
                  if l.age_s > horizon and m not in self.trader.positions]:
            launch = self.launches.pop(m)
            # a birth that raised real money gets ONE radar look later —
            # the watch window ends at ~10min, but the "ignites in dead
            # air" class (MEMEDb) lights up after everyone stopped looking
            if (recheck_min > 0 and not launch.dev_sold
                    and launch.sol_raised >= recheck_floor):
                self._recheck[m] = now + recheck_min * 60
                if len(self._recheck) > 5000:      # bound on create storms
                    oldest = sorted(self._recheck,
                                    key=self._recheck.get)[:1000]
                    for om in oldest:
                        del self._recheck[om]
            await self._finalize(launch)
        watch = [l for l in self.launches.values()
                 if l.age_s <= horizon or l.mint in self.trader.positions]
        if self.tape is not None:
            # tape priority: positions (dev-sold exits) > the youngest
            # unmarked launches (the first-100-buyer window is where
            # sniper/bundle intel forms, BEFORE qualification) > qualifiers
            crit = {l.mint for l in watch if l.mint in self.trader.positions}
            # radar leaders are the near-entry tier (spec §8) — they stream
            # regardless of the launch lane's own regime state
            radar = []
            if self.radar_tape_wants is not None:
                try:
                    radar = [m for m in self.radar_tape_wants()
                             if m not in crit]
                except Exception:
                    radar = []
            if (not self._lane_ok
                    and not getattr(lcfg, "tape_when_parked", False)):
                self.tape.sync(sorted(crit) + radar, critical=crit)
            else:
                seen_ = crit | set(radar)
                young = [l.mint for l in sorted(watch, key=lambda l: l.age_s)
                         if not l.marked and l.mint not in seen_
                         and self._tape_worthy(l)]
                qual = [l.mint for l in watch
                        if l.marked and l.mint not in seen_]
                self.tape.sync(sorted(crit) + radar + young + qual,
                               critical=crit)
        # curve-read tiering: young/marked/position mints read every sweep;
        # the cold tail (mostly dying launches) every other sweep — measured
        # 2026-07-07: watched-curve reads were a top Helius HTTP line
        self._sweep_n = getattr(self, "_sweep_n", 0) + 1
        if self._sweep_n % 3 == 0:       # ~60s: rank the living name-waves
            try:
                self.waveranker.rank(self.launches, self._wave_hot.mints())
            except Exception:
                pass
        if self._sweep_n % 2:
            watch = [l for l in watch if l.age_s < 600 or l.marked
                     or l.mint in self.trader.positions]
        if not watch:
            self._checkpoint_history(now)
            return
        accounts = await self.rpc.get_accounts_b64([l.curve for l in watch])
        solp = await S.sol_price()
        for launch, acct in zip(watch, accounts):
            if not acct or not acct.get("data"):
                continue
            state = parse_curve(acct["data"][0])
            if not state:
                continue
            launch.sol_raised = state["sol_raised"]
            launch.peak_sol = max(launch.peak_sol, launch.sol_raised)
            launch.price_sol = state["price_sol"]
            launch.complete = state["complete"]
            observed_at = time.time()
            sample = curve_sample(launch, state, solp, observed_at)
            if observed_at - launch.t0 <= horizon:
                launch.curve_history.append(sample)
            launch.history.append((sample[1], launch.sol_raised))
            if launch.complete:
                await self._finalize(launch)      # graduation books instantly
            self.freshminer.consider(launch)     # watch-only, budget-gated
            self._insider_watch_note(launch, lcfg)
            price_usd = launch.price_sol * solp if solp else 0.0

            # feed held launch positions through the normal exit ladder
            if launch.mint in self.trader.positions and price_usd:
                if launch.dev_sold:
                    self.log(f"💀 dev sold {launch.symbol or launch.mint} "
                             f"— exiting now")
                    await self.trader.close(launch.mint, price_usd,
                                            "dev-sold", solp)
                else:
                    await self.trader.tick(launch.mint, price_usd, None, solp)
                continue

            # smart-money lane: a graded-profitable wallet bought this
            # launch — mark the signal first (evidence), probe only if the
            # lane's own shadow record and a proven-tier buyer both say so
            if (launch.smart_buyers and not launch.smart_marked
                    and not launch.dev_sold and price_usd):
                launch.smart_marked = True
                stok = Token(mint=launch.mint,
                             symbol=launch.symbol or f"pump:{launch.mint[:4]}",
                             price_usd=price_usd,
                             liquidity_usd=launch.sol_raised * (solp or 0) * 2,
                             pair_created_ms=int(launch.t0 * 1000),
                             score=60.0, safety=50.0, momentum=60.0,
                             verdict="🟡")
                stok.sources.add("pump-launch")
                self.trader.shadow.mark("launch-smart", stok, extra={
                    "dev_buy": round(launch.dev_buy_sol, 3),
                    "mayhem": int(launch.mayhem),
                    "velocity": round(launch.velocity, 2),
                    "sol_raised": round(launch.sol_raised, 2),
                    "smart_buyers": len(launch.smart_buyers),
                    "smart_proven": sum(1 for t in launch.smart_buyers.values()
                                        if t == "proven"),
                    "smart_insiders": sum(1 for t in launch.smart_buyers.values()
                                          if t == "insider"),
                    "smart_sol": round(launch.smart_sol, 2)})
                srate, sn = self.trader.shadow.recent_hit_rate(
                    kinds=("launch-smart",), lookback=lcfg.regime_lookback)
                open_launch = sum(1 for p in self.trader.positions.values()
                                  if p.reason.startswith("launch"))
                self.audit.write(
                    "launch", "smart-probe",
                    mint=launch.mint,
                    creator=launch.creator,
                    decision="measure",
                    reason="smart-buyers",
                    evidence={"symbol": launch.symbol,
                              "smart_buyers": len(launch.smart_buyers),
                              "smart_proven": sum(
                                  1 for t in launch.smart_buyers.values()
                                  if t == "proven"),
                              "smart_sol": round(launch.smart_sol, 2),
                              "hit_rate": round(srate, 3),
                              "samples": sn},
                )
                # separate the REAL blocks from the regime park: a coin blocked
                # only by regime is an exploration-probe candidate (the parked
                # lane still needs real outcomes to re-arm its gate), but every
                # other block must still veto.
                smart_block = None
                if not lcfg.enabled:
                    smart_block = "disabled"
                elif "proven" not in launch.smart_buyers.values():
                    smart_block = "no-proven-smart-buyer"
                elif open_launch >= lcfg.max_positions:
                    smart_block = "max-launch-positions"
                else:
                    breaker = self.trader.breaker(solp)
                    blocked = self.book.blocked(launch.creator, launch.funder)
                    smart_block = breaker or blocked
                regime_parked = (not smart_block
                                 and not regime_allows(srate, sn, lcfg,
                                                       was_ok=True))
                if smart_block:
                    self.audit.write(
                        "launch", "smart-probe",
                        mint=launch.mint,
                        creator=launch.creator,
                        decision="skip",
                        reason=smart_block,
                        evidence={"hit_rate": round(srate, 3),
                                  "samples": sn,
                                  "open_launch": open_launch},
                    )
                elif regime_parked:
                    # only regime stands between us and this entry: spend one
                    # of the day's exploration probes on it, else record parked
                    took = await self.trader._maybe_explore_probe(
                        "launch-smart", stok, solp)
                    if not took:
                        self.audit.write(
                            "launch", "smart-probe",
                            mint=launch.mint,
                            creator=launch.creator,
                            decision="skip",
                            reason="launch-smart-regime-parked",
                            evidence={"hit_rate": round(srate, 3),
                                      "samples": sn,
                                      "open_launch": open_launch},
                        )
                else:
                    # audit AFTER open(): its gates (lineage/budget/slots)
                    # can refuse, and a pre-booked "enter" row is a phantom
                    # trade in every readout (same fix the copy lanes got)
                    ok = await self.trader.open(stok, lcfg.base_sol,
                                                "launch-smart", "", solp)
                    self.audit.write(
                        "launch", "smart-probe",
                        mint=launch.mint,
                        creator=launch.creator,
                        decision="enter" if ok else "blocked",
                        reason="proven-smart-buyer" if ok
                               else "open-gates-refused",
                        evidence={"hit_rate": round(srate, 3),
                                  "samples": sn,
                                  "smart_sol": round(launch.smart_sol, 2)},
                    )

            if launch.marked or not qualifies(launch, lcfg):
                continue
            launch.marked = True
            sigs = await self._creator_snapshot(launch)
            # serial deployers relaunch within seconds — funding is
            # immutable per wallet, so one walk serves every relaunch
            if launch.creator in self._funders:
                launch.funder = self._funders[launch.creator]
            else:
                try:
                    launch.funder = await funding_source(
                        self.rpc, launch.creator, sigs=sigs)
                except Exception:
                    pass
                self._funders[launch.creator] = launch.funder
                if len(self._funders) > 4000:
                    self._funders.pop(next(iter(self._funders)))
            taint = self.book.taint(launch.creator, launch.funder)
            intel = launch_intel(launch)
            veto = intel_veto(intel) or self.book.blocked(launch.creator,
                                                          launch.funder)
            tok = Token(mint=launch.mint,
                        symbol=launch.symbol or f"pump:{launch.mint[:4]}",
                        price_usd=price_usd,
                        liquidity_usd=launch.sol_raised * (solp or 0) * 2,
                        pair_created_ms=int(launch.t0 * 1000),
                        score=55.0, safety=50.0, momentum=60.0, verdict="🟡")
            tok.sources.add("pump-launch")
            self.trader.shadow.mark("launch", tok, extra={
                "dev_buy": round(launch.dev_buy_sol, 3),
                "mayhem": int(launch.mayhem),
                "wave": launch.name_wave,
                "smart_buyers": len(launch.smart_buyers),
                "smart_sol": round(launch.smart_sol, 2),
                "velocity": round(launch.velocity, 2),
                "sol_raised": round(launch.sol_raised, 2),
                "creator_age_d": launch.creator_age_days,
                "creator_txs": launch.creator_txs,
                **{f"taint_{k}": v for k, v in taint.items()},
                **intel})
            self.log(f"🚀 qualifier: {launch.symbol or launch.mint} "
                     f"{launch.velocity:.1f} SOL/min, "
                     f"{launch.sol_raised:.1f} raised, "
                     f"dev {launch.dev_buy_sol:.2f}")
            self.audit.write(
                "launch", "qualifier",
                mint=launch.mint,
                creator=launch.creator,
                decision="qualify",
                reason="launch-bar-met",
                evidence={"symbol": launch.symbol,
                          "velocity": round(launch.velocity, 2),
                          "sol_raised": round(launch.sol_raised, 2),
                          "dev_buy_sol": round(launch.dev_buy_sol, 3),
                          "wave": launch.name_wave,
                          **intel},
            )
            if veto:
                self.log(f"💀 veto {launch.symbol or launch.mint}: {veto}")
                self.audit.write(
                    "launch", "probe",
                    mint=launch.mint,
                    creator=launch.creator,
                    decision="reject",
                    reason=veto,
                    evidence={"symbol": launch.symbol, **intel},
                )
                continue
            if launch.velocity > lcfg.max_sol_velocity:
                # fill rate is non-monotonic: our own ledger (870 scored)
                # shows >10 SOL/min fills are 70-79% dead within the hour —
                # coordinated buying, and the entry is their exit. The mark
                # above still records it; only the spend is refused.
                self.log(f"🌡 too hot {launch.symbol or launch.mint}: "
                         f"{launch.velocity:.0f} SOL/min — coordinated-fill "
                         f"zone, watching only")
                self.audit.write(
                    "launch", "probe",
                    mint=launch.mint,
                    creator=launch.creator,
                    decision="shadow-only",
                    reason="too-hot",
                    evidence={"velocity": round(launch.velocity, 2),
                              "max_velocity": lcfg.max_sol_velocity},
                )
                continue
            # the lane's own shadow record governs whether it may spend:
            # a 4%-hit signal parks itself and re-arms only on evidence
            rate, n = self.trader.shadow.recent_hit_rate(
                kinds=("launch",), lookback=lcfg.regime_lookback)
            lane_ok = regime_allows(rate, n, lcfg, self._lane_ok)
            # dwell: with ~20 scored samples one p60 fill moves the rate more
            # than the hysteresis gap — state changes lock for 30 minutes so
            # sampling noise can't toggle spending every few marks
            if (lane_ok != self._lane_ok
                    and time.time() - self._lane_flip_at >= 1800):
                self._lane_ok = lane_ok
                self._lane_flip_at = time.time()
                self.log(f"🚀 {'☀ launch lane re-armed' if lane_ok else '🌧 launch lane parked'}: "
                         f"{rate:.0%} hit over last {n} scored")
            lane_ok = self._lane_ok
            # startswith: launch-smart positions occupy the same lane budget
            # (audit 2026-07-06 flagged `==` letting them bypass the cap)
            open_launch = sum(1 for p in self.trader.positions.values()
                              if p.reason.startswith("launch"))
            launch_block = None
            if not lcfg.enabled:
                launch_block = "disabled"
            elif not lane_ok:
                launch_block = "launch-regime-parked"
            elif open_launch >= lcfg.max_positions:
                launch_block = "max-launch-positions"
            else:
                breaker = self.trader.breaker(solp)
                launch_block = breaker or (None if price_usd else "no-price")
            if launch_block:
                self.audit.write(
                    "launch", "probe",
                    mint=launch.mint,
                    creator=launch.creator,
                    decision="shadow-only",
                    reason=launch_block,
                    evidence={"hit_rate": round(rate, 3), "samples": n,
                              "open_launch": open_launch,
                              "price_usd": price_usd},
                )
            else:
                # audit AFTER open(): see smart-probe above
                ok = await self.trader.open(tok, lcfg.base_sol, "launch",
                                            "", solp)
                self.audit.write(
                    "launch", "probe",
                    mint=launch.mint,
                    creator=launch.creator,
                    decision="enter" if ok else "blocked",
                    reason="launch-probe" if ok else "open-gates-refused",
                    evidence={"hit_rate": round(rate, 3), "samples": n,
                              "price_usd": price_usd},
                )
        try:
            await self.freshminer.tick(self.launches, solp)
        except Exception:
            pass                        # measurement never breaks the sweep
        self._checkpoint_history()

    def _checkpoint_history(self, now: float | None = None) -> None:
        now = time.time() if now is None else float(now)
        if now - self._history_checkpoint_at < 60.0:
            return
        self._history_checkpoint_at = now
        try:
            self.history_store.checkpoint(self.launches, now=now)
        except Exception as exc:
            self.log(f"launch history checkpoint failed: {exc}")

    async def run(self, stop: asyncio.Event):
        try:
            if self.trader.executor is not None:
                self.log("🚀 launch lane is paper-only — refusing to arm in live mode")
                return
            while not stop.is_set():
                # drain create queue with pacing
                try:
                    sig = self.createq.get_nowait()
                    gap = CREATE_FETCH_MIN_GAP - (time.monotonic() - self._last_fetch)
                    if gap > 0:
                        await asyncio.sleep(gap)
                    self._last_fetch = time.monotonic()
                    try:
                        await self._handle_create(sig)
                    except Exception:
                        pass
                    continue
                except asyncio.QueueEmpty:
                    pass
                try:
                    await self._sweep()
                except Exception as e:
                    self.log(f"🚀 sweep error: {e!r}")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=20)
                    return
                except asyncio.TimeoutError:
                    pass
        finally:
            if self.launches:
                self.history_store.checkpoint(self.launches)
            self.history_store.close()
