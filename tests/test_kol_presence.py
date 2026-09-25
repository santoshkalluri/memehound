"""Category 3 part 2b — KOL and insider presence as evidence only.

Per coin, `kol_in` names the KOL-tagged wallets in it (from the GMGN
KOL buy feed and our own tracker), when they bought and whether they are
still in; the insider tag is captured when a source carries it, else
recorded "not available". It reaches the Category 2 record, the coin's
Discord card and the decision trace — and never sizes or fires a trade.
"""
import asyncio
import re
import time
from types import SimpleNamespace

from memehound import evidence_context, kolpresence, sources
from memehound.kolpresence import KolPresence
from memehound.models import Position, Token, WalletEvent, evidence_card
from memehound.trader import Trader

KOL1 = "KOL1" + "a" * 40
KOL2 = "KOL2" + "b" * 40
SMART = "SMART" + "c" * 39
MEME = "MEMEmint" + "d" * 36


def _feed():
    return [
        {"maker": KOL1, "base_address": MEME, "amount_usd": 750,
         "timestamp": 1_790_000_100, "_source": "gmgn-kol"},
        {"maker": KOL2, "base_address": MEME, "amount_usd": 300,
         "timestamp": 1_790_000_050, "_source": "gmgn-kol",
         "twitter_username": "kol_two"},
        {"maker": SMART, "base_address": MEME, "amount_usd": 900,
         "timestamp": 1_790_000_060, "_source": "gmgn-smartmoney"},
        {"maker": KOL1, "base_address": sources.SOL_MINT, "amount_usd": 99,
         "_source": "gmgn-kol"},
    ]


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


# ------------------------------------------------------------- the book

def test_kol_in_names_match_the_feed_rows():
    book = KolPresence()
    assert book.note_feed(_feed(), now=1_790_000_200) == 2
    rows = book.for_mint(MEME)
    assert [r["wallet"] for r in rows] == [KOL2, KOL1]      # oldest buy first
    assert rows[0]["name"] == "kol_two" and rows[1]["name"] is None
    assert rows[0]["bought_at"] == 1_790_000_050
    assert all(r["still_in"] is None for r in rows)         # feed: buys only
    assert book.is_kol(KOL1) and not book.is_kol(SMART)
    assert book.for_mint("other") == []
    # the insider tag reaches no file today: the record says so
    assert book.insiders_for(MEME) == "not available"


def test_tracker_events_set_still_in_for_kol_wallets_only():
    book = KolPresence()
    book.note_feed(_feed(), now=1_790_000_200)
    buy = WalletEvent(wallet=KOL1, side="BUY", mint=MEME, token_amount=100.0,
                      sol_amount=1.0, sig="b1", ts=1_790_000_300)
    sell = WalletEvent(wallet=KOL1, side="SELL", mint=MEME, token_amount=100.0,
                       sol_amount=1.2, sig="s1", ts=1_790_000_400)
    smart = WalletEvent(wallet=SMART, side="BUY", mint=MEME, token_amount=5.0,
                        sol_amount=1.0, sig="b2", ts=1_790_000_300)
    assert book.note_event(buy)
    assert not book.note_event(smart)                        # not a KOL
    row = next(r for r in book.for_mint(MEME) if r["wallet"] == KOL1)
    assert row["still_in"] is True and row["bought_at"] == 1_790_000_100
    assert book.note_event(sell)
    row = next(r for r in book.for_mint(MEME) if r["wallet"] == KOL1)
    assert row["still_in"] is False
    # a wallet graded via gmgn-kol counts as a KOL through the lookup
    graded = {"G" * 44: {"first_via": "gmgn-kol"}}
    book2 = KolPresence(is_kol=lambda w: (graded.get(w) or {}).get(
        "first_via") == "gmgn-kol")
    ev = WalletEvent(wallet="G" * 44, side="BUY", mint=MEME, token_amount=1.0,
                     sol_amount=0.5, sig="b3", ts=1_790_000_500)
    assert book2.note_event(ev)
    assert book2.for_mint(MEME)[0]["still_in"] is True


def test_insider_tag_is_captured_when_a_source_carries_it():
    book = KolPresence()
    rows = _feed()
    rows[0]["maker_token_tags"] = ["rat_trader", "kol"]
    book.note_feed(rows)
    assert book.insiders_for(MEME) == [KOL1]
    assert book.insiders_for("other") == []


def test_feed_hook_fires_on_a_fresh_fetch_only(cfg, monkeypatch):
    calls = []

    async def fake_json(args, timeout=25.0, outcomes=None):
        calls.append(args)
        return {"data": _feed()[:1]}

    monkeypatch.setattr(sources, "_gmgn_json", fake_json)
    monkeypatch.setattr(sources, "_gmgn_on", lambda _g: True)
    monkeypatch.setattr(sources, "_gmgn_track_cache", (0.0, []))
    monkeypatch.setattr(sources, "KOL_FEED_HOOKS", [])
    monkeypatch.setattr(kolpresence, "_installed", False)
    book = KolPresence()
    kolpresence.install_feed_hook(book)
    run(sources.gmgn_track_trades(cfg.gmgn))
    run(sources.gmgn_track_trades(cfg.gmgn))                # cache hit
    assert len(calls) == 2                                  # smart + kol once
    assert [r["wallet"] for r in book.for_mint(MEME)] == [KOL1]
    assert book.feed_rows == 1


# ------------------------------------------- record, card, trace, no hands

