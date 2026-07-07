from __future__ import annotations

from typing import Any

from .extractor import extract_transfer_edges
from .store import GraphStore
from .types import TransferEdge


def _edge_key(row: dict[str, Any] | TransferEdge) -> tuple:
    if isinstance(row, TransferEdge):
        return (
            row.sig,
            row.instruction_path,
            row.edge_type,
            row.src,
            row.dst,
            row.asset,
            round(float(row.amount), 12),
            row.src_account or "",
            row.dst_account or "",
            bool(row.is_relationship),
        )
    return (
        row["sig"],
        row["instruction_path"],
        row["edge_type"],
        row["src"],
        row["dst"],
        row["asset"],
        round(float(row["amount"]), 12),
        row.get("src_account") or "",
        row.get("dst_account") or "",
        bool(row.get("is_relationship")),
    )


def _row_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "sig": row["sig"],
        "instruction_path": row["instruction_path"],
        "edge_type": row["edge_type"],
        "src": row["src"],
        "dst": row["dst"],
        "asset": row["asset"],
        "amount": float(row["amount"]),
        "src_account": row.get("src_account"),
        "dst_account": row.get("dst_account"),
        "is_relationship": bool(row.get("is_relationship")),
        "relationship_reason": row.get("relationship_reason"),
    }


def _edge_payload(edge: TransferEdge) -> dict[str, Any]:
    data = edge.as_dict()
    data["is_relationship"] = bool(data["is_relationship"])
    return data


async def validate_db_edges(
    store: GraphStore,
    rpc,
    *,
    relationships_only: bool = True,
    chunk_size: int = 1,
    sample_limit: int = 20,
) -> dict[str, Any]:
    """Refetch stored signatures and compare DB edges to fresh extraction."""
    where = "where is_relationship=1" if relationships_only else ""
    rows = [
        dict(row)
        for row in store.con.execute(
            f"""
            select sig, instruction_path, edge_type, src, dst, asset, amount,
                   src_account, dst_account, is_relationship,
                   relationship_reason
            from wallet_edges
            {where}
            order by sig, instruction_path, edge_type
            """
        )
    ]
    token_owner_map = {
        row["account"]: row["owner"]
        for row in store.con.execute("select account, owner from token_accounts")
    }
    sigs = sorted({row["sig"] for row in rows})
    txs = await rpc.transactions(sigs, chunk_size=chunk_size)
    fresh_edges: list[TransferEdge] = []
    fetch_misses: list[str] = []
    for sig, tx in zip(sigs, txs):
        if not tx:
            fetch_misses.append(sig)
            continue
        for edge in extract_transfer_edges(tx, token_owner_map):
            if relationships_only and not edge.is_relationship:
                continue
            fresh_edges.append(edge)

    stored_by_key = {_edge_key(row): row for row in rows}
    fresh_by_key = {_edge_key(edge): edge for edge in fresh_edges}
    stored_keys = set(stored_by_key)
    fresh_keys = set(fresh_by_key)
    missing = [stored_by_key[key] for key in sorted(stored_keys - fresh_keys)]
    extra = [fresh_by_key[key] for key in sorted(fresh_keys - stored_keys)]
    return {
        "relationships_only": relationships_only,
        "stored_edges": len(rows),
        "unique_sigs": len(sigs),
        "fresh_edges": len(fresh_edges),
        "matched_edges": len(stored_keys & fresh_keys),
        "missing_edges": len(missing),
        "extra_edges": len(extra),
        "fetch_misses": fetch_misses,
        "missing": [_row_payload(row) for row in missing[:sample_limit]],
        "extra": [_edge_payload(edge) for edge in extra[:sample_limit]],
    }
