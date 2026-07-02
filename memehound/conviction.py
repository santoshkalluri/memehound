"""The Conviction Engine: graduated exits driven by a live position-health
score, replacing single-trigger binary exits.

The old model's flaw: "sell when the wallet we copied sells" makes one
wallet's behavior the whole verdict, while ten OTHER smart wallets dumping,
liquidity quietly draining, or the tape flipping bearish are all ignored
until a hard stop finally triggers at -35%.

Here every open position carries a conviction score (0-100) fused from five
independent signals, re-evaluated continuously:

    smart flow   (30)  net SOL flow of ALL tracked wallets in this mint,
                       any distinct seller hurts, the copied leader most
    tape         (25)  live buy pressure, scaled by how thick the tape is
    liquidity    (20)  pool depth vs. entry — the rug precursor
    thesis       (15)  token score now vs. entry — has the reason we bought died?
    structure    (10)  drawdown from the position's peak

Exits become graduated: trim 25% -> sell half -> full exit as conviction
degrades, each stage firing once (no rebuys on recovery). Hard overrides
(deep stop-loss, dead-token, liquidity-rug) still exit instantly — conviction
is judgment, overrides are reflexes.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

FLOW_WINDOW_S = 15 * 60
LEADER_SELL_PENALTY = 20.0
SELLER_PENALTY = 12.0

# graduated ladder: (threshold, action, fraction)
COLLAPSE_AT = 25.0
HALF_AT = 40.0
TRIM_AT = 55.0
LIQ_RUG_RATIO = 0.5      # pool lost half its depth since entry -> reflex exit


@dataclass
class Verdict:
    score: float
    action: str            # "hold" | "trim" | "half" | "exit" | "rug-exit"
    fraction: float        # how much to sell now
    why: str


class ConvictionEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        # mint -> deque[(ts, wallet, side, sol)] for tracked-wallet activity
        self.flows: dict[str, deque] = {}

    # ------------------------------------------------------------- intake

    def note_event(self, mint: str, wallet: str, side: str, sol: float,
                   ts: float | None = None):
        """Every tracked-wallet trade in a held mint feeds the flow record —
        not just the leader's."""
        q = self.flows.setdefault(mint, deque(maxlen=200))
        q.append((ts or time.time(), wallet, side, sol))

    def forget(self, mint: str):
        self.flows.pop(mint, None)

    # ------------------------------------------------------------- scoring

    def _smart_flow(self, mint: str, leader: str, now: float) -> tuple[float, str]:
        q = self.flows.get(mint)
        if not q:
            return 20.0, ""                     # no information = neutral
        cutoff = now - FLOW_WINDOW_S
        buys = sells = 0.0
        sellers: set[str] = set()
        leader_sold = False
        for ts, wallet, side, sol in q:
            if ts < cutoff:
                continue
            if side == "BUY":
                buys += sol
            else:
                sells += sol
                sellers.add(wallet)
                if wallet == leader:
                    leader_sold = True
        pts = 20.0
        net = buys - sells
        pts += max(-10.0, min(10.0, net * 10.0))          # ±1 SOL swings ±10
        pts -= SELLER_PENALTY * len(sellers)
        if leader_sold:
            pts -= LEADER_SELL_PENALTY
        note = ""
        if sellers:
            note = f"{len(sellers)} smart seller(s), net {net:+.2f} SOL"
            if leader_sold:
                note += ", incl. leader"
        return max(0.0, min(30.0, pts)), note

    @staticmethod
    def _tape(tok) -> tuple[float, str]:
        if tok is None:
            return 12.0, ""
        trades = tok.buys_m5 + tok.sells_m5
        ratio = tok.buy_ratio_m5
        pts = max(0.0, min(25.0, (ratio - 0.25) * 50.0))  # 25%->0, 75%->25
        if trades < 10:                                    # thin tape: dampen
            pts = 12.0 + (pts - 12.0) * trades / 10.0
        note = f"tape {ratio:.0%} buys" if trades >= 10 and ratio < 0.45 else ""
        return pts, note

    @staticmethod
    def _liquidity(tok, entry_liq: float) -> tuple[float, str, float]:
        if tok is None or not entry_liq or not tok.liquidity_usd:
            return 12.0, "", 1.0
        ratio = tok.liquidity_usd / entry_liq
        if ratio >= 1.0:
            pts = 20.0
        elif ratio >= 0.7:
            pts = 20.0 * (ratio - 0.45) / 0.55
        else:
            pts = max(0.0, 20.0 * (ratio - 0.5) / 0.5) * 0.5
        note = f"liquidity {(ratio - 1) * 100:+.0f}%" if ratio < 0.85 else ""
        return max(0.0, min(20.0, pts)), note, ratio

    @staticmethod
    def _thesis(tok, entry_score: float) -> tuple[float, str]:
        if tok is None or not entry_score:
            return 8.0, ""
        d = tok.score - entry_score
        pts = max(0.0, min(15.0, 15.0 + d / 2.0))          # -30 score -> 0
        note = f"score {d:+.0f} vs entry" if d <= -15 else ""
        return pts, note

    @staticmethod
    def _structure(price: float, peak: float) -> tuple[float, str]:
        if not price or not peak:
            return 5.0, ""
        dd = max(0.0, 1.0 - price / peak)
        pts = max(0.0, 10.0 * (1.0 - dd / 0.5))            # -50% from peak -> 0
        note = f"{dd:.0%} off peak" if dd >= 0.35 else ""
        return pts, note

    # ------------------------------------------------------------- verdict

    def evaluate(self, pos, tok, price: float,
                 now: float | None = None) -> Verdict:
        now = now or time.time()
        liq_pts, liq_note, liq_ratio = self._liquidity(tok, pos.entry_liq)
        if pos.entry_liq and liq_ratio < LIQ_RUG_RATIO:
            return Verdict(0.0, "rug-exit", 1.0,
                           f"liquidity {(liq_ratio - 1) * 100:+.0f}% since entry")

        smart_pts, smart_note = self._smart_flow(pos.mint, pos.leader, now)
        tape_pts, tape_note = self._tape(tok)
        thesis_pts, thesis_note = self._thesis(tok, pos.entry_score)
        struct_pts, struct_note = self._structure(price, pos.peak_price)
        score = round(smart_pts + tape_pts + liq_pts + thesis_pts + struct_pts, 1)
        why = "; ".join(n for n in (smart_note, tape_note, liq_note,
                                    thesis_note, struct_note) if n) or "healthy"

        if score < COLLAPSE_AT:
            return Verdict(score, "exit", 1.0, why)
        if score < HALF_AT and not pos.conv_half:
            return Verdict(score, "half", 0.5, why)
        if score < TRIM_AT and not pos.conv_trim:
            return Verdict(score, "trim", 0.25, why)
        return Verdict(score, "hold", 0.0, why)
