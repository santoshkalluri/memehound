"""Category 3 part 1 (research/plan-category-3-2026-09-23.md): the grading
governor charges the calls actually SENT, never an estimate.

Before this the governor charged 5 or 30 calls per wallet walk from a
plan table while the walk really sent one or two (a warm cache is one
signatures call; a cold Helius walk is one getTransactionsForAddress
page). The 10-25x overcharge throttled grading: 513-592 Dune wallets left
ungraded on three pulls. Now every physical response the walk sends is
charged on the response path, the same place the events table gets its
row, so the governor's number and the events-table count are the same
number by construction. The brief's Grading budget line and the daily
CAT-1 TRUTH `budget` area read the real numbers."""
import asyncio
import calendar
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from memehound import brief, eventbus, gradegovernor
from memehound import pulsecheck as P
from memehound.gradegovernor import PRIORITY, GradeGovernor

NOON = calendar.timegm((2026, 9, 25, 12, 0, 0))
HELIUS = "mainnet.helius-rpc.com"


def _gov(tmp_path, budget=100_000) -> GradeGovernor:
    return GradeGovernor(str(tmp_path / "data"), budget)


def _send(n, host=HELIUS, ok=True):
    """n physical responses, published the way memehound.http does."""
    url = f"https://{host}/?api-key=SECRET"
    for _ in range(n):
        if ok:
            eventbus.publish_api_response(
                "POST", url, 200, {"jsonrpc": "2.0", "id": 1, "result": {}})
        else:
            eventbus.publish_api_failure("POST", url, 500, "server-error")


class _Rung:
    """A rationed spare key the way revalpool builds one."""
    url = f"https://{HELIUS}/?api-key=SECRET"
    label = "spare-key"
    day_call_budget = 25_806


# ------------------------------------------------- charge = calls sent


def test_n_physical_responses_charge_exactly_n(tmp_path):
    g = _gov(tmp_path)
    with g.walk("miner", _Rung(), now=NOON):
        _send(7)
        _send(2, ok=False)          # an error answer was still a call sent
    assert g.line_spent("miner", now=NOON) == 9
    assert g.spent_today(now=NOON) == 9
    with open(g.spent_path, encoding="utf-8") as fh:
        book = json.load(fh)
    assert book["keys"]["helius/spare-key"] == {"calls": 9, "cap": 25_806}
    assert book["hosts"][HELIUS] == 9
    assert book["day_budget"] == 100_000


def test_a_walk_that_sends_nothing_costs_nothing(tmp_path):
    """A cache-served wallet sends no call: nothing to charge (today the
    walk was charged 5 or 30 before it started)."""
    g = _gov(tmp_path)
    with g.walk("roster", _Rung(), now=NOON):
        pass
    assert g.spent_today(now=NOON) == 0
    assert not hasattr(gradegovernor, "EST_CALLS")


def test_1000_real_helius_calls_ration_at_one_percent(tmp_path):
    """1,000 real calls on a 100,000 cap = 1% of the day, whatever the
    walk count. The estimate would have charged 1,000 miner walks as
    30,000 and shed the miner by mid-morning."""
    g = _gov(tmp_path, budget=100_000)
    with g.walk("miner", _Rung(), now=NOON):
        for _ in range(1000):
            _send(1)
    s = g.stats(now=NOON)
    assert s["spent"] == 1000
    assert s["ration"] == pytest.approx(0.01)
    assert s["shedding"] == []
    for ln in PRIORITY:
        assert g.allow(ln, now=NOON)
    assert s["keys"]["helius/spare-key"]["calls"] == 1000


def test_every_grading_charge_is_persisted_and_survives_restart(tmp_path):
    g = _gov(tmp_path)
    with g.walk("bench", _Rung(), now=NOON):
        _send(4)
    fresh = _gov(tmp_path)
    assert fresh.line_spent("bench", now=NOON) == 4
    assert fresh.spent_today(now=NOON) == 4


def test_calls_outside_a_walk_tally_per_host_but_charge_no_line(cfg,
                                                                monkeypatch):
    cfg._d["scout"]["master_grading_governor"] = True
    gradegovernor._instances.pop(cfg.data_dir, None)
    g = gradegovernor.for_cfg(cfg)
    try:
        _send(3, host="api.jup.ag")
        _send(2)
        g.flush()
        s = g.stats()
        assert s["spent"] == 0 and s["lines"].get("miner", 0) == 0
        assert s["hosts"] == {"api.jup.ag": 3, HELIUS: 2}
    finally:
        gradegovernor._instances.pop(cfg.data_dir, None)


