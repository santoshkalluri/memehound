"""The ghost trader: paper-on-paper A/B for the concentration thesis.

Mirrors every real (paper) entry at probe size, then runs the locked
conviction policy on the same live market: add into confirmed strength,
free-roll the basis at 2x, hold with a wide peak-trail, keep a forever
moonbag. It writes its own ledger and state; it never touches real
positions, budgets, or exits. After ~2 weeks the scoreboard against the
real ledger decides whether the policy earns flags (see
docs/superpowers/specs/2026-07-07-pnl-strategy-design.md).

Positions the real bot closes before confirmation are mirror-closed at the
same fill, so the A/B isolates exactly one variable: what happens to
runners. OFF unless `ghost: {enabled: true}`. Every entry point is
exception-guarded — the ghost can die, trading cannot.
"""
from __future__ import annotations

import json
import os
import time

CONFIRM1_X = 1.75      # first add: 2x probe size
CONFIRM2_X = 3.0       # second add: 3x probe size (max 2 adds — locked)
ADD_MIN_COND = 3       # monster conditions required for adds (strict bar)
COND_FRESH_S = 600     # a condition reading stays valid this long
FREEROLL_X = 2.0       # sell invested basis once (house money from here)
FREEROLL_THIN_X = 1.5  # thin pools free-roll earlier (locked knob #2)
THIN_LIQ_USD = 15_000
TRAIL_KEEP = 0.60      # exit run when price <= 60% of peak
MOONBAG = 0.12         # fraction of the run that never sells (locked #4)
DEAD_AFTER_S = 24 * 3600
SAVE_EVERY_S = 5.0


