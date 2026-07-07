from __future__ import annotations

from pathlib import Path

from .store import GraphStore


def build_wallet_report(
    store: GraphStore,
    seeds: list[str],
    *,
    neighbor_limit: int = 10,
) -> str:
    lines: list[str] = [
        "# Wallet Graph Report",
        "",
        "This report shows direct wallet relationships by default. Raw counts "
        "include program-mediated token flows for audit/debugging.",
        "",
    ]
    total_relationship_edges = store.con.execute(
        "select count(*) from wallet_edges where is_relationship=1"
    ).fetchone()[0]
    total_raw_edges = store.con.execute(
        "select count(*) from wallet_edges"
    ).fetchone()[0]
    total_nodes = store.con.execute(
        "select count(*) from wallet_nodes"
    ).fetchone()[0]
    lines.extend([
        "## Totals",
        "",
        f"- Nodes: {total_nodes}",
        f"- Relationship edges: {total_relationship_edges}",
        f"- Raw edges: {total_raw_edges}",
        "",
        "## Seed Wallets",
        "",
    ])
    for seed in seeds:
        rel = store.wallet_summary(seed, limit=neighbor_limit)
        raw = store.wallet_summary(
            seed,
            limit=neighbor_limit,
            relationships_only=False,
        )
        lines.extend([
            f"### `{seed}`",
            "",
            f"- Relationship edges: {rel['out_edges']} out / {rel['in_edges']} in",
            f"- Raw edges: {raw['out_edges']} out / {raw['in_edges']} in",
            f"- SOL moved directly: {rel['total_out_sol']:.6f} out / "
            f"{rel['total_in_sol']:.6f} in",
            "",
        ])
        if rel["neighbors"]:
            lines.append("| Neighbor | Edges | SOL |")
            lines.append("| --- | ---: | ---: |")
            for row in rel["neighbors"]:
                lines.append(
                    f"| `{row['address']}` | {row['edge_count']} | "
                    f"{row['total_sol']:.6f} |"
                )
            lines.append("")
        else:
            lines.extend(["No direct relationship neighbors found.", ""])
    return "\n".join(lines).rstrip() + "\n"


def write_wallet_report(
    store: GraphStore,
    seeds: list[str],
    path: str | Path,
    *,
    neighbor_limit: int = 10,
) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_wallet_report(
        store,
        seeds,
        neighbor_limit=neighbor_limit,
    ))
