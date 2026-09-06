"""2026-07-14 Discord trade pusher (webhook, zero-dependency);
2026-07-15 embed redesign ("the discord UI is shit").

User ask: "a live message whenever the bot makes a trade and sells — and
active positions as well." These tests cover the embed formatters, the
rotation-safe ledger tail, the 10-embed/6000-char packing, and the
no-webhook graceful exit. No test opens a socket: post_webhook is
monkeypatched everywhere.
"""
import json
import os
import time

from memehound import discordbot
from memehound.discordbot import (COLOR_BUY, COLOR_INFO, COLOR_LOSS,
                                  COLOR_WIN, EMBED_FIELD, EMBED_TOTAL,
                                  LedgerTail, embed_alert, embed_holdings, embed_trade,
                                  format_batch, pack_embeds,
                                  positions_footer, run_pusher)


def _write(path, rows):
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _data(tmp_path):
    d = tmp_path / "data"
    d.mkdir(exist_ok=True)
    return str(d)


def _text(e):
    """All human-visible text of one embed, for containment asserts."""
    parts = [e.get("title", ""), e.get("description", "")]
    parts += [f"{f.get('name')} {f.get('value')}" for f in e.get("fields") or []]
    parts.append((e.get("footer") or {}).get("text", ""))
    return "\n".join(str(p) for p in parts)


# ------------------------------------------------------------- formatters
def test_open_row_formats_as_buy_embed():
    e = embed_trade({"kind": "open", "symbol": "HBULL", "sol": 0.066,
                     "price": 0.00116319, "reason": "whale-fomo",
                     "mint": "MINT111"})
    assert e["title"].startswith("🟩 BUY HBULL — 0.066 SOL")
    assert "$0.001163" in e["title"]
    assert e["color"] == COLOR_BUY
    assert "`whale-fomo`" in e["description"]


def test_buy_embed_links_carry_mint():
    e = embed_trade({"kind": "open", "symbol": "X", "sol": 0.05,
                     "price": 0.001, "reason": "whale-fomo",
                     "mint": "MINTABC"})
    assert "gmgn.ai/sol/token/MINTABC" in e["description"]
    assert "dexscreener.com/solana/MINTABC" in e["description"]


def test_close_embed_color_by_outcome_and_move():
    win = embed_trade({"kind": "close", "symbol": "HBULL", "fraction": 0.5,
                       "price": 0.00237, "pnl_usd": 1.45,
                       "reason": "take-profit-half", "mint": "M"},
                      entry_price=0.00116)
    assert win["title"].startswith("🟥 SELL HBULL 50%")
    assert "+104%" in win["title"] and win["color"] == COLOR_WIN
    assert "**+$1.45**" in win["description"]
    loss = embed_trade({"kind": "close", "symbol": "X", "fraction": 1.0,
                        "price": 0.9, "pnl_usd": -0.16,
                        "reason": "momentum-fade"})
    assert loss["color"] == COLOR_LOSS and "**-$0.16**" in loss["description"]


def test_close_without_pnl_is_silent():
    assert embed_trade({"kind": "close", "symbol": "X"}) is None
    assert embed_trade({"kind": "copy_rejected"}) is None


def test_systemd_drift_and_recovery_render_as_loud_alerts():
    drift = embed_alert({
        "kind": "systemd-unit-drift", "status": "drift",
        "units": ["memehound.service"],
        "issues": {"memehound.service": ["content-drift"]},
    })
    clear = embed_alert({
        "kind": "systemd-unit-drift", "status": "clear", "units": [],
    })
    assert "SYSTEMD UNIT DRIFT" in drift["title"]
    assert "memehound.service" in drift["description"]
    assert "content-drift" in drift["description"]
    assert drift["color"] == COLOR_LOSS
    assert "SYSTEMD UNITS HEALTHY" in clear["title"]
    assert clear["color"] == COLOR_WIN


