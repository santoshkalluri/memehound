"""Dust-pair pricing (gary, 2026-07-29): a $73 dbc dust pool must never
shadow the real pool.

The live failure: gary's meteoradbc dust pool ($73 fdv, $0 reserve) was
first-seen via gecko new_pools and became the trusted pair; the real
pumpswap pool ran to $182k fdv, but every canonical-pair switch failed the
20x plausibility ratios — the dust pool's frozen birth print made the real
market look like the fantasy. 44 looks, every evidence sheet priced off
$73, a 30x invisible. Selection now prefers the deepest pool on the data
already fetched, re-evaluated on every refresh; the fantasy-parasite
guards stay intact.
"""
import asyncio

from memehound import sources as S
from memehound.models import Token
from memehound.scanner import Scanner, merge_pair_fields

DUST = {"symbol": "Gary", "name": "Gary", "price_usd": 0.0,
        "liquidity_usd": 0.0, "fdv": 73.76, "market_cap_usd": 0.0,
        "vol_m5": 0.0, "chg_m5": 0.0,
        "pair_address": "APC3tBgSP4o6dXtY1oYtXMXUoy2BEoT8Z3gs7tHf8Gt3",
        "dex": "gecko", "pair_created_ms": 1785309213000}
REAL = {"symbol": "Gary", "name": "Gary", "price_usd": 0.00018,
        "liquidity_usd": 7145.0, "fdv": 182000.0,
        "market_cap_usd": 182000.0, "vol_m5": 21000.0, "chg_m5": 40.0,
        "pair_address": "7xbGvd5V3pPihkXKqxAV7nqMSFTgZAx6FxeuBiKQ4DmL",
        "dex": "pumpswap", "pair_created_ms": 1785309238000}


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_dust_first_seen_flips_to_deep_pair_on_refresh():
    """(a) dust pair first-seen, real pair appears later -> canonical flips."""
    tok = Token(mint="GARY")
    assert merge_pair_fields(tok, dict(DUST), protect_downgrade=False)
    assert tok.pair_address == DUST["pair_address"]
    # next refresh offers the real pool: 7145x deeper than the incumbent —
    # the plausibility ratios must not let the dust print veto the market
    assert merge_pair_fields(tok, dict(REAL), protect_downgrade=True)
    assert tok.pair_address == REAL["pair_address"]
    assert tok.fdv == 182000.0 and tok.liquidity_usd == 7145.0


def test_parasite_clone_still_cannot_displace_deep_pair():
    """(b) the DR TRUMP guard holds: a pumped thin clone stays out."""
    tok = Token(mint="M", price_usd=0.0003, pair_address="REAL",
                liquidity_usd=52_000.0, fdv=15_600.0)
    # thin clone printing +112,055%: refused on depth alone
    assert not merge_pair_fields(tok, {"pair_address": "CLONE",
                                       "liquidity_usd": 139.0,
                                       "price_usd": 1.43,
                                       "chg_h24": 112055.0})
    # comparable-depth clone with a fantasy print: the ratio veto still
    # applies below the 50x deep-flip bar (observed clone was 7.6x deeper)
    assert not merge_pair_fields(tok, {"pair_address": "CLONE2",
                                       "liquidity_usd": 330_000.0,
                                       "price_usd": 1.5,
                                       "fdv": 1_500_685_786.0,
                                       "market_cap_usd": 1_500_685_786.0})
    assert tok.pair_address == "REAL" and tok.price_usd == 0.0003


def test_single_pair_mint_unchanged():
    """(c) same-pair refreshes land exactly as before, dust or deep."""
    tok = Token(mint="M")
    assert merge_pair_fields(tok, dict(DUST), protect_downgrade=False)
    update = dict(DUST, fdv=91.0)
    assert merge_pair_fields(tok, update, protect_downgrade=True)
    assert tok.fdv == 91.0
    assert tok.pair_address == DUST["pair_address"]


