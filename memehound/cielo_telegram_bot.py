"""Guarded Cielo Telegram wallet-management helper.

This module formats the documented Cielo Wallet Tracker bot commands and offers
an opt-in Telethon runner. Add/delete commands are write actions and require an
explicit confirmation flag before they are sent.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


DEFAULT_BOT = "EVMTrackerBot"
DEFAULT_ENV = os.path.expanduser("~/.config/memehound/telegram.env")
DEFAULT_SESSION = "data/telegram-bonkbot.session"

EVM_ADDRESS_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")
SOLANA_ADDRESS_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
ADDRESS_RE = re.compile(
    rf"({EVM_ADDRESS_RE.pattern.removeprefix(r'\b').removesuffix(r'\b')}"
    rf"|{SOLANA_ADDRESS_RE.pattern.removeprefix(r'\b').removesuffix(r'\b')})"
)


@dataclass(frozen=True)
class CommandPlan:
    kind: str
    command: str
    write: bool
    confirmed: bool

    @property
    def safe_to_send(self) -> bool:
        return not self.write or self.confirmed

    @property
    def redacted_command(self) -> str:
        return redact_addresses(self.command)


def _strip_bot_prefix(bot: str) -> str:
    return bot.strip().lstrip("@")


def load_env(path: str | Path) -> None:
    env_path = Path(path).expanduser()
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def resolve_session(session: str | Path, *, cwd: Path | None = None) -> str:
    path = Path(session).expanduser()
    if not path.is_absolute():
        path = (cwd or Path.cwd()) / path
    return str(path)


def validate_wallet_address(wallet: str) -> str:
    cleaned = wallet.strip()
    if EVM_ADDRESS_RE.fullmatch(cleaned) or SOLANA_ADDRESS_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError("wallet must be a Solana base58 address or EVM 0x address")


def _validate_label(label: str | None) -> str:
    if label is None:
        return ""
    cleaned = " ".join(label.strip().split())
    if not cleaned:
        return ""
    if "," in cleaned:
        raise ValueError("label cannot contain comma; commas are Cielo bulk separators")
    if "\n" in cleaned or "\r" in cleaned:
        raise ValueError("label cannot contain newlines")
    if cleaned.startswith("/"):
        raise ValueError("label cannot start with a bot command slash")
    return cleaned


def format_add_command(wallet: str, label: str | None = None) -> str:
    address = validate_wallet_address(wallet)
    cleaned_label = _validate_label(label)
    if cleaned_label:
        return f"/add {address} {cleaned_label}"
    return f"/add {address}"


def format_delete_command(wallet: str) -> str:
    return f"/delete {validate_wallet_address(wallet)}"


def build_command_plan(
    kind: str,
    *,
    wallet: str | None = None,
    label: str | None = None,
    yes: bool = False,
) -> CommandPlan:
    if kind == "status":
        return CommandPlan(kind=kind, command="/start", write=False, confirmed=yes)
    if kind == "list":
        return CommandPlan(kind=kind, command="/list", write=False, confirmed=yes)
    if kind == "add":
        if not wallet:
            raise ValueError("add requires wallet")
        return CommandPlan(
            kind=kind,
            command=format_add_command(wallet, label),
            write=True,
            confirmed=yes,
        )
    if kind in {"remove", "delete"}:
        if not wallet:
            raise ValueError("remove requires wallet")
        return CommandPlan(
            kind="remove",
            command=format_delete_command(wallet),
            write=True,
            confirmed=yes,
        )
    raise ValueError(f"unsupported Cielo Telegram action: {kind}")


def parse_capacity(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for key, label in (("solana", "Solana"), ("evm", "EVM")):
        match = re.search(
            rf"{label}\s*:\s*(\d+)\s*/\s*(\d+)\s*wallets?",
            text,
            re.IGNORECASE,
        )
        if match:
            out[f"{key}_used"] = int(match.group(1))
            out[f"{key}_limit"] = int(match.group(2))
    return out


def _compact_number(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = raw.strip().replace(",", "").replace("$", "")
    if not text:
        return None
    mult = 1.0
    if text[-1:].lower() == "k":
        mult = 1_000.0
        text = text[:-1]
    elif text[-1:].lower() == "m":
        mult = 1_000_000.0
        text = text[:-1]
    elif text[-1:].lower() == "b":
        mult = 1_000_000_000.0
        text = text[:-1]
    try:
        return float(text) * mult
    except ValueError:
        return None


def parse_cielo_wallet_alert(
    text: str,
    *,
    label_to_wallet: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Parse a Cielo Telegram wallet swap alert into a v2 wallet event row.

    Cielo alert text carries the configured label as the first hashtag. The
    wallet address may be absent from the visible text, so callers should pass
    the current Cielo label->wallet map built from /list or warden state.
    """
    raw = " ".join((text or "").split())
    if not raw or " swapped " not in f" {raw.lower()} ":
        return None

    label = None
    label_match = re.match(r"\s*#([A-Za-z0-9_.-]+)\b", raw)
    if label_match:
        label = label_match.group(1)

    wallet = None
    address_match = ADDRESS_RE.search(raw)
    if address_match:
        wallet = address_match.group(1)
    elif label and label_to_wallet:
        wallet = label_to_wallet.get(label) or label_to_wallet.get(f"#{label}")
    if not wallet:
        return None

    swap = re.search(
        r"(?i)\bSwapped\s+([0-9.,]+[KMB]?)\s+#([A-Za-z0-9]+)"
        r"\s*\(\s*\$([0-9.,]+[KMB]?)\s*\)\s+for\s+"
        r"([0-9.,]+[KMB]?)\s+#([A-Za-z0-9]+)\b",
        raw,
    )
    if not swap:
        return None

    from_amount = _compact_number(swap.group(1))
    from_symbol = swap.group(2).upper()
    usd_value = _compact_number(swap.group(3))
    to_amount = _compact_number(swap.group(4))
    to_symbol = swap.group(5).upper()
    if from_amount is None or to_amount is None:
        return None

    if from_symbol == "SOL" and to_symbol != "SOL":
        side = "BUY"
        sol_amount = from_amount
        token_amount = to_amount
        symbol = to_symbol
    elif to_symbol == "SOL" and from_symbol != "SOL":
        side = "SELL"
        sol_amount = to_amount
        token_amount = from_amount
        symbol = from_symbol
    else:
        return None

    platform = None
    platform_match = re.search(r"(?i)\bOn\s+#([A-Za-z0-9_.-]+)", raw)
    if platform_match:
        platform = platform_match.group(1)
    mc_match = re.search(r"(?i)@\s*MC\s*:\s*\$([0-9.,]+[KMB]?)", raw)
    age_match = re.search(r"(?i)\bAge\s*:\s*([^|#]+)", raw)

    return {
        "source": "cielo",
        "kind": "wallet_trade",
        "alert_types": ["cielo_wallet_trade"],
        "wallet": wallet,
        "side": side,
        "symbol": symbol,
        "token_amount": token_amount,
        "sol_amount": sol_amount,
        "usd_value": usd_value,
        "market_cap_usd": _compact_number(mc_match.group(1)) if mc_match else None,
        "age": age_match.group(1).strip() if age_match else None,
        "platform": platform,
        "raw_text": raw,
    }


