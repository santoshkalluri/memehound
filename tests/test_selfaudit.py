"""The nightly self-auditor must fire on a real fault and stay quiet on a
healthy book — both halves, or it is decoration.

Two bugs in 2026 survived for weeks because nothing compared our numbers to
an outside source: the month-long entry-pricing bug (booked entries ran 7-13%
under the leader's own on-chain fill) and the bag-staleness bug (56% of bag
value on prints over six hours old; AFAO shown at $77.44, worth $0.10). Each
test below seeds exactly one of those failure shapes into a fixture and
asserts the alarm fires with the number attached, then re-runs the same check
on a clean fixture and asserts silence. A checker that cannot be made to
alarm is not a checker.
"""
import json
import os
import sqlite3
import time

import pytest

from memehound import selfaudit


# --------------------------------------------------------------------------
# fixture builders
# --------------------------------------------------------------------------

NOW = 1785980000.0
LEADER = "AAAAAAwalletzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"


def _write_jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _write_json(path, blob):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(blob, fh)


def _events_db(path, rows):
    """A minimal stand-in for data/memehound.db carrying wallet BUY events."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("""create table events (
        id integer primary key autoincrement, t real not null,
        stage text not null, action text not null, decision text,
        reason text, mint text, symbol text, wallet text, side text,
        mode text, payload_json text not null)""")
    for row in rows:
        con.execute(
            "insert into events (t, stage, action, mint, wallet, side, "
            "payload_json) values (?,?,?,?,?,?,?)",
            (row["t"], "wallet", "event", row["mint"], row["wallet"], "BUY",
             json.dumps({"evidence": {
                 "sig": row.get("sig", "sig" + row["mint"]),
                 "sol_amount": row["sol_amount"],
                 "token_amount": row["token_amount"]}})))
    con.commit()
    con.close()


def entry_fixture(tmp_path, *, overpay_pct=0.0, n=25):
    """n era-2 copy entries whose booked price sits `overpay_pct` above the
    leader's actual chain fill. 0.0 = we booked exactly what the leader paid.

    Each open row implies its own SOL price (qty * price / sol = $100), which
    is how the real check converts the leader's SOL-denominated fill to USD —
    the rate never comes from a feed, so the comparison cannot be blamed on a
    different SOL price.
    """
    data = str(tmp_path)
    opens, events = [], []
    booked = 0.1
    fill_usd = booked / (1.0 + overpay_pct / 100.0)
    for i in range(n):
        mint = f"MINT{i:04d}"
        stamp = NOW - 3600.0 - i
        opens.append({"t": stamp, "kind": "open", "pricing_era": 2,
                      "mint": mint, "symbol": f"S{i}", "sol": 1.0,
                      "qty": 1000.0, "price": booked,
                      "reason": "copy:AAAAAA", "mode": "PAPER"})
        # leader's fill, in SOL per token, at $100/SOL
        events.append({"t": stamp - 4.0, "mint": mint, "wallet": LEADER,
                       "sol_amount": 1.0,
                       "token_amount": 1.0 / (fill_usd / 100.0)})
    _write_jsonl(os.path.join(data, "ledger.jsonl"), opens)
    _events_db(os.path.join(data, "memehound.db"), events)
    return data


def book_fixture(tmp_path, *, bag_mark=0.001, bag_age_s=60.0,
                 bag_qty=1000.0, position_mark=0.002):
    """A trader_state with one open position and one bag."""
    data = str(tmp_path)
    state = {
        "day": time.strftime("%Y-%m-%d", time.localtime(NOW)),
        "day_realized_usd": 0.0,
        "positions": {
            "POSMINT": {"mint": "POSMINT", "symbol": "POS", "qty": 1000.0,
                        "opened": NOW - 7200.0, "entry_price": 0.002,
                        "sol_in": 0.02, "usd_in": 2.0,
                        "path": [[NOW - 60.0, position_mark]],
                        "evidence": {}},
        },
        "micro_bags": {
            "BAGMINT": {"mint": "BAGMINT", "symbol": "BAG", "qty": bag_qty,
                        "entry_price": 0.001, "keep_px": 0.001,
                        "peak": 0.001, "last_px": bag_mark,
                        "last_px_t": NOW - bag_age_s, "t": NOW - 86400.0,
                        "from": "momentum-fade", "route": "alive"},
        },
    }
    _write_json(os.path.join(data, "trader_state.json"), state)
    _write_jsonl(os.path.join(data, "ledger.jsonl"), [
        {"t": NOW - 7200.0, "kind": "open", "pricing_era": 2,
         "mint": "POSMINT", "symbol": "POS", "sol": 1.0, "qty": 1000.0,
         "price": 0.002, "reason": "copy:AAAAAA"},
        {"t": NOW - 86400.0, "kind": "bag_kept", "pricing_era": 2,
         "mint": "BAGMINT", "symbol": "BAG", "qty": bag_qty,
         "price": 0.001, "exit_reason": "momentum-fade", "bag_kind": "micro"},
    ])
    return data, state


def counter_fixture(tmp_path):
    """Stores that all reconcile, ready to be broken one at a time."""
    data, state = book_fixture(tmp_path)
    _write_json(os.path.join(data, "tracked.json"),
                {"W1": {"wallet": "W1"}, "W2": {"wallet": "W2"}})
    _write_json(os.path.join(data, "graded.json"), {
        "W1": {"wallet": "W1", "passed": True, "closed_trades": 5,
               "win_rate": 0.8, "net_sol": 3.0, "median_hold_min": 40.0},
        "W2": {"wallet": "W2", "passed": True, "closed_trades": 5,
               "win_rate": 0.7, "net_sol": 2.0, "median_hold_min": 30.0},
    })
    _write_json(os.path.join(data, "sensors.json"), {"S1": {"wallet": "S1"}})
    _write_json(os.path.join(data, "watch-tier.json"),
                {"ts": NOW, "watch": ["V1", "V2", "V3"]})
    _write_json(os.path.join(data, "radar.json"), {"t": NOW, "rows": []})
    return data, state


def experiment_fixture(tmp_path, *, started_h_ago=48.0, silent=False,
                       lopsided=False):
    data = str(tmp_path)
    started = NOW - started_h_ago * 3600.0
    for name, filename in selfaudit.CLOCK_FILES.items():
        if name == "relook-ab":
            _write_json(os.path.join(data, filename),
                        {"started_at": started, "verdict_days": 30})
        else:
            _write_json(os.path.join(data, filename), {})
    rows = []
    if not silent:
        a_n, b_n = (2, 30) if lopsided else (16, 16)
        for i in range(a_n):
            rows.append({"t": NOW - 3600.0, "kind": "open", "mint": f"A{i}",
                         "relook_arm": "a"})
        for i in range(b_n):
            rows.append({"t": NOW - 3600.0, "kind": "open", "mint": f"B{i}",
                         "relook_arm": "b"})
    _write_jsonl(os.path.join(data, "ledger.jsonl"), rows or [
        {"t": NOW - 3600.0, "kind": "open", "mint": "X", "reason": "copy:Z"}])
    return data


# --------------------------------------------------------------------------
# 1. ENTRY PRICE TRUTH — the comparison that exposed the month-long bug
# --------------------------------------------------------------------------

def _entry_check(data):
    rows = selfaudit.ledger_rows(data)
    con = selfaudit.open_events_db(data)
    try:
        return selfaudit.check_entry_price_truth(rows, con, NOW)
    finally:
        if con is not None:
            con.close()


@pytest.mark.parametrize("overpay", [12.0, -11.0])
def test_entry_price_truth_alarms_on_a_wrong_booked_price(tmp_path, overpay):
    """A booked entry that sits 12% off the leader's own chain fill is the
    exact shape of the month-long bug (copy ran -6.6%, convergence -11.8%).
    The alarm must carry the number and the sample."""
    data = entry_fixture(tmp_path, overpay_pct=overpay)
    chk = _entry_check(data)
    assert chk.alarm, chk.result
    assert chk.ok
    assert "n=25" in chk.sample
    assert f"{selfaudit.ENTRY_GAP_TOL_PCT:.1f}%" in chk.tolerance
    # the alarm text names the gap and its sample, never a bare "problem"
    assert "entry gap" in chk.alarm_text and "n=25" in chk.alarm_text
    assert abs(chk.detail["median_gap_pct"] - overpay) < 0.5
    assert chk.evidence and "leader fill" in chk.evidence[0]


def test_entry_price_truth_is_quiet_when_we_book_what_the_leader_paid(tmp_path):
    data = entry_fixture(tmp_path, overpay_pct=0.0)
    chk = _entry_check(data)
    assert not chk.alarm and chk.ok
    assert abs(chk.detail["median_gap_pct"]) < 0.01


def test_entry_price_truth_refuses_to_pass_on_too_small_a_sample(tmp_path):
    """An unmeasured pass must never look like a measured one."""
    data = entry_fixture(tmp_path, overpay_pct=40.0, n=3)
    chk = _entry_check(data)
    assert not chk.alarm
    assert not chk.ok
    assert "NOT RUN" in chk.result


def test_entry_price_truth_ignores_a_stranger_buying_the_same_coin(tmp_path):
    """A copy entry names its leader in `reason` (`copy:XXXXXX`). Matching on
    mint alone would compare us against whoever happened to buy the same coin
    in the same minute."""
    data = entry_fixture(tmp_path, overpay_pct=0.0, n=25)
    con = sqlite3.connect(os.path.join(data, "memehound.db"))
    con.execute("update events set wallet='ZZZZZZstranger'")
    con.commit()
    con.close()
    chk = _entry_check(data)
    assert not chk.ok and "NOT RUN" in chk.result
    assert chk.detail["matched"] == 0


# --------------------------------------------------------------------------
# 2. MARK TRUTH — the comparison that exposed the bag-staleness bug
# --------------------------------------------------------------------------

def test_mark_truth_alarms_on_the_afao_shape(tmp_path):
    """AFAO: shown at $77.44 on $6.16 of liquidity, actually worth $0.10.
    The thin pool nominates it; the router convicts it. The report must name
    the count AND the dollars that are not there."""
    _data, state = book_fixture(tmp_path, bag_mark=0.0774, bag_qty=1000.0)
    chk = selfaudit.check_mark_truth(
        state, quotes={"BAGMINT": 0.0774, "POSMINT": 0.002},
        liquidity={"BAGMINT": 6.16, "POSMINT": 50000.0}, now=NOW,
        routed={"BAGMINT": 0.10})
    assert chk.alarm
    assert chk.detail["ghost_marks"] == 1
    assert chk.detail["ghost_marked_usd"] == pytest.approx(77.4)
    assert chk.detail["ghost_routable_usd"] == pytest.approx(0.10)
    assert chk.detail["ghost_shortfall_usd"] == pytest.approx(77.3)
    assert "ghost marks" in chk.alarm_text and "$77" in chk.alarm_text
    assert any("6.16" in e and "$0.1" in e for e in chk.evidence)


def test_mark_truth_alarms_when_the_router_will_not_sell_at_any_size(tmp_path):
    _data, state = book_fixture(tmp_path, bag_mark=0.08)
    chk = selfaudit.check_mark_truth(
        state, quotes={"POSMINT": 0.002}, liquidity={"POSMINT": 50000.0},
        now=NOW, routed={"BAGMINT": None})
    assert chk.alarm
    assert any("will not sell it at any size" in e for e in chk.evidence)
    assert chk.detail["ghost_routable_usd"] == 0.0


def test_a_thin_pool_alone_never_convicts_a_mark(tmp_path):
    """The regression that made this rule: a literal liquidity floor flagged
    48 of 74 live holdings on 2026-08-05, nearly all curve-phase coins whose
    $0 DexScreener reading means 'no pool reserve yet', not 'no market'. If
    the router honours the mark, the mark is real."""
    _data, state = book_fixture(tmp_path, bag_mark=0.08, bag_qty=1000.0)
    chk = selfaudit.check_mark_truth(
        state, quotes={"BAGMINT": 0.08, "POSMINT": 0.002},
        liquidity={"BAGMINT": 0.0, "POSMINT": 50000.0}, now=NOW,
        routed={"BAGMINT": 79.0})
    assert not chk.alarm
    assert chk.detail["suspect_marks"] == 1      # nominated...
    assert chk.detail["ghost_marks"] == 0        # ...and cleared


def test_no_mark_is_convicted_while_jupiter_is_unreachable(tmp_path):
    """'unknown' is never booked as 'dead' — the same rule the bag sweep and
    the position reaper obey, because the same -100% is on the table."""
    _data, state = book_fixture(tmp_path, bag_mark=0.08)
    chk = selfaudit.check_mark_truth(
        state, quotes={"POSMINT": 0.002}, liquidity={"POSMINT": 50000.0},
        now=NOW, routed={"BAGMINT": None}, jupiter_up=False)
    assert not chk.alarm
    assert chk.detail["ghost_marks"] == 0
    assert not chk.ok
    assert "Jupiter unreachable" in chk.result


def test_mark_truth_alarms_when_our_mark_drifts_from_a_fresh_quote(tmp_path):
    """The stored mark and a quote fetched tonight must agree."""
    _data, state = book_fixture(tmp_path, bag_mark=0.001)
    quotes = {"BAGMINT": 0.0002, "POSMINT": 0.0004}   # our marks run 5x rich
    liq = {"BAGMINT": 40000.0, "POSMINT": 50000.0}
    chk = selfaudit.check_mark_truth(state, quotes, liq, NOW)
    # only two holdings, below the n floor for the median test, so the gap
    # cannot alarm - but it must be reported, not silently passed
    assert not chk.ok
    assert "NOT RUN" in chk.result


def test_mark_truth_median_gap_alarms_with_enough_samples(tmp_path):
    state = {"positions": {}, "micro_bags": {}}
    for i in range(8):
        state["micro_bags"][f"M{i}"] = {
            "mint": f"M{i}", "symbol": f"S{i}", "qty": 1000.0,
            "last_px": 0.01, "last_px_t": NOW - 60.0, "t": NOW - 3600.0}
    quotes = {f"M{i}": 0.005 for i in range(8)}       # marks are 100% rich
    liq = {f"M{i}": 90000.0 for i in range(8)}
    chk = selfaudit.check_mark_truth(state, quotes, liq, NOW)
    assert chk.alarm
    assert chk.detail["median_gap_pct"] == pytest.approx(100.0)
    assert "mark gap" in chk.alarm_text


def test_mark_truth_is_quiet_on_a_healthy_book(tmp_path):
    _data, state = book_fixture(tmp_path, bag_mark=0.001)
    chk = selfaudit.check_mark_truth(
        state, quotes={"BAGMINT": 0.001, "POSMINT": 0.002},
        liquidity={"BAGMINT": 40000.0, "POSMINT": 50000.0}, now=NOW)
    assert not chk.alarm
    assert chk.detail["ghost_marks"] == 0
    assert chk.detail["suspect_marks"] == 0     # deep pools, live quotes


def test_a_suspect_mark_left_unprobed_is_reported_not_passed(tmp_path):
    """Running out of probes must not read as a clean bill of health."""
    _data, state = book_fixture(tmp_path, bag_mark=0.08)
    chk = selfaudit.check_mark_truth(
        state, quotes={"POSMINT": 0.002}, liquidity={"POSMINT": 50000.0},
        now=NOW, routed={})
    assert not chk.alarm
    assert chk.detail["unverified"] == 1
    assert "not verified" in chk.result


def test_mark_truth_will_not_pass_without_quotes(tmp_path):
    _data, state = book_fixture(tmp_path)
    chk = selfaudit.check_mark_truth(state, None, None, NOW)
    assert not chk.alarm and not chk.ok and "NOT RUN" in chk.result


def test_dust_bags_are_not_quoted_but_are_still_weighed(tmp_path):
    """Quoting all 258 live bags costs 258 calls to price a few dollars, so
    the network sample has a floor. The floor must ration the QUOTES only —
    a check that weighs the book by value has to see every bag, or dust
    becomes a place for value to hide."""
    _data, state = book_fixture(tmp_path, bag_mark=1e-9, bag_qty=1.0)
    quoted = selfaudit.marked_holdings(state, NOW,
                                       selfaudit.BAG_MIN_VALUE_USD)
    assert [h["kind"] for h in quoted] == ["position"]
    weighed = selfaudit.marked_holdings(state, NOW)
    assert sorted(h["kind"] for h in weighed) == ["bag", "position"]


# --------------------------------------------------------------------------
# 3. LEDGER RECOMPUTE
# --------------------------------------------------------------------------

def test_ledger_recompute_alarms_on_a_broken_accumulator(tmp_path):
    """The RAM counter and the raw rows must agree beyond the known rounding
    drift (journal() rounds pnl_usd, the accumulator adds unrounded)."""
    data = str(tmp_path)
    today = time.strftime("%Y-%m-%d", time.localtime(NOW))
    _write_jsonl(os.path.join(data, "ledger.jsonl"), [
        {"t": NOW - 600.0, "kind": "close", "pricing_era": 2, "mint": "M1",
         "fraction": 1.0, "pnl_usd": 5.0, "reason": "take-profit"},
        {"t": NOW - 300.0, "kind": "close", "pricing_era": 2, "mint": "M2",
         "fraction": 1.0, "pnl_usd": -2.0, "reason": "stop"},
    ])
    _write_json(os.path.join(data, "trader_state.json"),
                {"day": today, "day_realized_usd": 53.0,   # truth is 3.0
                 "positions": {}, "micro_bags": {}})
    state = selfaudit.load_state(data)
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_ledger_recompute(data, rows, state, NOW)
    assert chk.alarm
    assert chk.detail["recomputed"]["day_usd"] == pytest.approx(3.0)
    assert any("day_realized_usd" in e for e in chk.evidence)
    assert "P&L mismatch" in chk.alarm_text


def test_ledger_recompute_tolerates_the_known_rounding_drift(tmp_path):
    data = str(tmp_path)
    today = time.strftime("%Y-%m-%d", time.localtime(NOW))
    _write_jsonl(os.path.join(data, "ledger.jsonl"), [
        {"t": NOW - 600.0, "kind": "close", "pricing_era": 2, "mint": "M1",
         "fraction": 1.0, "pnl_usd": 5.0, "reason": "take-profit"},
    ])
    _write_json(os.path.join(data, "trader_state.json"),
                {"day": today, "day_realized_usd": 5.004,
                 "positions": {}, "micro_bags": {}})
    state = selfaudit.load_state(data)
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_ledger_recompute(data, rows, state, NOW)
    assert not chk.alarm, chk.evidence


def test_trap_ledger_generations_are_never_summed_but_are_reported(tmp_path):
    """`ledger.jsonl.pre-wynn-remove-*` alone holds +$23,388 of closes that no
    production reader counts. Summing it would be a $23k error; hiding it
    would let the next person rediscover it with a calculator."""
    data = str(tmp_path)
    _write_jsonl(os.path.join(data, "ledger.jsonl"), [
        {"t": NOW - 600.0, "kind": "close", "pricing_era": 2, "mint": "M1",
         "fraction": 1.0, "pnl_usd": 5.0, "reason": "take-profit"}])
    _write_jsonl(os.path.join(data, "ledger.jsonl.20260701120000"), [
        {"t": NOW - 90000.0, "kind": "close", "mint": "M0",
         "fraction": 1.0, "pnl_usd": 1.0, "reason": "take-profit"}])
    _write_jsonl(os.path.join(data, "ledger.jsonl.pre-wynn-remove-2026"), [
        {"t": NOW - 900000.0, "kind": "close", "mint": "MX",
         "fraction": 1.0, "pnl_usd": 23388.0, "reason": "take-profit"}])
    rows = selfaudit.ledger_rows(data)
    assert sum(1 for r in rows if r.get("kind") == "close") == 2
    mine = selfaudit.recompute_pnl(rows, NOW)
    assert mine["lifetime_usd"] == pytest.approx(6.0)
    excluded = selfaudit.excluded_ledger_files(data)
    assert [e["file"] for e in excluded] == ["ledger.jsonl.pre-wynn-remove-2026"]
    assert excluded[0]["pnl_usd"] == pytest.approx(23388.0)


def test_lane_recompute_joins_a_close_to_the_open_it_retires(tmp_path):
    rows = [
        {"t": NOW - 900.0, "kind": "open", "mint": "M1",
         "reason": "copy:ABCDEF"},
        {"t": NOW - 800.0, "kind": "close", "mint": "M1", "fraction": 1.0,
         "pnl_usd": 4.0},
        {"t": NOW - 700.0, "kind": "open", "mint": "M1",
         "reason": "convergence"},
        {"t": NOW - 600.0, "kind": "close", "mint": "M1", "fraction": 1.0,
         "pnl_usd": -1.0},
    ]
    lanes = selfaudit.recompute_lanes(rows, NOW)
    assert lanes["copy"]["pnl_usd"] == pytest.approx(4.0)
    assert lanes["convergence"]["pnl_usd"] == pytest.approx(-1.0)


# --------------------------------------------------------------------------
# 4. COUNTER TRUTH — the `c 744` class
# --------------------------------------------------------------------------

def test_counter_truth_is_quiet_when_every_count_reconciles(tmp_path):
    data, state = counter_fixture(tmp_path)
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_counter_truth(data, state, rows)
    assert not chk.alarm, chk.evidence
    assert "all 6 counters reconcile" in chk.result


def test_counter_truth_alarms_on_a_position_the_ledger_never_saw(tmp_path):
    data, state = counter_fixture(tmp_path)
    state["positions"]["PHANTOM"] = {"mint": "PHANTOM", "symbol": "GHOST",
                                     "qty": 1.0, "opened": NOW - 60.0,
                                     "path": [[NOW - 60.0, 0.1]]}
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_counter_truth(data, state, rows)
    assert chk.alarm
    assert any("no `open` row" in e for e in chk.evidence)
    assert "counter mismatch" in chk.alarm_text


def test_counter_truth_alarms_on_a_bag_the_ledger_never_saw(tmp_path):
    data, state = counter_fixture(tmp_path)
    state["micro_bags"]["PHANTOM"] = {"mint": "PHANTOM", "symbol": "GHOST",
                                      "qty": 1.0, "last_px": 0.1,
                                      "last_px_t": NOW, "t": NOW - 10.0}
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_counter_truth(data, state, rows)
    assert chk.alarm
    assert any("no `bag_kept` row" in e for e in chk.evidence)


def test_counter_truth_alarms_when_the_watch_tier_double_counts(tmp_path):
    """The `c 744` shape: a count inflated by wallets it should not hold."""
    data, state = counter_fixture(tmp_path)
    _write_json(os.path.join(data, "watch-tier.json"),
                {"ts": NOW, "watch": ["V1", "V1", "W1"]})
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_counter_truth(data, state, rows)
    assert chk.alarm
    assert any("duplicate" in e for e in chk.evidence)
    assert any("BOTH" in e for e in chk.evidence)


def test_counter_truth_alarms_when_the_roster_is_over_its_cap(tmp_path):
    data, state = counter_fixture(tmp_path)

    class _Scout:
        max_wallets = 1

    class _Cfg:
        scout = _Scout()

    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_counter_truth(data, state, rows, _Cfg())
    assert chk.alarm
    assert any("over the configured cap" in e for e in chk.evidence)


def test_counter_truth_alarms_when_a_roster_record_is_mislabelled(tmp_path):
    data, state = counter_fixture(tmp_path)
    _write_json(os.path.join(data, "tracked.json"),
                {"W1": {"wallet": "SOMEONE-ELSE"}, "W2": {"wallet": "W2"}})
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_counter_truth(data, state, rows)
    assert chk.alarm
    assert any("does not match their key" in e for e in chk.evidence)


def test_counter_truth_names_the_744_shape_even_when_quiet(tmp_path):
    """The note must survive a clean run — it is what makes the next 744
    recognisable at a glance."""
    data, state = counter_fixture(tmp_path)
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_counter_truth(data, state, rows)
    assert any("c 744" in e for e in chk.evidence)


def test_partial_closes_do_not_read_as_a_sold_position(tmp_path):
    """A close's `fraction` applies to what is LEFT, not to the original size.
    0.25 then 0.5 then 0.25 leaves 28.1% of the position — summing the
    fractions to 1.0 would report three ordinary trims as a phantom."""
    positions = {"M1": {"symbol": "S", "opened": NOW - 9000.0, "qty": 281.25}}
    rows = [
        {"t": NOW - 9000.0, "kind": "open", "mint": "M1"},
        {"t": NOW - 8000.0, "kind": "close", "mint": "M1", "fraction": 0.25},
        {"t": NOW - 7000.0, "kind": "close", "mint": "M1", "fraction": 0.5},
        {"t": NOW - 6000.0, "kind": "close", "mint": "M1", "fraction": 0.25},
    ]
    sold, missing = selfaudit._reconcile_positions(positions, rows)
    assert sold == [] and missing == []
    rows.append({"t": NOW - 5000.0, "kind": "close", "mint": "M1",
                 "fraction": 1.0})
    sold, _missing = selfaudit._reconcile_positions(positions, rows)
    assert len(sold) == 1


# --------------------------------------------------------------------------
# 5. STALENESS
# --------------------------------------------------------------------------

def test_staleness_alarms_when_value_rests_on_an_old_print(tmp_path):
    """The 2026-08-05 shape: 56% of bag value on prints over six hours old,
    the top one 21 hours stale. Weighted by value, not by count."""
    _data, state = book_fixture(tmp_path, bag_mark=0.05, bag_qty=1000.0,
                                bag_age_s=21 * 3600.0)
    chk = selfaudit.check_staleness(state, NOW)
    assert chk.alarm
    assert chk.detail["stale_holdings"] == 1
    assert chk.detail["stale_share_of_value"] > 0.9
    assert any("21.0h old" in e for e in chk.evidence)
    assert "stale marks" in chk.alarm_text


def test_staleness_is_quiet_on_fresh_prints(tmp_path):
    _data, state = book_fixture(tmp_path, bag_mark=0.05, bag_age_s=120.0)
    chk = selfaudit.check_staleness(state, NOW)
    assert not chk.alarm
    assert chk.detail["stale_share_of_value"] == 0.0


def test_staleness_counts_a_never_priced_holding_as_at_risk(tmp_path):
    """A position with no print at all is worse than a stale one, not better."""
    _data, state = book_fixture(tmp_path, bag_mark=0.05)
    state["positions"]["POSMINT"]["path"] = []
    state["positions"]["POSMINT"]["qty"] = 1000.0
    chk = selfaudit.check_staleness(state, NOW)
    assert chk.detail["unpriced_holdings"] == 1


def test_staleness_is_judged_by_dollars_not_by_count(tmp_path):
    """200 stale dust bags worth a cent each must not outvote one fresh $500
    position — and the same 200 bags at $2 each MUST, because then it is real
    money resting on 30-hour-old prints. The count is identical in both; only
    the dollars differ, and only the dollars decide."""
    def _book(bag_px):
        state = {"positions": {"BIG": {"mint": "BIG", "symbol": "BIG",
                                       "qty": 1000.0, "usd_in": 500.0,
                                       "path": [[NOW - 60.0, 0.5]]}},
                 "micro_bags": {}}
        for i in range(200):
            state["micro_bags"][f"D{i}"] = {
                "mint": f"D{i}", "symbol": "D", "qty": 1000.0,
                "last_px": bag_px, "entry_price": bag_px,
                "last_px_t": NOW - 30 * 3600.0, "t": NOW - 90000.0}
        return state

    dust = selfaudit.check_staleness(_book(1e-5), NOW)     # $2 of dust total
    assert dust.detail["stale_holdings"] == 200
    assert not dust.alarm
    assert dust.detail["stale_share_of_value"] < 0.01

    real = selfaudit.check_staleness(_book(2e-3), NOW)     # $400 of bags
    assert real.detail["stale_holdings"] == 200
    assert real.alarm
    assert real.detail["stale_share_of_value"] > 0.4


# --------------------------------------------------------------------------
# 6. EXPERIMENT INTEGRITY
# --------------------------------------------------------------------------

def test_experiment_integrity_alarms_on_a_silent_experiment(tmp_path):
    """A silent experiment looks exactly like a healthy one from outside.
    That is the whole reason this check exists."""
    data = experiment_fixture(tmp_path, silent=True)
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_experiment_integrity(data, rows, {}, NOW)
    assert chk.alarm
    assert any("NEVER landed a stamp" in e for e in chk.evidence)
    assert "experiment fault" in chk.alarm_text


def test_experiment_integrity_alarms_on_lopsided_arms(tmp_path):
    data = experiment_fixture(tmp_path, lopsided=True)
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_experiment_integrity(data, rows, {}, NOW)
    assert chk.alarm
    assert any("lopsided" in e for e in chk.evidence)
    assert any("6%" in e or "under the 35% floor" in e for e in chk.evidence)


def test_experiment_integrity_alarms_on_an_overdue_verdict(tmp_path):
    data = experiment_fixture(tmp_path, started_h_ago=20 * 24.0)
    _write_json(os.path.join(data, "relook-ab-started.json"),
                {"started_at": NOW - 20 * 86400.0, "verdict_days": 7})
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_experiment_integrity(data, rows, {}, NOW)
    assert chk.alarm
    assert any("verdict was due" in e for e in chk.evidence)


def test_experiment_integrity_is_quiet_on_a_healthy_experiment(tmp_path):
    data = experiment_fixture(tmp_path)
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_experiment_integrity(data, rows, {}, NOW)
    assert not chk.alarm, chk.evidence
    exp = {e["experiment"]: e for e in chk.detail["experiments"]}
    assert exp["relook-ab"]["arms"] == {"a": 16, "b": 16}
    assert exp["ag-stamps"]["state"] == "not started"


def test_a_record_only_stamp_counts_as_landed_when_it_is_on_an_entry(tmp_path):
    data = experiment_fixture(tmp_path, silent=True)
    _write_json(os.path.join(data, "x-first-started.json"),
                {"started_at": NOW - 10 * 3600.0, "verdict_days": 7})
    state = {"positions": {"M1": {"opened": NOW - 3600.0,
                                  "evidence": {"x_first": {"hit": True}}}}}
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_experiment_integrity(data, rows, state, NOW)
    assert not any("x-first" in e for e in chk.evidence), chk.evidence

    # ...and an evidence card whose stamp is present but EMPTY has not landed
    state["positions"]["M1"]["evidence"]["x_first"] = None
    chk = selfaudit.check_experiment_integrity(data, rows, state, NOW)
    assert any("x-first" in e and "NEVER" in e for e in chk.evidence)


def test_a_stamp_on_a_closed_entry_still_counts_as_landed(tmp_path):
    """The false alarm this check shipped with, pinned.

    On 2026-08-05 the first run declared x-first 'has NEVER landed a stamp'
    after 32 hours. It had stamped two entries four hours earlier — both had
    since closed, and the check was only reading open positions. Absence in
    the one place you happened to look is not absence, and an auditor that
    cries wolf gets muted, which costs more than the check is worth.
    """
    data = experiment_fixture(tmp_path, silent=True)
    _write_json(os.path.join(data, "x-first-started.json"),
                {"started_at": NOW - 32 * 3600.0, "verdict_days": 7})
    state = {"positions": {"OPEN1": {"opened": NOW - 600.0, "evidence": {}}},
             "closed": [{"symbol": "Smokey", "opened": NOW - 4 * 3600.0,
                         "evidence": {"x_first": {"x_first": True,
                                                  "handle": "bitecong"}}}]}
    rows = selfaudit.ledger_rows(data)
    chk = selfaudit.check_experiment_integrity(data, rows, state, NOW)
    assert not any("x-first" in e for e in chk.evidence), chk.evidence
    exp = {e["experiment"]: e for e in chk.detail["experiments"]}
    assert exp["x-first"]["stamped_entries"] == 1
    assert exp["x-first"]["entries_inspected"] == 2


# --------------------------------------------------------------------------
# the run, the one-line summary, and the brief
# --------------------------------------------------------------------------

def test_run_audit_on_a_clean_book_reports_ok(tmp_path):
    data, state = counter_fixture(tmp_path)
    for filename in selfaudit.CLOCK_FILES.values():
        _write_json(os.path.join(data, filename), {})
    # rule every registered experiment: this test is about the clean BOOK;
    # the registry check has its own suite (test_experiments.py)
    from memehound import experiments
    for exp in experiments.ACTIVE:
        experiments.record_verdict(data, exp["name"], "clean-book fixture",
                                   now=NOW)
    report = selfaudit.run_audit(
        data, now=NOW,
        quotes={"BAGMINT": 0.001, "POSMINT": 0.002},
        liquidity={"BAGMINT": 40000.0, "POSMINT": 50000.0})
    assert report["alarms"] == 0
    assert report["summary"].startswith("OK")
    # checks that could not run must be named, never silently counted as pass
    assert "entry_price_truth" in report["not_run"]


def test_summary_line_names_the_number_and_its_sample():
    checks = [
        selfaudit.Check(name="entry_price_truth", title="", claim="",
                        source="", alarm=True,
                        alarm_text="entry gap 11% (n=40)"),
        selfaudit.Check(name="mark_truth", title="", claim="", source="",
                        alarm=True, alarm_text="3 ghost marks $84"),
    ]
    assert selfaudit.summary_line(checks) == (
        "2 ALARMS — entry gap 11% (n=40) · 3 ghost marks $84")
    one = [checks[0]]
    assert selfaudit.summary_line(one).startswith("1 ALARM — ")
    clean = [selfaudit.Check(name="x", title="", claim="", source="")]
    assert selfaudit.summary_line(clean) == "OK"


def test_a_check_that_could_not_run_never_reads_as_a_clean_pass():
    blocked = [selfaudit.Check(name="mark_truth", title="", claim="",
                               source="", ok=False)]
    assert "could not run" in selfaudit.summary_line(blocked)


def test_brief_line_reports_missing_stale_and_healthy_reports(tmp_path):
    data = str(tmp_path)
    assert selfaudit.brief_line(data, NOW) == "**self-audit**: no report"

    report = {"t": NOW - 3600.0, "date": "2026-08-05", "summary": "OK",
              "alarms": 0, "checks": []}
    selfaudit.write_report(data, report)
    assert selfaudit.brief_line(data, NOW) == "**self-audit**: OK"

    report["t"] = NOW - 5 * 86400.0
    selfaudit.write_report(data, report)
    line = selfaudit.brief_line(data, NOW)
    assert "STALE" in line and "5.0 days old" in line


def test_the_brief_carries_the_self_audit_line(tmp_path):
    from memehound import brief, config
    cfg = config.load(str(tmp_path / "no-such-config.yaml"))
    cfg.as_dict()["data_dir"] = str(tmp_path)
    selfaudit.write_report(str(tmp_path), {
        "t": time.time(), "date": "2026-08-05", "alarms": 2, "checks": [],
        "summary": "2 ALARMS — entry gap 11% (n=40) · 3 ghost marks $84"})
    text = brief.render_brief(cfg)
    assert "**self-audit**: 2 ALARMS — entry gap 11% (n=40)" in text


def test_the_brief_says_so_when_the_audit_never_ran(tmp_path):
    from memehound import brief, config
    cfg = config.load(str(tmp_path / "no-such-config.yaml"))
    cfg.as_dict()["data_dir"] = str(tmp_path)
    assert "**self-audit**: no report" in brief.render_brief(cfg)


def test_the_report_prints_every_sample_and_tolerance(tmp_path):
    """A number without its sample and its tolerance is an opinion."""
    data, state = counter_fixture(tmp_path)
    # rule every registered experiment so the summary reads OK — the
    # registry check's own behavior is pinned in test_experiments.py
    from memehound import experiments
    for exp in experiments.ACTIVE:
        experiments.record_verdict(data, exp["name"], "clean-book fixture",
                                   now=NOW)
    report = selfaudit.run_audit(
        data, now=NOW, quotes={"BAGMINT": 0.001, "POSMINT": 0.002},
        liquidity={"BAGMINT": 40000.0, "POSMINT": 50000.0})
    text = selfaudit.render_markdown(report)
    assert text.count("**sample**") == report["checks_run"]
    assert text.count("**tolerance**") == report["checks_run"]
    assert text.count("**checked against**") == report["checks_run"]
    assert "self-audit: OK" in text


def test_the_audit_writes_only_under_its_own_directory(tmp_path):
    """Read-only over the machine's data: it may create data/self-audit/ and
    nothing else."""
    data, _state = counter_fixture(tmp_path)
    before = {name: os.stat(os.path.join(data, name)).st_mtime_ns
              for name in os.listdir(data)
              if os.path.isfile(os.path.join(data, name))}
    report = selfaudit.run_audit(data, now=NOW, quotes={}, liquidity={})
    selfaudit.write_report(data, report)
    after = {name: os.stat(os.path.join(data, name)).st_mtime_ns
             for name in os.listdir(data)
             if os.path.isfile(os.path.join(data, name))}
    assert after == before
    assert sorted(os.listdir(os.path.join(data, selfaudit.OUT_DIR))) == [
        "latest.json", "report-" + report["date"].replace("-", "") + ".md"]
