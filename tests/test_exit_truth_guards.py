"""Category 2 Phase D attack pins — 2F EXIT TRUTH (Jupiter remains the
only executable price and route authority for positions).

The five exit read sites are Jupiter-truth by construction (scout dossier,
"Exit-truth read sites"); these pins make that UNBREAKABLE:

- rich fomo evidence (a planted 10x fomo price) cannot move
  ``_fresh_feed_exit_price``, cannot reopen its 120s freshness window
  through the merge authority, cannot change one exit-ladder decision and
  cannot touch the booked close price;
- a fomo gap/staleness on a held mint cannot mark it worthless or
  route-dead: only ``_probe_exit_route``'s TYPED no_route verdict (with
  the SOL/USDC control confirming Jupiter is up) zeroes a position;
- no exit-path function reads any ``fomo_*`` name, and the 2G shadow's
  vocabulary (EvidenceRecord/EvidenceShadow/shadow_enqueue/...) never
  appears in trader.py at all — Phase A's dark-pin discipline extended to
  the exit engine;
- ``close()``'s price ladder stays exactly fresh-quote -> path-print ->
  entry-fallback: no new price source can appear unnoticed.

Every pin that passes against today's code carries its own DETECTION leg:
the same meter is run against a deliberately leaking twin (a monkeypatched
fomo-reading price function, a fomo-priced mark, a scratch-source
injection) and must catch it — a pin that cannot fail is not a pin.
No production code changes ride with this file: the write-side contract
(evidence-only fomo cannot touch price_usd or seen_at) already holds, so
no read-site guard is needed; the pins exist to keep it that way.
"""
import ast
import asyncio
import inspect
import json
import os
import textwrap
import time

import pytest

from memehound import trader as trader_mod
from memehound.discovery_contract import MarketObservation
from memehound.models import SOL_MINT, Token
from memehound.scanner import apply_market_observation
from memehound.trader import Trader

MINT = "FOMOPROOF111111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        coro)


class SpyAudit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


def token(price=1.0, liquidity=250_000.0, *, seen_at=None):
    tok = Token(mint=MINT, symbol="PROOF", price_usd=price,
                liquidity_usd=liquidity, vol_m5=10_000, score=80, safety=80,
                momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                mint_renounced=True, freeze_renounced=True)
    tok.seen_at = time.time() if seen_at is None else seen_at
    return tok


def fomo_rich(tok, *, multiple=10.0, received_at=None):
    """The planted divergence: fomo swears the coin is worth 10x. Stamps
    exactly as Phase C's attacher writes them."""
    tok.fomo_source = "fomo:ws"
    tok.fomo_generation = 7
    tok.fomo_received_at = (time.time() if received_at is None
                            else received_at)
    tok.fomo_price_usd = tok.price_usd * multiple
    tok.fomo_market_cap_usd = 9_000_000.0
    tok.fomo_liquidity_usd = 2_500_000.0
    return tok


def opened(cfg, data_dir, tok=None):
    trader = Trader(cfg, data_dir, audit=SpyAudit())
    assert run(trader.open(tok if tok is not None else token(),
                           0.1, "convergence", "", 80.0))
    return trader


def ledger_closes(data_dir):
    path = os.path.join(data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh
                if json.loads(line).get("kind") == "close"]


def audit_trace(trader):
    return [(row["action"], row.get("decision"), row.get("reason"))
            for row in trader.audit.rows]


# ------------------------------------------------ pin 1: the price read


def exit_price_fomo_inert(trader, pos) -> tuple[float, float]:
    """(bare, rich) results of the site-2 read for twin tokens that differ
    ONLY by rich fomo evidence. The pin asserts equality; the detection
    leg proves inequality is caught when a leak exists."""
    now = time.time()
    bare = token(seen_at=now - 5.0)
    rich = fomo_rich(token(seen_at=now - 5.0))
    return (trader._fresh_feed_exit_price(pos, bare, now),
            trader._fresh_feed_exit_price(pos, rich, now))


