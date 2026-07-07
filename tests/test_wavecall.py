"""Wave-call runner: budget-off is inert, budget counts from the journal,
requests dedupe/expire, verdicts validate strictly, the book prunes on
write — and the model is always the pinned one, never a default."""
import json

from memehound.wavecall import parse_verdict, run_once

T0 = 1_783_500_000.0


def seed(tmp_path, word="ansem", t=T0):
    (tmp_path / "agents").mkdir(exist_ok=True)
    with open(tmp_path / "agents" / "wave-queue.jsonl", "a") as fh:
        fh.write(json.dumps({"t": t, "word": word, "score": 3.2, "n": 120,
                             "traction": True, "tg": True, "age_h": 1.1,
                             "members": ["m1", "m2"]}) + "\n")


def fake_runner(reply):
    calls = []
    def run(prompt, model):
        calls.append((prompt, model))
        return reply
    run.calls = calls
    return run


GOOD = ('noise before {"verdict": "real_theme", "confidence": 0.8,'
        '"thesis": "t", "bear_case": "b", "until_hours": 24} noise after')


def test_budget_zero_is_off(tmp_path):
    seed(tmp_path)
    r = fake_runner(GOOD)
    assert run_once(str(tmp_path), 0, "haiku", runner=r, now=T0 + 60
                    )["status"] == "off"
    assert r.calls == []


def test_call_writes_book_and_journal_with_pinned_model(tmp_path):
    seed(tmp_path)
    r = fake_runner(GOOD)
    out = run_once(str(tmp_path), 6, "haiku", runner=r, now=T0 + 60)
    assert out["status"] == "ok" and out["verdict"] == "real_theme"
    assert r.calls[0][1] == "haiku"                      # pinned model used
    book = json.load(open(tmp_path / "wave-book.json"))
    assert book["ansem"]["verdict"] == "real_theme"
    assert book["ansem"]["until"] == T0 + 60 + 24 * 3600
    j = [json.loads(l) for l in open(tmp_path / "agents" / "llm-journal.jsonl")]
    assert j[0]["ok"] and j[0]["model"] == "haiku"


def test_budget_counts_from_journal_and_word_dedupes(tmp_path):
    seed(tmp_path, "ansem")
    seed(tmp_path, "bull", t=T0 + 10)
    r = fake_runner(GOOD)
    assert run_once(str(tmp_path), 2, "haiku", runner=r, now=T0 + 60
                    )["word"] == "bull"                  # newest first
    assert run_once(str(tmp_path), 2, "haiku", runner=r, now=T0 + 120
                    )["word"] == "ansem"                 # bull called today
    out = run_once(str(tmp_path), 2, "haiku", runner=r, now=T0 + 180)
    assert out["status"] == "budget-spent"
    assert len(r.calls) == 2


def test_stale_requests_and_live_verdicts_skipped(tmp_path):
    seed(tmp_path, "old", t=T0 - 7 * 3600)               # past freshness
    r = fake_runner(GOOD)
    assert run_once(str(tmp_path), 6, "haiku", runner=r, now=T0
                    )["status"] == "no-eligible-request"
    seed(tmp_path, "ansem", t=T0)
    (tmp_path / "wave-book.json").write_text(json.dumps(
        {"ansem": {"verdict": "spam", "until": T0 + 9999}}))
    assert run_once(str(tmp_path), 6, "haiku", runner=r, now=T0 + 60
                    )["status"] == "no-eligible-request"


def test_unparseable_reply_journals_error_not_book(tmp_path):
    seed(tmp_path)
    r = fake_runner("I think this wave is probably real, maybe 80%?")
    out = run_once(str(tmp_path), 6, "haiku", runner=r, now=T0 + 60)
    assert out["status"] == "unparseable"
    assert not (tmp_path / "wave-book.json").exists()
    j = [json.loads(l) for l in open(tmp_path / "agents" / "llm-journal.jsonl")]
    assert j[0]["ok"] is False and "unparseable" in j[0]["error"]


def test_parse_verdict_strictness():
    assert parse_verdict(GOOD)["verdict"] == "real_theme"
    assert parse_verdict('{"verdict": "yolo", "confidence": 1}') is None
    assert parse_verdict("no json here") is None
    v = parse_verdict('{"verdict": "spam", "confidence": 7, "until_hours": 999}')
    assert v["confidence"] == 1.0 and v["until_hours"] == 72.0


def test_dry_run_never_calls_model(tmp_path):
    seed(tmp_path)
    r = fake_runner(GOOD)
    out = run_once(str(tmp_path), 6, "haiku", runner=r, now=T0 + 60,
                   dry_run=True)
    assert out["status"] == "dry-run" and "ansem" in out["prompt"]
    assert r.calls == []
