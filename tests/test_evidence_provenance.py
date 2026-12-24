"""Category 2B provenance rules on the 1C lineage + the 2G record shape.

One attack per rule: stale-beats-fresh, zero-vs-unknown, canonical-pair
overwrite, market_cap/fdv cross-contamination, retention bound overflow,
generation rewind — and the AST tripwires that pin Phase A dark:
``apply_market_observation`` stays the sole production market-merge
caller, and nothing in production touches the new provenance path yet.
"""
import ast
import json
import time
from pathlib import Path

import pytest

import memehound
from memehound.discovery_contract import (
    ConflictLedger,
    ConflictRing,
    FieldConflict,
    FieldProvenance,
    FieldState,
    MarketAuthority,
    merge_provenance,
    provenance_state,
)
from memehound.evidence_record import EvidenceRecord
from memehound.source_contract import contract_for

T0 = 1_700_000_000.0


def prov(value, provider="dexscreener", state=FieldState.FRESH,
         authority=MarketAuthority.CANONICAL_PAIR, generation=0,
         provider_ts=T0, receipt_ts=T0):
    return FieldProvenance(value=value, provider=provider,
                           provider_ts=provider_ts, receipt_ts=receipt_ts,
                           state=state, authority=authority,
                           generation=generation)


# ------------------------------------------------------------- merge rules


def test_stale_never_replaces_fresh():
    fresh = prov(1.0)
    stale = prov(2.0, provider="geckoterminal", state=FieldState.STALE)
    result = merge_provenance("price_usd", fresh, stale, zero_valid=False)
    assert not result.accepted
    assert result.reason == "stale-never-replaces-fresh"
    assert result.merged is fresh
    # the inverse merges: fresh data replaces a stale incumbent
    flipped = merge_provenance("price_usd", stale, fresh, zero_valid=False)
    assert flipped.accepted
    assert flipped.merged.value == 1.0


def test_unknown_never_merges_and_none_never_becomes_zero():
    unknown = prov(None, state=FieldState.UNKNOWN)
    result = merge_provenance("price_usd", None, unknown, zero_valid=False)
    assert not result.accepted
    assert result.reason == "unknown-never-merges"
    assert result.merged is None          # missing stays missing, never 0
    # a real value under an UNKNOWN state is still no observation
    ghost = prov(3.0, state=FieldState.UNKNOWN)
    assert not merge_provenance("price_usd", None, ghost,
                                zero_valid=False).accepted


def test_zero_from_a_zero_invalid_field_never_becomes_a_value():
    zero = prov(0.0)
    refused = merge_provenance(
        "price_usd", None, zero,
        zero_valid=contract_for("price_usd").zero_valid)
    assert not refused.accepted
    assert refused.reason == "zero-means-unknown"
    assert refused.merged is None
    # zero IS a reading where the matrix says so: roundtrip 0 = "you can
    # buy but never leave"
    accepted = merge_provenance(
        "roundtrip_pct", None, prov(0.0, provider="jupiter"),
        zero_valid=contract_for("roundtrip_pct").zero_valid)
    assert accepted.accepted
    assert accepted.merged.value == 0.0


def test_bool_false_is_a_reading_not_a_zero():
    # freeze_renounced=False is the single most load-bearing negative in
    # the scorer; the zero guard must never eat it (bool-as-number lesson)
    result = merge_provenance("mint_renounced", None,
                              prov(False, provider="rpc"), zero_valid=False)
    assert result.accepted
    assert result.merged.value is False


def test_secondary_source_cannot_change_the_canonical_pair():
    held = prov("pool-A")
    challenger = prov("pool-B", provider="gmgn",
                      authority=MarketAuthority.MARKET_EVIDENCE)
    result = merge_provenance("pair_address", held, challenger,
                              zero_valid=False)
    assert not result.accepted
    assert result.reason == "canonical-pair-held"
    assert result.merged is held
    # a canonical challenger may still replace (pair switches stay possible)
    canonical = prov("pool-B", provider="geckoterminal")
    assert merge_provenance("pair_address", held, canonical,
                            zero_valid=False).accepted


def test_market_cap_and_fdv_never_cross_contaminate():
    fdv = prov(1_000_000.0)
    for field, source_field in (("market_cap_usd", "fdv"),
                                ("fdv", "market_cap_usd")):
        result = merge_provenance(field, None, fdv, zero_valid=True,
                                  source_field=source_field)
        assert not result.accepted, field
        assert result.reason == "cross-field", field
        assert result.merged is None
    # naming the same field is not aliasing
    assert merge_provenance("fdv", None, fdv, zero_valid=True,
                            source_field="fdv").accepted


