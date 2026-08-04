"""Experiment 4 (record-only, verdict = start + 7 days): dev stamp pair.

The dev-sell timing study (research/audit-2026-08-03/dev-sell-timing-study.md)
split the owner's "early dev sell is bullish" thesis by timing and settled it:
a dev who FULLY exits within the first ~10 minutes leaves a coin ~3.5x more
likely to 2x (best sub-shape: <1 SOL dev exiting early, ~9x the base), and the
backward cut is sharper still — 74-77% of 5x/10x runners had minute-zero dev
exits while a dev STILL HOLDING is the anti-runner tell (30.9% of all coins,
7-8% of the runners, and the worst 2x->10x continuation at 9.7%).

97% of early-exit coins still never double, so this is evidence-grade, not
entry-grade: this module only answers state(mint) so evidence cards and marks
can carry the pair — `dev_exited_early` (+ `dev_small`) as positive evidence,
`dev_still_holding` as the caution flag. NO gate and NO sizing reads it; after
the one-week window the readout joins the stamps against our own entry cohorts.

Sources, in priority order:
1. live launch records (the launch tape sees the dev's sell in real time;
   full-exit is not verifiable from the tape, so the stamp carries src so the
   readout can split tape-sourced from sheet-sourced rows);
2. gmgn TG coin sheets in the adapter jsonl (dev_status '🚨 Sell All' with
   dev_holding_after_pct == 0 is the study's exact full-exit definition);
3. the foreign create-stream carries no dev-sell data — unavailable, so
   foreign-venue coins read unknown (never guessed).

Design rules copied from ag_stamps (the exp-3 sibling):
- fail-open everywhere; state() answers in microseconds off an in-RAM index;
- the multi-GB adapter file is never scanned per candidate: one bounded seed
  at startup, then incremental live tailing of only-new bytes;
- unknown never reads as a stamp: no data -> {} on every field.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from datetime import datetime

from .agbook import B58, Tail

SEED_BYTES = 32 * 1024 * 1024   # ~7h of adapter tail: enough for any coin
MAX_MINTS = 50_000              # bounded per-mint memory
EARLY_EXIT_MAX_AGE_S = 600.0    # the study's minute-zero window
SMALL_DEV_MAX_SOL = 1.0         # the <1 SOL sub-flag
DRAIN_MIN_INTERVAL_S = 5.0
SELL_ALL = "sell all"           # matched case-insensitively in dev_status


class DevIntel:
    """In-RAM dev-state index answering state(mint) for the stamp pair."""

    def __init__(self, data_dir: str):
        data = Path(data_dir)
        self.adapter_path = data / "gmgn_telegram_adapter.jsonl"
        self.started_path = data / "dev-stamps-started.json"
        self.launches = None            # app wires launchwatch.launches.get
        self._tg: dict[str, dict] = {}  # mint -> latest sheet observation
        self._tail = Tail(self.adapter_path)
        self._last_drain = 0.0
        self._seeded = False

    # ------------------------------------------------------------ intake

    @staticmethod
    def _ts(v) -> float:
        """Adapter rows carry ISO-8601 observed_at; fixtures/tests may use
        epoch floats. Either parses; garbage reads as 'now' (ordering only)."""
        if v is None:
            return time.time()
        try:
            return float(v)
        except (TypeError, ValueError):
            pass
        try:
            return datetime.fromisoformat(str(v)).timestamp()
        except (TypeError, ValueError):
            return time.time()

    def _absorb(self, row: dict) -> None:
        mint = row.get("mint") or ""
        status = row.get("dev_status")
        if not status or not B58.match(mint):
            return
        obs = {
            "sold_all": SELL_ALL in str(status).lower(),
            "age_s": row.get("open_age_s"),
            "after_pct": row.get("dev_holding_after_pct"),
            "sell_sol": row.get("dev_sell_sol"),
            "t": self._ts(row.get("observed_at")),
        }
        cur = self._tg.get(mint)
        # Sell All is terminal: a later HOLD row for the same mint is a
        # re-observation quirk, never a resurrection of the dev's stack
        if cur and cur["sold_all"] and not obs["sold_all"]:
            return
        self._tg[mint] = obs
        if len(self._tg) > MAX_MINTS:
            oldest = min(self._tg, key=lambda m: self._tg[m]["t"])
            del self._tg[oldest]

    def seed(self) -> None:
        """Bounded one-shot at startup + starts the experiment clock."""
        try:
            try:
                size = self.adapter_path.stat().st_size
            except OSError:
                size = 0
            self._tail.offset = max(0, size - SEED_BYTES)
            self._drain(force=True)
            self._seeded = True
            if not self.started_path.exists():
                self.started_path.write_text(json.dumps(
                    {"experiment": "dev-stamps", "started_at": time.time(),
                     "verdict_days": 7}))
        except Exception:
            pass                        # a dark feed stamps unknown, only

    def _drain(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_drain < DRAIN_MIN_INTERVAL_S:
            return
        self._last_drain = now
        try:
            for row in self._tail.read():   # Tail yields parsed dicts
                try:
                    self._absorb(row)
                except (TypeError, ValueError, AttributeError):
                    continue
        except Exception:
            pass

    # ------------------------------------------------------------ answers

    def state(self, mint: str) -> dict:
        """The stamp pair for one mint. {} = unknown (never guessed)."""
        try:
            self._drain()
            # 1) live launch record: the tape saw the dev's sell (or not)
            launch = None
            if self.launches is not None:
                try:
                    launch = self.launches(mint)
                except Exception:
                    launch = None
            if launch is not None and float(
                    getattr(launch, "dev_buy_sol", 0.0) or 0.0) > 0:
                if getattr(launch, "dev_sold", False):
                    age = getattr(launch, "dev_sold_age_s", None)
                    if age is not None and age <= EARLY_EXIT_MAX_AGE_S:
                        return {"exited_early": True, "src": "launch",
                                "age_s": round(float(age))}
                    return {"exited_early": False, "src": "launch",
                            "age_s": (round(float(age))
                                      if age is not None else None)}
                return {"still_holding": True, "src": "launch"}
            # 2) gmgn TG sheet
            obs = self._tg.get(mint)
            if obs is None:
                return {}
            if obs["sold_all"]:
                age = obs["age_s"]
                after = obs["after_pct"]
                if (age is not None and float(age) <= EARLY_EXIT_MAX_AGE_S
                        and after is not None and float(after) == 0.0):
                    out = {"exited_early": True, "src": "tg",
                           "age_s": round(float(age))}
                    sell = obs["sell_sol"]
                    if sell is not None:
                        out["small"] = float(sell) < SMALL_DEV_MAX_SOL
                    return out
                # Sell All but late, partial, or unverifiable-full: the
                # study says the late/partial classes carry no lift — record
                # what is known, claim nothing more
                out = {"exited_early": False, "src": "tg"}
                if age is not None:
                    out["age_s"] = round(float(age))
                if after is not None and float(after) > 0.0:
                    out["still_holding"] = True
                return out
            return {"still_holding": True, "src": "tg",
                    "age_s": (round(float(obs["age_s"]))
                              if obs["age_s"] is not None else None)}
        except Exception:
            return {}
