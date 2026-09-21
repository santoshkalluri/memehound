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
import time
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from . import sources as S
from .live_integrity import IntegrityReport, LiveStateIntegrity
from .live_recovery import LiveOperationJournal, PendingLiveOperationError
from .models import SOL_MINT, Position, Token
from .rpc import Rpc, _rpc_uint


MAX_BLOCKHASH_VALIDITY_WINDOW = 1_000


def _stored_uint(value) -> int | None:
    """Exact integer evidence written by this process, never RPC strings."""
    return value if isinstance(value, int) and not isinstance(value, bool) \
        and value >= 0 else None


async def live_recovery_loop(executor, trader, stop: asyncio.Event, say=print,
                             *, interval_s: float = 5.0) -> None:
    """Resolve ambiguous live operations in-process while admission stays shut."""
    while not stop.is_set():
        journal = getattr(executor, "journal", None)
        pending_fn = getattr(journal, "pending", None)
        needs_reconcile = (bool(pending_fn()) if callable(pending_fn)
                           else bool(executor.recovery_required))
        if needs_reconcile:
            try:
                recovered = await executor.reconcile(trader)
            except Exception as exc:
                say(f"live transaction recovery error: {exc!r}")
            else:
                if recovered and not executor.recovery_required:
                    say("live transaction recovery completed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.001, interval_s))
        except asyncio.TimeoutError:
            pass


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
        executor = cls(cfg, rpc, kp)
        if executor.journal.blocked_reason:
            say(f"live trading BLOCKED — {executor.journal.blocked_reason}")
        elif executor.recovery_required:
            say("live trading BLOCKED — unresolved transaction recovery "
                "must finish before new swaps")
        else:
            say(f"live credentials accepted for {kp.pubkey()} — state "
                "integrity verification pending; trading remains blocked")
        return executor

    def __init__(self, cfg, rpc: Rpc, keypair,
                 journal: LiveOperationJournal | None = None):
        self.cfg = cfg
        self.rpc = rpc
        self.kp = keypair
        self.journal = journal or LiveOperationJournal(cfg.data_dir)
        self.integrity = LiveStateIntegrity(cfg.data_dir)
        self.integrity_verified = False
        self.integrity_blocked_reason = ""
        # Admission is deliberately non-waiting.  A queued lock would let a
        # second trade proceed automatically after the first external side
        # effect, instead of making its caller re-evaluate limits and state.
        self._operation_active = False
        self._admitted_operation_id: str | None = None
        # the coroutine task that holds the admission: while it is alive
        # the prepared-unsigned row it owns is a live order, not an orphan
        # (audit 2026-09-21 finding 5)
        self._owner_task: asyncio.Task | None = None

    @property
    def recovery_required(self) -> bool:
        return bool(self.journal.blocked_reason or self.journal.pending()
                    or self.integrity_blocked_reason)

    def _admit_operation(self) -> bool:
        # No await occurs in this method, so the check-and-set is atomic within
        # the event loop shared by all BUY and SELL callers.
        if (self._operation_active or self.recovery_required
                or not self.integrity_verified):
            return False
        self._operation_active = True
        self._admitted_operation_id = None
        try:
            self._owner_task = asyncio.current_task()
        except RuntimeError:
            self._owner_task = None       # admitted outside a running loop
        return True

    def _owner_alive(self) -> bool:
        task = self._owner_task
        return task is not None and not task.done()

    def _abandon_unsigned_owned(self, operation_id: str | None) -> None:
        """The owner is leaving (exception / cancellation) with its order
        still prepared and unsigned: nothing was broadcast, so the row is
        terminal now — never left for recovery to guess about."""
        if not operation_id:
            return
        try:
            operation = self.journal.operations().get(operation_id)
            if (operation and operation["state"] == "prepared"
                    and not operation.get("signature")):
                self.journal.transition(
                    operation_id, "abandoned",
                    terminal_reason="owner exited before signing")
        except Exception:
            pass                          # the original error still propagates

    def _release_admission_if_safe(self, operation_id: str | None) -> None:
        if not self._operation_active:
            return
        if operation_id is None:
            self._operation_active = False
            self._admitted_operation_id = None
            self._owner_task = None
            return
        operation = self.journal.operations().get(operation_id)
        if operation and operation["state"] in {"booked", "failed",
                                                "abandoned"}:
            self._operation_active = False
            self._admitted_operation_id = None
            self._owner_task = None

    def mark_booked(self, operation_id: str) -> None:
        self.journal.transition(operation_id, "booked",
                                booked_at=time.time())
        if self._admitted_operation_id == operation_id:
            self._operation_active = False
            self._admitted_operation_id = None
            self._owner_task = None

    def advance_integrity(self, operation_id: str) -> None:
        operation = self.journal.operations().get(operation_id)
        if operation is None:
            raise RuntimeError("live operation missing from durable journal")
        self.integrity.advance_operation(operation)

    def validate_integrity_transition(self, operation_id: str) -> None:
        operation = self.journal.operations().get(operation_id)
        if operation is None:
            raise RuntimeError("live operation missing from durable journal")
        try:
            self.integrity.validate_operation_transition(operation)
        except RuntimeError as exc:
            self.integrity_verified = False
            self.integrity_blocked_reason = str(exc)
            raise

    async def verify_integrity(self, trader) -> IntegrityReport:
        """Recover transactions, then prove the entire durable live state."""
        self.integrity_verified = False
        self.integrity_blocked_reason = ""
        wallet = str(self.kp.pubkey())
        precheck = self.integrity.precheck(trader, wallet)
        if not precheck.ok:
            self.integrity_blocked_reason = precheck.reason
            return precheck
        recovered = await self.reconcile(trader)
        report = await self.integrity.verify(
            trader, self.journal, self.rpc, wallet)
        if not recovered and report.ok:
            report = IntegrityReport(
                False, "transaction recovery did not reach a terminal state")
        if report.ok:
            self.integrity_verified = True
        else:
            self.integrity_blocked_reason = report.reason
        return report

    async def reconcile(self, trader) -> bool:
        """Resolve every nonterminal operation before allowing another swap."""
        if self.journal.blocked_reason:
            return False
        for operation in self.journal.pending():
            operation_id = operation["id"]
            signature = operation.get("signature") or ""
            wallet = str(self.kp.pubkey())
            if operation.get("wallet") != wallet:
                return False
            if operation["state"] == "prepared" and not signature:
                if (self._operation_active
                        and operation_id == self._admitted_operation_id
                        and self._owner_alive()):
                    # This process still owns the order: buy()/sell() is
                    # between prepare() and signing (swap build, block
                    # height). "Not signed yet" is not "dead" — abandoning
                    # it here made the owner's later transition illegal
                    # and lost the trade (audit 2026-09-21 finding 5).
                    # An orphan — startup, or an owner task that died —
                    # is abandoned as before.
                    return False
                # send_raw is only called after the signed transaction's stable
                # signature is fsynced into this record.  No signature proves
                # this operation never crossed the broadcast boundary.
                self.journal.transition(
                    operation_id, "abandoned",
                    terminal_reason="never signed or broadcast")
                continue
            if operation["state"] in {"prepared", "broadcast"}:
                status = await self.rpc.signature_status(signature)
                if not status or status.get("confirmationStatus") not in (
                        "confirmed", "finalized"):
                    if await self._abandon_if_expired(operation):
                        continue
                    return False
                if status.get("err") is not None:
                    if not await self._mark_chain_failed(operation_id):
                        return False
                    continue
                operation = self.journal.transition(
                    operation_id, "confirmed", confirmed_at=time.time())
            if operation["state"] == "confirmed":
                fill = operation.get("observed_fill")
                if fill is None:
                    fill = await self._fill(signature, operation["mint"],
                                            operation["side"])
                    if fill is None:
                        return False
                    operation = self.journal.transition(
                        operation_id, "confirmed", observed_fill=fill,
                        fill_observed_at=time.time())
                if not await self._wallet_state_matches(operation):
                    return False
                try:
                    self.validate_integrity_transition(operation_id)
                except RuntimeError:
                    return False
                if not await trader.recover_live_operation(operation):
                    return False
                self.mark_booked(operation_id)
        self._release_admission_if_safe(self._admitted_operation_id)
        return not self.recovery_required

    async def _abandon_if_expired(self, operation: dict) -> bool:
        """Terminalize a signed non-landing tx only with block-height proof."""
        last_valid = _stored_uint(operation.get("last_valid_block_height"))
        block_height_fn = getattr(self.rpc, "block_height", None)
        if last_valid is None or not callable(block_height_fn):
            return False
        observed = _stored_uint(await block_height_fn())
        if observed is None or observed <= last_valid:
            return False
        self.journal.transition(
            operation["id"], "abandoned",
            terminal_reason="blockhash expired",
            observed_block_height=observed)
        return True

    @staticmethod
    def _failed_tx_evidence(tx: dict, wallet: str) -> dict | None:
        """Exact fee and wallet SOL balances from a confirmed failed tx."""
        if not isinstance(tx, dict):
            return None
        meta = tx.get("meta")
        message = ((tx.get("transaction") or {}).get("message") or {})
        if not isinstance(meta, dict) or meta.get("err") is None:
            return None
        fee = _stored_uint(meta.get("fee"))
        keys = message.get("accountKeys") or []
        pubkeys = [str(k.get("pubkey")) if isinstance(k, dict) else str(k)
                   for k in keys]
        try:
            wallet_i = pubkeys.index(wallet)
            pre = _stored_uint((meta.get("preBalances") or [])[wallet_i])
            post = _stored_uint((meta.get("postBalances") or [])[wallet_i])
        except (ValueError, TypeError, IndexError):
            return None
        if fee is None or pre is None or post is None or post != pre - fee:
            return None
        return {"fee_lamports": fee, "tx_pre_lamports": pre,
                "tx_post_lamports": post, "chain_error": meta["err"]}

    async def _mark_chain_failed(self, operation_id: str) -> bool:
        """Account for the fee burn before making a failed tx terminal."""
        operation = self.journal.operations().get(operation_id)
        if operation is None:
            return False
        try:
            tx = await self.rpc.transaction(operation["signature"])
            evidence = self._failed_tx_evidence(tx, operation["wallet"])
            if evidence is None:
                return False
            holdings = await self.rpc.wallet_holdings(operation["wallet"])
            fee_lamports = self.integrity.advance_failed_operation(
                operation["wallet"], holdings,
                fee_lamports=evidence["fee_lamports"],
                tx_pre_lamports=evidence["tx_pre_lamports"],
                tx_post_lamports=evidence["tx_post_lamports"])
        except Exception:
            return False
        self.journal.transition(
            operation_id, "failed", terminal_reason="on-chain error",
            chain_error=evidence["chain_error"], fee_lamports=fee_lamports)
        return True

    async def _swap(self, quote: dict, operation_id: str) -> tuple[bool, str]:
        from solders.transaction import VersionedTransaction

        body = {
            "quoteResponse": quote,
            "userPublicKey": str(self.kp.pubkey()),
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": "auto",
        }
        res = await S.jup_swap(body)
        raw = (res or {}).get("swapTransaction")
        if not raw:
            self.journal.transition(
                operation_id, "abandoned",
                terminal_reason="swap transaction was not built")
            return False, f"swap build failed: {res!r}"
        last_valid = _stored_uint((res or {}).get("lastValidBlockHeight"))
        block_height_fn = getattr(self.rpc, "block_height", None)
        current_height = (_stored_uint(await block_height_fn())
                          if callable(block_height_fn) else None)
        if (last_valid is None or current_height is None
                or last_valid <= current_height
                or last_valid > current_height + MAX_BLOCKHASH_VALIDITY_WINDOW):
            self.journal.transition(
                operation_id, "abandoned",
                terminal_reason="swap build missing blockhash expiry")
            return False, "swap build missing valid blockhash expiry"
        unsigned = VersionedTransaction.from_bytes(base64.b64decode(raw))
        signed = VersionedTransaction(unsigned.message, [self.kp])
        expected_sig = str(signed.signatures[0])
        # Persist the deterministic signature before send_raw.  If the process
        # dies inside the RPC call, startup can still query the exact tx rather
        # than guessing that an absent response meant an absent broadcast.
        transition_fields = {"signature": expected_sig,
                             "signed_at": time.time(),
                             "last_valid_block_height": last_valid}
        self.journal.transition(operation_id, "prepared",
                                **transition_fields)
        sig = await self.rpc.send_raw(base64.b64encode(bytes(signed)).decode())
        if not sig:
            # The HTTP/RPC layer collapses transport failure, server failure and
            # an absent result into None.  The signed transaction may therefore
            # have landed; its deterministic signature remains queryable.
            return False, f"sendTransaction outcome unknown: {expected_sig}"
        if str(sig) != expected_sig:
            # Never replace the signature derived from the signed bytes with an
            # inconsistent response.  Query the expected signature on restart.
            return False, "sendTransaction returned an unexpected signature"
        self.journal.transition(operation_id, "broadcast", signature=expected_sig,
                                accepted_at=time.time())
        for _ in range(20):                       # ~40s confirmation window
            await asyncio.sleep(2)
            st = await self.rpc.signature_status(sig)
            if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
                if st.get("err") is None:
                    self.journal.transition(operation_id, "confirmed",
                                            confirmed_at=time.time())
                    return True, sig
                if await self._mark_chain_failed(operation_id):
                    return False, f"tx failed on-chain: {sig}"
                return False, (f"tx failed on-chain; fee reconciliation "
                               f"pending: {sig}")
        # Ambiguous, deliberately nonterminal.  A later confirmation is
        # recovered on startup; no second swap may begin while this is pending.
        return False, f"unconfirmed after 40s: {sig}"

    @staticmethod
    def _tx_wallet_balances(tx: dict, wallet: str, mint: str) -> dict | None:
        """Exact raw wallet balances on both sides of the confirmed tx."""
        meta = tx.get("meta") or {}
        message = ((tx.get("transaction") or {}).get("message") or {})
        keys = message.get("accountKeys") or []
        pubkeys = [str(k.get("pubkey")) if isinstance(k, dict) else str(k)
                   for k in keys]
        try:
            wallet_i = pubkeys.index(wallet)
            pre_lamports = _rpc_uint(
                (meta.get("preBalances") or [])[wallet_i])
            post_lamports = _rpc_uint(
                (meta.get("postBalances") or [])[wallet_i])
            if pre_lamports is None or post_lamports is None:
                return None
        except (ValueError, TypeError, IndexError):
            return None

        def token_raw(name: str) -> int:
            total = 0
            for row in meta.get(name) or []:
                if row.get("owner") != wallet or row.get("mint") != mint:
                    continue
                amount = (row.get("uiTokenAmount") or {}).get("amount")
                raw = _rpc_uint(amount)
                if raw is None:
                    raise ValueError("raw token balance missing")
                total += raw
            return total

        try:
            return {
                "wallet_pre_token_raw": token_raw("preTokenBalances"),
                "wallet_post_token_raw": token_raw("postTokenBalances"),
                "wallet_pre_lamports": pre_lamports,
                "wallet_post_lamports": post_lamports,
            }
        except (TypeError, ValueError):
            return None

    async def _wallet_state_matches(self, operation: dict) -> bool:
        fill = operation.get("observed_fill") or {}
        try:
            expected_token = _stored_uint(fill["wallet_post_token_raw"])
            expected_lamports = _stored_uint(fill["wallet_post_lamports"])
        except (KeyError, TypeError):
            return False
        if expected_token is None or expected_lamports is None:
            return False
        current = await self.rpc.wallet_balances(
            operation["wallet"], operation["mint"])
        if not isinstance(current, dict):
            return False
        try:
            current_token = _stored_uint(current["token_raw"])
            current_lamports = _stored_uint(current["lamports"])
            return (current_token is not None
                    and current_lamports is not None
                    and current_token == expected_token
                    and current_lamports == expected_lamports)
        except (KeyError, TypeError):
            return False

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
                balances = self._tx_wallet_balances(tx, wallet, mint)
                if balances is None:
                    return None
                for ev in parse_swaps(tx, wallet):
                    if (ev["mint"] == mint and ev["side"] == side
                            and ev["sol_amount"] and ev["token_amount"]):
                        sol = (ev["sol_amount"] + fee if side == "BUY"
                               else max(ev["sol_amount"] - fee, 0.0))
                        return {"qty": ev["token_amount"],
                                "sol": sol, "src": "chain",
                                "fee_sol": fee,
                                "block_time": tx.get("blockTime"),
                                **balances}
                return None       # parsed, no matching leg — don't spin
            await asyncio.sleep(2)
        return None

    async def buy(self, tok: Token, sol: float, *, context: dict | None = None
                  ) -> tuple[bool, str, dict | None]:
        if not self._admit_operation():
            return False, "live state integrity or transaction recovery blocks trading", None
        operation_id = None
        try:
            requested_sol = float(sol)
            sol = min(requested_sol, self.cfg.copy.max_sol_per_trade)
            operation_context = dict(context or {})
            operation_context.update({
                "live_requested_sol": requested_sol,
                "live_executed_sol": sol,
                "live_cap_clipped": sol < requested_sol,
            })
            quote = await S.jup_quote(SOL_MINT, tok.mint, int(sol * 1e9),
                                      self.cfg.copy.slippage_bps,
                                      priority="actual_trade")
            if not quote or not quote.get("outAmount"):
                self._release_admission_if_safe(None)
                return False, "no route", None
            try:
                operation = self.journal.prepare(
                    side="BUY", mint=tok.mint, requested_raw=int(sol * 1e9),
                    requested_notional_sol=sol, wallet=str(self.kp.pubkey()),
                    quote=quote, context=operation_context)
            except PendingLiveOperationError:
                self._release_admission_if_safe(None)
                return False, "live transaction recovery required", None
            operation_id = operation["id"]
            self._admitted_operation_id = operation_id
            ok, detail = await self._swap(quote, operation_id)
            if not ok:
                self._release_admission_if_safe(operation_id)
                return False, detail, None
            fill = await self._fill(detail, tok.mint, "BUY")
            if fill is None:
                return False, f"confirmed fill unavailable: {detail}", None
            self.journal.transition(operation_id, "confirmed",
                                    observed_fill=fill,
                                    fill_observed_at=time.time())
            fill["operation_id"] = operation_id
            return True, detail, fill
        except BaseException:
            self._abandon_unsigned_owned(operation_id)
            self._release_admission_if_safe(operation_id)
            raise

    async def sell(self, pos: Position, fraction: float, *,
                   context: dict | None = None
                   ) -> tuple[bool, str, dict | None]:
        if not self._admit_operation():
            return False, "live state integrity or transaction recovery blocks trading", None
        operation_id = None
        try:
            # decimals were captured on the Position at buy time; a live RPC read
            # only ever CONFIRMS them — guessing 10^6 on an RPC miss once sold
            # 0.1% of a 9-decimals stack while booking a full exit
            decimals = pos.decimals
            info = await self.rpc.mint_info(pos.mint)
            if info:
                decimals = info["decimals"]
            evidence = pos.evidence if isinstance(pos.evidence, dict) else {}
            persisted_raw = evidence.get("wallet_token_raw")
            if (not isinstance(persisted_raw, int)
                    or isinstance(persisted_raw, bool) or persisted_raw < 0):
                self._release_admission_if_safe(None)
                return False, "exact persisted token balance unavailable", None
            try:
                frac = Decimal(str(fraction))
            except (InvalidOperation, ValueError):
                self._release_admission_if_safe(None)
                return False, "invalid sell fraction", None
            if not frac.is_finite() or frac <= 0 or frac > 1:
                self._release_admission_if_safe(None)
                return False, "invalid sell fraction", None
            raw = int((Decimal(persisted_raw) * frac).to_integral_value(
                rounding=ROUND_DOWN))
            if raw <= 0:
                self._release_admission_if_safe(None)
                return False, "nothing to sell", None
            quote = await S.jup_quote(pos.mint, SOL_MINT, raw,
                                      self.cfg.copy.slippage_bps,
                                      priority="actual_trade")
            if not quote or not quote.get("outAmount"):
                self._release_admission_if_safe(None)
                return False, "no exit route", None
            try:
                operation = self.journal.prepare(
                    side="SELL", mint=pos.mint, requested_raw=raw,
                    requested_fraction=fraction, wallet=str(self.kp.pubkey()),
                    quote=quote, context=context or {})
            except PendingLiveOperationError:
                self._release_admission_if_safe(None)
                return False, "live transaction recovery required", None
            operation_id = operation["id"]
            self._admitted_operation_id = operation_id
            ok, detail = await self._swap(quote, operation_id)
            if not ok:
                self._release_admission_if_safe(operation_id)
                return False, detail, None
            fill = await self._fill(detail, pos.mint, "SELL")
            if fill is None:
                return False, f"confirmed fill unavailable: {detail}", None
            self.journal.transition(operation_id, "confirmed",
                                    observed_fill=fill,
                                    fill_observed_at=time.time())
            fill["operation_id"] = operation_id
            return True, detail, fill
        except BaseException:
            self._abandon_unsigned_owned(operation_id)
            self._release_admission_if_safe(operation_id)
            raise
