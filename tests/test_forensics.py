"""Rug lineage: outcomes accrue, tainted lineages are untouchable."""
import asyncio

from memehound.forensics import CreatorBook, classify_outcome, funding_source


def test_outcome_classification():
    assert classify_outcome(20.0, 3.0, graduated=False) == "rugged"
    assert classify_outcome(20.0, 18.0, graduated=False) == "faded"   # holding
    assert classify_outcome(2.0, 0.1, graduated=False) == "faded"     # never went
    assert classify_outcome(50.0, 1.0, graduated=True) == "graduated"


def test_lineage_blocks_serial_ruggers(tmp_path):
    b = CreatorBook(str(tmp_path))
    assert b.blocked("fresh", None) is None            # no history, no block
    b.record("burner1", "rugged", funder="TREASURY")
    assert "rugged 1x" in b.blocked("burner1", None)   # one rug = done forever
    # the funder needs two rugs across DIFFERENT burners
    assert b.blocked("burner2", "TREASURY") is None
    b.record("burner3", "rugged", funder="TREASURY")
    assert "funder backed 2 rugs" in b.blocked("burner2", "TREASURY")
    # three quiet deaths also block the creator
    for _ in range(3):
        b.record("serial-fader", "faded", None)
    assert "3 dead launches" in b.blocked("serial-fader", None)


def test_book_survives_reload(tmp_path):
    b = CreatorBook(str(tmp_path))
    b.record("c1", "rugged", funder="f1")
    b.save()
    b2 = CreatorBook(str(tmp_path))
    assert b2.blocked("c1", None)
    assert b2.taint("x", "f1")["funder_rugged"] == 1


def test_funding_source_reads_oldest_credit():
    creator = "BURNER"
    fund_tx = {
        "transaction": {"message": {"accountKeys": [
            {"pubkey": "TREASURY", "signer": True},
            {"pubkey": creator, "signer": False}]}},
        "meta": {"err": None,
                 "preBalances": [5_000_000_000, 0],
                 "postBalances": [3_000_000_000, 2_000_000_000]},
    }

    class FakeRpc:
        async def signatures(self, addr, limit=200, before=None):
            return [{"signature": "newer"}, {"signature": "oldest"}]

        async def transaction(self, sig):
            assert sig == "oldest"
            return fund_tx

    got = asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(funding_source(FakeRpc(), creator))
    assert got == "TREASURY"


class RpcSpy:
    """Counts calls; serves a funding tx where FUNDER pays CREATOR."""
    def __init__(self):
        self.signatures_calls = 0
        self.transaction_calls = 0

    async def signatures(self, addr, limit=20, before=None):
        self.signatures_calls += 1
        return [{"signature": f"s{i}"} for i in range(3)]

    async def transaction(self, sig):
        self.transaction_calls += 1
        return {"transaction": {"message": {"accountKeys": [
                    {"pubkey": "FUNDER", "signer": True},
                    {"pubkey": "CREATOR", "signer": False}]}},
                "meta": {"preBalances": [10_000, 0],
                         "postBalances": [1_000, 9_000]}}


def test_funding_source_reuses_partial_page():
    rpc = RpcSpy()
    sigs = [{"signature": "old3"}, {"signature": "old2"},
            {"signature": "oldest"}]                      # < 25: complete
    out = asyncio.new_event_loop().run_until_complete(
        funding_source(rpc, "CREATOR", sigs=sigs))
    assert out == "FUNDER"
    assert rpc.signatures_calls == 0        # no 200-row re-fetch
    assert rpc.transaction_calls == 1


def test_funding_source_full_page_still_refetches():
    rpc = RpcSpy()
    full_page = [{"signature": f"s{i}"} for i in range(25)]   # maybe more
    out = asyncio.new_event_loop().run_until_complete(
        funding_source(rpc, "CREATOR", sigs=full_page))
    assert rpc.signatures_calls == 1        # history unproven -> deep page
    assert out == "FUNDER"
