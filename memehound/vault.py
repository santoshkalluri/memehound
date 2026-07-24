"""Diamond-bag vault: the ghost's lottery-ticket book (ghost.diamond_bag).

The complaint this answers (user, 2026-07-11): the bot always sells
EVERYTHING — no position ever diamond-hands, so a coin that runs 2M→100M
mcap AFTER our exit earns us nothing. When the ghost ladder's trailing stop
fires the FINAL close on a winner, 80% sells as before and the other 20%
(user-chosen fraction) moves here. A bag has no position slot, no trail,
no stop-loss, no max-hold, no conviction — its cost is banked profit
forgone, never new money.

Only two doors out of the vault:
  * rug reflex — the position warden extends its cycle to sweep vault mints
    (positionwarden.py, same key, same severe lines) and books a bag whose
    authorities / T22 extensions / top10 deteriorate;
  * catastrophic floor — a bag whose price holds below vault.floor_frac of
    its vaulting price for vault.floor_hours straight is dead: book it at
    market. Price stands in for mcap here: supply is fixed once the mint
    authority is renounced (an entry gate), so price ratio == mcap ratio.
    0.25 / 48h are placeholders — the pending mcap study will tune the knobs.

Market insight behind the design (user, 2026-07-11): pool drains and
authority games rarely happen above $500k mcap, so bags — high-mcap winners
by definition — mostly just ride.

Persisted to data/ghost_vault.json (atomic tmp+rename), separate from
ghost_state.json: bags outlive their ghost position and survive restarts.
Valuation is best-effort: bags re-price on the ghost's existing sweep when
a quote comes back; the last print persists for mark-to-market reporting
(v2/autopsy.py, Ghost.stats). Every entry point is exception-guarded by the
caller (ghost.py) — the vault can die, trading cannot.
"""
from __future__ import annotations

import json
import os
import time

SAVE_EVERY_S = 5.0           # same throttle as the ghost's state file


