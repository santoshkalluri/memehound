"""Two REFUSAL-ONLY entry gates on the convergence path (2026-07-29).

RED-CANDLE (copy.convergence_red_candle_m5, 0 = off/legacy, deploy -20.0):
a convergence entry printing an m5 candle <= the bar is skipped. Measured
evidence, all 07-29, all stopped within minutes (~$90/48h retrace-dip class):
KOSPI 16:54 m5 -23.38, Ciel 14:15 m5 -32.66, UNDERDOG 14:51 m5 -20.78.

NEWBORN (copy.convergence_min_age_min, 0 = off/legacy, deploy 3.0):
convergence entries need BIRTH age >= the knob. tok.age_min alone is the
wrong clock: pair sources reset pair_created_ms to the NEW pool at
graduation, which read Cowsem (07-30, 130 min from birth) as "0.62 min old"
and refused graduated $1.5M-fdv majors as newborns; UNAWARE, skipped at a
false 1.34 min, did ~13x after. Birth evidence ranks: launch-lane live
create record > foreign create-stream first_seen ("birth:<venue>" source) >
a pair stamp that predates graduation (RETCATE: birth 3.98 min PASSES the
3.0 bar though its graduation age was 2.28) > the ungraduated curve stamp
(minihard 07-29 16:45: entered at 0.59 min (35s), -$30.98 in 46s — refused).
Floors — time-since-graduation, a bare pool stamp — and unknowns NEVER
refuse: a graduated coin with unknown birth is by definition not a newborn.

Both gates are refusal-only: no sizing, no sells, no other lane touched.
Skips are measurable: audit copy/skip rows carry {m5, h1, fdv} / {age_min}
plus the full token snapshot so the coin name + numbers are recoverable.
"""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_tok(mint="CONV", m5=0.0, h1=0.0, age_min=None, graduated_min_ago=None,
             **over):
    fields = dict(mint=mint, symbol="T", price_usd=1.0, liquidity_usd=50_000,
                  fdv=6_118.77, vol_m5=10_000, score=80.0, safety=80,
                  momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  chg_m5=m5, chg_h1=h1)
    if age_min is not None:
        fields["pair_created_ms"] = int((time.time() - age_min * 60) * 1000)
    if graduated_min_ago is not None:
        fields["graduated_at"] = time.time() - graduated_min_ago * 60
    fields.update(over)
    return Token(**fields)


def buy(wallet, ts=None, sol=1.0, mint="CONV"):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=0.0, sol_amount=sol, sig="s", ts=ts)


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


def make_trader(cfg, tok):
    cfg.as_dict()["copy"]["sensor_quorum"] = True

    async def resolve(_mint):
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    t.audit = Aud()
    return t


def converge(t, mint="CONV"):
    """One sensor + one roster buy inside the window => convergence pair."""
    now = time.time()
    run(t.on_wallet_event(buy("SENSOR", now - 60, mint=mint), 80.0,
                          copy_allowed=False))
    run(t.on_wallet_event(buy("ROSTER", now, mint=mint), 80.0,
                          copy_allowed=True))


def skips(t, reason):
    return [r for r in t.audit.rows
            if r["stage"] == "copy" and r["action"] == "skip"
            and r.get("reason") == reason]


def arm(cfg, red=-20.0, age=3.0):
    cfg.as_dict()["copy"]["convergence_red_candle_m5"] = red
    cfg.as_dict()["copy"]["convergence_min_age_min"] = age


# baseline convergence stake under the default cfg fixture:
# base_sol 0.1 * (0.5 + score 80/100) * convergence_boost 1.5 = 0.195
BASE = 0.195


# ---- gate 1: red candle ----------------------------------------------------

def test_red_candle_fires_at_minus_20(cfg):
    """UNDERDOG-class: -20.78 <= -20.0 refuses (bar inclusive at -20)."""
    arm(cfg, age=0)
    t = make_trader(cfg, make_tok(m5=-20.0, h1=139.53))
    converge(t)
    assert "CONV" not in t.positions
    assert len(skips(t, "red-candle")) == 1


def test_red_candle_fires_at_minus_33(cfg):
    """Ciel-class: -32.66 m5 refused (KOSPI -23.38 sits between)."""
    arm(cfg, age=0)
    t = make_trader(cfg, make_tok(m5=-33.0, h1=183.26))
    converge(t)
    assert "CONV" not in t.positions
    assert len(skips(t, "red-candle")) == 1


