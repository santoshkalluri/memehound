"""Record-only x_heat stamp: X mention velocity as a top-marker sample.

The mention-velocity study (research/audit-2026-08-03/mention-velocity-study.md)
settled "can mention counts be a bullish signal?" — NO as an entry signal
(echo-guarded dose-response is flat-to-negative), but the loud end is a
proven top-marker class: >=10 CA-joined mentions/hour produced 0 winners
of 12 with mean 0.60x forward — the third confirmation of the same market
law (AG hot hours, crowded wallet piles). n=12 is too thin to wire, so
this module only RECORDS {mentions_1h, authors_1h, x_heat} on entry
evidence and convergence marks, growing the sample toward a possible
future EXIT-evidence leg (the AG-call top-marker family). Nothing reads
it for decisions, and unlike exp 3/4/5 it carries NO experiment clock —
it is an evidence field, not a hypothesis with a verdict date.

Design rules (the ag_stamps/devintel siblings'):
- fed by kolbook.poll's existing parse — one reader of the gmgn_x rows;
  every CA-bearing tweet notes here BEFORE the freshness skip, so stale
  rows still count toward the window they belong to;
- JOIN BY CA ONLY, never ticker: the study's loudest "CATE" was an EVM
  token sharing the symbol (a 7:1 poisoning) — note() re-validates base58
  even though kolbook already filtered;
- one bounded read-only seed of the last hour at startup, so a restart
  never zeroes the rolling window; an exact-duplicate guard absorbs the
  seed/poll overlap;
- fail-open everywhere; a dark feed stamps nothing (unknown-never-fake).
"""
from __future__ import annotations

import json
import sqlite3
import time

from .agbook import B58

# study §1c: 10+ mentions/hour = 0/12 winners, mean 0.60x forward — the
# top-marker threshold this stamp exists to re-sample at scale
X_HEAT_MENTIONS_HR = 10
WINDOW_S = 3600.0
SEED_WINDOW_S = 3900.0          # 65 min: covers the window + clock skew
SEED_ROW_LIMIT = 5000           # bounded read, always
MAX_MINTS = 20_000
PER_MINT_CAP = 2_000            # a spam storm caps out, never balloons
MAX_SEEN = 20_000               # seed/poll overlap dedupe memory


class XHeat:
    """In-RAM per-mint rolling mention window answering snapshot(mint)."""

    def __init__(self):
        self.mints: dict[str, list[tuple[float, str]]] = {}
        self.ok = False                 # any row ever absorbed
        self._seen: dict[tuple, int] = {}   # (t, author, mint) dedupe

    # ------------------------------------------------------------ intake

    def note(self, mint: str, author: str, t: float) -> None:
        """One CA-bearing tweet. kolbook calls this for every parsed row;
        the seed calls it for the startup backlog. Never raises."""
        try:
            if not mint or not B58.match(mint):
                return                  # EVM/garbage: the CA-only law
            key = (round(float(t), 3), author, mint)
            if key in self._seen:
                return                  # seed/poll overlap, not a new tweet
            self._seen[key] = 1
            if len(self._seen) > MAX_SEEN:
                for k in list(self._seen)[:MAX_SEEN // 10]:
                    del self._seen[k]
            self.ok = True
            rows = self.mints.setdefault(mint, [])
            rows.append((float(t), author))
            if len(rows) > PER_MINT_CAP:
                del rows[:len(rows) - PER_MINT_CAP]
            if len(self.mints) > MAX_MINTS:
                self._prune()
        except Exception:
            pass                        # a stamp must never cost an entry

    def _prune(self) -> None:
        cutoff = time.time() - WINDOW_S
        self.mints = {m: r for m, r in self.mints.items()
                      if r and r[-1][0] >= cutoff}

    def seed(self, db_path: str) -> None:
        """Bounded one-shot over the last hour of gmgn_x rows so a restart
        keeps the window honest. Any failure leaves an empty index (dark
        feed = no stamp), never a crashed app."""
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                                  timeout=2.0)
            try:
                rows = con.execute(
                    "select t, payload_json from events "
                    "where stage='gmgn_x' and t > ? and mint is not null "
                    "order by t limit ?",
                    (time.time() - SEED_WINDOW_S, SEED_ROW_LIMIT)).fetchall()
            finally:
                con.close()
            for t, payload in rows:
                try:
                    row = json.loads(payload)
                except (TypeError, ValueError):
                    continue
                handle = (row.get("screen_name") or "").strip().lstrip("@")
                if handle:
                    self.note(row.get("token_address") or "",
                              handle.lower(), float(t))
        except Exception:
            pass

    # ------------------------------------------------------------ answer

    def snapshot(self, mint: str) -> dict:
        """{mentions_1h, authors_1h, x_heat} for one mint; {} while the
        feed is dark (unknown-never-fake). Zero mentions on a flowing feed
        is a real zero."""
        try:
            if not self.ok:
                return {}
            cutoff = time.time() - WINDOW_S
            rows = self.mints.get(mint)
            if rows:
                live = [(t, a) for t, a in rows if t >= cutoff]
                if live:
                    self.mints[mint] = live
                else:
                    del self.mints[mint]
                    live = []
            else:
                live = []
            n = len(live)
            return {"mentions_1h": n,
                    "authors_1h": len({a for _, a in live}),
                    "x_heat": n >= X_HEAT_MENTIONS_HR}
        except Exception:
            return {}