class Ghost:
    def __init__(self, cfg, data_dir: str, log=None):
        g = getattr(cfg, "ghost", None)
        self.enabled = bool(getattr(g, "enabled", False)) if g else False
        self.log = log or (lambda *_: None)
        self.state_path = os.path.join(data_dir, "ghost_state.json")
        self.ledger_path = os.path.join(data_dir, "ghost-ledger.jsonl")
        self.pos: dict[str, dict] = {}
        self.errors = 0
        self._last_save = 0.0
        if self.enabled:
            self._load()

    # ---------------------------------------------------------------- intake
    def on_open(self, mint: str, symbol: str, price: float, usd: float,
                entry_liq: float = 0.0, now: float | None = None):
        if not self.enabled or not price or not usd or mint in self.pos:
            return
        try:
            now = now or time.time()
            self.pos[mint] = {
                "mint": mint, "symbol": symbol, "e": price, "peak": price,
                "tokens": usd / price, "invested": usd, "probe": usd,
                "banked": 0.0, "adds": 0, "freerolled": False,
                "thin": bool(entry_liq and entry_liq < THIN_LIQ_USD),
                "state": "open", "opened": now, "last_px_t": now,
            }
            self._ledger({"t": now, "ev": "open", "mint": mint,
                          "symbol": symbol, "price": price, "usd": usd})
            self._save(now)
        except Exception:
            self.errors += 1

    def on_price(self, mint: str, price: float, now: float | None = None,
                 cond: int | None = None, veto: bool | None = None):
        """cond/veto are the monster-condition readings computed by the
        trader when token context exists; they stick for COND_FRESH_S so
        tick-path calls without context still see the last reading."""
        if not self.enabled or not price:
            return
        try:
            self._on_price(mint, price, now or time.time(), cond, veto)
        except Exception:
            self.errors += 1

    def _on_price(self, mint: str, price: float, now: float,
                  cond: int | None, veto: bool | None):
        p = self.pos.get(mint)
        if not p or p["state"] not in ("open", "moonbag"):
            return
        p["last_px_t"] = now
        p["peak"] = max(p["peak"], price)
        if cond is not None:
            p["cond"], p["cond_t"], p["veto"] = cond, now, bool(veto)
        if p["state"] == "moonbag":
            self._save(now)
            return
        x = price / p["e"]
        # adds into strength, never down (locked #3: max 2) — and only into
        # CONFIRMED strength: price bar AND fresh monster conditions, never
        # under a narrative veto (arming is a sizing event)
        armed = (p.get("cond", 0) >= ADD_MIN_COND
                 and now - p.get("cond_t", 0) < COND_FRESH_S
                 and not p.get("veto"))
        if armed and p["adds"] == 0 and x >= CONFIRM1_X:
            self._buy(p, 2 * p["probe"], price, now, "add-1")
        elif armed and p["adds"] == 1 and x >= CONFIRM2_X:
            self._buy(p, 3 * p["probe"], price, now, "add-2")
        # free-roll once: basis out, house money rides (thin pools earlier)
        bar = FREEROLL_THIN_X if p["thin"] else FREEROLL_X
        if not p["freerolled"] and x >= bar:
            sell = min(p["invested"] / price, p["tokens"])
            p["tokens"] -= sell
            p["banked"] += sell * price
            p["freerolled"] = True
            self._ledger({"t": now, "ev": "freeroll", "mint": mint,
                          "price": price, "usd": round(sell * price, 2)})
        # wide structural trail (price backstop half; condition-break exits
        # join when the monster score ships)
        if p["peak"] >= 2 * p["e"] and price <= TRAIL_KEEP * p["peak"]:
            run = p["tokens"] * (1 - MOONBAG)
            p["banked"] += run * price
            p["tokens"] -= run
            p["state"] = "moonbag"
            self._ledger({"t": now, "ev": "trail-close", "mint": mint,
                          "price": price, "usd": round(run * price, 2),
                          "pnl": round(p["banked"] - p["invested"], 2)})
        self._save(now)

    def on_prices(self, prices: dict, now: float | None = None):
        if not self.enabled:
            return
        now = now or time.time()
        for mint in list(self.pos):
            px = prices.get(mint)
            if px:
                self.on_price(mint, px, now)

    def on_real_close(self, mint: str, price: float | None,
                      now: float | None = None):
        """Real bot fully exited. Unconfirmed ghost positions mirror the
        close (isolates the runner variable); confirmed ones keep riding."""
        if not self.enabled:
            return
        try:
            p = self.pos.get(mint)
            if not p or p["state"] != "open":
                return
            if p["peak"] < CONFIRM1_X * p["e"]:
                now = now or time.time()
                px = price or 0.0
                p["banked"] += p["tokens"] * px
                p["tokens"] = 0.0
                p["state"] = "closed"
                self._ledger({"t": now, "ev": "mirror-close", "mint": mint,
                              "price": px,
                              "pnl": round(p["banked"] - p["invested"], 2)})
                self._save(now, force=True)
        except Exception:
            self.errors += 1

    def reap(self, now: float | None = None):
        """No route for a day = dead: book what remains at zero."""
        if not self.enabled:
            return
        try:
            now = now or time.time()
            for p in self.pos.values():
                if (p["state"] in ("open", "moonbag")
                        and now - p["last_px_t"] > DEAD_AFTER_S):
                    p["tokens"] = 0.0
                    p["state"] = "closed"
                    self._ledger({"t": now, "ev": "dead", "mint": p["mint"],
                                  "pnl": round(p["banked"] - p["invested"], 2)})
            self._save(now)
        except Exception:
            self.errors += 1

    # ---------------------------------------------------------------- reads
    def pending_mints(self) -> set[str]:
        if not self.enabled:
            return set()
        return {m for m, p in self.pos.items()
                if p["state"] in ("open", "moonbag")}

    def stats(self) -> dict:
        states = {}
        invested = banked = 0.0
        for p in self.pos.values():
            states[p["state"]] = states.get(p["state"], 0) + 1
            invested += p["invested"]
            banked += p["banked"]
        return {"enabled": self.enabled, "positions": len(self.pos),
                "states": states, "invested": round(invested, 2),
                "banked": round(banked, 2), "errors": self.errors}

    # ---------------------------------------------------------------- plumbing
    def _buy(self, p: dict, usd: float, price: float, now: float, ev: str):
        p["tokens"] += usd / price
        p["invested"] += usd
        p["adds"] += 1
        self._ledger({"t": now, "ev": ev, "mint": p["mint"], "price": price,
                      "usd": usd})

    def _ledger(self, row: dict):
        with open(self.ledger_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def _save(self, now: float, force: bool = False):
        if not force and now - self._last_save < SAVE_EVERY_S:
            return
        self._last_save = now
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"pos": self.pos}, fh)
        os.replace(tmp, self.state_path)

    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                self.pos = json.load(fh).get("pos") or {}
        except (OSError, ValueError):
            self.pos = {}