def test_planted_fomo_price_cannot_move_the_exit_price(cfg, tmp_path):
    trader = opened(cfg, str(tmp_path / "a"))
    pos = trader.positions[MINT]
    bare_price, rich_price = exit_price_fomo_inert(trader, pos)
    assert bare_price == pytest.approx(1.0)
    assert rich_price == bare_price     # fomo's 10x never became a price


def test_the_price_pin_detects_a_deliberate_leak(cfg, tmp_path,
                                                 monkeypatch):
    """Fault injection: a twin of the read site that prefers
    fomo_price_usd. The SAME meter must catch it (10x != canonical)."""
    trader = opened(cfg, str(tmp_path / "a"))
    pos = trader.positions[MINT]

    real = Trader._fresh_feed_exit_price

    def leaking(self, pos_, tok, now):
        planted = getattr(tok, "fomo_price_usd", None)
        if planted:
            return float(planted)       # the exact bug 2F forbids
        return real(self, pos_, tok, now)

    monkeypatch.setattr(Trader, "_fresh_feed_exit_price", leaking)
    bare_price, rich_price = exit_price_fomo_inert(trader, pos)
    assert rich_price != bare_price     # the meter sees the leak
    assert rich_price == pytest.approx(10.0)


def test_fomo_cannot_reopen_the_freshness_window_via_the_merge(cfg,
                                                               tmp_path):
    """Write-side proof that no read-site guard is needed: a fresh fomo
    observation carrying a canonical price lands as evidence only —
    price_usd and seen_at untouched, the 120s window stays closed, and
    the site-2 read still refuses the stale token."""
    trader = opened(cfg, str(tmp_path / "a"))
    pos = trader.positions[MINT]
    now = time.time()
    stale = token(seen_at=now - 600.0)          # window long closed
    assert trader._fresh_feed_exit_price(pos, stale, now) == 0.0

    observation = MarketObservation.build(
        source="fomo:ws", received_at=now, provider_at=now,
        fields={"price_usd": 10.0, "liquidity_usd": 2_500_000.0,
                "fomo_source": "fomo:ws", "fomo_generation": 1,
                "fomo_received_at": now, "fomo_price_usd": 10.0})
    result = apply_market_observation(stale, observation, now=now)

    assert result.rejected_reason == "evidence-only-source"
    assert result.observed_at is None
    assert stale.price_usd == pytest.approx(1.0)
    assert stale.seen_at == now - 600.0
    assert stale.fomo_price_usd == 10.0         # the evidence DID attach
    assert trader._fresh_feed_exit_price(pos, stale, now) == 0.0


# --------------------------------------- pin 2: exit-ladder decisions


def ladder_script(trader, tok, prices):
    pos = trader.positions[MINT]
    now = pos.opened
    for step, price in enumerate(prices, start=1):
        run(trader._exit_ladder(MINT, pos, tok, price,
                                80.0, now + 60.0 * step))
        if MINT not in trader.positions:
            break


def run_twin(cfg, data_dir, tok, prices):
    trader = opened(cfg, data_dir, token())     # identical entries
    ladder_script(trader, tok, prices)
    return trader


CLOSE_ROW_PINNED_KEYS = ("reason", "price", "trigger_price",
                         "trigger_price_src", "price_src", "pnl_usd",
                         "pnl_usd_exact")


def close_row_view(row):
    return {key: row[key] for key in CLOSE_ROW_PINNED_KEYS if key in row}


def test_exit_ladder_decisions_and_booked_price_ignore_fomo_evidence(
        cfg, tmp_path):
    entry = 1.0
    script = [entry * 1.02, entry * 0.99, entry * 0.5]   # ends in a stop
    bare = run_twin(cfg, str(tmp_path / "bare"), token(), script)
    rich = run_twin(cfg, str(tmp_path / "rich"), fomo_rich(token()),
                    script)

    assert MINT not in bare.positions           # the script really decided
    assert audit_trace(rich) == audit_trace(bare)
    bare_closes = ledger_closes(str(tmp_path / "bare"))
    rich_closes = ledger_closes(str(tmp_path / "rich"))
    assert bare_closes and bare_closes[-1]["reason"] == "stop-loss"
    assert [close_row_view(row) for row in rich_closes] \
        == [close_row_view(row) for row in bare_closes]


