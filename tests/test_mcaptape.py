"""The tape (mcaptape) — market-cap/price recorder sidecar, phase 1.

The 2026-08-17 incident: EYE faded off launch watch at 0.99 SOL, climbed
its curve unwatched for 84 minutes, graduated and ran to $1.2M inside a
minute the bot never saw. These tests pin the recorder's contract: the
store dedupes replays and prunes on retention; tail cursors survive
restarts and rotation; the governors are restart-proof and shed instead
of blocking; the re-ignition detector fires on flat-then-jump only, once
per mint per hour, and never crashes on corrupt state. The EYE fixture
test is the receipt that the wallet-print tape would have reconstructed
the launch minute from our own tracked wallets' real recorded trades.
"""
import asyncio
import base64
import json
import struct
import time
import types
from pathlib import Path

from memehound.mcaptape import (
    SOL_MINT, Births, CallGovernor, CurveHeartbeat, EarBook, EarFeed,
    JupPoller, Runner, TapeStore, WalletTape, ear_mention, trade_to_point)

FIXTURES = Path(__file__).parent / "fixtures"

# 2026-08-17 00:00:00 UTC — a known UTC midnight for governor math
MIDNIGHT = 1_786_924_800.0
NOW = MIDNIGHT + 15 * 3600


def _store(tmp_path) -> TapeStore:
    return TapeStore(tmp_path / "tape" / "tape.sqlite")


def _trade_line(mint, sol, tok, t) -> str:
    return json.dumps({"kind": "wallet_trade", "mint": mint,
                       "sol_amount": sol, "token_amount": tok,
                       "message_at": t}) + "\n"


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------

def test_store_write_read_prune(tmp_path):
    s = _store(tmp_path)
    s.add([("M1", NOW - 20 * 86400, 1.0, "wallet"),
           ("M1", NOW - 10, 2.0, "jup"),
           ("M2", NOW - 5, 3.0, "curve")])
    assert [p[1] for p in s.points("M1")] == [1.0, 2.0]
    assert s.prune(NOW - 14 * 86400) == 1          # only the 20-day point
    assert [p[1] for p in s.points("M1")] == [2.0]
    assert s.points("M2") == [(NOW - 5, 3.0, "curve")]


def test_store_dedupes_exact_replays(tmp_path):
    """Rotation/truncation replays re-insert the same points — the unique
    index absorbs them so replay-over-loss tailing stays free."""
    s = _store(tmp_path)
    pts = [("M1", NOW, 1.5, "wallet"), ("M1", NOW, 1.6, "wallet")]
    assert s.add(pts) == 2                          # same second, distinct
    assert s.add(pts) == 0                          # exact replay ignored
    assert len(s.points("M1")) == 2


def test_store_hot_mints_filters_window_and_src(tmp_path):
    s = _store(tmp_path)
    s.add([("HOT", NOW - 60, 1.0, "wallet"),
           ("OLD", NOW - 7200, 1.0, "wallet"),
           ("CRV", NOW - 60, 1.0, "curve")])
    assert s.hot_mints(NOW - 1800) == ["HOT"]


# --------------------------------------------------------------------------
# wallet-print tape
# --------------------------------------------------------------------------

def test_trade_to_point_price_math():
    row = {"kind": "wallet_trade", "mint": "M", "sol_amount": 2.0,
           "token_amount": 100_000.0, "usd_value": 152.0,
           "message_at": "2026-08-17T15:52:24+00:00"}
    mint, t, price, src = trade_to_point(row, 76.0)
    assert (mint, src) == ("M", "wallet")
    assert abs(t - 1786981944.0) < 1e-6            # ISO stamp parsed
    assert abs(price - 2.0 * 76.0 / 100_000.0) < 1e-12
    # no SOL/USD -> the collector's own usd print
    _, _, p2, _ = trade_to_point(row, 0.0)
    assert abs(p2 - 152.0 / 100_000.0) < 1e-12
    # unusable rows are None, never a guess
    assert trade_to_point({"kind": "nope"}, 76.0) is None
    assert trade_to_point(dict(row, token_amount=0), 76.0) is None
    assert trade_to_point(dict(row, mint=""), 76.0) is None
    assert trade_to_point(
        dict(row, sol_amount=0, usd_value=0), 76.0) is None


def test_wallet_cursor_survives_restart(tmp_path):
    f = tmp_path / "adapter.jsonl"
    f.write_text(_trade_line("M1", 1.0, 1000.0, NOW)
                 + _trade_line("M2", 1.0, 1000.0, NOW))
    s = _store(tmp_path)
    wt = WalletTape(s, f, cursor={})
    assert wt.drain(76.0, NOW) == 2
    cur = wt.cursor()
    f.open("a").write(_trade_line("M3", 1.0, 1000.0, NOW + 1))
    wt2 = WalletTape(s, f, cursor=cur)              # "restart"
    assert wt2.drain(76.0, NOW) == 1                # only the new row
    wt3 = WalletTape(s, f, cursor=wt2.cursor())     # restart, nothing new
    assert wt3.drain(76.0, NOW) == 0


