from __future__ import annotations

from typing import Any

from memehound.http import HTTP
from memehound.rpc import Rpc, TOKEN_2022

FREE_PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


class FreeSolanaRpc:
    """Read-only Solana RPC wrapper for research crawls.

    The default endpoint is the public free Solana RPC. This class deliberately
    does not read Memhound's Helius environment variables.
    """

    def __init__(self, url: str | None = None, *, allow_helius: bool = False):
        self.url = url or FREE_PUBLIC_RPC
        if not allow_helius and "helius" in self.url.lower():
            raise ValueError("wallet graph mapper defaults to free non-Helius RPC")
        self._rpc = Rpc(self.url, fallback_url=None)

    async def signatures(
        self,
        address: str,
        *,
        limit: int = 20,
        before: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self._rpc.signatures(address, limit=limit, before=before)

    async def transaction(self, sig: str) -> dict[str, Any] | None:
        return await self._rpc.transaction(sig)

    async def transactions(
        self,
        sigs: list[str],
        *,
        chunk_size: int = 10,
    ) -> list[dict[str, Any] | None]:
        return await self._rpc.transactions(sigs, chunk_size=chunk_size)

    async def token_accounts_by_owner(self, owner: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for program_id in (TOKEN_PROGRAM, TOKEN_2022):
            res = await self._rpc.call(
                "getTokenAccountsByOwner",
                [
                    owner,
                    {"programId": program_id},
                    {"encoding": "jsonParsed", "commitment": "confirmed"},
                ],
            )
            for item in (res or {}).get("value") or []:
                pubkey = item.get("pubkey")
                account = item.get("account") or {}
                data = account.get("data") or {}
                parsed = data.get("parsed") or {}
                info = parsed.get("info") or {}
                token_amount = info.get("tokenAmount") or {}
                try:
                    amount = float(token_amount.get("uiAmount") or 0.0)
                except (TypeError, ValueError):
                    amount = 0.0
                if pubkey and info.get("owner"):
                    rows.append(
                        {
                            "account": pubkey,
                            "owner": info.get("owner"),
                            "mint": info.get("mint"),
                            "amount": amount,
                            "program": program_id,
                        }
                    )
        return rows

    async def close(self) -> None:
        await HTTP.close()