def test_producer_writes_kol_in_onto_the_token_record_and_trace():
    from memehound.audit import token_snapshot
    from memehound.evidence_shadow import EvidenceShadow
    book = KolPresence()
    book.note_feed(_feed(), now=1_790_000_200)
    tok = Token(mint=MEME, symbol="MEME")
    scanner = SimpleNamespace(tokens={MEME: tok},
                              v2hot=SimpleNamespace(mints=lambda: {}))
    trader = SimpleNamespace(shadow=SimpleNamespace(marks=[]))
    kolbook = SimpleNamespace(poll=lambda *a, **k: 0)
    errors = evidence_context.prepare_social_context(
        scanner, trader, kolbook, None, lambda *_: None, kol_presence=book)
    assert errors == 0
    assert [r["wallet"] for r in tok.kol_in] == [KOL2, KOL1]
    assert tok.insider_in == "not available"
    social = EvidenceShadow._social_snapshot(tok)
    assert [r["wallet"] for r in social["kol_in"]] == [KOL2, KOL1]
    assert social["insider_in"] == "not available"
    snap = token_snapshot(tok)
    assert [r["wallet"] for r in snap["kol_in"]] == [KOL2, KOL1]
    assert snap["insider_in"] == "not available"


def test_card_shows_the_kol_presence():
    ev = {"kol_in": [{"wallet": KOL2, "name": "kol_two",
                      "bought_at": 1.0, "still_in": True},
                     {"wallet": KOL1, "name": None,
                      "bought_at": 2.0, "still_in": None}],
          "insider_in": "not available"}
    pos = Position(mint="M", symbol="X", entry_price=1.0, qty=10.0,
                   sol_in=0.1, usd_in=10.0, opened=0.0, reason="re-look",
                   evidence=ev)
    facts = evidence_card(pos)[-1]
    assert "kol 2 (@kol_two in, KOL1a… ?)" in facts
    assert "insider not available" in facts
    empty = Position(mint="M", symbol="X", entry_price=1.0, qty=10.0,
                     sol_in=0.1, usd_in=10.0, opened=0.0, reason="re-look",
                     evidence={"kol_in": []})
    assert "kol none" in evidence_card(empty)[-1]
    old = Position(mint="M", symbol="X", entry_price=1.0, qty=10.0,
                   sol_in=0.1, usd_in=10.0, opened=0.0, reason="re-look",
                   evidence={"quorum": 1})
    assert "kol ·unknown" in evidence_card(old)[-1]


def _green(**over):
    fields = dict(mint="RL", symbol="RUN", price_usd=1.0, liquidity_usd=60_000,
                  vol_m5=10_000, score=85.0, safety=80, momentum=70,
                  verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  tape_organic=60.0, phase="markup", market_cap_usd=200_000,
                  pair_created_ms=int((time.time() - 20 * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def test_a_coin_whose_only_signal_is_kol_presence_gets_no_entry(cfg):
    kols = [{"wallet": KOL1, "name": None, "bought_at": 1.0, "still_in": True},
            {"wallet": KOL2, "name": "kol_two", "bought_at": 2.0,
             "still_in": True}]
    t = Trader(cfg, cfg.data_dir)
    tok = _green(confluence=0, confl="", kol_in=kols)
    run(t.maybe_re_look(tok, 80.0))
    run(t.maybe_fresh_green(tok, 80.0))
    run(t.maybe_smart_inflow(tok, 80.0))
    assert not t.positions
    # the same coin with two signal families enters through re-look; the
    # KOL list changes neither the decision nor the size
    with_kol = _green(confluence=2, confl="whale+wave", kol_in=kols)
    without = _green(confluence=2, confl="whale+wave")
    assert (t._size_sol(with_kol, False, 80.0)
            == t._size_sol(without, False, 80.0))
    # separate books: a Trader restores the positions its data dir holds
    t1 = Trader(cfg, cfg.data_dir + "/t1")
    run(t1.maybe_re_look(without, 80.0))
    assert "RL" in t1.positions
    t2 = Trader(cfg, cfg.data_dir + "/t2")
    run(t2.maybe_re_look(with_kol, 80.0))
    assert t2.positions["RL"].sol_in == t1.positions["RL"].sol_in
    assert [r["wallet"] for r in t2.positions["RL"].evidence["kol_in"]] == [
        KOL1, KOL2]


def test_no_decision_path_reads_kol_in():
    """The evidence blob in Trader._open is the ONLY trader.py reader,
    and it sits below every gate; safety scoring never names it."""
    import inspect
    from memehound import safety, trader
    src = inspect.getsource(trader)
    hits = [m.start() for m in re.finditer(r"kol_in", src)]
    assert hits, "the evidence blob must carry it"
    open_at = src.index("async def _open(")
    nxt = src.index("\n    def ", open_at + 10)
    if "\n    async def " in src[open_at + 10:]:
        nxt = min(nxt, src.index("\n    async def ", open_at + 10))
    assert all(open_at < h < nxt for h in hits)       # only inside _open
    for name in ("open", "_size_sol", "on_wallet_event", "on_slow_event",
                 "maybe_smart_inflow", "maybe_fresh_green", "maybe_re_look",
                 "maybe_accum", "maybe_whale_fomo"):
        body = inspect.getsource(getattr(trader.Trader, name))
        assert "kol_in" not in body and "insider_in" not in body, name
    assert "kol_in" not in inspect.getsource(safety)
    assert "insider_in" not in inspect.getsource(safety)