def test_wallet_first_boot_arms_to_eof(tmp_path):
    """cursor=None is the first boot ever: the backlog is history, not
    prints — only rows appended AFTER the arm are taped."""
    f = tmp_path / "adapter.jsonl"
    f.write_text(_trade_line("OLD", 1.0, 1000.0, NOW - 3600))
    s = _store(tmp_path)
    wt = WalletTape(s, f, cursor=None)
    assert wt.drain(76.0, NOW) == 0
    f.open("a").write(_trade_line("NEW", 1.0, 1000.0, NOW))
    assert wt.drain(76.0, NOW) == 1


def test_wallet_tail_tolerates_rotation_and_rewrite(tmp_path):
    f = tmp_path / "adapter.jsonl"
    a = _trade_line("M1", 1.0, 1000.0, NOW)
    b = _trade_line("M2", 1.0, 1000.0, NOW)
    f.write_text(a + b)
    s = _store(tmp_path)
    wt = WalletTape(s, f, cursor={})
    assert wt.drain(76.0, NOW) == 2
    # rotation: file renamed away, a NEW file appears -> read it from 0
    f.rename(tmp_path / "adapter.jsonl.old")
    f.write_text(_trade_line("M3", 1.0, 1000.0, NOW + 1))
    assert wt.drain(76.0, NOW) == 1
    # in-place rewrite past the offset: replay from 0, store dedupes
    f.write_text(_trade_line("M4", 1.0, 1000.0, NOW + 2)
                 + _trade_line("M3", 1.0, 1000.0, NOW + 1))
    assert wt.drain(76.0, NOW) == 1                 # only M4 is new
    assert all(s.points(m) for m in ("M1", "M2", "M3", "M4"))


# --------------------------------------------------------------------------
# governor
# --------------------------------------------------------------------------

def test_governor_cap_enforced(tmp_path):
    g = CallGovernor(tmp_path / "spent.json", 3)
    late = MIDNIGHT + 23 * 3600                     # ration fully accrued
    assert g.allow(3, late)
    g.spend(3, late)
    assert not g.allow(1, late)


def test_governor_hourly_ration(tmp_path):
    """The allowance accrues pro-rata through the UTC day with a one-hour
    headstart — bursts shed instead of the tail hours going dark."""
    g = CallGovernor(tmp_path / "spent.json", 2400)
    at_0030 = MIDNIGHT + 1800
    assert g.allowed(at_0030) == 2400 * (1800 + 3600) / 86400   # 150
    assert g.allow(150, at_0030)
    assert not g.allow(151, at_0030)
    g.spend(150, at_0030)
    assert not g.allow(1, at_0030)
    assert g.allow(90, MIDNIGHT + 2 * 3600)         # the day re-accrues


def test_governor_spent_survives_restart(tmp_path):
    """Governor doctrine since the 2026-07-07 burn: a restart never
    refunds the day; a new UTC day starts a fresh book."""
    p = tmp_path / "spent.json"
    CallGovernor(p, 100).spend(60, NOW)
    g2 = CallGovernor(p, 100)                       # "restart"
    assert g2.spent_today(NOW) == 60
    assert g2.spent_today(NOW + 86400) == 0
    p.write_text("{corrupt")                        # bad disk reads as zero
    assert CallGovernor(p, 100).spent_today(NOW) == 0


# --------------------------------------------------------------------------
# jup poller
# --------------------------------------------------------------------------

def _births(rows=None) -> Births:
    b = Births.__new__(Births)
    b.rows = dict(rows or {})
    b.window_s = 6 * 3600
    return b


def _poller(store, gov, births, calls, prices=1.0, grad_path=None,
            ears=None):
    async def fetch(mints):
        calls.append(list(mints))
        return {m: prices for m in mints}
    return JupPoller(store, gov, births, fetch, grad_path=grad_path,
                     ears=ears)


def test_jup_poller_chunks_of_50(tmp_path):
    s = _store(tmp_path)
    s.add([(f"M{i:03d}", NOW - 60, 1.0, "wallet") for i in range(120)])
    gov = CallGovernor(tmp_path / "g.json", 60_000)
    calls = []
    res = asyncio.run(_poller(s, gov, _births(), calls).poll(NOW))
    assert [len(c) for c in calls] == [50, 50, 21]  # 120 hot + SOL
    assert res["calls"] == 3 and res["shed"] == 0
    assert gov.spent_today(NOW) == 3
    assert res["stored"] == 120                     # SOL itself not taped
    assert s.points("M000")[-1][1:] == (1.0, "jup")


