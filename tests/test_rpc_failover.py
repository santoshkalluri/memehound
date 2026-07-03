"""A capped key ("max usage reached") fails over to the public node, and
getMultipleAccounts respects the 100-key protocol chunk limit."""
import asyncio

from memehound.rpc import PUBLIC_RPC, Rpc


class FakeHTTP:
    def __init__(self, answers):
        self.answers = answers          # url-substring -> response dict
        self.calls = []                 # (url, method, n_keys_or_None)

    async def post_json(self, url, payload):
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
