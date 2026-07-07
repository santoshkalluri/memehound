from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from .types import TransferEdge, WalletSeed


class GraphStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.path)
        self.con.row_factory = sqlite3.Row
        self.con.execute("pragma journal_mode=wal")
        self.con.execute("pragma synchronous=normal")
        self.con.execute("pragma busy_timeout=5000")
        self._ensure_schema()

    def close(self) -> None:
        self.con.close()

    def _ensure_schema(self) -> None:
        self.con.executescript(
            """
            create table if not exists wallet_nodes (
                address text primary key,
                label text,
                source text,
                first_seen real not null,
                last_seen real not null,
                depth integer,
                metadata_json text not null default '{}'
            );

            create table if not exists wallet_edges (
                edge_id text primary key,
                sig text not null,
                instruction_path text not null,
                slot integer,
                block_time integer,
                edge_type text not null,
                src text not null,
                dst text not null,
                asset text not null,
                amount real not null,
                raw_amount text,
                src_account text,
                dst_account text,
                source text not null,
                confidence real not null,
                is_relationship integer not null default 1,
                relationship_reason text not null default 'direct-transfer',
                payload_json text not null
            );

            create index if not exists idx_wallet_edges_src
                on wallet_edges(src, block_time);
            create index if not exists idx_wallet_edges_dst
                on wallet_edges(dst, block_time);

            create table if not exists token_accounts (
                account text primary key,
                owner text not null,
                mint text,
                amount real,
                program text,
                last_seen real not null
            );

            create table if not exists crawl_jobs (
                address text primary key,
                depth integer not null,
                kind text not null,
                owner text,
                status text not null,
                cursor_before text,
                updated_at real not null
            );

            create table if not exists crawl_runs (
                id integer primary key autoincrement,
                started_at real not null,
                finished_at real,
                seed_json text not null,
                stats_json text not null default '{}'
            );
            """
        )
        cols = {
            row["name"]
            for row in self.con.execute("pragma table_info(wallet_edges)")
        }
        if "is_relationship" not in cols:
            self.con.execute(
                "alter table wallet_edges add column "
                "is_relationship integer not null default 1"
            )
        if "relationship_reason" not in cols:
            self.con.execute(
                "alter table wallet_edges add column relationship_reason "
                "text not null default 'direct-transfer'"
            )
        self.con.commit()

    def start_run(self, seeds: list[str | WalletSeed]) -> int:
        seed_rows = [s.address if isinstance(s, WalletSeed) else s for s in seeds]
        cur = self.con.execute(
            "insert into crawl_runs(started_at, seed_json) values (?, ?)",
            (time.time(), json.dumps(seed_rows)),
        )
        self.con.commit()
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, stats: dict[str, Any]) -> None:
        self.con.execute(
            "update crawl_runs set finished_at=?, stats_json=? where id=?",
            (time.time(), json.dumps(stats, sort_keys=True), run_id),
        )
        self.con.commit()

    def upsert_node(
        self,
        address: str,
        *,
        label: str = "",
        source: str = "crawler",
        depth: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        self.con.execute(
            """
            insert into wallet_nodes(
                address, label, source, first_seen, last_seen, depth,
                metadata_json
            )
            values (?, ?, ?, ?, ?, ?, ?)
            on conflict(address) do update set
                label=coalesce(nullif(excluded.label, ''), wallet_nodes.label),
                source=coalesce(nullif(excluded.source, ''), wallet_nodes.source),
                last_seen=excluded.last_seen,
                depth=case
                    when wallet_nodes.depth is null then excluded.depth
                    when excluded.depth is null then wallet_nodes.depth
                    else min(wallet_nodes.depth, excluded.depth)
                end,
                metadata_json=case
                    when excluded.metadata_json != '{}' then excluded.metadata_json
                    else wallet_nodes.metadata_json
                end
            """,
            (
                address,
                label,
                source,
                now,
                now,
                depth,
                json.dumps(metadata or {}, sort_keys=True),
            ),
        )
        self.con.commit()

    def upsert_token_accounts(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        out: dict[str, str] = {}
        now = time.time()
        for row in rows:
            account = row.get("account")
            owner = row.get("owner")
            if not account or not owner:
                continue
            out[account] = owner
            self.con.execute(
                """
                insert into token_accounts(
                    account, owner, mint, amount, program, last_seen
                )
                values (?, ?, ?, ?, ?, ?)
                on conflict(account) do update set
                    owner=excluded.owner,
                    mint=excluded.mint,
                    amount=excluded.amount,
                    program=excluded.program,
                    last_seen=excluded.last_seen
                """,
                (
                    account,
                    owner,
                    row.get("mint"),
                    row.get("amount"),
                    row.get("program"),
                    now,
                ),
            )
        self.con.commit()
        return out

    def upsert_job(
        self,
        address: str,
        *,
        depth: int,
        kind: str,
        owner: str | None = None,
        status: str = "queued",
        cursor_before: str | None = None,
    ) -> None:
        self.con.execute(
            """
            insert into crawl_jobs(
                address, depth, kind, owner, status, cursor_before, updated_at
            )
            values (?, ?, ?, ?, ?, ?, ?)
            on conflict(address) do update set
                depth=min(crawl_jobs.depth, excluded.depth),
                kind=excluded.kind,
                owner=coalesce(excluded.owner, crawl_jobs.owner),
                status=excluded.status,
                cursor_before=coalesce(
                    excluded.cursor_before, crawl_jobs.cursor_before
                ),
                updated_at=excluded.updated_at
            """,
            (address, depth, kind, owner, status, cursor_before, time.time()),
        )
        self.con.commit()

    def upsert_edges(self, edges: list[TransferEdge]) -> int:
        inserted = 0
        for edge in edges:
            edge_id = "|".join((
                edge.sig,
                edge.instruction_path,
                edge.edge_type,
                edge.src,
                edge.dst,
                edge.asset,
                edge.src_account or "",
                edge.dst_account or "",
            ))
            cur = self.con.execute(
                """
                insert or ignore into wallet_edges(
                    edge_id, sig, instruction_path, slot, block_time, edge_type,
                    src, dst, asset, amount, raw_amount, src_account,
                    dst_account, source, confidence, is_relationship,
                    relationship_reason, payload_json
                )
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    edge_id,
                    edge.sig,
                    edge.instruction_path,
                    edge.slot,
                    edge.block_time,
                    edge.edge_type,
                    edge.src,
                    edge.dst,
                    edge.asset,
                    edge.amount,
                    None if edge.raw_amount is None else str(edge.raw_amount),
                    edge.src_account,
                    edge.dst_account,
                    edge.source,
                    edge.confidence,
                    1 if edge.is_relationship else 0,
                    edge.relationship_reason,
                    json.dumps(edge.as_dict(), sort_keys=True),
                ),
            )
            inserted += int(cur.rowcount or 0)
            self.upsert_node(edge.src, source="edge")
            self.upsert_node(edge.dst, source="edge")
        self.con.commit()
        return inserted

    def wallet_summary(
        self,
        address: str,
        limit: int = 20,
        *,
        relationships_only: bool = True,
    ) -> dict[str, Any]:
        edge_filter = "and is_relationship=1" if relationships_only else ""
        row = self.con.execute(
            f"""
            select
                sum(case when src=? then 1 else 0 end) as out_edges,
                sum(case when dst=? then 1 else 0 end) as in_edges,
                sum(case when src=? and asset='SOL' then amount else 0 end)
                    as total_out_sol,
                sum(case when dst=? and asset='SOL' then amount else 0 end)
                    as total_in_sol
            from wallet_edges
            where (src=? or dst=?)
            {edge_filter}
            """,
            (address, address, address, address, address, address),
        ).fetchone()
        neighbors = self.con.execute(
            f"""
            select neighbor, sum(edge_count) as edge_count,
                   sum(total_sol) as total_sol
            from (
                select dst as neighbor, count(*) as edge_count,
                       sum(case when asset='SOL' then amount else 0 end)
                           as total_sol
                from wallet_edges where src=? {edge_filter} group by dst
                union all
                select src as neighbor, count(*) as edge_count,
                       sum(case when asset='SOL' then amount else 0 end)
                           as total_sol
                from wallet_edges where dst=? {edge_filter} group by src
            )
            group by neighbor
            order by edge_count desc, abs(total_sol) desc
            limit ?
            """,
            (address, address, limit),
        ).fetchall()
        return {
            "address": address,
            "out_edges": int((row or {})["out_edges"] or 0),
            "in_edges": int((row or {})["in_edges"] or 0),
            "total_out_sol": float((row or {})["total_out_sol"] or 0.0),
            "total_in_sol": float((row or {})["total_in_sol"] or 0.0),
            "relationships_only": relationships_only,
            "neighbors": [
                {
                    "address": r["neighbor"],
                    "edge_count": int(r["edge_count"] or 0),
                    "total_sol": float(r["total_sol"] or 0.0),
                }
                for r in neighbors
            ],
        }

    def export_graph(
        self,
        path: str | Path,
        *,
        limit_edges: int = 10_000,
        relationships_only: bool = True,
    ) -> None:
        edge_filter = "where is_relationship=1" if relationships_only else ""
        edges = [
            dict(row)
            for row in self.con.execute(
                f"""
                select sig, instruction_path, slot, block_time, edge_type,
                       src, dst, asset, amount, raw_amount, src_account,
                       dst_account, source, confidence, is_relationship,
                       relationship_reason
                from wallet_edges
                {edge_filter}
                order by coalesce(block_time, 0) desc
                limit ?
                """,
                (limit_edges,),
            )
        ]
        node_addresses = sorted({e["src"] for e in edges} | {e["dst"] for e in edges})
        if node_addresses:
            placeholders = ",".join("?" for _ in node_addresses)
            nodes = [
                dict(row)
                for row in self.con.execute(
                    f"""
                    select * from wallet_nodes
                    where address in ({placeholders})
                    order by last_seen desc
                    """,
                    node_addresses,
                )
            ]
        else:
            nodes = []
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "relationships_only": relationships_only,
            "nodes": nodes,
            "edges": edges,
        }, indent=2))