def test_jup_poller_sheds_over_cap_never_blocks(tmp_path):
    s = _store(tmp_path)
    s.add([(f"M{i:03d}", NOW - 60, 1.0, "wallet") for i in range(120)])
    # at 15:00 UTC a budget of 2 has accrued 1.33 calls: one chunk fits
    gov = CallGovernor(tmp_path / "g.json", 2)
    calls = []
    t0 = time.monotonic()
    res = asyncio.run(_poller(s, gov, _births(), calls).poll(NOW))
    assert time.monotonic() - t0 < 2.0              # shed, not queued
    assert res["calls"] == 1 and res["shed"] == 71  # 121 targets - 50
    assert gov.spent_today(NOW) == 1


def test_jup_targets_composition(tmp_path):
    """SOL first; hot tape mints; curve completions; fresh graduations;
    graduated/near-bond births — dead pre-pool fades stay out (Jupiter
    cannot price a curve; the heartbeat owns that phase)."""
    s = _store(tmp_path)
    s.add([("HOT", NOW - 60, 1.0, "wallet"),
           ("CRV", NOW - 60, 1.0, "curve")])       # curve pts don't drag jup
    grad = tmp_path / "graduations.json"
    grad.write_text(json.dumps({"GRAD": NOW - 120, "GOLD": NOW - 3 * 3600}))
    births = _births({
        "BG": {"t0": NOW - 600, "outcome": "graduated", "raised": 85.0},
        "BN": {"t0": NOW - 600, "outcome": "faded", "raised": 45.0},
        "BF": {"t0": NOW - 600, "outcome": "faded", "raised": 5.0},
        "BO": {"t0": NOW - 3 * 3600, "outcome": "graduated", "raised": 85.0},
    })
    p = _poller(s, CallGovernor(tmp_path / "g.json", 100), births, [],
                grad_path=grad)
    t = p.targets(NOW, extra_hot=["DONE"])
    assert t[0] == SOL_MINT
    assert set(t) == {SOL_MINT, "HOT", "DONE", "GRAD", "BG", "BN"}
    grad.write_text("{corrupt")                     # bad file, not a crash
    assert "GRAD" not in p.targets(NOW)


# --------------------------------------------------------------------------
# curve heartbeat
# --------------------------------------------------------------------------

def _curve_account(r_sol_lamports, complete=False, v_tok=10 ** 15,
                   v_sol=30 * 10 ** 9):
    raw = b"\x00" * 8 + struct.pack(
        "<QQQQQ?", v_tok, v_sol, v_tok, int(r_sol_lamports),
        10 ** 15, complete)
    return {"data": [base64.b64encode(raw).decode(), "base64"],
            "lamports": int(r_sol_lamports) + 2_000_000}


def _heartbeat(tmp_path, store, births, accounts_by_addr, budget=8_000):
    calls = []

    async def reader(pubkeys):
        calls.append(list(pubkeys))
        return [accounts_by_addr.get(a) for a in pubkeys]

    hb = CurveHeartbeat(store, CallGovernor(tmp_path / "cg.json", budget),
                        births, reader, tmp_path / "reignite.jsonl",
                        addr_fn=lambda m: "A" + m)
    return hb, calls


def test_curve_chunks_of_100_and_prices_points(tmp_path):
    s = _store(tmp_path)
    births = _births({f"C{i:03d}": {"t0": NOW - 1800, "outcome": "faded",
                                    "raised": 1.0} for i in range(150)})
    accounts = {"A" + m: _curve_account(5 * 10 ** 9) for m in births.rows}
    hb, calls = _heartbeat(tmp_path, s, births, accounts)
    res = asyncio.run(hb.beat(NOW, sol_usd=76.16))
    assert [len(c) for c in calls] == [100, 50]
    assert res["calls"] == 2 and res["stored"] == 150
    t, price, src = s.points("C000")[0]
    assert src == "curve"
    # price_sol = (v_sol/1e9)/(v_tok/1e6) = 30/1e9 SOL/token, x SOL/USD
    assert abs(price - 3e-8 * 76.16) < 1e-15
    # unchanged curve -> no duplicate point on the next beat
    res2 = asyncio.run(hb.beat(NOW + 300, sol_usd=76.16))
    assert res2["stored"] == 0


def test_curve_sheds_over_cap_never_blocks(tmp_path):
    s = _store(tmp_path)
    births = _births({f"C{i:03d}": {"t0": NOW - 1800, "outcome": "faded",
                                    "raised": 1.0} for i in range(150)})
    accounts = {"A" + m: _curve_account(5 * 10 ** 9) for m in births.rows}
    hb, calls = _heartbeat(tmp_path, s, births, accounts, budget=2)
    res = asyncio.run(hb.beat(NOW, sol_usd=76.16))  # 15:00: 1 call accrued
    assert res["calls"] == 1 and res["shed"] == 50


