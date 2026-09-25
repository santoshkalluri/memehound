"""THE EXPERIMENT STANDARD (memehound/experiments.py) — registry
round-trip, instrument health, verdict enforcement, and the wiring into
selfaudit and the morning brief.

Times are pinned relative to 2026-08-10 12:00 local: every registered
verdict date (ag/dev 08-11) is in that moment's future, so the healthy
fixture is healthy in any decade and any timezone. whale-ab, x-first and
grader-cohort were switched OFF on 2026-09-25 (Category 3 part 0) — their
files in the fixture are dead weight the registry must ignore."""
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
    assert {"second-chance", "dune-transfer", "mooner-capture",
            "ag-stamps", "dev-stamps"} == active
    grave = {e["name"] for e in experiments.GRAVEYARD}
    assert {"ghost-stage-ladder", "ghost-moonshot-ladder",
            "ghost-diamond-vault", "wallet-day-grader", "mooner-composite",
            "x-first-v1", "relook-ab",
            "whale-ab", "x-first", "grader-cohort"} == grave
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
    assert by_name["second-chance"]["status"] == "running"
    assert by_name["second-chance"]["age_h"] == 9.0
    assert "whale-ab" not in by_name and "x-first" not in by_name
    # informal quiet cadence never reads as running silence
    assert by_name["dune-transfer"]["faults"] == []


def test_health_catches_a_dead_instrument(tmp_path):
    data = healthy_data_dir(tmp_path)
    # the scoreboard stops landing rows: the tripwire LOOKS armed (state
    # file still on disk) but records nothing — x-first v1's exact
    # failure mode, simulated on a live experiment
    _jsonl(tmp_path / "second-chance-scoreboard.jsonl", [
        {"d": "2026-08-09", "t": NOW - 30 * 3600, "n": 5,
         "harsh_sum": -1.0}])
    faults = experiments.health(data, NOW)["faults"]
    assert any(f.startswith("second-chance:") and "recorded nothing" in f
               for f in faults)
    # a missing state file is its own fault, even when rows are fresh
    os.remove(tmp_path / "second-chance-scorer-state.json")
    faults = experiments.health(data, NOW)["faults"]
    assert any(f.startswith("second-chance:") and "missing" in f
               for f in faults)


def test_health_catches_an_unparsable_state_file(tmp_path):
    data = healthy_data_dir(tmp_path)
    (tmp_path / "second-chance-scorer-state.json").write_text("{truncated")
    faults = experiments.health(data, NOW)["faults"]
    assert any(f.startswith("second-chance:") and "does not parse" in f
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
    assert "all 5 registered experiments are healthy" in chk.result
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

# ------------------------------------- Category 3 part 0 (owner 09-23):
# experiments are switched OFF, not managed. whale-ab, x-first and
# grader-cohort leave ACTIVE for the graveyard, the brief loses its
# Experiments block, and the loader discards the config keys that armed
# them — so nothing in config.yaml can switch them back on.

OFF = ("whale-ab", "x-first", "grader-cohort")


def test_switched_off_experiments_are_in_the_graveyard():
    active = {e["name"] for e in experiments.ACTIVE}
    grave = {e["name"]: e for e in experiments.GRAVEYARD}
    for name in OFF:
        assert name not in active
        assert not experiments.is_active(name)
        assert grave[name]["buried"] == "2026-09-25"
        assert grave[name]["verdict"] and grave[name]["ruled_by"]
    assert experiments.is_active("second-chance")
    # the brief block is gone from the registry too, not just hidden
    assert not hasattr(experiments, "brief_lines")


def test_load_forces_ended_experiment_keys_off(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "exits:\n  whale_contract: true\n  whale_b_key: true\n"
        "scout:\n  cohort_tagging: true\n"
        "mooner:\n  x_first_per_day: 20\n")
    cfg = config.load(str(path))
    assert cfg.exits.whale_contract is False
    assert cfg.exits.whale_b_key is False
    assert cfg.scout.cohort_tagging is False
    assert cfg.mooner.x_first_per_day == 0
    # and the defaults say the same without a file
    bare = config.load(str(tmp_path / "none.yaml"))
    assert (bare.exits.whale_contract, bare.exits.whale_b_key,
            bare.scout.cohort_tagging, bare.mooner.x_first_per_day) \
        == (False, False, False, 0)


def test_render_brief_has_no_experiments_block(tmp_path):
    cfg = _cfg(tmp_path)
    healthy_data_dir(tmp_path)
    # cohort-stamped closes on disk must not resurrect the cohort line
    _jsonl(tmp_path / "ledger.jsonl", [
        {"t": NOW - 1700, "kind": "close", "mint": "M2", "cohort": "plan",
         "pnl_usd": 1.0, "booked_full": True},
        {"t": NOW - 1600, "kind": "close", "mint": "M3",
         "cohort": "incumbent", "pnl_usd": -1.0, "booked_full": True}])
    text = brief.render_brief(cfg, today="2026-09-25")
    assert "**Experiments**" not in text
    assert "**Cohorts**" not in text
    assert "graveyard:" not in text
    for gone in ("experiments_block", "experiments_line", "cohort_line"):
        assert not hasattr(brief, gone)
