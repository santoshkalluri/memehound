"""External data sources: DexScreener, GeckoTerminal, RugCheck, Jupiter, Pump.fun.

Every function degrades to None/empty on failure — the app never dies because
one feed is down. Pump.fun in particular hides behind Cloudflare and is treated
as a bonus source.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import os
import re
import shutil
import time
from contextlib import suppress
from datetime import datetime

from . import gmgn_budget, gmgn_cache, gmgn_meter, jupiter_meter
from .discovery_contract import (
    SourceLedger,
    SourceOutcome,
    SourceResult,
    payload_outcome,
)
from .http import HTTP
from .jupiter_priority import (
    DEVELOPER,
    FREE_CANDIDATES,
    FREE_DUST_A,
    FREE_DUST_B,
    JupiterPriorityScheduler,
    PriceMark,
)
from .models import QUOTE_MINTS, SOL_MINT

DEX = "https://api.dexscreener.com"
GECKO = "https://api.geckoterminal.com/api/v2"
RUG = "https://api.rugcheck.xyz/v1"
JUP = "https://lite-api.jup.ag"        # keyless lite tier: 0.5 rps
JUP_KEYED = "https://api.jup.ag"       # free portal key: 1 rps / 60 rpm
                                       # (https://developers.jup.ag/docs/portal/rate-limits)
JUPITER_KEY = ""    # portal key slot 1 — set from config at app startup
JUPITER_KEY_2 = ""  # portal key slot 2 — two free keys round-robin so the
                    # pair carries ~2 rps (1 rps each; the alchemy-fleet
                    # shard pattern). Empty slots = keyless lite tier.

_jup_key_n = 0      # round-robin cursor across the configured key slots
_JUPITER_SCHEDULER = JupiterPriorityScheduler()


def configure_jupiter(keys: dict[str, str] | None = None,
                      developer_rps: float = 9.0,
                      free_rps: float = 1.0,
                      max_in_flight: int = 16) -> None:
    """Install organization-isolated Jupiter lanes without exposing keys."""
    global _JUPITER_SCHEDULER
    _JUPITER_SCHEDULER = JupiterPriorityScheduler(
        keys, developer_rps=developer_rps, free_rps=free_rps,
        max_in_flight=max_in_flight)


def jupiter_status() -> dict:
    return _JUPITER_SCHEDULER.snapshot()


def jupiter_lane_configured(name: str) -> bool:
    try:
        return _JUPITER_SCHEDULER.has_key(name)
    except KeyError:
        return False


def _jup_keys() -> list[str]:
    return [k for k in (JUPITER_KEY, JUPITER_KEY_2) if k]


def _jup(path: str) -> str:
    """Jupiter URL on the keyed host when a portal key is set; the keyless
    lite host stays the fallback (identical paths on both hosts)."""
    return (JUP_KEYED if _jup_keys() else JUP) + path


def _jup_kw() -> dict:
    """Documented auth header for portal keys: x-api-key. With two keys the
    calls shard round-robin — each key stays under its own 1 rps portal
    ceiling while the host pacer (http.py) is raised to carry the pair."""
    global _jup_key_n
    ks = _jup_keys()
    if not ks:
        return {}
    key = ks[_jup_key_n % len(ks)]
    _jup_key_n += 1
    return {"headers": {"x-api-key": key}}


async def _jup_get(path: str, *, lane: str = DEVELOPER,
                   priority: str = "background", purpose: str = "other",
                   outcome: dict | None = None):
    """One authenticated, independently paced request.

    The legacy two-key path remains available only when every explicit role
    is empty. Once any role is configured, missing roles fail closed and
    money-path work cannot rotate onto another organization by accident.

    `outcome`, when passed, is a side-channel the caller reads to learn WHY the
    request returned nothing (ok / no_route / server_error / rate_limited /
    ...). The return value stays `dict | None` — no call site changes shape.
    """
    scheduler = _JUPITER_SCHEDULER
    if scheduler.configured():
        if not scheduler.has_key(lane):
            raise RuntimeError(
                f"Jupiter organization lane is not configured: {lane}")
        chosen = lane

        async def schedule_attempt(operation):
            return await scheduler.request(
                chosen, priority, operation, purpose=purpose)

        return await HTTP.get_json(
            JUP_KEYED + path, pace=False,
            schedule_attempt=schedule_attempt,
            on_rate_limit=lambda: scheduler.note_rate_limits(chosen),
            outcome=outcome, **scheduler.auth(chosen))
    return await HTTP.get_json(_jup(path), outcome=outcome, **_jup_kw())


async def jup_swap(payload: dict) -> dict | None:
    """Build a live swap on the authenticated Developer organization."""
    scheduler = _JUPITER_SCHEDULER
    if scheduler.configured():
        async def schedule_attempt(operation):
            return await scheduler.request(
                DEVELOPER, "actual_trade", operation, purpose="swap")

        res = await HTTP.post_json(
            JUP_KEYED + "/swap/v1/swap", payload,
            pace=False, schedule_attempt=schedule_attempt,
            on_rate_limit=lambda: scheduler.note_rate_limits(DEVELOPER),
            **scheduler.auth(DEVELOPER))
    else:
        res = await HTTP.post_json(_jup("/swap/v1/swap"), payload,
                                   **_jup_kw())
    jupiter_meter.record("swap", swap_outcome(res))
    return res


def swap_outcome(res) -> str:
    """Meter label for one /swap/v1/swap response.

    Jupiter answers a build it could not make with HTTP 200 and the reason
    inside the body, so `res is not None` is not evidence of success. For
    six hours on 2026-08-11 that read every one of 30 failed fee
    simulations as "ok", and the meter — whose vocabulary was ("ok",
    "failed") — could not have shown otherwise. Returning a distinct
    "error" is what makes this class of failure visible; the body itself is
    still handed back to the caller unchanged.
    """
    if res is None:
        return "failed"
    if not isinstance(res, dict):
        return "error"
    if res.get("simulationError") is not None:
        return "error"
    if res.get("error") or res.get("errorCode"):
        return "error"
    transaction = res.get("swapTransaction")
    if not (isinstance(transaction, str) and transaction):
        return "error"
    return "ok"


JUP_PRICE_TTL_S = 30.0
JUP_PRICE_MISS_TTL_S = 15.0
SOL_PRICE_TTL_S = 60.0
SOL_PRICE_FAIL_RETRY_S = 15.0
JUP_PRICE_CACHE_MAX = 5000
# (price, observed_at, liquidity_usd, decimals, block_id, created_at).
# Legacy tests and callers may seed the historical two-item shape; readers
# below intentionally accept both.
_jup_price_cache: dict[str, tuple] = {}
_jup_price_miss_cache: dict[str, float] = {}
_sol_price_cache: tuple[float, float] = (0.0, 0.0)  # (price, fetched_at)
_sol_price_retry_at = 0.0
_price_observer = None
GMGN_CLI = "gmgn-cli"
GMGN_KEY = ""       # optional; gmgn-cli config also works when already applied


def set_price_observer(observer) -> None:
    """Register the daemon's passive fresh-price sink; `None` disables it."""
    global _price_observer
    _price_observer = observer


def _emit_fresh_price(mint: str, mark: PriceMark, context: str) -> None:
    observer = _price_observer
    if observer is None:
        return
    try:
        observer(
            mint=mint,
            price=mark.value,
            observed_at=mark.observed_at,
            instrument=mark.source,
            liquidity_usd=mark.liquidity_usd,
            context=context,
        )
    except Exception:
        pass                        # evidence can never break price delivery
GMGN_RATE_PER_S = 4.0
GMGN_BURST = 8.0
GMGN_MIN_CALL_INTERVAL_S = 0.35
_gmgn_ready: tuple[float, bool] = (0.0, False)
_gmgn_market_cache: tuple[float, dict[str, dict]] = (0.0, {})
_gmgn_track_cache: tuple[float, list[dict]] = (0.0, [])
_gmgn_backoff_until = 0.0
_gmgn_cli_sem = asyncio.Semaphore(1)
# GeckoTerminal host backoff (2026-09-01): every Gecko adapter (lists,
# tape, second resolver) shares one 0.45 rps pacer, and the host throttles
# this process at ~4-5 attempts per trailing minute (P(429 | 5 attempts in
# the preceding 60s) = 21%, 24h audit). One 429 on ANY path arms a 60s
# hold on the monotonic clock; the second resolver yields while it runs.
# Lists and tape keep their own behaviour — the hold is advisory to them.
GECKO_RATE_LIMIT_HOLD_S = 60.0
_gecko_backoff_until = 0.0
_gmgn_tokens = GMGN_BURST
_gmgn_budget_at = time.time()
_gmgn_last_call = 0.0


async def _communicate_or_kill(proc, timeout: float):
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(ProcessLookupError):
            await proc.wait()
        raise
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            proc.kill()
        with suppress(ProcessLookupError):
            await proc.wait()
        raise


def _gmgn_backoff_active() -> bool:
    return time.time() < _gmgn_backoff_until


def _gecko_note_rate_limit() -> None:
    """HTTP layer callback: one Gecko 429 seen (any path, any attempt)."""
    global _gecko_backoff_until
    _gecko_backoff_until = max(
        _gecko_backoff_until, time.monotonic() + GECKO_RATE_LIMIT_HOLD_S)


def gecko_backoff_active(now: float | None = None) -> bool:
    """Whether the Gecko host is inside its 429 hold (monotonic clock)."""
    return (time.monotonic() if now is None else now) < _gecko_backoff_until


def _gmgn_note_rate_limit(stderr: str) -> None:
    global _gmgn_backoff_until
    upper = stderr.upper()
    if "429" not in upper and "RATE_LIMIT" not in upper:
        return
    seconds = 300
    reset = re.search(r'"?reset_at"?\s*[:=]\s*(\d+)', stderr)
    if reset:
        seconds = int(reset.group(1)) - int(time.time()) + 5
    m = re.search(r"~?(\d+)s remaining", stderr)
    if m:
        seconds = int(m.group(1)) + 5
    _gmgn_backoff_until = max(_gmgn_backoff_until,
                              time.time() + max(5, min(seconds, 600)))


