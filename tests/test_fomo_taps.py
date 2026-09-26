"""Category 3 part 6 — the two Fomo taps (2026-09-25), pinned RED first.

6a: a held position's mark is the FRESHEST valid mark among the Jupiter
1 Hz quote, the Fomo second-bar (when the coin is on a Fomo slot) and the
Dex/Gecko record price, with provenance (source + receipt time). Fomo may
win only within the sanity band of the last Jupiter (or record) anchor;
outside it the mark is audited `mark/fomo-rejected`. SHADOW writes
`mark/shadow` rows and keeps firing exits on the old Jupiter mark; LIVE
fires the exit on the freshest mark and the close row names the source.
A Fomo price alone never opens a position and never marks one.

6b: between the 30 s passes the radar's nomination inbox accepts coins
from the record's live feeds (Fomo lists, GMGN KOL rows, ear mentions)
as soon as they arrive: SHADOW records `nomination/shadow` rows with the
lead time over the scan; LIVE admits them with the durable claim so the
next incremental tick examines them through every existing gate.

The stats the CAT-1 daily line reads (area `fomo-taps`) come from one
file the daemon writes: mark age p50 on Fomo-slot coins, exits by firing
source, rejected marks, nomination lead p50, fomo-only opens (0).
"""
import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest
import yaml

import test_fomo_evidence as fomo
from memehound import config
from memehound.jupiter_priority import PriceMark
from memehound.models import Token

MINT = "So11111111111111111111111111111111111111112"
MINT2 = "Vote111111111111111111111111111111111111111"
MINT3 = "Stake11111111111111111111111111111111111111"


def run(coro):
    return asyncio.run(coro)


def taps():
    from memehound import fomo_taps
    return fomo_taps


class AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})

    def rows_for(self, stage, action=None):
        return [r for r in self.rows if r["stage"] == stage
                and (action is None or r["action"] == action)]


def cand(source, value, receipt, observed=None):
    m = taps()
    return m.MarkCandidate(source=source, value=float(value),
                           observed_at=float(receipt if observed is None
                                             else observed),
                           receipt_at=float(receipt))


# ------------------------------------------------------------ config knobs


def test_knobs_default_shadow_and_refuse_foreign_values(tmp_path):
    cfg = config.load(str(tmp_path / "missing.yaml"))
    assert cfg.fomo_taps.marks == "shadow"
    assert cfg.fomo_taps.nominations == "shadow"
    assert cfg.fomo_taps.band_pct == 25.0
    for knob in ("marks", "nominations"):
        path = tmp_path / f"{knob}.yaml"
        path.write_text(yaml.safe_dump({"fomo_taps": {knob: "on"}}))
        with pytest.raises(ValueError, match=f"fomo_taps.{knob}"):
            config.load(str(path))
    # live nominations need the inbox under them (the discovery ladder)
    path = tmp_path / "nom.yaml"
    path.write_text(yaml.safe_dump({"fomo_taps": {"nominations": "live"}}))
    with pytest.raises(ValueError, match="inbox_enabled"):
        config.load(str(path))
    path.write_text(yaml.safe_dump({
        "fomo_taps": {"nominations": "live", "marks": "live"},
        "discovery": {"inbox_enabled": True}}))
    live = config.load(str(path))
    assert (live.fomo_taps.marks, live.fomo_taps.nominations) == (
        "live", "live")


# ------------------------------------------------ 6a: freshest mark + band


