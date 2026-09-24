"""Category 2 recheck residuals (record AD, 2026-09-24): the outside
reviewer's re-check of 314640c. Each test is the reviewer's own scenario
turned into pytest against the REAL shadow, ledger, attacher and pulse
probes, with only I/O stubbed.

1. C2-H2: a restart must keep every record younger than the retention
   floor. The reviewer wrote 4,000 records, restarted, wrote 1,000 more
   and lost 798 inherited records aged under 250 s (floor 20 min). The
   same shape at 200 KB segments (the continuous counterpart keeps all).
2. C2-H4: a failed delete of an over-cap generation at startup raised
   AttributeError out of __init__ (``_err`` not yet assigned) — the
   daemon's Category 2 runtime constructs the shadow without a guard.
3. The unified Category 2 health omitted the Fomo collector's
   authentication reading, so an auth-dead collector (exit 2 every 30 s
   since 46 h) and a feed with 0 connected sockets read as store=ok. The
   ``fomo`` block now carries ``fomo_auth`` and ``feed_connected_sockets``
   and the pulse raises ``fomo-dead`` (alert only: a restart cannot log
   in), by transition, carried while its input is unreadable.
"""
import errno
import json
import logging
import os
import subprocess
import time
import types

import pytest

from memehound import pulsecheck as pc_mod
from memehound.evidence_shadow import EvidenceShadow, MAX_SHADOW_ROTATIONS
from memehound.fomo_evidence import FomoEvidenceAttacher
from memehound.models import Token
from memehound.pulsecheck import health_options, run_health_checks

START = 1_790_080_000.0
NOW = 1_787_300_000.0


# ------------------------------------------------------------------ item 1
# restart retention: the inherited recent window is evidence, not a count


def _shadow_cfg(tmp_path, max_bytes=200_000, rotations=4, minutes=20):
    return types.SimpleNamespace(
        data_dir=str(tmp_path),
        category2=types.SimpleNamespace(
            evidence_shadow_max_bytes=max_bytes,
            evidence_shadow_rotations=rotations,
            evidence_shadow_min_minutes=minutes))


def _rows(tmp_path):
    out = {}
    for path in tmp_path.glob("evidence-shadow.jsonl*"):
        for line in path.read_text().splitlines():
            out[json.loads(line)["assembled_at"]] = path.name
    return out


def _restart_scenario(tmp_path, monkeypatch, *, restart, initial=100,
                      following=40, step=1.0):
    """The reviewer's C2-H2 shape: records through the real capture ->
    enqueue -> assemble path at a fixed spacing, a plain restart, more
    records. Returns (rows before, rows after, shadow, clock)."""
    cfg = _shadow_cfg(tmp_path)
    tok = Token("W")
    scanner = types.SimpleNamespace(tokens={"W": tok},
                                    observation_generation=lambda _: 0)
    clock = [START]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    shadow = EvidenceShadow(cfg, scanner)

    def append(index):
        clock[0] = START + step * index
        captured = shadow.capture_context(
            (("W", tok.score, tok.verdict, 1, (), 0),))
        assert len(captured) == 1
        shadow.enqueue(captured)
        assert shadow.assemble_pending(now=clock[0]) == 1

    for i in range(initial):
        append(i)
    before = _rows(tmp_path)
    if restart:
        clock[0] = START + step * initial
        shadow = EvidenceShadow(cfg, scanner)
    for i in range(initial, initial + following):
        append(i)
    return before, _rows(tmp_path), shadow, clock


def test_restart_keeps_every_record_younger_than_the_floor(tmp_path,
                                                            monkeypatch):
    before, after, shadow, clock = _restart_scenario(tmp_path, monkeypatch,
                                                     restart=True)
    lost = sorted(set(before) - set(after))
    ages = [clock[0] - stamp for stamp in lost]
    assert lost == [], (f"{len(lost)} inherited records lost after a "
                        f"restart, ages {min(ages):.0f}-{max(ages):.0f}s, "
                        f"floor {shadow.retention_min_s:.0f}s")
    assert len(after) == len(before) + 40
    assert shadow.artifact_errors == shadow.artifact_refused == 0
    assert shadow.ledger.rotations < MAX_SHADOW_ROTATIONS
    health = shadow.health_fragment(now=clock[0])
    du = sum(p.stat().st_size for p in tmp_path.glob("evidence-shadow.jsonl*"))
    assert health["artifact_bytes"] == du
    assert health["artifact_files"] == len(
        list(tmp_path.glob("evidence-shadow.jsonl*")))


def test_continuous_counterpart_keeps_everything_too(tmp_path, monkeypatch):
    before, after, shadow, _clock = _restart_scenario(tmp_path, monkeypatch,
                                                      restart=False)
    assert set(before) <= set(after)
    assert shadow.artifact_errors == shadow.artifact_refused == 0