def test_generation_never_decreases():
    old = prov(1.0, generation=7)
    late = prov(1.0, provider="dexscreener", generation=3)
    merged = merge_provenance("price_usd", old, late, zero_valid=False)
    assert merged.accepted
    assert merged.merged.generation == 7
    newer = prov(1.0, generation=9)
    assert merge_provenance("price_usd", old, newer,
                            zero_valid=False).merged.generation == 9


# ------------------------------------------------- conflict retention bounds


def test_same_provider_refresh_is_not_a_conflict():
    result = merge_provenance("price_usd", prov(1.0), prov(100.0), now=T0)
    assert result.accepted
    assert result.merged.value == 100.0
    assert result.conflict is None


def test_fresh_conflict_is_retained_and_bounded():
    ring = ConflictRing()
    incumbent = prov(1.0)
    for step in range(20):
        challenger = prov(100.0 + step, provider="geckoterminal")
        result = merge_provenance("price_usd", incumbent, challenger,
                                  zero_valid=False)
        assert result.accepted            # fresh-over-fresh merges…
        assert result.conflict is not None  # …but the disagreement is kept
        ring.note("mintA", result.conflict)
    held = ring.conflicts("mintA")
    assert len(held) == 8                 # ring cap: last 8 survive
    assert [c.challenger.value for c in held] == [
        100.0 + step for step in range(12, 20)]
    # sub-material disagreement is noise, not a conflict
    close = merge_provenance("price_usd", prov(1.0),
                             prov(1.005, provider="geckoterminal"),
                             zero_valid=False)
    assert close.accepted and close.conflict is None


def test_conflict_ring_bounds_its_mint_universe_too():
    ring = ConflictRing(per_mint=8, max_mints=4)
    conflict = merge_provenance("price_usd", prov(1.0),
                                prov(2.0, provider="geckoterminal"),
                                zero_valid=False).conflict
    for index in range(6):
        ring.note(f"mint{index}", conflict)
    assert ring.conflicts("mint0") == ()  # oldest mints evicted
    assert ring.conflicts("mint1") == ()
    assert len(ring.conflicts("mint5")) == 1


def test_conflict_ledger_respects_its_byte_cap(tmp_path):
    path = tmp_path / "conflicts.jsonl"
    ledger = ConflictLedger(path, max_bytes=1500)
    record = {"mint": "m" * 40, "field": "price_usd",
              "incumbent": 1.0, "challenger": 2.0, "at": T0}
    for _ in range(40):
        assert ledger.append(record)
    rotated = Path(str(path) + ".1")
    assert path.stat().st_size <= 1500
    assert rotated.stat().st_size <= 1500
    assert not Path(str(path) + ".2").exists()   # one generation, ever
    for line in path.read_text().splitlines():
        assert json.loads(line)["field"] == "price_usd"
    # a single record larger than the cap can never rotate its way in
    assert not ledger.append({"blob": "x" * 4000})


# --------------------------------------------------------- state classifier


def test_provenance_state_classification():
    now = T0 + 100.0
    assert provenance_state(provider_ts=None, receipt_ts=None,
                            freshness_limit_s=60.0,
                            now=now) is FieldState.UNKNOWN
    assert provenance_state(provider_ts=T0 + 90.0, receipt_ts=T0 + 90.0,
                            freshness_limit_s=60.0,
                            now=now) is FieldState.FRESH
    assert provenance_state(provider_ts=T0, receipt_ts=T0 + 99.0,
                            freshness_limit_s=60.0,
                            now=now) is FieldState.STALE
    # no limit = does not expire once actually received (rpc mint config)
    assert provenance_state(provider_ts=None, receipt_ts=T0,
                            freshness_limit_s=None,
                            now=now) is FieldState.FRESH


# ------------------------------------------------------------ 2G record shape