def test_freshest_mark_wins_and_keeps_provenance():
    m = taps()
    now = 1_000.0
    jup = cand("jupiter", 1.00, now - 1.0)
    fom = cand("fomo", 1.02, now - 0.2, observed=now - 0.6)
    rec = cand("dex", 0.98, now - 40.0)
    choice = m.select_mark([jup, fom, rec], now=now)
    assert choice.mark.source == "fomo"
    assert choice.mark.value == 1.02
    assert choice.mark.receipt_at == now - 0.2
    assert choice.mark.observed_at == now - 0.6     # provider time kept
    assert choice.anchor.source == "jupiter"
    assert choice.rejected == ()
    assert choice.age_gain_s == pytest.approx(0.8)
    # an older Fomo bar never beats the fresher Jupiter quote
    older = cand("fomo", 1.02, now - 3.0)
    assert m.select_mark([jup, older, rec], now=now).mark.source == "jupiter"
    # ties go to Jupiter
    tie = cand("fomo", 1.02, now - 1.0)
    assert m.select_mark([jup, tie], now=now).mark.source == "jupiter"
    # a stale Jupiter observation (fresh=False, original stamp) is still
    # the anchor and still a candidate — the record is the fallback
    stale_jup = cand("jupiter", 1.00, now - 20.0)
    fresh_rec = cand("dex", 0.98, now - 5.0)
    choice = m.select_mark([stale_jup, fresh_rec], now=now)
    assert choice.mark.source == "dex"
    assert choice.anchor.source == "jupiter"


def test_sanity_band_rejects_fomo_outside_25_percent_of_the_anchor():
    m = taps()
    now = 1_000.0
    jup = cand("jupiter", 1.00, now - 1.0)
    wild = cand("fomo", 1.30, now - 0.1)
    choice = m.select_mark([jup, wild], now=now)
    assert choice.mark.source == "jupiter"
    assert choice.rejected == (("fomo", "outside-band", 1.30),)
    # the edge is inside the band
    edge = cand("fomo", 1.25, now - 0.1)
    assert m.select_mark([jup, edge], now=now).mark.source == "fomo"
    low = cand("fomo", 0.74, now - 0.1)
    assert m.select_mark([jup, low], now=now).rejected == (
        ("fomo", "outside-band", 0.74),)
    # no Jupiter anchor: the record anchors the band
    rec = cand("gecko", 1.00, now - 30.0)
    assert m.select_mark([rec, edge], now=now).mark.source == "fomo"
    assert m.select_mark([rec, wild], now=now).mark.source == "gecko"
    # a Fomo bar older than the freshness law never competes — and a
    # quiet slot is not a rejection (half the live slots sit a minute)
    old = cand("fomo", 1.00, now - 45.0)
    stale_jup = cand("jupiter", 1.00, now - 60.0)
    quiet = m.select_mark([stale_jup, old], now=now)
    assert quiet.mark.source == "jupiter" and quiet.rejected == ()


def test_a_fomo_price_alone_is_never_a_mark():
    m = taps()
    now = 1_000.0
    only = cand("fomo", 1.00, now - 0.1)
    choice = m.select_mark([only], now=now)
    assert choice is None or choice.mark is None
    assert m.select_mark([], now=now) is None


# ------------------------------------------------- 6a: through the app


def _position_app(cfg, monkeypatch, *, mode, jup_price, jup_fresh=True,
                  jup_age=1.0, fomo_price=None, fomo_age=0.2,
                  fomo_stale_ws=False):
    """The real 1 Hz Jupiter cycle over a real Trader with one paper
    position at entry 1.0; Jupiter and the Fomo snapshot stubbed."""
    from memehound.app import App
    from memehound.trader import Trader
    import memehound.sources as S
    cfg.jupiter._d["quotes_per_second"] = 0
    cfg._d["fomo_taps"]["marks"] = mode
    audit = AuditSpy()
    os.makedirs(cfg.data_dir, exist_ok=True)
    trader = Trader(cfg, cfg.data_dir, audit=audit)
    tok = Token(mint=MINT, symbol="TAP", price_usd=1.0, liquidity_usd=60_000,
                score=80.0, safety=80, momentum=70, verdict="🟢",
                roundtrip_pct=98.0, decimals=6, mint_renounced=True,
                freeze_renounced=True, vol_m5=50_000, seen_at=time.time(),
                pair_created_ms=int((time.time() - 30 * 60) * 1000))
    assert run(trader.open(tok, 0.1, "copy:TEST", "", 80.0))
    pos = trader.positions[MINT]
    pos.opened = time.time() - 10 * 60
    pos.entry_price = 1.0
    pos.peak_price = 1.0
    app = App.__new__(App)
    app.cfg = cfg
    app.trader = trader
    app.scanner = SimpleNamespace(tokens={MINT: tok})
    app.ranked = []
    app.prices = {MINT: 1.0}
    app.sol = 80.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_tick_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = time.time()
    app._jupiter_tasks = set()
    app._jupiter_hot_task = None
    app.audit = audit
    app.log = lambda *_a, **_k: None
    app.fomo_taps = taps().FomoTaps(cfg, audit=audit, log=app.log)
    trader.taps_stats = app.fomo_taps.stats
    now = time.time()
    if fomo_price is not None:
        fomo.write_snapshot(cfg, {MINT: fomo.ws_row(
            fomo_price, event_at=now - fomo_age - 0.3,
            received_at=now - fomo_age)}, updated_at=now)

    async def marks(mints, **_kw):
        out = {}
        if jup_price is not None:
            out[MINT] = PriceMark(jup_price, "jupiter-price-v3",
                                  time.time() - jup_age, jup_fresh)
        return out

    monkeypatch.setattr(S, "jup_position_marks", marks)
    monkeypatch.setattr(S, "jupiter_lane_configured", lambda _lane: False)

    async def exercise():
        await app._jupiter_priority_cycle()
        while app._jupiter_tasks or app._jupiter_tick_in_flight:
            await asyncio.sleep(0)
    return app, trader, audit, exercise


