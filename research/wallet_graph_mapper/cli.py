from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from .crawler import CrawlerConfig, WalletGraphCrawler
from .report import write_wallet_report
from .rpc_free import FREE_PUBLIC_RPC, FreeSolanaRpc
from .seeds import load_memehound_wallet_seeds
from .store import GraphStore
from .validator import validate_db_edges


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Research-only Solana wallet transfer graph crawler."
    )
    p.add_argument("--wallet", action="append", default=[],
                   help="Seed wallet. Can be repeated.")
    p.add_argument("--from-memehound", action="store_true",
                   help="Use data/tracked.json and data/sensors.json seeds.")
    p.add_argument("--seed-count", type=int, default=3)
    p.add_argument("--data-dir", default="data")
    p.add_argument("--db", default="data/research/wallet_graph_mapper.db")
    p.add_argument("--json-out", default="")
    p.add_argument("--report-out", default="")
    p.add_argument("--max-depth", type=int, default=1)
    p.add_argument("--sig-limit", type=int, default=10)
    p.add_argument("--tx-batch-size", type=int, default=5)
    p.add_argument("--max-pages-per-address", type=int, default=1)
    p.add_argument("--max-wallets", type=int, default=12)
    p.add_argument("--max-jobs", type=int, default=50)
    p.add_argument("--max-token-accounts-per-wallet", type=int, default=10)
    p.add_argument("--request-pause-s", type=float, default=0.45)
    p.add_argument("--rpc-url", default=FREE_PUBLIC_RPC)
    p.add_argument("--no-token-accounts", action="store_true")
    p.add_argument("--validate", action="store_true",
                   help="Validate crawled DB edges against fresh RPC reads.")
    p.add_argument("--validate-only", action="store_true",
                   help="Validate an existing DB without crawling.")
    p.add_argument("--include-program-flows", action="store_true",
                   help="Include raw program-mediated flows in export/validate.")
    return p.parse_args()


async def amain() -> int:
    args = parse_args()
    seeds = list(args.wallet)
    if args.from_memehound:
        seeds.extend(load_memehound_wallet_seeds(
            args.data_dir,
            limit=args.seed_count,
        ))
    if not seeds and not args.validate_only:
        raise SystemExit("provide --wallet or --from-memehound")

    store = GraphStore(args.db)
    rpc = FreeSolanaRpc(args.rpc_url)
    config = CrawlerConfig(
        max_depth=args.max_depth,
        sig_limit=args.sig_limit,
        tx_batch_size=args.tx_batch_size,
        max_pages_per_address=args.max_pages_per_address,
        max_wallets=args.max_wallets,
        max_jobs=args.max_jobs,
        max_token_accounts_per_wallet=args.max_token_accounts_per_wallet,
        request_pause_s=args.request_pause_s,
        crawl_token_accounts=not args.no_token_accounts,
    )
    try:
        stats = {}
        if not args.validate_only:
            crawler = WalletGraphCrawler(rpc=rpc, store=store, config=config)
            stats = await crawler.crawl(seeds)
        if args.json_out:
            store.export_graph(
                args.json_out,
                relationships_only=not args.include_program_flows,
            )
        if args.report_out:
            report_seeds = [
                s.address if hasattr(s, "address") else str(s)
                for s in seeds
            ]
            write_wallet_report(store, report_seeds, args.report_out)
        validation = None
        if args.validate or args.validate_only:
            validation = await validate_db_edges(
                store,
                rpc,
                relationships_only=not args.include_program_flows,
            )
        payload = {
            "rpc": rpc.url,
            "db": str(Path(args.db)),
            "json_out": args.json_out or None,
            "report_out": args.report_out or None,
            "stats": stats,
        }
        if validation is not None:
            payload["validation"] = validation
        print(json.dumps(payload, indent=2, sort_keys=True))
    finally:
        await rpc.close()
        store.close()
    return 0


def main() -> int:
    return asyncio.run(amain())


if __name__ == "__main__":
    raise SystemExit(main())
