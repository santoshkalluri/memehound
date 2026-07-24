"""Ghost trader: the concentration policy simulated on mirrored entries.
Adds fire into strength only, free-roll banks the basis once (earlier on
thin pools), the trail leaves a moonbag, unconfirmed positions mirror the
real close, dead mints reap to zero — and disabled means inert."""
import json

from memehound.config import Section
from memehound.ghost import Ghost


def make(tmp_path, enabled=True):
    return Ghost(Section({"ghost": {"enabled": enabled}}), str(tmp_path))


def rows(tmp_path):
    try:
        return [json.loads(ln) for ln in open(tmp_path / "ghost-ledger.jsonl")]
    except FileNotFoundError:
        return []


def test_disabled_is_inert(tmp_path):
    g = make(tmp_path, enabled=False)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 5.0)
    assert g.pos == {} and rows(tmp_path) == []


def test_full_monster_sequence(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0, entry_liq=50_000)   # deep pool
    g.on_price("M", 1.8, now=1, cond=3)   # confirmed strength -> add $20 @1.8
    p = g.pos["M"]
    assert p["adds"] == 1 and p["invested"] == 30.0
    g.on_price("M", 2.1, now=2)     # free-roll: sell $30 basis @2.1
    assert p["freerolled"] and round(p["banked"], 2) == 30.0
    g.on_price("M", 3.2, now=3, cond=4)   # second leg -> add $30 @3.2
    assert p["adds"] == 2 and p["invested"] == 60.0
    g.on_price("M", 10.0, now=4)    # new peak, rides
    assert p["state"] == "open"
    g.on_price("M", 5.9, now=5)     # <= 0.6*peak -> trail close, moonbag left
    assert p["state"] == "moonbag"
    assert p["tokens"] > 0          # the forever bag
    pnl = p["banked"] - p["invested"]
    assert pnl > 0                  # banked run at 5.9 beats $60 in
    evs = [r["ev"] for r in rows(tmp_path)]
    assert evs == ["open", "add-1", "freeroll", "add-2", "trail-close"]


def test_thin_pool_freerolls_earlier(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0, entry_liq=5_000)    # thin
    g.on_price("M", 1.55, now=1)
    assert g.pos["M"]["freerolled"]                     # 1.5x bar, not 2x


def test_unconfirmed_mirrors_real_close(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.2, now=1)                         # never confirmed
    g.on_real_close("M", 0.7)
    p = g.pos["M"]
    assert p["state"] == "closed"
    assert round(p["banked"] - p["invested"], 2) == -3.0   # same -30% as real


def test_confirmed_ignores_real_close_and_keeps_riding(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 2.5, now=1)                         # confirmed + freerolled
    g.on_real_close("M", 2.0)                           # real bot bailed
    assert g.pos["M"]["state"] == "open"                # ghost rides on
    assert "M" in g.pending_mints()                     # still wants prices


def test_dead_reap_books_zero(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0, now=1000.0)
    g.reap(now=1000.0 + 25 * 3600)
    assert g.pos["M"]["state"] == "closed"
    assert g.pos["M"]["banked"] == 0.0


def test_state_survives_restart(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 2.5, now=1)
    g._save(999.0, force=True)
    g2 = make(tmp_path)
    assert g2.pos["M"]["freerolled"] is True


def test_adds_require_conditions_not_just_price(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 2.5, now=1)                   # price bar met, no conditions
    assert g.pos["M"]["adds"] == 0                # no add without evidence
    assert g.pos["M"]["freerolled"]               # safety still price-only
    g.on_price("M", 2.6, now=2, cond=3)           # conditions arrive -> add
    assert g.pos["M"]["adds"] == 1


def test_narrative_veto_blocks_adds(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 2.5, now=1, cond=5, veto=True)
    assert g.pos["M"]["adds"] == 0


def test_stale_conditions_expire(tmp_path):
    from memehound.ghost import COND_FRESH_S
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.2, now=1, cond=4)           # conditions noted early
    g.on_price("M", 2.5, now=1 + COND_FRESH_S + 5)   # reading long stale
    assert g.pos["M"]["adds"] == 0


def test_reentry_is_mirrored_not_dropped(tmp_path):
    """Audit finding #1: a closed record must not block the next real entry."""
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0, now=100)
    g.on_real_close("M", 0.8, now=200)
    assert g.pos["M"]["state"] == "closed"
    g.on_open("M", "M", 2.0, 10.0, now=300)         # real bot re-enters
    assert g.pos["M"]["state"] == "open" and g.pos["M"]["e"] == 2.0
    assert g.pos["M#100"]["state"] == "closed"      # history archived


