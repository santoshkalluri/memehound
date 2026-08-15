"""kolbook honest grading — the accounting-audit D0 repairs.

D0c: the export graded tiers on a guessed 1.6MB tail (~1.9% of the scored
file); now the WHOLE file counts, incrementally. D0a: one observation per
handle x mint, zero≠death labels, clean-window grading. D0b: tiers anchor
to the measured base rate and consult the median — the fixed 0.15 bar sat
below base and produced an inverted book (every free pass lost money while
the faded handle outscored them all).
"""
import json

from memehound.kolbook import CLEAN_T0, KolBook, honest_x60
from memehound.trader import Shadow

NOW = CLEAN_T0 + 5 * 86400.0
T0 = CLEAN_T0 + 1000.0


def _mark(kol, mint, t0, p0=1.0, p60=None, outcomes=None):
    m = {"mint": mint, "symbol": "s", "kind": "kol-call", "t0": t0,
         "p0": p0, "p15": None, "p60": p60, "p240": None, "f": {"kol": kol}}
    if outcomes is not None:
        m["outcomes"] = outcomes
    return m


def _write(path, rows, mode="w"):
    with open(path, mode, encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _book(tmp_path):
    return KolBook(str(tmp_path / "none.db"), str(tmp_path))


DEAD_META = {"p60": {"status": "dead", "source": "jupiter-route",
                     "reason": "verified-no-route"}}


# ------------------------------------------------------------ labels

def test_honest_x60_zero_is_not_death():
    # legacy zero: no provenance -> no observation (the old truthiness
    # test dropped it, which silently conflated corpse with unmeasured)
    assert honest_x60(_mark("k", "m", T0, p60=0.0)) is None
    # verified dead -> a real 0x miss
    assert honest_x60(_mark("k", "m", T0, p60=0.0,
                            outcomes=DEAD_META)) == 0.0
    # dead WITHOUT router provenance -> still no observation
    bad = {"p60": {"status": "dead", "source": "cache", "reason": "gone"}}
    assert honest_x60(_mark("k", "m", T0, p60=0.0, outcomes=bad)) is None
    # priced -> the multiple; pending -> nothing
    assert honest_x60(_mark("k", "m", T0, p0=2.0, p60=1.0)) == 0.5
    assert honest_x60(_mark("k", "m", T0, p60=None)) is None
    # no valid p0 -> nothing to divide by
    assert honest_x60(_mark("k", "m", T0, p0=0.0, p60=2.0)) is None


def test_rank_counts_verified_dead_as_miss(tmp_path):
    book = _book(tmp_path)
    rows = [_mark("k", f"m{i}", T0 + i, p60=2.0) for i in range(3)]
    rows += [_mark("k", f"d{i}", T0 + i, p60=0.0,
                   outcomes=DEAD_META) for i in range(3)]
    rows.append(_mark("k", "z", T0, p60=0.0))          # legacy zero
    _write(book.scored_path, rows)
    out = book.rank(Shadow(), NOW)
    row = next(h for h in out["handles"] if h["handle"] == "k")
    assert row["n"] == 6                # 3 hits + 3 verified deaths
    assert row["hit60"] == 0.5          # legacy zero is NOT a 7th miss
    assert out["unscored_calls"] == 1


# ------------------------------------------------------------ full read

def test_reads_the_whole_scored_file_not_a_guessed_tail(tmp_path):
    book = _book(tmp_path)
    early = [_mark("earlybird", "E" * 40, T0, p60=3.0)]
    pad = " " * 260
    filler = [{"kind": "launch", "mint": f"f{i}", "t0": T0 + i, "pad": pad}
              for i in range(9000)]     # ~2.6MB behind the early row
    _write(book.scored_path, early + filler)
    out = book.rank(Shadow(), NOW)
    assert [h["handle"] for h in out["handles"]] == ["earlybird"]
    assert out["scored_calls"] == 1


def test_incremental_cursor_appends_and_truncation_resets(tmp_path):
    book = _book(tmp_path)
    _write(book.scored_path, [_mark("k", "a" * 40, T0, p60=2.0)])
    assert book.rank(Shadow(), NOW)["scored_calls"] == 1
    _write(book.scored_path, [_mark("k", "b" * 40, T0 + 60, p60=0.5)],
           mode="a")
    row = next(h for h in book.rank(Shadow(), NOW)["handles"]
               if h["handle"] == "k")
    assert row["n"] == 2                # the append was picked up
    with open(book.scored_path, "w", encoding="utf-8"):
        pass                            # rotation/truncation
    assert book.rank(Shadow(), NOW)["scored_calls"] == 0


def test_torn_tail_line_waits_for_the_newline(tmp_path):
    book = _book(tmp_path)
    _write(book.scored_path, [_mark("k", "a" * 40, T0, p60=2.0)])
    with open(book.scored_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_mark("k", "b" * 40, T0 + 60, p60=2.0)))
    assert book.rank(Shadow(), NOW)["scored_calls"] == 1
    with open(book.scored_path, "a", encoding="utf-8") as fh:
        fh.write("\n")                  # the writer finishes the line
    assert book.rank(Shadow(), NOW)["scored_calls"] == 2