def test_pulse_soft_rows_render_by_health_flag():
    """pulsecheck writes three shapes of kind:"pulse" soft rows: the quiet
    ledger (no health flag), a health finding row (health:true, failures
    = finding kinds, detail = kind -> message) and a health-clear row.
    Each must get its own title; findings land as embed fields."""
    quiet = embed_alert({
        "kind": "pulse", "status": "soft", "at": 1.0,
        "failures": ["ledger-quiet"],
        "detail": {"ledger-quiet": "no trade for 3h"},
        "action": "alert-only",
    })
    assert quiet["title"] == "PULSE — QUIET LEDGER"
    assert quiet["fields"] == []

    health = embed_alert({
        "kind": "pulse", "status": "soft", "at": 1.0,
        "failures": ["radar-stale", "disk-low"],
        "detail": {"radar-stale": "radar.json is 900s old",
                   "disk-low": "3% free on /"},
        "action": "alert-only", "health": True,
    })
    assert health["title"] == "PULSE — HEALTH"
    assert health["color"] == discordbot.COLOR_ALERT
    assert [(f["name"], f["value"]) for f in health["fields"]] == [
        ("radar-stale", "radar.json is 900s old"),
        ("disk-low", "3% free on /"),
    ]
    assert all(f["inline"] is False for f in health["fields"])

    cleared = embed_alert({
        "kind": "pulse", "status": "soft", "at": 1.0,
        "failures": ["health-clear"],
        "detail": {"health-clear": "cleared: radar-stale, disk-low"},
        "action": "alert-only", "health": True,
    })
    assert cleared["title"] == "PULSE — HEALTH CLEARED"
    assert cleared["color"] == COLOR_WIN
    assert "radar-stale" in cleared["description"]
    assert cleared["fields"] == []

    hard = embed_alert({
        "kind": "pulse", "status": "hard", "at": 1.0,
        "failures": ["daemon-dead"], "detail": {}, "action": "restart",
    })
    assert hard["title"] == "PULSE — DAEMON JOB DEAD"


def test_pulse_health_fields_are_capped_and_clipped():
    """Discord allows 25 fields; a probe explosion must not 400 the
    webhook. Long messages are clipped to the field limit."""
    row = {"kind": "pulse", "status": "soft", "at": 1.0,
           "failures": [f"probe-{i}" for i in range(30)],
           "detail": {f"probe-{i}": "x" * 3000 for i in range(30)},
           "action": "alert-only", "health": True}
    e = embed_alert(row)
    assert e["title"] == "PULSE — HEALTH"
    assert len(e["fields"]) <= 25
    assert all(len(f["value"]) <= EMBED_FIELD for f in e["fields"])
    assert "5 more" in e["description"]


def test_paper_exit_pending_renders_as_actionable_alert():
    pending = embed_alert({
        "kind": "paper-exit-pending", "mint": "MINT", "symbol": "PEND",
        "reason": "stop-loss", "error": "server_error", "attempts": 4,
        "first_at": time.time() - 125,
    })
    assert pending["title"] == "PAPER EXIT PENDING — PEND"
    assert "stop-loss" in pending["description"]
    assert "server_error" in pending["description"]
    assert "attempts: **4**" in pending["description"]
    assert "pending for:" in pending["description"]


def test_exhausted_live_exit_alert_requires_manual_action():
    blocked = embed_alert({
        "kind": "live-exit-blocked", "mint": "MINT", "symbol": "STOP",
        "reason": "stop-loss", "error": "server error", "attempts": 8,
        "retry_exhausted": True,
    })
    assert "automatic retries stopped" in blocked["description"]
    assert "manual sell" in blocked["description"]


def test_tiny_price_keeps_sig_figs():
    e = embed_trade({"kind": "open", "symbol": "DUST", "sol": 0.05,
                     "price": 1.5e-07, "reason": "re-look:stack",
                     "mint": "M"})
    assert "$0.00000015" in e["title"]     # never renders as $0.000000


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


def test_batch_last_embed_carries_footer(tmp_path):
    d = _data(tmp_path)
    rows = [{"kind": "open", "symbol": "A", "sol": 0.1, "price": 1.0,
             "reason": "copy:X", "mint": "MA"},
            {"kind": "close", "symbol": "A", "fraction": 1.0, "price": 2.0,
             "pnl_usd": 0.5, "reason": "trailing-stop", "mint": "MA"}]
    embeds = format_batch(rows, d, {"MA": 1.0})
    assert len(embeds) == 2
    assert "footer" not in embeds[0]
    assert embeds[-1]["footer"]["text"].startswith("📊 holding")


