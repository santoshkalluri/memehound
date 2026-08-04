"""Wallet mining — step 2 of the research queue. COLLECTION ONLY.

Spec: ``projectmap/research-queue/step2-spec.md``.

One line: pick a coin that ran, ask GMGN who made money on it, label every row,
append it to this job's own files. **Nothing in memehound reads those files.**

What this module is NOT allowed to do, and does not do:
  * it never trades, grades, nominates, or touches the wallet roster
  * it never opens ``memehound.db`` for writing (``mode=ro`` + ``query_only``)
  * it never appends to a file another component owns — three new files only
  * it never calls the GMGN CLI itself; every call goes through
    ``sources._gmgn_json`` so the shared limiter, the 429 backoff and the call
    meter all apply

Why a long-lived loop and not a 2-minute systemd timer: the GMGN leaky bucket
in ``sources._gmgn_wait_for_budget`` is **module-level state in one process**.
A timer would start a fresh process per visit, reset the bucket to full burst
every time, and defeat the pacing this job exists to respect.

Why its own call meter file: ``gmgn_meter`` loads the day's totals once per
process and then rewrites the whole file (``gmgn_meter.py:114-123``). Two
processes sharing ``data/gmgn-spent.json`` would clobber each other's counts
and silently corrupt the bot's number. ``MEMEHOUND_GMGN_METER_PATH`` (already
supported, ``gmgn_meter.py:49-50``) points this job at its own file instead.

Config footprint: **none**. ``gmgn.holders_enabled`` / ``gmgn.traders_enabled``
(``config.yaml:431-432``) gate only ``sources.gmgn_token_deep`` — the sole two
readers are ``sources.py:1043`` and ``sources.py:1052``. This job calls
``_gmgn_json(["token", "traders", ...])`` directly and is unaffected by them.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import statistics
import sys
import time
import uuid

from . import config as mh_config
from . import gmgn_meter
from . import sources as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "memehound.db")
OUT_WALLETS = os.path.join(ROOT, "data", "coin-winners.jsonl")
OUT_COINS = os.path.join(ROOT, "data", "coin-winners-coins.jsonl")
OUT_RUNS = os.path.join(ROOT, "data", "coin-winners-runs.jsonl")
STATE_PATH = os.path.join(ROOT, "data", "coin-winners-state.json")

SCHEMA_V = 1

# ----------------------------------------------------------------- selection

# How far back the price-series scan reads. The `radar` stage — the only
# high-frequency carrier of fdv — is capped at 1.5M rows and MEASURED
# 2026-08-02 to retain 56.5h, so 48h is the longest window with complete
# coverage. Beyond it the series thins out and runs stop being detectable.
LOOKBACK_H = 48.0

MIN_RUN_MULT = 5.0            # spec: a coin that "ran" is >=5x
MIN_POOL_USD = 10_000.0       # spec: require a real pool at some point
STALE_LIQ_RATIO = 2.0         # spec: liquidity > 2x fdv = stale quote
FAKE_SUPPLY_RATIO = 1000.0    # spec: fdv > 1000x liquidity = fake supply

# NOT in the spec, added 2026-08-02 after eyeballing raw series (see CHANGELOG).
# Without it PRETZEL scored 14,704,400x off a single `fdv=0.03, liq=0.03`
# gecko quote, and TNOS scored 89,015x off a `fdv=1358, liq=97` pump-curve dust
# pool sampled after the coin had already run. Both are quote artefacts, not
# runs. A sample below this floor on EITHER side is not a real market.
SAMPLE_FLOOR_USD = 1_000.0

# Also not in the spec. `run_mult` is computed FORWARD IN TIME: the peak must
# occur at or after the trough. "Peak divided by lowest observed" counts a coin
# that had already run before we first saw it and then got sampled once against
# a dust pool — measured on CATE (mint GXWV…), whose $12.09M sheet at -27.7h
# was divided by a $1,372 dust-pool sheet at -25.0h to manufacture 8,823x.
# `run_mult_unordered` is still recorded so the two are comparable later.
FORWARD_ONLY = True

# Do not mine a coin whose run finished long ago: the trader list has moved on
# and the +12h/+24h slots would fire against a dead market.
PEAK_MAX_AGE_H = 36.0

# NOT a filter — a FLAG. MEASURED 2026-08-02 over the 208 coins that qualified
# in the last 48h, fdv/liquidity at the peak sample: p50 4.1, p75 6.4, p90 11.5,
# p95 15.5, then a cliff to p98 121. Exactly 4 coins sit above 50, and those 4
# are the ones whose peaks are visibly wrong (WOJAK read $4.49B from a meteora
# quote while a concurrent gmgn quote said $1.8M). The spec's fake-supply gate
# of 1000x is ~60x looser than the real distribution and catches none of them.
# They are still real, liquid coins worth mining wallets from, so they are NOT
# excluded — but every row they produce carries `quote_suspect` so their
# `peak_fdv` can be discarded downstream without discarding their wallets.
QUOTE_SUSPECT_FDV_LIQ = 50.0

SELECT_REFRESH_S = 1800.0     # rescan the DB every 30 min, never per visit
STATE_KEEP_S = 96 * 3600.0    # forget a coin 4 days after qualification

# -------------------------------------------------------------------- pacing

# Spec: one coin-visit every ~2.2 min, its 17 calls 3.5s apart, then idle.
# Never a batch: a 20-minute burst would hit ~78% of GMGN's bucket.
COIN_INTERVAL_S = 132.0
CALL_INTERVAL_S = 3.5
LIVE_QUOTE_MAX_AGE_S = 2 * 3600.0    # "still alive" test for the +12h/+24h slots

VISIT_SLOTS = (("t0", 0.0), ("t12", 12 * 3600.0), ("t24", 24 * 3600.0))

# -------------------------------------------------------------------- slices

# 5 orderings x `token traders`, no tag filter.
TRADER_ORDERS = ("profit", "unrealized_profit", "amount_percentage",
                 "buy_volume_cur", "sell_volume_cur")
# 10 tag slices x `token traders`. The spec fixes the tags but not the ordering
# for them; `profit` is used because the question this job asks is "who made
# money", and every row records its own `order_by` so the choice is auditable.
TAG_ORDER = "profit"
TRADER_TAGS = ("smart_degen", "renowned", "fresh_wallet", "dev", "sniper",
               "rat_trader", "bundler", "transfer_in", "dex_bot",
               "bluechip_owner")
# plus `token holders` x 2 orderings.
HOLDER_ORDERS = ("unrealized_profit", "amount_percentage")

LIMIT = 100                   # GMGN's documented maximum


def slices() -> list[dict]:
    """The 17 calls made on every coin-visit, in firing order."""
    out = [{"command": "token traders", "order_by": o, "tag": None}
           for o in TRADER_ORDERS]
    out += [{"command": "token traders", "order_by": TAG_ORDER, "tag": t}
            for t in TRADER_TAGS]
    out += [{"command": "token holders", "order_by": o, "tag": None}
            for o in HOLDER_ORDERS]
    return out


SLICES = slices()
assert len(SLICES) == 17, len(SLICES)


# ------------------------------------------------------------------ plumbing

def _f(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _i(x, default=None):
    v = _f(x)
    return default if v is None else int(v)


def _utc(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _append(path: str, rows) -> int:
    """Append JSONL. Creates the file; never truncates, never reads it back."""
    n = 0
    with open(path, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, separators=(",", ":"),
                                default=str) + "\n")
            n += 1
        fh.flush()
        os.fsync(fh.fileno())
    return n


def _ro_db(path: str = DB_PATH) -> sqlite3.Connection:
    """Read-only handle on the live ~12 GB audit DB. Both guards, always."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30.0)
    con.execute("PRAGMA query_only=1")
    return con


