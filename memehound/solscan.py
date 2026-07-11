"""Solscan Pro API v2 — holder-count second source for the warden.

STATUS 2026-07-11 (re-probed + re-researched): PARKED — there is NO
usable free tier; the earlier "10M CU/month free" reading was wrong.

Live-probe evidence (both stored keys, JWT action "token-api"):
  public-api.solscan.io/chaininfo          -> 200 (key authenticates;
                                              401 "Token is missing"
                                              without one)
  every OTHER public-api path probed       -> 404 (token/holders,
                                              token/meta, market/…: the
                                              old v1 public data API is
                                              retired)
  pro-api.solscan.io/v2.0/token/holders    -> 401 {"success":false,
  pro-api.solscan.io/v2.0/token/meta          "errors":{"code":401,
  pro-api.solscan.io/v2.0/monitor/usage       "message":"Unauthorized:
                                              Please upgrade your api
                                              key level."}} — both keys,
                                              every v2.0 endpoint.

Docs truth (docs.solscan.io, July 2026): the cheapest keyed data plan is
"Lite" at $49/month (20M CU, 1k req/60s, pro endpoints with exclusions);
the FAQ's "Activate my API key" button only exists AFTER payment ("If
your API account remains inactive after payment…") — which is why the
user's free dashboard shows no such option. A free-account key reaches
exactly one endpoint (chaininfo), which carries no holder data.

Verdict: SKIP per the budget doctrine — $49/mo for a second-source
holder count is not worth paying while the Helius top10 read + the live
tape cover the rug tells. The wiring below stays intact and flag-off;
if a paid key ever lands, flip solscan.enabled and it works as designed:
  holder count  — /v2.0/token/holders TOTAL count as warden evidence +
                  a risk MARK, never an exit gate.
  token meta / account txs / defi acts — SKIP: duplicates of Helius DAS
                  / parsed-tx / the live tape + DexScreener.
Never the hot loop; Solscan is indexed-explorer data, not an execution
feed (docs/solscan-api-rate-limits-2026-07-04.md).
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
