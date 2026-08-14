"""THE EXPERIMENT STANDARD (memehound/experiments.py) — registry
round-trip, instrument health, verdict enforcement, and the wiring into
selfaudit and the morning brief.

Times are pinned relative to 2026-08-10 12:00 local: every registered
verdict date (ag/dev 08-11, x-first 08-17, whale 08-18, cohort 09-09) is
in that moment's future, so the healthy fixture is healthy in any decade
and any timezone."""
import json
import os
import time

import pytest

from memehound import brief, config, experiments, selfaudit

NOW = time.mktime(time.strptime("2026-08-10 12:00", "%Y-%m-%d %H:%M"))
LATER = time.mktime(time.strptime("2026-08-14 12:00", "%Y-%m-%d %H:%M"))


def _cfg(tmp_path):
    cfg = config.load(str(tmp_path / "no-such-config.yaml"))
    cfg.as_dict()["data_dir"] = str(tmp_path)
    return cfg


def _jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def healthy_data_dir(tmp_path, now=NOW):
    """Every registered active instrument, alive as of `now`."""
    d = tmp_path
    _jsonl(d / "ledger.jsonl", [
        {"t": now - 1800, "kind": "whale_qualify", "mint": "M1",
         "whale_arm": "w", "key": "a"},
        {"t": now - 1700, "kind": "close", "mint": "M2",
         "cohort": "plan", "pnl_usd": 1.0},
    ])
    (d / "whale-ab-started.json").write_text(json.dumps(
        {"experiment": "whale-ab", "started_at": now - 5 * 86400,
         "verdict_date": "2026-08-18"}))
    _jsonl(d / "x-first-log.jsonl", [
        {"event": "nominate", "mint": "M3", "handle": "kol",
         "t": now - 3600, "day": "2026-08-10", "spent": 1}])
    (d / "x-first-spent.json").write_text(
        json.dumps({"day": "2026-08-10", "spent": 1}))
    (d / "x-first-started.json").write_text(json.dumps(
        {"experiment": "x-first", "rebuild": 2, "started_at": now - 3600,
         "verdict_days": 3, "verdict_date": "2026-08-17"}))
    (d / "plan-deploy-marker.json").write_text(json.dumps(
        {"deployed_at": now - 86400, "incumbents": ["W1"]}))
    (d / "ag-stamps-started.json").write_text(json.dumps(
        {"experiment": "ag-stamps", "started_at": now - 6 * 86400}))
    (d / "dev-stamps-started.json").write_text(json.dumps(
        {"experiment": "dev-stamps", "started_at": now - 6 * 86400}))
    (d / "trader_state.json").write_text(json.dumps({
        "positions": {"M4": {"opened": now - 7200,
                             "evidence": {"ag": {"calls": 2}}}},
        "closed": [{"opened": now - 3600, "evidence": {"dev": {"sold": 1}}}],
    }))
    _jsonl(d / "second-chance-scoreboard.jsonl", [
        {"d": "2026-08-10", "t": now - 9 * 3600, "n": 5,
         "harsh_sum": -1.0}])
    (d / "second-chance-scorer-state.json").write_text(
        json.dumps({"watermark": now - 86400, "scored": {}}))
    (d / "dune-pulls").mkdir()
    (d / "dune-pulls" / "pull.json").write_text("{}")
    (d / "dune-wallets.txt").write_text("W1\n")
    (d / "shadow-scored.jsonl").write_text(
        json.dumps({"t0": now - 600, "kind": "radar"}) + "\n")
    return str(d)


# ------------------------------------------------------- registry state

def test_registry_state_roundtrip(tmp_path):
    data = str(tmp_path)
    assert experiments.load_state(data) == {"verdicts": {}}
    entry = experiments.record_verdict(
        data, "ag-stamps", "no reproducible fresh-call edge", by="owner",
        note="ruled at the 08-15 sitting", now=LATER)
    assert entry["date"] == "2026-08-14"
    # the persisted file parses and round-trips exactly
    blob = json.loads((tmp_path / "experiments-registry.json").read_text())
    assert blob == experiments.load_state(data)
    assert blob["verdicts"]["ag-stamps"]["verdict"] == \
        "no reproducible fresh-call edge"
    assert blob["verdicts"]["ag-stamps"]["ruled_by"] == "owner"
    # recorded_verdicts reads the persisted ledger ONLY — the code
    # graveyard documents, the ledger is the act that clears alarms
    ruled = experiments.recorded_verdicts(data)
    assert "ag-stamps" in ruled and "relook-ab" not in ruled
    # graveyard names are recordable (relook-ab's real graduation ruling
    # lands in the production ledger this way)
    experiments.record_verdict(data, "relook-ab", "GRADUATED", now=LATER)
    assert "relook-ab" in experiments.recorded_verdicts(data)


