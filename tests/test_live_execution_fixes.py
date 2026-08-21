"""Go-live execution invariants and crash recovery regressions.

1. A failed LIVE sell never writes off tokens that remain in the wallet.
2. A LIVE partial fill on a full close keeps the remainder as a governed
   position instead of orphaning tokens in the wallet.
3. The ledger-append→save() crash window reconciles exactly-once on
   startup via the close-intent journal.

Paper behavior must stay bit-identical — asserted below.
"""
import asyncio
import json
import os
import shutil

from memehound.models import Token
from memehound.trader import Trader

MINT = "LIVEFIXMINT11111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def tok(mint=MINT, liq=80_000):
    return Token(mint=mint, symbol="LIVFX", price_usd=1.0,
                 liquidity_usd=liq, vol_m5=5_000, score=80, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


class FakeExec:
    """Stands in for LiveExecutor at close time only (tests set it AFTER
    the paper open, so buy() is never consulted)."""

    def __init__(self, result):
        self.result = result
        self.booked = []

    async def sell(self, pos, fraction):
        return self.result(pos, fraction)

    def mark_booked(self, operation_id):
        self.booked.append(operation_id)


def exact_sell_fill(pos, fraction, sol):
    scale = 10 ** pos.decimals
    pre_raw = int(round(pos.qty * scale))
    filled_raw = int(pre_raw * fraction)
    return {"qty": filled_raw / scale, "sol": sol, "src": "chain",
            "wallet_pre_token_raw": pre_raw,
            "wallet_post_token_raw": pre_raw - filled_raw,
            "operation_id": "test-sell-operation"}


def ledger_rows(cfg, kind=None):
    rows = []
    try:
        with open(os.path.join(cfg.data_dir, "ledger.jsonl"),
                  encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if kind is None or r.get("kind") == kind:
                    rows.append(r)
    except OSError:
        pass
    return rows


# ------------------------------------------------------------ paper unchanged

def test_paper_close_unchanged(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    qty0 = t.positions[MINT].qty
    entry = t.positions[MINT].entry_price
    assert run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    # position pops, realized = old formula, exactly as before
    assert MINT not in t.positions
    fill = 2.0 * (1 - t.cfg.copy.sim_haircut_pct / 100)
    assert abs(t.closed[-1].realized_usd - (fill - entry) * qty0) < 1e-9
    row = ledger_rows(cfg, "close")[-1]
    assert row["fraction"] == 1.0          # paper fraction passes through
    assert row["mode"] == "PAPER"
    assert row.get("close_id")             # additive metadata only
    # no graveyard in paper, intents resolved (open + done pair)
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           "token-graveyard.jsonl"))
    with open(os.path.join(cfg.data_dir, "close-intents.jsonl")) as f:
        marks = [json.loads(x) for x in f]
    assert any(m.get("done") for m in marks)


def test_paper_partial_close_fraction_exact(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    assert run(t.close(MINT, 2.0, "tp-quarter", 80.0, fraction=0.25))
    assert MINT in t.positions             # partial keeps the position
    assert ledger_rows(cfg, "close")[-1]["fraction"] == 0.25


# ------------------------------------------------ bug 2: partial-fill remainder

def test_live_partial_fill_keeps_remainder_governed(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    qty0 = t.positions[MINT].qty
    # chain filled only 60% of the requested full close
    t.executor = FakeExec(lambda pos, frac: (
        True, "sig", exact_sell_fill(pos, 0.6, 0.05)))
    assert run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    assert MINT in t.positions             # remainder lives, still governed
    assert abs(t.positions[MINT].qty - qty0 * 0.4) < qty0 * 1e-6
    row = ledger_rows(cfg, "close")[-1]
    assert abs(row["fraction"] - 0.6) < 0.001   # honest filled fraction
    partial = ledger_rows(cfg, "live_partial_fill")
    assert partial and partial[-1]["mint"] == MINT


def test_live_dust_remainder_still_closes(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    # 99.9% filled: remainder under the 0.5% dust floor closes as before
    t.executor = FakeExec(lambda pos, frac: (
        True, "sig", exact_sell_fill(pos, 0.999, 0.09)))
    assert run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    assert MINT not in t.positions


# ------------------------------------------ bug 1: failed LIVE sell retention

def test_force_live_sell_failure_retains_position_for_retry(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    t.executor = FakeExec(lambda pos, frac: (False, "no route", None))
    # not force: close refuses, position stays, nothing stranded-invisible
    assert not run(t.close(MINT, 0.5, "trailing-stop", 80.0))
    assert MINT in t.positions
    qty = t.positions[MINT].qty
    # force changes exit-policy authority, never chain truth: a failed sell
    # leaves the wallet tokens in the open book and records a retry state.
    t.positions[MINT].evidence["live_exit_blocked"]["retry_at"] = 0.0
    assert not run(t.close(MINT, 0.5, "dead-token", 80.0, force=True))
    assert MINT in t.positions and t.positions[MINT].qty == qty
    assert t.positions[MINT].evidence["live_exit_blocked"]["attempts"] == 2
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           "token-graveyard.jsonl"))


# ---------------------------------------------- bug 3: crash-window reconcile

def _simulate_crash_after_ledger_append(cfg, state_snapshot):
    """Roll state back to the pre-close snapshot and strip the done marker:
    exactly what disk looks like when the process dies between the ledger
    append and save()."""
    shutil.copyfile(state_snapshot,
                    os.path.join(cfg.data_dir, "trader_state.json"))
    ipath = os.path.join(cfg.data_dir, "close-intents.jsonl")
    with open(ipath) as f:
        keep = [x for x in f if '"done"' not in x]
    with open(ipath, "w") as f:
        f.writelines(keep)


def test_crash_window_reconciles_exactly_once(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    snap = os.path.join(cfg.data_dir, "pre-close-state.json")
    shutil.copyfile(os.path.join(cfg.data_dir, "trader_state.json"), snap)
    assert run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    pnl = ledger_rows(cfg, "close")[-1]["pnl_usd"]
    _simulate_crash_after_ledger_append(cfg, snap)

    t2 = Trader(cfg, cfg.data_dir)       # restart: reconciler runs in _load
    assert MINT not in t2.positions      # healed — not re-closable
    assert t2.closed and t2.closed[-1].mint == MINT
    assert abs(t2.closed[-1].realized_usd - pnl) < 0.01
    # exactly-once: still a single close row for the mint
    assert len([r for r in ledger_rows(cfg, "close")
                if r["mint"] == MINT]) == 1
    # intents compacted; a THIRD boot heals nothing and changes nothing
    t3 = Trader(cfg, cfg.data_dir)
    assert MINT not in t3.positions
    assert len([r for r in ledger_rows(cfg, "close")
                if r["mint"] == MINT]) == 1


def test_intent_without_ledger_row_is_dropped(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    # crash BEFORE the ledger append: intent exists, row does not
    with open(os.path.join(cfg.data_dir, "close-intents.jsonl"), "w") as f:
        f.write(json.dumps({"id": "phantom-1", "mint": MINT, "t": 1.0}) + "\n")
    t2 = Trader(cfg, cfg.data_dir)
    assert MINT in t2.positions          # close never booked → stays open
    with open(os.path.join(cfg.data_dir, "close-intents.jsonl")) as f:
        assert f.read() == ""            # stale intent compacted away


def test_crash_window_partial_close_reconciles(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    qty0 = t.positions[MINT].qty
    snap = os.path.join(cfg.data_dir, "pre-close-state.json")
    shutil.copyfile(os.path.join(cfg.data_dir, "trader_state.json"), snap)
    assert run(t.close(MINT, 2.0, "tp-quarter", 80.0, fraction=0.25))
    _simulate_crash_after_ledger_append(cfg, snap)

    t2 = Trader(cfg, cfg.data_dir)
    assert MINT in t2.positions          # partial close: position survives
    assert abs(t2.positions[MINT].qty - qty0 * 0.75) < qty0 * 1e-6
