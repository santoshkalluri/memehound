"""Biweekly reject re-sweep (plan 2026-07-11, alchemy key 3).

Re-grades every rejected-but-active wallet in graded.json on the free
Alchemy batch key (config alchemy.batch_url), then imports the passers
through `run.py grade` — the grade-only channel; roster entry still goes
through the normal bar + revalidation.

Read-only on production state except the final import step.
Usage: .venv/bin/python scripts/regrade-backlog.py [--dry-run]
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from memehound import config                                # noqa: E402
from memehound.rpc import Rpc                               # noqa: E402
from memehound.scout import grade, passes                   # noqa: E402
from memehound.tracker import wallet_history                # noqa: E402

CFG = config.load(os.path.join(REPO, "config.yaml"))


async def sweep() -> list[str]:
    url = getattr(getattr(CFG, "alchemy", None), "batch_url", "") or ""
    if not url:
        print("no alchemy.batch_url configured — refusing to ride Helius")
        return []
    graded = json.load(open(os.path.join(REPO, "data/graded.json")))
    tracked = set(json.load(open(os.path.join(REPO, "data/tracked.json"))))
    todo = [w for w, r in graded.items()
            if not r.get("passed") and w not in tracked
            and ((r.get("closed_trades") or 0) >= 1
                 or abs(r.get("net_sol") or 0) > 0.01
                 or (r.get("swaps_seen") or 0) >= 5)]
    rpc = Rpc(url, day_call_budget=0, persist_path=None)
    sem = asyncio.Semaphore(6)
    winners: list[str] = []
    done = 0
    t0 = time.time()

    async def one(w):
        nonlocal done
        async with sem:
            try:
                events = await asyncio.wait_for(
                    wallet_history(rpc, w, max_swaps=60, max_tx=90,
                                   max_age_s=30 * 86400), timeout=120)
            except Exception:
                done += 1
                return
            done += 1
            if passes(grade(events, w), CFG.scout):
                winners.append(w)
            if done % 200 == 0:
                print(f"  {done}/{len(todo)} swept, {len(winners)} pass, "
                      f"{(time.time() - t0) / 60:.0f} min", flush=True)

    print(f"sweeping {len(todo)} rejected-but-active wallets")
    await asyncio.gather(*(one(w) for w in todo))
    print(f"sweep done: {len(winners)} newly pass "
          f"({(time.time() - t0) / 60:.0f} min)")
    return winners


def main():
    winners = asyncio.run(sweep())
    if not winners:
        return
    if "--dry-run" in sys.argv:
        print("\n".join(winners))
        return
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
        fh.write("\n".join(winners) + "\n")
        path = fh.name
    try:
        subprocess.run([os.path.join(REPO, ".venv/bin/python"),
                        os.path.join(REPO, "run.py"), "grade", path],
                       cwd=REPO, timeout=3600, check=False)
    finally:
        os.unlink(path)


if __name__ == "__main__":
    main()
