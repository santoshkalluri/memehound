"""Seam #3 (shadow): ears tee contract-shaped events next to v1 callbacks.

The shadow journal must be a valid v2 spine journal — every line parses with
v2.contract.Event.from_json — and the tee must never let a write failure
reach the trading path.
"""
import json
import os

from memehound.config import Section
from memehound.feeds import SpineShadow


def make_cfg(tmp_path, enabled):
    d = {"data_dir": str(tmp_path)}
    if enabled is not None:
        d["v2"] = {"spine_shadow": enabled}
    return Section(d)


def make_shadow(tmp_path, enabled, **kw):
    return SpineShadow(make_cfg(tmp_path, enabled), lambda *_: None, **kw)


CREATE = {"kind": "create", "mint": "M1", "creator": "DEV",
          "curve": "CURVE", "symbol": "WIF", "dev_buy_sol": 1.5,
          "mayhem": False}
TRADE = {"kind": "trade", "mint": "M1", "user": "W1", "sol": 0.4,
         "tok": 1000.0, "is_buy": True}


def test_off_by_default_tee_is_the_original_callback(tmp_path):
    def cb(ev):
        pass
    assert make_shadow(tmp_path, None).tee(cb, "pumpportal") is cb
    assert make_shadow(tmp_path, False).tee(cb, "pumpportal") is cb
    assert not os.path.exists(tmp_path / "v2")


def test_enabled_tee_journals_contract_events_and_passes_through(tmp_path):
    from v2.contract import Event
    from v2.spine import Spine
    shadow = make_shadow(tmp_path, True)
    got = []
    teed = shadow.tee(got.append, "pumpportal")
    teed(CREATE)
    teed(TRADE)
    assert got == [CREATE, TRADE]              # v1 sees the exact same dicts
    assert shadow.written == 2 and shadow.write_errors == 0

    files = os.listdir(tmp_path / "v2")
    assert len(files) == 1 and files[0].startswith("ears-")
    lines = open(tmp_path / "v2" / files[0]).read().splitlines()
    evs = [Event.from_json(ln) for ln in lines]
    assert [e.kind for e in evs] == ["create", "trade"]
    assert evs[0].mint == "M1" and evs[0].wallet == "DEV"
    assert evs[1].wallet == "W1"
    assert evs[0].source == "pumpportal"
    assert evs[0].fields["symbol"].value == "WIF"
    assert evs[0].fields["symbol"].confidence == 0.9   # SOURCE_CONFIDENCE key
    assert evs[1].fields["is_buy"].value is True

    spine = Spine()                            # the journal replays as-is
    assert [spine.ingest(e) for e in evs] == [True, True]


def test_write_failure_never_blocks_the_callback(tmp_path):
    (tmp_path / "v2").write_text("a file where the dir should be")
    shadow = make_shadow(tmp_path, True)
    got = []
    shadow.tee(got.append, "helius_tape")(TRADE)
    assert got == [TRADE]
    assert shadow.write_errors == 1 and shadow.written == 0


def test_day_rotation_prunes_beyond_keep_days(tmp_path):
    shadow = make_shadow(tmp_path, True, keep_days=2)
    for day in range(5):
        shadow._write("pumpportal", TRADE, now=1_783_400_000.0 + day * 86400)
    files = sorted(os.listdir(tmp_path / "v2"))
    assert len(files) == 2                     # visible bound, not a silent cap
    line = open(tmp_path / "v2" / files[-1]).read().splitlines()[0]
    assert json.loads(line)["observed_at"] == 1_783_400_000.0 + 4 * 86400
