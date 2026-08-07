"""Resumable GMGN backfill for historical shadow checkpoint outcomes."""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Awaitable, Callable

from . import sources as S
from .shadow_outcomes import (
    CHECKPOINTS,
    PRICED,
    UNKNOWN,
    normalize_mark,
    set_outcome,
)


CHECKPOINT_MAX_DISTANCE_S = 180.0
QUALITY_SCORE_MIN = 75.0
QUALITY_SAFETY_MIN = 80.0
QUALITY_LIQ_MIN = 15_000.0


def _finite_number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive_number(value) -> float | None:
    number = _finite_number(value)
    return number if number is not None and number > 0 else None


def closest_close(
    candles: list[dict], target_s: float, max_distance_s: float = 180,
) -> float | None:
    """Return the nearest valid close, preferring the earlier candle on ties."""
    target = _finite_number(target_s)
    distance_limit = _finite_number(max_distance_s)
    if target is None or distance_limit is None or distance_limit < 0:
        return None

    best: tuple[float, float, float] | None = None
    if not isinstance(candles, list):
        return None
    for candle in candles:
        if not isinstance(candle, dict):
            continue
        timestamp = _finite_number(candle.get("time"))
        close = _positive_number(candle.get("close"))
        if timestamp is None or close is None:
            continue
        if timestamp > 10_000_000_000:
            timestamp /= 1000.0
        distance = abs(timestamp - target)
        if distance > distance_limit:
            continue
        candidate = (distance, timestamp, close)
        if best is None or candidate < best:
            best = candidate
    return None if best is None else best[2]


def backfill_mark(mark: dict, candles: list[dict]) -> dict:
    """Return a normalized derived mark without changing the source mark."""
    original_p0 = _positive_number(mark.get("p0"))
    if original_p0 is None:
        raise ValueError("p0 must be a positive finite number")
    t0 = _positive_number(mark.get("t0"))
    if t0 is None:
        raise ValueError("t0 must be a positive finite number")
    row = normalize_mark(copy.deepcopy(mark))
    gmgn_p0 = closest_close(candles, t0)
    for key, delay in CHECKPOINTS.items():
        meta = row["outcomes"][key]
        if meta["status"] == PRICED:
            meta.update({
                "source": "legacy-positive",
                "entry_price": original_p0,
                "entry_source": "original-mark",
            })
            continue
        price = closest_close(candles, t0 + delay)
        if price is None:
            set_outcome(
                row,
                key,
                UNKNOWN,
                source="gmgn-kline-1m",
                reason="no-nearby-candle",
            )
        else:
            set_outcome(
                row, key, PRICED, price=price, source="gmgn-kline-1m",
            )
        row["outcomes"][key]["entry_price"] = gmgn_p0 or original_p0
        row["outcomes"][key]["entry_source"] = (
            "gmgn-kline-1m" if gmgn_p0
            else "original-mark-mixed-provider"
        )
    return row


def mark_id(mark: dict, source_index: int) -> str:
    return (
        f"{source_index}:{mark.get('mint', '')}:"
        f"{float(mark.get('t0') or 0):.3f}:{mark.get('kind', '')}"
    )


async def gmgn_candles(mark: dict) -> list[dict] | None:
    start = int(float(mark["t0"]) - 180)
    end = int(float(mark["t0"]) + 14400 + 180)
    result = await S._gmgn_json([
        "market", "kline", "--chain", "sol", "--address", mark["mint"],
        "--resolution", "1m", "--from", str(start), "--to", str(end),
    ], timeout=25.0)
    if result is None:
        return None
    if isinstance(result, dict):
        rows = result.get("list", [])
    else:
        rows = result
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _load_next_index(state: Path) -> int:
    try:
        payload = json.loads(state.read_text(encoding="utf-8"))
        value = payload.get("next_index") if isinstance(payload, dict) else 0
    except (OSError, json.JSONDecodeError):
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _validate_distinct_paths(source: Path, output: Path, state: Path) -> None:
    named_paths = (("source", source), ("output", output), ("state", state))
    normalized = {
        name: path.expanduser().resolve(strict=False)
        for name, path in named_paths
    }
    for index, (left_name, left) in enumerate(named_paths):
        for right_name, right in named_paths[index + 1:]:
            aliases = normalized[left_name] == normalized[right_name]
            if not aliases:
                try:
                    aliases = left.samefile(right)
                except FileNotFoundError:
                    aliases = False
            if aliases:
                raise ValueError(
                    "source, output, and state paths must be distinct: "
                    f"{left_name} aliases {right_name}"
                )