class GhostVault:
    def __init__(self, cfg, data_dir: str, ledger, log=None):
        v = getattr(cfg, "vault", None)
        self.floor_frac = float(getattr(v, "floor_frac", 0.25)) if v else 0.25
        self.floor_hours = float(getattr(v, "floor_hours", 48)) if v else 48.0
        self.path = os.path.join(data_dir, "ghost_vault.json")
        self._ledger = ledger            # ghost's jsonl writer: one trail
        self.log = log or (lambda *_: None)
        self.bags: dict[str, dict] = {}
        self._last_save = 0.0
        self._load()

    # ---------------------------------------------------------------- intake
    def add_bag(self, mint: str, symbol: str, qty: float, price: float,
                entry_price: float, peak: float, mcap: float,
                now: float | None = None):
        """20% of a winner's final trail close arrives here. cost_usd is 0
        by design — the tokens are banked profit the ghost chose not to
        take; forgone_usd records what selling would have banked."""
        now = now or time.time()
        add_usd = qty * price          # this vaulting's value (pre-merge)
        forgone = add_usd
        prev = self.bags.get(mint)
        if prev is not None:
            if prev["state"] == "held":
                # same mint won twice (real re-entry): merge; the fresh
                # print is above any floor by construction, so the floor
                # reference resets to the newest vaulting
                qty += prev["qty"]
                forgone += prev["forgone_usd"]
            else:
                # dead/rugged history archives out of the live slot, like
                # the ghost's own re-entry records
                self.bags[f"{mint}#{int(prev['vaulted_at'])}"] = \
                    self.bags.pop(mint)
        self.bags[mint] = {
            "mint": mint, "symbol": symbol, "qty": qty,
            "cost_usd": 0.0,                       # banked profit, not money
            "forgone_usd": round(forgone, 2),
            "entry_price": entry_price, "vault_price": price,
            "peak": max(peak, price), "mcap_at_vault": mcap or 0.0,
            "vaulted_at": now, "last_px": price, "last_px_t": now,
            "below_since": None, "state": "held", "realized_usd": 0.0,
        }
        self._ledger({"t": now, "ev": "vault-bag", "mint": mint,
                      "symbol": symbol, "price": price,
                      "usd": round(add_usd, 2), "mcap": round(mcap or 0.0)})
        self._save(now, force=True)                # a bag must survive a crash

    # ---------------------------------------------------------------- marks
    def on_price(self, mint: str, price: float, now: float | None = None):
        """Best-effort re-price from the ghost's sweep + floor tracking."""
        b = self.bags.get(mint)
        if not b or b["state"] != "held" or not price:
            return
        now = now or time.time()
        b["last_px"], b["last_px_t"] = price, now
        b["peak"] = max(b["peak"], price)
        if price < self.floor_frac * b["vault_price"]:
            if b["below_since"] is None:
                b["below_since"] = now
        else:
            b["below_since"] = None
        self._floor_check(b, now)
        self._save(now)

    def sweep(self, now: float | None = None):
        """Clock-only pass: a bag already under the floor must book after
        floor_hours even if its route died and no new print ever comes —
        a two-day quote blackout below the floor IS the catastrophe."""
        now = now or time.time()
        for b in self.bags.values():
            if b["state"] == "held":
                self._floor_check(b, now)
        self._save(now)

    def _floor_check(self, b: dict, now: float):
        if (b["below_since"] is not None
                and now - b["below_since"] >= self.floor_hours * 3600):
            self._book(b, b["last_px"] or 0.0, "dead", "vault-floor-dead",
                       now)

    # ---------------------------------------------------------------- exits
    def rug_close(self, mint: str, reason: str, now: float | None = None):
        """Warden rug reflex: authorities/T22/top10 deteriorated while the
        bag rode. Book at the last swept price — the reflex fires on the
        on-chain tell, which precedes the drain, so last_px is the honest
        paper fill; px_age_s rides the ledger so a stale mark can be
        discounted when the vault gets graded."""
        b = self.bags.get(mint)
        if not b or b["state"] != "held":
            return
        now = now or time.time()
        self._book(b, b["last_px"] or 0.0, "rugged", "vault-rug", now,
                   reason=reason,
                   px_age_s=round(now - (b["last_px_t"] or now)))

    def _book(self, b: dict, price: float, state: str, ev: str, now: float,
              **extra):
        b["realized_usd"] = round(b["qty"] * price, 2)
        b["state"] = state
        b["closed_at"] = now
        # terminal for the bag: final=True marks the one row per bag
        # lifetime that consumers may sum without double-counting
        # (see ghost.py header)
        self._ledger({"t": now, "ev": ev, "mint": b["mint"],
                      "symbol": b["symbol"], "price": price,
                      "usd": b["realized_usd"], "peak": b["peak"],
                      "final": True,
                      "forgone_usd": b["forgone_usd"], **extra})
        self._save(now, force=True)

    # ---------------------------------------------------------------- reads
    def held_mints(self) -> set[str]:
        return {m for m, b in self.bags.items() if b["state"] == "held"}

    def stats(self) -> dict:
        """Vault mark-to-market for the morning report: count, cost (banked
        profit forgone), current value, best bag — the lottery tickets."""
        held = [b for b in self.bags.values() if b["state"] == "held"]
        gone = [b for b in self.bags.values() if b["state"] != "held"]
        value = sum(b["qty"] * (b["last_px"] or 0) for b in held)
        best = max(held, key=lambda b: b["qty"] * (b["last_px"] or 0),
                   default=None)
        return {"held": len(held), "dead": len(gone),
                "forgone_usd": round(sum(b["forgone_usd"] for b in held), 2),
                "value_usd": round(value, 2),
                "best": ({"symbol": best["symbol"], "mint": best["mint"],
                          "value_usd": round(best["qty"]
                                             * (best["last_px"] or 0), 2)}
                         if best else None),
                "realized_usd": round(sum(b["realized_usd"] for b in gone),
                                      2)}

    # ---------------------------------------------------------------- state
    def _save(self, now: float, force: bool = False):
        if not force and now - self._last_save < SAVE_EVERY_S:
            return
        self._last_save = now
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"bags": self.bags}, fh)
        os.replace(tmp, self.path)

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                self.bags = json.load(fh).get("bags") or {}
        except (OSError, ValueError):
            self.bags = {}
