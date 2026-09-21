"""Cold attack round 3 → build round 4 (2026-09-21, record J, C1-D):

D3.1: memehound.service is Restart=on-failure. A daemon that dies every
N < 15 min was granted the young-daemon grace on every restart (its
started_at reset each time, and the verdict it inherited was never dead
because grace returned before judging): a market dead for hours never
became a HARD trading-dead finding. The grace is now judged against the
start of the no-success STREAK, kept in pulse-state.json and on tmpfs.

D3.2: the HARD row's two channels both failed on one tick (alerts file
unappendable AND the webhook POST failed — the 09-14 DNS-down shape).
The restart happened, the row went to stderr/pulse.log only, and once
the disk recovered nothing wrote it. It is now spooled on tmpfs and
appended at the start of the next tick.

Every test drives the real pulsecheck.run_check on tmp_path with a fake
runner (no real systemctl) and a monkeypatched webhook poster."""
import json
import os
import subprocess
import time

from memehound import pulsecheck as P

NOW = time.time()


class Proc:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout, self.stderr = rc, out, ""


def runner(cmd, **kw):
    if "is-active" in cmd or "restart" in cmd:
        return Proc(0)
    return Proc(0, "")                     # `show`: systemd says nothing


def _tick(data, now, started_at):
    for name in ("radar.json", "trader_state.json"):
        p = os.path.join(data, name)
        with open(p, "w") as fh:
            fh.write("{}")
        os.utime(p, (now, now))
    doc = {"generated_at": now,
           "http": {"started_at": started_at, "hosts": {}, "rebuilds": 0,
                    "last_success_at": None, "inflight": 0, "phantoms": 0},
           "sources": {"dex-lists": {"last_success_at": None},
                       "gecko-lists": {"last_success_at": None}}}
    with open(os.path.join(data, P.HEALTH_FILE), "w") as fh:
        json.dump(doc, fh)
    return P.run_check(data, now=now, runner=runner, trading_dead_enabled=True)


def _simulate(data, cycle_s, ticks=36):
    t0 = NOW
    results = []
    for k in range(ticks):
        now = t0 + 300 * k
        uptime = (now - t0) % cycle_s if cycle_s else now - t0
        r = _tick(data, now, now - uptime)
        results.append((k * 5, r["failures"], r["action"]))
    return results


def _first_dead(results):
    return next((m for m, f, _ in results if "trading-dead" in f), None)


# -- D3.1 --------------------------------------------------------------------

def test_d3_1_crash_loop_does_not_re_grant_the_young_daemon_grace(tmp_path):
    data = str(tmp_path / "data")
    os.makedirs(data)
    single = _first_dead(_simulate(data, cycle_s=0))
    assert single == 15
    loop_dir = str(tmp_path / "loop")
    os.makedirs(loop_dir)
    looped = _first_dead(_simulate(loop_dir, cycle_s=600))
    assert looped is not None, (
        "a daemon crash-restarting every 10 min was never judged trading-dead")
    assert looped == single


def test_d3_1_streak_start_is_kept_in_state_and_on_tmpfs(tmp_path):
    data = str(tmp_path / "data")
    os.makedirs(data)
    _tick(data, NOW, NOW - 30)
    state = json.load(open(os.path.join(data, P.STATE_FILE)))
    assert state[P.MARKET_SILENT_KEY] == NOW - 30
    assert P._read_market_silent_stamp(data) == NOW - 30
    # the process dies and restarts: a later started_at keeps the streak
    r = _tick(data, NOW + 600, NOW + 590)
    assert r["failures"] == []
    state = json.load(open(os.path.join(data, P.STATE_FILE)))
    assert state[P.MARKET_SILENT_KEY] == NOW - 30


def test_d3_1_state_unsavable_still_ends_the_grace_via_tmpfs(tmp_path,
                                                             monkeypatch):
    """A full disk cannot save pulse-state.json; the tmpfs stamp alone
    carries the streak start across the crash loop."""
    data = str(tmp_path / "data")
    os.makedirs(data)
    monkeypatch.setattr(P, "_save_state", lambda path, state: None)
    looped = _first_dead(_simulate(data, cycle_s=600))
    assert looped == 15


def test_d3_1_a_market_success_since_start_clears_the_streak(tmp_path):
    data = str(tmp_path / "data")
    os.makedirs(data)
    _tick(data, NOW, NOW - 30)
    assert P._read_market_silent_stamp(data) is not None
    doc = {"generated_at": NOW + 300,
           "http": {"started_at": NOW - 30,
                    "hosts": {"api.dexscreener.com": NOW + 290}},
           "sources": {"dex-lists": {"last_success_at": NOW + 290}}}
    with open(os.path.join(data, P.HEALTH_FILE), "w") as fh:
        json.dump(doc, fh)
    for name in ("radar.json", "trader_state.json"):
        os.utime(os.path.join(data, name), (NOW + 300, NOW + 300))
    r = P.run_check(data, now=NOW + 300, runner=runner,
                    trading_dead_enabled=True)
    assert r["failures"] == []
    state = json.load(open(os.path.join(data, P.STATE_FILE)))
    assert P.MARKET_SILENT_KEY not in state
    assert P._read_market_silent_stamp(data) is None
    # a fresh restart after that success gets its own grace again
    r = _tick(data, NOW + 600, NOW + 590)
    assert r["failures"] == []
    r = _tick(data, NOW + 600 + 14 * 60, NOW + 590)
    assert r["failures"] == []
    r = _tick(data, NOW + 600 + 16 * 60, NOW + 590)
    assert "trading-dead" in r["failures"]


