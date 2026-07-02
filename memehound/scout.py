"""The scout: discover wallets trading the hot pairs, grade their recent
realized PnL from raw chain data, keep only provable winners.

No lists, no APIs, no trust — a wallet earns "smart" status by showing
profitable round-trips in its own transaction history.
"""
from __future__ import annotations

import asyncio
import json
import os
import statistics
import time

from .models import WalletEvent, WalletGrade
from .rpc import Rpc
from .tracker import wallet_history

TRACKED_FILE = "tracked.json"
GRADED_FILE = "graded.json"
GRADE_PARALLEL = 4


async def discover(rpc: Rpc, pair_addrs: list[str], per_pair: int = 12,
                   progress=None) -> list[str]:
    """Signers of recent successful txs on the given pairs, most active first."""
    seen: dict[str, int] = {}
    for pair in pair_addrs:
        sigs = await rpc.signatures(pair, limit=40)
        good = [r["signature"] for r in sigs if r.get("err") is None][:per_pair]
        if progress:
            progress(f"pair {pair[:8]}…: sampling {len(good)} txs")
        for sig in good:
            tx = await rpc.transaction(sig)
            try:
                keys = tx["transaction"]["message"]["accountKeys"]
            except (TypeError, KeyError):
                continue
            signer = next((k["pubkey"] for k in keys
                           if isinstance(k, dict) and k.get("signer")), None)
            if signer:
                seen[signer] = seen.get(signer, 0) + 1
    return [w for w, _ in sorted(seen.items(), key=lambda kv: -kv[1])]


def grade(events: list[WalletEvent], wallet: str) -> WalletGrade:
    """Reconstruct realized PnL in SOL from a wallet's swap events.

    A mint counts as a closed round-trip once ≥90% of the bought quantity is
    sold. Sells of tokens never bought (airdrops) are ignored.
    """
    per: dict[str, dict] = {}
    for ev in sorted(events, key=lambda e: e.ts):
        d = per.setdefault(ev.mint, {"bq": 0.0, "bs": 0.0, "sq": 0.0, "ss": 0.0,
                                     "t_buy": 0.0, "t_sell": 0.0})
        if ev.side == "BUY":
            d["bq"] += ev.token_amount
            d["bs"] += ev.sol_amount
            d["t_buy"] = d["t_buy"] or ev.ts
        elif d["bq"] > 0:
            d["sq"] += ev.token_amount
            d["ss"] += ev.sol_amount
            d["t_sell"] = d["t_sell"] or ev.ts

    g = WalletGrade(wallet=wallet, swaps_seen=len(events))
    holds: list[float] = []
    for d in per.values():
        if d["bq"] <= 0 or d["bs"] <= 0:
            continue
        # only MATCHED quantity counts: proceeds from tokens the wallet never
        # bought (airdrops, plain transfers) are excluded, or a wallet could
        # manufacture a perfect record by dumping transferred stacks — the
        # exact fake-track-record attack the scout exists to catch
        matched = min(d["sq"], d["bq"])
        frac = matched / d["bq"]
        cost = d["bs"] * frac
        proceeds = d["ss"] * (matched / d["sq"]) if d["sq"] > 0 else 0.0
        if frac >= 0.9:
            pnl = proceeds - cost
            g.closed_trades += 1
            g.wins += pnl > 0
            g.net_sol += pnl
            if cost > 0:
                g.best_multiple = max(g.best_multiple, proceeds / cost)
            if d["t_sell"] and d["t_buy"] and d["t_sell"] > d["t_buy"]:
                holds.append((d["t_sell"] - d["t_buy"]) / 60)
        elif frac <= 0.1:
            g.open_positions += 1
        else:
            g.net_sol += proceeds - cost    # partial exit: count the realized part
    g.net_sol = round(g.net_sol, 3)
    g.best_multiple = round(g.best_multiple, 2)
    g.median_hold_min = round(statistics.median(holds), 1) if holds else 0.0
    return g