def test_record_verdict_refuses_typos_and_empty_rulings(tmp_path):
    with pytest.raises(ValueError):
        experiments.record_verdict(str(tmp_path), "whale-abz", "whatever")
    with pytest.raises(ValueError):
        experiments.record_verdict(str(tmp_path), "whale-ab", "   ")
    assert not (tmp_path / "experiments-registry.json").exists()


def test_registry_covers_the_mandated_set():
    active = {e["name"] for e in experiments.ACTIVE}
    assert {"whale-ab", "x-first", "grader-cohort", "second-chance",
            "dune-transfer", "mooner-capture", "ag-stamps",
            "dev-stamps"} == active
    grave = {e["name"] for e in experiments.GRAVEYARD}
    assert {"ghost-stage-ladder", "ghost-moonshot-ladder",
            "ghost-diamond-vault", "wallet-day-grader", "mooner-composite",
            "x-first-v1", "relook-ab"} == grave
    for e in experiments.ACTIVE:
        assert e["hypothesis"] and e["instrument"] and e["probes"]
        assert e["criteria"]["metric"] and e["criteria"]["bar"]
    for e in experiments.GRAVEYARD:
        assert e["verdict"] and e["buried"] and e["ruled_by"]


# ---------------------------------------------------- instrument health

def test_health_all_green_on_live_shaped_data(tmp_path):
    data = healthy_data_dir(tmp_path)
    report = experiments.health(data, NOW)
    assert report["faults"] == []
    by_name = {e["name"]: e for e in report["active"]}
    assert by_name["whale-ab"]["status"] == "running"
    assert by_name["whale-ab"]["age_h"] == 0.5
    # informal quiet cadence never reads as running silence
    assert by_name["dune-transfer"]["faults"] == []


def test_health_catches_a_dead_instrument(tmp_path):
    data = healthy_data_dir(tmp_path)
    # x-first's log stops landing rows: the experiment LOOKS armed (clock
    # and spent file still on disk) but records nothing — x-first v1's
    # exact failure mode, simulated
    _jsonl(tmp_path / "x-first-log.jsonl", [
        {"event": "nominate", "mint": "M3", "handle": "kol",
         "t": NOW - 30 * 3600, "day": "2026-08-09", "spent": 1}])
    faults = experiments.health(data, NOW)["faults"]
    assert any(f.startswith("x-first:") and "recorded nothing" in f
               for f in faults)
    # a missing state file is its own fault, even when rows are fresh
    os.remove(tmp_path / "second-chance-scorer-state.json")
    faults = experiments.health(data, NOW)["faults"]
    assert any(f.startswith("second-chance:") and "missing" in f
               for f in faults)


def test_health_catches_an_unparsable_state_file(tmp_path):
    data = healthy_data_dir(tmp_path)
    (tmp_path / "x-first-spent.json").write_text("{truncated")
    faults = experiments.health(data, NOW)["faults"]
    assert any(f.startswith("x-first:") and "does not parse" in f
               for f in faults)


def test_quiet_ok_explains_instead_of_alarming(tmp_path):
    data = healthy_data_dir(tmp_path)
    # a week-old dune pull is the declared cadence, not a fault
    old = NOW - 6 * 86400
    os.utime(tmp_path / "dune-pulls" / "pull.json", (old, old))
    os.utime(tmp_path / "dune-pulls", (old, old))
    os.utime(tmp_path / "dune-wallets.txt", (old, old))
    report = experiments.health(data, NOW)
    entry = next(e for e in report["active"] if e["name"] == "dune-transfer")
    assert entry["faults"] == []
    assert entry["status"] == "quiet (expected)"
    assert "weekly" in entry["quiet_ok"]


# --------------------------------------------------- verdict enforcement

