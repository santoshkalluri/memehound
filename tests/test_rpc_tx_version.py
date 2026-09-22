"""Solana transaction version 1 (measured live 2026-09-21): every
getTransaction the daemon asked with ``maxSupportedTransactionVersion: 0``
came back as JSON-RPC error -32015 for a v1 transaction. The tracker read
that as a plain fetch miss, retried it twelve times over hours and released
it as irrecoverable — a client bug filed as chain truth.

Three claims here: (1) every getTransaction call site asks for version
>= 1 (one module constant); (2) a -32015 answer is a TYPED miss the Rpc
records per signature and says once per process, never a silent None;
(3) the balance-diff parser reads a real v1 swap (captured fixture).
"""
import asyncio
import json
import os

import pytest

import memehound.rpc as R
from memehound.http import HTTP
from memehound.rpc import Rpc, parse_swaps

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
V1_ERROR = {"code": -32015,
            "message": "Transaction version (1) is not supported by the "
                       "requesting client. Please try the request again "
                       "with the following configuration parameter: "
                       "\"maxSupportedTransactionVersion\": 1"}


def _capture(monkeypatch, answer):
    """Route HTTP.post_json to a recorder; ``answer(payload)`` builds the
    fake response for one request (a dict or a batch list)."""
    sent = []

    async def post_json(url, payload, **kw):
        sent.append(payload)
        return answer(payload)
    monkeypatch.setattr(HTTP, "post_json", post_json)
    return sent


def _ok(payload):
    if isinstance(payload, list):
        return [{"jsonrpc": "2.0", "id": p["id"], "result": {"slot": 1}}
                for p in payload]
    return {"jsonrpc": "2.0", "id": payload["id"], "result": {"slot": 1}}


def _v1_refused(payload):
    if isinstance(payload, list):
        return [{"jsonrpc": "2.0", "id": p["id"], "error": dict(V1_ERROR)}
                for p in payload]
    return {"jsonrpc": "2.0", "id": payload["id"], "error": dict(V1_ERROR)}


# ------------------------------------------------ 1. the request parameter

def test_module_constant_is_at_least_version_1():
    assert R.MAX_TX_VERSION >= 1


def test_transaction_asks_for_version_1_or_newer(monkeypatch):
    sent = _capture(monkeypatch, _ok)
    asyncio.run(Rpc("https://p", fallback_url=None).transaction("SIG"))
    assert len(sent) == 1 and sent[0]["method"] == "getTransaction"
    opts = sent[0]["params"][1]
    assert opts["maxSupportedTransactionVersion"] >= 1
    assert opts["maxSupportedTransactionVersion"] == R.MAX_TX_VERSION


def test_transactions_for_address_asks_for_version_1_or_newer(monkeypatch):
    sent = _capture(monkeypatch, _ok)
    asyncio.run(Rpc("https://p", fallback_url=None)
                .transactions_for_address("WALLET", limit=5))
    assert len(sent) == 1 and sent[0]["method"] == "getTransactionsForAddress"
    opts = sent[0]["params"][1]
    assert opts["maxSupportedTransactionVersion"] >= 1
    assert opts["maxSupportedTransactionVersion"] == R.MAX_TX_VERSION


def test_batch_transactions_ask_for_version_1_or_newer(monkeypatch):
    sent = _capture(monkeypatch, _ok)
    asyncio.run(Rpc("https://p", fallback_url=None)
                .transactions(["S1", "S2", "S3"], chunk_size=2))
    reqs = [r for batch in sent for r in (batch if isinstance(batch, list)
                                          else [batch])]
    assert len(reqs) == 3 and {r["method"] for r in reqs} == {"getTransaction"}
    for r in reqs:
        opts = r["params"][1]
        assert opts["maxSupportedTransactionVersion"] >= 1
        assert opts["maxSupportedTransactionVersion"] == R.MAX_TX_VERSION


# ------------------------------------------------ 2. the typed miss

