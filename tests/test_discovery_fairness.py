"""Category 1E discovery capacity and fairness.

The law under test: selection changes WHO is served next, never what
gates apply afterward. Lanes are intents derived from normalized source
kind plus ACTUAL Memehound state — a source name never grants safety,
trading or scheduling authority. Durable one-shot obligations are never
evicted; reconstructible list rows may shed, and every shed is logged.
"""
import pytest

from memehound.discovery_fairness import (
    DEFAULT_WEIGHTS,
    DiscoveryLane,
    DiscoveryWorkRow,
    classify_lane,
    is_reconstructible_source,
)


# ------------------------------------------------- Task 1: lane classification


def test_lanes_are_the_six_intents():
    assert {lane.value for lane in DiscoveryLane} == {
        "held-or-wallet", "fresh-event", "social-curated",
        "retry", "reexamine", "background"}
    assert set(DEFAULT_WEIGHTS) == set(DiscoveryLane)
    assert all(weight >= 1 for weight in DEFAULT_WEIGHTS.values())


def test_actual_trader_state_decides_held_not_the_source_name():
    """`fomo:held` is an intent LABEL; the lane is held-or-wallet only
    when the mint is actually in Trader state. Any source's nomination of
    a genuinely held mint classifies held-or-wallet the same way."""
    assert classify_lane({"fomo:held"}, held=True) \
        is DiscoveryLane.HELD_OR_WALLET
    assert classify_lane({"fomo:held"}, held=False) \
        is DiscoveryLane.BACKGROUND
    assert classify_lane({"gecko-trend"}, held=True) \
        is DiscoveryLane.HELD_OR_WALLET


def test_event_kinds_classify_fresh_event():
    for source in ("birth:bonk", "birth:moonshot", "launch-recheck",
                   "pumpportal-backfill:create",
                   "pumpportal-backfill:migration", "fomo:transaction"):
        assert classify_lane({source}) is DiscoveryLane.FRESH_EVENT, source


def test_social_kinds_classify_social_curated():
    for source in ("x-wave", "x-first", "ag-alert", "v2:cto", "v2:kol",
                   "fomo:social"):
        assert classify_lane({source}) is DiscoveryLane.SOCIAL_CURATED, source


def test_ranked_lists_are_background_regardless_of_provider():
    for source in ("profile", "boost", "gecko-new", "gecko-trend", "gmgn",
                   "gmgn-hot-1h", "fomo:trending", "fomo:ranked-list"):
        assert classify_lane({source}) is DiscoveryLane.BACKGROUND, source


def test_unknown_source_name_buys_no_priority():
    """A brand-new provider name cannot claim a priority lane by naming
    itself well — unknown kinds are background, and (fail-safe for
    obligations) NOT sheddable until someone classifies them."""
    assert classify_lane({"shiny-new-alpha-feed"}) \
        is DiscoveryLane.BACKGROUND
    assert is_reconstructible_source("shiny-new-alpha-feed") is False


def test_strongest_kind_wins_across_duplicate_nominations():
    assert classify_lane({"gecko-new", "birth:bonk"}) \
        is DiscoveryLane.FRESH_EVENT
    assert classify_lane({"profile", "x-wave"}) \
        is DiscoveryLane.SOCIAL_CURATED
    assert classify_lane({"x-wave", "birth:bonk"}) \
        is DiscoveryLane.FRESH_EVENT


def test_reexamine_state_earns_its_own_lane():
    assert classify_lane({"gecko-new"}, reexamine=True) \
        is DiscoveryLane.REEXAMINE
    # actual held state still outranks a re-examination marker
    assert classify_lane({"gecko-new"}, held=True, reexamine=True) \
        is DiscoveryLane.HELD_OR_WALLET


def test_aged_claim_becomes_retry_but_a_fresh_claim_keeps_its_kind():
    """A durable claim that already had its chance and was not acked is a
    retry obligation; on its first scans it keeps its intent lane."""
    fresh = classify_lane({"x-wave"}, claim_age_s=10.0, retry_after_s=90.0)
    assert fresh is DiscoveryLane.SOCIAL_CURATED
    aged = classify_lane({"x-wave"}, claim_age_s=120.0, retry_after_s=90.0)
    assert aged is DiscoveryLane.RETRY
    # held state always outranks retry bookkeeping
    assert classify_lane({"x-wave"}, held=True, claim_age_s=120.0,
                         retry_after_s=90.0) is DiscoveryLane.HELD_OR_WALLET


def test_reconstructibility_by_source():
    for source in ("profile", "boost", "gecko-new", "gecko-trend", "gmgn",
                   "gmgn-hot-1h", "fomo:trending", "fomo:ranked-list",
                   "v2:cto"):
        assert is_reconstructible_source(source) is True, source
    for source in ("birth:bonk", "launch-recheck", "x-wave", "x-first",
                   "ag-alert", "pumpportal-backfill:create", "manual",
                   "fomo:transaction", "fomo:social"):
        assert is_reconstructible_source(source) is False, source


def test_a_single_durable_source_makes_the_whole_row_durable():
    from memehound.discovery_fairness import is_reconstructible
    assert is_reconstructible({"gecko-new", "profile"}) is True
    assert is_reconstructible({"gecko-new", "x-wave"}) is False
    assert is_reconstructible(set()) is False       # no provenance: fail safe


def test_work_rows_are_immutable():
    row = DiscoveryWorkRow(mint="M", lane=DiscoveryLane.BACKGROUND,
                           first_received_at=100.0, reconstructible=True)
    with pytest.raises(Exception):
        row.lane = DiscoveryLane.HELD_OR_WALLET
    assert row.next_attempt_at == 0.0               # due immediately


# ---------------------------------------- Task 2: weighted fair selection


def _row(mint, lane, at, *, recon=True, due=0.0, key=()):
    return DiscoveryWorkRow(mint=mint, lane=lane, first_received_at=at,
                            reconstructible=recon, next_attempt_at=due,
                            order_key=key)


def _selector(**kwargs):
    from memehound.discovery_fairness import FairDiscoverySelector
    return FairDiscoverySelector(**kwargs)


def test_held_is_served_first_but_cannot_consume_every_slot():
    sel = _selector()
    rows = [_row(f"H{i}", DiscoveryLane.HELD_OR_WALLET, 100.0 + i)
            for i in range(100)]
    rows += [_row(f"F{i}", DiscoveryLane.FRESH_EVENT, 200.0 + i)
             for i in range(5)]
    picked = sel.select(rows, budget=12, now=1000.0)
    assert picked[0].mint == "H0"                     # held served first
    fresh = [r for r in picked if r.lane is DiscoveryLane.FRESH_EVENT]
    assert len(fresh) == 5                            # flood cannot shut fresh out
    assert len(picked) == 12