def test_holdings_embed_fields_and_heartbeat_note(tmp_path):
    d = _data(tmp_path)
    st = {"positions": {
        "M0": {"symbol": "febu", "entry_price": 0.001,
               "path": [[1, 0.0012]], "reason": "copy:WAAAA",
               "leader": "WAAAA", "leader_hands": "paper"},
        "M1": {"symbol": "solo", "entry_price": 0.002,
               "path": [[1, 0.0018]], "reason": "whale-fomo"},
    }}
    json.dump(st, open(os.path.join(d, "trader_state.json"), "w"))
    roster = {"WAAAA": {"net_sol": 5.0, "win_rate": 0.65, "hands": "paper"}}
    e = embed_holdings(d, roster, note="heartbeat 08:35")
    assert e["title"] == "📊 holdings" and e["color"] == COLOR_INFO
    names = [f["name"] for f in e["fields"]]
    assert "febu" in names and "solo" in names
    febu = next(f for f in e["fields"] if f["name"] == "febu")
    assert "+20%" in febu["value"] and "A🧻" in febu["value"]
    solo = next(f for f in e["fields"] if f["name"] == "solo")
    assert "-10%" in solo["value"] and "🧻" not in solo["value"]
    assert e["footer"]["text"] == "heartbeat 08:35"


def test_holdings_embed_empty(tmp_path):
    d = _data(tmp_path)
    e = embed_holdings(d)
    assert e["description"] == "holding nothing" and e["fields"] == []


# ------------------------------------------------------------- packing
def test_pack_caps_at_ten_embeds_per_message():
    embeds = [{"title": f"t{i}", "description": "x"} for i in range(23)]
    msgs = pack_embeds(embeds)
    assert [len(m) for m in msgs] == [10, 10, 3]


def test_pack_respects_total_char_budget():
    big = {"title": "t", "description": "x" * 2500}
    msgs = pack_embeds([big, big, big])
    assert [len(m) for m in msgs] == [2, 1]      # 3rd would cross 6000
    assert all(sum(discordbot._embed_size(e) for e in m) <= EMBED_TOTAL
               for m in msgs)


def test_field_values_truncate_gracefully():
    pos = {"M": {"reason": "whale-fomo", "entry_price": 1.0,
                 "evidence": {"phase": "distribution", "quorum": 1,
                              "organic": 5.0, "fb_total": 100,
                              "fb_holding": 0, "first_seen_px": 0.001,
                              "age_min": 999.0}}}
    e = embed_trade({"kind": "open", "symbol": "X" * 300, "sol": 0.07,
                     "price": 1.0, "reason": "whale-fomo", "mint": "M"},
                    None, None, pos)
    assert len(e["title"]) <= 256
    assert all(len(str(f["value"])) <= EMBED_FIELD for f in e["fields"])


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


