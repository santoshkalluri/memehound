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
