"""Diff `data/v2/cielo-wallets.txt` against Cielo's live `/list` and emit the
minimum add/remove commands that converge them.

NOT SCHEDULED, and dry-run by default. Sending requires an explicit `--apply`.
This drives a third-party bot on a personal Telegram account; an unattended
write loop against it is an owner decision, not a default.

Three measured facts shape the design (2026-08-02, see CHANGELOG):

  * The Free plan seat cap is exactly 50 Solana wallets and it was 50/50 FULL.
    An `/add` cannot succeed until a seat is freed, so removals are always
    issued before adds.
  * The Telegram `/list` reply is TRUNCATED. It rendered 45 entries and then
    "See the full list on https://app.cielo.finance/my-wallets" while `/start`
    reported 50/50. Proven: deleting one visible wallet caused a previously
    invisible one to appear. So the live view is a LOWER BOUND on what Cielo
    tracks, never a complete inventory.
  * Because of that truncation, "wanted but not visible" does not prove absent.
    Adds are therefore best-effort and capped; removals only ever target
    wallets we can actually SEE and that the roster does not want.

A fourth, added 2026-08-02 evening: the copy roster is protected from removal
because losing SIGHT of a wallet we trade behind is the destructive outcome —
not losing its Cielo seat. Once the tier was repointed to 50 wallets with zero
overlap with v1's own Helius feed, blanket protection pinned 13 of the 50 seats
to wallets already streamed at priority 0, capping the sync at 32/50. Removal
of a copy-roster wallet is now allowed exactly when v1 streams it itself.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

from . import cielo_telegram_bot as bot_mod
from .cielo_telegram_bot import (
    DEFAULT_BOT,
    DEFAULT_ENV,
    format_add_command,
    format_delete_command,
    parse_capacity,
    validate_wallet_address,
)


DEFAULT_ROSTER = "data/v2/cielo-wallets.txt"

#: The live copy roster. Wallets here are being COPIED right now, and several
#: of them sit on Cielo without being in `cielo-wallets.txt` — the transport
#: allocator and the v1 roster are maintained separately (MEASURED 2026-08-02:
#: 4 of the 37 removable extras were on it).
#:
#: The hazard is losing SIGHT of a wallet we are trading behind, not losing its
#: Cielo seat. So membership here is no longer protection on its own: it is
#: protection only for a wallet v1 does NOT stream on its own Helius feed (see
#: DEFAULT_DATA_DIR). MEASURED 2026-08-02: protecting on membership alone
#: pinned 13 of the 50 Cielo seats to wallets already streamed at priority 0,
#: capping the sync at 32/50 against a target list that overlaps v1's own feed
#: by exactly zero.
DEFAULT_PROTECTED = "data/tracked.json"

#: Where the rosters that make up v1's own Helius subscription set live. Read
#: through `v2.bridge.compute_streamed`, the SAME function the transport
#: allocator uses to decide which wallets deserve a Cielo seat in the first
#: place — one rule, not two copies that can drift apart.
DEFAULT_DATA_DIR = "data"

#: One append-only JSON record per run lands here. Cielo cannot be queried
#: historically, so this directory is the ONLY reconstruction of what we did.
DEFAULT_AUDIT_DIR = "data/cielo-sync"

#: Session copies are made HERE, inside the project tree. Not /tmp: SQLite
#: locking misbehaves on the sandbox tmpfs (measured 2026-08-02), and a
#: corrupted session costs the owner a personal Telegram re-authentication.
SESSION_WORKDIR = "data/cielo-sync/.session-work"

#: Never send more than this many commands in one run.
DEFAULT_MAX_COMMANDS = 10
#: Hard ceiling on deletions per run. Exceeding it aborts the whole plan.
DEFAULT_MAX_REMOVALS = 5
#: Seconds between commands. This is someone else's bot; do not hammer it.
DEFAULT_PACE_SECONDS = 8.0

#: "✅<label> - <address>\n/edit_<id>" — one tracked wallet in a /list reply.
LIST_ENTRY_RE = re.compile(
    r"✅(?P<label>.+?)\s+-\s+"
    r"(?P<address>[1-9A-HJ-NP-Za-km-z]{32,44})\s*\n/edit_(?P<edit_id>\d+)"
)
LIST_TRUNCATED_RE = re.compile(r"See the full list on", re.IGNORECASE)

#: An acknowledgement of an /add or /delete, as Cielo actually words them
#: (captured live 2026-08-02): "Wallet <address> deleted 👍" and "Wallet
#: added👍", plus the two refusals it is known to send.
#:
#: Matching "any incoming message" is NOT good enough and this is measured:
#: Cielo pushes wallet SWAP ALERTS into the same chat, and one arrived between
#: a /delete and its acknowledgement, so the alert was recorded as the reply.
#: That would let a genuinely unanswered command look answered — exactly the
#: failure the stop-on-silence rule exists to catch.
ACK_RE = re.compile(
    r"(?i)\b(deleted|removed|added|already\s+(?:tracked|added|exists)"
    r"|maximum\s+number\s+of\s+wallets|not\s+found|invalid)\b"
)


@dataclass(frozen=True)
class LiveList:
    """What a `/list` reply actually told us."""

    wallets: dict[str, str]           # address -> label
    truncated: bool = False
    solana_used: int | None = None
    solana_limit: int | None = None

    @property
    def hidden_count(self) -> int:
        """Wallets Cielo tracks that `/list` did not show."""
        if self.solana_used is None:
            return 0
        return max(0, self.solana_used - len(self.wallets))


@dataclass
class SyncPlan:
    removes: list[str] = field(default_factory=list)
    adds: list[str] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    refused: str | None = None
    #: Copy-roster wallets held to their Cielo seat because nothing else
    #: streams them. Cutting one would genuinely blind us.
    pinned: list[str] = field(default_factory=list)
    #: Copy-roster wallets the guard let go this run: still copied, still on
    #: v1's own Helius feed, so the Cielo seat bought no extra sight. Recorded
    #: by name because it is the one class of removal an auditor must be able
    #: to re-justify after the fact — Cielo keeps no history.
    released: list[str] = field(default_factory=list)

    @property
    def command_count(self) -> int:
        return len(self.removes) + len(self.adds)

    def commands(self) -> list[str]:
        """Removals first — the roster is seat-capped and usually full."""
        out = [format_delete_command(w) for w in self.removes]
        out += [format_add_command(w, self.labels.get(w)) for w in self.adds]
        return out


def parse_list_reply(text: str) -> LiveList:
    """Parse one Cielo `/list` reply into addresses and a truncation flag."""
    raw = text or ""
    wallets = {
        m.group("address"): m.group("label").strip()
        for m in LIST_ENTRY_RE.finditer(raw)
    }
    capacity = parse_capacity(raw)
    return LiveList(
        wallets=wallets,
        truncated=bool(LIST_TRUNCATED_RE.search(raw)),
        solana_used=capacity.get("solana_used"),
        solana_limit=capacity.get("solana_limit"),
    )


def read_roster(path: str | Path = DEFAULT_ROSTER) -> list[str]:
    """Read the bridge's wallet export, preserving order, dropping dupes."""
    seen: dict[str, None] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        seen.setdefault(validate_wallet_address(entry), None)
    return list(seen)


