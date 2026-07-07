from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .types import TransferEdge

LAMPORTS_PER_SOL = 1_000_000_000
SOL_ASSET = "SOL"
UNKNOWN_TOKEN = "UNKNOWN_TOKEN"
TOKEN_PROGRAMS = {"spl-token", "spl-token-2022"}
ASSOCIATED_TOKEN_PROGRAM = "spl-associated-token-account"
TOKEN_PROGRAM_IDS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
}


def _account_keys(tx: dict[str, Any]) -> list[str]:
    msg = ((tx.get("transaction") or {}).get("message") or {})
    keys = []
    for item in msg.get("accountKeys") or []:
        keys.append(item.get("pubkey") if isinstance(item, dict) else item)
    return [k for k in keys if isinstance(k, str)]


def _signature(tx: dict[str, Any]) -> str:
    sigs = ((tx.get("transaction") or {}).get("signatures") or [])
    return sigs[0] if sigs else ""


def _iter_instructions(tx: dict[str, Any]) -> Iterable[tuple[str, dict[str, Any]]]:
    msg = ((tx.get("transaction") or {}).get("message") or {})
    for idx, ix in enumerate(msg.get("instructions") or []):
        if isinstance(ix, dict):
            yield str(idx), ix
    meta = tx.get("meta") or {}
    for group in meta.get("innerInstructions") or []:
        parent = group.get("index")
        for idx, ix in enumerate(group.get("instructions") or []):
            if isinstance(ix, dict):
                yield f"{parent}.{idx}", ix


def _token_account_maps(
    tx: dict[str, Any],
    token_account_owners: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, int]]:
    owners = dict(token_account_owners or {})
    mints: dict[str, str] = {}
    decimals: dict[str, int] = {}
    keys = _account_keys(tx)
    meta = tx.get("meta") or {}
    for row in (meta.get("preTokenBalances") or []) + (
        meta.get("postTokenBalances") or []
    ):
        try:
            account = keys[int(row["accountIndex"])]
        except (IndexError, KeyError, TypeError, ValueError):
            continue
        owner = row.get("owner")
        mint = row.get("mint")
        if isinstance(owner, str):
            owners[account] = owner
        if isinstance(mint, str):
            mints[account] = mint
        try:
            decimals[account] = int((row.get("uiTokenAmount") or {}).get("decimals"))
        except (TypeError, ValueError):
            pass
    for _, ix in _iter_instructions(tx):
        parsed = ix.get("parsed")
        if not isinstance(parsed, dict):
            continue
        info = parsed.get("info") or {}
        typ = parsed.get("type")
        program = ix.get("program")
        account = info.get("account")
        if not isinstance(account, str):
            continue
        if program == ASSOCIATED_TOKEN_PROGRAM and typ in {
            "create",
            "createIdempotent",
        }:
            wallet = info.get("wallet")
            mint = info.get("mint")
            if isinstance(wallet, str):
                owners[account] = wallet
            if isinstance(mint, str):
                mints[account] = mint
        elif program in TOKEN_PROGRAMS and typ in {
            "initializeAccount",
            "initializeAccount2",
            "initializeAccount3",
            "closeAccount",
        }:
            owner = info.get("owner")
            mint = info.get("mint")
            if isinstance(owner, str):
                owners[account] = owner
            if isinstance(mint, str):
                mints[account] = mint
    return owners, mints, decimals


def _ui_token_amount(info: dict[str, Any], decimals: int | None) -> tuple[float, Any]:
    token_amount = info.get("tokenAmount")
    if isinstance(token_amount, dict):
        raw = token_amount.get("amount")
        ui_str = token_amount.get("uiAmountString")
        if ui_str is not None:
            return float(ui_str), raw
        ui = token_amount.get("uiAmount")
        if ui is not None:
            return float(ui), raw
        try:
            dec = int(token_amount.get("decimals"))
            return int(raw) / 10 ** dec, raw
        except (TypeError, ValueError):
            return 0.0, raw

    raw = info.get("amount")
    if raw is None:
        return 0.0, None
    try:
        raw_int = int(raw)
    except (TypeError, ValueError):
        return 0.0, raw
    if decimals is None:
        return float(raw_int), raw
    return raw_int / 10 ** decimals, raw