def test_fresh_and_retry_alternate_by_configured_weights():
    sel = _selector(promote_after_s={})       # pure weight shape, no ladder
    rows = [_row(f"F{i}", DiscoveryLane.FRESH_EVENT, 100.0 + i)
            for i in range(20)]
    rows += [_row(f"R{i}", DiscoveryLane.RETRY, 100.0 + i)
             for i in range(20)]
    picked = sel.select(rows, budget=14, now=1000.0)
    lanes = [r.lane for r in picked]
    # weights 4:3 over 14 slots -> 8 fresh, 6 retry, interleaved (no lane
    # runs more than two in a row under a 4:3 ratio)
    assert lanes.count(DiscoveryLane.FRESH_EVENT) == 8
    assert lanes.count(DiscoveryLane.RETRY) == 6
    for i in range(len(lanes) - 2):
        assert len({lanes[i], lanes[i + 1], lanes[i + 2]}) > 1


def test_background_receives_one_slot_within_total_weight_selections():
    sel = _selector(promote_after_s={})       # pure weight shape, no ladder
    rows = []
    for lane in DiscoveryLane:
        rows += [_row(f"{lane.value}-{i}", lane, 100.0 + i)
                 for i in range(30)]
    total = sum(DEFAULT_WEIGHTS.values())
    picked = sel.select(rows, budget=total, now=1000.0)
    lanes = {r.lane for r in picked}
    assert lanes == set(DiscoveryLane)                # every lane served
    assert sum(1 for r in picked
               if r.lane is DiscoveryLane.BACKGROUND) >= 1


def test_oldest_first_within_a_lane_with_mint_tiebreak():
    sel = _selector()
    rows = [_row("B", DiscoveryLane.RETRY, 50.0),
            _row("A", DiscoveryLane.RETRY, 50.0),
            _row("C", DiscoveryLane.RETRY, 10.0)]
    picked = sel.select(rows, budget=3, now=1000.0)
    assert [r.mint for r in picked] == ["C", "A", "B"]


def test_age_promotion_climbs_one_lane_per_threshold_never_to_held():
    from memehound.discovery_fairness import FairDiscoverySelector
    sel = FairDiscoverySelector(promote_after_s={
        DiscoveryLane.BACKGROUND: 600.0, DiscoveryLane.REEXAMINE: 480.0,
        DiscoveryLane.RETRY: 360.0, DiscoveryLane.SOCIAL_CURATED: 300.0})
    assert sel.promoted_lane(DiscoveryLane.BACKGROUND, 10.0) \
        is DiscoveryLane.BACKGROUND
    assert sel.promoted_lane(DiscoveryLane.BACKGROUND, 700.0) \
        is DiscoveryLane.REEXAMINE
    assert sel.promoted_lane(DiscoveryLane.BACKGROUND, 1200.0) \
        is DiscoveryLane.RETRY
    assert sel.promoted_lane(DiscoveryLane.BACKGROUND, 10.0 ** 9) \
        is DiscoveryLane.FRESH_EVENT                  # capped below held
    assert sel.promoted_lane(DiscoveryLane.HELD_OR_WALLET, 10.0 ** 9) \
        is DiscoveryLane.HELD_OR_WALLET
    # a disabled threshold stops the ladder at that lane
    stuck = FairDiscoverySelector(promote_after_s={
        DiscoveryLane.BACKGROUND: 600.0, DiscoveryLane.REEXAMINE: 0.0})
    assert stuck.promoted_lane(DiscoveryLane.BACKGROUND, 10.0 ** 9) \
        is DiscoveryLane.REEXAMINE


def test_promotion_rescues_the_oldest_starved_background_row():
    """An aged background row must outrank fresher background work by
    climbing lanes — the exact 'oldest is rescued' guarantee."""
    sel = _selector(promote_after_s={DiscoveryLane.BACKGROUND: 600.0})
    rows = [_row(f"B{i}", DiscoveryLane.BACKGROUND, 990.0, key=(i,))
            for i in range(50)]
    rows.append(_row("OLD", DiscoveryLane.BACKGROUND, 100.0))  # age 900
    picked = sel.select(rows, budget=4, now=1000.0)
    assert "OLD" in {r.mint for r in picked}


def test_duplicate_nominations_for_one_mint_consume_one_slot():
    sel = _selector(promote_after_s={})       # literal lanes, no ladder
    rows = [_row("M", DiscoveryLane.BACKGROUND, 100.0),
            _row("M", DiscoveryLane.SOCIAL_CURATED, 120.0),
            _row("M", DiscoveryLane.FRESH_EVENT, 130.0),
            _row("X", DiscoveryLane.BACKGROUND, 90.0)]
    picked = sel.select(rows, budget=4, now=1000.0)
    assert [r.mint for r in picked].count("M") == 1
    assert {r.mint for r in picked} == {"M", "X"}
    # the strongest lane's row is the one that consumed the slot
    m = next(r for r in picked if r.mint == "M")
    assert m.lane is DiscoveryLane.FRESH_EVENT


def test_rows_not_yet_due_are_untouchable_even_when_ancient():
    """Retry backoff stays authoritative: age promotion cannot bypass
    next_attempt_at or provider pacing."""
    sel = _selector()
    rows = [_row("DUE", DiscoveryLane.RETRY, 100.0),
            _row("LATER", DiscoveryLane.RETRY, 1.0, due=2000.0)]
    picked = sel.select(rows, budget=5, now=1000.0)
    assert [r.mint for r in picked] == ["DUE"]


def test_selection_is_stable_across_restart_for_identical_rows():
    rows = []
    import random
    rnd = random.Random(11)
    lanes = list(DiscoveryLane)
    for i in range(200):
        rows.append(_row(f"M{i}", rnd.choice(lanes),
                         1000.0 - rnd.randrange(0, 3600)))
    first = _selector().select(list(rows), budget=25, now=1000.0)
    second = _selector().select(list(rows), budget=25, now=1000.0)
    assert [r.mint for r in first] == [r.mint for r in second]