def _load_existing_ids(output: Path) -> set[str]:
    try:
        lines = output.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return set()
    existing = set()
    for line in lines:
        try:
            row = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(row, dict) and isinstance(row.get("mark_id"), str):
            existing.add(row["mark_id"])
    return existing


def _write_state(state: Path, next_index: int) -> None:
    state.parent.mkdir(parents=True, exist_ok=True)
    temp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state.parent,
            prefix=f".{state.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_name = handle.name
            json.dump({"next_index": next_index}, handle, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, state)
    finally:
        if temp_name:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def _valid_mark(mark: object) -> bool:
    if not isinstance(mark, dict):
        return False
    mint = mark.get("mint")
    return (
        isinstance(mint, str)
        and bool(mint)
        and _positive_number(mark.get("p0")) is not None
        and _positive_number(mark.get("t0")) is not None
    )


def _quality_mark(mark: dict) -> bool:
    fields = mark.get("f")
    if not isinstance(fields, dict):
        return False
    score = _finite_number(fields.get("score"))
    safety = _finite_number(fields.get("safety"))
    liquidity = _finite_number(fields.get("liq"))
    return (
        score is not None
        and safety is not None
        and liquidity is not None
        and score >= QUALITY_SCORE_MIN
        and safety >= QUALITY_SAFETY_MIN
        and liquidity >= QUALITY_LIQ_MIN
    )


async def run_backfill(
    source: Path,
    output: Path,
    state: Path,
    *,
    provider: Callable[[dict], Awaitable[list[dict] | None]] = gmgn_candles,
    quality_only: bool = False,
    limit: int | None = None,
) -> int:
    """Append derived rows and checkpoint progress without changing source."""
    source = Path(source)
    output = Path(output)
    state = Path(state)
    _validate_distinct_paths(source, output, state)
    source_lines = source.read_text(encoding="utf-8").splitlines()
    existing_ids = _load_existing_ids(output)
    next_index = _load_next_index(state)
    appended = 0

    if limit is not None and limit <= 0:
        return 0

    for source_index in range(next_index, len(source_lines)):
        line = source_lines[source_index]
        try:
            mark = json.loads(line)
        except json.JSONDecodeError:
            _write_state(state, source_index + 1)
            continue
        if not _valid_mark(mark):
            _write_state(state, source_index + 1)
            continue
        if mark.get("kind") != "convergence-sensor-only":
            _write_state(state, source_index + 1)
            continue
        if quality_only and not _quality_mark(mark):
            _write_state(state, source_index + 1)
            continue

        decision_id = mark_id(mark, source_index)
        if decision_id in existing_ids:
            _write_state(state, source_index + 1)
            continue

        candles = await provider(mark)
        if candles is None:
            break
        derived = backfill_mark(mark, candles)
        derived["mark_id"] = decision_id
        output.parent.mkdir(parents=True, exist_ok=True)
        needs_newline = output.exists() and output.stat().st_size > 0
        if needs_newline:
            with output.open("rb") as current:
                current.seek(-1, os.SEEK_END)
                needs_newline = current.read(1) != b"\n"
        with output.open("ab") as handle:
            if needs_newline:
                handle.write(b"\n")
            encoded = json.dumps(derived, separators=(",", ":")).encode("utf-8")
            handle.write(encoded + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        existing_ids.add(decision_id)
        _write_state(state, source_index + 1)
        appended += 1
        if limit is not None and appended >= limit:
            break
    return appended


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Backfill historical shadow checkpoints from GMGN klines.",
    )
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--quality-only", action="store_true")
    parser.add_argument("--limit", type=int)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    asyncio.run(run_backfill(
        args.source,
        args.output,
        args.state,
        quality_only=args.quality_only,
        limit=args.limit,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