def _gmgn_weight(args: list[str]) -> int:
    """GMGN route weights from the CLI docs. Keep this conservative because the
    CLI is a separate process and cannot share its own leaky-bucket state with us."""
    if len(args) < 2:
        return 1
    family, cmd = args[0], args[1]
    if family == "market":
        return {
            "kline": 2,
            "trending": 1,
            "trenches": 3,
            "signal": 3,
            "hot-searches": 3,
        }.get(cmd, 1)
    if family == "track":
        return {
            "follow-tokens": 3,
            "follow-token-groups": 1,
            "follow-wallet": 3,
            "kol": 1,
            "smartmoney": 1,
        }.get(cmd, 1)
    if family == "token":
        return {
            "info": 1,
            "security": 1,
            "pool": 1,
            "holders": 5,
            "traders": 5,
        }.get(cmd, 1)
    return 1


async def _gmgn_wait_for_budget(weight: int) -> None:
    """Local throttle in front of gmgn-cli. GMGN's documented bucket is 20/20;
    live use stays below that to avoid ban-extension cascades."""
    global _gmgn_tokens, _gmgn_budget_at, _gmgn_last_call
    weight = max(1, int(weight))
    rate = max(0.1, float(GMGN_RATE_PER_S or 0.1))
    burst = max(float(weight), float(GMGN_BURST or weight))
    now = time.time()
    _gmgn_tokens = min(burst, _gmgn_tokens + (now - _gmgn_budget_at) * rate)
    _gmgn_budget_at = now
    if _gmgn_tokens < weight:
        await asyncio.sleep((weight - _gmgn_tokens) / rate)
        now = time.time()
        _gmgn_tokens = min(burst, _gmgn_tokens + (now - _gmgn_budget_at) * rate)
        _gmgn_budget_at = now
    gap = max(0.0, float(GMGN_MIN_CALL_INTERVAL_S or 0.0))
    pause = gap - (time.time() - _gmgn_last_call)
    if pause > 0:
        await asyncio.sleep(pause)
    _gmgn_tokens = max(0.0, _gmgn_tokens - weight)
    _gmgn_last_call = time.time()


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _maybe_f(x) -> float | None:
    if x in (None, ""):
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _b(x) -> bool | None:
    if x in (None, ""):
        return None
    if isinstance(x, bool):
        return x
    if isinstance(x, (int, float)):
        return bool(x)
    s = str(x).strip().lower()
    if s in {"1", "true", "yes", "y"}:
        return True
    if s in {"0", "false", "no", "n"}:
        return False
    return None


def _cfg(obj, name: str, default=None):
    try:
        return getattr(obj, name)
    except AttributeError:
        return default


def _first(*values):
    for value in values:
        if value not in (None, ""):
            return value
    return None


# One row per discovery feed: attempt/success/invalid separation for the
# daemon's own dashboard (category 1C). In-process only — the passive pulse
# keeps reading published files.
SOURCE_LEDGER = SourceLedger()


def _http_result(source: str, res, key: str | None = None) -> SourceResult:
    """One discovery HTTP list response as a typed, ledger-noted result.

    THE one classifier's HTTP-shape rules (payload_outcome covers provider
    envelopes): ``key`` names the container ("pairs", "data"); ``None``
    means the response itself must be the list. No response is TRANSIENT
    (the provider never decided); an HTTP-200 body of the wrong shape is
    INVALID, never a quiet empty; an explicit null container is the
    provider's documented "nothing found" and counts as a valid EMPTY.
    ``value`` always carries a list (empty on any failure).
    """
    at = time.time()
    if res is None:
        result = SourceResult(SourceOutcome.TRANSIENT, [], at, at,
                              "no-response")
    else:
        rows = res if key is None else (
            res.get(key) if isinstance(res, dict) else None)
        if rows is None and key is not None and isinstance(res, dict) \
                and key in res:
            result = SourceResult(SourceOutcome.EMPTY, [], at, at)
        elif not isinstance(rows, list):
            result = SourceResult(SourceOutcome.INVALID, [], at, at,
                                  "malformed-body")
        else:
            result = SourceResult(
                SourceOutcome.SUCCESS if rows else SourceOutcome.EMPTY,
                rows, at, at)
    SOURCE_LEDGER.note(source, result)
    return result


def _http_rows(source: str, res, key: str | None = None) -> list:
    """Rows from one discovery HTTP list response, health-classified.
    Callers always receive a list — the degrade-to-empty contract is
    unchanged."""
    return _http_result(source, res, key).value or []


def _json_from_stdout(text: str):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    starts = [i for i, ch in enumerate(text) if ch in "[{"]
    for i in starts:
        try:
            return json.loads(text[i:])
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- DexScreener

async def dex_profile_result() -> SourceResult:
    """dex_profile_mints as a typed result: ``value`` holds the parsed
    mints; the outcome drives the armed source clock."""
    result = _http_result(
        "dex-profiles",
        await HTTP.get_json(f"{DEX}/token-profiles/latest/v1"))
    mints = [r["tokenAddress"] for r in result.value or []
             if isinstance(r, dict) and r.get("chainId") == "solana"
             and r.get("tokenAddress")]
    return dataclasses.replace(result, value=mints)


async def dex_profile_mints() -> list[str]:
    """Latest paid token profiles — teams spending on visibility."""
    return (await dex_profile_result()).value or []


async def dex_boosted_result() -> SourceResult:
    """dex_boosted_mints as a typed result (mint -> boost units)."""
    result = _http_result(
        "dex-boosts",
        await HTTP.get_json(f"{DEX}/token-boosts/latest/v1"))
    boosts = {r["tokenAddress"]: int(_f(r.get("totalAmount"), 0))
              for r in result.value or []
              if isinstance(r, dict) and r.get("chainId") == "solana"
              and r.get("tokenAddress")}
    return dataclasses.replace(result, value=boosts)


async def dex_boosted_mints() -> dict[str, int]:
    """Actively boosted tokens -> boost units bought."""
    return (await dex_boosted_result()).value or {}


def _pair_depth_key(p: dict) -> tuple[float, float]:
    """Canonical-pair selection key: deepest liquidity wins; h24 volume
    breaks the tie when liquidity is absent (curve-phase and dbc dust
    pools all read zero reserve — a $73 dust pool must never represent
    a mint whose real pool is trading)."""
    return (_f((p.get("liquidity") or {}).get("usd")),
            _f((p.get("volume") or {}).get("h24")))


def _best_pair(pairs: list[dict]) -> dict | None:
    sol_pairs = [p for p in pairs if p.get("chainId") == "solana"]
    if not sol_pairs:
        return None
    return max(sol_pairs, key=_pair_depth_key)


def _pair_labels(p: dict) -> set[str]:
    return {str(x).lower() for x in (p.get("labels") or [])}


def _is_virtual_curve_pair(p: dict) -> bool:
    labels = _pair_labels(p)
    dex = str(p.get("dexId") or "").lower()
    return dex == "meteoradbc" or bool(labels & {"dyn", "dyn2"})


def _pair_market_cap(p: dict) -> float:
    if _is_virtual_curve_pair(p):
        return 0.0
    return _f(p.get("marketCap") or p.get("market_cap"))


def pair_to_fields(p: dict) -> dict:
    """Map a DexScreener pair object onto Token kwargs."""
    info = p.get("info") or {}
    txns = p.get("txns") or {}
    vol = p.get("volume") or {}
    chg = p.get("priceChange") or {}
    return {
        "symbol": (p.get("baseToken") or {}).get("symbol") or "?",
        "name": (p.get("baseToken") or {}).get("name") or "",
        "price_usd": _f(p.get("priceUsd")),
        "liquidity_usd": _f((p.get("liquidity") or {}).get("usd")),
        "fdv": _f(p.get("fdv")),
        "market_cap_usd": _pair_market_cap(p),
        "vol_m5": _f(vol.get("m5")), "vol_h1": _f(vol.get("h1")),
        "vol_h24": _f(vol.get("h24")),
        "buys_m5": int(_f((txns.get("m5") or {}).get("buys"))),
        "sells_m5": int(_f((txns.get("m5") or {}).get("sells"))),
        "buys_h1": int(_f((txns.get("h1") or {}).get("buys"))),
        "sells_h1": int(_f((txns.get("h1") or {}).get("sells"))),
        # absent change percents stay None (unknown): young pairs lack
        # h1/h24 and a coerced 0.0 would merge as a fake flat reading
        "chg_m5": _maybe_f(chg.get("m5")), "chg_h1": _maybe_f(chg.get("h1")),
        "chg_h24": _maybe_f(chg.get("h24")),
        "pair_created_ms": int(_f(p.get("pairCreatedAt"))),
        "pair_address": p.get("pairAddress") or "",
        "dex": p.get("dexId") or "",
        "socials": len(info.get("socials") or []),
        "websites": len(info.get("websites") or []),
        "boosts": int(_f((p.get("boosts") or {}).get("active"))),
    }


async def dex_token_pairs(mints: list[str]) -> dict[str, dict]:
    """mint -> best (deepest) pair fields, batched 20 mints per request."""
    out: dict[str, dict] = {}
    best: dict[str, tuple[float, float]] = {}
    batches = [mints[i:i + 20] for i in range(0, len(mints), 20)]
    urls = [f"{DEX}/latest/dex/tokens/{','.join(batch)}"
            for batch in batches if batch]
    for res in await asyncio.gather(*(HTTP.get_json(url) for url in urls)):
        for p in _http_rows("dex-pairs", res, "pairs"):
            if not isinstance(p, dict):
                continue
            mint = (p.get("baseToken") or {}).get("address")
            if not mint or p.get("chainId") != "solana":
                continue
            key = _pair_depth_key(p)
            if mint not in out or key > best[mint]:
                out[mint] = pair_to_fields(p)
                best[mint] = key
    return out


# -------------------------------------------------------------- GeckoTerminal

def _iso_ms(s) -> int:
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00"))
                   .timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