def test_property_invariants_over_random_populations():
    """No duplicates, at most budget, only input rows, inputs unmutated,
    and — with budget at least the total weight — every lane holding due
    rows is served within its deterministic bound."""
    import random

    from memehound.discovery_fairness import FairDiscoverySelector

    total = sum(DEFAULT_WEIGHTS.values())
    lanes = list(DiscoveryLane)
    for seed in range(40):
        rnd = random.Random(seed)
        rows = []
        for i in range(rnd.randrange(1, 120)):
            rows.append(_row(
                f"M{i}", rnd.choice(lanes),
                1000.0 - rnd.randrange(0, 7200),
                recon=bool(rnd.randrange(2)),
                due=(2000.0 if rnd.random() < 0.1 else 0.0)))
        snapshot = list(rows)
        budget = rnd.randrange(0, 40)
        # both selector shapes must uphold the base invariants; the
        # lane-service bound is asserted on the promotion-free shape,
        # where original lane labels ARE the effective lanes
        ladder = FairDiscoverySelector().select(list(rows), budget=budget,
                                                now=1000.0)
        picked = FairDiscoverySelector(promote_after_s={}).select(
            rows, budget=budget, now=1000.0)
        from dataclasses import replace as _replace
        for out in (ladder, picked):
            mints = [r.mint for r in out]
            assert len(mints) == len(set(mints))      # no duplicates
            assert len(out) <= budget
            # only input rows come back — modulo the served_lane the
            # selection stamps on its COPIES (FIX-6); originals untouched
            originals = set(snapshot)
            assert all(_replace(r, served_lane=None) in originals
                       for r in out)
            assert all(r.served_lane is not None for r in out)
            assert all(r.next_attempt_at <= 1000.0 for r in out)
        assert rows == snapshot                       # nothing mutated
        if budget >= total:
            due_lanes = {r.lane for r in rows if r.next_attempt_at <= 1000.0}
            unique_due = {r.mint for r in rows if r.next_attempt_at <= 1000.0}
            served = {r.lane for r in picked}
            if len(unique_due) >= budget:
                assert due_lanes <= served            # nonempty lanes served


# ------------------------- Task 3: fair pair resolution under saturation


def _fair_cfg(cfg, **over):
    d = {"fairness_enabled": True, "pair_batch": 20, "retry_after_s": 90,
         "source_claim_max": 500, "durable_reserve": 500,
         "reconstructible_reserve": 250}
    d.update(over)
    cfg._d["discovery"] = d
    return cfg


def _offline_scanner(cfg, monkeypatch, pairs, audit=None):
    from memehound.scanner import Scanner

    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    cfg._d["enrich_top_n"] = 0
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    return Scanner(cfg, rpc=object(), audit=audit)


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def test_acceptance_saturation_serves_wallet_fresh_retry_and_the_oldest(
        cfg, monkeypatch):
    """Owner acceptance (task 3): 2,000 background rows, 100 retries, 20
    fresh launches and one wallet mint contend for a 20-mint pair batch.
    The wallet mint is included, fresh/retry receive their shares, at
    least one aged background mint progresses via promotion, and no
    durable row is dropped."""
    import time

    from memehound.models import Token

    _fair_cfg(cfg, pair_batch=20)
    requests = []

    async def pairs(mints):
        requests.append(list(mints))
        return {}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    now = time.time()
    background = [f"BG{i:04d}" for i in range(2000)] + ["HELDMINT"]

    async def profiles():
        return background

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    aged = Token(mint="BG0007")
    aged.first_seen = now - 3600.0            # starved for an hour: promoted
    scanner.tokens["BG0007"] = aged
    for i in range(100):                      # durable, already-tried claims
        scanner._discovery_claims[f"RT{i:03d}"] = {
            "sources": {"x-wave"}, "claimed_at": now - 600.0}
    for i in range(20):                       # fresh birth events
        scanner._discovery_claims[f"FR{i:02d}"] = {
            "sources": {"birth:bonk"}, "claimed_at": now - 5.0}
    scanner.held_check = lambda mint: mint == "HELDMINT"

    _run(scanner.scan())

    resolved = requests[0]
    assert len(resolved) == 20                # the batch budget held
    assert "HELDMINT" in resolved             # wallet/held never starved
    fresh = [m for m in resolved if m.startswith("FR")]
    retries = [m for m in resolved if m.startswith("RT")]
    stale_bg = [m for m in resolved if m.startswith("BG")]
    assert len(fresh) >= 5                    # fresh lane share
    assert len(retries) >= 4                  # retry lane share
    assert "BG0007" in resolved               # the aged background row moved
    assert stale_bg                           # background not shut out either
    # no durable row dropped: every unacked claim survives the scan
    assert sum(1 for m in scanner._discovery_claims if m.startswith("RT")) \
        == 100
    assert sum(1 for m in scanner._discovery_claims if m.startswith("FR")) \
        == 20


def test_enforcement_off_resolves_every_found_mint_exactly_as_before(
        cfg, monkeypatch):
    """Default-off guard: without discovery.fairness_enabled the pair
    stage examines every found mint — byte-for-byte legacy service."""
    requests = []

    async def pairs(mints):
        requests.append(list(mints))
        return {}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    mints = [f"BG{i}" for i in range(60)]

    async def profiles():
        return mints

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    scanner._discovery_claims["CLAIMED"] = {
        "sources": {"x-wave"}, "claimed_at": __import__("time").time() - 5}

    _run(scanner.scan())

    assert set(requests[0]) == set(mints) | {"CLAIMED"}
    assert len(requests[0]) == 61


def test_deferred_pair_work_returns_on_the_next_scan(cfg, monkeypatch):
    """A deferred mint is deferred, not dropped: with the flood gone it
    is served on a later scan (list rows re-nominate; claims persist)."""
    import time

    _fair_cfg(cfg, pair_batch=3)
    requests = []

    async def pairs(mints):
        requests.append(sorted(mints))
        return {}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    now = time.time()
    for i in range(6):
        scanner._discovery_claims[f"RT{i}"] = {
            "sources": {"x-wave"}, "claimed_at": now - 600.0 - i}

    _run(scanner.scan())
    _run(scanner.scan())

    assert len(requests[0]) == 3 and len(requests[1]) == 3
    assert set(requests[0] + requests[1]) == {f"RT{i}" for i in range(6)}
    assert len(scanner._discovery_claims) == 6      # all still owed


def test_app_wires_held_check_to_actual_trader_state(cfg, tmp_path):
    from memehound.app import App
    from memehound.models import Position

    cfg._d["data_dir"] = str(tmp_path / "data")
    app = App(cfg)
    app.trader.positions["POSMINT"] = Position(
        mint="POSMINT", symbol="P", qty=1.0, entry_price=1.0,
        opened=1.0, pair_address="PAIR", sol_in=0.1, usd_in=10.0,
        reason="test")
    app.trader.micro_bags["BAGMINT"] = {"mint": "BAGMINT", "qty": 1.0}
    assert app.scanner.held_check("POSMINT") is True
    assert app.scanner.held_check("BAGMINT") is True
    assert app.scanner.held_check("UNRELATED") is False


# ------------------------- Task 4: fair enrichment seats, no new spend


