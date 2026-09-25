"""Wallet discovery ledger — in equals out (Category 3 part 2, 2026-09-25).

Every source that proposes a wallet for grading (the scout's winner
hunt, launch buyers, hot pairs, birdeye, the GMGN smart-money and KOL
feeds, the miner drip, the Dune pull, file imports, the ear, the bench
re-tests, the Cielo list) writes one `proposal` row per proposal, and
each proposal ends in exactly one terminal row:

    graded    a grade was computed (passed True/False rides along)
    benched   parked for a scheduled re-test without a grade now
    refused   a rule said no (already-known, graded-recently, quote-mint,
              below-min-usd, unmapped-label, no-seat-list-truncated, ...)
    dropped   capacity or failure (governor, spare-pool-dry, over-budget,
              timeout, error); a governor drop is parked on the bench
              with a next-day clock by the caller, so it is retried

Rows go to two places: the audit trail when the caller has one (stage
"discovery", action "proposal" / "outcome") and always to the ledger's
own append-only file data/discovery-ledger.jsonl, so processes without
an audit (the Cielo listener, the sync) and the daily line share one
truth. A per-UTC-day, per-source tally (data/discovery-tally.json) is
kept by read-merge-write, because several processes write it. The check
the plan sets: per source per day, proposed = graded + benched + refused
+ dropped; a difference is a leak with the source named.
"""
from __future__ import annotations

import json
import os
import time

LEDGER_FILE = "discovery-ledger.jsonl"
TALLY_FILE = "discovery-tally.json"
OUTCOMES = ("graded", "benched", "refused", "dropped")
LEDGER_MAX_BYTES = 16 * 1024 * 1024     # two generations kept
TALLY_KEEP_DAYS = 21
FLUSH_EVERY_N = 25
FLUSH_EVERY_S = 30.0


class _NullAudit:
    def write(self, *_, **__) -> None:
        return None


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def _empty() -> dict:
    return {"proposed": 0, "graded": 0, "benched": 0, "refused": 0,
            "dropped": 0, "passed": 0, "reasons": {}}


class Ledger:
    """One per process (data_dir). `propose` returns a token the caller
    hands back to `settle`; a token settled twice is counted, not
    written twice (double_settled: a bug signal, never a leak)."""

    def __init__(self, data_dir: str, audit=None):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, LEDGER_FILE)
        self.tally_path = os.path.join(data_dir, TALLY_FILE)
        self.audit = audit or _NullAudit()
        self.read_only = False
        self._pending: dict[str, dict[str, dict]] = {}   # day -> src -> deltas
        self._pending_n = 0
        self._last_flush = time.time()
        self.double_settled = 0
        self.write_errors = 0

    # ------------------------------------------------------------ rows

    def propose(self, wallet: str, source: str, *, via: str | None = None,
                now: float | None = None, evidence: dict | None = None
                ) -> dict:
        now = time.time() if now is None else float(now)
        token = {"wallet": str(wallet), "source": str(source),
                 "day": day_of(now), "ts": now, "settled": False}
        self._row({"t": now, "ev": "proposal", "wallet": token["wallet"],
                   "source": token["source"], "via": via})
        ev = {"source": token["source"], "via": via}
        if evidence:
            ev.update(evidence)
        try:
            self.audit.write("discovery", "proposal", wallet=token["wallet"],
                             decision="proposed", reason=token["source"],
                             evidence=ev)
        except Exception:
            pass
        self._bump(token["day"], token["source"], "proposed")
        return token

    def settle(self, token: dict, outcome: str, reason: str, *,
               passed: bool | None = None, now: float | None = None,
               evidence: dict | None = None) -> bool:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown discovery outcome {outcome!r}")
        if not isinstance(token, dict) or token.get("settled"):
            self.double_settled += 1
            return False
        token["settled"] = True
        now = time.time() if now is None else float(now)
        self._row({"t": now, "ev": "outcome", "wallet": token["wallet"],
                   "source": token["source"], "day": token["day"],
                   "outcome": outcome, "reason": str(reason),
                   "passed": passed})
        ev = {"source": token["source"], "passed": passed,
              "proposed_at": token.get("ts")}
        if evidence:
            ev.update(evidence)
        try:
            self.audit.write("discovery", "outcome", wallet=token["wallet"],
                             decision=outcome, reason=str(reason),
                             evidence=ev)
        except Exception:
            pass
        self._bump(token["day"], token["source"], outcome,
                   reason=f"{outcome}:{reason}",
                   passed=bool(passed) if outcome == "graded" else False)
        return True

    def propose_and_settle(self, wallet: str, source: str, outcome: str,
                           reason: str, *, via: str | None = None,
                           passed: bool | None = None,
                           now: float | None = None) -> dict:
        tok = self.propose(wallet, source, via=via, now=now)
        self.settle(tok, outcome, reason, passed=passed, now=now)
        return tok

    # --------------------------------------------------------- persist

    def _row(self, row: dict) -> None:
        if self.read_only:
            return
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            if (os.path.exists(self.path)
                    and os.path.getsize(self.path) > LEDGER_MAX_BYTES):
                if os.path.exists(self.path + ".old"):
                    os.replace(self.path + ".old", self.path + ".old.1")
                os.replace(self.path, self.path + ".old")
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, separators=(",", ":"),
                                    default=str) + "\n")
        except (OSError, ValueError, TypeError):
            self.write_errors += 1

    def _bump(self, day: str, source: str, key: str, *, reason=None,
              passed: bool = False) -> None:
        cell = self._pending.setdefault(day, {}).setdefault(source, _empty())
        cell[key] += 1
        if passed:
            cell["passed"] += 1
        if reason:
            cell["reasons"][reason] = cell["reasons"].get(reason, 0) + 1
        self._pending_n += 1
        if (self._pending_n >= FLUSH_EVERY_N
                or time.time() - self._last_flush >= FLUSH_EVERY_S):
            self.flush()

    def flush(self) -> None:
        """Read-merge-write the day tally: the daemon, the Dune pull, the
        listener and the sync all add to the same file."""
        if not self._pending:
            return
        pending, self._pending, self._pending_n = self._pending, {}, 0
        self._last_flush = time.time()
        if self.read_only:
            return
        try:
            doc = read_tally(self.data_dir)
            for day, srcs in pending.items():
                dd = doc.setdefault(day, {})
                for src, delta in srcs.items():
                    cell = dd.setdefault(src, _empty())
                    for k in ("proposed", "graded", "benched", "refused",
                              "dropped", "passed"):
                        cell[k] = int(cell.get(k) or 0) + int(delta[k])
                    rs = cell.setdefault("reasons", {})
                    for r, n in delta["reasons"].items():
                        rs[r] = int(rs.get(r) or 0) + int(n)
            for day in sorted(doc)[:-TALLY_KEEP_DAYS]:
                del doc[day]
            os.makedirs(self.data_dir, exist_ok=True)
            tmp = self.tally_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, separators=(",", ":"), sort_keys=True)
            os.replace(tmp, self.tally_path)
        except (OSError, ValueError, TypeError):
            self.write_errors += 1


