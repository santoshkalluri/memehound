import json
import os
import time

from memehound.config import Section
from memehound.v2gate import BlockedGate


def make_cfg(tmp_path, enabled):
    d = {"data_dir": str(tmp_path)}
    if enabled is not None:
        d["v2"] = {"blocked_gate": enabled}
    return Section(d)


def write_blocked(tmp_path, mapping):
    os.makedirs(tmp_path / "v2", exist_ok=True)
    with open(tmp_path / "v2" / "blocked.json", "w") as fh:
        json.dump(mapping, fh)


def test_off_by_default_even_with_blocks_present(tmp_path):
    write_blocked(tmp_path, {"EVA": "funder-backed-492-rugs"})
    gate = BlockedGate(make_cfg(tmp_path, None))       # no v2 section at all
    assert gate.enabled is False
    assert gate.reason("EVA") is None


def test_enabled_gate_blocks(tmp_path):
    write_blocked(tmp_path, {"EVA": "funder-backed-492-rugs"})
    gate = BlockedGate(make_cfg(tmp_path, True))
    assert gate.reason("EVA") == "funder-backed-492-rugs"
    assert gate.reason("CLEAN") is None


def test_missing_file_means_no_blocks_never_raises(tmp_path):
    gate = BlockedGate(make_cfg(tmp_path, True))
    assert gate.reason("ANY") is None


def test_reload_on_change(tmp_path):
    write_blocked(tmp_path, {})
    gate = BlockedGate(make_cfg(tmp_path, True))
    assert gate.reason("EVA") is None
    write_blocked(tmp_path, {"EVA": "creator-rugged-2x"})
    gate._checked = 0.0                        # skip the 30s recheck wait
    os.utime(tmp_path / "v2" / "blocked.json", (time.time(), time.time() + 1))
    assert gate.reason("EVA") == "creator-rugged-2x"


def test_hotfeed_off_by_default_and_reads_when_enabled(tmp_path):
    from memehound.v2gate import HotFeed
    os.makedirs(tmp_path / "v2", exist_ok=True)
    with open(tmp_path / "v2" / "hot.json", "w") as fh:
        json.dump({"MINT1": "cto_signal"}, fh)
    off = HotFeed(make_cfg(tmp_path, None))
    assert off.mints() == {}
    cfg = Section({"data_dir": str(tmp_path), "v2": {"book_radar": True}})
    on = HotFeed(cfg)
    assert on.mints() == {"MINT1": "cto_signal"}


def test_own_ws_roster_reads_and_gates(tmp_path):
    import os
    from memehound.v2gate import OwnWsRoster
    os.makedirs(tmp_path / "v2", exist_ok=True)
    (tmp_path / "v2" / "own-ws-wallets.txt").write_text(
        "4ET2AazzGBwZ5sRsQWoAFRFJPosRN3d4XkutTP3LZBtu\n\nshort\n"
        "98T65wcMEjoNLDTJszBHGZEX75QRe8QaANXokv4yw3Mp\n")
    off = OwnWsRoster(make_cfg(tmp_path, None))
    assert off.wallets() == set()                    # no v2 section = off
    on = OwnWsRoster(Section({"data_dir": str(tmp_path),
                              "v2": {"own_ws_sensors": True}}))
    got = on.wallets()
    assert len(got) == 2 and "short" not in got      # junk lines dropped
    missing = OwnWsRoster(Section({"data_dir": str(tmp_path / "nope"),
                                   "v2": {"own_ws_sensors": True}}))
    assert missing.wallets() == set()                # missing file = empty


def test_hotfeed_caps_to_strongest_reasons(tmp_path):
    import json as _json

    from memehound.config import Section
    from memehound.v2gate import HotFeed

    v2dir = tmp_path / "v2"
    v2dir.mkdir()
    hot = {f"PAID{i}": "paid_dex_update" for i in range(10)}
    hot["KOL1"] = "kol_buy"
    hot["CTO1"] = "cto_signal"
    (v2dir / "hot.json").write_text(_json.dumps(hot))
    cfg = Section({"data_dir": str(tmp_path),
                   "v2": {"book_radar": True, "book_radar_max": 3}})
    feed = HotFeed(cfg)
    out = feed.mints()
    assert len(out) == 3
    assert "KOL1" in out and "CTO1" in out       # strongest evidence kept


# ---------------------------------------------- 08-04 gate hardening
# staleness bound + visibility; fail-open BEHAVIOR must stay unchanged