def test_the_ladder_pin_detects_a_fomo_priced_mark(cfg, tmp_path):
    """Fault injection: feed the ladder the fomo 10x price as its mark —
    exactly what a leak would do. The decision trace must diverge, which
    is what makes the twin comparison a real meter."""
    entry = 1.0
    script = [entry * 1.02, entry * 0.99, entry * 0.5]
    bare = run_twin(cfg, str(tmp_path / "bare"), token(), script)
    leaked_script = [entry * 1.02, entry * 10.0, entry * 0.5]
    leaked = run_twin(cfg, str(tmp_path / "leak"), fomo_rich(token()),
                      leaked_script)
    assert audit_trace(leaked) != audit_trace(bare)


# ------------------------------------------- pin 3: the reaper verdict


def aged_out(trader):
    pos = trader.positions[MINT]
    pos.opened = time.time() - 7200.0
    trader.last_price_at[MINT] = time.time() - 7200.0
    return pos


def stale_fomo_token():
    """Held mint whose canonical feed went dark 10 minutes ago while fomo
    still swears a fresh 10x price — the exact gap+richness combination
    2F says can neither rescue nor kill."""
    return fomo_rich(token(seen_at=time.time() - 600.0))


def test_fomo_gap_or_richness_never_route_kills_a_held_mint(
        cfg, tmp_path, monkeypatch):
    trader = opened(cfg, str(tmp_path / "a"))
    aged_out(trader)

    async def blind(_self, _mint, _qty, _decimals, _sol_price):
        return "unknown", 0.0           # Jupiter unreachable: blindness

    monkeypatch.setattr(Trader, "_probe_exit_route", blind)
    run(trader.refresh({}, {MINT: stale_fomo_token()}, 80.0))

    assert MINT in trader.positions     # no fake -100% on blindness
    assert any(row["action"] == "reaper_deferred"
               for row in trader.audit.rows)
    assert ledger_closes(str(tmp_path / "a")) == []
    # and the fresh fomo price did not stand in for the dead feed either:
    # an invented mark would have advanced the last-price clock
    assert trader.last_price_at[MINT] < time.time() - 7000.0


def test_only_the_typed_dead_verdict_writes_a_position_off(
        cfg, tmp_path, monkeypatch):
    trader = opened(cfg, str(tmp_path / "a"))
    aged_out(trader)

    async def dead(_self, _mint, _qty, _decimals, _sol_price):
        return "dead", 0.0              # typed no_route + control alive

    monkeypatch.setattr(Trader, "_probe_exit_route", dead)
    run(trader.refresh({}, {MINT: stale_fomo_token()}, 80.0))

    assert MINT not in trader.positions
    closes = ledger_closes(str(tmp_path / "a"))
    assert closes and closes[-1]["reason"] == "dead-token"


def test_probe_zeroes_only_on_typed_no_route_with_live_control(
        cfg, tmp_path, monkeypatch):
    """The primitive itself: a 200-without-outAmount (schema violation),
    a server error, and a dead control all stay 'unknown'; only clean
    typed no_route at every rung with the SOL/USDC control answering
    becomes 'dead'."""
    trader = opened(cfg, str(tmp_path / "a"))
    pos = trader.positions[MINT]
    scenario = {"target_kind": "no_route", "control_ok": True}

    async def quote(in_mint, _out_mint, _raw, _slippage=250, **kwargs):
        if in_mint == SOL_MINT:                     # the control pair
            return {"outAmount": "1000000"} if scenario["control_ok"] \
                else None
        outcome = kwargs.get("outcome")
        if outcome is not None:
            outcome["kind"] = scenario["target_kind"]
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", quote)

    verdict, price = run(trader._reaper_verdict(pos, 80.0))
    assert (verdict, price) == ("dead", 0.0)

    scenario["target_kind"] = "server-error"        # blindness, not proof
    verdict, _ = run(trader._reaper_verdict(pos, 80.0))
    assert verdict == "unknown"

    scenario["target_kind"] = "no_route"
    scenario["control_ok"] = False                  # whole-market outage
    verdict, _ = run(trader._reaper_verdict(pos, 80.0))
    assert verdict == "unknown"


