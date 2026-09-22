"""Re-queue signatures the tracker released as irrecoverable while the
client was blind (2026-09-21, Solana transaction version 1).

What happened: mainnet started shipping version-1 transactions; the
client asked getTransaction with ``maxSupportedTransactionVersion: 0``,
the provider answered JSON-RPC -32015 for every one of them, the
tracker filed each as a plain ``transaction-fetch-miss``, retried it
FETCH_MISS_MAX times over hours and released it with an audited
``ingest/irrecoverable-sig`` row (reason ``transaction-fetch-miss-cap``).
Those rows name real trades of tracked wallets; the fixed client reads
them fine.

The one-shot repair: read those release rows from the events database
(read-only), and put each (wallet, sig) back into the wallet's durable
``owed`` list in data/wallet-cursors.json — the same rows the tracker's
``_note_owed`` writes and ``_restore_cursor`` re-queues at start-up, so
the NEXT daemon start fetches them through the ordinary retry lane
(events older than tracker.max_event_age_s are record-only there, so
nothing hours old is copy-traded).

Safety: the daemon is the sole writer of wallet-cursors.json and never
merges from disk (A4(c)); a second writer beside it would roll the
daemon's cursors back on disk and the daemon's next flush would erase the
re-queued rows anyway. So without --dry-run this refuses while the watch
daemon runs (pid or unit), and refuses when the cursor file is unreadable
(a store would quarantine it). --dry-run touches nothing: it never even
opens the cursor store.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time

from .wallet_cursor_store import WalletCursorStore

CURSOR_FILE = "wallet-cursors.json"
RELEASE_REASON = "transaction-fetch-miss-cap"

_SINCE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.I)
_UNITS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_since(text: str) -> float:
    """'24h', '90m', '2d', '3600' (seconds) -> seconds. Raises ValueError."""
    m = _SINCE.match(str(text or ""))
    if not m:
        raise ValueError(f"--since wants e.g. 24h, 90m, 2d or seconds, "
                         f"not {text!r}")
    n, unit = float(m.group(1)), m.group(2).lower()
    if n <= 0:
        raise ValueError("--since must be positive")
    return n * _UNITS[unit]


def released_sigs(db_path: str, since_s: float,
                  now: float | None = None) -> list[dict]:
    """Every ingest/irrecoverable-sig release (reason
    transaction-fetch-miss-cap) in the last ``since_s`` seconds, oldest
    first, one dict per (wallet, sig): t, wallet, sig, misses, age_s.
    Read-only (sqlite ``mode=ro``); a missing db is an empty list."""
    now = time.time() if now is None else float(now)
    if not os.path.exists(db_path):
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        cur = con.execute(
            "select t, wallet, payload_json from events "
            "where t >= ? and stage = 'ingest' "
            "and action = 'irrecoverable-sig' and reason = ? order by t",
            (now - since_s, RELEASE_REASON))
        out: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for t, wallet, payload in cur:
            try:
                ev = (json.loads(payload) or {}).get("evidence") or {}
            except (TypeError, ValueError):
                ev = {}
            sig = ev.get("sig")
            if not isinstance(wallet, str) or not isinstance(sig, str) \
                    or not wallet or not sig:
                continue
            if (wallet, sig) in seen:
                continue
            seen.add((wallet, sig))
            out.append({"t": float(t), "wallet": wallet, "sig": sig,
                        "misses": ev.get("misses"),
                        "age_s": ev.get("age_s")})
        return out
    finally:
        con.close()


def daemon_active(data_dir: str) -> str | None:
    """Why the data dir is owned right now ('pid N' / 'unit <state>'),
    or None when no watch daemon runs. Imported lazily: app pulls in
    the whole tree."""
    from .app import _daemon_unit_state, daemon_pid
    pid = daemon_pid(data_dir)
    if pid:
        return f"pid {pid}"
    state = _daemon_unit_state()
    if state in ("active", "activating", "reloading", "deactivating"):
        return f"unit {state}"
    return None


def cursor_file_readable(path: str) -> tuple[bool, str]:
    """(ok, why). An absent file is fine (a fresh store); an unreadable
    one is not — constructing a store would quarantine it."""
    if not os.path.exists(path):
        return True, "absent (a fresh file will be written)"
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, dict):
            return False, "top level is not an object"
        return True, f"{len(payload.get('wallets') or {})} wallet rows"
    except (OSError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def requeue(data_dir: str, rows: list[dict], *,
            recent_max: int = 64, now: float | None = None,
            max_age_s: float | None = None) -> dict:
    """Put each (wallet, sig) into the durable owed list, exactly as the
    tracker's _note_owed does, and checkpoint once. Returns a summary:
    added, already_owed, skipped (the already-owed pairs), expired
    (wallet, sig, age_s: refused, not written), anchored (wallets whose
    owed cap dropped an older owed signature to the row's anchor),
    wallets, path.

    Review 2026-09-22 (1C): a wallet row older than ``max_age_s`` (the
    tracker's cursor max age) is EXPIRED — the next daemon start skips
    it as gap-older-than-max-age, owed list and all. Writing into it
    would re-stamp updated_at and un-expire a stale cursor span the
    policy calls irrecoverable, and counting its already-owed rows as
    done said success for an obligation the start then discards. Such
    rows are refused, never written."""
    now = time.time() if now is None else float(now)
    path = os.path.join(data_dir, CURSOR_FILE)
    store = WalletCursorStore(path, recent_max=recent_max)
    if store.unreadable:
        raise RuntimeError(
            f"{path} was unreadable and has been quarantined by the store: "
            f"{store.unreadable}")
    added: list[tuple[str, str]] = []
    dup: list[tuple[str, str]] = []
    expired: list[tuple[str, str, float]] = []
    anchored: list[str] = []
    for row in rows:
        wallet, sig = row["wallet"], row["sig"]
        before = store.restore(wallet) or {}
        if before and max_age_s is not None:
            age = now - float(before.get("updated_at") or 0.0)
            if age > float(max_age_s):
                expired.append((wallet, sig, age))
                continue
        if sig in (before.get("owed") or []):
            dup.append((wallet, sig))
            continue
        anchor = store.note_owed(wallet, sig, True)
        added.append((wallet, sig))
        if anchor:
            anchored.append(wallet)
    # nothing added = nothing to write: refused and skipped rows leave
    # the file byte-for-byte as it was
    if added and not store.flush(force=True):
        raise RuntimeError(f"checkpoint of {path} failed "
                           f"(failed_flushes={store.failed_flushes}); "
                           f"nothing re-queued on disk")
    # prove it from disk, not from memory
    check = WalletCursorStore(path, recent_max=recent_max)
    missing = [(w, s) for w, s in added
               if s not in ((check.restore(w) or {}).get("owed") or [])]
    if missing:
        raise RuntimeError(f"re-read of {path} lacks {len(missing)} of the "
                           f"re-queued signatures (owed cap?): "
                           f"{missing[:3]}")
    return {"path": path, "added": len(added), "already_owed": len(dup),
            "skipped": dup, "expired": expired,
            "anchored": sorted(set(anchored)),
            "wallets": len({w for w, _ in added} | {w for w, _ in dup})}


def main(cfg, *, since: str = "24h", dry_run: bool = True,
         daemon_check=None, out=print, now: float | None = None) -> int:
    """CLI body. 0 = done (or nothing to do), 2 = refused (daemon running,
    cursor file unreadable, expired rows, or nothing re-queued because
    every row was already owed), 1 = bad input or a failed write."""
    daemon_check = daemon_check or daemon_active
    now = time.time() if now is None else float(now)
    try:
        since_s = parse_since(since)
    except ValueError as exc:
        out(f"replay-irrecoverable: {exc}")
        return 1
    data_dir = cfg.data_dir
    db_file = (getattr(getattr(cfg, "audit", None), "db_file", None)
               or "memehound.db")
    db_path = os.path.join(data_dir, db_file)
    try:
        rows = released_sigs(db_path, since_s, now)
    except sqlite3.Error as exc:
        out(f"replay-irrecoverable: cannot read {db_path}: {exc}")
        return 1
    wallets = sorted({r["wallet"] for r in rows})
    out(f"replay-irrecoverable: {len(rows)} signature(s) of "
        f"{len(wallets)} wallet(s) released as irrecoverable "
        f"({RELEASE_REASON}) in the last {since} — source {db_path} "
        f"(read-only)")
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(r["t"]))
        out(f"  {when}  {r['wallet']}  {r['sig']}  misses={r['misses']}  "
            f"age_s={r['age_s']}")
    if not rows:
        out("nothing to re-queue")
        return 0
    cursor_path = os.path.join(data_dir, CURSOR_FILE)
    if dry_run:
        out(f"dry run: nothing written. Without --dry-run these join the "
            f"durable owed lists in {cursor_path} (the daemon must be "
            f"stopped: it is the file's sole writer) and the next "
            f"`run.py watch` start fetches them through the retry lane.")
        return 0
    owner = daemon_check(data_dir)
    if owner:
        out(f"refused: the watch daemon owns {data_dir} ({owner}). It is the "
            f"sole writer of {CURSOR_FILE} and never merges from disk, so a "
            f"second writer would roll its cursors back and its next flush "
            f"would erase the re-queued rows. Stop it (systemctl --user "
            f"stop memehound), run this again, then start it.")
        return 2
    ok, why = cursor_file_readable(cursor_path)
    if not ok:
        out(f"refused: {cursor_path} is unreadable ({why}); a store would "
            f"quarantine it. Fix or move the file first.")
        return 2
    rcfg = getattr(cfg, "recovery", None)
    recent_max = int(getattr(rcfg, "wallet_seen_persist_n", 64) or 0)
    max_age_s = float(getattr(rcfg, "wallet_max_gap_age_s", 21600)
                      or 21600)
    try:
        summary = requeue(data_dir, rows, recent_max=recent_max, now=now,
                          max_age_s=max_age_s)
    except RuntimeError as exc:
        out(f"replay-irrecoverable: {exc}")
        return 1
    for wallet, sig, age in summary["expired"]:
        out(f"  refused {wallet} {sig}: the wallet's cursor row was last "
            f"updated {age / 3600:.1f}h ago, older than "
            f"recovery.wallet_max_gap_age_s ({max_age_s / 3600:.1f}h) — "
            "the daemon's start discards that row as "
            "gap-older-than-max-age, so the obligation is expired; nothing "
            "was written to it")
    for wallet, sig in summary["skipped"]:
        out(f"  skipped {wallet} {sig}: already owed")
    if summary["added"]:
        out(f"re-queued {summary['added']} signature(s) for "
            f"{summary['wallets']} wallet(s) into {summary['path']} "
            f"({summary['already_owed']} already owed, skipped"
            + (f"; owed cap reached for {len(summary['anchored'])} "
               f"wallet(s), oldest kept as anchor: "
               f"{', '.join(summary['anchored'])}"
               if summary["anchored"] else "")
            + "). Start the daemon within its cursor max age "
            "(recovery.wallet_max_gap_age_s) or the rows are skipped as "
            "too old.")
    else:
        out(f"nothing re-queued: {summary['already_owed']} already owed "
            f"(skipped), {len(summary['expired'])} expired (refused)")
    if summary["expired"]:
        out(f"refused {len(summary['expired'])} signature(s) whose wallet "
            "row is older than the cursor max age (see above)")
        return 2
    return 0 if summary["added"] else 2