def test_red_candle_passes_minus_19(cfg):
    arm(cfg, age=0)
    t = make_trader(cfg, make_tok(m5=-19.0))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "red-candle")


def test_red_candle_passes_flat(cfg):
    arm(cfg, age=0)
    t = make_trader(cfg, make_tok(m5=0.0))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "red-candle")


def test_red_candle_passes_positive(cfg):
    arm(cfg, age=0)
    t = make_trader(cfg, make_tok(m5=45.0))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "red-candle")


def test_red_candle_audit_evidence(cfg):
    """Day-one audit: coin name + the numbers must be recoverable."""
    arm(cfg, age=0)
    t = make_trader(cfg, make_tok(m5=-23.38, h1=179.0, fdv=6_118.77))
    converge(t)
    row = skips(t, "red-candle")[0]
    ev = row["evidence"]
    assert ev["m5"] == -23.38
    assert ev["h1"] == 179.0
    assert ev["fdv"] == 6_118.77
    assert row["symbol"] == "T"
    assert ev["token"]["symbol"] == "T"      # full snapshot rides along
    assert row["mint"] == "CONV"


# ---- gate 2: newborn -------------------------------------------------------

def test_newborn_refuses_minihard_shape(cfg):
    """minihard 07-29 16:45: age 0.59 min (35s), on the pump curve, never
    graduated — the curve pair stamp IS the birth, refused."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(m5=131.0, h1=131.0, age_min=0.59,
                                  dex="pumpfun"))
    converge(t)
    assert "CONV" not in t.positions
    row = skips(t, "too-young")[0]
    assert row["evidence"]["age_min"] < 1.0
    assert row["evidence"]["min_age_min"] == 3.0
    assert row["evidence"]["age_src"] == "birth-stamp"


def test_newborn_passes_retcate_shape(cfg):
    """RETCATE 07-27 09:57: birth 3.98 min, graduated 2.28 min before entry.
    The recorded winner (+$42.57) must PASS the 3.0 bar — birth age governs;
    the graduation-aware reading (2.28) would have refused it."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(m5=0.0, age_min=3.98, graduated_min_ago=2.28))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_passes_4min_ungraduated(cfg):
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(age_min=4.0))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_unknown_age_passes(cfg):
    """Refusal-only: no age evidence (no birth, no graduation) = no refusal."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok())          # pair_created_ms 0, grad 0
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_passes_cowsem_shape(cfg):
    """Cowsem 07-30 08:35: born ~130 min before the signal, but its pair
    stamp was reset to a fresh pool — the old clock refused it as "0.62 min
    old". Graduation watched 128.11 min ago floors the birth age well past
    the bar — PASS."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(age_min=0.62, graduated_min_ago=128.11,
                                  fdv=28_955.0, dex="pumpswap"))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_graduated_unknown_birth_passes(cfg):
    """UNAWARE 07-30 06:52 (did ~13x after the false skip): freshly
    graduated, pair stamp == pool stamp == 1.34 min, birth unknown. A
    graduated coin with unknown birth is by definition NOT a newborn
    (graduation takes time) — the floor never refuses."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(age_min=1.34, graduated_min_ago=1.34,
                                  dex="pumpswap"))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_graduated_no_stamp_passes(cfg):
    """The old gate's inverse doctrine, flipped: flip watched 1 min ago with
    NO pair stamp at all was refused on graduation age — birth is unknown
    and unknown never refuses."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(graduated_min_ago=1.0))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_pool_stamp_alone_never_refuses(cfg):
    """TITS/FOMICS/ANSEM 07-29/30: $1.5M-fdv majors first seen on a
    minutes-old pool (no curve dex, no observed graduation). The pool stamp
    is a floor, not a birth — PASS."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(age_min=0.72, dex="meteora_damm_v2",
                                  fdv=1_474_218.83))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_launch_record_refuses_without_stamp(cfg):
    """The launch lane's live create record is the strongest clock: a mint
    it saw born 35s ago is refused even before any pair source stamps it."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok())          # no pair stamp, no graduation
    t.launch_birth = lambda m: time.time() - 35
    converge(t)
    assert "CONV" not in t.positions
    row = skips(t, "too-young")[0]
    assert row["evidence"]["age_src"] == "launch"
    assert row["evidence"]["age_min"] < 1.0