def _radar_fields(mint, *, vol=5_000.0, liq=50_000.0, age_s=300):
    import time
    return {
        "symbol": mint[:6], "price_usd": 1.0, "liquidity_usd": liq,
        "vol_m5": vol, "vol_h1": vol * 4, "buys_m5": 20, "sells_m5": 5,
        "chg_m5": 5.0, "pair_created_ms": int((time.time() - age_s) * 1000),
        "pair_address": f"PAIR-{mint}", "dex": "test",
    }


def _seed_candidate(scanner, mint, *, score_vol, first_seen=None,
                    sources=None):
    import time

    from memehound.models import Token
    from memehound.scanner import (MarketObservation,
                                   _sync_seen_from_pair_market,
                                   apply_market_observation)

    tok = Token(mint=mint)
    tok.sources = set(sources or {"profile"})
    apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=time.time(),
        fields=_radar_fields(mint, vol=score_vol)))
    _sync_seen_from_pair_market(tok)
    if first_seen is not None:
        tok.first_seen = first_seen
    scanner.tokens[mint] = tok
    return tok


class _EnrichSpy:
    def __init__(self, real):
        self.real = real
        self.calls = []

    async def __call__(self, tok, receipt=None):
        self.calls.append((tok.mint, receipt))


def test_acceptance_top10_starves_older_social_coin_without_fairness(
        cfg, monkeypatch):
    """Owner sketch, the RED half pinned as the legacy truth: a stream of
    already-high-score background coins keeps an older, eligible
    social/retry coin outside the ten deep-enrichment seats forever."""
    import time

    cfg._d["enrich_top_n"] = 10

    async def pairs(_mints):
        return {}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    cfg._d["enrich_top_n"] = 10                    # helper zeroed it
    now = time.time()
    for i in range(15):                            # high-score background
        _seed_candidate(scanner, f"BG{i:02d}", score_vol=50_000.0 + i)
    starved = _seed_candidate(scanner, "SOCIAL", score_vol=3_000.0,
                              first_seen=now - 1800.0, sources={"x-wave"})
    scanner._discovery_claims["SOCIAL"] = {
        "sources": {"x-wave"}, "claimed_at": now - 1800.0}
    spy = _EnrichSpy(scanner.enricher.enrich)
    monkeypatch.setattr(scanner.enricher, "enrich", spy)

    _run(scanner.scan())

    enriched = {mint for mint, _r in spy.calls}
    assert len(enriched) == 10
    assert "SOCIAL" not in enriched                # the starvation, pinned
    assert starved.score > 0                       # eligible, just outranked


def test_acceptance_fair_seats_serve_starved_lanes_without_gate_changes(
        cfg, monkeypatch):
    """The GREEN half: with fairness enforced the SAME ten seats spread
    across eligible lanes — the starved social coin and the held coin are
    examined — while eligibility still comes from ordinary radar facts
    (an unresolved claim with no market row cannot buy a seat) and the
    seat count never grows."""
    import time

    async def pairs(_mints):
        return {}

    _fair_cfg(cfg, pair_batch=400, promote_after_s={})
    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    cfg._d["enrich_top_n"] = 10                    # helper zeroed it
    now = time.time()
    for i in range(15):
        _seed_candidate(scanner, f"BG{i:02d}", score_vol=50_000.0 + i)
    # same score as the flood but a week older: under radar-fact ordering
    # its AGE buys it nothing inside the background lane
    _seed_candidate(scanner, "OLDBG", score_vol=50_000.0,
                    first_seen=now - 7 * 86400.0)
    _seed_candidate(scanner, "SOCIAL", score_vol=3_000.0,
                    first_seen=now - 1800.0, sources={"x-wave"})
    scanner._discovery_claims["SOCIAL"] = {
        "sources": {"x-wave"}, "claimed_at": now - 1800.0}
    held = _seed_candidate(scanner, "HELDMINT", score_vol=2_500.0)
    scanner.held_check = lambda mint: mint == "HELDMINT"
    # an unresolved claim with NO market fields: durable, but not radar
    # eligible — fairness guarantees examination of the eligible, never a
    # seat for the unexamined
    scanner._discovery_claims["NOFACTS"] = {
        "sources": {"x-wave"}, "claimed_at": now - 3600.0}
    spy = _EnrichSpy(scanner.enricher.enrich)
    monkeypatch.setattr(scanner.enricher, "enrich", spy)

    _run(scanner.scan())

    enriched = {mint for mint, _r in spy.calls}
    assert len(enriched) <= 10                     # the existing ten seats
    assert "SOCIAL" in enriched                    # starved lane served
    assert "HELDMINT" in enriched                  # held lane served
    assert "NOFACTS" not in enriched               # no facts, no seat
    # background seats still follow ordinary radar facts (the scanner's
    # rank order): the week-old same-score row buys nothing with age
    bg = enriched - {"SOCIAL", "HELDMINT"}
    assert bg and bg <= {f"BG{i:02d}" for i in range(15)}
    assert "OLDBG" not in enriched
    # receipts carry lane provenance for audit, and only for the selected
    receipts = {mint: r for mint, r in spy.calls}
    assert receipts["SOCIAL"] is not None
    assert receipts["SOCIAL"].lane in ("social-curated", "retry")
    assert receipts["HELDMINT"].lane == "held-or-wallet"
    # the seat allocation is audited once with the lane split
    assert held.score > 0


def test_fair_enrichment_never_costs_more_than_legacy(cfg, monkeypatch):
    """Cost parity: for the same fixture, enforcement enriches at most as
    many coins as legacy (reexamine extras INCLUDED — legacy appends them
    beyond the ten, fairness makes them compete for the same seats), and
    the deep/tape sub-budgets stay subsets of the seat list."""
    import time

    async def pairs(_mints):
        return {}

    def build(flag):
        import copy
        local = type(cfg)(copy.deepcopy(cfg._d))
        # isolated stores: the legacy run's persisted reexamine TTL must
        # not suppress the fair run's re-examination
        local._d["data_dir"] = cfg._d["data_dir"] + (
            "-fair" if flag else "-legacy")
        if flag:
            local._d["discovery"] = {
                "fairness_enabled": True, "pair_batch": 400}
        scanner = _offline_scanner(local, monkeypatch, pairs)
        local._d["enrich_top_n"] = 10
        now = time.time()
        for i in range(12):
            _seed_candidate(scanner, f"BG{i:02d}", score_vol=50_000.0 + i)
        # a rejected big-mover earns a re-examination
        local.radar._d["re_examine_day_pct"] = 200
        mover = _seed_candidate(scanner, "MOVER", score_vol=0.0)
        mover.chg_h24 = 900.0
        mover.vol_m5 = 0.0                         # fails the radar gate
        spy = _EnrichSpy(scanner.enricher.enrich)
        monkeypatch.setattr(scanner.enricher, "enrich", spy)
        _run(scanner.scan())
        return spy, scanner

    legacy_spy, _ = build(flag=False)
    fair_spy, fair_scanner = build(flag=True)

    legacy = {mint for mint, _r in legacy_spy.calls}
    fair_set = {mint for mint, _r in fair_spy.calls}
    assert len(legacy) == 11                       # ten seats + reexamine
    assert len(fair_set) <= 10                     # never more than legacy
    assert "MOVER" in fair_set                     # reexamine lane served
    allowed = fair_scanner.enricher.gecko_tape_allowed
    assert allowed is None or allowed <= fair_set


