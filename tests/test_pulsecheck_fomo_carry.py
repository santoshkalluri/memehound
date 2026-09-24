"""Record AE (2026-09-24): fomo-dead must carry on half evidence.

category2-health.json can be fresh, with a fomo block, and still say
nothing about the Fomo units: the collector's reading is ``unknown``
(its health file missing or torn) and ``feed_connected_sockets`` is
null (feed snapshot missing). Before this record `check_fomo` treated
that as "no reason to alarm": it popped the zero-since timer and
returned {}, so an active fomo-dead finding CLEARED with nothing
observed, and a socket outage's age restarted from zero.

Owner's rule: the alarm stays until fresh evidence confirms recovery.
Fresh evidence is a collector reading of ok / auth-error AND a numeric
socket count. Anything less carries the prior finding and leaves the
zero-since timer alone; the timer only pops when a socket is actually
seen (count >= 1).

Every test drives the real run_health_checks against tmp_path with a
fake runner (no real systemctl) and no network."""
import json
import subprocess
import time

from memehound import pulsecheck as pc_mod
from memehound.pulsecheck import (FOMO_ZERO_SINCE_KEY, health_options,
                                  run_health_checks)

NOW = time.time()
MIN = 60.0


class _Runner:
    def __call__(self, argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "", "")


def _quiet(monkeypatch):
    monkeypatch.setattr(pc_mod, "_free_gb", lambda path: 500.0)
    monkeypatch.setattr(pc_mod, "_rss_gb", lambda pid: 0.1)


def _block(*, auth="ok", sockets=2):
    """auth=None drops fomo_auth entirely (an older writer); sockets=None
    is what the daemon writes when the feed snapshot is missing."""
    block = {"store": {"status": "ok", "newest_row_age_s": 30.0},
             "feed_connected_sockets": sockets}
    if auth is not None:
        block["fomo_auth"] = {"status": auth, "collector_status": auth,
                              "checked_at": NOW, "age_s": 5.0,
                              "file": "ok" if auth != "unknown"
                              else "missing"}
    return block


def _tick(tmp_path, state, now, block):
    doc = {"version": 1, "generated_at": now - 5.0,
           "flags": {"fomo_evidence": True}, "fomo": block}
    (tmp_path / "category2-health.json").write_text(json.dumps(doc))
    return run_health_checks(str(tmp_path), now=now, runner=_Runner(),
                             state=state, opts=health_options(enabled=True))


def _zero_since(state):
    return state["health"]["baseline"].get(FOMO_ZERO_SINCE_KEY)


def test_auth_error_finding_carries_until_a_full_reading_clears_it(
        tmp_path, monkeypatch):
    _quiet(monkeypatch)
    state = {}
    # (1) a real auth-error: the finding appears
    out = _tick(tmp_path, state, NOW, _block(auth="auth-error", sockets=2))
    first = out["findings"]["fomo-dead"]
    assert out["new"] == ["fomo-dead"]
    # (2) fresh file, fomo block present, but no fomo_auth and a null
    # socket count: nothing observed -> carried, same wording, no clear
    out = _tick(tmp_path, state, NOW + 1 * MIN, _block(auth=None,
                                                       sockets=None))
    assert out["findings"].get("fomo-dead") == first
    assert out["cleared"] == [] and out["rows"] == []
    # (3) the collector reading is "unknown" (its health file missing):
    # still not evidence of a login -> carried
    out = _tick(tmp_path, state, NOW + 2 * MIN, _block(auth="unknown",
                                                       sockets=None))
    assert out["findings"].get("fomo-dead") == first
    assert out["cleared"] == []
    # (3b) unknown login with sockets visible is still half a reading
    out = _tick(tmp_path, state, NOW + 3 * MIN, _block(auth="unknown",
                                                       sockets=2))
    assert out["findings"].get("fomo-dead") == first
    assert out["cleared"] == []
    # (4) login ok but no socket count: half a reading -> carried
    out = _tick(tmp_path, state, NOW + 4 * MIN, _block(auth="ok",
                                                       sockets=None))
    assert out["findings"].get("fomo-dead") == first
    assert out["cleared"] == []
    # (5) login ok AND a socket seen: the only thing that clears
    out = _tick(tmp_path, state, NOW + 5 * MIN, _block(auth="ok",
                                                       sockets=1))
    assert out["findings"] == {} and out["errors"] == {}
    assert out["cleared"] == ["fomo-dead"]
    assert out["rows"][0]["failures"] == ["health-clear"]
    assert _zero_since(state) is None


def test_socket_outage_age_survives_a_tick_with_no_socket_count(
        tmp_path, monkeypatch):
    _quiet(monkeypatch)
    state = {}
    # (6) sockets 0 for 16 minutes: the finding appears with its age
    _tick(tmp_path, state, NOW, _block(auth="ok", sockets=0))
    started = _zero_since(state)
    assert started is not None
    out = _tick(tmp_path, state, NOW + 16 * MIN, _block(auth="ok",
                                                        sockets=0))
    first = out["findings"]["fomo-dead"]
    assert "0 connected sockets" in first and out["new"] == ["fomo-dead"]
    assert _zero_since(state) == started
    # (7) one tick with no socket count: carried, timer untouched
    out = _tick(tmp_path, state, NOW + 17 * MIN, _block(auth="ok",
                                                        sockets=None))
    assert out["findings"].get("fomo-dead") == first
    assert out["cleared"] == []
    assert _zero_since(state) == started
    # sockets 0 comes back: the age continues from the original start,
    # so it is still a finding (18 min, not 1 min)
    out = _tick(tmp_path, state, NOW + 18 * MIN, _block(auth="ok",
                                                        sockets=0))
    assert "fomo-dead" in out["findings"]
    assert "18" in out["findings"]["fomo-dead"]
    assert out["cleared"] == []
    assert _zero_since(state) == started


def test_half_evidence_with_no_prior_finding_stays_quiet(tmp_path,
                                                          monkeypatch):
    """Missing evidence never clears, but it never alarms on its own
    either: no finding active, half a reading -> nothing to say."""
    _quiet(monkeypatch)
    state = {}
    out = _tick(tmp_path, state, NOW, _block(auth="unknown", sockets=None))
    assert out["findings"] == {} and out["errors"] == {}
    assert out["rows"] == []
    assert _zero_since(state) is None


def test_a_fresh_auth_error_speaks_even_without_a_socket_count(
        tmp_path, monkeypatch):
    """Positive evidence is never swallowed by the carry rule."""
    _quiet(monkeypatch)
    state = {}
    out = _tick(tmp_path, state, NOW, _block(auth="auth-error",
                                             sockets=None))
    assert "auth-error" in out["findings"]["fomo-dead"]
    assert out["new"] == ["fomo-dead"]