def test_staleness_flips_degraded_but_behavior_unchanged(tmp_path):
    write_blocked(tmp_path, {"EVA": "creator-rugged-2x"})
    gate = BlockedGate(Section({"data_dir": str(tmp_path),
                                "v2": {"blocked_gate": True,
                                       "gate_max_age_s": 60}}))
    assert gate.reason("EVA") == "creator-rugged-2x"
    assert gate.status()["state"] == "OK"
    old = time.time() - 22 * 60
    os.utime(tmp_path / "v2" / "blocked.json", (old, old))
    gate._checked = 0.0
    st = gate.status()
    assert st["state"] == "DEGRADED"
    assert st["detail"] == "file stale 22m"
    # fail-open: the stale map still answers exactly as before — nothing
    # extra refused, nothing dropped
    assert gate.reason("EVA") == "creator-rugged-2x"
    assert gate.reason("CLEAN") is None


def test_missing_file_state_logs_rate_limited_and_recovers(tmp_path):
    logs = []
    gate = BlockedGate(make_cfg(tmp_path, True), log=logs.append)
    assert gate.reason("ANY") is None                  # behavior: no blocks
    assert gate.status()["state"] == "MISSING"
    assert len(logs) == 1 and "MISSING" in logs[0]
    gate._checked = 0.0
    gate.reason("ANY")
    assert len(logs) == 1                              # 1/type/hour holds
    write_blocked(tmp_path, {"EVA": "creator-rugged-2x"})
    gate._checked = 0.0
    assert gate.reason("EVA") == "creator-rugged-2x"   # recovery reloads
    assert gate.status()["state"] == "OK"
    assert any("OK again" in ln for ln in logs[1:])    # transition logged


def test_corrupt_file_fail_open_and_visible(tmp_path):
    os.makedirs(tmp_path / "v2", exist_ok=True)
    (tmp_path / "v2" / "blocked.json").write_text("{not json", "utf-8")
    logs = []
    gate = BlockedGate(make_cfg(tmp_path, True), log=logs.append)
    assert gate.reason("EVA") is None                  # never raises
    assert gate.status()["state"] == "CORRUPT"
    assert len(logs) == 1 and "CORRUPT" in logs[0]


def test_hotfeed_staleness_degraded_but_still_serves(tmp_path):
    from memehound.v2gate import HotFeed
    os.makedirs(tmp_path / "v2", exist_ok=True)
    (tmp_path / "v2" / "hot.json").write_text(
        json.dumps({"M1": "kol_buy"}), "utf-8")
    old = time.time() - 30 * 60
    os.utime(tmp_path / "v2" / "hot.json", (old, old))
    feed = HotFeed(Section({"data_dir": str(tmp_path),
                            "v2": {"book_radar": True,
                                   "gate_max_age_s": 600}}))
    assert feed.mints() == {"M1": "kol_buy"}           # behavior unchanged
    assert feed.status()["state"] == "DEGRADED"


def test_silent_without_log_and_status_off_when_disabled(tmp_path):
    # the pulse's own instance runs log=None: states track, nothing prints
    gate = BlockedGate(make_cfg(tmp_path, True))
    assert gate.reason("ANY") is None
    assert gate.status()["state"] == "MISSING"
    off = BlockedGate(make_cfg(tmp_path, None))
    assert off.status() == {"state": "OFF", "n": 0, "age_s": None,
                            "detail": ""}


def test_pulse_row_shapes(tmp_path):
    from memehound import pulse
    pulse._V2GATE_CACHE.clear()
    cfg = Section({"data_dir": str(tmp_path),
                   "v2": {"blocked_gate": True, "gate_max_age_s": 600}})
    write_blocked(tmp_path, {"A": "creator-rugged-2x", "B": "funder-backed"})
    line, style = pulse.v2gate_line(str(tmp_path), cfg)
    assert line.startswith("v2 gate: OK n=2 mints, age ")
    assert style == "green"
    old = time.time() - 22 * 60
    os.utime(tmp_path / "v2" / "blocked.json", (old, old))
    pulse._V2GATE_CACHE[str(tmp_path)]._checked = 0.0
    line, style = pulse.v2gate_line(str(tmp_path), cfg)
    assert line == "v2 gate: DEGRADED — file stale 22m"
    assert style == "red"
    pulse._V2GATE_CACHE.clear()
    line, style = pulse.v2gate_line(str(tmp_path),
                                    Section({"data_dir": str(tmp_path)}))
    assert line == "v2 gate: OFF" and style == "dim"
    pulse._V2GATE_CACHE.clear()


def test_radar_age_gate_exempts_token_book_repromotions(cfg):
    import time as _t

    from memehound.audit import radar_gate
    from memehound.models import Token

    old_ms = int((_t.time() - 3 * 86400) * 1000)   # 3 days old
    seen = _t.time()
    stale = Token(mint="M", symbol="T", liquidity_usd=60_000, vol_m5=5_000,
                  pair_created_ms=old_ms, seen_at=seen)
    ok, reasons = radar_gate(stale, cfg)
    assert "too-old" in reasons                    # normal path: age rejected
    stale.sources.add("v2:kol_buy")                # Token Book re-promotion
    ok, reasons = radar_gate(stale, cfg)
    assert "too-old" not in reasons                # fresh evidence beats age