def _write_generations(path, count, now, *, size=300, spacing_s=60.0):
    """A previous process's window: base + .1 .. .count-1, one record
    each, the first stamp of generation n spacing_s * n seconds old."""
    for n in range(count):
        with open(path + ("" if n == 0 else f".{n}"), "w") as fh:
            fh.write(json.dumps({"assembled_at": now - n * spacing_s,
                                 "gen": n}) + "\n" + "z" * size + "\n")


def test_inherited_generations_count_only_while_inside_the_floor(tmp_path):
    cfg = _shadow_cfg(tmp_path, max_bytes=400, rotations=12)
    scanner = types.SimpleNamespace(tokens={})
    now = time.time()
    path = EvidenceShadow(cfg, scanner)._artifact_path
    _write_generations(path, 25, now)          # 0 .. 24 minutes old
    sizes = {n: os.path.getsize(path + ("" if n == 0 else f".{n}"))
             for n in range(25)}

    shadow = EvidenceShadow(cfg, scanner)
    assert shadow.ledger.rotations == 24       # the count, as before
    # generation n holds records no newer than generation n-1's first
    # stamp ((n-1) minutes old): inside a 20-minute floor for n <= 21.
    # Each inherited generation is a whole slot (a segment), however
    # tightly it was packed: the previous process's reservation, exactly
    assert all(size < 400 for size in sizes.values())
    assert shadow._bytes_in_retention_window(now) == 22 * 400
    assert shadow._bytes_in_retention_window(now + 5 * 60) == 17 * 400
    assert shadow._bytes_in_retention_window(now + 21 * 60) == 0
    # and the reservation follows the inherited bytes, never the cap
    shadow._adjust_retention(now, incoming_bytes=0)
    assert 24 <= shadow.ledger.rotations < MAX_SHADOW_ROTATIONS


def test_inherited_window_never_raises_the_boot_rate(tmp_path):
    cfg = _shadow_cfg(tmp_path, max_bytes=400, rotations=12)
    scanner = types.SimpleNamespace(tokens={})
    now = time.time()
    path = EvidenceShadow(cfg, scanner)._artifact_path
    _write_generations(path, 10, now, spacing_s=1.0)
    shadow = EvidenceShadow(cfg, scanner)
    assert shadow.artifact_bytes_written == 0
    assert shadow.artifact_rate_bps(now + 120) is None
    assert not shadow.artifact_rate_recent_bps(now + 400)   # None or 0.0


# ------------------------------------------------------------------ item 2
# a failed over-cap delete at startup must be counted, never raised


def test_failed_cleanup_delete_is_counted_and_logged_never_raised(
        tmp_path, monkeypatch, caplog):
    cfg = _shadow_cfg(tmp_path, max_bytes=4_000_000, rotations=12)
    scanner = types.SimpleNamespace(tokens={})
    orphan = tmp_path / f"evidence-shadow.jsonl.{MAX_SHADOW_ROTATIONS + 1}"
    orphan.write_text(json.dumps({"assembled_at": 1}) + "\n")

    def refuse(path):
        raise PermissionError(errno.EACCES, "simulated EACCES", str(path))

    monkeypatch.setattr(os, "remove", refuse)
    with caplog.at_level(logging.WARNING):
        shadow = EvidenceShadow(cfg, scanner)   # must not raise
    assert orphan.exists()
    assert shadow.artifact_files_cleaned == 0
    assert shadow.artifact_errors == 1
    assert "PermissionError" in shadow.last_error
    health = shadow.health_fragment(now=time.time())
    assert health["artifact_errors"] == 1
    assert "PermissionError" in health["last_error"]   # not erased later
    assert health["artifact_files_beyond"] == 1
    assert any("PermissionError" in rec.getMessage()
               for rec in caplog.records if rec.levelno >= logging.WARNING)


def test_healthy_cleanup_control_still_removes_and_counts(tmp_path):
    cfg = _shadow_cfg(tmp_path, max_bytes=4_000_000, rotations=12)
    orphan = tmp_path / f"evidence-shadow.jsonl.{MAX_SHADOW_ROTATIONS + 1}"
    orphan.write_text(json.dumps({"assembled_at": 1}) + "\n")
    shadow = EvidenceShadow(cfg, types.SimpleNamespace(tokens={}))
    assert not orphan.exists()
    assert shadow.artifact_files_cleaned == 1
    assert shadow.artifact_errors == 0 and shadow.last_error == ""


# ------------------------------------------------------------------ item 3
# unified health carries the collector's auth reading and the socket count


