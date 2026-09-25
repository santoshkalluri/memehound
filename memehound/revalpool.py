"""Month-paced spare-key pool for roster revalidation (the "police").

The 500-cap roster needs ~2,000 re-checks/day; the paid key can't carry
that on top of everything else. The owner's spare free Helius keys can —
but they are irreplaceable this month ("if everything gets done in a day
or 2 no point and I can't get more"), so every rung is HARD-rationed to
monthly_quota/31 with 20% headroom and never bursts: a rung out of ration
simply stops being picked and the walk rides the caller's fallback rpc.

Keys are claimed from data/rpc-keyring.json and LABELED (`assigned_to:
"reval-pool"`) so no other tool can silently grab the same key — the
claim-race gap flagged in the 08-03 audit.
"""
from __future__ import annotations

import json
import math
import os

from .rpc import Rpc

LABEL = "reval-pool"
RATION_HEADROOM = 0.80          # spend at most 80% of the fair daily share
MIN_CALLS_FOR_WALK = 100        # don't start a walk a rung can't finish
CALLS_PER_RECHECK_EST = 30      # warm cache ~1-5 calls, cold ~50; mixed est.

_pool = None
_pool_key = None
# cold attack F-1 residual (2026-09-21): a passive command beside the
# daemon must not re-label keys in the daemon's rpc-keyring.json nor
# build rungs that persist reval-spare-<key>-spent.json from their own
# snapshot. The passive App sets this; for_cfg then answers None and the
# walk rides the caller's (read-only) rpc.
READ_ONLY = False


class RevalPool:
    def __init__(self, rungs: list[tuple[str, Rpc]], ration: int):
        self.rungs = rungs          # [(key_name, rationed Rpc)]
        self.ration = ration

    def pick(self) -> Rpc | None:
        """First rung with enough ration left for one walk, else None."""
        for _name, rpc in self.rungs:
            left = rpc.day_budget_left()
            if left is None or left > MIN_CALLS_FOR_WALK:
                return rpc
        return None

    def sustainable_rechecks_per_day(self) -> int:
        return int(len(self.rungs) * self.ration / CALLS_PER_RECHECK_EST)

    def effective_reval_h(self, configured_h: float, roster_size: int) -> float:
        """Relief valve: stretch the re-check interval so a month of rations
        covers the whole roster — stale-check risk beats key-exhaustion risk
        mid-month (owner, 2026-08-04). Never tightens below the configured
        interval; never stretches past 24h."""
        cap = self.sustainable_rechecks_per_day()
        if not cap or not roster_size:
            return configured_h
        need_h = 24.0 * roster_size / cap
        return min(24.0, max(float(configured_h), math.ceil(need_h)))


def _claim_keys(keyring_path: str, want: int) -> list[tuple[str, str]]:
    """Claim up to `want` unassigned Helius keys; write labels back so the
    claim is visible to every other tool. Fail-open: any error -> []."""
    try:
        with open(keyring_path) as fh:
            data = json.load(fh)
        keys = data.get("keys", {})
        claimed: list[tuple[str, str]] = []
        for name, entry in keys.items():
            if len(claimed) >= want:
                break
            if not isinstance(entry, dict):
                continue
            if entry.get("provider") != "helius":
                continue
            if entry.get("status") not in ("alive-helius", "alive", None):
                continue
            if entry.get("assigned_to") not in (None, "", LABEL):
                continue
            entry["assigned_to"] = LABEL
            claimed.append((name, entry["key"]))
        if claimed:
            tmp = keyring_path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, keyring_path)
        return claimed
    except Exception:
        return []


def for_cfg(cfg) -> RevalPool | None:
    """Singleton pool per (data_dir, spare_keys) config. None when off."""
    global _pool, _pool_key
    gcfg = getattr(cfg, "grade", None)
    want = int(getattr(gcfg, "spare_keys", 0) or 0)
    data_dir = getattr(cfg, "data_dir", "data")
    if want <= 0 or READ_ONLY:
        return None
    key = (data_dir, want)
    if _pool is not None and _pool_key == key:
        return _pool
    monthly = int(getattr(gcfg, "spare_key_monthly_credits", 0)
                  or 1_000_000)
    ration = int(monthly / 31 * RATION_HEADROOM)
    claimed = _claim_keys(os.path.join(data_dir, "rpc-keyring.json"), want)
    rungs = []
    for name, api_key in claimed:
        url = f"https://mainnet.helius-rpc.com/?api-key={api_key}"
        # fallback_url="" (falsy, non-None): a rationed-out rung must NOT
        # silently ride the public node with heavy wallet walks — it just
        # stops being picked.
        rungs.append((name, Rpc(
            url, fallback_url="",
            day_call_budget=ration,
            persist_path=os.path.join(data_dir,
                                      f"reval-spare-{name}-spent.json"),
            label=name,
        )))
    _pool = RevalPool(rungs, ration) if rungs else None
    _pool_key = key
    return _pool
