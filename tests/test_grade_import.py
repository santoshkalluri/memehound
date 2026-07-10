import asyncio
from types import SimpleNamespace


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_grade_wallets_saves_each_wallet_and_continues_timeouts(monkeypatch):
    from memehound import app as app_mod

    calls = []

    async def fake_wallet_history(rpc, wallet, max_swaps, max_tx,
                                  max_age_s, tx_chunk_size=20, cache=None):
        calls.append((rpc.name, wallet, tx_chunk_size))
        if wallet == "SLOW":
            await asyncio.sleep(0.05)
        return [wallet]

    def fake_grade(events, wallet):
        return SimpleNamespace(
            wallet=wallet,
            closed_trades=4,
            win_rate=1.0,
            net_sol=1.0,
            as_dict=lambda: {
                "wallet": wallet,
                "closed_trades": 4,
                "win_rate": 1.0,
                "net_sol": 1.0,
            },
        )

    monkeypatch.setattr(app_mod, "wallet_history", fake_wallet_history)
    monkeypatch.setattr(app_mod.scout_mod, "grade", fake_grade)
    monkeypatch.setattr(app_mod.scout_mod, "passes", lambda *_: True)
    monkeypatch.setattr(app_mod.scout_mod, "near_miss", lambda *_: False)

    class Store:
        def __init__(self):
            self.recorded = []
            self.saves = 0

        def graded_recently(self, wallet, ttl_h):
            return False

        def record(self, grade, passed, via, near=False):
            self.recorded.append((grade.wallet, passed, via, near))

        def save(self):
            self.saves += 1

    fake_app = SimpleNamespace(
        cfg=SimpleNamespace(
            scout=SimpleNamespace(regrade_after_h=24, swaps_per_wallet=2),
            grade=SimpleNamespace(wallet_timeout_s=0.01,
                                  wallet_retry_timeout_s=0.05,
                                  timeout_retries=0,
                                  tx_batch_size=2),
        ),
        rpc=SimpleNamespace(name="live"),
        store=Store(),
    )
    grade_rpc = SimpleNamespace(name="alchemy")

    result = run(app_mod.grade_wallets(
        fake_app, ["A", "SLOW", "C"], rpc=grade_rpc))

    assert fake_app.store.recorded == [
        ("A", True, "import", False),
        ("C", True, "import", False),
    ]
    assert fake_app.store.saves == 2
    assert result["graded"] == 2
    assert result["timeout"] == 1
    assert result["failed"] == 0
    assert calls == [
        ("alchemy", "A", 2),
        ("alchemy", "SLOW", 2),
        ("alchemy", "C", 2),
    ]


def test_grade_wallets_retries_timeout_once_with_longer_cap(monkeypatch):
    from memehound import app as app_mod

    attempts = {}

    async def fake_wallet_history(rpc, wallet, max_swaps, max_tx,
                                  max_age_s, tx_chunk_size=20, cache=None):
        attempts[wallet] = attempts.get(wallet, 0) + 1
        if wallet == "SLOW" and attempts[wallet] == 1:
            await asyncio.sleep(0.03)
        return [wallet]

    def fake_grade(events, wallet):
        return SimpleNamespace(
            wallet=wallet,
            closed_trades=4,
            win_rate=1.0,
            net_sol=1.0,
            as_dict=lambda: {
                "wallet": wallet,
                "closed_trades": 4,
                "win_rate": 1.0,
                "net_sol": 1.0,
            },
        )

    monkeypatch.setattr(app_mod, "wallet_history", fake_wallet_history)
    monkeypatch.setattr(app_mod.scout_mod, "grade", fake_grade)
    monkeypatch.setattr(app_mod.scout_mod, "passes", lambda *_: True)
    monkeypatch.setattr(app_mod.scout_mod, "near_miss", lambda *_: False)

    class Store:
        def __init__(self):
            self.recorded = []
            self.saves = 0

        def graded_recently(self, wallet, ttl_h):
            return False

        def record(self, grade, passed, via, near=False):
            self.recorded.append((grade.wallet, passed, via, near))

        def save(self):
            self.saves += 1

    fake_app = SimpleNamespace(
        cfg=SimpleNamespace(
            scout=SimpleNamespace(regrade_after_h=24, swaps_per_wallet=2),
            grade=SimpleNamespace(wallet_timeout_s=0.01,
                                  wallet_retry_timeout_s=0.05,
                                  timeout_retries=1,
                                  tx_batch_size=2),
        ),
        rpc=SimpleNamespace(name="live"),
        store=Store(),
    )
    grade_rpc = SimpleNamespace(name="alchemy")

    result = run(app_mod.grade_wallets(
        fake_app, ["SLOW"], rpc=grade_rpc))

    assert fake_app.store.recorded == [("SLOW", True, "import", False)]
    assert fake_app.store.saves == 1
    assert result["graded"] == 1
    assert result["timeout"] == 0
    assert result["failed"] == 0
    assert result["retried"] == 1
    assert attempts == {"SLOW": 2}