def redact_addresses(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        value = match.group(0)
        return f"{value[:6]}...{value[-4:]}"

    return ADDRESS_RE.sub(repl, text)


def _button_texts(message: Any) -> list[list[str]]:
    buttons = getattr(message, "buttons", None)
    if not buttons:
        return []
    rows: list[list[str]] = []
    for row in buttons:
        rows.append([str(getattr(button, "text", "")) for button in row])
    return rows


def message_record(message: Any) -> dict[str, Any]:
    text = getattr(message, "raw_text", "") or ""
    record: dict[str, Any] = {
        "id": int(getattr(message, "id", 0) or 0),
        "date": getattr(getattr(message, "date", None), "isoformat", lambda: None)(),
        "out": bool(getattr(message, "out", False)),
        "text": redact_addresses(" ".join(text.split())),
    }
    capacity = parse_capacity(text)
    if capacity:
        record["capacity"] = capacity
    buttons = _button_texts(message)
    if buttons:
        record["buttons"] = buttons
    return record


async def run_plan(
    plan: CommandPlan,
    *,
    env: str | Path = DEFAULT_ENV,
    session: str | Path = DEFAULT_SESSION,
    bot: str = DEFAULT_BOT,
    wait_seconds: float = 2.0,
    limit: int = 8,
) -> int:
    if not plan.safe_to_send:
        print(json.dumps({
            "dry_run": True,
            "write": plan.write,
            "command": plan.redacted_command,
            "hint": "pass --yes to send this write command",
        }))
        return 0

    try:
        from telethon import TelegramClient
    except ModuleNotFoundError as exc:
        raise SystemExit(
            "Telethon is not installed. Use the repo venv or install the "
            "telegram extra."
        ) from exc

    load_env(env)
    api_id = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise SystemExit("TELEGRAM_API_ID and TELEGRAM_API_HASH are required")

    client = TelegramClient(resolve_session(session), int(api_id), api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit("Telegram session is not authorized")
        entity = await client.get_entity(_strip_bot_prefix(bot))
        latest = None
        async for latest in client.iter_messages(entity, limit=1):
            break
        latest_id = int(getattr(latest, "id", 0) or 0) if latest else 0

        sent = await client.send_message(entity, plan.command)
        await asyncio.sleep(wait_seconds)

        messages = []
        async for message in client.iter_messages(entity, limit=limit):
            message_id = int(getattr(message, "id", 0) or 0)
            if message_id <= latest_id:
                break
            messages.append(message_record(message))

        print(json.dumps({
            "bot": _strip_bot_prefix(bot),
            "action": plan.kind,
            "sent_message_id": int(getattr(sent, "id", 0) or 0),
            "sent": redact_addresses(plan.command),
            "messages": list(reversed(messages)),
        }, ensure_ascii=False))
        return 0
    finally:
        await client.disconnect()


def _add_runtime_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    """Declare the runtime flags on `parser`.

    `suppress_defaults=True` is required for the subcommand parent parser.
    argparse parses a subcommand into a FRESH namespace and then copies every
    key onto the parent namespace (`_SubParsersAction.__call__`), so a parent
    parser that re-declares these flags with real defaults silently overwrites
    whatever the user passed BEFORE the subcommand. SUPPRESS leaves the key out
    of the subnamespace unless it was actually given, so the pre-subcommand
    value survives.
    """
    def default(value: Any) -> Any:
        return argparse.SUPPRESS if suppress_defaults else value

    parser.add_argument("--env", default=default(DEFAULT_ENV))
    parser.add_argument("--session", default=default(DEFAULT_SESSION))
    parser.add_argument("--bot", default=default(DEFAULT_BOT))
    parser.add_argument("--wait-seconds", type=float, default=default(2.0))
    parser.add_argument("--limit", type=int, default=default(8))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Guarded Cielo Telegram wallet add/remove helper."
    )
    _add_runtime_args(parser)
    runtime_parent = argparse.ArgumentParser(add_help=False)
    _add_runtime_args(runtime_parent, suppress_defaults=True)

    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser(
        "status",
        parents=[runtime_parent],
        help="send /start and print the bot status",
    )
    subparsers.add_parser(
        "list",
        parents=[runtime_parent],
        help="send /list and print tracked wallets",
    )

    add = subparsers.add_parser(
        "add",
        parents=[runtime_parent],
        help="add a wallet with /add",
    )
    add.add_argument("wallet")
    add.add_argument("--label", default="")
    add.add_argument("--yes", action="store_true")

    remove = subparsers.add_parser(
        "remove",
        parents=[runtime_parent],
        help="remove a wallet with /delete",
    )
    remove.add_argument("wallet")
    remove.add_argument("--yes", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        plan = build_command_plan(
            args.action,
            wallet=getattr(args, "wallet", None),
            label=getattr(args, "label", None),
            yes=bool(getattr(args, "yes", False)),
        )
    except ValueError as exc:
        parser.error(str(exc))
        return 2
    return asyncio.run(run_plan(
        plan,
        env=args.env,
        session=args.session,
        bot=args.bot,
        wait_seconds=args.wait_seconds,
        limit=args.limit,
    ))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