def read_protected(path: str | Path | None = DEFAULT_PROTECTED) -> set[str]:
    """The live copy roster: wallets we are trading behind right now.

    Reads `data/tracked.json` (a {wallet: state} map). A missing file yields
    an empty set — but a file that exists and cannot be parsed raises, because
    silently protecting nothing is the failure mode that costs a wallet.

    Membership is a CANDIDATE for protection, not protection itself. See
    `build_sync_plan`: one of these is pinned to its Cielo seat only while v1
    is not already streaming it (`read_streamed`).
    """
    if not path:
        return set()
    source = Path(path)
    if not source.exists():
        return set()
    data = json.loads(source.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return {str(w) for w in data}
    return {str(w if isinstance(w, str) else w.get("wallet")) for w in data
            if w}


def read_streamed(data_dir: str | Path = DEFAULT_DATA_DIR) -> set[str]:
    """Wallets v1 already subscribes to on its OWN Helius websocket.

    Delegates to `v2.bridge.compute_streamed` — the function the transport
    allocator already uses to keep Cielo seats off wallets we stream ourselves
    (v2/bridge.py, mirroring app.py:1319-1354). It is imported rather than
    re-implemented so the two can never disagree about what "streamed" means.

    RAISES on any failure, including the import. The caller must decide what
    to do, and the only safe decision is to fall back to an empty set, which
    protects every copy-roster wallet exactly as before this existed.
    """
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:            # `v2` is not an installed package
        sys.path.insert(0, root)
    from v2.bridge import compute_streamed

    return {str(w) for w in compute_streamed(str(data_dir))}


#: Things that must never reach a log file, in the order they are stripped.
#: Wallet addresses are deliberately NOT here — they are public, and the audit
#: record is worthless for rollback without them.
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(api[-_]?key|api[-_]?hash|api[-_]?id|token|secret|"
               r"password|passwd|session)\b\s*[=:]\s*\S+"),
    re.compile(r"(?<![\w.])\+\d[\d\s().-]{7,}\d(?![\w.])"),   # phone numbers
    re.compile(r"\b[0-9a-f]{32,}\b"),                          # hex secrets
)


