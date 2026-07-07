#!/usr/bin/env python3
"""Build a compact, redacted state snapshot for the Codex oversight agent."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from memehound import config  # noqa: E402

SECRET_RE = re.compile(r"(?i)(secret|token|key|private|password)[^\s,;]*")


def _redact_text(text: str) -> str:
    return SECRET_RE.sub("[REDACTED]", text)


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if SECRET_RE.search(str(k)):
                out[k] = "[REDACTED]"
            else:
                out[k] = _redact(v)
        return out
    return value


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return default


def _tail_lines(path: Path, n: int) -> list[str]:
    q: deque[str] = deque(maxlen=n)
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                q.append(_redact_text(line.rstrip()))
    except OSError:
        pass
    return list(q)


def _tail_jsonl(path: Path, n: int) -> list[dict[str, Any]]:
    rows: deque[dict[str, Any]] = deque(maxlen=n)
    for line in _tail_lines(path, n * 4):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        rows.append(_redact(row))
    return list(rows)[-n:]


def _run(args: list[str]) -> str:
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return _redact_text((out.stdout or out.stderr).strip())


def _safe_section(sec: Any, keys: list[str]) -> dict[str, Any]:
    out = {}
    for key in keys:
        try:
            out[key] = getattr(sec, key)
        except Exception:
            pass
    return _redact(out)


def _config_summary(root: Path) -> dict[str, Any]:
    cfg = config.load(str(root / "config.yaml"))
    return {
        "live_trading": bool(getattr(cfg, "live_trading", False)),
        "copy": _safe_section(cfg.copy, [
            "enabled", "base_sol", "max_sol_per_trade",
            "max_open_positions", "daily_sol_budget",
            "paper_daily_sol_budget", "max_entry_slip_pct",
            "max_chase_m5_pct", "smart_inflow_paper",
            "min_inflow_proven", "breakeven_at_pct",
            "fresh_green_paper", "fresh_green_max_age_min",
        ]),
        "exits": _safe_section(cfg.exits, [
            "take_profit_pct", "trail_pct", "stop_loss_pct",
            "max_hold_min", "momentum_fade_exit", "conviction",
            "follow_leader_sell", "dead_after_min",
        ]),
        "breakers": _safe_section(cfg.breakers, [
            "max_daily_loss_sol", "max_consecutive_losses", "cooldown_min",
        ]),
        "launch": _safe_section(cfg.launch, [
            "enabled", "min_dev_buy_sol", "max_dev_buy_sol",
            "min_sol_raised", "min_sol_velocity", "max_sol_velocity",
            "regime_min_hit", "regime_lookback", "max_positions",
        ]),
        "gmgn": _safe_section(cfg.gmgn, [
            "enabled", "market_limit", "hot_limit", "track_enabled",
            "track_limit", "deep_max_per_scan", "holders_enabled",
            "traders_enabled",
        ]),
    }


def _trader_state(data_dir: Path) -> dict[str, Any]:
    state = _read_json(data_dir / "trader_state.json", {})
    positions = state.get("positions") or {}
    closed = state.get("closed") or []
    return _redact({
        "day": state.get("day"),
        "day_spent_sol": state.get("day_spent_sol"),
        "day_realized_usd": state.get("day_realized_usd"),
        "consec_losses": state.get("consec_losses"),
        "cooldown_until": state.get("cooldown_until"),
        "open_positions": len(positions),
        "closed_count": len(closed),
        "positions": [
            {
                "mint": mint,
                "symbol": pos.get("symbol"),
                "reason": pos.get("reason"),
                "sol_in": pos.get("sol_in"),
                "entry_price": pos.get("entry_price"),
                "peak_price": pos.get("peak_price"),
                "took_profit": pos.get("took_profit"),
                "be_armed": pos.get("be_armed"),
                "opened": pos.get("opened"),
            }
            for mint, pos in list(positions.items())[:20]
            if isinstance(pos, dict)
        ],
    })


def _radar(data_dir: Path) -> dict[str, Any]:
    blob = _read_json(data_dir / "radar.json", {})
    rows = blob.get("rows") or []
    top = []
    for row in rows[:15]:
        top.append({k: row.get(k) for k in [
            "mint", "symbol", "score", "safety", "momentum", "trend",
            "liquidity_usd", "fdv", "vol_m5", "vol_h1", "chg_m5",
            "chg_m30", "chg_h1", "chg_h24", "age_min", "sources",
            "gmgn_smart_buyers", "gmgn_kol_buyers", "gmgn_smart_buy_usd",
            "gmgn_kol_buy_usd", "gmgn_last_buy_at", "gmgn_rug_ratio",
            "gmgn_top10_holder_rate", "gmgn_bundler_rate",
            "gmgn_insider_rate", "gmgn_is_honeypot",
        ] if k in row})
    return _redact({
        "generated_at": blob.get("t"),
        "scans": blob.get("scans"),
        "scan_s": blob.get("scan_s"),
        "ws_mb": blob.get("ws_mb"),
        "top": top,
    })


def _ledger(data_dir: Path) -> dict[str, Any]:
    rows = _tail_jsonl(data_dir / "ledger.jsonl", 300)
    close_counts = Counter(r.get("reason") for r in rows
                           if r.get("kind") == "close")
    opens = [r for r in rows if r.get("kind") == "open"][-20:]
    closes = [r for r in rows if r.get("kind") == "close"][-20:]
    return {
        "recent_open_count": sum(1 for r in rows if r.get("kind") == "open"),
        "recent_close_count": sum(1 for r in rows if r.get("kind") == "close"),
        "close_reason_counts": dict(close_counts.most_common(12)),
        "last_opens": opens,
        "last_closes": closes,
    }


def _decisions(data_dir: Path) -> dict[str, Any]:
    rows = _tail_jsonl(data_dir / "decisions.jsonl", 600)
    skip_counts = Counter()
    stage_counts = Counter()
    for row in rows:
        stage = row.get("stage") or "?"
        stage_counts[stage] += 1
        if row.get("decision") in {"skip", "reject", "shadow-only"}:
            reason = row.get("reason") or row.get("action") or "unknown"
            skip_counts[f"{stage}:{reason}"] += 1
    return {
        "rows_sampled": len(rows),
        "stage_counts": dict(stage_counts.most_common(12)),
        "skip_reason_counts": dict(skip_counts.most_common(20)),
        "last_rows": rows[-50:],
    }


def _briefs(data_dir: Path) -> dict[str, Any]:
    brief_dir = data_dir / "briefs"
    try:
        briefs = sorted(p for p in brief_dir.glob("20*.md") if p.is_file())
    except OSError:
        briefs = []
    latest = briefs[-1] if briefs else None
    return {
        "latest": str(latest) if latest else None,
        "latest_tail": _tail_lines(latest, 80) if latest else [],
    }


def build_snapshot(root: Path) -> dict[str, Any]:
    data_dir = root / "data"
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root),
        "processes": {
            "watch": _run(["pgrep", "-af", "[p]ython.*run.py watch"]),
            "trade_watchdog": _run([
                "pgrep", "-af", "[p]ython.*run.py trade-watchdog",
            ]),
            "memehound_systemd": _run([
                "systemctl", "--user", "is-active", "memehound",
            ]),
        },
        "config": _config_summary(root),
        "trader_state": _trader_state(data_dir),
        "radar": _radar(data_dir),
        "ledger": _ledger(data_dir),
        "decisions": _decisions(data_dir),
        "logs": {
            "watch_tail": _tail_lines(data_dir / "watch.log", 180),
            "trade_watchdog_tail": _tail_lines(
                data_dir / "trade-watchdog.log", 60,
            ),
        },
        "briefs": _briefs(data_dir),
        "changelog_top": _tail_lines(root / "CHANGELOG.md", 120),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args()
    root = Path(args.root).resolve()
    snapshot = build_snapshot(root)
    print(json.dumps(snapshot, indent=2 if args.pretty else None,
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