def test_overdue_verdict_alarms_until_a_ruling_is_recorded(tmp_path):
    data = healthy_data_dir(tmp_path)
    faults = experiments.health(data, LATER)["faults"]
    assert any(f.startswith("ag-stamps:") and
               "verdict was due 2026-08-11" in f for f in faults)
    assert any(f.startswith("dev-stamps:") for f in faults)
    # the ruling — and ONLY the ruling — clears it
    experiments.record_verdict(data, "ag-stamps", "ruled", now=LATER)
    report = experiments.health(data, LATER)
    assert not any(f.startswith("ag-stamps:") for f in report["faults"])
    entry = next(e for e in report["active"] if e["name"] == "ag-stamps")
    assert entry["status"] == "verdicted"
    assert entry["ruling"]["verdict"] == "ruled"
    # dev-stamps is still unruled and still alarming
    assert any(f.startswith("dev-stamps:") for f in report["faults"])


def test_selfaudit_registry_check_alarms_and_clears(tmp_path):
    chk = selfaudit.check_experiment_registry(str(tmp_path), LATER)
    assert chk.ok and chk.alarm            # empty dir: everything faulted
    assert chk.name == "experiment_registry"
    assert any("verdict was due" in e for e in chk.evidence)
    data = healthy_data_dir(tmp_path)
    chk = selfaudit.check_experiment_registry(data, NOW)
    assert chk.ok and not chk.alarm
    assert "all 8 registered experiments are healthy" in chk.result
    assert chk.detail["graveyard"][0] == "x-first-v1"


def test_old_integrity_check_stops_crying_over_ruled_clocks(tmp_path):
    # relook-ab GRADUATED 2026-08-12: its leftover clock file used to alarm
    # "verdict overdue" forever; recording the ruling ends the experiment
    (tmp_path / "relook-ab-started.json").write_text(json.dumps(
        {"experiment": "relook-ab", "started_at": NOW - 10 * 86400,
         "verdict_days": 7}))
    experiments.record_verdict(
        str(tmp_path), "relook-ab",
        "GRADUATED — -40 is the lane's stop", by="owner", now=LATER)
    chk = selfaudit.check_experiment_integrity(str(tmp_path), [], {}, LATER)
    assert not any(e.startswith("relook-ab") for e in chk.evidence)
    entry = next(e for e in chk.detail["experiments"]
                 if e["experiment"] == "relook-ab")
    assert entry["state"] == "verdicted"
    # an UNRULED clock past its verdict still alarms exactly as before
    (tmp_path / "ag-stamps-started.json").write_text(json.dumps(
        {"experiment": "ag-stamps", "started_at": NOW - 10 * 86400,
         "verdict_days": 7}))
    chk = selfaudit.check_experiment_integrity(str(tmp_path), [], {}, LATER)
    assert any(e.startswith("ag-stamps") and "verdict was due" in e
               for e in chk.evidence)


# --------------------------------------------------------- morning brief

def test_brief_block_renders_from_registry(tmp_path):
    cfg = _cfg(tmp_path)
    healthy_data_dir(tmp_path)
    lines = brief.experiments_block(cfg, NOW)
    assert lines[0].startswith("**Experiments** (registry")
    text = "\n".join(lines)
    assert "whale-ab: verdict 2026-08-18" in text
    assert "x-first: verdict 2026-08-17" in text
    assert ("grader-cohort: checkpoint 2026-08-26, verdict 2026-09-09"
            in text)
    assert "mooner-capture: scoreboard" in text
    assert "dune-transfer: informal" in text
    assert "graveyard: 7 ruled" in text
    # overdue reads as overdue, a recorded ruling reads as the ruling
    later_text = "\n".join(brief.experiments_block(cfg, LATER))
    assert "ag-stamps: verdict OVERDUE since 2026-08-11" in later_text
    experiments.record_verdict(str(tmp_path), "ag-stamps", "ruled",
                               now=LATER)
    ruled_text = "\n".join(brief.experiments_block(cfg, LATER))
    assert "ag-stamps: VERDICTED 2026-08-14 — ruled" in ruled_text


def test_brief_block_degrades_to_legacy_line(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("registry bug")

    monkeypatch.setattr(experiments, "brief_lines", boom)
    lines = brief.experiments_block(cfg, NOW)
    assert lines == [brief.experiments_line(cfg, NOW)]
    assert lines[0].startswith("**Experiments**")


def test_render_brief_carries_the_registry_block(tmp_path):
    cfg = _cfg(tmp_path)
    healthy_data_dir(tmp_path)
    text = brief.render_brief(cfg, today="2026-08-10")
    assert "**Experiments** (registry" in text
    assert "graveyard: 7 ruled" in text
