"""The balance-diff swap parser: the eyes of the whole system."""
import copy

from memehound.models import USDC_MINT
from memehound.rpc import parse_swaps

WALLET = "W" * 32


def tx_template():
    return {
        "meta": {"err": None, "fee": 5000,
                 "preBalances": [10_000_000_000],
                 "postBalances": [9_000_000_000],
                 "preTokenBalances": [],
                 "postTokenBalances": []},
        "transaction": {"message": {"accountKeys": [
            {"pubkey": WALLET, "signer": True}]}},
        "blockTime": 1_700_000_000,
    }


def bal(mint, amount, owner=WALLET):
    return {"owner": owner, "mint": mint, "accountIndex": 1,
            "uiTokenAmount": {"uiAmount": amount}}


def test_simple_buy():
    tx = tx_template()
    tx["meta"]["postTokenBalances"] = [bal("MEME", 1000.0)]
    tx["meta"]["preTokenBalances"] = [bal("MEME", 0.0)]
    evs = parse_swaps(tx, WALLET, 80.0)
    assert len(evs) == 1
    ev = evs[0]
    assert ev["side"] == "BUY" and ev["mint"] == "MEME"
    assert abs(ev["sol_amount"] - 0.999995) < 1e-6   # 1 SOL minus fee re-add


def test_simple_sell():
    tx = tx_template()
    tx["meta"]["postBalances"] = [11_000_000_000]
    tx["meta"]["preTokenBalances"] = [bal("MEME", 1000.0)]
    tx["meta"]["postTokenBalances"] = [bal("MEME", 0.0)]
    evs = parse_swaps(tx, WALLET, 80.0)
    assert len(evs) == 1 and evs[0]["side"] == "SELL"
    assert evs[0]["token_amount"] == 1000.0


def test_failed_tx_ignored():
    tx = tx_template()
    tx["meta"]["err"] = {"InstructionError": [0, "Custom"]}
    tx["meta"]["postTokenBalances"] = [bal("MEME", 1000.0)]
    assert parse_swaps(tx, WALLET, 80.0) == []


def test_plain_transfer_is_not_a_trade():
    """Token moves but no opposing money leg -> airdrop/transfer, no event."""
    tx = tx_template()
    tx["meta"]["postBalances"] = [10_000_000_000 - 5000]   # only the fee
    tx["meta"]["preTokenBalances"] = [bal("MEME", 0.0)]
    tx["meta"]["postTokenBalances"] = [bal("MEME", 999.0)]
    assert parse_swaps(tx, WALLET, 80.0) == []


def test_rotation_emits_both_legs():
    tx = tx_template()
    tx["meta"]["postBalances"] = [10_000_000_000 - 5000]
    tx["meta"]["preTokenBalances"] = [bal("AAA", 100.0), bal("BBB", 0.0)]
    tx["meta"]["postTokenBalances"] = [bal("AAA", 0.0), bal("BBB", 5000.0)]
    sides = {(e["side"], e["mint"]) for e in parse_swaps(tx, WALLET, 80.0)}
    assert ("SELL", "AAA") in sides and ("BUY", "BBB") in sides


def test_stable_quoted_swap_without_sol_price():
    """Cold start (no SOL price yet) must still classify USDC-quoted buys."""
    tx = tx_template()
    tx["meta"]["postBalances"] = [10_000_000_000 - 5000]
    tx["meta"]["preTokenBalances"] = [bal(USDC_MINT, 50.0), bal("CCC", 0.0)]
    tx["meta"]["postTokenBalances"] = [bal(USDC_MINT, 0.0), bal("CCC", 777.0)]
    evs = parse_swaps(tx, WALLET, None)
    assert any(e["side"] == "BUY" and e["mint"] == "CCC" for e in evs)


def test_other_owners_ignored():
    tx = tx_template()
    tx["meta"]["postTokenBalances"] = [bal("MEME", 1000.0, owner="X" * 32)]
    tx["meta"]["preTokenBalances"] = [bal("MEME", 0.0, owner="X" * 32)]
    assert parse_swaps(tx, WALLET, 80.0) == []


def test_wallet_not_in_keys():
    tx = copy.deepcopy(tx_template())
    assert parse_swaps(tx, "Y" * 32, 80.0) == []
