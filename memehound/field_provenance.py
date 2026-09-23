"""Production write adapter for the existing Category 2B field carriers.

Callers retain provider permissions, pair guards and domain-specific clearing
rules. This module keeps each accepted value and its actual lineage together;
it does not infer missing lineage from whole-token freshness stamps.
"""
from __future__ import annotations

import copy
import math
import time
from dataclasses import replace

from .discovery_contract import (
    FieldProvenance, FieldState, MarketAuthority, ProvenanceMerge,
    merge_provenance, provenance_state, source_authority_ceiling, source_root,
)
from .source_contract import FIELD_CONTRACTS

MAX_FIELDS = 256
_ALIASES = {'dex': 'dexscreener', 'gecko': 'geckoterminal',
            'jup': 'jupiter', 'stream': 'tape', 'chain': 'rpc',
            'kol': 'social', 'x': 'social', 'ag': 'social',
            'wallet': 'social', 'boost': 'dexscreener'}


def _stamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and math.isfinite(value) and value > 0:
        return float(value)
    return None


def _same(a, b):
    try:
        return type(a) is type(b) and a == b
    except (TypeError, ValueError):
        return False


def _state(field, prov, now):
    row = FIELD_CONTRACTS.get(field)
    if prov.value is None or row is None:
        return FieldState.UNKNOWN
    return provenance_state(prov.provider_ts, prov.receipt_ts,
                            row.freshness_limit_s, now)


# Round-2 repair 2026-09-09: every typed refusal from the field writer is
# counted by reason (bounded key set), so category2-health.json can show
# "older-receipt" refusals as an outcome instead of burying them as
# conflicts. In-process counters, same lifetime as the conflict sink.
REFUSAL_REASONS = (
    'older-receipt', 'older-provider', 'stale-never-replaces-fresh',
    'canonical-pair-held',
    'zero-means-unknown', 'unknown-never-merges', 'cross-field',
    'invalid-field-stamp', 'non-finite-field', 'field-capacity', 'other')
_REFUSALS = {reason: 0 for reason in REFUSAL_REASONS}


def refusal_counts() -> dict:
    """Refusals decided by prepare_field since process start, by reason."""
    return dict(_REFUSALS)


def _note_refusal(reason) -> None:
    key = reason if reason in _REFUSALS else 'other'
    _REFUSALS[key] += 1


def prepare_field(tok, field, value, *, source, received_at, provider_at=None,
                  authority=None, now=None, allow_zero=False,
                  clear_unknown=False, generation=None, count=True):
    """Decide without writing; batch callers can reject pair switches atomically.

    ``count=False`` is the diagnosis-only form (cold re-attack 2026-09-10,
    S6): a caller asking "WOULD this conflict?" for a row that was never
    writable (an evidence-only source refused upstream) must not inflate
    the health refusal counters with its dry run."""
    decision = _decide_field(tok, field, value, source=source,
        received_at=received_at, provider_at=provider_at, authority=authority,
        now=now, allow_zero=allow_zero, clear_unknown=clear_unknown,
        generation=generation)
    if count and not decision.accepted:
        _note_refusal(decision.reason)
    return decision


def _decide_field(tok, field, value, *, source, received_at, provider_at=None,
                  authority=None, now=None, allow_zero=False,
                  clear_unknown=False, generation=None):
    now = time.time() if now is None else float(now)
    book = getattr(tok, '_field_provenance', {})
    old = book.get(field)
    if old is not None and not _same(old.value, getattr(tok, field, None)):
        old = None                 # an untracked write cannot inherit lineage
    if old is not None:
        old = replace(old, state=_state(field, old, now))
    if field not in book and len(book) >= MAX_FIELDS:
        return ProvenanceMerge(False, old, None, 'field-capacity')
    received, provided = _stamp(received_at), _stamp(provider_at)
    if (received is None or received > now + 60
            or (provided is not None and provided > now + 60)):
        return ProvenanceMerge(False, old, None, 'invalid-field-stamp')
    if isinstance(value, float) and not math.isfinite(value):
        return ProvenanceMerge(False, old, None, 'non-finite-field')
    root = source_root(source)
    incoming = FieldProvenance(
        value=copy.deepcopy(value), provider=_ALIASES.get(root, root),
        provider_ts=provided, receipt_ts=received, state=FieldState.UNKNOWN,
        authority=authority or source_authority_ceiling(source),
        generation=int(generation if generation is not None else
                       getattr(tok, '_field_generation', 0) + 1))
    incoming = replace(incoming, state=_state(field, incoming, now))
    if value is None and clear_unknown:
        # S8: receipts never go backwards for a clear either — a "got
        # nothing" received BEFORE the reading it would wipe is older news
        if (old is not None and old.receipt_ts is not None
                and received < old.receipt_ts):
            return ProvenanceMerge(False, old, None, 'older-receipt')
        return ProvenanceMerge(True, incoming, None, 'explicit-unknown')
    row = FIELD_CONTRACTS.get(field)
    if row is None and value is not None:
        # Existing allowed provider namespaces may grow. Retain their value
        # and origin, but do not claim an undefined freshness/units policy.
        return ProvenanceMerge(True, incoming, None, 'unclassified-field')
    return merge_provenance(field, old, incoming,
                            zero_valid=allow_zero or bool(row and row.zero_valid),
                            now=now)


