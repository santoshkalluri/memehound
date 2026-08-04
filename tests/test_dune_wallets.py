"""Dune weekly wallet pull: parse, staleness, fail-safe, provenance."""
import json
import os
import time

import pytest

from memehound import dune_wallets as dw
from memehound.config import Section


W1 = "D9nXVPnxwvbG7x3dZ6ShUCrmdvCAgXnYVNuQRdx9Uaha"
W2 = "3ZtcDsSBWPFuv8esJNEJhs4wNNoJfGH9aKh66VroAXFT"
W3 = "8pS2mvakhK5FEo9SRZ4MQZEda6kL9uRUdBhi8cCx8FsF"


def _cfg(**over):
    base = {"dune": {"api_key": "k", "query_id": 5263787,
                     "finder_query_id": 4824738, "max_result_age_h": 24,
                     "min_wallets": 2, "poll_timeout_s": 5}}
    base["dune"].update(over)
    return Section(base)


def _result_body(wallets, age_h=1.0, total=None):
    ended = time.strftime("%Y-%m-%dT%H:%M:%S",
                          time.gmtime(time.time() - age_h * 3600))
    return {"execution_ended_at": ended + ".000Z",
            "state": "QUERY_STATE_COMPLETED",
            "result": {"rows": [{"wallet": w, "winrate": 61.2} for w in wallets],
                       "metadata": {"total_row_count": total or len(wallets)}}}


def _anchor(addr):
    """The query's live cell shape (verified 2026-08-04): HTML anchor with
    the address in BOTH href and text."""
    return (f"<a href=https://solscan.io/account/{addr} "
            f"target=_blank>{addr}</a>")


def test_extract_wallets_validates_and_dedupes():
    rows = [{"wallet": W1}, {"wallet": W2}, {"wallet": W1},       # dupe
            {"wallet": "not-a-wallet"}, {"wallet": ""}, {},       # junk
            {"wallet": "0x" + "a" * 40}]                          # EVM junk
    assert dw.extract_wallets(rows) == [W1, W2]


def test_extract_wallets_unwraps_html_anchor_cells():
    rows = [{"wallet": _anchor(W1)}, {"wallet": _anchor(W2)},
            {"wallet": _anchor(W1)},                              # dupe
            # href and text disagree -> ambiguous -> never counted
            {"wallet": f"<a href=https://solscan.io/account/{W2} "
                       f"target=_blank>{W3}</a>"}]
    assert dw.extract_wallets(rows) == [W1, W2]


def test_fresh_cached_result_is_free_path(tmp_path, monkeypatch):
    calls = []
    body = _result_body([W1, W2, W3], age_h=2.0)

    def fake_req(url, key, payload=None):
        calls.append(url)
        assert payload is None, "fresh cache must never trigger an execution"
        return body
    monkeypatch.setattr(dw, "_req", fake_req)
    s = dw.pull(_cfg(), str(tmp_path), log=lambda *_: None,
                _today="20260804")
    assert s["ok"] and s["wallets"] == 3
    assert "latest-cached" in s["mode"]
    archive = tmp_path / "dune-pulls" / "dune-20260804.txt"
    assert archive.exists()
    assert W2 in archive.read_text()
    drop = (tmp_path / "dune-wallets.txt").read_text()
    assert W1 in drop and drop.startswith("#")   # header kept/created
    log_rows = [json.loads(ln) for ln in
                (tmp_path / "dune-pulls" / "pull-log.jsonl").read_text()
                .splitlines()]
    assert log_rows[-1]["ok"] is True


def test_stale_cache_buys_exactly_one_execution(tmp_path, monkeypatch):
    stale = _result_body([W1, W2, W3], age_h=80.0)
    executions = []

    def fake_req(url, key, payload=None):
        if url.endswith("/execute"):
            executions.append(payload)
            assert payload == {"query_parameters": dw.QUERY_PARAMS}
            return {"execution_id": "EX1"}
        if "/execution/EX1/status" in url:
            return {"state": "QUERY_STATE_COMPLETED"}
        if "/execution/EX1/results" in url:
            return _result_body([W1, W2], age_h=0.0)
        return stale
    monkeypatch.setattr(dw, "_req", fake_req)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    s = dw.pull(_cfg(), str(tmp_path), log=lambda *_: None,
                _today="20260804")
    assert s["ok"] and s["mode"] == "executed (paid run)"
    assert len(executions) == 1


def test_tiny_result_refused_and_files_untouched(tmp_path, monkeypatch):
    drop = tmp_path / "dune-wallets.txt"
    drop.write_text("# header\n" + W3 + "\n")
    monkeypatch.setattr(dw, "_req",
                        lambda *a, **k: _result_body([W1], age_h=1.0))
    s = dw.pull(_cfg(min_wallets=20), str(tmp_path), log=lambda *_: None)
    assert not s["ok"] and "refused" in s["note"]
    assert drop.read_text() == "# header\n" + W3 + "\n"   # untouched


def test_api_error_is_caught_and_logged(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("HTTP 429 rate-limited")
    monkeypatch.setattr(dw, "_req", boom)
    s = dw.pull(_cfg(), str(tmp_path), log=lambda *_: None)
    assert not s["ok"] and "429" in s["note"]
    assert (tmp_path / "dune-pulls" / "pull-log.jsonl").exists()


def test_missing_key_refuses(tmp_path):
    s = dw.pull(_cfg(api_key=""), str(tmp_path), log=lambda *_: None)
    assert not s["ok"] and "api_key" in s["note"]


def test_first_via_survives_regrade(tmp_path):
    """Regression: `via` was last-writer-wins, destroying source provenance
    (the bug that made the Dune-vs-bot study unanswerable for a month)."""
    from memehound.scout import Store, WalletGrade

    store = Store(str(tmp_path))
    g = WalletGrade(wallet=W1)
    store.record(g, True, via="dune-20260804")
    assert store.graded[W1]["first_via"] == "dune-20260804"
    store.record(g, True, via="winner")          # bot re-finds it later
    assert store.graded[W1]["via"] == "winner"
    assert store.graded[W1]["first_via"] == "dune-20260804"
    # legacy rows without first_via inherit their old via on next regrade
    store.graded[W2] = {"at": 1.0, "via": "import", "passed": True}
    store.record(WalletGrade(wallet=W2), True, via="gmgn-smartmoney")
    assert store.graded[W2]["first_via"] == "import"


def test_result_age_parse():
    body = {"execution_ended_at": time.strftime(
        "%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(time.time() - 7200))}
    age = dw._result_age_h(body)
    assert age == pytest.approx(2.0, abs=0.1)
    assert dw._result_age_h({}) is None