# ----------------------------------------------------------------- the picker

# `evidence` carries the sheet on the first look at a mint each hour; repeats
# are slimmed to {"evidence_ref": "hourly"} (audit.py:110). Some writers put
# the same fields at the top level, so both paths are read.
_SERIES_SQL = """
select mint,
       coalesce(json_extract(payload_json, '$.evidence.fdv'),
                json_extract(payload_json, '$.fdv')),
       coalesce(json_extract(payload_json, '$.evidence.liquidity_usd'),
                json_extract(payload_json, '$.liquidity_usd')),
       coalesce(json_extract(payload_json, '$.evidence.symbol'),
                json_extract(payload_json, '$.symbol'), symbol),
       coalesce(json_extract(payload_json, '$.evidence.age_min'),
                json_extract(payload_json, '$.age_min')),
       t
  from events
 where t > ?
   and mint is not null
   and payload_json like '%"fdv"%'
"""


def _usable(fdv, liq) -> bool:
    """One price sample survives only if it could be a real market."""
    if fdv is None or liq is None:
        return False
    if fdv < SAMPLE_FLOOR_USD or liq < SAMPLE_FLOOR_USD:
        return False
    if liq > STALE_LIQ_RATIO * fdv:       # stale quote
        return False
    if fdv > FAKE_SUPPLY_RATIO * liq:     # fake supply
        return False
    return True


