"""Market structure: size classes, per-token flow ledger, phase model.

Spec: docs/superpowers/specs/2026-07-08-market-structure-engine.md.
Phase 1 is RECORDING ONLY — flow and phase ride along in Token fields,
audit snapshots, and shadow-mark features; nothing gates or trades on
them until the ledger earns them weights.

The core reading: WHO is moving the money, not just how much volume
prints. Whale accumulation on quiet volume is the earliest honest entry
signal there is (the ANSEM pattern: nobody cared, whales loaded, THEN it
mooned); whale distribution into strength is profit-taking — a phase
change, never a reflex exit.
"""
from __future__ import annotations

# per-TRADE buckets by SOL money-leg (locked knobs; ledger evidence to move)
SHRIMP_MAX_SOL = 1.0
FISH_MAX_SOL = 5.0
DOLPHIN_MAX_SOL = 25.0

# phase knobs (locked)
LARGE_NET_SOL = 8.0        # whale+dolphin net that counts as accumulation
MIN_LARGE_BUYERS = 2       # distinct large buyers (cluster-deduped)
QUIET_CHG_H1_PCT = 25.0    # |1h move| below this = still quiet
IGNITE_VOL_ACCEL = 1.5     # vol_m5*12/vol_h1 at/above this = expanding
IGNITE_BREADTH = 12        # distinct buyers when the crowd arrives

PHASES = ("quiet-accum", "ignition", "markup", "distribution", "decline",
          "unknown")


def trade_class(sol: float) -> str:
    if sol >= DOLPHIN_MAX_SOL:
        return "whale"
    if sol >= FISH_MAX_SOL:
        return "dolphin"
    if sol >= SHRIMP_MAX_SOL:
        return "fish"
    return "shrimp"


def wallet_class(events) -> str:
    """Per-wallet class from its OWN history: median buy size. ≥5 buys or
    the class is honest 'unknown' — one lucky print isn't an identity."""
    buys = sorted(e.sol_amount for e in events
                  if getattr(e, "side", "") == "BUY" and e.sol_amount > 0)
    if len(buys) < 5:
        return "unknown"
    return trade_class(buys[len(buys) // 2])


def flow_metrics(trades: list[dict], solp: float = 0.0,
                 same_entity=None) -> dict:
    """Net SOL flow by size class over one token's tape window.

    trades: the analyze() schema ({wallet, side, usd, amt, ts}) — amt is
    the SOL leg on both transports. same_entity(a, b) -> bool lets the
    cluster book collapse one operator's N wallets into one whale;
    without it every wallet counts (fail-open: recording, not gating).
    """
    net = {"shrimp": 0.0, "fish": 0.0, "dolphin": 0.0, "whale": 0.0}
    buyers: set[str] = set()
    large_buyers: list[str] = []
    for t in trades or []:
        # SOL size from the USD print when possible: on the gecko
        # transport `amt` is the FROM-token amount — the token quantity on
        # sells, not the SOL leg (live bug 2026-07-08: -338M "SOL" whale
        # net). usd/solp is transport-independent.
        usd = float(t.get("usd") or 0.0)
        if usd > 0 and solp > 0:
            sol = usd / solp
        else:
            sol = float(t.get("amt") or 0.0)
        if sol <= 0:
            continue
        cls = trade_class(sol)
        side = t.get("side")
        if side == "buy":
            net[cls] += sol
            w = t.get("wallet")
            if w:
                buyers.add(w)
                if cls in ("dolphin", "whale") and w not in large_buyers:
                    large_buyers.append(w)
        elif side == "sell":
            net[cls] -= sol
    # cluster-dedup the large buyers: N wallets, one entity, one opinion
    distinct_large = len(large_buyers)
    if same_entity is not None and len(large_buyers) > 1:
        roots: list[str] = []
        for w in large_buyers:
            if not any(same_entity(w, r) for r in roots):
                roots.append(w)
        distinct_large = len(roots)
    return {
        "whale_net_sol": round(net["whale"], 2),
        "dolphin_net_sol": round(net["dolphin"], 2),
        "large_net_sol": round(net["whale"] + net["dolphin"], 2),
        "retail_net_sol": round(net["shrimp"] + net["fish"], 2),
        "large_buyers": distinct_large,
        "flow_breadth": len(buyers),
    }


def classify_phase(flow: dict | None, chg_h1: float, vol_m5: float,
                   vol_h1: float, min_trades_met: bool = True) -> str:
    """Volume-qualified phase from one token's flow + market fields.

    Same flow means opposite things depending on the volume behind it:
    large net-buying on quiet volume = loading; the same buying with
    volume expanding and breadth arriving = ignition; large net-selling
    INTO strength = distribution (profit-taking — a phase, not an alarm).
    """
    if not flow or not min_trades_met:
        return "unknown"
    accel = (vol_m5 * 12) / max(vol_h1, 1.0)
    large_net = flow["large_net_sol"]
    accumulating = (large_net >= LARGE_NET_SOL
                    and flow["large_buyers"] >= MIN_LARGE_BUYERS)
    if accumulating and abs(chg_h1) < QUIET_CHG_H1_PCT:
        if (accel >= IGNITE_VOL_ACCEL
                and flow["flow_breadth"] >= IGNITE_BREADTH):
            return "ignition"
        if accel < IGNITE_VOL_ACCEL:
            return "quiet-accum"
        return "markup" if chg_h1 >= 0 else "unknown"
    if chg_h1 >= QUIET_CHG_H1_PCT and large_net >= 0:
        return "markup"
    if chg_h1 >= 0 and large_net <= -LARGE_NET_SOL:
        return "distribution"
    if chg_h1 < 0 and large_net < 0:
        return "decline"
    return "unknown"