def test_walk_context_reaches_the_call_inside_a_timeout_task(tmp_path,
                                                             monkeypatch):
    """app.grade_wallets runs the walk under asyncio.wait_for (a child
    task): the charge must still land on the walk's line, and equal the
    calls the walk sent (2), not the old 30-call 'lists' estimate."""
    from memehound import app as app_mod

    async def fake_history(rpc, w, max_swaps, max_tx, max_age_s,
                           tx_chunk_size=20, cache=None):
        await asyncio.sleep(0)
        _send(2)
        return [w]

    monkeypatch.setattr(app_mod, "wallet_history", fake_history)
    monkeypatch.setattr(app_mod.scout_mod, "grade",
                        lambda evs, w: SimpleNamespace(
                            wallet=w, closed_trades=4, win_rate=1.0,
                            net_sol=1.0, as_dict=lambda: {"wallet": w}))
    monkeypatch.setattr(app_mod.scout_mod, "passes", lambda *_: True)
    monkeypatch.setattr(app_mod.scout_mod, "near_miss", lambda *_: False)
    g = _gov(tmp_path)
    monkeypatch.setattr(app_mod.gradegovernor, "for_cfg", lambda _c: g)

    class Store:
        def graded_recently(self, w, ttl):
            return False

        def record(self, *a, **k):
            pass

        def save(self):
            pass

    fake_app = SimpleNamespace(
        cfg=SimpleNamespace(
            scout=SimpleNamespace(regrade_after_h=24, swaps_per_wallet=2),
            grade=SimpleNamespace(wallet_timeout_s=5,
                                  wallet_retry_timeout_s=5,
                                  timeout_retries=0, tx_batch_size=2)),
        rpc=SimpleNamespace(name="live"),
        store=Store())
    stats = asyncio.run(app_mod.grade_wallets(fake_app, ["A", "B"],
                                              rpc=_Rung()))
    assert stats["graded"] == 2
    assert g.line_spent("lists") == 4
    assert g.stats()["keys"]["helius/spare-key"]["calls"] == 4


# -------------------------------------------------------- the brief line


def _cfg(tmp_path):
    from memehound import config
    c = config.load(str(tmp_path / "nonexistent.yaml"))
    c._d["data_dir"] = str(tmp_path)
    return c


def _write_book(tmp_path, book):
    book.setdefault("day", time.strftime("%Y-%m-%d", time.gmtime()))
    with open(tmp_path / "grading-spent.json", "w", encoding="utf-8") as f:
        json.dump(book, f)


def test_brief_line_renders_real_calls_per_key_and_ratio_to_cap(tmp_path):
    _write_book(tmp_path, {
        "total": 1400, "day_budget": 100_000,
        "lines": {"miner": 900, "roster": 300, "lists": 200},
        "keys": {"helius/spare-key": {"calls": 1350, "cap": 25_806},
                 "alchemy/alchemy-grader": {"calls": 50, "cap": 0}},
        "hosts": {HELIUS: 5000}})
    line = brief.governor_line(_cfg(tmp_path))
    assert line == ("**Grading budget**: 1,400/100,000 real calls today (1%)"
                    " · roster 300 · lists 200 · miner 900"
                    " · keys: alchemy/alchemy-grader 50"
                    " · helius/spare-key 1,350/25,806 (5%)")


def test_brief_line_without_a_keys_book_still_reads_real(tmp_path):
    _write_book(tmp_path, {"total": 12_345, "hosts": {},
                           "lines": {"roster": 5000, "miner": 7345}})
    line = brief.governor_line(_cfg(tmp_path))
    assert line == ("**Grading budget**: 12,345/100,000 real calls today "
                    "(12%) · roster 5,000 · miner 7,345")


def test_brief_line_names_an_old_estimate_book_as_such(tmp_path):
    """Until the new governor is deployed the book on disk holds walk
    estimates; the brief must not call them real."""
    _write_book(tmp_path, {"total": 24_970, "lines": {"miner": 16_650}})
    line = brief.governor_line(_cfg(tmp_path))
    assert line.startswith("**Grading budget**: 24,970/100,000 calls today "
                           "(walk estimates, old governor) (25%)")


# ------------------------------------------ CAT-1 TRUTH `budget` area


NOW = calendar.timegm((2026, 9, 25, 15, 40, 0))       # 08:40 PDT
DAY0 = calendar.timegm((2026, 9, 25, 0, 0, 0))
KEY = "helius/spare-key"


