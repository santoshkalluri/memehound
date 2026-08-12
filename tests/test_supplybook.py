"""A2 grader overhaul (2026-08-11): real per-mint supply for entry-mcap math.

The blanket pump.fun 1e9 fabricated entry mcaps up to $58.8B for wallets
trading non-pump mints (audit 2026-08-10-grading §2). Real supply where the
disk knows it; 1e9 ONLY for …pump mints; unknown → None, never fabricated —
and every consumer of entry_mcap_med must tolerate None."""
import json
import time

from memehound import supplybook
from memehound.models import WalletEvent, WalletGrade
from memehound.scout import (Store, early_entry_mcap, earliness_mult,
                             label_for)


def buy(mint, price, ts):
    return WalletEvent(wallet="W", side="BUY", mint=mint, token_amount=1000.0,
                       sol_amount=price * 1000.0, sig=f"{mint}{ts}", ts=ts)


# ------------------------------------------------------------- the book

def test_pump_suffix_gets_the_family_default_only(tmp_path):
    book = supplybook.SupplyBook(str(tmp_path))
    assert book.supply_for("AbCdpump") == supplybook.PUMP_SUPPLY
    assert book.real_supply("AbCdpump") is None      # a default, not a record
    assert book.supply_for("AbCdbonk") is None       # non-pump unknown = None


def test_learned_real_supply_beats_the_pump_default(tmp_path):
    book = supplybook.SupplyBook(str(tmp_path))
    book.learn("WIFmint", 998_000_000)
    book.learn("BONKmint", 88_900_000_000_000)
    assert book.supply_for("WIFmint") == 998_000_000
    assert book.supply_for("BONKmint") == 88_900_000_000_000
    # a recorded supply wins even on a pump-suffixed mint
    book.learn("Oddpump", 2_000_000_000)
    assert book.supply_for("Oddpump") == 2_000_000_000
    # junk never learns
    book.learn("", 5.0)
    book.learn("X", 0)
    book.learn("Y", "not-a-number")
    assert book.supply_for("X") is None and book.supply_for("Y") is None


def test_save_load_roundtrip(tmp_path):
    book = supplybook.SupplyBook(str(tmp_path))
    book.learn("M1", 5e9)
    book.save()
    again = supplybook.SupplyBook(str(tmp_path))
    assert again.supply_for("M1") == 5e9


def test_harvest_radar_price_plus_fdv(tmp_path):
    radar = tmp_path / "radar.json"
    radar.write_text(json.dumps({"t": time.time(), "rows": [
        {"mint": "GOOD", "price_usd": 0.0002, "fdv": 200_000.0},
        {"mint": "NOPRICE", "price_usd": 0, "fdv": 5e5},
        {"mint": "NOFDV", "price_usd": 0.1},
        {"mint": None, "price_usd": 0.1, "fdv": 1e5},
        "junk-row",
    ]}))
    book = supplybook.SupplyBook(str(tmp_path))
    assert book.harvest_radar(str(radar)) == 1
    assert book.supply_for("GOOD") == 1_000_000_000.0     # 200k / 0.0002
    assert book.supply_for("NOPRICE") is None
    # a missing/corrupt radar file harvests nothing and never raises
    assert book.harvest_radar(str(tmp_path / "absent.json")) == 0
    (tmp_path / "broken.json").write_text("{nope")
    assert book.harvest_radar(str(tmp_path / "broken.json")) == 0


# ------------------------------------------- entry-mcap with real supply

def now_events():
    now = time.time()
    return now, [buy("Apump", 1e-7, now), buy("Bpump", 2e-7, now + 1),
                 buy("Cpump", 3e-7, now + 2)]


def test_real_supply_changes_the_estimate():
    now = time.time()
    events = [buy("Apump", 1e-7, now), buy("BIGSUPPLY", 1e-9, now + 1),
              buy("Cpump", 3e-7, now + 2)]
    sup = {"Apump": 1e9, "Cpump": 1e9, "BIGSUPPLY": 1e13}.get
    # real 1e13 supply: BIGSUPPLY entry = 1e-9*1e13*160 = $1.6M — the
    # wallet's median moves to Cpump's $48k
    assert early_entry_mcap(events, None, supply_of=sup) == 48000.0
    # the legacy blanket 1e9 read the same entry as $0.16 (median $16k):
    # a genuinely LATE buy misfiled as the cheapest — the rank-destroyer
    assert early_entry_mcap(events, None) == 16000.0


def test_unknown_supply_mints_resolve_nothing():
    """Unknown-never-fabricated: non-pump mints without a recorded supply
    contribute nothing; <3 resolvable mints → entry-mcap None."""
    now = time.time()
    events = [buy("Apump", 1e-7, now), buy("MYSTERY1", 2e-7, now + 1),
              buy("MYSTERY2", 3e-7, now + 2)]
    book = supplybook.SupplyBook("/nonexistent-dir-never-created")
    assert early_entry_mcap(events, None, supply_of=book.supply_for) is None
    # same wallet under the legacy blanket-1e9 fabricated a number
    assert early_entry_mcap(events, None) == 32000.0


def test_all_pump_wallet_is_unchanged_by_the_flag():
    _, events = now_events()
    book = supplybook.SupplyBook("/nonexistent-dir-never-created")
    assert early_entry_mcap(events, None, supply_of=book.supply_for) \
        == early_entry_mcap(events, None) == 32000.0


# ------------------------------------------------ consumers tolerate None

def test_consumers_tolerate_none_entry_mcap(cfg):
    assert earliness_mult(None) == 1.0
    g = WalletGrade(wallet="W", closed_trades=5, wins=4, net_sol=6.0,
                    entry_mcap_med=None)
    assert "med-entry" not in label_for(g, "winner")
    store = Store(cfg.data_dir)
    store._early_bonus = True
    assert store._rank({"net_sol": 4.0, "entry_mcap_med": None}) == 4.0


def test_grade_real_supply_defaults_off(cfg):
    assert cfg.scout.grade_real_supply is False
