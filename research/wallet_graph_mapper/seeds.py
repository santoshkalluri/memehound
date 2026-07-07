from __future__ import annotations

import json
from pathlib import Path

from .types import WalletSeed


def _read_wallet_file(path: Path, source: str) -> list[WalletSeed]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    seeds: list[WalletSeed] = []
    for key, row in data.items():
        if not isinstance(row, dict):
            continue
        address = row.get("wallet") or key
        if not isinstance(address, str) or not address:
            continue
        try:
            score = float(row.get("net_sol") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        seeds.append(
            WalletSeed(
                address=address,
                source=source,
                label=str(row.get("label") or ""),
                score=score,
                metadata={
                    "closed_trades": row.get("closed_trades"),
                    "wins": row.get("wins"),
                    "win_rate": row.get("win_rate"),
                    "net_sol": row.get("net_sol"),
                    "via": row.get("via"),
                },
            )
        )
    return sorted(seeds, key=lambda s: s.score, reverse=True)


def load_memehound_wallet_seeds(
    data_dir: str | Path = "data",
    *,
    limit: int = 10,
) -> list[WalletSeed]:
    """Load real Memhound wallets, copy roster first, sensors second."""
    root = Path(data_dir)
    ordered = (
        _read_wallet_file(root / "tracked.json", "tracked")
        + _read_wallet_file(root / "sensors.json", "sensor")
    )
    seen: set[str] = set()
    out: list[WalletSeed] = []
    for seed in ordered:
        if seed.address in seen:
            continue
        seen.add(seed.address)
        out.append(seed)
        if len(out) >= limit:
            break
    return out
