"""SolanaTracker Data API — slow-path wallet/token intelligence.

Free tier: the DASHBOARD shows 2,500 requests/month (user-verified
2026-07-11 on a fresh signup) — the docs' pricing page still says 10k,
but the dashboard is the number that meters the account, so we budget
against 2,500. 3 req/s, key required (signup at
https://www.solanatracker.io/data-api); the quota is a recurring monthly
allowance, so the month-roll reset below is correct. The 2,250 default
budget (90% of 2.5k) is a ~75 calls/day ration: 1 nightly leaderboard
pull + up to ~70 first-buyer lookups. Two uses only, never the hot loop:

  leaderboard   — /v2/pnl/leaderboard/top nominates trader wallets into the
                  scout's import channel; the CHAIN GRADER stays the judge
                  (nomination != trust, the birdeye doctrine).
  first-buyers  — /v2/pnl/tokens/{mint}/first-buyers on coins entering the
                  copy path, recorded as token EVIDENCE (audit + token
                  fields). Not a gate: nothing reads it to veto an entry.

A monthly call budget with a carry file governs the pool (visible cap,
restart-proof, no silent drops), and a daily ration (monthly/30) keeps one
hot day from burning the whole month. Requests pace under the 3 rps
ceiling via the shared per-host limiter in http.py.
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
    """Monthly request budget with a carry file: the free monthly quota is a
    hard wall, and 8 restarts must not mean 8 fresh budgets (the 2026-07-07
    tape-burn lesson, applied at month scale). An optional daily ration
    (daily_cap) spreads the pool across the month — one hot day of copy
    opens must not leave the other 29 dark."""

    def __init__(self, path: str, monthly_cap: int, say=None,
                 daily_cap: int | None = None):
        self.path = path
        self.monthly_cap = int(monthly_cap)
        self.daily_cap = int(daily_cap or 0)     # 0 = no daily pacing
        self.say = say or (lambda *_: None)
        self._month = None
        self._day = None
        self.calls = 0
        self.day_calls = 0
        self._warned = False
        self._day_warned = False

    def _roll(self, now: float):
        month = time.strftime("%Y-%m", time.gmtime(now))
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if month != self._month:
            self._month = month
            self.calls = self._load(month)
            self._warned = self.calls >= self.monthly_cap
        if day != self._day:
            self._day = day
            self.day_calls = self._load_day(day)
            self._day_warned = False

    def _read(self) -> dict:
        try:
            d = json.load(open(self.path, encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _load(self, month: str) -> int:
        d = self._read()
        try:
            return int(d["calls"]) if d.get("month") == month else 0
        except (ValueError, KeyError, TypeError):
            return 0

    def _load_day(self, day: str) -> int:
        d = self._read()
        try:
            return int(d["day_calls"]) if d.get("day") == day else 0
        except (ValueError, KeyError, TypeError):
            return 0

    def _persist(self):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            row = {"month": self._month, "calls": self.calls}
            if self.daily_cap:
                row |= {"day": self._day, "day_calls": self.day_calls}
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(row, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def take(self, n: int = 1, now: float | None = None,
             reserve: int = 0) -> bool:
        """Reserve n calls. False = budget spent (caller skips the request
        entirely; the cap protects the pool, not the invoice). `reserve`
        keeps that many of TODAY's ration untouched — bulk lanes (first-
        buyers) pass it so the 1-call nightly leaderboard always fits."""
        now = time.time() if now is None else now
        self._roll(now)
        if self.calls + n > self.monthly_cap:
            if not self._warned:
                self._warned = True
                self.say(f"🌧 solanatracker monthly budget "
                         f"({self.monthly_cap:,} calls) spent — slow-path "
                         f"intel dark until {self._month} rolls")
            return False
        if self.daily_cap and self.day_calls + n > self.daily_cap - reserve:
            if not self._day_warned:
                self._day_warned = True
                self.say(f"🌤 solanatracker daily ration "
                         f"({self.daily_cap} calls) spent — resumes when "
                         f"the UTC day rolls")
            return False
        self.calls += n
        self.day_calls += n
        self._persist()
        return True

    def stats(self) -> dict:
        self._roll(time.time())
        return {"month": self._month, "calls": self.calls,
                "cap": self.monthly_cap,
                "day_calls": self.day_calls, "daily_cap": self.daily_cap,
                "spent": self.calls >= self.monthly_cap}


def budget_for(cfg, say=None) -> StBudget:
    scfg = _cfg(cfg, "solanatracker", None)
    monthly = int(_cfg(scfg, "monthly_call_budget", 2250))
    return StBudget(
        os.path.join(_cfg(cfg, "data_dir", "data"), BUDGET_FILE),
        monthly,
        say=say,
        # ration the pool across the month: ~75/day at the 2,250 default
        daily_cap=max(1, monthly // 30))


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
        held = _first_num(r, "held", "holding", "balance", "amount",
                          "current_amount", "tokens_held", "holdingAmount")
        sold_amt = _first_num(r, "sold", "sold_amount", "total_sold",
                              "soldAmount")
        bought = _first_num(r, "total_buy_amount", "bought", "total_bought",
                            "buy_amount", "boughtAmount")
        base = bought if bought > 0 else held + sold_amt
        still = bool(r.get("still_holding")) or (
            held > 0 and (base <= 0 or held / base > 0.1))
        holding += int(still)
        sold += int(not still)
        realized += _first_num(r, "total", "realized", "realized_pnl_usd",
                               "realizedPnl", "realized_usd", "pnl")
    n = len(rows)
    if n >= 5 and holding == 0 and realized == 0.0:
        # every buyer reading "fully exited, zero PnL" = the field names
        # moved, not reality (audit 2026-07-24: 821/821 rows degenerate —
        # the evidence card was fiction). Report UNKNOWN, keep one raw
        # sample so the next probe fixes the mapping for real.
        global last_unparsed_keys
        last_unparsed_keys = sorted(rows[0].keys())[:16]
        return None
    return {"first_buyers": n, "holding": holding, "sold": sold,
            "sold_pct": round(100.0 * sold / n, 1),
            "realized_usd": round(realized, 2)}


last_unparsed_keys: list | None = None


def _first_num(r: dict, *keys) -> float:
    for k in keys:
        v = r.get(k)
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            f = _f(v, default=None)
            if f is not None:
                return f
    return 0.0


async def first_buyers(cfg, budget: StBudget, mint: str) -> dict | None:
    """First-buyer/insider snapshot for one token (evidence, not a gate).
    Keeps 5 of the daily ration back so the nightly leaderboard (1 call)
    and a restart's retries always fit."""
    if not enabled(cfg) or not budget.take(reserve=5):
        return None
    res = await HTTP.get_json(f"{ST}/v2/pnl/tokens/{mint}/first-buyers",
                              headers=_headers(cfg), tries=2)
    return summarize_first_buyers(res)