def scrub_secrets(text: str) -> str:
    """Remove credential-shaped substrings before anything is written to disk.

    Belt and braces: the bot's replies are not expected to contain any of
    this, but the audit record is written unattended by a timer and nobody
    reviews it before it lands.
    """
    out = text or ""
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("[REDACTED]", out)
    return out


def _run_id(now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(now or time.time(), tz=timezone.utc)
    return stamp.strftime("%Y%m%dT%H%M%SZ")


def write_audit_record(record: dict[str, Any],
                       audit_dir: str | Path = DEFAULT_AUDIT_DIR) -> Path:
    """Write one run to its own file, append-only: never overwrite a record.

    Cielo exposes no history. If this file is lost or clobbered, a wrong
    removal cannot be identified, let alone undone.
    """
    directory = Path(audit_dir)
    directory.mkdir(parents=True, exist_ok=True)
    base = f"run-{record.get('run_id') or _run_id()}"
    path = directory / f"{base}.json"
    suffix = 1
    while path.exists():                       # never clobber a prior run
        path = directory / f"{base}-{suffix}.json"
        suffix += 1
    body = json.dumps(record, ensure_ascii=False, indent=1, default=str)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(scrub_secrets(body) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


#: Only one sync may talk to the bot at a time. Once this is on a timer, an
#: operator running it by hand is no longer hypothetical, and two instances
#: would plan against the same `/list` and send contradictory commands.
LOCK_PATH = "data/cielo-sync/.sync.lock"


class SyncAlreadyRunning(RuntimeError):
    """Another sync holds the lock. Fail closed rather than double-send."""


@contextlib.contextmanager
def exclusive_run(lock_path: str | Path = LOCK_PATH) -> Iterator[None]:
    """Hold an advisory lock for the duration of one sync, or refuse.

    Non-blocking on purpose: waiting would just queue a second burst of
    commands at a bot that is already being written to.
    """
    import fcntl

    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("w")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SyncAlreadyRunning(
                f"another Cielo sync holds {path}; refusing to run a second "
                "writer against the same tracker"
            ) from exc
        handle.write(f"{os.getpid()} {time.time()}\n")
        handle.flush()
        yield
    finally:
        handle.close()


@contextlib.contextmanager
def session_copy(session: str | Path,
                 workdir_root: str | Path = SESSION_WORKDIR) -> Iterator[str]:
    """Yield a throwaway copy of a Telethon session inside the project tree.

    The live session file is NEVER opened by this tool. Telethon writes to the
    session on every connect; doing that in place risks corrupting the owner's
    personal Telegram authentication, and a session another process holds open
    fails with `database is locked` anyway.
    """
    source = Path(session)
    if not source.suffix:
        source = source.with_suffix(".session")
    if not source.exists():
        raise SystemExit(f"session file not found: {source}")
    root = Path(workdir_root)
    root.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="sess-", dir=str(root)))
    try:
        target = workdir / source.name
        shutil.copy2(source, target)
        for extra in (".session-journal", "-journal", "-wal", "-shm"):
            sidecar = Path(str(source) + extra)
            if sidecar.exists():
                shutil.copy2(sidecar, workdir / sidecar.name)
        os.chmod(target, 0o600)
        yield str(target)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def build_sync_plan(
    roster: Sequence[str],
    live: LiveList,
    *,
    max_commands: int = DEFAULT_MAX_COMMANDS,
    max_removals: int = DEFAULT_MAX_REMOVALS,
    label_prefix: str = "mh",
    protected: Sequence[str] | set[str] | None = None,
    streamed: Sequence[str] | set[str] | None = None,
) -> SyncPlan:
    """Minimum add/remove set to move Cielo toward `roster`.

    Safety invariants, in priority order:
      1. A wallet in `roster` is NEVER removed. Removing something the bot
         wants watched is the one destructive outcome here.
      1b. A wallet in `protected` (the live copy roster) is never removed
         WHILE IT IS NOT IN `streamed`. The hazard is going blind on a wallet
         we are trading behind, and that only happens when Cielo is its only
         eye. A copy-roster wallet v1 already subscribes to on its own Helius
         websocket keeps being watched after its Cielo seat is freed, so it is
         an ordinary removal candidate. `streamed` defaults to EMPTY, which
         restores the old blanket protection — an unknown streamed set must
         never be read as "everything is covered elsewhere".
      2. Only wallets VISIBLE in the live list are removal candidates; the
         reply is truncated, so an unseen wallet is not a known wallet.
      3. Adds never exceed the seats that removals plus current headroom free,
         because the plan is useless if the tracker rejects it at capacity.
      4. More than `max_removals` deletions refuses the ENTIRE plan. That cap
         is the blast-radius floor and applies to released copy-roster wallets
         exactly as it does to any other extra.
    """
    plan = SyncPlan()
    wanted = list(dict.fromkeys(roster))
    wanted_set = set(wanted)
    keep_set = set(protected or ())
    streamed_set = set(streamed or ())
    visible = set(live.wallets)

    # A silent or unparsed /list reads as "tracks nothing". Never plan on it.
    if not visible and (live.solana_used or 0) > 0:
        plan.refused = (
            f"refusing: /list showed 0 wallets but the tracker reports "
            f"{live.solana_used} in use — the listing was not parsed"
        )
        return plan

    missing = [w for w in wanted if w not in visible]
    extras = [w for w in live.wallets if w not in wanted_set]

    # The copy roster splits in two: wallets Cielo is the ONLY eye on (pinned,
    # never removable) and wallets v1 streams itself (released — the seat buys
    # no sight, so it can go back to the roster the allocator actually wants).
    on_roster = [w for w in extras if w in keep_set]
    plan.pinned = [w for w in on_roster if w not in streamed_set]
    plan.released = [w for w in on_roster if w in streamed_set]
    if plan.pinned:
        plan.notes.append(
            f"{len(plan.pinned)} extra(s) are on the live copy roster "
            f"({DEFAULT_PROTECTED}) and are streamed NOWHERE else, so they are "
            "NOT removal candidates: " + ", ".join(sorted(plan.pinned))
        )
    if plan.released:
        plan.notes.append(
            f"{len(plan.released)} extra(s) are on the live copy roster but v1 "
            "already streams them on its own Helius feed (priority 0, "
            "app.py:1319-1354), so freeing their Cielo seat costs no sight: "
            + ", ".join(sorted(plan.released))
        )
    if on_roster and not streamed_set:
        plan.notes.append(
            "v1's streamed set is EMPTY or unknown — every copy-roster wallet "
            "is being pinned as a precaution. Removals will stay capped until "
            "it can be read."
        )
    extras = [w for w in extras if w not in set(plan.pinned)]

    if live.truncated or live.hidden_count:
        plan.notes.append(
            f"/list is truncated: {len(visible)} shown, "
            f"{live.hidden_count} tracked-but-hidden. Adds are best-effort; "
            "a 'missing' wallet may already be tracked."
        )

    if len(extras) > max_removals:
        plan.notes.append(
            f"{len(extras)} removable extras exceed --max-removals "
            f"{max_removals}; taking the first {max_removals} this run."
        )
    plan.removes = extras[:max_removals]

    # Seats we can actually fill: current headroom + what we just freed.
    if live.solana_used is not None and live.solana_limit is not None:
        headroom = max(0, live.solana_limit - live.solana_used)
    else:
        headroom = len(missing)
    seats = headroom + len(plan.removes)
    if len(missing) > seats:
        plan.notes.append(
            f"{len(missing)} wallets missing but only {seats} seat(s) "
            f"available (limit={live.solana_limit}, used={live.solana_used}); "
            "capping adds to the free seats."
        )
    plan.adds = missing[:seats]

    # Trim to the per-run command budget, removals first (they unlock seats).
    if plan.command_count > max_commands:
        plan.notes.append(
            f"plan of {plan.command_count} commands exceeds --max-commands "
            f"{max_commands}; truncating (run again to continue converging)."
        )
        keep_removes = min(len(plan.removes), max_commands)
        plan.removes = plan.removes[:keep_removes]
        plan.adds = plan.adds[: max(0, max_commands - keep_removes)]

    for wallet in plan.adds:
        plan.labels[wallet] = f"{label_prefix}{wallet[:4]}"

    if len(plan.removes) > max_removals:  # belt and braces
        plan.refused = (
            f"refusing: {len(plan.removes)} removals exceeds the hard cap "
            f"of {max_removals}"
        )
    # Invariants 1 and 1b, asserted rather than assumed.
    overlap = sorted(set(plan.removes) & wanted_set)
    if overlap:
        plan.refused = (
            "refusing: plan would remove wallets the roster wants tracked: "
            + ", ".join(overlap)
        )
    # 1b is now conditional, so assert the CONDITION, not the membership: a
    # copy-roster wallet may leave Cielo only while v1 streams it itself.
    held_overlap = sorted((set(plan.removes) & keep_set) - streamed_set)
    if held_overlap:
        plan.refused = (
            "refusing: plan would remove copy-roster wallets that v1 does not "
            "stream on its own feed: " + ", ".join(held_overlap)
        )
    # Keep `released` honest: only what this run actually sends.
    plan.released = [w for w in plan.released if w in set(plan.removes)]
    return plan


