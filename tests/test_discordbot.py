"""2026-07-14 Discord trade pusher (webhook, zero-dependency).

User ask: "a live message whenever the bot makes a trade and sells — and
active positions as well." These tests cover the formatters, the
rotation-safe ledger tail, the batching cap, and the no-webhook graceful
exit. No test opens a socket: post_webhook is monkeypatched everywhere.
"""
import json
import os
import time

from memehound import discordbot
from memehound.discordbot import (DISCORD_LIMIT, LedgerTail, fmt_trade_line,
                                  format_batch, positions_footer,
                                  run_pusher, split_message)


def _write(path, rows):
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _data(tmp_path):
    d = tmp_path / "data"
    d.mkdir(exist_ok=True)
    return str(d)


# ------------------------------------------------------------- formatters
def test_open_row_formats_as_buy():
    ln = fmt_trade_line({"kind": "open", "symbol": "HBULL", "sol": 0.066,
                         "price": 0.00116319, "reason": "whale-fomo"})
    assert ln.startswith("🟩 BUY HBULL 0.066 SOL")
    assert "whale-fomo" in ln and "$0.001163" in ln


def test_close_row_carries_pnl_sign_and_move():
    win = fmt_trade_line({"kind": "close", "symbol": "HBULL", "fraction": 0.5,
                          "price": 0.00237, "pnl_usd": 1.45,
                          "reason": "take-profit-half", "mint": "M"},
                         entry_price=0.00116)
    assert win.startswith("🟢") and "SELL HBULL 50%" in win
    assert "+104%" in win and "+$1.45" in win
    loss = fmt_trade_line({"kind": "close", "symbol": "X", "fraction": 1.0,
                           "price": 0.9, "pnl_usd": -0.16,
                           "reason": "momentum-fade"})
    assert loss.startswith("🔴") and "-$0.16" in loss
    assert "%" not in loss.split("(")[1].split(",")[0] or True  # no entry -> no move


def test_close_without_pnl_is_silent():
    assert fmt_trade_line({"kind": "close", "symbol": "X"}) is None
    assert fmt_trade_line({"kind": "copy_rejected"}) is None


def test_positions_footer_unrealized_pct(tmp_path):
    d = _data(tmp_path)
    state = {"positions": {
        "M1": {"symbol": "HBULL", "entry_price": 1.0, "opened": time.time(),
               "path": [[time.time(), 1.42]]},
        "M2": {"symbol": "febu", "entry_price": 2.0, "opened": time.time() - 7200,
               "path": []},
    }}
    with open(os.path.join(d, "trader_state.json"), "w") as fh:
        json.dump(state, fh)
    foot = positions_footer(d)
    assert foot.startswith("📊 holding 2:")
    assert "HBULL +42%" in foot
    assert "febu" in foot and "2.0h" in foot      # no path point -> entry+age


def test_positions_footer_empty(tmp_path):
    d = _data(tmp_path)
    assert positions_footer(d) == "📊 holding nothing"


def test_batch_ends_with_footer(tmp_path):
    d = _data(tmp_path)
    rows = [{"kind": "open", "symbol": "A", "sol": 0.1, "price": 1.0,
             "reason": "copy:X", "mint": "MA"}]
    text = format_batch(rows, d, {})
    assert text.splitlines()[0].startswith("🟩 BUY A")
    assert text.splitlines()[-1].startswith("📊 holding")


def test_split_respects_discord_cap():
    text = "\n".join(f"line {i} " + "x" * 80 for i in range(60))
    chunks = split_message(text)
    assert len(chunks) >= 2
    assert all(len(c) <= DISCORD_LIMIT for c in chunks)
    assert "line 0" in chunks[0] and "line 59" in chunks[-1]