def read_series(con: sqlite3.Connection, lookback_h: float = LOOKBACK_H,
                now: float | None = None) -> dict[str, list]:
    """mint -> [(t, fdv, liquidity, symbol, age_min)], oldest first.

    Joined by MINT ONLY. Symbols are not unique: six live mints share `CATE`.
    EVM `0x…` addresses are dropped; this job is Solana-only.
    """
    now = now or time.time()
    per: dict[str, list] = {}
    for mint, fdv, liq, sym, age_min, t in con.execute(
            _SERIES_SQL, (now - lookback_h * 3600.0,)):
        if not mint or mint.startswith("0x"):
            continue
        fdv, liq = _f(fdv), _f(liq)
        if not _usable(fdv, liq):
            continue
        per.setdefault(mint, []).append((t, fdv, liq, sym, _f(age_min)))
    for rows in per.values():
        rows.sort(key=lambda r: r[0])
    return per


def score_coin(rows: list) -> dict | None:
    """Turn one mint's price series into a run description, or None."""
    if len(rows) < 2:
        return None
    peak_liq = max(r[2] for r in rows)
    if peak_liq < MIN_POOL_USD:
        return None

    fdvs = [r[1] for r in rows]
    unordered = max(fdvs) / min(fdvs)

    # forward-ordered: best fdv[j] / min(fdv[0..j]) for j increasing
    best, trough, trough_at = 0.0, rows[0][1], rows[0][0]
    b_peak = b_peak_at = b_trough = b_trough_at = None
    for t, fdv, _liq, _sym, _age in rows:
        if fdv / trough > best:
            best = fdv / trough
            b_peak, b_peak_at = fdv, t
            b_trough, b_trough_at = trough, trough_at
        if fdv < trough:
            trough, trough_at = fdv, t
    if b_peak is None:
        return None

    mult = best if FORWARD_ONLY else unordered
    # coin birth: age_min is the coin's age in MINUTES on the sheet;
    # market_age_s is quote staleness, NOT coin age — do not use it.
    births = [r[0] - r[4] * 60.0 for r in rows if r[4] is not None and r[4] > 0]
    born_at = statistics.median(births) if births else None

    last = rows[-1]
    peak_row = max(rows, key=lambda r: r[1])
    ratio = peak_row[1] / peak_row[2]
    return {
        "mint": None,                      # filled by the caller
        "symbol": last[3],
        "peak_fdv_liq_ratio": round(ratio, 2),
        "quote_suspect": ratio > QUOTE_SUSPECT_FDV_LIQ,
        "run_mult": round(mult, 3),
        "run_mult_unordered": round(unordered, 3),
        "peak_fdv": round(b_peak, 2),
        "peak_at": round(b_peak_at, 1),
        "trough_fdv": round(b_trough, 2),
        "trough_at": round(b_trough_at, 1),
        "peak_liquidity_usd": round(peak_liq, 2),
        "last_fdv": round(last[1], 2),
        "last_liquidity_usd": round(last[2], 2),
        "last_sample_at": round(last[0], 1),
        "first_sample_at": round(rows[0][0], 1),
        "samples": len(rows),
        "coin_born_at": round(born_at, 1) if born_at else None,
    }


