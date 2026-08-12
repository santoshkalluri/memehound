"""A3 grader overhaul (2026-08-11): slow-lane style door + save-path pruning.

The slow lane copies leaders on a multi-day clock, but `bags_held >= 2` alone
admitted sub-minute scalpers (14 of 22 seats), and Store.save merge-read the
lane from disk without ever pruning it — 22 wallets against a cap of 8
(audit 2026-08-10-grading §4). Behind scout.slow_style_door: admission needs
genuinely slow style, and every save re-applies style + cap."""
import json
import os
import time

from memehound import scout


def _row(net=5.0, closed=6, wins=4, hold_min=300.0, bags=0, via="position"):
    return {"net_sol": net, "closed_trades": closed, "wins": wins,
            "median_hold_min": hold_min, "bags_held": bags, "via": via}


def door_on(cfg):
    cfg.scout.as_dict()["slow_style_door"] = True
    return cfg.scout


# ------------------------------------------------------------- admission

def test_scalper_with_bags_is_refused_at_the_door(cfg):
    scfg = door_on(cfg)
    # the audit's live shape: 0.4-min median hold, 8 bags, big net
    assert not scout.slow_candidate(_row(net=420.9, hold_min=0.4, bags=8),
                                    scfg)


def test_patient_wallet_still_admitted(cfg):
    scfg = door_on(cfg)
    assert scout.slow_candidate(_row(hold_min=300), scfg)


def test_bags_with_non_scalper_holds_still_admitted(cfg):
    """Bags evidence keeps its meaning for wallets whose closed record is
    not scalper-speed (>= slow_bag_min_hold_min)."""
    scfg = door_on(cfg)
    assert scout.slow_candidate(_row(hold_min=45.0, bags=3), scfg)
    assert not scout.slow_candidate(_row(hold_min=45.0, bags=0), scfg)


def test_flag_off_keeps_legacy_bags_only_admission(cfg):
    assert cfg.scout.slow_style_door is False           # code default
    assert scout.slow_candidate(_row(hold_min=0.4, bags=8), cfg.scout)


# ------------------------------------------------- save-path enforcement

def seeded_store(tmp_path, n_scalpers=14, n_patient=8):
    """A slow-tracked.json in today's live shape: over-cap, scalper-heavy."""
    data = str(tmp_path / "data")
    os.makedirs(data)
    rows = {}
    for i in range(n_scalpers):
        rows[f"SCALP{i}"] = _row(net=100.0 + i, hold_min=0.5, bags=3)
    for i in range(n_patient):
        rows[f"PATIENT{i}"] = _row(net=1.0 + i, hold_min=400.0, bags=0)
    with open(os.path.join(data, scout.SLOW_FILE), "w") as f:
        json.dump(rows, f)
    return scout.Store(data), data


def test_save_path_prunes_style_and_cap_once_armed(cfg, tmp_path):
    scfg = door_on(cfg)
    store, data = seeded_store(tmp_path)
    assert len(store.slow) == 22
    # arming rides adopt_slow_passers (the scout cycle path); the cleanup
    # itself must happen via the ordinary save — no hand-editing of files
    scout.adopt_slow_passers(store, scfg)
    store.save()
    kept = set(store.slow)
    assert kept and all(w.startswith("PATIENT") for w in kept)
    assert len(kept) <= scfg.slow_max_wallets
    # and the file on disk agrees (the merge-read can't resurrect them)
    on_disk = json.load(open(os.path.join(data, scout.SLOW_FILE)))
    assert set(on_disk) == kept


def test_save_path_cap_prunes_worst_first_when_all_qualify(cfg, tmp_path):
    scfg = door_on(cfg)
    store, _ = seeded_store(tmp_path, n_scalpers=0, n_patient=12)
    scout.adopt_slow_passers(store, scfg)
    store.save()
    assert len(store.slow) == scfg.slow_max_wallets     # 12 -> cap 8
    nets = sorted(float(r["net_sol"]) for r in store.slow.values())
    assert nets[0] >= 5.0                               # weakest 4 dropped


def test_flag_off_save_path_never_prunes(cfg, tmp_path):
    """Legacy exactly: unarmed save keeps the over-cap scalper seats —
    proof the enforcement is flag-gated."""
    store, data = seeded_store(tmp_path)
    scout.adopt_slow_passers(store, cfg.scout)          # flag off: no arming
    store.save()
    assert len(store.slow) == 22
    assert len(json.load(open(os.path.join(data, scout.SLOW_FILE)))) == 22


def test_merge_read_resurrection_is_pruned_too(cfg, tmp_path):
    """The exact hole: rows only on DISK (another process's write) merge in
    during save and historically bypassed every cap. Armed, they are judged
    like everything else."""
    scfg = door_on(cfg)
    store, data = seeded_store(tmp_path, n_scalpers=0, n_patient=2)
    scout.adopt_slow_passers(store, scfg)
    # a scalper lands on disk behind our back
    rows = json.load(open(os.path.join(data, scout.SLOW_FILE)))
    rows["SNEAKY"] = {**_row(net=999.0, hold_min=0.3, bags=5),
                      "at": time.time() + 60}
    json.dump(rows, open(os.path.join(data, scout.SLOW_FILE), "w"))
    store.save()
    assert "SNEAKY" not in store.slow
    assert "SNEAKY" not in json.load(open(os.path.join(data, scout.SLOW_FILE)))
