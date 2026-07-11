"""Position warden: held-coin safety re-checks (severe closes, moderate marks,
flag gating, budget guard). Real Trader book, scripted fake Rpc."""
import asyncio

from memehound.models import Token
from memehound.positionwarden import PositionWarden
from memehound.trader import Trader

WARDEN_URL = "https://warden.test/v2/key"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_tok(mint="MINT1", price=1.0):
    return Token(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def good_info(**over):
    info = {"mint_renounced": True, "freeze_renounced": True, "decimals": 6,
            "supply": 1_000_000.0, "token2022": False, "t22_traps": [],
            "xfer_fee_bps": 0}
    info.update(over)
    return info


class FakeRpc:
    """Scripted deteriorating chain reads: pops one value per call, then
    repeats the last one."""

    def __init__(self, infos, top10s):
        self.infos = list(infos)
        self.top10s = list(top10s)
        self.calls = 0

    def _next(self, seq):
        self.calls += 1
        return seq.pop(0) if len(seq) > 1 else seq[0]

    async def mint_info(self, _mint):
        return self._next(self.infos)

    async def top10_pct(self, _mint, _supply):
        return self._next(self.top10s)


class RecordingAudit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


def warden_cfg(cfg, enabled=True, url=WARDEN_URL):
    cfg._d["warden"]["enabled"] = enabled
    cfg._d["alchemy"]["warden_url"] = url
    return cfg


def make_warden(cfg, rpc, audit=None):
    t = Trader(cfg, cfg.data_dir, audit=audit)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    return PositionWarden(cfg, t, lambda *_: None, audit=audit, rpc=rpc), t


# -- severe: close at market ---------------------------------------------------

def test_authority_reinstated_closes_position(cfg):
    audit = RecordingAudit()
    w, t = make_warden(warden_cfg(cfg),
                       FakeRpc([good_info(freeze_renounced=False)], [20.0]),
                       audit)
    run(w.check_once())
    assert "MINT1" not in t.positions
    assert t.closed[-1].exit_reason == "warden-rug"
    row = [r for r in audit.rows if r["action"] == "warden_rug"][-1]
    assert row["stage"] == "trade" and row["decision"] == "close"
    assert "freeze-authority-reinstated" in row["reason"]
    assert row["evidence"]["freeze_renounced"] is False


def test_new_t22_trap_closes_position(cfg):
    audit = RecordingAudit()
    w, t = make_warden(
        warden_cfg(cfg),
        FakeRpc([good_info(t22_traps=["t22:permanent-delegate"])], [20.0]),
        audit)
    run(w.check_once())
    assert "MINT1" not in t.positions
    row = [r for r in audit.rows if r["action"] == "warden_rug"][-1]
    assert "t22-trap:t22:permanent-delegate" in row["reason"]


def test_top10_over_60_closes_even_on_first_pass(cfg):
    audit = RecordingAudit()
    w, t = make_warden(warden_cfg(cfg), FakeRpc([good_info()], [72.0]), audit)
    run(w.check_once())
    assert "MINT1" not in t.positions
    row = [r for r in audit.rows if r["action"] == "warden_rug"][-1]
    assert "top10-72pct" in row["reason"]


# -- moderate: mark, never exit --------------------------------------------------

def test_concentration_drift_marks_position(cfg):
    audit = RecordingAudit()
    rpc = FakeRpc([good_info()], [30.0, 47.0])
    w, t = make_warden(warden_cfg(cfg), rpc, audit)
    run(w.check_once())                          # first pass: baseline 30
    assert t.positions["MINT1"].risk_flags == []
    run(w.check_once())                          # 47 = +17 pts over baseline
    pos = t.positions["MINT1"]                   # still held — mark only
    assert "warden-concentration" in pos.risk_flags
    row = [r for r in audit.rows if r["action"] == "warden_mark"][-1]
    assert row["decision"] == "mark" and row["reason"] == "warden-concentration"
    assert row["evidence"]["baseline_top10"] == 30.0
    marks = len([r for r in audit.rows if r["action"] == "warden_mark"])
    run(w.check_once())                          # same flag again: no re-audit
    assert len([r for r in audit.rows
                if r["action"] == "warden_mark"]) == marks


def test_small_drift_and_rpc_miss_do_nothing(cfg):
    audit = RecordingAudit()
    rpc = FakeRpc([good_info()], [30.0, 40.0])   # +10 pts < 15-pt line
    w, t = make_warden(warden_cfg(cfg), rpc, audit)
    run(w.check_once())
    run(w.check_once())
    assert t.positions["MINT1"].risk_flags == []
    # a mint_info miss is no evidence: no action, no baseline
    w2, t2 = make_warden(warden_cfg(cfg), FakeRpc([None], [30.0]), audit)
    run(w2.check_once())
    assert "MINT1" in t2.positions and w2.baselines == {}


# -- solscan holder-count second source (solscan.py) -----------------------------

def solscan_cfg(cfg, drain=30.0, every=0.0):
    cfg._d["solscan_key"] = "k1"
    cfg._d["solscan"]["enabled"] = True
    cfg._d["solscan"]["holders_every_s"] = every
    cfg._d["solscan"]["holder_drain_pct"] = drain
    return cfg


def fake_holders(monkeypatch, counts):
    seq, calls = list(counts), []

    async def fake(_cfg, _budget, mint):
        calls.append(mint)
        return seq.pop(0) if len(seq) > 1 else seq[0]
    monkeypatch.setattr("memehound.solscan.holder_count", fake)
    return calls


def test_holder_drain_marks_position(cfg, monkeypatch):
    audit = RecordingAudit()
    fake_holders(monkeypatch, [1000, 650])       # -35% < the 30% drain line
    w, t = make_warden(solscan_cfg(warden_cfg(cfg)),
                       FakeRpc([good_info()], [30.0]), audit)
    run(w.check_once())                          # first pass: baseline 1000
    assert t.positions["MINT1"].risk_flags == []
    run(w.check_once())
    assert "warden-holder-drain" in t.positions["MINT1"].risk_flags
    row = [r for r in audit.rows if r["action"] == "warden_mark"][-1]
    assert row["reason"] == "warden-holder-drain"
    assert row["evidence"]["holders"] == 650
    assert row["evidence"]["baseline_holders"] == 1000


def test_stable_holders_never_mark(cfg, monkeypatch):
    fake_holders(monkeypatch, [1000, 900])       # -10% > the 30% line
    w, t = make_warden(solscan_cfg(warden_cfg(cfg)),
                       FakeRpc([good_info()], [30.0]))
    run(w.check_once())
    run(w.check_once())
    assert t.positions["MINT1"].risk_flags == []


def test_holder_probe_paces_per_mint(cfg, monkeypatch):
    calls = fake_holders(monkeypatch, [1000])
    w, t = make_warden(solscan_cfg(warden_cfg(cfg), every=3600),
                       FakeRpc([good_info()], [30.0]))
    run(w.check_once())
    run(w.check_once())                          # inside the pacing window
    assert calls == ["MINT1"]                    # probed exactly once


def test_defaults_leave_the_holder_lane_dark(cfg, monkeypatch):
    calls = fake_holders(monkeypatch, [1000])
    w, t = make_warden(warden_cfg(cfg), FakeRpc([good_info()], [30.0]))
    assert not w.holders_on and w.solscan_budget is None
    run(w.check_once())
    assert calls == []                           # no key, no flag, no spend


# -- gating + budget guard ------------------------------------------------------

def test_disabled_or_unconfigured_never_runs(cfg):
    t = Trader(warden_cfg(cfg, enabled=False), cfg.data_dir)
    assert not PositionWarden(cfg, t, lambda *_: None).should_run
    warden_cfg(cfg, enabled=True, url="")        # flag on, no key: still off
    assert not PositionWarden(cfg, t, lambda *_: None).should_run
    warden_cfg(cfg, enabled=True)
    assert PositionWarden(cfg, t, lambda *_: None).should_run


def test_empty_book_spends_no_calls_and_drops_baselines(cfg):
    rpc = FakeRpc([good_info()], [30.0])
    t = Trader(warden_cfg(cfg), cfg.data_dir)
    w = PositionWarden(cfg, t, lambda *_: None, rpc=rpc)
    w.baselines["GONE"] = 25.0                   # left over from a closed pos
    run(w.check_once())
    assert rpc.calls == 0 and w.baselines == {}


# -- diamond-bag vault sweep (ghost.diamond_bag, vault.py) -----------------------
# The rug reflex is one of only two doors out of the vault: the warden's
# cycle re-uses its severe checks on vault mints, same key, two calls a bag.

def make_vault_trader(cfg):
    import os
    cfg._d["ghost"] = {"enabled": True, "moonshot_ladder": True,
                       "diamond_bag": True}
    os.makedirs(cfg.data_dir, exist_ok=True)     # ghost ledger lives here
    t = Trader(warden_cfg(cfg), cfg.data_dir)
    t.ghost.vault.add_bag("BAG1", "B", 100.0, 0.5, 0.1, 1.0, 900_000.0,
                          now=1.0)
    return t


def test_warden_severe_books_vault_bag(cfg):
    audit = RecordingAudit()
    t = make_vault_trader(cfg)
    rpc = FakeRpc([good_info(freeze_renounced=False)], [20.0])
    w = PositionWarden(cfg, t, lambda *_: None, audit=audit, rpc=rpc)
    run(w.check_once())                          # empty book, one bag: 2 calls
    assert rpc.calls == 2
    b = t.ghost.vault.bags["BAG1"]
    assert b["state"] == "rugged"
    assert b["realized_usd"] == 50.0             # 100 tokens at last_px 0.5
    row = [r for r in audit.rows if r["action"] == "warden_vault_rug"][-1]
    assert row["decision"] == "close"
    assert "freeze-authority-reinstated" in row["reason"]
    assert row["evidence"]["freeze_renounced"] is False
    run(w.check_once())                          # booked bags leave the sweep
    assert rpc.calls == 2


def test_warden_healthy_bag_keeps_riding(cfg):
    t = make_vault_trader(cfg)
    rpc = FakeRpc([good_info()], [20.0])
    w = PositionWarden(cfg, t, lambda *_: None, rpc=rpc)
    run(w.check_once())
    assert rpc.calls == 2                        # checked, not touched
    assert t.ghost.vault.bags["BAG1"]["state"] == "held"


def test_warden_top10_severe_books_vault_bag(cfg):
    audit = RecordingAudit()
    t = make_vault_trader(cfg)
    w = PositionWarden(cfg, t, lambda *_: None, audit=audit,
                       rpc=FakeRpc([good_info()], [72.0]))
    run(w.check_once())
    assert t.ghost.vault.bags["BAG1"]["state"] == "rugged"
    row = [r for r in audit.rows if r["action"] == "warden_vault_rug"][-1]
    assert "top10-72pct" in row["reason"]
