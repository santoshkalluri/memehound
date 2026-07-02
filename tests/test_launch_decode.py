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


def test_garbage_logs_fall_through():
    assert decode_create_logs(["Program log: hi", "Program data: !!!"]) is None
    assert decode_create_logs([]) is None