# Cold review 2026-09-10 (F1): one dex label per venue at the source.
# Gecko used to write the placeholder "gecko" as the DEX (it is a
# provider, not a venue) and GMGN says "pump" where Dex says "pumpfun";
# every such pair was recorded as an identity "conflict" on the mint.
_DEX_ALIASES = {"pump": "pumpfun", "pump-fun": "pumpfun",
                "pump.fun": "pumpfun", "pump_fun": "pumpfun",
                "gecko": "", "geckoterminal": "", "dexscreener": ""}


def normalize_dex(label) -> str:
    """Canonical venue label: lower-cased, pump aliases folded to
    "pumpfun", a provider name (not a venue) or nothing -> "" (unknown)."""
    text = str(label or "").strip().lower()
    return _DEX_ALIASES.get(text, text)


def _gecko_pool_row(row) -> tuple[str, dict] | None:
    """One GeckoTerminal pool object -> (base mint, partial Token fields),
    or None for a malformed/SOL-base row. Shared by the list pages and
    the token->pools resolver so both read a pool the same way."""
    if not isinstance(row, dict):
        return None
    a = row.get("attributes") or {}
    rel = row.get("relationships") or {}
    base = ((rel.get("base_token") or {}).get("data") or {}).get("id") or ""
    mint = base.removeprefix("solana_")
    if not mint or mint == SOL_MINT:
        return None
    tx = a.get("transactions") or {}
    vol = a.get("volume_usd") or {}
    chg = a.get("price_change_percentage") or {}
    name = (a.get("name") or "?").split(" / ")[0].strip()
    return mint, {
        "symbol": name, "name": name,
        "price_usd": _f(a.get("base_token_price_usd")),
        "liquidity_usd": _f(a.get("reserve_in_usd")),
        "fdv": _f(a.get("fdv_usd")),
        "market_cap_usd": _f(a.get("market_cap_usd")),
        "vol_m5": _f(vol.get("m5")), "vol_h1": _f(vol.get("h1")),
        "vol_h24": _f(vol.get("h24")),
        "buys_m5": int(_f((tx.get("m5") or {}).get("buys"))),
        "sells_m5": int(_f((tx.get("m5") or {}).get("sells"))),
        "buys_h1": int(_f((tx.get("h1") or {}).get("buys"))),
        "sells_h1": int(_f((tx.get("h1") or {}).get("sells"))),
        # absent change percents stay None (unknown), same rule as
        # pair_to_fields — a coerced 0.0 is a fake flat reading
        "chg_m5": _maybe_f(chg.get("m5")),
        "chg_h1": _maybe_f(chg.get("h1")),
        "chg_h24": _maybe_f(chg.get("h24")),
        "pair_created_ms": _iso_ms(a.get("pool_created_at")),
        "pair_address": (a.get("address") or ""),
        # the pool's own venue (relationships.dex), never a placeholder
        "dex": normalize_dex(((rel.get("dex") or {}).get("data") or {})
                             .get("id")),
    }


def _gecko_deeper(row: dict, cur: dict | None) -> bool:
    """Deepest-pool rule: liquidity, then h24 volume — a $73 dust pool
    must never represent a mint whose real pool is trading."""
    return (cur is None or (row["liquidity_usd"], row["vol_h24"])
            > (cur["liquidity_usd"], cur["vol_h24"]))


async def gecko_pools_result(kind: str = "new_pools") -> SourceResult:
    """gecko_pools as a typed result: ``value`` holds the parsed pool map;
    the outcome drives the armed source clock."""
    res = await HTTP.get_json(f"{GECKO}/networks/solana/{kind}?page=1",
                              on_rate_limit=_gecko_note_rate_limit)
    result = _http_result(f"gecko-{kind}", res, "data")
    out: dict[str, dict] = {}
    for row in result.value or []:
        parsed = _gecko_pool_row(row)
        if parsed is None:
            continue
        mint, row = parsed
        # a mint can list several pools on one page (real + dbc dust);
        # keep the deepest — never let a dust pool represent the mint
        if _gecko_deeper(row, out.get(mint)):
            out[mint] = row
    return dataclasses.replace(result, value=out)


async def gecko_token_pools_result(mint: str) -> SourceResult:
    """Second resolver for one mint: GeckoTerminal's token->pools page as
    a typed result whose ``value`` is the deepest pool where ``mint`` is
    the BASE token (a pool that quotes in the mint would price the other
    side), or ``{}`` when Gecko knows no such pool. Same host pacer as the
    list pages (0.45 rps), same classifier, same row reader."""
    outcome: dict = {}
    res = await HTTP.get_json(
        f"{GECKO}/networks/solana/tokens/{mint}/pools?page=1",
        on_rate_limit=_gecko_note_rate_limit, outcome=outcome)
    if res is None and outcome.get("kind") == "not_found":
        # Gecko decided: it knows no such token. A valid EMPTY, tagged so
        # the resolver can hold the mint out for 6h instead of retrying a
        # 404 like a transport failure (18 of 32 live calls were 404s).
        at = time.time()
        result = SourceResult(SourceOutcome.EMPTY, {}, at, at, "not-found")
        SOURCE_LEDGER.note("gecko-token-pools", result)
        return result
    result = _http_result("gecko-token-pools", res, "data")
    best: dict | None = None
    for row in result.value or []:
        parsed = _gecko_pool_row(row)
        if parsed is None or parsed[0] != mint:
            continue
        if _gecko_deeper(parsed[1], best):
            best = parsed[1]
    return dataclasses.replace(result, value=best or {})


async def gecko_pools(kind: str = "new_pools") -> dict[str, dict]:
    """kind: new_pools | trending_pools. Returns mint -> partial Token fields."""
    return (await gecko_pools_result(kind)).value or {}


async def gecko_trades(pool: str) -> list[dict]:
    """Last ~300 trades for a pool: wallet, side, USD size, SOL-in leg, ts.
    One call feeds the whole tape-forensics fingerprint — no RPC needed."""
    res = await HTTP.get_json(f"{GECKO}/networks/solana/pools/{pool}/trades",
                              on_rate_limit=_gecko_note_rate_limit)
    out = []
    for row in (res or {}).get("data") or []:
        a = row.get("attributes") or {}
        out.append({"wallet": a.get("tx_from_address") or "",
                    "side": a.get("kind") or "",
                    "usd": _f(a.get("volume_in_usd")),
                    "amt": _f(a.get("from_token_amount")),
                    "ts": _iso_ms(a.get("block_timestamp")) / 1000.0})
    return out


# ----------------------------------------------------------------------- GMGN