def test_curve_unparseable_account_degrades_to_lamports_proxy(tmp_path):
    """A non-pump-shaped account is never priced — its lamports balance
    still feeds the re-ignition detector as the raised-SOL proxy."""
    s = _store(tmp_path)
    births = _births({"CX": {"t0": NOW - 1800, "outcome": "faded",
                             "raised": 1.0}})
    accounts = {"ACX": {"data": ["!!! not base64", "base64"],
                        "lamports": 5_000_000_000}}
    hb, _ = _heartbeat(tmp_path, s, births, accounts)
    res = asyncio.run(hb.beat(NOW, sol_usd=76.16))
    assert res["stored"] == 0
    assert hb.state["CX"]["hist"] == [[NOW, 5.0]]


def test_curve_completion_feeds_jup(tmp_path):
    s = _store(tmp_path)
    births = _births({"CD": {"t0": NOW - 1800, "outcome": "faded",
                             "raised": 1.0}})
    accounts = {"ACD": _curve_account(84 * 10 ** 9, complete=True)}
    hb, _ = _heartbeat(tmp_path, s, births, accounts)
    asyncio.run(hb.beat(NOW, sol_usd=76.16))
    assert hb.completed(NOW + 60) == ["CD"]
    assert "CD" not in hb.targets(NOW + 60)         # graduated: curve done


# --------------------------------------------------------------------------
# re-ignition detector
# --------------------------------------------------------------------------

def _hb_bare(tmp_path) -> CurveHeartbeat:
    return CurveHeartbeat(_store(tmp_path), CallGovernor(
        tmp_path / "cg.json", 10), _births(), None,
        tmp_path / "reignite.jsonl")


def _rows(tmp_path):
    p = tmp_path / "reignite.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines()]


def test_reignite_flat_then_jump_fires_once_per_hour(tmp_path):
    hb = _hb_bare(tmp_path)
    st = {"hist": [], "fired_at": 0.0}
    t0 = NOW
    for i in range(6):                              # 25 min dead flat
        hb._note("EYE2", st, t0 + i * 300, 1.0)
    assert _rows(tmp_path) == []
    hb._note("EYE2", st, t0 + 2400, 4.0)            # +3 SOL in 15 min
    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["mint"] == "EYE2" and rows[0]["kind"] == "reignite"
    assert rows[0]["evidence"]["jump_sol"] >= 2.0
    hb._note("EYE2", st, t0 + 2700, 6.0)            # still climbing: 1/hour
    assert len(_rows(tmp_path)) == 1
    for i in range(6):                              # new plateau, flat again
        hb._note("EYE2", st, t0 + 7000 + i * 300, 6.0)
    hb._note("EYE2", st, t0 + 7000 + 2400, 9.0)     # next hour: fires again
    assert len(_rows(tmp_path)) == 2


def test_reignite_steady_drip_never_fires(tmp_path):
    """A drip adding 0.8 SOL every 5 min clears the 15-min jump bar but
    was never FLAT before it — no row, ever."""
    hb = _hb_bare(tmp_path)
    st = {"hist": [], "fired_at": 0.0}
    for i in range(40):
        hb._note("DRIP", st, NOW + i * 300, 1.0 + 0.8 * i)
    assert _rows(tmp_path) == []


def test_reignite_corrupt_state_never_crashes(tmp_path):
    hb = _hb_bare(tmp_path)
    st = {"hist": "garbage", "fired_at": None}
    assert hb._note("M", st, NOW, 5.0) == 0         # resets, no crash
    assert st["hist"] == []
    hb2 = CurveHeartbeat(_store(tmp_path), CallGovernor(
        tmp_path / "g2.json", 10), _births(), None,
        tmp_path / "r2.jsonl", state="not a dict")
    assert hb2.state == {}


# --------------------------------------------------------------------------
# births tail
# --------------------------------------------------------------------------

def test_births_window_and_restart_reseed(tmp_path):
    f = tmp_path / "launches.jsonl"
    f.write_text(
        json.dumps({"t": NOW - 7 * 3600, "t0": NOW - 8 * 3600,
                    "mint": "OLD", "outcome": "faded", "raised": 1.0}) + "\n"
        + json.dumps({"t": NOW - 600, "t0": NOW - 1500, "mint": "YNG",
                      "outcome": "faded", "raised": 0.9}) + "\n")
    b = Births(f, cursor={})
    b.drain(NOW)
    assert set(b.rows) == {"YNG"}                   # 8h-old birth is out
    with f.open("a") as fh:
        fh.write(json.dumps({"t": NOW, "t0": NOW - 900, "mint": "NEW",
                             "outcome": "rugged", "raised": 2.0}) + "\n")
    b2 = Births(f)                                  # restart: re-seeds the
    b2.drain(NOW)                                   # window, never boots
    assert set(b2.rows) == {"YNG", "NEW"}           # with an empty index


# --------------------------------------------------------------------------
# hot-set discipline (adversarial validation 2026-08-21)
# --------------------------------------------------------------------------

