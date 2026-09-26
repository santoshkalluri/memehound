"""The two Fomo taps — Category 3 part 6 (2026-09-25).

6a  MARKS. A held position's mark is the FRESHEST valid mark among the
    Jupiter 1 Hz quote, the Fomo second-bar (when the coin is on a Fomo
    slot: ``data/fomo-latest.json``, the feed sidecar's bounded snapshot)
    and the Dex/Gecko record price, each with provenance (source +
    receipt time). Fomo may WIN the race only when its receipt is fresher
    AND its value sits inside the sanity band (``fomo_taps.band_pct``,
    default 25 percent) of the last Jupiter quote — a stale Jupiter
    observation still anchors the band — or, with no Jupiter at all, of
    the record price. Outside the band the mark is refused and audited
    ``mark/fomo-rejected``; with no anchor at all a Fomo price is never a
    mark (a Fomo price alone decides nothing).

    The Category 2 pin "Fomo never owns a price" is kept exactly as: Fomo
    never REPLACES a record field. Nothing here writes a Token field or
    the app's price book; the tap feeds the mark SELECTION with
    provenance, and the trader's close row and its ``trade/exit-mark``
    audit row say which source produced the mark that fired an exit.

    SHADOW (``fomo_taps.marks: shadow``, the default): compute the
    freshest mark, write ``mark/shadow`` rows with both values and the
    age difference, and keep firing exits on the fresh Jupiter mark
    exactly as today. LIVE: the exit ladder runs on the freshest mark.

6b  NOMINATIONS. Between the 30 s passes the radar's inbox takes coins
    from the record's live feeds as they arrive — Fomo list rows (the
    collector's local sqlite store, read from its head at boot), GMGN
    KOL feed rows (KolPresence) and ear mentions (X sightings, AG calls)
    — with the 09-01 claims/ack durability (``discovery-claims.json``
    through ``Scanner.nominate_discovery``), so a coin can be examined
    within seconds of a mention instead of at the next pass. The
    examination itself is the ordinary incremental inbox pass: every
    existing gate (safety, age, liquidity) stands.

    SHADOW (``fomo_taps.nominations: shadow``, the default): record
    ``nomination/shadow`` rows with the lead time the live path would
    have had over the scan (seconds until the next full pass); LIVE
    admits them as ``tap:*`` policy nominations.

Counters for the CAT-1 daily line (area ``fomo_taps``) live in one file
the daemon writes, ``data/fomo-taps-stats.json``: per UTC day and per
mode, mark age samples on Fomo-slot coins (fired vs freshest), Fomo
wins and rejections, exits by the source of the firing mark,
nomination rows and lead-time samples per feed, and the count of
decisions taken on a Fomo price alone (which must stay zero). Every
sample list is a bounded reservoir; beside it the book keeps an exact
count and running max, and each flush writes a ``<name>_summary``
{n, p50, p90, max} the daily line quotes.

Clocks (09-26 follow-up): ages and leads are wall-clock seconds against
the receipt stamps of the feeds. The mark cycle's ``now`` must be taken
AFTER the Jupiter fetch it awaits (a receipt newer than ``now`` read as
age 0.0 on every exit), and the nomination deadline must be on the
tap's own clock — the owner loop's monotonic deadline is converted with
``wall_deadline``; one that cannot be on this clock is refused and
counted as ``lead_unknown``, never sampled as a zero-second lead.

Crash isolation: every tap phase swallows-and-counts; a dead file, a
locked sqlite or a forged row is health testimony, never an exception
into the mark cycle or the discovery loop.
"""
from __future__ import annotations

import json
import math
import os
import random
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BAND_PCT = 25.0
DEFAULT_FOMO_MAX_AGE_S = 30.0
# a Dex/Gecko record print older than this is not a mark (the scan
# refreshes every 30-45 s; five minutes is the radar's own stale bar)
RECORD_MAX_AGE_S = 300.0
# a Jupiter observation (fresh or the retained stale one) competes as a
# mark up to this age and anchors the band up to ANCHOR_MAX_AGE_S
JUPITER_MAX_AGE_S = 300.0
ANCHOR_MAX_AGE_S = 600.0
CLOCK_SKEW_S = 5.0

STATS_FILE = "fomo-taps-stats.json"
SNAPSHOT_FILE = "fomo-latest.json"
SNAPSHOT_MAX_BYTES = 4_000_000
DISCOVERY_DB_FILE = "fomo-discovery.sqlite"

SHADOW_ROW_MIN_S = 10.0         # per mint: one mark/shadow|live row
REJECT_ROW_MIN_S = 10.0         # per mint: one mark/fomo-rejected row
NOMINATION_MIN_S = 600.0        # per mint: one nomination (a list row
                                # re-emits every few seconds)
