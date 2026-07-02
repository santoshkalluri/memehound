"""Scout grading integrity + cluster detection."""
from memehound import scout
from memehound.clusters import Clusters
from memehound.models import WalletEvent


def ev(side, mint, qty, sol, ts):
    return WalletEvent(wallet="W", side=side, mint=mint, token_amount=qty,
                       sol_amount=sol, sig="s", ts=ts)


def test_grade_profitable_roundtrip():
    events = [ev("BUY", "A", 1000, 1.0, 100), ev("SELL", "A", 1000, 2.0, 200)]
    g = scout.grade(events, "W")
    assert g.closed_trades == 1 and g.wins == 1
    assert abs(g.net_sol - 1.0) < 1e-9
    assert abs(g.best_multiple - 2.0) < 1e-9


def test_grade_airdrop_dump_attack_neutralized():
    """Buy dust, get 10x the stack by transfer, dump everything: proceeds from
    unmatched quantity must NOT count as trading profit."""
    events = [ev("BUY", "A", 100, 0.05, 100),
              ev("SELL", "A", 1100, 5.0, 200)]      # 11x the bought qty
    g = scout.grade(events, "W")
    # matched = 100 of 1100 sold -> proceeds scaled to ~0.4545 SOL
    assert g.net_sol < 0.5, g.net_sol
    assert g.best_multiple < 10.0


def test_grade_sells_without_buys_ignored():
    g = scout.grade([ev("SELL", "A", 500, 3.0, 100)], "W")
    assert g.closed_trades == 0 and g.net_sol == 0.0


def test_passes_bar(cfg):
    g = scout.grade([ev("BUY", m, 100, 0.5, i) for i, m in
                     enumerate("ABCD")] +
                    [ev("SELL", m, 100, 1.0, 10 + i) for i, m in
                     enumerate("ABCD")], "W")
    assert g.closed_trades == 4 and g.win_rate == 1.0
    assert scout.passes(g, cfg.scout)


def test_clusters_union_and_discount(tmp_path):
    c = Clusters(str(tmp_path / "c.json"))
    for m in ("m1", "m2"):
        for w in ("w1", "w2", "w3"):
            c.add_buy(w, m, 1000.0)
    assert c.same("w1", "w3")
    assert c.independent_count(["w1", "w2", "w3"]) == 1
    assert c.independent_count(["w1", "outsider"]) == 2
    # one co-buy alone does NOT link
    c2 = Clusters(str(tmp_path / "c2.json"))
    c2.add_buy("a", "mX", 1000.0)
    c2.add_buy("b", "mX", 1010.0)
    assert not c2.same("a", "b")


def test_clusters_persist_and_rebuild(tmp_path):
    path = str(tmp_path / "c.json")
    c = Clusters(path)
    for m in ("m1", "m2"):
        c.add_buy("a", m, 1000.0)
        c.add_buy("b", m, 1010.0)
    c.save(force=True)
    c2 = Clusters(path)
    assert c2.same("a", "b")
