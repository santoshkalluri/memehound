"""Structured decision audit trail.

This is deliberately not a raw provider dump. Rows capture normalized evidence
and the decision memehound made from it, so missed opportunities can be traced
without storing every API payload or websocket frame.
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import OrderedDict
from collections.abc import Mapping

from .eventbus import build_event_bus
from .logdb import LogDB, retention_config
from .models import is_curve_dex

AUDIT_FILE = "decisions.jsonl"


def _get(obj, name: str, default=None):
    try:
        return getattr(obj, name)
    except AttributeError:
        return default


def _clean(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, set):
        return sorted(_clean(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _clean(v) for k, v in value.items()}
    return str(value)



def _db_retention_config(acfg, data_dir: str) -> dict:
    return retention_config(acfg, data_dir)

# Valuation fields rescued onto a deduped ("slim") row. Deliberately short:
# price, market cap and the liquidity needed to tell a real quote from a stale
# or fabricated one. Everything else can be re-derived or lived without.
# price_usd joined in category 1C: the passive freshness validation found
# price-only GMGN track anchors that no audit sheet could show, making a
# market-age update unverifiable against its market-bearing source result.
EVIDENCE_KEEP_ON_SLIM = ("price_usd", "fdv", "market_cap_usd",
                         "liquidity_usd")


class AuditTrail:
    # dedupe map bound: ~20k live (mint, stage) pairs; oldest evicted first.
    # RAM-only on purpose — a restart just costs one extra full row per mint.
    EVIDENCE_DEDUPE_MAX = 20_000

    def __init__(self, cfg):
        acfg = _get(cfg, "audit")
        self.enabled = bool(_get(acfg, "enabled", True))
        self.file = _get(acfg, "file", AUDIT_FILE) or AUDIT_FILE
        self.max_bytes = int(float(_get(acfg, "max_mb", 50)) * 2**20)
        data_dir = _get(cfg, "data_dir", "data")
        self.path = os.path.join(data_dir, self.file)
        self.db_enabled = bool(_get(acfg, "db_enabled", True))
        self.db_file = _get(acfg, "db_file", "memehound.db") or "memehound.db"
        self.db_path = os.path.join(data_dir, self.db_file)
        self.db_retention = _db_retention_config(acfg, data_dir)
        self.bus = build_event_bus(cfg)
        self._db: LogDB | None = None
        self.errors = 0
        self.last_error = ""
        # evidence dedupe: a (mint, stage) pair writes its FULL evidence sheet
        # at most once per window; unchanged repeats in between are slimmed to
        # a marker. 0 = legacy (full sheet every row).
        self.evidence_dedupe_s = (
            float(_get(acfg, "evidence_dedupe_min", 0) or 0) * 60.0)
        self._evidence_seen: OrderedDict[tuple, tuple] = OrderedDict()

    @property
    def db(self) -> LogDB | None:
        if not self.db_enabled:
            return None
        if self._db is None:
            self._db = LogDB(self.db_path, retention=self.db_retention)
        return self._db

    def _dedupe_evidence(self, stage: str, action: str, fields: dict,
                         now: float) -> None:
        """Slim repeat evidence in place — BEFORE the row fans out, so every
        sink (decisions.jsonl, event bus, events db) sees the same slim row.

        The evidence sheets exist on purpose (post-mortems need the sheet at
        decision time — the WIFARG lesson), but since 07-24 the scanner
        re-stamps the same mints with identical ~2.6KB sheets every ~45s scan
        (~430k gmgn rows/day; decisions.jsonl retained ~85 minutes). Dedupe
        keeps the information and drops the repetition: first-ever look gets
        the full sheet, an unchanged repeat inside the window carries a tiny
        marker, and any decision/reason change gets the full sheet again
        immediately — transitions are exactly what forensics needs."""
        window = self.evidence_dedupe_s
        if window <= 0:
            return
        mint = fields.get("mint")
        evidence = fields.get("evidence")
        if not mint or not isinstance(evidence, Mapping):
            return
        key = (mint, stage)
        sig = (action, fields.get("decision"), fields.get("reason"))
        seen = self._evidence_seen
        prev = seen.get(key)
        if prev is not None and prev[1] == sig and now - prev[0] < window:
            seen.move_to_end(key)
            # keep the symbol readable on slim rows (it normally rides the sheet)
            if fields.get("symbol") is None and evidence.get("symbol") is not None:
                fields["symbol"] = evidence["symbol"]
            # ...and the valuation, for the same reason the symbol is kept.
            # MEASURED 2026-08-03: of 30,000 recent rows carrying a mint and a
            # symbol, NINE had a price. Everything historical then becomes
            # unanswerable -- "what was this worth when we rejected it", "which
            # source saw it cheapest", matching an external alert's market cap
            # back to a mint. The 30-day coin-screen audit had to be rebuilt
            # from gzipped archives (20% of which are corrupt) to work around
            # this. Three numbers on a repeat row is a rounding error against
            # the ~2.6KB sheet the dedupe exists to suppress; losing them is
            # not. Transitions still carry the full sheet.
            slim = {"evidence_ref": "hourly"}
            for name in EVIDENCE_KEEP_ON_SLIM:
                value = evidence.get(name)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    slim[name] = value
            fields["evidence"] = slim
            return
        seen[key] = (now, sig)
        seen.move_to_end(key)
        while len(seen) > self.EVIDENCE_DEDUPE_MAX:
            seen.popitem(last=False)

    def write(self, stage: str, action: str, **fields) -> None:
        from .decision_trace import observe_audit
        try:
            observe_audit(self, stage, action, fields)
        except Exception as exc:
            self.errors += 1
            self.last_error = f"category3 trace: {type(exc).__name__}"
        if not self.enabled:
            return
        raw = fields.pop("raw", None)
        now = time.time()
        self._dedupe_evidence(stage, action, fields, now)
        row = {"t": round(now, 1), "stage": stage, "action": action}
        row.update({k: _clean(v) for k, v in fields.items()
                    if v is not None})
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            if (self.max_bytes > 0 and os.path.exists(self.path)
                    and os.path.getsize(self.path) > self.max_bytes):
                # keep TWO generations: the v2 bridge tails this file, and a
                # single .old meant a bridge outage across two rotations
                # (~15 min at production write rate) silently lost data
                if os.path.exists(self.path + ".old"):
                    os.replace(self.path + ".old", self.path + ".old.1")
                os.replace(self.path, self.path + ".old")
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            if self.bus is not None:
                self.bus.publish(row, raw=raw)
            else:
                db = self.db
                if db is not None:
                    db.write_event(row)
        except Exception as e:
            self.errors += 1
            self.last_error = str(e)
            print(f"audit write failed: {e}", file=sys.stderr, flush=True)

    def make_passive(self) -> None:
        """cold attack F3.1 (2026-09-21, round 4): a passive command used
        to append its rows to the daemon's decisions.jsonl (and ROTATE
        it at the size cap, renaming the daemon's file) and INSERT them
        into memehound.db through the bus. The viewer's rows now land in
        a `-passive` sibling file (its own rotation) and in no database:
        the writers are dropped, not muted, so nothing is left to write."""
        root, ext = os.path.splitext(self.path)
        if not root.endswith("-passive"):
            self.path = f"{root}-passive{ext}"
        self.db_enabled = False
        if self._db is not None:
            try:
                self._db.close()
            finally:
                self._db = None
        bus = self.bus
        if bus is not None:
            for name in ("sqlite", "raw-archive"):
                try:
                    bus.unsubscribe(name)
                except Exception:
                    pass

    def disable_db_retention(self) -> int:
        """Switch DB retention off on EVERY LogDB this trail writes through:
        the direct one and the SQLite writer behind the event bus (audit
        2026-09-21 finding 4: a passive command flipped only ``_db``, which
        stays None under the bus, so the bus writer kept archiving and
        deleting journal rows beside the daemon). Returns how many writers
        were switched."""
        switched = 0
        db = self._db
        if db is not None and hasattr(db, "enforce_retention"):
            db.enforce_retention = False
            switched += 1
        bus = self.bus
        handlers = getattr(bus, "handlers", None)
        for handler in (handlers() if callable(handlers) else []):
            hdb = getattr(handler, "db", None)
            if hdb is not None and hasattr(hdb, "enforce_retention"):
                hdb.enforce_retention = False
                switched += 1
        return switched

    def flush(self, timeout: float = 5.0) -> bool:
        if self.bus is not None:
            return self.bus.flush(timeout=timeout)
        return True

    def close(self) -> None:
        if self.bus is not None:
            self.bus.close()
            self.bus = None
        if self._db is not None:
            self._db.close()
            self._db = None

class NullAudit:
    def write(self, *_, **__) -> None:
        return


def token_snapshot(tok) -> dict:
    age = tok.age_min
    market_age = (time.time() - tok.seen_at) if tok.seen_at else None
    return {
        "mint": tok.mint,
        "symbol": tok.symbol,
        "score": tok.score,
        "safety": tok.safety,
        "momentum": tok.momentum,
        "trend": tok.trend,
        "verdict": tok.verdict,
        "price_usd": tok.price_usd,
        "liquidity_usd": round(tok.liquidity_usd, 2),
        "fdv": round(tok.fdv, 2),
        "market_cap_usd": round(tok.market_cap_usd, 2),
        "vol_m5": round(tok.vol_m5, 2),
        "vol_h1": round(tok.vol_h1, 2),
        "chg_m5": round(tok.chg_m5, 2),
        "chg_m30": (round(tok.chg_m30, 2)
                    if tok.chg_m30 is not None else None),
        "chg_h1": round(tok.chg_h1, 2),
        "chg_h24": round(tok.chg_h24, 2),
        "age_min": round(age, 2) if age is not None else None,
        "trade_age_min": (round(tok.trade_age_min, 2)
                          if getattr(tok, "trade_age_min", None) is not None
                          else None),
        "graduated_at": getattr(tok, "graduated_at", 0.0) or 0.0,
        "sources": sorted(tok.sources),
        "pair_address": tok.pair_address,
        "dex": tok.dex,
        "seen_at": tok.seen_at,
        "market_age_s": round(market_age, 2) if market_age is not None else None,
        "roundtrip_pct": tok.roundtrip_pct,
        "rug_score": tok.rug_score,
        "tape_organic": tok.tape_organic,
        # which transport produced the tape this row was scored on:
        # "stream" | "gecko" | None. None is MEANINGFUL — no tape was
        # fetched at all — so it is never coerced to a placeholder.
        "tape_src": getattr(tok, "tape_src", None),
        "phase": tok.phase,
        "confluence": tok.confluence,
        "confl": tok.confl,
        # part 2b: evidence only
        "kol_in": list(getattr(tok, "kol_in", None) or ()),
        "insider_in": getattr(tok, "insider_in", "not available"),
        "whale_net_sol": tok.whale_net_sol,
        "dolphin_net_sol": tok.dolphin_net_sol,
        "large_buyers": tok.large_buyers,
        "flow_breadth": tok.flow_breadth,
        "smart_buyers": len(tok.smart_buyers),
        "inflow_proven": len(tok.inflow_proven),
        "inflow_dumb": tok.inflow_dumb,
        "gmgn_rank": tok.gmgn_rank,
        "gmgn_hot_level": tok.gmgn_hot_level,
        "gmgn_visiting_count": tok.gmgn_visiting_count,
        "gmgn_smart_degen_count": tok.gmgn_smart_degen_count,
        "gmgn_renowned_count": tok.gmgn_renowned_count,
        "gmgn_smart_buyers": tok.gmgn_smart_buyers,
        "gmgn_kol_buyers": tok.gmgn_kol_buyers,
        "gmgn_smart_buy_count": tok.gmgn_smart_buy_count,
        "gmgn_kol_buy_count": tok.gmgn_kol_buy_count,
        "gmgn_smart_buy_usd": round(tok.gmgn_smart_buy_usd, 2),
        "gmgn_kol_buy_usd": round(tok.gmgn_kol_buy_usd, 2),
        "gmgn_last_buy_at": tok.gmgn_last_buy_at,
        "gmgn_signal_types": sorted(tok.gmgn_signal_types),
        "gmgn_rug_ratio": tok.gmgn_rug_ratio,
        # only present on cache-served verdicts (GMGN outage insurance):
        # a refusal from memory must be distinguishable from a live reading
        **({"rug_src": tok.gmgn_rug_src, "rug_age_h": tok.gmgn_rug_age_h}
           if getattr(tok, "gmgn_rug_src", "") else {}),
        "gmgn_top10_holder_rate": tok.gmgn_top10_holder_rate,
        "gmgn_bundler_rate": tok.gmgn_bundler_rate,
        "gmgn_insider_rate": tok.gmgn_insider_rate,
        "gmgn_is_wash_trading": tok.gmgn_is_wash_trading,
        "gmgn_is_honeypot": tok.gmgn_is_honeypot,
        "gmgn_creator_token_status": tok.gmgn_creator_token_status,
        "gmgn_kline_trend_pct": tok.gmgn_kline_trend_pct,
        "gmgn_kline_volume_usd": tok.gmgn_kline_volume_usd,
    }


def market_data_stale(tok, cfg, now: float | None = None) -> bool:
    ttl = float(getattr(cfg.radar, "max_stale_s", 180))
    if ttl <= 0:
        return False
    if not tok.seen_at:
        return True
    now = time.time() if now is None else now
    return now - tok.seen_at > ttl


def radar_gate(tok, cfg, now: float | None = None) -> tuple[bool, list[str]]:
    r = cfg.radar
    reasons: list[str] = []
    if market_data_stale(tok, cfg, now):
        reasons.append("stale-market")
    # curve-phase pairs read liquidity 0 from pair sources (no pool reserve
    # exists yet) — that zero is UNKNOWN, not thin. Keep the candidate under
    # watch instead of discarding it; entry gates still demand a real
    # liquidity reading before any spend (trader-side guard).
    curve_liq_unknown = (tok.liquidity_usd <= 0
                         and is_curve_dex(getattr(tok, "dex", "")))
    if tok.liquidity_usd < r.min_liquidity_usd and not curve_liq_unknown:
        reasons.append("low-liquidity")
    if tok.vol_m5 < r.min_vol_m5_usd:
        reasons.append("low-m5-volume")
    age = tok.age_min
    if age is not None and age > r.max_age_min:
        # Token Book re-promotions (v2 hot tier) earned their way back
        # with FRESH evidence — kol/cto/overlap/surge. Age is the wrong
        # test for them; liquidity/volume gates above still apply.
        v2_promoted = any(s.startswith("v2:") for s in tok.sources)
        # old-but-alive waiver: a deep pool with live volume is a market,
        # not a stale pair. Birth date was hiding the revival class
        # (Jimothy/TROLL/USELESS — $46M coins auto-rejected daily). 0 = off.
        min_liq = float(getattr(r, "old_alive_min_liq_usd", 0) or 0)
        alive = (min_liq > 0 and tok.liquidity_usd >= min_liq
                 and tok.vol_m5 >= float(getattr(r, "old_alive_min_vol5_usd",
                                                 0) or 0))
        if not v2_promoted and not alive:
            reasons.append("too-old")
    return not reasons, reasons


def score_reasons(tok, cfg) -> list[str]:
    reasons: list[str] = []
    if tok.t22_traps:
        reasons.append("token2022-trap")
    if tok.freeze_renounced is False:
        reasons.append("freeze-authority-live")
    if tok.mint_renounced is False:
        reasons.append("mint-authority-live")
    if (tok.roundtrip_pct is not None
            and tok.roundtrip_pct < cfg.honeypot.min_roundtrip_pct):
        reasons.append("bad-roundtrip")
    if tok.rug_score is not None and tok.rug_score >= 70:
        reasons.append("rugcheck-high-risk")
    if tok.gmgn_is_honeypot is True:
        reasons.append("gmgn-honeypot")
    if tok.gmgn_is_wash_trading is True:
        reasons.append("gmgn-wash-trading")
    if tok.gmgn_rug_ratio is not None and tok.gmgn_rug_ratio > 0.3:
        reasons.append("gmgn-rug-ratio")
    if tok.safety < cfg.score.yellow_safety:
        reasons.append("low-safety")
    if tok.safety < cfg.score.green_safety:
        reasons.append("below-green-safety")
    if tok.momentum < cfg.score.green_momentum:
        reasons.append("below-green-momentum")
    if (tok.tape_organic is not None
            and tok.tape_organic < cfg.score.min_organic_green):
        reasons.append("manufactured-tape")
    return reasons or ["score-ok"]


def sample_window(events, now: float | None = None) -> tuple:
    """(span_h, oldest_h) of a graded wallet sample — read-only, no mutation.

    A grade records WHAT it saw (swaps_seen, closed_trades) but never the
    TIME SPAN it saw it over, so an A-tier badge earned from two days of
    scalping is indistinguishable from one earned over thirty days of
    patient trading. wallet_history() stops at whichever of max_swaps /
    max_tx / max_age_s comes first, so that window varies per wallet.

    span_h   — oldest→newest event, 0.0 when fewer than 2 usable events
    oldest_h — age of the oldest event at grade time, None when none usable

    Both are None when no events list was supplied (e.g. import adoptions,
    which are graded from a stored row and never walked the chain).
    Events with a non-positive ts are dropped: blockTime falls back to 0
    and an epoch-0 timestamp would read as a ~490,000h window.
    """
    if events is None:
        return None, None
    stamps = [t for t in (getattr(e, "ts", 0.0) or 0.0 for e in events)
              if t > 0]
    if not stamps:
        return 0.0, None
    now = time.time() if now is None else now
    oldest = min(stamps)
    span_h = (max(stamps) - oldest) / 3600.0 if len(stamps) > 1 else 0.0
    return round(span_h, 3), round((now - oldest) / 3600.0, 3)


def wallet_grade_snapshot(g, events=None) -> dict:
    span_h, oldest_h = sample_window(events)
    return {
        "closed_trades": g.closed_trades,
        "wins": g.wins,
        "win_rate": round(g.win_rate, 3),
        "net_sol": round(g.net_sol, 4),
        "best_multiple": round(g.best_multiple, 3),
        "median_hold_min": round(g.median_hold_min, 2),
        "open_positions": g.open_positions,
        "swaps_seen": g.swaps_seen,
        # the window the grade was computed over (see sample_window)
        "sample_span_h": span_h,
        "sample_oldest_h": oldest_h,
    }
