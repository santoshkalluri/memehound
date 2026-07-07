import asyncio
import json

from research.wallet_graph_mapper.crawler import CrawlerConfig, WalletGraphCrawler
from research.wallet_graph_mapper.extractor import extract_transfer_edges
from research.wallet_graph_mapper.report import build_wallet_report
from research.wallet_graph_mapper.rpc_free import FREE_PUBLIC_RPC, FreeSolanaRpc
from research.wallet_graph_mapper.seeds import load_memehound_wallet_seeds
from research.wallet_graph_mapper.store import GraphStore
from research.wallet_graph_mapper.types import TransferEdge
from research.wallet_graph_mapper.validator import validate_db_edges


WALLET_A = "A" * 32
WALLET_B = "B" * 32
TOKEN_A = "T" * 32
TOKEN_B = "U" * 32
MINT = "M" * 32


def parsed_tx(instructions, *, inner=None, token_balances=None):
    return {
        "slot": 123,
        "blockTime": 1_700_000_000,
        "transaction": {
            "signatures": ["SIG1"],
            "message": {
                "accountKeys": [
                    {"pubkey": WALLET_A, "signer": True},
                    {"pubkey": WALLET_B, "signer": False},
                    {"pubkey": TOKEN_A, "signer": False},
                    {"pubkey": TOKEN_B, "signer": False},
                ],
                "instructions": instructions,
            },
        },
        "meta": {
            "err": None,
            "innerInstructions": inner or [],
            "preTokenBalances": token_balances or [],
            "postTokenBalances": token_balances or [],
        },
    }


def token_balance(index, owner, amount):
    return {
        "accountIndex": index,
        "mint": MINT,
        "owner": owner,
        "uiTokenAmount": {
            "amount": str(int(amount * 1_000_000)),
            "decimals": 6,
            "uiAmount": amount,
            "uiAmountString": str(amount),
        },
    }


def test_extracts_system_transfer_from_top_level_and_inner_instructions():
    tx = parsed_tx(
        [
            {
                "program": "system",
                "parsed": {
                    "type": "transfer",
                    "info": {
                        "source": WALLET_A,
                        "destination": WALLET_B,
                        "lamports": 2_500_000_000,
                    },
                },
            }
        ],
        inner=[
            {
                "index": 0,
                "instructions": [
                    {
                        "program": "system",
                        "parsed": {
                            "type": "createAccount",
                            "info": {
                                "source": WALLET_B,
                                "newAccount": WALLET_A,
                                "lamports": 100_000_000,
                            },
                        },
                    }
                ],
            }
        ],
    )

    edges = extract_transfer_edges(tx)

    assert [(e.src, e.dst, e.asset, e.amount, e.instruction_path)
            for e in edges] == [
        (WALLET_A, WALLET_B, "SOL", 2.5, "0"),
        (WALLET_B, WALLET_A, "SOL", 0.1, "0.0"),
    ]


def test_skips_system_create_account_for_token_account_rent():
    tx = parsed_tx(
        [],
        inner=[
            {
                "index": 0,
                "instructions": [
                    {
                        "program": "system",
                        "parsed": {
                            "type": "createAccount",
                            "info": {
                                "source": WALLET_A,
                                "newAccount": TOKEN_B,
                                "lamports": 2_039_280,
                                "owner": (
                                    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9"
                                    "Ss623VQ5DA"
                                ),
                            },
                        },
                    }
                ],
            }
        ],
    )

    assert extract_transfer_edges(tx) == []


def test_extracts_spl_transfer_with_owner_resolution_from_token_balances():
    tx = parsed_tx(
        [
            {
                "program": "spl-token",
                "parsed": {
                    "type": "transferChecked",
                    "info": {
                        "source": TOKEN_A,
                        "destination": TOKEN_B,
                        "authority": WALLET_A,
                        "mint": MINT,
                        "tokenAmount": {
                            "amount": "4200000",
                            "decimals": 6,
                            "uiAmount": 4.2,
                            "uiAmountString": "4.2",
                        },
                    },
                },
            }
        ],
        token_balances=[token_balance(2, WALLET_A, 10.0),
                        token_balance(3, WALLET_B, 0.0)],
    )

    edges = extract_transfer_edges(tx)

    assert len(edges) == 1
    edge = edges[0]
    assert edge.src == WALLET_A
    assert edge.dst == WALLET_B
    assert edge.src_account == TOKEN_A
    assert edge.dst_account == TOKEN_B
    assert edge.asset == MINT
    assert edge.amount == 4.2
    assert edge.edge_type == "token:transferChecked"