def test_evidence_record_shape_is_typed_and_serializable():
    record = EvidenceRecord(
        mint="So11111111111111111111111111111111111111112",
        market={"price_usd": 1.0}, security={"rug_score": 5.0},
        sellability={"roundtrip_pct": 97.0}, flow={"whale_net_sol": 3.2},
        social={"confl": "whale+kol"},
        conflicts=({"field": "price_usd"},),
        freshness={"price_usd": "fresh"},
        score=71.5, verdict="🟢", rank=3, reasons=("organic-tape",),
        generation=12,
    )
    payload = record.to_dict()
    assert set(payload) == {
        "mint", "market", "security", "sellability", "flow", "social",
        "conflicts", "freshness", "score", "verdict", "rank", "reasons",
        "generation", "provenance",
    }
    json.dumps(payload)
    with pytest.raises(Exception):
        record.score = 0.0                # frozen: evidence is immutable


# -------------------------------------------------------------- AST tripwires

_NEW_NAMES = frozenset({
    "FieldConflict", "FieldProvenance", "FieldState", "ProvenanceMerge",
    "merge_provenance", "provenance_state", "ConflictRing", "ConflictLedger",
    "EvidenceRecord", "contract_for", "may_overwrite", "FieldContract",
    "FIELD_CONTRACTS",
})
_DEFINING = {"discovery_contract.py", "source_contract.py",
             "evidence_record.py"}
# Phase D (2G SHADOW) is the FIRST deliberate consumer, breaking this pin
# exactly as the docstring below demands: evidence_shadow.py may name
# EvidenceRecord and ConflictLedger. It assembles records BESIDE the old
# path, consumed by nothing (its own suite pins that the scan hook only
# enqueues and that exit paths never read shadow names). Everything else
# — app, trader, safety — stays dark until its own phase.
_SHADOW_CONSUMER = "evidence_shadow.py"
_SHADOW_ALLOWED_NAMES = frozenset({"EvidenceRecord", "ConflictLedger"})
# PRODUCERS round: scanner.py is the SECOND deliberate consumer — the
# ConflictRing production writer at apply_market_observation's refusal
# paths (test_category2_producers.py pins its behavior). It may name the
# conflict vocabulary ONLY; merge_provenance and the 2A matrix names
# (contract_for/may_overwrite/FieldContract/FIELD_CONTRACTS) stay dark
# everywhere until the 2B merge integration's own phase.
_CONFLICT_WRITER = "scanner.py"
_CONFLICT_WRITER_ALLOWED_NAMES = frozenset({
    "ConflictRing", "ConflictLedger", "FieldConflict", "FieldProvenance",
    "FieldState",
})


def _production_modules():
    root = Path(memehound.__file__).resolve().parent
    return [p for p in sorted(root.glob("*.py")) if p.name not in _DEFINING]


def test_apply_market_observation_remains_the_sole_merge_caller():
    """Every production call of the market-merge path (merge_pair_fields)
    must live inside ``apply_market_observation`` — the same consolidation
    1C exists to protect, re-pinned before Phase A adds a second merge
    vocabulary anywhere near it."""
    offenders = []
    for path in _production_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        stack: list[str] = []

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Call(self, node):
                name = ""
                if isinstance(node.func, ast.Name):
                    name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                if name == "merge_pair_fields":
                    where = stack[-1] if stack else "<module>"
                    if where != "apply_market_observation":
                        offenders.append(f"{path.name}:{where}:{node.lineno}")
                self.generic_visit(node)

        Visitor().visit(tree)
    assert not offenders, offenders


def test_provenance_policy_is_centralized_in_the_production_adapter():
    """Write sites use one adapter; pair authority and strategy policy stay put."""
    offenders = []
    consumers = {_SHADOW_CONSUMER: _SHADOW_ALLOWED_NAMES,
                 _CONFLICT_WRITER: _CONFLICT_WRITER_ALLOWED_NAMES,
                 'opportunity_history.py': frozenset({'ConflictLedger'}),
                 'maintenance.py': frozenset({'FieldProvenance'}),   # copies snapshots, writes none
                 'field_provenance.py': frozenset({
                     'FieldProvenance', 'FieldState', 'ProvenanceMerge',
                     'merge_provenance', 'provenance_state', 'FIELD_CONTRACTS'})}
    for path in _production_modules():
        allowed = consumers.get(path.name, frozenset())
        forbidden = _NEW_NAMES - allowed
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in forbidden:
                        offenders.append(
                            f"{path.name}:{node.lineno}:import {alias.name}")
            elif isinstance(node, ast.Name) and node.id in forbidden:
                offenders.append(f"{path.name}:{node.lineno}:{node.id}")
            elif isinstance(node, ast.Attribute) and node.attr in forbidden:
                offenders.append(f"{path.name}:{node.lineno}:.{node.attr}")
    assert not offenders, offenders