def _events_db(d, api_rows, walk_rows=()):
    """api_rows: (t, host) sent outside any walk; walk_rows: (t, host,
    line, key) sent inside a governor walk (the row carries the label)."""
    con = sqlite3.connect(os.path.join(d, "memehound.db"))
    con.execute("""create table events (id integer primary key autoincrement,
        t real not null, stage text not null, action text not null,
        decision text, reason text, mint text, symbol text, wallet text,
        side text, mode text, payload_json text not null)""")
    con.execute("create index ix on events(stage, t)")
    con.executemany(
        "insert into events(t, stage, action, decision, reason, payload_json)"
        " values (?, 'api', 'response', 'ok', ?, '{}')", api_rows)
    con.executemany(
        "insert into events(t, stage, action, decision, reason, payload_json)"
        " values (?, 'api', 'response', 'ok', ?, ?)",
        [(t, host, json.dumps({"walk_line": line, "walk_key": key}))
         for t, host, line, key in walk_rows])
    con.execute("insert into events(t, stage, action, payload_json) values "
                "(?, 'ingest', 'poll', '{}')", (DAY0 + 10,))
    con.commit()
    con.close()


def _seed(tmp_path, *, real: dict, book: dict | None, walks: dict = {}):
    """real: {host: n} rows outside any walk; walks: {(line, key): n}
    rows inside a walk (on HELIUS)."""
    d = tmp_path / "data"
    d.mkdir(parents=True, exist_ok=True)
    rows = []
    for host, n in real.items():
        rows += [(DAY0 + 100 + i, host) for i in range(n)]
    rows.append((DAY0 - 5, HELIUS))              # yesterday: not today's
    rows.append((NOW + 5, HELIUS))               # after now: not yet
    walk_rows = []
    for (line, key), n in walks.items():
        walk_rows += [(DAY0 + 200 + i, HELIUS, line, key) for i in range(n)]
    walk_rows.append((DAY0 - 5, HELIUS, "miner", KEY))     # yesterday
    walk_rows.append((NOW + 5, HELIUS, "miner", KEY))      # not yet
    _events_db(str(d), rows, walk_rows)
    if book is not None:
        book.setdefault("day", "2026-09-25")
        (d / "grading-spent.json").write_text(json.dumps(book))
    return str(d)


def test_budget_area_reads_clean_when_governor_matches_events(tmp_path):
    """The rule (09-26): the governor charges calls sent INSIDE grading
    walks, so its book is compared with the api rows that carry a walk
    label — the grading total and each governed key. The per-host tally
    is a lagging record of everything else and is shown as information
    only: here it lags 40% and the verdict is still CLEAN."""
    d = _seed(tmp_path, real={HELIUS: 100, "api.jup.ag": 1000},
              walks={("miner", KEY): 30, ("roster", None): 10},
              book={"total": 40, "day_budget": 100_000,
                    "lines": {"miner": 30, "roster": 10},
                    "keys": {KEY: {"calls": 30, "cap": 25_806}},
                    "hosts": {HELIUS: 60, "api.jup.ag": 1000}})
    rep = P.cat1_truth(d, now=NOW)
    b = rep["budget"]
    assert b["verdict"] == "CLEAN", b
    assert b["governed"]["grading"] == {"real": 40, "charged": 40,
                                        "gap_pct": 0.0}
    assert b["governed"]["keys"][KEY] == {"real": 30, "charged": 30,
                                          "cap": 25_806, "gap_pct": 0.0}
    assert b["governed"]["lines"] == {"miner": {"real": 30, "charged": 30},
                                      "roster": {"real": 10, "charged": 10}}
    assert b["worst_gap_pct"] == 0.0
    # hosts: informational, unlabelled + labelled rows per host
    assert b["hosts"][HELIUS] == {"real": 140, "charged": 60,
                                  "gap_pct": 57.1}
    assert b["grading"] == {"spent": 40, "budget": 100_000, "pct": 0.04}
    assert b["keys"][KEY] == {"calls": 30, "cap": 25_806}
    line = P.format_cat1_line(rep)
    assert "BUDGET CLEAN" in line
    assert "grading 40/40 (0.0%)" in line
    assert "helius/spare-key 30/30 (0.0%)" in line
    assert "hosts (info)" in line and "helius 140/60" in line


def test_budget_area_watches_a_gap_over_five_percent(tmp_path, monkeypatch):
    """WATCH only when a governed key (or the grading total) differs from
    its labelled rows by more than 5%: 30 rows rode the key, the book
    charged 24."""
    d = _seed(tmp_path, real={HELIUS: 100, "api.jup.ag": 1000},
              walks={("miner", KEY): 30},
              book={"total": 24, "lines": {"miner": 24},
                    "keys": {KEY: {"calls": 24, "cap": 25_806}},
                    "hosts": {HELIUS: 100, "api.jup.ag": 1000}})
    rep = P.cat1_truth(d, now=NOW)
    b = rep["budget"]
    assert b["verdict"] == "WATCH"
    assert b["governed"]["keys"][KEY] == {"real": 30, "charged": 24,
                                          "cap": 25_806, "gap_pct": 20.0}
    assert b["worst_gap_pct"] == 20.0
    assert KEY in b["reason"]
    assert "BUDGET WATCH" in P.format_cat1_line(rep)
    assert rep["overall"] != "CLEAN"
    # the budget verdict is part of the overall word: with every other
    # area clean, a budget gap alone makes the day WATCH
    for name in ("_cat1_wallet_area", "_cat1_dupes_area", "_cat1_blocks_area",
                 "_cat1_http_area", "_cat1_trading_area"):
        monkeypatch.setattr(P, name, lambda *a, **k: {"verdict": "CLEAN"})
    assert P.cat1_truth(d, now=NOW)["overall"] == "WATCH"


