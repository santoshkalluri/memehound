"""Solscan Pro API v2 — holder-count second source for the warden.

Free tier verified 2026-07-11 (https://pro-api.solscan.io/pro-api-docs/
v2.0/faq.md): 10,000,000 CU/month per account, RECURRING monthly reset
(not one-time credits), 1,000 req/60s, v2 endpoints cost 100 CU each
=> ~100,000 requests/month per key (~3,300/day). Two keys shard the CU
burn (the alchemy-fleet pattern): rotation halves per-key spend while one
shared monthly budget guard caps the total.

Verdict map vs the existing stack (research style, 2026-07-11):
  holder count  — WIRE-NOW: /v2.0/token/holders returns the TOTAL holder
                  count, which the RPC top10 read cannot see. A collapsing
                  holder count while we hold is a rug tell — wired as
                  warden evidence + a risk MARK, never an exit gate.
  token meta    — SKIP: duplicate of Helius DAS.
  account txs   — SKIP: duplicate of Helius parsed-tx / the wallet feed.
  defi acts     — SKIP: duplicate of the live tape + DexScreener.
Never the hot loop; Solscan is indexed-explorer data, not an execution
feed (docs/solscan-api-rate-limits-2026-07-04.md).

Live-probe note (2026-07-11): a freshly generated key authenticates
(public-api chaininfo answers 200) but every pro-api v2.0 endpoint
returns 401 "Please upgrade your api key level" until the account owner
completes the dashboard's "Activate my API key" step for a plan — even
the free one. A 401 is harmless here (get_json retries then returns
None -> no evidence, no action) but burns budget, so the flag stays off
until activation is verified.
"""
from __future__ import annotations

import os

from .http import HTTP
from .solanatracker import StBudget, _cfg  # same budget/carry-file doctrine

SOLSCAN = "https://pro-api.solscan.io/v2.0"
BUDGET_FILE = "solscan-budget.json"


def keys(cfg) -> list[str]:
    """Configured keys, in slot order; either slot may be empty."""
    return [k for k in (_cfg(cfg, "solscan_key", "") or "",
                        _cfg(cfg, "solscan_key_2", "") or "") if k]


def enabled(cfg) -> bool:
    """Armed only when the flag is on AND at least one key exists — a
    keyless enable is a config mistake, not a crash."""
    scfg = _cfg(cfg, "solscan", None)
    return bool(_cfg(scfg, "enabled", False)) and bool(keys(cfg))


def budget_for(cfg, say=None) -> StBudget:
    scfg = _cfg(cfg, "solscan", None)
    return StBudget(
        os.path.join(_cfg(cfg, "data_dir", "data"), BUDGET_FILE),
        int(_cfg(scfg, "monthly_call_budget", 90000)),
        say=say)


def _headers(cfg, n: int) -> dict:
    """Rotate the configured keys call-by-call so two free accounts split
    the CU burn; with one key the rotation is a no-op."""
    ks = keys(cfg)
    return {"token": ks[n % len(ks)]} if ks else {}


def holder_total(res) -> int | None:
    """Defensive parse: the v2 shape is {"success": true, "data":
    {"total": N, "items": [...]}} but the field name is not contractual."""
    if not isinstance(res, dict):
        return None
    data = res.get("data")
    for obj in (data if isinstance(data, dict) else {}, res):
        for key in ("total", "totalHolders", "holder_count"):
            v = obj.get(key)
            if isinstance(v, (int, float)):
                return int(v)
    return None


async def holder_count(cfg, budget: StBudget, mint: str) -> int | None:
    """Total holder count for one mint (warden evidence, not a gate)."""
    if not enabled(cfg) or not budget.take():
        return None
    res = await HTTP.get_json(
        f"{SOLSCAN}/token/holders?address={mint}&page_size=10",
        headers=_headers(cfg, budget.calls), tries=2)
    return holder_total(res)