def test_hot_mint_ages_out_without_wallet_prints(tmp_path):
    """One wallet print keeps a mint polled for 30 minutes and NOT ONE
    pass more: jup's own points never extend hotness (the immortal-hot-set
    feedback loop the validator found — one poll must not make the next)."""
    s = _store(tmp_path)
    s.add([("MINT_X", NOW - 60, 1.0, "wallet")])
    gov = CallGovernor(tmp_path / "g.json", 1_000_000)
    calls = []
    p = _poller(s, gov, _births(), calls, prices=0.002)
    for k in range(40):                              # 40 min of 60s passes
        asyncio.run(p.poll(NOW + k * 60))
    polled = sum("MINT_X" in c for c in calls)
    assert 0 < polled <= 30                          # hot ~29 min, then cold
    assert "MINT_X" not in p.targets(NOW + 40 * 60)
    # the jup points it earned while hot are stored — and did not re-heat
    assert any(src == "jup" for _, _, src in s.points("MINT_X"))


def test_fresh_graduation_polls_before_stale_hot_backlog(tmp_path):
    """Launch-minute coverage is chunk ONE; when the ration bites, the
    shed falls on the stale hot backlog — a fresh graduation is never the
    thing the governor starves (the EYE class is the tape's purpose)."""
    s = _store(tmp_path)
    s.add([(f"AAA{i:04d}", NOW - 60, 1.0, "wallet") for i in range(150)])
    grad = tmp_path / "graduations.json"
    grad.write_text(json.dumps({"ZZZ_FRESH_GRAD": NOW - 120}))
    gov = CallGovernor(tmp_path / "g.json", 3)       # 15:00 UTC: 2 accrued
    calls = []
    p = _poller(s, gov, _births(), calls, grad_path=grad)
    res = asyncio.run(p.poll(NOW))
    assert res["shed"] > 0
    assert "ZZZ_FRESH_GRAD" in calls[0]              # polled first, ahead of
    assert calls[0][0] == SOL_MINT                   # ...all 150 hot mints
    flat = {m for c in calls for m in c}
    unpolled = set(p.targets(NOW)) - flat
    assert unpolled and all(m.startswith("AAA") for m in unpolled)


# --------------------------------------------------------------------------
# the runner, flags on (adversarial validation 2026-08-21: the Rpc import
# bug crash-looped curve init — dead-code-at-init can never ship again)
# --------------------------------------------------------------------------

EYE_MINT = "RmtMAYVTTFv2iK9muMrXEoAnSSsZPPgRPbqZCKwNDYk"


def _runner_cfg(tmp_path, **tape_kw):
    tape = dict(enabled=True, jup_polls=False, curve_heartbeat=False,
                jup_day_call_budget=60_000, curve_day_call_budget=8_000,
                retention_days=14)
    tape.update(tape_kw)
    return types.SimpleNamespace(
        tape=types.SimpleNamespace(**tape),
        data_dir=str(tmp_path),
        alchemy=types.SimpleNamespace(batch_url="https://alchemy.invalid/k"),
        jupiter_key="", jupiter_key_2="",
        jupiter=types.SimpleNamespace(free_keys=[], developer_key="",
                                      developer_rps=9.0, free_rps=1.0,
                                      max_in_flight=16))


def test_runner_all_flags_on_boots_and_records(tmp_path, monkeypatch,
                                               capsys):
    """Runner with EVERY flag on constructs and one pass records from all
    three sources (network mocked). This is the regression fence for the
    2026-08-21 blocker: `from .rpc import RPC` (the class is Rpc) made the
    curve heartbeat crash-loop the moment its flag went on — init paths
    must be executed, not just imported."""
    import memehound.rpc as R
    import memehound.sources as S

    async def fake_sol():
        return 76.16

    async def fake_prices(mints, **kw):
        return {m: 0.002 for m in mints}

    async def fake_accounts(self, pubkeys):
        return [_curve_account(5 * 10 ** 9) for _ in pubkeys]

    monkeypatch.setattr(S, "sol_price", fake_sol)
    monkeypatch.setattr(S, "jup_prices", fake_prices)
    monkeypatch.setattr(R.Rpc, "get_accounts_b64", fake_accounts)
    (tmp_path / "gmgn_telegram_adapter.jsonl").write_text("")
    (tmp_path / "launches.jsonl").write_text(json.dumps(
        {"mint": EYE_MINT, "t0": NOW - 1800, "t": NOW - 900,
         "outcome": "faded", "raised": 1.0}) + "\n")
    (tmp_path / "graduations.json").write_text(
        json.dumps({EYE_MINT: NOW - 120}))
    r = Runner(_runner_cfg(tmp_path, jup_polls=True, curve_heartbeat=True),
               data_dir=tmp_path)
    assert r.jup is not None and r.curve is not None
    with (tmp_path / "gmgn_telegram_adapter.jsonl").open("a") as fh:
        fh.write(_trade_line(EYE_MINT, 1.0, 500_000.0, NOW))
    asyncio.run(r.pass_once(NOW))
    srcs = {src for _, _, src in r.store.points(EYE_MINT)}
    assert srcs == {"wallet", "jup", "curve"}
    assert "PASS DEGRADED" not in capsys.readouterr().out
    assert json.loads(
        (tmp_path / "tape-jup-spent.json").read_text())["calls"] >= 1
    assert json.loads(
        (tmp_path / "tape-curve-spent.json").read_text())["calls"] >= 1
    r.store.close()


