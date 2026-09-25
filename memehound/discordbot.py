"""discordbot — live trade notifications to a Discord channel, via webhook.

The user's ask: "a live message whenever the bot makes a trade and sells —
and active positions as well." So this is a zero-dependency PUSHER, not a
bot account: no gateway, no commands, no discord.py — one urllib POST per
batch to a channel webhook URL.

Passive by construction (pulse.py doctrine): follows data/ledger.jsonl by
byte offset (persisted, rotation-safe), reads trader_state.json for the
active-positions footer, and never writes into the trader's files (its own
cursor lives in data/discord-push-state.json).

Messages are Discord EMBEDS (2026-07-15 redesign — plain text read badly on
phones): a green-striped BUY card with the evidence flags and chart links,
an outcome-colored SELL card with the pnl bold, and a holdings card. A
burst of trades becomes up to 10 embeds in ONE post, the last one carrying
the holdings footer. Embeds ride the same JSON POST — still no dependency.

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

from .models import evidence_card, evidence_flags, leader_badge

POLL_S = 2.0                    # batch window: rows landing together push together
RETRIES = (2, 4, 8)             # seconds between webhook retry attempts
STATE_FILE = "discord-push-state.json"

# Discord embed hard limits (per docs; content-2000 no longer applies to us)
EMBED_TITLE = 256
EMBED_DESC = 4096
EMBED_FIELD = 1024
EMBED_MAX_FIELDS = 25           # Discord hard cap per embed
EMBED_FOOTER = 2048
EMBED_TOTAL = 6000              # sum of text across all embeds in ONE message
EMBEDS_PER_MSG = 10

COLOR_BUY = 0x2ECC71            # green strip: money going in
COLOR_WIN = 0x2ECC71            # sell that banked
COLOR_LOSS = 0xE74C3C           # sell that paid tuition
COLOR_INFO = 0x3498DB           # holdings / heartbeat
COLOR_GOLDEN = 0xF1C40F         # gold strip: convergence — the golden signal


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
    """$0.001163-style: sub-$1 prices keep 4 significant digits past the
    leading zeros however small the price, so a 1e-8 coin doesn't render
    as $0.000000."""
    if not p:
        return "?"
    if p >= 1:
        return f"${p:,.4f}"
    frac = f"{p:.12f}".split(".")[1]
    lead = len(frac) - len(frac.lstrip("0"))
    kept = frac[:lead + 4].rstrip("0")
    return f"$0.{kept}" if kept else "?"


def _clip(s: str, n: int) -> str:
    s = str(s or "")
    return s if len(s) <= n else s[: n - 1] + "…"


def _via_with_badge(reason: str, roster: dict | None) -> str:
    """'copy:FLiYfD S💎' — append the leader's tier+hands when the reason
    names a roster wallet. Unknown/rotated leaders pass through unchanged;
    non-leader reasons pass through unchanged."""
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


def _chart_links(mint: str) -> str:
    """Clickable chart line — the phone taps through instead of copy-pasting
    a CA around."""
    if not mint:
        return ""
    return (f"[gmgn](https://gmgn.ai/sol/token/{mint})"
            f" · [dexs](https://dexscreener.com/solana/{mint})")


def _has_evidence(pos) -> bool:
    return (isinstance(pos, dict) and isinstance(pos.get("evidence"), dict)
            and any(v is not None for v in pos["evidence"].values()))


def embed_trade(row: dict, entry_price: float | None = None,
                roster: dict | None = None,
                positions: dict | None = None) -> dict | None:
    """One embed per ledger row. entry_price (from the matching open, when
    known) turns the sell title into '(+104%, reason)'; roster adds the
    leader's tier+hands badge; positions (mint -> state dict from
    trader_state.json) adds the evidence card fields to a BUY so red flags
    reach the phone the moment the bot enters."""
    kind = row.get("kind")
    sym = row.get("symbol") or (row.get("mint") or "?")[:8]
    price = row.get("price")
    mint = row.get("mint") or ""
    via = _via_with_badge(row.get("reason", "?"), roster)
    links = _chart_links(mint)

    if kind == "open":
        desc = [f"`{via}`"]
        fields = []
        pos = (positions or {}).get(mint)
        if _has_evidence(pos):
            flags = evidence_flags(pos)
            if flags:
                fields.append({"name": "⚠ flags", "inline": False,
                               "value": _clip(" · ".join(flags), EMBED_FIELD)})
            else:
                desc.append("✓ no flags at entry")
            # evidence_card: [compact, lane-line, facts-line] — the lane line
            # duplicates the via above, the facts line is the keeper
            fields.append({"name": "facts", "inline": False,
                           "value": _clip(evidence_card(pos)[-1], EMBED_FIELD)})
        if links:
            desc.append(links)
        # convergence is the golden signal (several proven wallets agreeing) —
        # make it unmistakable in a feed full of ordinary copy buys.
        reason = str(row.get("reason", ""))
        golden = reason == "convergence" or reason.startswith("convergence")
        if golden:
            title = (f"💎🔶 CONVERGENCE BUY {sym} — {row.get('sol', 0):.3f} SOL"
                     f" @ {_px(price)}")
        else:
            title = f"🟩 BUY {sym} — {row.get('sol', 0):.3f} SOL @ {_px(price)}"
        return {"title": _clip(title, EMBED_TITLE),
                "color": COLOR_GOLDEN if golden else COLOR_BUY,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": fields}

    if kind == "close":
        pnl = row.get("pnl_usd")
        if pnl is None:
            return None
        frac = row.get("fraction")
        part = (f" {int(frac * 100)}%"
                if isinstance(frac, (int, float)) and 0 < frac < 1 else "")
        move = (f"{(price / entry_price - 1) * 100:+.0f}%, "
                if price and entry_price else "")
        desc = [f"**{money(pnl)}**"]
        if links:
            desc.append(links)
        return {"title": _clip(f"🟥 SELL {sym}{part} @ {_px(price)}"
                               f" ({move}{via})", EMBED_TITLE),
                "color": COLOR_WIN if pnl >= 0 else COLOR_LOSS,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": []}
    return None


COLOR_ALERT = 0xE67E22          # orange: insider-flow warning on a held coin


_CAT1_COLORS = {"CLEAN": COLOR_WIN, "WATCH": COLOR_ALERT, "LEAK": COLOR_LOSS,
                "EVIDENCE-MISSING": COLOR_LOSS}    # 1E: never a calm card


def _embed_cat1_truth(report: dict) -> dict:
    """CAT-1 TRUTH (2026-09-21): pulsecheck's once-a-day line — one card,
    one field per area headed by its verdict, the sources in the footer.
    Renders whatever the report holds; a missing area says so."""
    from .pulsecheck import cat1_area_lines
    day = str(report.get("day") or "?")
    overall = str(report.get("overall") or "?")
    areas = ("wallet", "dupes", "blocks", "http", "trading", "budget",
             "roster", "discovery", "copy_grade", "fomo_taps")
    try:
        parts = cat1_area_lines(report)
    except Exception:                       # a report shape this code
        parts = {a: json.dumps(report.get(a), sort_keys=True)   # predates
                 for a in areas}
    fields, verdicts, sources = [], [], []
    for area in areas:
        block = report.get(area) if isinstance(report.get(area), dict) else {}
        verdict = str(block.get("verdict") or "?")
        verdicts.append(f"{area} {verdict}")
        fields.append({"name": _clip(f"{area.upper()} — {verdict}",
                                     EMBED_TITLE),
                       "value": _clip(str(parts.get(area) or "n/a"),
                                      EMBED_FIELD),
                       "inline": False})
        src = block.get("src")
        if src and src not in sources:
            sources.append(str(src))
    desc = [f"last {float(report.get('window_h') or 24):.0f}h, from the "
            "bot's own records, read-only",
            " · ".join(verdicts),
            f"**OVERALL {overall}**"]
    return {"title": _clip(f"CAT-1 TRUTH — {day}", EMBED_TITLE),
            "color": _CAT1_COLORS.get(overall, COLOR_ALERT),
            "description": _clip("\n".join(desc), EMBED_DESC),
            "fields": fields,
            "footer": {"text": _clip("sources: " + " | ".join(sources),
                                     EMBED_FOOTER)}}


def embed_alert(row: dict) -> dict | None:
    """Render one supported row from data/discord-alerts.jsonl."""
    if row.get("kind") == "paper-exit-pending":
        sym = row.get("symbol") or (row.get("mint") or "?")[:8]
        mint = row.get("mint") or ""
        reason = str(row.get("reason") or "unknown")
        error = str(row.get("error") or row.get("detail") or
                    "executable quote unavailable")
        try:
            attempts = max(1, int(row.get("attempts") or 1))
        except (TypeError, ValueError, OverflowError):
            attempts = 1
        try:
            age_s = max(0, int(time.time() - float(row.get("first_at") or 0)))
        except (TypeError, ValueError, OverflowError):
            age_s = 0
        age = f"{age_s // 60}m {age_s % 60}s"
        desc = [f"**{reason}** is waiting for executable price truth.",
                f"error: `{error}`", f"attempts: **{attempts}**",
                f"pending for: **{age}**"]
        links = _chart_links(mint)
        if links:
            desc.append(links)
        return {"title": _clip(f"PAPER EXIT PENDING — {sym}", EMBED_TITLE),
                "color": COLOR_ALERT,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": []}
    if row.get("kind") == "live-exit-blocked":
        sym = row.get("symbol") or (row.get("mint") or "?")[:8]
        mint = row.get("mint") or ""
        reason = str(row.get("reason") or "unknown")
        error = str(row.get("error") or "live sell failed")
        try:
            attempts = max(1, int(row.get("attempts") or 1))
        except (TypeError, ValueError, OverflowError):
            attempts = 1
        action = ("Position retained; automatic retries stopped. "
                  "A manual sell or operator review is required."
                  if row.get("retry_exhausted") else
                  "Position retained; the exit ladder may retry.")
        desc = [f"**{reason}** could not sell the on-chain position.",
                f"error: `{error}`", f"attempts: **{attempts}**", action]
        links = _chart_links(mint)
        if links:
            desc.append(links)
        return {"title": _clip(f"LIVE EXIT BLOCKED — {sym}", EMBED_TITLE),
                "color": COLOR_LOSS,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": []}
    if row.get("kind") == "systemd-unit-drift":
        if row.get("status") == "clear":
            return {"title": "SYSTEMD UNITS HEALTHY",
                    "color": COLOR_WIN,
                    "description": "Repository, installed and loaded unit "
                                   "definitions agree again.",
                    "fields": []}
        issues = row.get("issues") or {}
        units = row.get("units") or list(issues)
        lines = []
        for name in units[:20]:
            detail = ", ".join(str(v) for v in (issues.get(name) or []))
            lines.append(f"`{name}`: {detail or 'drift'}")
        if len(units) > 20:
            lines.append(f"...and {len(units) - 20} more")
        return {"title": "SYSTEMD UNIT DRIFT",
                "color": COLOR_LOSS,
                "description": _clip("\n".join(lines), EMBED_DESC),
                "fields": []}
    if row.get("kind") == "pulse" and isinstance(
            (row.get("detail") or {}).get("cat1-truth"), dict):
        return _embed_cat1_truth((row.get("detail") or {})["cat1-truth"])
    if row.get("kind") == "pulse" and row.get("health"):
        # pulsecheck soft health stage (run_health_checks): one row per
        # sweep with failures = finding kinds and detail = kind -> message,
        # or a single "health-clear" row once every finding is gone.
        detail = row.get("detail") or {}
        failures = [str(name) for name in (row.get("failures") or [])]
        if failures == ["health-clear"]:
            return {"title": "PULSE — HEALTH CLEARED",
                    "color": COLOR_WIN,
                    "description": _clip(str(
                        detail.get("health-clear") or "cleared"),
                        EMBED_DESC),
                    "fields": []}
        fields = [{"name": _clip(name, EMBED_TITLE),
                   "value": _clip(str(detail.get(name) or "failed"),
                                  EMBED_FIELD),
                   "inline": False}
                  for name in failures[:EMBED_MAX_FIELDS]]
        # short line per finding so 25 of them fit the 4096 description;
        # the full message lives in the field
        desc = [f"`{name}`: {_clip(str(detail.get(name) or 'failed'), 120)}"
                for name in failures[:EMBED_MAX_FIELDS]]
        if len(failures) > EMBED_MAX_FIELDS:
            desc.append(f"...and {len(failures) - EMBED_MAX_FIELDS} more")
        desc.append("**soft health probe; alert only, no restart**")
        return {"title": "PULSE — HEALTH",
                "color": COLOR_ALERT,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": fields}
    if row.get("kind") == "pulse":
        detail = row.get("detail") or {}
        failures = [str(name) for name in (row.get("failures") or [])]
        lines = [f"`{name}`: {detail.get(name) or 'failed'}"
                 for name in failures]
        action = str(row.get("action") or "")
        lines.append("**" + {
            "restart": "daemon restarted automatically",
            "restart-failed": "automatic restart FAILED — operator needed",
            "restart-capped": "restart cap hit (1/hour) — NOT restarted; "
                              "operator needed",
            "alert-only": "warn-only check; no restart",
        }.get(action, action or "no action") + "**")
        # 2026-09-21 (audit record A): the loud rows for "loop alive,
        # market unreachable / no buys" — from pulsecheck's HARD probe
        # (status hard, restart) and from the trade watchdog (status soft,
        # one row after N empty windows, one when buys resume). They get
        # their own titles so nine days of soft rows cannot hide them.
        if "pulse-state-unsavable" in failures:
            # re-attack V (2026-09-22, B2.5): the pulse's own memory file
            # cannot be saved (one row when it starts, one when it saves
            # again) — not a quiet ledger, not a dead daemon
            cleared = row.get("status") == "clear"
            return {"title": ("PULSE — STATE FILE SAVED AGAIN" if cleared
                              else "PULSE — STATE FILE UNSAVABLE"),
                    "color": COLOR_WIN if cleared else COLOR_ALERT,
                    "description": _clip("\n".join(lines), EMBED_DESC),
                    "fields": []}
        if "trading-resumed" in failures:
            return {"title": "PULSE — TRADING RESUMED",
                    "color": COLOR_WIN,
                    "description": _clip("\n".join(lines), EMBED_DESC),
                    "fields": []}
        if "trading-dead" in failures:
            return {"title": "PULSE — TRADING DEAD",
                    "color": COLOR_LOSS,
                    "description": _clip("\n".join(lines), EMBED_DESC),
                    "fields": []}
        if row.get("status") == "soft":
            return {"title": "PULSE — QUIET LEDGER",
                    "color": COLOR_ALERT,
                    "description": _clip("\n".join(lines), EMBED_DESC),
                    "fields": []}
        return {"title": "PULSE — DAEMON JOB DEAD",
                "color": COLOR_LOSS,
                "description": _clip("\n".join(lines), EMBED_DESC),
                "fields": []}
    if row.get("kind") == "mooner-flag":
        sym = row.get("symbol") or (row.get("mint") or "?")[:8]
        mint = row.get("mint") or ""
        trigger = row.get("trigger") or "?"
        detail = row.get("detail") or {}
        head = {"wallet-pile": "our wallets are piling in",
                "trusted-voice": "a proven caller just named it",
                "x-chorus": "multiple X voices naming it"}.get(trigger,
                                                               trigger)
        desc = [f"**{head}**"]
        if detail.get("wallets"):
            desc.append(f"tracked wallets in window: "
                        f"**{detail['wallets']}**")
        if detail.get("handle"):
            desc.append(f"caller: `@{detail['handle']}`")
        if detail.get("n"):
            desc.append(f"distinct voices: **{detail['n']}**")
        if row.get("price"):
            desc.append(f"price at flag: {_px(row['price'])}")
        if row.get("liq"):
            desc.append(f"pool: ${row['liq']:,.0f}")
        desc.append("act fast — measured flag→peak is ~35min; "
                    "half out at 2x, stop at −50%")
        links = _chart_links(mint)
        if links:
            desc.append(links)
        return {"title": _clip(f"🌕 MOONER FLAG — {sym}", EMBED_TITLE),
                "color": 0x9B59B6,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": []}
    if row.get("kind") == "crosschain-attention":
        # record-only (2026-09-05, the PONS lesson): the X feed got loud on
        # a chain the bot cannot trade. Human eyes only — no position, no
        # shadow mark, no follow-up from the daemon.
        chain = str(row.get("chain") or "?")
        sym = row.get("symbol") or (row.get("mint") or "?")[:8]
        mint = row.get("mint") or ""
        mc = row.get("mcap")
        lo, hi = row.get("mcap_min"), row.get("mcap_max")
        desc = [f"**RECORD-ONLY — memehound cannot trade `{chain}`. "
                f"This is for your eyes; nothing was bought.**",
                f"distinct X handles: **{row.get('handles') or 0}** · "
                f"posts: **{row.get('mentions') or 0}** in "
                f"{row.get('window_min') or '?'}m"]
        if mc:
            line = f"mcap now: **${float(mc):,.0f}**"
            if lo and hi and (lo != hi):
                line += f" (window ${float(lo):,.0f} – ${float(hi):,.0f})"
            desc.append(line)
        if row.get("first_seen"):
            try:
                first = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(
                    float(row["first_seen"])))
            except (TypeError, ValueError, OverflowError, OSError):
                first = "?"
            desc.append(f"first seen: {first}"
                        + (f" by `@{row['first_handle']}`"
                           if row.get("first_handle") else ""))
        if row.get("first_text"):
            desc.append("first post: " + _clip(
                str(row["first_text"]).replace("\n", " "), 160))
        fields = [{"name": "chain", "value": _clip(chain, EMBED_FIELD),
                   "inline": True}]
        if mint:
            fields.append({"name": "CA", "value": _clip(f"`{mint}`",
                                                        EMBED_FIELD),
                           "inline": False})
        hl = row.get("handle_list") or []
        if hl:
            fields.append({"name": "handles",
                           "value": _clip(" ".join(f"@{h}" for h in hl),
                                          EMBED_FIELD),
                           "inline": False})
        return {"title": _clip(f"👀 ATTENTION on {chain} — {sym}",
                               EMBED_TITLE),
                "color": 0xE67E22,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": fields[:EMBED_MAX_FIELDS]}
    if row.get("kind") == "narrative-digest":
        # record-only (2026-09-05): a routine reading of the X archive by
        # narrative_digest.py — what the feed is talking about, one pinned
        # model call, validated strictly. `ok` false = the model's reply
        # was unusable and only the raw handle table is shown.
        try:
            hours = float(row.get("window_h") or 6)
        except (TypeError, ValueError):
            hours = 6.0
        ok = bool(row.get("ok"))
        desc = ["**RECORD-ONLY — a reading of the X archive; nothing was "
                "bought, nothing reads this.**"]
        mix = row.get("chain_mix") or {}
        stat = (f"{row.get('rows') or 0} posts · "
                f"{row.get('handles') or 0} distinct handles")
        if isinstance(mix, dict) and mix:
            stat += " · " + ", ".join(f"{k} {v}" for k, v in
                                      list(mix.items())[:4])
        desc.append(stat)
        if ok and row.get("meta"):
            desc.append(f"**{row['meta']}**")
        elif not ok:
            desc.append("**model reply unusable — raw table only, no "
                        "model text**")
        fields = []

        def _mc(x):
            try:
                x = float(x)
            except (TypeError, ValueError):
                return "?"
            if x >= 1e9:
                return f"${x / 1e9:.2f}B"
            if x >= 1e6:
                return f"${x / 1e6:.1f}M"
            if x >= 1e3:
                return f"${x / 1e3:.0f}k"
            return f"${x:.0f}"

        if ok:
            for i, s in enumerate((row.get("stories") or [])[:8], 1):
                if not isinstance(s, dict):
                    continue
                name = (f"{i}. {s.get('symbol') or '?'} "
                        f"({s.get('chain') or '?'}, "
                        f"{_mc(s.get('mcap_now_usd'))})")
                val = (f"{s.get('story') or ''} — {s.get('why_now') or ''} "
                       f"[{s.get('stage') or '?'}]")
                if s.get("crew_pushed"):
                    val += " · ⚠ crew-pushed"
                fields.append({"name": _clip(name, 256),
                               "value": _clip(val, EMBED_FIELD),
                               "inline": False})
        else:
            for i, c in enumerate((row.get("table") or [])[:8], 1):
                if not isinstance(c, dict):
                    continue
                name = (f"{i}. {c.get('symbol') or '?'} "
                        f"({c.get('chain') or '?'}, "
                        f"{_mc(c.get('mcap_last'))})")
                try:
                    first = time.strftime("%H:%M UTC", time.gmtime(
                        float(c.get("first_seen") or 0)))
                except (TypeError, ValueError, OverflowError, OSError):
                    first = "?"
                val = (f"handles {c.get('handles') or 0} · posts "
                       f"{c.get('posts') or 0} · first {first}")
                fields.append({"name": _clip(name, 256),
                               "value": _clip(val, EMBED_FIELD),
                               "inline": False})
        if ok and row.get("solana_angle"):
            fields.append({"name": "Solana angle",
                           "value": _clip(str(row["solana_angle"]),
                                          EMBED_FIELD),
                           "inline": False})
        warns = [str(w) for w in (row.get("warnings") or []) if w]
        if ok and warns:
            fields.append({"name": "warnings",
                           "value": _clip("\n".join(f"• {w}" for w in warns),
                                          EMBED_FIELD),
                           "inline": False})
        if row.get("macro_line"):
            fields.append({"name": "majors (handles/posts)",
                           "value": _clip(str(row["macro_line"]), EMBED_FIELD),
                           "inline": False})
        return {"title": _clip(f"🗞 WHAT THE FEED IS SAYING — last {hours:g}h",
                               EMBED_TITLE),
                "color": 0x1ABC9C,
                "description": _clip("\n".join(desc), EMBED_DESC),
                "fields": fields[:EMBED_MAX_FIELDS]}
    if row.get("kind") != "insider-flow":
        return None
    sym = row.get("symbol") or (row.get("mint") or "?")[:8]
    state = row.get("state") or "?"
    mint = row.get("mint") or ""
    detail = row.get("detail") or {}
    desc = [f"insiders now **{state}**"]
    frm, to = str(detail.get("from") or ""), str(detail.get("to") or "")
    if frm and to:
        desc.append(f"`{frm[:6]}…` → fresh wallet `{to[:6]}…` now selling")
    links = _chart_links(mint)
    if links:
        desc.append(links)
    return {"title": _clip(f"🚨 INSIDER FLOW — {sym}", EMBED_TITLE),
            "color": COLOR_ALERT,
            "description": _clip("\n".join(desc), EMBED_DESC),
            "fields": []}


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


def _position_move(p: dict) -> str:
    """'+42%' from the persisted price path, or '@$0.0012 2.0h' fallback."""
    entry = p.get("entry_price") or 0
    path = p.get("path") or []
    last = path[-1][1] if path and len(path[-1]) >= 2 else None
    if entry and last:
        return f"{(last / entry - 1) * 100:+.0f}%"
    age_h = (time.time() - (p.get("opened") or time.time())) / 3600
    return f"@{_px(entry)} {age_h:.1f}h"


def positions_footer(data_dir: str, roster: dict | None = None) -> str:
    """'📊 holding 3: HBULL +42% (S💎) · febu −8%' — rides trade batches as
    the last embed's footer text."""
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    ps = st.get("positions") or {}
    if not ps:
        return "📊 holding nothing"
    if roster is None:
        roster = load_rosters(data_dir)
    bits = []
    for p in ps.values():
        sym = (p.get("symbol") or "?")[:10]
        core = f"{sym} {_position_move(p)}"
        badge = _position_badge(p, roster)
        bits.append(f"{core} ({badge})" if badge and badge != "?" else core)
    return f"📊 holding {len(ps)}: " + " · ".join(bits)