def test_minus_32015_is_a_typed_miss_said_once(monkeypatch):
    """A -32015 answer is not a plain None: the Rpc remembers WHICH
    signature the provider refused (the tracker asks), counts it, and
    says one loud line per process — not one per signature."""
    _capture(monkeypatch, _v1_refused)
    said = []
    monkeypatch.setattr(R, "_UNSUPPORTED_SAID", False)
    rpc = Rpc("https://p", fallback_url=None, say=said.append)
    assert asyncio.run(rpc.transaction("S1")) is None
    assert rpc.unsupported_tx_version("S1") is True
    assert rpc.unsupported_tx_version("never-asked") is False
    assert rpc.unsupported_tx_version_total == 1
    assert len(said) == 1 and "-32015" in said[0] \
        and "maxSupportedTransactionVersion" in said[0]
    asyncio.run(rpc.transaction("S2"))
    assert rpc.unsupported_tx_version("S2") is True
    assert rpc.unsupported_tx_version_total == 2
    assert len(said) == 1                       # once per process


def test_minus_32015_in_a_batch_is_typed_too(monkeypatch):
    _capture(monkeypatch, _v1_refused)
    monkeypatch.setattr(R, "_UNSUPPORTED_SAID", True)   # quiet
    rpc = Rpc("https://p", fallback_url=None)
    out = asyncio.run(rpc.transactions(["S1", "S2"], chunk_size=5))
    assert out == [None, None]
    assert rpc.unsupported_tx_version("S1") and rpc.unsupported_tx_version("S2")


def test_minus_32015_never_benches_the_method(monkeypatch):
    """A refused version is not a quota: the method must not go
    circuit-open for 10 min the way a 429 does."""
    _capture(monkeypatch, _v1_refused)
    monkeypatch.setattr(R, "_UNSUPPORTED_SAID", True)
    rpc = Rpc("https://p", fallback_url=None)
    asyncio.run(rpc.transaction("S1"))
    assert not rpc.unavailable("getTransaction")


def test_error_dict_classifier():
    assert R.unsupported_tx_version_error({"error": dict(V1_ERROR)})
    assert not R.unsupported_tx_version_error({"error": {"code": -32429}})
    assert not R.unsupported_tx_version_error(None)
    assert not R.unsupported_tx_version_error({"meta": {}})


# ------------------------------------------------ 3. the parser on real v1

@pytest.mark.parametrize("name,wallet,mint", [
    ("tx_v1_flashx_2Pyw7h7a.json",
     "2Pyw7h7aUEqEjKEKyCr3BrVRQoCu8JyzFsKJX1r8TbvL",
     "2jjbtFBnsZNqgNR3N3LVbDtVCLKHK23w3MZzr4a5PooH"),
    ("tx_v1_9JTnnozz.json",
     "9JTnnozzjaaX7FnvTCTQqYPQmwA5ctfZcbfMKjoxEeo9",
     "2jjbtFBnsZNqgNR3N3LVbDtVCLKHK23w3MZzr4a5PooH"),
])
def test_parse_swaps_reads_a_real_v1_swap(name, wallet, mint):
    """Both fixtures are version-1 FLASHX trades the daemon released as
    irrecoverable on 2026-09-21. The wallet's token balance for the mint
    rises and its SOL falls: one BUY with a non-zero size."""
    with open(os.path.join(FIX, name), encoding="utf-8") as fh:
        tx = json.load(fh)["result"]
    assert tx["version"] == 1
    meta = tx["meta"]
    pre = sum(float(r["uiTokenAmount"]["uiAmount"] or 0)
              for r in meta["preTokenBalances"]
              if r["owner"] == wallet and r["mint"] == mint)
    post = sum(float(r["uiTokenAmount"]["uiAmount"] or 0)
               for r in meta["postTokenBalances"]
               if r["owner"] == wallet and r["mint"] == mint)
    assert post > pre > 0
    evs = parse_swaps(tx, wallet, 200.0)
    assert len(evs) == 1
    ev = evs[0]
    assert ev["side"] == "BUY" and ev["mint"] == mint
    assert abs(ev["token_amount"] - (post - pre)) < 1e-6
    assert ev["sol_amount"] > 1.0             # ~1.36 SOL on both
    assert ev["ts"] == float(tx["blockTime"])