def test_failed_delivery_restores_full_tail_cursor_across_rotation(tmp_path):
    d = _data(tmp_path)
    base = os.path.join(d, "ledger.jsonl")
    _write(base, [{"kind": "open", "symbol": "SEEN", "mint": "MS",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"}])
    tail = LedgerTail(d)
    _write(base, [{"kind": "close", "symbol": "OLD-PENDING", "mint": "MS",
                   "price": 2.0, "pnl_usd": 1.0, "fraction": 1.0,
                   "reason": "stop-loss"}])
    os.replace(base, base + ".1")
    _write(base, [{"kind": "open", "symbol": "NEW-FIRST", "mint": "M1",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"},
                  {"kind": "open", "symbol": "NEW-SECOND", "mint": "M2",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"}])

    cursor = tail.snapshot()
    first = tail.poll()
    tail.restore(cursor)
    retried = tail.poll()

    expected = ["OLD-PENDING", "NEW-FIRST", "NEW-SECOND"]
    assert [row["symbol"] for row in first] == expected
    assert [row["symbol"] for row in retried] == expected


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


def test_once_cycle_posts_embeds_and_heartbeat(tmp_path, cfg, monkeypatch):
    d = _data(tmp_path)
    cfg._d["data_dir"] = d
    cfg._d["discord"]["webhook_url"] = "https://discord.example/webhook"
    base = os.path.join(d, "ledger.jsonl")
    sent = []
    monkeypatch.setattr(discordbot, "post_webhook",
                        lambda url, payload: sent.append(payload) or True)
    tail_seed = LedgerTail(d)                      # settle EOF cursor
    tail_seed.save()
    _write(base, [{"kind": "open", "symbol": "A", "mint": "MA",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"}])
    rc = run_pusher(cfg, once=True)
    assert rc == 0
    assert len(sent) == 1
    embeds = sent[0]["embeds"]
    assert embeds[0]["title"].startswith("🟩 BUY A")
    assert embeds[-1]["footer"]["text"].startswith("📊 holding")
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
    assert len(sent) == 1
    hb = sent[0]["embeds"][0]
    assert hb["title"] == "📊 holdings"
    assert "heartbeat" in hb["footer"]["text"]


def test_failed_alert_webhook_replays_without_advancing_cursor(
        tmp_path, cfg, monkeypatch):
    d = _data(tmp_path)
    cfg._d["data_dir"] = d
    cfg._d["discord"]["webhook_url"] = "https://discord.example/webhook"
    alert_path = os.path.join(d, "discord-alerts.jsonl")
    state_path = os.path.join(d, "discord-alert-state.json")
    json.dump({"offset": 0}, open(state_path, "w"))
    _write(alert_path, [{"kind": "live-exit-blocked", "mint": "MA",
                         "symbol": "A", "reason": "stop-loss",
                         "error": "server error", "attempts": 1}])

    sent = []
    monkeypatch.setattr(discordbot, "post_webhook",
                        lambda url, payload: sent.append(payload) and False)
    run_pusher(cfg, once=True)
    assert json.load(open(state_path))["offset"] == 0

    monkeypatch.setattr(discordbot, "post_webhook",
                        lambda url, payload: sent.append(payload) or True)
    run_pusher(cfg, once=True)
    alert_sends = [payload for payload in sent
                   if payload["embeds"][0]["title"].startswith(
                       "LIVE EXIT BLOCKED")]
    assert len(alert_sends) == 2
    assert json.load(open(state_path))["offset"] == os.path.getsize(alert_path)


def test_failed_trade_webhook_replays_without_advancing_cursor(
        tmp_path, cfg, monkeypatch):
    d = _data(tmp_path)
    cfg._d["data_dir"] = d
    cfg._d["discord"]["webhook_url"] = "https://discord.example/webhook"
    base = os.path.join(d, "ledger.jsonl")
    tail = LedgerTail(d)
    tail.offset = 0
    tail.save()
    _write(base, [{"kind": "open", "symbol": "A", "mint": "MA",
                   "price": 1.0, "sol": 0.1, "reason": "copy:X"}])

    sent = []
    monkeypatch.setattr(discordbot, "post_webhook",
                        lambda url, payload: sent.append(payload) and False)
    run_pusher(cfg, once=True)
    assert json.load(open(os.path.join(d, discordbot.STATE_FILE)))["offset"] == 0

    monkeypatch.setattr(discordbot, "post_webhook",
                        lambda url, payload: sent.append(payload) or True)
    run_pusher(cfg, once=True)
    assert len(sent) == 2
    assert json.load(open(os.path.join(d, discordbot.STATE_FILE)))["offset"] == \
        os.path.getsize(base)


# ------------------------------------------------------- leader tier+hands badge
def test_trade_embed_appends_leader_badge():
    roster = {"FLiYfD2zAAAA": {"net_sol": 200.0, "win_rate": 0.75,
                               "hands": "diamond"}}
    buy = embed_trade({"kind": "open", "symbol": "febu", "sol": 0.071,
                       "price": 0.0002, "reason": "copy:FLiYfD"},
                      None, roster)
    assert "`copy:FLiYfD S💎`" in buy["description"]
    sell = embed_trade({"kind": "close", "symbol": "febu", "price": 0.0004,
                        "pnl_usd": 1.45, "fraction": 0.5,
                        "reason": "copy:FLiYfD"}, 0.0002, roster)
    assert "(+100%, copy:FLiYfD S💎)" in sell["title"]


def test_trade_embed_no_badge_for_non_leader_or_unknown():
    roster = {"FLiYfD2zAAAA": {"net_sol": 200.0, "win_rate": 0.75,
                               "hands": "diamond"}}
    fresh = embed_trade({"kind": "open", "symbol": "X", "sol": 0.05,
                         "price": 0.001, "reason": "whale-fomo"}, None,
                        roster)
    assert "`whale-fomo`" in fresh["description"]
    unk = embed_trade({"kind": "open", "symbol": "Y", "sol": 0.05,
                       "price": 0.001, "reason": "copy:ZZZZ"}, None, roster)
    assert "`copy:ZZZZ`" in unk["description"]      # no "?" noise on the wire


# ------------------------------------------------ evidence card on BUY
def test_buy_embed_carries_flags_field():
    pos = {"M": {"reason": "whale-fomo", "entry_price": 1.0,
                 "evidence": {"phase": "distribution", "quorum": 1,
                              "fb_total": 100, "fb_holding": 0}}}
    buy = embed_trade({"kind": "open", "symbol": "csdn", "sol": 0.07,
                       "price": 1.0, "reason": "whale-fomo", "mint": "M"},
                      None, None, pos)
    flags = next(f for f in buy["fields"] if f["name"] == "⚠ flags")
    assert "quorum 1/2" in flags["value"]
    assert "buyers-in 0/100" in flags["value"]
    facts = next(f for f in buy["fields"] if f["name"] == "facts")
    assert "quorum 1" in facts["value"]


def test_buy_embed_clean_says_no_flags():
    pos = {"M": {"reason": "convergence", "entry_price": 1.0,
                 "evidence": {"phase": "markup", "quorum": 2, "organic": 80.0,
                              "fb_total": 100, "fb_holding": 80}}}
    buy = embed_trade({"kind": "open", "symbol": "X", "sol": 0.2,
                       "price": 1.0, "reason": "convergence", "mint": "M"},
                      None, None, pos)
    assert "✓ no flags at entry" in buy["description"]
    assert not any(f["name"] == "⚠ flags" for f in buy["fields"])


def test_buy_embed_without_positions_has_no_card():
    buy = embed_trade({"kind": "open", "symbol": "X", "sol": 0.05,
                       "price": 0.001, "reason": "whale-fomo", "mint": "M"})
    assert buy["fields"] == []
    empty = embed_trade({"kind": "open", "symbol": "X", "sol": 0.05,
                         "price": 0.001, "reason": "whale-fomo",
                         "mint": "M"}, None, None, {"M": {"evidence": {}}})
    assert empty["fields"] == []


def test_close_embed_never_carries_card():
    pos = {"M": {"reason": "whale-fomo", "entry_price": 1.0,
                 "evidence": {"phase": "distribution", "quorum": 1}}}
    sell = embed_trade({"kind": "close", "symbol": "X", "fraction": 1.0,
                        "price": 0.9, "pnl_usd": -0.1, "reason": "stop-loss",
                        "mint": "M"}, 1.0, None, pos)
    assert sell["fields"] == [] and "⚠" not in _text(sell)


def test_format_batch_reads_positions_from_state(tmp_path):
    d = _data(tmp_path)
    st = {"positions": {"M": {"reason": "whale-fomo", "entry_price": 1.0,
                              "evidence": {"phase": "distribution",
                                           "quorum": 1}}}}
    json.dump(st, open(os.path.join(d, "trader_state.json"), "w"))
    embeds = format_batch([{"kind": "open", "symbol": "csdn", "sol": 0.07,
                            "price": 1.0, "reason": "whale-fomo",
                            "mint": "M"}], d, {})
    assert embeds[0]["title"].startswith("🟩 BUY csdn")
    assert any(f["name"] == "⚠ flags" and "quorum 1/2" in f["value"]
               for f in embeds[0]["fields"])


def test_crosschain_attention_embed_says_record_only():
    # 2026-09-05 PONS lesson: a loud non-Solana name the hands can't act on
    row = {"t": 1785882655.0, "kind": "crosschain-attention",
           "chain": "robinhood", "symbol": "PONS",
           "mint": "0x39dbed3a2bd333467115de45665cc57f813c4571",
           "mcap": 24949025.0, "mcap_min": 24373267.0,
           "mcap_max": 26533403.0, "mentions": 4, "handles": 3,
           "handle_list": ["dev0xx_", "gotrillagorilla", "ssjcurrency"],
           "first_seen": 1785881430.4, "first_handle": "dev0xx_",
           "first_tweet_id": "2084763929473954111",
           "first_text": "$stonk on solana very similar to $pons",
           "window_min": 180.0, "record_only": True, "discord": True}
    e = embed_alert(row)
    assert e["title"].startswith("👀 ATTENTION on robinhood")
    assert "PONS" in e["title"]
    assert "RECORD-ONLY" in e["description"]
    assert "cannot trade `robinhood`" in e["description"]
    assert "$24,949,025" in e["description"]
    assert "$24,373,267" in e["description"]
    assert "$26,533,403" in e["description"]
    assert "2026-08-04 22:10 UTC" in e["description"]
    assert "@dev0xx_" in e["description"]
    assert "$stonk on solana" in e["description"]
    names = [f["name"] for f in e["fields"]]
    assert names == ["chain", "CA", "handles"]
    assert "0x39dbed3a2bd333467115de45665cc57f813c4571" in e["fields"][1]["value"]
    assert "@gotrillagorilla" in e["fields"][2]["value"]
    # no CA and no mcap: still renders, no CA field, no crash
    thin = embed_alert({"kind": "crosschain-attention", "chain": "eth",
                        "symbol": "X", "handles": 3, "mentions": 3})
    assert thin["title"] == "👀 ATTENTION on eth — X"
    assert [f["name"] for f in thin["fields"]] == ["chain"]


def test_narrative_digest_embed_renders_stories_and_table_fallback():
    # 2026-09-05: routine reading of the X archive, record-only
    row = {"t": 1788640000.0, "kind": "narrative-digest", "window_h": 6,
           "model": "haiku", "ok": True,
           "meta": "Tokenized stocks on Robinhood Chain dominate the feed.",
           "stories": [
               {"symbol": "PONS", "chain": "robinhood",
                "mcap_now_usd": 24949025.0, "story": "The stock-meme flagship.",
                "why_now": "Nine handles in 82 minutes.", "stage": "crowded",
                "crew_pushed": False},
               {"symbol": "ZCAT", "chain": "sol", "mcap_now_usd": None,
                "story": "A cat on Solana.", "why_now": "Two handles.",
                "stage": "birth", "crew_pushed": True}],
           "solana_angle": "ZCAT is the only Solana name with two handles.",
           "warnings": ["Crew handles push ZCAT."],
           "table": [{"symbol": "PONS", "chain": "robinhood", "handles": 9,
                      "posts": 10, "first_seen": 1788637000.0,
                      "mcap_last": 24949025.0}],
           "rows": 2532, "handles": 900,
           "chain_mix": {"robinhood": 1591, "sol": 302},
           "macro_line": "BTC 12h/30p · ETH 4h/6p", "error": None,
           "record_only": True}
    e = embed_alert(row)
    assert e["title"] == "🗞 WHAT THE FEED IS SAYING — last 6h"
    assert "RECORD-ONLY" in e["description"]
    assert "Tokenized stocks" in e["description"]
    assert "2532 posts" in e["description"] and "robinhood 1591" in e["description"]
    names = [f["name"] for f in e["fields"]]
    assert names == ["1. PONS (robinhood, $24.9M)", "2. ZCAT (sol, ?)",
                     "Solana angle", "warnings", "majors (handles/posts)"]
    assert e["fields"][0]["value"] == (
        "The stock-meme flagship. — Nine handles in 82 minutes. [crowded]")
    assert e["fields"][1]["value"].endswith("[birth] · ⚠ crew-pushed")
    assert "• Crew handles push ZCAT." in e["fields"][3]["value"]
    assert "BTC 12h/30p" in e["fields"][4]["value"]
    # fallback: the model's reply was unusable -> the raw table, no prose
    fb = dict(row, ok=False, meta="", stories=[], solana_angle="",
              warnings=[], error="invalid model reply (table only)")
    e = embed_alert(fb)
    assert "raw table only" in e["description"]
    assert "Tokenized" not in e["description"]
    names = [f["name"] for f in e["fields"]]
    assert names == ["1. PONS (robinhood, $24.9M)", "majors (handles/posts)"]
    assert e["fields"][0]["value"] == "handles 9 · posts 10 · first 19:36 UTC"