def select_coins(con: sqlite3.Connection, now: float | None = None,
                 lookback_h: float = LOOKBACK_H,
                 min_mult: float = MIN_RUN_MULT,
                 peak_max_age_h: float = PEAK_MAX_AGE_H) -> list[dict]:
    """Every coin whose observed fdv ran >=`min_mult` and is still recent."""
    now = now or time.time()
    out = []
    for mint, rows in read_series(con, lookback_h, now).items():
        info = score_coin(rows)
        if info is None or info["run_mult"] < min_mult:
            continue
        if (now - info["peak_at"]) > peak_max_age_h * 3600.0:
            continue
        info["mint"] = mint
        info["selected_by"] = (f"fdv_run>={min_mult:g}x/"
                               f"{lookback_h:g}h/forward"
                               if FORWARD_ONLY else
                               f"fdv_run>={min_mult:g}x/{lookback_h:g}h")
        out.append(info)
    out.sort(key=lambda c: -c["run_mult"])
    return out


def has_live_quote(con: sqlite3.Connection, mint: str,
                   now: float | None = None) -> bool:
    """A usable price sample inside the last 2h — the +12h/+24h gate.

    Cheap: `idx_events_mint_t` covers it, and no API call is spent finding out
    that a coin is dead.
    """
    now = now or time.time()
    q = _SERIES_SQL.replace("where t > ?", "where t > ? and mint = ?")
    for _m, fdv, liq, _s, _a, _t in con.execute(
            q, (now - LIVE_QUOTE_MAX_AGE_S, mint)):
        if _usable(_f(fdv), _f(liq)):
            return True
    return False


# ------------------------------------------------------------ GMGN row shapes

def _tags_of(row: dict) -> list[str]:
    """Every GMGN label on this wallet. Recorded, NEVER used as a gate.

    MEASURED (spec, from CATE): `smart_degen` appears 0 times in the top 100 by
    profit and 83 of that 100 are `bundler`-tagged — filtering "bots" would
    delete most of the winners.
    """
    out: list[str] = []
    for key in ("tags", "maker_token_tags", "wallet_tag_v2"):
        v = row.get(key)
        if isinstance(v, str):
            v = [v]
        if isinstance(v, list):
            out += [str(x) for x in v if x not in (None, "")]
    seen, uniq = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def wallet_row(row: dict) -> dict | None:
    """Map one GMGN trader/holder record onto the spec's wallet fields."""
    wallet = row.get("address") or row.get("wallet_address")
    if not wallet:
        return None
    sold = _f(row.get("sell_amount_percentage"))
    return {
        "wallet": wallet,
        # GMGN reports USD already; `total_cost` is the lifetime buy cost,
        # `usd_value` the current bag, `realized/unrealized_profit` the split.
        "spent_usd": _f(row.get("total_cost"), _f(row.get("cost"))),
        "holding_usd": _f(row.get("usd_value")),
        "realised_usd": _f(row.get("realized_profit")),
        "unrealised_usd": _f(row.get("unrealized_profit")),
        "profit_usd": _f(row.get("profit")),
        # GMGN sends a FRACTION (0.274 = 27.4% of the bag sold); stored as a
        # percentage so `sold_pct == 0.0` reads as "never sold anything".
        "sold_pct": None if sold is None else round(sold * 100.0, 4),
        "amount_pct": (lambda v: None if v is None else round(v * 100.0, 6))(
            _f(row.get("amount_percentage"))),
        "start_holding_at": _i(row.get("start_holding_at")),
        "end_holding_at": _i(row.get("end_holding_at")),
        "buy_tx_count": _i(row.get("buy_tx_count_cur"), 0),
        "sell_tx_count": _i(row.get("sell_tx_count_cur"), 0),
        "buy_volume_usd": _f(row.get("buy_volume_cur")),
        "sell_volume_usd": _f(row.get("sell_volume_cur")),
        "is_new": row.get("is_new"),
        "is_suspicious": row.get("is_suspicious"),
        "tags": _tags_of(row),
    }


