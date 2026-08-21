#!/usr/bin/env python3
"""Owner's project dashboard: everything in memehound on one HTML page.

Not a trading screen — a living map of the machine: every process, every
ear (feed), every lane, every gate, every data file, every experiment,
with live green/red status where it can be checked cheaply (service
state, file freshness, sizes). Regenerates data/project-dashboard.html.

Run once:   python scripts/project-dashboard.py
Run loop:   python scripts/project-dashboard.py --loop 60
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
OUT = DATA / "project-dashboard.html"

sys.path.insert(0, str(ROOT))
from memehound.shadow_store import unique_export_row  # noqa: E402

# ---------------------------------------------------------------- helpers


def age_str(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 90:
        return f"{int(seconds)}s ago"
    if seconds < 5400:
        return f"{int(seconds / 60)}m ago"
    if seconds < 172800:
        return f"{seconds / 3600:.1f}h ago"
    return f"{seconds / 86400:.1f}d ago"


def file_info(path: Path):
    try:
        st = os.stat(path)
        return st.st_size, time.time() - st.st_mtime
    except OSError:
        return None, None


def size_str(n) -> str:
    if n is None:
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def svc_state(unit: str) -> str:
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", unit],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip()
    except Exception:
        return "?"


def proc_running(pattern: str) -> bool:
    try:
        r = subprocess.run(["pgrep", "-f", pattern],
                           capture_output=True, text=True, timeout=5)
        return bool(r.stdout.strip())
    except Exception:
        return False


def dot(ok: bool | None) -> str:
    cls = "ok" if ok else ("bad" if ok is False else "unk")
    return f'<span class="dot {cls}"></span>'


# ---------------------------------------------------------------- content


def gather():
    now = time.time()
    g = {"now": now}

    # processes: (display, plain-words job, unit-or-proc, kind)
    services = [
        ("The bot", "the main brain: radar, buying, selling, dashboard",
         "memehound.service", "svc"),
        ("AG grader (agbook)", "grades every Alpha Gardeners alert 15m/1h/4h",
         "memehound.agbook --loop", "proc"),
        ("AG collector", "other builder's ear: writes AG Telegram alerts",
         "hb:ag-alerts.heartbeat", "hb"),
        ("gmgn X bridge", "pipes gmgn's Twitter-tracker events in",
         "memehound-gmgn-x-bridge.service", "svc"),
        ("gmgn wallet bridge", "pipes gmgn wallet trades in",
         "memehound-gmgn-wallet-bridge.service", "svc"),
        ("gmgn Telegram ear", "13 gmgn alert channels",
         "memehound-gmgn-telegram.service", "svc"),
        ("cielo Telegram ear", "wallet-alert channels",
         "memehound-cielo-telegram-listener.service", "svc"),
        ("v2 bridge", "internal plumbing: raw files -> token book",
         "memehound-v2-bridge.service", "svc"),
        ("Discord notifier", "pushes trade alerts to your Discord",
         "memehound-discord.service", "svc"),
        ("Trade watchdog", "checks every 15 min that entries get placed",
         "memehound-trade-watchdog.service", "svc"),
    ]
    rows = []
    for name, job, target, kind in services:
        if kind == "svc":
            ok = svc_state(target) == "active"
            note = "running" if ok else "STOPPED"
        elif kind == "proc":
            ok = proc_running(target)
            note = "running" if ok else "STOPPED"
        else:
            _, agesec = file_info(DATA / target.split(":", 1)[1])
            ok = agesec is not None and agesec < 300
            note = f"heartbeat {age_str(agesec)}"
        rows.append((ok, name, job, note))
    g["processes"] = rows

    # ears / signal sources: (name, what, file, plain note)
    def rows_last_day(path: Path, tkey="t"):
        n = 0
        sz, _ = file_info(path)
        if sz is None:
            return None
        try:
            with open(path, "rb") as f:
                f.seek(max(0, sz - 3_000_000))
                f.readline()
                cutoff = time.time() - 86400
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    t = r.get(tkey) or 0
                    if isinstance(t, (int, float)) and t >= cutoff:
                        n += 1
        except OSError:
            return None
        return n  # floor: only what fits the 3MB tail

    ears = []
    for name, what, fname in [
        ("Birth stream", "every pump.fun coin being born (~26k/day)",
         "launches.jsonl"),
        ("AG alerts", "9 Alpha Gardeners channels (bought NFT)",
         "ag-alerts.jsonl"),
        ("gmgn Telegram", "13 channels of calls and signals",
         "gmgn_telegram_adapter.jsonl"),
        ("Wallet events", "every buy/sell of ~900 tracked wallets",
         "wallet-events.db"),
        ("X firehose", "tweets from tracked crypto handles",
         "gmgn_x_bridge/status.json"),
        ("Discord alerts", "discord channel captures", "discord-alerts.jsonl"),
    ]:
        p = DATA / fname
        sz, agesec = file_info(p)
        fresh = agesec is not None and agesec < 3600
        ears.append((fresh, name, what,
                     f"{size_str(sz)} · updated {age_str(agesec)}"))
    g["ears"] = ears

    # brain: lanes (static map + config on/off where simple)
    g["lanes"] = [
        ("convergence", "2+ independent tracked wallets buy the same coin",
         "the star earner"),
        ("copy", "one proven roster wallet buys", "steady small earner"),
        ("slow-copy", "wallets that hold for days", "small experiment"),
        ("launch lane", "strong birth patterns", "mostly records"),
        ("smart-inflow", "proven traders pile into a coin", "occasional"),
        ("re-look", "refused coins that got cleaned re-enter", "occasional"),
        ("fresh-green", "graduated coins turning green",
         "self-parking experiment — active again"),
        ("whale-fomo", "old experiment", "retired"),
    ]
    g["gates"] = [
        "safety score (holders, authorities, honeypot round-trip)",
        "rug-family veto (creator's past rugs)",
        "red-candle gate (don't buy a falling knife)",
        "newborn gate (no coins under ~3 min old)",
        "liquidity floor + dust-pair check",
        "2h rug re-buy ban",
        "day budget + crowd sizing rules",
    ]
    g["exits"] = [
        "+40% -> bank a quarter", "frenzy spike -> bank half (blow-off)",
        "+100% -> half of the rest", "45% trailing stop", "-20% stop loss",
        "leader exits -> we exit", "rug/route death -> out instantly",
        "12% micro-bag rides longer",
    ]

    # scoreboard / grading
    marks_sz, marks_age = file_info(DATA / "shadow-scored.jsonl")
    ag_book = {}
    try:
        ag_book = json.loads((DATA / "ag-book.json").read_text())
    except Exception:
        pass
    kinds = ag_book.get("kinds", {})
    graded = sum(v.get("graded240") or 0 for v in kinds.values())
    g["grading"] = {
        "shadow": f"{size_str(marks_sz)} of graded signals, "
                  f"updated {age_str(marks_age)}",
        "ag_marks": ag_book.get("n_marks", 0),
        "ag_graded": graded,
        "ag_kinds": len(kinds),
    }

    # what the bot is DOING right now: recent trades in plain words +
    # what it refused in the last hour and why
    exit_words = {
        "take-profit-quarter": "banked a quarter (+40%)",
        "tp-quarter": "banked a quarter (+40%)",
        "blow-off-bank": "banked half into a frenzy",
        "take-profit-half": "banked half (+100%)",
        "trailing-stop": "trailing stop (kept the gain)",
        "stop-loss": "stop loss (−20%)",
        "leader-exit": "the leader wallet sold, we followed",
        "micro-bag-trail": "micro-bag closed",
        "micro-bag-dead": "micro-bag died",
        "route-stop": "RUG: sell route vanished",
        "conviction-trim": "trimmed on weak conviction",
        "momentum-fade": "momentum faded",
    }
    trades = []
    try:
        rows = []
        sz, _ = file_info(DATA / "ledger.jsonl")
        with open(DATA / "ledger.jsonl", "rb") as f:
            f.seek(max(0, (sz or 0) - 2_000_000))
            f.readline()
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") in ("open", "close"):
                    rows.append(r)
        for r in rows[-14:][::-1]:
            when = time.strftime("%H:%M", time.gmtime(r.get("t", 0)))
            sym = r.get("symbol") or "?"
            if r["kind"] == "open":
                trades.append((None, f"{when} bought {sym} "
                               f"({r.get('reason', '?')})"))
            else:
                pnl = r.get("pnl_usd")
                why = exit_words.get(r.get("reason", ""),
                                     r.get("reason", ""))
                ok = None if pnl is None else pnl >= 0
                amt = "" if pnl is None else f" ${pnl:+.2f}"
                trades.append((ok, f"{when} sold {sym}{amt} — {why}"))
    except OSError:
        pass
    g["trades"] = trades

    reason_words = {
        "low-liquidity": "pool too small",
        "low-safety": "safety score too low",
        "below-green-safety": "safety score too low",
        "safety": "safety score too low",
        "gmgn-rug-ratio": "creator family has rugs",
        "too-old": "coin too old for that lane",
        "too-young": "coin too new (newborn gate)",
        "red-candle": "price falling (knife gate)",
        "low-m5-volume": "too little trading",
        "sensor-watch-only": "watch-only wallet, no copy",
        "rug-ban": "recently rugged, banned 2h",
    }
    merged: dict[str, int] = {}
    try:
        import sqlite3
        con = sqlite3.connect(
            f"file:{DATA / 'memehound.db'}?mode=ro", uri=True, timeout=5)
        cutoff = now - 3600
        for reason, n in con.execute(
                "select reason, count(*) from events where t>? and "
                "decision in ('reject','skip') group by reason "
                "order by count(*) desc limit 12", (cutoff,)):
            part = (reason or "?").split(",")[0]
            word = reason_words.get(part, part)
            merged[word] = merged.get(word, 0) + n
        con.close()
    except Exception:
        pass
    g["refusals"] = sorted(merged.items(), key=lambda x: -x[1])[:7]

    # funnel numbers for the flow view (all cheap: file tails + two
    # indexed queries)
    def tail_count(path: Path, secs: float, tkey="t") -> int | None:
        sz, _ = file_info(path)
        if sz is None:
            return None
        n = 0
        seen_ids = set()
        try:
            with open(path, "rb") as f:
                f.seek(max(0, sz - 3_000_000))
                f.readline()
                cutoff = now - secs
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if (path.name == "shadow-scored.jsonl"
                            and not unique_export_row(r, seen_ids)):
                        continue
                    t = r.get(tkey) or 0
                    if isinstance(t, str):
                        try:
                            import datetime as _dt
                            t = _dt.datetime.fromisoformat(t).timestamp()
                        except ValueError:
                            continue
                    if isinstance(t, (int, float)) and t >= cutoff:
                        n += 1
        except OSError:
            return None
        return n

    flow = {
        "births_h": tail_count(DATA / "launches.jsonl", 3600),
        "ag_h": tail_count(DATA / "ag-alerts.jsonl", 3600),
        "gmgn_h": tail_count(DATA / "gmgn_telegram_adapter.jsonl", 3600,
                             tkey="message_at"),
        "graded_6h": tail_count(DATA / "shadow-scored.jsonl", 6 * 3600,
                                tkey="t0"),
    }
    try:
        import sqlite3
        con = sqlite3.connect(
            f"file:{DATA / 'memehound.db'}?mode=ro", uri=True, timeout=5)
        cutoff = now - 3600
        flow["examined_h"] = con.execute(
            "select count(distinct mint) from events where t>? and "
            "stage='radar'", (cutoff,)).fetchone()[0]
        flow["refused_h"] = con.execute(
            "select count(*) from events where t>? and decision in "
            "('reject','skip')", (cutoff,)).fetchone()[0]
        con.close()
    except Exception:
        flow["examined_h"] = flow["refused_h"] = None
    day0 = time.mktime(__import__("datetime").date.today().timetuple())
    opens = closes = wins = 0
    pnl_day = 0.0
    lane_counts: dict[str, int] = {}
    try:
        sz, _ = file_info(DATA / "ledger.jsonl")
        with open(DATA / "ledger.jsonl", "rb") as f:
            f.seek(max(0, (sz or 0) - 4_000_000))
            f.readline()
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if (r.get("t") or 0) < day0:
                    continue
                if r.get("kind") == "open":
                    opens += 1
                    lane = (r.get("reason") or "?").split(":")[0]
                    lane_counts[lane] = lane_counts.get(lane, 0) + 1
                elif r.get("kind") == "close":
                    closes += 1
                    p = r.get("pnl_usd")
                    if p is not None:
                        pnl_day += p
                        wins += p > 0
    except OSError:
        pass
    flow.update(opens_day=opens, closes_day=closes, wins_day=wins,
                pnl_day=pnl_day,
                lanes_day=sorted(lane_counts.items(),
                                 key=lambda x: -x[1])[:5])
    g["flow"] = flow

    # experiments (keep current by hand)
    g["experiments"] = [
        ("running", "AG 3-day exam — every AG feed graded vs gmgn; "
                    "verdict ~Aug 3"),
        ("running", "AG Tier-1 eyes — AG picks reach radar in ~21s, "
                    "gates judge"),
        ("running", "learned scorer — retrains daily, records predictions, "
                    "gates nothing"),
    ]
    # money one-liner (small, deliberately last)
    money = ""
    try:
        st = json.loads((DATA / "trader_state.json").read_text())
        day = st.get("day_realized_usd", 0.0)
        money = f"made today ${day:+,.2f} (practice money)"
    except Exception:
        pass
    g["money"] = money

    # diary from OWNERS-GUIDE.md
    diary = []
    try:
        txt = (ROOT / "OWNERS-GUIDE.md").read_text()
        m = re.search(r"# DIARY.*?\n(.*)", txt, re.S)
        if m:
            for line in m.group(1).splitlines():
                line = line.strip()
                if line.startswith("**") and line.endswith("**"):
                    diary.append(("date", line.strip("*")))
                elif line.startswith("- "):
                    diary.append(("item", line[2:]))
                elif line and diary and diary[-1][0] == "item":
                    # wrapped markdown continuation line — same entry
                    diary[-1] = ("item", diary[-1][1] + " " + line)
    except OSError:
        pass
    g["diary"] = diary[:40]
    return g


# ---------------------------------------------------------------- render

CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background:#0d1117; color:#c9d1d9; font:14px/1.5 -apple-system,
  'Segoe UI', Roboto, sans-serif; padding:24px; }
h1 { font-size:22px; color:#e6edf3; letter-spacing:.5px; }
.sub { color:#8b949e; margin:4px 0 20px; }
.grid { display:grid; grid-template-columns:repeat(auto-fit,
  minmax(430px, 1fr)); gap:16px; }
.card { background:#161b22; border:1px solid #30363d; border-radius:10px;
  padding:16px 18px; }
.card h2 { font-size:13px; text-transform:uppercase; letter-spacing:1.2px;
  color:#58a6ff; margin-bottom:10px; }
.row { display:flex; gap:10px; padding:5px 0; border-bottom:1px solid
  #21262d; align-items:baseline; }
.row:last-child { border-bottom:none; }
.dot { display:inline-block; width:9px; height:9px; border-radius:50%;
  flex:0 0 9px; position:relative; top:0px; }
.dot.ok { background:#3fb950; box-shadow:0 0 6px #3fb95088; }
.dot.bad { background:#f85149; box-shadow:0 0 6px #f8514988; }
.dot.unk { background:#d29922; }
.name { color:#e6edf3; font-weight:600; flex:0 0 160px;
  font-variant-numeric: tabular-nums; }
.job { color:#8b949e; flex:1; }
.note { color:#6e7681; font-size:12px; white-space:nowrap; }
.tag { font-size:11px; padding:1px 8px; border-radius:10px;
  border:1px solid #30363d; color:#8b949e; }
.tag.run { color:#3fb950; border-color:#3fb95055; }
.tag.wait { color:#d29922; border-color:#d2992255; }
.flow { display:flex; flex-wrap:wrap; gap:6px; align-items:center;
  color:#8b949e; }
.flow b { color:#e6edf3; background:#21262d; padding:3px 10px;
  border-radius:6px; font-weight:600; }
.flow span.arr { color:#58a6ff; }
.diary .row { display:block; }
.d-date { color:#58a6ff; font-weight:700; margin-top:6px; }
.money { color:#8b949e; font-size:12px; margin-top:18px; }
ul { list-style:none; }
ul li { padding:3px 0 3px 14px; position:relative; color:#8b949e; }
ul li:before { content:'·'; position:absolute; left:2px; color:#58a6ff; }
"""


