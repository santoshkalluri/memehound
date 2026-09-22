"""Cold attack round 3 (2026-09-21), record C1-D, holes D-1 and D-2.

D-1: pulse-state.json unsavable (read-only / full disk — the 2026-08-17
     incident class). The 1/hour restart cap lived only in that file, so
     every 5-minute tick restarted the daemon, and the Discord row (an
     append on the same disk) never landed. Now the cap is also read from
     systemd's ActiveEnterTimestamp through the same injectable runner,
     and a failed Discord append falls back to POSTing the webhook.
D-2: pulse-state.json deleted + discovery-health.json torn: the dead
     verdict had nothing to carry and read as healthy. Now "verdict
     memory lost AND evidence unreadable" is a HARD alert-only finding,
     `evidence-unavailable` — never a silent healthy verdict, never a
     restart on evidence nobody can read.

Every test drives the real pulsecheck.run_check against tmp_path with a
fake runner (no real systemctl) and a monkeypatched webhook poster (no
real network)."""
import json
import os
import stat
import subprocess
import time
from datetime import datetime, timezone

import pytest

from memehound import pulsecheck

NOW = time.time()


class _SystemdRunner:
    """Behaves like systemd: `restart` records the moment and `show -p
    ActiveEnterTimestamp --value` answers with that moment, formatted the
    way systemctl prints it. Never touches real systemd."""

    def __init__(self, active=True):
        self.active = active
        self.calls = []
        self.active_since = None          # wall-clock seconds, or None
        self.clock = NOW                  # set by the test before each tick

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        if "is-active" in argv:
            return subprocess.CompletedProcess(
                argv, 0 if self.active else 3,
                "active\n" if self.active else "inactive\n", "")
        if "restart" in argv:
            self.active_since = self.clock
            return subprocess.CompletedProcess(argv, 0, "", "")
        if "show" in argv and "ActiveEnterTimestamp" in argv:
            if self.active_since is None:
                return subprocess.CompletedProcess(argv, 0, "n/a\n", "")
            stamp = datetime.fromtimestamp(self.active_since, tz=timezone.utc)
            return subprocess.CompletedProcess(
                argv, 0, stamp.strftime("%a %Y-%m-%d %H:%M:%S UTC") + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    @property
    def restarts(self):
        return [c for c in self.calls if "restart" in c]


@pytest.fixture
def readonly_dir(tmp_path):
    """A data dir nothing can be created in (what a full disk looks like
    to _save_state, _alert and _log). Restored in the finally so pytest
    can clean up."""
    d = tmp_path / "data"
    d.mkdir()
    os.chmod(d, stat.S_IRUSR | stat.S_IXUSR)
    try:
        yield str(d)
    finally:
        os.chmod(d, stat.S_IRWXU)


@pytest.fixture
def poster(monkeypatch):
    """Records webhook POSTs instead of sending them; the URL comes from a
    stub too, so config.load() is never consulted."""
    posts = []

    def fake_post(url, payload):
        posts.append((url, payload))
        return True

    monkeypatch.setattr(pulsecheck, "_post_webhook", fake_post)
    monkeypatch.setattr(pulsecheck, "_webhook_url",
                        lambda: "https://discord.test/webhook/abc")
    return posts


# ---------------------------------------------------------------- D-1 (1)

def test_d1_cap_holds_from_systemd_when_state_is_unsavable(readonly_dir,
                                                            poster):
    """d2_1: radar/state absent (HARD), data dir read-only, 4 ticks 5m
    apart. The fake systemd answers `show` with the restart it recorded,
    so exactly ONE restart may happen in 15 minutes."""
    runner = _SystemdRunner(active=True)
    actions = []
    for k in range(4):
        runner.clock = NOW + k * 300
        r = pulsecheck.run_check(readonly_dir, now=NOW + k * 300,
                                 runner=runner, health=None)
        actions.append(r["action"])
        assert r["failures"] == ["radar-stale", "state-stale"]
    assert not os.path.exists(os.path.join(readonly_dir, "pulse-state.json"))
    assert len(runner.restarts) == 1, (
        f"restarts in 15 minutes: {len(runner.restarts)} actions={actions}")
    assert actions == ["restart", "restart-capped", "restart-capped",
                       "restart-capped"]


def test_d1_cap_uses_the_newer_of_systemd_and_state_file(tmp_path, poster):
    """Writable state that says 'restarted 2h ago' loses to systemd's
    'active since 10m ago' — the cap is the max of both evidences."""
    d = str(tmp_path)
    (tmp_path / "pulse-state.json").write_text(
        json.dumps({"last_restart_at": NOW - 7200}))
    runner = _SystemdRunner(active=True)
    runner.active_since = NOW - 600
    runner.clock = NOW
    r = pulsecheck.run_check(d, now=NOW, runner=runner, health=None)
    assert r["failures"] == ["radar-stale", "state-stale"]
    assert r["action"] == "restart-capped"
    assert runner.restarts == []


def test_d1_inactive_unit_is_started_regardless_of_active_enter_stamp(
        tmp_path, poster):
    """A unit that is NOT active is started even if it became active
    recently (it died since): the systemd stamp caps only a running unit,
    so a crash right after a start is not left dead for an hour."""
    d = str(tmp_path)
    runner = _SystemdRunner(active=False)
    runner.active_since = NOW - 300
    runner.clock = NOW
    r = pulsecheck.run_check(d, now=NOW, runner=runner, health=None)
    assert "service-inactive" in r["failures"]
    assert r["action"] == "restart"
    assert len(runner.restarts) == 1


@pytest.mark.parametrize("text,expect", [
    ("Mon 2026-09-21 08:58:12 UTC\n", 1789981092.0),
    ("2026-09-21 08:58:12 UTC", 1789981092.0),
    ("@1789981092", 1789981092.0),
    ("n/a\n", None),
    ("", None),
    ("active\n", None),
    ("0", None),
])
def test_d1_systemd_stamp_parser_is_tolerant(text, expect):
    assert pulsecheck._parse_systemd_stamp(text) == expect


def test_d1_systemd_stamp_parser_reads_local_zone_as_local_time():
    naive = datetime(2026, 9, 21, 8, 58, 12)
    local = time.strftime("%Z", naive.timetuple())
    got = pulsecheck._parse_systemd_stamp(
        naive.strftime("%a %Y-%m-%d %H:%M:%S ") + local)
    assert got == time.mktime(naive.timetuple())


# ---------------------------------------------------------------- D-1 (2)

def test_d1_failed_alert_append_posts_the_webhook_directly(readonly_dir,
                                                             poster, capsys):
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r = pulsecheck.run_check(readonly_dir, now=NOW, runner=runner,
                             health=None)
    assert r["action"] == "restart"
    assert r["alerted"] is True
    assert r.get("alert_fallback") == "webhook"
    assert len(poster) == 1
    url, payload = poster[0]
    assert url == "https://discord.test/webhook/abc"
    blob = json.dumps(payload)
    assert "radar-stale" in blob and "state-stale" in blob
    assert "radar.json missing" in blob
    assert "discord append failed" in capsys.readouterr().err


def test_d1_no_webhook_url_is_loud_on_stderr_and_never_raises(
        readonly_dir, monkeypatch, capsys):
    monkeypatch.setattr(pulsecheck, "_webhook_url", lambda: "")
    monkeypatch.setattr(pulsecheck, "_post_webhook",
                        lambda url, payload: pytest.fail("must not POST"))
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r = pulsecheck.run_check(readonly_dir, now=NOW, runner=runner,
                             health=None)
    assert r["action"] == "restart"
    assert r["alerted"] is False
    assert r.get("alert_fallback") == "no-webhook-url"
    err = capsys.readouterr().err
    assert "discord append failed" in err and "no-webhook-url" in err


def test_d1_webhook_poster_failure_never_raises(readonly_dir, monkeypatch):
    monkeypatch.setattr(pulsecheck, "_webhook_url",
                        lambda: "https://discord.test/webhook/abc")

    def boom(url, payload):
        raise RuntimeError("network down")

    monkeypatch.setattr(pulsecheck, "_post_webhook", boom)
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r = pulsecheck.run_check(readonly_dir, now=NOW, runner=runner,
                             health=None)
    assert r["action"] == "restart"
    assert r["alerted"] is False
    assert r.get("alert_fallback") == "webhook-failed"


def test_d1_real_poster_swallows_unreachable_url():
    """The stdlib poster itself: a bad URL scheme / closed port returns
    False, never raises (5 s timeout is the ceiling)."""
    assert pulsecheck._post_webhook("http://127.0.0.1:9/x", {"a": 1}) is False
    assert pulsecheck._post_webhook("not a url", {"a": 1}) is False


def test_d1_writable_dir_does_not_post_the_webhook(tmp_path, poster):
    """The fallback fires only when the append fails."""
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r = pulsecheck.run_check(str(tmp_path), now=NOW, runner=runner,
                             health=None)
    assert r["action"] == "restart" and r["alerted"] is True
    assert r.get("alert_fallback") is None
    assert poster == []


# ---------------------------------------------------------------- D-2 (3)

def _health_silent(d, now):
    json.dump({"generated_at": now,
               "http": {"started_at": now - 7200,
                        "hosts": {"api.dexscreener.com": now - 3600}},
               "sources": {"dex-lists": {"last_success_at": now - 3600}}},
              open(os.path.join(d, "discovery-health.json"), "w"))


def _fresh(d):
    for f in ("radar.json", "trader_state.json"):
        open(os.path.join(d, f), "w").write("{}")


def test_d2_state_deleted_plus_torn_health_is_evidence_unavailable(tmp_path,
                                                                   poster):
    """d2_3 verbatim: tick 1 judges trading dead and restarts; the state
    file is deleted and the health file torn; tick 2 must NOT read as
    healthy — and must not restart on evidence nobody can read."""
    d = str(tmp_path)
    _fresh(d)
    _health_silent(d, NOW)
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r1 = pulsecheck.run_check(d, now=NOW, runner=runner,
                              trading_dead_enabled=True)
    assert r1["failures"] == ["trading-dead"] and r1["action"] == "restart"

    os.unlink(os.path.join(d, "pulse-state.json"))
    open(os.path.join(d, "discovery-health.json"), "w").write('{"generated_at": ')
    _fresh(d)
    runner.clock = NOW + 300
    r2 = pulsecheck.run_check(d, now=NOW + 300, runner=runner,
                              trading_dead_enabled=True)
    assert "evidence-unavailable" in r2["failures"], r2
    assert r2["action"] == "alert-only"
    assert r2["alerted"] is True
    assert len(runner.restarts) == 1
    rows = [json.loads(l) for l in
            open(os.path.join(d, "discord-alerts.jsonl")) if l.strip()]
    assert rows[-1]["failures"] == ["evidence-unavailable"]
    assert rows[-1]["status"] == "hard"
    assert "unreadable" in rows[-1]["detail"]["evidence-unavailable"]
    assert "pulse-state.json" in rows[-1]["detail"]["evidence-unavailable"]


def test_d2_evidence_unavailable_is_alert_only_even_with_readonly_dir(
        readonly_dir, poster):
    """State unsavable every tick (D-1 shape) AND health torn: the finding
    lands (through the webhook fallback) and never restarts by itself."""
    d = readonly_dir
    os.chmod(d, stat.S_IRWXU)
    _fresh(d)
    open(os.path.join(d, "discovery-health.json"), "w").write("garbage")
    os.chmod(d, stat.S_IRUSR | stat.S_IXUSR)
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r = pulsecheck.run_check(d, now=NOW, runner=runner,
                             trading_dead_enabled=True)
    assert r["failures"] == ["evidence-unavailable"]
    assert r["action"] == "alert-only"
    assert runner.restarts == []
    assert r["alerted"] is True and r.get("alert_fallback") == "webhook"
    assert "evidence-unavailable" in json.dumps(poster[0][1])


def test_d2_prior_dead_verdict_in_state_still_carries_and_restarts(tmp_path,
                                                                    poster):
    """The state file survives with a dead verdict: the existing carry
    rule is untouched (trading-dead, restart under the cap)."""
    d = str(tmp_path)
    _fresh(d)
    _health_silent(d, NOW)
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r1 = pulsecheck.run_check(d, now=NOW, runner=runner,
                              trading_dead_enabled=True)
    assert r1["failures"] == ["trading-dead"]
    open(os.path.join(d, "discovery-health.json"), "w").write('{"generated_at": ')
    _fresh(d)
    runner.clock = NOW + 300
    r2 = pulsecheck.run_check(d, now=NOW + 300, runner=runner,
                              trading_dead_enabled=True)
    assert r2["failures"] == ["trading-dead"]
    assert r2["action"] == "restart-capped"
    rows = [json.loads(l) for l in
            open(os.path.join(d, "discord-alerts.jsonl")) if l.strip()]
    assert "carried" in rows[-1]["detail"]["trading-dead"]


def test_d2_state_present_without_verdict_and_torn_health_stays_silent(
        tmp_path, poster):
    """Pinned by tests/test_pulse_trading_dead.py: a state file that
    exists (a prior run) but holds no verdict is memory that says
    'nothing was dead' — a torn health file then judges nothing. Only
    LOST memory turns unreadable evidence into a finding."""
    d = str(tmp_path)
    _fresh(d)
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r1 = pulsecheck.run_check(d, now=NOW, runner=runner,
                              trading_dead_enabled=True)
    assert r1["failures"] == []
    open(os.path.join(d, "discovery-health.json"), "w").write("garbage")
    _fresh(d)
    runner.clock = NOW + 300
    r2 = pulsecheck.run_check(d, now=NOW + 300, runner=runner,
                              trading_dead_enabled=True)
    assert r2["failures"] == []


def test_d2_evidence_unavailable_plus_real_hard_failure_still_restarts(
        tmp_path, poster):
    """Alert-only is for the lone finding; alongside a stale radar the
    restart (under the cap) proceeds as before."""
    d = str(tmp_path)
    open(os.path.join(d, "discovery-health.json"), "w").write("garbage")
    runner = _SystemdRunner(active=True)
    runner.clock = NOW
    r = pulsecheck.run_check(d, now=NOW, runner=runner,
                             trading_dead_enabled=True)
    assert "evidence-unavailable" in r["failures"]
    assert "radar-stale" in r["failures"]
    assert r["action"] == "restart"
    assert len(runner.restarts) == 1


# ---------------------------------------------------------------- D-1 (3)
# tmpfs restart stamp: the third, disk-independent evidence of the last
# restart (follow-up to D-1: with systemd silent AND the state unsavable
# there was no evidence left; a full data disk does not touch tmpfs).

class _MuteRunner:
    """d2_1's runner verbatim: rc 0 and EMPTY stdout for EVERY command —
    systemd tells nothing, not even ActiveEnterTimestamp."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    @property
    def restarts(self):
        return [c for c in self.calls if c[:3] == ["systemctl", "--user",
                                                   "restart"]]


def test_d1_cap_holds_via_tmpfs_stamp_when_systemd_and_state_say_nothing(
        readonly_dir, poster, tmp_path, monkeypatch):
    """d2_1 exactly (mute runner, read-only data dir, 4 ticks 5m apart),
    RESTART_STAMP_DIR patched to tmp_path: exactly one restart."""
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(pulsecheck, "RESTART_STAMP_DIR", str(run))
    runner = _MuteRunner()
    actions = []
    for k in range(4):
        r = pulsecheck.run_check(readonly_dir, now=NOW + k * 300,
                                 runner=runner, health=None)
        actions.append(r["action"])
        assert r["failures"] == ["radar-stale", "state-stale"]
    assert not os.path.exists(os.path.join(readonly_dir, "pulse-state.json"))
    assert len(runner.restarts) == 1, (
        f"restarts in 15 minutes: {len(runner.restarts)} actions={actions}")
    assert actions == ["restart", "restart-capped", "restart-capped",
                       "restart-capped"]
    # re-attack V (2026-09-22): the unsavable state is spooled to the
    # same directory (memehound-pulse-state-*.json); count restart stamps
    stamps = [p for p in run.glob("memehound-pulse-*.json")
              if not p.name.startswith(pulsecheck.STATE_SPOOL_PREFIX)]
    assert len(stamps) == 1
    doc = json.loads(stamps[0].read_text())
    assert doc["last_restart_at"] == NOW
    assert doc["data_dir"] == os.path.abspath(readonly_dir)


def test_d1_tmpfs_stamp_is_keyed_by_data_dir_and_tolerant(tmp_path,
                                                          monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(pulsecheck, "RESTART_STAMP_DIR", str(run))
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    pulsecheck._write_restart_stamp(a, NOW)
    assert pulsecheck._read_restart_stamp(a) == NOW
    assert pulsecheck._read_restart_stamp(b) is None
    pa = pulsecheck._restart_stamp_path(a)
    assert os.path.basename(pa).startswith("memehound-pulse-")
    assert pa != pulsecheck._restart_stamp_path(b)
    # garbage, wrong data_dir, and a missing dir all read as None, no raise
    open(pa, "w").write("{")
    assert pulsecheck._read_restart_stamp(a) is None
    open(pa, "w").write(json.dumps({"last_restart_at": NOW, "data_dir": b}))
    assert pulsecheck._read_restart_stamp(a) is None
    monkeypatch.setattr(pulsecheck, "RESTART_STAMP_DIR",
                        str(tmp_path / "does-not-exist"))
    assert pulsecheck._read_restart_stamp(a) is None
    pulsecheck._write_restart_stamp(a, NOW)          # best-effort: no raise


def test_d1_tmpfs_stamp_write_prunes_stale_stamps(tmp_path, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(pulsecheck, "RESTART_STAMP_DIR", str(run))
    old = run / "memehound-pulse-000000000000.json"
    old.write_text("{}")
    os.utime(old, (time.time() - 3 * 86400, time.time() - 3 * 86400))
    fresh = run / "memehound-pulse-111111111111.json"
    fresh.write_text("{}")
    other = run / "unrelated.json"
    other.write_text("{}")
    os.utime(other, (time.time() - 3 * 86400, time.time() - 3 * 86400))
    pulsecheck._write_restart_stamp(str(tmp_path / "d"), NOW)
    assert not old.exists()
    assert fresh.exists() and other.exists()