# ---------------------------------------------------------------------- state

def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception:
        st = {}
    st.setdefault("coins", {})     # mint -> {qualified_at, ...}
    st.setdefault("visits", {})    # "mint|slot" -> finished_at
    return st


def save_state(st: dict) -> None:
    now = time.time()
    st["coins"] = {m: c for m, c in st["coins"].items()
                   if now - _f(c.get("qualified_at"), 0.0) < STATE_KEEP_S}
    keep = set(st["coins"])
    st["visits"] = {k: v for k, v in st["visits"].items()
                    if k.split("|", 1)[0] in keep}
    st["updated"] = _utc(now)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh, sort_keys=True)
    os.replace(tmp, STATE_PATH)


# --------------------------------------------------------------------- runner

class Miner:
    def __init__(self, dry_run: bool = False, interval_s: float = COIN_INTERVAL_S,
                 call_interval_s: float = CALL_INTERVAL_S,
                 lookback_h: float = LOOKBACK_H, min_mult: float = MIN_RUN_MULT,
                 probe_honeypot: bool = True):
        self.dry_run = dry_run
        self.interval_s = interval_s
        self.call_interval_s = call_interval_s
        self.lookback_h = lookback_h
        self.min_mult = min_mult
        self.probe_honeypot = probe_honeypot
        self.run_id = uuid.uuid4().hex[:12]
        self.started = time.time()
        self.state = load_state()
        self.con = _ro_db()
        self._cache: list[dict] = []
        self._cache_at = 0.0
        self.calls_made = 0
        self.errors = 0
        self.coins_done = 0
        self.wallets_seen = 0
        self.wallets_distinct: set[str] = set()
        self.last_considered = 0

    # ---------------------------------------------------------- coin picking

    def refresh(self, force: bool = False) -> list[dict]:
        now = time.time()
        if not force and self._cache and (now - self._cache_at) < SELECT_REFRESH_S:
            return self._cache
        coins = select_coins(self.con, now, self.lookback_h, self.min_mult)
        self._cache, self._cache_at = coins, now
        self.last_considered = len(coins)
        for c in coins:
            row = self.state["coins"].get(c["mint"])
            if row is None:
                # qualified_at is when WE first saw it qualify. On the very
                # first run the whole lookback window qualifies at once and
                # their +12h/+24h slots are therefore in the future, not the
                # past — we cannot retroactively visit a coin.
                self.state["coins"][c["mint"]] = dict(c, qualified_at=now)
            else:
                row.update({k: v for k, v in c.items() if k != "qualified_at"})
        save_state(self.state)
        return coins

    def due(self) -> list[tuple[dict, str]]:
        """(coin, slot) pairs ready to visit, most urgent first."""
        now = time.time()
        out = []
        for mint, c in self.state["coins"].items():
            q = _f(c.get("qualified_at"), 0.0)
            for slot, offset in VISIT_SLOTS:
                if f"{mint}|{slot}" in self.state["visits"]:
                    continue
                if now < q + offset:
                    break        # slots are ordered; nothing later is due
                if slot != "t0" and not has_live_quote(self.con, mint, now):
                    # dead market: burn the slot rather than retry forever
                    self.state["visits"][f"{mint}|{slot}"] = -1.0
                    continue
                out.append((c, slot))
                break            # one slot per coin per pass
        out.sort(key=lambda p: _f(p[0].get("qualified_at"), 0.0))
        return out

    # -------------------------------------------------------------- one visit

    async def call_slice(self, mint: str, sl: dict) -> list[dict]:
        args = [*sl["command"].split(), "--chain", "sol", "--address", mint,
                "--limit", str(LIMIT), "--order-by", sl["order_by"],
                "--direction", "desc", "--raw"]
        if sl["tag"]:
            args += ["--tag", sl["tag"]]
        res = await S._gmgn_json(args, timeout=30.0)
        self.calls_made += 1
        if res is None:
            self.errors += 1
            return []
        return [r for r in S._data_list(res) if isinstance(r, dict)]

    async def visit(self, coin: dict, slot: str) -> dict:
        mint = coin["mint"]
        started = time.time()
        born = _f(coin.get("coin_born_at"))
        coin_age_s = round(started - born, 1) if born else None
        observed_age_s = round(
            started - _f(coin.get("first_sample_at"), started), 1)

        rows_per_slice: dict[str, int] = {}
        errors = 0
        wallet_rows: list[dict] = []
        first_buy: dict[str, int] = {}

        for i, sl in enumerate(SLICES):
            if i:
                await asyncio.sleep(self.call_interval_s)
            key = f"{sl['command']}|{sl['order_by']}|{sl['tag'] or '-'}"
            if self.dry_run:
                print(f"    WOULD CALL  {key}")
                rows_per_slice[key] = -1
                continue
            before = self.errors
            raw = await self.call_slice(mint, sl)
            errors += (self.errors - before)
            rows_per_slice[key] = len(raw)
            for r in raw:
                w = wallet_row(r)
                if w is None:
                    continue
                sh = w.get("start_holding_at")
                if sh:
                    prev = first_buy.get(w["wallet"])
                    first_buy[w["wallet"]] = sh if prev is None else min(prev, sh)
                w.update({
                    "run_id": self.run_id,
                    "schema_v": SCHEMA_V,
                    "collected_at": round(time.time(), 1),
                    "visit_slot": slot,
                    "command": sl["command"],
                    "order_by": sl["order_by"],
                    "tag": sl["tag"],
                    "mint": mint,
                    "symbol": coin.get("symbol"),
                    "coin_age_s": coin_age_s,
                    "coin_observed_age_s": observed_age_s,
                    "coin_peak_fdv": coin.get("peak_fdv"),
                    "coin_run_mult": coin.get("run_mult"),
                    # lets criterion 5 ("do small coins make good wallets?") be
                    # asked on clean peaks without losing these wallets
                    "coin_quote_suspect": bool(coin.get("quote_suspect")),
                })
                wallet_rows.append(w)

        # buy_rank: 1 = earliest first buy among everyone seen on this visit.
        order = {w: i + 1 for i, (w, _t) in enumerate(
            sorted(first_buy.items(), key=lambda kv: kv[1]))}
        for w in wallet_rows:
            w["buy_rank"] = order.get(w["wallet"])

        honeypot = None
        zero_sold = None
        if wallet_rows:
            self.wallets_seen += len(wallet_rows)
            self.wallets_distinct.update(w["wallet"] for w in wallet_rows)
            # The trap the spec names: in a honeypot NOBODY can sell, so every
            # wallet reads ~0% sold — indistinguishable from conviction holding.
            sold = [w["sold_pct"] for w in wallet_rows if w["sold_pct"] is not None]
            if sold:
                zero_sold = round(sum(1 for s in sold if s <= 0.01) / len(sold), 4)
        if self.probe_honeypot and not self.dry_run:
            try:
                honeypot = await S.roundtrip_pct(mint)
            except Exception:
                honeypot = None

        written = _append(OUT_WALLETS, wallet_rows) if wallet_rows else 0
        coin_row = {
            "run_id": self.run_id,
            "schema_v": SCHEMA_V,
            "collected_at": round(started, 1),
            "finished_at": round(time.time(), 1),
            "visit_slot": slot,
            "mint": mint,
            "symbol": coin.get("symbol"),
            "selected_by": coin.get("selected_by"),
            "run_mult": coin.get("run_mult"),
            "run_mult_unordered": coin.get("run_mult_unordered"),
            "peak_fdv": coin.get("peak_fdv"),
            "peak_at": coin.get("peak_at"),
            "trough_fdv": coin.get("trough_fdv"),
            "trough_at": coin.get("trough_at"),
            "liquidity": coin.get("last_liquidity_usd"),
            "peak_liquidity_usd": coin.get("peak_liquidity_usd"),
            "peak_fdv_liq_ratio": coin.get("peak_fdv_liq_ratio"),
            "quote_suspect": bool(coin.get("quote_suspect")),
            "price_samples": coin.get("samples"),
            "qualified_at": coin.get("qualified_at"),
            "coin_age_s": coin_age_s,
            "coin_observed_age_s": observed_age_s,
            "calls_made": 0 if self.dry_run else len(SLICES),
            "rows_written": written,
            "rows_per_slice": rows_per_slice,
            "honeypot_probe": honeypot,
            "zero_sold_frac": zero_sold,
            "errors": errors,
        }
        if not self.dry_run:
            _append(OUT_COINS, [coin_row])
            self.state["visits"][f"{mint}|{slot}"] = round(time.time(), 1)
            self.coins_done += 1
            save_state(self.state)
            # gmgn_meter only writes to disk once per 20s and has no atexit
            # hook (gmgn_meter.py:126-137). A visit is ~60s of calls followed
            # by ~72s idle, so without this the last calls of every visit — and
            # ALL of them on a short --mint run — never reach the file. First
            # measured run recorded 13 of 17 calls for exactly this reason.
            gmgn_meter.flush()
        return coin_row

    # ------------------------------------------------------------------ loops

    def write_run_row(self, finished: bool, error: str | None = None) -> None:
        _append(OUT_RUNS, [{
            "run_id": self.run_id,
            "schema_v": SCHEMA_V,
            "started": round(self.started, 1),
            "started_utc": _utc(self.started),
            "finished": round(time.time(), 1) if finished else None,
            "coins_considered": self.last_considered,
            "coins_done": self.coins_done,
            "calls_made": self.calls_made,
            "wallets_seen": self.wallets_seen,
            "wallets_distinct": len(self.wallets_distinct),
            "errors": self.errors,
            "cli_version": _cli_version(),
            "config_snapshot": {
                "lookback_h": self.lookback_h,
                "min_run_mult": self.min_mult,
                "min_pool_usd": MIN_POOL_USD,
                "sample_floor_usd": SAMPLE_FLOOR_USD,
                "forward_only": FORWARD_ONLY,
                "peak_max_age_h": PEAK_MAX_AGE_H,
                "coin_interval_s": self.interval_s,
                "call_interval_s": self.call_interval_s,
                "slices": len(SLICES),
                "limit": LIMIT,
            },
            "error": error,
        }])
        gmgn_meter.flush()

    async def run_once(self) -> dict | None:
        coins = self.refresh()
        pending = self.due()
        print(f"[{_utc(time.time())}] qualified={len(coins)} due={len(pending)}",
              flush=True)
        if not pending:
            return None
        coin, slot = pending[0]
        print(f"  visit {coin.get('symbol')} {coin['mint']} slot={slot} "
              f"mult={coin.get('run_mult')}x peak=${coin.get('peak_fdv'):,.0f}",
              flush=True)
        row = await self.visit(coin, slot)
        print(f"  -> rows={row['rows_written']} errors={row['errors']} "
              f"honeypot={row['honeypot_probe']} zero_sold={row['zero_sold_frac']}",
              flush=True)
        return row

    async def loop(self) -> None:
        try:
            while True:
                t0 = time.time()
                try:
                    await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:            # one bad visit != a dead job
                    self.errors += 1
                    print(f"  !! visit failed: {type(exc).__name__}: {exc}",
                          flush=True)
                self.write_run_row(finished=False)
                await asyncio.sleep(max(5.0, self.interval_s - (time.time() - t0)))
        except (KeyboardInterrupt, asyncio.CancelledError):
            self.write_run_row(finished=True)
        except Exception as exc:                    # spec: error row, then exit
            self.write_run_row(finished=True, error=f"{type(exc).__name__}: {exc}")
            raise


