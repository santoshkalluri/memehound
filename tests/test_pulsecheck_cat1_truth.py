"""CAT-1 TRUTH — the daily one-line verdict the owner reads in 10 seconds.

Built from the running bot's own records, read-only (memehound.db events
table or the decisions.jsonl generations, ledger.jsonl, trader_state.json,
discovery-health.json, pulse.log, discord-alerts.jsonl, v2/blocked.json).
These tests pin: a clean day reads CLEAN; release rows read LEAK and name
the wallets; torn and NUL-bearing lines are tolerated; the row is sent once
per local day even when the state file cannot be saved; the Discord pusher
renders it as a titled card."""
import json
import os
import sqlite3
import subprocess
import time

import pytest

from memehound import pulsecheck as P
from memehound.discordbot import (COLOR_ALERT, COLOR_LOSS, COLOR_WIN,
                                  embed_alert)


def _local(day: str, hm: str) -> float:
    """Epoch seconds for a LOCAL wall-clock moment (the gate is local)."""
    return time.mktime(time.strptime(f"{day} {hm}", "%Y-%m-%d %H:%M"))


DAY = "2026-09-21"
NOW = _local(DAY, "08:41")
H = 3600.0


class _Runner:
    def __call__(self, argv, **kwargs):
        if "is-active" in argv:
            return subprocess.CompletedProcess(argv, 0, "active\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _row(t, stage, action, decision=None, reason=None, wallet=None, **ev):
    r = {"t": t, "stage": stage, "action": action}
    if decision is not None:
        r["decision"] = decision
    if reason is not None:
        r["reason"] = reason
    if wallet is not None:
        r["wallet"] = wallet
    if ev:
        r["evidence"] = ev
    return r


def _write_jsonl(path, rows, extra_text=""):
    with open(path, "wb") as fh:
        for r in rows:
            fh.write((json.dumps(r) + "\n").encode())
        if extra_text:
            fh.write(extra_text if isinstance(extra_text, bytes)
                     else extra_text.encode())


def _touch(path, mtime):
    with open(path, "w") as fh:
        fh.write("{}")
    os.utime(path, (mtime, mtime))


def _seed(tmp_path, *, now=NOW, ingest_rows=(), wallet_rows=(),
          trade_rows=(), ledger_extra=b"", decisions_extra=""):
    """A day with healthy artifacts and a few benign rows."""
    d = tmp_path / "data"
    d.mkdir(parents=True, exist_ok=True)
    _touch(d / "radar.json", now - 30)
    (d / "trader_state.json").write_text(json.dumps(
        {"positions": {"M1": {}, "M2": {}, "M3": {}}}))
    os.utime(d / "trader_state.json", (now - 30, now - 30))
    ledger = [{"t": now - 5 * H, "kind": "open", "mint": "M1", "sol": 0.1},
              {"t": now - 4 * H, "kind": "close", "mint": "M1",
               "pnl_usd": 2.5, "reason": "take-profit"},
              {"t": now - 2 * H, "kind": "open", "mint": "M2", "sol": 0.1},
              {"t": now - 30 * H, "kind": "open", "mint": "OLD"}]
    _write_jsonl(d / "ledger.jsonl", ledger, ledger_extra)
    benign = [_row(now - 3 * H, "ingest", "cursor-restore", "restore",
                   "durable-cursor", wallet="W" * 44),
              _row(now - 3 * H, "ingest", "miss", "retry-later",
                   "transaction-fetch-miss", wallet="W" * 44),
              _row(now - 3 * H, "radar", "candidate", "reject", "stale-market"),
              # outside the window: must not count
              _row(now - 30 * H, "ingest", "irrecoverable-sig",
                   "irrecoverable", "transaction-fetch-miss-cap",
                   wallet="OLDWALLET")]
    _write_jsonl(d / "decisions.jsonl",
                 benign + list(ingest_rows) + list(wallet_rows)
                 + list(trade_rows), decisions_extra)
    (d / "discovery-health.json").write_text(json.dumps({
        "generated_at": now - 10,
        "http": {"rebuilds": 0, "phantoms": 0, "total_timeouts": 0,
                 "host_saturated": 0, "hosts": {"api.dexscreener.com": now - 5}},
    }))
    (d / "pulse.log").write_text(
        f"{P._iso(now - 2 * H)} ok\n{P._iso(now - H)} ok\n")
    (d / "v2").mkdir(exist_ok=True)
    (d / "v2" / "blocked.json").write_text(json.dumps({
        "MINT1": "creator-rugged-3x", "MINT2": "funder-backed-12-rugs",
        "MINT3": "creator-4-dead-launches"}))
    return str(d)


def _alert_rows(data_dir):
    path = os.path.join(data_dir, P.ALERTS_FILE)
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path, encoding="utf-8"):
        if line.strip():
            out.append(json.loads(line))
    return out


