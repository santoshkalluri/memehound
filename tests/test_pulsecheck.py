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
