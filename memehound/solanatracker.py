"""SolanaTracker Data API — slow-path wallet/token intelligence.

Free tier verified 2026-07-11 (docs/data-source-research-2026-07-11.md,
https://docs.solanatracker.io/pricing): 10,000 req/mo, 3 req/s, key
required (signup at https://www.solanatracker.io/data-api). Re-verified
2026-07-11 against the pricing page's own wording ("Requests / month"):
the 10k quota is a RECURRING monthly allowance, not one-time credits —
the month-roll reset below is correct, and the 9k default budget is a
sustainable ~300 calls/day. Two uses only, never the hot loop:

  leaderboard   — /v2/pnl/leaderboard/top nominates trader wallets into the
                  scout's import channel; the CHAIN GRADER stays the judge
                  (nomination != trust, the birdeye doctrine).
  first-buyers  — /v2/pnl/tokens/{mint}/first-buyers on coins entering the
                  copy path, recorded as token EVIDENCE (audit + token
                  fields). Not a gate: nothing reads it to veto an entry.

A monthly call budget with a carry file governs the 10k pool (visible cap,
restart-proof, no silent drops). Requests pace under the 3 rps ceiling via
the shared per-host limiter in http.py.
"""
from __future__ import annotations

import json
import os
import time

from .http import HTTP

ST = "https://data.solanatracker.io"
BUDGET_FILE = "solanatracker-budget.json"


def _cfg(obj, name: str, default=None):
    try:
        return getattr(obj, name)
    except AttributeError:
        return default


def enabled(cfg) -> bool:
    """Armed only when the flag is on AND a key exists — a keyless enable
    is a config mistake, not a crash."""
    scfg = _cfg(cfg, "solanatracker", None)
    return bool(_cfg(scfg, "enabled", False)) and bool(
        _cfg(cfg, "solanatracker_key", "") or "")


class StBudget:
    """Monthly request budget with a carry file: 10k free calls/month is a
    hard wall, and 8 restarts must not mean 8 fresh budgets (the 2026-07-07
    tape-burn lesson, applied at month scale)."""

    def __init__(self, path: str, monthly_cap: int, say=None):
        self.path = path
        self.monthly_cap = int(monthly_cap)
        self.say = say or (lambda *_: None)
        self._month = None
        self.calls = 0
        self._warned = False

    def _roll(self, now: float):
        month = time.strftime("%Y-%m", time.gmtime(now))
        if month == self._month:
            return
        self._month = month
        self.calls = self._load(month)
        self._warned = self.calls >= self.monthly_cap

    def _load(self, month: str) -> int:
        try:
            d = json.load(open(self.path, encoding="utf-8"))
            return int(d["calls"]) if d.get("month") == month else 0
        except (OSError, ValueError, KeyError):
            return 0

    def _persist(self):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"month": self._month, "calls": self.calls}, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def take(self, n: int = 1, now: float | None = None) -> bool:
        """Reserve n calls. False = monthly budget spent (caller skips the
        request entirely; the cap protects the pool, not the invoice)."""
        now = time.time() if now is None else now
        self._roll(now)
        if self.calls + n > self.monthly_cap:
            if not self._warned:
                self._warned = True
                self.say(f"🌧 solanatracker monthly budget "
                         f"({self.monthly_cap:,} calls) spent — slow-path "
                         f"intel dark until {self._month} rolls")
            return False
        self.calls += n
        self._persist()
        return True

    def stats(self) -> dict:
        self._roll(time.time())
        return {"month": self._month, "calls": self.calls,
                "cap": self.monthly_cap,
                "spent": self.calls >= self.monthly_cap}


def budget_for(cfg, say=None) -> StBudget:
    scfg = _cfg(cfg, "solanatracker", None)
    return StBudget(
        os.path.join(_cfg(cfg, "data_dir", "data"), BUDGET_FILE),
        int(_cfg(scfg, "monthly_call_budget", 9000)),
        say=say)


def _headers(cfg) -> dict:
    return {"x-api-key": _cfg(cfg, "solanatracker_key", "") or ""}


def _rows(res) -> list:
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for key in ("wallets", "data", "items", "list", "traders", "buyers"):
            rows = res.get(key)
            if isinstance(rows, list):
                return rows
    return []


def _wallet_of(row) -> str:
    if isinstance(row, str):
        return row
    if not isinstance(row, dict):
        return ""
    return str(row.get("wallet") or row.get("address")
               or row.get("wallet_address") or row.get("owner") or "")


async def leaderboard_wallets(cfg, budget: StBudget,
                              limit: int = 100) -> list[str]:
    """Top-PnL trader wallets — grader CANDIDATES, nothing more."""
    if not enabled(cfg) or not budget.take():
        return []
    res = await HTTP.get_json(f"{ST}/v2/pnl/leaderboard/top?limit={limit}",
                              headers=_headers(cfg), tries=2)
    out: list[str] = []
    for row in _rows(res):
        w = _wallet_of(row)
        # base58 pubkeys are 32-44 chars; anything else is API noise
        if 30 < len(w) < 50 and w not in out:
            out.append(w)
    return out


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def summarize_first_buyers(res) -> dict | None:
    """Normalize a first-buyers payload into small, audit-friendly evidence:
    how many first buyers, how many still hold vs fully exited, and their
    aggregate realized PnL. Field names are probed defensively — the free
    tier's exact shape is not contractual."""
    rows = [r for r in _rows(res) if isinstance(r, dict)]
    if not rows:
        return None
    holding = sold = 0
    realized = 0.0
    for r in rows:
        held = _f(r.get("held") if r.get("held") is not None
                  else r.get("holding") if r.get("holding") is not None
                  else r.get("balance"))
        bought = _f(r.get("total_buy_amount") or r.get("bought")
                    or r.get("total_bought") or r.get("buy_amount"))
        still = bool(r.get("still_holding")) or (
            held > 0 and (bought <= 0 or held / bought > 0.1))
        holding += int(still)
        sold += int(not still)
        realized += _f((r.get("total") if isinstance(r.get("total"),
                                                     (int, float)) else None)
                       or r.get("realized") or r.get("realized_pnl_usd")
                       or r.get("realizedPnl"))
    n = len(rows)
    return {"first_buyers": n, "holding": holding, "sold": sold,
            "sold_pct": round(100.0 * sold / n, 1),
            "realized_usd": round(realized, 2)}


async def first_buyers(cfg, budget: StBudget, mint: str) -> dict | None:
    """First-buyer/insider snapshot for one token (evidence, not a gate)."""
    if not enabled(cfg) or not budget.take():
        return None
    res = await HTTP.get_json(f"{ST}/v2/pnl/tokens/{mint}/first-buyers",
                              headers=_headers(cfg), tries=2)
    return summarize_first_buyers(res)
