"""The "sure-shot moment" confluence reading (2026-07-14, user design).

User's market model: there are launches the whole of crypto-twitter treats
as a sure thing — the name is the running narrative, KOLs call it, the
Telegram signal channels light up, and whales start jumping. Each of those
alone is weak-to-useless (whale-fomo lane: +$1.13 over 61 closes; KOL
wallet ruler: 0/79), but the MOMENT is when several arrive together.

This is a recorded feature, NOT a gate: a plain count of distinct signal
families active right now, stamped on every shadow mark, entry audit row
and position at open. The ledger decides whether the count predicts
anything before any sizing or scoring trusts it (same doctrine as wave/
phase/whale features). Families, all from data the system already holds —
zero new API calls:

  whale — market-structure tape flow shows a whale-scale buy or positive
          net whale flow in the current window (marketstructure.py)
  wave  — the token's name matches a running winner narrative
          (MetaRadar meta_heat > 0)
  kol   — a fresh kol-call shadow mark on this mint (kolbook.py)
  tghot — the v2 Token Book currently lists the mint hot (TG ears: CTO/
          KOL-buy/paid-dex/whale-print re-promotions, HotFeed)
"""
from __future__ import annotations

import time

from .shadow_store import ACTIVE_EVIDENCE_ERA

FRESH_S = 30 * 60          # a family counts while its evidence is this young
WHALE_NET_MIN_SOL = 5.0    # net whale flow that counts without a single print


def families(tok, kol_mints: dict, hot_mints: dict,
             now: float | None = None) -> list[str]:
    """Distinct signal families active for this token right now.

    kol_mints: {mint: newest kol-call t0} (shadow RAM window)
    hot_mints: {mint: reason} (HotFeed.mints(); empty when the flag is off)
    """
    now = now or time.time()
    out = []
    if (tok.whale_buy or 0) > 0 or (tok.whale_net_sol or 0) >= WHALE_NET_MIN_SOL:
        out.append("whale")
    if (tok.meta_heat or 0) > 0:
        out.append("wave")
    t0 = kol_mints.get(tok.mint)
    if t0 is not None and now - t0 <= FRESH_S:
        out.append("kol")
    if tok.mint in hot_mints:
        out.append("tghot")
    return out


def kol_calls(shadow_marks: list, now: float | None = None) -> dict:
    """{mint: newest kol-call t0} from the shadow RAM window — the marks are
    already deduped per handle+mint by the kolbook."""
    now = now or time.time()
    out: dict = {}
    for m in shadow_marks:
        if (m.get("evidence_era") == ACTIVE_EVIDENCE_ERA
                and m.get("kind") == "kol-call"
                and now - m.get("t0", 0) <= FRESH_S):
            t0 = m["t0"]
            if t0 > out.get(m["mint"], 0):
                out[m["mint"]] = t0
    return out


def annotate(tokens: dict, shadow_marks: list, hot_mints: dict,
             now: float | None = None) -> int:
    """Stamp tok.confluence / tok.confl on every live token; returns how many
    tokens read >=2 families (the interesting moments, for the log line)."""
    now = now or time.time()
    kol = kol_calls(shadow_marks, now)
    hot = 0
    for tok in tokens.values():
        fams = families(tok, kol, hot_mints, now)
        from .field_provenance import write_fields
        write_fields(tok, {'confluence': len(fams), 'confl': '+'.join(fams)},
                     source='social', received_at=now, now=now)
        hot += len(fams) >= 2
    return hot