# --------------------------------------------- pin 4: the AST tripwires


EXIT_PATH_FUNCTIONS = (
    "_fresh_feed_exit_price", "_probe_exit_route", "_route_retention",
    "_route_stop_check", "_reaper_verdict", "_exit_ladder", "tick",
    "_refresh_position_pass", "close", "_close", "_fresh_close_price",
    "_paper_exit_quote",
)
# the 2G shadow's vocabulary — extending Phase A's dark-pin discipline to
# the exit engine: the shadow stays out of the money path. Bare "shadow"
# is NOT here on purpose: trader's own shadow_store marks predate 2G.
FORBIDDEN_EXIT_NAMES = frozenset({
    "EvidenceRecord", "EvidenceShadow", "shadow_enqueue",
    "assemble_pending", "FieldProvenance", "merge_provenance",
    "ConflictRing", "ConflictLedger",
})
FORBIDDEN_IMPORT_MODULES = ("evidence_shadow", "evidence_record",
                            "source_contract")


def trader_tree():
    source = inspect.getsource(trader_mod)
    return ast.parse(source)


def functions_by_name(tree):
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.setdefault(node.name, node)
    return found


def fomo_reads(node):
    hits = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr.startswith("fomo_"):
            hits.append(f"{sub.attr}@{sub.lineno}")
        elif isinstance(sub, ast.Name) and sub.id.startswith("fomo_"):
            hits.append(f"{sub.id}@{sub.lineno}")
        elif (isinstance(sub, ast.Constant)
                and isinstance(sub.value, str)
                and sub.value.startswith("fomo_")):
            # a string constant defeats the attribute check via getattr —
            # the tripwire closes that hole too
            hits.append(f"str:{sub.value}@{sub.lineno}")
    return hits


def test_no_exit_path_function_reads_fomo_names():
    tree = trader_tree()
    functions = functions_by_name(tree)
    missing = [name for name in EXIT_PATH_FUNCTIONS
               if name not in functions]
    assert not missing, (
        f"exit functions renamed/removed — the tripwire lost coverage: "
        f"{missing}")
    offenders = {name: fomo_reads(functions[name])
                 for name in EXIT_PATH_FUNCTIONS
                 if fomo_reads(functions[name])}
    assert not offenders, offenders


def test_no_fomo_read_anywhere_in_trader_and_no_shadow_vocabulary():
    """Stronger than the per-function pin: trader.py as a WHOLE reads no
    fomo_* name (whale_fomo, the parked strategy lane, does not match by
    construction) and never names the shadow/record/contract path."""
    tree = trader_tree()
    assert fomo_reads(tree) == []
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if any(module.endswith(banned)
                   for banned in FORBIDDEN_IMPORT_MODULES):
                offenders.append(f"import {module}@{node.lineno}")
            for alias in node.names:
                if alias.name in FORBIDDEN_EXIT_NAMES:
                    offenders.append(f"import {alias.name}@{node.lineno}")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_EXIT_NAMES:
            offenders.append(f"{node.id}@{node.lineno}")
        elif isinstance(node, ast.Attribute) \
                and node.attr in FORBIDDEN_EXIT_NAMES:
            offenders.append(f".{node.attr}@{node.lineno}")
    assert not offenders, offenders