# --------------------------------------------------------------------------
# ear mentions (2026-08-22: a KOL-called coin ran $119k->$376k in 11 min
# with ZERO tape points — the coins our ears name join the poll set)
# --------------------------------------------------------------------------

M_A, M_B, M_C = "A" * 40, "B" * 40, "C" * 40


def test_ear_membership_from_both_feeds(tmp_path):
    """Adapter mention rows (kind null, telegram feed_kinds) and ag-alerts
    rows both note mentions; wallet_trade rows and garbage mints never
    do — trades are prints, not mentions."""
    s = _store(tmp_path)
    ears = EarBook()
    f = tmp_path / "adapter.jsonl"
    f.write_text(
        json.dumps({"kind": None, "mint": M_A, "symbol": "Teddy",
                    "feed_kind": "telegram_forum_topic",
                    "message_at": NOW - 100}) + "\n"
        + _trade_line(M_B, 1.0, 1000.0, NOW - 50)     # a PRINT, not an ear
        + json.dumps({"kind": None, "mint": "not-a-mint",
                      "message_at": NOW - 10}) + "\n")
    wt = WalletTape(s, f, cursor={})
    assert wt.drain(76.0, NOW, ears=ears) == 1        # the trade still tapes
    assert set(ears.mentions) == {M_A}
    ag = tmp_path / "ag.jsonl"
    ag.write_text(json.dumps({"alert_type": "new_mints", "mint": M_C,
                              "t": NOW - 200}) + "\n")
    ef = EarFeed(ag, ears, cursor={})
    assert ef.drain(NOW) == 1
    assert set(ears.mentions) == {M_A, M_C}
    # future stamps clamp to now — a clock-skewed mention can't pin itself
    assert ear_mention({"kind": None, "mint": M_B,
                        "message_at": NOW + 9999}, NOW) == (M_B, NOW)


def test_ear_cadence_tiers(tmp_path):
    """Named within the hour: every pass. Within the day: every 10th pass
    only, at the very end of the target order."""
    s = _store(tmp_path)
    ears = EarBook()
    ears.note(M_A, NOW - 600)                         # hot
    ears.note(M_B, NOW - 7200)                        # warm
    calls = []
    p = _poller(s, CallGovernor(tmp_path / "g.json", 1_000_000),
                _births(), calls, ears=ears)
    for k in range(10):
        asyncio.run(p.poll(NOW + k))
    assert sum(M_A in c for c in calls) == 10         # hot rides every pass
    assert sum(M_B in c for c in calls) == 1          # warm: pass 10 only
    assert calls[-1][-1] == M_B                       # ...and dead last


def test_ear_eviction_at_cap():
    """The book is capped; the OLDEST mention is evicted first — the ear
    set can never become another immortal-set failure."""
    ears = EarBook(cap=5)
    mints = [chr(65 + i) * 40 for i in range(7)]      # A..G
    for i, m in enumerate(mints):
        ears.note(m, NOW + i)
    assert len(ears.mentions) == 5
    assert set(ears.mentions) == set(mints[2:])       # A, B (oldest) gone
    ears.note(mints[0], NOW + 99)                     # re-mention re-admits
    assert mints[0] in ears.mentions and mints[2] not in ears.mentions


def test_fresh_graduation_still_ahead_of_ear_coins(tmp_path):
    """Ear coins ride BEHIND completions/graduations/births: with 150
    ear-hot mints and a 2-call ration the fresh graduation still rides
    chunk one and every shed mint is an ear coin."""
    s = _store(tmp_path)
    ears = EarBook()
    for i in range(150):
        ears.note(f"E{i:04d}" + "x" * 33, NOW - 60)
    grad = tmp_path / "graduations.json"
    grad.write_text(json.dumps({"ZZZ_FRESH_GRAD": NOW - 120}))
    calls = []
    p = _poller(s, CallGovernor(tmp_path / "g.json", 3), _births(), calls,
                grad_path=grad, ears=ears)
    res = asyncio.run(p.poll(NOW))
    assert res["shed"] > 0
    assert "ZZZ_FRESH_GRAD" in calls[0]
    unpolled = set(p.targets(NOW)) - {m for c in calls for m in c}
    assert unpolled and all(m.startswith("E") for m in unpolled)
    # full order: ear-hot after births/grads, before wallet-hot; warm last
    s.add([(M_C, NOW - 60, 1.0, "wallet")])
    ears.note(M_B, NOW - 7200)
    t = p.targets(NOW, warm=True)
    assert t.index("ZZZ_FRESH_GRAD") < t.index("E0000" + "x" * 33) \
        < t.index(M_C) < t.index(M_B) == len(t) - 1


