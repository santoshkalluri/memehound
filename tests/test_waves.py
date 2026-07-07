"""Wave ranker + wave book: flood x traction x TG x freshness ranking,
one budgeted call request per pass with 12h dedupe, atomic exports,
book lookups honor expiry, word table stays bounded."""
import json
import time
from types import SimpleNamespace

from memehound.waves import (CALL_BAR, CALL_DEDUP_S, MAX_WORDS, WaveBook,
                             WaveRanker)

T0 = 1_000_000.0


def make(tmp_path):
    return WaveRanker(str(tmp_path), say=lambda *_: None)


def flood(r, word, n, t=T0, mint_prefix=""):
    for i in range(n):
        r.note([word], f"{mint_prefix}{word}{i}", now=t)


def launch(peak=0.0, marked=False):
    return SimpleNamespace(peak_sol=peak, marked=marked)


def test_ranking_orders_by_evidence(tmp_path):
    r = make(tmp_path)
    flood(r, "ansem", 100, T0)                       # flood + traction + tg
    flood(r, "wla", 40, T0)                          # flood only
    launches = {"ansem0": launch(peak=80)}
    rows = r.rank(launches, {"ansem1": "cto_signal"}, now=T0 + 60)
    assert [x["word"] for x in rows[:2]] == ["ansem", "wla"]
    top = rows[0]
    assert top["traction"] and top["tg"] and top["score"] >= CALL_BAR
    assert rows[1]["score"] < top["score"]


def test_queue_once_with_dedup_and_budget(tmp_path):
    r = make(tmp_path)
    flood(r, "ansem", 100, T0)
    flood(r, "bull", 100, T0)
    launches = {"ansem0": launch(peak=80), "bull0": launch(peak=80)}
    hot = {"ansem1": "x", "bull1": "x"}
    r.rank(launches, hot, now=T0 + 60)               # queues ONE (top) only
    q = [json.loads(l) for l in open(tmp_path / "agents" / "wave-queue.jsonl")]
    assert len(q) == 1
    r.rank(launches, hot, now=T0 + 120)              # second pass: next wave
    q = [json.loads(l) for l in open(tmp_path / "agents" / "wave-queue.jsonl")]
    assert len(q) == 2 and {x["word"] for x in q} == {"ansem", "bull"}
    r.rank(launches, hot, now=T0 + 180)              # both deduped now
    q = open(tmp_path / "agents" / "wave-queue.jsonl").read().splitlines()
    assert len(q) == 2
    r.queued_at["ansem"] = T0 - CALL_DEDUP_S - 1     # dedupe window expires
    r.words["ansem"]["last_t"] = T0 + 200            # keep the wave alive
    r.rank(launches, hot, now=T0 + 240)
    q = open(tmp_path / "agents" / "wave-queue.jsonl").read().splitlines()
    assert len(q) == 3


def test_below_bar_never_queues(tmp_path):
    r = make(tmp_path)
    flood(r, "meh", 12, T0)                          # small, no evidence
    r.rank({}, {}, now=T0 + 60)
    assert not (tmp_path / "agents" / "wave-queue.jsonl").exists()
    assert (tmp_path / "waves.json").exists()        # export always lands


def test_live_book_verdict_suppresses_requeue(tmp_path):
    r = make(tmp_path)
    (tmp_path / "wave-book.json").write_text(json.dumps(
        {"ansem": {"verdict": "real_theme", "confidence": 0.8,
                   "until": T0 + 9999}}))
    flood(r, "ansem", 100, T0)
    rows = r.rank({"ansem0": launch(peak=80)}, {"ansem1": "x"}, now=T0 + 60)
    assert rows[0]["verdict"] == "real_theme"
    assert not (tmp_path / "agents" / "wave-queue.jsonl").exists()


def test_book_expiry(tmp_path):
    p = tmp_path / "wave-book.json"
    p.write_text(json.dumps({"w": {"verdict": "spam", "until": T0 + 10}}))
    b = WaveBook(str(p))
    assert b.lookup("w", now=T0)["verdict"] == "spam"
    assert b.lookup("w", now=T0 + 11) is None
    assert b.lookup("missing", now=T0) is None


def test_word_table_bounded(tmp_path):
    r = make(tmp_path)
    for i in range(MAX_WORDS + 50):
        r.note([f"w{i}"], f"m{i}", now=T0 + i)
    assert len(r.words) <= MAX_WORDS + 1
