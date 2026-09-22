"""pulsecheck — the external job-liveness watchdog.

The 2026-08-17 incident: disk-full killed scan_loop, the process stayed
"active" for 3 days while radar.json froze and trading stopped. These
tests pin the contract: fresh artifacts = touch nothing; stale artifacts
= alarm + restart, at most once per hour; quiet ledger = warn only, at
most once per 6h; corrupt watchdog state degrades, never crashes."""
import json
import os
import subprocess
import time

from memehound.pulsecheck import run_check
from memehound.discordbot import embed_alert

NOW = 1_787_300_000.0


class _Runner:
    """Records every systemctl call; never touches real systemd."""

    def __init__(self, active=True, restart_rc=0):
        self.active = active
        self.restart_rc = restart_rc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(tuple(argv))
        if "is-active" in argv:
            return subprocess.CompletedProcess(
                argv, 0 if self.active else 3,
                "active\n" if self.active else "inactive\n", "")
        return subprocess.CompletedProcess(argv, self.restart_rc, "", "")

    @property
    def restarts(self):
        return [c for c in self.calls if "restart" in c]


def _touch(path, mtime):
    path.write_text("{}")
    os.utime(path, (mtime, mtime))


def _seed(tmp_path, *, radar_age=60.0, state_age=60.0, close_age=3600.0):
    """A healthy data dir: fresh radar/state, a close an hour ago."""
    _touch(tmp_path / "radar.json", NOW - radar_age)
    _touch(tmp_path / "trader_state.json", NOW - state_age)
    if close_age is not None:
        rows = [{"t": NOW - close_age - 120, "kind": "open", "mint": "M"},
                {"t": NOW - close_age, "kind": "close", "mint": "M",
                 "pnl_usd": 1.0}]
        (tmp_path / "ledger.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows))
    return tmp_path


def _alerts(tmp_path):
    path = tmp_path / "discord-alerts.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text().splitlines() if line]


def _state(tmp_path):
    return json.loads((tmp_path / "pulse-state.json").read_text())


def test_fresh_files_no_action(tmp_path):
    _seed(tmp_path)
    runner = _Runner(active=True)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["failures"] == []
    assert result["action"] == "none"
    assert runner.restarts == []
    assert _alerts(tmp_path) == []
    assert "ok" in (tmp_path / "pulse.log").read_text()


def test_stale_radar_alerts_and_restarts(tmp_path):
    _seed(tmp_path, radar_age=11 * 60)      # limit is 10m
    runner = _Runner(active=True)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["failures"] == ["radar-stale"]
    assert result["action"] == "restart"
    assert runner.restarts == [
        ("systemctl", "--user", "restart", "memehound.service")]
    rows = _alerts(tmp_path)
    assert len(rows) == 1
    assert rows[0]["kind"] == "pulse"
    assert rows[0]["status"] == "hard"
    assert rows[0]["action"] == "restart"
    assert rows[0]["failures"] == ["radar-stale"]
    assert _state(tmp_path)["last_restart_at"] == NOW
    log = (tmp_path / "pulse.log").read_text()
    assert "radar-stale" in log and "restarted" in log


def test_stale_trader_state_and_dead_service_are_hard(tmp_path):
    _seed(tmp_path, state_age=16 * 60)      # limit is 15m
    runner = _Runner(active=False)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["failures"] == ["state-stale", "service-inactive"]
    assert result["action"] == "restart"
    assert len(runner.restarts) == 1


def test_missing_radar_is_a_hard_failure_not_a_crash(tmp_path):
    _seed(tmp_path)
    (tmp_path / "radar.json").unlink()
    runner = _Runner(active=True)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["failures"] == ["radar-stale"]
    assert result["action"] == "restart"


def test_restart_cap_alarms_but_does_not_restart(tmp_path):
    _seed(tmp_path, radar_age=11 * 60)
    (tmp_path / "pulse-state.json").write_text(
        json.dumps({"last_restart_at": NOW - 600}))    # 10m ago, cap is 1h
    runner = _Runner(active=True)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["action"] == "restart-capped"
    assert runner.restarts == []
    rows = _alerts(tmp_path)
    assert len(rows) == 1                   # capped still alarms
    assert rows[0]["action"] == "restart-capped"
    assert _state(tmp_path)["last_restart_at"] == NOW - 600   # slot kept


def test_restart_cap_expires_after_an_hour(tmp_path):
    _seed(tmp_path, radar_age=11 * 60)
    (tmp_path / "pulse-state.json").write_text(
        json.dumps({"last_restart_at": NOW - 3601}))
    runner = _Runner(active=True)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["action"] == "restart"
    assert len(runner.restarts) == 1
    assert _state(tmp_path)["last_restart_at"] == NOW


def test_soft_quiet_ledger_alerts_without_restart(tmp_path):
    _seed(tmp_path, close_age=13 * 3600)    # warn limit is 12h

    result = run_check(str(tmp_path), now=NOW, runner=_Runner(active=True))

    assert result["failures"] == []
    assert result["soft_failures"] == ["ledger-quiet"]
    assert result["action"] == "alert-only"
    rows = _alerts(tmp_path)
    assert len(rows) == 1
    assert rows[0]["status"] == "soft"
    assert rows[0]["action"] == "alert-only"
    assert _state(tmp_path)["last_soft_alert_at"] == NOW


def test_soft_alert_deduped_to_one_per_six_hours(tmp_path):
    _seed(tmp_path, close_age=13 * 3600)
    run_check(str(tmp_path), now=NOW, runner=_Runner(active=True))

    again = run_check(str(tmp_path), now=NOW + 300,
                      runner=_Runner(active=True))
    assert again["action"] == "soft-capped"
    assert len(_alerts(tmp_path)) == 1      # still just the first row

    six_later = NOW + 6 * 3600 + 1
    _touch(tmp_path / "radar.json", six_later - 60)      # daemon still fine,
    _touch(tmp_path / "trader_state.json", six_later - 60)   # just no trades
    later = run_check(str(tmp_path), now=six_later,
                      runner=_Runner(active=True))
    assert later["action"] == "alert-only"
    assert len(_alerts(tmp_path)) == 2


def test_missing_ledger_is_soft_only(tmp_path):
    _seed(tmp_path, close_age=None)         # no ledger.jsonl at all

    result = run_check(str(tmp_path), now=NOW, runner=_Runner(active=True))

    assert result["failures"] == []
    assert result["soft_failures"] == ["ledger-quiet"]
    assert result["action"] == "alert-only"


def test_corrupt_pulse_state_never_crashes_and_still_heals(tmp_path):
    _seed(tmp_path, radar_age=11 * 60)
    (tmp_path / "pulse-state.json").write_text("{not json at all")
    runner = _Runner(active=True)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["action"] == "restart"    # unknown cap slot: heal anyway
    assert len(runner.restarts) == 1
    assert _state(tmp_path)["last_restart_at"] == NOW   # state reborn clean


def test_failed_restart_burns_the_cap_slot_and_says_so(tmp_path):
    _seed(tmp_path, radar_age=11 * 60)
    runner = _Runner(active=True, restart_rc=1)

    result = run_check(str(tmp_path), now=NOW, runner=runner)

    assert result["action"] == "restart-failed"
    assert _state(tmp_path)["last_restart_at"] == NOW
    assert _alerts(tmp_path)[0]["action"] == "restart-failed"


def test_torn_ledger_tail_line_is_skipped(tmp_path):
    _seed(tmp_path, close_age=3600)
    with open(tmp_path / "ledger.jsonl", "a", encoding="utf-8") as fh:
        fh.write('{"t": 99, "kind": "clo')     # crash mid-write

    result = run_check(str(tmp_path), now=NOW, runner=_Runner(active=True))

    assert result["soft_failures"] == []


def test_discord_pusher_renders_pulse_rows(tmp_path):
    _seed(tmp_path, radar_age=11 * 60)
    run_check(str(tmp_path), now=NOW, runner=_Runner(active=True))
    hard = embed_alert(_alerts(tmp_path)[0])
    assert hard is not None
    assert "PULSE" in hard["title"]
    assert "radar" in hard["description"]

    soft = embed_alert({"kind": "pulse", "status": "soft", "at": NOW,
                        "failures": ["ledger-quiet"],
                        "detail": {"ledger-quiet": "newest close 13.0h ago"},
                        "action": "alert-only"})
    assert soft is not None
    assert "QUIET" in soft["title"]


def test_defaults_wired_in_config():
    from memehound.config import DEFAULTS
    pc = DEFAULTS["pulsecheck"]
    assert pc["radar_stale_min"] == 10
    assert pc["state_stale_min"] == 15
    assert pc["ledger_quiet_h"] == 12
    assert pc["restart_cap_min"] == 60
    assert pc["soft_alert_cap_h"] == 6
    assert pc["service"] == "memehound.service"


def test_wall_clock_default_now(tmp_path):
    """now=None must use the real clock, not crash."""
    t = time.time()
    _touch(tmp_path / "radar.json", t)
    _touch(tmp_path / "trader_state.json", t)
    (tmp_path / "ledger.jsonl").write_text(
        json.dumps({"t": t - 60, "kind": "close"}) + "\n")

    result = run_check(str(tmp_path), runner=_Runner(active=True))

    assert result["failures"] == []
    assert result["action"] == "none"


# ---------------------------------------------------------------------------
# Soft health checks (category 1E "trustworthy discovery health reporting").
# Knob pulsecheck.health_alerts_enabled, default OFF. Alert-only, transition
# based, isolated from the HARD checks, and provably unable to restart.
# ---------------------------------------------------------------------------
import ast
import inspect

import pytest

from memehound import pulsecheck as pc_mod
from memehound.pulsecheck import health_options, run_health_checks

HOUR = 3600.0


class _HRunner(_Runner):
    """_Runner plus answers for list-units (failed set) and MainPID."""

    def __init__(self, active=True, restart_rc=0, failed=(), pids=None):
        super().__init__(active=active, restart_rc=restart_rc)
        self.failed = list(failed)
        self.pids = dict(pids or {})

    def __call__(self, argv, **kwargs):
        if "list-units" in argv:
            self.calls.append(tuple(argv))
            out = "".join(f"{u} loaded failed failed some description\n"
                          for u in self.failed)
            return subprocess.CompletedProcess(argv, 0, out, "")
        if "show" in argv and "MainPID" in argv:
            self.calls.append(tuple(argv))
            svc = [a for a in argv if a.endswith(".service")][0]
            return subprocess.CompletedProcess(
                argv, 0, f"{self.pids.get(svc, 0)}\n", "")
        return super().__call__(argv, **kwargs)


def _source(now, *, failures=0, interval=60.0, success_age=10.0):
    return {"failures": failures,
            "last_attempt_at": now - 5.0,
            "last_failure_at": None,
            "last_success_at": (None if success_age is None
                                else now - success_age),
            "next_due_at": now - 5.0 + interval}


def _health_files(tmp_path, now, *, sources=None, inbox=None, gaps=None,
                  irrecoverable=0, generated_age=5.0):
    inbox_row = {"pending": 10, "max_items": 5000, "lost_total": 0,
                 "oldest_age_s": 60.0, "retrying": 0}
    inbox_row.update(inbox or {})
    (tmp_path / "discovery-health.json").write_text(json.dumps({
        "version": 1, "generated_at": now - generated_age,
        "inbox": inbox_row,
        "sources": sources if sources is not None else {
            "dex-lists": _source(now)}}))
    (tmp_path / "feed-gaps.json").write_text(json.dumps({
        "v": 1, "irrecoverable_total": irrecoverable,
        "gaps": gaps if gaps is not None else []}))


def _healthy_opts(**over):
    """Knob set with the check ON and probes stubbed to healthy values."""
    opts = health_options(enabled=True)
    opts.update(over)
    return opts


def _quiet_probes(monkeypatch, free_gb=500.0, rss=None):
    monkeypatch.setattr(pc_mod, "_free_gb", lambda path: free_gb)
    monkeypatch.setattr(pc_mod, "_rss_gb",
                        lambda pid: (rss or {}).get(pid, 0.1))


def _health_rows(tmp_path):
    return [r for r in _alerts(tmp_path) if r.get("health")]


@pytest.mark.parametrize("health", [None, "knobs-off"])
def test_health_knob_default_off_changes_nothing(tmp_path, monkeypatch,
                                                 health):
    """Both shapes the live path can pass: no options at all, and the
    config-derived dict with health_alerts_enabled False (what main() sends
    today)."""
    _seed(tmp_path)
    _health_files(tmp_path, NOW, sources={"gmgn": _source(NOW, failures=9)})
    _quiet_probes(monkeypatch, free_gb=1.0)   # would fire if it ran
    runner = _HRunner(failed=["memehound-x.service"])
    opts = health_options() if health == "knobs-off" else None
    if opts is not None:
        assert opts["enabled"] is False

    result = run_check(str(tmp_path), now=NOW, runner=runner, health=opts)

    assert result["health"] is None
    assert _alerts(tmp_path) == []
    assert "health" not in _state(tmp_path)
    assert not any("list-units" in c for c in runner.calls)


def test_health_defaults_wired_in_config_and_off():
    from memehound.config import DEFAULTS
    pc = DEFAULTS["pulsecheck"]
    assert pc["health_alerts_enabled"] is False
    assert pc["health_realert_h"] == 6
    assert pc["source_fail_n"] == 3
    assert pc["source_stale_x"] == 3
    assert pc["inbox_oldest_h"] == 12
    assert pc["inbox_pending_frac"] == 0.8
    assert pc["disk_min_free_gb"] == 100
    assert pc["memory_max_gb"] == 6
    assert "memehound-v2-bridge.service" in pc["memory_services"]
    assert health_options()["enabled"] is False


def test_health_source_stale_names_the_source(tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW, sources={
        "dex-lists": _source(NOW),
        "gmgn-flow": _source(NOW, failures=3),                # >= N
        "gecko-lists": _source(NOW, interval=60, success_age=15 * 60),
    })
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    msg = out["findings"]["discovery-source-stale"]
    assert "gmgn-flow" in msg and "3 fail" in msg
    assert "gecko-lists" in msg and "15.0m" in msg
    assert "dex-lists" not in msg


def test_health_source_stale_floor_stops_backoff_false_alarm(
        tmp_path, monkeypatch):
    """After one failure next_due is a short backoff, not the interval;
    3x a 5s backoff must not call a 2-minute-old success stale."""
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW, sources={
        "gmgn-flow": {"failures": 1, "last_attempt_at": NOW - 5,
                      "last_failure_at": NOW - 5,
                      "last_success_at": NOW - 120,
                      "next_due_at": NOW}})
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    assert "discovery-source-stale" not in out["findings"]


