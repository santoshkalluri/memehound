"""Narrative digest: the archive reader survives a torn gzip member, the
aggregate ranks by distinct handles and parks majors in a macro line, the
packet stays under 10 KB, the model reply is validated strictly (a bad
reply = the raw table, never invented prose), the daily budget refuses the
run past it, disabled refuses, and dry-run writes nothing anywhere. The
model is always a fake here — `claude -p` is never called from a test."""
import gzip
import json
import os
import time

import pytest

from memehound.narrative_digest import (
    MAX_PACKET_KB, aggregate, archive_paths, build_packet, iter_gzip_rows,
    parse_digest, run_once)

T0 = 1_788_640_000.0                     # 2026-09-05 ~04:26 UTC
MONTH = time.strftime("%Y%m", time.gmtime(T0))


def row(t, sym, handle, chain="robinhood", mcap="1000000", text="hello",
        mint="0xabc"):
    return {"t": t, "symbol": sym, "screen_name": handle,
            "token_chain": chain, "token_market_cap": mcap,
            "content_text": text, "mint": mint, "tweet_id": str(int(t))}


def write_archive(path, members, corrupt=None):
    """Concatenated gzip members like x_permanent writes; `corrupt` picks
    one member whose deflate bytes get flipped mid-stream."""
    blobs = []
    for i, rows in enumerate(members):
        raw = b"".join(json.dumps(r).encode() + b"\n" for r in rows)
        blob = gzip.compress(raw)
        if i == corrupt:
            b = bytearray(blob)
            mid = len(b) // 2
            for j in range(mid, mid + 8):
                b[j] ^= 0xFF
            blob = bytes(b)
        blobs.append(blob)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"".join(blobs))


def fake_runner(reply, cost=0.0123, tin=1500, tout=300):
    calls = []

    def run(prompt, model):
        calls.append((prompt, model))
        return {"text": reply, "cost_usd": cost, "tokens_in": tin,
                "tokens_out": tout}
    run.calls = calls
    return run


def seed_data(tmp_path, rows=None):
    data = tmp_path / "data"
    rows = rows if rows is not None else [
        row(T0 - 3000, "PONS", "a", text="pons is the meta"),
        row(T0 - 2900, "PONS", "b"),
        row(T0 - 2800, "PONS", "c"),
        row(T0 - 2700, "ZCAT", "a", chain="sol", mcap="250000"),
        row(T0 - 2600, "ZCAT", "d", chain="sol", mcap="260000"),
        row(T0 - 2500, "BTC", "a", chain="eth"),
    ]
    write_archive(str(data / "x-permanent" / f"{MONTH}.jsonl.gz"),
                  [rows[:3], rows[3:]])
    return str(data)


GOOD = json.dumps({
    "meta": "Tokenized stocks on Robinhood Chain dominate.",
    "stories": [
        {"symbol": "PONS", "chain": "robinhood", "mcap_now_usd": 1000000,
         "story": "The stock-meme flagship.", "why_now": "Handles pile in.",
         "stage": "crowded", "crew_pushed": False},
        {"symbol": "zcat", "chain": "sol", "mcap_now_usd": None,
         "story": "A cat on Solana.", "why_now": "Two handles.",
         "stage": "birth", "crew_pushed": True},
    ],
    "solana_angle": "ZCAT is the only Solana name with more than one handle.",
    "warnings": ["Crew handles push ZCAT."],
})


# ---------------------------------------------------------------- reader
def test_reader_resyncs_past_a_corrupt_member(tmp_path):
    path = str(tmp_path / "x.jsonl.gz")
    members = [[row(T0 + i, "A", f"h{i}") for i in range(3)],
               [row(T0 + 10 + i, "B", f"h{i}") for i in range(3)],
               [row(T0 + 20 + i, "C", f"h{i}") for i in range(3)]]
    write_archive(path, members, corrupt=1)
    with pytest.raises(Exception):            # the fixture really is torn
        gzip.decompress(open(path, "rb").read())
    got = list(iter_gzip_rows(path))
    syms = [r["symbol"] for r in got]
    assert syms.count("A") == 3
    assert syms.count("C") == 3               # rows AFTER the torn member
    assert [r["t"] for r in got if r["symbol"] == "C"] == [T0 + 20, T0 + 21,
                                                            T0 + 22]