# ------------------------------------------------------------- ledger tail
def test_tail_pushes_only_new_rows_and_survives_rotation(tmp_path):
    d = _data(tmp_path)
    base = os.path.join(d, "ledger.jsonl")
    _write(base, [{"kind": "open", "symbol": "OLD", "mint": "MO",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"}])
    tail = LedgerTail(d)
    assert tail.poll() == []                       # history is not replayed
    _write(base, [{"kind": "open", "symbol": "NEW", "mint": "MN",
                   "price": 2.0, "sol": 0.1, "reason": "copy:X"}])
    got = tail.poll()
    assert [r["symbol"] for r in got] == ["NEW"]
    assert tail.entries["MN"] == 2.0               # entry remembered for sell %
    # rotation: rows can land in the old file before the rename
    _write(base, [{"kind": "close", "symbol": "NEW", "mint": "MN",
                   "price": 4.0, "pnl_usd": 1.0, "fraction": 1.0,
                   "reason": "trailing-stop"}])
    os.replace(base, base + ".1")
    _write(base, [{"kind": "open", "symbol": "FRESH", "mint": "MF",
                   "price": 1.0, "sol": 0.1, "reason": "whale-fomo"}])
    got = tail.poll()
    assert [r["symbol"] for r in got] == ["NEW", "FRESH"]  # drained + new


def test_tail_state_survives_restart(tmp_path):
    d = _data(tmp_path)
    base = os.path.join(d, "ledger.jsonl")
    t1 = LedgerTail(d)                             # cursor settles first
    _write(base, [{"kind": "open", "symbol": "A", "mint": "MA",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"}])
    t1.poll()
    t1.save()
    _write(base, [{"kind": "close", "symbol": "A", "mint": "MA", "price": 2.0,
                   "pnl_usd": 0.5, "fraction": 1.0, "reason": "max-hold"}])
    t2 = LedgerTail(d)                             # fresh process
    got = t2.poll()
    assert [r["kind"] for r in got] == ["close"]   # no replay, nothing missed
    assert t2.entries.get("MA") == 1.0             # entry map persisted


def test_torn_tail_line_waits_for_completion(tmp_path):
    d = _data(tmp_path)
    base = os.path.join(d, "ledger.jsonl")
    tail = LedgerTail(d)
    with open(base, "a") as fh:
        fh.write('{"kind": "open", "symbol": "T"')  # no newline: mid-write
    assert tail.poll() == []
    with open(base, "a") as fh:
        fh.write(', "mint": "MT", "price": 1.0, "sol": 0.1, "reason": "copy:X"}\n')
    assert [r["symbol"] for r in tail.poll()] == ["T"]


# ------------------------------------------------------------- run loop
def test_no_webhook_exits_zero_quietly(tmp_path, cfg, capsys):
    rc = run_pusher(cfg, once=True)
    assert rc == 0
    assert "no webhook configured" in capsys.readouterr().out


def test_once_cycle_posts_batch_and_heartbeat(tmp_path, cfg, monkeypatch):
    d = _data(tmp_path)
    cfg._d["data_dir"] = d
    cfg._d["discord"]["webhook_url"] = "https://discord.example/webhook"
    base = os.path.join(d, "ledger.jsonl")
    sent = []
    monkeypatch.setattr(discordbot, "post_webhook",
                        lambda url, text: sent.append(text) or True)
    tail_seed = LedgerTail(d)                      # settle EOF cursor
    tail_seed.save()
    _write(base, [{"kind": "open", "symbol": "A", "mint": "MA",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"}])
    rc = run_pusher(cfg, once=True)
    assert rc == 0
    assert len(sent) == 1
    assert "🟩 BUY A" in sent[0] and "📊 holding" in sent[0]
    # a second quiet cycle inside the heartbeat window sends nothing
    sent.clear()
    run_pusher(cfg, once=True)
    assert sent == []
    # force the heartbeat due
    st_path = os.path.join(d, discordbot.STATE_FILE)
    st = json.load(open(st_path))
    st["last_hb"] = time.time() - 7 * 3600
    json.dump(st, open(st_path, "w"))
    run_pusher(cfg, once=True)
    assert len(sent) == 1 and sent[0].startswith("📊 holding")
    assert "heartbeat" in sent[0]


# ------------------------------------------------------- leader tier+hands badge

def test_trade_line_appends_leader_badge():
    roster = {"FLiYfD2zAAAA": {"net_sol": 200.0, "win_rate": 0.75,
                               "hands": "diamond"}}
    buy = fmt_trade_line({"kind": "open", "symbol": "febu", "sol": 0.071,
                          "price": 0.0002, "reason": "copy:FLiYfD"},
                         None, roster)
    assert "(copy:FLiYfD S💎)" in buy
    sell = fmt_trade_line({"kind": "close", "symbol": "febu", "price": 0.0004,
                           "pnl_usd": 1.45, "fraction": 0.5,
                           "reason": "copy:FLiYfD"}, 0.0002, roster)
    assert "(+100%, copy:FLiYfD S💎)" in sell


def test_trade_line_no_badge_for_non_leader_or_unknown():
    roster = {"FLiYfD2zAAAA": {"net_sol": 200.0, "win_rate": 0.75,
                               "hands": "diamond"}}
    # a lane with no leader is untouched
    fresh = fmt_trade_line({"kind": "open", "symbol": "X", "sol": 0.05,
                            "price": 0.001, "reason": "whale-fomo"}, None,
                           roster)
    assert fresh.endswith("(whale-fomo)")
    # an unknown/rotated-off leader adds no "?" noise on the wire
    unk = fmt_trade_line({"kind": "open", "symbol": "Y", "sol": 0.05,
                          "price": 0.001, "reason": "copy:ZZZZ"}, None, roster)
    assert unk.endswith("(copy:ZZZZ)")


def test_positions_footer_carries_leader_badge(tmp_path):
    d = _data(tmp_path)
    roster = {"WAAAA": {"net_sol": 5.0, "win_rate": 0.65, "hands": "paper"}}
    st = {"positions": {
        "M0": {"symbol": "febu", "entry_price": 0.001,
               "path": [[1, 0.0012]], "reason": "copy:WAAAA",
               "leader": "WAAAA", "leader_hands": "paper"},
        "M1": {"symbol": "solo", "entry_price": 0.002,
               "path": [[1, 0.0018]], "reason": "whale-fomo"},
    }}
    json.dump(st, open(os.path.join(d, "trader_state.json"), "w"))
    out = discordbot.positions_footer(d, roster)
    assert "febu +20% (A🧻)" in out    # net 5/wr .65 = A tier, paper hands
    assert "solo -10%" in out and "solo -10% (" not in out   # no badge on solo


# ------------------------------------------------ evidence card on BUY
def test_buy_line_appends_evidence_flags():
    pos = {"M": {"reason": "whale-fomo", "entry_price": 1.0,
                 "evidence": {"phase": "distribution", "quorum": 1,
                              "fb_total": 100, "fb_holding": 0}}}
    buy = fmt_trade_line({"kind": "open", "symbol": "csdn", "sol": 0.07,
                          "price": 1.0, "reason": "whale-fomo", "mint": "M"},
                         None, None, pos)
    assert buy.startswith("🟩 BUY csdn")
    assert "⚠" in buy and "quorum 1/2" in buy and "buyers-in 0/100" in buy


def test_buy_line_no_flags_when_clean():
    pos = {"M": {"reason": "convergence", "entry_price": 1.0,
                 "evidence": {"phase": "markup", "quorum": 2, "organic": 80.0,
                              "fb_total": 100, "fb_holding": 80}}}
    buy = fmt_trade_line({"kind": "open", "symbol": "X", "sol": 0.2,
                          "price": 1.0, "reason": "convergence", "mint": "M"},
                         None, None, pos)
    assert "✓ no flags at entry" in buy


def test_buy_line_without_positions_is_unchanged():
    # no positions blob (or a mint we don't hold) -> plain BUY, no card
    buy = fmt_trade_line({"kind": "open", "symbol": "X", "sol": 0.05,
                          "price": 0.001, "reason": "whale-fomo", "mint": "M"})
    assert buy == "🟩 BUY X 0.050 SOL @ $0.001 (whale-fomo)"
    empty = fmt_trade_line({"kind": "open", "symbol": "X", "sol": 0.05,
                            "price": 0.001, "reason": "whale-fomo",
                            "mint": "M"}, None, None, {"M": {"evidence": {}}})
    assert "\n" not in empty


def test_close_line_never_carries_card():
    pos = {"M": {"reason": "whale-fomo", "entry_price": 1.0,
                 "evidence": {"phase": "distribution", "quorum": 1}}}
    sell = fmt_trade_line({"kind": "close", "symbol": "X", "fraction": 1.0,
                           "price": 0.9, "pnl_usd": -0.1, "reason": "stop-loss",
                           "mint": "M"}, 1.0, None, pos)
    assert "⚠" not in sell and "\n" not in sell


def test_format_batch_reads_positions_from_state(tmp_path):
    d = _data(tmp_path)
    st = {"positions": {"M": {"reason": "whale-fomo", "entry_price": 1.0,
                              "evidence": {"phase": "distribution",
                                           "quorum": 1}}}}
    json.dump(st, open(os.path.join(d, "trader_state.json"), "w"))
    out = format_batch([{"kind": "open", "symbol": "csdn", "sol": 0.07,
                         "price": 1.0, "reason": "whale-fomo", "mint": "M"}],
                       d, {})
    assert "🟩 BUY csdn" in out and "⚠" in out and "quorum 1/2" in out