def test_gecko_page_prefers_deep_pool_over_dust(monkeypatch):
    """gecko new_pools listing both pools of one mint keeps the deep one,
    regardless of page order (last-write-wins was the dust trap's door)."""
    def row(addr, reserve, fdv, vol):
        return {"attributes": {"name": "Gary / SOL", "address": addr,
                               "base_token_price_usd": "0.0001",
                               "reserve_in_usd": reserve, "fdv_usd": fdv,
                               "volume_usd": {"h24": vol},
                               "pool_created_at": "2026-07-29T07:13:33Z"},
                "relationships": {"base_token": {"data": {"id": "solana_GARY"}}}}

    for order in ([row("REALPOOL", "7145", "182000", "193762"),
                   row("DUSTPOOL", "0", "73.76", "0.03")],
                  [row("DUSTPOOL", "0", "73.76", "0.03"),
                   row("REALPOOL", "7145", "182000", "193762")]):
        async def get_json(_url, _rows=order, **_kw):
            return {"data": _rows}
        monkeypatch.setattr(S.HTTP, "get_json", get_json)
        out = run(S.gecko_pools("new_pools"))
        assert out["GARY"]["pair_address"] == "REALPOOL"
        assert out["GARY"]["fdv"] == 182000.0


def test_dex_token_pairs_breaks_liquidity_absent_tie_on_volume(monkeypatch):
    """No pool reserve to compare (curve phase / dbc): volume decides."""
    async def get_json(_url, **_kw):
        return {"pairs": [
            {"chainId": "solana", "dexId": "meteoradbc",
             "baseToken": {"address": "GARY", "symbol": "Gary"},
             "pairAddress": "DUSTPOOL", "priceUsd": "0.00000007",
             "fdv": 73.76, "volume": {"h24": 0.03}},
            {"chainId": "solana", "dexId": "pumpswap",
             "baseToken": {"address": "GARY", "symbol": "Gary"},
             "pairAddress": "LIVEPOOL", "priceUsd": "0.00018",
             "fdv": 182000, "volume": {"h24": 193762}},
        ]}
    monkeypatch.setattr(S.HTTP, "get_json", get_json)
    out = run(S.dex_token_pairs(["GARY"]))
    assert out["GARY"]["pair_address"] == "LIVEPOOL"
    assert out["GARY"]["fdv"] == 182000.0


class _CaptureAudit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append((stage, action, fields))


def test_gary_regression_evidence_carries_real_pair(cfg, monkeypatch):
    """(d) recorded shapes end to end: scan 1 sees only the gecko dust pool,
    scan 2's DexScreener refresh offers the real pool — the evidence sheets
    must carry the real pair's numbers, not $73."""
    scans = {"n": 0}

    async def profiles():
        return []

    async def boosts():
        return {}

    async def pools(kind):
        return {"GARY": dict(DUST)} if kind == "new_pools" else {}

    async def pairs(mints):
        # DexScreener lags a fresh mint by a scan, then serves the deep pair
        if scans["n"] < 1 or "GARY" not in mints:
            return {}
        return {"GARY": dict(REAL)}

    async def enrich(_self, _tok):
        return None

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", boosts)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", pools)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    monkeypatch.setattr("memehound.safety.Enricher.enrich", enrich)

    audit = _CaptureAudit()
    scanner = Scanner(cfg, rpc=object(), audit=audit)
    loop = asyncio.new_event_loop()

    loop.run_until_complete(scanner.scan())          # dust-only sighting
    assert scanner.tokens["GARY"].pair_address == DUST["pair_address"]

    scans["n"] = 1
    audit.rows.clear()
    loop.run_until_complete(scanner.scan())          # real pool now visible
    tok = scanner.tokens["GARY"]
    assert tok.pair_address == REAL["pair_address"]
    assert tok.fdv == 182000.0 and tok.liquidity_usd == 7145.0

    sheets = [f["evidence"] for _s, _a, f in audit.rows
              if f.get("mint") == "GARY" and isinstance(f.get("evidence"), dict)]
    assert sheets, "scan 2 must audit the mint"
    for sheet in sheets:
        assert sheet["fdv"] == 182000.0
        assert sheet["pair_address"] == REAL["pair_address"]