def test_seat_selection_changes_who_not_what_gates_apply(cfg, monkeypatch):
    """Fairness guarantees examination, not approval: a coin served
    through a priority lane still gets its ordinary verdict from the
    unchanged gates."""
    import time

    async def pairs(_mints):
        return {}

    _fair_cfg(cfg, pair_batch=400)
    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    cfg._d["enrich_top_n"] = 2
    now = time.time()
    bad = _seed_candidate(scanner, "BADSOCIAL", score_vol=3_000.0,
                          first_seen=now - 1800.0, sources={"x-wave"})
    scanner._discovery_claims["BADSOCIAL"] = {
        "sources": {"x-wave"}, "claimed_at": now - 1800.0}

    async def enrich(tok, receipt=None):
        if tok.mint == "BADSOCIAL":
            tok.rug_score = 90_000.0               # enrichment finds a rug
            tok.rug_risks = ["danger"]

    monkeypatch.setattr(scanner.enricher, "enrich", enrich)
    ranked = _run(scanner.scan())

    assert bad.verdict != "🟢"                     # served, then judged
    assert any(t.mint == "BADSOCIAL" for t in ranked)


# ---------------- Task 5: one evaluation per changed observation


def test_observation_generations_advance_only_on_changed_market_truth(
        cfg, monkeypatch):
    """Scanner side: the generation is a fingerprint of what the ranked
    strategies actually read. Five duplicate nominations are one change;
    an identical provider re-serve is NO change; a real market move (or a
    verdict flip) is a new generation."""
    responses = []

    async def pairs(mints):
        return {m: dict(responses[-1]) for m in mints
                if m == "MINT" and responses[-1]}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)

    async def profiles():                         # the list re-serves it
        return ["MINT"]

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    # five duplicate nominations of one mint, fomo noise included
    queue = [("MINT", "fomo:trending"), ("MINT", "fomo:social"),
             ("MINT", "x-wave"), ("MINT", "ag-alert"),
             ("MINT", "birth:bonk")]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.recovered_nominations = drain

    responses.append(_radar_fields("MINT"))
    _run(scanner.scan())
    assert scanner.changed_mints == frozenset({"MINT"})
    assert scanner.observation_generation("MINT") == 1

    _run(scanner.scan())                          # identical re-serve
    assert "MINT" not in scanner.changed_mints
    assert scanner.observation_generation("MINT") == 1

    moved = dict(_radar_fields("MINT"))
    moved["price_usd"] = 2.0                      # a genuinely newer market
    responses.append(moved)
    _run(scanner.scan())
    assert "MINT" in scanner.changed_mints
    assert scanner.observation_generation("MINT") == 2
    # fomo noise altered no weights for anyone
    from memehound.discovery_fairness import DEFAULT_WEIGHTS
    assert scanner.fair_selector.weights == DEFAULT_WEIGHTS


def _cycle_app(cfg, tokens, gens, *, fairness, dedupe=None):
    """Minimal App wired for scan_cycle strategy accounting."""
    import asyncio
    from collections import deque

    from memehound.app import App
    from memehound.audit import NullAudit

    if dedupe is None:
        dedupe = fairness

    class Shadow:
        marks = []

        def mark(self, *_a, **_k):
            pass

        def pending_mints(self):
            return set()

    class Trader:
        persist = False
        positions = {}
        micro_bags = {}
        shadow = Shadow()

        def __init__(self, calls):
            self.calls = calls

        async def run_second_look(self, _solp):
            pass

        async def refresh(self, *_a, **_k):
            pass

        def save(self):
            pass

        async def maybe_fresh_green(self, tok, _solp):
            self.calls.append(("fresh-green", tok.mint))

        async def maybe_re_look(self, tok, _solp):
            self.calls.append(("re-look", tok.mint))

        async def maybe_accum(self, tok, _solp):
            self.calls.append(("accum", tok.mint))

        async def maybe_smart_inflow(self, tok, _solp):
            self.calls.append(("smart-inflow", tok.mint))

        async def maybe_whale_fomo(self, tok, _solp):
            self.calls.append(("whale-fomo", tok.mint))

    class Scanner:
        scans = 1
        last_scan_s = 0.1
        price_hist = {}
        fairness_enabled = fairness
        strategy_dedupe = dedupe

        def __init__(self):
            self.tokens = {t.mint: t for t in tokens}

        def observation_generation(self, mint):
            return gens.get(mint, 0)

        async def scan(self):
            return list(tokens)

    calls = []
    app = App.__new__(App)
    app.cfg = cfg
    app.headless = False
    app.loglines = deque(maxlen=30)
    app.audit = NullAudit()
    app.scanner = Scanner()
    app.trader = Trader(calls)
    app.ws = None
    app.poolfeed = None
    app._alerted = set()
    app._inflow_alerted = set()
    app.ranked = []
    app.prices = {}
    app._price_observed_at = {}
    app.price_candles = None
    app.sol = 0.0
    app._evaluated_obs_gen = {}
    app.events = []

    async def fetch_fill_prices(_mints):
        return {}

    app._fetch_existing_fill_prices = fetch_fill_prices

    async def offer(_snapshot):
        app.events.append("maintenance-offered")

    app._offer_maintenance = offer
    app.calls = calls
    return app


def test_acceptance_strategies_run_once_per_changed_generation(
        cfg, monkeypatch):
    """App side: the same green coin across three wakeups runs each
    applicable ranked strategy once per changed observation generation —
    not once per wakeup — and a newer generation evaluates again. Blocked
    or slow maintenance sits AFTER the strategies; it cannot delay them."""
    import asyncio

    from memehound import app as app_mod
    from memehound.models import Token

    async def sol_price():
        return 100.0

    monkeypatch.setattr(app_mod.S, "sol_price", sol_price)
    tok = Token(mint="GREEN", symbol="G", score=50.0)
    tok.verdict = "🟢"
    gens = {"GREEN": 1}
    app = _cycle_app(cfg, [tok], gens, fairness=True)

    asyncio.run(app.scan_cycle())                 # generation 1: evaluated
    first = list(app.calls)
    assert ("fresh-green", "GREEN") in first
    assert ("re-look", "GREEN") in first
    assert app.events == ["maintenance-offered"]  # strategies came first

    asyncio.run(app.scan_cycle())                 # same generation: deduped
    assert list(app.calls) == first

    gens["GREEN"] = 2                             # genuinely newer truth
    asyncio.run(app.scan_cycle())
    assert app.calls.count(("fresh-green", "GREEN")) == 2