def test_d3_1_single_start_grace_and_verdict_are_unchanged(tmp_path):
    """The legacy shape: one process, grace for 15 minutes, then dead."""
    data = str(tmp_path / "data")
    os.makedirs(data)
    results = _simulate(data, cycle_s=0, ticks=5)
    assert [f for _, f, _ in results] == [[], [], [], ["trading-dead"],
                                          ["trading-dead"]]


# -- D3.2 --------------------------------------------------------------------

def _both_channels_down(tmp_path, monkeypatch):
    data = str(tmp_path / "data")
    os.makedirs(data)
    alerts = os.path.join(data, P.ALERTS_FILE)
    open(os.path.join(data, "trader_state.json"), "w").write("{}")
    os.makedirs(alerts)                      # the append fails (EISDIR)
    monkeypatch.setattr(P, "_webhook_url",
                        lambda: "https://discord.invalid/api/webhooks/x")
    posted = []
    monkeypatch.setattr(P, "_post_webhook",
                        lambda url, payload: (posted.append(payload), False)[1])
    return data, alerts, posted


def _recover(data, alerts, now):
    os.rmdir(alerts)
    for name in ("radar.json", "trader_state.json"):
        p = os.path.join(data, name)
        open(p, "w").write("{}")
        os.utime(p, (now, now))
    open(os.path.join(data, P.LEDGER_FILE), "w").write(
        json.dumps({"kind": "close", "t": now - 100}) + "\n")


def test_d3_2_hard_row_lost_by_both_channels_lands_on_the_next_tick(
        tmp_path, monkeypatch):
    data, alerts, posted = _both_channels_down(tmp_path, monkeypatch)
    r1 = P.run_check(data, now=NOW, runner=runner)
    assert r1["action"] == "restart" and r1["alerted"] is False
    assert r1["alert_fallback"] == "webhook-failed" and len(posted) == 1
    spool = P._alert_spool_path(data)
    assert os.path.exists(spool)
    _recover(data, alerts, NOW + 300)
    r2 = P.run_check(data, now=NOW + 300, runner=runner)
    assert r2["action"] == "none"
    rows = [json.loads(l) for l in open(alerts) if l.strip()]
    hard = [r for r in rows if r.get("status") == "hard"]
    assert len(hard) == 1, rows
    assert hard[0]["action"] == "restart"
    assert hard[0]["failures"] == ["radar-stale"]
    assert hard[0]["at"] == NOW and hard[0]["spooled"] is True
    assert not os.path.exists(spool)
    P.run_check(data, now=NOW + 600, runner=runner)
    rows = [json.loads(l) for l in open(alerts) if l.strip()]
    assert len([r for r in rows if r.get("status") == "hard"]) == 1


def test_d3_2_rows_stay_spooled_while_the_disk_is_still_sick(tmp_path,
                                                              monkeypatch):
    data, alerts, posted = _both_channels_down(tmp_path, monkeypatch)
    P.run_check(data, now=NOW, runner=runner)
    P.run_check(data, now=NOW + 300, runner=runner)   # capped, still down
    spool = P._alert_spool_path(data)
    lines = [l for l in open(spool) if l.strip()]
    assert len(lines) == 2
    _recover(data, alerts, NOW + 600)
    P.run_check(data, now=NOW + 600, runner=runner)
    rows = [json.loads(l) for l in open(alerts) if l.strip()]
    assert [r["action"] for r in rows if r.get("status") == "hard"] == [
        "restart", "restart-capped"]
    assert not os.path.exists(spool)


def test_d3_2_webhook_success_does_not_spool(tmp_path, monkeypatch):
    data, alerts, posted = _both_channels_down(tmp_path, monkeypatch)
    monkeypatch.setattr(P, "_post_webhook",
                        lambda url, payload: (posted.append(payload), True)[1])
    r1 = P.run_check(data, now=NOW, runner=runner)
    assert r1["alerted"] is True and r1["alert_fallback"] == "webhook"
    assert not os.path.exists(P._alert_spool_path(data))


def test_d3_2_spool_replay_is_the_first_thing_a_tick_does_even_when_healthy(
        tmp_path, monkeypatch):
    data = str(tmp_path / "data")
    os.makedirs(data)
    os.makedirs(P.RESTART_STAMP_DIR, exist_ok=True)
    with open(P._alert_spool_path(data), "w") as fh:
        fh.write(json.dumps({"kind": "pulse", "status": "hard", "at": NOW - 900,
                             "failures": ["state-stale"], "detail": {},
                             "action": "restart", "spooled": True}) + "\n")
        fh.write("{torn\n")
    alerts = os.path.join(data, P.ALERTS_FILE)
    _recover(data, alerts, NOW) if os.path.isdir(alerts) else None
    for name in ("radar.json", "trader_state.json"):
        p = os.path.join(data, name)
        open(p, "w").write("{}")
        os.utime(p, (NOW, NOW))
    open(os.path.join(data, P.LEDGER_FILE), "w").write(
        json.dumps({"kind": "close", "t": NOW - 100}) + "\n")
    r = P.run_check(data, now=NOW, runner=runner)
    assert r["failures"] == [] and r["action"] == "none"
    rows = [json.loads(l) for l in open(alerts) if l.strip()]
    assert len(rows) == 1 and rows[0]["failures"] == ["state-stale"]
    assert not os.path.exists(P._alert_spool_path(data))