def _cat1_rows(data_dir):
    return [r for r in _alert_rows(data_dir)
            if (r.get("detail") or {}).get("cat1-truth")]


# ---------------------------------------------------------------- (a) CLEAN
def test_a_day_with_zero_release_rows_reads_clean(tmp_path):
    d = _seed(tmp_path)
    rep = P.cat1_truth(d, now=NOW)
    w = rep["wallet"]
    assert w["verdict"] == "CLEAN"
    assert w["irrecoverable"] == 0 and w["stale_window"] == 0
    assert w["owed_overflow"] == 0 and w["reset"] == 0
    assert w["strikes"] == 0 and w["stale_event"] == 0
    assert w["baseline_no_cursor"] == 0
    assert rep["dupes"]["verdict"] == "CLEAN" and rep["dupes"]["count"] == 0
    assert rep["blocks"]["verdict"] == "CLEAN"
    assert rep["blocks"]["map_total"] == 3
    assert rep["blocks"]["map_by_class"] == {
        "creator-rugged": 1, "funder-backed-rugs": 1,
        "creator-dead-launches": 1}
    assert rep["http"]["verdict"] == "CLEAN"
    assert rep["http"]["trading_dead"] == 0 and rep["http"]["restarts"] == 0
    assert rep["trading"]["verdict"] == "CLEAN"
    assert rep["trading"]["opens"] == 2 and rep["trading"]["closes"] == 1
    assert rep["trading"]["realized_usd"] == 2.5
    assert rep["trading"]["positions"] == 3
    assert rep["overall"] == "CLEAN"
    # every number says where it came from
    for area in ("wallet", "dupes", "blocks", "http", "trading"):
        assert rep[area]["src"], area
    assert "decisions.jsonl" in rep["wallet"]["src"]    # no db in the fixture
    line = P.format_cat1_line(rep)
    assert line.startswith(f"CAT-1 TRUTH {DAY}")
    assert "WALLET CLEAN" in line and "OVERALL CLEAN" in line


# ----------------------------------------------------------------- (b) LEAK
def test_owed_overflow_and_irrecoverable_read_leak_with_wallet_ids(tmp_path):
    w1, w2, w3 = "7a459iAAAA", "9LxMdvBBBB", "B9kJYdCCCC"
    rows = [_row(NOW - H, "ingest", "cursor-store", "defer", "owed-overflow",
                 wallet=w1, anchor="sig1"),
            _row(NOW - 2 * H, "ingest", "cursor-store", "defer",
                 "owed-overflow", wallet=w2, anchor="sig2"),
            _row(NOW - 3 * H, "ingest", "irrecoverable-sig", "irrecoverable",
                 "transaction-fetch-miss-cap", wallet=w3, sig="s"),
            # a strike: WATCH-class on its own
            _row(NOW - 4 * H, "ingest", "miss", "defer",
                 "poll-gap-cursor-not-found", wallet=w3, strikes=1)]
    d = _seed(tmp_path, ingest_rows=rows)
    rep = P.cat1_truth(d, now=NOW)
    w = rep["wallet"]
    assert w["verdict"] == "LEAK"
    assert w["owed_overflow"] == 2 and w["irrecoverable"] == 1
    assert w["strikes"] == 1
    assert set(w["wallets"]["owed_overflow"]) == {"7a459i", "9LxMdv"}
    assert w["wallets"]["irrecoverable"] == ["B9kJYd"]
    assert rep["overall"] == "LEAK"
    line = P.format_cat1_line(rep)
    assert "WALLET LEAK" in line
    assert "owed-overflow 2" in line and "7a459i" in line
    assert "irrecoverable 1" in line and "B9kJYd" in line


def test_strikes_alone_read_watch_and_release_classes_are_named(tmp_path):
    rows = [_row(NOW - H, "ingest", "miss", "defer",
                 "poll-gap-cursor-not-found", wallet="STRIKEW", strikes=2),
            _row(NOW - H, "ingest", "stale-event", "mark",
                 "event-older-than-max-age", wallet="STALEW")]
    d = _seed(tmp_path, ingest_rows=rows)
    rep = P.cat1_truth(d, now=NOW)
    assert rep["wallet"]["verdict"] == "WATCH"
    assert rep["wallet"]["strikes"] == 1 and rep["wallet"]["stale_event"] == 1
    for reason, key in (("stale-window", "stale_window"),
                        ("unreadable-file", "reset")):
        d2 = _seed(tmp_path / reason, ingest_rows=[_row(
            NOW - H, "ingest", "cursor-store",
            "baseline" if key == "stale_window" else "reset", reason,
            wallet="RELW" if key == "reset" else None)])
        rep2 = P.cat1_truth(d2, now=NOW)
        assert rep2["wallet"][key] == 1, key
        assert rep2["wallet"]["verdict"] == "LEAK", key