FEED_MAX_AGE_S = 120.0          # a feed row older than this is not "live"
FEED_BATCH = 200
SAMPLE_MAX = 1000               # reservoir per sample list
LEAD_MAX_S = 3600.0             # a scan deadline farther than this from
                                # the tap's now is not on its clock
STATS_FLUSH_S = 30.0
DAYS_KEPT = 3
MODES = ("shadow", "live")

JUPITER = "jupiter"
FOMO = "fomo"


def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def family(source: str) -> str:
    """``jupiter`` | ``fomo`` | ``record`` — the race is between families."""
    source = str(source or "")
    if source == JUPITER or source.startswith("jupiter"):
        return JUPITER
    if source == FOMO or source.startswith("fomo"):
        return FOMO
    return "record"


@dataclass(frozen=True)
class MarkCandidate:
    source: str
    value: float
    observed_at: float          # provider/event time when known
    receipt_at: float           # when WE received it — freshness is this

    def age_s(self, now: float) -> float:
        return max(0.0, now - self.receipt_at)

    @property
    def family(self) -> str:
        return family(self.source)

    def as_dict(self, now: float) -> dict:
        return {"source": self.family, "label": self.source,
                "value": self.value,
                "observed_at": round(self.observed_at, 3),
                "receipt_at": round(self.receipt_at, 3),
                "age_s": round(self.age_s(now), 3)}


@dataclass(frozen=True)
class MarkChoice:
    mark: MarkCandidate | None
    anchor: MarkCandidate | None
    candidates: tuple
    rejected: tuple             # (source, reason, value)
    now: float

    @property
    def age_gain_s(self) -> float:
        """How much fresher the chosen mark is than the anchor (the
        Jupiter quote the old path fires on); 0 when Jupiter itself won."""
        if self.mark is None or self.anchor is None \
                or self.mark.family == JUPITER:
            return 0.0
        return max(0.0, self.mark.receipt_at - self.anchor.receipt_at)


_FAMILY_TIE = {JUPITER: 0, "record": 1, FOMO: 2}


def select_mark(candidates, *, now: float, band_pct: float = DEFAULT_BAND_PCT,
                fomo_max_age_s: float = DEFAULT_FOMO_MAX_AGE_S
                ) -> MarkChoice | None:
    """The freshest valid mark with provenance, Fomo held to the band.

    Freshness is the receipt time. Ties go to Jupiter, then the record.
    A Fomo candidate older than ``fomo_max_age_s`` simply loses the race
    (it is not a rejection: half the live slots are quiet for a minute);
    one outside ``band_pct`` of the anchor is ``outside-band``; one with
    no anchor (no Jupiter, no record) is ``no-anchor`` — Fomo alone never
    marks. Returns None when nothing was offered."""
    now = float(now)
    valid: list[MarkCandidate] = []
    rejected: list[tuple] = []
    for cand in candidates or ():
        if not isinstance(cand, MarkCandidate):
            continue
        value = _finite(cand.value)
        receipt = _finite(cand.receipt_at)
        if value is None or value <= 0 or receipt is None \
                or receipt > now + CLOCK_SKEW_S:
            if cand.family == FOMO:
                rejected.append((cand.source, "invalid", cand.value))
            continue
        age = cand.age_s(now)
        if cand.family == FOMO:
            if age > max(0.0, float(fomo_max_age_s)):
                continue                  # quiet slot: loses, not refused
        elif cand.family == JUPITER:
            if age > JUPITER_MAX_AGE_S:
                continue
        elif age > RECORD_MAX_AGE_S:
            continue
        valid.append(cand)
    if not valid and not rejected:
        return None
    anchor = None
    jupiters = [c for c in valid if c.family == JUPITER
                and c.age_s(now) <= ANCHOR_MAX_AGE_S]
    if jupiters:
        anchor = max(jupiters, key=lambda c: c.receipt_at)
    else:
        records = [c for c in valid if c.family == "record"]
        if records:
            anchor = max(records, key=lambda c: c.receipt_at)
    ordered = sorted(valid, key=lambda c: (-c.receipt_at,
                                           _FAMILY_TIE.get(c.family, 3)))
    chosen = None
    band = max(0.0, float(band_pct))
    for cand in ordered:
        if cand.family != FOMO:
            chosen = cand
            break
        if anchor is None:
            rejected.append((cand.source, "no-anchor", cand.value))
            continue
        diff_pct = abs(cand.value / anchor.value - 1.0) * 100.0
        if diff_pct > band + 1e-9:
            rejected.append((cand.source, "outside-band", cand.value))
            continue
        chosen = cand
        break
    return MarkChoice(mark=chosen, anchor=anchor, candidates=tuple(ordered),
                      rejected=tuple(rejected), now=now)


