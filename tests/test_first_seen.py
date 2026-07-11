"""First-seen price anchor: persisted first sighting, momentum dock at ≥10x."""
import asyncio
import json
import os
import time

from memehound import safety
from memehound.models import Token
from memehound.scanner import Scanner


def market_tok(mint="M", price=10.0):
    return Token(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                 vol_m5=5_000, vol_h1=10_000, buys_m5=20, sells_m5=5,
                 chg_m5=5.0, roundtrip_pct=98.0,
                 mint_renounced=True, freeze_renounced=True)


def anchor_path(cfg):
    return os.path.join(cfg.data_dir, "first_seen.json")


def test_first_seen_anchor_docks_momentum_at_10x(cfg):
    tok = market_tok()
    safety.score(tok, cfg)
    base = tok.momentum

    tok.first_seen_price = 1.0                  # $10 now = 10x first sighting
    safety.score(tok, cfg)
    assert tok.momentum == base - 8.0

    tok.first_seen_price = 1.02                 # 9.8x: under the bar, no dock
    safety.score(tok, cfg)
    assert tok.momentum == base


def test_first_seen_anchor_flag_disables_the_dock(cfg):
    cfg.as_dict()["score"]["first_seen_anchor"] = False
    tok = market_tok()
    safety.score(tok, cfg)
    base = tok.momentum
    tok.first_seen_price = 1.0
    safety.score(tok, cfg)
    assert tok.momentum == base


def test_anchor_persists_across_restart_and_never_reanchors(cfg):
    sc = Scanner(cfg, rpc=object())
    sc.note_first_seen(Token(mint="M", price_usd=1.0))
    sc._save_first_seen()

    with open(anchor_path(cfg), encoding="utf-8") as f:
        assert json.load(f) == {"M": 1.0}
    assert not os.path.exists(anchor_path(cfg) + ".tmp")   # tmp+rename, no crumbs

    # restart mid-run: the 12x print must NOT become the anchor (the whole
    # point is remembering that we saw this coin cheap)
    sc2 = Scanner(cfg, rpc=object())
    tok = Token(mint="M", price_usd=12.0)
    sc2.note_first_seen(tok)
    assert tok.first_seen_price == 1.0


def test_corrupt_anchor_file_starts_fresh(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(anchor_path(cfg), "w", encoding="utf-8") as f:
        f.write("{not json")
    sc = Scanner(cfg, rpc=object())
    assert sc.first_seen_price == {}


def test_scan_records_and_prunes_anchors_with_the_registry(cfg, monkeypatch):
    calls = {"n": 0}

    async def profiles():
        calls["n"] += 1
        return ["GOOD"] if calls["n"] == 1 else []

    async def boosts():
        return {}

    async def pools(_kind):
        return {}

    async def pump():
        return []

    async def pairs(mints):
        if "GOOD" not in mints:
            return {}
        created = int((time.time() - 300) * 1000)
        return {"GOOD": {"symbol": "GOOD", "price_usd": 2.0,
                         "liquidity_usd": 50_000.0, "vol_m5": 5_000.0,
                         "vol_h1": 10_000.0, "buys_m5": 20, "sells_m5": 5,
                         "chg_m5": 5.0, "pair_created_ms": created,
                         "pair_address": "PGOOD"}}

    async def enrich(_self, _tok):
        return None

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", boosts)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", pools)
    monkeypatch.setattr("memehound.scanner.S.pump_recent", pump)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    monkeypatch.setattr("memehound.safety.Enricher.enrich", enrich)

    scanner = Scanner(cfg, rpc=object())
    loop = asyncio.new_event_loop()
    loop.run_until_complete(scanner.scan())

    assert scanner.tokens["GOOD"].first_seen_price == 2.0
    with open(anchor_path(cfg), encoding="utf-8") as f:
        assert json.load(f)["GOOD"] == 2.0

    # token ages out of the registry -> its anchor prunes with it
    scanner.tokens["GOOD"].first_seen = time.time() - 25 * 3600
    loop.run_until_complete(scanner.scan())
    assert "GOOD" not in scanner.tokens
    assert "GOOD" not in scanner.first_seen_price
    with open(anchor_path(cfg), encoding="utf-8") as f:
        assert "GOOD" not in json.load(f)
