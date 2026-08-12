"""Fail-closed health contract for GMGN watch-tier voting."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Iterable


class VoteFeedHealthState:
    """Transition-only alerts for the GMGN vote reader."""

    def __init__(self) -> None:
        self.problem: str | None = None

    @staticmethod
    def _problem_class(problem: str) -> str:
        for prefix in (
                "collector health stale",
                "collector wallets not covered",
                "collector coverage",
                "collector request failures",
                "collector membership violations",
                "reader error"):
            if problem.startswith(prefix):
                return prefix
        return problem

    def pause(self, problem: str) -> str | None:
        problem = str(problem)
        problem_class = self._problem_class(problem)
        if self.problem == problem_class:
            return None
        self.problem = problem_class
        return f"🟥 GMGN watch votes PAUSED: {problem}"

    def recovered(self) -> str | None:
        if self.problem is None:
            return None
        self.problem = None
        return "🟩 GMGN watch votes RECOVERED: collector and reader healthy"


class CrossFeedVoteDedupe:
    """Prefer chain truth while coalescing GMGN replays during overlap."""

    def __init__(self, retain_s: float = 180.0):
        self.retain_s = float(retain_s)
        self._seen: dict[tuple, tuple[float, str]] = {}

    @staticmethod
    def _key(*, sig: str, wallet: str, mint: str, side: str,
             ts: float) -> tuple:
        identity = (str(wallet), str(mint), str(side).upper())
        if sig:
            return ("sig", str(sig), *identity)
        return ("bucket", int(float(ts) // 60), *identity)

    def accept(self, *, source: str, sig: str, wallet: str, mint: str,
               side: str, ts: float, now: float) -> bool:
        cutoff = float(now) - self.retain_s
        if len(self._seen) > 10_000:
            self._seen = {
                key: value for key, value in self._seen.items()
                if value[0] >= cutoff}
        key = self._key(
            sig=sig, wallet=wallet, mint=mint, side=side, ts=ts)
        previous = self._seen.get(key)
        if source == "gmgn_feed":
            if previous is not None and previous[0] >= cutoff:
                return False
            self._seen[key] = (float(now), "gmgn_feed")
            return True
        # A later authoritative chain event upgrades an earlier GMGN vote.
        # Existing tracker signature dedupe remains authoritative for repeated
        # chain delivery, so this layer never suppresses a real chain event.
        self._seen[key] = (float(now), "chain")
        return True


def wallet_hash(wallets: Iterable[str]) -> str:
    return hashlib.sha256(
        "\0".join(str(wallet) for wallet in wallets).encode("utf-8")
    ).hexdigest()


def feed_silence_reason(*, last_event_at: float, now: float,
                        silent_s: float) -> str | None:
    """Return a loud-health reason once an otherwise-live feed stops moving."""
    values = (last_event_at, now, silent_s)
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool)
               and math.isfinite(float(value)) for value in values):
        return "collector event clock invalid"
    age = float(now) - float(last_event_at)
    if age < 0 or float(silent_s) <= 0:
        return "collector event clock invalid"
    if age > float(silent_s):
        return f"collector trade feed silent {age:.0f}s"
    return None


def health_reason(path: str | Path, wallets: Iterable[str], *, now: float,
                  stale_s: float) -> str | None:
    """Return why voting must pause, or None for exact fresh full coverage."""
    expected = list(wallets)
    if not expected:
        return "wallet export empty"
    try:
        health = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return "collector health unreadable"
    try:
        generated = float(health["generated_at_ms"]) / 1000.0
    except (KeyError, TypeError, ValueError, OverflowError):
        return "collector health timestamp invalid"
    if not math.isfinite(generated) or generated <= 0 or generated > now + 5:
        return "collector health timestamp invalid"
    age = now - generated
    if age > stale_s:
        return f"collector health stale {age:.0f}s"
    if (health.get("wallet_count") != len(expected)
            or health.get("wallet_hash") != wallet_hash(expected)):
        return "collector membership mismatch"
    never = health.get("wallets_never_covered")
    if type(never) is not int or never != 0:
        return f"collector wallets not covered: {never!r}"
    if health.get("coverage_status") != "ok":
        return f"collector coverage {health.get('coverage_status')!r}"
    failures = health.get("request_failures")
    if type(failures) is not int or failures != 0:
        return f"collector request failures: {failures!r}"
    violations = health.get("membership_violations")
    if type(violations) is not int or violations != 0:
        return f"collector membership violations: {violations!r}"
    return None
