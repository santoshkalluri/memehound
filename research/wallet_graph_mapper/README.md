# Wallet Graph Mapper

Research-only wallet transfer graph crawler for Memhound.

This does not trade and does not use Memhound's Helius lane by default. It
uses the free public Solana RPC unless a different non-Helius `--rpc-url` is
explicitly passed.

Example:

```bash
python -m research.wallet_graph_mapper.cli \
  --from-memehound \
  --seed-count 2 \
  --max-depth 1 \
  --sig-limit 8 \
  --max-pages-per-address 2 \
  --max-wallets 8 \
  --validate \
  --db data/research/wallet_graph_mapper_smoke.db \
  --json-out data/research/wallet_graph_mapper_smoke.json \
  --report-out data/research/wallet_graph_mapper_smoke.md
```

Default JSON exports and reports show direct wallet relationships only.
Program-mediated token flows from DEX/pool instructions are still stored in
SQLite for audit. Add `--include-program-flows` when debugging raw extraction.

The crawler writes:

- `wallet_nodes`: discovered wallets and labels
- `wallet_edges`: SOL/SPL transfer evidence plus relationship classification
- `token_accounts`: owner mapping for SPL token accounts
- `crawl_jobs`: resumable cursor/checkpoint rows
- `crawl_runs`: run statistics

Useful modes:

```bash
# Validate an existing DB against fresh public-RPC transaction reads.
python -m research.wallet_graph_mapper.cli \
  --validate-only \
  --db data/research/wallet_graph_mapper_smoke.db

# Export raw program-mediated flows too.
python -m research.wallet_graph_mapper.cli \
  --validate-only \
  --include-program-flows \
  --db data/research/wallet_graph_mapper_smoke.db \
  --json-out data/research/wallet_graph_mapper_raw.json
```
