"""Narrative digest: routine reading of the X archive nobody reads (one-shot).

The bridge archives ~17k CA-bearing X posts per 36h into
data/x-permanent/YYYYMM.jsonl.gz and nothing downstream reads them as a
whole. On 2026-09-05 the coordinator read them by hand and found the whole
meta in ten minutes (tokenized stocks on Robinhood Chain, the BNB
Binance-Alpha engine, ZEC spillover). This module makes that reading
routine and keeps it OFF the trading path: aggregate the last N hours per
symbol, hand a <=10 KB packet to one pinned `claude -p` call, validate the
reply strictly, and record the result — a markdown file, latest.json, and
one record-only Discord card. A reply that fails validation is replaced by
the raw table (never the model's prose, never an invented number).

Shape copied from wavecall.py: pinned small model, no tools, journal every
run to data/agents/llm-journal.jsonl (the journal IS the budget counter),
atomic writes, budget/enable knobs that default to off.

Run by hand or the (opt-in) systemd timer:
    .venv/bin/python -m memehound.narrative_digest --once [--hours 6] [--dry-run]

The archive has gzip members with a bad CRC mid-file (2026-09-05 finding):
`gzip.open` stops there, so the reader here walks member by member and
resyncs on the next gzip magic after a torn one.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import subprocess
import sys
import time
import zlib

MAJORS = frozenset({"BTC", "ETH", "SOL", "BNB", "USDT", "USDC"})
GZIP_MAGIC = b"\x1f\x8b\x08"
READ_CHUNK = 1 << 20
MAX_PACKET_KB = 10
TOP_N = 25
SAMPLES = 4
SAMPLE_CHARS = 200
MAX_STORIES = 8
MAX_WARNINGS = 6
STAGES = ("birth", "ignition", "crowded", "fading")
CALL_TIMEOUT_S = 300
MCAP_MAX = 1e12                  # GMGN prints 1e60 junk for some EVM tokens
JOURNAL_KIND = "narrative-digest"
URL_RE = re.compile(r"(?:https?://|www\.)\S+")
WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------- archive
def _find_magic(fh, start: int) -> int:
    """Absolute offset of the next gzip member header at or after start."""
    fh.seek(start)
    base, prev = start, b""
    while True:
        chunk = fh.read(READ_CHUNK)
        if not chunk:
            return -1
        buf = prev + chunk
        i = buf.find(GZIP_MAGIC)
        if i >= 0:
            return base + i
        prev = buf[-(len(GZIP_MAGIC) - 1):]
        base += len(buf) - len(prev)


def _parse_line(line: bytes):
    line = line.strip()
    if not line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def iter_gzip_rows(path: str):
    """Yield JSON rows from a concatenated-member gzip file, member by
    member, resyncing on the next `1f 8b 08` header when a member is torn
    (bad CRC / bad deflate). Rows of a torn member that decoded before the
    error are yielded; everything after the tear is still read."""
    with open(path, "rb") as fh:
        pos = 0                    # absolute start of the current member
        carry = b""                # bytes read past the previous member
        while True:
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            fed = 0
            tail = b""
            try:
                buf = carry
                carry = b""
                while True:
                    if not buf:
                        buf = fh.read(READ_CHUNK)
                        if not buf:
                            break                    # truncated last member
                    fed += len(buf)
                    out = d.decompress(buf)
                    buf = b""
                    if out:
                        tail += out
                        lines = tail.split(b"\n")
                        tail = lines.pop()
                        for line in lines:
                            r = _parse_line(line)
                            if r is not None:
                                yield r
                    if d.eof:
                        break
                r = _parse_line(tail)
                if r is not None:
                    yield r
                if not d.eof:
                    return
                carry = d.unused_data
                pos += fed - len(carry)
                if not carry:
                    carry = fh.read(READ_CHUNK)
                    if not carry:
                        return
            except zlib.error:
                nxt = _find_magic(fh, pos + 1)
                if nxt < 0:
                    return
                pos = nxt
                fh.seek(pos)
                carry = b""


def archive_paths(data_dir: str, start: float, end: float) -> list[str]:
    """Monthly files covering [start, end], oldest first, existing only."""
    months = []
    t = start
    while True:
        m = time.strftime("%Y%m", time.gmtime(t))
        if m not in months:
            months.append(m)
        if m == time.strftime("%Y%m", time.gmtime(end)) or t > end:
            break
        t += 86400.0
    paths = []
    for m in months:
        p = os.path.join(data_dir, "x-permanent", f"{m}.jsonl.gz")
        if os.path.isfile(p):
            paths.append(p)
    return paths


def load_window(data_dir: str, now: float, hours: float) -> list[dict]:
    start = now - hours * 3600.0
    rows = []
    for path in archive_paths(data_dir, start, now):
        for r in iter_gzip_rows(path):
            try:
                t = float(r.get("t") or 0)
            except (TypeError, ValueError):
                continue
            if start <= t <= now + 60:
                rows.append(r)
    return rows


# ---------------------------------------------------------------- aggregate
def _mcap(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if 0 < x < MCAP_MAX else None


def clean_text(s, n: int = SAMPLE_CHARS) -> str:
    s = URL_RE.sub("", str(s or ""))
    return WS_RE.sub(" ", s).strip()[:n]


def aggregate(rows: list[dict]) -> dict:
    """Per-symbol view of the window, ranked by distinct handles. Majors go
    to `macro`, not the coin table."""
    coins: dict[str, dict] = {}
    macro: dict[str, dict] = {}
    handles_all: set[str] = set()
    chain_mix: collections.Counter = collections.Counter()
    for r in rows:
        sym = str(r.get("symbol") or "").strip()
        if not sym or sym == "?":
            continue
        sym = sym.upper()
        handle = str(r.get("screen_name") or "").strip()
        hkey = handle.lower()
        chain = str(r.get("token_chain") or "?").lower()
        try:
            t = float(r.get("t") or 0)
        except (TypeError, ValueError):
            t = 0.0
        if hkey:
            handles_all.add(hkey)
        chain_mix[chain] += 1
        if sym in MAJORS:
            m = macro.setdefault(sym, {"handles": set(), "posts": 0})
            m["posts"] += 1
            if hkey:
                m["handles"].add(hkey)
            continue
        c = coins.get(sym)
        if c is None:
            c = coins[sym] = {"symbol": sym, "handles": set(), "posts": 0,
                              "chains": collections.Counter(),
                              "mints": collections.Counter(),
                              "mint_chain": {},
                              "first_seen": t, "mcaps": [], "texts": []}
        c["posts"] += 1
        if hkey:
            c["handles"].add(hkey)
        c["chains"][chain] += 1
        mint = str(r.get("mint") or "")
        if mint:
            c["mints"][mint] += 1
            c["mint_chain"].setdefault(mint, chain)
        if t < c["first_seen"]:
            c["first_seen"] = t
        mc = _mcap(r.get("token_market_cap"))
        if mc is not None:
            # keyed by contract: a ticker twin on another chain must not
            # print as a 99.9% crash of this one (2026-09-05 dry-run: the
            # $4k Solana STONK merged with the $94M Robinhood STONK)
            c["mcaps"].append((mint, t, mc))
        text = clean_text(r.get("content_text"))
        if text and handle:
            c["texts"].append((t, handle, text))

    out = []
    for c in coins.values():
        top_mint = c["mints"].most_common(1)[0][0] if c["mints"] else ""
        mcaps = sorted((t, m) for mint, t, m in c["mcaps"] if mint == top_mint)
        samples, seen = [], set()
        for t, handle, text in sorted(c["texts"]):
            if handle.lower() in seen:
                continue
            seen.add(handle.lower())
            samples.append({"t": t, "handle": handle, "text": text})
            if len(samples) >= SAMPLES:
                break
        chains = dict(c["chains"].most_common())
        out.append({
            "symbol": c["symbol"],
            "handles": len(c["handles"]),
            "handle_set": c["handles"],
            "posts": c["posts"],
            "chain": c["mint_chain"].get(top_mint)
            or (next(iter(chains)) if chains else "?"),
            "chains": chains,
            "mint": top_mint,
            "mints": len(c["mints"]),        # distinct contracts = twins
            "first_seen": c["first_seen"],
            "mcap_min": min(m for _, m in mcaps) if mcaps else None,
            "mcap_max": max(m for _, m in mcaps) if mcaps else None,
            "mcap_last": mcaps[-1][1] if mcaps else None,
            "samples": samples,
        })
    out.sort(key=lambda c: (-c["handles"], -c["posts"], c["first_seen"],
                            c["symbol"]))
    return {
        "coins": out,
        "macro": {s: {"handles": len(m["handles"]), "posts": m["posts"]}
                  for s, m in sorted(macro.items())},
        "rows": len(rows),
        "handles": len(handles_all),
        "chain_mix": dict(chain_mix.most_common()),
    }


def fade_handles(data_dir: str) -> set[str]:
    """The kol-book's fade tier: handles whose calls measured as dumps."""
    try:
        book = json.load(open(os.path.join(data_dir, "kol-book-x.json"),
                              encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    fade = book.get("fade") if isinstance(book, dict) else None
    if not isinstance(fade, list):
        return set()
    return {str(h).lower() for h in fade if h}


# ---------------------------------------------------------------- packet
def _hhmm(t) -> str:
    try:
        return time.strftime("%H:%M", time.gmtime(float(t)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _packet_coin(c: dict, crew: set[str], n_samples: int,
                 chars: int) -> dict:
    d = {
        "symbol": c["symbol"], "chain": c["chain"], "chains": c["chains"],
        "handles": c["handles"], "posts": c["posts"],
        "contracts": c.get("mints", 0),
        "first_seen_utc": _hhmm(c["first_seen"]),
        "mcap_min_usd": c["mcap_min"], "mcap_max_usd": c["mcap_max"],
        "mcap_last_usd": c["mcap_last"],
        "crew_handles": len((c.get("handle_set") or set()) & crew),
    }
    if n_samples > 0:
        d["samples"] = [f"@{s['handle']}: {s['text'][:chars]}"
                        for s in c["samples"][:n_samples]]
    return d


def packet_bytes(packet: dict) -> int:
    return len(json.dumps(packet, ensure_ascii=False).encode("utf-8"))


def build_packet(agg: dict, crew: set[str], now: float, hours: float,
                 top_n: int = TOP_N) -> dict:
    """<=10 KB, deterministic: shrink samples, then coins, until it fits."""
    seen_crew = sorted(
        h for h in crew
        if any(h in (c.get("handle_set") or set()) for c in agg["coins"]))
    ladder = [(SAMPLES, SAMPLE_CHARS, top_n), (3, 160, top_n), (2, 120, top_n),
              (2, 120, 20), (1, 100, 20), (1, 100, 15), (1, 80, 10),
              (0, 0, 10), (0, 0, 5)]
    packet = {}
    for n_samples, chars, n_coins in ladder:
        packet = {
            "window_h": hours,
            "asked_at_utc": time.strftime("%F %T", time.gmtime(now)),
            "rows": agg["rows"],
            "distinct_handles": agg["handles"],
            "chain_mix": agg["chain_mix"],
            "coins": [_packet_coin(c, crew, n_samples, chars)
                      for c in agg["coins"][:n_coins]],
            "macro": agg["macro"],
            "crew_handles_seen": seen_crew[:40],
        }
        if packet_bytes(packet) <= MAX_PACKET_KB * 1024:
            return packet
    packet["crew_handles_seen"] = seen_crew[:10]
    return packet


def render_prompt(packet: dict) -> str:
    return f"""You are reading a crypto Twitter firehose: posts that name a token \
contract, collected by a trading bot's X bridge. Below is an aggregate of the \
last {packet.get('window_h')} hours — the top coins by DISTINCT posting handles \
(with chain mix, market cap min/max/last in the window — measured on the most-\
posted contract only; `contracts` > 1 means same-ticker twins exist on other \
chains and their posts are mixed into the counts — first-seen time, and a few \
earliest sample posts), the major-coin mentions, and a list of handles \
measured as paid/crew dumpers (their pushes are exit liquidity — discount them; \
crew_handles is how many of a coin's handles are on that list).

Packet:
{json.dumps(packet, indent=1, ensure_ascii=False)}

Rules: only name symbols that appear in the packet. Do not invent market caps: \
mcap_now_usd must be the packet's mcap_last_usd or null. One sentence each, \
concrete, no hedging. Most important story first.

Output ONLY a JSON object, no other text:
{{"meta": "<1-2 sentences naming the dominant narrative and its chain>",
 "stories": [{{"symbol": "<from packet>", "chain": "<chain>",
              "mcap_now_usd": <number or null>,
              "story": "<1 sentence: what this coin/name is>",
              "why_now": "<1 sentence: why the feed is on it right now>",
              "stage": "birth|ignition|crowded|fading",
              "crew_pushed": <true|false>}}],
 "solana_angle": "<1 sentence on what if anything is moving on Solana>",
 "warnings": ["<short warning about traps in this window>"]}}
stories: at most {MAX_STORIES}. warnings: at most {MAX_WARNINGS}."""


# ---------------------------------------------------------------- model
def run_claude(prompt: str, model: str) -> dict:
    """One pinned-model call, no tools. Returns text plus cost/tokens when
    the CLI prints them (--output-format json); raw stdout otherwise."""
    out = subprocess.run(
        ["claude", "-p", prompt, "--model", model,
         "--allowedTools", "",                     # reading only, no tools
         "--output-format", "json"],
        capture_output=True, text=True, timeout=CALL_TIMEOUT_S)
    res = {"text": out.stdout or "", "cost_usd": None, "tokens_in": None,
           "tokens_out": None, "rc": out.returncode,
           "stderr": (out.stderr or "")[:300]}
    try:
        d = json.loads(out.stdout or "")
    except ValueError:
        return res
    if isinstance(d, dict) and "result" in d:
        res["text"] = str(d.get("result") or "")
        res["cost_usd"] = d.get("total_cost_usd")
        usage = d.get("usage") or {}
        if isinstance(usage, dict):
            # the prompt lands as cache-creation tokens (measured 2026-09-05:
            # input_tokens 10, cache_creation 23,906) — count all input
            ins = [usage.get(k) for k in ("input_tokens",
                                          "cache_creation_input_tokens",
                                          "cache_read_input_tokens")]
            res["tokens_in"] = sum(int(x) for x in ins
                                   if isinstance(x, (int, float))) or None
            res["tokens_out"] = usage.get("output_tokens")
            res["cache_read"] = usage.get("cache_read_input_tokens")
            res["cache_create"] = usage.get("cache_creation_input_tokens")
    return res


def _str(v, n: int) -> str | None:
    return str(v).strip()[:n] if isinstance(v, str) else None


def parse_digest(text: str, known_symbols: set[str]) -> dict | None:
    """Strict: the shape, the types, the stage vocabulary, the story cap,
    and every story symbol must come from the packet. None = fall back."""
    text = text or ""
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        d = json.loads(text[a:b + 1])
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    meta = _str(d.get("meta"), 600)
    if not meta:
        return None
    stories = d.get("stories")
    if not isinstance(stories, list) or len(stories) > MAX_STORIES:
        return None
    known = {s.upper() for s in known_symbols}
    out_stories = []
    for s in stories:
        if not isinstance(s, dict):
            return None
        sym = _str(s.get("symbol"), 40)
        if not sym or sym.upper() not in known:
            return None
        mc = s.get("mcap_now_usd")
        if mc is not None and not isinstance(mc, (int, float)):
            return None
        story, why = _str(s.get("story"), 400), _str(s.get("why_now"), 400)
        stage = s.get("stage")
        crew = s.get("crew_pushed")
        if story is None or why is None or stage not in STAGES \
                or not isinstance(crew, bool):
            return None
        out_stories.append({
            "symbol": sym.upper(), "chain": _str(s.get("chain"), 30) or "?",
            "mcap_now_usd": float(mc) if mc is not None else None,
            "story": story, "why_now": why, "stage": stage,
            "crew_pushed": crew})
    angle = _str(d.get("solana_angle"), 500)
    if angle is None:
        return None
    warnings = d.get("warnings", [])
    if not isinstance(warnings, list) or len(warnings) > MAX_WARNINGS \
            or not all(isinstance(w, str) for w in warnings):
        return None
    return {"meta": meta, "stories": out_stories, "solana_angle": angle,
            "warnings": [w.strip()[:300] for w in warnings if w.strip()]}


def _pin_mcaps(digest: dict, coins: list[dict]) -> dict:
    """Never invent: the card shows the packet's last mcap, not the model's."""
    last = {c["symbol"]: c["mcap_last"] for c in coins}
    chain = {c["symbol"]: c["chain"] for c in coins}
    for s in digest["stories"]:
        s["mcap_now_usd"] = last.get(s["symbol"])
        if s["chain"] == "?" or s["chain"] not in (
                chain.get(s["symbol"]), "?"):
            s["chain"] = chain.get(s["symbol"], s["chain"])
    return digest


# ---------------------------------------------------------------- outputs
def _usd(x) -> str:
    if x is None:
        return "?"
    x = float(x)
    if x >= 1e9:
        return f"${x / 1e9:.2f}B"
    if x >= 1e6:
        return f"${x / 1e6:.1f}M"
    if x >= 1e3:
        return f"${x / 1e3:.0f}k"
    return f"${x:.0f}"


def _table_rows(coins: list[dict], n: int) -> list[dict]:
    return [{"symbol": c["symbol"], "chain": c["chain"],
             "chains": c["chains"], "handles": c["handles"],
             "posts": c["posts"], "first_seen": c["first_seen"],
             "mcap_min": c["mcap_min"], "mcap_max": c["mcap_max"],
             "mcap_last": c["mcap_last"], "mint": c["mint"],
             "mints": c.get("mints", 0),
             "crew_handles": c.get("crew_handles", 0),
             "samples": c["samples"]} for c in coins[:n]]


def macro_line(macro: dict) -> str:
    if not macro:
        return "none"
    return " · ".join(f"{s} {m['handles']}h/{m['posts']}p"
                      for s, m in macro.items())


def render_markdown(now: float, hours: float, agg: dict, digest: dict | None,
                    table: list[dict], crew_seen: list[str], model: str,
                    call: dict | None, error: str | None) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now))
    mix = ", ".join(f"{k} {v}" for k, v in list(agg["chain_mix"].items())[:6])
    L = [f"# What the feed is saying — last {hours:g}h ({stamp})", "",
         f"{agg['rows']} posts · {agg['handles']} distinct handles · "
         f"chains: {mix or 'none'}", ""]
    if digest is None:
        L += ["## Model reply unusable — raw table only",
              f"(no model text is shown; reason: {error or 'unknown'})", ""]
    else:
        L += ["## Meta", digest["meta"], "", "## Stories"]
        for s in digest["stories"]:
            L.append(f"- **{s['symbol']}** ({s['chain']}, "
                     f"{_usd(s['mcap_now_usd'])}): {s['story']} — "
                     f"{s['why_now']} [{s['stage']}]"
                     + (" (crew-pushed)" if s["crew_pushed"] else ""))
        if not digest["stories"]:
            L.append("- (none)")
        L += ["", "## Solana angle", digest["solana_angle"] or "(none)", "",
              "## Warnings"]
        L += [f"- {w}" for w in digest["warnings"]] or ["- (none)"]
        L.append("")
    L += [f"## Table — top {len(table)} by distinct handles", "",
          "| # | symbol | chain mix | CAs | handles | posts | first (UTC) | "
          "mcap min → max (last, top CA) | crew |",
          "|---|---|---|---|---|---|---|---|---|"]
    for i, c in enumerate(table, 1):
        mix = " ".join(f"{k}:{v}" for k, v in c["chains"].items())
        L.append(f"| {i} | {c['symbol']} | {mix} | {c.get('mints', 0)} | "
                 f"{c['handles']} | "
                 f"{c['posts']} | {_hhmm(c['first_seen'])} | "
                 f"{_usd(c['mcap_min'])} → {_usd(c['mcap_max'])} "
                 f"({_usd(c['mcap_last'])}) | {c['crew_handles']} |")
    L.append("")
    for c in table:
        if c["samples"]:
            L.append(f"**{c['symbol']}**"
                     + (f" `{c['mint']}`" if c["mint"] else ""))
            for s in c["samples"][:2]:
                L.append(f"> {_hhmm(s['t'])} @{s['handle']}: {s['text']}")
            L.append("")
    L += ["## Macro", macro_line(agg["macro"]), "",
          "## Crew handles seen in window",
          " ".join(f"@{h}" for h in crew_seen) or "(none)", ""]
    if call is not None:
        L.append(f"model: {model} · cost: {call.get('cost_usd')} · tokens "
                 f"in/out: {call.get('tokens_in')}/{call.get('tokens_out')}")
    return "\n".join(L) + "\n"


def write_atomic_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _append_jsonl(path: str, row: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _today(ts: float) -> str:
    return time.strftime("%Y%m%d", time.gmtime(ts))


def runs_today(journal_path: str, now: float) -> int:
    """Digest rows journaled today (UTC) — failed calls count: they cost."""
    n = 0
    try:
        with open(journal_path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("kind") == JOURNAL_KIND and \
                        _today(float(d.get("t") or 0)) == _today(now):
                    n += 1
    except OSError:
        pass
    return n


# ---------------------------------------------------------------- one-shot
def run_once(data_dir: str, *, enabled: bool, window_h: float, model: str,
             runs_per_day: int, top_n: int = TOP_N, runner=run_claude,
             now: float | None = None, dry_run: bool = False) -> dict:
    """Aggregate -> one model call -> validated digest (or the raw table)
    -> md + latest.json + one Discord row + one journal row. Dry-run does
    the call and returns the markdown; it writes nothing."""
    now = now or time.time()
    if not enabled and not dry_run:
        return {"status": "disabled",
                "message": "narrative.enabled is false in config.yaml — "
                           "set it true, or pass --dry-run"}
    journal_path = os.path.join(data_dir, "agents", "llm-journal.jsonl")
    used = runs_today(journal_path, now)
    if used >= int(runs_per_day or 0):
        return {"status": "budget-spent", "runs_today": used,
                "runs_per_day": runs_per_day}
    rows = load_window(data_dir, now, window_h)
    if not rows:
        return {"status": "no-rows", "window_h": window_h}
    agg = aggregate(rows)
    crew = fade_handles(data_dir)
    for c in agg["coins"]:
        c["crew_handles"] = len(c["handle_set"] & crew)
    packet = build_packet(agg, crew, now, window_h, top_n=top_n)
    prompt = render_prompt(packet)
    known = {c["symbol"] for c in packet["coins"]}

    # `error` is what the outputs show (never the model's words);
    # `detail` is the journal's debugging snippet, like wavecall's.
    error = detail = None
    call: dict | None = None
    try:
        call = runner(prompt, model)
        if isinstance(call, str):
            call = {"text": call}
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        error = detail = f"{type(e).__name__}: {e}"[:300]
        call = None
    digest = None
    if call is not None:
        text = str(call.get("text") or "")
        digest = parse_digest(text, known)
        if digest is None:
            error = "invalid model reply (table only)"
            detail = f"invalid model reply: {text[:200]!r}"
        else:
            digest = _pin_mcaps(digest, agg["coins"])
    ok = digest is not None

    table = _table_rows(agg["coins"], top_n)
    crew_seen = packet["crew_handles_seen"]
    md = render_markdown(now, window_h, agg, digest, table, crew_seen, model,
                         call, error)
    if dry_run:
        return {"status": "dry-run", "ok": ok, "markdown": md,
                "digest": digest, "error": error, "packet_kb":
                round(packet_bytes(packet) / 1024, 2), "call": call}

    stamp = time.strftime("%Y%m%dT%H%MZ", time.gmtime(now))
    ndir = os.path.join(data_dir, "narrative")
    md_path = os.path.join(ndir, f"{stamp}.md")
    write_atomic_text(md_path, md)
    latest = {
        "t": now, "utc": time.strftime("%F %T", time.gmtime(now)),
        "window_h": window_h, "model": model, "ok": ok, "error": error,
        "digest": digest, "table": table, "macro": agg["macro"],
        "rows": agg["rows"], "handles": agg["handles"],
        "chain_mix": agg["chain_mix"], "crew_seen": crew_seen,
        "cost_usd": (call or {}).get("cost_usd"),
        "tokens_in": (call or {}).get("tokens_in"),
        "tokens_out": (call or {}).get("tokens_out"),
        "md_path": md_path,
    }
    write_atomic_text(os.path.join(ndir, "latest.json"),
                      json.dumps(latest, indent=1))
    _append_jsonl(os.path.join(data_dir, "discord-alerts.jsonl"), {
        "t": now, "kind": "narrative-digest", "window_h": window_h,
        "model": model, "ok": ok,
        "meta": digest["meta"] if ok else "",
        "stories": digest["stories"] if ok else [],
        "solana_angle": digest["solana_angle"] if ok else "",
        "warnings": digest["warnings"] if ok else [],
        "table": [{k: c[k] for k in ("symbol", "chain", "handles", "posts",
                                     "first_seen", "mcap_last")}
                  for c in table[:MAX_STORIES]],
        "rows": agg["rows"], "handles": agg["handles"],
        "chain_mix": dict(list(agg["chain_mix"].items())[:4]),
        "macro_line": macro_line(agg["macro"]),
        "error": error, "md_path": md_path, "record_only": True,
    })
    jrow = {"t": now, "kind": JOURNAL_KIND, "model": model, "ok": ok,
            "window_h": window_h, "rows": agg["rows"],
            "packet_kb": round(packet_bytes(packet) / 1024, 2),
            "cost_usd": (call or {}).get("cost_usd"),
            "tokens_in": (call or {}).get("tokens_in"),
            "tokens_out": (call or {}).get("tokens_out")}
    if detail:
        jrow["error"] = detail
    _append_jsonl(journal_path, jrow)
    return {"status": "ok" if ok else "fallback", "md_path": md_path,
            "error": error, "stories": len(digest["stories"]) if ok else 0}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="memehound narrative digest — read the X archive, "
                    "one pinned model call, record-only outputs")
    ap.add_argument("--once", action="store_true",
                    help="run one digest now (the only mode)")
    ap.add_argument("--hours", type=float, default=None,
                    help="window in hours (default narrative.window_h)")
    ap.add_argument("--dry-run", action="store_true",
                    help="call the model, print the digest, write nothing")
    ap.add_argument("--data", default="data")
    ap.add_argument("--config", default="config.yaml")
    args = ap.parse_args(argv)
    if not args.once:
        ap.error("pass --once (this runner has no loop)")
    from .config import load
    cfg = load(args.config)
    n = cfg.narrative
    out = run_once(
        args.data, enabled=bool(n.enabled),
        window_h=float(args.hours or n.window_h), model=str(n.model),
        runs_per_day=int(n.runs_per_day), top_n=int(n.top_n),
        dry_run=args.dry_run)
    status = out.get("status")
    if status == "disabled":
        print(f"narrative-digest: refused — {out['message']}", file=sys.stderr)
        return 2
    if status == "dry-run":
        print(out["markdown"])
        print(json.dumps({k: out[k] for k in ("status", "ok", "error",
                                              "packet_kb", "call")},
                         indent=1, default=str))
        return 0
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
