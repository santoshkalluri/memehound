"""The trading engine: copy entries, convergence detection, risk-managed
sizing, layered exits, circuit breakers, and the shadow ledger that scores
memehound's own signals.

Paper mode simulates fills with a configurable haircut. Live mode goes through
the executor (live.py) — same logic, real fills.
"""
from __future__ import annotations

import json
import os
import time
from datetime import date

from .models import Position, Token, WalletEvent

LEDGER = "ledger.jsonl"
STATE = "trader_state.json"
SHADOW_MAX = 120


class Shadow:
    """Phantom-tracks every signal so the tool can prove (or disprove) itself."""

    def __init__(self):
        self.marks: list[dict] = []

    def mark(self, kind: str, tok: Token):
        now = time.time()
        for m in self.marks:
            if m["mint"] == tok.mint and m["kind"] == kind and now - m["t0"] < 6 * 3600:
                return
        if tok.price_usd:
            self.marks.append({"mint": tok.mint, "symbol": tok.symbol,
                               "kind": kind, "t0": now, "p0": tok.price_usd,
                               "p15": None, "p60": None, "p240": None})
            del self.marks[:-SHADOW_MAX]

    def pending_mints(self) -> set[str]:
        return {m["mint"] for m in self.marks
                if None in (m["p15"], m["p60"], m["p240"])}

    def fill(self, prices: dict[str, float]):
        now = time.time()
        for m in self.marks:
            p = prices.get(m["mint"])
            if not p:
                continue
            for delay, key in ((900, "p15"), (3600, "p60"), (14400, "p240")):
                if m[key] is None and now >= m["t0"] + delay:
                    m[key] = p

    def stats(self) -> dict:
        out = {}
        for kind in ("green", "fresh-green", "convergence"):
            rows = [m for m in self.marks if m["kind"] == kind and m["p60"]]
            if not rows:
                out[kind] = {"n": 0}
                continue
            rets = sorted((m["p60"] / m["p0"] - 1) * 100 for m in rows)
            out[kind] = {
                "n": len(rows),
                "hit_rate_60m": round(sum(r > 0 for r in rets) / len(rows), 2),
                "median_60m_pct": round(rets[len(rets) // 2], 1),
            }
        return out


class Trader:
    def __init__(self, cfg, data_dir: str, executor=None,
                 resolve_token=None, log=None, clusters=None):
        self.cfg = cfg
        self.executor = executor            # None = paper trading
        self.resolve_token = resolve_token  # async mint -> Token (deep check)
        self.log = log or (lambda *_: None)
        self.clusters = clusters            # Clusters or None
        self.data_dir = data_dir
        self.positions: dict[str, Position] = {}
        self.closed: list[Position] = []
        self.shadow = Shadow()
        self.recent_buys: dict[str, dict[str, float]] = {}   # mint -> wallet -> ts
        self.last_price_at: dict[str, float] = {}            # mint -> ts (reaper)
        self.day = str(date.today())
        self.day_spent_sol = 0.0
        self.day_realized_usd = 0.0
        self.consec_losses = 0
        self.cooldown_until = 0.0
        self._load()

    # ------------------------------------------------------------ persistence

    def _load(self):
        path = os.path.join(self.data_dir, STATE)
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                st = json.load(f)
            self.positions = {m: Position.from_dict(p)
                              for m, p in st.get("positions", {}).items()}
            self.closed = [Position.from_dict(p) for p in st.get("closed", [])][-200:]
            self.shadow.marks = st.get("shadow", [])
            if st.get("day") == str(date.today()):
                self.day_spent_sol = st.get("day_spent_sol", 0.0)
                self.day_realized_usd = st.get("day_realized_usd", 0.0)
            self.consec_losses = st.get("consec_losses", 0)
            self.cooldown_until = st.get("cooldown_until", 0.0)
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        os.makedirs(self.data_dir, exist_ok=True)
        st = {"positions": {m: p.as_dict() for m, p in self.positions.items()},
              "closed": [p.as_dict() for p in self.closed[-200:]],
              "shadow": self.shadow.marks,
              "day": self.day, "day_spent_sol": self.day_spent_sol,
              "day_realized_usd": self.day_realized_usd,
              "consec_losses": self.consec_losses,
              "cooldown_until": self.cooldown_until}
        with open(os.path.join(self.data_dir, STATE), "w", encoding="utf-8") as f:
            json.dump(st, f, indent=1)

    def journal(self, kind: str, **fields):
        os.makedirs(self.data_dir, exist_ok=True)
        row = {"t": round(time.time(), 1), "kind": kind, **fields}
        with open(os.path.join(self.data_dir, LEDGER), "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    # ------------------------------------------------------------ breakers

    def _rollover(self):
        today = str(date.today())
        if today != self.day:
            self.day = today
            self.day_spent_sol = 0.0
            self.day_realized_usd = 0.0

    def breaker(self, sol_price: float) -> str | None:
        """Returns the reason trading is halted, or None if clear."""
        self._rollover()
        b = self.cfg.breakers
        if time.time() < self.cooldown_until:
            return f"cooldown {int((self.cooldown_until - time.time()) / 60)}m left"
        if sol_price and self.day_realized_usd / sol_price <= -b.max_daily_loss_sol:
            return "daily loss limit hit"
        if self.consec_losses >= b.max_consecutive_losses:
            self.cooldown_until = time.time() + b.cooldown_min * 60
            self.consec_losses = 0
            return "consecutive losses -> cooldown"
        return None

    # ------------------------------------------------------------ sizing

    def _size_sol(self, tok: Token, convergence: bool, sol_price: float) -> float:
        c = self.cfg.copy
        sol = c.base_sol * (0.5 + tok.score / 100.0)
        if convergence:
            sol *= c.convergence_boost
        if sol_price and tok.vol_m5:
            vol_cap = (tok.vol_m5 * c.max_pct_of_m5_vol / 100.0) / sol_price
            sol = min(sol, vol_cap)
        sol = min(sol, c.max_sol_per_trade,
                  max(0.0, c.daily_sol_budget - self.day_spent_sol))
        return round(sol, 4)

    # ------------------------------------------------------------ entries

    async def on_wallet_event(self, ev: WalletEvent, sol_price: float):
        c = self.cfg.copy
        if ev.side == "SELL":
            pos = self.positions.get(ev.mint)
            if (pos and self.cfg.exits.follow_leader_sell
                    and pos.leader == ev.wallet):
                await self.close(ev.mint, None, "leader-sold", sol_price)
            return

        # BUY: convergence bookkeeping (cluster-aware — N wallets run by one
        # entity are one opinion, not N confirmations)
        window = c.convergence_window_min * 60
        buys = self.recent_buys.setdefault(ev.mint, {})
        buys[ev.wallet] = ev.ts or time.time()
        cutoff = time.time() - window
        for w in [w for w, t in buys.items() if t < cutoff]:
            del buys[w]
        if self.clusters is not None:
            linked = self.clusters.add_buy(ev.wallet, ev.mint, ev.ts)
            if linked:
                self.log(f"🕸 cluster detected: {ev.wallet[:6]}… ↔ {linked[:6]}… "
                         f"(co-buying across mints — treating as one entity)")
                self.journal("cluster_link", a=ev.wallet, b=linked, mint=ev.mint)
            independent = self.clusters.independent_count(buys)
        else:
            independent = len(buys)
        convergence = independent >= 2
        if len(buys) >= 2 and not convergence:
            self.log(f"🕸 {len(buys)} wallets on {ev.mint[:6]}… but same cluster "
                     f"— convergence discounted")

        if not c.enabled:
            return
        why = self.breaker(sol_price)
        if why:
            self.log(f"⛔ skip {ev.mint[:6]}…: {why}")
            return
        if ev.mint in self.positions or len(self.positions) >= c.max_open_positions:
            return

        tok = None
        if self.resolve_token:
            tok = await self.resolve_token(ev.mint)
        if tok is None:
            return
        if convergence:
            tok.smart_buyers |= set(buys)
            self.shadow.mark("convergence", tok)
        trip_min = self.cfg.honeypot.min_roundtrip_pct
        if (tok.verdict == "🔴" or tok.safety < c.require_safety
                or (tok.roundtrip_pct is not None and tok.roundtrip_pct < trip_min)):
            self.log(f"⛔ won't copy {tok.symbol}: safety {tok.safety:.0f} "
                     f"verdict {tok.verdict}")
            self.journal("copy_rejected", mint=ev.mint, symbol=tok.symbol,
                         safety=tok.safety, wallet=ev.wallet)
            return

        sol = self._size_sol(tok, convergence, sol_price)
        if sol < 0.01:
            return
        reason = "convergence" if convergence else f"copy:{ev.wallet[:6]}"
        await self.open(tok, sol, reason, ev.wallet, sol_price)

    async def open(self, tok: Token, sol: float, reason: str,
                   leader: str, sol_price: float):
        price = tok.price_usd
        qty = None
        if self.executor is not None:
            ok, detail, qty = await self.executor.buy(tok, sol)
            if not ok:
                self.log(f"❌ live buy failed {tok.symbol}: {detail}")
                self.journal("live_buy_failed", mint=tok.mint, error=str(detail))
                return
        haircut = self.cfg.copy.sim_haircut_pct / 100.0
        entry = price * (1 + haircut)
        usd_in = sol * sol_price
        if qty is None:
            qty = usd_in / entry if entry else 0.0
        if not qty:
            return
        pos = Position(mint=tok.mint, symbol=tok.symbol, entry_price=entry,
                       qty=qty, sol_in=sol, usd_in=usd_in, opened=time.time(),
                       reason=reason, leader=leader, peak_price=entry)
        self.positions[tok.mint] = pos
        self.day_spent_sol += sol
        mode = "LIVE" if self.executor else "PAPER"
        self.log(f"🟩 {mode} BUY {tok.symbol} {sol:.3f} SOL @ ${entry:.8f} ({reason})")
        self.journal("open", mint=tok.mint, symbol=tok.symbol, sol=sol,
                     price=entry, qty=qty, reason=reason, mode=mode)
        self.save()

    # ------------------------------------------------------------ exits

    async def close(self, mint: str, price: float | None, why: str,
                    sol_price: float, fraction: float = 1.0,
                    force: bool = False):
        pos = self.positions.get(mint)
        if not pos:
            return
        price = pos.peak_price if price is None else price
        if self.executor is not None:
            ok, detail = await self.executor.sell(pos, fraction)
            if not ok and not force:
                self.log(f"❌ live sell failed {pos.symbol}: {detail}")
                self.journal("live_sell_failed", mint=mint, error=str(detail))
                return
            if not ok and force:      # dead token: book the loss, stop pretending
                self.log(f"💀 {pos.symbol} unsellable — written off")
        haircut = self.cfg.copy.sim_haircut_pct / 100.0
        fill = price * (1 - haircut)
        sell_qty = pos.qty * fraction
        realized = (fill - pos.entry_price) * sell_qty
        pos.realized_usd += realized
        pos.qty -= sell_qty
        self.day_realized_usd += realized
        if pos.qty <= pos.qty * 1e-9 or fraction >= 1.0 or pos.qty < 1e-12:
            pos.closed = time.time()
            pos.exit_price = fill
            pos.exit_reason = why
            self.closed.append(self.positions.pop(mint))
            self.consec_losses = 0 if pos.realized_usd > 0 else self.consec_losses + 1
        mode = "LIVE" if self.executor else "PAPER"
        pct = (fill / pos.entry_price - 1) * 100 if pos.entry_price else 0
        self.log(f"🟥 {mode} SELL {pos.symbol} {fraction:.0%} @ ${fill:.8f} "
                 f"({pct:+.0f}%, {why}) pnl ${realized:+.2f}")
        self.journal("close", mint=mint, symbol=pos.symbol, fraction=fraction,
                     price=fill, pnl_usd=round(realized, 2), reason=why, mode=mode)
        self.save()

    async def refresh(self, prices: dict[str, float],
                      tokens: dict[str, Token], sol_price: float):
        """Run the exit ladder over every open position."""
        e = self.cfg.exits
        now = time.time()
        for mint in list(self.positions):
            pos = self.positions[mint]
            tok = tokens.get(mint)
            price = prices.get(mint) or (tok.price_usd if tok else 0.0)
            if not price:
                # dead-token reaper: no price/route for too long = the exit is
                # gone. Book the loss so breakers see reality, don't sit in limbo.
                last = self.last_price_at.get(mint, pos.opened)
                if now - last >= e.dead_after_min * 60:
                    await self.close(mint, 0.0, "dead-token", sol_price,
                                     force=True)
                continue
            self.last_price_at[mint] = now
            pos.peak_price = max(pos.peak_price, price)
            pnl = pos.pnl_pct(price)
            held_min = (now - pos.opened) / 60
            if not pos.be_armed and pnl >= self.cfg.copy.breakeven_at_pct:
                pos.be_armed = True
                self.log(f"🛡 {pos.symbol} +{pnl:.0f}% — stop moved to break-even")

            if pnl <= e.stop_loss_pct:
                await self.close(mint, price, "stop-loss", sol_price)
            elif not pos.took_profit and pnl >= e.take_profit_pct:
                pos.took_profit = True
                await self.close(mint, price, "take-profit-half", sol_price, 0.5)
            elif (pos.took_profit
                  and price <= pos.peak_price * (1 - e.trail_pct / 100)):
                await self.close(mint, price, "trailing-stop", sol_price)
            elif pos.be_armed and not pos.took_profit and pnl <= 2:
                await self.close(mint, price, "break-even-stop", sol_price)
            elif held_min >= e.max_hold_min:
                await self.close(mint, price, "max-hold", sol_price)
            elif (e.momentum_fade_exit and tok and pnl < 0
                  and tok.sells_m5 > tok.buys_m5 * 1.5
                  and tok.buys_m5 + tok.sells_m5 >= 10):
                await self.close(mint, price, "momentum-fade", sol_price)
        self.shadow.fill(prices)

    async def maybe_fresh_green(self, tok: Token, sol_price: float):
        """Paper-only strategy: take brand-new 🟢 tokens at half size. Runs only
        without an executor — live mode never auto-buys off the radar."""
        c = self.cfg.copy
        if (self.executor is not None or not c.fresh_green_paper
                or tok.verdict != "🟢" or tok.mint in self.positions):
            return
        age = tok.age_min
        if age is None or age > c.fresh_green_max_age_min:
            return
        if len(self.positions) >= c.max_open_positions or self.breaker(sol_price):
            return
        self.shadow.mark("fresh-green", tok)
        sol = round(self._size_sol(tok, False, sol_price) * 0.5, 4)
        if sol >= 0.01:
            await self.open(tok, sol, "fresh-green", "", sol_price)

    # ------------------------------------------------------------ reporting

    def pnl_summary(self, prices: dict[str, float]) -> dict:
        open_unreal = sum(p.unrealized_usd(prices.get(m, p.entry_price))
                          for m, p in self.positions.items())
        realized = sum(p.realized_usd for p in self.closed)
        wins = sum(1 for p in self.closed if p.realized_usd > 0)
        return {"open": len(self.positions),
                "closed": len(self.closed),
                "win_rate": round(wins / len(self.closed), 2) if self.closed else None,
                "realized_usd": round(realized, 2),
                "unrealized_usd": round(open_unreal, 2),
                "day_spent_sol": round(self.day_spent_sol, 3),
                "shadow": self.shadow.stats()}