def embed_holdings(data_dir: str, roster: dict | None = None,
                   note: str = "") -> dict:
    """Standalone holdings card (heartbeat): one inline field per position —
    symbol / move / lane + badge — reads in a glance on a phone."""
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    ps = st.get("positions") or {}
    if roster is None:
        roster = load_rosters(data_dir)
    e: dict = {"title": "📊 holdings", "color": COLOR_INFO, "fields": []}
    if not ps:
        e["description"] = "holding nothing"
    else:
        for p in list(ps.values())[:25]:          # embed hard cap: 25 fields
            sym = (p.get("symbol") or "?")[:12]
            badge = _position_badge(p, roster)
            lane = str(p.get("reason") or "?")
            val = _position_move(p) + f" · {lane}" + (f" {badge}" if badge
                                                      else "")
            e["fields"].append({"name": _clip(sym, 256), "inline": True,
                                "value": _clip(val, EMBED_FIELD)})
    if note:
        e["footer"] = {"text": _clip(note, EMBED_FOOTER)}
    return e


def _embed_size(e: dict) -> int:
    n = len(e.get("title", "") or "") + len(e.get("description", "") or "")
    for f in e.get("fields") or []:
        n += len(str(f.get("name", ""))) + len(str(f.get("value", "")))
    n += len((e.get("footer") or {}).get("text", "") or "")
    return n


