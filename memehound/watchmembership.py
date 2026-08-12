"""Dynamic watch-tier membership shared by Helius and the GMGN export."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Mapping


MAX_GMGN_WATCH_WALLETS = 1000
WATCH_PRIORITY = 80


def replace_membership(current: set[str], wanted: Iterable[str]) \
        -> dict[str, set[str]]:
    replacement = set(wanted)
    added = replacement - current
    removed = current - replacement
    current.clear()
    current.update(replacement)
    return {"added": added, "removed": removed}


def wallet_row_is_registered(row: Mapping, registered: set[str]) -> bool:
    return str(row.get("wallet") or "") in registered


def reconcile_watch_membership(
        tracker, *, current: set[str], selected: Mapping[str, str],
        protected: set[str], watch_on_helius: bool) -> dict[str, set[str]]:
    """Replace the live watch set without disturbing higher-priority tiers."""
    wanted = set(selected)
    added = wanted - current
    removed = current - wanted
    if watch_on_helius:
        for wallet in sorted(removed - protected):
            tracker.untrack(wallet)
        for wallet in sorted(added):
            tracker.track(
                wallet, "watch:" + selected[wallet], priority=WATCH_PRIORITY)
    return replace_membership(current, wanted)


def write_wallet_export(path: str | Path, wallets: Iterable[str]) -> None:
    """Atomically replace the collector membership snapshot."""
    path = Path(path)
    ordered = list(dict.fromkeys(str(wallet) for wallet in wallets))
    if not ordered:
        raise ValueError("wallet export must not be empty")
    if len(ordered) > MAX_GMGN_WATCH_WALLETS:
        raise ValueError(
            f"wallet export exceeds {MAX_GMGN_WATCH_WALLETS} addresses")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(str(path) + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as output:
            output.write("\n".join(ordered) + "\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