def _close_rows(trader):
    path = os.path.join(trader.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    return [json.loads(l) for l in open(path) if '"close"' in l]


def test_shadow_writes_the_row_and_the_exit_still_fires_on_jupiter(
        cfg, monkeypatch):
    # Jupiter -20% (no stop at -35); Fomo fresher at -38% and inside the
    # band of Jupiter (0.62/0.80 = -22.5%): shadow must NOT exit
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="shadow", jup_price=0.80, fomo_price=0.62)
    run(exercise())
    assert MINT in trader.positions, "shadow changed the exit"
    assert app.prices[MINT] == 0.80
    rows = audit.rows_for("mark", "shadow")
    assert len(rows) == 1
    ev = rows[0]["evidence"]
    assert rows[0]["mint"] == MINT
    assert ev["fired"]["source"] == "jupiter" and ev["fired"]["value"] == 0.80
    assert ev["freshest"]["source"] == "fomo" and ev["freshest"]["value"] == 0.62
    assert ev["age_gain_s"] == pytest.approx(0.8, abs=0.3)
    assert ev["fired"]["receipt_at"] < ev["freshest"]["receipt_at"]
    assert not audit.rows_for("mark", "fomo-rejected")
    # the exit that DID NOT fire is not counted; the mark ages are
    day = app.fomo_taps.stats.today()
    assert day["marks"]["shadow"]["slot_coins"] == 1
    assert day["marks"]["shadow"]["fomo_won"] == 1
    assert day["marks"]["shadow"]["fired_age"]
    assert day["marks"]["shadow"]["freshest_age"]
    assert day["exits"] == {}
    # a second cycle inside the row's rate limit writes no second row
    run(exercise())
    assert len(audit.rows_for("mark", "shadow")) == 1
    assert app.fomo_taps.stats.today()["marks"]["shadow"]["cycles"] == 2


def test_live_fires_the_exit_on_the_fomo_mark_and_names_the_source(
        cfg, monkeypatch):
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="live", jup_price=0.80, fomo_price=0.62)
    run(exercise())
    assert MINT not in trader.positions, "live must exit on the freshest mark"
    rows = _close_rows(trader)
    assert rows and rows[-1]["reason"] == "stop-loss"
    assert rows[-1]["mark_src"] == "fomo"
    assert 0 <= rows[-1]["mark_age_s"] < 5
    exit_rows = audit.rows_for("trade", "exit-mark")
    assert exit_rows and exit_rows[-1]["reason"] == "fomo"
    assert exit_rows[-1]["evidence"]["mark"]["value"] == 0.62
    assert exit_rows[-1]["evidence"]["mark"]["anchor"]["source"] == "jupiter"
    # the record and the app's price book are not replaced by Fomo
    assert app.prices[MINT] == 0.80
    assert app.scanner.tokens[MINT].price_usd == 1.0
    live_rows = audit.rows_for("mark", "live")
    assert live_rows and live_rows[0]["evidence"]["fired"]["source"] == "fomo"
    day = app.fomo_taps.stats.today()
    assert day["exits"] == {"live": {"fomo": 1}}


