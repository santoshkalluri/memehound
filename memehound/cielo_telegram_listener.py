"""Passive Cielo Telegram wallet-alert listener.

The listener is intentionally separate from the wallet-control CLI. It reads
incoming EVMTrackerBot messages, converts wallet swap alerts into the same
JSONL shape consumed by the v2 Telegram bridge, and never sends add/remove
commands. Live mode is opt-in through ``--enable-live`` or
``MEMEHOUND_CIELO_LISTENER_ENABLED=1``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .cielo_mint import resolve_mint
from .cielo_telegram_bot import (
    ADDRESS_RE,
    DEFAULT_BOT,
    DEFAULT_ENV,
    load_env,
    parse_cielo_wallet_alert,
    resolve_session,
)


DEFAULT_JSONL = "data/gmgn_telegram_adapter.jsonl"
DEFAULT_STATE = "data/cielo_telegram_listener_state.json"
DEFAULT_SESSION = "data/telegram-cielo-listener.session"
DEFAULT_HEALTH = "data/cielo-listener-health.json"
DEFAULT_KNOWN_WALLETS = (
    "data/v2/cielo-wallets.txt",
    "data/v2/warden-cielo.json",
)
DEFAULT_CHANNEL_TITLE = "Cielo Free Bot #1"
DEFAULT_FEED_TITLE = "Cielo Wallet Alerts"
TRUNCATED_WALLET_RE = re.compile(
    r"\b([1-9A-HJ-NP-Za-km-z]{4,8})\.\.\."
    r"([1-9A-HJ-NP-Za-km-z]{3,6})\b"
)
LIST_ENTRY_RE = re.compile(
    r"(?P<label>#?[A-Za-z0-9_.-]+)\s*-\s*"
    r"(?P<prefix>[1-9A-HJ-NP-Za-km-z]{4,8})\.\.\."
    r"(?P<suffix>[1-9A-HJ-NP-Za-km-z]{3,6})"
)
FULL_LIST_ENTRY_RE = re.compile(
    rf"(?P<label>#?[A-Za-z0-9_.-]+)\s*-\s*(?P<wallet>{ADDRESS_RE.pattern})"
)


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    return str(value)


def _bot_name(bot: str) -> str:
    return bot.strip().lstrip("@")


def _add_label(out: dict[str, str], label: str, wallet: str) -> None:
    clean = label.strip().lstrip("#")
    if not clean:
        return
    out[clean] = wallet
    out[f"#{clean}"] = wallet


def resolve_truncated_wallet(
    prefix: str,
    suffix: str,
    known_wallets: Iterable[str],
) -> str | None:
    matches = [
        wallet for wallet in dict.fromkeys(known_wallets)
        if wallet.startswith(prefix) and wallet.endswith(suffix)
    ]
    return matches[0] if len(matches) == 1 else None


def parse_cielo_list_label_map(
    text: str,
    known_wallets: Iterable[str],
) -> dict[str, str]:
    """Map Cielo list labels to full wallets using local roster addresses."""
    wallets = list(dict.fromkeys(known_wallets))
    out: dict[str, str] = {}
    for match in FULL_LIST_ENTRY_RE.finditer(text or ""):
        wallet = match.group("wallet")
        if wallet in wallets:
            _add_label(out, match.group("label"), wallet)
    for match in LIST_ENTRY_RE.finditer(text or ""):
        wallet = resolve_truncated_wallet(
            match.group("prefix"),
            match.group("suffix"),
            wallets,
        )
        if wallet:
            _add_label(out, match.group("label"), wallet)
    return out


def _walk_json_addresses(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        if ADDRESS_RE.fullmatch(value):
            yield value
        return
    if isinstance(value, Mapping):
        for key, child in value.items():
            if isinstance(key, str) and ADDRESS_RE.fullmatch(key):
                yield key
            yield from _walk_json_addresses(child)
        return
    if isinstance(value, list):
        for child in value:
            yield from _walk_json_addresses(child)


def load_known_wallets(paths: Sequence[str | Path]) -> list[str]:
    wallets: list[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".json":
            try:
                wallets.extend(_walk_json_addresses(json.loads(text)))
                continue
            except json.JSONDecodeError:
                pass
        wallets.extend(match.group(0) for match in ADDRESS_RE.finditer(text))
    return list(dict.fromkeys(wallets))


class KnownWalletRosterError(ValueError):
    """The configured local roster cannot safely drive a label-map swap."""


def load_known_wallet_roster(paths: Sequence[str | Path]) -> list[str]:
    """Load a complete roster, rejecting transient or malformed snapshots.

    The older ``load_known_wallets`` helper remains permissive for offline
    callers. The live refresh path uses this strict loader so a file being
    replaced, truncated, or partially written cannot erase a working map.
    """
    if not paths:
        raise KnownWalletRosterError("no known-wallet roster configured")

    wallets: list[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise KnownWalletRosterError(
                f"known-wallet roster unavailable: {path}"
            ) from exc

        if path.suffix.lower() == ".json":
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise KnownWalletRosterError(
                    f"known-wallet roster is invalid JSON: {path}"
                ) from exc
            found = list(_walk_json_addresses(value))
        else:
            found = [match.group(0) for match in ADDRESS_RE.finditer(text)]
        if not found:
            raise KnownWalletRosterError(
                f"known-wallet roster is empty: {path}"
            )
        wallets.extend(found)

    unique = list(dict.fromkeys(wallets))
    if not unique:
        raise KnownWalletRosterError("known-wallet roster has no valid addresses")
    return unique


def build_cielo_alert_row(
    message: Any,
    *,
    label_to_wallet: Mapping[str, str],
    observed_at: str | datetime | None = None,
    bot: str = DEFAULT_BOT,
    channel_title: str = DEFAULT_CHANNEL_TITLE,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    if bool(getattr(message, "out", False)):
        return None
    row = parse_cielo_wallet_alert(
        getattr(message, "raw_text", "") or "",
        label_to_wallet=label_to_wallet,
    )
    if row is None:
        return None
    message_id = int(getattr(message, "id", 0) or 0)
    bot_name = _bot_name(bot)
    source_key = f"cielo:{message_id}"
    row.update({
        "channel": bot_name,
        "channel_title": channel_title,
        "feed_key": f"cielo:{bot_name}",
        "feed_kind": "telegram_bot",
        "feed_title": DEFAULT_FEED_TITLE,
        "message_id": message_id,
        "message_at": _iso(getattr(message, "date", None)),
        "observed_at": _iso(observed_at),
        "source_key": source_key,
        "coalesce_key": source_key,
    })
    if db_path and not row.get("mint"):
        # Cielo never sends the mint (MEASURED: 0 of 3,441 alerts). Recover it
        # from our own log by ticker + market cap + time -- see cielo_mint.
        # `mint_source`/`mint_reason` stay on the row so a miss is diagnosable
        # and a recovered mint is never mistaken for one Cielo supplied.
        mint, reason = resolve_mint(
            db_path, row.get("symbol"), row.get("market_cap_usd"),
            _epoch_or_none(row.get("observed_at")))
        row["mint_reason"] = reason
        if mint:
            row["mint"] = mint
            row["mint_source"] = "resolved:symbol+mcap"
    return row


def _epoch_or_none(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(
                value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def write_heartbeat(path: str | Path) -> None:
    """Liveness proof for the health panel: touched after every processed
    message AND every successful label refresh (a real Telegram round
    trip) — so 'listener alive' and 'wallets quiet' stop looking alike
    (2026-07-09: a 3h organic alert lull read as an outage)."""
    p = Path(path)
    tmp = p.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"t": time.time()}), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass                    # the heartbeat must never kill the ear


def append_jsonl(path: str | Path, row: Mapping[str, Any]) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
        fh.write("\n")


class ListenerHealth:
    """Small atomic diagnostic state kept separately from the heartbeat."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict[str, Any] = {
            "label_refresh_failures": 0,
            "unmapped_label_alerts": 0,
        }
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass

    def _persist(self) -> bool:
        self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(self.data, sort_keys=True),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def note_refresh_success(self, *, labels: int, known_wallets: int) -> bool:
        self.data.update({
            "label_map_status": "current",
            "labels": labels,
            "known_wallets": known_wallets,
            "last_label_refresh_at": datetime.now(timezone.utc).isoformat(),
            "last_label_refresh_error": None,
        })
        return self._persist()

    def note_refresh_failure(self, reason: str) -> tuple[int, bool]:
        count = int(self.data.get("label_refresh_failures", 0)) + 1
        self.data.update({
            "label_refresh_failures": count,
            "label_map_status": "retained_after_failure",
            "last_label_refresh_failure_at": datetime.now(timezone.utc).isoformat(),
            "last_label_refresh_error": reason,
        })
        return count, self._persist()

    def note_unmapped(self, *, label: str, message_id: int) -> tuple[int, bool]:
        count = int(self.data.get("unmapped_label_alerts", 0)) + 1
        self.data.update({
            "unmapped_label_alerts": count,
            "last_unmapped_label": label,
            "last_unmapped_message_id": message_id,
            "last_unmapped_at": datetime.now(timezone.utc).isoformat(),
        })
        return count, self._persist()


class SeenMessageStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.last_message_id = self._load()

    def _load(self) -> int:
        if not self.path.exists():
            return 0
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        try:
            return int(data.get("last_message_id", 0))
        except (TypeError, ValueError):
            return 0

    def should_accept(self, message_id: int) -> bool:
        return int(message_id) > self.last_message_id

    def mark_seen(self, message_id: int) -> None:
        message_id = int(message_id)
        if message_id <= self.last_message_id:
            return
        self.last_message_id = message_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"last_message_id": self.last_message_id}, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.path)


async def _latest_message_id(client: Any, entity: Any) -> int:
    latest = None
    async for latest in client.iter_messages(entity, limit=1):
        break
    return int(getattr(latest, "id", 0) or 0) if latest else 0


async def refresh_label_map(
    client: Any,
    entity: Any,
    *,
    known_wallets: Sequence[str],
    wait_seconds: float,
    limit: int,
) -> tuple[dict[str, str], int]:
    latest_id = await _latest_message_id(client, entity)
    sent = await client.send_message(entity, "/list")

    labels: dict[str, str] = {}
    max_seen = int(getattr(sent, "id", 0) or 0)
    deadline = asyncio.get_running_loop().time() + wait_seconds
    while True:
        async for message in client.iter_messages(entity, limit=limit):
            message_id = int(getattr(message, "id", 0) or 0)
            if message_id <= latest_id:
                break
            max_seen = max(max_seen, message_id)
            if not bool(getattr(message, "out", False)):
                labels.update(parse_cielo_list_label_map(
                    getattr(message, "raw_text", "") or "",
                    known_wallets,
                ))
        if labels or asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(0.5)
    return labels, max_seen