def record_unplaced(plan: "SyncPlan", roster, live: "LiveList",
                    data_dir, now: float | None = None
                    ) -> list[tuple[str, str]]:
    """Category 3 part 2: every rostered wallet the plan could NOT seat
    on Cielo this run is a proposal that ends refused, with the reason —
    "no-seat-list-truncated" when /list hid part of the tracked set (the
    5 wallets stuck at 45/50), else "no-seat". Written to the discovery
    ledger under data_dir; nothing else changes."""
    from .wallet_discovery import Ledger
    wanted = list(dict.fromkeys(roster))
    missing = [w for w in wanted if w not in live.wallets]
    unplaced = [w for w in missing if w not in set(plan.adds)]
    why = ("no-seat-list-truncated" if (live.truncated or live.hidden_count)
           else "no-seat")
    out = [(w, why) for w in unplaced]
    if out and data_dir:
        led = Ledger(str(data_dir))
        for w, reason in out:
            led.propose_and_settle(w, "cielo", "refused", reason,
                                   via="cielo", now=now)
        led.flush()
    return out


def plan_payload(
    plan: SyncPlan, live: LiveList, roster: Sequence[str]
) -> dict[str, Any]:
    return {
        "roster_wanted": len(set(roster)),
        "live_visible": len(live.wallets),
        "live_truncated": live.truncated,
        "live_hidden": live.hidden_count,
        "capacity": {
            "solana_used": live.solana_used,
            "solana_limit": live.solana_limit,
        },
        "in_sync": len(set(roster) & set(live.wallets)),
        "planned_removes": plan.removes,
        "planned_adds": plan.adds,
        # The rollback record for the one judgement call in the plan.
        "protected_pinned": plan.pinned,
        "protected_released": plan.released,
        "commands": plan.commands(),
        "command_count": plan.command_count,
        "notes": plan.notes,
        "refused": plan.refused,
    }