def test_live_still_fires_on_jupiter_when_fomo_is_outside_the_band(
        cfg, monkeypatch):
    # Fomo says -50% (outside the band of Jupiter's 0.80): rejected,
    # audited, and the exit runs on Jupiter (no stop at -20%)
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="live", jup_price=0.80, fomo_price=0.50)
    run(exercise())
    assert MINT in trader.positions
    rej = audit.rows_for("mark", "fomo-rejected")
    assert rej and rej[0]["reason"] == "outside-band"
    assert rej[0]["evidence"]["fomo"] == 0.50
    assert rej[0]["evidence"]["anchor"] == {"source": "jupiter", "value": 0.80}
    assert rej[0]["evidence"]["band_pct"] == 25.0
    assert not audit.rows_for("mark", "live")
    assert app.fomo_taps.stats.today()["marks"]["live"]["fomo_rejected"] == 1


def test_shadow_never_fires_from_fomo_when_jupiter_is_silent(
        cfg, monkeypatch):
    # no Jupiter mark at all this cycle: shadow keeps today's rule
    # (nothing fires); the Fomo bar has no anchor and is not a mark
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="shadow", jup_price=None, fomo_price=0.40)
    run(exercise())
    assert MINT in trader.positions
    assert not audit.rows_for("mark", "shadow")
    rej = audit.rows_for("mark", "fomo-rejected")
    assert rej and rej[0]["reason"] == "no-anchor"


def test_live_marks_from_fomo_when_jupiter_is_stale_but_anchors(
        cfg, monkeypatch):
    # Jupiter's last valid observation is 20 s old (fresh=False): today
    # nothing fires; live fires on the in-band Fomo bar with Jupiter as
    # the anchor — the point of the freshest-source rule
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="live", jup_price=0.80, jup_fresh=False,
        jup_age=20.0, fomo_price=0.62)
    run(exercise())
    assert MINT not in trader.positions
    assert _close_rows(trader)[-1]["mark_src"] == "fomo"


def test_a_fomo_only_coin_never_opens(cfg):
    from memehound.trader import Trader
    audit = AuditSpy()
    os.makedirs(cfg.data_dir, exist_ok=True)
    trader = Trader(cfg, cfg.data_dir, audit=audit)
    stats = taps().TapsStats(cfg.data_dir)
    trader.taps_stats = stats
    tok = Token(mint=MINT2, symbol="ONLY", price_usd=0.0,
                liquidity_usd=60_000, score=80.0, safety=80, momentum=70,
                verdict="🟢", roundtrip_pct=98.0, decimals=6,
                mint_renounced=True, freeze_renounced=True,
                seen_at=time.time(),
                pair_created_ms=int((time.time() - 30 * 60) * 1000))
    tok.fomo_price_usd = 0.5
    tok.fomo_received_at = time.time()
    tok.fomo_source = "fomo:prices-fast"
    assert run(trader.open(tok, 0.1, "copy:TEST", "", 80.0)) is False
    assert MINT2 not in trader.positions
    refused = audit.rows_for("trade", "entry_blocked_evidence_only_price")
    assert refused and refused[0]["mint"] == MINT2
    assert refused[0]["evidence"]["fomo_price_usd"] == 0.5
    assert stats.today()["fomo_only_opens"] == 0
    assert stats.today()["fomo_only_open_refused"] == 1


# ------------------------------------------------- 6b: nominations


def _inbox_scanner(cfg, monkeypatch, pairs):
    from memehound.scanner import Scanner

    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["enrich_top_n"] = 0
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    audit = AuditSpy()
    return Scanner(cfg, rpc=fomo.FakeRpc(), audit=audit), audit