def pack_embeds(embeds: list[dict], per_msg: int = EMBEDS_PER_MSG,
                total: int = EMBED_TOTAL) -> list[list[dict]]:
    """Greedy-pack embeds into messages: ≤10 embeds AND ≤6000 chars each
    (Discord counts text across every embed in the message)."""
    msgs: list[list[dict]] = []
    cur: list[dict] = []
    size = 0
    for e in embeds:
        s = _embed_size(e)
        if cur and (len(cur) >= per_msg or size + s > total):
            msgs.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += s
    if cur:
        msgs.append(cur)
    return msgs


# ------------------------------------------------------------------ webhook
def post_webhook(url: str, payload) -> bool:
    """POST one message (embeds dict, or a plain string for ad-hoc text);
    retry with backoff. Returns False after the last failure — the caller
    drops the batch rather than blocking the tail."""
    if isinstance(payload, str):
        payload = {"content": payload}
    payload.setdefault("allowed_mentions", {"parse": []})
    body = json.dumps(payload).encode("utf-8")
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

    def snapshot(self) -> tuple:
        """In-memory delivery cursor; webhook failure restores it atomically."""
        return self.ino, self.offset, dict(self.entries), self.last_hb

    def restore(self, snapshot: tuple) -> None:
        self.ino, self.offset, entries, self.last_hb = snapshot
        self.entries = dict(entries)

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


