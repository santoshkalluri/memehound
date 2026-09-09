"""The local Category2 fast lane works without provider or wallet events."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from memehound import config
from memehound.category2 import Category2Runtime
from memehound.models import Token

MINT = "Vote111111111111111111111111111111111111111"
NOW = 1_800_000_000.0


def runtime(cfg):
    cfg._d["category2"].update(enabled=True, fomo_evidence=True,
                               opportunity_monitor=True)
    tok = Token(MINT, first_seen=NOW - 30, sources={"profile"})
    scanner = SimpleNamespace(tokens={MINT: tok}, price_hist={})
    return Category2Runtime(cfg, scanner, positions_fn=lambda: {}), tok


def write_snapshot(cfg, at, price):
    from pathlib import Path
    path = Path(cfg.data_dir) / "fomo-latest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"updated_at": at, "status": "connected",
        "subscriptions": [MINT], "stats": {"connected_sockets": 2, "acks_pending": 0},
        "observations": {MINT: {"price_usd": price, "received_at": at,
                                "event_at": at, "block_number": int(at)}}}))


def test_monitor_is_dark_by_default(cfg):
    rt = Category2Runtime(cfg, SimpleNamespace(tokens={}))
    assert rt.monitor is None
    assert "opportunity" not in rt.health_payload()


def test_fast_cycle_observes_movement_without_wallet_and_keeps_canonical(cfg):
    rt, tok = runtime(cfg)
    before = copy.deepcopy(vars(tok))
    write_snapshot(cfg, NOW, 1)
    rt.monitor.cycle(now=NOW)
    write_snapshot(cfg, NOW + 1, 1.2)
    rt.monitor.cycle(now=NOW + 1)
    assert tok.opportunity["price_usd"] == 1.2
    assert "price-move" in rt.monitor.attention[MINT]["reasons"]
    assert {key: value for key, value in vars(tok).items() if key != "opportunity"} == before
    assert len(rt.queue) == 0
    assert rt.health_payload(now=NOW + 1)["opportunity"]["history"]["fresh"] == 1


def test_fast_cycle_missing_snapshot_marks_stale_not_dead(cfg):
    from pathlib import Path
    rt, tok = runtime(cfg)
    write_snapshot(cfg, NOW, 1)
    rt.monitor.cycle(now=NOW)
    (Path(cfg.data_dir) / "fomo-latest.json").unlink()
    rt.monitor.cycle(now=NOW + 11)
    assert tok.opportunity["status"] == "stale"
    assert MINT in rt.monitor.roster.members
    assert rt.monitor.health(now=NOW + 11)["snapshot_errors"] == 1


def test_runtime_fast_loop_is_separate_from_slow_attach(cfg):
    rt, _ = runtime(cfg)
    stop = asyncio.Event()
    called = []

    def cycle():
        called.append("fast")
        stop.set()

    rt.monitor.cycle = cycle
    rt.fomo.attach_cycle = lambda: pytest.fail("fast loop invoked REST attach")
    asyncio.run(rt._monitor_loop(stop))
    assert called == ["fast"]


def test_fast_ticks_before_first_roster_refresh_preserve_early_trend_dump(cfg):
    rt, _ = runtime(cfg)
    write_snapshot(cfg, NOW, 1)
    rt.monitor.cycle(now=NOW)
    write_snapshot(cfg, NOW + 1, 1.5)
    rt.monitor.cycle(now=NOW + 1)
    write_snapshot(cfg, NOW + 2, .8)
    rt.monitor.cycle(now=NOW + 2)
    rt.monitor.cycle(now=NOW + 15)
    assert rt.monitor.roster.members[MINT]["group"] == "recovery"
    assert rt.monitor.roster.memory[MINT]["peak_price"] == 1.5


def test_normal_stop_checkpoints_episode_before_roster_timer(cfg):
    rt, _ = runtime(cfg)
    for offset, price in ((0, 1), (1, 1.5), (2, .8)):
        write_snapshot(cfg, NOW + offset, price)
        rt.monitor.cycle(now=NOW + offset)
    rt.monitor.close(now=NOW + 3)
    restored, _ = runtime(cfg)
    assert restored.monitor.roster.memory[MINT]["peak_price"] == 1.5
    assert restored.monitor.roster.memory[MINT]["recovery_at"] == NOW + 2


def test_real_scanner_empty_bootstrap_preserves_restored_seat(cfg):
    rt, _ = runtime(cfg)
    write_snapshot(cfg, NOW, 1)
    rt.monitor.cycle(now=NOW)
    rt.monitor.close(now=NOW + 1)
    original = dict(rt.monitor.roster.members[MINT])
    restored, tok = runtime(cfg)
    restored.scanner.tokens.clear()
    write_snapshot(cfg, NOW + 2, 1.2)
    restored.monitor.cycle(now=NOW + 2)
    assert restored.monitor.roster.members[MINT] == original
    assert restored.monitor.views[MINT]["price_usd"] == 1.2
    assert restored.monitor.health(now=NOW + 2)["awaiting_rediscovery"] == 1
    assert restored.scanner.tokens == {}
    restored.scanner.tokens[MINT] = tok
    restored.monitor.cycle(now=NOW + 3)
    assert tok.opportunity["monitored_since"] == original["entered_at"]
    assert restored.monitor.roster.members[MINT]["socket_id"] == original["socket_id"]
    assert restored.monitor.health(now=NOW + 3)["awaiting_rediscovery"] == 0
    restored.scanner.tokens.clear()
    restored.monitor.cycle(now=NOW + 4)
    assert MINT not in restored.monitor.roster.members


def test_restart_grace_is_bounded_and_held_releases_immediately(cfg):
    rt, _ = runtime(cfg)
    write_snapshot(cfg, NOW, 1)
    rt.monitor.cycle(now=NOW)
    rt.monitor.close(now=NOW + 1)
    restored, _ = runtime(cfg)
    restored.scanner.tokens.clear()
    restored.monitor.cycle(now=NOW + 2)
    restored.monitor.cycle(now=NOW + 603)
    assert MINT not in restored.monitor.roster.members
    assert restored.monitor.roster.removals == {"restart-rediscovery-expired": 1}
    rt.monitor.close(now=NOW + 604)
    held, _ = runtime(cfg)
    held.scanner.tokens.clear()
    held.monitor.positions_fn = lambda: {MINT}
    held.monitor.cycle(now=NOW + 605)
    assert MINT not in held.monitor.roster.members
    assert held.monitor.roster.removals == {"position-owned": 1}


def test_old_connected_snapshot_is_not_current_connection_evidence(cfg):
    rt, _ = runtime(cfg)
    write_snapshot(cfg, NOW, 1)
    rt.monitor.cycle(now=NOW)
    rt.monitor.cycle(now=NOW + 30)
    health = rt.monitor.health(now=NOW + 30)
    assert health["history"]["feedstatus"] == "stale"
    assert health["history"]["connected_sockets"] is None
    assert health["snapshot_age_s"] == 30


@pytest.mark.parametrize("section", [
    {"opportunity_monitor": True},
    {"enabled": True, "opportunity_monitor": True},
    {"enabled": True, "fomo_evidence": True, "opportunity_monitor": "yes"},
    {"enabled": True, "fomo_evidence": True, "opportunity_monitor": True,
     "monitor_targets": {"trending": 100, "early": 100, "recovery": 100, "quiet": 100}},
    {"enabled": True, "fomo_evidence": True, "opportunity_monitor": True,
     "monitor_interval_s": 0},
])
def test_config_rejects_invalid_arming_or_bounds(tmp_path, section):
    import yaml
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump({"category2": section}))
    with pytest.raises(ValueError, match="category2|monitor"):
        config.load(str(path))