def _pairs_for(mint):
    async def pairs(mints):
        return {m: {"symbol": "T", "price_usd": 1.0, "liquidity_usd": 50_000.0,
                    "vol_m5": 5_000.0, "vol_h1": 20_000.0,
                    "pair_created_ms": int((time.time() - 300) * 1000),
                    "pair_address": MINT3, "dex": "test"}
                for m in mints if m == mint}
    return pairs


def _feeds(*, kolbook=None, trader=None, kol_presence=None):
    return SimpleNamespace(kolbook=kolbook or SimpleNamespace(_x_sightings={}),
                           trader=trader or SimpleNamespace(
                               ag=SimpleNamespace(mints={})),
                           kol_presence=kol_presence)


def test_fomo_list_row_lands_in_the_inbox_with_a_claim_and_is_examined(
        cfg, monkeypatch):
    scanner, audit = _inbox_scanner(cfg, monkeypatch, _pairs_for(MINT2))
    cfg._d["fomo_taps"]["nominations"] = "live"
    tap = taps().FomoTaps(cfg, audit=audit, log=lambda *_a, **_k: None)
    now = time.time()
    from memehound.fomo_discovery import FomoDiscoveryStore
    store = FomoDiscoveryStore(fomo.store_path(cfg))   # a live collector
    # boot: the tap starts at the store's head, never replays history
    fomo.ingest(cfg, "trending", [fomo.ranked_row(MINT3)],
                source_at=now - 600, received_at=now - 600, store=store)
    tap.nomination_tick(scanner, feeds=_feeds(), now=now,
                        next_full_at=now + 30)
    assert scanner.discovery_work.get(MINT3) is None
    # a live list row arrives: the inbox holds it with the claim on disk
    fomo.ingest(cfg, "trending", [fomo.ranked_row(MINT2)],
                source_at=now - 2, received_at=now - 1.5, store=store)
    tap.nomination_tick(scanner, feeds=_feeds(), now=now,
                        next_full_at=now + 30)
    work = scanner.discovery_work.get(MINT2)
    assert work is not None and "tap:fomo-trending" in work.sources
    assert "tap:fomo-trending" in work.candidate_sources, "must be due work"
    on_disk = json.load(open(os.path.join(
        cfg.data_dir, "discovery-claims.json")))
    assert MINT2 in json.dumps(on_disk)
    live_rows = audit.rows_for("nomination", "live")
    assert live_rows and live_rows[0]["mint"] == MINT2
    assert live_rows[0]["decision"] == "admit"
    assert live_rows[0]["evidence"]["lead_s"] == pytest.approx(30, abs=1)
    assert live_rows[0]["evidence"]["feed"] == "fomo:trending"
    # the next incremental tick examines it through the normal path
    # (the store stamps dueness on ITS receipt clock, a hair after `now`)
    assert scanner.discovery_work.due(now=time.time(), limit=5)
    result = run(scanner.resolve_pending(now=time.time(), limit=5))
    assert MINT2 in result.examined
    assert MINT2 in scanner.tokens
    # the same list row re-emitting does not re-nominate inside the
    # dedupe window
    fomo.ingest(cfg, "trending", [fomo.ranked_row(MINT2)],
                source_at=now + 5, received_at=now + 5, store=store)
    tap.nomination_tick(scanner, feeds=_feeds(), now=now + 6,
                        next_full_at=now + 30)
    assert len(audit.rows_for("nomination", "live")) == 1
    store.close()


