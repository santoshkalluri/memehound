"""Creator-verdict cache: the rug gate's memory when GMGN goes dark.

The gate's best discriminator — creator rug_ratio, safety.py's `> 0.3` red
verdict — arrives only on a live GMGN fetch. A block, timeout or parse
failure leaves `gmgn_rug_ratio = None`, and unknown-is-not-guilty (correct!)
means every serial rugger looks clean for exactly as long as GMGN is down.

This module remembers every rug_ratio we ever fetched, so a GMGN outage
degrades to "the bot still refuses every creator it already knows is dirty"
instead of "the bot forgets every thief it ever met".

Two layers, both bounded and restart-proof (data/gmgn-rug-cache.json):

  mints:    mint    -> [ratio, fetched_at]   written on every live fetch
  creators: creator -> [ratio, fetched_at]   worst ratio seen across the
                                             creator's cached mints

The creator layer is what makes it insurance rather than a per-coin echo: a
NEW mint by a known-dirty creator is refused from cache even though the mint
itself was never fetched. mint -> creator comes from the launch index
(insider.load_launch_index); that file re-parses on change and is hundreds of
MB, so this module refreshes its creator view at most once per
_INDEX_REFRESH_S and NEVER on the hot note() path.

Honesty rules (why lookup is `lookup_bad` and not `lookup`):
  * Only refusal-grade ratios (> BAD_MIN, mirroring safety.py:324's 0.3 bar)
    are ever served. Serving a cached GOOD ratio would quietly upgrade
    unknown coins' safety scores — unknown must keep today's exact meaning.
  * Beyond TTL the answer is None: stale returns to UNKNOWN, the cache never
    fabricates freshness.
  * Every served verdict carries its age so the evidence sheet can stamp
    `rug_src: cache / age_h` — a cache refusal is always diagnosable.

Everything here swallows its own exceptions: cache trouble degrades to
UNKNOWN (today's behavior), never to a crash and never to a blocked call.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time

_log = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = (os.environ.get("MEMEHOUND_GMGN_CACHE_PATH")
              or os.path.join(_ROOT, "data", "gmgn-rug-cache.json"))
DATA_DIR = os.path.join(_ROOT, "data")

ENABLED = False                 # config gmgn.rug_cache_enabled; legacy off
# cold attack F4.2 (2026-09-21, round 5): a passive App (a viewer beside
# the daemon) flips this — note() still remembers in RAM for its own
# verdicts, but the snapshot is never flushed over the daemon's file
# (a viewer's stale copy erased what the daemon had learned since)
READ_ONLY = False
TTL_H = 168.0                   # config gmgn.rug_cache_ttl_h
BAD_MIN = 0.3                   # mirrors safety.py's rug_ratio red bar
MAX_ENTRIES = 50_000            # per layer; oldest fetched_at evicted first

# ---- AG drain layer (independent second source, read-only here) ----------
# The agbook sidecar harvests "Drained: X of Y" creator drain history from
# the paid AG feed into AG_STATE_PATH (ag_harvest is the only writer; this
# module only ever reads it — two processes, one writer, no clobber).
# AG's drain count and GMGN's rug_ratio are different vendors' measurements
# of the same idea (share of the creator's launches that died on them), so
# they are stored separately and refuse on SEPARATE bars: the AG layer
# serves only when the gmgn layers have nothing, and only above its own
# conservative bar. 0 = layer off (legacy).
AG_STATE_PATH = (os.environ.get("MEMEHOUND_AG_DRAIN_PATH")
                 or os.path.join(_ROOT, "data", "ag-drain-cache.json"))
AG_BAD_FRAC = 0.0               # config gmgn.ag_drain_bad_frac; 0 = off
AG_MIN_N = 5                    # config gmgn.ag_drain_min_n
_AG_REFRESH_S = 60.0

_FLUSH_MIN_INTERVAL_S = 60.0
_INDEX_REFRESH_S = 600.0

_state: dict | None = None      # {"mints": {...}, "creators": {...}}
_last_flush = 0.0
_dirty = False
_mint_creator: dict[str, str] = {}
_index_at = 0.0
_index_loader = None            # tests inject; default insider.load_launch_index
_ag_state: dict | None = None   # {"creators": {...}, "mints": {...}}
_ag_checked = 0.0
_ag_mtime = 0.0
# record AG (2026-09-26, AF P11): one bad row used to empty the whole
# load, and the next flush rewrote the file with only the new row — the
# retained verdicts erased by one corrupt stamp. Rows now parse one at a
# time (a bad one is skipped and counted); a file that cannot be read at
# all (torn JSON, wrong shape, I/O error) marks the load failed: this
# process serves RAM only and never flushes over that file, logged once,
# until a later load is clean (a restart, or the path changing).
_load_failed = False
_load_skipped = 0
_load_fail_logged = False


def load_failed() -> bool:
    return _load_failed


def load_skipped_rows() -> int:
    return _load_skipped


def configure(enabled, ttl_h, data_dir=None, read_only=None) -> None:
    """``data_dir`` (F4.2, round 5): the cache files follow cfg.data_dir
    like the Jupiter meter does (they were _ROOT-absolute, so even a
    sandboxed run hit the real data/); the env overrides still win. A
    path change drops the RAM snapshot so the right file is read.
    ``read_only``: see READ_ONLY."""
    global ENABLED, TTL_H, READ_ONLY, STATE_PATH, AG_STATE_PATH, DATA_DIR
    global _state, _ag_state
    try:
        ENABLED = bool(enabled)
        TTL_H = max(1.0, float(ttl_h or TTL_H))
    except (TypeError, ValueError):
        ENABLED = False
    if data_dir:
        DATA_DIR = str(data_dir)
        path = (os.environ.get("MEMEHOUND_GMGN_CACHE_PATH")
                or os.path.join(DATA_DIR, "gmgn-rug-cache.json"))
        if path != STATE_PATH:
            STATE_PATH = path
            _state = None
        ag_path = (os.environ.get("MEMEHOUND_AG_DRAIN_PATH")
                   or os.path.join(DATA_DIR, "ag-drain-cache.json"))
        if ag_path != AG_STATE_PATH:
            AG_STATE_PATH = ag_path
            _ag_state = None
    if read_only is not None:
        READ_ONLY = bool(read_only)


def configure_ag(bad_frac, min_n) -> None:
    global AG_BAD_FRAC, AG_MIN_N
    try:
        AG_BAD_FRAC = max(0.0, float(bad_frac or 0.0))
        AG_MIN_N = max(1, int(min_n or AG_MIN_N))
    except (TypeError, ValueError):
        AG_BAD_FRAC = 0.0


def set_index_loader(fn) -> None:
    """Test seam: replace the launch-index source (mint -> creator)."""
    global _index_loader, _index_at
    _index_loader = fn
    _index_at = 0.0


def _row(value):
    """``[ratio, fetched_at]`` as two finite floats, else None."""
    if not isinstance(value, list) or len(value) != 2:
        return None
    try:
        ratio, at = float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None
    if isinstance(value[0], bool) or isinstance(value[1], bool) \
            or not (math.isfinite(ratio) and math.isfinite(at)):
        return None
    return [ratio, at]


def _load() -> dict:
    global _load_failed, _load_skipped, _load_fail_logged
    st = {"mints": {}, "creators": {}}
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            prev = json.load(fh)
        if not isinstance(prev, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        _load_failed, _load_skipped = False, 0
        return st
    except Exception as exc:
        _load_failed = True
        if not _load_fail_logged:
            _load_fail_logged = True
            _log.warning(
                "gmgn rug cache: %s could not be read (%s); serving RAM "
                "only and leaving the file untouched until a clean load",
                STATE_PATH, type(exc).__name__)
        return st
    skipped = 0
    for layer in ("mints", "creators"):
        got = prev.get(layer)
        if not isinstance(got, dict):
            continue
        keep = st[layer]
        for k, v in got.items():
            row = _row(v) if isinstance(k, str) else None
            if row is None:
                skipped += 1
                continue
            keep[k] = row
    _load_failed, _load_skipped = False, skipped
    return st


def _evict(layer: dict) -> None:
    if len(layer) <= MAX_ENTRIES:
        return
    oldest = sorted(layer.items(), key=lambda kv: kv[1][1])
    for k, _ in oldest[:len(layer) - MAX_ENTRIES]:
        del layer[k]


def _viewer() -> bool:
    """This process must not write the daemon's file: its own flag, or —
    the belt — the wallet cache's, which only a passive App ever flips
    (a caller that set the round-4 flags by hand without an App is a
    viewer too, and must not be a half one)."""
    if READ_ONLY:
        return True
    try:
        from . import walletcache
        return bool(walletcache.READ_ONLY)
    except Exception:
        return False


def _maybe_flush(force: bool = False) -> None:
    global _last_flush, _dirty
    if _state is None or not _dirty or _viewer() or _load_failed:
        return
    now = time.monotonic()
    if not force and (now - _last_flush) < _FLUSH_MIN_INTERVAL_S:
        return
    _last_flush = now
    _dirty = False
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(_state, fh)
    os.replace(tmp, STATE_PATH)


def _st() -> dict:
    global _state
    if _state is None:
        _state = _load()
    return _state


def _refresh_creators(now: float) -> None:
    """Re-pull mint -> creator and fold cached mints into the creator layer.

    Rate-limited: the launch index re-parses a large append-only file when it
    changed, so at most one refresh per _INDEX_REFRESH_S — and only ever from
    the lookup (degraded) path, never from note().
    """
    global _mint_creator, _index_at
    if now - _index_at < _INDEX_REFRESH_S:
        return
    _index_at = now
    loader = _index_loader
    if loader is None:
        from . import insider
        loader = lambda: insider.load_launch_index(DATA_DIR)  # noqa: E731
    idx = loader() or {}
    fresh: dict[str, str] = {}
    for mint, info in idx.items():
        creator = info[0] if isinstance(info, (tuple, list)) and info else None
        if creator:
            fresh[mint] = creator
    _mint_creator = fresh
    st = _st()
    creators = st["creators"]
    for mint, (ratio, at) in st["mints"].items():
        creator = fresh.get(mint)
        if not creator:
            continue
        cur = creators.get(creator)
        # worst ratio wins; a creator is as dirty as their dirtiest launch
        if cur is None or ratio > cur[0] or (ratio == cur[0] and at > cur[1]):
            creators[creator] = [ratio, at]
    _evict(creators)


def note(mint: str, ratio, now: float | None = None) -> None:
    """Record a LIVE-fetched rug_ratio for a mint. Never raises, never
    blocks; skips creator resolution entirely (hot path)."""
    global _dirty
    if not ENABLED:
        return
    try:
        if not mint or ratio is None:
            return
        r = float(ratio)
        ts = float(now if now is not None else time.time())
        st = _st()
        st["mints"][mint] = [r, ts]
        creator = _mint_creator.get(mint)
        if creator:
            cur = st["creators"].get(creator)
            if cur is None or r > cur[0] or (r == cur[0] and ts > cur[1]):
                st["creators"][creator] = [r, ts]
        _evict(st["mints"])
        _dirty = True
        _maybe_flush()
    except Exception:
        pass


def lookup_bad(mint: str, now: float | None = None):
    """(ratio, age_h) for a refusal-grade cached verdict, else None.

    Serves ONLY ratios > BAD_MIN and younger than TTL_H. Mint layer first,
    then the creator layer (a new mint by a known-dirty creator). Any
    trouble -> None: degraded stays UNKNOWN, exactly today's semantics.
    """
    if not ENABLED:
        return None
    try:
        ts_now = float(now if now is not None else time.time())
        st = _st()
        hit = st["mints"].get(mint)
        if hit is None:
            _refresh_creators(time.monotonic())
            creator = _mint_creator.get(mint)
            hit = st["creators"].get(creator) if creator else None
        if hit is None:
            return None
        ratio, at = float(hit[0]), float(hit[1])
        age_h = (ts_now - at) / 3600.0
        if ratio <= BAD_MIN or age_h > TTL_H or age_h < 0:
            return None
        return ratio, age_h
    except Exception:
        return None


def _ag_refresh(now_mono: float) -> dict:
    """Mtime-cached read of the sidecar-written drain file. Never raises."""
    global _ag_state, _ag_checked, _ag_mtime
    if _ag_state is not None and now_mono - _ag_checked < _AG_REFRESH_S:
        return _ag_state
    _ag_checked = now_mono
    try:
        mtime = os.stat(AG_STATE_PATH).st_mtime
        if _ag_state is not None and mtime == _ag_mtime:
            return _ag_state
        with open(AG_STATE_PATH, encoding="utf-8") as fh:
            got = json.load(fh)
        _ag_mtime = mtime
        _ag_state = {"creators": got.get("creators") or {},
                     "mints": got.get("mints") or {}}
    except Exception:
        if _ag_state is None:
            _ag_state = {"creators": {}, "mints": {}}
    return _ag_state


def lookup_bad_ag(mint: str, now: float | None = None):
    """(drain_frac, n_launches, age_h) refusal-grade AG verdict, else None.

    Gap-fill only by construction: safety consults this AFTER lookup_bad
    missed, so a gmgn verdict (live or cached) always outranks it. Serves
    only frac >= AG_BAD_FRAC with n >= AG_MIN_N inside TTL_H; AG_BAD_FRAC 0
    keeps the whole layer dark (legacy). Same honesty rules as lookup_bad:
    stale or thin returns None — UNKNOWN, never a guess.
    """
    if not ENABLED or AG_BAD_FRAC <= 0.0:
        return None
    try:
        ts_now = float(now if now is not None else time.time())
        ag = _ag_refresh(time.monotonic())
        hit = ag["mints"].get(mint)
        if hit is None:
            _refresh_creators(time.monotonic())
            creator = _mint_creator.get(mint)
            hit = ag["creators"].get(creator) if creator else None
        if hit is None:
            return None
        drained, total, at = int(hit[0]), int(hit[1]), float(hit[2])
        if total < AG_MIN_N:
            return None
        frac = drained / total
        age_h = (ts_now - at) / 3600.0
        if frac < AG_BAD_FRAC or age_h > TTL_H or age_h < 0:
            return None
        return frac, total, age_h
    except Exception:
        return None


def flush() -> None:
    """Best-effort immediate persist (shutdown / tests). Never raises."""
    try:
        _maybe_flush(force=True)
    except Exception:
        pass
