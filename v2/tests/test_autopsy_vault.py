"""Vault mark-to-market in the autopsy: the morning report shows the
lottery tickets — count, cost (banked profit forgone), current value, best
bag — straight off data/ghost_vault.json."""
import json

from v2.autopsy import render, vault_stats

BASE = {"generated_at": 0, "runners": 0, "seen": 0, "recall": None,
        "captured": 0, "capture_rate": None, "participation_pnl_usd": 0.0,
        "rows": []}


def write_vault(tmp_path, bags):
    (tmp_path / "ghost_vault.json").write_text(json.dumps({"bags": bags}))


def test_vault_stats_marks_held_bags_and_sums_the_dead(tmp_path):
    write_vault(tmp_path, {
        "M1": {"mint": "M1", "symbol": "MOON", "qty": 1.5, "cost_usd": 0.0,
               "forgone_usd": 2.85, "last_px": 3.0, "state": "held"},
        "M2": {"mint": "M2", "symbol": "DIM", "qty": 10.0, "cost_usd": 0.0,
               "forgone_usd": 5.0, "last_px": 0.1, "state": "held"},
        "M3": {"mint": "M3", "symbol": "RIP", "qty": 4.0, "forgone_usd": 1.0,
               "last_px": 0.01, "state": "dead", "realized_usd": 0.04},
    })
    v = vault_stats(str(tmp_path))
    assert v["held"] == 2 and v["dead"] == 1
    assert v["cost_usd"] == 7.85                    # forgone on held bags
    assert v["value_usd"] == 5.5                    # 1.5*3.0 + 10*0.1
    assert v["best"] == {"symbol": "MOON", "mint": "M1", "value_usd": 4.5}
    assert v["dead_realized_usd"] == 0.04


def test_vault_stats_missing_file_is_empty(tmp_path):
    assert vault_stats(str(tmp_path)) == {"held": 0, "dead": 0}


def test_render_surfaces_the_lottery_tickets():
    report = dict(BASE)
    report["vault"] = {"held": 2, "dead": 1, "cost_usd": 7.85,
                       "value_usd": 5.5,
                       "best": {"symbol": "MOON", "mint": "M1",
                                "value_usd": 4.5},
                       "dead_realized_usd": 0.04}
    text = render(report)
    assert "vault: 2 diamond bags" in text
    assert "$7.85 banked profit forgone" in text
    assert "marked $5.5" in text
    assert "best MOON $4.5" in text
    assert "1 dead/rugged ($0.04 realized)" in text
    # an empty vault stays out of the morning report
    empty = dict(BASE)
    empty["vault"] = {"held": 0, "dead": 0}
    assert "vault:" not in render(empty)