def passes(g: WalletGrade, scfg) -> bool:
    return (g.closed_trades >= scfg.min_closed_trades
            and g.win_rate >= scfg.min_win_rate
            and g.net_sol >= scfg.min_net_sol)


def label_for(g: WalletGrade) -> str:
    tier = ("S" if g.net_sol >= 10 and g.win_rate >= 0.7 else
            "A" if g.net_sol >= 3 and g.win_rate >= 0.6 else "B")
    return (f"scout:{tier} {g.win_rate:.0%} wr, {g.net_sol:+.1f} SOL, "
            f"{g.closed_trades} trades")


class Store:
    """data/tracked.json — the earned list. data/graded.json — everyone we've
    ever graded, so known losers are never re-graded before the TTL."""

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, TRACKED_FILE)
        self.graded_path = os.path.join(data_dir, GRADED_FILE)
        self.wallets: dict[str, dict] = self._read(self.path)
        self.graded: dict[str, dict] = self._read(self.graded_path)

    @staticmethod
    def _read(path) -> dict:
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                pass
        return {}

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if len(self.graded) > 2000:            # keep the freshest verdicts
            self.graded = dict(sorted(self.graded.items(),
                                      key=lambda kv: kv[1].get("at", 0))[-2000:])
        for path, payload in ((self.path, self.wallets),
                              (self.graded_path, self.graded)):
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=1)
            os.replace(tmp, path)

    def graded_recently(self, wallet: str, ttl_h: float) -> bool:
        row = self.graded.get(wallet)
        return bool(row) and time.time() - row.get("at", 0) < ttl_h * 3600

    def record(self, g: WalletGrade, passed: bool):
        self.graded[g.wallet] = {"at": time.time(), "passed": passed,
                                 **g.as_dict()}

    def add(self, g: WalletGrade, max_wallets: int):
        self.wallets[g.wallet] = {**g.as_dict(), "label": label_for(g)}
        if len(self.wallets) > max_wallets:      # keep the best, drop the rest
            ranked = sorted(self.wallets.items(),
                            key=lambda kv: kv[1].get("net_sol", 0), reverse=True)
            self.wallets = dict(ranked[:max_wallets])
        self.save()


async def run_scout(cfg, rpc: Rpc, pair_addrs: list[str], store: Store,
                    progress=None) -> list[WalletGrade]:
    """Discover -> grade (parallel) -> persist. Known wallets inside the
    regrade TTL are skipped, so every run spends its budget on new blood."""
    scfg = cfg.scout
    say = progress or (lambda *_: None)
    say(f"discovering traders on {len(pair_addrs)} hot pairs…")
    cands = await discover(rpc, pair_addrs, scfg.traders_per_pair, progress)
    skipped = sum(1 for w in cands if w in store.wallets
                  or store.graded_recently(w, scfg.regrade_after_h))
    cands = [w for w in cands
             if w not in store.wallets
             and not store.graded_recently(w, scfg.regrade_after_h)
             ][: scfg.grade_per_run]
    say(f"grading {len(cands)} candidates in parallel "
        f"({skipped} already known)…")

    sem = asyncio.Semaphore(GRADE_PARALLEL)
    done = 0

    async def grade_one(w: str) -> WalletGrade:
        nonlocal done
        async with sem:
            events = await wallet_history(rpc, w, scfg.swaps_per_wallet,
                                          max_tx=scfg.swaps_per_wallet + 10)
        g = grade(events, w)
        ok = passes(g, scfg)
        store.record(g, ok)
        if ok:
            store.add(g, scfg.max_wallets)
        done += 1
        say(f"[{done}/{len(cands)}] {w[:6]}… {g.closed_trades} closed, "
            f"{g.win_rate:.0%} wr, {g.net_sol:+.2f} SOL "
            f"{'→ TRACKING 🧠' if ok else ''}")
        return g

    grades = list(await asyncio.gather(*(grade_one(w) for w in cands)))
    store.save()
    return grades