def test_extracts_spl_transfer_owner_from_created_temp_token_account():
    tx = parsed_tx(
        [
            {
                "program": "spl-associated-token-account",
                "parsed": {
                    "type": "createIdempotent",
                    "info": {
                        "account": TOKEN_B,
                        "wallet": WALLET_A,
                        "mint": MINT,
                    },
                },
            },
            {
                "program": "spl-token",
                "parsed": {
                    "type": "closeAccount",
                    "info": {
                        "account": TOKEN_B,
                        "owner": WALLET_A,
                        "destination": WALLET_A,
                    },
                },
            },
        ],
        inner=[
            {
                "index": 0,
                "instructions": [
                    {
                        "program": "spl-token",
                        "parsed": {
                            "type": "initializeAccount3",
                            "info": {
                                "account": TOKEN_B,
                                "owner": WALLET_A,
                                "mint": MINT,
                            },
                        },
                    }
                ],
            },
            {
                "index": 1,
                "instructions": [
                    {
                        "program": "spl-token",
                        "parsed": {
                            "type": "transferChecked",
                            "info": {
                                "source": TOKEN_A,
                                "destination": TOKEN_B,
                                "authority": WALLET_B,
                                "mint": MINT,
                                "tokenAmount": {
                                    "amount": "500000",
                                    "decimals": 6,
                                    "uiAmount": 0.5,
                                    "uiAmountString": "0.5",
                                },
                            },
                        },
                    }
                ],
            },
        ],
        token_balances=[token_balance(2, WALLET_B, 10.0)],
    )

    token_edges = [
        e for e in extract_transfer_edges(tx)
        if e.edge_type == "token:transferChecked"
    ]

    assert len(token_edges) == 1
    edge = token_edges[0]
    assert edge.src == WALLET_B
    assert edge.dst == WALLET_A
    assert edge.dst_account == TOKEN_B
    assert edge.confidence == 1.0
    assert edge.is_relationship is False
    assert edge.relationship_reason == "program-mediated-token-flow"


def test_direct_spl_transfer_is_a_relationship_edge():
    tx = parsed_tx(
        [
            {
                "program": "spl-token",
                "parsed": {
                    "type": "transferChecked",
                    "info": {
                        "source": TOKEN_A,
                        "destination": TOKEN_B,
                        "authority": WALLET_A,
                        "mint": MINT,
                        "tokenAmount": {
                            "amount": "2500000",
                            "decimals": 6,
                            "uiAmount": 2.5,
                            "uiAmountString": "2.5",
                        },
                    },
                },
            }
        ],
        token_balances=[token_balance(2, WALLET_A, 10.0),
                        token_balance(3, WALLET_B, 0.0)],
    )

    edge = extract_transfer_edges(tx)[0]

    assert edge.is_relationship is True
    assert edge.relationship_reason == "direct-token-transfer"


def test_store_dedupes_edges_and_reports_neighbors(tmp_path):
    store = GraphStore(tmp_path / "graph.db")
    edge = TransferEdge(
        sig="SIG1",
        slot=7,
        block_time=1_700_000_000,
        instruction_path="0",
        edge_type="system:transfer",
        src=WALLET_A,
        dst=WALLET_B,
        asset="SOL",
        amount=1.25,
        raw_amount=1_250_000_000,
        source="unit",
    )

    store.upsert_edges([edge])
    store.upsert_edges([edge])

    summary = store.wallet_summary(WALLET_A)
    assert summary["address"] == WALLET_A
    assert summary["out_edges"] == 1
    assert summary["total_out_sol"] == 1.25
    assert summary["neighbors"][0]["address"] == WALLET_B
    assert summary["neighbors"][0]["edge_count"] == 1


def test_store_summary_ignores_program_flow_by_default(tmp_path):
    store = GraphStore(tmp_path / "graph-filter.db")
    direct = TransferEdge(
        sig="SIG1",
        slot=7,
        block_time=1_700_000_000,
        instruction_path="0",
        edge_type="system:transfer",
        src=WALLET_A,
        dst=WALLET_B,
        asset="SOL",
        amount=1.25,
        raw_amount=1_250_000_000,
        source="unit",
        is_relationship=True,
        relationship_reason="direct-sol-transfer",
    )
    program_flow = TransferEdge(
        sig="SIG2",
        slot=8,
        block_time=1_700_000_010,
        instruction_path="4.0",
        edge_type="token:transferChecked",
        src=WALLET_B,
        dst=WALLET_A,
        asset=MINT,
        amount=50.0,
        raw_amount=50_000_000,
        source="unit",
        src_account=TOKEN_A,
        dst_account=TOKEN_B,
        is_relationship=False,
        relationship_reason="program-mediated-token-flow",
    )
    outbound_program_flow = TransferEdge(
        sig="SIG3",
        slot=9,
        block_time=1_700_000_020,
        instruction_path="5.0",
        edge_type="system:transfer",
        src=WALLET_A,
        dst=WALLET_B,
        asset="SOL",
        amount=0.25,
        raw_amount=250_000_000,
        source="unit",
        is_relationship=False,
        relationship_reason="program-mediated-sol-flow",
    )

    store.upsert_edges([direct, program_flow, outbound_program_flow])

    summary = store.wallet_summary(WALLET_A)
    raw_summary = store.wallet_summary(WALLET_A, relationships_only=False)
    assert summary["out_edges"] == 1
    assert summary["in_edges"] == 0
    assert raw_summary["out_edges"] == 2
    assert raw_summary["in_edges"] == 1