def test_adds_never_fire_on_a_retrace(tmp_path):
    """Audit finding #4: 5x -> retrace to 3x must NOT trigger add-2."""
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.8, now=1, cond=4)             # add-1 at the highs
    g.on_price("M", 5.0, now=2, cond=4)             # peak (add-2 already? 5>=3
                                                    # and near peak -> fires)
    assert g.pos["M"]["adds"] == 2
    g2 = make(tmp_path / "b")
    g2.on_open("M", "M", 1.0, 10.0)
    g2.on_price("M", 1.8, now=1, cond=4)            # add-1
    g2.on_price("M", 5.0, now=2, cond=0)            # peak w/o conditions
    g2.on_price("M", 3.1, now=3, cond=4)            # retrace to 3.1 (62% of peak)
    assert g2.pos["M"]["adds"] == 1                 # no add into weakness


def test_moonbag_marks_to_market_and_dust_sweeps(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 5.0, now=1)                     # freeroll on the way up
    g.on_price("M", 2.9, now=2)                     # trail -> moonbag
    assert g.pos["M"]["state"] == "moonbag"
    s = g.stats()
    assert s["riding_usd"] > 0                      # tail counts, not zero
    g.on_price("M", 0.001, now=3)                   # bag decays to dust
    g.on_open("X", "X", 1.0, 10.0, now=3 + 7 * 3600)   # housekeep runs
    assert g.pos["M"]["state"] == "closed"
    evs = [r["ev"] for r in rows(tmp_path)]
    assert "dust-sweep" in evs


