"""C4 MINER DRIP (plan-grader-overhaul-2026-08-11 §6): the wallet-miner's
collected library drips through the judge — deduped against graded.json +
the permanent grade history BEFORE any call, under its own restart-
surviving daily ration AND the master governor's lowest-priority line,
on spare keys only, via="miner" provenance on every record."""
import asyncio
import contextlib
import json
import time

import pytest

from memehound import gradegovernor, minerdrip, revalpool
from memehound.minerdrip import Drip
from memehound.models import WalletEvent
from memehound.scout import Store

W1 = "MINERWALLETAAAAAAAAAAAAAAAAAAA1"
W2 = "MINERWALLETBBBBBBBBBBBBBBBBBBB2"
W3 = "MINERWALLETCCCCCCCCCCCCCCCCCCC3"
DUP = "ALREADYGRADEDXXXXXXXXXXXXXXXXXX"
HIST = "INHISTORYYYYYYYYYYYYYYYYYYYYYYY"
SEATED = "SEATEDZZZZZZZZZZZZZZZZZZZZZZZZZ"


def _lib(cfg, wallets, partial=None):
    path = f"{cfg.data_dir}/coin-winners.jsonl"
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for w in wallets:
            fh.write(json.dumps({"wallet": w, "mint": "M", "tags": []})
                     + "\n")
        if partial is not None:
            fh.write(json.dumps({"wallet": partial})[:-4])  # mid-append


def _history(cfg, wallets):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(f"{cfg.data_dir}/graded-history.jsonl", "a",
              encoding="utf-8") as fh:
        for w in wallets:
            fh.write(json.dumps({"t": 1.0, "ev": "grade", "wallet": w})
                     + "\n")


def _events_pass(w, now):
    out = []
    for i in range(5):
        out += [WalletEvent(wallet=w, side="BUY", mint=f"m{i}",
                            token_amount=1000.0, sol_amount=1.0,
                            sig=f"b{i}", ts=now - 3600 * (i + 1)),
                WalletEvent(wallet=w, side="SELL", mint=f"m{i}",
                            token_amount=1000.0, sol_amount=1.5,
                            sig=f"s{i}", ts=now - 3600 * (i + 1) + 600)]
    return out


class _Pool:
    def __init__(self, rung="rung"):
        self.rung = rung

    def pick(self):
        return self.rung


@pytest.fixture()
def env(cfg, monkeypatch):
    cfg._d["scout"]["miner_drip"] = True
    walked = []
    events = {}

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        walked.append((rpc, w))
        return events.get(w, [])

    monkeypatch.setattr(minerdrip, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: _Pool())
    # per-test cache isolation for the module-level history-seen cache
    monkeypatch.setattr(minerdrip, "_seen_cache", {})
    store = Store(cfg.data_dir)
    return cfg, store, walked, events


def _sweep(cfg, store, **kw):
    return asyncio.run(minerdrip.sweep(cfg, store, **kw))


def test_dedupe_happens_before_any_call(env):
    cfg, store, walked, events = env
    store.graded[DUP] = {"at": 1.0, "passed": False}
    store.wallets[SEATED] = {"net_sol": 5.0}
    _history(cfg, [HIST])
    _lib(cfg, [DUP, HIST, SEATED, W1, DUP])
    res = _sweep(cfg, store)
    # ONLY the fresh wallet was walked; the four dupe rows cost zero calls
    assert [w for _, w in walked] == [W1]
    assert res["checked"] == 1 and res["deduped"] == 4


def test_via_miner_provenance_on_the_record(env):
    cfg, store, walked, events = env
    now = time.time()
    _lib(cfg, [W1])
    events[W1] = _events_pass(W1, now)
    res = _sweep(cfg, store)
    assert res == {"checked": 1, "passed": 1, "near": 0, "failed": 0,
                   "deduped": 0}
    row = store.graded[W1]
    assert row["via"] == "miner" and row["first_via"] == "miner"
    assert row["passed"] is True


def test_own_ration_binds_and_survives_restart(env):
    cfg, store, walked, events = env
    cfg._d["scout"]["miner_grades_per_day"] = 2
    _lib(cfg, [W1, W2, W3])
    assert _sweep(cfg, store)["checked"] == 2
    # restart: a brand-new Drip still refuses — governor, not meter
    assert Drip(cfg.data_dir).ration_left(2) == 0
    assert _sweep(cfg, store)["checked"] == 0
    assert [w for _, w in walked] == [W1, W2]