def render(g) -> str:
    e = html.escape
    now_s = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(g["now"]))

    def proc_rows():
        out = []
        for ok, name, job, note in g["processes"]:
            out.append(f'<div class="row">{dot(ok)}<span class="name">'
                       f'{e(name)}</span><span class="job">{e(job)}</span>'
                       f'<span class="note">{e(note)}</span></div>')
        return "\n".join(out)

    def ear_rows():
        out = []
        for ok, name, what, note in g["ears"]:
            out.append(f'<div class="row">{dot(ok)}<span class="name">'
                       f'{e(name)}</span><span class="job">{e(what)}</span>'
                       f'<span class="note">{e(note)}</span></div>')
        return "\n".join(out)

    def lane_rows():
        out = []
        for name, what, note in g["lanes"]:
            out.append(f'<div class="row"><span class="name">{e(name)}'
                       f'</span><span class="job">{e(what)}</span>'
                       f'<span class="note">{e(note)}</span></div>')
        return "\n".join(out)

    def exp_rows():
        out = []
        for state, textv in g["experiments"]:
            cls = "run" if state == "running" else "wait"
            out.append(f'<div class="row"><span class="tag {cls}">'
                       f'{e(state)}</span><span class="job">{e(textv)}'
                       f'</span></div>')
        return "\n".join(out)

    def trade_rows():
        out = []
        for ok, textv in g["trades"]:
            d = "" if ok is None else dot(ok)
            out.append(f'<div class="row">{d}<span class="job">'
                       f'{e(textv)}</span></div>')
        return "\n".join(out) or '<div class="row"><span class="job">'\
            'no trades in the recent window</span></div>'

    def refusal_rows():
        out = []
        for reason, n in g["refusals"]:
            out.append(f'<div class="row"><span class="name">{n}×</span>'
                       f'<span class="job">{e(reason)}</span></div>')
        return "\n".join(out) or '<div class="row"><span class="job">'\
            'none recorded</span></div>'

    def diary_rows():
        out = []
        for kind, textv in g["diary"]:
            if kind == "date":
                out.append(f'<div class="d-date">{e(textv)}</div>')
            else:
                out.append(f'<div class="row"><span class="job">'
                           f'{e(textv)}</span></div>')
        return "\n".join(out)

    gr = g["grading"]
    inner = f"""<h1>MEMEHOUND — the whole project on one page</h1>
<div class="sub">generated {now_s} · refreshes itself every 2 min ·
practice money</div>

<div class="card" style="margin-bottom:16px"><h2>How it works</h2>
<div class="flow"><b>coins are born</b><span class="arr">→</span>
<b>ears hear signals</b><span class="arr">→</span>
<b>radar examines</b><span class="arr">→</span>
<b>gates judge</b><span class="arr">→</span>
<b>lanes buy small</b><span class="arr">→</span>
<b>ladder sells</b><span class="arr">→</span>
<b>everything gets graded</b><span class="arr">→</span>
<b>only proven signals keep a voice</b></div></div>

<div class="grid">
<div class="card"><h2>Processes — what is running</h2>{proc_rows()}</div>
<div class="card"><h2>Ears — where signals come from</h2>{ear_rows()}
<div class="row" style="margin-top:6px"><span class="job">
The scoreboard: {e(gr["shadow"])} · AG exam: {gr["ag_marks"]} calls
tracked, {gr["ag_graded"]} fully graded across {gr["ag_kinds"]} feed
types</span></div></div>
<div class="card"><h2>Lanes — who is allowed to buy</h2>{lane_rows()}</div>
<div class="card"><h2>Gates — what stops a bad buy</h2>
<ul>{"".join(f"<li>{e(x)}</li>" for x in g["gates"])}</ul></div>
<div class="card"><h2>Selling — the exit ladder</h2>
<ul>{"".join(f"<li>{e(x)}</li>" for x in g["exits"])}</ul></div>
<div class="card"><h2>Experiments running</h2>{exp_rows()}</div>
<div class="card"><h2>Happening now — last trades</h2>{trade_rows()}</div>
<div class="card"><h2>Happening now — refused in the last hour</h2>
{refusal_rows()}
<div class="row" style="margin-top:4px"><span class="job">Refusing is
normal — most coins are traps. These are the gates doing their job.
</span></div></div>
<div class="card diary" style="grid-column:1/-1"><h2>Diary — what
happened lately (newest first)</h2>{diary_rows()}</div>
</div>
<div class="money">{e(g["money"])}</div>"""
    nav = ('<div class="sub"><a href="/" style="color:#58a6ff">card view'
           '</a> · <a href="/flow" style="color:#58a6ff">flow view</a>'
           '</div>')
    inner = nav + inner
    full = (f'<!doctype html><html><head><meta charset="utf-8">\n'
            f'<meta http-equiv="refresh" content="120">\n'
            f'<title>memehound — project map</title><style>{CSS}</style>'
            f'</head><body>\n{inner}\n</body></html>')
    # body-only variant for publishing as a hosted snapshot (the publish
    # wrapper supplies the document skeleton)
    art = f"<style>{CSS}</style>\n{inner}"
    return full, art


