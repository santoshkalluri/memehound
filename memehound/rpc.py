"""Solana JSON-RPC client + the swap parser shared by tracker and scout.

Reads need no SDK — plain JSON-RPC over HTTP. The parser reconstructs what a
wallet actually did from pre/post balances, which works across every DEX and
aggregator without decoding a single program instruction.
"""
from __future__ import annotations

import sys
from collections import OrderedDict

from .http import HTTP
from .models import SOL_MINT, USDC_MINT, USDT_MINT

LAMPORTS = 1_000_000_000
STABLES = {USDC_MINT, USDT_MINT}


PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

# Solana transaction version the client can read (2026-09-21): mainnet
# ships version-1 transactions now, and a getTransaction asked with
# ``maxSupportedTransactionVersion: 0`` answers JSON-RPC -32015 for every
# one of them ("Transaction version (1) is not supported by the
# requesting client"). The tracker read that as a plain fetch miss for
# days and released the trades as irrecoverable. Every getTransaction /
# getTransactionsForAddress call site asks for THIS value. Bump it when
# Solana ships version 2 and the provider starts answering -32015 again
# (the Rpc says so once per process; the tracker files the miss as
# ``unsupported-tx-version`` and keeps the fetch owed).
MAX_TX_VERSION = 1
RPC_UNSUPPORTED_TX_VERSION = -32015     # the JSON-RPC error code
_UNSUPPORTED_SAID = False               # the loud line, once per process
_UNSUPPORTED_SIGS_MAX = 4096            # refused signatures remembered


def unsupported_tx_version_error(obj) -> bool:
    """True when ``obj`` is a JSON-RPC error envelope (or a bare error)
    for a transaction version newer than MAX_TX_VERSION."""
    if not isinstance(obj, dict):
        return False
    err = obj.get("error", obj)
    return (isinstance(err, dict)
            and err.get("code") == RPC_UNSUPPORTED_TX_VERSION)


