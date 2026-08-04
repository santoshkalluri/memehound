"""Live execution through Jupiter. This module refuses to arm unless ALL
THREE switches are on:

  1. config.yaml:              live_trading: true
  2. CLI:                      --live
  3. environment:              MEMEHOUND_PRIVATE_KEY (base58, never logged)

Anything less and the engine stays in paper mode. Hard caps in config
(max_sol_per_trade, daily budget, max positions) apply on top.
"""
from __future__ import annotations

import asyncio
import base64
import os

from . import jupiter_meter
from . import sources as S
from .models import SOL_MINT, Position, Token
from .rpc import Rpc

JUP = "https://lite-api.jup.ag"


class LiveExecutor:
    @classmethod
    def create(cls, cfg, rpc: Rpc, cli_flag: bool, say=print):
        """Returns an armed executor, or None (paper mode) with the reason."""
        key = os.environ.get("MEMEHOUND_PRIVATE_KEY", "")
        missing = []
        if not cfg.live_trading:
            missing.append("config live_trading: true")
        if not cli_flag:
            missing.append("--live flag")
        if not key:
            missing.append("MEMEHOUND_PRIVATE_KEY env var")
        if missing:
            if cli_flag or cfg.live_trading:
                say(f"live trading NOT armed — missing: {', '.join(missing)}")
            return None
        try:
            from solders.keypair import Keypair
        except ImportError:
            say("live trading NOT armed — pip install solders base58")
            return None
        try:
            kp = Keypair.from_base58_string(key)
        except (ValueError, TypeError):
            say("live trading NOT armed — MEMEHOUND_PRIVATE_KEY is not valid base58")
            return None
        say(f"⚠️  LIVE TRADING ARMED for {kp.pubkey()} — hard caps: "
            f"{cfg.copy.max_sol_per_trade} SOL/trade, "
            f"{cfg.copy.daily_sol_budget} SOL/day")
        return cls(cfg, rpc, kp)

    def __init__(self, cfg, rpc: Rpc, keypair):
        self.cfg = cfg
        self.rpc = rpc
        self.kp = keypair

    async def _swap(self, quote: dict) -> tuple[bool, str]:
        from solders.transaction import VersionedTransaction

        from .http import HTTP
        body = {
            "quoteResponse": quote,
            "userPublicKey": str(self.kp.pubkey()),
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": "auto",
        }
        res = await HTTP.post_json(f"{JUP}/swap/v1/swap", body)
        jupiter_meter.record("swap", "ok" if res is not None else "failed")
        raw = (res or {}).get("swapTransaction")
        if not raw:
            return False, f"swap build failed: {res!r}"
        unsigned = VersionedTransaction.from_bytes(base64.b64decode(raw))
        signed = VersionedTransaction(unsigned.message, [self.kp])
        sig = await self.rpc.send_raw(base64.b64encode(bytes(signed)).decode())
        if not sig:
            return False, "sendTransaction rejected"
        for _ in range(20):                       # ~40s confirmation window
            await asyncio.sleep(2)
            st = await self.rpc.signature_status(sig)
            if st and st.get("err") is None and st.get("confirmationStatus") in (
                    "confirmed", "finalized"):
                return True, sig
            if st and st.get("err") is not None:
                return False, f"tx failed on-chain: {sig}"
        return False, f"unconfirmed after 40s: {sig}"

    async def _fill(self, sig: str, mint: str, side: str) -> dict | None:
        """Chain-truth fill: what the wallet ACTUALLY paid/received, read from
        the confirmed tx's balance diffs with the same parser the wallet
        tracker trusts. The quote is a hope; this is the fill. None only when
        the tx can't be fetched/parsed inside the window.

        parse_swaps adds the tx fee back (right for classifying LEADER swaps,
        where the fee is not part of the swap price) — but OUR fee is real
        cost, so it goes back in here: a buy cost fee more SOL than the swap
        leg, a sell returned fee less. With prioritizationFeeLamports "auto",
        congestion fees are material and the PnL/breaker must see them."""
        from .rpc import parse_swaps
        wallet = str(self.kp.pubkey())
        for _ in range(6):
            tx = await self.rpc.transaction(sig)
            if tx:
                fee = ((tx.get("meta") or {}).get("fee") or 0) / 1e9
                for ev in parse_swaps(tx, wallet):
                    if (ev["mint"] == mint and ev["side"] == side
                            and ev["sol_amount"] and ev["token_amount"]):
                        sol = (ev["sol_amount"] + fee if side == "BUY"
                               else max(ev["sol_amount"] - fee, 0.0))
                        return {"qty": ev["token_amount"],
                                "sol": sol, "src": "chain"}
                return None       # parsed, no matching leg — don't spin
            await asyncio.sleep(2)
        return None

    async def buy(self, tok: Token, sol: float) -> tuple[bool, str, dict | None]:
        sol = min(sol, self.cfg.copy.max_sol_per_trade)   # belt and suspenders
        quote = await S.jup_quote(SOL_MINT, tok.mint, int(sol * 1e9),
                                  self.cfg.copy.slippage_bps)
        if not quote or not quote.get("outAmount"):
            return False, "no route", None
        ok, detail = await self._swap(quote)
        if not ok:
            return False, detail, None
        fill = await self._fill(detail, tok.mint, "BUY")
        if fill is None:          # chain read lagged: quote is the best truth left
            fill = {"qty": int(quote["outAmount"]) / 10 ** tok.decimals,
                    "sol": sol, "src": "quote"}
        return True, detail, fill

    async def sell(self, pos: Position, fraction: float) -> tuple[bool, str, dict | None]:
        # decimals were captured on the Position at buy time; a live RPC read
        # only ever CONFIRMS them — guessing 10^6 on an RPC miss once sold
        # 0.1% of a 9-decimals stack while booking a full exit
        decimals = pos.decimals
        info = await self.rpc.mint_info(pos.mint)
        if info:
            decimals = info["decimals"]
        raw = int(pos.qty * fraction * 10 ** decimals)
        if raw <= 0:
            return False, "nothing to sell", None
        quote = await S.jup_quote(pos.mint, SOL_MINT, raw,
                                  self.cfg.copy.slippage_bps)
        if not quote or not quote.get("outAmount"):
            return False, "no exit route", None
        ok, detail = await self._swap(quote)
        if not ok:
            return False, detail, None
        fill = await self._fill(detail, pos.mint, "SELL")
        if fill is None:
            fill = {"qty": raw / 10 ** decimals,
                    "sol": int(quote["outAmount"]) / 1e9, "src": "quote"}
        return True, detail, fill