def test_cursor_never_rereads_consumed_rows(env):
    cfg, store, walked, events = env
    _lib(cfg, [W1])
    _sweep(cfg, store)
    store.graded.clear()            # even with graded.json capped away…
    _sweep(cfg, store)
    assert [w for _, w in walked] == [W1]   # …the cursor is past the row
    _lib(cfg, [W2])                 # new ore appended later is picked up
    _sweep(cfg, store)
    assert [w for _, w in walked] == [W1, W2]


def test_governor_stops_the_drip_first_and_batch_resumes(env, monkeypatch):
    cfg, store, walked, events = env

    class _Gov:
        def __init__(self, grant):
            self.grant = grant

        def allow(self, line, now=None):
            assert line == "miner"       # the drip rides the LOWEST line
            return self.grant > 0

        def spend(self, line, n=None, now=None):
            self.grant -= 1

        @contextlib.contextmanager
        def walk(self, line, rpc=None, now=None):
            self.spend(line)
            yield self

    gov = _Gov(grant=1)
    monkeypatch.setattr(minerdrip.gradegovernor, "for_cfg", lambda _c: gov)
    _lib(cfg, [W1, W2, W3])
    assert _sweep(cfg, store)["checked"] == 1
    gov.grant = 5                        # ration re-accrues → drip resumes
    assert _sweep(cfg, store)["checked"] == 2
    assert [w for _, w in walked] == [W1, W2, W3]   # nothing lost, no rewalk


def test_pool_dry_means_idle_never_the_paid_key(env, monkeypatch):
    cfg, store, walked, events = env
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: None)
    _lib(cfg, [W1])
    assert _sweep(cfg, store)["checked"] == 0
    assert walked == []


def test_dry_rungs_use_alchemy_overflow(env, monkeypatch):
    cfg, store, walked, events = env
    cfg._d["alchemy"]["grader_url"] = "https://alchemy.example/v2/KEY"
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: _Pool(rung=None))
    _lib(cfg, [W1])
    assert _sweep(cfg, store)["checked"] == 1
    assert walked[0][0].url == "https://alchemy.example/v2/KEY"


def test_partial_trailing_line_is_never_consumed(env):
    cfg, store, walked, events = env
    _lib(cfg, [W1], partial=W2)          # miner caught mid-append
    _sweep(cfg, store)
    assert [w for _, w in walked] == [W1]
    # the append completes: the wallet is judged next sweep, exactly once
    with open(f"{cfg.data_dir}/coin-winners.jsonl", "a",
              encoding="utf-8") as fh:
        fh.write(json.dumps({"wallet": W2})[-4:] + "\n")
    _sweep(cfg, store)
    assert [w for _, w in walked] == [W1, W2]


def test_junk_rows_are_skipped_never_a_crash(env):
    cfg, store, walked, events = env
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(f"{cfg.data_dir}/coin-winners.jsonl", "a",
              encoding="utf-8") as fh:
        fh.write("not-json\n")
        fh.write(json.dumps({"no_wallet": 1}) + "\n")
        fh.write(json.dumps({"wallet": "short"}) + "\n")
        fh.write(json.dumps({"wallet": W1}) + "\n")
    assert _sweep(cfg, store)["checked"] == 1
    assert [w for _, w in walked] == [W1]


def test_flag_defaults_off_and_inert(cfg):
    assert cfg.scout.miner_drip is False
    assert cfg.scout.miner_grades_per_day == 2250
    store = Store(cfg.data_dir)
    res = asyncio.run(minerdrip.sweep(cfg, store))
    assert res == {"checked": 0, "passed": 0, "near": 0, "failed": 0,
                   "deduped": 0}


def test_miner_rejects_are_not_benched(env, monkeypatch):
    # deliberate deviation from plan item 1 (documented in minerdrip.py):
    # ~2,000 fails/day would blow the bench line ~10x past the plan's own
    # budget table; the permanent history dedupe already guarantees a
    # miner reject never costs a second call
    from memehound import bench
    cfg, store, walked, events = env
    cfg._d["scout"]["bench_enabled"] = True
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))
    store._bench = bench.for_cfg(cfg)
    _lib(cfg, [W1])                      # zero events -> hard fail
    res = _sweep(cfg, store)
    assert res["failed"] == 1
    assert W1 not in store._bench.wallets
