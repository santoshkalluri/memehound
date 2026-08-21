import json
import time

import pytest

from memehound.models import Token
from memehound.trader import Shadow
from memehound.shadow_outcomes import (
    DEAD, PRICED, UNKNOWN, mark_terminal, normalize_mark,
    outcome_status, set_outcome,
)


def mark(**overrides):
    row = {"mint": "M", "t0": 100.0, "p0": 1.0,
           "p15": None, "p60": None, "p240": None, "f": {}}
    row.update(overrides)
    return row


def tok(mint):
    return Token(mint=mint, symbol=mint, price_usd=1.0)


def read(path):
    return [json.loads(line) for line in path.open()]


def test_legacy_positive_is_priced_and_legacy_zero_is_unknown():
    row = normalize_mark(mark(p15=2.0, p60=0.0))
    assert outcome_status(row, "p15") == PRICED
    assert row["p15"] == 2.0
    assert outcome_status(row, "p60") == UNKNOWN
    assert row["p60"] is None


def test_non_dict_outcomes_is_replaced_before_normalizing():
    row = normalize_mark(mark(p60=2.0, outcomes=[]))
    assert isinstance(row["outcomes"], dict)
    assert outcome_status(row, "p60") == PRICED


def test_legacy_numeric_string_zero_is_unknown():
    row = normalize_mark(mark(p60="0"))
    assert outcome_status(row, "p60") == UNKNOWN
    assert row["p60"] is None
    assert row["outcomes"]["p60"]["reason"] == "unverified-zero"


def test_explicit_verified_dead_survives_normalization():
    row = mark(p60=0.0, outcomes={
        "p60": {"status": DEAD, "source": "jupiter-route",
                "observed_at": 200.0, "reason": "verified-no-route"}})
    normalize_mark(row)
    assert outcome_status(row, "p60") == DEAD
    assert row["p60"] == 0.0


def test_invalid_restored_dead_metadata_is_unknown():
    row = mark(p60=0.0, outcomes={
        "p60": {"status": DEAD, "source": "not-a-route-verdict",
                "observed_at": 200.0, "reason": "verified-no-route"}})
    normalize_mark(row)
    assert outcome_status(row, "p60") == UNKNOWN
    assert row["p60"] is None
    assert row["outcomes"]["p60"]["reason"] == "unverified-dead"


def test_dead_outcome_requires_exact_router_provenance():
    row = mark(p15=2.0, p60=0.0)
    before = json.loads(json.dumps(row))
    with pytest.raises(ValueError):
        set_outcome(row, "p60", DEAD, source="not-a-route-verdict",
                    observed_at=3700.0, reason="verified-no-route")
    assert row == before
    with pytest.raises(ValueError):
        set_outcome(row, "p60", DEAD, source="jupiter-route",
                    observed_at=3700.0)
    assert row == before


def test_terminal_mark_allows_unknown_but_not_pending():
    row = normalize_mark(mark())
    set_outcome(row, "p15", PRICED, price=1.2, source="price-v3",
                observed_at=1000.0)
    set_outcome(row, "p60", DEAD, source="jupiter-route",
                observed_at=3700.0, reason="verified-no-route")
    assert not mark_terminal(row)
    set_outcome(row, "p240", UNKNOWN, source="gmgn-kline",
                observed_at=14500.0, reason="no-nearby-candle")
    assert mark_terminal(row)


def test_price_v3_absence_finishes_unknown_not_dead(tmp_path):
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    sh.mark("fresh-green", tok("MISSED"),
            observed_at=time.time() - 5 * 3600)
    sh.fill({"OTHER": 1.0}, attempted_mints={"MISSED"},
            source="jupiter-price-v3", observed_at=time.time())
    row = sh.marks[0]
    assert row["p240"] is None
    assert row["outcomes"]["p240"]["status"] == "unknown"


def test_verified_router_no_route_is_a_real_zero(tmp_path):
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    observed_at = time.time()
    sh.mark("fresh-green", tok("DEAD"),
            observed_at=observed_at - 4 * 3600)
    sh.fill({}, attempted_mints={"DEAD"}, dead_mints={"DEAD"},
            source="jupiter-route", observed_at=observed_at)
    row = read(tmp_path / "shadow-scored.jsonl")[0]
    assert row["p240"] == 0.0
    assert row["outcomes"]["p240"]["status"] == "dead"


def test_invalid_fill_dead_source_rejects_before_mutating_mark(tmp_path):
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    observed_at = time.time()
    sh.mark("fresh-green", tok("DEAD"),
            observed_at=observed_at - 4 * 3600)
    with pytest.raises(ValueError):
        sh.fill({}, dead_mints={"DEAD"}, source="not-a-route-verdict",
                observed_at=observed_at)
    assert all(outcome_status(sh.marks[0], key) == "pending"
               for key in ("p15", "p60", "p240"))


def test_unattempted_provider_outage_stays_pending(tmp_path):
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    observed_at = time.time()
    sh.mark("fresh-green", tok("OUTAGE"),
            observed_at=observed_at - 15 * 60)
    changed = sh.fill({}, attempted_mints=set(),
                      source="jupiter-price-v3", observed_at=observed_at)
    assert changed == 0
    assert sh.marks[0]["outcomes"]["p15"]["status"] == "pending"


def test_attempted_malformed_price_becomes_unknown_without_crashing(tmp_path):
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    sh.mark("fresh-green", tok("BAD"),
            observed_at=time.time() - 5 * 3600)
    changed = sh.fill({"BAD": float("nan")}, attempted_mints={"BAD"},
                      source="jupiter-price-v3", observed_at=time.time())
    assert changed == 3
    assert sh.marks[0]["outcomes"]["p240"]["status"] == "unknown"


def test_late_current_price_cannot_backdate_old_checkpoints(tmp_path):
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    observed_at = time.time()
    sh.mark("fresh-green", tok("LATE"),
            observed_at=observed_at - 4 * 3600)
    sh.fill({"LATE": 5.0}, attempted_mints={"LATE"},
            source="jupiter-price-v3", observed_at=observed_at)
    row = sh.marks[0]
    assert row["outcomes"]["p15"]["status"] == "unknown"
    assert row["outcomes"]["p60"]["status"] == "unknown"
    assert row["outcomes"]["p240"]["status"] == "priced"
    assert row["p240"] == 5.0