def test_reader_reads_every_member_of_a_clean_file(tmp_path):
    path = str(tmp_path / "x.jsonl.gz")
    write_archive(path, [[row(T0 + i, "A", "h")] for i in range(50)])
    assert len(list(iter_gzip_rows(path))) == 50


def test_archive_paths_span_the_month_boundary(tmp_path):
    data = tmp_path / "data"
    (data / "x-permanent").mkdir(parents=True)
    for name in ("202608.jsonl.gz", "202609.jsonl.gz", "202607.jsonl.gz"):
        (data / "x-permanent" / name).write_bytes(b"")
    sep1 = 1_788_220_800.0                    # 2026-09-01 00:00 UTC
    got = archive_paths(str(data), sep1 - 3 * 3600, sep1 + 3600)
    assert [os.path.basename(p) for p in got] == ["202608.jsonl.gz",
                                                  "202609.jsonl.gz"]
    got = archive_paths(str(data), sep1 + 3600, sep1 + 7200)
    assert [os.path.basename(p) for p in got] == ["202609.jsonl.gz"]


# ---------------------------------------------------------------- aggregate
def test_aggregate_ranks_by_distinct_handles_and_routes_majors():
    rows = [
        row(T0 + 5, "pons", "A", text="late post", mcap="2000000"),
        row(T0 + 1, "PONS", "a", text="first post https://x.com/z ok"),
        row(T0 + 2, "PONS", "b", mcap="0"),
        row(T0 + 3, "PONS", "c", mcap="1.5e61"),
        row(T0 + 4, "PONS", "d", chain="sol", mcap="2000000", text=""),
        row(T0 + 1, "SPAM", "s", text="x" * 500),
        *[row(T0 + 10 + i, "SPAM", "s") for i in range(20)],
        row(T0 + 1, "BTC", "a"), row(T0 + 2, "btc", "b"),
        row(T0 + 1, "SOL", "a", chain="sol"),
        row(T0 + 1, "?", "z"), row(T0 + 1, "", "z"),
    ]
    agg = aggregate(rows)
    coins = agg["coins"]
    assert [c["symbol"] for c in coins] == ["PONS", "SPAM"]
    pons = coins[0]
    assert pons["handles"] == 4 and pons["posts"] == 5     # A == a
    assert pons["chain"] == "robinhood"
    assert pons["chains"] == {"robinhood": 4, "sol": 1}
    assert pons["first_seen"] == T0 + 1
    assert pons["mcap_min"] == 1000000.0 and pons["mcap_max"] == 2000000.0
    assert pons["mcap_last"] == 2000000.0
    # earliest first, one per handle (A == a dropped), text-less d dropped
    assert [s["handle"] for s in pons["samples"]] == ["a", "b", "c"]
    assert pons["samples"][0]["text"] == "first post ok"          # URL gone
    assert len(coins[1]["samples"][0]["text"]) == 200
    assert coins[1]["handles"] == 1 and coins[1]["posts"] == 21
    assert set(agg["macro"]) == {"BTC", "SOL"}
    assert agg["macro"]["BTC"] == {"handles": 2, "posts": 2}
    assert agg["rows"] == len(rows) and agg["handles"] == 5   # a/A b c d s
    assert agg["chain_mix"]["robinhood"] > agg["chain_mix"]["sol"]


def test_mcap_stats_follow_the_most_posted_contract_not_the_twin():
    # 2026-09-05 dry-run: a $4k Solana STONK merged with the $94M Robinhood
    # STONK and the model wrote "crashed 99.9%". Never again.
    rows = [row(T0 + 1, "STONK", "a", chain="robinhood", mcap="90000000",
                mint="0xrh"),
            row(T0 + 2, "STONK", "b", chain="robinhood", mcap="94000000",
                mint="0xrh"),
            row(T0 + 3, "STONK", "c", chain="sol", mcap="4000", mint="So1"),
            row(T0 + 4, "STONK", "d", chain="robinhood", mcap="92000000",
                mint="0xrh")]
    c = aggregate(rows)["coins"][0]
    assert c["mint"] == "0xrh" and c["mints"] == 2 and c["chain"] == "robinhood"
    assert (c["mcap_min"], c["mcap_max"], c["mcap_last"]) == (
        90000000.0, 94000000.0, 92000000.0)
    assert c["chains"] == {"robinhood": 3, "sol": 1}
    packet = build_packet({"coins": [c], "macro": {}, "rows": 4,
                           "handles": 4, "chain_mix": {}}, set(), T0, 6)
    assert packet["coins"][0]["contracts"] == 2
    assert packet["coins"][0]["mcap_min_usd"] == 90000000.0