def test_on_prices_excludes_ladder_fed_mints(tmp_path):
    g = make(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_prices({"M": 9.9}, now=5, exclude={"M"})
    assert g.pos["M"]["peak"] == 1.0                # untouched
    g.on_prices({"M": 2.0}, now=6)
    assert g.pos["M"]["peak"] == 2.0


# --------------------------------------------------------- moonshot ladder
# Winner-study exit ladder (2026-07-11): bank 25% at +50% (50% on blow-off),
# trail the rest 50%-wide until 5x then 30%, 2-tick confirmation, full exit.

def make_moon(tmp_path):
    return Ghost(Section({"ghost": {"enabled": True,
                                    "moonshot_ladder": True}}), str(tmp_path))


def test_moonshot_flag_defaults_off(tmp_path):
    from memehound.config import DEFAULTS
    assert DEFAULTS["ghost"] == {"enabled": False, "moonshot_ladder": False,
                                 "stage_ladder": False,
                                 "diamond_bag": False, "leader_keep": False}
    g = Ghost(Section({"ghost": {"enabled": True}}), str(tmp_path))
    assert g.moonshot is False
    assert g.diamond is False


def test_ladder_banks_quarter_once_at_150(tmp_path):
    g = make_moon(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)                  # 10 tokens
    g.on_price("M", 1.5, now=1)
    p = g.pos["M"]
    assert round(p["tokens"], 6) == 7.5             # 25% banked, once
    assert round(p["banked"], 4) == 3.75
    g.on_price("M", 1.6, now=2)
    assert round(p["tokens"], 6) == 7.5             # no second bank
    row = next(r for r in rows(tmp_path) if r["ev"] == "ladder-bank")
    assert row["frac"] == 0.25 and row["blowoff"] is False


def test_ladder_blowoff_banks_half_and_trails_tight(tmp_path):
    g = make_moon(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.2, now=1, feats=(60_000.0, 0.5, 0.0))  # vol5 blow-off
    g.on_price("M", 1.5, now=2)                     # bank on fresh reading
    p = g.pos["M"]
    assert round(p["tokens"], 6) == 5.0             # 50% banked
    assert p["blowoff"] is True
    g.on_price("M", 2.0, now=3)                     # peak
    g.on_price("M", 1.45, now=4)                    # <= 0.75*peak: breach 1
    assert p["state"] == "open"
    g.on_price("M", 1.45, now=5)                    # breach 2 -> full exit
    assert p["state"] == "closed" and p["tokens"] == 0.0


def test_ladder_stale_feats_default_wide(tmp_path):
    from memehound.ghost import FEAT_FRESH_S
    g = make_moon(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.2, now=1, feats=(60_000.0, 0.5, 0.0))
    g.on_price("M", 1.5, now=1 + FEAT_FRESH_S + 5)  # reading long stale
    assert g.pos["M"]["blowoff"] is False           # wide path by default
    assert round(g.pos["M"]["tokens"], 6) == 7.5


def test_ladder_wide_trail_survives_elite_dip_then_tightens(tmp_path):
    """Elites dipped median 50% (febu: 91% mid-8.9x); classic 40% trail
    would eject them. Wide 50% holds, then 30% past 5x locks the run."""
    g = make_moon(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.5, now=1)                     # bank
    g.on_price("M", 4.0, now=2)                     # peak
    g.on_price("M", 2.1, now=3)                     # -47.5% dip: inside 50%
    g.on_price("M", 2.1, now=4)                     # (classic closes at 0.6)
    p = g.pos["M"]
    assert p["state"] == "open"                     # rode the shakeout
    g.on_price("M", 6.0, now=5)                     # reclaims: >= 5x tightens
    g.on_price("M", 4.1, now=6)                     # <= 0.70*peak: breach 1
    g.on_price("M", 4.1, now=7)                     # breach 2 -> full exit
    assert p["state"] == "closed" and p["tokens"] == 0.0
    row = next(r for r in rows(tmp_path) if r["ev"] == "ladder-trail-close")
    assert row["peak"] == 6.0 and row["keep"] == 0.70
    assert "banked" in row                          # capture-of-peak grading
    assert p["banked"] - p["invested"] > 0


def test_ladder_trail_needs_two_consecutive_ticks(tmp_path):
    g = make_moon(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.5, now=1)
    g.on_price("M", 4.0, now=2)
    g.on_price("M", 1.9, now=3)                     # spike below: breach 1
    g.on_price("M", 3.8, now=4)                     # reclaim clears it
    g.on_price("M", 1.9, now=5)                     # breach 1 again
    assert g.pos["M"]["state"] == "open"            # one tick never closes
    g.on_price("M", 1.9, now=6)
    assert g.pos["M"]["state"] == "closed"


def test_ladder_adds_capped_at_banked_proceeds(tmp_path):
    g = make_moon(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 1.5, now=1)                     # banked 3.75
    g.on_price("M", 1.8, now=2, cond=4)             # add-1 wants $20
    p = g.pos["M"]
    assert p["adds"] == 1
    assert round(p["invested"], 4) == 13.75         # capped at banked 3.75
    assert round(p["adds_spent"], 4) == 3.75


def test_ladder_mirror_close_bar_is_the_bank(tmp_path):
    g = make_moon(tmp_path)
    g.on_open("A", "A", 1.0, 10.0)
    g.on_price("A", 1.4, now=1)                     # never banked
    g.on_real_close("A", 1.3)
    assert g.pos["A"]["state"] == "closed"          # mirrors the real close
    g.on_open("B", "B", 1.0, 10.0)
    g.on_price("B", 1.6, now=2)                     # banked -> confirmed
    g.on_real_close("B", 1.2)
    assert g.pos["B"]["state"] == "open"            # ghost keeps riding


def test_ladder_position_finishes_under_entry_policy(tmp_path):
    """A flag flip mid-flight must not contaminate the A/B: classic
    positions reloaded under moonshot=true still exit classic."""
    g = make(tmp_path)                              # classic ghost
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 2.5, now=1)                     # freerolled (classic)
    g._save(999.0, force=True)
    g2 = make_moon(tmp_path)                        # restart, ladder ON
    g2.on_price("M", 5.0, now=2)
    g2.on_price("M", 2.9, now=3)                    # classic 0.6 trail fires
    p = g2.pos["M"]
    assert p["state"] == "moonbag"                  # classic exit, not ladder
    assert not any(r["ev"].startswith("ladder") for r in rows(tmp_path))


def test_ladder_no_exit_before_bank_besides_mirror(tmp_path):
    """Below +50% the ladder has no stop: a -40% mark just rides (the real
    book's mirror-close covers abandonment; reap covers dead routes)."""
    g = make_moon(tmp_path)
    g.on_open("M", "M", 1.0, 10.0)
    g.on_price("M", 0.6, now=1)
    g.on_price("M", 0.6, now=2)
    assert g.pos["M"]["state"] == "open"