def _stdout_log(line: str) -> None:
    print(line, flush=True)


def _log_sample(count: int) -> bool:
    """Log initial failures and sparse milestones while counters remain exact."""
    return count <= 3 or count % 100 == 0


class LabelMapRefresher:
    """Own the last known-good map and replace it only from complete inputs."""

    def __init__(
        self,
        known_wallet_paths: Sequence[str | Path],
        *,
        wait_seconds: float,
        limit: int,
        health: ListenerHealth,
        heartbeat: str | Path | None = None,
        logger: Callable[[str], None] = _stdout_log,
    ):
        self.known_wallet_paths = tuple(known_wallet_paths)
        self.wait_seconds = wait_seconds
        self.limit = limit
        self.health = health
        self.heartbeat = heartbeat
        self.logger = logger
        self.labels: dict[str, str] = {}

    def _failed(self, reason: str) -> bool:
        count, persisted = self.health.note_refresh_failure(reason)
        if _log_sample(count):
            self.logger(json.dumps({
                "status": "label_map_refresh_failed",
                "reason": reason,
                "failures": count,
                "health_persisted": persisted,
                "retained_labels": len(self.labels),
            }, sort_keys=True))
        return False

    async def refresh(self, client: Any, entity: Any) -> bool:
        try:
            known_wallets = load_known_wallet_roster(self.known_wallet_paths)
        except KnownWalletRosterError as exc:
            return self._failed(str(exc))

        try:
            labels, _max_seen = await refresh_label_map(
                client,
                entity,
                known_wallets=known_wallets,
                wait_seconds=self.wait_seconds,
                limit=self.limit,
            )
        except Exception as exc:
            return self._failed(
                f"Cielo /list refresh failed: {type(exc).__name__}: {exc}"
            )
        if not labels:
            return self._failed("Cielo /list produced an empty label map")

        # One asyncio task performs this assignment without yielding. Readers
        # therefore see either the prior complete dict or this complete dict.
        self.labels = dict(labels)
        persisted = self.health.note_refresh_success(
            labels=len(self.labels),
            known_wallets=len(known_wallets),
        )
        if self.heartbeat is not None:
            write_heartbeat(self.heartbeat)
        self.logger(json.dumps({
            "status": "label_map_refreshed",
            "labels": len(self.labels),
            "known_wallets": len(known_wallets),
            "health_persisted": persisted,
        }, sort_keys=True))
        return True


