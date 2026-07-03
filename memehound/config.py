"""Config loading: config.yaml deep-merged over safe defaults + env overrides."""
from __future__ import annotations

import os

import yaml

DEFAULTS = {
    "rpc_url": "https://api.mainnet-beta.solana.com",
    "rpc_url_2": "",   # optional second keyed RPC: failover before the
                       # public node, and carries the tape websocket
    "scan_interval_s": 45,
    "enrich_top_n": 10,
    "data_dir": "data",
    "radar": {
        "min_liquidity_usd": 8000,
        "max_age_min": 720,
        "min_vol_m5_usd": 500,
    },
    "score": {
        "green_safety": 60,
        "green_momentum": 45,
        "yellow_safety": 40,
        "min_organic_green": 40,    # tape below this can't go green (None = unknown, allowed)
    },
    "honeypot": {
        "probe_sol": 0.05,
        "min_roundtrip_pct": 70,
    },
    "tracker": {
        "websocket": True,
        "ws_max_subs": 25,
        "poll_interval_s": 15,      # cadence when websocket is down
        "fallback_poll_s": 180,     # relaxed cadence when websocket is live
        "max_tx_per_poll": 6,
        "min_sol_amount": 0.1,
    },
    "scout": {
        "winners_to_sample": 4,     # already-pumped tokens to pull sellers from
        "winner_min_chg_pct": 80,   # winner = +this% h24 (or half of it h1)
        "winner_min_liq_usd": 15000,
        "txs_per_winner": 15,
        "birdeye_every_min": 90,    # birdeye channel cadence (CU budget is monthly)
        "pairs_to_sample": 3,
        "traders_per_pair": 12,
        "grade_per_run": 16,
        "swaps_per_wallet": 20,
        "min_closed_trades": 4,
        "min_win_rate": 0.55,
        "min_net_sol": 0.5,
        "max_wallets": 40,
        "auto_every_min": 20,       # rerun scout inside `watch` this often (0 = off)
        "regrade_after_h": 24,      # don't re-grade a wallet sooner than this
        "revalidate_after_h": 6,    # tracked wallets re-earn their spot this often
        "demote_strikes": 2,        # failed revalidations before demotion
    },
    "copy": {
        "enabled": True,
        "base_sol": 0.1,
        "max_sol_per_trade": 0.25,
        "max_open_positions": 6,
        "daily_sol_budget": 1.5,
        "max_pct_of_m5_vol": 2.0,
        "convergence_window_min": 30,
        "convergence_boost": 1.5,
        "require_safety": 45,
        "slippage_bps": 250,
        "sim_haircut_pct": 1.5,
        "max_entry_slip_pct": 10,   # skip copies filling >10% over the leader
        "max_chase_m5_pct": 30,     # don't copy a leader chasing a +30% 5-min candle
        "mute_after_losses": 3,     # K straight losing copies mutes the leader…
        "mute_hours": 12,           # …for this long (shadow keeps measuring)
        "smart_inflow_paper": True, # PAPER lane: buy when the trader DB piles in
        "min_inflow_proven": 2,     # …requiring this many proven DB wallets
        "breakeven_at_pct": 50,     # once up this much, stop-out at entry, not -35%
        "fresh_green_paper": True,  # paper-only strategy: buy brand-new greens
        "fresh_green_max_age_min": 30,
        "regime_min_hit": 0.35,     # autonomous lane parks below this hit rate
        "regime_lookback": 12,      # ...measured over this many recent signals
    },
    "exits": {
        "take_profit_pct": 100,
        "trail_pct": 30,
        "stop_loss_pct": -35,
        "max_hold_min": 360,
        "momentum_fade_exit": True,
        "conviction": True,            # graduated conviction-engine exits
        "follow_leader_sell": "soft",  # soft: feeds conviction · hard: instant
                                       # full exit · off: ignore the leader
        "dead_after_min": 10,       # no price/route this long -> write it off as a loss
    },
    "alerts": {
        "webhook_url": "",          # optional: Discord webhook or any JSON endpoint
    },
    "launch": {                     # pump.fun second-zero lane (PAPER ONLY)
        "enabled": True,
        "base_sol": 0.03,           # tiny probes; this lane earns trust first
        "max_positions": 2,
        "watch_min": 10,            # how long a launch stays on the bench
        "min_dev_buy_sol": 0.2,     # dev skin-in-the-game sweet spot
        "max_dev_buy_sol": 5.0,     # above this the dev IS the exit liquidity
        "min_sol_raised": 3.0,      # real interest, not just the dev
        "min_sol_velocity": 1.0,    # SOL/min into the curve
        "max_sol_velocity": 10.0,   # …but not TOO fast: >10 measured 79%
                                    # dead @60m (coordinated fills)
        "regime_min_hit": 0.15,     # lane parks below this 60m hit rate…
        "regime_lookback": 30,      # …measured over its last N scored shadows
        "tape_max_subs": 45,        # per-mint trade subs (positions first)
        "tape_mb_per_day": 400,     # ~8k credits/day; governor sheds beyond
    },
    "breakers": {
        "max_daily_loss_sol": 0.75,
        "max_consecutive_losses": 4,
        "cooldown_min": 90,
    },
    "birdeye_key": "",              # optional: unlocks the birdeye scout channel
    "pumpportal_key": "",           # optional: keyed data connection now;
                                    # Lightning execution option for live probes
    "live_trading": False,
    "tracked_wallets": [],
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


class Section:
    def __init__(self, d: dict):
        self._d = d

    def __getattr__(self, k):
        try:
            v = self._d[k]
        except KeyError:
            raise AttributeError(k) from None
        return Section(v) if isinstance(v, dict) else v

    def as_dict(self):
        return self._d


def load(path: str = "config.yaml") -> Section:
    user = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            user = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, user)
    # env overrides
    if os.environ.get("MEMEHOUND_RPC_URL"):
        cfg["rpc_url"] = os.environ["MEMEHOUND_RPC_URL"]
    elif os.environ.get("MEMEHOUND_HELIUS_KEY"):
        cfg["rpc_url"] = ("https://mainnet.helius-rpc.com/?api-key="
                          + os.environ["MEMEHOUND_HELIUS_KEY"])
    if os.environ.get("MEMEHOUND_WEBHOOK"):
        cfg["alerts"]["webhook_url"] = os.environ["MEMEHOUND_WEBHOOK"]
    if os.environ.get("MEMEHOUND_BIRDEYE_KEY"):
        cfg["birdeye_key"] = os.environ["MEMEHOUND_BIRDEYE_KEY"]
    return Section(cfg)
