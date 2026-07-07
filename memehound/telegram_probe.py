"""Read-only Telegram alert parsing helpers.

This module intentionally has no Telethon import. The runtime probe script keeps
Telegram as an optional dependency, while tests can cover parsing and JSONL
archiving without network access.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BASE58_RE = re.compile(
    r"(?<![1-9A-HJ-NP-Za-km-z])([1-9A-HJ-NP-Za-km-z]{32,44})"
    r"(?![1-9A-HJ-NP-Za-km-z])"
)
SYMBOL_RE = re.compile(r"(?<![\w$])\$([A-Za-z][A-Za-z0-9_]{1,31})\b")
LABEL_SYMBOL_RE = re.compile(
    r"(?im)^\s*(?:token|symbol)\s*[:=]\s*([^\n\r]+)"
)

MARKET_CAP_RE = re.compile(
    r"\b(?:market\s*cap|mcap|mcp|mc|fdv)\b\s*(?:[:=]\s*)?"
    r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*[KMBkmb]?)",
    re.IGNORECASE,
)
LIQUIDITY_USD_PAREN_RE = re.compile(
    r"\b(?:liquidity|liq)\b[^\n\r()]*\(\s*\$?\s*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?\s*[KMBkmb]?)",
    re.IGNORECASE,
)
LIQUIDITY_RE = re.compile(
    r"\b(?:liquidity|liq)\b\s*(?:[:=]\s*)?"
    r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*[KMBkmb]?)",
    re.IGNORECASE,
)
PRICE_RE = re.compile(
    r"\bprice\b\s*(?:[:=]\s*)?\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
VOLUME_5M_RE = re.compile(
    r"\b(?:(?:5m|m5)\s*(?:volume|vol)|(?:volume|vol)\s*(?:5m|m5))\b"
    r"\s*(?:[:=]\s*)?\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?\s*[KMBkmb]?)",
    re.IGNORECASE,
)
GMGN_TX_VOL_RE = re.compile(
    r"\b5m\s*TXs/Vol\s*:\s*([0-9][0-9,]*)\s*/\s*\$?\s*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?\s*[KMBkmb]?)",
    re.IGNORECASE,
)
GMGN_CHANGE_RE = re.compile(
    r"\b5m\s*\|\s*1h\s*\|\s*6h\s*:\s*([^|]+)\|\s*([^|]+)\|\s*([^\n\r]+)",
    re.IGNORECASE,
)
HOLDER_RE = re.compile(r"\bholders?\b\s*:\s*([0-9][0-9,]*)", re.IGNORECASE)
OPEN_RE = re.compile(
    r"\bopen\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hour|hours)\s*ago",
    re.IGNORECASE,
)
TOP10_RE = re.compile(r"\btop\s*10\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*%",
                      re.IGNORECASE)
DEV_RE = re.compile(r"\bDEV\s*:\s*([^\n\r]+)", re.IGNORECASE)
SAFETY_FLAG_RE = re.compile(r"([✅❌])\s*(NoMint|Blacklist|Burnt)",
                            re.IGNORECASE)

SUFFIXES = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_usd_amount(raw: str | None) -> float | None:
    if raw is None:
        return None
    compact = raw.strip().replace("$", "").replace(",", "").replace(" ", "")
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMBkmb])?", compact)
    if not match:
        return None
    value = float(match.group(1))
    suffix = match.group(2)
    if suffix:
        value *= SUFFIXES[suffix.lower()]
    return int(value) if value.is_integer() else value


def _first_amount(pattern: re.Pattern[str], text: str) -> float | None:
    match = pattern.search(text)
    if not match:
        return None
    return parse_usd_amount(match.group(1))


def _liquidity_amount(text: str) -> float | None:
    match = LIQUIDITY_USD_PAREN_RE.search(text)
    if match:
        return parse_usd_amount(match.group(1))
    return _first_amount(LIQUIDITY_RE, text)


def _symbol(text: str) -> str | None:
    match = SYMBOL_RE.search(text)
    if match:
        return match.group(1)
    match = LABEL_SYMBOL_RE.search(text)
    if not match:
        return None
    symbol = match.group(1).strip().strip("$").split()[0]
    return symbol.strip(":-|") or None


def _signal_label(text: str) -> str | None:
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"^[^\w$]+", "", line, flags=re.UNICODE).strip()
        return line or None
    return None


def _pct(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip().replace(",", "").replace("%", "").replace("+", "")
    text = text.lstrip(">").strip()
    try:
        return float(text)
    except ValueError:
        return None


def _gmgn_changes(text: str) -> dict[str, float]:
    match = GMGN_CHANGE_RE.search(text)
    if not match:
        return {}
    out = {}
    for key, raw in zip(("chg_5m_pct", "chg_1h_pct", "chg_6h_pct"),
                        match.groups()):
        value = _pct(raw)
        if value is not None:
            out[key] = value
    return out


def _gmgn_tx_vol(text: str) -> tuple[int | None, float | None]:
    match = GMGN_TX_VOL_RE.search(text)
    if not match:
        return None, None
    txs = int(match.group(1).replace(",", ""))
    return txs, parse_usd_amount(match.group(2))


def _open_age_s(text: str) -> int | None:
    match = OPEN_RE.search(text)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    if unit.startswith("s"):
        return int(value)
    if unit.startswith("m"):
        return int(value * 60)
    return int(value * 3600)


def _dev_status(text: str) -> str | None:
    match = DEV_RE.search(text)
    if not match:
        return None
    status = re.sub(r"^[^\w]+", "", match.group(1).strip(),
                    flags=re.UNICODE)
    return status or None


def _safety_flags(text: str) -> dict[str, bool]:
    out = {}
    for mark, label in SAFETY_FLAG_RE.findall(text or ""):
        key = label.lower()
        out[key] = mark == "✅"
    return out


def _alert_types(text: str) -> list[str]:
    lowered = text.lower()
    found: list[str] = []
    checks = [
        ("about_to_graduate", ("about to graduate",)),
        ("graduated", ("token graduated", "graduated")),
        ("fdv_surge", ("fdv surge", "市值飙升")),
        ("pump_koth", ("pump king of the hill", "koth")),
        ("dev_sold", ("dev sold", "sell all")),
        ("lp_burn", ("lp burn", "lp burned", "burned lp")),
        ("new_token", ("new token",)),
        ("new_pool", ("new pool", "new pair", "pool created")),
        ("fresh_wallet", ("fresh wallet", "fresh wallets")),
        ("trending", ("trending", "hot search", "hot searches")),
        ("renounced", ("renounced",)),
        ("burned", ("burned", "burnt")),
        ("smart_money", ("smart money", "smart wallet", "kol buy")),
    ]
    for label, needles in checks:
        if any(needle in lowered for needle in needles):
            found.append(label)
    return found


def telegram_topic_id(message: Any) -> int | None:
    reply_to = getattr(message, "reply_to", None)
    if reply_to is None or not getattr(reply_to, "forum_topic", False):
        return None
    topic_id = (
        getattr(reply_to, "reply_to_top_id", None)
        or getattr(reply_to, "reply_to_msg_id", None)
    )
    return int(topic_id) if topic_id is not None else None


def iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def ts_from_iso(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def latest_messages_chronological(messages: list[Any]) -> list[Any]:
    """Telethon returns newest-first by default; print/archive oldest-first."""
    return list(reversed(messages))


def build_telegram_event(
    message: Any,
    chat_label: str,
    topic_titles: dict[int, str] | None = None,
    ingest_mode: str = "history",
    observed_ts: float | None = None,
) -> dict[str, Any]:
    observed = float(time.time() if observed_ts is None else observed_ts)
    date = getattr(message, "date", None)
    topic_id = telegram_topic_id(message)
    lag_s = None
    if date is not None:
        lag_s = round(observed - date.timestamp(), 6)
    return {
        "ts": observed,
        "observed_at": iso_from_ts(observed),
        "source": "telegram-bonkbot",
        "chat": chat_label,
        "chat_id": getattr(message, "chat_id", None),
        "message_id": getattr(message, "id", None),
        "message_date": date.isoformat() if date else None,
        "telegram_lag_s": lag_s,
        "ingest_mode": ingest_mode,
        "topic_id": topic_id,
        "topic_title": (topic_titles or {}).get(topic_id) if topic_id else None,
        "sender_id": getattr(message, "sender_id", None),
        "text": getattr(message, "message", None) or "",
    }


async def enrich_chain_timing(
    row: dict[str, Any],
    rpc: Any,
    pages: int = 1,
    limit: int = 25,
) -> dict[str, Any]:
    """Add earliest sampled mint-account block time and latency gaps.

    This is a diagnostic enrichment. It samples mint-account signatures, which
    is usually enough for fresh pump/DEX alerts but is not a complete historical
    indexer for old tokens.
    """
    parsed = row.get("parsed") or {}
    mint = parsed.get("primary_mint")
    if not mint:
        row["chain_lookup_note"] = "no-mint"
        return row

    signatures: list[dict[str, Any]] = []
    before = None
    complete = False
    for _ in range(max(1, int(pages))):
        batch = await rpc.signatures(mint, limit=limit, before=before)
        if not batch:
            complete = True
            break
        signatures.extend(batch)
        before = batch[-1].get("signature")
        if len(batch) < limit:
            complete = True
            break

    timed = [
        sig for sig in signatures
        if isinstance(sig, dict) and sig.get("blockTime")
    ]
    if not timed:
        row["chain_lookup_note"] = "no-block-time"
        return row

    first = min(timed, key=lambda sig: float(sig.get("blockTime") or 0))
    chain_ts = float(first["blockTime"])
    msg_ts = ts_from_iso(row.get("message_date"))
    observed_ts = float(row.get("ts") or 0.0) or None

    row.update({
        "chain_first_seen_ts": chain_ts,
        "chain_first_seen_at": iso_from_ts(chain_ts),
        "chain_first_seen_signature": first.get("signature"),
        "chain_lookup_signatures": len(signatures),
        "chain_lookup_pages": max(1, int(pages)),
        "chain_lookup_complete": complete,
        "chain_lookup_note": (
            "earliest-mint-signature"
            if complete else "earliest-sampled-mint-signature"
        ),
    })
    if msg_ts is not None:
        row["bonkbot_after_chain_s"] = round(msg_ts - chain_ts, 6)
    if msg_ts is not None and observed_ts is not None:
        row["memehound_after_bonkbot_s"] = round(observed_ts - msg_ts, 6)
    if observed_ts is not None:
        row["memehound_after_chain_s"] = round(observed_ts - chain_ts, 6)
    return row


def parse_bonkbot_message(text: str) -> dict[str, Any]:
    """Extract the fields Memhound needs from a BonkBot-style alert message."""
    raw_text = text or ""
    mints = list(dict.fromkeys(BASE58_RE.findall(raw_text)))
    txs_5m, gmgn_vol_5m = _gmgn_tx_vol(raw_text)
    out = {
        "mints": mints,
        "primary_mint": mints[0] if mints else None,
        "symbol": _symbol(raw_text),
        "signal_label": _signal_label(raw_text),
        "market_cap_usd": _first_amount(MARKET_CAP_RE, raw_text),
        "liquidity_usd": _liquidity_amount(raw_text),
        "price_usd": _first_amount(PRICE_RE, raw_text),
        "volume_5m_usd": gmgn_vol_5m or _first_amount(VOLUME_5M_RE, raw_text),
        "alert_types": _alert_types(raw_text),
    }
    if txs_5m is not None:
        out["txs_5m"] = txs_5m
    out.update(_gmgn_changes(raw_text))
    match = HOLDER_RE.search(raw_text)
    if match:
        out["holders"] = int(match.group(1).replace(",", ""))
    open_age = _open_age_s(raw_text)
    if open_age is not None:
        out["open_age_s"] = open_age
    match = TOP10_RE.search(raw_text)
    if match:
        out["top10_holder_pct"] = float(match.group(1))
    dev = _dev_status(raw_text)
    if dev:
        out["dev_status"] = dev
    flags = _safety_flags(raw_text)
    if flags:
        out["safety_flags"] = flags
    return out


def choose_dialog_by_name(dialogs: list[Any], name: str) -> Any | None:
    """Return an exact case-insensitive dialog title match, if unique."""
    wanted = name.strip().casefold()
    matches = [
        dialog for dialog in dialogs
        if str(getattr(dialog, "name", "") or "").strip().casefold() == wanted
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def write_probe_event(path: str | Path, event: dict[str, Any]) -> dict[str, Any]:
    """Append a raw Telegram event plus parsed fields to JSONL."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    row = dict(event)
    row.setdefault("ts", time.time())
    row.setdefault("source", "telegram-bonkbot")
    if "parsed" not in row:
        row["parsed"] = parse_bonkbot_message(str(row.get("text") or ""))
    with out.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True,
                            default=str) + "\n")
    return row