def _record_candidate(tok, now: float) -> MarkCandidate | None:
    """The record's canonical price WITH provenance: the field book's
    receipt stamp, or the merge authority's market stamp + source. No
    provenance, no mark."""
    if tok is None:
        return None
    price = _finite(getattr(tok, "price_usd", None))
    if price is None or price <= 0:
        return None
    book = getattr(tok, "_field_provenance", None) or {}
    prov = book.get("price_usd") if isinstance(book, dict) else None
    if prov is not None:
        receipt = _finite(getattr(prov, "receipt_ts", None))
        provider = str(getattr(prov, "provider", "") or "")
        if receipt is not None and _finite(getattr(prov, "value", None)) \
                == price:
            observed = _finite(getattr(prov, "provider_ts", None))
            return MarkCandidate(
                source=provider or "record", value=price,
                observed_at=observed if observed is not None else receipt,
                receipt_at=receipt)
    source = str(getattr(tok, "market_src", "") or "")
    stamp = _finite(getattr(tok, "_pair_market_seen_at", None)) \
        or _finite(getattr(tok, "seen_at", None))
    if not source or stamp is None or stamp <= 0:
        return None
    return MarkCandidate(source=source, value=price, observed_at=stamp,
                         receipt_at=stamp)


def _fomo_candidate(tok, slot: Mapping | None) -> MarkCandidate | None:
    """The freshest Fomo price for the coin: the second-bar snapshot
    observation (the slot) or the record's attached ``fomo_price_usd``
    with its receipt — whichever was received later."""
    best = None
    if isinstance(slot, Mapping):
        price = _finite(slot.get("price_usd"))
        receipt = _finite(slot.get("received_at"))
        if price is not None and price > 0 and receipt is not None:
            event = _finite(slot.get("event_at"))
            best = MarkCandidate(
                source="fomo:prices-fast", value=price,
                observed_at=event if event is not None else receipt,
                receipt_at=receipt)
    if tok is not None:
        price = _finite(getattr(tok, "fomo_price_usd", None))
        receipt = _finite(getattr(tok, "fomo_received_at", None))
        if price is not None and price > 0 and receipt is not None \
                and (best is None or receipt > best.receipt_at):
            source_at = _finite(getattr(tok, "fomo_source_at", None))
            label = str(getattr(tok, "fomo_source", "") or "fomo")
            best = MarkCandidate(
                source=label if label.startswith("fomo") else "fomo",
                value=price,
                observed_at=source_at if source_at is not None else receipt,
                receipt_at=receipt)
    return best


def evidence_only_price(tok) -> dict | None:
    """The evidence-only price a coin carries when it has NO record price
    (no Dex/Gecko print, hence no Jupiter check either): today that is
    the attached Fomo price. Such a coin never opens — the trader asks
    this and refuses; it reads no Fomo field itself (the 2F dark pin)."""
    if tok is None:
        return None
    record = _finite(getattr(tok, "price_usd", None))
    if record is not None and record > 0:
        return None
    price = _finite(getattr(tok, "fomo_price_usd", None))
    if price is None or price <= 0:
        return None
    return {"fomo_price_usd": price,
            "fomo_source": getattr(tok, "fomo_source", None),
            "fomo_received_at": _finite(getattr(tok, "fomo_received_at",
                                                None))}


def build_candidates(*, jupiter=None, tok=None, slot=None,
                     now: float) -> list[MarkCandidate]:
    """Provenance-carrying candidates for one held coin."""
    out: list[MarkCandidate] = []
    if jupiter is not None:
        value = _finite(getattr(jupiter, "value", None))
        observed = _finite(getattr(jupiter, "observed_at", None))
        if value is not None and value > 0 and observed is not None:
            out.append(MarkCandidate(
                source=JUPITER, value=value, observed_at=observed,
                receipt_at=observed))
    fomo = _fomo_candidate(tok, slot)
    if fomo is not None:
        out.append(fomo)
    record = _record_candidate(tok, now)
    if record is not None:
        out.append(record)
    return out


