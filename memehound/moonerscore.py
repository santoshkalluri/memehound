"""mooner_score — the composite mooner filter, record-only.

The flagship study (research/audit-2026-08-03/mooner-filter-study.md)
proved the composite separates: CORE score 0 -> 5.1% of coins reach 5x,
score 4 -> 36.5%, score 5 -> 50% (monotonic, 7-10x lift, n=9,708 mints).
Every actuator tested on it FAILED (sizing flat-to-inverted, buyback
-$612, wide trails -$697) — so nothing reads this stamp for decisions.
It exists so the pre-registered 2026-08-18 re-run can read OUR stamps as
ground truth once the FULL score's inputs (armed 08-04) have coverage.

Definitions mirror the study's stage_e assembly exactly:

  CORE (always-available class):
    confl2   — confluence families >= 2 lit right now
    qacc     — market-structure phase reads quiet-accum
    pile     — 1 <= large_buyers <= 6 (>=7 is the crowd anti-tell)
    band     — mcap < $100k (fallback: liq $8k-$60k when mcap unknown)
    xfirst   — an X/KOL call preceded every wallet signal (live proxy:
               the exp-5 x-first trigger fired for this mint)
  FULL adds (the 08-04 instrumentation):
    hold     — >=50% of tracked buyers still net-holding
    devexit  — dev fully out within 10 min of birth (study: 74-77% of
               10x'ers); dev observably HOLDING scores 0 + anti flag
    ag_fresh — first AG call <= 60 min ago (the +$301/-$267 lever)

  Anti flags (recorded, never scored): pile7 (crowd = top), dev_hold
  (7% of 10x'ers), x_heat (>=10 mentions/hr = the proven top-marker).

  Reserved slots (stamped beside this dict by trader._coin_stamps, not
  scored until a re-run earns them a weight): launch_taint, pro_buyers,
  whale_flow, lifecycle.

A None component means the ingredient is UNKNOWN for this coin right
now — it simply doesn't count toward `of` (unknown-never-fake). The
score is honest over available ingredients; `of` is the mask.
"""
from __future__ import annotations

CORE_KEYS = ("confl2", "qacc", "pile", "band", "xfirst")
FULL_KEYS = CORE_KEYS + ("hold", "devexit", "ag_fresh")

MCAP_BAND_MAX = 100_000.0        # study: <$100k = 97% of runner profit
LIQ_BAND = (8_000.0, 60_000.0)   # study fallback when mcap unreadable
PILE_MAX_OK = 6                  # 7+ = worst band (5.6% >=2x)
HOLD_SHARE_BAR = 0.5
AG_FRESH_MAX_MIN = 60.0          # the <=60min freshness lever


def compute(tok, *, hold_share: float | None = None, holders_n: int = 0,
            dev: dict | None = None, ag: dict | None = None,
            x_first_state: dict | None = None, x_first_wired: bool = False,
            x_heat: dict | None = None) -> dict:
    """Score one token from what is knowable RIGHT NOW. Fail-open by
    construction: any unreadable ingredient becomes None (uncounted)."""
    c: dict[str, int | None] = {}

    # confl2 / qacc / pile — live token fields, always present on an
    # examined token (confluence.annotate + marketstructure run per scan)
    c["confl2"] = 1 if (getattr(tok, "confluence", 0) or 0) >= 2 else 0
    phase = getattr(tok, "phase", "unknown") or "unknown"
    c["qacc"] = None if phase == "unknown" else (1 if phase == "quiet-accum"
                                                 else 0)
    lb = getattr(tok, "large_buyers", None)
    pile_anti = 0
    if lb is None:
        c["pile"] = None
    else:
        c["pile"] = 1 if 1 <= lb <= PILE_MAX_OK else 0
        pile_anti = 1 if lb > PILE_MAX_OK else 0

    # band — mcap first, liquidity fallback, unknown stays unknown
    fdv = getattr(tok, "fdv", 0.0) or 0.0
    liq = getattr(tok, "liquidity_usd", 0.0) or 0.0
    if fdv > 0:
        c["band"] = 1 if fdv < MCAP_BAND_MAX else 0
    elif liq > 0:
        c["band"] = 1 if LIQ_BAND[0] <= liq <= LIQ_BAND[1] else 0
    else:
        c["band"] = None

    # xfirst — exp-5's trigger is the live proxy for "X spoke before any
    # wallet": it only fires on that exact precedence. Unwired feed =
    # unknown, wired-but-silent = 0.
    if not x_first_wired:
        c["xfirst"] = None
    else:
        c["xfirst"] = 1 if (x_first_state or {}).get("x_first") else 0

    # hold — needs at least one tracked buyer to be a reading at all
    c["hold"] = ((1 if (hold_share or 0.0) >= HOLD_SHARE_BAR else 0)
                 if holders_n >= 1 else None)

    # devexit — the stamp pair; {} = unknown
    dev = dev or {}
    dev_hold_anti = 0
    if dev.get("exited_early") is True:
        c["devexit"] = 1
    elif dev.get("exited_early") is False:
        c["devexit"] = 0
    elif dev.get("still_holding"):
        c["devexit"] = 0
        dev_hold_anti = 1
    else:
        c["devexit"] = None

    # ag_fresh — called None = feed dark = unknown
    ag = ag or {}
    called = ag.get("called")
    if called is None:
        c["ag_fresh"] = None
    elif called and (ag.get("first_call_min_ago") or 1e9) <= AG_FRESH_MAX_MIN:
        c["ag_fresh"] = 1
    else:
        c["ag_fresh"] = 0

    xh_anti = 1 if (x_heat or {}).get("x_heat") else 0

    def _sum(keys):
        lit = comp = 0
        for k in keys:
            v = c[k]
            if v is not None:
                comp += 1
                lit += v
        return lit, comp

    core, core_of = _sum(CORE_KEYS)
    full, full_of = _sum(FULL_KEYS)
    return {"full": full, "of": full_of, "core": core, "core_of": core_of,
            "c": c,
            "anti": {"pile7": pile_anti, "dev_hold": dev_hold_anti,
                     "x_heat": xh_anti}}
