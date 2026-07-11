"""Jito tip-floor poller: payload normalization, the jsonl journal with a
visible rotation bound, and the diagnostics surface."""
import json
import os
from types import SimpleNamespace

from memehound.jito import JitoTipFloor, normalize_tip_floor


PAYLOAD = [{"time": "2026-07-11T00:00:00Z",
            "landed_tips_25th_percentile": 1e-06,
            "landed_tips_50th_percentile": 5e-06,
            "landed_tips_75th_percentile": 1e-05,
            "landed_tips_95th_percentile": 0.0005,
            "landed_tips_99th_percentile": 0.002,
            "ema_landed_tips_50th_percentile": 6e-06}]


def test_normalize_maps_percentiles_in_sol():
    tips = normalize_tip_floor(PAYLOAD)
    assert tips == {"p25": 1e-06, "p50": 5e-06, "p75": 1e-05,
                    "p95": 0.0005, "p99": 0.002, "ema_p50": 6e-06}


def test_normalize_rejects_garbage():
    assert normalize_tip_floor(None) is None
    assert normalize_tip_floor([]) is None
    assert normalize_tip_floor([{"unrelated": 1}]) is None
    assert normalize_tip_floor("nope") is None


def test_record_appends_journal_rows_and_keeps_latest(tmp_path):
    j = JitoTipFloor(str(tmp_path), lambda *_: None)
    j._record(normalize_tip_floor(PAYLOAD), now=100.0)
    j._record({"p50": 7e-06}, now=400.0)
    rows = [json.loads(ln) for ln in open(j.path)]
    assert len(rows) == 2
    assert rows[0]["t"] == 100.0 and rows[0]["p50"] == 5e-06
    assert j.latest == {"p50": 7e-06} and j.latest_at == 400.0


def test_journal_rotates_at_the_size_cap(tmp_path, monkeypatch):
    said = []
    j = JitoTipFloor(str(tmp_path), said.append, file_max_mb=1)
    j._record({"p50": 1e-06})
    monkeypatch.setattr("memehound.jito.os.path.getsize",
                        lambda _p: 2 * 2 ** 20)
    j._record({"p50": 2e-06})
    assert os.path.exists(j.path + ".old")
    assert any("rotated" in s for s in said)
    rows = [json.loads(ln) for ln in open(j.path)]
    assert len(rows) == 1 and rows[0]["p50"] == 2e-06


def test_diagnostics_row_shows_latest_percentiles(cfg):
    from memehound.diagnostics import passive_snapshot
    os.makedirs(cfg.data_dir, exist_ok=True)
    jito = JitoTipFloor(cfg.data_dir, lambda *_: None)
    jito._record(normalize_tip_floor(PAYLOAD))
    app = SimpleNamespace(jitotips=jito, tracker=None, bus=None, audit=None)
    snap = passive_snapshot(cfg, app, {"t": 0})
    row = next(r for r in snap.rows if r.name == "jito tips")
    assert row.status == "OK"
    assert "p50 5,000 lamports" in row.detail


def test_diagnostics_row_warns_when_stale(cfg):
    import time
    from memehound.diagnostics import passive_snapshot
    os.makedirs(cfg.data_dir, exist_ok=True)
    jito = JitoTipFloor(cfg.data_dir, lambda *_: None, poll_s=300)
    jito._record(normalize_tip_floor(PAYLOAD), now=time.time() - 3600)
    app = SimpleNamespace(jitotips=jito, tracker=None, bus=None, audit=None)
    snap = passive_snapshot(cfg, app, {"t": 0})
    row = next(r for r in snap.rows if r.name == "jito tips")
    assert row.status == "WARN"