def commit_field(tok, field, decision, *, conflicts=None):
    if not decision.accepted or decision.merged is None:
        return False
    book = getattr(tok, '_field_provenance', None)
    if book is None:
        book = tok._field_provenance = {}
    if field not in book and len(book) >= MAX_FIELDS:
        return False
    prov = decision.merged
    # Token and retained observation must not share nested mutable values.
    setattr(tok, field, copy.deepcopy(prov.value))
    book[field] = copy.deepcopy(prov)
    # a whole-value write from one response replaces any partial lineage
    partial = getattr(tok, '_field_partial_lineage', None)
    if partial:
        partial.discard(field)
    tok._field_generation = max(getattr(tok, '_field_generation', 0),
                                prov.generation)
    if decision.conflict is not None and conflicts is not None:
        try:
            conflicts.note(tok.mint, decision.conflict)
        except Exception:
            tok._field_conflict_errors = getattr(tok, '_field_conflict_errors', 0) + 1
    return True


def write_fields(tok, values, *, source, received_at, provider_at=None,
                 authority=None, now=None, allow_zero=(), clear_unknown=False,
                 conflicts=None):
    now = time.time() if now is None else float(now)
    generation = getattr(tok, '_field_generation', 0) + 1
    accepted = set()
    for field, value in values.items():
        decision = prepare_field(tok, field, value, source=source,
            received_at=received_at, provider_at=provider_at, authority=authority,
            now=now, allow_zero=field in allow_zero, clear_unknown=clear_unknown,
            generation=generation)
        if commit_field(tok, field, decision, conflicts=conflicts):
            accepted.add(field)
    return accepted


def zero_is_reading(field) -> bool:
    """Does the field's contract treat a zero as a real reading (rug_ratio
    0 = clean) rather than as unknown? Callers that pre-filter falsy values
    ask here instead of reading the contract themselves (the policy pin in
    test_evidence_provenance keeps FIELD_CONTRACTS inside this module)."""
    row = FIELD_CONTRACTS.get(field)
    return bool(row is not None and row.zero_valid)


def _mark_partial(tok, field):
    partial = getattr(tok, '_field_partial_lineage', None)
    if partial is None:
        partial = tok._field_partial_lineage = set()
    partial.add(field)


def write_union(tok, field, values, *, source, received_at, now=None):
    """A retained member cannot acquire the receipt time of a later member.

    Cold review 2026-09-10 (F6): a union over an UNSTAMPED legacy set
    used to pop the field's lineage, so the merged set read as unknown
    forever. Now the merged set is stamped with the incoming receipt and
    marked ``partial`` (retained members have no receipt of their own);
    a later whole-value write clears the marker."""
    received = _stamp(received_at)
    if received is None:
        return False
    previous = getattr(tok, field)
    incoming = set(values)
    merged = previous | incoming
    book = getattr(tok, '_field_provenance', {})
    old = book.get(field)
    partial = False
    if previous - incoming:
        if old is None or not _same(old.value, previous) or old.receipt_ts is None:
            partial = True
        else:
            received = min(old.receipt_ts, received)
            partial = field in (getattr(tok, '_field_partial_lineage', None)
                                or ())
    accepted = bool(write_fields(tok, {field: merged}, source=source,
                                 received_at=received, now=now))
    if accepted and partial:
        _mark_partial(tok, field)
    return accepted


def _plain(value):
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return [_plain(v) for v in sorted(value, key=str)]
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def snapshot_fields(tok, fields=None, *, now=None):
    """Serialize current field lineage, with unknown legacy data left unknown."""
    now = time.time() if now is None else float(now)
    book = getattr(tok, '_field_provenance', {})
    result = {}
    for field in (book if fields is None else fields):
        prov = book.get(field)
        if prov is None or not _same(prov.value, getattr(tok, field, None)):
            result[field] = dict(value=None, provider=None, provider_ts=None,
                receipt_ts=None, state='unknown', authority=None, generation=None)
            continue
        result[field] = dict(value=_plain(prov.value), provider=prov.provider,
            provider_ts=prov.provider_ts, receipt_ts=prov.receipt_ts,
            state=_state(field, prov, now).value, authority=prov.authority.value,
            generation=prov.generation)
        if field in (getattr(tok, '_field_partial_lineage', None) or ()):
            result[field]['lineage'] = 'partial'
    return result


def age_snapshot(rows, *, now):
    """Age detached records without rereading their live Token."""
    result = copy.deepcopy(rows)
    for field, row in result.items():
        contract = FIELD_CONTRACTS.get(field)
        if row.get('value') is None or contract is None:
            row['state'] = 'unknown'
        else:
            row['state'] = provenance_state(row.get('provider_ts'),
                row.get('receipt_ts'), contract.freshness_limit_s, now).value
    return result


def restore_fields(tok, rows, *, now=None):
    """Restore only lineage matching a value the ordinary radar loader restored."""
    if not isinstance(rows, dict):
        return
    now = time.time() if now is None else float(now)
    book = {}
    for field, row in list(rows.items())[:MAX_FIELDS]:
        if field.startswith('_') or not isinstance(row, dict) or not hasattr(tok, field):
            continue
        try:
            value = getattr(tok, field)
            if not _same(_plain(value), row.get('value')):
                continue
            receipt = _stamp(row.get('receipt_ts'))
            generation = row.get('generation')
            if receipt is None or receipt > now + 60 \
                    or type(generation) is not int or generation < 1:
                continue
            prov = FieldProvenance(copy.deepcopy(value), str(row['provider']),
                _stamp(row.get('provider_ts')), receipt, FieldState.UNKNOWN,
                MarketAuthority(row['authority']), generation)
            book[field] = replace(prov, state=_state(field, prov, now))
            if row.get('lineage') == 'partial':
                _mark_partial(tok, field)
        except (KeyError, TypeError, ValueError):
            continue
    tok._field_provenance = book
    tok._field_generation = max((p.generation for p in book.values()), default=0)
