"""Fresh-wallet miner: fast pass filters shape (buyers/SOL/timing/bundle),
deep pass classifies freshness from one fast-history page, the miner
budgets deep passes hourly and emits mark + audit — watch-only, off at 0."""
import asyncio
import time
from types import SimpleNamespace

from memehound.freshminer import FreshMiner, deep_pass, fast_pass

NOW = time.time()


def launch(n_buyers=20, sol_each=1.0, sol_step=0.07, span=120.0,
           same_size=False, dev_sold=False, age=300.0, mint="M1"):
    buyers = {}
    for i in range(n_buyers):
        buyers[f"w{i}"] = {"tok": 1.0,
                           "sol": (sol_each if same_size
                                   else sol_each + i * sol_step),
                           "t": 10.0 + (span * i / max(n_buyers - 1, 1))}
    return SimpleNamespace(mint=mint, symbol="TST", buyers=buyers,
                           dev_sold=dev_sold, age_s=age, price_sol=1e-9)


def test_fast_pass_accepts_organic_cluster():
    fp = fast_pass(launch())
    assert fp and fp["n"] == 20 and fp["span_s"] <= 120.0
    assert fp["wallets"][0] == "w19"          # biggest buyer first


def test_fast_pass_vetoes():
    assert fast_pass(launch(n_buyers=5)) is None            # too few
    assert fast_pass(launch(sol_each=0.1, sol_step=0.005)) is None   # <8 SOL
    assert fast_pass(launch(span=2000)) is None             # not compressed
    assert fast_pass(launch(same_size=True)) is None        # bundle-shaped
    assert fast_pass(launch(dev_sold=True)) is None         # dev out


class FakeRpc:
    def __init__(self, pages):
        self.pages = pages
    async def transactions_for_address(self, addr, limit=100,
                                       pagination_token=None):
        return self.pages.get(addr), None


def page(n_txs, age_d):
    return [{"blockTime": NOW - i} for i in range(n_txs - 1)] + \
           [{"blockTime": NOW - age_d * 86400}]


def test_deep_pass_classifies():
    rpc = FakeRpc({"a": page(20, 2),        # fresh: thin + 2 days old
                   "b": page(100, 1),       # busy: >=100 txs -> old
                   "c": page(30, 30),       # thin but a month old
                   "d": None})              # unsupported -> unknown
    dp = asyncio.run(deep_pass(rpc, ["a", "b", "c", "d"], NOW))
    assert (dp["checked"], dp["fresh"], dp["old"], dp["unknown"]) == (3, 1, 1, 1)
    assert dp["fresh_ratio"] == 0.33


class Audit:
    def __init__(self): self.rows = []
    def write(self, *a, **k): self.rows.append((a, k))


class Shadow:
    def __init__(self): self.marks = []
    def mark(self, kind, tok, extra=None):
        self.marks.append({"mint": tok.mint, "kind": kind,
                           "f": dict(extra or {})})
        return self.marks[-1]


def make_miner(budget=8):
    rpc = FakeRpc({f"w{i}": page(15, 1.0) for i in range(25)})
    trader = SimpleNamespace(shadow=Shadow())
    return FreshMiner(rpc, trader, lambda *_: None, Audit(),
                      deep_per_hour=budget), trader


def test_miner_emits_mark_and_audit():
    m, trader = make_miner()
    l = launch()
    m.consider(l)
    assert len(m.queue) == 1
    asyncio.run(m.tick({l.mint: l}, solp=150.0, now=NOW))
    assert trader.shadow.marks[0]["kind"] == "fresh-cluster"
    assert trader.shadow.marks[0]["f"]["fresh"] == 8      # all thin+young
    assert m.audit.rows[0][0][1] == "fresh-cluster"
    m.consider(l)                                          # once per mint
    assert m.queue == []


def test_budget_zero_is_off_and_hourly_cap_holds():
    m, trader = make_miner(budget=0)
    l = launch()
    m.consider(l)
    assert m.queue == []                                   # off: no queueing
    m2, trader2 = make_miner(budget=1)
    a, b = launch(mint="A"), launch(mint="B")
    m2.consider(a); m2.consider(b)
    asyncio.run(m2.tick({"A": a, "B": b}, 150.0, now=NOW))
    asyncio.run(m2.tick({"A": a, "B": b}, 150.0, now=NOW))  # budget spent
    assert len(trader2.shadow.marks) == 1
