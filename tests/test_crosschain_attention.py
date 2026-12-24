"""Cross-chain attention alert (record-only) — the PONS lesson (2026-09-05).

PONS (Robinhood Chain) hit the GMGN X feed on 2026-08-04 at ~$26.5M with
3+ distinct handles inside the hour, then went ~20x. Every row was stored
and ignored because the bot only acts on Solana. New standing rule: what
the eyes see loudly and the hands cannot act on gets pushed to the human.

The PONS replay is the RED-first fixture: the archive rows for 08-04 go
through the detector and it must fire exactly once (mcap $23-27M, >= 3
handles) and stay silent for the rest of the day. Every other test is a
named guard for one law (distinct handles, cooldown, chain filter, flag
off, per-hour cap, restart) so a fault injection is caught by name.
"""
import json
import os
import sqlite3
import time
import zlib

import pytest

from memehound.kolbook import (ATTENTION_STATE, CrossChainAttention,
                               KolBook)
from memehound.trader import Shadow

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVE = os.path.join(REPO, "data", "x-permanent", "202608.jsonl.gz")
PONS_CA = "0x39dbed3a2bd333467115de45665cc57f813c4571"
DAY_0804 = (1785801600.0, 1785888000.0)     # 2026-08-04 00:00..24:00 UTC
BASE_T = 1_790_000_000.0                    # synthetic clock for unit tests
SOL_MINT = "So11111111111111111111111111111111111111112"


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append((stage, action, kw))


def _row(handle, t, chain="robinhood", mint="0x" + "ab" * 20, sym="TKN",
         mcap=25_000_000.0, text="hello", tweet_id=None):
    return {"t": t, "token_chain": chain, "token_address": mint,
            "symbol": sym, "screen_name": handle, "content_text": text,
            "token_market_cap": str(mcap), "x_created_at_ms": int(t * 1000),
            "tweet_id": tweet_id or str(int(t * 1000))}


def _det(tmp_path, **over):
    kw = {"enabled": True, "min_handles": 3, "window_min": 180,
          "per_hour": 4, "cooldown_h": 24}
    kw.update(over)
    logs = []
    det = CrossChainAttention(str(tmp_path), log=logs.append, **kw)
    det._logs = logs
    return det


def _alerts(tmp_path):
    path = tmp_path / "discord-alerts.jsonl"
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l]


def _iter_archive(path, feed=1 << 14):
    """Member-by-member gzip reader that survives a torn member (the live
    202608 file has one with a bad CRC mid-file: gzip.open raises, zcat
    stops there and drops the rest of the month). Feeds the decompressor
    bounded slices of a memoryview so the exact byte position is known;
    on a bad member it resyncs at the next gzip magic. Yields lines."""
    raw = open(path, "rb").read()
    mv = memoryview(raw)
    n, pos, magic = len(raw), 0, b"\x1f\x8b\x08"
    pending = b""
    while pos < n:
        member_start = pos
        d = zlib.decompressobj(wbits=31)
        out = []
        try:
            while pos < n and not d.eof:
                chunk = mv[pos:pos + feed]
                out.append(d.decompress(chunk))
                pos += len(chunk)
            if d.eof:
                pos -= len(d.unused_data)
        except zlib.error:
            nxt = raw.find(magic, member_start + 3)
            if nxt < 0:
                break
            pos = nxt
            continue
        pending += b"".join(out)
        lines = pending.split(b"\n")
        pending = lines.pop()
        for line in lines:
            if line:
                yield line.decode("utf-8", "replace")
    if pending:
        yield pending.decode("utf-8", "replace")


def _pons_rows(day=DAY_0804):
    if not os.path.exists(ARCHIVE):
        pytest.skip("x-permanent archive not present")
    out = []
    for line in _iter_archive(ARCHIVE):
        if PONS_CA not in line:
            continue                        # cheap pre-filter: 120 MB file
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if (r.get("mint") == PONS_CA and r.get("token_chain") == "robinhood"
                and day[0] <= float(r["t"]) < day[1]):
            out.append(r)
    return out


# ------------------------------------------------------------ PONS replay