def test_build_wallet_report_shows_relationship_and_raw_counts(tmp_path):
    store = GraphStore(tmp_path / "report.db")
    store.upsert_edges([
        TransferEdge(
            sig="SIG1",
            slot=7,
            block_time=1_700_000_000,
            instruction_path="0",
            edge_type="system:transfer",
            src=WALLET_A,
            dst=WALLET_B,
            asset="SOL",
            amount=1.25,
            raw_amount=1_250_000_000,
            source="unit",
            is_relationship=True,
            relationship_reason="direct-sol-transfer",
        ),
        TransferEdge(
            sig="SIG2",
            slot=8,
            block_time=1_700_000_010,
            instruction_path="4.0",
            edge_type="token:transferChecked",
            src=WALLET_B,
            dst=WALLET_A,
            asset=MINT,
            amount=50.0,
            raw_amount=50_000_000,
            source="unit",
            src_account=TOKEN_A,
            dst_account=TOKEN_B,
            is_relationship=False,
            relationship_reason="program-mediated-token-flow",
        ),
    ])

    report = build_wallet_report(store, [WALLET_A])

    assert "# Wallet Graph Report" in report
    assert f"`{WALLET_A}`" in report
    assert "Relationship edges: 1 out / 0 in" in report
    assert "Raw edges: 1 out / 1 in" in report
    assert f"`{WALLET_B}`" in report


def test_load_memehound_wallet_seeds_orders_tracked_before_sensors(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "tracked.json").write_text(json.dumps({
        "tracked-low": {"wallet": "tracked-low", "net_sol": 1},
        "tracked-high": {"wallet": "tracked-high", "net_sol": 9},
    }))
    (data_dir / "sensors.json").write_text(json.dumps({
        "sensor-high": {"wallet": "sensor-high", "net_sol": 99},
    }))

    seeds = load_memehound_wallet_seeds(data_dir, limit=3)

    assert [s.address for s in seeds] == [
        "tracked-high",
        "tracked-low",
        "sensor-high",
    ]
    assert seeds[0].source == "tracked"
    assert seeds[-1].source == "sensor"


class FakeRpc:
    def __init__(self):
        self.calls = []

    async def token_accounts_by_owner(self, owner):
        self.calls.append(("token_accounts", owner))
        return []

    async def signatures(self, address, limit=10, before=None):
        self.calls.append(("signatures", address, limit, before))
        if address == WALLET_A:
            return [{"signature": "SIG1"}]
        return []

    async def transactions(self, sigs, chunk_size=10):
        self.calls.append(("transactions", tuple(sigs), chunk_size))
        return [
            parsed_tx([
                {
                    "program": "system",
                    "parsed": {
                        "type": "transfer",
                        "info": {
                            "source": WALLET_A,
                            "destination": WALLET_B,
                            "lamports": 1_000_000_000,
                        },
                    },
                }
            ])
        ]


def test_crawler_persists_edges_and_queues_discovered_wallets(tmp_path):
    store = GraphStore(tmp_path / "crawl.db")
    rpc = FakeRpc()
    crawler = WalletGraphCrawler(
        rpc=rpc,
        store=store,
        config=CrawlerConfig(max_depth=1, sig_limit=5, tx_batch_size=2,
                             max_wallets=5),
    )

    stats = asyncio.run(crawler.crawl([WALLET_A]))

    assert stats["wallets_seen"] == 2
    assert stats["edges_saved"] == 1
    assert store.wallet_summary(WALLET_A)["neighbors"][0]["address"] == WALLET_B
    assert ("signatures", WALLET_B, 5, None) in rpc.calls


class ManyTokenAccountRpc:
    async def token_accounts_by_owner(self, owner):
        return [
            {
                "account": f"token-account-{idx}",
                "owner": owner,
                "mint": MINT,
                "amount": 1.0,
                "program": "token",
            }
            for idx in range(12)
        ]

    async def signatures(self, address, limit=10, before=None):
        return []

    async def transactions(self, sigs, chunk_size=10):
        return []


