"""Solana JSON-RPC client + the swap parser shared by tracker and scout.

Reads need no SDK — plain JSON-RPC over HTTP. The parser reconstructs what a
wallet actually did from pre/post balances, which works across every DEX and
aggregator without decoding a single program instruction.
"""
from __future__ import annotations

from .http import HTTP
from .models import SOL_MINT, USDC_MINT, USDT_MINT

LAMPORTS = 1_000_000_000
STABLES = {USDC_MINT, USDT_MINT}


PUBLIC_RPC = "https://api.mainnet-beta.solana.com"


class Rpc:
    def __init__(self, url: str, fallback_url: str | None = None):
        self.url = url
        # a keyed provider at its monthly cap answers EVERY call with
        # -32429 until reset — the public node is starved but alive
        self.fallback_url = (fallback_url if fallback_url is not None
                             else (PUBLIC_RPC if url != PUBLIC_RPC else None))
        self._id = 0
        self._method_down: dict[str, float] = {}  # method -> retry-after ts
        self._primary_down_until = 0.0

    def unavailable(self, method: str) -> bool:
        import time
        return time.time() < self._method_down.get(method, 0.0)

    async def call(self, method: str, params: list):
        """JSON-RPC call. Public mainnet returns per-method 429s inside a 200
        body (getTokenLargestAccounts has a tiny quota). One quick retry, then
        circuit-break the method for 10 min so scans don't crawl.

        A capped KEY ("max usage reached": whole key, not one method) fails
        over to the public node for 10 min at a time instead of benching
        methods one by one."""
        import asyncio
        import random
        import time
        if self.unavailable(method):
            return None
        url = self.url
        if self.fallback_url and time.time() < self._primary_down_until:
            url = self.fallback_url
        for attempt in range(2):
            self._id += 1
            res = await HTTP.post_json(
                url,
                {"jsonrpc": "2.0", "id": self._id, "method": method,
                 "params": params},
            )
            if not isinstance(res, dict):
                return None
            err = res.get("error")
            if err is None:
                self._method_down.pop(method, None)
                return res.get("result")
            if err.get("code") in (429, -32429):
                capped = "max usage" in str(err.get("message", "")).lower()
                if capped and url == self.url and self.fallback_url:
                    self._primary_down_until = time.time() + 600
                    url = self.fallback_url   # retry on the fallback now
                    continue
                if (capped and url == self.fallback_url
                        and self.fallback_url != PUBLIC_RPC):
                    # the second key capped too — public node is the floor
                    self.fallback_url = url = PUBLIC_RPC
                    continue
                if attempt == 0:
                    await asyncio.sleep(0.8 + random.random() * 0.4)
                    continue
                self._method_down[method] = time.time() + 600
            return None
        return None

    # ---- token safety reads

    async def mint_info(self, mint: str) -> dict | None:
        res = await self.call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        return parse_mint_account(res)

    async def top10_pct(self, mint: str, supply: float) -> float | None:
        """Supply share of the 10 largest holders, excluding the single biggest
        account — that one is nearly always the AMM pool vault, not a person.

        The free public RPC starves this method; after 2 consecutive failures
        it is benched for 10 min and scoring falls back to RugCheck's risks.
        """
        import time
        method = "getTokenLargestAccounts"
        res = await self.call(method, [mint, {"commitment": "confirmed"}])
        if res is None:
            self._t10_fails = getattr(self, "_t10_fails", 0) + 1
            if self._t10_fails >= 2:
                self._method_down[method] = time.time() + 600
            return None
        self._t10_fails = 0
        try:
            vals = sorted((float(v["uiAmount"] or 0) for v in res["value"]),
                          reverse=True)
        except (TypeError, KeyError, ValueError):
            return None
        if not vals or not supply:
            return None
        return 100.0 * sum(vals[1:11]) / supply

    async def get_accounts_b64(self, pubkeys: list[str]) -> list:
        """getMultipleAccounts, base64 — few round-trips for many accounts.
        Chunked at 100: the protocol maximum, which the public node enforces."""
        out: list = []
        for i in range(0, len(pubkeys), 100):
            chunk = pubkeys[i:i + 100]
            res = await self.call("getMultipleAccounts", [
                chunk, {"encoding": "base64", "commitment": "confirmed"}])
            out.extend((res or {}).get("value") or [None] * len(chunk))
        return out

    # ---- wallet activity reads

    async def signatures(self, addr: str, limit: int = 20,
                         before: str | None = None) -> list:
        opts: dict = {"limit": limit}
        if before:
            opts["before"] = before
        return await self.call("getSignaturesForAddress", [addr, opts]) or []

    async def transaction(self, sig: str):
        return await self.call("getTransaction", [sig, {
            "encoding": "jsonParsed",
            "maxSupportedTransactionVersion": 0,
            "commitment": "confirmed",
        }])

    # ---- live trading writes (used only by the gated executor)

    async def send_raw(self, tx_b64: str):
        return await self.call("sendTransaction", [tx_b64, {
            "encoding": "base64", "skipPreflight": False, "maxRetries": 3,
        }])

    async def signature_status(self, sig: str):
        res = await self.call("getSignatureStatuses",
                              [[sig], {"searchTransactionHistory": True}])
        try:
            return res["value"][0]
        except (TypeError, KeyError, IndexError):
            return None


TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

# Token-2022 extensions that are time-bomb honeypots: an instant buy+sell
# probe passes today, then the creator seizes / blocks / freezes tomorrow.
# jsonParsed extension name -> flag we raise
T22_TRAPS = {
    "permanentDelegate": "t22:permanent-delegate",   # creator can seize tokens
    "transferHook": "t22:transfer-hook",             # arbitrary code per transfer
    "nonTransferable": "t22:non-transferable",       # soulbound = can't ever sell
}


def parse_mint_account(res: dict | None) -> dict | None:
    """Authorities + Token-2022 extension traps from one getAccountInfo."""
    try:
        info = res["value"]["data"]["parsed"]["info"]
        dec = int(info["decimals"])
    except (TypeError, KeyError, ValueError):
        return None
    traps: list[str] = []
    fee_bps = 0
    for ext in info.get("extensions") or []:
        name = ext.get("extension") if isinstance(ext, dict) else None
        state = (ext.get("state") or {}) if isinstance(ext, dict) else {}
        if name in T22_TRAPS:
            traps.append(T22_TRAPS[name])
        elif name == "defaultAccountState" and state.get("accountState") == "frozen":
            traps.append("t22:frozen-by-default")
        elif name == "transferFeeConfig":
            newer = state.get("newerTransferFee") or {}
            try:
                fee_bps = int(newer.get("transferFeeBasisPoints") or 0)
            except (TypeError, ValueError):
                fee_bps = 0
    return {
        "mint_renounced": info.get("mintAuthority") is None,
        "freeze_renounced": info.get("freezeAuthority") is None,
        "decimals": dec,
        "supply": int(info["supply"]) / 10 ** dec,
        "token2022": (res["value"].get("owner") == TOKEN_2022),
        "t22_traps": traps,
        "xfer_fee_bps": fee_bps,
    }


def parse_swaps(tx: dict, wallet: str, sol_price_usd: float | None = None) -> list[dict]:
    """Extract `wallet`'s swaps from one jsonParsed transaction.

    Returns [{side, mint, token_amount, sol_amount, ts}] where sol_amount is the
    money leg in SOL-equivalent (WSOL folded in, stables converted when a SOL
    price is supplied). Empty list for failed txs / plain transfers.
    """
    if not tx or not isinstance(tx, dict):
        return []
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k.get("pubkey") if isinstance(k, dict) else k
            for k in msg.get("accountKeys") or []]
    if wallet not in keys:
        return []
    widx = keys.index(wallet)

    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    sol_delta = 0.0
    if widx < len(pre) and widx < len(post):
        sol_delta = (post[widx] - pre[widx]) / LAMPORTS
    if widx == 0:  # fee payer: put the fee back so it doesn't look like a sell
        sol_delta += (meta.get("fee") or 0) / LAMPORTS

    deltas: dict[str, float] = {}
    for row in meta.get("preTokenBalances") or []:
        if row.get("owner") == wallet:
            amt = float((row.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            deltas[row["mint"]] = deltas.get(row["mint"], 0.0) - amt
    for row in meta.get("postTokenBalances") or []:
        if row.get("owner") == wallet:
            amt = float((row.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            deltas[row["mint"]] = deltas.get(row["mint"], 0.0) + amt

    money = sol_delta + deltas.pop(SOL_MINT, 0.0)  # WSOL is just SOL
    for stable in STABLES:
        amt = deltas.pop(stable, 0.0)
        if amt:
            # if SOL price is unknown (cold start), any positive rate keeps the
            # SIGN of the money leg right — classification over precision
            money += amt / (sol_price_usd or 150.0)

    memes = {m: d for m, d in deltas.items() if abs(d) > 1e-9}
    if not memes:
        return []

    ts = float(tx.get("blockTime") or 0)
    bought = {m: d for m, d in memes.items() if d > 0}
    sold = {m: -d for m, d in memes.items() if d < 0}
    events = []
    if bought and sold and abs(money) <= 1e-4:
        # token→token rotation: no money leg. Emit both sides (value unknown,
        # 0.0) so leader-exit logic sees the SELL — otherwise a leader rotates
        # meme A → meme B and we hold A forever, blind.
        for m, qty in sold.items():
            events.append({"side": "SELL", "mint": m, "token_amount": qty,
                           "sol_amount": 0.0, "ts": ts})
        for m, qty in bought.items():
            events.append({"side": "BUY", "mint": m, "token_amount": qty,
                           "sol_amount": 0.0, "ts": ts})
        return events
    # money must move opposite to the token leg, else it's a transfer/airdrop
    if bought and money < -1e-4:
        per = -money / len(bought)
        for m, qty in bought.items():
            events.append({"side": "BUY", "mint": m, "token_amount": qty,
                           "sol_amount": per, "ts": ts})
    if sold and money > 1e-4:
        per = money / len(sold)
        for m, qty in sold.items():
            events.append({"side": "SELL", "mint": m, "token_amount": qty,
                           "sol_amount": per, "ts": ts})
    return events