class ListReplyMissing(RuntimeError):
    """Cielo did not answer /list.

    MEASURED 2026-08-02: after a burst of commands the bot simply did not
    reply, and neither the outgoing /list nor any reply remained in history.
    An empty reply MUST NOT be read as "Cielo tracks nothing" — that would
    turn a silent bot into a plan to blind-add the whole roster.
    """


async def _await_reply(client, entity, command, *, after_id, matches,
                       wait_seconds, attempts=4):
    """Send `command` and poll for a reply newer than `after_id` that matches."""
    await client.send_message(entity, command)
    for _ in range(attempts):
        await asyncio.sleep(wait_seconds)
        async for message in client.iter_messages(entity, limit=25):
            if int(getattr(message, "id", 0) or 0) <= after_id:
                break
            if getattr(message, "out", False):
                continue
            text = getattr(message, "raw_text", "") or ""
            if matches(text):
                return text
    return None


async def _fetch_live(client, entity, *,
                      wait_seconds: float) -> tuple[LiveList, dict[str, Any]]:
    """Send /list and /start and parse the replies, or raise.

    Polls for each reply instead of sleeping a fixed interval, and treats a
    missing /list as a hard error rather than an empty tracker. Returns the
    parsed view AND the raw replies, because the raw text is the evidence the
    audit record needs — Cielo cannot be re-queried for a past state.
    """
    newest = 0
    async for message in client.iter_messages(entity, limit=1):
        newest = int(getattr(message, "id", 0) or 0)

    listing = await _await_reply(
        client, entity, "/list", after_id=newest,
        matches=lambda t: bool(LIST_ENTRY_RE.search(t)),
        wait_seconds=wait_seconds,
    )
    if listing is None:
        raise ListReplyMissing(
            "no /list reply from the bot; refusing to plan against an "
            "unknown tracker state"
        )

    newest = 0
    async for message in client.iter_messages(entity, limit=1):
        newest = int(getattr(message, "id", 0) or 0)
    status = await _await_reply(
        client, entity, "/start", after_id=newest,
        matches=lambda t: bool(parse_capacity(t)),
        wait_seconds=wait_seconds,
    )

    parsed = parse_list_reply(listing)
    capacity = parse_capacity(status or "")
    live = LiveList(
        wallets=parsed.wallets,
        truncated=parsed.truncated,
        solana_used=capacity.get("solana_used", parsed.solana_used),
        solana_limit=capacity.get("solana_limit", parsed.solana_limit),
    )
    return live, {
        "at": time.time(),
        "list_reply": listing,
        "start_reply": status,
        "wallets": dict(live.wallets),
        "visible": len(live.wallets),
        "truncated": live.truncated,
        "hidden": live.hidden_count,
        "capacity": {"solana_used": live.solana_used,
                     "solana_limit": live.solana_limit},
    }