def _unmapped_label_only_alert(
    message: Any,
    label_to_wallet: Mapping[str, str],
) -> str | None:
    raw = getattr(message, "raw_text", "") or ""
    if ADDRESS_RE.search(raw):
        return None
    match = re.match(r"\s*#([A-Za-z0-9_.-]+)\b", raw)
    if not match:
        return None
    label = match.group(1)
    if label in label_to_wallet or f"#{label}" in label_to_wallet:
        return None
    # Reuse the authoritative grammar so malformed/non-swap messages are not
    # misclassified as map misses.
    if parse_cielo_wallet_alert(raw, label_to_wallet={label: "1" * 32}) is None:
        return None
    return label


_LEDGERS: dict[str, Any] = {}


def _discovery_ledger(jsonl: str | Path):
    """One discovery ledger per data dir (the dir the adapter jsonl
    lives in); the listener has no audit trail, so the ledger's own
    file is its record."""
    from .wallet_discovery import Ledger
    d = os.path.dirname(os.fspath(jsonl)) or "."
    led = _LEDGERS.get(d)
    if led is None:
        led = _LEDGERS[d] = Ledger(d)
    return led


def process_cielo_message(
    message: Any,
    *,
    label_to_wallet: Mapping[str, str],
    seen: SeenMessageStore,
    jsonl: str | Path,
    heartbeat: str | Path,
    health: ListenerHealth,
    logger: Callable[[str], None] = _stdout_log,
    observed_at: str | datetime | None = None,
    bot: str = DEFAULT_BOT,
    channel_title: str = DEFAULT_CHANNEL_TITLE,
    db_path: str | Path | None = None,
) -> str:
    message_id = int(getattr(message, "id", 0) or 0)
    if not seen.should_accept(message_id):
        return "duplicate"
    row = build_cielo_alert_row(
        message,
        label_to_wallet=label_to_wallet,
        observed_at=observed_at or datetime.now(timezone.utc),
        bot=bot,
        channel_title=channel_title,
        db_path=db_path,
    )
    if row is None:
        label = _unmapped_label_only_alert(message, label_to_wallet)
        if label is None:
            return "ignored"
        count, persisted = health.note_unmapped(
            label=label,
            message_id=message_id,
        )
        # Category 3 part 2: the dropped alert is a wallet proposal from
        # the Cielo list that ends refused, named — never a silent drop
        _led = _discovery_ledger(jsonl)
        _led.propose_and_settle(label, "cielo", "refused", "unmapped-label",
                                via="cielo")
        _led.flush()                        # low volume: the tally lands now
        if _log_sample(count):
            logger(json.dumps({
                "status": "unmapped_cielo_label_alert",
                "label": label,
                "message_id": message_id,
                "count": count,
                "health_persisted": persisted,
            }, sort_keys=True))
        return "unmapped_label"

    append_jsonl(jsonl, row)
    seen.mark_seen(message_id)
    write_heartbeat(heartbeat)
    logger(json.dumps({
        "source_key": row["source_key"],
        "wallet": row.get("wallet"),
        "side": row.get("side"),
        "symbol": row.get("symbol"),
    }, sort_keys=True))
    return "written"