FLOW_CSS = CSS + """
.stage { max-width:900px; margin:0 auto; }
.node { background:#161b22; border:1px solid #30363d; border-radius:10px;
  padding:14px 18px; text-align:center; }
.node h3 { color:#e6edf3; font-size:15px; margin-bottom:4px; }
.node .big { font-size:26px; font-weight:700; color:#58a6ff;
  font-variant-numeric: tabular-nums; }
.node .why { color:#8b949e; font-size:12px; }
.arrow { text-align:center; color:#58a6ff; font-size:20px; padding:6px 0;
  position:relative; }
.arrow .lbl { font-size:12px; color:#8b949e; display:block; }
.split { display:flex; gap:10px; }
.split .node { flex:1; }
.node.gate { border-color:#d2992255; }
.node.gate .big { color:#d29922; }
.node.lane { border-color:#3fb95055; }
.node.lane .big { color:#3fb950; }
.node.exitn .big { color:#e6edf3; }
.loop { border:1px dashed #58a6ff55; color:#8b949e; border-radius:10px;
  padding:10px 16px; text-align:center; margin-top:10px; }
"""



def render_dataflow(g) -> str:
    """Real flow chart: sources/APIs -> collectors -> files -> brain."""
    import json as _json
    e = html.escape
    now = g["now"]
    now_s = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now))
    f = g["flow"]

    def spent(name, key):
        try:
            d = _json.loads((DATA / name).read_text())
            import datetime as _dt
            if d.get("day") == _dt.date.today().timetuple().tm_yday:
                return d.get(key, 0)
        except Exception:
            pass
        return 0

    helius_mb = (spent("tape-spent.json", "mb")
                 + spent("pool-wss-spent.json", "mb")
                 + spent("wallet-wss-spent.json", "mb"))
    ladder = sum(spent(n, "calls") for n in (
        "sensor-ladder-rocket-spent.json", "sensor-ladder-scare-alch-spent.json",
        "sensor-ladder-san-alch-spent.json", "sensor-ladder-san-spent.json",
        "sensor-ladder-qn-spent.json", "sensor-ladder-grader-spent.json",
        "sensor-fetch-spent.json"))

    def fresh_dot(path):
        _, age = file_info(DATA / path)
        ok = age is not None and age < 3600
        return ("#3fb950" if ok else "#f85149"), (age_str(age))

    W, H = 1440, 900
    NW = {"s": 300, "p": 250, "f": 280, "b": 250}
    X = {"s": 20, "p": 400, "f": 730, "b": 1160}
    DESC = {
      "helius": "Our main paid door into the Solana blockchain. Streams "
        "live trades of coins we hold (the tape), pool updates and wallet "
        "activity. Every use is metered by restart-proof budget governors "
        "so it can never overspend the monthly credits.",
      "ladder": "Six free API keys arranged in a ladder. They carry the "
        "cheap background work — reading what ~500 watch-tier wallets are "
        "doing — so the paid key is saved for the important streams. A "
        "key that fails gets benched automatically.",
      "pump": "A free live stream that announces every new coin the "
        "moment it is born on pump.fun. This is how the bot knows a coin "
        "exists seconds after creation, and how coin age is measured.",
      "prices": "Three free public price services. DexScreener and Gecko "
        "give prices, pools and liquidity for any coin; Jupiter gives "
        "live tradeable quotes. Used for the radar, for marking our "
        "positions, and for grading signals honestly.",
      "gmgnapp": "Data feeds pulled from the gmgn app: a firehose of "
        "crypto-Twitter posts by tracked handles, plus the live trades "
        "of wallets gmgn follows.",
      "tg": "Two Telegram listeners sitting in 13 gmgn channels and the "
        "cielo wallet-alert channels. Every message (coin calls, whale "
        "alerts) is captured and later graded for honesty.",
      "agtg": "The Alpha Gardeners alerts you bought the NFT for — 9 "
        "channels captured by the other builder's collector. Carries "
        "their smart-money alerts plus dossier data (deployer history, "
        "KYC buyer counts) nobody else gives us.",
      "bot": "The main program. Runs the radar that examines coins, the "
        "safety checks, the tracker that watches our wallets, and the "
        "trader that buys and sells practice money.",
      "bridges": "Two small programs that copy gmgn's X-firehose and "
        "wallet-trade data into our own files, so the bot never depends "
        "on gmgn being reachable.",
      "ears": "The two Telegram listener programs (gmgn + cielo). They "
        "only listen and write files — they never trade.",
      "agcol": "The other builder's program. Sits in the AG Telegram "
        "groups, writes every alert to ag-alerts.jsonl within a second, "
        "touches nothing else. A heartbeat file proves it is alive.",
      "agbook": "My grader for AG. Takes every AG call, checks the price "
        "15 minutes, 1 hour and 4 hours later, stamps in what our own "
        "bot did on that coin, and writes the report card that decides "
        "if AG feeds earn a voice (exam verdict ~Aug 3).",
      "v2": "Internal plumbing. Reads the raw files and builds the token "
        "book — one tidy page per coin that the radar can read fast.",
      "launches": "The birth log: one line for every coin we saw born, "
        "with how its first minutes went.",
      "walletdb": "Every buy and sell of every tracked wallet, plus the "
        "live tape of coins we hold. This is what copy and convergence "
        "lanes react to.",
      "eventsdb": "The decision diary. Every examine, every refusal with "
        "its reason, every trade — queryable by coin. When you ask 'why "
        "did it not buy X', the answer is in here.",
      "tokenbook": "One page per coin: merged view of everything every "
        "source said about it. ~300k coins.",
      "gmgnf": "The captured gmgn data: channel calls, X posts, wallet "
        "events — the raw material for grading gmgn's honesty.",
      "agf": "The raw AG alerts exactly as they arrived. Raw text is "
        "sacred: parsers can be re-run later, capture cannot.",
      "board": "THE SCOREBOARD. Every signal from every source, graded "
        "against what the coin actually did at 15m/1h/4h. This file "
        "decides who keeps influence. 24+ signal kinds and counting.",
      "radar": "Examines candidate coins: price, liquidity, holders, "
        "authorities, rug-family history. The gates refuse ~97% — "
        "refusing is the job.",
      "lanes": "The buyers. Each lane has its own trigger rule and its "
        "own record. Convergence (2+ wallets agree) earns most.",
      "exits": "The selling ladder: bank a quarter at +40%, bank into "
        "frenzies, trail the rest, stop at -20%, rug exits instantly, "
        "a 12% micro-bag rides longer.",
      "dash": "The terminal pages 1-6 and this web dashboard.",
      "grade": "The feedback loop. Graded results promote or bench "
        "wallets, channels and feeds. Nothing keeps a voice it has not "
        "earned.",
    }
    nodes = {
      "helius":  ("s", 30,  "Helius API (the paid key)",
                  f"streams+reads · today {helius_mb:,.0f} MB"),
      "ladder":  ("s", 120, "Free RPC keys ×6 (the ladder)",
                  f"wallet reads · today {ladder:,} calls"),
      "pump":    ("s", 210, "PumpPortal (free stream)",
                  f"every birth · {f['births_h'] or '…'}/hour now"),
      "prices":  ("s", 300, "DexScreener · Gecko · Jupiter",
                  "free price + pool APIs"),
      "gmgnapp": ("s", 390, "gmgn app feeds",
                  "X firehose + wallet trades"),
      "tg":      ("s", 480, "Telegram: gmgn 13ch + cielo",
                  f"{f['gmgn_h'] or '…'} msgs/hour now"),
      "agtg":    ("s", 570, "Telegram: AG 9 channels (NFT)",
                  f"{f['ag_h'] or '…'} alerts/hour now"),

      "bot":     ("p", 150, "THE BOT", "radar · tracker · safety · trader"),
      "bridges": ("p", 390, "gmgn bridges ×2", "X + wallet collectors"),
      "ears":    ("p", 480, "Telegram ears ×2", "gmgn + cielo listeners"),
      "agcol":   ("p", 570, "AG collector", "the other builder's"),
      "agbook":  ("p", 700, "agbook grader", "scores every AG call"),
      "v2":      ("p", 260, "v2 bridge", "builds the token book"),

      "launches": ("f", 40,  "launches.jsonl", "every birth"),
      "walletdb": ("f", 130, "wallet-events.db + tape", "tracked wallet buys/sells"),
      "eventsdb": ("f", 220, "memehound.db", "the decision diary"),
      "tokenbook":("f", 310, "token book (v2)", "one page per coin"),
      "gmgnf":    ("f", 430, "gmgn adapter files", "calls + X + wallet events"),
      "agf":      ("f", 570, "ag-alerts.jsonl", "raw AG alerts"),
      "board":    ("f", 700, "the scoreboard", "shadow-scored + ag-marks"),

      "radar":   ("b", 90,  "RADAR + GATES", "examine · refuse traps"),
      "lanes":   ("b", 200, "LANES BUY", "convergence · copy · ..."),
      "exits":   ("b", 310, "EXIT LADDER", "banks · trails · stops"),
      "dash":    ("b", 460, "DASHBOARDS", "pages 1-6 · this page"),
      "grade":   ("b", 640, "GRADING", "voices earned + lost"),
    }
    edges = [
      ("helius","bot","#f85149"), ("ladder","bot","#f85149"),
      ("pump","bot","#58a6ff"), ("prices","bot","#58a6ff"),
      ("gmgnapp","bridges","#3fb950"), ("tg","ears","#3fb950"),
      ("agtg","agcol","#d29922"), ("prices","agbook","#d29922"),
      ("bot","launches","#58a6ff"), ("bot","walletdb","#58a6ff"),
      ("bot","eventsdb","#58a6ff"), ("bridges","gmgnf","#3fb950"),
      ("ears","gmgnf","#3fb950"), ("agcol","agf","#d29922"),
      ("agf","agbook","#d29922"), ("agbook","board","#d29922"),
      ("v2","tokenbook","#8b949e"), ("gmgnf","v2","#8b949e"),
      ("launches","radar","#58a6ff"), ("gmgnf","radar","#3fb950"),
      ("agf","radar","#d29922"), ("walletdb","lanes","#58a6ff"),
      ("tokenbook","radar","#8b949e"), ("eventsdb","dash","#8b949e"),
      ("board","grade","#d29922"),
    ]
    parts = ["<defs>"]
    for c in {c for _,_,c in edges}:
        parts.append(
            f'<marker id="m{c[1:]}" markerWidth="8" markerHeight="8" '
            f'refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" '
            f'fill="{c}"/></marker>')
    parts.append("</defs>")
    for a, b, c in edges:
        ca, ya, ta, _ = nodes[a][0], nodes[a][1], nodes[a][2], 0
        cb, yb = nodes[b][0], nodes[b][1]
        x1 = X[ca] + NW[ca]; y1 = ya + 27
        x2 = X[cb]; y2 = yb + 27
        if ca == cb:  # same column (never used) fallback straight
            x1 = X[ca] + NW[ca] // 2
        mid = (x1 + x2) / 2
        parts.append(
            f'<path d="M{x1},{y1} C{mid},{y1} {mid},{y2} {x2},{y2}" '
            f'fill="none" stroke="{c}" stroke-opacity="0.45" '
            f'stroke-width="1.6" marker-end="url(#m{c[1:]})"/>')
    fresh_map = {"launches": "launches.jsonl", "walletdb": "wallet-events.db",
                 "eventsdb": "memehound.db", "gmgnf":
                 "gmgn_telegram_adapter.jsonl", "agf": "ag-alerts.jsonl",
                 "board": "shadow-scored.jsonl", "tokenbook": "v2"}
    for key, (col, y, title, sub) in nodes.items():
        x = X[col]; w = NW[col]
        tip = e(DESC.get(key, ""))
        parts.append(f'<g><title>{tip}</title>')
        parts.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="54" rx="9" '
            f'fill="#161b22" stroke="#30363d"/>')
        if key in fresh_map:
            color, agestr = fresh_dot(fresh_map[key])
            parts.append(f'<circle cx="{x+14}" cy="{y+18}" r="4" '
                         f'fill="{color}"/>')
            sub = f"{sub} · {agestr}"
        parts.append(f'<text x="{x+26}" y="{y+22}" fill="#e6edf3" '
                     f'font-size="13" font-weight="600">{e(title)}</text>')
        parts.append(f'<text x="{x+26}" y="{y+40}" fill="#8b949e" '
                     f'font-size="11">{e(sub)}</text>')
        parts.append('</g>')
    for label, col in (("SOURCES / APIs", "s"), ("COLLECTORS", "p"),
                       ("DATA ON DISK", "f"), ("THE BRAIN", "b")):
        parts.append(f'<text x="{X[col]}" y="18" fill="#58a6ff" '
                     f'font-size="12" letter-spacing="2" '
                     f'font-weight="700">{label}</text>')
    order = ["s", "p", "f", "b"]
    col_names = {"s": "Sources", "p": "Collectors", "f": "Data on disk",
                 "b": "The brain"}
    gcards = []
    for c in order:
        items = []
        for key, (col, y, title, sub) in sorted(
                nodes.items(), key=lambda kv: kv[1][1]):
            if col != c:
                continue
            items.append(f'<div class="row"><span class="name">'
                         f'{e(title)}</span><span class="job">'
                         f'{e(DESC.get(key, ""))}</span></div>')
        gcards.append(f'<div class="card"><h2>{col_names[c]}</h2>'
                      + "".join(items) + "</div>")
    glossary = "".join(gcards)
    svg = "".join(parts)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="120">
