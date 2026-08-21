"""A capped key ("max usage reached") fails over to the public node, and
getMultipleAccounts respects the 100-key protocol chunk limit."""
import asyncio

from memehound.rpc import PUBLIC_RPC, Rpc


class FakeHTTP:
    def __init__(self, answers):
        self.answers = answers          # url-substring -> response dict
        self.calls = []                 # (url, method, n_keys_or_None)

    async def post_json(self, url, payload):
        if isinstance(payload, list):
            method = payload[0]["method"] if payload else None
            self.calls.append((url, method, len(payload)))
        else:
            keys = payload["params"][0] if payload["params"] else None
            self.calls.append((url, payload["method"],
                               len(keys) if isinstance(keys, list) else None))
        for frag, ans in self.answers.items():
            if frag in url:
                return ans(payload) if callable(ans) else ans
        return None


CAPPED = {"jsonrpc": "2.0",
          "error": {"code": -32429, "message": "max usage reached"}}


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_capped_key_fails_over_and_sticks(monkeypatch):
    rpc = Rpc("https://helius.example/?api-key=k")
    fake = FakeHTTP({"helius": CAPPED,
                     "mainnet-beta": {"jsonrpc": "2.0", "result": 7}})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)
    assert run(rpc.call("getSlot", [])) == 7
    assert [u for u, _, _ in fake.calls] == [
        "https://helius.example/?api-key=k", PUBLIC_RPC]
    # failover is sticky: the next call skips the dead primary entirely
    assert run(rpc.call("getSlot", [])) == 7
    assert fake.calls[-1][0] == PUBLIC_RPC


def test_public_url_gets_no_fallback_loop(monkeypatch):
    rpc = Rpc(PUBLIC_RPC)
    assert rpc.fallback_url is None
    fake = FakeHTTP({"mainnet-beta": CAPPED})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)
    assert run(rpc.call("getSlot", [])) is None


def test_get_accounts_chunks_at_100(monkeypatch):
    rpc = Rpc("https://helius.example/?api-key=k")
    fake = FakeHTTP({"helius": lambda p: {
        "jsonrpc": "2.0", "result": {"value": [None] * len(p["params"][0])}}})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)
    out = run(rpc.get_accounts_b64([f"k{i}" for i in range(250)]))
    assert len(out) == 250
    assert [n for _, _, n in fake.calls] == [100, 100, 50]


def test_block_height_reads_integer_rpc_result(monkeypatch):
    rpc = Rpc("https://helius.example/?api-key=k")
    fake = FakeHTTP({"helius": {"jsonrpc": "2.0", "result": 12345}})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)

    assert run(rpc.block_height()) == 12345
    assert fake.calls == [("https://helius.example/?api-key=k",
                           "getBlockHeight", None)]


def test_transactions_batch_into_one_http_post(monkeypatch):
    rpc = Rpc("https://helius.example/?api-key=k")

    def answer(payload):
        return [{"jsonrpc": "2.0", "id": p["id"],
                 "result": {"sig": p["params"][0]}} for p in payload]

    fake = FakeHTTP({"helius": answer})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)

    out = run(rpc.transactions(["s1", "s2", "s3"]))

    assert [r["sig"] for r in out] == ["s1", "s2", "s3"]
    assert fake.calls == [("https://helius.example/?api-key=k",
                           "getTransaction", 3)]


def test_transactions_can_use_small_batch_size(monkeypatch):
    rpc = Rpc("https://alchemy.example/v2/k")

    def answer(payload):
        return [{"jsonrpc": "2.0", "id": p["id"],
                 "result": {"sig": p["params"][0]}} for p in payload]

    fake = FakeHTTP({"alchemy": answer})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)

    out = run(rpc.transactions(["s1", "s2", "s3"], chunk_size=2))

    assert [r["sig"] for r in out] == ["s1", "s2", "s3"]
    assert [n for _, _, n in fake.calls] == [2, 1]


def test_transactions_split_oversized_batch_before_singles(monkeypatch):
    rpc = Rpc("https://alchemy.example/v2/k")

    def answer(payload):
        if isinstance(payload, list) and len(payload) > 1:
            return None
        if isinstance(payload, list):
            return [{"jsonrpc": "2.0", "id": payload[0]["id"],
                     "result": {"sig": payload[0]["params"][0]}}]
        return {"jsonrpc": "2.0", "id": payload["id"],
                "result": {"sig": payload["params"][0]}}

    fake = FakeHTTP({"alchemy": answer})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)

    out = run(rpc.transactions(["s1", "s2", "s3"], chunk_size=3))

    assert [r["sig"] for r in out] == ["s1", "s2", "s3"]
    assert [n for _, _, n in fake.calls] == [3, 1, 1, 1]


def test_batch_invalid_request_degrades_to_single_calls(monkeypatch):
    rpc = Rpc("https://helius.example/?api-key=k")

    def answer(payload):
        if isinstance(payload, list):
            return {"jsonrpc": "2.0",
                    "error": {"code": -32600, "message": "Invalid Request"}}
        return {"jsonrpc": "2.0", "id": payload["id"],
                "result": {"sig": payload["params"][0]}}

    fake = FakeHTTP({"helius": answer})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)

    out = run(rpc.transactions(["s1", "s2"]))

    assert [r["sig"] for r in out] == ["s1", "s2"]
    assert [n for _, _, n in fake.calls] == [2, None, None]


def test_custom_fallback_then_public_floor(monkeypatch):
    """key1 capped -> key2; key2 capped too -> public node is the floor."""
    rpc = Rpc("https://helius.example/?api-key=k1",
              fallback_url="https://helius.example/?api-key=k2")
    fake = FakeHTTP({"api-key=k1": CAPPED, "api-key=k2": CAPPED,
                     "mainnet-beta": {"jsonrpc": "2.0", "result": 5}})
    monkeypatch.setattr("memehound.rpc.HTTP", fake)
    run(rpc.call("getSlot", []))              # walks k1 -> k2 (both capped)
    assert run(rpc.call("getSlot", [])) == 5  # now floored on public
    assert rpc.fallback_url == PUBLIC_RPC


def test_ladder_advances_through_extra_rungs_before_public():
    from memehound.rpc import PUBLIC_RPC, Rpc

    rpc = Rpc("https://primary/v2/k", fallback_url="https://fb/v2/k",
              extra_fallbacks=["https://alchemy/v2/k", ""])
    assert rpc._next_rung() == "https://alchemy/v2/k"   # rung below fb
    rpc.fallback_url = "https://alchemy/v2/k"
    assert rpc._next_rung() == PUBLIC_RPC               # then the floor


def test_failover_ladder_restores_on_utc_day_change():
    # demotion is probation, not exile: a rung popped on "max usage" must
    # come back when the provider's day resets (UTC day change proxy)
    r = Rpc("https://primary", fallback_url="https://fb",
            extra_fallbacks=["https://rung2"])
    r._ladder_day = 1                       # pretend yesterday
    r.fallback_url = r._next_rung()         # demoted: fb -> rung2
    assert r.fallback_url == "https://rung2" and r._ladder == []
    r._maybe_restore_ladder()               # new day: probation
    assert r.fallback_url == "https://fb"
    assert r._ladder == ["https://rung2"]