def test_shadow_records_the_lead_time_and_nominates_nothing(
        cfg, monkeypatch):
    scanner, audit = _inbox_scanner(cfg, monkeypatch, _pairs_for(MINT2))
    tap = taps().FomoTaps(cfg, audit=audit, log=lambda *_a, **_k: None)
    now = time.time()
    from memehound.fomo_discovery import FomoDiscoveryStore
    store = FomoDiscoveryStore(fomo.store_path(cfg))
    tap.nomination_tick(scanner, feeds=_feeds(), now=now - 100,
                        next_full_at=now)
    fomo.ingest(cfg, "trending", [fomo.ranked_row(MINT2)],
                source_at=now - 2, received_at=now - 1.5, store=store)
    store.close()
    # ear mentions: an X sighting and an AG call that just arrived
    kolbook = SimpleNamespace(_x_sightings={MINT3: {"@kol": now - 1}})
    trader = SimpleNamespace(ag=SimpleNamespace(mints={MINT: [now - 3, 1, {}]}))
    tap.nomination_tick(scanner, feeds=_feeds(kolbook=kolbook, trader=trader),
                        now=now, next_full_at=now + 22)
    assert scanner.discovery_work.get(MINT2) is None
    assert scanner.discovery_work.get(MINT3) is None
    rows = audit.rows_for("nomination", "shadow")
    by_mint = {r["mint"]: r for r in rows}
    assert set(by_mint) == {MINT, MINT2, MINT3}
    assert by_mint[MINT2]["reason"] == "tap:fomo-trending"
    assert by_mint[MINT3]["reason"] == "tap:x-first"
    assert by_mint[MINT]["reason"] == "tap:ag-alert"
    assert by_mint[MINT2]["evidence"]["lead_s"] == pytest.approx(22, abs=1)
    assert by_mint[MINT2]["evidence"]["feed_age_s"] == pytest.approx(1.5, abs=1)
    assert not audit.rows_for("nomination", "live")
    day = tap.stats.today()
    assert day["nominations"]["shadow"]["rows"] == 3
    assert taps().p50(day["nominations"]["shadow"]["lead"]) == pytest.approx(
        22, abs=1)
    assert day["nominations"]["shadow"]["by_feed"]["fomo:trending"] == 1


# ------------------------------------------------- the daily line


def test_cat1_fomo_taps_area_reads_the_stats_file(tmp_path):
    from memehound import pulsecheck as P
    from memehound.discordbot import embed_alert
    d = tmp_path / "data"
    d.mkdir()
    now = time.time()
    st = taps().TapsStats(str(d))
    st.note_cycle("shadow")
    st.note_mark("shadow", slot=True, fired_age=1.1, freshest_age=0.3,
                 fomo_won=True)
    st.note_mark("shadow", slot=True, fired_age=0.9, freshest_age=0.2,
                 fomo_won=True)
    st.note_rejected("shadow", "outside-band")
    st.note_exit("shadow", "jupiter")
    st.note_nomination("shadow", "fomo:trending", lead_s=21.0)
    st.note_nomination("shadow", "x-first", lead_s=9.0)
    st.flush(now=now, force=True)
    rep = P._cat1_fomo_taps_area(str(d), now)
    assert rep["verdict"] == "CLEAN"
    assert rep["mark_age_p50"]["shadow"]["fired"] == pytest.approx(1.0)
    assert rep["mark_age_p50"]["shadow"]["freshest"] == pytest.approx(0.25)
    assert rep["exits"] == {"shadow": {"jupiter": 1}}
    assert rep["fomo_rejected"] == {"shadow": 1}
    assert rep["nomination_lead_p50_s"]["shadow"] == pytest.approx(15.0)
    assert rep["fomo_only_opens"] == 0
    line = P._cat1_fomo_taps_line(rep)
    assert "p50" in line and "fomo" in line and "lead" in line
    # a decision on a Fomo price alone is a LEAK; an exit fired from
    # Fomo under shadow is a LEAK (shadow may never fire)
    st.note_fomo_only_open()
    st.flush(now=now, force=True)
    assert P._cat1_fomo_taps_area(str(d), now)["verdict"] == "LEAK"
    # missing file: the area is off and clean, never a crash
    off = P._cat1_fomo_taps_area(str(tmp_path / "none"), now)
    assert off["state"] == "off" and off["verdict"] == "CLEAN"
    # the area rides the report, the overall verdict and the card
    import test_pulsecheck_cat1_truth as cat1
    seeded = cat1._seed(tmp_path / "day")
    st2 = taps().TapsStats(seeded)
    st2.note_fomo_only_open(now=cat1.NOW)
    st2.flush(now=cat1.NOW, force=True)
    full = P.cat1_truth(seeded, now=cat1.NOW)
    assert full["fomo_taps"]["verdict"] == "LEAK"
    assert full["overall"] == "LEAK"
    card = embed_alert(P.cat1_alert_row(full, now=cat1.NOW))
    assert any(f["name"].startswith("FOMO_TAPS") for f in card["fields"])