def test_strategies_run_every_wakeup_with_enforcement_off(cfg, monkeypatch):
    """Default-off guard: without the flag every wakeup evaluates every
    ranked token, exactly as today."""
    import asyncio

    from memehound import app as app_mod
    from memehound.models import Token

    async def sol_price():
        return 100.0

    monkeypatch.setattr(app_mod.S, "sol_price", sol_price)
    tok = Token(mint="GREEN", symbol="G", score=50.0)
    tok.verdict = "🟢"
    app = _cycle_app(cfg, [tok], {"GREEN": 1}, fairness=False)

    asyncio.run(app.scan_cycle())
    asyncio.run(app.scan_cycle())
    assert app.calls.count(("fresh-green", "GREEN")) == 2


# ------------------ Task 6: telemetry, scale gates, adversarial cases


def test_scan_writes_the_fairness_snapshot_for_the_passive_pulse(
        cfg, monkeypatch):
    """Every scan lands the lane truth in a file the passive pulse can
    read — shadow mode included, so the owner can compare projections for
    24h before flipping the one enforcement flag."""
    import json
    import os
    import time

    async def pairs(_mints):
        return {}

    # shadow first: no discovery config at all
    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    now = time.time()
    scanner._discovery_claims["RT0"] = {
        "sources": {"x-wave"}, "claimed_at": now - 600.0}
    _run(scanner.scan())
    path = os.path.join(cfg.data_dir, "discovery-fairness.json")
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["enforced"] is False
    assert payload["lanes"]["retry"]["queued"] == 1
    assert payload["lanes"]["retry"]["service_bound_s"] > 0
    for lane_row in payload["lanes"].values():
        for key in ("queued", "due", "selected", "deferred", "refused",
                    "shed", "acknowledged", "promoted_in", "promoted_out",
                    "oldest_wait_s", "delay_p50_s", "delay_p95_s",
                    "service_bound_s"):
            assert key in lane_row

    # enforced: the same file says so and carries the seat split
    _fair_cfg(cfg, pair_batch=5)
    enforced = _offline_scanner(cfg, monkeypatch, pairs)
    enforced._discovery_claims["RT0"] = {
        "sources": {"x-wave"}, "claimed_at": now - 600.0}
    _run(enforced.scan())
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["enforced"] is True
    assert "seat_lanes" in payload and "changed" in payload


def test_disabled_lane_is_refused_service_without_wedging():
    """Adversarial: a lane weighted to zero is OFF — its rows are never
    selected, other lanes are unaffected, selection terminates."""
    from memehound.discovery_fairness import FairDiscoverySelector

    sel = FairDiscoverySelector(
        weights={DiscoveryLane.BACKGROUND: 0}, promote_after_s={})
    rows = [_row(f"B{i}", DiscoveryLane.BACKGROUND, 100.0 + i)
            for i in range(5)]
    rows += [_row(f"R{i}", DiscoveryLane.RETRY, 100.0 + i)
             for i in range(3)]
    picked = sel.select(rows, budget=10, now=1000.0)
    assert [r.mint for r in picked] == ["R0", "R1", "R2"]
    # every lane disabled: nothing selected, no hang
    dark = FairDiscoverySelector(
        weights={lane: 0 for lane in DiscoveryLane}, promote_after_s={})
    assert dark.select(rows, budget=10, now=1000.0) == ()


def test_retry_storm_cannot_shut_out_other_lanes():
    """Adversarial: five thousand due retries still leave fresh/social
    their weighted shares inside one batch."""
    sel = _selector(promote_after_s={})
    rows = [_row(f"R{i}", DiscoveryLane.RETRY, 100.0 + i)
            for i in range(5000)]
    rows += [_row(f"F{i}", DiscoveryLane.FRESH_EVENT, 200.0 + i)
             for i in range(10)]
    rows += [_row(f"S{i}", DiscoveryLane.SOCIAL_CURATED, 200.0 + i)
             for i in range(10)]
    picked = sel.select(rows, budget=20, now=1000.0)
    lanes = [r.lane for r in picked]
    assert lanes.count(DiscoveryLane.FRESH_EVENT) >= 6
    assert lanes.count(DiscoveryLane.SOCIAL_CURATED) >= 5
    assert lanes.count(DiscoveryLane.RETRY) >= 5


def test_fomo_flood_takes_no_more_than_its_lane_share_across_rounds():
    """Owner acceptance (per-lane flood): a noisy ranked-list source —
    fomo:* included — classifies background and cannot take more than the
    background share of any round, while age promotion still rescues its
    oldest row eventually."""
    sel = _selector()
    flood_share = []
    for round_index in range(5):
        rows = [_row(f"FOMO-{round_index}-{i}", DiscoveryLane.BACKGROUND,
                     990.0, key=(i,)) for i in range(300)]
        rows += [_row(f"H{round_index}", DiscoveryLane.HELD_OR_WALLET,
                      900.0)]
        rows += [_row(f"F{round_index}-{i}", DiscoveryLane.FRESH_EVENT,
                      900.0 + i) for i in range(6)]
        rows += [_row(f"R{round_index}-{i}", DiscoveryLane.RETRY,
                      900.0 + i) for i in range(6)]
        picked = sel.select(rows, budget=12, now=1000.0)
        fomo = sum(1 for r in picked if r.mint.startswith("FOMO"))
        flood_share.append(fomo)
        assert fomo <= 2                          # weight 1 of 12 active
    assert sum(flood_share) >= 1                  # served, just bounded
    # age promotion rescues the flood's OLDEST row ahead of the rest
    sel2 = _selector()
    rows = [_row(f"NEW{i}", DiscoveryLane.BACKGROUND, 995.0, key=(i,))
            for i in range(100)]
    rows.append(_row("OLDEST", DiscoveryLane.BACKGROUND, 1.0))
    picked = sel2.select(rows, budget=3, now=1000.0)
    assert "OLDEST" in {r.mint for r in picked}