def test_crawler_caps_token_account_jobs_for_busy_wallets(tmp_path):
    store = GraphStore(tmp_path / "crawl-capped.db")
    crawler = WalletGraphCrawler(
        rpc=ManyTokenAccountRpc(),
        store=store,
        config=CrawlerConfig(max_jobs=4, max_token_accounts_per_wallet=3),
    )

    stats = asyncio.run(crawler.crawl([WALLET_A]))

    assert stats["token_accounts_seen"] == 12
    assert stats["token_accounts_queued"] == 3
    assert stats["jobs_processed"] == 4


class PagedRpc:
    def __init__(self):
        self.signature_calls = []

    async def token_accounts_by_owner(self, owner):
        return []

    async def signatures(self, address, limit=10, before=None):
        self.signature_calls.append((address, limit, before))
        if before is None:
            return [{"signature": "SIG1"}]
        if before == "SIG1":
            return [{"signature": "SIG2"}]
        return []

    async def transactions(self, sigs, chunk_size=10):
        out = []
        for sig in sigs:
            lamports = 1_000_000_000 if sig == "SIG1" else 2_000_000_000
            out.append(parsed_tx([
                {
                    "program": "system",
                    "parsed": {
                        "type": "transfer",
                        "info": {
                            "source": WALLET_A,
                            "destination": WALLET_B,
                            "lamports": lamports,
                        },
                    },
                }
            ]))
            out[-1]["transaction"]["signatures"] = [sig]
        return out


def test_crawler_paginates_wallet_signature_history(tmp_path):
    store = GraphStore(tmp_path / "paged.db")
    rpc = PagedRpc()
    crawler = WalletGraphCrawler(
        rpc=rpc,
        store=store,
        config=CrawlerConfig(
            max_depth=0,
            sig_limit=1,
            max_pages_per_address=2,
            max_jobs=1,
        ),
    )

    stats = asyncio.run(crawler.crawl([WALLET_A]))

    assert rpc.signature_calls == [
        (WALLET_A, 1, None),
        (WALLET_A, 1, "SIG1"),
    ]
    assert stats["signatures_seen"] == 2
    assert stats["transactions_seen"] == 2
    assert stats["edges_saved"] == 2
    assert store.wallet_summary(WALLET_A)["out_edges"] == 2


class ValidatorRpc:
    def __init__(self, lamports=1_000_000_000):
        self.lamports = lamports

    async def transactions(self, sigs, chunk_size=1):
        assert sigs == ["SIG1"]
        return [
            parsed_tx([
                {
                    "program": "system",
                    "parsed": {
                        "type": "transfer",
                        "info": {
                            "source": WALLET_A,
                            "destination": WALLET_B,
                            "lamports": self.lamports,
                        },
                    },
                }
            ])
        ]


def test_validate_db_edges_matches_fresh_onchain_extraction(tmp_path):
    store = GraphStore(tmp_path / "validate.db")
    store.upsert_edges([
        TransferEdge(
            sig="SIG1",
            slot=1,
            block_time=1,
            instruction_path="0",
            edge_type="system:transfer",
            src=WALLET_A,
            dst=WALLET_B,
            asset="SOL",
            amount=1.0,
            raw_amount=1_000_000_000,
            source="unit",
        )
    ])

    report = asyncio.run(validate_db_edges(store, ValidatorRpc()))

    assert report["stored_edges"] == 1
    assert report["fresh_edges"] == 1
    assert report["matched_edges"] == 1
    assert report["missing_edges"] == 0
    assert report["extra_edges"] == 0


def test_validate_db_edges_reports_mismatch(tmp_path):
    store = GraphStore(tmp_path / "validate-mismatch.db")
    store.upsert_edges([
        TransferEdge(
            sig="SIG1",
            slot=1,
            block_time=1,
            instruction_path="0",
            edge_type="system:transfer",
            src=WALLET_A,
            dst=WALLET_B,
            asset="SOL",
            amount=2.0,
            raw_amount=2_000_000_000,
            source="unit",
        )
    ])

    report = asyncio.run(validate_db_edges(store, ValidatorRpc()))

    assert report["matched_edges"] == 0
    assert report["missing_edges"] == 1
    assert report["extra_edges"] == 1
    assert report["missing"][0]["amount"] == 2.0
    assert report["extra"][0]["amount"] == 1.0


def test_free_rpc_defaults_to_public_endpoint_not_helius():
    rpc = FreeSolanaRpc()
    assert rpc.url == FREE_PUBLIC_RPC
    assert "helius" not in rpc.url.lower()