def test_points_never_extend_ear_membership(tmp_path):
    """Membership is mention-time-only: a mint polled every pass (fresh
    jup points stored each time) still cools on its mention clock and
    leaves the set at 24h — the FAIL-2 doctrine applied to ears."""
    s = _store(tmp_path)
    ears = EarBook()
    ears.note(M_A, NOW - 3000)                        # hot for another 600s
    calls = []
    p = _poller(s, CallGovernor(tmp_path / "g.json", 1_000_000),
                _births(), calls, prices=0.002, ears=ears)
    asyncio.run(p.poll(NOW))                          # stores a jup point
    assert any(src == "jup" for _, _, src in s.points(M_A))
    assert M_A not in ears.hot(NOW + 700)             # jup point didn't heat
    assert M_A in ears.warm(NOW + 700)                # mention clock only
    ears.prune(NOW - 3000 + 24 * 3600 + 1)            # 24h after the mention
    assert ears.mentions == {}
    assert M_A not in p.targets(NOW - 3000 + 24 * 3600 + 1, warm=True)


def test_runner_wires_ear_flag_and_persists_membership(tmp_path,
                                                       monkeypatch):
    """tape.ear_mentions off = no book at all; on = both feeds flow in at
    tick cadence and membership survives a restart via tape-state.json."""
    import memehound.sources as S

    async def fake_sol():
        return 76.0

    monkeypatch.setattr(S, "sol_price", fake_sol)
    off, on = tmp_path / "off", tmp_path / "on"
    for d in (off, on):
        d.mkdir()
        (d / "gmgn_telegram_adapter.jsonl").write_text("")
        (d / "ag-alerts.jsonl").write_text("")
    r0 = Runner(_runner_cfg(off), data_dir=off)
    assert r0.ears is None and r0.earfeed is None
    r0.store.close()
    r = Runner(_runner_cfg(on, ear_mentions=True), data_dir=on)
    with (on / "gmgn_telegram_adapter.jsonl").open("a") as fh:
        fh.write(json.dumps({"kind": None, "mint": M_A,
                             "message_at": NOW - 30}) + "\n")
    with (on / "ag-alerts.jsonl").open("a") as fh:
        fh.write(json.dumps({"alert_type": "kol", "mint": M_B,
                             "t": NOW - 40}) + "\n")
    asyncio.run(r.pass_once(NOW))
    assert set(r.ears.mentions) == {M_A, M_B}
    r.save(NOW)
    r.store.close()
    r2 = Runner(_runner_cfg(on, ear_mentions=True), data_dir=on)
    assert set(r2.ears.mentions) == {M_A, M_B}        # survived the restart
    r2.store.close()


# --------------------------------------------------------------------------
# hardening (adversarial validation 2026-08-21, required warns)
# --------------------------------------------------------------------------

def test_store_rejects_insane_prices(tmp_path):
    """The sanity band: nothing above $10/token (a $10B mcap at the 1B
    pump supply) enters the store — the swapped-SOL-leg whale-print class
    computed $12.8B/token and door-state must never read it."""
    s = _store(tmp_path)
    assert s.add([("M", NOW, 1.28e10, "wallet")]) == 0
    assert s.add([("M", NOW, float("inf"), "jup")]) == 0
    assert s.add([("M", NOW, -1.0, "curve")]) == 0
    assert s.points("M") == []
    row = {"kind": "wallet_trade", "mint": "M",
           "sol_amount": 338_000_000.0, "token_amount": 2.0,
           "message_at": NOW}
    p = trade_to_point(row, 76.0)                    # math flows through...
    assert p is not None and s.add([p]) == 0         # ...the store refuses
    assert s.add([("M", NOW, 9.99, "wallet")]) == 1  # under the band: kept


def test_store_quarantines_garbage_db_and_rebuilds(tmp_path):
    """Torn/garbage tape.sqlite must never crash-loop the recorder: the
    bad file is quarantined (.corrupt-<ts>) and the store rebuilds empty,
    loudly. (A read-only healthy store still raises — see the battery.)"""
    p = tmp_path / "tape" / "tape.sqlite"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"definitely not a sqlite file" * 100)
    s = TapeStore(p)
    assert s.add([("M", NOW, 1.0, "wallet")]) == 1
    assert list(p.parent.glob("tape.sqlite.corrupt-*"))
    s.close()


def test_pass_once_survives_stage_failures(tmp_path, monkeypatch, capsys):
    """One bad stage degrades THIS pass and logs (rate-limited to one
    line per 5 min) — it never kills the process. The daemon's 3-day
    zombie came from exactly this class."""
    import memehound.sources as S

    async def fake_sol():
        return 76.0

    monkeypatch.setattr(S, "sol_price", fake_sol)
    (tmp_path / "gmgn_telegram_adapter.jsonl").write_text("")
    r = Runner(_runner_cfg(tmp_path), data_dir=tmp_path)

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(r.wallet, "drain", boom)
    asyncio.run(r.pass_once(NOW))                    # no raise
    asyncio.run(r.pass_once(NOW + 5))                # no raise, no re-log
    assert capsys.readouterr().out.count("PASS DEGRADED (wallet)") == 1
    r.store.close()