def test_pons_replay_fires_once_on_0804_then_cooldown(tmp_path):
    rows = _pons_rows()
    assert len(rows) >= 5, "archive lost the PONS rows"
    det = _det(tmp_path)
    aud = Aud()
    fired = []
    for r in rows:
        out = det.note(r, float(r["t"]), audit=aud)
        if out:
            fired.append(out)
    assert len(fired) == 1, fired
    a = fired[0]
    assert a["kind"] == "crosschain-attention"
    assert a["chain"] == "robinhood"
    assert a["symbol"] == "PONS"
    assert a["mint"] == PONS_CA
    assert 23_000_000 <= a["mcap"] <= 27_000_000
    assert 23_000_000 <= a["mcap_min"] <= a["mcap_max"] <= 27_000_000
    assert a["handles"] >= 3
    assert a["mentions"] >= 3
    assert DAY_0804[0] <= a["t"] < DAY_0804[1]
    assert DAY_0804[0] <= a["first_seen"] <= a["t"]
    assert a["first_text"]                    # the first post rides along
    # one discord row, one audit row, one persisted cooldown
    disc = _alerts(tmp_path)
    assert [d["kind"] for d in disc] == ["crosschain-attention"]
    assert [x[1] for x in aud.rows] == ["crosschain-attention"]
    assert aud.rows[0][0] == "market"
    assert aud.rows[0][2]["mint"] == PONS_CA
    st = json.load(open(tmp_path / ATTENTION_STATE))
    assert f"robinhood:{PONS_CA}" in st["fired"]
    assert any("ATTENTION" in ln for ln in det._logs)


def test_pons_replay_through_kolbook_poll_path(tmp_path):
    """Same rows, but through KolBook.poll's row loop (the live path):
    EVM rows that today die on the base58 check reach the detector; the
    Solana branch is untouched."""
    rows = _pons_rows()
    db = tmp_path / "events.db"
    con = sqlite3.connect(db)
    con.execute("create table events (t real, stage text, mint text, "
                "payload_json text)")
    evs = []
    for r in rows:
        p = dict(r)
        p["token_address"] = r["mint"]      # the db payload shape
        evs.append((float(r["t"]), "gmgn_x", r["mint"], json.dumps(p)))
    # one Solana row at the same time: must still ride the old path only
    evs.append((float(rows[0]["t"]) + 1, "gmgn_x", SOL_MINT,
                json.dumps({"token_address": SOL_MINT, "screen_name": "@s",
                            "token_chain": "sol", "symbol": "SOL"})))
    con.executemany("insert into events values (?,?,?,?)", evs)
    con.commit()
    con.close()
    kb = KolBook(str(db), str(tmp_path))
    kb._cursor_t = DAY_0804[0]
    mentions = []
    kb.on_mention = lambda m, h, t: mentions.append(m)
    kb.attention = _det(tmp_path)
    aud = Aud()
    kb.poll({}, Shadow(), audit=aud, now=DAY_0804[1])
    assert mentions == [SOL_MINT]           # x_heat saw only the sol row
    disc = _alerts(tmp_path)
    assert len(disc) == 1 and disc[0]["mint"] == PONS_CA
    assert [x[1] for x in aud.rows if x[1] == "crosschain-attention"] \
        == ["crosschain-attention"]


# ------------------------------------------------------------ laws

def test_flag_off_writes_nothing(tmp_path):
    det = _det(tmp_path, enabled=False)
    aud = Aud()
    for i in range(6):
        assert det.note(_row(f"h{i}", BASE_T + i), BASE_T + i,
                        audit=aud) is None
    assert _alerts(tmp_path) == []
    assert aud.rows == []
    assert not (tmp_path / ATTENTION_STATE).exists()
    assert det.keys == {}                   # no RAM either


def test_from_cfg_defaults_are_dark(cfg):
    det = CrossChainAttention.from_cfg(cfg)
    assert det.enabled is False
    assert det.min_handles == 3
    assert det.min_mcap == 0
    assert det.window_s == 180 * 60
    assert det.per_hour == 4
    assert det.cooldown_s == 24 * 3600
    assert det.chains == {"robinhood", "eth", "bsc", "base"}
    assert "sol" not in det.chains


