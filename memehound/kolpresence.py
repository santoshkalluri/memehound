"""KOL and insider presence per coin — evidence only (Category 3 part 2b,
owner ruling 2026-09-24: the KOL list is EYES, never hands).

For every coin the record carries which KOL-tagged wallets are in, when
they bought, and whether they are still in. Two feeds:

  * the GMGN `track kol --side buy` rows the scout already polls every
    15 minutes (sources.gmgn_track_trades). Each row is one KOL buy:
    maker, mint, USD, time. GMGN's rows carry no handle today; if one
    appears under a name-like key it is kept, else `name` is None.
  * the tracker's own wallet events for wallets we know are KOL-tagged
    (seen in that feed, or graded via "gmgn-kol"). A tracked KOL's buys
    and sells set `still_in` from net flow; a KOL we only see through
    the feed keeps `still_in: None` (unknown — the feed shows buys only).

Insider tag: GMGN's wallet-level insider label reaches no file today
(research/wallet-sources-2026-09-24.md). If a feed row ever carries a
tag list naming "insider" or "rat_trader" it is captured per coin; until
a source carries the tag the record says "not available".

Nothing here sizes or fires a trade: the book is read by the evidence
producer (evidence_context), the coin card and the decision trace only.
tests/test_kol_presence.py pins that a coin whose only signal is a KOL
presence gets no entry and that `kol_in` names match the feed rows.
"""
from __future__ import annotations

import time
import weakref

NAME_KEYS = ("name", "maker_name", "nickname", "twitter_username",
             "twitter_name", "kol_name", "display_name", "tag_name")
TAG_KEYS = ("tags", "maker_token_tags", "wallet_tag_v2", "maker_tags",
            "wallet_tags")
INSIDER_TAGS = ("insider", "rat_trader")
QUOTE_MINTS = frozenset((
    "So11111111111111111111111111111111111111112",
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCdEqoLuvY6",
))
NOT_AVAILABLE = "not available"


def _first(row: dict, keys) -> str | None:
    for k in keys:
        v = row.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _tags(row: dict) -> list[str]:
    out: list[str] = []
    for k in TAG_KEYS:
        v = row.get(k)
        if isinstance(v, str) and v:
            out.append(v)
        elif isinstance(v, (list, tuple, set)):
            out += [str(t) for t in v if t]
    return out


def _ts(row: dict) -> float | None:
    for k in ("timestamp", "time", "ts", "created_at", "bought_at"):
        v = row.get(k)
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f <= 0:
            continue
        return f / 1000.0 if f > 1e12 else f
    return None