def test_wallet_cursor_fingerprint_survives_restart(tmp_path):
    """The persisted cursor carries the Tail fingerprint: an in-place
    truncate-then-regrow-past that happens while the sidecar is DOWN is
    detected at the next boot and replayed from 0 (store dedupes) —
    without it the restarted tail seeks into the middle and silently
    skips rows."""
    f = tmp_path / "adapter.jsonl"
    f.write_text(_trade_line("A", 1.0, 1000.0, NOW)
                 + _trade_line("B", 1.0, 1000.0, NOW))
    s = _store(tmp_path)
    wt = WalletTape(s, f, cursor={})
    assert wt.drain(76.0, NOW) == 2
    cur = wt.cursor()
    assert cur["fp"]
    lines = [_trade_line(f"R{i}", 1.0, 1000.0, NOW + i) for i in range(6)]
    f.write_text("".join(lines))                     # rewritten while down,
    assert f.stat().st_size > cur["offset"]          # regrown past offset
    wt2 = WalletTape(s, f, cursor=cur)               # restart
    assert wt2.drain(76.0, NOW) == 6                 # replay from 0: all six
    assert all(s.points(f"R{i}") for i in range(6))


def test_runner_says_cursor_lost_loudly(tmp_path, monkeypatch, capsys):
    """Corrupt tape-state.json still boots (arm at EOF) but the gap is
    ANNOUNCED — a silent cursor loss is a silent hole in the tape. A
    missing file is a fresh boot, not a loss: no alarm."""
    import memehound.sources as S

    async def fake_sol():
        return 76.0

    monkeypatch.setattr(S, "sol_price", fake_sol)
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        d.mkdir()
        (d / "gmgn_telegram_adapter.jsonl").write_text("")
    (a / "tape-state.json").write_text("{{{ not json")
    r = Runner(_runner_cfg(a), data_dir=a)
    assert "CURSOR LOST" in capsys.readouterr().out
    r.store.close()
    r2 = Runner(_runner_cfg(b), data_dir=b)          # fresh boot: quiet
    assert "CURSOR LOST" not in capsys.readouterr().out
    r2.store.close()


def test_sol_refresh_is_metered(tmp_path, monkeypatch):
    """SOL/USD refreshes are charged to the jup spent file (accounting,
    never a gate): ~5.7k/day worst case was invisible to every meter."""
    import memehound.sources as S
    calls = {"n": 0}

    async def fake_sol():
        calls["n"] += 1
        return 76.0

    monkeypatch.setattr(S, "sol_price", fake_sol)
    (tmp_path / "gmgn_telegram_adapter.jsonl").write_text("")
    r = Runner(_runner_cfg(tmp_path), data_dir=tmp_path)
    for k in range(3):                               # 3 ticks inside the TTL
        asyncio.run(r.pass_once(NOW + k * 5))
    assert calls["n"] == 1                           # cache served the rest
    spent = json.loads((tmp_path / "tape-jup-spent.json").read_text())
    assert spent["calls"] == 1
    asyncio.run(r.pass_once(NOW + 65))               # TTL expired: refresh
    assert calls["n"] == 2
    assert json.loads(
        (tmp_path / "tape-jup-spent.json").read_text())["calls"] == 2
    r.store.close()


# --------------------------------------------------------------------------
# THE EYE FIXTURE — the receipt
# --------------------------------------------------------------------------

def test_eye_launch_minute_reconstructed_from_wallet_prints(tmp_path):
    """Feed EYE's real recorded tracked-wallet trades (wallet-events.db,
    reshaped to the live adapter contract) through the wallet-print
    component: the tape's first point lands within seconds of the pool
    open (1786981945) at the real recorded open print ~$0.00085/token
    (~$850k mcap — the pool opened gapped above the $0.00018 graduation
    price), and a later point inside the window is >=5x the first. The
    bot's first live sight of EYE was the $1.2M peak; the tape would have
    had the whole climb."""
    fx = json.loads((FIXTURES / "eye_wallet_trades.json").read_text())
    f = tmp_path / "adapter.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in fx["rows"]))
    s = _store(tmp_path)
    wt = WalletTape(s, f, cursor={})
    assert wt.drain(fx["sol_usd"]) == len(fx["rows"]) == 12
    pts = s.points(fx["mint"])
    first_t, first_price, src = pts[0]
    assert src == "wallet"
    assert abs(first_t - fx["pool_open_t"]) <= 5    # seconds off pool open
    assert 0.00085 * 0.7 <= first_price <= 0.00085 * 1.3
    late = [p for p in pts if p[0] <= 1786982400]
    assert max(p[1] for p in late) >= 5.0 * first_price
    # and the climb is inside ONE minute-scale window, not a later era
    assert late[-1][0] - first_t <= 455