def test_packet_fits_ten_kb_with_a_wordy_feed():
    rows = []
    for i in range(60):
        for h in range(12):
            rows.append(row(T0 + i * 10 + h, f"COIN{i}", f"h{h}_{i}",
                            text=f"coin {i} " * 40))
    agg = aggregate(rows)
    crew = {f"h{h}_{i}" for i in range(60) for h in range(3)}
    packet = build_packet(agg, crew, now=T0 + 1000, hours=6)
    raw = json.dumps(packet, ensure_ascii=False).encode("utf-8")
    assert len(raw) <= MAX_PACKET_KB * 1024
    assert len(packet["coins"]) >= 10
    assert packet["coins"][0]["crew_handles"] == 3
    assert "samples" in packet["coins"][0]


# ---------------------------------------------------------------- validation
def test_parse_digest_is_strict():
    known = {"PONS", "ZCAT"}
    d = parse_digest("preamble " + GOOD + " trailer", known)
    assert d["meta"].startswith("Tokenized")
    assert [s["symbol"] for s in d["stories"]] == ["PONS", "ZCAT"]
    assert d["stories"][1]["crew_pushed"] is True
    assert d["warnings"] == ["Crew handles push ZCAT."]
    bad = json.loads(GOOD)
    bad["stories"][0]["stage"] = "mooning"
    assert parse_digest(json.dumps(bad), known) is None
    bad = json.loads(GOOD)
    bad["stories"][0]["symbol"] = "GHOST"          # not in the packet
    assert parse_digest(json.dumps(bad), known) is None
    bad = json.loads(GOOD)
    bad["stories"][0]["crew_pushed"] = "yes"
    assert parse_digest(json.dumps(bad), known) is None
    bad = json.loads(GOOD)
    del bad["meta"]
    assert parse_digest(json.dumps(bad), known) is None
    bad = json.loads(GOOD)
    bad["stories"] = bad["stories"] * 5            # 10 > max 8
    assert parse_digest(json.dumps(bad), known) is None
    assert parse_digest("The feed is mostly PONS today.", known) is None
    assert parse_digest("", known) is None
    assert parse_digest('{"meta": "x", "stories": "none"}', known) is None


# ---------------------------------------------------------------- run_once
def _journal(data):
    p = os.path.join(data, "agents", "llm-journal.jsonl")
    if not os.path.exists(p):
        return []
    return [json.loads(l) for l in open(p) if l.strip()]


def _alerts(data):
    p = os.path.join(data, "discord-alerts.jsonl")
    if not os.path.exists(p):
        return []
    return [json.loads(l) for l in open(p) if l.strip()]


def test_good_reply_writes_md_latest_discord_and_journal(tmp_path):
    data = seed_data(tmp_path)
    r = fake_runner(GOOD)
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=4, runner=r, now=T0)
    assert out["status"] == "ok", out
    assert r.calls and r.calls[0][1] == "haiku"           # pinned model
    assert "PONS" in r.calls[0][0] and "BTC" in r.calls[0][0]
    latest = json.load(open(os.path.join(data, "narrative", "latest.json")))
    assert latest["ok"] is True
    assert latest["digest"]["meta"].startswith("Tokenized")
    assert latest["digest"]["stories"][0]["mcap_now_usd"] == 1000000.0
    assert latest["table"][0]["symbol"] == "PONS"
    assert out["md_path"].startswith(os.path.join(data, "narrative"))
    md = open(out["md_path"], encoding="utf-8").read()
    assert "PONS" in md and "Tokenized" in md and "BTC" in md
    alerts = _alerts(data)
    assert len(alerts) == 1 and alerts[0]["kind"] == "narrative-digest"
    assert alerts[0]["ok"] is True and alerts[0]["record_only"] is True
    assert alerts[0]["stories"][0]["symbol"] == "PONS"
    j = _journal(data)
    assert len(j) == 1 and j[0]["kind"] == "narrative-digest"
    assert j[0]["ok"] is True and j[0]["model"] == "haiku"
    assert j[0]["cost_usd"] == 0.0123 and j[0]["tokens_in"] == 1500