class KolPresence:
    def __init__(self, *, max_mints: int = 2000, per_mint: int = 20,
                 max_kols: int = 5000, is_kol=None):
        self.max_mints = max_mints
        self.per_mint = per_mint
        self.max_kols = max_kols
        self.is_kol_lookup = is_kol
        self._by_mint: dict[str, dict[str, dict]] = {}
        self._kol: dict[str, str | None] = {}       # wallet -> name
        self._insider: dict[str, dict[str, list[str]]] = {}
        self.tags_seen = False
        self.feed_rows = 0
        self.events = 0

    # ------------------------------------------------------------- feeds

    def is_kol(self, wallet: str) -> bool:
        if wallet in self._kol:
            return True
        if self.is_kol_lookup is not None:
            try:
                return bool(self.is_kol_lookup(wallet))
            except Exception:
                return False
        return False

    def note_feed(self, rows, now: float | None = None) -> int:
        """GMGN track rows (the whole cached list; only the KOL rows
        count). Returns the number of KOL buys folded in."""
        now = time.time() if now is None else float(now)
        n = 0
        for row in rows or ():
            if not isinstance(row, dict) or row.get("_source") != "gmgn-kol":
                continue
            maker = (row.get("maker") or row.get("wallet")
                     or row.get("wallet_address") or row.get("trader")
                     or row.get("trader_address") or row.get("owner") or "")
            mint = row.get("base_address") or row.get("token_address") or ""
            if not maker or not mint or mint in QUOTE_MINTS:
                continue
            name = _first(row, NAME_KEYS)
            if maker not in self._kol or (name and not self._kol[maker]):
                self._kol[maker] = name
                if len(self._kol) > self.max_kols:
                    for old in list(self._kol)[:len(self._kol) - self.max_kols]:
                        self._kol.pop(old, None)
            tags = _tags(row)
            if tags:
                self.tags_seen = True
                if any(t.lower() in INSIDER_TAGS for t in tags):
                    self._insider.setdefault(mint, {})[maker] = tags
            ts = _ts(row) or now
            book = self._touch(mint, now)
            entry = book.get(maker)
            if entry is None:
                if len(book) >= self.per_mint + 1:     # +1 for "_t"
                    continue
                entry = book[maker] = {"wallet": maker, "name": name,
                                       "bought_at": ts, "still_in": None,
                                       "bought": 0.0, "net": 0.0,
                                       "seen_by": "feed"}
            else:
                entry["bought_at"] = min(entry["bought_at"], ts)
                if name and not entry.get("name"):
                    entry["name"] = name
            n += 1
        self.feed_rows += n
        return n

    def note_event(self, ev, now: float | None = None) -> bool:
        """A tracked wallet's buy or sell: only KOL wallets count. Net
        flow decides `still_in`."""
        wallet = getattr(ev, "wallet", None)
        mint = getattr(ev, "mint", None)
        if not wallet or not mint or not self.is_kol(wallet):
            return False
        now = time.time() if now is None else float(now)
        ts = float(getattr(ev, "ts", None) or now)
        amt = float(getattr(ev, "token_amount", None) or 0.0)
        book = self._touch(mint, now)
        entry = book.get(wallet)
        if entry is None:
            if len(book) >= self.per_mint + 1:
                return False
            entry = book[wallet] = {"wallet": wallet,
                                    "name": self._kol.get(wallet),
                                    "bought_at": ts, "still_in": None,
                                    "bought": 0.0, "net": 0.0,
                                    "seen_by": "tracker"}
        entry["seen_by"] = "tracker"
        if (getattr(ev, "side", "") or "").upper() == "BUY":
            entry["bought"] += amt or 1e-9
            entry["net"] += amt or 1e-9
            entry["bought_at"] = min(entry["bought_at"], ts)
        else:
            entry["net"] -= amt
        entry["still_in"] = entry["net"] > 0
        self.events += 1
        return True

    def _touch(self, mint: str, now: float) -> dict:
        book = self._by_mint.setdefault(mint, {})
        book["_t"] = now
        if len(self._by_mint) > self.max_mints:
            stale = sorted(self._by_mint,
                           key=lambda m: self._by_mint[m].get("_t", 0))
            for m in stale[:len(self._by_mint) - self.max_mints]:
                self._by_mint.pop(m, None)
                self._insider.pop(m, None)
        return book

    # ------------------------------------------------------------ reads

    def for_mint(self, mint: str) -> list[dict]:
        """[{wallet, name, bought_at, still_in}] oldest buy first."""
        book = self._by_mint.get(mint) or {}
        rows = [{"wallet": e["wallet"], "name": e.get("name"),
                 "bought_at": e["bought_at"], "still_in": e["still_in"]}
                for w, e in book.items() if w != "_t"]
        rows.sort(key=lambda r: r["bought_at"])
        return rows

    def insiders_for(self, mint: str):
        """Wallets a source tagged insider on this coin, or the honest
        placeholder while no source carries the tag."""
        if not self.tags_seen:
            return NOT_AVAILABLE
        return sorted((self._insider.get(mint) or {}).keys())

    def stats(self) -> dict:
        return {"mints": len(self._by_mint), "kols": len(self._kol),
                "feed_rows": self.feed_rows, "events": self.events,
                "insider_tag_seen": self.tags_seen}


# ------------------------------------------------- the feed hook (sources)

_BOOKS: "weakref.WeakSet[KolPresence]" = weakref.WeakSet()
_installed = False


def _dispatch(rows) -> None:
    for book in list(_BOOKS):
        try:
            book.note_feed(rows)
        except Exception:
            pass


def install_feed_hook(book: KolPresence) -> None:
    """Register `book` with sources.gmgn_track_trades: every FRESH fetch
    of the track feed (never a cache hit, never an extra call) is folded
    into the book. One dispatcher, however many books."""
    global _installed
    _BOOKS.add(book)
    if not _installed:
        from . import sources
        sources.KOL_FEED_HOOKS.append(_dispatch)
        _installed = True
