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
from collections.abc import Mapping

from .eventbus import build_event_bus
from .logdb import LogDB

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
    enabled = bool(_get(acfg, "db_retention_enabled", False))
    max_rows = int(_get(acfg, "db_retention_max_rows", 0) or 0)
    root = _get(acfg, "db_retention_" "archive_dir",
                "memehound-db-archive")
    if root and not os.path.isabs(root):
        root = os.path.join(data_dir, root)
    stage_caps = {}
    radar_cap = int(_get(acfg, "db_retention_radar_max_rows", 0) or 0)
    if radar_cap > 0:
        stage_caps["radar"] = radar_cap
    return {
        "enabled": enabled,
        "max_rows": max_rows,
        "archive_dir": root,
        "batch_rows": int(_get(acfg, "db_retention_batch_rows", 10_000) or 10_000),
        "stage_max_rows": stage_caps,
        "archive_keep_days": int(
            _get(acfg, "db_retention_archive_keep_days", 0) or 0),
    }

class AuditTrail:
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

    @property
    def db(self) -> LogDB | None:
        if not self.db_enabled:
            return None
        if self._db is None:
            self._db = LogDB(self.db_path, retention=self.db_retention)
        return self._db

    def write(self, stage: str, action: str, **fields) -> None:
        if not self.enabled:
            return
        raw = fields.pop("raw", None)
        row = {"t": round(time.time(), 1), "stage": stage, "action": action}
        row.update({k: _clean(v) for k, v in fields.items()
                    if v is not None})
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            if (self.max_bytes > 0 and os.path.exists(self.path)
                    and os.path.getsize(self.path) > self.max_bytes):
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
        "sources": sorted(tok.sources),
        "pair_address": tok.pair_address,
        "dex": tok.dex,
        "seen_at": tok.seen_at,
        "market_age_s": round(market_age, 2) if market_age is not None else None,
        "roundtrip_pct": tok.roundtrip_pct,
        "rug_score": tok.rug_score,
        "tape_organic": tok.tape_organic,
        "phase": tok.phase,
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
    if tok.liquidity_usd < r.min_liquidity_usd:
        reasons.append("low-liquidity")
    if tok.vol_m5 < r.min_vol_m5_usd:
        reasons.append("low-m5-volume")
    age = tok.age_min
    if age is not None and age > r.max_age_min:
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


def wallet_grade_snapshot(g) -> dict:
    return {
        "closed_trades": g.closed_trades,
        "wins": g.wins,
        "win_rate": round(g.win_rate, 3),
        "net_sol": round(g.net_sol, 4),
        "best_multiple": round(g.best_multiple, 3),
        "median_hold_min": round(g.median_hold_min, 2),
        "open_positions": g.open_positions,
        "swaps_seen": g.swaps_seen,
    }