async def _gmgn_config_ok() -> bool:
    """Check gmgn-cli once per process window. Missing/unauthenticated GMGN is
    a disabled feed, not a runtime error for the rest of memehound."""
    global _gmgn_ready
    if _gmgn_backoff_active():
        return False
    at, ok = _gmgn_ready
    if time.time() - at < 300:
        return ok
    if not shutil.which(GMGN_CLI):
        _gmgn_ready = (time.time(), False)
        return False
    env = os.environ.copy()
    if GMGN_KEY:
        env["GMGN_API_KEY"] = GMGN_KEY
    try:
        async with _gmgn_cli_sem:
            if _gmgn_backoff_active():
                return False
            proc = await asyncio.create_subprocess_exec(
                GMGN_CLI, "config", "--check",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _out, err = await _communicate_or_kill(proc, 8.0)
    except (OSError, asyncio.TimeoutError):
        _gmgn_ready = (time.time(), False)
        return False
    _gmgn_note_rate_limit(err.decode("utf-8", "replace"))
    _gmgn_ready = (time.time(), proc.returncode == 0)
    return _gmgn_ready[1]


async def _gmgn_call(args: list[str], timeout: float = 25.0) -> SourceResult:
    """One GMGN CLI invocation as a typed SourceResult.

    Exit zero proves only that the CLI process returned; SUCCESS/EMPTY
    require output parsed into the expected success shape. Raw provider
    text (stdout/stderr can reflect access tokens) never leaves this frame:
    error codes are classified constants, and only the rate-limit parser
    reads the raw message.
    """
    attempted = time.time()
    if not await _gmgn_config_ok():
        return SourceResult(SourceOutcome.REJECTED, None, attempted,
                            time.time(), "unavailable")
    cmd = [GMGN_CLI, *args]
    if "--raw" not in cmd:
        cmd.append("--raw")
    env = os.environ.copy()
    if GMGN_KEY:
        env["GMGN_API_KEY"] = GMGN_KEY
    weight = _gmgn_weight(args)
    try:
        async with _gmgn_cli_sem:
            if _gmgn_backoff_active():
                # may_flush=False: no disk write while _gmgn_cli_sem is held.
                gmgn_meter.record(args, "skipped_backoff", weight,
                                  may_flush=False)
                return SourceResult(SourceOutcome.REJECTED, None, attempted,
                                    time.time(), "backoff")
            if gmgn_budget.should_refuse():
                # fleet-wide daily ceiling (bot + walletminer combined).
                # Miner hits its lower ceiling first; the bot only refuses at
                # the day ceiling, where safety falls back to gmgn_cache.
                gmgn_meter.record(args, "skipped_budget", weight,
                                  may_flush=False)
                return SourceResult(SourceOutcome.REJECTED, None, attempted,
                                    time.time(), "budget")
            await _gmgn_wait_for_budget(weight)
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out, err = await _communicate_or_kill(proc, timeout)
    except asyncio.TimeoutError:
        gmgn_meter.record(args, "timeout", weight)
        return SourceResult(SourceOutcome.TRANSIENT, None, attempted,
                            time.time(), "timeout")
    except OSError:
        gmgn_meter.record(args, "error", weight)
        return SourceResult(SourceOutcome.TRANSIENT, None, attempted,
                            time.time(), "transport")
    received = time.time()
    if proc.returncode != 0:
        msg = (err + b"\n" + out).decode("utf-8", "replace")
        was = _gmgn_backoff_until
        _gmgn_note_rate_limit(msg)
        # The only 429 signal this code actually has: _gmgn_note_rate_limit
        # pushed the backoff out. Everything else is an undifferentiated
        # non-zero exit — do not invent finer categories than that. Either
        # way the provider never decided: unknown stays unknown.
        rate_limited = _gmgn_backoff_until > was
        gmgn_meter.record(args, "rate_limited" if rate_limited else "failed",
                          weight)
        return SourceResult(
            SourceOutcome.TRANSIENT, None, attempted, received,
            "rate-limited" if rate_limited else f"exit-{proc.returncode}")
    parsed = _json_from_stdout(out.decode("utf-8", "replace"))
    outcome, code = payload_outcome(parsed)
    if outcome in (SourceOutcome.SUCCESS, SourceOutcome.EMPTY):
        gmgn_meter.record(args, "ok", weight)
        return SourceResult(outcome, parsed, attempted, received)
    # completed-but-invalid: exit-zero garbage, wrong top-level type, error
    # envelope, or a success envelope with its data container missing. The
    # meter counts it as "failed" (historical vocabulary) with a separate
    # invalid stamp; callers receive None, exactly as for any other failure.
    gmgn_meter.record(args, "invalid", weight)
    return SourceResult(SourceOutcome.INVALID, None, attempted, received,
                        code or "invalid")


async def _gmgn_json(args: list[str], timeout: float = 25.0,
                     outcomes: list | None = None):
    result = await _gmgn_call(args, timeout)
    if outcomes is not None:
        # armed source clocks read the typed outcome; the value-or-None
        # contract below is untouched (one classifier, one collapse)
        outcomes.append(result)
    if result.error_code != "unavailable":
        # an unconfigured/absent CLI is a disabled feed, not an attempt
        SOURCE_LEDGER.note("gmgn", result)
    return result.value if result.ok else None


def _combined_outcome(outcomes) -> tuple[SourceOutcome, str]:
    """Worst-of combination for one scheduled multi-call poll: INVALID >
    TRANSIENT > REJECTED > SUCCESS/EMPTY. No calls at all (a cache hit)
    is SUCCESS — the cached value IS a valid answer for the poll."""
    severity = {SourceOutcome.INVALID: 3, SourceOutcome.TRANSIENT: 2,
                SourceOutcome.REJECTED: 1}
    worst = None
    code = ""
    for result in outcomes:
        if worst is None or severity.get(result.outcome, 0) \
                > severity.get(worst, 0):
            worst, code = result.outcome, result.error_code
    if worst is None:
        return SourceOutcome.SUCCESS, ""
    if severity.get(worst, 0) == 0:
        return (SourceOutcome.EMPTY if all(
            result.outcome is SourceOutcome.EMPTY for result in outcomes)
            else SourceOutcome.SUCCESS), ""
    return worst, code


def _gmgn_on(gcfg) -> bool:
    return bool(gcfg and _cfg(gcfg, "enabled", False))


def _data_list(res) -> list:
    if isinstance(res, list):
        return res
    if not isinstance(res, dict):
        return []
    data = res.get("data", res)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("rank", "list", "items", "tokens"):
            rows = data.get(key)
            if isinstance(rows, list):
                return rows
    for key in ("rank", "list", "items", "tokens"):
        rows = res.get(key)
        if isinstance(rows, list):
            return rows
    return []


def _set_max(dst: dict, key: str, value) -> None:
    if value in (None, "", 0):
        return
    if isinstance(value, (int, float)):
        dst[key] = max(_f(dst.get(key)), value)
    elif not dst.get(key):
        dst[key] = value


def _update_present(dst: dict, src: dict) -> None:
    """Update without letting absent fields erase earlier evidence."""
    for key, value in src.items():
        if value in (None, ""):
            continue
        dst[key] = value


def _merge_gmgn(out: dict[str, dict], mint: str, fields: dict,
                source: str, *, received_at=None, field_receipts=None) -> None:
    if not mint or mint == SOL_MINT:
        return
    gmgn_cache.note(mint, fields.get("gmgn_rug_ratio"))
    cur = out.setdefault(mint, {})
    cur.setdefault("_sources", set()).add(source)
    for k, v in fields.items():
        if v in (None, "", set()):
            continue
        claimed = False
        composite = False
        if k == "gmgn_signal_types":
            previous = set(cur.get(k) or ())
            cur.setdefault(k, set()).update(v)
            claimed = True
            composite = bool(previous - set(v))
        elif k in {
            "gmgn_hot_level", "gmgn_visiting_count",
            "gmgn_smart_degen_count", "gmgn_renowned_count",
            "gmgn_smart_buyers", "gmgn_kol_buyers",
            "gmgn_smart_buy_count", "gmgn_kol_buy_count",
            "gmgn_smart_buy_usd", "gmgn_kol_buy_usd",
            "gmgn_last_buy_at", "gmgn_holder_count", "gmgn_signal_count",
            "gmgn_sniper_count",
            "boosts", "socials", "websites", "vol_m5", "vol_h1", "vol_h24",
            "buys_m5", "sells_m5", "buys_h1", "sells_h1",
        }:
            previous = cur.get(k)
            _set_max(cur, k, v)
            if v not in (None, "", 0):
                claimed = (v >= _f(previous) if isinstance(v, (int, float))
                           else not previous)
        elif k == "gmgn_rank":
            old = int(_f(cur.get(k)))
            cur[k] = int(v) if not old else min(old, int(v))
            claimed = not old or int(v) <= old
        elif k in ("price_usd", "liquidity_usd", "fdv", "market_cap_usd"):
            if _f(v) > 0:
                cur[k] = v
                claimed = True
        elif k in ("chg_m5", "chg_m30", "chg_h1", "chg_h24"):
            cur[k] = v
            claimed = True
        elif not cur.get(k):
            cur[k] = v
            claimed = True
        if claimed and field_receipts is not None:
            stamp = received_at.get(k) if isinstance(received_at, dict) else received_at
            if (not isinstance(stamp, (int, float)) or isinstance(stamp, bool)
                    or not math.isfinite(stamp) or stamp <= 0):
                stamp = None
            previous_stamp = field_receipts.get(k)
            # A set assembled from distinct observations has no single
            # winning row. Retain its oldest contributing field receipt.
            field_receipts[k] = (min(previous_stamp, stamp)
                if composite and previous_stamp is not None and stamp is not None
                else None if composite else stamp)


def _gmgn_virtual_curve(row: dict) -> bool:
    launchpad = str(row.get("launchpad_platform")
                    or row.get("launchpad") or "").lower()
    exchange = str(row.get("exchange") or "").lower()
    return "virtual_curve" in launchpad or exchange == "meteoradbc"


def _gmgn_market_cap(row: dict) -> float:
    if _gmgn_virtual_curve(row):
        return 0.0
    return _f(row.get("market_cap") or row.get("usd_market_cap"))


def _gmgn_fdv(row: dict, price: float) -> float | None:
    """price x TOTAL supply when GMGN carries one, else None (no claim).
    GMGN's market_cap is price x circulating — the adapters used to copy
    it into fdv, a derivation the merge authority forbids (record Y #3)."""
    total = _f(row.get("total_supply"))
    return price * total if price > 0 and total > 0 else None


def _rank_fields(row: dict, source: str, interval: str = "") -> dict:
    price = row.get("price")
    if isinstance(price, dict):
        price = price.get("price")
    created = (_maybe_f(row.get("open_timestamp"))
               or _maybe_f(row.get("creation_timestamp"))
               or _maybe_f(row.get("created_timestamp"))
               or _maybe_f(row.get("token_open_time"))
               or _maybe_f(row.get("token_create_time")))
    fields = {
        "symbol": row.get("symbol") or "?",
        "name": row.get("name") or "",
        "price_usd": _f(price),
        "liquidity_usd": _f(row.get("liquidity")),
        "fdv": _gmgn_fdv(row, _f(price)),
        "market_cap_usd": _gmgn_market_cap(row),
        "pair_created_ms": int(created * 1000) if created else 0,
        "pair_address": (row.get("biggest_pool_address")
                         or row.get("pool_address")
                         or row.get("migrated_pool")
                         or ""),
        "dex": normalize_dex(row.get("exchange")),
        "socials": int(bool(row.get("twitter_username") or row.get("twitter")
                            or row.get("telegram") or row.get("website"))),
        "websites": int(bool(row.get("website"))),
        "boosts": int(_f(row.get("dexscr_boost_fee") or row.get("dexscr_ad"))),
        "gmgn_rank": int(_f(row.get("rank"))),
        "gmgn_hot_level": int(_f(row.get("hot_level"))),
        "gmgn_visiting_count": int(_f(row.get("visiting_count"))),
        "gmgn_smart_degen_count": int(_f(_first(row.get("smart_degen_count"),
                                                row.get("smart_wallets")))),
        "gmgn_renowned_count": int(_f(_first(row.get("renowned_count"),
                                             row.get("renowned_wallets")))),
        "gmgn_holder_count": int(_f(row.get("holder_count"))),
        "gmgn_rug_ratio": _maybe_f(row.get("rug_ratio")),
        "gmgn_top10_holder_rate": _maybe_f(_first(row.get("top_10_holder_rate"),
                                                  row.get("top10_holder_rate"))),
        "gmgn_bundler_rate": _maybe_f(_first(row.get("bundler_rate"),
                                             row.get("bundler_trader_amount_rate"))),
        "gmgn_insider_rate": _maybe_f(_first(row.get("rat_trader_amount_rate"),
                                             row.get("insider_ratio"))),
        "gmgn_sniper_count": int(_f(row.get("sniper_count"))),
        "gmgn_is_wash_trading": _b(row.get("is_wash_trading")),
        "gmgn_is_honeypot": _b(row.get("is_honeypot")),
        "gmgn_creator_token_status": row.get("creator_token_status") or "",
        "gmgn_launchpad": (row.get("launchpad_platform")
                           or row.get("launchpad") or ""),
        "gmgn_pool_exchange": row.get("exchange") or "",
    }
    volume = _f(row.get("volume") or row.get("volume_usd"))
    buys = int(_f(row.get("buys")))
    sells = int(_f(row.get("sells")))
    # absent change percents are UNKNOWN, never 0.0: lanes that don't
    # carry the field (flow/track rows carry none) used to write a fake
    # flat line over real Dex readings every scan — and chg_h24 drives
    # re-examination. None never merges; a present 0 stays a real flat.
    chg = _maybe_f(row.get("price_change_percent"))
    chg_5m = _maybe_f(row.get("price_change_percent5m"))
    chg_1h = _maybe_f(row.get("price_change_percent1h"))
    if interval in {"1m", "5m"}:
        fields["vol_m5"] = volume
        fields["buys_m5"] = buys
        fields["sells_m5"] = sells
        fields["chg_m5"] = chg_5m if chg_5m is not None else chg
    elif interval == "1h":
        fields["vol_h1"] = volume
        fields["buys_h1"] = buys
        fields["sells_h1"] = sells
        fields["chg_h1"] = chg_1h if chg_1h is not None else chg
    elif interval == "24h":
        fields["vol_h24"] = volume
        fields["chg_h24"] = chg
    elif interval == "6h":
        fields["vol_h1"] = max(_f(fields.get("vol_h1")), volume / 6)
    if chg_5m is not None:
        fields["chg_m5"] = chg_5m
    if chg_1h is not None:
        fields["chg_h1"] = chg_1h
    fields["vol_h1"] = _f(row.get("volume_1h"), fields.get("vol_h1", 0.0))
    fields["vol_h24"] = _f(row.get("volume_24h"), fields.get("vol_h24", 0.0))
    fields["buys_h1"] = int(_f(row.get("buys_1h"), fields.get("buys_h1", 0)))
    fields["sells_h1"] = int(_f(row.get("sells_1h"), fields.get("sells_h1", 0)))
    return fields


async def _gmgn_trending(gcfg, outcomes: list | None = None
                         ) -> dict[str, dict]:
    out: dict[str, dict] = {}
    intervals = list(_cfg(gcfg, "trending_intervals",
                          ["1m", "5m", "1h", "6h", "24h"]) or [])
    filters = list(_cfg(gcfg, "filters",
                        ["renounced", "frozen", "not_wash_trading"]) or [])
    limit = int(_cfg(gcfg, "market_limit", 50))
    for interval in intervals:
        args = ["market", "trending", "--chain", "sol", "--interval", interval,
                "--order-by", "volume", "--limit", str(limit)]
        for f in filters:
            args += ["--filter", str(f)]
        res = await _gmgn_json(args, outcomes=outcomes)
        for row in _data_list(res):
            if isinstance(row, dict):
                _merge_gmgn(out, row.get("address"), _rank_fields(
                    row, "gmgn-trending", interval), f"gmgn-trending-{interval}")
    return out


async def _gmgn_hot_searches(gcfg, outcomes: list | None = None
                             ) -> dict[str, dict]:
    out: dict[str, dict] = {}
    intervals = list(_cfg(gcfg, "hot_intervals", ["1h", "24h"]) or [])
    filters = list(_cfg(gcfg, "hot_filters",
                        ["renounced", "frozen", "not_wash_trading"]) or [])
    limit = int(_cfg(gcfg, "hot_limit", 50))
    if not intervals:
        return out
    params = [{"label": f"hot-{interval}", "chain": "sol",
               "interval": interval, "limit": limit, "filters": filters}
              for interval in intervals]
    args = ["market", "hot-searches", "--params",
            json.dumps(params, separators=(",", ":"))]
    res = await _gmgn_json(args, outcomes=outcomes)
    blocks = res.get("data") if isinstance(res, dict) else res
    if isinstance(blocks, dict):
        blocks = [blocks]
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        interval = block.get("interval") or ""
        for row in block.get("tokens") or []:
            if isinstance(row, dict):
                _merge_gmgn(out, row.get("address"), _rank_fields(
                    row, "gmgn-hot", interval), f"gmgn-hot-{interval}")
    return out


async def _gmgn_trenches(gcfg, outcomes: list | None = None
                         ) -> dict[str, dict]:
    out: dict[str, dict] = {}
    types = list(_cfg(gcfg, "trenches_types",
                      ["new_creation", "near_completion", "completed"]) or [])
    args = ["market", "trenches", "--chain", "sol",
            "--filter-preset", str(_cfg(gcfg, "trenches_preset", "safe")),
            "--sort-by", "smart_degen_count",
            "--limit", str(int(_cfg(gcfg, "trenches_limit", 50)))]
    for typ in types:
        args += ["--type", typ]
    res = await _gmgn_json(args, timeout=35.0, outcomes=outcomes)
    data = res.get("data") if isinstance(res, dict) else {}
    for key, src in (("new_creation", "gmgn-trenches-new"),
                     ("pump", "gmgn-trenches-near"),
                     ("near_completion", "gmgn-trenches-near"),
                     ("completed", "gmgn-trenches-completed")):
        for row in (data or {}).get(key) or []:
            if isinstance(row, dict):
                _merge_gmgn(out, row.get("address"), _rank_fields(
                    row, src, ""), src)
    return out


async def _gmgn_signals(gcfg, outcomes: list | None = None
                        ) -> dict[str, dict]:
    groups = _cfg(gcfg, "signal_groups", [
        {"signal_type": [12]},
        {"signal_type": [6, 7]},
        {"signal_type": [11, 13]},
    ])
    args = ["market", "signal", "--chain", "sol",
            "--groups", json.dumps(groups, separators=(",", ":"))]
    res = await _gmgn_json(args, timeout=35.0, outcomes=outcomes)
    out: dict[str, dict] = {}
    for row in _data_list(res):
        if not isinstance(row, dict):
            continue
        data = row.get("data") or {}
        data = data if isinstance(data, dict) else {}
        mint = row.get("token_address") or data.get("address")
        cur = row.get("cur_data") or {}
        sig_type = int(_f(row.get("signal_type")))
        fields = _rank_fields(data, "gmgn-signal", "") if data else {}
        _update_present(fields, {
            "market_cap_usd": (0.0 if _gmgn_virtual_curve(data)
                               else _f(row.get("market_cap")
                                       or row.get("trigger_mc")) or None),
            "liquidity_usd": _f(cur.get("liquidity")),
            "gmgn_signal_count": int(_f(row.get("signal_times"), 1)),
            "gmgn_signal_types": {sig_type} if sig_type else set(),
            "gmgn_last_signal_at": _f(row.get("trigger_at")),
            "gmgn_top10_holder_rate": _maybe_f(cur.get("top_10_holder_rate")),
            "gmgn_holder_count": int(_f(cur.get("holder_count"))),
        })
        _merge_gmgn(out, mint, fields, "gmgn-signal")
    return out


# Category 3 part 2b: callables fed the track rows after every FRESH fetch
# (never a cache hit, never an extra call) — the KOL presence book
KOL_FEED_HOOKS: list = []


async def gmgn_track_trades(gcfg, outcomes: list | None = None
                            ) -> list[dict]:
    global _gmgn_track_cache
    if not _gmgn_on(gcfg) or not _cfg(gcfg, "track_enabled", True):
        return []
    at, cached = _gmgn_track_cache
    ttl = float(_cfg(gcfg, "track_ttl_s", 60))
    if time.time() - at < ttl:
        if outcomes is not None:
            # Cat-2 finding 4 (record Y): a cache hit is an observation
            # made at the FILL time, not at this poll. The typed result
            # carries that receipt, so an older cached row can never
            # wear a fresh stamp and beat a newer source.
            outcomes.append(SourceResult(SourceOutcome.SUCCESS, cached,
                                         at, at, "cache"))
        return cached
    rows: list[dict] = []
    limit = int(_cfg(gcfg, "track_limit", 100))
    for cmd, src in (("smartmoney", "gmgn-smartmoney"),
                     ("kol", "gmgn-kol")):
        res = await _gmgn_json(["track", cmd, "--chain", "sol", "--side",
                                "buy", "--limit", str(limit)], timeout=25.0,
                               outcomes=outcomes)
        for row in _data_list(res):
            if isinstance(row, dict):
                rows.append({**row, "_source": src})
    _gmgn_track_cache = (time.time(), rows)
    for hook in list(KOL_FEED_HOOKS):
        try:
            hook(rows)
        except Exception:
            pass
    return rows


async def gmgn_track_wallets(gcfg, refused: list | None = None
                             ) -> list[tuple[str, str]]:
    """(maker, source) nominations from the smart-money / KOL buy feeds.
    `refused` (Category 3 part 2), when given, collects the wallets a
    rule turned away as (maker, source, reason) — a quote-asset leg or a
    buy under track_min_usd — so the discovery ledger can name them; a
    row with no maker or a repeat maker is not a proposal."""
    min_usd = float(_cfg(gcfg, "track_min_usd", 100.0))
    out: list[tuple[str, str]] = []
    seen = set()
    for row in await gmgn_track_trades(gcfg):
        maker = (row.get("maker") or row.get("wallet") or row.get("wallet_address")
                 or row.get("trader") or row.get("trader_address")
                 or row.get("owner") or "")
        base = row.get("base_address") or row.get("token_address") or ""
        amount_usd = _f(_first(row.get("amount_usd"), row.get("usd_amount"),
                               row.get("quote_amount_usd"), row.get("cost_usd"),
                               row.get("total_usd"), row.get("value_usd")))
        if not maker or maker in seen:
            continue
        src = row.get("_source") or "gmgn"
        if base in QUOTE_MINTS:
            if refused is not None:
                refused.append((maker, src, "quote-mint"))
            continue
        if amount_usd < min_usd:
            if refused is not None:
                refused.append((maker, src, "below-min-usd"))
            continue
        seen.add(maker)
        out.append((maker, src))
    return out


async def _gmgn_track_tokens(gcfg, outcomes: list | None = None
                             ) -> dict[str, dict]:
    out: dict[str, dict] = {}
    grouped: dict[str, dict] = {}
    for row in await gmgn_track_trades(gcfg, outcomes=outcomes):
        mint = row.get("base_address") or row.get("token_address") or ""
        if not mint or mint in QUOTE_MINTS:
            continue
        base = row.get("base_token") or {}
        src = row.get("_source") or "gmgn-track"
        bag = grouped.setdefault(mint, {
            "_sources": set(),
            "_smart_makers": set(),
            "_kol_makers": set(),
            "symbol": base.get("symbol") or "?",
            "price_usd": 0.0,
            "gmgn_signal_count": 0,
            "gmgn_signal_types": set(),
            "gmgn_last_signal_at": 0.0,
            "gmgn_last_buy_at": 0.0,
            "gmgn_smart_buy_count": 0,
            "gmgn_kol_buy_count": 0,
            "gmgn_smart_buy_usd": 0.0,
            "gmgn_kol_buy_usd": 0.0,
            "gmgn_hot_level": 0,
            "gmgn_launchpad": "",
        })
        bag["_sources"].add(src)
        if base.get("symbol") and bag["symbol"] == "?":
            bag["symbol"] = base.get("symbol")
        price = _f(row.get("price_usd") or row.get("price_now"))
        if price > 0:
            bag["price_usd"] = price
        bag["gmgn_hot_level"] = max(bag["gmgn_hot_level"],
                                    int(_f(base.get("hot_level"))))
        if base.get("launchpad") and not bag["gmgn_launchpad"]:
            bag["gmgn_launchpad"] = base.get("launchpad")
        amount_usd = _f(_first(row.get("amount_usd"), row.get("usd_amount"),
                               row.get("quote_amount_usd"), row.get("cost_usd"),
                               row.get("total_usd"), row.get("value_usd")))
        maker = (row.get("maker") or row.get("wallet") or row.get("wallet_address")
                 or row.get("trader") or row.get("trader_address")
                 or row.get("owner") or "")
        ts = _f(_first(row.get("timestamp"), row.get("time"), row.get("ts"),
                       row.get("created_at")))
        if ts:
            bag["gmgn_last_signal_at"] = max(bag["gmgn_last_signal_at"], ts)
            bag["gmgn_last_buy_at"] = max(bag["gmgn_last_buy_at"], ts)
        bag["gmgn_signal_count"] += 1
        if src == "gmgn-smartmoney":
            if maker:
                bag["_smart_makers"].add(maker)
            bag["gmgn_smart_buy_count"] += 1
            bag["gmgn_smart_buy_usd"] += amount_usd
            bag["gmgn_signal_types"].add(12)
        elif src == "gmgn-kol":
            if maker:
                bag["_kol_makers"].add(maker)
            bag["gmgn_kol_buy_count"] += 1
            bag["gmgn_kol_buy_usd"] += amount_usd
            bag["gmgn_signal_types"].add(13)
    for mint, bag in grouped.items():
        fields = {k: v for k, v in bag.items()
                  if not k.startswith("_") and v not in (None, "", set())}
        smart_buyers = len(bag["_smart_makers"])
        kol_buyers = len(bag["_kol_makers"])
        if smart_buyers:
            fields["gmgn_smart_buyers"] = smart_buyers
            fields["gmgn_smart_degen_count"] = max(
                int(_f(fields.get("gmgn_smart_degen_count"))), smart_buyers)
        if kol_buyers:
            fields["gmgn_kol_buyers"] = kol_buyers
            fields["gmgn_renowned_count"] = max(
                int(_f(fields.get("gmgn_renowned_count"))), kol_buyers)
        fields["gmgn_smart_buy_usd"] = round(_f(fields.get("gmgn_smart_buy_usd")), 2)
        fields["gmgn_kol_buy_usd"] = round(_f(fields.get("gmgn_kol_buy_usd")), 2)
        for src in bag["_sources"] or {"gmgn-track"}:
            _merge_gmgn(out, mint, fields, src)
    return out


def merge_gmgn_parts(parts, *, part_receipts=None,
                     field_receipts=None) -> dict[str, dict]:
    """Merge normalized maps; optionally retain receipts at the actual writes.

    ``part_receipts`` parallels parts: each item is one collection receipt
    or a mint -> field -> receipt map when re-merging collected observations.
    ``field_receipts`` is an optional output map; return values stay unchanged.
    """
    out: dict[str, dict] = {}
    for index, part in enumerate(parts):
        stamps = part_receipts[index] if part_receipts is not None else None
        for mint, fields in part.items():
            receipt = stamps.get(mint, {}) if isinstance(stamps, dict) else stamps
            lineage = field_receipts.setdefault(mint, {}) if field_receipts is not None else None
            srcs = fields.get("_sources") or set()
            for src in srcs:
                _merge_gmgn(out, mint, {k: v for k, v in fields.items()
                                        if k != "_sources"}, src,
                            received_at=receipt, field_receipts=lineage)
    return out


async def gmgn_market_tokens(gcfg) -> dict[str, dict]:
    """GMGN discovery feed: trending, signals, hot searches, trenches and
    platform smart/KOL buys. Returns mint -> normalized Token fields."""
    global _gmgn_market_cache
    if not _gmgn_on(gcfg):
        return {}
    at, cached = _gmgn_market_cache
    ttl = float(_cfg(gcfg, "market_ttl_s", 120))
    if time.time() - at < ttl:
        return cached
    parts = await asyncio.gather(
        _gmgn_trending(gcfg),
        _gmgn_signals(gcfg),
        _gmgn_hot_searches(gcfg),
        _gmgn_trenches(gcfg),
        _gmgn_track_tokens(gcfg),
    )
    out = merge_gmgn_parts(parts)
    _gmgn_market_cache = (time.time(), out)
    return out


async def gmgn_market_result(gcfg) -> SourceResult:
    """The GMGN market LISTS (trending, signals, hot searches, trenches)
    as one typed result for the armed ``gmgn-market`` clock. The flow
    lane schedules separately; the legacy combined cache is untouched —
    the source clock owns this cadence."""
    attempted = time.time()
    if not _gmgn_on(gcfg):
        return SourceResult(SourceOutcome.REJECTED, {}, attempted,
                            time.time(), "disabled")
    outcomes: list[SourceResult] = []
    parts = await asyncio.gather(
        _gmgn_trending(gcfg, outcomes=outcomes),
        _gmgn_signals(gcfg, outcomes=outcomes),
        _gmgn_hot_searches(gcfg, outcomes=outcomes),
        _gmgn_trenches(gcfg, outcomes=outcomes),
    )
    outcome, code = _combined_outcome(outcomes)
    return SourceResult(outcome, merge_gmgn_parts(parts), attempted,
                        time.time(), code)


async def gmgn_flow_result(gcfg) -> SourceResult:
    """GMGN smart/KOL buy flow as one typed result for the armed
    ``gmgn-flow`` clock, independently schedulable from the market
    lists. The track cache and its TTL are untouched."""
    attempted = time.time()
    if not _gmgn_on(gcfg) or not _cfg(gcfg, "track_enabled", True):
        return SourceResult(SourceOutcome.REJECTED, {}, attempted,
                            time.time(), "disabled")
    outcomes: list[SourceResult] = []
    flow = await _gmgn_track_tokens(gcfg, outcomes=outcomes)
    outcome, code = _combined_outcome(outcomes)
    # the receipt is the oldest call's (a cache hit: the fill time)
    received_at = min((result.received_at for result in outcomes),
                      default=time.time())
    return SourceResult(outcome, flow, attempted, received_at, code)


def _apply_info_fields(row: dict) -> dict:
    price = row.get("price") or {}
    if not isinstance(price, dict):
        price = {"price": price}
    stat = row.get("stat") or {}
    tags = row.get("wallet_tags_stat") or {}
    link = row.get("link") or {}
    pool = row.get("pool") or {}
    dev = row.get("dev") or {}
    stat = stat if isinstance(stat, dict) else {}
    tags = tags if isinstance(tags, dict) else {}
    link = link if isinstance(link, dict) else {}
    pool = pool if isinstance(pool, dict) else {}
    dev = dev if isinstance(dev, dict) else {}
    created = _maybe_f(row.get("open_timestamp")
                       or row.get("creation_timestamp"))
    market_cap = _f(price.get("price")) * _f(row.get("circulating_supply"))
    display_market_cap = 0.0 if _gmgn_virtual_curve(row) else market_cap
    # Cat-2 finding 3 (record Y): price x circulating IS the market cap;
    # fdv is price x TOTAL supply and is claimed only when GMGN gives one
    return {
        "symbol": row.get("symbol") or "?",
        "name": row.get("name") or "",
        "price_usd": _f(price.get("price")),
        "liquidity_usd": _f(_first(row.get("liquidity"), pool.get("liquidity"))),
        "fdv": _gmgn_fdv(row, _f(price.get("price"))),
        "market_cap_usd": display_market_cap,
        "vol_m5": _f(price.get("volume_5m")),
        "vol_h1": _f(price.get("volume_1h")),
        "vol_h24": _f(price.get("volume_24h")),
        "buys_m5": int(_f(price.get("buys_5m"))),
        "sells_m5": int(_f(price.get("sells_5m"))),
        "buys_h1": int(_f(price.get("buys_1h"))),
        "sells_h1": int(_f(price.get("sells_1h"))),
        "pair_created_ms": int(created * 1000) if created else 0,
        "pair_address": (row.get("biggest_pool_address")
                         or pool.get("pool_address") or ""),
        "dex": normalize_dex(pool.get("exchange")),
        "socials": sum(bool(link.get(k)) for k in
                       ("twitter_username", "telegram", "discord")),
        "websites": int(bool(link.get("website"))),
        "gmgn_hot_level": int(_f(price.get("hot_level"))),
        "gmgn_smart_degen_count": int(_f(tags.get("smart_wallets"))),
        "gmgn_renowned_count": int(_f(tags.get("renowned_wallets"))),
        "gmgn_holder_count": int(_f(_first(row.get("holder_count"),
                                           stat.get("holder_count")))),
        "gmgn_top10_holder_rate": _maybe_f(_first(stat.get("top_10_holder_rate"),
                                                  dev.get("top_10_holder_rate"))),
        "gmgn_bundler_rate": _maybe_f(stat.get("top_bundler_trader_percentage")),
        "gmgn_insider_rate": _maybe_f(stat.get("top_rat_trader_percentage")),
        "gmgn_sniper_count": int(_f(tags.get("sniper_wallets"))),
        "gmgn_creator_token_status": (dev.get("creator_token_status")
                                      or row.get("creator_token_status") or ""),
        "gmgn_launchpad": (row.get("launchpad_platform")
                           or row.get("launchpad") or ""),
        "gmgn_pool_exchange": pool.get("exchange") or "",
    }


def _apply_security_fields(row: dict) -> dict:
    return {
        "mint_renounced": _b(row.get("renounced_mint")),
        "freeze_renounced": _b(row.get("renounced_freeze_account")),
        "gmgn_rug_ratio": _maybe_f(row.get("rug_ratio")),
        "gmgn_top10_holder_rate": _maybe_f(_first(row.get("top_10_holder_rate"),
                                                  row.get("top10_holder_rate"))),
        "gmgn_bundler_rate": _maybe_f(_first(
            row.get("bundler_trader_amount_rate"), row.get("bundler_rate"),
            row.get("top_bundler_trader_percentage"))),
        "gmgn_insider_rate": _maybe_f(_first(
            row.get("rat_trader_amount_rate"), row.get("suspected_insider_hold_rate"),
            row.get("top_rat_trader_percentage"))),
        "gmgn_sniper_count": int(_f(row.get("sniper_count"))),
        "gmgn_is_wash_trading": _b(row.get("is_wash_trading")
                                   if row.get("is_wash_trading") is not None
                                   else row.get("wash_trading")),
        "gmgn_is_honeypot": _b(row.get("is_honeypot")
                               if row.get("is_honeypot") is not None
                               else row.get("honeypot")),
        "gmgn_creator_token_status": row.get("creator_token_status") or "",
    }


def _apply_pool_fields(row: dict) -> dict:
    pool_addr = row.get("pool_address") or ""
    addr = row.get("address") or ""
    base = row.get("base_address") or row.get("token_address") or ""
    if not pool_addr and addr and addr != base:
        pool_addr = addr
    return {
        "pair_address": pool_addr,
        "liquidity_usd": _f(row.get("liquidity")),
        "price_usd": _f(row.get("price")),
        "dex": normalize_dex(row.get("exchange")),
        "gmgn_pool_exchange": row.get("exchange") or "",
    }


def _kline_fields(res) -> dict:
    candles = res.get("list") if isinstance(res, dict) else res
    if not isinstance(candles, list):
        return {}
    rows = [c for c in candles if isinstance(c, dict)
            and _f(c.get("open")) > 0 and _f(c.get("close")) > 0]
    if len(rows) < 2:
        return {}
    first, last = rows[0], rows[-1]
    open_px = _f(first.get("open"))
    close_px = _f(last.get("close"))
    lows = [_f(r.get("low")) for r in rows if _f(r.get("low")) > 0]
    highs = [_f(r.get("high")) for r in rows if _f(r.get("high")) > 0]
    volume = sum(_f(r.get("volume")) for r in rows)
    return {
        "gmgn_kline_trend_pct": round((close_px / open_px - 1) * 100, 2),
        "gmgn_kline_volume_usd": round(volume, 2),
        "gmgn_kline_volatility_pct": round(
            ((max(highs) / min(lows) - 1) * 100) if highs and lows else 0.0, 2),
    }


async def gmgn_token_deep(mint: str, gcfg) -> dict:
    if not _gmgn_on(gcfg) or not _cfg(gcfg, "deep_enabled", True):
        return {}
    fields: dict = {}
    info = await _gmgn_json(["token", "info", "--chain", "sol",
                             "--address", mint], timeout=20.0)
    if isinstance(info, dict):
        _merge_gmgn({mint: fields}, mint, _apply_info_fields(
            info.get("data") if isinstance(info.get("data"), dict) else info),
            "gmgn-token-info")
    sec = await _gmgn_json(["token", "security", "--chain", "sol",
                            "--address", mint], timeout=20.0)
    if isinstance(sec, dict):
        sec_fields = _apply_security_fields(
            sec.get("data") if isinstance(sec.get("data"), dict) else sec)
        gmgn_cache.note(mint, sec_fields.get("gmgn_rug_ratio"))
        _update_present(fields, sec_fields)
    pool = await _gmgn_json(["token", "pool", "--chain", "sol",
                             "--address", mint], timeout=20.0)
    if isinstance(pool, dict):
        _update_present(fields, _apply_pool_fields(
            pool.get("data") if isinstance(pool.get("data"), dict) else pool))
    if _cfg(gcfg, "holders_enabled", True):
        for tag, key in (("smart_degen", "gmgn_smart_degen_count"),
                         ("renowned", "gmgn_renowned_count")):
            res = await _gmgn_json(
                ["token", "holders", "--chain", "sol", "--address", mint,
                 "--limit", str(int(_cfg(gcfg, "holders_limit", 20))),
                 "--tag", tag, "--order-by", "amount_percentage",
                 "--direction", "desc"], timeout=25.0)
            fields[key] = max(int(_f(fields.get(key))), len(_data_list(res)))
    if _cfg(gcfg, "traders_enabled", True):
        for tag, key in (("smart_degen", "gmgn_smart_degen_count"),
                         ("renowned", "gmgn_renowned_count")):
            res = await _gmgn_json(
                ["token", "traders", "--chain", "sol", "--address", mint,
                 "--limit", str(int(_cfg(gcfg, "traders_limit", 20))),
                 "--tag", tag, "--order-by", "buy_volume_cur",
                 "--direction", "desc"], timeout=25.0)
            fields[key] = max(int(_f(fields.get(key))), len(_data_list(res)))
    if _cfg(gcfg, "kline_enabled", True):
        now = int(time.time())
        lookback = int(_cfg(gcfg, "kline_lookback_s", 3600))
        res = await _gmgn_json(
            ["market", "kline", "--chain", "sol", "--address", mint,
             "--resolution", str(_cfg(gcfg, "kline_resolution", "1m")),
             "--from", str(now - lookback), "--to", str(now)],
            timeout=25.0)
        fields.update(_kline_fields(res))
    fields.pop("_sources", None)
    return fields


# -------------------------------------------------------------------- Birdeye

BIRDEYE = "https://public-api.birdeye.so"
BIRDEYE_KEY = ""     # set from config at app startup; empty = channel disabled


def _bd_headers() -> dict:
    return {"X-API-KEY": BIRDEYE_KEY, "x-chain": "solana"}


def filter_gainers(items: list[dict]) -> list[str]:
    """Wallets with POSITIVE REALIZED PnL only. Birdeye's headline "pnl" is
    mostly unrealized mark-to-market — a bag-holder of an illiquid token can
    show +$300M while being down cash. Realized is the only claim our chain
    grader can confirm, so it's the only one worth nominating."""
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("address"):
            continue
        if _f(it.get("realized_pnl")) <= 0:
            continue
        trades = int(_f(it.get("trade_count")))
        if not 5 <= trades <= 5000:        # too few = luck, too many = MEV bot
            continue
        out.append(it["address"])
    return out


async def birdeye_gainers(limit: int = 10) -> list[str]:
    """Chain-wide weekly top gainers — birdeye's nomination, our verification."""
    if not BIRDEYE_KEY:
        return []
    res = await HTTP.get_json(
        f"{BIRDEYE}/trader/gainers-losers?type=1W&sort_by=PnL&sort_type=desc"
        f"&offset=0&limit={limit}", headers=_bd_headers(), tries=1)
    return filter_gainers(((res or {}).get("data") or {}).get("items") or [])


async def birdeye_top_traders(mint: str, limit: int = 10) -> list[str]:
    """Top traders on one token by volume over 24h."""
    if not BIRDEYE_KEY:
        return []
    res = await HTTP.get_json(
        f"{BIRDEYE}/defi/v2/tokens/top_traders?address={mint}&time_frame=24h"
        f"&sort_type=desc&sort_by=volume&offset=0&limit={limit}",
        headers=_bd_headers(), tries=1)
    items = ((res or {}).get("data") or {}).get("items") or []
    return [it["owner"] for it in items
            if isinstance(it, dict) and it.get("owner")]


# ------------------------------------------------------------------- RugCheck

async def rug_summary(mint: str) -> dict | None:
    res = await HTTP.get_json(f"{RUG}/tokens/{mint}/report/summary")
    if not isinstance(res, dict):
        return None
    score = res.get("score_normalised")
    if score is None:
        score = min(100.0, _f(res.get("score")) / 100.0)
    risks = [r.get("name") for r in res.get("risks") or [] if r.get("name")]
    return {"score": _f(score), "risks": risks}


# -------------------------------------------------------------------- Jupiter

def _trim_jup_price_cache() -> None:
    extra = len(_jup_price_cache) - JUP_PRICE_CACHE_MAX
    if extra > 0:
        for mint, _row in sorted(_jup_price_cache.items(),
                                 key=lambda item: item[1][1])[:extra]:
            _jup_price_cache.pop(mint, None)
    extra = len(_jup_price_miss_cache) - JUP_PRICE_CACHE_MAX
    if extra > 0:
        for mint, _at in sorted(_jup_price_miss_cache.items(),
                                key=lambda item: item[1])[:extra]:
            _jup_price_miss_cache.pop(mint, None)


def _valid_jupiter_price(row, observed_at: float,
                         fresh: bool = True) -> PriceMark | None:
    """Validate and retain the useful fields from one Price V3 row."""
    if not isinstance(row, dict):
        return None
    try:
        price = float(row.get("usdPrice"))
    except (TypeError, ValueError):
        return None
    if price <= 0 or not math.isfinite(price):
        return None
    try:
        liquidity = float(row.get("liquidity"))
    except (TypeError, ValueError):
        liquidity = None
    if liquidity is not None and (liquidity < 0 or not math.isfinite(liquidity)):
        liquidity = None
    decimals = row.get("decimals")
    if (not isinstance(decimals, int) or isinstance(decimals, bool)
            or not 0 <= decimals <= 18):
        decimals = None
    block_id = row.get("blockId")
    if (not isinstance(block_id, int) or isinstance(block_id, bool)
            or block_id < 0):
        block_id = None
    created_at = row.get("createdAt")
    if not isinstance(created_at, str) or not created_at:
        created_at = None
    return PriceMark(price, "jupiter-price-v3", observed_at, fresh,
                     liquidity, decimals, block_id, created_at)


def _cache_jupiter_mark(mint: str, mark: PriceMark) -> None:
    _jup_price_cache[mint] = (
        mark.value, mark.observed_at, mark.liquidity_usd, mark.decimals,
        mark.block_id, mark.created_at)


def _cached_jupiter_mark(cached: tuple, *, fresh: bool = False
                         ) -> PriceMark | None:
    if not isinstance(cached, tuple) or len(cached) < 2:
        return None
    row = {"usdPrice": cached[0]}
    if len(cached) >= 6:
        row.update({"liquidity": cached[2], "decimals": cached[3],
                    "blockId": cached[4], "createdAt": cached[5]})
    return _valid_jupiter_price(row, float(cached[1]), fresh)


def jup_price_metadata(mint: str, max_age_s: float | None = None) -> dict:
    """Latest retained Price V3 metadata without changing float APIs."""
    cached = _jup_price_cache.get(mint)
    mark = _cached_jupiter_mark(cached) if cached else None
    if mark is None:
        return {}
    if max_age_s is not None and mark.age_s() > max(0.0, float(max_age_s)):
        return {}
    return {"price": mark.value, "observed_at": mark.observed_at,
            "liquidity_usd": mark.liquidity_usd,
            "decimals": mark.decimals, "block_id": mark.block_id,
            "created_at": mark.created_at}


async def jup_prices(mints: list[str], *, lane: str = DEVELOPER,
                     priority: str = "background") -> dict[str, float]:
    out: dict[str, float] = {}
    now = time.time()
    missing: list[str] = []
    for mint in dict.fromkeys(m for m in mints if m):
        cached = _jup_price_cache.get(mint)
        if (cached and JUP_PRICE_TTL_S > 0
                and now - cached[1] <= JUP_PRICE_TTL_S):
            out[mint] = cached[0]
        elif (JUP_PRICE_MISS_TTL_S > 0
              and now - _jup_price_miss_cache.get(mint, 0.0)
              <= JUP_PRICE_MISS_TTL_S):
            continue
        else:
            _jup_price_miss_cache.pop(mint, None)
            missing.append(mint)
    for i in range(0, len(missing), 50):
        batch = missing[i:i + 50]
        res = await _jup_get(f"/price/v3?ids={','.join(batch)}", lane=lane,
                             priority=priority, purpose="price")
        jupiter_meter.record("price", "ok" if res is not None else "failed")
        seen = set()
        for mint, row in (res or {}).items():
            if isinstance(row, dict):
                mark = _valid_jupiter_price(row, time.time())
                if mark is not None:
                    out[mint] = mark.value
                    _cache_jupiter_mark(mint, mark)
                    _emit_fresh_price(mint, mark, f"{lane}:{priority}")
                    _jup_price_miss_cache.pop(mint, None)
                    seen.add(mint)
        at = time.time()
        for mint in batch:
            if mint not in seen:
                _jup_price_miss_cache[mint] = at
    _trim_jup_price_cache()
    return out


async def jup_position_marks(mints: list[str], *,
                             priority: str = "position_mark",
                             now: float | None = None) -> dict[str, PriceMark]:
    """Fresh Price V3 marks for the whole open book, never cache-served.

    A missing or invalid item remains unknown.  If a prior valid observation
    exists it is returned with ``fresh=False`` and its original timestamp;
    callers can display it with an age, but must not treat it as a new mark.
    """
    requested = list(dict.fromkeys(m for m in mints if m))[:50]
    marks: dict[str, PriceMark] = {}
    observed = time.time() if now is None else float(now)
    seen: set[str] = set()
    for i in range(0, len(requested), 50):
        batch = requested[i:i + 50]
        res = await _jup_get(f"/price/v3?ids={','.join(batch)}",
                             lane=DEVELOPER, priority=priority,
                             purpose="price")
        jupiter_meter.record("price", "ok" if res is not None else "failed")
        for mint, row in (res or {}).items():
            if mint not in batch or not isinstance(row, dict):
                continue
            mark = _valid_jupiter_price(row, time.time() if now is None
                                        else observed)
            if mark is None:
                continue
            marks[mint] = mark
            _cache_jupiter_mark(mint, mark)
            _emit_fresh_price(mint, mark, f"{DEVELOPER}:{priority}")
            if mint == SOL_MINT:
                global _sol_price_cache, _sol_price_retry_at
                _sol_price_cache = (mark.value, mark.observed_at)
                _sol_price_retry_at = 0.0
            _jup_price_miss_cache.pop(mint, None)
            seen.add(mint)
        miss_at = time.time() if now is None else observed
        for mint in batch:
            if mint not in seen:
                _jup_price_miss_cache[mint] = miss_at
    for mint in requested:
        if mint in marks:
            continue
        cached = _jup_price_cache.get(mint)
        mark = _cached_jupiter_mark(cached) if cached else None
        if mark is not None:
            marks[mint] = mark
    _trim_jup_price_cache()
    return marks


async def jup_fresh_prices(mints: list[str], *, lane: str,
                           priority: str = "background") -> dict[str, float]:
    """Uncached Price V3 batches for one explicitly named organization."""
    requested = list(dict.fromkeys(m for m in mints if m))
    out: dict[str, float] = {}
    for i in range(0, len(requested), 50):
        batch = requested[i:i + 50]
        res = await _jup_get(f"/price/v3?ids={','.join(batch)}", lane=lane,
                             priority=priority, purpose="price")
        jupiter_meter.record("price", "ok" if res is not None else "failed")
        for mint, row in (res or {}).items():
            if mint not in batch or not isinstance(row, dict):
                continue
            mark = _valid_jupiter_price(row, time.time())
            if mark is None:
                continue
            out[mint] = mark.value
            _cache_jupiter_mark(mint, mark)
            _emit_fresh_price(mint, mark, f"{lane}:{priority}")
            _jup_price_miss_cache.pop(mint, None)
    _trim_jup_price_cache()
    return out


async def sol_price() -> float:
    global _sol_price_cache, _sol_price_retry_at
    now = time.time()
    price, at = _sol_price_cache
    if now - at < SOL_PRICE_TTL_S and price:
        return price
    if now < _sol_price_retry_at:
        return price
    if _JUPITER_SCHEDULER.has_key(FREE_CANDIDATES):
        lane, priority = FREE_CANDIDATES, "candidate_enrichment"
    elif _JUPITER_SCHEDULER.has_key(DEVELOPER):
        lane, priority = DEVELOPER, "urgent_position"
    else:
        lane, priority = DEVELOPER, "background"
    p = (await jup_prices(
        [SOL_MINT], lane=lane, priority=priority)).get(SOL_MINT, 0.0)
    if p:
        _sol_price_cache = (p, time.time())
        _sol_price_retry_at = 0.0
    else:
        _sol_price_retry_at = time.time() + max(0.0, SOL_PRICE_FAIL_RETRY_S)
    return p or price


async def jup_quote(in_mint: str, out_mint: str, amount_raw: int,
                    slippage_bps: int = 250, *,
                    lane: str = DEVELOPER,
                    priority: str = "normal_position",
                    outcome: dict | None = None) -> dict | None:
    """Return the quote dict, or `None` on any failure or no-route.

    Pass `outcome={}` to learn WHY `None` came back: a genuine no-route
    (`outcome["kind"] == "no_route"`) is a real "this token cannot be sold",
    while server_error / rate_limited / transport mean "Jupiter never decided"
    and callers MUST defer rather than book the position at $0. A 200 response
    without a positive integer `outAmount` is `bad_payload`, not a route
    decision."""
    res = await _jup_get(
        f"/swap/v1/quote?inputMint={in_mint}&outputMint={out_mint}"
        f"&amount={amount_raw}&slippageBps={slippage_bps}",
        lane=lane, priority=priority, purpose="quote", outcome=outcome)
    if res is not None:
        value = res.get("outAmount") if isinstance(res, dict) else None
        valid_amount = (
            isinstance(value, int) and not isinstance(value, bool)
            and 0 < value <= 2 ** 64 - 1
        ) or (
            isinstance(value, str) and len(value) <= 20
            and value.isascii() and value.isdigit()
            and 0 < int(value) <= 2 ** 64 - 1
        )
        if not valid_amount:
            if outcome is not None:
                outcome["kind"] = "bad_payload"
            res = None
    jupiter_meter.record("quote", "ok" if res is not None else "failed")
    return res


async def roundtrip_pct(mint: str, probe_sol: float = 0.05, *,
                        lane: str = DEVELOPER,
                        priority: str = "normal_position",
                        outcome: dict | None = None) -> float | None:
    """Honeypot probe using quotes only (nothing is traded, nothing is signed).

    Returns % of SOL retained after a hypothetical instant buy+sell.
    None = unknown (token not routable yet, or Jupiter never decided the
    sell leg: 429 / 5xx / transport / bad payload), 0 = you could buy but
    NOT sell — only the server's own `no_route` on the sell leg says so
    (audit-2026-09-21 Category 2 item 1: a rate-limited sell quote used
    to be booked as a fresh 0% and hard-rejected / force-closed the coin).
    Pass `outcome={}` to learn the sell leg's kind when None comes back.
    """
    lamports = int(probe_sol * 1e9)
    buy = await jup_quote(
        SOL_MINT, mint, lamports, lane=lane, priority=priority)
    out_amount = int(_f((buy or {}).get("outAmount")))
    if not out_amount:
        return None
    sell_outcome: dict = outcome if outcome is not None else {}
    sell = await jup_quote(
        mint, SOL_MINT, out_amount, lane=lane, priority=priority,
        outcome=sell_outcome)
    back = int(_f((sell or {}).get("outAmount")))
    if not back:
        return 0.0 if sell_outcome.get("kind") == "no_route" else None
    return 100.0 * back / lamports
