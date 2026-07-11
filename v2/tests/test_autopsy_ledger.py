"""Winner ledger: the autopsy's per-runner story (traded / shadow-marked /
excused). Synthetic ledger.jsonl + shadow-scored.jsonl + audit DB."""
import json

from memehound.logdb import LogDB
from v2.autopsy import (load_shadow_kinds, load_skip_excuses, load_trades,
                        render, render_ledger, winner_ledger)

T0 = 1_783_400_000.0


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def make_db(path, rows):
    db = LogDB(str(path))
    for r in rows:
        db.write_event(r)
    db.close()


# -- loaders ----------------------------------------------------------------

def test_load_trades_keeps_entry_and_exit_story(tmp_path):
    write_jsonl(tmp_path / "ledger.jsonl", [
        {"t": T0, "kind": "open", "mint": "M1", "price": 1.0,
         "reason": "copy:LEAD"},
        {"t": T0 + 60, "kind": "close", "mint": "M1", "price": 1.4,
         "pnl_usd": 3.0, "reason": "early-tp"},
        {"t": T0 + 900, "kind": "close", "mint": "M1", "price": 0.9,
         "pnl_usd": -1.0, "reason": "trail"},
        {"t": T0, "kind": "copy_rejected", "mint": "M1"},   # not a fill
    ])
    tr = load_trades(str(tmp_path))["M1"]
    assert tr["opens"] == 1 and tr["closes"] == 2
    assert tr["pnl_usd"] == 2.0
    assert tr["entries"] == [{"t": T0, "price": 1.0, "reason": "copy:LEAD"}]
    assert [e["reason"] for e in tr["exits"]] == ["early-tp", "trail"]
    assert tr["exits"][0]["price"] == 1.4


def test_shadow_kinds_dedup_in_first_mark_order(tmp_path):
    write_jsonl(tmp_path / "shadow-scored.jsonl", [
        {"mint": "M1", "kind": "green"},
        {"mint": "M1", "kind": "copy-skipped"},
        {"mint": "M1", "kind": "green"},              # repeat mark
        {"mint": "M2", "kind": "kol-call"},
        {"mint": None, "kind": "green"},              # tolerated garbage
        {"kind": "launch"},
    ])
    kinds = load_shadow_kinds(str(tmp_path))
    assert kinds["M1"] == ["green", "copy-skipped"]
    assert kinds["M2"] == ["kol-call"]


def test_shadow_kinds_missing_file(tmp_path):
    assert load_shadow_kinds(str(tmp_path)) == {}


def test_skip_excuses_reads_db_and_ignores_radar(tmp_path):
    make_db(tmp_path / "memehound.db", [
        {"t": T0, "stage": "copy", "action": "skip", "decision": "skip",
         "reason": "entry-slip", "mint": "M1"},
        {"t": T0 + 1, "stage": "copy", "action": "skip", "decision": "skip",
         "reason": "entry-slip", "mint": "M1"},
        {"t": T0 + 2, "stage": "strategy", "action": "fresh-green",
         "decision": "skip", "reason": "age", "mint": "M1"},
        # radar rows churn out in hours — the ledger must not depend on them
        {"t": T0 + 3, "stage": "radar", "action": "gate", "decision": "reject",
         "reason": "low-liquidity", "mint": "M1"},
        {"t": T0 + 4, "stage": "copy", "action": "skip", "decision": "skip",
         "reason": "max-open-positions", "mint": "OTHER"},
    ])
    exc = load_skip_excuses(str(tmp_path), ["M1", "GHOST"])
    assert "GHOST" not in exc
    assert exc["M1"][0] == {"decision": "skip", "reason": "entry-slip", "n": 2}
    assert {e["reason"] for e in exc["M1"]} == {"entry-slip", "age"}


def test_skip_excuses_missing_db_and_empty_mints(tmp_path):
    assert load_skip_excuses(str(tmp_path), ["M1"]) == {}
    assert load_skip_excuses(str(tmp_path), []) == {}


# -- the ledger -------------------------------------------------------------

def _gainers():
    return [{"mint": "M1", "symbol": "WIN", "chg_h24": 900.0},
            {"mint": "M2", "symbol": "SAW", "chg_h24": 400.0},
            {"mint": "GHOST", "symbol": "MISS", "chg_h24": 4000.0}]


def test_winner_ledger_only_carries_touched_runners(tmp_path):
    write_jsonl(tmp_path / "ledger.jsonl", [
        {"t": T0, "kind": "open", "mint": "M1", "price": 1.0,
         "reason": "copy:LEAD"},
        {"t": T0 + 60, "kind": "close", "mint": "M1", "price": 1.4,
         "pnl_usd": 3.0, "reason": "early-tp"},
    ])
    trades = load_trades(str(tmp_path))
    ledger = winner_ledger(
        _gainers(), trades,
        {"M2": ["kol-call"]},
        {"M2": [{"decision": "skip", "reason": "entry-slip", "n": 2}]})
    by_mint = {w["mint"]: w for w in ledger}
    assert set(by_mint) == {"M1", "M2"}          # GHOST untouched: no story
    assert by_mint["M1"]["traded"]["net_pnl_usd"] == 3.0
    assert by_mint["M1"]["traded"]["exits"][0]["reason"] == "early-tp"
    assert by_mint["M2"]["traded"] is None
    assert by_mint["M2"]["shadow_kinds"] == ["kol-call"]
    assert by_mint["M2"]["excuses"][0]["reason"] == "entry-slip"


def test_render_ledger_section_reads_like_a_story():
    report = {"ledger": [
        {"mint": "M1", "symbol": "WIN", "chg_h24": 900.0,
         "traded": {"opens": 1, "closes": 1, "net_pnl_usd": 3.0,
                    "entries": [{"t": T0, "price": 1.0, "reason": "copy:LEAD"}],
                    "exits": [{"t": T0 + 60, "price": 1.4,
                               "reason": "early-tp", "pnl_usd": 3.0}]},
         "shadow_kinds": ["green"], "excuses": []},
        {"mint": "M2", "symbol": "SAW", "chg_h24": 400.0, "traded": None,
         "shadow_kinds": ["kol-call"],
         "excuses": [{"decision": "skip", "reason": "entry-slip", "n": 2}]},
    ]}
    text = "\n".join(render_ledger(report))
    assert "winner ledger: 2 touched" in text
    assert "in $1 → out $1.4 (early-tp), net $+3.00" in text
    assert "untraded" in text
    assert "shadow: kol-call" in text
    assert "excuse: skip/entry-slip ×2" in text


def test_render_full_report_appends_ledger_and_survives_empty():
    base = {"runners": 1, "seen": 0, "recall": 0.0, "captured": 0,
            "participation_pnl_usd": 0.0,
            "rows": [{"mint": "G", "symbol": "MISS", "seen": False,
                      "lead_time_h": None, "doors": [], "last_decision": None,
                      "missing_door": "not in launches/decisions — x"}]}
    assert "winner ledger" not in render(base)              # no ledger: no noise
    base["ledger"] = [{"mint": "G", "symbol": "MISS", "traded": None,
                       "shadow_kinds": [], "excuses": [
                           {"decision": "skip", "reason": "age", "n": 1}]}]
    assert "winner ledger: 1 touched" in render(base)
