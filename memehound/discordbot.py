"""discordbot — live trade notifications to a Discord channel, via webhook.

The user's ask: "a live message whenever the bot makes a trade and sells —
and active positions as well." So this is a zero-dependency PUSHER, not a
bot account: no gateway, no commands, no discord.py — one urllib POST per
batch to a channel webhook URL.

Passive by construction (pulse.py doctrine): follows data/ledger.jsonl by
byte offset (persisted, rotation-safe), reads trader_state.json for the
active-positions footer, and never writes into the trader's files (its own
cursor lives in data/discord-push-state.json).

Message shapes:
    🟩 BUY HBULL 0.066 SOL @ $0.00116 (whale-fomo)
    🟥 SELL HBULL 50% @ $0.00237 (+104%, take-profit-half) pnl +$1.45
    📊 holding 3: HBULL +42% · febu −8% · BULLCAT +5%
The footer rides every trade batch; a standalone heartbeat repeats it every
discord.heartbeat_h hours (0 = off) so quiet stretches still show holdings.

Run: .venv/bin/python -m memehound.discordbot (systemd/memehound-discord
.service). With no webhook URL configured it logs one line and exits 0, so
an unconfigured install never flaps.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.request

from .models import evidence_compact, leader_badge

DISCORD_LIMIT = 1990            # official cap 2000; keep headroom
POLL_S = 2.0                    # batch window: rows landing together push together
RETRIES = (2, 4, 8)             # seconds between webhook retry attempts
STATE_FILE = "discord-push-state.json"


# ------------------------------------------------------------------ readers
def _json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def ledger_paths(data_dir: str) -> list[str]:
    """Oldest-first: rotated generations (numeric suffix), then the live file."""
    base = os.path.join(data_dir, "ledger.jsonl")
    gens = []
    try:
        for name in os.listdir(data_dir):
            suffix = name[len("ledger.jsonl."):]
            if name.startswith("ledger.jsonl.") and suffix.isdigit():
                gens.append((int(suffix), os.path.join(data_dir, name)))
    except OSError:
        pass
    return [p for _, p in sorted(gens)] + [base]


# ------------------------------------------------------------------ formats
def money(x: float) -> str:
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


def _px(p) -> str:
    if not p:
        return "?"
    return f"${p:,.6f}".rstrip("0").rstrip(".") if p < 1 else f"${p:,.4f}"


def _via_with_badge(reason: str, roster: dict | None) -> str:
    """'copy:FLiYfD S💎' — append the leader's tier+hands when the reason
    names a roster wallet. Unknown/rotated leaders read '?'; non-leader
    reasons pass through unchanged."""
    reason = str(reason or "")
    for pre, n in (("copy:", 5), ("slow-copy:", 10), ("inflow:", 7)):
        if reason.startswith(pre):
            row = _roster_match(reason[n:].split("+", 1)[0], roster)
            return f"{reason} {leader_badge(row)}" if row else reason
    return reason


def _roster_match(code: str, roster: dict | None) -> dict | None:
    if not code or not roster:
        return None
    if code in roster:
        return roster[code]
    hits = [a for a in roster if str(a).startswith(code)]
    return roster[hits[0]] if len(hits) == 1 else None


def fmt_trade_line(row: dict, entry_price: float | None = None,
                   roster: dict | None = None,
                   positions: dict | None = None) -> str | None:
    """One push line per ledger row. entry_price (from the matching open,
    when known) turns the sell into '(+104%, reason)'; roster adds the
    leader's tier+hands badge to a copy/inflow via; positions (mint ->
    state dict from trader_state.json) adds the compact evidence card to a
    BUY so red flags reach the phone the moment the bot enters."""
    kind = row.get("kind")
    sym = row.get("symbol") or (row.get("mint") or "?")[:8]
    price = row.get("price")
    via = _via_with_badge(row.get("reason", "?"), roster)
    if kind == "open":
        line = (f"🟩 BUY {sym} {row.get('sol', 0):.3f} SOL"
                f" @ {_px(price)} ({via})")
        pos = (positions or {}).get(row.get("mint") or "")
        if isinstance(pos, dict) and isinstance(pos.get("evidence"), dict) \
                and any(v is not None for v in pos["evidence"].values()):
            line += "\n   " + evidence_compact(pos)
        return line
    if kind == "close":
        pnl = row.get("pnl_usd")
        if pnl is None:
            return None
        dot = "🟢" if pnl >= 0 else "🔴"
        frac = row.get("fraction")
        part = (f" {int(frac * 100)}%"
                if isinstance(frac, (int, float)) and 0 < frac < 1 else "")
        move = (f"{(price / entry_price - 1) * 100:+.0f}%, "
                if price and entry_price else "")
        return (f"{dot} SELL {sym}{part} @ {_px(price)}"
                f" ({move}{via}) pnl {money(pnl)}")
    return None


def load_rosters(data_dir: str) -> dict:
    """Fast + slow rosters merged for leader lookups (fast wins on overlap)."""
    slow = _json(os.path.join(data_dir, "slow-tracked.json"), {})
    fast = _json(os.path.join(data_dir, "tracked.json"), {})
    return {**(slow if isinstance(slow, dict) else {}),
            **(fast if isinstance(fast, dict) else {})}


def _position_badge(p: dict, roster: dict) -> str:
    """Leader tier+hands for a held position, '' for non-leader lanes."""
    reason = str(p.get("reason") or "")
    lane = reason.split(":", 1)[0]
    if lane not in ("copy", "slow-copy", "inflow") and reason != "convergence":
        return ""
    leader = str(p.get("leader") or "")
    row = roster.get(leader) if leader else None
    if row is None:
        for pre, n in (("copy:", 5), ("slow-copy:", 10), ("inflow:", 7)):
            if reason.startswith(pre):
                row = _roster_match(reason[n:].split("+", 1)[0], roster)
                break
    if row is None:              # leader not on any roster — no badge noise
        return ""
    return leader_badge(row, hands=str(p.get("leader_hands") or ""))


def positions_footer(data_dir: str, roster: dict | None = None) -> str:
    """'📊 holding 3: HBULL +42% (S💎) · febu −8%' — unrealized % from the
    position's persisted price path (entry vs last recorded print); falls
    back to entry price + age when no path point exists yet. The badge is
    the leader's tier+hands where the via names one."""
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    ps = st.get("positions") or {}
    if not ps:
        return "📊 holding nothing"
    if roster is None:
        roster = load_rosters(data_dir)
    bits = []
    for p in ps.values():
        sym = (p.get("symbol") or "?")[:10]
        entry = p.get("entry_price") or 0
        path = p.get("path") or []
        last = path[-1][1] if path and len(path[-1]) >= 2 else None
        if entry and last:
            core = f"{sym} {(last / entry - 1) * 100:+.0f}%"
        else:
            age_h = (time.time() - (p.get("opened") or time.time())) / 3600
            core = f"{sym} @{_px(entry)} {age_h:.1f}h"
        badge = _position_badge(p, roster)
        bits.append(f"{core} ({badge})" if badge and badge != "?" else core)
    return f"📊 holding {len(ps)}: " + " · ".join(bits)


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Split on line boundaries; a single overlong line is hard-cut."""
    if len(text) <= limit:
        return [text] if text.strip() else []
    chunks, cur, cur_len = [], [], 0
    for line in text.split("\n"):
        while len(line) > limit:
            head, line = line[:limit], line[limit:]
            if cur:
                chunks.append("\n".join(cur))
                cur, cur_len = [], 0
            chunks.append(head)
        if cur_len + len(line) + 1 > limit:
            chunks.append("\n".join(cur))
            cur, cur_len = [], 0
        cur.append(line)
        cur_len += len(line) + 1
    if cur:
        chunks.append("\n".join(cur))
    return [c for c in chunks if c.strip()]


# ------------------------------------------------------------------ webhook
def post_webhook(url: str, text: str) -> bool:
    """POST one message; retry with backoff. Returns False after the last
    failure — the caller drops the batch rather than blocking the tail."""
    body = json.dumps({"content": text,
                       "allowed_mentions": {"parse": []}}).encode("utf-8")
    for i, wait in enumerate((0,) + RETRIES):
        if wait:
            time.sleep(wait)
        try:
            req = urllib.request.Request(
                url, data=body,
                headers={"Content-Type": "application/json",
                         "User-Agent": "memehound-discord/1"})
            with urllib.request.urlopen(req, timeout=15):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 429:            # rate limited: honor the hint if sane
                try:
                    hint = float(e.headers.get("Retry-After") or 2)
                    time.sleep(min(hint, 30))
                except ValueError:
                    pass
                continue
            if 400 <= e.code < 500 and e.code != 429:
                print(f"discordbot: webhook rejected ({e.code}) — dropping message")
                return False              # bad URL/payload: retrying won't help
        except OSError as e:
            print(f"discordbot: webhook attempt {i + 1} failed: {e}")
    return False


# ------------------------------------------------------------------ tail
class LedgerTail:
    """Follow ledger.jsonl appends across the trader's rotation (live file is
    renamed to ledger.jsonl.<n>, a fresh one starts). The cursor and the
    open-entry-price map persist in data/discord-push-state.json, so a
    restart neither replays history nor forgets entries for later sells."""

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.base = os.path.join(data_dir, "ledger.jsonl")
        self.state_path = os.path.join(data_dir, STATE_FILE)
        st = _json(self.state_path, {})
        self.ino = st.get("ino")
        self.offset = st.get("offset", -1)
        self.entries: dict[str, float] = st.get("entries", {})
        self.last_hb = st.get("last_hb", 0.0)
        if self.offset < 0:              # first run: start at EOF, no replay
            try:
                s = os.stat(self.base)
                self.ino, self.offset = s.st_ino, s.st_size
            except OSError:
                self.ino, self.offset = None, 0
        # seed entry prices from live positions so first-run sells carry %
        for p in (_json(os.path.join(data_dir, "trader_state.json"), {})
                  .get("positions") or {}).values():
            if p.get("mint") and p.get("entry_price"):
                self.entries.setdefault(p["mint"], p["entry_price"])

    def save(self):
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"ino": self.ino, "offset": self.offset,
                           "entries": dict(list(self.entries.items())[-500:]),
                           "last_hb": self.last_hb}, fh)
            os.replace(tmp, self.state_path)
        except OSError as e:
            print(f"discordbot: state save failed: {e}")

    def _read_from(self, path: str, offset: int) -> tuple[list[dict], int]:
        rows = []
        try:
            with open(path, encoding="utf-8") as fh:
                fh.seek(offset)
                for line in fh:
                    if not line.endswith("\n"):
                        break            # torn tail — reread next poll
                    offset += len(line.encode("utf-8"))
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        return rows, offset

    def poll(self) -> list[dict]:
        try:
            st = os.stat(self.base)
        except OSError:
            return []
        rows: list[dict] = []
        if self.ino is not None and st.st_ino != self.ino:
            gens = ledger_paths(self.data_dir)[:-1]
            if gens:                     # drain what landed pre-rotation
                drained, _ = self._read_from(gens[-1], self.offset)
                rows += drained
            self.offset = 0
        self.ino = st.st_ino
        if st.st_size < self.offset:     # truncated in place
            self.offset = 0
        new, self.offset = self._read_from(self.base, self.offset)
        rows += new
        for r in rows:                   # remember entries for sell %
            if r.get("kind") == "open" and r.get("mint") and r.get("price"):
                self.entries[r["mint"]] = r["price"]
        return rows


def format_batch(rows: list[dict], data_dir: str,
                 entries: dict[str, float]) -> str:
    roster = load_rosters(data_dir)      # one read per batch, shared below
    # positions carry the evidence blob a BUY's ledger row doesn't; one read
    # per batch — a BUY racing the trader's save just misses the card, never
    # crashes (the card is a bonus, the trade line is the contract)
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    positions = st.get("positions") or {}
    lines = []
    for r in rows:
        ln = fmt_trade_line(r, entries.get(r.get("mint") or ""), roster,
                            positions)
        if ln:
            lines.append(ln)
    if not lines:
        return ""
    lines.append(positions_footer(data_dir, roster))
    return "\n".join(lines)


# ------------------------------------------------------------------ main
def run_pusher(cfg, once: bool = False) -> int:
    dcfg = cfg.discord
    url = (dcfg.webhook_url or "").strip()
    data_dir = getattr(cfg, "data_dir", "data")
    if not url:
        print("discordbot: no webhook configured (discord.webhook_url) — exiting")
        return 0
    hb_h = float(getattr(dcfg, "heartbeat_h", 6) or 0)
    tail = LedgerTail(data_dir)
    print(f"discordbot: pushing trades to webhook (heartbeat every {hb_h}h)")
    while True:
        try:
            rows = tail.poll()
            if rows:
                text = format_batch(rows, data_dir, tail.entries)
                for chunk in split_message(text):
                    post_webhook(url, chunk)
                tail.last_hb = time.time()   # batch carries the footer already
            elif hb_h and time.time() - tail.last_hb > hb_h * 3600:
                stamp = dt.datetime.now().strftime("%H:%M")
                post_webhook(url, f"{positions_footer(data_dir)}  ({stamp} heartbeat)")
                tail.last_hb = time.time()
            tail.save()
        except Exception as e:           # the pusher must never die
            print(f"discordbot: push cycle error: {e}")
        if once:
            return 0
        time.sleep(POLL_S)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="memehound trade notifications -> Discord webhook")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--data", default=None, help="override data dir")
    ap.add_argument("--once", action="store_true", help="one poll cycle (smoke test)")
    args = ap.parse_args(argv)
    from memehound import config
    cfg = config.load(args.config)
    if args.data:
        cfg._d["data_dir"] = args.data
    try:
        return run_pusher(cfg, once=args.once)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