# ------------------------------------------------------------- readers

def read_tally(data_dir: str) -> dict:
    try:
        with open(os.path.join(data_dir, TALLY_FILE), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def day_counts(data_dir: str, day: str) -> dict[str, dict]:
    """{source: {proposed, graded, benched, refused, dropped, passed,
    reasons}} for one UTC day, from the tally file."""
    out = {}
    for src, cell in (read_tally(data_dir).get(day) or {}).items():
        if isinstance(cell, dict):
            c = _empty()
            for k in c:
                if k != "reasons":
                    c[k] = int(cell.get(k) or 0)
            c["reasons"] = dict(cell.get("reasons") or {})
            out[str(src)] = c
    return out


def leaks(counts: dict[str, dict]) -> list[dict]:
    """Sources whose proposals did not all end: [{source, proposed,
    settled, missing}] — a positive `missing` is a leak; a negative one
    means a settle without a proposal (a bug on the writer side)."""
    out = []
    for src, c in sorted(counts.items()):
        settled = (c["graded"] + c["benched"] + c["refused"] + c["dropped"])
        if settled != c["proposed"]:
            out.append({"source": src, "proposed": c["proposed"],
                        "settled": settled,
                        "missing": c["proposed"] - settled})
    return out


def summary_line(counts: dict[str, dict]) -> str:
    """One compact line per source: in = graded (passed) + benched +
    refused + dropped, LEAK n when they differ."""
    bits = []
    for src, c in sorted(counts.items(), key=lambda kv: -kv[1]["proposed"]):
        settled = (c["graded"] + c["benched"] + c["refused"] + c["dropped"])
        part = (f"{src} in {c['proposed']} = graded {c['graded']} "
                f"({c['passed']} pass) + benched {c['benched']} + refused "
                f"{c['refused']} + dropped {c['dropped']}")
        if settled != c["proposed"]:
            part += f" LEAK {c['proposed'] - settled:+d}"
        bits.append(part)
    return "; ".join(bits) if bits else "no proposals"


def top_reasons(counts: dict[str, dict], limit: int = 6) -> list[str]:
    agg: dict[str, int] = {}
    for c in counts.values():
        for r, n in c["reasons"].items():
            agg[r] = agg.get(r, 0) + int(n)
    return [f"{r} {n}" for r, n in sorted(agg.items(),
                                           key=lambda kv: -kv[1])[:limit]]