def test_distinct_handles_required_one_loud_handle_never_fires(tmp_path):
    det = _det(tmp_path)
    for i in range(50):
        assert det.note(_row("loudmouth", BASE_T + i * 60),
                        BASE_T + i * 60) is None
    assert _alerts(tmp_path) == []
    # same handle with @ and case variants is still one voice
    assert det.note(_row("@LoudMouth", BASE_T + 4000), BASE_T + 4000) is None
    assert det.note(_row("LOUDMOUTH", BASE_T + 4001), BASE_T + 4001) is None
    assert _alerts(tmp_path) == []
    # a third distinct voice is what fires
    assert det.note(_row("second", BASE_T + 4002), BASE_T + 4002) is None
    assert det.note(_row("third", BASE_T + 4003), BASE_T + 4003) is not None


def test_min_mcap_floor_drops_dust_rows_from_the_window(tmp_path):
    """Archive sweep 2026-09-05: at 3 handles/180m the rule fires ~300/day
    and nearly all of it is sub-$1M dust; a floor is what separates the
    PONS class. Rows under the floor never enter the window."""
    det = _det(tmp_path, min_mcap=1_000_000)
    for i, h in enumerate("abcde"):
        assert det.note(_row(h, BASE_T + i, mcap=900_000), BASE_T + i) is None
    assert det.keys == {}
    # unknown mcap is under any floor > 0; so is GMGN's 1e60 junk (the
    # archive carries "mcaps" like 1.8e60 for a bsc Monkey — not a number
    # a human should be paged for)
    assert det.note(_row("f", BASE_T + 9, mcap="?"), BASE_T + 9) is None
    assert det.note(_row("g", BASE_T + 10, mcap=1.8e60), BASE_T + 10) is None
    assert det.note(_row("h", BASE_T + 11, mcap="nan"), BASE_T + 11) is None
    assert det.keys == {}
    for i, h in enumerate("xyz"):
        out = det.note(_row(h, BASE_T + 20 + i, mcap=1_000_000),
                       BASE_T + 20 + i)
    assert out is not None and out["mcap_min"] == 1_000_000
    # floor 0 (the default): unknown mcap still counts as a voice
    det0 = _det(tmp_path, min_mcap=0)
    for i, h in enumerate("abc"):
        out = det0.note(_row(h, BASE_T + 50 + i, mint="0x" + "55" * 20,
                             mcap="?"), BASE_T + 50 + i)
    assert out is not None and out["mcap"] is None


def test_window_bounds_the_handle_count(tmp_path):
    det = _det(tmp_path, window_min=60)
    det.note(_row("a", BASE_T), BASE_T)
    det.note(_row("b", BASE_T + 100), BASE_T + 100)
    # the third voice arrives after the first two aged out
    assert det.note(_row("c", BASE_T + 7000), BASE_T + 7000) is None
    assert det.note(_row("d", BASE_T + 7001), BASE_T + 7001) is None
    assert det.note(_row("e", BASE_T + 7002), BASE_T + 7002) is not None


def test_cooldown_blocks_refire_then_releases(tmp_path):
    det = _det(tmp_path, cooldown_h=24)
    for i, h in enumerate("abc"):
        out = det.note(_row(h, BASE_T + i), BASE_T + i)
    assert out is not None
    # a second louder burst 5 hours later inside the cooldown: silent
    t2 = BASE_T + 5 * 3600
    for i, h in enumerate("defgh"):
        assert det.note(_row(h, t2 + i), t2 + i) is None
    assert len(_alerts(tmp_path)) == 1
    # after the cooldown a new burst fires again
    t3 = BASE_T + 25 * 3600
    outs = [det.note(_row(h, t3 + i), t3 + i) for i, h in enumerate("xyz")]
    assert outs[-1] is not None
    assert len(_alerts(tmp_path)) == 2