async def _run_live(args: argparse.Namespace) -> int:
    if not args.enable_live and os.getenv("MEMEHOUND_CIELO_LISTENER_ENABLED") != "1":
        print(json.dumps({
            "ok": False,
            "status": "disabled",
            "message": "pass --enable-live or set MEMEHOUND_CIELO_LISTENER_ENABLED=1",
        }, sort_keys=True))
        return 0

    try:
        from telethon import TelegramClient, events
    except ModuleNotFoundError as exc:
        raise SystemExit("Telethon is not installed; use the repo venv telegram extra") from exc

    load_env(args.env)
    api_id = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise SystemExit("TELEGRAM_API_ID and TELEGRAM_API_HASH are required")

    seen = SeenMessageStore(args.state)
    health = ListenerHealth(args.health)
    label_refresher = LabelMapRefresher(
        args.known_wallets or DEFAULT_KNOWN_WALLETS,
        wait_seconds=args.list_wait_seconds,
        limit=args.list_limit,
        health=health,
        heartbeat=args.heartbeat,
    )

    async with TelegramClient(resolve_session(args.session), int(api_id), api_hash) as client:
        if not await client.is_user_authorized():
            raise SystemExit("Telegram session is not authorized")
        entity = await client.get_entity(_bot_name(args.bot))

        async def sync_labels() -> None:
            await label_refresher.refresh(client, entity)

        if args.sync_list:
            await sync_labels()

        async def on_message(event: Any) -> None:
            message = event.message
            process_cielo_message(
                message,
                label_to_wallet=label_refresher.labels,
                seen=seen,
                jsonl=args.jsonl,
                heartbeat=args.heartbeat,
                health=health,
                observed_at=datetime.now(timezone.utc),
                bot=args.bot,
                channel_title=args.channel_title,
                db_path=args.mint_db,
            )

        client.add_event_handler(on_message, events.NewMessage(chats=entity))

        refresh_task = None
        if args.sync_list and args.label_refresh_seconds > 0:
            async def refresh_loop() -> None:
                while True:
                    await asyncio.sleep(args.label_refresh_seconds)
                    await sync_labels()

            refresh_task = asyncio.create_task(refresh_loop())
        try:
            if args.listen_seconds:
                await asyncio.sleep(args.listen_seconds)
            else:
                await client.run_until_disconnected()
        finally:
            client.remove_event_handler(on_message)
            if refresh_task is not None:
                refresh_task.cancel()
                try:
                    await refresh_task
                except asyncio.CancelledError:
                    pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable-live", action="store_true")
    parser.add_argument("--jsonl", default=DEFAULT_JSONL)
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--session", default=DEFAULT_SESSION)
    parser.add_argument("--env", default=DEFAULT_ENV)
    parser.add_argument("--bot", default=DEFAULT_BOT)
    parser.add_argument("--channel-title", default=DEFAULT_CHANNEL_TITLE)
    parser.add_argument("--known-wallets", action="append", default=None)
    parser.add_argument("--sync-list", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--list-wait-seconds", type=float, default=5.0)
    parser.add_argument("--list-limit", type=int, default=12)
    parser.add_argument("--label-refresh-seconds", type=float, default=1800.0)
    parser.add_argument("--listen-seconds", type=float, default=0.0)
    parser.add_argument("--mint-db", default="data/memehound.db",
                        help="audit DB used to recover the mint Cielo omits "
                             "(ticker + market cap + time); '' disables")
    parser.add_argument("--heartbeat",
                        default="data/cielo-listener-heartbeat.json")
    parser.add_argument("--health", default=DEFAULT_HEALTH)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_run_live(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
