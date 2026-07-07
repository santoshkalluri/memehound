from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable

from .extractor import extract_transfer_edges
from .store import GraphStore
from .types import WalletSeed


@dataclass(frozen=True)
class CrawlerConfig:
    max_depth: int = 1
    sig_limit: int = 20
    tx_batch_size: int = 10
    max_pages_per_address: int = 1
    max_wallets: int = 25
    max_jobs: int = 100
    max_token_accounts_per_wallet: int = 20
    request_pause_s: float = 0.0
    crawl_token_accounts: bool = True
    enqueue_token_accounts: bool = True


class WalletGraphCrawler:
    def __init__(self, rpc: Any, store: GraphStore, config: CrawlerConfig):
        self.rpc = rpc
        self.store = store
        self.config = config
        self._token_account_owners: dict[str, str] = {}

    def _seed_address(self, seed: str | WalletSeed) -> str:
        return seed.address if isinstance(seed, WalletSeed) else seed

    def _seed_label(self, seed: str | WalletSeed) -> str:
        return seed.label if isinstance(seed, WalletSeed) else ""

    def _seed_source(self, seed: str | WalletSeed) -> str:
        return seed.source if isinstance(seed, WalletSeed) else "manual"

    async def crawl(self, seeds: Iterable[str | WalletSeed]) -> dict[str, Any]:
        seed_list = list(seeds)
        run_id = self.store.start_run(seed_list)
        queue: deque[tuple[str, int, str, str | None]] = deque()
        queued: set[str] = set()
        processed: set[str] = set()
        wallet_nodes: set[str] = set()
        stats: dict[str, Any] = {
            "wallets_seen": 0,
            "jobs_processed": 0,
            "signatures_seen": 0,
            "transactions_seen": 0,
            "edges_saved": 0,
            "relationship_edges_seen": 0,
            "token_accounts_seen": 0,
            "token_accounts_queued": 0,
            "run_id": run_id,
        }

        for seed in seed_list:
            address = self._seed_address(seed)
            queue.append((address, 0, "wallet", None))
            queued.add(address)
            self.store.upsert_node(
                address,
                label=self._seed_label(seed),
                source=self._seed_source(seed),
                depth=0,
                metadata=seed.metadata if isinstance(seed, WalletSeed) else None,
            )
            self.store.upsert_job(address, depth=0, kind="wallet")

        while (
            queue
            and len(wallet_nodes) < self.config.max_wallets
            and stats["jobs_processed"] < self.config.max_jobs
        ):
            address, depth, kind, owner = queue.popleft()
            if address in processed:
                continue
            processed.add(address)
            self.store.upsert_job(
                address,
                depth=depth,
                kind=kind,
                owner=owner,
                status="running",
            )
            if kind == "wallet":
                wallet_nodes.add(address)
                self.store.upsert_node(address, source="crawl", depth=depth)

            if kind == "wallet" and self.config.crawl_token_accounts:
                token_rows = await self.rpc.token_accounts_by_owner(address)
                stats["token_accounts_seen"] += len(token_rows)
                self._token_account_owners.update(
                    self.store.upsert_token_accounts(token_rows)
                )
                if self.config.enqueue_token_accounts:
                    for row in token_rows[:self.config.max_token_accounts_per_wallet]:
                        account = row.get("account")
                        if account and account not in queued:
                            queued.add(account)
                            stats["token_accounts_queued"] += 1
                            queue.append((account, depth, "token_account", address))
                            self.store.upsert_job(
                                account,
                                depth=depth,
                                kind="token_account",
                                owner=address,
                            )
                if self.config.request_pause_s > 0:
                    await asyncio.sleep(self.config.request_pause_s)

            all_edges = []
            cursor = None
            pages = max(1, self.config.max_pages_per_address)
            for _ in range(pages):
                sig_rows = await self.rpc.signatures(
                    address,
                    limit=self.config.sig_limit,
                    before=cursor,
                )
                sigs = [
                    row.get("signature")
                    for row in sig_rows
                    if isinstance(row, dict) and row.get("signature")
                ]
                stats["signatures_seen"] += len(sigs)
                if not sigs:
                    break
                cursor = sigs[-1]
                if self.config.request_pause_s > 0:
                    await asyncio.sleep(self.config.request_pause_s)
                txs = await self.rpc.transactions(
                    sigs,
                    chunk_size=self.config.tx_batch_size,
                )
                stats["transactions_seen"] += len([tx for tx in txs if tx])
                for tx in txs:
                    all_edges.extend(
                        extract_transfer_edges(tx, self._token_account_owners)
                    )
                if len(sigs) < self.config.sig_limit:
                    break

            stats["relationship_edges_seen"] += len([
                edge for edge in all_edges if edge.is_relationship
            ])
            stats["edges_saved"] += self.store.upsert_edges(all_edges)
            stats["jobs_processed"] += 1

            if kind == "wallet" and depth < self.config.max_depth:
                for edge in all_edges:
                    if not edge.is_relationship:
                        continue
                    for next_address in (edge.src, edge.dst):
                        if next_address in queued or next_address == address:
                            continue
                        if len(wallet_nodes) + len(queue) >= self.config.max_wallets:
                            break
                        queued.add(next_address)
                        queue.append((next_address, depth + 1, "wallet", None))
                        self.store.upsert_job(
                            next_address,
                            depth=depth + 1,
                            kind="wallet",
                        )

            self.store.upsert_job(
                address,
                depth=depth,
                kind=kind,
                owner=owner,
                status="done",
                cursor_before=cursor,
            )

        stats["wallets_seen"] = len(wallet_nodes)
        self.store.finish_run(run_id, stats)
        return stats
