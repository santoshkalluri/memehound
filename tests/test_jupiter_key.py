"""Jupiter portal keys: keyed host + x-api-key header when set, keyless
lite tier untouched when not, two keys round-robin (the shard pattern)."""
import asyncio

import pytest

from memehound import sources as S


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(autouse=True)
def _reset_key():
    old = S.JUPITER_KEY, S.JUPITER_KEY_2, S._jup_key_n
    yield
    S.JUPITER_KEY, S.JUPITER_KEY_2, S._jup_key_n = old


def test_keyless_stays_on_the_lite_host():
    S.JUPITER_KEY = S.JUPITER_KEY_2 = ""
    assert S._jup("/price/v3?ids=X") == "https://lite-api.jup.ag/price/v3?ids=X"
    assert S._jup_kw() == {}


def test_key_switches_host_and_sends_the_documented_header():
    S.JUPITER_KEY, S.JUPITER_KEY_2 = "JUPKEY", ""
    assert S._jup("/swap/v1/quote?x=1") == "https://api.jup.ag/swap/v1/quote?x=1"
    assert S._jup_kw() == {"headers": {"x-api-key": "JUPKEY"}}
    # one key never rotates away
    assert S._jup_kw() == {"headers": {"x-api-key": "JUPKEY"}}


def test_two_keys_round_robin_call_by_call():
    S.JUPITER_KEY, S.JUPITER_KEY_2 = "K1", "K2"
    assert S._jup("/price/v3?ids=X") == "https://api.jup.ag/price/v3?ids=X"
    seen = [S._jup_kw()["headers"]["x-api-key"] for _ in range(4)]
    assert seen in (["K1", "K2", "K1", "K2"], ["K2", "K1", "K2", "K1"])


def test_second_slot_alone_still_rides_the_keyed_host():
    S.JUPITER_KEY, S.JUPITER_KEY_2 = "", "K2"
    assert S._jup("/price/v3?ids=X") == "https://api.jup.ag/price/v3?ids=X"
    assert S._jup_kw() == {"headers": {"x-api-key": "K2"}}


def test_jup_quote_passes_key_through(monkeypatch):
    seen = {}

    async def fake(url, **kw):
        seen["url"] = url
        seen["headers"] = kw.get("headers")
        return {"outAmount": "1"}
    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.JUPITER_KEY, S.JUPITER_KEY_2 = "JUPKEY", ""
    res = run(S.jup_quote(S.SOL_MINT, "MINT", 10 ** 9))
    assert res == {"outAmount": "1"}
    assert seen["url"].startswith("https://api.jup.ag/swap/v1/quote")
    assert seen["headers"] == {"x-api-key": "JUPKEY"}


def test_config_slot_exists_and_defaults_empty(cfg):
    assert cfg.jupiter_key == ""
    assert cfg.jupiter_key_2 == ""
    assert cfg.pumpportal.migrations is False       # new flags default OFF
    assert cfg.pumpportal.account_trades is False
    assert cfg.solanatracker.enabled is False
    assert cfg.fees.priority_estimate is False
    assert cfg.jito.tip_floor is False