<title>memehound — data flow</title><style>{CSS}
svg text {{ font-family: -apple-system,'Segoe UI',Roboto,sans-serif; }}
</style></head><body>
<h1>MEMEHOUND — live data flow</h1>
<div class="sub">generated {now_s} · refreshes every 2 min · red lines =
paid Helius · green = gmgn · yellow = Alpha Gardeners · blue = free
streams · <a href="/" style="color:#58a6ff">card view</a> ·
<a href="/flow" style="color:#58a6ff">data flow</a></div>
<div style="overflow-x:auto"><svg width="{W}" height="{H}"
viewBox="0 0 {W} {H}">{svg}</svg></div>
<div class="sub" style="margin-top:6px">hover any box for its story —
or read them all here:</div>
<div class="grid">{glossary}</div>
</body></html>"""


def render_flow(g) -> str:
    e = html.escape
    f = g["flow"]
    now_s = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(g["now"]))

    def n(v):
        return "…" if v is None else f"{v:,}" if isinstance(v, int) else v

    lanes = " · ".join(f"{k} {v}" for k, v in f["lanes_day"]) or "none yet"
    reds = f["closes_day"] - f["wins_day"]
    top_refused = " · ".join(f"{r} {c:,}×" for r, c in g["refusals"][:3])
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="120">
<title>memehound — the flow</title><style>{FLOW_CSS}</style></head><body>
<h1>MEMEHOUND — how the machine flows (live numbers)</h1>
<div class="sub">generated {now_s} · refreshes every 2 min · practice
money · <a href="/" style="color:#58a6ff">card view</a> ·
<a href="/flow" style="color:#58a6ff">flow view</a></div>
<div class="stage">
<div class="split">
<div class="node"><h3>Coins born</h3><div class="big">
{n(f["births_h"])}</div><div class="why">last hour, pump.fun births</div>
</div>
<div class="node"><h3>Signals heard</h3><div class="big">
{n(f["ag_h"])} + {n(f["gmgn_h"])}</div>
<div class="why">AG alerts + gmgn Telegram, last hour (plus wallets,
X, discord)</div></div>
</div>
<div class="arrow">▼<span class="lbl">ears feed the radar</span></div>
<div class="node"><h3>Radar examined</h3><div class="big">
{n(f["examined_h"])}</div><div class="why">distinct coins looked at in
the last hour — price, liquidity, safety, rug history</div></div>
<div class="arrow">▼<span class="lbl">every coin faces the gates</span>
</div>
<div class="node gate"><h3>Gates refused</h3><div class="big">
{n(f["refused_h"])}</div><div class="why">refusals in the last hour —
top: {e(top_refused)}. Refusing is the job: most coins are traps.</div>
</div>
<div class="arrow">▼<span class="lbl">the few survivors reach the
lanes</span></div>
<div class="node lane"><h3>Bought today</h3><div class="big">
{f["opens_day"]}</div><div class="why">by lane: {e(lanes)}</div></div>
<div class="arrow">▼<span class="lbl">every position rides the exit
ladder</span></div>
<div class="node exitn"><h3>Sold today</h3><div class="big">
{f["closes_day"]}</div><div class="why">{f["wins_day"]} green ·
{reds} red · net ${f["pnl_day"]:+,.2f} — banks at +40%/+100%/frenzy,
stop at −20%, rugs out instantly, 12% micro-bag rides</div></div>
<div class="arrow">▼<span class="lbl">everything gets graded</span></div>
<div class="node"><h3>Signals graded</h3><div class="big">
{n(f["graded_6h"])}</div><div class="why">calls from the last 6 hours
already scored — every signal graded at 15m/1h/4h against what the coin
really did; grades finish ~4h after each call (AG exam verdict ~Aug 3)
</div></div>
<div class="loop">⟲ the loop: sources that grade well keep their voice —
sources that grade badly lose it. That is the whole machine.</div>
</div>
</body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, metavar="SECONDS")
    args = ap.parse_args()
    while True:
        g = gather()
        full, art = render(g)
        OUT.write_text(full, encoding="utf-8")
        OUT.with_name("project-dashboard-artifact.html").write_text(
            art, encoding="utf-8")
        OUT.with_name("project-flow.html").write_text(
            render_dataflow(g), encoding="utf-8")
        print(f"wrote {OUT}", flush=True)
        if not args.loop:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