# ------------------------------------------------- attacks on the claims


def test_a_corrupt_snapshot_never_stops_the_jupiter_exit(cfg, monkeypatch):
    # the Fomo sidecar died for 51 hours in September: a garbage snapshot
    # must be counted, and the Jupiter stop must still fire
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="live", jup_price=0.60)
    path = fomo.snapshot_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00garbage{{{")
    run(exercise())
    assert MINT not in trader.positions
    assert _close_rows(trader)[-1]["mark_src"] == "jupiter"
    assert app.fomo_taps.slots.errors == 1
    assert app.fomo_taps.crashes == 0


def test_fomo_wins_only_while_it_is_fresher_and_never_twice(
        cfg, monkeypatch):
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="live", jup_price=0.80, fomo_price=0.90)
    fired = []
    real_tick = trader.tick

    async def spy(mint, price, tok, sol_price, **kw):
        fired.append((price, (kw.get("mark") or {}).get("source")))
        return await real_tick(mint, price, tok, sol_price, **kw)

    trader.tick = spy
    run(exercise())
    assert fired == [(0.90, "fomo")]               # the ladder ran on Fomo
    assert app.fomo_taps.stats.today()["marks"]["live"]["fomo_won"] == 1
    # the same Fomo print is never fired twice: this cycle's fresh Jupiter
    # quote runs the ladder instead (never fewer ladder runs than today)
    run(exercise())
    assert fired == [(0.90, "fomo"), (0.80, "jupiter")]
    assert app.prices[MINT] == 0.80
    assert MINT in trader.positions


# ------------------------------------------------- 09-26 follow-up: the
# shadow numbers were zeros (fired_age 0/1000 nonzero over 69k samples,
# lead 0/1000 over 20k): two clock bugs, and the day book kept no
# summary the daily line could quote.


def test_fired_mark_age_is_the_age_at_firing_not_before_the_fetch(
        cfg, monkeypatch):
    """The 1 Hz cycle took `now` BEFORE awaiting the Jupiter fetch while
    the mark's receipt stamp is taken after it, so now - receipt was
    negative and clamped to 0 on every exit. A mark received 0.8 s
    before the tick must read 0.8 (freshest too: Jupiter is the
    freshest source here)."""
    import memehound.sources as S
    app, trader, audit, exercise = _position_app(
        cfg, monkeypatch, mode="shadow", jup_price=1.0, fomo_price=0.98,
        fomo_age=5.0)
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    async def marks(mints, **_kw):
        clock[0] += 2.0                       # the fetch took two seconds
        return {MINT: PriceMark(1.0, "jupiter-price-v3", clock[0] - 0.8,
                                True)}

    monkeypatch.setattr(S, "jup_position_marks", marks)
    run(exercise())
    bucket = app.fomo_taps.stats.today()["marks"]["shadow"]
    assert bucket["slot_coins"] == 1 and bucket["fired_age_n"] == 1
    assert bucket["fired_age"] == [pytest.approx(0.8, abs=0.01)]
    assert bucket["freshest_age"] == [pytest.approx(0.8, abs=0.01)]


def test_a_deadline_on_a_foreign_clock_is_never_a_zero_second_lead(
        cfg, monkeypatch):
    """The owner loop's next_full_at is time.monotonic() while the tap's
    now is time.time(): the difference is a huge negative clamped to
    0, so 19,832 nominations recorded a lead of exactly 0.0. A deadline
    that cannot be on the tap's clock is refused and counted, never
    sampled as a lead."""
    scanner, audit = _inbox_scanner(cfg, monkeypatch, _pairs_for(MINT2))
    tap = taps().FomoTaps(cfg, audit=audit, log=lambda *_a, **_k: None)
    now = time.time()
    tap.nomination_tick(scanner, feeds=_feeds(), now=now - 100,
                        next_full_at=now - 70)
    kolbook = SimpleNamespace(_x_sightings={MINT3: {"@kol": now - 1}})
    tap.nomination_tick(scanner, feeds=_feeds(kolbook=kolbook), now=now,
                        next_full_at=time.monotonic() + 12)
    bucket = tap.stats.today()["nominations"]["shadow"]
    assert bucket["rows"] == 1
    assert bucket["lead"] == [] and bucket["lead_n"] == 0
    assert bucket["lead_unknown"] == 1
    row = audit.rows_for("nomination", "shadow")[0]
    assert row["mint"] == MINT3 and row["evidence"]["lead_s"] is None


def test_owner_loop_hands_the_tap_a_deadline_on_its_own_clock(
        cfg, monkeypatch):
    """A feed row that arrives 12 s before the next scan is a 12 s lead:
    the owner loop converts its monotonic deadline to the tap's wall
    clock before the tick."""
    from memehound.app import App
    scanner, audit = _inbox_scanner(cfg, monkeypatch, _pairs_for(MINT2))
    app = App.__new__(App)
    app.cfg = cfg
    app.scanner = scanner
    app.log = lambda *_a, **_k: None
    app.fomo_taps = taps().FomoTaps(cfg, audit=audit, log=app.log)
    app.kolbook = SimpleNamespace(_x_sightings={})
    app.trader = SimpleNamespace(ag=SimpleNamespace(mints={}))
    app.kol_presence = None
    app.fomo_taps._floor = time.time() - 100        # the boot floor
    app.kolbook = SimpleNamespace(
        _x_sightings={MINT3: {"@kol": time.time() - 1}})
    app._tap_nominations(time.monotonic() + 12)
    row = audit.rows_for("nomination", "shadow")[0]
    assert row["mint"] == MINT3
    assert row["evidence"]["lead_s"] == pytest.approx(12, abs=0.5)
    bucket = app.fomo_taps.stats.today()["nominations"]["shadow"]
    assert bucket["lead_n"] == 1 and bucket.get("lead_unknown", 0) == 0
    assert taps().p50(bucket["lead"]) == pytest.approx(12, abs=0.5)


def test_day_book_keeps_p50_p90_max_summaries_the_line_can_quote(tmp_path):
    from memehound import pulsecheck as P
    d = tmp_path / "data"
    d.mkdir()
    st = taps().TapsStats(str(d))
    st.note_cycle("shadow")
    for age in (0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4, 1.6, 1.8, 5.0):
        st.note_mark("shadow", slot=True, fired_age=age, freshest_age=age / 2)
    for lead in (3.0, 12.0, 27.0):
        st.note_nomination("shadow", "x-first", lead_s=lead)
    now = time.time()
    st.flush(now=now, force=True)
    doc = json.load(open(d / taps().STATS_FILE))
    day = doc["days"][max(doc["days"])]
    s = day["marks"]["shadow"]["fired_age_summary"]
    assert s == {"n": 10, "p50": pytest.approx(1.1), "p90": 1.8, "max": 5.0}
    assert day["marks"]["shadow"]["freshest_age_summary"]["max"] == 2.5
    assert day["nominations"]["shadow"]["lead_summary"] == {
        "n": 3, "p50": 12.0, "p90": 27.0, "max": 27.0}
    # the max survives the sample ring: 1,200 more small samples
    for _ in range(1200):
        st.note_mark("shadow", slot=True, fired_age=0.1, freshest_age=0.1)
    st.flush(now=now, force=True)
    doc = json.load(open(d / taps().STATS_FILE))
    s = doc["days"][max(doc["days"])]["marks"]["shadow"]["fired_age_summary"]
    assert s["n"] == 1210 and s["max"] == 5.0
    rep = P._cat1_fomo_taps_area(str(d), now)
    assert rep["mark_age"]["shadow"]["fired"]["max"] == 5.0
    assert rep["mark_age"]["shadow"]["fired"]["n"] == 1210
    assert rep["nomination_lead_s"]["shadow"] == {
        "n": 3, "p50": 12.0, "p90": 27.0, "max": 27.0}
    line = P._cat1_fomo_taps_line(rep)
    assert "p90" in line and "max 5.00s" in line and "max 27.00s" in line