def test_the_tripwire_detects_an_injected_fomo_read():
    """Fault injection on a SCRATCH copy of the real source: make
    _fresh_feed_exit_price read fomo_price_usd, prove the tripwire
    catches every evasion shape (attribute, getattr-string), then the
    scratch copy is discarded — production stays untouched."""
    source = textwrap.dedent(
        inspect.getsource(Trader._fresh_feed_exit_price))
    anchor = "price = float(tok.price_usd)"
    assert anchor in source, "anchor line moved — retarget the injection"

    direct = source.replace(anchor, "price = float(tok.fomo_price_usd)")
    assert direct != source
    hits = fomo_reads(ast.parse(direct))
    assert hits and hits[0].startswith("fomo_price_usd@")

    via_getattr = source.replace(
        anchor, "price = float(getattr(tok, 'fomo_price_usd', 0.0))")
    hits = fomo_reads(ast.parse(via_getattr))
    assert hits and hits[0].startswith("str:fomo_price_usd@")


# ------------------------------------------ pin 5: close()'s price ladder


def test_close_books_through_the_pinned_ladder(cfg, tmp_path):
    # (a) a caller-priced close rides its own src through to the row
    trader = opened(cfg, str(tmp_path / "a"))
    assert run(trader.close(MINT, 0.9, "test-close", 80.0,
                            price_src="jup"))
    row = ledger_closes(str(tmp_path / "a"))[-1]
    assert row["trigger_price_src"] == "jup"
    assert row["price_src"] == "jupiter-exact-quote"

    # (b) unknown price + a recorded market print books at the print
    trader = opened(cfg, str(tmp_path / "b"))
    pos = trader.positions[MINT]
    run(trader._exit_ladder(MINT, pos, token(), 1.02, 80.0,
                            pos.opened + 60.0))
    assert MINT in trader.positions
    assert run(trader.close(MINT, None, "test-close", 80.0))
    row = ledger_closes(str(tmp_path / "b"))[-1]
    assert row["trigger_price_src"] == "path-print"
    assert row["trigger_price"] == pytest.approx(1.02)

    # (c) unknown price + no print ever recorded books at entry
    trader = opened(cfg, str(tmp_path / "c"))
    assert run(trader.close(MINT, None, "test-close", 80.0))
    row = ledger_closes(str(tmp_path / "c"))[-1]
    assert row["trigger_price_src"] == "entry-fallback"
    assert row["trigger_price"] == pytest.approx(1.0)   # the entry price


def _close_ladder_sources(tree):
    functions = functions_by_name(tree)
    assigned = set()
    for sub in ast.walk(functions["_close"]):
        if isinstance(sub, ast.Assign):
            for target in sub.targets:
                if isinstance(target, ast.Name) \
                        and target.id == "price_src" \
                        and isinstance(sub.value, ast.Constant):
                    assigned.add(sub.value.value)
    returned = set()
    for sub in ast.walk(functions["_fresh_close_price"]):
        if isinstance(sub, ast.Return) \
                and isinstance(sub.value, ast.Tuple) \
                and len(sub.value.elts) == 2 \
                and isinstance(sub.value.elts[1], ast.Constant):
            returned.add(sub.value.elts[1].value)
    return assigned, returned


def test_no_new_price_source_appeared_in_the_close_ladder():
    """The booking ladder is fresh quote -> path-print -> entry-fallback,
    with _fresh_close_price refreshing event-driven closes from the
    route quote or one live jup call. These exact literal sets are the
    pin: a new rung (any new source string) fails it."""
    assigned, returned = _close_ladder_sources(trader_tree())
    assert assigned == {"path-print", "entry-fallback"}
    assert returned == {"route-quote", "jup", ""}


def test_the_ladder_pin_detects_an_injected_source():
    """Fault injection on a scratch tree: add a new fallback rung
    `price_src = "fomo-print"` inside _close and the literal-set pin
    must see it."""
    source = inspect.getsource(trader_mod)
    anchor = 'price_src = "entry-fallback"'
    assert anchor in source, "anchor rung moved — retarget the injection"
    mutated = source.replace(
        anchor, 'price_src = "fomo-print"', 1)
    assigned, _ = _close_ladder_sources(ast.parse(mutated))
    assert assigned != {"path-print", "entry-fallback"}
    assert "fomo-print" in assigned