def _cli_version() -> str:
    import subprocess
    try:
        r = subprocess.run([S.GMGN_CLI, "--version"], capture_output=True,
                           text=True, timeout=8)
        return (r.stdout or r.stderr).strip()[:40]
    except Exception:
        return ""


def wire_sources(cfg) -> None:
    """Point `sources` at the same GMGN CLI/limits the bot uses (app.py:1238-1243).

    Nothing here is printed: `gmgn_key` is a secret.
    """
    S.GMGN_KEY = getattr(cfg, "gmgn_key", "") or ""
    g = getattr(cfg, "gmgn", object())
    S.GMGN_CLI = getattr(g, "cli", "gmgn-cli")
    S.GMGN_RATE_PER_S = float(getattr(g, "rate_per_s", 4.0))
    S.GMGN_BURST = float(getattr(g, "burst", 8.0))
    S.GMGN_MIN_CALL_INTERVAL_S = float(getattr(g, "min_call_interval_s", 0.35))
    # This process is the MINER: it yields at the lower fleet ceiling so the
    # bot's safety lookups always have headroom (gmgn_budget.should_refuse).
    from . import gmgn_budget
    gmgn_budget.configure(getattr(g, "day_weight_ceiling", 0),
                          getattr(g, "miner_weight_ceiling", 0),
                          role="miner")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m memehound.walletminer",
        description="Wallet mining — collection only. Reads memehound.db "
                    "read-only, writes data/coin-winners*.jsonl, "
                    "trades nothing.")
    ap.add_argument("--loop", action="store_true", help="run forever (service)")
    ap.add_argument("--once", action="store_true", help="one coin-visit, then exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="pick coins and print the calls; make NO GMGN calls")
    ap.add_argument("--list", action="store_true",
                    help="print the qualifying coin list and exit")
    ap.add_argument("--mint", help="visit exactly this mint, once")
    ap.add_argument("--slot", default="t0", choices=[s for s, _ in VISIT_SLOTS])
    ap.add_argument("--interval", type=float, default=COIN_INTERVAL_S)
    ap.add_argument("--call-interval", type=float, default=CALL_INTERVAL_S)
    ap.add_argument("--lookback-h", type=float, default=LOOKBACK_H)
    ap.add_argument("--min-mult", type=float, default=MIN_RUN_MULT)
    ap.add_argument("--top", type=int, default=25, help="rows for --list")
    ap.add_argument("--config", default=os.path.join(ROOT, "config.yaml"))
    ap.add_argument("--no-honeypot-probe", action="store_true")
    args = ap.parse_args(argv)

    wire_sources(mh_config.load(args.config))

    m = Miner(dry_run=args.dry_run, interval_s=args.interval,
              call_interval_s=args.call_interval, lookback_h=args.lookback_h,
              min_mult=args.min_mult,
              probe_honeypot=not args.no_honeypot_probe)

    if args.list:
        coins = m.refresh(force=True)
        now = time.time()
        print(f"qualified={len(coins)} over {args.lookback_h:g}h "
              f"(>= {args.min_mult:g}x, forward-ordered) "
              f"~{len(coins) / (args.lookback_h / 24):.0f}/day")
        print(f"{'symbol':<16}{'mult':>12}{'peak_fdv':>16}{'peak_liq':>13}"
              f"{'n':>5}{'peak_age_h':>12}  mint")
        for c in coins[:args.top]:
            print(f"{str(c['symbol'])[:15]:<16}{c['run_mult']:>11,.1f}x"
                  f"{c['peak_fdv']:>16,.0f}{c['peak_liquidity_usd']:>13,.0f}"
                  f"{c['samples']:>5}{(now - c['peak_at']) / 3600:>12.1f}"
                  f"  {c['mint']}")
        return 0

    if args.mint:
        m.refresh(force=True)
        # take it from state, not from the fresh scan: state is what carries
        # `qualified_at`, and the coin row must record when WE saw it qualify
        coin = m.state["coins"].get(args.mint) or {"mint": args.mint,
                                                   "symbol": None}
        print(f"single visit: {args.mint} slot={args.slot} "
              f"(qualified={args.mint in m.state['coins']})", flush=True)
        row = asyncio.run(m.visit(coin, args.slot))
        print(json.dumps(row, indent=2, default=str))
        m.write_run_row(finished=True)
        return 0

    if args.dry_run or args.once:
        asyncio.run(m.run_once())
        m.write_run_row(finished=True)
        return 0

    if args.loop:
        asyncio.run(m.loop())
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