def test_events_table_is_the_source_when_the_db_is_readable(tmp_path):
    """decisions.jsonl rotates every ~40 min; the events table holds the
    day. With a db present it is the source and the jsonl is not read."""
    d = _seed(tmp_path)
    db = os.path.join(d, "memehound.db")
    con = sqlite3.connect(db)
    con.execute("""create table events (id integer primary key autoincrement,
        t real not null, stage text not null, action text not null,
        decision text, reason text, mint text, symbol text, wallet text,
        side text, mode text, payload_json text not null)""")
    rows = [(NOW - 20 * H, "ingest", "cursor-store", "defer", "owed-overflow",
             "DBWALLET1"),
            (NOW - 20 * H, "wallet", "event", "skip", "duplicate-signature",
             "DUPEW1"),
            (NOW - 20 * H, "trade", "entry_blocked_lineage", "skip",
             "creator-rugged-5x", None),
            (NOW - 30 * H, "ingest", "irrecoverable-sig", "irrecoverable",
             "transaction-fetch-miss-cap", "OLDW")]
    con.executemany("insert into events (t, stage, action, decision, reason, "
                    "wallet, payload_json) values (?,?,?,?,?,?,'{}')", rows)
    con.commit()
    con.close()
    rep = P.cat1_truth(d, now=NOW)
    assert "memehound.db" in rep["wallet"]["src"]
    assert rep["wallet"]["owed_overflow"] == 1
    assert rep["wallet"]["wallets"]["owed_overflow"] == ["DBWALL"]
    assert rep["wallet"]["irrecoverable"] == 0            # outside the window
    assert rep["dupes"]["count"] == 1 and rep["dupes"]["wallets"] == ["DUPEW1"]
    assert rep["dupes"]["verdict"] == "WATCH"
    assert rep["blocks"]["gate_refusals"] == 1
    assert rep["blocks"]["gate_by_class"] == {"creator-rugged": 1}


# ------------------------------------------------------------ (c) torn/NUL
def test_torn_decisions_line_and_nul_ledger_line_are_tolerated(tmp_path):
    rows = [_row(NOW - H, "ingest", "cursor-store", "defer", "owed-overflow",
                 wallet="TORNW")]
    d = _seed(tmp_path, ingest_rows=rows,
              decisions_extra='{"t": ' + str(NOW - H) + ', "stage": "ing',
              ledger_extra=b"\x00\x00\x00\x00\n"
                           + json.dumps({"t": NOW - H, "kind": "close",
                                         "mint": "M2", "pnl_usd": -1.0}
                                        ).encode() + b"\x00\x00\n{tor")
    rep = P.cat1_truth(d, now=NOW)
    assert rep["wallet"]["owed_overflow"] == 1
    assert rep["trading"]["closes"] == 2
    assert rep["trading"]["realized_usd"] == 1.5
    assert rep["trading"]["opens"] == 2


def test_missing_files_degrade_to_unknown_never_crash(tmp_path):
    """Audit 2026-09-21 finding 1E: no audit source at all is UNKNOWN,
    which is EVIDENCE-MISSING, never CLEAN (it used to read CLEAN for
    the wallet and dupes areas)."""
    d = str(tmp_path / "empty")
    os.makedirs(d)
    rep = P.cat1_truth(d, now=NOW)
    assert rep["overall"] == "EVIDENCE-MISSING"
    assert rep["wallet"]["verdict"] == "EVIDENCE-MISSING"
    assert rep["dupes"]["verdict"] == "EVIDENCE-MISSING"
    assert rep["blocks"]["verdict"] == "EVIDENCE-MISSING"
    assert rep["trading"]["verdict"] == "LEAK"      # ledger + state missing
    line = P.format_cat1_line(rep)
    assert "CAT-1 TRUTH" in line


