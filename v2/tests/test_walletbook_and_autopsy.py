import json

from v2.autopsy import autopsy, load_seen
from v2.walletbook import (ACTIVE_COPY, CIELO, DORMANT, GMGN_TG, INSIDER,
                           OPEN_THESIS, OWN_WS, REACTIVATED, WalletBook)

T0 = 1_783_400_000.0
DAY = 86400.0


# -- lazy labels ------------------------------------------------------------

def test_see_queues_label_once():
    book = WalletBook()
    book.see("W1", now=T0)
    book.see("W1", now=T0 + 5)
    assert book.next_to_label() == ["W1"]
    book.apply_labels("W1", now=T0 + 6, age_days=2.0, funding_class="burner",
                      funder="FUND1", tx_count=14)
    assert book.pending_labels == set()
    # immutable: a second pass cannot rewrite
    book.apply_labels("W1", funding_class="cex")
    assert book.get("W1")["labels"]["funding_class"] == "burner"


def test_insider_derivation_from_lineage():
    book = WalletBook()
    book.see("W1", now=T0)
    book.apply_labels("W1", funder="TREASURY_X")
    assert book.derive_insider("W1", tainted_funders={"TREASURY_X"})
    assert book.classify("W1", now=T0) == INSIDER
    # new evidence can clear it too
    assert not book.derive_insider("W1", tainted_funders=set())


# -- the four lanes (+ insider) ------------------------------------------------

def test_lane_classification():
    book = WalletBook()

    book.see("COPY", now=T0)
    book.note_trade("COPY", now=T0)
    book.note_grade("COPY", passed=True, net_sol=3.0, win_rate=0.6, closed=5,
                    now=T0)
    assert book.classify("COPY", now=T0 + DAY) == ACTIVE_COPY

    book.see("SLEEPER", now=T0 - 60 * DAY)
    book.note_trade("SLEEPER", now=T0 - 40 * DAY)
    assert book.classify("SLEEPER", now=T0) == DORMANT

    # woke up: prior trade 40d ago, new trade today
    book.note_trade("SLEEPER", now=T0)
    assert book.classify("SLEEPER", now=T0 + 3600) == REACTIVATED

    book.see("BUILDER", now=T0)
    book.get("BUILDER")["open_value_usd"] = 150_000.0
    assert book.classify("BUILDER", now=T0) == OPEN_THESIS


def test_note_trade_keeps_last_trade_newest_for_backfill():
    book = WalletBook()

    book.note_trade("W1", now=T0 + 100)
    book.note_trade("W1", now=T0 + 90)
    row = book.get("W1")
    assert row["last_trade_at"] == T0 + 100
    assert row["prev_trade_at"] == T0 + 90

    book.note_trade("W1", now=T0 + 110)
    assert row["last_trade_at"] == T0 + 110
    assert row["prev_trade_at"] == T0 + 100


# -- transport allocation: wallets earn bandwidth ----------------------------------

def test_allocation_priorities_and_caps():
    book = WalletBook()
    for i in range(60):                      # 60 graded copyable wallets
        w = f"C{i}"
        book.see(w, now=T0)
        book.note_trade(w, now=T0)
        book.note_grade(w, passed=True, net_sol=float(60 - i), win_rate=0.6,
                        closed=5, now=T0)
    book.see("INS", now=T0)
    book.apply_labels("INS", funder="BAD")
    book.derive_insider("INS", tainted_funders={"BAD"})

    assigned = book.allocate_transport(
        capacity={OWN_WS: 45, CIELO: 50, GMGN_TG: 2000}, now=T0 + 3600)
    assert len(assigned[OWN_WS]) == 45           # cap respected
    assert "C0" in assigned[OWN_WS]              # best edge gets fast lane
    assert book.get("C59")["transport"] in (CIELO, GMGN_TG)  # overflow demotes
    assert book.get("INS")["transport"] == GMGN_TG  # insiders never take copy bandwidth


def test_snapshot_roundtrip(tmp_path):
    path = str(tmp_path / "walletbook.jsonl")
    book = WalletBook()
    book.see("W1", now=T0)
    book.apply_labels("W1", age_days=1.0)
    book.see("W2", now=T0)                       # still unlabeled
    book.save(path)
    loaded = WalletBook.load(path)
    assert loaded.get("W1")["labels"]["age_days"] == 1.0
    assert loaded.pending_labels == {"W2"}       # queue survives restart


# -- autopsy ---------------------------------------------------------------------

def test_autopsy_recall_and_miss_reasons(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "launches.jsonl").write_text(
        json.dumps({"mint": "SEEN1", "t0": T0, "outcome": "faded"}) + "\n")
    (data / "decisions.jsonl").write_text(
        json.dumps({"mint": "SEEN2", "ts": T0 + 100, "kind": "candidate",
                    "decision": "reject:low-liquidity"}) + "\n")

    seen = load_seen(str(data))
    gainers = [{"mint": "SEEN1", "symbol": "A", "chg_h24": 900.0},
               {"mint": "SEEN2", "symbol": "B", "chg_h24": 400.0},
               {"mint": "GHOST", "symbol": "C", "chg_h24": 4000.0}]
    report = autopsy(gainers, seen, now=T0 + 7200)

    assert report["recall"] == round(2 / 3, 3)
    rows = {r["mint"]: r for r in report["rows"]}
    assert rows["SEEN1"]["seen"] and rows["SEEN1"]["lead_time_h"] == 2.0
    assert rows["SEEN2"]["last_decision"] == "reject:low-liquidity"
    assert not rows["GHOST"]["seen"] and "non-pump" in rows["GHOST"]["missing_door"]