def _attacher(tmp_path):
    cfg = types.SimpleNamespace(
        data_dir=str(tmp_path),
        category2=types.SimpleNamespace(fomo_freshness_s=300.0))
    return FomoEvidenceAttacher(cfg, types.SimpleNamespace(tokens={}))


def _collector_file(tmp_path, payload):
    path = tmp_path / "fomo-discovery-health.json"
    if payload is None:
        if path.exists():
            path.unlink()
    elif isinstance(payload, str):
        path.write_text(payload)
    else:
        path.write_text(json.dumps(payload))


def _snapshot_file(tmp_path, stats, now):
    (tmp_path / "fomo-latest.json").write_text(json.dumps({
        "schema": 1, "updated_at": now - 3, "status": "reconnecting",
        "observations": {}, "stats": stats}))


def test_health_carries_the_collectors_auth_error_and_zero_sockets(tmp_path):
    now = time.time()
    attacher = _attacher(tmp_path)
    _collector_file(tmp_path, {"schema": 1, "status": "auth-error",
                               "checked_at": now - 21.4})
    _snapshot_file(tmp_path, {"connected_sockets": 0, "socket_count": 2,
                              "silent_topics": 200, "active_topics": 0}, now)
    attacher.attach_cycle(now=now)
    fomo = attacher.health_fragment(now=now)
    assert fomo["fomo_auth"]["status"] == "auth-error"
    assert fomo["fomo_auth"]["collector_status"] == "auth-error"
    assert fomo["fomo_auth"]["age_s"] == pytest.approx(21.4, abs=0.01)
    assert fomo["fomo_auth"]["file"] == "ok"
    assert fomo["feed_connected_sockets"] == 0
    assert fomo["store"]["status"] in ("missing", "unavailable")


def test_health_auth_ok_and_sockets_when_the_collector_is_logged_in(tmp_path):
    now = time.time()
    attacher = _attacher(tmp_path)
    # the collector's success payload: its cycle result plus stamps
    _collector_file(tmp_path, {"schema": 1, "status": "degraded",
                               "errors": 1, "checked_at": now - 5,
                               "store": {"status": "ok"}})
    _snapshot_file(tmp_path, {"connected_sockets": 2, "socket_count": 2},
                   now)
    attacher.attach_cycle(now=now)
    fomo = attacher.health_fragment(now=now)
    assert fomo["fomo_auth"]["status"] == "ok"
    assert fomo["fomo_auth"]["collector_status"] == "degraded"
    assert fomo["feed_connected_sockets"] == 2


@pytest.mark.parametrize("payload, file_status", [
    (None, "missing"),
    ('{"status": "auth-error", "checked_at": 1', "unreadable"),   # torn
    ("[1, 2]", "unreadable"),
    ({"schema": 1, "status": "<script>x</script>", "checked_at": "soon"},
     "ok"),                                            # foreign content
])
def test_health_auth_is_unknown_without_a_readable_reading(tmp_path, payload,
                                                           file_status):
    now = time.time()
    attacher = _attacher(tmp_path)
    _collector_file(tmp_path, payload)
    attacher.attach_cycle(now=now)
    fomo = attacher.health_fragment(now=now)
    auth = fomo["fomo_auth"]
    assert auth["status"] == "unknown"
    assert auth["file"] == file_status
    assert auth["collector_status"] is None            # never relayed
    assert auth["checked_at"] is None and auth["age_s"] is None
    assert "script" not in json.dumps(fomo)
    assert fomo["feed_connected_sockets"] is None      # absent stays absent
    assert attacher.reader_errors == 0                 # not a reader fault


# ------------------------------------------------------------------ item 3
# the pulse's fomo-dead finding


class _Runner:
    """Answers every systemctl call with an empty, successful result."""

    def __call__(self, argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, "", "")


def _quiet(monkeypatch):
    monkeypatch.setattr(pc_mod, "_free_gb", lambda path: 500.0)
    monkeypatch.setattr(pc_mod, "_rss_gb", lambda pid: 0.1)


def _cat2_file(tmp_path, now, fomo, *, generated_age=5.0):
    doc = {"version": 1, "generated_at": now - generated_age,
           "flags": {"fomo_evidence": fomo is not None}}
    if fomo is not None:
        doc["fomo"] = fomo
    (tmp_path / "category2-health.json").write_text(json.dumps(doc))


def _fomo_block(*, auth="ok", sockets=2, auth_age=20.0):
    return {"store": {"status": "ok", "newest_row_age_s": 30.0},
            "fomo_auth": {"status": auth, "collector_status": auth,
                          "checked_at": NOW - auth_age, "age_s": auth_age,
                          "file": "ok"},
            "feed_connected_sockets": sockets,
            "feed": {"connected_sockets": sockets, "silent_topics": 0}}