def test_newborn_launch_record_petri_shape(cfg):
    """PETRI 07-30 08:33: birth 9.1 min before entry, but the post-
    graduation pool stamp read 0.51 min. The launch record outranks the
    reset stamp — PASS."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(age_min=0.51, graduated_min_ago=0.51,
                                  dex="pumpswap"))
    t.launch_birth = lambda m: time.time() - 9.1 * 60
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_launch_record_error_never_refuses(cfg):
    """A broken birth hook is an unknown, not a refusal."""
    arm(cfg, red=0)

    def boom(_m):
        raise RuntimeError("lane gone")

    t = make_trader(cfg, make_tok())
    t.launch_birth = boom
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


def test_newborn_foreign_birth_stream_refuses(cfg):
    """A 'birth:<venue>' source means the foreign-launchpad create stream
    named the mint at birth — first_seen IS the birth. CURVE_DEXES doesn't
    know ray_launchpad, so this is the only exact clock for that class."""
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(age_min=0.55, dex="ray_launchpad",
                                  sources={"birth:ray_launchpad"}))
    converge(t)                               # first_seen defaults to now
    assert "CONV" not in t.positions
    row = skips(t, "too-young")[0]
    assert row["evidence"]["age_src"] == "birth-stream"


def test_newborn_foreign_birth_old_passes(cfg):
    arm(cfg, red=0)
    t = make_trader(cfg, make_tok(age_min=0.55, dex="ray_launchpad",
                                  sources={"birth:bonk"},
                                  first_seen=time.time() - 10 * 60))
    converge(t)
    assert "CONV" in t.positions
    assert not skips(t, "too-young")


# ---- knobs 0 = byte-for-byte legacy ---------------------------------------

def test_knobs_zero_red_newborn_coin_enters_at_legacy_stake(cfg):
    """Both knobs 0 (code defaults): a -33% m5, 35s-old coin enters exactly
    as before — same stake, no gate rows anywhere in the audit."""
    t = make_trader(cfg, make_tok(m5=-33.0, age_min=0.59))
    converge(t)
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE) < 1e-9
    assert not skips(t, "red-candle") and not skips(t, "too-young")


# ---- other lanes are untouched by both knobs (explicit) --------------------

def test_solo_copy_unaffected_by_armed_knobs(cfg):
    arm(cfg)
    tok = make_tok(m5=-33.0, age_min=0.59)
    t = make_trader(cfg, tok)
    run(t.on_wallet_event(buy("ROSTER"), 80.0, copy_allowed=True))
    assert "CONV" in t.positions                     # solo copy still enters
    assert t.positions["CONV"].reason.startswith("copy:")
    assert not skips(t, "red-candle") and not skips(t, "too-young")


def test_re_look_unaffected_by_armed_knobs(cfg):
    arm(cfg)
    tok = make_tok(m5=-33.0, age_min=0.59, tape_organic=60.0,
                   confluence=2, confl="whale+wave", phase="markup",
                   market_cap_usd=200_000)
    t = make_trader(cfg, tok)
    run(t.maybe_re_look(tok, 80.0))
    assert t.positions["CONV"].reason == "re-look:stack"


def test_accum_unaffected_by_armed_knobs(cfg):
    arm(cfg)
    cfg.as_dict()["copy"]["accum_paper"] = True
    tok = make_tok(m5=-33.0, age_min=0.59, phase="quiet-accum", confluence=2)
    t = make_trader(cfg, tok)
    run(t.maybe_accum(tok, 80.0))
    assert t.positions["CONV"].reason == "accum"


def test_fresh_green_unaffected_by_armed_knobs(cfg):
    arm(cfg)
    tok = make_tok(m5=-33.0, age_min=0.59)
    t = make_trader(cfg, tok)
    now = time.time()
    for i in range(8):                       # regime gate: seed a hot streak
        mark = t.shadow.mark_price("fresh-green", f"SEED{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=2.0,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=2.0,
                               observed_at=now + 14400)
    run(t.maybe_fresh_green(tok, 80.0))
    assert t.positions["CONV"].reason == "fresh-green"