def test_cooldown_is_per_chain_and_token(tmp_path):
    det = _det(tmp_path)
    for i, h in enumerate("abc"):
        det.note(_row(h, BASE_T + i), BASE_T + i)
    # same symbol, other chain: its own key
    for i, h in enumerate("abc"):
        out = det.note(_row(h, BASE_T + 10 + i, chain="eth",
                            mint="0x" + "cd" * 20), BASE_T + 10 + i)
    assert out is not None and out["chain"] == "eth"
    assert len(_alerts(tmp_path)) == 2


def test_chain_filter_ignores_sol_and_unlisted_chains(tmp_path):
    det = _det(tmp_path)
    for chain, mint in (("sol", SOL_MINT), ("xlayer", "0x" + "ef" * 20),
                        ("", "0x" + "01" * 20), (None, "0x" + "02" * 20)):
        for i, h in enumerate("abcde"):
            assert det.note(_row(h, BASE_T + i, chain=chain, mint=mint),
                            BASE_T + i) is None, chain
    assert _alerts(tmp_path) == []
    assert det.keys == {}
    # a configured chain still fires
    for i, h in enumerate("abc"):
        out = det.note(_row(h, BASE_T + i, chain="base"), BASE_T + i)
    assert out is not None


def test_per_hour_cap_limits_discord_not_the_record(tmp_path):
    det = _det(tmp_path, per_hour=2)
    aud = Aud()
    fired = 0
    for k in range(5):
        mint = "0x" + f"{k:02d}" * 20
        for i, h in enumerate("abc"):
            out = det.note(_row(h, BASE_T + k * 10 + i, mint=mint,
                                sym=f"T{k}"), BASE_T + k * 10 + i, audit=aud)
        fired += out is not None
    assert fired == 5                        # every burst detected
    assert len(aud.rows) == 5                # ...and recorded
    assert len(_alerts(tmp_path)) == 2       # ...but the phone gets 2/h
    st = json.load(open(tmp_path / ATTENTION_STATE))
    assert len(st["fired"]) == 5
    assert st["recent"][-1]["discord"] is False
    # next hour: the cap refills
    t2 = BASE_T + 3600
    for i, h in enumerate("abc"):
        det.note(_row(h, t2 + i, mint="0x" + "99" * 20), t2 + i, audit=aud)
    assert len(_alerts(tmp_path)) == 3


def test_restart_with_persisted_cooldown_does_not_refire(tmp_path):
    det = _det(tmp_path)
    for i, h in enumerate("abc"):
        det.note(_row(h, BASE_T + i), BASE_T + i)
    assert len(_alerts(tmp_path)) == 1
    det2 = _det(tmp_path)                    # fresh process, same data dir
    det2._load(now=BASE_T + 600)             # the test's own clock, not today's date
    assert det2.keys == {}                   # the window is RAM: empty
    for i, h in enumerate("xyz"):
        assert det2.note(_row(h, BASE_T + 600 + i), BASE_T + 600 + i) is None
    assert len(_alerts(tmp_path)) == 1
    # the hour counter survives too (no cap refund on restart)
    assert det2._discord_sent == 1


def test_state_file_is_atomic_and_stale_entries_expire(tmp_path):
    det = _det(tmp_path)
    for i, h in enumerate("abc"):
        det.note(_row(h, BASE_T + i), BASE_T + i)
    assert not (tmp_path / (ATTENTION_STATE + ".tmp")).exists()
    st = json.load(open(tmp_path / ATTENTION_STATE))
    st["fired"]["eth:0xold"] = BASE_T - 48 * 3600
    json.dump(st, open(tmp_path / ATTENTION_STATE, "w"))
    det2 = _det(tmp_path)
    det2._load(now=BASE_T)
    assert "eth:0xold" not in det2.fired


def test_alert_row_carries_the_evidence_fields(tmp_path):
    det = _det(tmp_path)
    det.note(_row("first", BASE_T, mcap=20e6, text="x" * 500,
                  tweet_id="111"), BASE_T)
    det.note(_row("second", BASE_T + 1, mcap=30e6), BASE_T + 1)
    out = det.note(_row("third", BASE_T + 2, mcap=25e6), BASE_T + 2)
    assert out["mcap"] == 25e6
    assert out["mcap_min"] == 20e6 and out["mcap_max"] == 30e6
    assert out["mentions"] == 3 and out["handles"] == 3
    assert out["handle_list"] == ["first", "second", "third"]
    assert out["first_seen"] == BASE_T
    assert out["first_handle"] == "first"
    assert out["first_tweet_id"] == "111"
    assert len(out["first_text"]) <= 140
    assert out["window_min"] == 180
    assert out["chain"] == "robinhood"