def test_health_stale_health_file_is_one_finding_not_every_source(
        tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW, generated_age=2 * HOUR,
                  sources={"a": _source(NOW), "b": _source(NOW)})
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    assert "discovery-health-stale" in out["findings"]
    assert "discovery-source-stale" not in out["findings"]


def test_health_inbox_pressure_numbers(tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW, inbox={"oldest_age_s": 13 * HOUR,
                                        "pending": 4100, "max_items": 5000,
                                        "lost_total": 384})
    state = {}
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    msg = out["findings"]["discovery-inbox-pressure"]
    assert "13.0h" in msg and "4100/5000" in msg
    assert "lost +" not in msg               # first tick: no baseline
    assert "lost_total 384" in msg           # ...but the total stays visible

    # 2026-09-09: +6 lost in 5 min is the normal trickle, not pressure —
    # the delta rule (inbox_lost_delta_alert over inbox_lost_window_min)
    # replaced "grew since last tick", which was a standing alert
    _health_files(tmp_path, NOW + 300, inbox={"lost_total": 390})
    out = run_health_checks(str(tmp_path), now=NOW + 300, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert "discovery-inbox-pressure" not in out["findings"]

    _health_files(tmp_path, NOW + 600, inbox={"lost_total": 390 + 200})
    out = run_health_checks(str(tmp_path), now=NOW + 600, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    msg = out["findings"]["discovery-inbox-pressure"]
    assert "lost +206" in msg and "lost_total 590" in msg


def test_health_feed_gap_growth(tmp_path, monkeypatch):
    """Contract attack 2026-09-21 (record T, #42): a NEW pending gap is
    its own finding (keyed by gap id), whatever the all-states count does;
    the irrecoverable total still alerts on a rise, as before."""
    _quiet_probes(monkeypatch)
    gaps = [{"id": "g1", "state": "recovered"}, {"id": "g2", "state": "partial"}]
    _health_files(tmp_path, NOW, gaps=gaps)
    state = {}
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert not [k for k in out["findings"] if k.startswith("feed-gap")]

    gaps.append({"id": "g3", "state": "open", "feed": "wallet-ws",
                 "shard": "wallet feed", "started_at": NOW + 200})
    _health_files(tmp_path, NOW + 300, gaps=gaps)
    out = run_health_checks(str(tmp_path), now=NOW + 300, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert "feed-gap:g3" in out["findings"] and "feed-gap:g3" in out["new"]
    assert "wallet-ws" in out["findings"]["feed-gap:g3"]

    _health_files(tmp_path, NOW + 600, gaps=gaps, irrecoverable=1)
    out = run_health_checks(str(tmp_path), now=NOW + 600, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert "irrecoverable 0->1" in out["findings"]["feed-gap"]
    assert "feed-gap:g3" not in out["new"]         # still pending: holding

    _health_files(tmp_path, NOW + 900, gaps=gaps, irrecoverable=1)
    out = run_health_checks(str(tmp_path), now=NOW + 900, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert "feed-gap" not in out["findings"]


def _partial(i, feed="tape"):
    return {"id": f"{feed}:s{i}", "feed": feed, "shard": f"s{i}",
            "started_at": 1000.0 + i, "reconnected_at": 1001.0 + i,
            "state": "partial", "reason": "tape-backfill-off",
            "recovered_rows": 0, "boundary": {}}


def test_p42_new_pending_gap_alerts_once_and_its_terminal_state_once(
        tmp_path, monkeypatch):
    """Attack a10: the live ledger is capped at 200 rows and 198 are
    partial, so opening a gap evicts one old partial row and the
    all-states "unrecovered" count never moves — the finding was
    structurally dead. Transition contract: one SOFT row when a gap id
    first shows up pending, none while it stays pending, one when it
    goes terminal (with the reason), and no clear row for either."""
    _quiet_probes(monkeypatch)
    gaps = [_partial(i) for i in range(200)]
    _health_files(tmp_path, NOW, gaps=gaps)
    state = {}
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert out["rows"] == []                       # baseline tick

    # today's wallet-ws drop: open, then reconnected -> recovery-pending;
    # the 200-cap evicts the oldest partial row, the count stays 200
    gaps = gaps[1:] + [{
        "id": "wallet-ws:wallet feed:99", "feed": "wallet-ws",
        "shard": "wallet feed", "started_at": NOW + 250,
        "reconnected_at": NOW + 254, "state": "recovery-pending",
        "reason": "", "recovered_rows": 0,
        "boundary": {"generation": 3, "wallets": 25}}]
    assert len(gaps) == 200
    _health_files(tmp_path, NOW + 300, gaps=gaps)
    out = run_health_checks(str(tmp_path), now=NOW + 300, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    key = "feed-gap:wallet-ws:wallet feed:99"
    assert out["new"] == [key]
    assert len(out["rows"]) == 1 and out["rows"][0]["failures"] == [key]
    msg = out["findings"][key]
    assert "wallet-ws" in msg and "recovery-pending" in msg
    assert "25" in msg                             # wallets behind

    # still pending 5 min later: holding, no second row
    _health_files(tmp_path, NOW + 600, gaps=gaps)
    out = run_health_checks(str(tmp_path), now=NOW + 600, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert out["rows"] == [] and key in out["findings"]

    # unreadable ledger: the pending finding is carried, not cleared
    (tmp_path / "feed-gaps.json").write_text("{torn")
    out = run_health_checks(str(tmp_path), now=NOW + 900, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert key in out["findings"] and out["cleared"] == []

    # the 6 h axe: terminal partial/catchup-timeout -> ONE row, with the
    # reason, and no "health-clear" row for the pending key
    gaps[-1] = dict(gaps[-1], state="partial", reason="catchup-timeout")
    _health_files(tmp_path, NOW + 1200, gaps=gaps)
    out = run_health_checks(str(tmp_path), now=NOW + 1200, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    ended = "feed-gap-ended:wallet-ws:wallet feed:99"
    assert out["new"] == [ended]
    assert [r["failures"] for r in out["rows"]] == [[ended]]
    assert "partial/catchup-timeout" in out["findings"][ended]
    assert key not in out["findings"]

    # next tick: nothing more about this gap, ever — no clear row either
    _health_files(tmp_path, NOW + 1500, gaps=gaps)
    out = run_health_checks(str(tmp_path), now=NOW + 1500, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert out["rows"] == [] and out["cleared"] == []
    assert not [k for k in out["findings"] if k.startswith("feed-gap")]
    _health_files(tmp_path, NOW + 1800, gaps=gaps)
    out = run_health_checks(str(tmp_path), now=NOW + 1800, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert out["rows"] == []
    # the persisted baseline is plain JSON (the pulse saves it)
    json.dumps(state)


def test_p42_gap_evicted_while_pending_is_reported_not_forgotten(
        tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    gaps = [_partial(i) for i in range(3)] + [{
        "id": "wallet-ws:wallet feed:7", "feed": "wallet-ws",
        "shard": "wallet feed", "started_at": NOW - 10,
        "reconnected_at": None, "state": "open", "reason": "",
        "recovered_rows": 0, "boundary": {}}]
    _health_files(tmp_path, NOW, gaps=gaps)
    state = {}
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    key = "feed-gap:wallet-ws:wallet feed:7"
    assert out["new"] == [key]
    _health_files(tmp_path, NOW + 300, gaps=gaps[:3])     # row gone
    out = run_health_checks(str(tmp_path), now=NOW + 300, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    ended = "feed-gap-ended:wallet-ws:wallet feed:7"
    assert out["new"] == [ended] and out["cleared"] == []
    assert "left the ledger" in out["findings"][ended]


def test_health_failed_units_listed(tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW)
    runner = _HRunner(failed=["memehound-dune-pull.service",
                              "memehound-unit-drift.service"])
    out = run_health_checks(str(tmp_path), now=NOW, runner=runner,
                            state={}, opts=_healthy_opts())
    msg = out["findings"]["unit-failed"]
    assert "memehound-dune-pull.service" in msg
    assert "memehound-unit-drift.service" in msg
    listed = [c for c in runner.calls if "list-units" in c][0]
    assert "--state=failed" in listed and "restart" not in listed


def test_health_disk_low_both_sides_of_threshold(tmp_path, monkeypatch):
    _health_files(tmp_path, NOW)
    _quiet_probes(monkeypatch, free_gb=50.0)
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts(disk_min_free_gb=100))
    assert "50.0 GB free" in out["findings"]["disk-low"]

    _quiet_probes(monkeypatch, free_gb=150.0)
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts(disk_min_free_gb=100))
    assert "disk-low" not in out["findings"]


def test_health_memory_high_names_service(tmp_path, monkeypatch):
    _health_files(tmp_path, NOW)
    _quiet_probes(monkeypatch, rss={6065: 2.4, 1928087: 8.7})
    runner = _HRunner(pids={"memehound.service": 6065,
                            "memehound-v2-bridge.service": 1928087})
    out = run_health_checks(str(tmp_path), now=NOW, runner=runner,
                            state={}, opts=_healthy_opts(memory_max_gb=6))
    msg = out["findings"]["memory-high"]
    assert "memehound-v2-bridge.service" in msg and "8.7 GB" in msg
    assert "memehound.service 2.4" not in msg

    _quiet_probes(monkeypatch, rss={6065: 2.4, 1928087: 5.0})
    out = run_health_checks(str(tmp_path), now=NOW, runner=runner,
                            state={}, opts=_healthy_opts(memory_max_gb=6))
    assert "memory-high" not in out["findings"]


def test_health_transition_alerts_once_realerts_after_6h_then_clears(
        tmp_path, monkeypatch):
    _seed(tmp_path)
    _health_files(tmp_path, NOW)
    _quiet_probes(monkeypatch, free_gb=20.0)
    opts = _healthy_opts()

    r1 = run_check(str(tmp_path), now=NOW, runner=_HRunner(), health=opts)
    assert r1["failures"] == [] and r1["action"] == "none"
    assert list(r1["health"]["findings"]) == ["disk-low"]
    rows = _health_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["kind"] == "pulse" and rows[0]["status"] == "soft"
    assert rows[0]["action"] == "alert-only"
    assert rows[0]["failures"] == ["disk-low"]
    assert _state(tmp_path)["health"]["active"]["disk-low"]["since"] == NOW

    _seed(tmp_path)                    # keep HARD artifacts fresh
    _touch(tmp_path / "radar.json", NOW + 300)
    _touch(tmp_path / "trader_state.json", NOW + 300)
    run_check(str(tmp_path), now=NOW + 300, runner=_HRunner(), health=opts)
    assert len(_health_rows(tmp_path)) == 1          # holding, no new row

    later = NOW + 6 * HOUR + 1
    _touch(tmp_path / "radar.json", later)
    _touch(tmp_path / "trader_state.json", later)
    _health_files(tmp_path, later)     # daemon still publishing health
    run_check(str(tmp_path), now=later, runner=_HRunner(), health=opts)
    assert len(_health_rows(tmp_path)) == 2          # re-alert after 6h

    _quiet_probes(monkeypatch, free_gb=500.0)
    _touch(tmp_path / "radar.json", later + 300)
    _touch(tmp_path / "trader_state.json", later + 300)
    _health_files(tmp_path, later + 300)
    r4 = run_check(str(tmp_path), now=later + 300, runner=_HRunner(),
                   health=opts)
    rows = _health_rows(tmp_path)
    assert len(rows) == 3
    assert rows[-1]["failures"] == ["health-clear"]
    assert "disk-low" in rows[-1]["detail"]["health-clear"]
    assert r4["health"]["findings"] == {}
    assert _state(tmp_path)["health"]["active"] == {}


def test_health_rows_render_in_discord(tmp_path, monkeypatch):
    _seed(tmp_path)
    _health_files(tmp_path, NOW)
    _quiet_probes(monkeypatch, free_gb=20.0)
    run_check(str(tmp_path), now=NOW, runner=_HRunner(),
              health=_healthy_opts())
    embed = embed_alert(_health_rows(tmp_path)[0])
    assert embed is not None
    assert "disk-low" in embed["description"]
    assert "no restart" in embed["description"]


def test_health_check_exception_cannot_break_hard_checks(
        tmp_path, monkeypatch):
    """Fault: a soft check raises. The HARD path must still restart and the
    exit-code driver (failures) must be identical to the no-health run."""
    _seed(tmp_path, radar_age=11 * 60)
    _health_files(tmp_path, NOW)
    _quiet_probes(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("probe exploded")
    monkeypatch.setitem(pc_mod.HEALTH_CHECKS, "disk", boom)
    runner = _HRunner()

    result = run_check(str(tmp_path), now=NOW, runner=runner,
                       health=_healthy_opts())

    assert result["failures"] == ["radar-stale"]
    assert result["action"] == "restart"
    assert len(runner.restarts) == 1
    assert "disk" in result["health"]["errors"]
    assert "probe exploded" in (tmp_path / "pulse.log").read_text()


def test_health_stage_exception_cannot_break_hard_checks(
        tmp_path, monkeypatch):
    """Fault: the whole health stage raises (not just one probe)."""
    _seed(tmp_path, radar_age=11 * 60)

    def boom(*a, **k):
        raise RuntimeError("stage exploded")
    monkeypatch.setattr(pc_mod, "run_health_checks", boom)
    runner = _HRunner()

    result = run_check(str(tmp_path), now=NOW, runner=runner,
                       health=_healthy_opts())
    assert result["failures"] == ["radar-stale"]
    assert result["action"] == "restart"
    assert result["health"]["errors"]["stage"].startswith("RuntimeError")


def test_health_restart_path_unreachable(tmp_path, monkeypatch):
    """Every finding firing at once, HARD checks green: the restart function
    must not be called and no systemctl call may carry 'restart'. A rogue
    check that restarts trips the spy."""
    _seed(tmp_path)
    _health_files(tmp_path, NOW, generated_age=0.0,
                  sources={"gmgn": _source(NOW, failures=5)},
                  inbox={"oldest_age_s": 20 * HOUR, "pending": 4999},
                  gaps=[{"id": "g", "state": "open"}], irrecoverable=3)
    _quiet_probes(monkeypatch, free_gb=1.0, rss={1: 99.0})
    called = []
    monkeypatch.setattr(pc_mod, "_restart",
                        lambda *a, **k: called.append(a) or True)
    runner = _HRunner(failed=["memehound-dune-pull.service"],
                      pids={"memehound.service": 1,
                            "memehound-v2-bridge.service": 1})

    result = run_check(str(tmp_path), now=NOW, runner=runner,
                       health=_healthy_opts())

    assert set(result["health"]["findings"]) >= {
        "discovery-source-stale", "discovery-inbox-pressure", "unit-failed",
        "disk-low", "memory-high"}
    assert result["failures"] == [] and result["action"] == "none"
    assert called == []
    assert runner.restarts == []
    assert not any("restart" in " ".join(c) for c in runner.calls)


def test_health_code_never_mentions_restart():
    """Static proof: no health function references _restart or the word."""
    funcs = [run_health_checks, pc_mod._health_stage,
             *pc_mod.HEALTH_CHECKS.values()]
    for fn in funcs:
        src = inspect.getsource(fn)
        tree = ast.parse(inspect.cleandoc(src) if src[0] == " " else src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id != "_restart", fn.__name__
            if isinstance(node, ast.Attribute):
                assert node.attr != "_restart", fn.__name__
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert "restart" not in node.value.lower(), (
                    fn.__name__, node.value)


def test_health_preview_writes_nothing(tmp_path, monkeypatch):
    _seed(tmp_path)
    _health_files(tmp_path, NOW)
    _quiet_probes(monkeypatch, free_gb=1.0)
    before = sorted(os.listdir(tmp_path))

    out = pc_mod.preview_health(str(tmp_path), now=NOW, runner=_HRunner(),
                                opts=_healthy_opts())

    assert "disk-low" in out["findings"]
    assert sorted(os.listdir(tmp_path)) == before


# ---------------------------------------------------------------------------
# 2026-09-09 re-verification gaps (research/category-1-2-reverify-2026-09-09.md)
# 1E: future stamps read as healthy; wallet WS open-but-silent invisible;
# inbox-pressure fires on a monotonic total. Attack first, then the fix.
# ---------------------------------------------------------------------------

def test_health_future_stamped_health_file_is_clock_skew_not_healthy(
        tmp_path, monkeypatch):
    """A snapshot written 'an hour from now' is a lie: it must never read
    as fresh, and the alert must name the skew (diagnostics.py already
    rejects the same file)."""
    _quiet_probes(monkeypatch)
    # every source in it would count as healthy if the file were believed
    _health_files(tmp_path, NOW, generated_age=-HOUR,
                  sources={"dex-lists": _source(NOW + HOUR)})
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    assert "discovery-health-clock-skew" in out["findings"]
    msg = out["findings"]["discovery-health-clock-skew"]
    assert "future" in msg and "60" in msg          # names the skew + limit
    assert "discovery-source-stale" not in out["findings"]


def test_health_future_source_stamp_is_clock_skew(tmp_path, monkeypatch):
    """The file is honest but one source's last_success_at leads the wall
    clock by an hour: that source is NOT fresh, and the alert names it."""
    _quiet_probes(monkeypatch)
    src = _source(NOW)
    src["last_success_at"] = NOW + HOUR
    _health_files(tmp_path, NOW, sources={"gmgn": src,
                                          "dex-lists": _source(NOW)})
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    msg = out["findings"]["discovery-health-clock-skew"]
    assert "gmgn" in msg and "dex-lists" not in msg


def test_health_small_clock_lead_is_tolerated(tmp_path, monkeypatch):
    """+30s is inside the 60s tolerance (the writer's wall clock and the
    pulse timer's need not agree to the second)."""
    _quiet_probes(monkeypatch)
    src = _source(NOW)
    src["last_success_at"] = NOW + 30
    _health_files(tmp_path, NOW, generated_age=-30.0, sources={"gmgn": src})
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    assert "discovery-health-clock-skew" not in out["findings"]
    assert out["errors"] == {}


def _wallet_ws_file(tmp_path, now, block, generated_age=5.0):
    _health_files(tmp_path, now, generated_age=generated_age)
    path = tmp_path / "discovery-health.json"
    doc = json.loads(path.read_text())
    if block is not None:
        doc["wallet_ws"] = block
    path.write_text(json.dumps(doc))


def test_health_wallet_ws_open_but_silent_alerts(tmp_path, monkeypatch):
    """connected=True with no frame for 15 minutes is a dead stream the
    gap ledger cannot see (no disconnect ever fires). Must alert."""
    _quiet_probes(monkeypatch)
    _wallet_ws_file(tmp_path, NOW, {"connected": True, "notifications": 12,
                                    "generation": 3,
                                    "last_message_age_s": 900.0},
                    generated_age=0.0)
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    msg = out["findings"]["wallet-ws-silent"]
    assert "15.0m" in msg and "generation 3" in msg and "limit 10m" in msg


def test_health_wallet_ws_silent_counts_the_file_age_too(tmp_path,
                                                          monkeypatch):
    """The age in the file is as-of its stamp: 500s silent in a file
    written 200s ago is 700s silent now."""
    _quiet_probes(monkeypatch)
    _wallet_ws_file(tmp_path, NOW, {"connected": True, "notifications": 1,
                                    "generation": 1,
                                    "last_message_age_s": 500.0},
                    generated_age=200.0)
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    assert "wallet-ws-silent" in out["findings"]


@pytest.mark.parametrize("block", [
    None,                                                   # older daemon
    {"connected": False, "notifications": 0, "generation": 0,
     "last_message_age_s": 5000.0},                          # gap path's job
    {"connected": True, "notifications": 5, "generation": 1,
     "last_message_age_s": 120.0},                           # chatty
    {"connected": True, "notifications": 0, "generation": 1,
     "last_message_age_s": None},                            # just connected
])
def test_health_wallet_ws_quiet_cases_do_not_alert(tmp_path, monkeypatch,
                                                   block):
    _quiet_probes(monkeypatch)
    _wallet_ws_file(tmp_path, NOW, block)
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    assert "wallet-ws-silent" not in out["findings"]
    assert out["errors"] == {}


def test_health_inbox_lost_delta_not_monotonic_total(tmp_path, monkeypatch):
    """lost_total only ever grows (3,009 live, +~10 per tick): the old rule
    'grew since last tick' was a standing alert every 5 minutes. The alert
    must be about the RATE (lost inside the window) and saturation."""
    _quiet_probes(monkeypatch)
    state = {}
    lost = 3000
    for tick in range(12):                         # an hour of slow growth
        now = NOW + tick * 300
        lost += 10
        _health_files(tmp_path, now, inbox={"lost_total": lost})
        out = run_health_checks(str(tmp_path), now=now, runner=_HRunner(),
                                state=state, opts=_healthy_opts())
        assert "discovery-inbox-pressure" not in out["findings"], tick
    # a burst: +250 on top of the trickle (+50 across the 30m window,
    # oldest sample at now-30m) -> alert, lost_total stays visible
    now = NOW + 12 * 300
    _health_files(tmp_path, now, inbox={"lost_total": lost + 250})
    out = run_health_checks(str(tmp_path), now=now, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    msg = out["findings"]["discovery-inbox-pressure"]
    assert "lost +300" in msg and f"lost_total {lost + 250}" in msg
    assert "30m" in msg and "limit 200" in msg
    # samples outside the window fall away: the same total, 40 min later,
    # is no longer a burst
    now = NOW + 12 * 300 + 40 * 60
    _health_files(tmp_path, now, inbox={"lost_total": lost + 250})
    out = run_health_checks(str(tmp_path), now=now, runner=_HRunner(),
                            state=state, opts=_healthy_opts())
    assert "discovery-inbox-pressure" not in out["findings"]
    # the ring is bounded: never more than the window's worth of samples
    assert len(state["health"]["baseline"]["lost_samples"]) <= 8


def test_health_inbox_saturation_alerts(tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW, inbox={"saturated": True, "lost_total": 7})
    out = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                            state={}, opts=_healthy_opts())
    msg = out["findings"]["discovery-inbox-pressure"]
    assert "saturated" in msg and "lost_total 7" in msg


def test_health_2026_09_09_knobs_wired_in_config():
    from memehound.config import DEFAULTS
    pc = DEFAULTS["pulsecheck"]
    assert pc["clock_skew_s"] == 60
    assert pc["wallet_ws_silent_s"] == 600
    assert pc["inbox_lost_delta_alert"] == 200
    assert pc["inbox_lost_window_min"] == 30
    opts = health_options()
    assert opts["clock_skew_s"] == 60.0
    assert opts["wallet_ws_silent_s"] == 600.0
    assert opts["inbox_lost_delta"] == 200
    assert opts["inbox_lost_window_s"] == 1800.0


# ------------------------ unevidenced clears (1E, 2026-09-09)
# A corrupt/stale health file made every discovery finding vanish from the
# probe's output, and the transition step read "absent" as "recovered".

def test_health_corrupt_health_file_is_its_own_finding_and_clears_nothing(
        tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW,
                  sources={"dex-lists": _source(NOW, failures=9)})
    state = {}
    r1 = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert "discovery-source-stale" in r1["findings"]
    (tmp_path / "discovery-health.json").write_text("{corrupt")
    r2 = run_health_checks(str(tmp_path), now=NOW + 60, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert "discovery-health-unreadable" in r2["findings"]
    assert "discovery-source-stale" in r2["findings"]     # carried
    assert r2["cleared"] == []
    assert r2["new"] == ["discovery-health-unreadable"]
    assert state["health"]["active"]["discovery-source-stale"]["since"] == NOW
    _health_files(tmp_path, NOW + 120)                    # valid + healthy
    r3 = run_health_checks(str(tmp_path), now=NOW + 120, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert r3["cleared"] == ["discovery-health-unreadable",
                             "discovery-source-stale"]
    assert r3["findings"] == {}


def test_health_stale_health_file_does_not_clear_source_finding(
        tmp_path, monkeypatch):
    _quiet_probes(monkeypatch)
    _health_files(tmp_path, NOW,
                  sources={"dex-lists": _source(NOW, failures=9)})
    state = {}
    run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                      state=state, opts=_healthy_opts())
    later = NOW + 3 * HOUR                         # daemon stopped publishing
    r2 = run_health_checks(str(tmp_path), now=later, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert "discovery-health-stale" in r2["findings"]
    assert "discovery-source-stale" in r2["findings"]     # carried
    assert r2["cleared"] == []


def test_health_probe_exception_does_not_clear_its_findings(
        tmp_path, monkeypatch):
    _health_files(tmp_path, NOW)
    _quiet_probes(monkeypatch, free_gb=20.0)
    state = {}
    r1 = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert "disk-low" in r1["findings"]

    def boom(*_a, **_k):
        raise RuntimeError("probe exploded")
    monkeypatch.setitem(pc_mod.HEALTH_CHECKS, "disk", boom)
    r2 = run_health_checks(str(tmp_path), now=NOW + 60, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert "disk" in r2["errors"]
    assert "disk-low" in r2["findings"]                   # carried
    assert r2["cleared"] == []


# ------------------------ unstamped snapshots (review 2026-09-22, 1E)
# A discovery-health.json whose generated_at is missing, NaN or a string
# passed every age test (None compares with nothing), so a healthy-looking
# block in it cleared live source / inbox / wallet-ws alarms with no fresh
# evidence. Zero and far-future stamps were already carried (stale / clock
# skew). Now: no valid stamp = not evidence; alarms carry; the file gets its
# own soft finding until a valid, fresh snapshot lands.

def _snapshot_doc(tmp_path, now, generated, *, healthy):
    doc = {"version": 1, "generated_at": generated,
           "sources": {"dex-lists": _source(now, failures=0 if healthy
                                            else 9)},
           "inbox": {"pending": 10, "max_items": 5000, "lost_total": 0,
                     "oldest_age_s": 1.0 if healthy else 200 * HOUR,
                     "retrying": 0},
           "wallet_ws": {"connected": True, "generation": 1,
                         "notifications": 5,
                         "last_push_age_s": 1.0 if healthy else 5 * HOUR}}
    if generated == "absent":
        doc.pop("generated_at")
    (tmp_path / "discovery-health.json").write_text(json.dumps(doc))
    (tmp_path / "feed-gaps.json").write_text(json.dumps(
        {"v": 1, "irrecoverable_total": 0, "gaps": []}))


_ALARMS = ("discovery-source-stale", "discovery-inbox-pressure",
           "wallet-ws-silent")


@pytest.mark.parametrize("stamp", ["absent", float("nan"), 0, -1,
                                   "yesterday"])
def test_health_snapshot_without_a_valid_stamp_clears_nothing(
        tmp_path, monkeypatch, stamp):
    _quiet_probes(monkeypatch)
    _snapshot_doc(tmp_path, NOW, NOW - 5.0, healthy=False)
    state = {}
    r1 = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert all(k in r1["findings"] for k in _ALARMS)
    _snapshot_doc(tmp_path, NOW + 60, stamp, healthy=True)   # looks fine
    r2 = run_health_checks(str(tmp_path), now=NOW + 60, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert all(k in r2["findings"] for k in _ALARMS), r2["findings"]
    assert r2["cleared"] == []
    assert r2["new"] == ["health-snapshot-invalid"]
    assert state["health"]["active"]["wallet-ws-silent"]["since"] == NOW
    # a valid, fresh snapshot with the same healthy blocks clears them
    _snapshot_doc(tmp_path, NOW + 120, NOW + 115.0, healthy=True)
    r3 = run_health_checks(str(tmp_path), now=NOW + 120, runner=_HRunner(),
                           state=state, opts=_healthy_opts())
    assert r3["findings"] == {}
    assert r3["cleared"] == sorted([*_ALARMS, "health-snapshot-invalid"])


def test_health_unstamped_snapshot_does_not_count_as_a_valid_read(
        tmp_path, monkeypatch):
    """An unstamped file is not the "last valid read" the missing-file
    finding reports."""
    _quiet_probes(monkeypatch)
    _snapshot_doc(tmp_path, NOW, "absent", healthy=True)
    state = {}
    r = run_health_checks(str(tmp_path), now=NOW, runner=_HRunner(),
                          state=state, opts=_healthy_opts())
    assert "health-snapshot-invalid" in r["findings"]
    assert "discovery_health_seen_at" not in state["health"]["baseline"]