class AlertTail:
    """Follow data/discord-alerts.jsonl (insider-flow edges the daemon
    appends). Same EOF-start / offset-persist / rotation-safe shape as
    LedgerTail, its own cursor key so the two never clash."""

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, "discord-alerts.jsonl")
        self.state_path = os.path.join(data_dir, "discord-alert-state.json")
        st = _json(self.state_path, {})
        self.offset = st.get("offset", -1)
        if self.offset < 0:              # first run: start at EOF, no replay
            try:
                self.offset = os.stat(self.path).st_size
            except OSError:
                self.offset = 0

    def save(self):
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"offset": self.offset}, fh)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def poll(self) -> list[dict]:
        try:
            size = os.stat(self.path).st_size
        except OSError:
            return []
        if size < self.offset:           # truncated/rotated in place
            self.offset = 0
        rows = []
        try:
            with open(self.path, encoding="utf-8") as fh:
                fh.seek(self.offset)
                for line in fh:
                    if not line.endswith("\n"):
                        break            # torn tail — reread next poll
                    self.offset += len(line.encode("utf-8"))
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        return rows


def format_batch(rows: list[dict], data_dir: str,
                 entries: dict[str, float]) -> list[dict]:
    """Ledger rows -> embeds; the last embed carries the holdings footer so
    every push ends with what we're holding, without repeating it 10x."""
    roster = load_rosters(data_dir)      # one read per batch, shared below
    # positions carry the evidence blob a BUY's ledger row doesn't; one read
    # per batch — a BUY racing the trader's save just misses the card, never
    # crashes (the card is a bonus, the trade embed is the contract)
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    positions = st.get("positions") or {}
    embeds = []
    for r in rows:
        e = embed_trade(r, entries.get(r.get("mint") or ""), roster, positions)
        if e:
            embeds.append(e)
    if not embeds:
        return []
    embeds[-1]["footer"] = {"text": _clip(positions_footer(data_dir, roster),
                                          EMBED_FOOTER)}
    return embeds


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
    alerts = AlertTail(data_dir)
    print(f"discordbot: pushing trades to webhook (heartbeat every {hb_h}h)")
    while True:
        try:
            alert_start = alerts.offset
            arows = alerts.poll()            # insider-flow alerts first
            alerts_delivered = True
            if arows:
                aembeds = [e for e in (embed_alert(r) for r in arows) if e]
                for group in pack_embeds(aembeds):
                    if not post_webhook(url, {"embeds": group}):
                        alerts_delivered = False
                        break
            if alerts_delivered:
                alerts.save()
            else:
                alerts.offset = alert_start

            tail_start = tail.snapshot()
            rows = tail.poll()
            trades_delivered = True
            if rows:
                embeds = format_batch(rows, data_dir, tail.entries)
                for group in pack_embeds(embeds):
                    if not post_webhook(url, {"embeds": group}):
                        trades_delivered = False
                        break
                if embeds and trades_delivered:
                    tail.last_hb = time.time()   # batch carries the footer
            elif hb_h and time.time() - tail.last_hb > hb_h * 3600:
                stamp = dt.datetime.now().strftime("%H:%M")
                hb = embed_holdings(data_dir, note=f"heartbeat {stamp}")
                if post_webhook(url, {"embeds": [hb]}):
                    tail.last_hb = time.time()
                else:
                    trades_delivered = False
            if trades_delivered:
                tail.save()
            else:
                tail.restore(tail_start)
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