def test_symbol_only_rows_key_by_symbol(tmp_path):
    det = _det(tmp_path)
    for i, h in enumerate("abc"):
        out = det.note(_row(h, BASE_T + i, mint="", sym="NoCA"), BASE_T + i)
    assert out is not None and out["mint"] == ""
    assert "robinhood:$NOCA" in det.fired


def test_bad_rows_never_raise(tmp_path):
    det = _det(tmp_path)
    assert det.note({}, BASE_T) is None
    assert det.note({"token_chain": "eth"}, BASE_T) is None
    assert det.note({"token_chain": "eth", "screen_name": "a",
                     "token_market_cap": "junk", "token_address": "0x1"},
                    BASE_T) is None
    assert det.note(None, BASE_T) is None


def test_ram_map_is_bounded(tmp_path):
    det = _det(tmp_path)
    det.max_keys = 20
    for k in range(50):
        det.note(_row("a", BASE_T + k, mint="0x" + f"{k:04d}" * 10),
                 BASE_T + k)
    assert len(det.keys) <= 20
    det.per_key_cap = 10
    for i in range(40):
        det.note(_row(f"h{i % 2}", BASE_T + 100 + i, mint="0x" + "77" * 20),
                 BASE_T + 100 + i)
    assert len(det.keys["robinhood:0x" + "77" * 20]) <= 10


# ------------------------------------------------ App wiring (2026-09-05)
# kolbook.arm_attention exists but a detector nobody arms is a detector
# nobody has. App.__init__ arms it right where moonerflag is armed; the
# flag off leaves kolbook.attention None (dark = Solana path byte for
# byte) and a passive one-shot (viewer/CLI beside the daemon) never arms
# it — two engines must never ping Discord for one feed.

def _app(cfg, flag, **kw):
    from memehound.app import App
    cfg._d.setdefault("attention", {})["crosschain_enabled"] = flag
    return App(cfg, **kw)


def test_app_arms_attention_when_flag_on(cfg):
    app = _app(cfg, True)
    assert isinstance(app.kolbook.attention, CrossChainAttention)
    assert app.kolbook.attention.enabled is True
    assert app.kolbook.attention.data_dir == cfg.data_dir


def test_app_leaves_attention_dark_when_flag_off(cfg, monkeypatch):
    # dark = arm_attention is never even CALLED (no detector built, no
    # data-dir read) — kolbook's own enabled check must not be what
    # keeps the Solana path byte for byte
    calls = []
    real = KolBook.arm_attention
    monkeypatch.setattr(KolBook, "arm_attention",
                        lambda self, *a, **k: (calls.append(1),
                                               real(self, *a, **k))[1])
    assert _app(cfg, False).kolbook.attention is None
    assert calls == []


def test_app_default_config_leaves_attention_dark(cfg):
    from memehound.app import App
    assert cfg.attention.crosschain_enabled is False
    assert App(cfg).kolbook.attention is None


def test_passive_app_never_arms_attention(cfg):
    app = _app(cfg, True, persist=False)
    assert app.kolbook.attention is None
    app.make_passive()
    assert app.kolbook.attention is None


def test_make_passive_disarms_an_armed_book(cfg):
    # the daemon-detect path arms at construction, then make_passive():
    # the viewer must drop the detector, not just stop pinging
    app = _app(cfg, True)
    assert app.kolbook.attention is not None
    app.make_passive()
    assert app.kolbook.attention is None


def test_arming_failure_never_breaks_app(cfg, monkeypatch):
    calls = []

    def boom(self, *a, **k):
        calls.append(1)
        raise RuntimeError("arm exploded")
    monkeypatch.setattr(KolBook, "arm_attention", boom)
    app = _app(cfg, True)
    assert calls == [1]
    assert app.kolbook.attention is None
    assert app.trader is not None       # construction ran to completion
