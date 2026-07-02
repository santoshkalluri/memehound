"""Token-2022 extension traps: the honeypots an instant probe can't see."""
from memehound import safety
from memehound.models import Token
from memehound.rpc import TOKEN_2022, parse_mint_account


def acct(owner="TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
         extensions=None, mint_auth=None, freeze_auth=None):
    info = {"decimals": 6, "supply": "1000000000000",
            "mintAuthority": mint_auth, "freezeAuthority": freeze_auth}
    if extensions is not None:
        info["extensions"] = extensions
    return {"value": {"owner": owner, "data": {"parsed": {"info": info}}}}


def test_plain_spl_mint_no_traps():
    m = parse_mint_account(acct())
    assert m["mint_renounced"] and m["freeze_renounced"]
    assert not m["token2022"] and m["t22_traps"] == [] and m["xfer_fee_bps"] == 0


def test_t22_traps_detected():
    m = parse_mint_account(acct(owner=TOKEN_2022, extensions=[
        {"extension": "permanentDelegate", "state": {"delegate": "EVIL"}},
        {"extension": "transferHook", "state": {"programId": "HOOK"}},
        {"extension": "defaultAccountState", "state": {"accountState": "frozen"}},
        {"extension": "transferFeeConfig",
         "state": {"newerTransferFee": {"transferFeeBasisPoints": 500}}},
        {"extension": "metadataPointer", "state": {}},   # benign, ignored
    ]))
    assert m["token2022"]
    assert set(m["t22_traps"]) == {"t22:permanent-delegate", "t22:transfer-hook",
                                   "t22:frozen-by-default"}
    assert m["xfer_fee_bps"] == 500


def test_malformed_account_none():
    assert parse_mint_account(None) is None
    assert parse_mint_account({"value": None}) is None


def _clean_token(**kw):
    return Token(mint="M", symbol="X", liquidity_usd=120_000, vol_m5=6000,
                 vol_h1=9000, buys_m5=30, sells_m5=10, chg_m5=10.0,
                 mint_renounced=True, freeze_renounced=True, rug_score=0.0,
                 roundtrip_pct=97.0, top10_pct=10.0,
                 sources={"a", "b", "c"}, **kw)


def test_trap_is_hard_veto_even_when_everything_else_perfect(cfg):
    tok = _clean_token(t22_traps=["t22:permanent-delegate"])
    safety.score(tok, cfg)
    assert tok.verdict == "🔴"          # probe passes today, seized tomorrow
    clean = _clean_token()
    safety.score(clean, cfg)
    assert clean.verdict == "🟢"


def test_transfer_tax_penalizes_safety_never_negative(cfg):
    taxed = _clean_token(xfer_fee_bps=500)   # 5% tax
    safety.score(taxed, cfg)
    clean = _clean_token()
    safety.score(clean, cfg)
    assert taxed.safety < clean.safety
    worst = Token(mint="M", symbol="X", xfer_fee_bps=10_000)
    safety.score(worst, cfg)
    assert worst.safety >= 0.0
