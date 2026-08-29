"""CreateEvent/TradeEvent decoding straight from program logs — the data the
launch lane used to fetch 16k transactions a day for."""
import base64
import struct

from memehound.launch import (CREATE_EVENT_DISC, TRADE_EVENT_DISC,
                              decode_create_logs)

MINT = bytes(range(32))
CURVE = bytes(range(1, 33))
DEV = bytes(range(2, 34))
OTHER = bytes(range(3, 35))


def b58(raw):
    from solders.pubkey import Pubkey
    return str(Pubkey(raw))


def create_event(name="DOG", symbol="DOG", uri="u"):
    out = CREATE_EVENT_DISC
    for s in (name, symbol, uri):
        out += struct.pack("<I", len(s)) + s.encode()
    return out + MINT + CURVE + DEV + b"\x00" * 40      # tail ignored


def trade_event(sol_lamports, is_buy=True, user=DEV, mint=MINT):
    return (TRADE_EVENT_DISC + mint + struct.pack("<Q", sol_lamports)
            + struct.pack("<Q", 10**9) + bytes([1 if is_buy else 0])
            + user + b"\x00" * 24)


def logline(raw):
    return "Program data: " + base64.b64encode(raw).decode()


def test_decode_create_with_dev_buy():
    logs = ["Program log: Instruction: CreateV2",
            logline(create_event()),
            logline(trade_event(2_500_000_000))]
    ev = decode_create_logs(logs)
    assert ev and ev["mint"] == b58(MINT) and ev["creator"] == b58(DEV)
    assert ev["symbol"] == "DOG" and ev["curve"] == b58(CURVE)
    assert abs(ev["dev_buy_sol"] - 2.5) < 1e-9


def test_other_buyers_and_sells_dont_count_as_dev_buy():
    logs = [logline(create_event()),
            logline(trade_event(9_000_000_000, user=OTHER)),      # sniper
            logline(trade_event(1_000_000_000, is_buy=False))]    # dev sell?!
    ev = decode_create_logs(logs)
    assert ev and ev["dev_buy_sol"] == 0.0


def test_migration_mint_decodes_from_marker_and_token_balances():
    """Category 1D gap replay: a Migrate transaction names the graduating
    mint via the instruction marker plus the non-SOL token balance."""
    from memehound.launch import WSOL_MINT, decode_migration_mint

    mint = b58(MINT)
    tx = {"meta": {
        "logMessages": ["Program log: Instruction: Migrate",
                        "Program log: something else"],
        "postTokenBalances": [{"mint": WSOL_MINT}, {"mint": mint}],
    }}
    assert decode_migration_mint(tx) == mint
    # pre balances serve when post are missing
    pre_only = {"meta": {
        "logMessages": ["Program log: Instruction: Migrate"],
        "preTokenBalances": [{"mint": mint}],
    }}
    assert decode_migration_mint(pre_only) == mint


def test_non_migration_transactions_decode_to_none():
    from memehound.launch import WSOL_MINT, decode_migration_mint

    mint = b58(MINT)
    trade = {"meta": {
        "logMessages": ["Program log: Instruction: Buy"],
        "postTokenBalances": [{"mint": mint}],
    }}
    assert decode_migration_mint(trade) is None
    only_sol = {"meta": {
        "logMessages": ["Program log: Instruction: Migrate"],
        "postTokenBalances": [{"mint": WSOL_MINT}],
    }}
    assert decode_migration_mint(only_sol) is None
    assert decode_migration_mint(None) is None
    assert decode_migration_mint({"meta": {}}) is None


def test_garbage_logs_fall_through():
    assert decode_create_logs(["Program log: hi", "Program data: !!!"]) is None
    assert decode_create_logs([]) is None


def test_launch_tape_bundle_detection():
    from memehound.launch import Launch, launch_intel, intel_veto
    import time as _t
    l = Launch(mint="M", creator="DEV", curve="C", t0=_t.time())
    # 4 wallets land in the same half-second at creation, each keeping 5% of
    # supply -> 20% bundle-held: trench.bot "never happens by chance"
    for i in range(4):
        l.buyers[f"snipe{i}"] = {"tok": 50_000_000.0, "sol": 1.0, "t": 0.3}
    l.buyers["organic"] = {"tok": 1_000_000.0, "sol": 0.1, "t": 45.0}
    intel = launch_intel(l)
    assert intel["snipers"] == 4 and intel["bundle_wallets"] == 4
    assert abs(intel["sniper_held_pct"] - 20.0) < 0.1
    assert "bundled" in intel_veto(intel)
    # same wallets but they already dumped -> current-held ~0 -> no veto
    for i in range(4):
        l.buyers[f"snipe{i}"]["tok"] = 0.0
    assert intel_veto(launch_intel(l)) is None


def test_dev_sold_is_fatal():
    from memehound.launch import Launch, launch_intel, intel_veto
    import time as _t
    l = Launch(mint="M", creator="DEV", curve="C", t0=_t.time(), dev_sold=True)
    assert intel_veto(launch_intel(l)) == "dev sold"


def test_farmed_wallets_never_pass_or_tier(cfg):
    from memehound import scout
    from memehound.models import WalletGrade
    from memehound.traderdb import TraderDB
    bait = WalletGrade(wallet="W", closed_trades=8, wins=8, net_sol=5.0,
                       median_hold_min=0.4)
    assert scout.looks_farmed(bait)
    assert not scout.passes(bait, cfg.scout)      # perfect stats, still out
    honest = WalletGrade(wallet="W", closed_trades=8, wins=6, net_sol=5.0,
                         median_hold_min=45.0)
    assert scout.passes(honest, cfg.scout)
    db = TraderDB({"BAIT": {"closed_trades": 8, "wins": 8, "win_rate": 1.0,
                            "net_sol": 5.0, "median_hold_min": 0.4,
                            "passed": True}})
    assert db.tier("BAIT") is None
