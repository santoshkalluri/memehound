"""Diamond-bag vault (ghost.diamond_bag + vault.py): the ladder's final
trail close on a WINNER banks 80% and vaults 20% as a lottery ticket; the
vault persists across restarts and only the warden rug reflex or the
catastrophic floor ever books a bag. Losers, mirror closes and dead reaps
never bag."""
import json

from memehound.config import Section
from memehound.ghost import Ghost


def make_diamond(tmp_path, **over):
    g = {"enabled": True, "moonshot_ladder": True, "diamond_bag": True}
    g.update(over)
    return Ghost(Section({"ghost": g}), str(tmp_path))


def rows(tmp_path):
    try:
        return [json.loads(ln) for ln in open(tmp_path / "ghost-ledger.jsonl")]
    except FileNotFoundError:
        return []


def ride_to_winner_close(g, mcap=800_000.0):
    """Open $10 @1.0, bank at 1.5, peak 4.0, 2-tick trail close at 1.9 —
    a clear winner (banked 3.75 + 7.5 tokens on the trail)."""
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.5, now=1)                     # bank 25% -> 3.75
    g.on_price("M", 4.0, now=2, mcap=mcap)          # peak; mcap sticks
    g.on_price("M", 1.9, now=3)                     # <= 0.5*peak: breach 1
    g.on_price("M", 1.9, now=4)                     # breach 2 -> final close


# -- flags default OFF --------------------------------------------------------

def test_flags_default_off_and_knobs_exist():
    from memehound.config import DEFAULTS
    assert DEFAULTS["ghost"]["diamond_bag"] is False
    assert DEFAULTS["vault"] == {"floor_frac": 0.25, "floor_hours": 48}


def test_no_bag_when_flag_off(tmp_path):
    g = make_diamond(tmp_path, diamond_bag=False)
    ride_to_winner_close(g)
    assert g.pos["M"]["state"] == "closed"
    assert g.vault.bags == {}                       # everything sold, as before
    assert round(g.pos["M"]["banked"], 2) == 18.0   # 3.75 + 7.5*1.9


# -- bag creation: winners only, on the ladder's final trail close ------------

def test_winner_final_close_banks_80_and_vaults_20(tmp_path):
    g = make_diamond(tmp_path)
    ride_to_winner_close(g)
    p = g.pos["M"]
    assert p["state"] == "closed" and p["tokens"] == 0.0
    assert round(p["banked"], 2) == 15.15           # 3.75 + 6.0*1.9 (80%)
    b = g.vault.bags["M"]
    assert round(b["qty"], 6) == 1.5                # 20% of the remainder
    assert b["state"] == "held" and b["cost_usd"] == 0.0
    assert b["vault_price"] == 1.9 and b["entry_price"] == 1.0
    assert b["peak"] == 4.0
    assert b["mcap_at_vault"] == 800_000.0          # sticky mark-time mcap
    assert round(b["forgone_usd"], 2) == 2.85       # banked profit forgone
    evs = [r["ev"] for r in rows(tmp_path)]
    assert "vault-bag" in evs
    close = next(r for r in rows(tmp_path) if r["ev"] == "ladder-trail-close")
    assert close["bag_usd"] == 2.85


def test_loser_trail_close_never_bags(tmp_path):
    """Shallow bank + deep trail prints a small loser (3.75 + 7.5*0.74 =
    9.30 < 10 in): the diamond bag is for winners only."""
    g = make_diamond(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.5, now=1)                     # bank 3.75, peak 1.5
    g.on_price("M", 0.74, now=2)                    # <= 0.5*1.5: breach 1
    g.on_price("M", 0.74, now=3)                    # breach 2 -> close
    p = g.pos["M"]
    assert p["state"] == "closed"
    assert round(p["banked"], 2) == 9.30            # full sale, no bag
    assert g.vault.bags == {}


def test_mirror_close_and_dead_reap_never_bag(tmp_path):
    g = make_diamond(tmp_path)
    g.on_open("A", "A", 1.0, 10.0)
    g.on_price("A", 1.4, now=1)                     # never banked
    g.on_real_close("A", 1.3)                       # rug/abandon mirror
    assert g.pos["A"]["state"] == "closed"
    g.on_open("B", "B", 1.0, 10.0, now=1000.0)
    g.reap(now=1000.0 + 25 * 3600)                  # dead route
    assert g.pos["B"]["state"] == "closed"
    assert g.vault.bags == {}


