"""Fresh Wallet Volume Miner — the Alpha Gardeners lane, watch-only.

Spec: docs/fresh-wallet-volume-observation-2026-07-06.md. Tokens get ranked
by clustered early buys from FRESH wallets, not by any one wallet's PnL.

Two passes, so the RPC spend goes only where the free evidence points:
  fast (free)  — from the first-100 tape buyers already in RAM: enough
                 distinct buyers, enough SOL, tight timing, NOT bundle-
                 shaped (size-repeat ratio), dev still in.
  deep (paid)  — one getTransactionsForAddress page per top buyer on a
                 budgeted side key: a wallet with <100 lifetime txs reveals
                 its birth in that single page; >=100 txs = not fresh.

Output is measurement only: an audit row + a 'fresh-cluster' shadow mark
carrying the features — the ledger decides if the signal earns a lane.
No buys, ever, from this module. Hourly deep budget 0 (default) = off.
"""
from __future__ import annotations

import time
from collections import Counter

FAST_MIN_BUYERS = 12
FAST_MIN_SOL = 8.0
FAST_MAX_SPAN_S = 480.0
BUNDLE_REPEAT_RATIO = 0.5      # >half the buys the same size = manufactured
DEEP_WALLETS = 8
FRESH_MAX_AGE_D = 7.0
FRESH_MAX_TXS = 60
CONSIDER_MIN_AGE_S = 180.0     # let the first-100 window fill first
CONSIDER_MAX_AGE_S = 720.0


def fast_pass(launch) -> dict | None:
    """Cluster shape from tape data alone — zero RPC."""
    if launch.dev_sold:
        return None
    buys = [(w, b) for w, b in launch.buyers.items() if b["sol"] > 0]
    if len(buys) < FAST_MIN_BUYERS:
        return None
    sol = sum(b["sol"] for _, b in buys)
    if sol < FAST_MIN_SOL:
        return None
    ts = sorted(b["t"] for _, b in buys)
    span = ts[-1] - ts[0]
    if span > FAST_MAX_SPAN_S:
        return None
    sizes = [round(b["sol"], 2) for _, b in buys]
    repeat = Counter(sizes).most_common(1)[0][1] / len(buys)
    if repeat > BUNDLE_REPEAT_RATIO:
        return None
    wallets = [w for w, b in sorted(buys, key=lambda kv: -kv[1]["sol"])]
    return {"n": len(buys), "sol": round(sol, 2), "span_s": round(span, 1),
            "repeat_ratio": round(repeat, 2), "wallets": wallets}


async def deep_pass(rpc, wallets: list[str], now: float,
                    limit: int = DEEP_WALLETS) -> dict:
    """Freshness of the top buyers: one fast-history page answers it."""
    checked = fresh = old = unknown = 0
    ages = []
    for w in wallets[:limit]:
        items, _tok = await rpc.transactions_for_address(w, limit=100)
        if items is None:
            unknown += 1
            continue
        checked += 1
        if len(items) >= 100:              # busy wallet: not fresh, cheap no
            old += 1
            continue
        first_t = float(items[-1].get("blockTime") or 0) if items else 0.0
        age_d = (now - first_t) / 86400 if first_t else 999.0
        if age_d <= FRESH_MAX_AGE_D and len(items) <= FRESH_MAX_TXS:
            fresh += 1
            ages.append(age_d)
    return {"checked": checked, "fresh": fresh, "old": old,
            "unknown": unknown,
            "fresh_ratio": round(fresh / checked, 2) if checked else None,
            "median_fresh_age_d": (round(sorted(ages)[len(ages) // 2], 2)
                                   if ages else None)}


class FreshMiner:
    def __init__(self, rpc, trader, log, audit, deep_per_hour: int = 0):
        self.rpc = rpc
        self.trader = trader
        self.log = log
        self.audit = audit
        self.deep_per_hour = int(deep_per_hour or 0)
        self.seen: set[str] = set()
        self.queue: list[tuple[str, dict]] = []
        self._hour = None
        self._spent = 0

    def consider(self, launch):
        """Called per sweep per launch; queues at most one fast-pass hit."""
        if (self.deep_per_hour <= 0 or launch.mint in self.seen
                or not (CONSIDER_MIN_AGE_S <= launch.age_s
                        <= CONSIDER_MAX_AGE_S)):
            return
        fp = fast_pass(launch)
        if fp is None:
            if launch.age_s > CONSIDER_MAX_AGE_S - 60:
                self.seen.add(launch.mint)     # window closing; stop trying
            return
        self.seen.add(launch.mint)
        if len(self.queue) < 30:
            self.queue.append((launch.mint, fp))
        if len(self.seen) > 5000:
            self.seen.clear()

    async def tick(self, launches: dict, solp: float,
                   now: float | None = None):
        """One budgeted deep pass per call; emits mark + audit row."""
        if self.deep_per_hour <= 0 or not self.queue:
            return
        now = now or time.time()
        h = int(now // 3600)
        if h != self._hour:
            self._hour, self._spent = h, 0
        if self._spent >= self.deep_per_hour:
            return
        mint, fp = self.queue.pop(0)
        l = launches.get(mint)
        if l is None or l.dev_sold:
            return
        self._spent += 1
        dp = await deep_pass(self.rpc, fp.pop("wallets"), now)
        evidence = {**fp, **dp, "symbol": l.symbol}
        self.audit.write("launch", "fresh-cluster", mint=mint,
                         decision="measure",
                         reason=f"fresh {dp['fresh']}/{dp['checked']}",
                         evidence=evidence)
        price = (l.price_sol or 0.0) * (solp or 0.0)
        if price and dp["checked"]:
            from .models import Token
            tok = Token(mint=mint, symbol=l.symbol or f"pump:{mint[:4]}",
                        price_usd=price, score=55.0, safety=50.0,
                        momentum=55.0)
            tok.sources.add("fresh-cluster")
            self.trader.shadow.mark("fresh-cluster", tok)
            m = self.trader.shadow.marks[-1]
            if m.get("mint") == mint and m["kind"] == "fresh-cluster":
                m["f"].update(evidence)
        self.log(f"🌱 fresh-cluster {l.symbol or mint}: "
                 f"{dp['fresh']}/{dp['checked']} fresh buyers, "
                 f"{fp['n']} buyers {fp['sol']} SOL in {fp['span_s']:.0f}s")