def _system_edge(
    tx: dict[str, Any],
    path: str,
    parsed: dict[str, Any],
) -> TransferEdge | None:
    typ = parsed.get("type")
    info = parsed.get("info") or {}
    if typ == "transfer":
        src = info.get("source")
        dst = info.get("destination")
    elif typ == "createAccount":
        if info.get("owner") in TOKEN_PROGRAM_IDS:
            return None
        src = info.get("source")
        dst = info.get("newAccount")
    else:
        return None
    try:
        lamports = int(info.get("lamports"))
    except (TypeError, ValueError):
        return None
    if not src or not dst or lamports <= 0:
        return None
    return TransferEdge(
        sig=_signature(tx),
        slot=tx.get("slot"),
        block_time=tx.get("blockTime"),
        instruction_path=path,
        edge_type=f"system:{typ}",
        src=src,
        dst=dst,
        asset=SOL_ASSET,
        amount=lamports / LAMPORTS_PER_SOL,
        raw_amount=lamports,
        source="jsonParsed",
        is_relationship="." not in path,
        relationship_reason=(
            "direct-sol-transfer"
            if "." not in path
            else "program-mediated-sol-flow"
        ),
    )


def _token_edge(
    tx: dict[str, Any],
    path: str,
    parsed: dict[str, Any],
    owners: dict[str, str],
    mints: dict[str, str],
    decimals: dict[str, int],
) -> TransferEdge | None:
    typ = parsed.get("type")
    if typ not in {"transfer", "transferChecked"}:
        return None
    info = parsed.get("info") or {}
    src_account = info.get("source")
    dst_account = info.get("destination")
    if not src_account or not dst_account:
        return None
    mint = info.get("mint") or mints.get(src_account) or mints.get(dst_account)
    amount, raw = _ui_token_amount(
        info,
        decimals.get(src_account) or decimals.get(dst_account),
    )
    if amount <= 0:
        return None
    src = owners.get(src_account) or info.get("authority") or src_account
    dst = owners.get(dst_account) or info.get("destinationOwner") or dst_account
    is_relationship = "." not in path
    return TransferEdge(
        sig=_signature(tx),
        slot=tx.get("slot"),
        block_time=tx.get("blockTime"),
        instruction_path=path,
        edge_type=f"token:{typ}",
        src=src,
        dst=dst,
        asset=mint or UNKNOWN_TOKEN,
        amount=amount,
        raw_amount=raw,
        source="jsonParsed",
        src_account=src_account,
        dst_account=dst_account,
        confidence=1.0 if src in owners.values() and dst in owners.values() else 0.7,
        is_relationship=is_relationship,
        relationship_reason=(
            "direct-token-transfer"
            if is_relationship
            else "program-mediated-token-flow"
        ),
    )


def extract_transfer_edges(
    tx: dict[str, Any] | None,
    token_account_owners: dict[str, str] | None = None,
) -> list[TransferEdge]:
    """Extract wallet-to-wallet SOL/SPL transfer edges from a parsed tx.

    This intentionally reads explicit parsed transfer instructions. It does not
    try to infer swaps or ownership from price movement; that belongs in the
    trading parser, not in this lineage mapper.
    """
    if not isinstance(tx, dict):
        return []
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []

    owners, mints, decimals = _token_account_maps(tx, token_account_owners)
    edges: list[TransferEdge] = []
    for path, ix in _iter_instructions(tx):
        parsed = ix.get("parsed")
        if not isinstance(parsed, dict):
            continue
        program = ix.get("program")
        if program == "system":
            edge = _system_edge(tx, path, parsed)
        elif program in TOKEN_PROGRAMS:
            edge = _token_edge(tx, path, parsed, owners, mints, decimals)
        else:
            edge = None
        if edge is not None and edge.src != edge.dst:
            edges.append(edge)
    return edges