def test_budget_area_hosts_never_drive_the_verdict(tmp_path):
    """A 6% host gap with nothing charged today is CLEAN (the 09-25 line
    read WATCH forever on exactly this: 49-62% on every host)."""
    d = _seed(tmp_path, real={HELIUS: 100, "api.jup.ag": 1000},
              book={"total": 0, "lines": {},
                    "hosts": {HELIUS: 100, "api.jup.ag": 940}})
    b = P.cat1_truth(d, now=NOW)["budget"]
    assert b["verdict"] == "CLEAN", b
    assert b["hosts"]["api.jup.ag"]["gap_pct"] == 6.0
    assert b["governed"]["grading"] == {"real": 0, "charged": 0,
                                        "gap_pct": 0.0}


def test_budget_area_watches_charges_with_no_labelled_row(tmp_path):
    """The book charged 40 calls but no api row carries a walk label:
    either the label is not deployed yet or the label path is dead —
    WATCH, and the reason says which two things it can be."""
    d = _seed(tmp_path, real={HELIUS: 100},
              book={"total": 40, "lines": {"miner": 40},
                    "keys": {KEY: {"calls": 40, "cap": 25_806}},
                    "hosts": {HELIUS: 100}})
    b = P.cat1_truth(d, now=NOW)["budget"]
    assert b["verdict"] == "WATCH"
    assert "no api row carries a walk label" in b["reason"]
    assert b["governed"]["grading"] == {"real": 0, "charged": 40,
                                        "gap_pct": 100.0}


def test_api_rows_inside_a_walk_carry_the_line_and_the_key(tmp_path,
                                                            monkeypatch):
    """The label the budget area compares against: every api row
    published inside a governor walk names the line and the key it
    rode; a row outside any walk carries neither."""
    rows = []
    bus = SimpleNamespace(publish=lambda row, raw=None: rows.append(row))
    monkeypatch.setattr(eventbus, "get_default_bus", lambda: bus)
    g = _gov(tmp_path)
    with g.walk("miner", _Rung(), now=NOON):
        _send(1)
        _send(1, ok=False)
    with g.walk("roster", None, now=NOON):
        _send(1)
    _send(1)
    assert [(r.get("walk_line"), r.get("walk_key")) for r in rows] == [
        ("miner", KEY), ("miner", KEY), ("roster", None), (None, None)]
    assert "walk_line" not in rows[3] and "walk_key" not in rows[3]


def test_budget_area_says_when_there_is_no_real_tally(tmp_path):
    # old-format book (the governor built before this part): no hosts
    d = _seed(tmp_path, real={HELIUS: 100},
              book={"total": 24_970, "lines": {"miner": 16_650}})
    rep = P.cat1_truth(d, now=NOW)
    assert rep["budget"]["verdict"] == "WATCH"
    assert "no real-call tally" in rep["budget"]["reason"]
    # a book for another day: the governor did not run today
    d2 = _seed(tmp_path / "stale", real={HELIUS: 100},
               book={"day": "2026-09-24", "total": 1, "lines": {},
                     "hosts": {HELIUS: 1}})
    assert P.cat1_truth(d2, now=NOW)["budget"]["verdict"] == "WATCH"
    # no book at all: the governor is off, nothing to judge
    d3 = _seed(tmp_path / "off", real={HELIUS: 100}, book=None)
    b = P.cat1_truth(d3, now=NOW)["budget"]
    assert b["verdict"] == "CLEAN" and b["state"] == "off"


def test_budget_area_card_field_is_rendered(tmp_path):
    from memehound.discordbot import embed_alert
    d = _seed(tmp_path, real={HELIUS: 100},
              book={"total": 0, "lines": {}, "hosts": {HELIUS: 100}})
    rep = P.cat1_truth(d, now=NOW)
    e = embed_alert(P.cat1_alert_row(rep, now=NOW))
    names = [f["name"] for f in e["fields"]]
    assert any(n.startswith("BUDGET") for n in names)
