"""Insider screen for wallet recruiting.

The scout grades a wallet's realized PnL from chain truth — but a *manufactured*
record passes that bar cleanly. The dev's own cluster buys their own launches
in the first block, sells into the retail that follows, and books a spotless
win rate. Copy such a wallet and you're buying exactly when the insider sells.

So before a graded winner is trusted as a LEADER (roster / slow roster), screen
its record for the three insider tells, all from data we already hold:

  1. lineage   — the wallet's own funder IS the creator/funder of the coins it
                 "won" on: it profited on its own team's launches.
  2. ring      — >half its profit comes from ONE creator family (funded from
                 one treasury): a captive book, not a trader.
  3. sniper    — it buys within seconds of mint creation across many coins:
                 an informative EYE (keep as a sensor) but a terrible leader —
                 we can never fill where it filled.

Verdicts: "clean" (roster-eligible), "sniper-profile" / "insider-ring" /
"insider-lineage" (all sensor only, never roster). An insider buying isn't
predicting a pump, it's causing one — that's a signal worth keeping as a
watch-only sensor, not a leader, and not discarded (2026-07-31: ring/lineage
demoted from hard reject to sensor-only, same lane sniper-profile already
uses). Unknown is never guilty — a check that can't resolve enough creators
simply abstains.
"""
from __future__ import annotations

import json
import os
import statistics
import time

from .models import WalletEvent

SCREEN_TTL_S = 7 * 86400          # a stored verdict is trusted this long
_LOOKBACK_S = 30 * 86400          # same 30-day ruler grading uses
_READ_CAP = 600

# Bump when the verdict logic changes: a stored verdict from an older
# version is treated as stale and re-screened, so a rule fix (e.g. the
# thin-coverage guard) re-evaluates the roster instead of trusting a
# verdict computed under the old rule.
# v3 (2026-07-31): sniper check now requires a REAL creation timestamp
# (t0) and skips mints whose only clock is the legacy `t` (outcome-time)
# fallback — see load_launch_index()/_unpack_info(). The bug this fixes
# meant sniper-profile could never fire at all (0 stamps across 9.15M
# rows), so no previously-stored verdict changes meaning; the bump is
# purely to follow the stated convention for a verdict-logic change.
SCREEN_VERSION = 3

# A ring verdict needs the creators of enough of the wallet's WINS to be
# resolvable — else we're judging concentration on a thin slice. FLiYfD2z
# booked +124 SOL over 9 mints we can't resolve (creators pre-date our
# registry); convicting it "ring" on the small resolvable remainder was
# wrong. Below this coverage the concentration check abstains.
_RING_MIN_COVERAGE = 0.5

# ---- verdict ranking: worse verdicts win when a wallet trips several tells.
# "inconclusive" ranks with clean — roster-eligible, not a reject — it just
# records that we couldn't judge concentration (thin creator coverage).
_RANK = {"clean": 0, "inconclusive": 0, "sniper-profile": 1,
         "insider-ring": 2, "insider-lineage": 2}


def is_reject(verdict: str) -> bool:
    # 2026-07-31: insider-ring / insider-lineage no longer hard-reject — an
    # insider buying is information (it's causing the pump, not predicting
    # it), so both route to sensor-only instead, same lane sniper-profile
    # already uses. Nothing is a hard reject at this screen any more; the
    # function is kept (rather than deleted) so call sites read unchanged
    # and any future genuinely-unrecoverable verdict has an obvious home.
    return False


def is_sensor_only(verdict: str) -> bool:
    return verdict in ("sniper-profile", "insider-ring", "insider-lineage")


# ---------------------------------------------------------------- launch index

_index_cache: dict = {"key": None, "map": {}}


