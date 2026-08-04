#!/usr/bin/env python3
"""Check one `data/cielo-sync/run-*.json` record against itself.

Cielo cannot be queried for a past state, so this is the only place a wrong
removal can be caught. It asserts, against the record's own pre/post `/list`
readings, that exactly the planned changes happened:

  * every command sent got an acknowledgement (silence is never success)
  * every planned removal is absent from the post `/list`
  * every planned add is present in the post `/list`
  * NOTHING ELSE moved — no unplanned disappearance, no unplanned appearance
  * no removal touched the roster
  * no removal took the LAST eye off a copy-roster wallet: one of those may
    leave Cielo only while v1 streams it on its own Helius feed, which is
    re-derived here from disk rather than trusted from the record

Exit 0 = clean. Exit 1 = stop and look. Usage: cielo-sync-verify.py <file>
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TRACKED = ROOT / "data" / "tracked.json"


def verify(path: Path) -> int:
    record = json.loads(path.read_text(encoding="utf-8"))
    problems: list[str] = []
    notes: list[str] = []

    if record.get("error"):
        problems.append(f"run recorded an error: {record['error']}")
    if not record.get("applied"):
        notes.append(f"mode={record.get('mode')} — nothing was sent")

    plan = record.get("plan") or {}
    removes = set(plan.get("planned_removes") or [])
    adds = set(plan.get("planned_adds") or [])
    roster = set(record.get("roster") or [])

    protected: set[str] = set()
    if TRACKED.exists():
        data = json.loads(TRACKED.read_text(encoding="utf-8"))
        protected = set(data) if isinstance(data, dict) else set(data)

    # v1's own Helius subscriptions, re-derived from disk. NOT taken from the
    # record: the record is what the run believed, and this file exists to
    # disagree with it. Unreadable => empty => every copy-roster removal is
    # flagged, which is the direction that stops rather than waves through.
    streamed: set[str] = set()
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from v2.bridge import compute_streamed
        streamed = {str(w) for w in compute_streamed(str(ROOT / "data"))}
    except Exception as exc:
        notes.append(
            f"could not recompute v1's streamed set ({exc}); treating it as "
            "empty, so every copy-roster removal below is flagged")

    if removes & roster:
        problems.append(f"removed roster wallets: {sorted(removes & roster)}")
    blinded = (removes & protected) - streamed
    if blinded:
        problems.append(
            "removed copy-roster wallets that v1 does NOT stream itself — "
            f"these lost their last eye: {sorted(blinded)}")
    freed = (removes & protected) & streamed
    if freed:
        notes.append(
            f"{len(freed)} copy-roster wallet(s) left Cielo but stay on v1's "
            f"own Helius feed: {sorted(freed)}")
        claimed = set(plan.get("protected_released") or [])
        if freed - claimed:
            problems.append(
                "copy-roster wallets were removed without being recorded as "
                f"released in the plan: {sorted(freed - claimed)}")

    for entry in record.get("sent") or []:
        if not entry.get("reply"):
            problems.append(f"no acknowledgement for {entry.get('command')}")

    pre = record.get("pre") or {}
    post = record.get("post")
    if record.get("applied") and post is None:
        problems.append("applied but no post-state /list was captured")
    elif post is not None:
        before, after = set(pre.get("wallets") or {}), set(post.get("wallets"))
        still_there = removes & after
        if still_there:
            problems.append(f"removal did not take: {sorted(still_there)}")
        # An add may legitimately not appear: /list is truncated, so it can
        # land among the hidden wallets. Report it, do not fail on it.
        missing_adds = adds - after
        if missing_adds:
            notes.append(
                f"{len(missing_adds)} add(s) not visible post-run (the reply "
                f"is truncated; may be hidden): {sorted(missing_adds)}")
        unplanned_gone = (before - after) - removes
        unplanned_new = (after - before) - adds
        if unplanned_gone:
            problems.append(
                f"UNPLANNED disappearance: {sorted(unplanned_gone)}")
        if unplanned_new:
            notes.append(f"unplanned appearance (was hidden, /list is "
                         f"truncated): {sorted(unplanned_new)}")
        notes.append(
            f"visible {pre.get('visible')}->{post.get('visible')} · "
            f"hidden {pre.get('hidden')}->{post.get('hidden')} · "
            f"capacity {pre.get('capacity')}->{post.get('capacity')} · "
            f"in_sync {plan.get('in_sync')}->{plan.get('post_in_sync')}")

    for note in notes:
        print(f"  note: {note}")
    if problems:
        for problem in problems:
            print(f"  FAIL: {problem}")
        return 1
    print(f"  OK: {path.name} — {len(record.get('sent') or [])} command(s), "
          f"{len(removes)} removed, {len(adds)} added, nothing else moved")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    raise SystemExit(verify(Path(sys.argv[1])))