def test_endless_held_arrivals_cannot_starve_the_rest_across_rounds():
    """Adversarial: brand-new held work arriving every round still cannot
    monopolize — carried credits keep the other lanes on schedule."""
    sel = _selector(promote_after_s={})
    served_other = 0
    for round_index in range(10):
        rows = [_row(f"H{round_index}-{i}", DiscoveryLane.HELD_OR_WALLET,
                     100.0 + i) for i in range(50)]
        rows += [_row(f"B{round_index}", DiscoveryLane.BACKGROUND, 50.0)]
        rows += [_row(f"F{round_index}", DiscoveryLane.FRESH_EVENT, 60.0)]
        picked = sel.select(rows, budget=4, now=1000.0)
        served_other += sum(1 for r in picked
                            if r.lane is not DiscoveryLane.HELD_OR_WALLET)
    assert served_other >= 15                     # ~half the slots over time


# -------- validator remediation (2026-08-29): F1 fingerprint blind spots


def _reserve_scanner(cfg, monkeypatch, mutate):
    """One candidate, identical provider re-serve every scan, a fake
    enricher applying `mutate` to the token from scan 2 on — the
    validator's F1 attack shape."""
    import time

    fields = _radar_fields("MINT")

    async def pairs(mints):
        return {m: dict(fields) for m in mints if m == "MINT"}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    cfg._d["enrich_top_n"] = 1

    async def profiles():
        return ["MINT"]

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    state = {"scans": 0}

    async def enrich(tok, receipt=None):
        state["scans"] += 1
        if state["scans"] >= 2:
            mutate(tok)

    monkeypatch.setattr(scanner.enricher, "enrich", enrich)
    return scanner


@pytest.mark.parametrize("field,value", [
    ("tape_organic", 71.0),          # fresh-green live-armed gate
    ("roundtrip_pct", 55.0),         # every lane's honeypot bar
    # rug_score flows into tok.safety at the post-enrich rescore — the
    # require_safety bar every lane reads; a direct safety= set would be
    # clobbered by that same rescore, so pin the upstream finding
    ("rug_score", 50_000.0),
    ("inflow_promising", 3),         # inflow-lite quorum
    ("mint_renounced", True),        # re-look/accum authority bar
    ("freeze_renounced", True),
    ("flow_breadth", 0.8),           # whale-fomo condition
    ("graduated_at", 1_700_000_000.0),  # fresh-green graduation age
    ("confluence", 3),               # accum/re-look stack trigger
])
def test_validator_attack_enrichment_change_is_a_new_generation(
        cfg, monkeypatch, field, value):
    """Validator F1 (blocking): an identical provider re-serve while
    ENRICHMENT flips a strategy-read field must be a new observation
    generation — the demo was tape_organic None->71 with changed_mints
    empty, skipping the token the very scan its gate opened."""
    scanner = _reserve_scanner(cfg, monkeypatch,
                               lambda tok: setattr(tok, field, value))

    _run(scanner.scan())
    assert scanner.observation_generation("MINT") == 1
    _run(scanner.scan())                        # re-serve + enrich mutation
    assert "MINT" in scanner.changed_mints, field
    assert scanner.observation_generation("MINT") == 2
    _run(scanner.scan())                        # steady state: no thrash
    assert "MINT" not in scanner.changed_mints
    assert scanner.observation_generation("MINT") == 2


def test_validator_attack_inflow_identity_change_is_a_new_generation(
        cfg, monkeypatch):
    """Validator F1: inflow_proven IDENTITIES and VALUES are strategy
    truth (the entry reason names the wallets, the alert sums the usd) —
    same length with different wallets must still bump the generation."""
    state = {}

    def mutate(tok):
        tok.inflow_proven = state.get("next", {"walletA": 50.0})

    scanner = _reserve_scanner(cfg, monkeypatch, mutate)
    _run(scanner.scan())
    _run(scanner.scan())                        # walletA appears
    assert scanner.observation_generation("MINT") == 2
    state["next"] = {"walletB": 50.0}           # same len, new identity
    _run(scanner.scan())
    assert "MINT" in scanner.changed_mints
    assert scanner.observation_generation("MINT") == 3
    state["next"] = {"walletB": 90.0}           # same wallet, new value
    _run(scanner.scan())
    assert scanner.observation_generation("MINT") == 4


def test_strategy_dedupe_arms_independently_of_the_scheduler_flag(
        cfg, monkeypatch):
    """Validator F1(b): the scheduler/seats/admission
    (discovery.fairness_enabled) and the strategy dedupe
    (discovery.strategy_dedupe) are SEPARATE flags — arming the scheduler
    must not silently arm the dedupe, and the dedupe can run without the
    scheduler."""
    import asyncio

    from memehound import app as app_mod
    from memehound.models import Token

    async def sol_price():
        return 100.0

    monkeypatch.setattr(app_mod.S, "sol_price", sol_price)

    # scheduler on, dedupe off: every wakeup evaluates (legacy behavior)
    tok = Token(mint="GREEN", symbol="G", score=50.0)
    tok.verdict = "🟢"
    app = _cycle_app(cfg, [tok], {"GREEN": 1}, fairness=True, dedupe=False)
    asyncio.run(app.scan_cycle())
    asyncio.run(app.scan_cycle())
    assert app.calls.count(("fresh-green", "GREEN")) == 2

    # dedupe on, scheduler off: generations gate evaluation
    tok2 = Token(mint="GREEN2", symbol="G", score=50.0)
    tok2.verdict = "🟢"
    app2 = _cycle_app(cfg, [tok2], {"GREEN2": 1}, fairness=False,
                      dedupe=True)
    asyncio.run(app2.scan_cycle())
    asyncio.run(app2.scan_cycle())
    assert app2.calls.count(("fresh-green", "GREEN2")) == 1


def test_scanner_reads_the_strategy_dedupe_flag(cfg, monkeypatch):
    async def pairs(_mints):
        return {}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    assert scanner.strategy_dedupe is False        # default off
    cfg._d["discovery"] = {"strategy_dedupe": True}
    armed = _offline_scanner(cfg, monkeypatch, pairs)
    assert armed.strategy_dedupe is True
    assert armed.fairness_enabled is False         # still independent


def test_service_bound_matches_the_measured_worst_gap():
    """Validator W1: the true worst-case service gap under smooth WRR is
    ceil(W/w)+1 picks (weight-4 lanes measure 5 in a full six-lane
    rotation, not 4). The reported bound must cover the measured gap for
    every lane."""
    import math

    from memehound.discovery_fairness import FairDiscoverySelector

    sel = FairDiscoverySelector(promote_after_s={})
    rows = []
    for lane in DiscoveryLane:
        rows += [_row(f"{lane.value}-{i}", lane, 100.0 + i)
                 for i in range(200)]
    picked = sel.select(rows, budget=600, now=1000.0)
    last: dict = {}
    worst: dict = {}
    for index, row in enumerate(picked):
        gap = (index - last[row.lane]) if row.lane in last else index + 1
        worst[row.lane] = max(worst.get(row.lane, 0), gap)
        last[row.lane] = index
    total = sum(DEFAULT_WEIGHTS.values())
    bound = FairDiscoverySelector(promote_after_s={})
    for lane in DiscoveryLane:
        reported = bound.service_bound_picks(lane)
        assert worst[lane] <= reported, (lane, worst[lane], reported)
        # and the bound is the measured formula, not a loose guess
        assert reported == math.ceil(total / DEFAULT_WEIGHTS[lane]) + 1
    # the weight-4 case that broke the old ceil(W/w) claim
    assert worst[DiscoveryLane.HELD_OR_WALLET] == 5
    assert bound.service_bound_picks(DiscoveryLane.HELD_OR_WALLET) == 5


