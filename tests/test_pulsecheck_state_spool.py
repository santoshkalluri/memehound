"""Re-attack V (2026-09-22), B2.5: run_check ignored _save_state's False.
With pulse-state.json unsavable every tick loaded the OLD state: every
pending feed gap was "new" again (one soft row per tick re-announcing
all of them), the was-pending memory never persisted so the ended row
was never said, and nothing in the log named the failure. Now the state
is spooled to RESTART_STAMP_DIR (tmpfs) like the restart stamp, loaded
back when it is newer than the file, the log names the failure every
tick, and one soft row (pulse-state-unsavable) reaches the human once,
with one clear row when the file saves again."""
import json
import os
import subprocess
import time

from memehound import pulsecheck as P

OPTS = P.health_options(enabled=True)
BASE = time.time() - 60


def runner(argv, **k):
    return subprocess.CompletedProcess(argv, 0, "active\n", "")


def gap(i, state="recovery-pending", reason=""):
    return {"id": f"wallet-ws:wallet feed:{int(BASE * 1000)}:{i}",
            "feed": "wallet-ws", "shard": "wallet feed", "started_at": BASE,
            "reconnected_at": BASE + 5,
            "boundary": {"disconnected_mono": 1.0, "generation": 1,
                         "wallets": 3},
            "state": state, "recovered_rows": 0,
            "oldest_recovered_at": None, "reason": reason}


def _world(tmp_path, monkeypatch):
    run = str(tmp_path / "run")
    os.makedirs(run)
    monkeypatch.setattr(P, "RESTART_STAMP_DIR", run)
    d = str(tmp_path / "data")
    os.makedirs(d)
    for name in ("radar.json", "trader_state.json"):
        with open(os.path.join(d, name), "w") as fh:
            fh.write("{}")
    with open(os.path.join(d, P.LEDGER_FILE), "w") as fh:
        fh.write(json.dumps({"kind": "close", "t": time.time()}) + "\n")
    return d


def _gaps(d, rows):
    with open(os.path.join(d, P.GAPS_FILE), "w") as fh:
        fh.write(json.dumps({"v": 1, "irrecoverable_total": 0,
                             "gaps": rows}))


def _alerts(d):
    path = os.path.join(d, P.ALERTS_FILE)
    if not os.path.exists(path):
        return []
    return [json.loads(l) for l in open(path) if l.strip()]


def _log(d):
    path = os.path.join(d, P.LOG_FILE)
    return open(path).read() if os.path.exists(path) else ""


def _tick(d, k):
    now = time.time() + k * 300
    for name in ("radar.json", "trader_state.json"):
        os.utime(os.path.join(d, name), (now, now))
    return P.run_check(d, now=now, runner=runner, health=OPTS)


def test_unsavable_state_is_spooled_said_once_and_recovers(tmp_path,
                                                            monkeypatch):
    d = _world(tmp_path, monkeypatch)
    state_path = os.path.join(d, P.STATE_FILE)
    os.makedirs(state_path)                        # os.replace onto a dir fails
    _gaps(d, [gap(i) for i in range(3)])
    results = [_tick(d, k) for k in range(4)]
    assert all(r["state_saved"] is False for r in results)
    health = [a for a in _alerts(d) if a.get("health")]
    assert len(health) == 1, [a["failures"] for a in health]
    assert sum(1 for k in health[0]["failures"]
               if k.startswith("feed-gap:")) == 3
    said = [a for a in _alerts(d)
            if a.get("failures") == ["pulse-state-unsavable"]]
    assert len(said) == 1 and said[0]["status"] == "soft"
    assert P.STATE_FILE in said[0]["detail"]["pulse-state-unsavable"]
    assert _log(d).count("pulse-state-unsavable") == 4
    spool = P._state_spool_path(d)
    assert os.path.exists(spool)
    # the gaps end: the ended row IS said (the was-pending memory survived)
    _gaps(d, [gap(i, state="partial", reason="catchup-timeout")
              for i in range(3)])
    r = _tick(d, 5)
    ended = [k for k in r["health"]["findings"]
             if k.startswith("feed-gap-ended:")]
    assert len(ended) == 3
    assert len([a for a in _alerts(d) if a.get("health")]) == 2
    # the disk is back: the file saves, the spool goes, one clear row
    os.rmdir(state_path)
    r = _tick(d, 6)
    assert r["state_saved"] is True
    assert not os.path.exists(spool)
    saved = json.load(open(state_path))
    assert P.STATE_UNSAVABLE_KEY not in saved
    assert saved["health"]["baseline"]["feed_gap_ended"]
    cleared = [a for a in _alerts(d)
               if a.get("failures") == ["pulse-state-unsavable"]]
    assert len(cleared) == 2 and cleared[1]["status"] == "clear"
    assert "saved again" in _log(d)
    from memehound.discordbot import embed_alert
    assert embed_alert(cleared[0])["title"] == "PULSE — STATE FILE UNSAVABLE"
    assert embed_alert(cleared[1])["title"] == "PULSE — STATE FILE SAVED AGAIN"
    # quiet afterwards: nothing new to say
    before = len(_alerts(d))
    r = _tick(d, 7)
    assert r["state_saved"] is True
    assert len(_alerts(d)) == before


def test_spool_is_used_only_when_newer_than_the_file(tmp_path,
                                                     monkeypatch):
    """A stale spool (the file saved after it) must not win: the file
    is the truth once it saves. A spool for another data dir is ignored."""
    d = _world(tmp_path, monkeypatch)
    state_path = os.path.join(d, P.STATE_FILE)
    _gaps(d, [gap(1)])
    _tick(d, 0)
    assert os.path.exists(state_path)
    old = time.time() - 3600
    P._write_state_spool(d, {"health": {"baseline": {}, "active": {}},
                             "planted": True}, saved_at=old)
    state = P._load_state_with_spool(d, state_path)
    assert "planted" not in state
    P._write_state_spool(d, {"planted": True}, saved_at=time.time() + 5)
    state = P._load_state_with_spool(d, state_path)
    assert state.get("planted") is True
    # foreign spool: written for a different data dir
    P._write_state_spool(d, {"planted": "foreign"},
                         saved_at=time.time() + 10)
    with open(P._state_spool_path(d), encoding="utf-8") as fh:
        doc = json.load(fh)
    doc["data_dir"] = "/elsewhere"
    with open(P._state_spool_path(d), "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    state = P._load_state_with_spool(d, state_path)
    assert "planted" not in state


def test_hard_path_settles_the_state_the_same_way(tmp_path, monkeypatch):
    """The early return on a HARD failure saves the state too; it must
    spool and say so as well (the D-1 incident shape is a full disk)."""
    d = _world(tmp_path, monkeypatch)
    os.makedirs(os.path.join(d, P.STATE_FILE))
    os.unlink(os.path.join(d, "radar.json"))       # radar-stale: HARD
    r = P.run_check(d, now=time.time(), runner=runner, health=OPTS)
    assert "radar-stale" in r["failures"]
    assert r["state_saved"] is False
    assert os.path.exists(P._state_spool_path(d))
    said = [a for a in _alerts(d)
            if a.get("failures") == ["pulse-state-unsavable"]]
    assert len(said) == 1
    r = P.run_check(d, now=time.time() + 300, runner=runner, health=OPTS)
    assert r["state_saved"] is False
    said = [a for a in _alerts(d)
            if a.get("failures") == ["pulse-state-unsavable"]]
    assert len(said) == 1                          # once, not every tick