def _run(tmp_path, state, now=NOW, **opts):
    return run_health_checks(str(tmp_path), now=now, runner=_Runner(),
                             state=state, opts=health_options(
                                 enabled=True, **opts))


def test_fomo_dead_when_the_collector_reports_auth_error(tmp_path,
                                                        monkeypatch):
    _quiet(monkeypatch)
    _cat2_file(tmp_path, NOW, _fomo_block(auth="auth-error", sockets=2))
    state = {}
    out = _run(tmp_path, state)
    msg = out["findings"]["fomo-dead"]
    assert "auth-error" in msg and "re-login" in msg
    assert out["new"] == ["fomo-dead"]
    assert out["rows"][0]["action"] == "alert-only"
    assert out["rows"][0]["failures"] == ["fomo-dead"]
    # holding, not re-said on the next tick
    out = _run(tmp_path, state, now=NOW + 60)
    assert "fomo-dead" in out["findings"] and out["rows"] == []


def test_fomo_dead_when_no_socket_is_connected_for_over_the_limit(
        tmp_path, monkeypatch):
    _quiet(monkeypatch)
    _cat2_file(tmp_path, NOW, _fomo_block(auth="ok", sockets=0))
    state = {}
    out = _run(tmp_path, state)
    assert "fomo-dead" not in out["findings"]      # a reconnect may land
    _cat2_file(tmp_path, NOW + 14 * 60, _fomo_block(auth="ok", sockets=0))
    out = _run(tmp_path, state, now=NOW + 14 * 60)
    assert "fomo-dead" not in out["findings"]
    _cat2_file(tmp_path, NOW + 16 * 60, _fomo_block(auth="ok", sockets=0))
    out = _run(tmp_path, state, now=NOW + 16 * 60)
    msg = out["findings"]["fomo-dead"]
    assert "0 connected sockets" in msg and "16" in msg and "limit 15m" in msg
    assert out["new"] == ["fomo-dead"]


def test_fomo_healthy_finds_nothing_and_clears_a_prior_finding(tmp_path,
                                                                monkeypatch):
    _quiet(monkeypatch)
    _cat2_file(tmp_path, NOW, _fomo_block(auth="auth-error", sockets=0))
    state = {}
    assert "fomo-dead" in _run(tmp_path, state)["findings"]
    _cat2_file(tmp_path, NOW + 60, _fomo_block(auth="ok", sockets=2))
    out = _run(tmp_path, state, now=NOW + 60)
    assert out["findings"] == {} and out["errors"] == {}
    assert out["cleared"] == ["fomo-dead"]
    assert out["rows"][0]["failures"] == ["health-clear"]
    # a socket that came back resets the zero-since clock
    _cat2_file(tmp_path, NOW + 120, _fomo_block(auth="ok", sockets=0))
    out = _run(tmp_path, state, now=NOW + 120)
    assert "fomo-dead" not in out["findings"]


def test_fomo_healthy_from_scratch_finds_nothing(tmp_path, monkeypatch):
    _quiet(monkeypatch)
    _cat2_file(tmp_path, NOW, _fomo_block(auth="ok", sockets=2))
    out = _run(tmp_path, {})
    assert out["findings"] == {} and out["errors"] == {}


@pytest.mark.parametrize("torn", [
    '{"generated_at": 1, "fomo": {"fomo_auth"',      # torn write
    "not json",
    "missing",                                        # file gone
    "no-fomo-block",                                  # flag dark / older
    "stale",                                          # 40 min old file
])
def test_fomo_dead_carries_while_the_input_is_unreadable(tmp_path,
                                                         monkeypatch, torn):
    _quiet(monkeypatch)
    _cat2_file(tmp_path, NOW, _fomo_block(auth="auth-error", sockets=0))
    state = {}
    first = _run(tmp_path, state)["findings"]["fomo-dead"]
    path = tmp_path / "category2-health.json"
    if torn == "missing":
        path.unlink()
    elif torn == "no-fomo-block":
        _cat2_file(tmp_path, NOW + 60, None)
    elif torn == "stale":
        _cat2_file(tmp_path, NOW + 60, _fomo_block(auth="ok", sockets=2),
                   generated_age=40 * 60)
    else:
        path.write_text(torn)
    out = _run(tmp_path, state, now=NOW + 60)
    assert out["findings"]["fomo-dead"] == first    # carried, same words
    assert out["cleared"] == [] and out["rows"] == []
    assert out["errors"] == {}


def test_fomo_probe_is_silent_without_category2_health(tmp_path, monkeypatch):
    """No file and nothing active: category 2 is not armed here."""
    _quiet(monkeypatch)
    out = _run(tmp_path, {})
    assert out["findings"] == {} and out["errors"] == {}