def test_bad_reply_falls_back_to_the_table_without_model_text(tmp_path):
    data = seed_data(tmp_path)
    r = fake_runner('{"meta": "PONS is going to 1B", "stories": [{"symbol":'
                    ' "MOON", "stage": "ignition"}]}')
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=4, runner=r, now=T0)
    assert out["status"] == "fallback"
    latest = json.load(open(os.path.join(data, "narrative", "latest.json")))
    assert latest["ok"] is False
    assert "1B" not in json.dumps(latest)                 # nothing invented
    assert latest["table"][0]["symbol"] == "PONS"
    alerts = _alerts(data)
    assert alerts[0]["ok"] is False and alerts[0]["stories"] == []
    assert alerts[0]["table"][0]["symbol"] == "PONS"
    assert "MOON" not in json.dumps(alerts[0])
    j = _journal(data)
    assert j[0]["ok"] is False and "invalid" in j[0]["error"]


def test_budget_refuses_the_fifth_run(tmp_path):
    data = seed_data(tmp_path)
    r = fake_runner(GOOD)
    for i in range(4):
        out = run_once(data, enabled=True, window_h=6, model="haiku",
                       runs_per_day=4, runner=r, now=T0 + i * 60)
        assert out["status"] == "ok"
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=4, runner=r, now=T0 + 600)
    assert out["status"] == "budget-spent" and out["runs_today"] == 4
    assert len(r.calls) == 4
    assert len(_alerts(data)) == 4
    # a failed model call still spent a call: it counts
    r2 = fake_runner("garbage")
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=5, runner=r2, now=T0 + 700)
    assert out["status"] == "fallback"
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=5, runner=r2, now=T0 + 800)
    assert out["status"] == "budget-spent" and out["runs_today"] == 5


def test_disabled_refuses_unless_dry_run(tmp_path):
    data = seed_data(tmp_path)
    r = fake_runner(GOOD)
    out = run_once(data, enabled=False, window_h=6, model="haiku",
                   runs_per_day=4, runner=r, now=T0)
    assert out["status"] == "disabled" and "narrative.enabled" in out["message"]
    assert r.calls == [] and _alerts(data) == [] and _journal(data) == []
    out = run_once(data, enabled=False, window_h=6, model="haiku",
                   runs_per_day=4, runner=r, now=T0, dry_run=True)
    assert out["status"] == "dry-run"


def test_dry_run_calls_the_model_but_writes_nothing(tmp_path):
    data = seed_data(tmp_path)
    r = fake_runner(GOOD)
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=4, runner=r, now=T0, dry_run=True)
    assert out["status"] == "dry-run" and out["ok"] is True
    assert "Tokenized" in out["markdown"] and "PONS" in out["markdown"]
    assert len(r.calls) == 1
    assert _alerts(data) == [] and _journal(data) == []
    assert not os.path.exists(os.path.join(data, "narrative"))


def test_empty_window_makes_no_call(tmp_path):
    data = seed_data(tmp_path)
    r = fake_runner(GOOD)
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=4, runner=r, now=T0 + 30 * 3600)
    assert out["status"] == "no-rows"
    assert r.calls == [] and _journal(data) == []


def test_runner_exception_is_a_fallback_not_a_crash(tmp_path):
    data = seed_data(tmp_path)

    def boom(prompt, model):
        raise OSError("claude not on PATH")
    out = run_once(data, enabled=True, window_h=6, model="haiku",
                   runs_per_day=4, runner=boom, now=T0)
    assert out["status"] == "fallback"
    j = _journal(data)
    assert j[0]["ok"] is False and "claude not on PATH" in j[0]["error"]


def test_config_default_is_disabled():
    from memehound.config import DEFAULTS
    n = DEFAULTS["narrative"]
    assert n["enabled"] is False
    assert n["window_h"] == 6 and n["runs_per_day"] == 4
    assert n["model"] == "haiku"