# ------------------------------------------------------------ identity

def test_first_call_per_handle_mint_owns_the_pair(tmp_path):
    book = _book(tmp_path)
    mint = "a" * 40
    _write(book.scored_path, [
        _mark("k", mint, T0, p60=0.5),          # the first call: a miss
        _mark("k", mint, T0 + 7200, p60=5.0),   # re-call after the pump
    ])
    out = book.rank(Shadow(), NOW)
    row = next(h for h in out["handles"] if h["handle"] == "k")
    assert row["n"] == 1 and row["hit60"] == 0.0


def test_reexport_of_same_mark_refreshes_outcome(tmp_path):
    book = _book(tmp_path)
    mint = "a" * 40
    _write(book.scored_path, [_mark("k", mint, T0, p60=None)])
    assert book.rank(Shadow(), NOW)["scored_calls"] == 0
    _write(book.scored_path, [_mark("k", mint, T0, p60=2.0)], mode="a")
    out = book.rank(Shadow(), NOW)
    assert out["scored_calls"] == 1     # same t0: fuller checkpoints win
    assert next(h for h in out["handles"])["hit60"] == 1.0


def test_pre_clean_window_rows_do_not_grade(tmp_path):
    book = _book(tmp_path)
    _write(book.scored_path,
           [_mark("old", "a" * 40, CLEAN_T0 - 60, p60=9.0)])
    out = book.rank(Shadow(), NOW)
    assert out["handles"] == [] and out["scored_calls"] == 0
    assert out["window_start"] == CLEAN_T0


def test_ram_marks_are_not_mutated(tmp_path):
    book = _book(tmp_path)
    sh = Shadow()
    m = _mark("k", "a" * 40, T0, p60=2.0)
    sh.marks.append(m)
    book.rank(sh, NOW)
    assert "outcomes" not in m          # grading never normalizes RAM rows


# ------------------------------------------------------------ tiers

def test_tiers_anchor_to_base_no_more_free_pass_below_average(tmp_path):
    book = _book(tmp_path)
    rows = []
    for i in range(5):                  # winkol 4/5, median +100
        rows.append(_mark("winkol", f"w{i}", T0 + i,
                          p60=2.0 if i else 0.5))
    for i in range(5):                  # midkol 1/5 = 0.2 — the old fixed
        rows.append(_mark("midkol", f"m{i}", T0 + i,     # 0.15 bar gave
                          p60=2.0 if i == 0 else 0.5))   # this a FREE PASS
    for i in range(5):                  # deadkol 0/5
        rows.append(_mark("deadkol", f"d{i}", T0 + i, p60=0.5))
    _write(book.scored_path, rows)
    out = book.rank(Shadow(), NOW)
    assert out["base_hit60"] == round(5 / 15, 3)
    assert out["free_pass"] == ["winkol"]
    assert "midkol" in out["fade"]      # below base = fade, 0.2 > 0.15
    assert "deadkol" in out["fade"]


def test_free_pass_requires_positive_median(tmp_path):
    book = _book(tmp_path)
    rows = []
    for i, x in enumerate([1.5, 1.5, 1.5, 0.1, 0.1, 0.1]):
        rows.append(_mark("negmed", f"n{i}", T0 + i, p60=x))
    for i in range(6):
        rows.append(_mark("lowkol", f"l{i}", T0 + i, p60=0.5))
    _write(book.scored_path, rows)
    out = book.rank(Shadow(), NOW)
    neg = next(h for h in out["handles"] if h["handle"] == "negmed")
    assert neg["hit60"] == 0.5 and neg["med60_pct"] < 0
    assert out["free_pass"] == []       # hits the lift bar, loses money
    assert "lowkol" in out["fade"]


def test_true_median_even_n(tmp_path):
    book = _book(tmp_path)
    _write(book.scored_path, [
        _mark("k", "a" * 40, T0, p60=1.0),      # +0%
        _mark("k", "b" * 40, T0 + 1, p60=2.0),  # +100%
    ])
    row = next(h for h in book.rank(Shadow(), NOW)["handles"])
    assert row["med60_pct"] == 50.0     # not the upper middle (+100)