def load_launch_index(data_dir: str) -> dict:
    """mint -> (creator, funder, created_ts, ts_is_real), memoized by file
    identity.

    created_ts prefers `t0` (the launch's real creation time — Launch.t0,
    see launch.py:142/569/686) and falls back to the legacy `t` field for
    rows written before 2026-07-31, which have no `t0`. `t` is OUTCOME time
    (when the row was written, i.e. rugged/faded/graduated) — NOT creation
    time; a wallet's first buy on a mint routinely predates its `t` (2026-07-31
    bug: 83.6% of first-buy events in wallet-events.db precede their mint's
    `t`). ts_is_real is False whenever created_ts came from that fallback, so
    a caller needing a genuine creation clock (e.g. sniper latency) can skip
    the mint instead of computing a garbage number from an outcome timestamp.
    Old rows are therefore not latency-measurable — they can still resolve
    creator/funder for lineage/ring, which never touch the timestamp.

    launches.jsonl is append-only and large. After the initial load, parse
    only appended complete lines; a replacement or observed truncation
    rebuilds the map. The daemon warms this single-owner cache before starting
    its consumers. Returned maps are borrowed, not immutable snapshots.
    """
    path = os.path.abspath(os.path.join(data_dir, "launches.jsonl"))
    previous = _index_cache["key"]
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            key = (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            if previous == key:
                return _index_cache["map"]
            append = (previous is not None and previous[:3] == key[:3]
                      and st.st_size > previous[3])
            offset = _index_cache["offset"] if append else 0
            fh.seek(offset)
            delta: dict[str, tuple] = {}
            # Bound this read to the descriptor snapshot. Never consume a
            # partial final record; the next append retries from its start.
            while offset < st.st_size:
                line = fh.readline(st.st_size - offset)
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                mint = r.get("mint")
                if mint:
                    t0 = r.get("t0")
                    if t0 is not None:
                        created_ts, ts_is_real = float(t0), True
                    else:
                        created_ts, ts_is_real = float(r.get("t") or 0.0), False
                    delta[mint] = (r.get("creator"), r.get("funder"),
                                   created_ts, ts_is_real)
            if os.fstat(fh.fileno()).st_size < st.st_size:
                return _index_cache["map"] if append else {}
    except FileNotFoundError:
        return {}
    except OSError:
        return (_index_cache["map"]
                if previous is not None and previous[0] == path else {})
    out = _index_cache["map"] if append else {}
    out.update(delta)
    _index_cache["key"] = key
    _index_cache["map"] = out
    _index_cache["offset"] = offset
    return out


def _unpack_info(info: tuple) -> tuple:
    """Normalize an index entry to (creator, funder, created_ts, ts_is_real).

    load_launch_index() returns 4-wide tuples; callers that build an index
    directly (tests, ad-hoc callers) commonly pass 3-wide (creator, funder,
    created_ts) — treated as a real timestamp for backward compatibility."""
    if len(info) >= 4:
        return info[0], info[1], info[2], info[3]
    creator, funder, created_ts = info
    return creator, funder, created_ts, True


# ---------------------------------------------------------------- screen core

def _family(creator, funder, creator_book) -> str | None:
    """The treasury a launch traces to: its funder if known (from the launch
    row or the creator book), else the creator address itself."""
    if funder:
        return funder
    if creator_book is not None and creator:
        row = creator_book.creators.get(creator) or {}
        if row.get("funder"):
            return row["funder"]
    return creator


def screen_events(events: list[WalletEvent], index: dict, creator_book,
                  *, ring_frac: float = 0.5, min_resolved: int = 3,
                  sniper_max_latency_s: float = 10.0, sniper_min_coins: int = 5,
                  wallet_funder: str | None = None) -> tuple[str, dict]:
    """Return (verdict, detail) for a wallet's cached swap events."""
    per: dict[str, dict] = {}
    for e in events:
        d = per.setdefault(e.mint, {"buy": 0.0, "sell": 0.0, "first_buy": None})
        if (e.side or "").upper() == "BUY":
            d["buy"] += e.sol_amount
            if d["first_buy"] is None:
                d["first_buy"] = e.ts
        else:
            d["sell"] += e.sol_amount

    # ---- profitable mints, folded to creator families
    family_net: dict[str, float] = {}
    win_creators: set = set()
    win_funders: set = set()
    profitable = resolved = 0
    for mint, d in per.items():
        net = d["sell"] - d["buy"]
        if net <= 0 or d["buy"] <= 0:
            continue
        profitable += 1
        info = index.get(mint)
        if not info:
            continue
        creator, funder, _, _ = _unpack_info(info)
        if creator:
            win_creators.add(creator)
        if funder:
            win_funders.add(funder)
        fam = _family(creator, funder, creator_book)
        if fam:
            family_net[fam] = family_net.get(fam, 0.0) + net
            resolved += 1

    detail = {"profitable_mints": profitable, "resolved": resolved}

    # ---- check 1: the wallet's OWN funder is one of its winners' teams
    if wallet_funder and (wallet_funder in win_creators
                          or wallet_funder in win_funders):
        detail["funder"] = wallet_funder
        return "insider-lineage", detail

    # ---- check 2: concentration in one family. Needs enough resolved coins
    # AND enough COVERAGE of the wallet's wins — a wallet whose profit lives
    # on unresolvable (pre-registry) coins is inconclusive, not a ring.
    coverage = resolved / profitable if profitable else 0.0
    detail["coverage"] = round(coverage, 3)
    if resolved >= min_resolved and family_net:
        if coverage < _RING_MIN_COVERAGE:
            # too much of the record is invisible to judge concentration
            top_fam, top = max(family_net.items(), key=lambda kv: kv[1])
            total = sum(family_net.values())
            detail.update(family=top_fam,
                          top_frac=round(top / total, 3) if total > 0 else 0.0)
            return "inconclusive", detail
        total = sum(family_net.values())
        top_fam, top = max(family_net.items(), key=lambda kv: kv[1])
        if total > 0 and top / total > ring_frac:
            detail.update(family=top_fam, top_frac=round(top / total, 3))
            return "insider-ring", detail

    # ---- check 3: sniper speed profile (informative, not copyable)
    # Needs a REAL creation timestamp — a mint whose only clock is the
    # `t` fallback (pre-2026-07-31 rows, no t0) is skipped rather than
    # scored: computing a "latency" against an outcome timestamp is not a
    # wrong number, it's a meaningless one, and a wrong verdict is worse
    # than an abstained one (see load_launch_index docstring).
    lat: list[float] = []
    for mint, d in per.items():
        info = index.get(mint)
        if not info or d["first_buy"] is None:
            continue
        _, _, created, ts_is_real = _unpack_info(info)
        if not created or not ts_is_real:
            continue
        gap = d["first_buy"] - created
        if gap >= 0:
            lat.append(gap)
    if len(lat) >= sniper_min_coins:
        med = statistics.median(lat)
        if med < sniper_max_latency_s:
            detail.update(median_latency_s=round(med, 1), coins=len(lat))
            return "sniper-profile", detail

    return "clean", detail


class Screener:
    """Bundles the launch index, creator book and wallet-event cache so the
    scout can screen a candidate with one call. Cheap: index + book are
    memoized by file identity, events come from the local sqlite cache.

    Constructed None-safe: if screening is disabled or its data is missing,
    every wallet reads "clean" and recruiting behaves exactly as before.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        scfg = getattr(cfg, "scout", None)
        self.enabled = bool(getattr(scfg, "insider_screen_enabled", True))
        self.ring_frac = float(getattr(scfg, "insider_ring_frac", 0.5))
        self.min_resolved = int(getattr(scfg, "insider_min_mints_resolved", 3))
        self.sniper_max_latency_s = float(
            getattr(scfg, "sniper_max_latency_s", 10.0))
        self.sniper_min_coins = int(getattr(scfg, "sniper_min_coins", 5))
        self.data_dir = getattr(cfg, "data_dir", "data")
        self._book = None

    @property
    def creator_book(self):
        if self._book is None:
            from .forensics import CreatorBook
            self._book = CreatorBook(self.data_dir)
        return self._book

    def _events(self, wallet: str) -> list[WalletEvent]:
        from . import walletcache
        cache = walletcache.for_cfg(self.cfg)
        if cache is None:
            return []
        return cache.read_events(wallet, time.time() - _LOOKBACK_S, _READ_CAP,
                                 min_sol=0.0)

    def verdict(self, wallet: str, events: list[WalletEvent] | None = None,
                wallet_funder: str | None = None) -> tuple[str, dict]:
        if not self.enabled:
            return "clean", {}
        if events is None:
            events = self._events(wallet)
        if not events:
            return "clean", {"reason": "no-cached-events"}
        index = load_launch_index(self.data_dir)
        return screen_events(
            events, index, self.creator_book,
            ring_frac=self.ring_frac, min_resolved=self.min_resolved,
            sniper_max_latency_s=self.sniper_max_latency_s,
            sniper_min_coins=self.sniper_min_coins,
            wallet_funder=wallet_funder)


def fresh_verdict(row: dict) -> str | None:
    """A stored, still-valid insider verdict on a graded row, or None.

    A verdict stamped by an older SCREEN_VERSION is treated as stale, so a
    rule change (e.g. the thin-coverage guard) forces a re-screen instead of
    trusting a verdict the old logic produced."""
    ins = (row or {}).get("insider")
    if not isinstance(ins, dict):
        return None
    if int(ins.get("ver", 1)) != SCREEN_VERSION:
        return None
    if time.time() - float(ins.get("at", 0)) > SCREEN_TTL_S:
        return None
    return ins.get("verdict")


def stamp(row: dict, verdict: str, detail: dict) -> None:
    row["insider"] = {"verdict": verdict, "at": time.time(),
                      "ver": SCREEN_VERSION, **detail}