# --------------------------------------------------------- (d) once per day
def test_daily_row_is_sent_once_after_0840_local_across_ticks(tmp_path,
                                                              monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(P, "RESTART_STAMP_DIR", str(run))
    d = _seed(tmp_path)
    runner = _Runner()
    # before the brief: nothing
    early = _local(DAY, "08:30")
    _touch(os.path.join(d, "radar.json"), early - 30)
    os.utime(os.path.join(d, "trader_state.json"), (early - 30, early - 30))
    res = P.run_check(d, now=early, runner=runner, cat1_truth=True)
    assert res["failures"] == []
    assert _cat1_rows(d) == []
    # first tick after 08:40: one row, one log line, the latest file
    for tick in (NOW, NOW + 300, NOW + 600, NOW + 6 * H):
        _touch(os.path.join(d, "radar.json"), tick - 30)
        os.utime(os.path.join(d, "trader_state.json"), (tick - 30, tick - 30))
        P.run_check(d, now=tick, runner=runner, cat1_truth=True)
    rows = _cat1_rows(d)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "pulse" and row["source"] == "cat1-truth"
    assert row["detail"]["cat1-truth"]["day"] == DAY
    assert row["detail"]["cat1-truth"]["overall"] == "CLEAN"
    log = open(os.path.join(d, "pulse.log")).read()
    assert log.count("CAT-1 TRUTH") == 1
    latest = json.load(open(os.path.join(d, P.CAT1_LATEST_FILE)))
    assert latest["day"] == DAY and latest["overall"] == "CLEAN"
    state = json.load(open(os.path.join(d, P.STATE_FILE)))
    assert state["cat1_truth"]["day"] == DAY
    # the next local day sends again
    nxt = _local("2026-09-22", "08:45")
    _touch(os.path.join(d, "radar.json"), nxt - 30)
    os.utime(os.path.join(d, "trader_state.json"), (nxt - 30, nxt - 30))
    P.run_check(d, now=nxt, runner=runner, cat1_truth=True)
    rows = _cat1_rows(d)
    assert len(rows) == 2 and rows[1]["detail"]["cat1-truth"]["day"] == \
        "2026-09-22"
    # the second day's block delta is measured against the first snapshot
    assert rows[1]["detail"]["cat1-truth"]["blocks"]["map_delta"] == 0


def test_daily_row_is_not_repeated_when_the_state_file_is_unsavable(
        tmp_path, monkeypatch):
    """round-5 pattern: the state file is one memory, not the only one.
    The tmpfs stamp and the alerts file's own tail both say "sent today";
    an unsavable state file must not turn the daily line into a
    5-minute spam."""
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(P, "RESTART_STAMP_DIR", str(run))
    d = _seed(tmp_path)
    os.makedirs(os.path.join(d, P.STATE_FILE))      # a dir: never savable
    runner = _Runner()
    for tick in (NOW, NOW + 300, NOW + 600):
        _touch(os.path.join(d, "radar.json"), tick - 30)
        os.utime(os.path.join(d, "trader_state.json"), (tick - 30, tick - 30))
        P.run_check(d, now=tick, runner=runner, cat1_truth=True)
    assert len(_cat1_rows(d)) == 1
    # tmpfs gone too (reboot-shaped): the alerts file's tail still holds
    for f in os.listdir(str(run)):
        os.unlink(os.path.join(str(run), f))
    P.run_check(d, now=NOW + 900, runner=runner, cat1_truth=True)
    assert len(_cat1_rows(d)) == 1


def test_daily_stage_is_off_unless_asked_and_never_touches_the_verdict(
        tmp_path, monkeypatch):
    monkeypatch.setattr(P, "RESTART_STAMP_DIR", str(tmp_path / "run"))
    d = _seed(tmp_path)
    P.run_check(d, now=NOW, runner=_Runner())
    assert _cat1_rows(d) == []
    # a broken probe cannot change the pulse result
    monkeypatch.setattr(P, "cat1_truth",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    res = P.run_check(d, now=NOW, runner=_Runner(), cat1_truth=True)
    assert res["failures"] == [] and res["action"] == "none"
    assert _cat1_rows(d) == []


# --------------------------------------------------------------- (e) render
def test_discordbot_renders_the_row_as_a_titled_card(tmp_path):
    d = _seed(tmp_path, ingest_rows=[_row(
        NOW - H, "ingest", "cursor-store", "defer", "owed-overflow",
        wallet="7a459iAAAA")])
    rep = P.cat1_truth(d, now=NOW)
    row = P.cat1_alert_row(rep, now=NOW)
    e = embed_alert(row)
    assert e["title"] == f"CAT-1 TRUTH — {DAY}"
    assert e["color"] == COLOR_LOSS
    names = [f["name"] for f in e["fields"]]
    assert names[0].startswith("WALLET") and "LEAK" in names[0]
    assert any(n.startswith("TRADING") for n in names)
    assert "owed-overflow 2" not in e["description"]
    assert "owed-overflow 1" in "\n".join(f["value"] for f in e["fields"])
    assert "7a459i" in "\n".join(f["value"] for f in e["fields"])
    assert "OVERALL LEAK" in e["description"]
    # sources are named on the card
    assert "decisions.jsonl" in (e.get("footer") or {}).get("text", "")
    clean = _seed(tmp_path / "clean")
    e2 = embed_alert(P.cat1_alert_row(P.cat1_truth(clean, now=NOW), now=NOW))
    assert e2["color"] == COLOR_WIN
    watch = _seed(tmp_path / "watch", ingest_rows=[_row(
        NOW - H, "ingest", "miss", "defer", "poll-gap-cursor-not-found",
        wallet="SW", strikes=1)])
    e3 = embed_alert(P.cat1_alert_row(P.cat1_truth(watch, now=NOW), now=NOW))
    assert e3["color"] == COLOR_ALERT
    # the pusher's other pulse shapes are untouched
    quiet = embed_alert({"kind": "pulse", "status": "soft", "at": 1.0,
                         "failures": ["ledger-quiet"],
                         "detail": {"ledger-quiet": "x"},
                         "action": "alert-only"})
    assert quiet["title"] == "PULSE — QUIET LEDGER"


def test_http_and_alarm_counts_come_from_the_health_file_log_and_alerts(
        tmp_path):
    d = _seed(tmp_path)
    (d_health := os.path.join(d, "discovery-health.json"))
    json.dump({"generated_at": NOW - 10,
               "http": {"rebuilds": 2, "phantoms": 1, "total_timeouts": 7,
                        "host_saturated": 0}}, open(d_health, "w"))
    with open(os.path.join(d, "pulse.log"), "a") as fh:
        fh.write(f"{P._iso(NOW - 3 * H)} HARD trading-dead: no market-source "
                 f"success for 999m\n")
        fh.write(f"{P._iso(NOW - 3 * H)} restarted memehound.service\n")
        fh.write(f"{P._iso(NOW - 2 * H)} HARD evidence-unavailable: lost\n")
        fh.write(f"{P._iso(NOW - H)} appended 2 spooled HARD row(s) from x\n")
        fh.write(f"{P._iso(NOW - 40 * H)} HARD trading-dead: old, outside\n")
    _write_jsonl(os.path.join(d, P.ALERTS_FILE), [
        {"kind": "pulse", "status": "soft", "at": NOW - 5 * H,
         "failures": ["trading-dead"], "detail": {}, "action": "alert-only",
         "source": "trade-watchdog"},
        {"kind": "pulse", "status": "soft", "at": NOW - 4 * H,
         "failures": ["trading-resumed"], "detail": {},
         "action": "alert-only", "source": "trade-watchdog"},
        {"kind": "pulse", "status": "soft", "at": NOW - 4 * H,
         "failures": ["trade-watchdog-state-unsavable"], "detail": {},
         "action": "alert-only", "source": "trade-watchdog"},
    ])
    rep = P.cat1_truth(d, now=NOW)
    h = rep["http"]
    assert (h["rebuilds"], h["phantoms"], h["timeouts"],
            h["host_saturated"]) == (2, 1, 7, 0)
    assert h["trading_dead"] == 1 and h["restarts"] == 1
    assert h["evidence_unavailable"] == 1 and h["spooled_replayed"] == 2
    assert h["watchdog_dead"] == 1 and h["watchdog_resumed"] == 1
    assert h["watchdog_unsavable"] == 1
    assert h["verdict"] == "LEAK"
    # only the layer healing itself: WATCH
    json.dump({"generated_at": NOW - 10,
               "http": {"rebuilds": 1, "phantoms": 0, "total_timeouts": 0,
                        "host_saturated": 0}}, open(d_health, "w"))
    (open(os.path.join(d, "pulse.log"), "w")).write(f"{P._iso(NOW)} ok\n")
    os.unlink(os.path.join(d, P.ALERTS_FILE))
    assert P.cat1_truth(d, now=NOW)["http"]["verdict"] == "WATCH"


def test_blocks_flag_unearned_reasons_and_a_shrinking_map(tmp_path):
    d = _seed(tmp_path)
    blocked = os.path.join(d, "v2", "blocked.json")
    json.dump({"A": "creator-rugged-2x", "B": "because-i-said-so"},
              open(blocked, "w"))
    rep = P.cat1_truth(d, now=NOW)
    assert rep["blocks"]["map_by_class"]["other"] == 1
    assert rep["blocks"]["verdict"] == "LEAK"
    json.dump({"A": "creator-rugged-2x"}, open(blocked, "w"))
    prev = {"day": "2026-09-20", "at": NOW - 24 * H,
            "blocks": {"map_total": 5, "map_by_class": {"creator-rugged": 5}}}
    json.dump(prev, open(os.path.join(d, P.CAT1_LATEST_FILE), "w"))
    rep = P.cat1_truth(d, now=NOW)
    assert rep["blocks"]["map_delta"] == -4
    assert rep["blocks"]["map_delta_by_class"] == {"creator-rugged": -4}
    assert rep["blocks"]["verdict"] == "WATCH"
    assert rep["blocks"]["lineage_stale_skipped"] is None     # bridge RAM only


def test_trading_watch_when_no_buys(tmp_path):
    d = _seed(tmp_path)
    _write_jsonl(os.path.join(d, "ledger.jsonl"),
                 [{"t": NOW - 2 * H, "kind": "close", "mint": "M",
                   "pnl_usd": 0.5}])
    rep = P.cat1_truth(d, now=NOW)
    assert rep["trading"]["opens"] == 0
    assert rep["trading"]["verdict"] == "WATCH"


@pytest.mark.parametrize("hm,expected", [("08:39", False), ("08:40", True),
                                         ("23:59", True), ("00:05", False)])
def test_gate_is_local_wall_clock(hm, expected):
    assert P._cat1_due(_local(DAY, hm)) is expected


# ------------------------------------- (h) audit 2026-09-21 finding 1E
# Missing or unreadable evidence used to print CLEAN: the areas counted
# rows, zero rows meant CLEAN, and the source note ("covers 0.0h", "no
# audit source") was the only place that said otherwise. The word the
# owner reads must be EVIDENCE-MISSING, ranked above LEAK, with the
# reason (which source failed, hours covered) on the line and the card.

LEAK_W = "CEUA7zVoDRqRYoeHTP58UHU6TR8yvtVbeLrX1dppqoXJ"


def _leak_rows(t):
    return [_row(t, "ingest", "cursor-store", "defer", "owed-overflow",
                 wallet=LEAK_W),
            _row(t + 1, "ingest", "miss", "irrecoverable",
                 "poll-gap-irrecoverable", wallet=LEAK_W),
            _row(t + 2, "ingest", "poll-health", "observe",
                 "rate-bound-fallback")]


def _events_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("""create table events (id integer primary key autoincrement,
        t real not null, stage text not null, action text not null,
        decision text, reason text, mint text, symbol text, wallet text,
        side text, mode text, payload_json text not null)""")
    con.execute("create index idx_events_stage_t on events(stage, t)")
    con.executemany(
        "insert into events (t, stage, action, decision, reason, wallet, "
        "payload_json) values (?,?,?,?,?,?,'{}')",
        [(r["t"], r["stage"], r["action"], r.get("decision"),
          r.get("reason"), r.get("wallet")) for r in rows])
    con.commit()
    con.close()


def _assert_evidence_missing(rep, *needles):
    for area in ("wallet", "dupes", "blocks"):
        assert rep[area]["verdict"] == "EVIDENCE-MISSING", (area, rep[area])
        assert rep[area]["evidence"]["ok"] is False
        reason = rep[area]["evidence"]["reason"]
        for needle in needles:
            assert needle in reason, (needle, reason)
    assert rep["overall"] == "EVIDENCE-MISSING"
    assert rep["evidence"]["ok"] is False
    line = P.format_cat1_line(rep)
    assert "WALLET EVIDENCE-MISSING" in line and "OVERALL EVIDENCE-MISSING" in line
    assert "evidence missing:" in line
    for needle in needles:
        assert needle in line, (needle, line)
    return line


def test_unreadable_db_and_rotated_decisions_read_evidence_missing(tmp_path):
    """Shape [2]: the db cannot be opened (corrupt header, the permission
    or disk-full shape) and the jsonl generations rotated the day away;
    what is left covers a minute. The leak that happened 6 h ago is not
    CLEAN — it is unknown."""
    d = _seed(tmp_path)
    with open(os.path.join(d, "memehound.db"), "wb") as fh:
        fh.write(b"not a database at all" + b"\x00" * 64)
    _write_jsonl(os.path.join(d, "decisions.jsonl"),
                 [_row(NOW - 60, "ingest", "poll-health", "observe")])
    rep = P.cat1_truth(d, now=NOW)
    _assert_evidence_missing(rep, "memehound.db unreadable",
                             "covers 0.0h of 24h", "need 20h")
    assert rep["wallet"]["evidence"]["covered_h"] == 0.0


def test_no_audit_source_reads_evidence_missing(tmp_path):
    d = _seed(tmp_path)
    os.remove(os.path.join(d, "decisions.jsonl"))
    rep = P.cat1_truth(d, now=NOW)
    _assert_evidence_missing(rep, "memehound.db missing",
                             "decisions.jsonl missing")
    assert rep["http"]["verdict"] == "CLEAN"        # its own sources
    assert rep["trading"]["verdict"] == "CLEAN"


def test_locked_db_with_thin_decisions_reads_evidence_missing(tmp_path):
    """Shape [3]: a writer holds EXCLUSIVE (rollback journal), the 2 s
    busy timeout expires; the jsonl holds only the last minute."""
    d = _seed(tmp_path)
    db = os.path.join(d, "memehound.db")
    _events_db(db, _leak_rows(NOW - 6 * H))
    _write_jsonl(os.path.join(d, "decisions.jsonl"),
                 [_row(NOW - 60, "ingest", "poll-health", "observe")])
    lock = sqlite3.connect(db)
    lock.execute("begin exclusive")
    try:
        rep = P.cat1_truth(d, now=NOW)
    finally:
        lock.rollback()
        lock.close()
    _assert_evidence_missing(rep, "memehound.db unreadable",
                             "database is locked", "covers 0.0h of 24h")


def test_readable_db_with_no_ingest_rows_reads_evidence_missing(tmp_path):
    """Shape [4]: the db opens fine but holds no ingest row across the
    window (the events writer was dead, the 08-17 shape) while the jsonl
    still shows the leak. The counts seen are reported, the word is
    EVIDENCE-MISSING."""
    d = _seed(tmp_path)
    _events_db(os.path.join(d, "memehound.db"), [])
    _write_jsonl(os.path.join(d, "decisions.jsonl"),
                 _leak_rows(NOW - 6 * H))
    rep = P.cat1_truth(d, now=NOW)
    line = _assert_evidence_missing(
        rep, "no ingest row in the window", "events writer dead",
        "covers 6.0h of 24h")
    assert rep["wallet"]["owed_overflow"] == 1      # still counted, shown
    assert rep["wallet"]["irrecoverable"] == 1
    assert "owed-overflow 1 (CEUA7z)" in line


def test_short_coverage_alone_reads_evidence_missing(tmp_path):
    """No db; the jsonl generations cover 6 of 24 h: below the 20 h
    floor. A leak inside those 6 h is still counted and still named."""
    d = _seed(tmp_path)
    _write_jsonl(os.path.join(d, "decisions.jsonl"),
                 _leak_rows(NOW - 6 * H))
    rep = P.cat1_truth(d, now=NOW)
    _assert_evidence_missing(rep, "covers 6.0h of 24h", "need 20h")
    assert rep["wallet"]["evidence"]["covered_h"] == 6.0
    assert rep["wallet"]["owed_overflow"] == 1


def test_intact_sources_keep_their_verdicts(tmp_path):
    """The rule never touches a day whose evidence is there: a full day
    of jsonl rows keeps CLEAN / LEAK; a db with a day of rows keeps LEAK
    from the events table with covered_h = the window."""
    d = _seed(tmp_path)                             # 30 h of jsonl rows
    rep = P.cat1_truth(d, now=NOW)
    assert rep["wallet"]["verdict"] == "CLEAN" and rep["overall"] == "CLEAN"
    assert rep["wallet"]["evidence"] == {"ok": True, "covered_h": 24.0,
                                         "reason": None}
    assert "evidence missing" not in P.format_cat1_line(rep)
    _write_jsonl(os.path.join(d, "decisions.jsonl"),
                 _leak_rows(NOW - 6 * H)
                 + [_row(NOW - 30 * H, "radar", "candidate", "reject", "x")])
    rep = P.cat1_truth(d, now=NOW)
    assert rep["wallet"]["verdict"] == "LEAK" and rep["overall"] == "LEAK"
    _events_db(os.path.join(d, "memehound.db"),
               _leak_rows(NOW - 6 * H)
               + [_row(NOW - 30 * H, "ingest", "poll-health", "observe")])
    rep = P.cat1_truth(d, now=NOW)
    assert rep["wallet"]["src"] == "memehound.db events table"
    assert rep["wallet"]["verdict"] == "LEAK" and rep["overall"] == "LEAK"
    assert rep["wallet"]["evidence"] == {"ok": True, "covered_h": 24.0,
                                         "reason": None}


def test_evidence_missing_outranks_leak_and_the_card_shows_the_reason(
        tmp_path):
    """Trading LEAK (ledger gone) plus unreadable audit rows: the overall
    word is EVIDENCE-MISSING, not LEAK; the Discord card carries the
    reason in the wallet field and the alarm colour."""
    d = _seed(tmp_path)
    os.remove(os.path.join(d, "ledger.jsonl"))
    os.remove(os.path.join(d, "decisions.jsonl"))
    rep = P.cat1_truth(d, now=NOW)
    assert rep["trading"]["verdict"] == "LEAK"
    assert rep["overall"] == "EVIDENCE-MISSING"
    assert P.CAT1_RANK["EVIDENCE-MISSING"] > P.CAT1_RANK["LEAK"]
    card = embed_alert(P.cat1_alert_row(rep, now=NOW))
    assert card["color"] == COLOR_LOSS
    assert "OVERALL EVIDENCE-MISSING" in card["description"]
    wallet_field = [f for f in card["fields"]
                    if f["name"].startswith("WALLET")][0]
    assert "EVIDENCE-MISSING" in wallet_field["name"]
    assert "memehound.db missing" in wallet_field["value"]
    assert "decisions.jsonl missing" in wallet_field["value"]


# ------------------------------------------ (g) http evidence missing (1E)
def _http_leak_day(tmp_path):
    """A day whose http area reads LEAK from the watchdog log and the
    alerts file, with a healing http block in the health file."""
    d = _seed(tmp_path)
    json.dump({"generated_at": NOW - 10,
               "http": {"rebuilds": 2, "phantoms": 1, "total_timeouts": 7,
                        "host_saturated": 0}},
              open(os.path.join(d, "discovery-health.json"), "w"))
    with open(os.path.join(d, "pulse.log"), "a") as fh:
        fh.write(f"{P._iso(NOW - 3 * H)} HARD trading-dead: no market-source "
                 f"success for 999m\n")
    _write_jsonl(os.path.join(d, P.ALERTS_FILE), [
        {"kind": "pulse", "status": "soft", "at": NOW - 5 * H,
         "failures": ["trading-dead"], "detail": {}, "action": "alert-only",
         "source": "trade-watchdog"}])
    assert P.cat1_truth(d, now=NOW)["http"]["verdict"] == "LEAK"
    return d


def _health(d, doc):
    json.dump(doc, open(os.path.join(d, "discovery-health.json"), "w"))


_HTTP_BLOCK = {"rebuilds": 2, "phantoms": 1, "total_timeouts": 7,
               "host_saturated": 0}


@pytest.mark.parametrize("shape,needle", [
    ("health-missing", "discovery-health.json missing"),
    ("health-corrupt", "discovery-health.json unreadable"),
    ("health-no-http-block", "no http block"),
    ("health-stale", "discovery-health.json stale"),
    ("pulse-log-missing", "pulse.log missing"),
    ("all-gone", "pulse.log missing"),
])
def test_missing_http_evidence_reads_evidence_missing_never_clean(
        tmp_path, shape, needle):
    """Residual 1E (2026-09-22): the http area read its three sources
    separately and a source that was gone counted as zero. With every
    http source removed the area — and the overall word — went from
    LEAK to CLEAN inside the same window. Missing, unreadable or stale
    http evidence is EVIDENCE-MISSING with the reason, ranked above LEAK."""
    d = _http_leak_day(tmp_path)
    health = os.path.join(d, "discovery-health.json")
    if shape == "health-missing":
        os.remove(health)
    elif shape == "health-corrupt":
        open(health, "w").write("{torn")
    elif shape == "health-no-http-block":
        _health(d, {"generated_at": NOW - 10, "sources": {}})
    elif shape == "health-stale":
        _health(d, {"generated_at": NOW - P.CAT1_HEALTH_STALE_S - 60,
                    "http": _HTTP_BLOCK})
    elif shape == "pulse-log-missing":
        os.remove(os.path.join(d, "pulse.log"))
    else:
        for name in ("discovery-health.json", "pulse.log", P.ALERTS_FILE):
            os.remove(os.path.join(d, name))
    rep = P.cat1_truth(d, now=NOW)
    assert rep["http"]["verdict"] == "EVIDENCE-MISSING", rep["http"]
    assert rep["http"]["evidence"]["ok"] is False
    assert needle in rep["http"]["evidence"]["reason"], rep["http"]
    assert rep["overall"] == "EVIDENCE-MISSING"
    line = P.format_cat1_line(rep)
    assert "HTTP EVIDENCE-MISSING: evidence missing: " in line
    assert needle in line
    assert "OVERALL EVIDENCE-MISSING" in line
    card = embed_alert(P.cat1_alert_row(rep, now=NOW))
    http_field = [f for f in card["fields"] if f["name"].startswith("HTTP")][0]
    assert "EVIDENCE-MISSING" in http_field["name"]
    assert needle in http_field["value"]


def test_fresh_http_evidence_keeps_its_verdicts(tmp_path):
    """The rule never touches a day whose http evidence is there: a
    health file just inside the freshness limit with a LEAK keeps LEAK;
    a clean, fresh day keeps CLEAN; a missing alerts file alone is a day
    without alerts, not missing evidence."""
    d = _http_leak_day(tmp_path)
    _health(d, {"generated_at": NOW - P.CAT1_HEALTH_STALE_S + 60,
                "http": _HTTP_BLOCK})
    rep = P.cat1_truth(d, now=NOW)
    assert rep["http"]["verdict"] == "LEAK"
    assert rep["http"]["evidence"] == {"ok": True, "reason": None}
    os.remove(os.path.join(d, P.ALERTS_FILE))
    assert P.cat1_truth(d, now=NOW)["http"]["verdict"] == "LEAK"
    clean = _seed(tmp_path / "clean")
    rep = P.cat1_truth(clean, now=NOW)
    assert rep["http"]["verdict"] == "CLEAN" and rep["overall"] == "CLEAN"
    assert "evidence missing" not in P.format_cat1_line(rep)