async def _send_and_capture(client, entity, command, *,
                            wait_seconds: float) -> dict[str, Any]:
    """Send one command and record whatever the bot said back.

    A missing reply is recorded as `null`, never guessed at. The caller
    decides whether silence is fatal; this function only reports.
    """
    newest = 0
    async for message in client.iter_messages(entity, limit=1):
        newest = int(getattr(message, "id", 0) or 0)
    reply = await _await_reply(
        client, entity, command, after_id=newest,
        matches=lambda t: bool(ACK_RE.search(t)),
        wait_seconds=wait_seconds, attempts=3,
    )
    record = {"command": command, "at": time.time(), "reply": reply}
    if reply is not None:
        record["refused_by_bot"] = bool(
            re.search(r"(?i)maximum\s+number|not\s+found|invalid", reply))
    return record


async def run_sync(
    *,
    roster_path: str | Path = DEFAULT_ROSTER,
    env: str | Path = DEFAULT_ENV,
    session: str | Path | None = None,
    bot: str = DEFAULT_BOT,
    apply: bool = False,
    max_commands: int = DEFAULT_MAX_COMMANDS,
    max_removals: int = DEFAULT_MAX_REMOVALS,
    pace_seconds: float = DEFAULT_PACE_SECONDS,
    wait_seconds: float = 6.0,
    audit_dir: str | Path | None = DEFAULT_AUDIT_DIR,
    copy_session: bool = True,
    snapshot_only: bool = False,
    protected_path: str | Path | None = DEFAULT_PROTECTED,
    data_dir: str | Path | None = DEFAULT_DATA_DIR,
) -> int:
    try:
        from telethon import TelegramClient
    except ModuleNotFoundError as exc:
        raise SystemExit(
            "Telethon is not installed. Use the repo venv."
        ) from exc

    from . import wallet_control

    started = time.time()
    record: dict[str, Any] = {
        "run_id": _run_id(started),
        "started_at": started,
        "mode": ("snapshot" if snapshot_only else "apply" if apply
                 else "dry-run"),
        "bot": bot_mod._strip_bot_prefix(bot),
        "roster_path": str(roster_path),
        "protected_path": str(protected_path) if protected_path else None,
        "data_dir": str(data_dir) if data_dir else None,
        "caps": {"max_commands": max_commands, "max_removals": max_removals,
                 "pace_seconds": pace_seconds},
        "ok": False,
        "applied": False,
    }

    def finish(exit_code: int, payload: dict[str, Any] | None = None) -> int:
        record["finished_at"] = time.time()
        record["exit_code"] = exit_code
        if audit_dir:
            record["audit_file"] = str(write_audit_record(record, audit_dir))
        if payload is not None:
            payload["audit_file"] = record.get("audit_file")
            print(json.dumps(payload, ensure_ascii=False))
        return exit_code

    try:
        roster = read_roster(roster_path)
    except Exception as exc:                      # fail closed, change nothing
        record["error"] = f"roster unreadable: {exc}"
        return finish(1, {"ok": False, "applied": False,
                          "refused": record["error"]})
    record["roster"] = roster
    record["roster_count"] = len(set(roster))

    try:
        protected = read_protected(protected_path)
    except Exception as exc:      # a corrupt roster must not mean "protect 0"
        record["error"] = f"protected list unreadable: {exc}"
        return finish(1, {"ok": False, "applied": False,
                          "refused": record["error"]})
    record["protected_count"] = len(protected)

    # v1's own Helius subscriptions. A failure here is NOT fatal: it degrades
    # to the old blanket protection (nothing on the copy roster is removable)
    # and is recorded so a stalled convergence has a visible cause rather than
    # looking like Cielo refusing us.
    streamed: set[str] = set()
    if data_dir:
        try:
            streamed = read_streamed(data_dir)
        except Exception as exc:
            record["streamed_error"] = (
                f"could not read v1's streamed set from {data_dir}: {exc} — "
                "pinning every copy-roster wallet this run")
    record["streamed_count"] = len(streamed)

    bot_mod.load_env(env)
    api_id = os.getenv("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        record["error"] = "TELEGRAM_API_ID and TELEGRAM_API_HASH are required"
        finish(1)
        raise SystemExit(record["error"])

    live_session = bot_mod.resolve_session(
        session if session is not None else wallet_control.default_cielo_session()
    )
    record["session_copied"] = bool(copy_session)

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(exclusive_run())
        except SyncAlreadyRunning as exc:
            record["error"] = str(exc)
            return finish(1, {"ok": False, "applied": False,
                              "refused": str(exc)})
        if copy_session:
            resolved = stack.enter_context(session_copy(live_session))
        else:
            resolved = live_session
        client = TelegramClient(resolved, int(api_id), api_hash)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                record["error"] = "Telegram session is not authorized"
                finish(1)
                raise SystemExit(record["error"])
            entity = await client.get_entity(bot_mod._strip_bot_prefix(bot))
            try:
                live, pre = await _fetch_live(client, entity,
                                              wait_seconds=wait_seconds)
            except ListReplyMissing as exc:
                record["error"] = str(exc)
                return finish(1, {"ok": False, "dry_run": not apply,
                                  "applied": False, "refused": str(exc)})
            record["pre"] = pre

            if snapshot_only:
                record["ok"] = True
                return finish(0, {
                    "ok": True, "mode": "snapshot", "applied": False,
                    "visible": pre["visible"], "hidden": pre["hidden"],
                    "truncated": pre["truncated"], "capacity": pre["capacity"],
                    "roster_wanted": len(set(roster)),
                    "in_sync": len(set(roster) & set(live.wallets)),
                })

            plan = build_sync_plan(
                roster,
                live,
                max_commands=max_commands,
                max_removals=max_removals,
                protected=protected,
                streamed=streamed,
            )
            payload = plan_payload(plan, live, roster)
            payload["streamed_count"] = len(streamed)
            try:
                payload["unplaced"] = len(record_unplaced(
                    plan, roster, live, data_dir))
            except Exception as exc:             # the ledger never blocks
                payload["unplaced_error"] = str(exc)
            if record.get("streamed_error"):
                payload["streamed_error"] = record["streamed_error"]
            payload["applied"] = False
            payload["dry_run"] = not apply
            record["plan"] = payload

            if plan.refused:
                payload["ok"] = False
                record["error"] = plan.refused
                return finish(1, payload)
            if not apply:
                payload["ok"] = True
                record["ok"] = True
                payload["hint"] = "pass --apply to send these commands"
                return finish(0, payload)

            sent: list[dict[str, Any]] = []
            record["sent"] = sent
            for command in plan.commands():
                result = await _send_and_capture(
                    client, entity, command, wait_seconds=wait_seconds)
                sent.append(result)
                print(json.dumps({"sent": command,
                                  "reply": (result["reply"] or "")[:120]},
                                 ensure_ascii=False),
                      file=sys.stderr, flush=True)
                if result["reply"] is None:
                    # Silence from a rate-limited bot is exactly the state the
                    # last incident was caused by. Stop; do not keep sending.
                    record["error"] = (
                        f"no reply to {command.split()[0]}; stopped after "
                        f"{len(sent)} command(s)")
                    payload["applied"] = True
                    payload["sent"] = sent
                    payload["ok"] = False
                    payload["refused"] = record["error"]
                    record["applied"] = True
                    return finish(1, payload)
                await asyncio.sleep(pace_seconds)

            record["applied"] = True
            payload["applied"] = True
            payload["sent"] = sent
            try:
                _, post = await _fetch_live(client, entity,
                                            wait_seconds=wait_seconds)
                record["post"] = post
                payload["post_visible"] = post["visible"]
                payload["post_capacity"] = post["capacity"]
                payload["post_in_sync"] = len(
                    set(roster) & set(post["wallets"]))
            except ListReplyMissing as exc:
                # The writes happened; we simply cannot see the result yet.
                record["post_error"] = str(exc)
                payload["post_error"] = str(exc)
            payload["ok"] = True
            record["ok"] = True
            return finish(0, payload)
        finally:
            await client.disconnect()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cielo-sync",
        description=(
            "Diff data/v2/cielo-wallets.txt against Cielo's live /list and "
            "issue the minimum add/remove commands. Dry-run by default."
        ),
    )
    parser.add_argument("--roster", default=DEFAULT_ROSTER)
    parser.add_argument(
        "--protected", default=DEFAULT_PROTECTED,
        help="the live copy roster. One of these is never removed while v1 "
             "does not stream it itself. Pass '' to disable — do not.",
    )
    parser.add_argument(
        "--data-dir", default=DEFAULT_DATA_DIR,
        help="where the rosters that make up v1's own Helius subscription set "
             "live. Pass '' to treat that set as unknown, which pins every "
             "copy-roster wallet — the pre-2026-08-02 behaviour.",
    )
    parser.add_argument("--env", default=DEFAULT_ENV)
    parser.add_argument(
        "--session",
        default=None,
        help="Telegram session file; defaults to the dedicated Cielo session. "
             "NEVER point this at a session another process holds open.",
    )
    parser.add_argument("--bot", default=DEFAULT_BOT)
    parser.add_argument("--max-commands", type=int,
                        default=DEFAULT_MAX_COMMANDS)
    parser.add_argument("--max-removals", type=int,
                        default=DEFAULT_MAX_REMOVALS)
    parser.add_argument("--pace-seconds", type=float,
                        default=DEFAULT_PACE_SECONDS)
    parser.add_argument("--wait-seconds", type=float, default=6.0)
    parser.add_argument(
        "--audit-dir", default=DEFAULT_AUDIT_DIR,
        help="append-only per-run records; the ONLY history of what we sent",
    )
    parser.add_argument(
        "--no-session-copy", dest="copy_session", action="store_false",
        default=True,
        help="operate on the live session file in place (unsafe; for tests)",
    )
    parser.add_argument(
        "--snapshot-only", action="store_true",
        help="read /list and /start, record them, send no writes and no plan",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run", dest="apply", action="store_false", default=False,
        help="print the plan and send nothing (default)",
    )
    group.add_argument(
        "--apply", dest="apply", action="store_true",
        help="actually send the planned commands",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(run_sync(
        roster_path=args.roster,
        env=args.env,
        session=args.session,
        bot=args.bot,
        apply=args.apply,
        max_commands=args.max_commands,
        max_removals=args.max_removals,
        pace_seconds=args.pace_seconds,
        wait_seconds=args.wait_seconds,
        audit_dir=args.audit_dir,
        copy_session=args.copy_session,
        snapshot_only=args.snapshot_only,
        protected_path=args.protected or None,
        data_dir=args.data_dir or None,
    ))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