def test_classic_policy_never_bags(tmp_path):
    """The classic trail already diamond-hands via its own moonbag; the
    vault belongs to the ladder's full-exit close only."""
    g = Ghost(Section({"ghost": {"enabled": True, "diamond_bag": True}}),
              str(tmp_path))
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 5.0, now=1)
    g.on_price("M", 2.9, now=2)                     # classic trail -> moonbag
    assert g.pos["M"]["state"] == "moonbag"
    assert g.vault.bags == {}


# -- persistence ---------------------------------------------------------------

def test_vault_survives_restart(tmp_path):
    g = make_diamond(tmp_path)
    ride_to_winner_close(g)
    g2 = make_diamond(tmp_path)                     # fresh process
    b = g2.vault.bags["M"]
    assert b["state"] == "held" and round(b["qty"], 6) == 1.5
    assert "M" in g2.pending_mints()                # still wants quotes


# -- vault sellers: only the floor (warden reflex tested with the warden) ------

def test_floor_books_dead_after_hours_below(tmp_path):
    g = make_diamond(tmp_path)
    ride_to_winner_close(g)                         # vault_price 1.9
    floor_s = 48 * 3600
    g.on_prices({"M": 0.40}, now=1000.0)            # < 0.25*1.9: clock starts
    assert g.vault.bags["M"]["below_since"] == 1000.0
    g.on_prices({"M": 0.50}, now=2000.0)            # reclaims: clock clears
    assert g.vault.bags["M"]["below_since"] is None
    g.on_prices({"M": 0.40}, now=3000.0)            # under again
    g.on_prices({"M": 0.40}, now=3000.0 + floor_s - 5)   # not yet 48h
    assert g.vault.bags["M"]["state"] == "held"
    g.on_prices({}, now=3000.0 + floor_s + 5)       # no quote needed: the
    b = g.vault.bags["M"]                           # clock-only sweep books
    assert b["state"] == "dead"
    assert round(b["realized_usd"], 2) == 0.60      # 1.5 * last_px 0.40
    assert "M" not in g.pending_mints()             # no more quote spend
    evs = [r["ev"] for r in rows(tmp_path)]
    assert "vault-floor-dead" in evs


def test_no_stop_no_maxhold_bag_rides_deep_drawdown(tmp_path):
    """A bag above the floor NEVER exits: -70% for a week is a hold (pool
    drains/authority games rarely happen above $500k mcap — bags ride)."""
    g = make_diamond(tmp_path)
    ride_to_winner_close(g)
    week = 7 * 24 * 3600
    g.on_prices({"M": 0.58}, now=1000.0)            # -69% but > 0.25*1.9
    g.on_prices({"M": 0.58}, now=1000.0 + week)
    assert g.vault.bags["M"]["state"] == "held"


# -- valuation + reporting ------------------------------------------------------

def test_sweep_reprices_bag_and_stats_surface_vault(tmp_path):
    g = make_diamond(tmp_path)
    ride_to_winner_close(g)
    g.on_prices({"M": 3.0}, now=100.0)              # best-effort re-price
    b = g.vault.bags["M"]
    assert b["last_px"] == 3.0 and b["peak"] == 4.0
    v = g.stats()["vault"]
    assert v["held"] == 1
    assert v["value_usd"] == 4.5                    # 1.5 * 3.0 marked
    assert v["forgone_usd"] == 2.85                 # the ticket's cost
    assert v["best"] == {"symbol": "M", "mint": "M", "value_usd": 4.5}


def test_revault_same_mint_merges_and_archives_dead(tmp_path):
    g = make_diamond(tmp_path)
    ride_to_winner_close(g)
    # real bot re-enters and wins again: second bag merges into the held one
    g.on_open("M", "M", 2.0, 10.0, now=50)
    g.on_price("M", 3.0, now=51)                    # bank
    g.on_price("M", 8.0, now=52)                    # peak
    g.on_price("M", 3.9, now=53)
    g.on_price("M", 3.9, now=54)                    # final close -> bag #2
    b = g.vault.bags["M"]
    assert b["state"] == "held" and b["qty"] > 1.5  # merged
    assert b["vault_price"] == 3.9                  # floor ref = newest print
