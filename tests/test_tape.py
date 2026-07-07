"""Tape forensics: real crowds vs manufactured tape."""
import random

from memehound import safety, tape
from memehound.models import Token

T0 = 1_700_000_000.0


def organic_tape(n_buys=80, n_sells=12, seed=7):
    """Heavy-tailed sizes, unique wallets, Poisson-ish arrivals, sellers are
    not the buyers — what a real crowd looks like."""
    rnd = random.Random(seed)
    ts = T0
    out = []
    for i in range(n_buys):
        ts += rnd.expovariate(1 / 8.0)
        sol = rnd.lognormvariate(-1.0, 1.1)
        out.append({"wallet": f"buyer{i}", "side": "buy",
                    "usd": round(sol * 150, 4), "amt": round(sol, 6), "ts": ts})
    for i in range(n_sells):
        ts += rnd.expovariate(1 / 30.0)
        sol = rnd.lognormvariate(-0.5, 0.9)
        out.append({"wallet": f"early{i}", "side": "sell",
                    "usd": round(sol * 150, 4), "amt": round(sol, 6), "ts": ts})
    return out


def wash_tape(n=90):
    """Six wallets ping-ponging the same 0.5 SOL every 2 seconds."""
    out = []
    for i in range(n):
        w = f"op{i % 6}"
        side = "buy" if i % 3 else "sell"       # 2 buys per sell, all recycled
        out.append({"wallet": w, "side": side, "usd": 75.0, "amt": 0.5,
                    "ts": T0 + i * 2.0})
    return out


def test_organic_crowd_scores_high():
    fp = tape.analyze(organic_tape())
    assert fp is not None
    assert fp["organic"] >= 60, fp
    assert fp["breadth"] == 1.0
    assert fp["pingpong"] == 0.0


def test_wash_tape_scores_low():
    fp = tape.analyze(wash_tape())
    assert fp is not None
    assert fp["organic"] <= 30, fp
    assert fp["dup_frac"] == 1.0                # every buy the exact same size


def test_separation_is_wide():
    real = tape.analyze(organic_tape())["organic"]
    fake = tape.analyze(wash_tape())["organic"]
    assert real - fake >= 30, (real, fake)


def test_thin_tape_is_unknown_not_guilty():
    assert tape.analyze(organic_tape(n_buys=5, n_sells=2)) is None
    assert tape.analyze([]) is None


def _green_token(**kw):
    """A token that clears every green requirement before the tape gate."""
    t = Token(mint="M", symbol="X", liquidity_usd=120_000, vol_m5=6000,
              vol_h1=9000, buys_m5=30, sells_m5=10, chg_m5=10.0,
              pair_created_ms=int((T0 + 10_000) * 1000),
              mint_renounced=True, freeze_renounced=True,
              rug_score=0.0, roundtrip_pct=97.0, top10_pct=10.0,
              sources={"a", "b", "c"}, **kw)
    return t


def test_manufactured_tape_cannot_go_green(cfg):
    clean = _green_token(tape_organic=85.0)
    safety.score(clean, cfg)
    assert clean.verdict == "🟢"
    washed = _green_token(tape_organic=15.0)
    safety.score(washed, cfg)
    assert washed.verdict == "🟡"               # same numbers, fake crowd
    unknown = _green_token(tape_organic=None)
    safety.score(unknown, cfg)
    assert unknown.verdict == "🟢"              # unknown is never guilty


def test_tape_window_schema_parity_with_gecko_shape():
    """Same trades through either transport must score identically —
    the swap changes the source, never the fingerprint."""
    import time
    from memehound.tape import TapeWindow, analyze
    now = time.time()
    solp = 150.0
    gecko_shape, w = [], TapeWindow()
    for i in range(30):
        sol = 0.1 + (i % 7) * 0.037
        side_buy = i % 4 != 0
        ts = now - 300 + i * 9.7
        gecko_shape.append({"wallet": f"w{i % 12}",
                            "side": "buy" if side_buy else "sell",
                            "usd": sol * solp, "amt": sol, "ts": ts})
        w.note("M", f"w{i % 12}", sol, side_buy, now=ts)
    snap = w.snapshot("M", solp, now=now)
    assert snap is not None
    assert analyze(snap)["organic"] == analyze(gecko_shape)["organic"]


def test_tape_window_bounds_and_thin_returns_none():
    import time
    from memehound.tape import (MIN_TRADES, WINDOW_MINTS, WINDOW_TRADES,
                                WINDOW_TTL_S, TapeWindow)
    now = time.time()
    w = TapeWindow()
    for i in range(WINDOW_TRADES + 50):            # per-mint deque cap
        w.note("M", f"w{i}", 0.1, True, now=now)
    assert len(w.mints["M"]) == WINDOW_TRADES
    w2 = TapeWindow()
    for i in range(MIN_TRADES - 1):                # thin -> None
        w2.note("X", f"w{i}", 0.1, True, now=now)
    assert w2.snapshot("X", 150.0, now=now) is None
    w3 = TapeWindow()
    for i in range(MIN_TRADES + 5):                # stale -> None
        w3.note("Y", f"w{i}", 0.1, True, now=now - WINDOW_TTL_S - 5)
    assert w3.snapshot("Y", 150.0, now=now) is None
    w4 = TapeWindow()
    for i in range(WINDOW_MINTS + 10):             # mint LRU bound
        w4.note(f"m{i}", "w", 0.1, True, now=now + i)
    assert len(w4.mints) <= WINDOW_MINTS + 1
