"""A JSON-RPC -32015 ("transaction version not supported by the requesting
client") is a client bug, not chain truth. The tracker must file it as its
own reason, never count it toward FETCH_MISS_MAX, never release the
signature as irrecoverable, and keep the fetch owed (durably) so the fixed
client picks it up. Drives the real Tracker; only RPC I/O is stubbed."""
import asyncio
from types import SimpleNamespace

import memehound.rpc as R
import memehound.tracker as T
from memehound.wallet_cursor_store import WalletCursorStore

ADDR = "WALLET_V1"
SIG = "SIG_V1"
V1_ERROR = {"code": -32015,
            "message": "Transaction version (1) is not supported by the "
                       "requesting client. Please try the request again "
                       "with the following configuration parameter: "
                       "\"maxSupportedTransactionVersion\": 1"}


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **f):
        self.rows.append({"stage": stage, "action": action, **f})

    def find(self, **kw):
        return [r for r in self.rows
                if all(r.get(k) == v for k, v in kw.items())]


class _ErrorDictRpc:
    """The stub the task names: transaction() hands back the -32015
    error dict itself."""
    def __init__(self):
        self.calls = 0

    def unavailable(self, method):
        return False

    async def signatures_page(self, addr, limit=25, before=None):
        return [{"signature": SIG, "blockTime": 200, "err": None}]

    async def transaction(self, sig):
        self.calls += 1
        return {"error": dict(V1_ERROR)}


class _RealContractRpc:
    """The real Rpc's contract: None, and unsupported_tx_version(sig)
    answers True for the refused signature."""
    def __init__(self):
        self.calls = 0
        self.refused = set()

    def unavailable(self, method):
        return False

    async def signatures_page(self, addr, limit=25, before=None):
        return [{"signature": SIG, "blockTime": 200, "err": None}]

    async def transaction(self, sig):
        self.calls += 1
        self.refused.add(sig)
        return None

    def unsupported_tx_version(self, sig):
        return sig in self.refused


class _PlainMissRpc(_RealContractRpc):
    async def transaction(self, sig):
        self.calls += 1
        return None

    def unsupported_tx_version(self, sig):
        return False


def _cfg(tmp_path):
    return SimpleNamespace(data_dir=str(tmp_path), tracker=SimpleNamespace(
        max_tx_per_poll=6, min_sol_amount=0.1, sensor_tx_per_day=0,
        sensor_wallet_tx_per_day=0, sensor_ladder=[], max_event_age_s=0))


def _tracker(tmp_path, rpc):
    aud = Aud()
    tr = T.Tracker(_cfg(tmp_path), rpc, audit=aud)
    tr.cursor_store = WalletCursorStore(str(tmp_path / "wallet-cursors.json"))
    tr.track(ADDR, priority=0)
    tr.cursor[ADDR] = "S0"
    return tr, aud


def _run_many(tr, n):
    async def go():
        for _ in range(n):
            await tr.process_sig(ADDR, SIG, origin="ws")
    asyncio.run(go())


def test_error_dict_is_a_typed_miss_that_stays_owed(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "_UNSUPPORTED_SAID", True)
    rpc = _ErrorDictRpc()
    tr, aud = _tracker(tmp_path, rpc)
    _run_many(tr, T.FETCH_MISS_MAX + 3)          # far past the release cap
    # never counted, never released
    assert (ADDR, SIG) not in tr._fetch_miss
    assert tr.irrecoverable_sig_total == 0
    assert not aud.find(action="irrecoverable-sig")
    assert not aud.find(reason="transaction-fetch-miss")
    # its own reason, and the fetch is still owed — in RAM and on disk
    rows = aud.find(stage="ingest", reason="unsupported-tx-version")
    assert rows and rows[0]["evidence"]["sig"] == SIG
    assert rows[0]["evidence"]["max_supported"] == R.MAX_TX_VERSION
    assert (ADDR, SIG) in tr._fetch_retry
    assert (ADDR, SIG) not in tr.seen
    tr.cursor_store.flush(force=True)
    assert SIG in WalletCursorStore(
        str(tmp_path / "wallet-cursors.json")).restore(ADDR)["owed"]


def test_real_contract_none_plus_flag_is_the_same_typed_miss(tmp_path,
                                                             monkeypatch):
    monkeypatch.setattr(R, "_UNSUPPORTED_SAID", True)
    rpc = _RealContractRpc()
    tr, aud = _tracker(tmp_path, rpc)
    _run_many(tr, T.FETCH_MISS_MAX + 3)
    assert (ADDR, SIG) not in tr._fetch_miss
    assert tr.irrecoverable_sig_total == 0
    assert aud.find(stage="ingest", reason="unsupported-tx-version")
    assert not aud.find(reason="transaction-fetch-miss")
    assert (ADDR, SIG) in tr._fetch_retry
    # no pointless 1.2 s re-fetch of a refused version: one call per try
    assert rpc.calls == T.FETCH_MISS_MAX + 3


def test_a_plain_miss_still_counts_and_releases(tmp_path, monkeypatch):
    """The A3 release path is untouched for a real miss (pruned history,
    dropped tx): the cap still frees the wallet's cursor."""
    monkeypatch.setattr(R, "_UNSUPPORTED_SAID", True)

    async def _no_wait(_s):            # the 1.2 s lag re-fetch, not waited
        return None
    monkeypatch.setattr(T.asyncio, "sleep", _no_wait)
    rpc = _PlainMissRpc()
    tr, aud = _tracker(tmp_path, rpc)
    _run_many(tr, T.FETCH_MISS_MAX)
    assert tr.irrecoverable_sig_total == 1
    assert aud.find(action="irrecoverable-sig",
                    reason="transaction-fetch-miss-cap")
    assert not aud.find(reason="unsupported-tx-version")
    assert (ADDR, SIG) not in tr._fetch_retry


def test_poll_lane_classifies_it_too(tmp_path, monkeypatch):
    """The retry lane is drained by the poll; a refused version there is
    the same typed miss (the poll reaches process_sig through the
    cursor-walk selection)."""
    monkeypatch.setattr(R, "_UNSUPPORTED_SAID", True)
    rpc = _ErrorDictRpc()
    tr, aud = _tracker(tmp_path, rpc)
    tr.cursor.pop(ADDR)                       # cursorless: retries drain first
    tr._retry_fetch(ADDR, SIG, count_miss=False)
    asyncio.run(tr.poll_wallet(ADDR))
    assert aud.find(stage="ingest", reason="unsupported-tx-version")
    assert (ADDR, SIG) in tr._fetch_retry
    assert ADDR not in tr.cursor              # never baselines over an owed fetch
