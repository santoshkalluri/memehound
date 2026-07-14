"""Hands grade: the HOLD temperament of a wallet (diamond/paper/mid).

Thresholds are deliberately conservative in both directions: patience must
be proven (a real bag, or a >=5x ride) and impatience must be a real record
(>=5 closed trades, best under 2x, zero bags) — a thin record is mid, and
mid never gets treated as diamond anywhere behavior keys off the grade."""
from memehound.models import WalletGrade
from memehound import scout


def g(**kw):
    return WalletGrade(wallet="W" + "1" * 40, **kw)


def test_diamond_by_bag():
    assert g(bags_held=1, closed_trades=20, best_multiple=1.1).hands == "diamond"


def test_diamond_by_multiple():
    assert g(best_multiple=5.0, closed_trades=3).hands == "diamond"


def test_paper_needs_a_real_record():
    assert g(closed_trades=5, best_multiple=1.4).hands == "paper"
    # thin record is mid, not paper
    assert g(closed_trades=4, best_multiple=1.4).hands == "mid"
    # a single bag redeems an otherwise papery record
    assert g(closed_trades=50, best_multiple=1.4, bags_held=1).hands == "diamond"


def test_mid_between_the_bars():
    assert g(closed_trades=10, best_multiple=3.0).hands == "mid"
    assert g().hands == "mid"


def test_hands_persisted_and_labeled():
    d = g(bags_held=2).as_dict()
    assert d["hands"] == "diamond"
    assert "💎" in scout.label_for(g(bags_held=2))
    assert "🧻" in scout.label_for(g(closed_trades=9, best_multiple=1.3))
    assert "💎" not in scout.label_for(g(closed_trades=9, best_multiple=3.0))


def test_hands_for_stored_rows():
    # fresh row: trusts the recorded value
    assert scout.hands_for({"hands": "paper"}) == "paper"
    # pre-2026-07-14 row: recomputes from fields
    assert scout.hands_for({"closed_trades": 8, "best_multiple": 11.4,
                            "bags_held": 0}) == "diamond"
    assert scout.hands_for({"closed_trades": 8, "best_multiple": 1.4}) == "paper"
    assert scout.hands_for({}) == "mid"