def p50(samples) -> float | None:
    values = sorted(v for v in (_finite(s) for s in (samples or ()))
                    if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2.0


def p90(samples) -> float | None:
    """Nearest-rank 90th percentile of the samples."""
    values = sorted(v for v in (_finite(s) for s in (samples or ()))
                    if v is not None)
    if not values:
        return None
    return values[max(0, math.ceil(0.9 * len(values)) - 1)]


def summary(bucket: Mapping, name: str) -> dict | None:
    """{n, p50, p90, max} for one sample name of a day-book bucket: n
    and max are exact (the running count and max), p50/p90 read the
    bounded reservoir. None when nothing was sampled."""
    if not isinstance(bucket, Mapping):
        return None
    n = int(bucket.get(name + "_n", 0) or 0)
    samples = bucket.get(name) or []
    if n <= 0 and not samples:
        return None
    peak = _finite(bucket.get(name + "_max"))
    if peak is None:
        values = [v for v in (_finite(s) for s in samples) if v is not None]
        peak = max(values) if values else None
    return {"n": max(n, len(samples)), "p50": p50(samples),
            "p90": p90(samples), "max": peak}


def wall_deadline(next_full_at, *, mono_now: float, wall_now: float) -> float:
    """The owner loop's monotonic scan deadline on the wall clock."""
    return float(wall_now) + (float(next_full_at) - float(mono_now))


# ------------------------------------------------------------------ stats


def _day_key(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def _marks_bucket() -> dict:
    return {"cycles": 0, "coins": 0, "slot_coins": 0,
            "fired_age": [], "fired_age_n": 0,
            "freshest_age": [], "freshest_age_n": 0,
            "fomo_won": 0, "fomo_rejected": 0, "rejected_reasons": {}}


def _nominations_bucket() -> dict:
    return {"rows": 0, "admitted": 0, "rejected": 0,
            "lead": [], "lead_n": 0, "lead_unknown": 0, "by_feed": {}}


class TapsStats:
    """The taps' own day book: bounded, per UTC day and mode, written
    atomically at most every STATS_FLUSH_S. Read by the CAT-1 area."""

    def __init__(self, data_dir: str | os.PathLike):
        self.path = Path(data_dir) / STATS_FILE
        self.days: dict[str, dict] = {}
        self.modes: dict[str, str | None] = {"marks": None,
                                             "nominations": None}
        self.write_errors = 0
        self.last_error = ""
        self._dirty = False
        self._last_flush = 0.0
        self._rng = random.Random(0x6f6d6f)

    def today(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        key = _day_key(now)
        day = self.days.get(key)
        if day is None:
            day = self.days[key] = {
                "marks": {}, "exits": {}, "nominations": {},
                "fomo_only_opens": 0, "fomo_only_open_refused": 0}
            for old in sorted(self.days)[:-DAYS_KEPT]:
                self.days.pop(old, None)
        return day

    def _sample(self, bucket: dict, name: str, value) -> None:
        value = _finite(value)
        if value is None:
            return
        bucket[name + "_n"] = n = int(bucket.get(name + "_n", 0)) + 1
        samples = bucket.setdefault(name, [])
        value = round(value, 3)
        peak = _finite(bucket.get(name + "_max"))
        bucket[name + "_max"] = value if peak is None else max(peak, value)
        if len(samples) < SAMPLE_MAX:
            samples.append(value)
        else:
            slot = self._rng.randrange(n)
            if slot < SAMPLE_MAX:
                samples[slot] = value
        self._dirty = True

    def _marks(self, mode: str, now=None) -> dict:
        marks = self.today(now)["marks"]
        return marks.setdefault(mode, _marks_bucket())

    def note_cycle(self, mode: str, now=None) -> None:
        self.modes["marks"] = mode
        self._marks(mode, now)["cycles"] += 1
        self._dirty = True

    def note_mark(self, mode: str, *, slot: bool, fired_age=None,
                  freshest_age=None, fomo_won: bool = False,
                  now=None) -> None:
        bucket = self._marks(mode, now)
        bucket["coins"] += 1
        if slot:
            bucket["slot_coins"] += 1
            self._sample(bucket, "fired_age", fired_age)
            self._sample(bucket, "freshest_age", freshest_age)
        if fomo_won:
            bucket["fomo_won"] += 1
        self._dirty = True

    def note_rejected(self, mode: str, reason: str, now=None) -> None:
        bucket = self._marks(mode, now)
        bucket["fomo_rejected"] += 1
        reasons = bucket["rejected_reasons"]
        reasons[reason] = reasons.get(reason, 0) + 1
        self._dirty = True

    def note_exit(self, mode: str, source: str, now=None) -> None:
        exits = self.today(now)["exits"].setdefault(mode, {})
        exits[source] = exits.get(source, 0) + 1
        self._dirty = True

    def note_nomination(self, mode: str, feed: str, *, lead_s=None,
                        admitted=None, now=None) -> None:
        self.modes["nominations"] = mode
        bucket = self.today(now)["nominations"].setdefault(
            mode, _nominations_bucket())
        bucket["rows"] += 1
        if admitted is True:
            bucket["admitted"] += 1
        elif admitted is False:
            bucket["rejected"] += 1
        if _finite(lead_s) is None:
            # no deadline, or one not on this clock: counted, never a 0
            bucket["lead_unknown"] = int(bucket.get("lead_unknown", 0)) + 1
        else:
            self._sample(bucket, "lead", lead_s)
        feeds = bucket["by_feed"]
        feeds[feed] = feeds.get(feed, 0) + 1
        self._dirty = True

    def note_fomo_only_open(self, now=None) -> None:
        self.today(now)["fomo_only_opens"] += 1
        self._dirty = True

    def note_fomo_only_open_refused(self, now=None) -> None:
        self.today(now)["fomo_only_open_refused"] += 1
        self._dirty = True

    @staticmethod
    def _with_summaries(bucket: dict, names: tuple) -> dict:
        out = dict(bucket)
        for name in names:
            s = summary(bucket, name)
            if s is not None:
                out[name + "_summary"] = s
        return out

    def payload(self, now: float) -> dict:
        days = {}
        for key, day in self.days.items():
            out_day = dict(day)
            out_day["marks"] = {
                m: self._with_summaries(b, ("fired_age", "freshest_age"))
                for m, b in (day.get("marks") or {}).items()}
            out_day["nominations"] = {
                m: self._with_summaries(b, ("lead",))
                for m, b in (day.get("nominations") or {}).items()}
            days[key] = out_day
        return {"schema": 1, "written_at": round(now, 3),
                "modes": dict(self.modes), "days": days}

    def flush(self, now: float | None = None, *, force: bool = False) -> bool:
        now = time.time() if now is None else float(now)
        if not force and (not self._dirty
                          or now - self._last_flush < STATS_FLUSH_S):
            return False
        self.today(now)
        tmp = str(self.path) + ".tmp"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.payload(now), fh, separators=(",", ":"),
                          sort_keys=True)
            os.replace(tmp, self.path)
        except OSError as exc:
            self.write_errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            return False
        self._dirty = False
        self._last_flush = now
        return True


# ------------------------------------------------------------- slot prices


class FomoSlotPrices:
    """The feed sidecar's bounded snapshot, parsed at most once per file
    change: mint -> {price_usd, received_at, event_at}. Missing or forged
    files count and return nothing."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._stamp: tuple | None = None
        self._rows: dict[str, dict] = {}
        self.updated_at: float | None = None
        self.reads = 0
        self.errors = 0
        self.missing = 0
        self.last_error = ""

    def read(self, now: float | None = None) -> dict[str, dict]:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            self.missing += 1
            self._stamp, self._rows = None, {}
            return self._rows
        except OSError as exc:
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            return self._rows
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp == self._stamp:
            return self._rows
        try:
            with open(self.path, "rb") as fh:
                raw = fh.read(SNAPSHOT_MAX_BYTES + 1)
            if len(raw) > SNAPSHOT_MAX_BYTES:
                raise ValueError("snapshot too large")
            payload = json.loads(raw)
            if not isinstance(payload, Mapping):
                raise ValueError("snapshot shape")
        except (OSError, ValueError, UnicodeError, RecursionError) as exc:
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            return self._rows
        self.reads += 1
        self._stamp = stamp
        self.updated_at = _finite(payload.get("updated_at"))
        rows: dict[str, dict] = {}
        observations = payload.get("observations")
        if isinstance(observations, Mapping):
            for mint, row in observations.items():
                if not isinstance(mint, str) or not isinstance(row, Mapping):
                    continue
                price = _finite(row.get("price_usd"))
                receipt = _finite(row.get("received_at"))
                if price is None or price <= 0 or receipt is None:
                    continue
                rows[mint] = {"price_usd": price, "received_at": receipt,
                              "event_at": _finite(row.get("event_at"))}
        self._rows = rows
        return rows


# ------------------------------------------------------------------- taps


@dataclass(frozen=True)
class TickMark:
    """What the 1 Hz cycle fires the exit ladder with, and its provenance."""
    mint: str
    price: float
    source: str
    observed_at: float
    receipt_at: float
    age_s: float
    anchor: dict | None

    def as_dict(self) -> dict:
        return {"source": family(self.source), "label": self.source,
                "value": self.price,
                "observed_at": round(self.observed_at, 3),
                "receipt_at": round(self.receipt_at, 3),
                "age_s": round(self.age_s, 3), "anchor": self.anchor}


def _tap_source(feed_label: str) -> str:
    return "tap:" + str(feed_label).replace(":", "-")


class FomoTaps:
    def __init__(self, cfg, *, audit=None, log=None):
        self.cfg = cfg
        self.audit = audit
        self.log = log or (lambda *_a, **_k: None)
        data_dir = Path(getattr(cfg, "data_dir", "data"))
        self.data_dir = data_dir
        self.stats = TapsStats(data_dir)
        self.slots = FomoSlotPrices(data_dir / SNAPSHOT_FILE)
        self._row_at: dict[tuple, float] = {}
        self._reject_pending: dict[str, int] = {}
        self._fired_receipt: dict[str, float] = {}
        # nominations
        self._reader = None
        self._cursor: int | None = None
        self._nominated_at: dict[str, float] = {}
        self._ear_seen: dict[tuple, float] = {}
        self._floor: float | None = None
        self.crashes = 0
        self.nomination_errors = 0
        self.last_error = ""
        self._logged: set = set()

    # ---------------------------------------------------------- config

    def _taps_cfg(self):
        return getattr(self.cfg, "fomo_taps", None)

    def marks_mode(self) -> str:
        mode = getattr(self._taps_cfg(), "marks", "shadow")
        return mode if mode in MODES else "shadow"

    def nominations_mode(self) -> str:
        mode = getattr(self._taps_cfg(), "nominations", "shadow")
        return mode if mode in MODES else "shadow"

    @property
    def band_pct(self) -> float:
        value = _finite(getattr(self._taps_cfg(), "band_pct", None))
        return value if value is not None and value > 0 else DEFAULT_BAND_PCT

    @property
    def fomo_max_age_s(self) -> float:
        value = _finite(getattr(self._taps_cfg(), "fomo_max_age_s", None))
        return (value if value is not None and value > 0
                else DEFAULT_FOMO_MAX_AGE_S)

    def note_crash(self, exc: BaseException) -> None:
        self.crashes += 1
        self.last_error = f"{type(exc).__name__}: {exc}"[:200]
        key = ("crash", type(exc).__name__)
        if key not in self._logged:
            self._logged.add(key)
            self.log(f"fomo taps error (swallowed): {self.last_error}")

    def _write(self, stage: str, action: str, **fields) -> None:
        if self.audit is None:
            return
        try:
            self.audit.write(stage, action, **fields)
        except Exception as exc:      # an audit failure is never a tap failure
            self.note_crash(exc)

    def _row_due(self, key: tuple, now: float, min_s: float) -> bool:
        last = self._row_at.get(key)
        if last is not None and now - last < min_s:
            return False
        self._row_at[key] = now
        return True

    # ------------------------------------------------------------ 6a

    def marks_cycle(self, *, positions, marks, tokens, now: float
                    ) -> dict[str, TickMark]:
        """One 1 Hz pass over the open book. Returns the ticks to fire:
        under SHADOW exactly today's (fresh Jupiter marks, Jupiter
        values); under LIVE the freshest valid mark per coin, fired once
        per new receipt."""
        mode = self.marks_mode()
        self.stats.note_cycle(mode, now)
        mints = list(positions or ())
        alive = set(mints)
        for mint in [m for m in self._fired_receipt if m not in alive]:
            self._fired_receipt.pop(mint, None)
        slots = self.slots.read(now) if mints else {}
        out: dict[str, TickMark] = {}
        for mint in mints:
            jup = (marks or {}).get(mint)
            tok = (tokens or {}).get(mint)
            slot = slots.get(mint)
            jup_fresh = jup is not None and bool(getattr(jup, "fresh", False))
            try:
                choice = select_mark(
                    build_candidates(jupiter=jup, tok=tok, slot=slot, now=now),
                    now=now, band_pct=self.band_pct,
                    fomo_max_age_s=self.fomo_max_age_s)
            except Exception as exc:
                self.note_crash(exc)
                choice = None
            freshest = choice.mark if choice is not None else None
            anchor = choice.anchor if choice is not None else None
            for source, reason, value in (choice.rejected
                                          if choice is not None else ()):
                self._note_rejected(mint, mode, reason, value, anchor, now)
            jupiter_cand = None
            if choice is not None:
                for cand in choice.candidates:
                    if cand.family == JUPITER:
                        jupiter_cand = cand
                        break
            fired: MarkCandidate | None
            if mode == "live":
                fired = freshest
                if fired is not None and fired.family == JUPITER \
                        and not jup_fresh:
                    fired = None          # a stale Jupiter print fired when it
                                          # was fresh; never twice
                if fired is not None and fired.family != JUPITER:
                    last = self._fired_receipt.get(mint)
                    if last is not None and fired.receipt_at <= last:
                        # the same Fomo/record print already ran the
                        # ladder: this second's fresh Jupiter quote runs
                        # it instead — never fewer ladder runs than today
                        fired = jupiter_cand if jup_fresh else None
            else:
                fired = jupiter_cand if jup_fresh else None
            on_slot = slot is not None or (
                tok is not None and _finite(getattr(
                    tok, "fomo_price_usd", None)) not in (None, 0.0))
            self.stats.note_mark(
                mode, slot=on_slot,
                fired_age=fired.age_s(now) if fired is not None else None,
                freshest_age=(freshest.age_s(now)
                              if freshest is not None else None),
                fomo_won=freshest is not None and freshest.family == FOMO,
                now=now)
            if freshest is not None and freshest.family != JUPITER \
                    and jupiter_cand is not None:
                self._note_race(mint, mode, jupiter_cand, freshest, choice,
                                now)
            if fired is None:
                continue
            if fired.family != JUPITER:
                self._fired_receipt[mint] = fired.receipt_at
            out[mint] = TickMark(
                mint=mint, price=fired.value, source=fired.source,
                observed_at=fired.observed_at, receipt_at=fired.receipt_at,
                age_s=fired.age_s(now),
                anchor=({"source": anchor.family, "value": anchor.value}
                        if anchor is not None and anchor is not fired
                        else None))
        self.stats.flush(now)
        return out

    def _note_rejected(self, mint, mode, reason, value, anchor, now) -> None:
        self.stats.note_rejected(mode, reason, now)
        pending = self._reject_pending.get(mint, 0) + 1
        if not self._row_due(("reject", mint), now, REJECT_ROW_MIN_S):
            self._reject_pending[mint] = pending
            return
        self._reject_pending[mint] = 0
        evidence = {"fomo": value, "band_pct": self.band_pct, "mode": mode,
                    "count_since_last_row": pending,
                    "anchor": ({"source": anchor.family, "value": anchor.value}
                               if anchor is not None else None)}
        if anchor is not None and _finite(value) and anchor.value:
            evidence["diff_pct"] = round(
                (float(value) / anchor.value - 1.0) * 100.0, 2)
        self._write("mark", "fomo-rejected", mint=mint, decision="reject",
                    reason=reason, evidence=evidence)

    def _note_race(self, mint, mode, jupiter_cand, freshest, choice, now
                   ) -> None:
        if not self._row_due(("race", mint), now, SHADOW_ROW_MIN_S):
            return
        fired = jupiter_cand if mode == "shadow" else freshest
        evidence = {
            "fired": fired.as_dict(now),
            "freshest": freshest.as_dict(now),
            "jupiter": jupiter_cand.as_dict(now),
            "age_gain_s": round(freshest.receipt_at - jupiter_cand.receipt_at,
                                3),
            "diff_pct": round((freshest.value / jupiter_cand.value - 1.0)
                              * 100.0, 3) if jupiter_cand.value else None,
            "jupiter_fresh": bool(mode == "shadow" and fired is jupiter_cand),
            "band_pct": self.band_pct,
        }
        self._write("mark", mode, mint=mint, decision=mode,
                    reason=freshest.family, evidence=evidence)

    # ------------------------------------------------------------ 6b

    def _fomo_reader(self):
        if self._reader is None:
            from .fomo_discovery import FomoDiscoveryReader
            self._reader = FomoDiscoveryReader(
                self.data_dir / DISCOVERY_DB_FILE, max_limit=FEED_BATCH)
        return self._reader

    def _fomo_arrivals(self, now: float) -> list[tuple]:
        from .fomo_discovery import is_solana_mint
        from .fomo_evidence import source_label
        reader = self._fomo_reader()
        if self._cursor is None:
            # boot at the store's head: history is the scan's business
            self._cursor = int(reader.latest_event_id())
            return []
        rows = reader.snapshots_after(self._cursor, limit=FEED_BATCH)
        out = []
        for row in rows:
            try:
                self._cursor = max(self._cursor, int(row.get("event_id") or 0))
            except (TypeError, ValueError):
                pass
            mint = row.get("mint")
            receipt = _finite(row.get("received_at"))
            if not is_solana_mint(mint) or receipt is None \
                    or now - receipt > FEED_MAX_AGE_S:
                continue
            label = source_label(row.get("source"))
            out.append((str(mint), _tap_source(label), label, receipt,
                        "list"))
        return out

    def _stamped_arrivals(self, kind_key: str, stamps, now: float, *,
                          tap: str, feed: str, kind: str) -> list[tuple]:
        floor = self._floor if self._floor is not None else now
        out = []
        for mint, stamp in stamps:
            stamp = _finite(stamp)
            if stamp is None or not isinstance(mint, str) or not mint:
                continue
            seen = self._ear_seen.get((kind_key, mint), floor)
            if stamp <= seen or now - stamp > FEED_MAX_AGE_S:
                continue
            self._ear_seen[(kind_key, mint)] = stamp
            out.append((mint, tap, feed, stamp, kind))
        return out

    def _ear_arrivals(self, feeds, now: float) -> list[tuple]:
        out: list[tuple] = []
        sightings = getattr(getattr(feeds, "kolbook", None),
                            "_x_sightings", None) or {}
        stamps = []
        for mint, handles in list(sightings.items()):
            try:
                stamps.append((mint, max(float(t) for t in handles.values())))
            except (AttributeError, TypeError, ValueError):
                continue
        out += self._stamped_arrivals("x", stamps, now, tap="tap:x-first",
                                      feed="x-first", kind="social")
        ag = getattr(getattr(getattr(feeds, "trader", None), "ag", None),
                     "mints", None) or {}
        stamps = []
        for mint, rec in list(ag.items()):
            try:
                stamps.append((mint, float(rec[0])))
            except (IndexError, TypeError, ValueError):
                continue
        out += self._stamped_arrivals("ag", stamps, now, tap="tap:ag-alert",
                                      feed="ag-alert", kind="social")
        book = getattr(getattr(feeds, "kol_presence", None),
                       "_by_mint", None) or {}
        stamps = []
        for mint, entry in list(book.items()):
            if isinstance(entry, dict):
                stamps.append((mint, entry.get("_t")))
        out += self._stamped_arrivals("gmgn", stamps, now, tap="tap:gmgn-kol",
                                      feed="gmgn-kol", kind="social")
        return out

    def nomination_tick(self, scanner, *, feeds, now: float,
                        next_full_at: float | None) -> int:
        """One pass over the live feeds. SHADOW writes the rows; LIVE
        nominates into the scanner's durable inbox. Returns the number
        of arrivals considered."""
        mode = self.nominations_mode()
        arrivals: list[tuple] = []
        for phase in (lambda: self._fomo_arrivals(now),
                      lambda: self._ear_arrivals(feeds, now)):
            try:
                arrivals += phase()
            except Exception as exc:        # a dead feed is testimony
                self.nomination_errors += 1
                self.note_crash(exc)
        if self._floor is None:
            self._floor = now
        # the lead is seconds before the scan would have looked, on the
        # tap's clock: a deadline more than LEAD_MAX_S away is not on it
        # (the owner loop's monotonic clock, before wall_deadline) and
        # is refused — counted as lead_unknown, never sampled as 0.0
        deadline = _finite(next_full_at)
        lead = (max(0.0, deadline - now)
                if deadline is not None and abs(deadline - now) <= LEAD_MAX_S
                else None)
        tracked = getattr(scanner, "tokens", None) or {}
        fresh: list[tuple] = []
        seen_this_tick: set[str] = set()
        for arrival in arrivals:
            mint = arrival[0]
            if mint in seen_this_tick:
                continue
            last = self._nominated_at.get(mint)
            if last is not None and now - last < NOMINATION_MIN_S:
                continue
            seen_this_tick.add(mint)
            self._nominated_at[mint] = now
            fresh.append(arrival)
        if len(self._nominated_at) > 5000:
            for mint in sorted(self._nominated_at,
                               key=self._nominated_at.get)[:1000]:
                self._nominated_at.pop(mint, None)
        if not fresh:
            self.stats.flush(now)
            return len(arrivals)
        if mode == "live":
            self._nominate_live(scanner, fresh, tracked, lead, now)
        else:
            for mint, tap, feed, feed_at, _kind in fresh:
                self.stats.note_nomination("shadow", feed, lead_s=lead,
                                           now=now)
                self._write("nomination", "shadow", mint=mint,
                            decision="shadow", reason=tap,
                            evidence={"feed": feed, "lead_s": lead,
                                      "feed_age_s": round(now - feed_at, 3),
                                      "tracked": mint in tracked})
        self.stats.flush(now)
        return len(arrivals)

    def _nominate_live(self, scanner, fresh, tracked, lead, now) -> None:
        from .discovery_work import DiscoveryNomination, NominationResult
        nominations = [
            DiscoveryNomination(
                mint=mint, source=tap, source_at=float(feed_at),
                received_at=now, kind=kind,
                metadata={"feed": feed,
                          "lead_s": round(lead, 1) if lead is not None
                          else None})
            for mint, tap, feed, feed_at, kind in fresh]
        nominate = getattr(scanner, "nominate_discovery", None)
        try:
            results = (tuple(nominate(nominations)) if nominate is not None
                       else (NominationResult.REJECTED,) * len(nominations))
        except Exception as exc:
            self.nomination_errors += 1
            self.note_crash(exc)
            results = (NominationResult.REJECTED,) * len(nominations)
        for (mint, tap, feed, feed_at, _kind), result in zip(fresh, results):
            admitted = result is not NominationResult.REJECTED
            self.stats.note_nomination("live", feed, lead_s=lead,
                                       admitted=admitted, now=now)
            self._write("nomination", "live", mint=mint,
                        decision="admit" if admitted else "reject",
                        reason=tap,
                        evidence={"feed": feed, "lead_s": lead,
                                  "feed_age_s": round(now - feed_at, 3),
                                  "tracked": mint in tracked,
                                  "result": getattr(result, "value",
                                                    str(result))})

    # ---------------------------------------------------------- health

    def health(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        return {"marks": self.marks_mode(),
                "nominations": self.nominations_mode(),
                "band_pct": self.band_pct,
                "snapshot": {"reads": self.slots.reads,
                             "errors": self.slots.errors,
                             "missing": self.slots.missing,
                             "updated_age_s": (
                                 round(now - self.slots.updated_at, 1)
                                 if self.slots.updated_at else None)},
                "store_cursor": self._cursor,
                "crashes": self.crashes,
                "nomination_errors": self.nomination_errors,
                "stats_write_errors": self.stats.write_errors,
                "last_error": self.last_error or None}
