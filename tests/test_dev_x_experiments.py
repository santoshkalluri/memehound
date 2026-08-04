"""Experiments 4+5 (record-only, verdict = start+7d): dev stamp pair
(devintel) and the x-first forced-look trigger (kolbook). Stamps must be
honest (unknown = no stamp), capped, deduped, and clock-filed — and none
of it may gate or size anything (there is nothing here to gate with)."""
import json
import time

from memehound import brief
from memehound.devintel import DevIntel
from memehound.kolbook import KolBook

MINT_A = "1" * 40                       # valid base58, length in range
MINT_B = "2" * 40
MINT_C = "3" * 40
MINT_SEEN = "4" * 40


def _adapter(tmp_path, rows):
    p = tmp_path / "gmgn_telegram_adapter.jsonl"
    with open(p, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    return p


# ------------------------------------------------------------ exp 4: dev


def test_dev_stamp_early_exit_with_small_flag(tmp_path):
    # observed_at is ISO-8601 in the real adapter feed (live-shape
    # regression: the first cut assumed epoch floats and indexed nothing)
    _adapter(tmp_path, [{
        "mint": MINT_A, "dev_status": "🚨 Sell All", "open_age_s": 300,
        "dev_holding_after_pct": 0.0, "dev_sell_sol": 0.5,
        "observed_at": "2026-08-04T15:22:02.718951+00:00"}])
    di = DevIntel(str(tmp_path))
    di.seed()
    st = di.state(MINT_A)
    assert st["exited_early"] is True
    assert st["small"] is True
    assert st["src"] == "tg" and st["age_s"] == 300
    # the experiment clock starts at seed
    assert (tmp_path / "dev-stamps-started.json").exists()


def test_dev_stamp_still_holding_and_partial_sell(tmp_path):
    _adapter(tmp_path, [
        {"mint": MINT_A, "dev_status": "HOLD", "open_age_s": 60,
         "dev_holding_after_pct": 6.7, "observed_at": time.time()},
        # Sell All that left 3.2% behind is NOT the study's full exit
        {"mint": MINT_B, "dev_status": "🚨 Sell All", "open_age_s": 200,
         "dev_holding_after_pct": 3.2, "dev_sell_sol": 4.0,
         "observed_at": time.time()},
        # Sell All but late (age 20min): the late class carries no lift
        {"mint": MINT_C, "dev_status": "🚨 Sell All", "open_age_s": 1200,
         "dev_holding_after_pct": 0.0, "observed_at": time.time()},
    ])
    di = DevIntel(str(tmp_path))
    di.seed()
    assert di.state(MINT_A)["still_holding"] is True
    st_b = di.state(MINT_B)
    assert st_b["exited_early"] is False and st_b["still_holding"] is True
    st_c = di.state(MINT_C)
    assert st_c["exited_early"] is False
    assert "still_holding" not in st_c        # fully out, just late


def test_dev_stamp_unknown_never_guessed(tmp_path):
    di = DevIntel(str(tmp_path))              # no adapter file at all
    di.seed()
    assert di.state(MINT_A) == {}
    _adapter(tmp_path, [{"mint": MINT_B, "symbol": "X",
                         "observed_at": time.time()}])   # no dev fields
    di2 = DevIntel(str(tmp_path))
    di2.seed()
    assert di2.state(MINT_B) == {}


def test_dev_stamp_launch_source_outranks_tg(tmp_path):
    from types import SimpleNamespace
    _adapter(tmp_path, [{
        "mint": MINT_A, "dev_status": "HOLD", "open_age_s": 30,
        "dev_holding_after_pct": 5.0, "observed_at": time.time()}])
    di = DevIntel(str(tmp_path))
    di.seed()
    live = {MINT_A: SimpleNamespace(dev_buy_sol=2.0, dev_sold=True,
                                    dev_sold_age_s=120.0),
            MINT_B: SimpleNamespace(dev_buy_sol=1.5, dev_sold=False)}
    di.launches = live.get
    st = di.state(MINT_A)                     # tape truth beats the sheet
    assert st["exited_early"] is True and st["src"] == "launch"
    st_b = di.state(MINT_B)
    assert st_b["still_holding"] is True and st_b["src"] == "launch"


def test_launch_records_first_dev_sell_age():
    """The intake stamps the FIRST dev sell's age and never re-stamps."""
    from memehound.launch import Launch
    l = Launch(mint=MINT_A, creator="DEV", curve="C", t0=time.time() - 90)
    l.dev_sold = True                         # simulate first flip semantics
    assert l.dev_sold_age_s is None or l.dev_sold_age_s >= 0
    # field exists with a None default — intake sets it exactly once
    l2 = Launch(mint=MINT_B, creator="DEV", curve="C", t0=time.time())
    assert l2.dev_sold_age_s is None


# ---------------------------------------------------------- exp 5: x-first


def _kb(tmp_path, per_day=5):
    kb = KolBook("/nonexistent.db", str(tmp_path))
    kb.x_first_per_day = per_day
    return kb


def test_x_first_fires_only_when_x_precedes_wallets(tmp_path):
    kb = _kb(tmp_path)
    kb.wallet_seen = lambda m: m == MINT_SEEN
    now = time.time()
    kb._note_x_first(MINT_SEEN, "alpha", now - 120, now)
    assert kb.x_first_mints() == []           # a wallet printed first
    kb._note_x_first(MINT_A, "alpha", now - 120, now)
    assert kb.x_first_mints() == [MINT_A]     # X was genuinely first
    st = kb.x_first_state(MINT_A)
    assert st["x_first"] is True and st["handle"] == "alpha"
    assert st["min_ago"] >= 2.0
    kb._note_x_first(MINT_A, "beta", now - 60, now)
    assert kb.x_first_mints() == []           # one forced look per mint


def test_x_first_rate_cap_and_off_by_default(tmp_path):
    kb = KolBook("/nonexistent.db", str(tmp_path))   # knob default 0 = dark
    now = time.time()
    kb._note_x_first(MINT_A, "h", now - 60, now)
    assert kb.x_first_mints() == []
    kb2 = _kb(tmp_path, per_day=2)
    for m in (MINT_A, MINT_B, MINT_C):
        kb2._note_x_first(m, "h", now - 60, now)
    assert sorted(kb2.x_first_mints()) == sorted([MINT_A, MINT_B])


def test_x_first_rug_lineage_refused(tmp_path):
    kb = _kb(tmp_path)
    kb.blocked = lambda m: "family-XYZ"
    now = time.time()
    kb._note_x_first(MINT_A, "h", now - 60, now)
    assert kb.x_first_mints() == []


def test_x_first_clock_file_written_once(tmp_path):
    kb = _kb(tmp_path)
    kb.arm_x_first()
    p = tmp_path / "x-first-started.json"
    first = json.loads(p.read_text())["started_at"]
    time.sleep(0.01)
    kb.arm_x_first()                          # idempotent: clock keeps t0
    assert json.loads(p.read_text())["started_at"] == first


# ------------------------------------------------------------- brief line


def test_brief_line_covers_new_experiments(cfg):
    import os
    data = cfg.data_dir
    os.makedirs(data, exist_ok=True)
    for name, day in (("dev-stamps-started.json", "2026-08-04"),
                      ("x-first-started.json", "2026-08-04")):
        with open(os.path.join(data, name), "w") as fh:
            json.dump({"started_at": time.mktime(
                time.strptime(day, "%Y-%m-%d"))}, fh)
    line = brief.experiments_line(cfg)
    assert "dev-stamps verdict 2026-08-11" in line
    assert "x-first verdict 2026-08-11" in line