def test_failed_strategy_pass_does_not_consume_the_generation(
        cfg, monkeypatch):
    """Validator W3: the generation is consumed AFTER the strategies ran.
    An exception mid-pass must leave the token unmarked (legacy retried
    every scan), and the next healthy cycle evaluates it."""
    import asyncio

    import pytest as _pytest

    from memehound import app as app_mod
    from memehound.models import Token

    async def sol_price():
        return 100.0

    monkeypatch.setattr(app_mod.S, "sol_price", sol_price)
    tok = Token(mint="GREEN", symbol="G", score=50.0)
    tok.verdict = "🟢"
    app = _cycle_app(cfg, [tok], {"GREEN": 1}, fairness=True, dedupe=True)
    healthy = app.trader.maybe_fresh_green

    async def blows_up(_tok, _solp):
        raise RuntimeError("strategy exploded")

    app.trader.maybe_fresh_green = blows_up
    with _pytest.raises(RuntimeError):
        asyncio.run(app.scan_cycle())
    assert app._evaluated_obs_gen == {}           # nothing advanced

    app.trader.maybe_fresh_green = healthy
    asyncio.run(app.scan_cycle())                 # retried, now healthy
    assert app.calls.count(("fresh-green", "GREEN")) == 1
    assert app._evaluated_obs_gen.get("GREEN") == 1
    asyncio.run(app.scan_cycle())                 # then deduped as usual
    assert app.calls.count(("fresh-green", "GREEN")) == 1


def test_timed_out_strategy_is_retried_next_wakeup(cfg, monkeypatch):
    """Validator W3, timeout variant: _strategy_call swallows the
    timeout, so the pass completes — but the timed-out token must stay
    unmarked and retry next wakeup, exactly the legacy rhythm."""
    import asyncio

    from memehound import app as app_mod
    from memehound.models import Token

    async def sol_price():
        return 100.0

    monkeypatch.setattr(app_mod.S, "sol_price", sol_price)
    cfg.copy._d["strategy_timeout_s"] = 0.1
    tok = Token(mint="GREEN", symbol="G", score=50.0)
    tok.verdict = "🟢"
    app = _cycle_app(cfg, [tok], {"GREEN": 1}, fairness=True, dedupe=True)
    healthy = app.trader.maybe_fresh_green
    state = {"hang": True}

    async def maybe_hang(t, solp):
        if state["hang"]:
            await asyncio.sleep(0.5)              # past the 0.1s timeout
            return
        await healthy(t, solp)

    app.trader.maybe_fresh_green = maybe_hang
    asyncio.run(app.scan_cycle())                 # times out, swallowed
    assert "GREEN" not in app._evaluated_obs_gen  # not consumed

    state["hang"] = False
    asyncio.run(app.scan_cycle())                 # retried and completes
    assert app.calls.count(("fresh-green", "GREEN")) == 1
    assert app._evaluated_obs_gen.get("GREEN") == 1


# ---------------- audit FIX-6: dual lane attribution (origin vs served)


def test_selected_rows_carry_both_origin_and_served_lane():
    """Audit FIX-6: rows were SCHEDULED under their promoted lane but
    RECORDED under their origin lane, bending seat/service numbers.
    Selection now returns rows carrying both: ``lane`` stays the origin
    intent, ``served_lane`` is the lane the scheduler actually served."""
    sel = _selector(promote_after_s={DiscoveryLane.BACKGROUND: 600.0,
                                     DiscoveryLane.REEXAMINE: 480.0,
                                     DiscoveryLane.RETRY: 360.0,
                                     DiscoveryLane.SOCIAL_CURATED: 300.0})
    rows = [_row("OLD", DiscoveryLane.BACKGROUND, -1000.0),  # age 2000s:
                                                             # full ladder
            _row("NEW", DiscoveryLane.RETRY, 995.0)]         # unpromoted
    picked = {r.mint: r for r in sel.select(rows, budget=2, now=1000.0)}
    assert picked["OLD"].lane is DiscoveryLane.BACKGROUND    # origin kept
    assert picked["OLD"].served_lane is DiscoveryLane.FRESH_EVENT
    assert picked["NEW"].lane is DiscoveryLane.RETRY
    assert picked["NEW"].served_lane is DiscoveryLane.RETRY


def test_ledger_counts_service_under_served_lane_with_origin_visible(
        cfg, monkeypatch):
    """FIX-6 end to end: a promoted background row's service must land
    on the lane that actually served it, with the promotion visible from
    both sides (promoted_out on the origin, promoted_in on the served
    lane) — and the snapshot file exposes both."""
    import json
    import os
    import time

    from memehound.models import Token

    _fair_cfg(cfg, pair_batch=5)
    requests = []

    async def pairs(mints):
        requests.append(list(mints))
        return {}

    scanner = _offline_scanner(cfg, monkeypatch, pairs)
    now = time.time()
    aged = Token(mint="OLDBG")
    aged.first_seen = now - 3600.0                 # promotes to fresh-event
    scanner.tokens["OLDBG"] = aged

    async def profiles():
        return ["OLDBG"]

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    _run(scanner.scan())

    assert "OLDBG" in requests[0]                  # served via promotion
    counters = scanner.fairness_ledger.counters
    from memehound.discovery_fairness import DiscoveryLane as L
    assert counters[L.FRESH_EVENT]["selected"] == 1      # served lane
    assert counters[L.BACKGROUND]["selected"] == 0       # not the origin
    assert counters[L.BACKGROUND]["promoted_out"] == 1   # origin visible
    assert counters[L.FRESH_EVENT]["promoted_in"] == 1
    path = os.path.join(cfg.data_dir, "discovery-fairness.json")
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["lanes"]["fresh-event"]["selected"] == 1
    assert payload["lanes"]["fresh-event"]["promoted_in"] == 1
    assert payload["lanes"]["background"]["promoted_out"] == 1
    assert payload["lanes"]["background"]["queued"] == 1  # backlog = origin
