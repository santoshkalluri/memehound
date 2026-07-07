"""qualify_v2: organic-shape pre-conditions on top of the v1 thresholds.
Flag off = exact v1 behavior; flag on demands buyer breadth, size
diversity, a velocity ceiling, and no fatal intel — the review showed
threshold-only qualification selects rugs (366 qualified: 0 grad, 56% rug)."""
import time

from memehound.config import load
from memehound.launch import Launch, qualification_blocks, qualifies


def cfg(v2=False):
    c = load("/nonexistent-use-defaults.yaml")
    c.launch._d["qualify_v2"] = v2
    return c.launch


def buyers(n=15, sol=0.5, step=0.05, t0=10.0, spread=100.0, tok=1000.0):
    return {f"w{i}": {"tok": tok, "sol": sol + i * step,
                      "t": t0 + spread * i / max(n - 1, 1)}
            for i in range(n)}


def make(**kw):
    d = dict(mint="M", creator="C", curve="X", t0=time.time() - 180,
             dev_buy_sol=1.0, sol_raised=6.0)
    d.update(kw)
    return Launch(**d)


def test_flag_off_is_exact_v1():
    l = make()                                   # zero buyers, v1-healthy
    assert qualifies(l, cfg(v2=False))
    assert qualification_blocks(l, cfg(v2=False)) == []


def test_v2_demands_buyer_breadth():
    l = make()
    assert not qualifies(l, cfg(v2=True))
    assert "low-buyer-breadth" in qualification_blocks(l, cfg(v2=True))
    l.buyers = buyers(15)
    assert qualifies(l, cfg(v2=True))
    assert qualification_blocks(l, cfg(v2=True)) == []


def test_v2_rejects_bundle_shaped_sizes():
    l = make()
    l.buyers = buyers(15, step=0.0)              # every buy the same size
    assert not qualifies(l, cfg(v2=True))
    assert "bundle-shaped-sizes" in qualification_blocks(l, cfg(v2=True))


def test_v2_velocity_ceiling():
    l = make(sol_raised=40.0)                    # 40 SOL in 3min = 13.3/min
    l.buyers = buyers(15)
    assert qualifies(l, cfg(v2=False))           # v1 loves hot velocity
    assert "velocity-hot" in qualification_blocks(l, cfg(v2=True))
    assert not qualifies(l, cfg(v2=True))


def test_v2_intel_veto_is_a_precondition():
    l = make()
    # 4 same-slot snipers holding >15% of supply — trench.bot fatal pattern
    l.buyers = {**buyers(12, t0=20.0),
                **{f"s{i}": {"tok": 50_000_000.0, "sol": 1.0 + i * 0.3,
                             "t": 1.0} for i in range(4)}}
    blocks = qualification_blocks(l, cfg(v2=True))
    assert any("bundled" in b for b in blocks)
    assert not qualifies(l, cfg(v2=True))
