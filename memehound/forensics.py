"""Creator forensics: rug lineage tracking.

Burner creator wallets are disposable — the FUNDER behind them is not. Serial
ruggers rotate fresh creators but fund them from the same treasuries. So:

  1. every qualifying launch: snapshot the creator AND walk one hop up the
     funding tree (who sent this burner its first SOL?)
  2. every watched launch gets an OUTCOME when it leaves the bench:
     graduated / faded / rugged (raised real money, then the curve emptied)
  3. outcomes accrue to both creator and funder in data/creators.json

A new launch whose creator or funder carries dead launches is lineage-tainted:
still shadow-recorded (with taint features — training data), never bought.
"""
from __future__ import annotations

import json
import os

from .rpc import Rpc

CREATORS_FILE = "creators.json"
MAX_ROWS = 5000
OUTCOMES = ("graduated", "faded", "rugged")


def classify_outcome(peak_sol: float, final_sol: float, graduated: bool) -> str:
    if graduated:
        return "graduated"
    if peak_sol >= 8.0 and final_sol < peak_sol * 0.4:
        return "rugged"           # raised real money, then the curve emptied
    return "faded"                # never got going; died of indifference


class CreatorBook:
    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, CREATORS_FILE)
        self.creators: dict[str, dict] = {}
        self.funders: dict[str, dict] = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                blob = json.load(f)
            self.creators = blob.get("creators", {})
            self.funders = blob.get("funders", {})
        except (OSError, ValueError):
            pass

    def save(self):
        for book in (self.creators, self.funders):
            if len(book) > MAX_ROWS:      # keep the rows that carry signal
                keep = {k: v for k, v in book.items()
                        if v.get("rugged", 0) or v.get("graduated", 0)}
                rest = [kv for kv in book.items() if kv[0] not in keep]
                book.clear()
                book.update(dict(rest[-(MAX_ROWS // 2):]))
                book.update(keep)
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"creators": self.creators,
                           "funders": self.funders}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    # ------------------------------------------------------------- recording

    def _row(self, book: dict, addr: str) -> dict:
        return book.setdefault(addr, {"launches": 0, "graduated": 0,
                                      "faded": 0, "rugged": 0})

    def record(self, creator: str, outcome: str, funder: str | None):
        if outcome not in OUTCOMES:
            return
        row = self._row(self.creators, creator)
        row["launches"] += 1
        row[outcome] += 1
        if funder:
            row["funder"] = funder
            frow = self._row(self.funders, funder)
            frow["launches"] += 1
            frow[outcome] += 1
        self._dirty = getattr(self, "_dirty", 0) + 1
        if self._dirty >= 25:            # batch: outcomes land thousands/day
            self._dirty = 0
            self.save()

    # -------------------------------------------------------------- queries

    def taint(self, creator: str, funder: str | None) -> dict:
        """Lineage report: how much death trails this creator/funder."""
        c = self.creators.get(creator, {})
        f = self.funders.get(funder, {}) if funder else {}
        return {
            "creator_launches": c.get("launches", 0),
            "creator_rugged": c.get("rugged", 0),
            "creator_dead": c.get("rugged", 0) + c.get("faded", 0),
            "funder_creators": f.get("launches", 0),
            "funder_rugged": f.get("rugged", 0),
            "funder_dead": f.get("rugged", 0) + f.get("faded", 0),
        }

    def blocked(self, creator: str, funder: str | None) -> str | None:
        """Reason this lineage is untouchable, or None."""
        t = self.taint(creator, funder)
        if t["creator_rugged"] >= 1:
            return f"creator rugged {t['creator_rugged']}x before"
        if t["creator_dead"] >= 3:
            return f"creator has {t['creator_dead']} dead launches"
        if t["funder_rugged"] >= 2:
            return f"funder backed {t['funder_rugged']} rugs"
        return None


async def funding_source(rpc: Rpc, creator: str,
                         sigs: list | None = None) -> str | None:
    """One hop up the tree: who sent this wallet its first SOL?

    Burners have short histories, so the oldest visible signature IS the
    funding tx. Organic wallets with deep history aren't burners — skip.

    A caller that already paged this wallet can pass its `sigs`: a partial
    page (< 25 rows) proves the history is complete, so the 200-row
    re-fetch is skipped entirely — most burners fit in one page.
    """
    if sigs is None or len(sigs) >= 25:
        sigs = await rpc.signatures(creator, limit=200)
        if len(sigs) >= 200:
            return None
    if not sigs:
        return None
    oldest_sig = sigs[-1]["signature"]
    tx = await rpc.transaction(oldest_sig)
    if not tx:
        return None
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys_raw = msg.get("accountKeys") or []
    keys = [k.get("pubkey") if isinstance(k, dict) else k for k in keys_raw]
    meta = tx.get("meta") or {}
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    if creator not in keys:
        return None
    cidx = keys.index(creator)
    if cidx >= len(pre) or cidx >= len(post) or post[cidx] <= pre[cidx]:
        return None                        # oldest tx didn't credit them
    # the funder = another signer whose balance dropped in that tx
    for i, k in enumerate(keys_raw):
        if (isinstance(k, dict) and k.get("signer")
                and k.get("pubkey") != creator
                and i < len(pre) and i < len(post) and pre[i] > post[i]):
            return k["pubkey"]
    return None