def _rpc_uint(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit() \
            and (value == "0" or not value.startswith("0")):
        return int(value)
    return None


class Rpc:
    def __init__(self, url: str, fallback_url: str | None = None,
                 day_call_budget: int = 0, say=None,
                 persist_path: str | None = None,
                 extra_fallbacks: list[str] | None = None,
                 read_only: bool = False, label: str | None = None):
        self.persist_path = persist_path   # day-calls survive restarts
        # the keyring name of the key this client rides (pool rungs, the
        # alchemy grader): the grading governor books calls per key by it
        self.label = label
        # cold attack F-2 (2026-09-21): a passive command beside the daemon
        # LOADS the day count from persist_path (so it respects the budget
        # it can see) but never writes it back — its 200-call-boundary
        # rewrite carried a stale snapshot over the daemon's count and a
        # restart refunded the difference.
        self.read_only = bool(read_only)
        self.url = url
        # a keyed provider at its monthly cap answers EVERY call with
        # -32429 until reset — the public node is starved but alive
        self.fallback_url = (fallback_url if fallback_url is not None
                             else (PUBLIC_RPC if url != PUBLIC_RPC else None))
        # rungs BETWEEN the named fallback and the public floor (e.g. an
        # idle Alchemy key): a capped fallback advances here before public
        self._ladder = [u for u in (extra_fallbacks or []) if u]
        # demotion is probation, not exile: providers reset day/month caps,
        # but a popped rung never came back and days-long daemons ended up
        # riding the starved public node forever. Restore at UTC day change;
        # a still-capped rung re-demotes at the cost of one failed call.
        self._fallback0 = self.fallback_url
        self._ladder0 = list(self._ladder)
        self._ladder_day: int | None = None
        self._id = 0
        self._method_down: dict[str, float] = {}  # method -> retry-after ts
        self._primary_down_until = 0.0
        # daily billed-call budget on the primary key (0 = off): past it,
        # overflow rides the failover ladder for the rest of the UTC day.
        # Governors, not meters, protect a credit pool (2026-07-07).
        self.day_call_budget = int(day_call_budget or 0)
        self.say = say or (lambda *_: None)
        self._day = None
        self._day_calls = 0
        # -32015 (transaction version newer than MAX_TX_VERSION): a typed
        # miss. call() answers None like any error, but remembers WHICH
        # signature was refused so the tracker can file it as a client
        # bug (never counted toward its release cap) — see
        # unsupported_tx_version(). Bounded, oldest forgotten.
        self._unsupported_sigs: OrderedDict[str, None] = OrderedDict()
        self.unsupported_tx_version_total = 0

    def _note_unsupported(self, params, err: dict) -> None:
        """A -32015 answer for ``params`` (getTransaction-style: the
        signature first). Loud once per process; counted always."""
        global _UNSUPPORTED_SAID
        self.unsupported_tx_version_total += 1
        sig = params[0] if isinstance(params, list) and params else None
        if isinstance(sig, str) and sig:
            self._unsupported_sigs[sig] = None
            self._unsupported_sigs.move_to_end(sig)
            while len(self._unsupported_sigs) > _UNSUPPORTED_SIGS_MAX:
                self._unsupported_sigs.popitem(last=False)
        if not _UNSUPPORTED_SAID:
            _UNSUPPORTED_SAID = True
            line = (f"⚠ rpc -32015: the provider refuses a transaction "
                    f"version newer than this client's "
                    f"maxSupportedTransactionVersion={MAX_TX_VERSION} — "
                    f"every such fetch is a typed miss (unsupported-tx-"
                    f"version), kept owed, never released; bump "
                    f"memehound.rpc.MAX_TX_VERSION and restart. Provider "
                    f"said: {str(err.get('message', ''))[:160]}")
            print(line, file=sys.stderr, flush=True)
            self.say(line)

    def unsupported_tx_version(self, sig: str) -> bool:
        """Did the provider refuse ``sig`` with -32015 (a version this
        client cannot read)? The tracker asks after a None fetch."""
        return sig in self._unsupported_sigs

    def _maybe_restore_ladder(self):
        """New UTC day: put demoted rungs back on probation."""
        import time
        d = time.gmtime().tm_yday
        if self._ladder_day is None:
            self._ladder_day = d
            return
        if d != self._ladder_day:
            self._ladder_day = d
            if (self.fallback_url != self._fallback0
                    or self._ladder != self._ladder0):
                self.fallback_url = self._fallback0
                self._ladder = list(self._ladder0)
                self.say("☀ rpc failover ladder restored for the new UTC day")

    def _next_rung(self) -> str:
        """The rung below the current fallback: remaining ladder entries
        first, then the public floor."""
        while self._ladder:
            rung = self._ladder.pop(0)
            if rung != self.fallback_url:
                return rung
        return PUBLIC_RPC

    def unavailable(self, method: str) -> bool:
        import time
        return time.time() < self._method_down.get(method, 0.0)

    def _load_calls(self, day: int) -> int:
        if not self.persist_path:
            return 0
        try:
            import json
            d = json.load(open(self.persist_path, encoding="utf-8"))
            return int(d["calls"]) if int(d.get("day", -1)) == day else 0
        except (OSError, ValueError, KeyError):
            return 0

    def _persist_calls(self):
        if self.read_only or not self.persist_path:   # cold attack F-2
            return
        try:
            import json
            import os
            tmp = self.persist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"day": self._day, "calls": self._day_calls}, fh)
            os.replace(tmp, self.persist_path)
        except OSError:
            pass

    def day_budget_left(self) -> int | None:
        """Remaining billed calls in today's ration (None = unbudgeted).
        Read-only peek for pool schedulers; rolls the day lazily the same
        way _budgeted_url does."""
        if not self.day_call_budget:
            return None
        import time
        d = time.gmtime().tm_yday
        if d != self._day:
            self._day = d
            self._day_calls = self._load_calls(d)
        return max(0, self.day_call_budget - self._day_calls)

    def _budgeted_url(self, n: int = 1) -> str:
        """Count n billed calls against today's budget; return the URL they
        ride (primary, or the ladder once the budget is spent)."""
        import time
        if not self.day_call_budget:
            return self.url
        d = time.gmtime().tm_yday
        if d != self._day:
            self._day = d
            self._day_calls = self._load_calls(d)   # restart-survivor
        before = self._day_calls
        self._day_calls += n
        if (self.persist_path and not self.read_only          # F-2
                and before // 200 != self._day_calls // 200):
            self._persist_calls()
        if self._day_calls > self.day_call_budget and self.fallback_url:
            if self._day_calls - n <= self.day_call_budget:   # first crossing
                self.say(f"🌧 rpc daily call budget "
                         f"({self.day_call_budget:,}) spent — overflow rides "
                         f"the failover ladder until UTC midnight")
            return self.fallback_url
        return self.url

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
        self._maybe_restore_ladder()
        url = self._budgeted_url()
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
            if err.get("code") == RPC_UNSUPPORTED_TX_VERSION:
                # a version this client cannot read: not a quota, not a
                # transient — no retry, no bench, a typed miss
                self._note_unsupported(params, err)
                return None
            if err.get("code") in (429, -32429):
                capped = "max usage" in str(err.get("message", "")).lower()
                if capped and url == self.url and self.fallback_url:
                    self._primary_down_until = time.time() + 600
                    url = self.fallback_url   # retry on the fallback now
                    continue
                if (capped and url == self.fallback_url
                        and self.fallback_url != PUBLIC_RPC):
                    # this rung capped too — advance down the ladder; the
                    # public node is always the final floor
                    self.fallback_url = url = self._next_rung()
                    continue
                if attempt == 0:
                    await asyncio.sleep(0.8 + random.random() * 0.4)
                    continue
                self._method_down[method] = time.time() + 600
            return None
        return None

    async def batch_call(self, method: str, params_list: list[list],
                         chunk_size: int = 20) -> list:
        """JSON-RPC batch call for same-method reads.

        Providers bill by RPC method, but batching collapses many logical reads
        into fewer HTTP round trips and keeps connection pacing useful. If a
        provider rejects batch payloads, fall back to the normal single-call path.
        """
        import asyncio
        import random
        import time
        if not params_list:
            return []
        self._maybe_restore_ladder()
        out: list = []
        for i in range(0, len(params_list), chunk_size):
            chunk = params_list[i:i + chunk_size]
            if self.unavailable(method):
                out.extend([None] * len(chunk))
                continue
            url = self._budgeted_url(len(chunk))   # providers bill per method
            if self.fallback_url and time.time() < self._primary_down_until:
                url = self.fallback_url
            vals = [None] * len(chunk)
            pending = list(enumerate(chunk))
            for attempt in range(2):
                id_to_local = {}
                payload = []
                for local_i, params in pending:
                    self._id += 1
                    id_to_local[self._id] = local_i
                    payload.append({"jsonrpc": "2.0", "id": self._id,
                                    "method": method, "params": params})
                res = await HTTP.post_json(url, payload)
                whole_err = res.get("error") if isinstance(res, dict) else None
                if whole_err:
                    code = whole_err.get("code")
                    if code not in (429, -32429):
                        singles = await asyncio.gather(
                            *(self.call(method, params)
                              for _, params in pending))
                        for (local_i, _), val in zip(pending, singles):
                            vals[local_i] = val
                        pending = []
                        break
                    capped = "max usage" in str(
                        whole_err.get("message", "")).lower()
                    if capped and url == self.url and self.fallback_url:
                        self._primary_down_until = time.time() + 600
                        url = self.fallback_url
                        continue
                    if (capped and url == self.fallback_url
                            and self.fallback_url != PUBLIC_RPC):
                        # same ladder as call(): remaining rungs before public
                        self.fallback_url = url = self._next_rung()
                        continue
                    if attempt == 0:
                        await asyncio.sleep(0.8 + random.random() * 0.4)
                        continue
                    if code in (429, -32429):
                        self._method_down[method] = time.time() + 600
                    break
                if not isinstance(res, list):
                    sub = await self._split_or_single(
                        method, pending, max(1, len(pending) // 2))
                    for (local_i, _), val in zip(pending, sub):
                        vals[local_i] = val
                    pending = []
                    break
                retry = []
                capped = False
                for item in res:
                    if not isinstance(item, dict):
                        continue
                    local_i = id_to_local.get(item.get("id"))
                    if local_i is None:
                        continue
                    err = item.get("error")
                    if err is None:
                        self._method_down.pop(method, None)
                        vals[local_i] = item.get("result")
                        continue
                    if err.get("code") == RPC_UNSUPPORTED_TX_VERSION:
                        self._note_unsupported(chunk[local_i], err)
                        continue                # typed miss, stays None
                    if err.get("code") in (429, -32429):
                        capped = capped or "max usage" in str(
                            err.get("message", "")).lower()
                        retry.append((local_i, chunk[local_i]))
                if not retry:
                    break
                if capped and url == self.url and self.fallback_url:
                    self._primary_down_until = time.time() + 600
                    url = self.fallback_url
                    pending = retry
                    continue
                if (capped and url == self.fallback_url
                        and self.fallback_url != PUBLIC_RPC):
                    self.fallback_url = url = PUBLIC_RPC
                    pending = retry
                    continue
                if attempt == 0:
                    await asyncio.sleep(0.8 + random.random() * 0.4)
                    pending = retry
                    continue
                self._method_down[method] = time.time() + 600
            out.extend(vals)
        return out

    async def _split_or_single(self, method: str,
                               pending: list[tuple[int, list]],
                               chunk_size: int) -> list:
        """Retry a rejected batch as smaller batches before single calls."""
        if not pending:
            return []
        if len(pending) == 1:
            return [await self.call(method, pending[0][1])]
        params = [params for _, params in pending]
        return await self.batch_call(method, params, max(1, chunk_size))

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

    async def holder_table(self, mint: str, top_n: int = 20) -> dict | None:
        """{address: uiAmount} for the top holders EXCLUDING the largest (the
        AMM pool vault), for insiderflow's holder-table diffing. Reuses the
        same getTokenLargestAccounts read as top10_pct — a warden pass that
        already called top10_pct pays nothing extra to also read the table
        (the RPC layer is not cached, so callers that need both should read
        once via this and derive the pct; here we keep it a plain second
        method to avoid disturbing top10_pct's callers)."""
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
            rows = [(str(v["address"]), float(v["uiAmount"] or 0))
                    for v in res["value"]]
        except (TypeError, KeyError, ValueError):
            return None
        if not rows:
            return None
        # drop the single biggest account (pool vault), keep the next top_n
        rows.sort(key=lambda r: r[1], reverse=True)
        return {a: b for a, b in rows[1:top_n + 1] if b > 0}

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
        return await self.signatures_page(addr, limit, before) or []

    async def signatures_page(self, addr: str, limit: int = 20,
                              before: str | None = None) -> list | None:
        """Like signatures(), but a call that did not complete (method
        circuit open, transport error, RPC error) is None — never an
        empty page. The wallet poller needs the difference (1D,
        2026-09-10): an empty page is positive evidence, None is not."""
        opts: dict = {"limit": limit}
        if before:
            opts["before"] = before
        res = await self.call("getSignaturesForAddress", [addr, opts])
        return res if isinstance(res, list) else None

    async def transaction(self, sig: str):
        return await self.call("getTransaction", [sig, {
            "encoding": "jsonParsed",
            "maxSupportedTransactionVersion": MAX_TX_VERSION,
            "commitment": "confirmed",
        }])

    async def transactions_for_address(self, addr: str, limit: int = 100,
                                       pagination_token: str | None = None):
        """Helius-only: full jsonParsed txs newest-first in ONE call
        (10 cr/100 txs vs a signature walk + per-tx fetches). Returns
        (items, pagination_token); (None, None) anywhere it's unsupported —
        callers fall back to the classic walk."""
        opts: dict = {"limit": limit, "transactionDetails": "full",
                      "encoding": "jsonParsed",
                      "maxSupportedTransactionVersion": MAX_TX_VERSION,
                      "commitment": "confirmed"}
        if pagination_token:
            opts["paginationToken"] = pagination_token
        res = await self.call("getTransactionsForAddress", [addr, opts])
        if not isinstance(res, dict):
            return None, None
        return res.get("data") or [], res.get("paginationToken")

    async def transactions(self, sigs: list[str], chunk_size: int = 20) -> list:
        params = [[sig, {"encoding": "jsonParsed",
                         "maxSupportedTransactionVersion": MAX_TX_VERSION,
                         "commitment": "confirmed"}] for sig in sigs]
        return await self.batch_call("getTransaction", params, chunk_size)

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

    async def block_height(self) -> int | None:
        """Confirmed block height used to prove a signed tx has expired."""
        return _rpc_uint(await self.call(
            "getBlockHeight", [{"commitment": "confirmed"}]))

    async def wallet_balances(self, wallet: str, mint: str) -> dict | None:
        """Current wallet SOL and mint balance in exact base units.

        Recovery compares these values to the confirmed transaction's post
        state before changing the local book.  None is deliberately distinct
        from an empty token-account list, which is an exact zero balance.
        """
        sol = await self.call("getBalance", [wallet, {"commitment": "confirmed"}])
        tokens = await self.call("getTokenAccountsByOwner", [
            wallet, {"mint": mint},
            {"encoding": "jsonParsed", "commitment": "confirmed"},
        ])
        if not isinstance(sol, dict) or not isinstance(tokens, dict):
            return None
        try:
            lamports = _rpc_uint(sol["value"])
            if lamports is None:
                return None
            token_raw = 0
            for row in tokens.get("value") or []:
                info = row["account"]["data"]["parsed"]["info"]
                amount = _rpc_uint(info["tokenAmount"]["amount"])
                if amount is None:
                    return None
                token_raw += amount
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        return {"lamports": lamports, "token_raw": token_raw}

    async def wallet_holdings(self, wallet: str) -> dict | None:
        """Wallet-wide SOL and nonzero SPL balances in exact base units."""
        sol = await self.call("getBalance", [wallet,
                                              {"commitment": "confirmed"}])
        token_results = []
        for program_id in (TOKEN_PROGRAM, TOKEN_2022):
            token_results.append(await self.call("getTokenAccountsByOwner", [
                wallet, {"programId": program_id},
                {"encoding": "jsonParsed", "commitment": "confirmed"},
            ]))
        if not isinstance(sol, dict) or any(
                not isinstance(result, dict) for result in token_results):
            return None
        try:
            lamports = _rpc_uint(sol["value"])
            if lamports is None:
                return None
            tokens: dict[str, dict[str, int]] = {}
            for result in token_results:
                for row in result.get("value") or []:
                    info = row["account"]["data"]["parsed"]["info"]
                    mint = str(info["mint"])
                    amount = info["tokenAmount"]
                    raw = _rpc_uint(amount["amount"])
                    decimals = _rpc_uint(amount["decimals"])
                    if (not mint or raw is None or decimals is None
                            or decimals > 18):
                        return None
                    previous = tokens.get(mint)
                    if previous and previous["decimals"] != decimals:
                        return None
                    if previous:
                        previous["raw"] += raw
                    else:
                        tokens[mint] = {"raw": raw, "decimals": decimals}
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        return {"lamports": lamports,
                "tokens": {mint: value for mint, value in tokens.items()
                           if value["raw"] != 0}}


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
