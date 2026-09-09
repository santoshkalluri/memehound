"""Approved four-group monitoring, independent of buy eligibility and wallets."""
import json
from collections import Counter

from memehound.models import Token

NOW = 1_800_000_000.0


def mint(n):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    value = n + 1000
    return "1" * 30 + alphabet[value // 58] + alphabet[value % 58]


def token(n, *, early=False, trending=False):
    tok = Token(mint(n), first_seen=NOW - (30 if early else 7200),
                seen_at=NOW, chg_m5=20 if trending else 0,
                sources={"profile"})
    return tok


def roster(path, **kw):
    from memehound.opportunity_monitor import OpportunityRoster, RosterSettings
    return OpportunityRoster(path, RosterSettings(**kw))


def fresh(price, now=NOW, **extra):
    return {"price_usd": price, "received_at": now, "event_at": now,
            "status": "fresh", "reasons": [], **extra}


def reconcile(r, tokens, now=NOW, **kw):
    return r.reconcile(tokens, held=set(), mentions={}, watch=set(),
                       trending={}, views={}, now=now, **kw)


def test_200_seats_four_groups_two_balanced_sockets_without_green(tmp_path):
    r = roster(tmp_path)
    recovery = {mint(i): token(i, trending=True) for i in range(120, 170)}
    for tok in recovery.values():
        tok.seen_at = NOW - 20
    r.reconcile(recovery, held=set(), mentions={}, watch=set(), trending={},
                views={m: fresh(1, NOW - 20) for m in recovery}, now=NOW - 20)
    tokens = {mint(i): token(i, early=60 <= i < 120, trending=i < 60)
              for i in range(200)}
    entries = r.reconcile(tokens, held=set(), mentions={}, watch=set(),
                          trending={}, views={m: fresh(.6) for m in recovery},
                          now=NOW)
    assert len(entries) == len({e["mint"] for e in entries}) == 200
    assert Counter(e["group"] for e in entries) == {
        "trending": 60, "early": 60, "recovery": 50, "quiet": 30}
    assert Counter(e["socket_id"] for e in entries) == {0: 100, 1: 100}
    assert all(tokens[e["mint"]].price_usd == 0 for e in entries)
    payload = json.loads((tmp_path / "opportunity-watchlist.json").read_text())
    assert payload["expires_at"] == NOW + 120


def test_no_price_early_admission_and_held_honeypot_exclusions(tmp_path):
    r = roster(tmp_path)
    tokens = {mint(i): token(i, early=True) for i in range(3)}
    tokens[mint(2)].gmgn_is_honeypot = True
    entries = r.reconcile(tokens, held={mint(1)}, mentions={}, watch=set(),
                          trending={}, views={}, now=NOW)
    assert [e["mint"] for e in entries] == [mint(0)]
    assert entries[0]["group"] == "early"


def test_dwell_lending_then_return_capacity_to_early_group(tmp_path):
    r = roster(tmp_path, min_dwell_s=60)
    quiet = {mint(i): token(i) for i in range(200)}
    old = reconcile(r, quiet)
    assert len(old) == 200
    combined = {**quiet, **{mint(i): token(i, early=True)
                           for i in range(200, 260)}}
    assert {e["mint"] for e in reconcile(r, combined, NOW + 30)} == set(quiet)
    later = reconcile(r, combined, NOW + 61)
    assert Counter(e["group"] for e in later)["early"] == 60
    assert len(later) == 200
    events = [json.loads(line) for line in
              (tmp_path / "opportunity-lifecycle.jsonl").read_text().splitlines()]
    assert any(e["event"] == "removed" and e["reason"] == "capacity-replaced"
               for e in events)


def test_trending_dump_transfer_keeps_entry_socket_and_restart_memory(tmp_path):
    r = roster(tmp_path)
    t = token(0, trending=True)
    tokens = {t.mint: t}
    first = r.reconcile(tokens, held=set(), mentions={}, watch=set(),
                        trending={}, views={t.mint: fresh(1)}, now=NOW)[0]
    t.chg_m5 = -30
    t.seen_at = NOW + 15
    dumped = r.reconcile(tokens, held=set(), mentions={}, watch=set(),
                         trending={}, views={t.mint: fresh(.6, NOW + 15)},
                         now=NOW + 15)[0]
    assert dumped["group"] == "recovery"
    assert (dumped["entered_at"], dumped["socket_id"]) == (
        first["entered_at"], first["socket_id"])
    restored = roster(tmp_path)
    recovered_state = reconcile(restored, tokens, NOW + 30)[0]
    assert recovered_state["group"] == "recovery"
    assert recovered_state["entered_at"] == first["entered_at"]


def test_missing_price_does_not_create_dump_or_remove_member(tmp_path):
    r = roster(tmp_path)
    t = token(0, trending=True)
    r.reconcile({t.mint: t}, held=set(), mentions={}, watch=set(), trending={},
                views={t.mint: fresh(1)}, now=NOW)
    t.chg_m5 = -99
    t.seen_at = NOW - 1000
    entries = r.reconcile({t.mint: t}, held=set(), mentions={}, watch=set(),
                          trending={}, views={t.mint: {"status": "stale",
                              "price_usd": .01, "received_at": NOW - 1000}},
                          now=NOW + 30)
    assert entries[0]["group"] == "trending"


def test_stale_trending_source_label_does_not_pin_old_coin(tmp_path):
    r = roster(tmp_path)
    t = token(0)
    t.sources = {"gecko-trend", "gmgn-trending"}
    t.first_seen = NOW - 90_000
    t.seen_at = NOW - 90_000
    assert reconcile(r, {t.mint: t}) == []


def test_hard_exclusion_bypasses_dwell_and_records_reason(tmp_path):
    r = roster(tmp_path)
    t = token(0, early=True)
    reconcile(r, {t.mint: t})
    assert r.reconcile({t.mint: t}, held={t.mint}, mentions={}, watch=set(),
                       trending={}, views={}, now=NOW + 1) == []
    records = [json.loads(line) for line in
               (tmp_path / "opportunity-lifecycle.jsonl").read_text().splitlines()]
    assert records[-1]["reason"] == "position-owned"


def test_bad_restore_does_not_publish_unbounded_or_duplicate_roster(tmp_path):
    (tmp_path / "opportunity-state.json").write_text("{broken")
    r = roster(tmp_path)
    assert len(reconcile(r, {mint(0): token(0, early=True)})) == 1
    assert r.health()["restore_errors"] == 1


def test_early_coin_trends_from_own_price_without_canonical_or_wallet_signal(tmp_path):
    r = roster(tmp_path)
    tok = token(0, early=True)
    tok.seen_at = 0
    tokens = {tok.mint: tok}
    r.reconcile(tokens, held=set(), mentions={}, watch=set(), trending={},
                views={tok.mint: fresh(1)}, now=NOW)
    moved = r.reconcile(tokens, held=set(), mentions={}, watch=set(), trending={},
                         views={tok.mint: fresh(1.2, NOW + 15, high_120s=1.2)},
                         now=NOW + 15)
    assert moved[0]["group"] == "trending"
    dumped = r.reconcile(tokens, held=set(), mentions={}, watch=set(), trending={},
                          views={tok.mint: fresh(.8, NOW + 30, high_120s=1.5)},
                          now=NOW + 30)
    assert dumped[0]["group"] == "recovery"
    assert r.memory[tok.mint]["peak_price"] == 1.5


def test_gradual_five_minute_move_does_not_require_a_sudden_tick(tmp_path):
    r = roster(tmp_path)
    tok = token(0, early=True)
    tok.seen_at = 0
    tokens = {tok.mint: tok}
    reconcile(r, tokens)
    hints = []
    for second in range(301):
        view = {tok.mint: fresh(1 + .11 * second / 300, NOW + second)}
        hints.extend(r.record_views(tokens, view, now=NOW + second).values())
    entries = reconcile(r, tokens, NOW + 300)
    assert entries[0]["group"] == "trending"
    assert "trend-emerging" in hints
    assert len(r.memory[tok.mint]["recent_prices"]) <= 301


def test_confirmed_token_extension_trap_releases_slot(tmp_path):
    r = roster(tmp_path)
    tok = token(0, early=True)
    reconcile(r, {tok.mint: tok})
    tok.t22_traps = ["t22:permanent-delegate"]
    assert reconcile(r, {tok.mint: tok}, NOW + 1) == []
    assert r.health()["removals"]["confirmed-token-trap"] == 1
