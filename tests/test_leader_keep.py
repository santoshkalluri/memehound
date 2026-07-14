"""Leader-keep ghost policy (2026-07-14): a CLOCK exit (max-hold) on a copy
of a diamond-hands leader doesn't mirror-close the ghost while that leader
observably still holds. We leave when THEY sell >=50% of what we watched
them buy, on the ladder's own bank/trail, or the dead reap. Judgment exits
(stop-loss, rugs) always mirror; unknown/unobserved leaders never keep."""
import json

from memehound.config import Section
from memehound.ghost import Ghost


def make(tmp_path, **flags):
    return Ghost(Section({"ghost": {"enabled": True, "moonshot_ladder": True,
                                    "leader_keep": True, **flags}}),
                 str(tmp_path))


def rows(tmp_path):
    try:
        return [json.loads(ln) for ln in open(tmp_path / "ghost-ledger.jsonl")]
    except FileNotFoundError:
        return []


def open_copy(g, hands="diamond", leader_tokens=1000.0):
    g.on_open("M", "M", 1.0, 10.0, leader="LDR", hands=hands,
              leader_tokens=leader_tokens)
    return g.pos["M"]


def test_clock_exit_on_diamond_leader_keeps_riding(tmp_path):
    g = make(tmp_path)
    p = open_copy(g)
    g.on_price("M", 1.2, now=1)                    # unconfirmed (< 1.5x bank)
    g.on_real_close("M", 1.2, now=2, reason="max-hold")
    assert p["state"] == "open" and p["kept"]
    assert p["policy"] == "leader-keep"            # A/B scoreboard splits here
    evs = [r["ev"] for r in rows(tmp_path)]
    assert "leader-keep" in evs and "mirror-close" not in evs


def test_judgment_exits_always_mirror(tmp_path):
    g = make(tmp_path)
    p = open_copy(g)
    g.on_price("M", 1.2, now=1)
    g.on_real_close("M", 1.2, now=2, reason="stop-loss")
    assert p["state"] == "closed"
    assert rows(tmp_path)[-1]["ev"] == "mirror-close"


def test_paper_mid_or_unknown_leader_never_keeps(tmp_path):
    for hands in ("paper", "mid", ""):
        g = make(tmp_path / hands if hands else tmp_path / "unk")
        p = open_copy(g, hands=hands)
        g.on_price("M", 1.2, now=1)
        g.on_real_close("M", 1.2, now=2, reason="max-hold")
        assert p["state"] == "closed", hands


def test_unobserved_leader_buy_never_keeps(tmp_path):
    g = make(tmp_path)
    p = open_copy(g, leader_tokens=0.0)            # feed never showed the buy
    g.on_price("M", 1.2, now=1)
    g.on_real_close("M", 1.2, now=2, reason="max-hold")
    assert p["state"] == "closed"                  # never hold blind


def test_leader_exit_releases_kept_position(tmp_path):
    g = make(tmp_path)
    p = open_copy(g)
    g.on_price("M", 1.2, now=1)
    g.on_real_close("M", 1.2, now=2, reason="max-hold")
    assert p["kept"]
    g.on_leader_event("M", "LDR", "SELL", 300.0, now=3)   # 30% trim: still in
    assert p["state"] == "open"
    g.on_price("M", 1.4, now=4)
    g.on_leader_event("M", "LDR", "SELL", 250.0, now=5)   # 55% total: exited
    assert p["state"] == "closed"
    last = rows(tmp_path)[-1]
    assert last["ev"] == "leader-exit-close" and last["price"] == 1.4
    assert last["policy"] == "leader-keep"


def test_leader_already_exited_blocks_keep(tmp_path):
    g = make(tmp_path)
    p = open_copy(g)
    g.on_leader_event("M", "LDR", "SELL", 600.0, now=1)   # 60% before close
    g.on_price("M", 1.2, now=2)
    g.on_real_close("M", 1.2, now=3, reason="max-hold")
    assert p["state"] == "closed"


def test_kept_position_still_banks_and_trails(tmp_path):
    g = make(tmp_path)
    p = open_copy(g)
    g.on_price("M", 1.2, now=1)
    g.on_real_close("M", 1.2, now=2, reason="max-hold")
    g.on_price("M", 1.6, now=3)                    # ladder bank at +50%
    assert p["lb_done"] and p["banked"] > 0
    g.on_price("M", 0.7, now=4)                    # <=50% of peak, tick 1
    g.on_price("M", 0.7, now=5)                    # tick 2 confirms
    assert p["state"] == "closed"
    assert rows(tmp_path)[-1]["ev"] == "ladder-trail-close"
    assert rows(tmp_path)[-1]["policy"] == "leader-keep"


def test_flag_off_is_plain_ladder(tmp_path):
    g = make(tmp_path, leader_keep=False)
    p = open_copy(g)
    g.on_price("M", 1.2, now=1)
    g.on_real_close("M", 1.2, now=2, reason="max-hold")
    assert p["state"] == "closed"


def test_other_wallets_events_ignored(tmp_path):
    g = make(tmp_path)
    p = open_copy(g)
    g.on_leader_event("M", "SOMEONE_ELSE", "SELL", 9999.0, now=1)
    assert p["ldr_sold"] == 0.0
