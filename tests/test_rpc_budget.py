"""RPC daily call budget: overflow rides the ladder, resets at day roll,
batch chunks bill per method, and 0 disables everything."""
from memehound.rpc import Rpc


def test_budget_routes_overflow_to_fallback():
    said = []
    r = Rpc("https://primary", fallback_url="https://fb",
            day_call_budget=3, say=said.append)
    assert [r._budgeted_url() for _ in range(3)] == ["https://primary"] * 3
    assert r._budgeted_url() == "https://fb"       # 4th call: over budget
    assert len(said) == 1 and "budget" in said[0]  # says it exactly once
    assert r._budgeted_url() == "https://fb"
    assert len(said) == 1


def test_batch_chunks_bill_per_method():
    r = Rpc("https://primary", fallback_url="https://fb", day_call_budget=25)
    assert r._budgeted_url(20) == "https://primary"    # 20 of 25
    assert r._budgeted_url(20) == "https://fb"         # 40 of 25 -> ladder


def test_day_roll_resets():
    r = Rpc("https://primary", fallback_url="https://fb", day_call_budget=1)
    r._budgeted_url(); r._budgeted_url()
    assert r._day_calls > r.day_call_budget
    r._day = (r._day or 0) - 1                         # simulate UTC day roll
    assert r._budgeted_url() == "https://primary"
    assert r._day_calls == 1


def test_zero_budget_disables():
    r = Rpc("https://primary", fallback_url="https://fb", day_call_budget=0)
    for _ in range(5):
        assert r._budgeted_url() == "https://primary"


def test_day_calls_survive_restart(tmp_path):
    p = str(tmp_path / "rpc-calls.json")
    r1 = Rpc("https://p", fallback_url="https://fb", day_call_budget=1000,
             persist_path=p)
    for _ in range(400):
        r1._budgeted_url()
    r1._persist_calls()
    r2 = Rpc("https://p", fallback_url="https://fb", day_call_budget=1000,
             persist_path=p)                      # "restart"
    r2._budgeted_url()
    assert r2._day_calls >= 401                   # carry loaded, not reset
