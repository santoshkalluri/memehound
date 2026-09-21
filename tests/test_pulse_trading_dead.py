"""pulsecheck HARD probe "trading-dead" (audit 2026-09-21, record A §2).

For nine days the daemon loop was alive (radar.json fresh every scan,
trader_state.json saved every ~90s, unit active) while every outbound
HTTP call died in the pool. No HARD probe looked at HTTP success, so
nothing restarted it. This probe reads the daemon's own http block in
discovery-health.json (per-host last success, rebuild counter) — or, for
an older daemon that writes no such block, the market sources' last
success — and calls the job dead when NOTHING has succeeded for
trading_dead_s while the loop is otherwise fresh.

Evidence rule (Cat-1 round 3, 1E): a missing or unreadable file carries
the previous verdict. It never reads as healthy.
"""
import json
import os
import subprocess

from memehound import pulsecheck as pc_mod
from memehound.pulsecheck import run_check
from memehound.discordbot import embed_alert

NOW = 1_790_000_000.0
DEAD_S = 15 * 60.0


class _Runner:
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


def _seed(tmp_path, now=NOW):
    """The nine-day signature: every artifact fresh."""
    _touch(tmp_path / "radar.json", now - 30)
    _touch(tmp_path / "trader_state.json", now - 60)
    rows = [{"t": now - 3600, "kind": "close", "mint": "M", "pnl_usd": 1.0}]
    (tmp_path / "ledger.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows))


def _health(tmp_path, now=NOW, *, http=None, sources=None,
            generated_age=30.0, omit_http=False):
    doc = {"version": 1, "generated_at": now - generated_age,
           "inbox": {"pending": 1, "max_items": 5000, "lost_total": 0,
                     "oldest_age_s": 5.0, "retrying": 0},
           "sources": sources if sources is not None else {}}
    if not omit_http:
        doc["http"] = http if http is not None else _http(now)
    (tmp_path / "discovery-health.json").write_text(json.dumps(doc))


def _http(now, *, ages=None, started_age=3 * 3600.0, rebuilds=0):
    ages = {"api.dexscreener.com": 20 * 60.0,
            "lite-api.jup.ag": 20 * 60.0,
            "mainnet.helius-rpc.com": 20 * 60.0} if ages is None else ages
    hosts = {h: (None if a is None else now - a) for h, a in ages.items()}
    known = [t for t in hosts.values() if t is not None]
    return {"started_at": now - started_age, "rebuilds": rebuilds,
            "last_rebuild_at": None, "inflight": 0,
            "last_success_at": max(known) if known else None,
            "hosts": hosts}


def _src(now, age):
    return {"failures": 0 if age is not None and age < 300 else 5,
            "last_attempt_at": now - 5.0, "last_failure_at": None,
            "last_success_at": None if age is None else now - age,
            "next_due_at": now + 55.0}


def _alerts(tmp_path):
    path = tmp_path / "discord-alerts.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text().splitlines() if line]


def _check(tmp_path, now=NOW, runner=None, **kw):
    kw.setdefault("trading_dead_enabled", True)
    kw.setdefault("trading_dead_s", DEAD_S)
    return run_check(str(tmp_path), now=now,
                     runner=runner or _Runner(active=True), **kw)


def test_all_hosts_silent_20m_with_fresh_radar_restarts(tmp_path):
    _seed(tmp_path)
    _health(tmp_path)
    runner = _Runner(active=True)

    result = _check(tmp_path, runner=runner)

    assert result["failures"] == ["trading-dead"]
    assert result["action"] == "restart"
    assert runner.restarts == [
        ("systemctl", "--user", "restart", "memehound.service")]
    rows = _alerts(tmp_path)
    assert len(rows) == 1
    assert rows[0]["status"] == "hard"
    assert rows[0]["failures"] == ["trading-dead"]
    assert "20.0m" in rows[0]["detail"]["trading-dead"]
    log = (tmp_path / "pulse.log").read_text()
    assert "HARD trading-dead" in log and "restarted" in log
    embed = embed_alert(rows[0])
    assert embed is not None and "TRADING DEAD" in embed["title"]


def test_one_dead_host_but_another_fresh_is_not_dead(tmp_path):
    _seed(tmp_path)
    _health(tmp_path, http=_http(NOW, ages={"api.dexscreener.com": 20 * 60,
                                            "lite-api.jup.ag": 60.0}))
    runner = _Runner(active=True)

    result = _check(tmp_path, runner=runner)

    assert result["failures"] == []
    assert result["action"] == "none"
    assert runner.restarts == []
    assert _alerts(tmp_path) == []


def test_young_daemon_with_no_success_yet_is_not_dead(tmp_path):
    _seed(tmp_path)
    _health(tmp_path, http=_http(NOW, ages={"api.dexscreener.com": None},
                                 started_age=5 * 60.0))

    result = _check(tmp_path)

    assert result["failures"] == []
    assert result["action"] == "none"


def test_missing_or_unreadable_file_carries_the_previous_verdict(tmp_path):
    _seed(tmp_path)
    _health(tmp_path)
    first = _check(tmp_path)
    assert first["action"] == "restart"

    # the file vanishes: the verdict stands (restart is capped: alarm only)
    os.unlink(tmp_path / "discovery-health.json")
    later = NOW + 5 * 60
    _seed(tmp_path, now=later)
    second = _check(tmp_path, now=later)
    assert second["failures"] == ["trading-dead"]
    assert second["action"] == "restart-capped"
    assert "carried" in _alerts(tmp_path)[-1]["detail"]["trading-dead"]

    # torn write: same rule
    (tmp_path / "discovery-health.json").write_text('{"version": 1, "gen')
    later = NOW + 10 * 60
    _seed(tmp_path, now=later)
    third = _check(tmp_path, now=later)
    assert third["failures"] == ["trading-dead"]
    assert "carried" in _alerts(tmp_path)[-1]["detail"]["trading-dead"]

    # only a valid, fresh snapshot with a recent success clears it
    later = NOW + 15 * 60
    _seed(tmp_path, now=later)
    _health(tmp_path, now=later,
            http=_http(later, ages={"api.dexscreener.com": 30.0}))
    fourth = _check(tmp_path, now=later)
    assert fourth["failures"] == []


def test_missing_file_with_no_previous_verdict_judges_nothing(tmp_path):
    _seed(tmp_path)
    result = _check(tmp_path)
    assert result["failures"] == []
    assert result["action"] == "none"

    (tmp_path / "discovery-health.json").write_text("garbage")
    result = _check(tmp_path, now=NOW + 300)
    assert result["failures"] == []


def test_healthy_verdict_is_carried_too_never_flipped_by_absence(tmp_path):
    _seed(tmp_path)
    _health(tmp_path, http=_http(NOW, ages={"api.dexscreener.com": 30.0}))
    assert _check(tmp_path)["failures"] == []
    os.unlink(tmp_path / "discovery-health.json")
    later = NOW + 300
    _seed(tmp_path, now=later)
    assert _check(tmp_path, now=later)["failures"] == []


def test_stale_or_future_health_file_carries_not_judges(tmp_path):
    _seed(tmp_path)
    # a file the daemon stopped rewriting 40m ago says nothing about now
    _health(tmp_path, http=_http(NOW, ages={"api.dexscreener.com": 30.0}),
            generated_age=40 * 60.0)
    assert _check(tmp_path)["failures"] == []
    # future-stamped: never fresh
    _health(tmp_path, http=_http(NOW, ages={"api.dexscreener.com": 30.0}),
            generated_age=-600.0)
    assert _check(tmp_path, now=NOW + 300)["failures"] == []


def test_older_daemon_without_http_block_falls_back_to_market_sources(
        tmp_path):
    _seed(tmp_path)
    # the live 2026-09-21 file: internal sources fresh, market sources dead
    sources = {"dex-lists": _src(NOW, 20 * 60), "gecko-lists": _src(NOW, 20 * 60),
               "event-drains": _src(NOW, 90), "full-reexamine": _src(NOW, 90),
               "gmgn-flow": _src(NOW, 90), "gmgn-market": _src(NOW, 44 * 60)}
    _health(tmp_path, sources=sources, omit_http=True)
    runner = _Runner(active=True)

    result = _check(tmp_path, runner=runner)

    assert result["failures"] == ["trading-dead"]
    assert result["action"] == "restart"
    assert "dex-lists" in _alerts(tmp_path)[0]["detail"]["trading-dead"]

    # one market source fresh: alive
    sources["gecko-lists"] = _src(NOW + 3600, 60)
    later = NOW + 3600
    _seed(tmp_path, now=later)
    _health(tmp_path, now=later, sources=sources, omit_http=True)
    assert _check(tmp_path, now=later)["failures"] == []


def test_knob_off_never_judges(tmp_path):
    _seed(tmp_path)
    _health(tmp_path)
    runner = _Runner(active=True)
    result = _check(tmp_path, runner=runner, trading_dead_enabled=False)
    assert result["failures"] == []
    assert runner.restarts == []


def test_hard_probe_only_when_the_loop_is_otherwise_fresh(tmp_path):
    """A stale radar already explains everything and already restarts:
    the trading-dead detail rides along, one restart, not two verdicts."""
    _seed(tmp_path)
    _touch(tmp_path / "radar.json", NOW - 11 * 60)
    _health(tmp_path)
    runner = _Runner(active=True)
    result = _check(tmp_path, runner=runner)
    assert "radar-stale" in result["failures"]
    assert len(runner.restarts) == 1


def test_defaults_wired_in_config():
    from memehound.config import DEFAULTS
    pc = DEFAULTS["pulsecheck"]
    assert pc["trading_dead_enabled"] is False
    assert pc["trading_dead_min"] == 15
    assert list(pc["trading_dead_sources"]) == ["dex-lists", "gecko-lists"]
    assert pc_mod.DEFAULT_TRADING_DEAD_S == 15 * 60
