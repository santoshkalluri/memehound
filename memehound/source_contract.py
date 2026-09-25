"""Category 2A: the authoritative source→field matrix, as data.

One row per Token/market field that any provider ACTUALLY writes today
(sources.py adapters + safety.py enrichment + the app's wallet split).
Where the owner spec's authority examples and the code disagree, the row
encodes the code and the spec target sits in a comment — an aspirational
row here would launder a plan into a fact.

Not rows, by construction:
- computed fields cannot be delivered by providers; their local-only rows
  below document the observations produced by the existing calculations;
- reserved bookkeeping (mint, sources, seen_at, first_seen, graduated_at,
  first_seen_price) — quarantined by the 1C contract already;
- pumpportal fields: nomination only. Fomo's attacher writes the eight
  namespaced evidence fields below, never canonical or executable prices.

Provider labels here are 2A canon, NOT 1C source roots ("dexscreener"
vs "dex", "geckoterminal" vs "gecko") and never strategy-lane names —
the parked ``whale_fomo`` lane shares a word with the ``fomo`` provider
and must never share a symbol.

Pure data + two pure helpers. Stdlib imports only, no I/O. Production
field provenance uses these units/TTL rules; scanner row-level permissions
still govern canonical peers, same-pair refresh and evidence-only fills.
"""
from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------- providers

DEXSCREENER = "dexscreener"
GECKOTERMINAL = "geckoterminal"
RPC = "rpc"                  # Solana RPC / Helius / Alchemy holder reads
JUPITER = "jupiter"
RUGCHECK = "rugcheck"
GMGN = "gmgn"
TAPE = "tape"                # local transaction tape (streamed window)
PUMPPORTAL = "pumpportal"
SOCIAL = "social"            # wallet/KOL/X/AG feed family
FOMO = "fomo"                # HTTP + WebSocket; provider labels fomo:*
LOCAL = "local"              # in-process derived values, not provider input

PROVIDERS = frozenset({
    DEXSCREENER, GECKOTERMINAL, RPC, JUPITER, RUGCHECK, GMGN, TAPE,
    PUMPPORTAL, SOCIAL, FOMO, LOCAL,
})

# ---------------------------------------------------------------- consumers

RADAR_GATES = "radar-gates"
ENTRY_SCORING = "entry-scoring"
SAFETY_GATES = "safety-gates"
EXIT_LADDER = "exit-ladder"
EXECUTION = "execution"
EVIDENCE_CARD = "evidence-card"
DISPLAY = "display"

CONSUMERS = frozenset({
    RADAR_GATES, ENTRY_SCORING, SAFETY_GATES, EXIT_LADDER, EXECUTION,
    EVIDENCE_CARD, DISPLAY,
})

# ---------------------------------------------------------- overwrite policy

# How a permitted provider's new value relates to the sitting one. The
# provider PERMISSION half is uniform (may_overwrite below); these labels
# record the value semantics the current merge code applies on top.
OVERWRITE_AUTHORITY = "authority-rank"    # provider rank + freshness decide
OVERWRITE_PRIMARY_ONLY = "primary-only"   # a single permitted writer
OVERWRITE_MONOTONIC_MAX = "monotonic-max" # merges keep the max (boosts)
OVERWRITE_MONOTONIC_MIN = "monotonic-min" # merges keep the min (gmgn rank)

# Freshness bounds mirrored from the live constants they must follow
# (duplicated because this module may import nothing hot; a later phase
# points safety.py/sources.py at these rows instead):
PAIR_MARKET_FRESH_S = 180.0   # safety.PAIR_MARKET_FRESH_TTL
JUP_PRICE_FRESH_S = 30.0      # sources.JUP_PRICE_TTL_S
RUG_FRESH_S = 600.0           # safety.RUG_TTL
TRIP_FRESH_S = 300.0          # safety.TRIP_TTL
HOLDER_FRESH_S = 600.0        # safety.HOLDER_TTL
TAPE_FRESH_S = 240.0          # safety.TAPE_TTL
GMGN_FRESH_S = 600.0          # gmgn.deep_ttl_s default; list lanes refresh
                              # faster but 600 is the bound enrich honors
FOMO_FRESH_S = 300.0          # attacher default; category2.fomo_freshness_s overrides


@dataclass(frozen=True)
class FieldContract:
    field: str
    units: str
    primary: str
    fallbacks: tuple[str, ...]
    freshness_limit_s: float | None   # None = no expiry once actually read
    zero_valid: bool                  # False: zero means unknown, not 0
    overwrite: str
    consumers: tuple[str, ...]

    @property
    def providers(self) -> tuple[str, ...]:
        return (self.primary, *self.fallbacks)


def _market(field, units, zero_valid, consumers,
            overwrite=OVERWRITE_AUTHORITY):
    # 1C grants dex and gecko rows EQUAL canonical-pair authority; 2A
    # orders dexscreener first (spec: canonical pool/liquidity/market).
    # The rank binds only through may_overwrite, which nothing calls yet.
    return FieldContract(field, units, DEXSCREENER, (GECKOTERMINAL, GMGN),
                         PAIR_MARKET_FRESH_S, zero_valid, overwrite,
                         consumers)


def _meta(field, units, zero_valid, consumers,
          overwrite=OVERWRITE_AUTHORITY):
    # identity/social metadata: gecko rows carry no socials/websites/
    # boosts, so those three fall back to gmgn only
    fallbacks = ((GECKOTERMINAL, GMGN) if field in ("symbol", "name")
                 else (GMGN,))
    return FieldContract(field, units, DEXSCREENER, fallbacks, None,
                         zero_valid, overwrite, consumers)


def _rpc(field, units, zero_valid, consumers):
    # chain reads have NO fallback: gmgn's renounced flags are refused in
    # safety.enrich (chain-only rule) and nothing else answers for RPC
    return FieldContract(field, units, RPC, (), None, zero_valid,
                         OVERWRITE_PRIMARY_ONLY, consumers)


def _tape(field, units, zero_valid, consumers):
    # transport truth from safety.enrich: streamed tape first, gecko
    # trades as the rate-capped fallback (tok.tape_src records which).
    # Spec target adds fomo as a third flow-evidence provider — not yet.
    return FieldContract(field, units, TAPE, (GECKOTERMINAL,),
                         TAPE_FRESH_S, zero_valid, OVERWRITE_AUTHORITY,
                         consumers)


def _gmgn(field, units, zero_valid, consumers,
          overwrite=OVERWRITE_PRIMARY_ONLY):
    return FieldContract(field, units, GMGN, (), GMGN_FRESH_S, zero_valid,
                         overwrite, consumers)


def _social(field, units, zero_valid, consumers):
    # recomputed every scan from the wallet/KOL books; staleness is the
    # scan clock's problem, not a per-field TTL
    return FieldContract(field, units, SOCIAL, (), None, zero_valid,
                         OVERWRITE_PRIMARY_ONLY, consumers)


FIELD_CONTRACTS: dict[str, FieldContract] = {c.field: c for c in (
    # Fomo evidence only. Linkage stamps do not expire; a retained stamp
    # does not itself claim that the associated observation is fresh.
    FieldContract("fomo_price_usd", "usd/token", FOMO, (), FOMO_FRESH_S,
                  False, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    FieldContract("fomo_market_cap_usd", "usd", FOMO, (), FOMO_FRESH_S,
                  False, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    FieldContract("fomo_liquidity_usd", "usd", FOMO, (), FOMO_FRESH_S,
                  False, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    FieldContract("fomo_source", "text", FOMO, (), None,
                  False, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    FieldContract("fomo_generation", "generation", FOMO, (), None,
                  False, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    FieldContract("fomo_received_at", "s-epoch", FOMO, (), None,
                  False, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    FieldContract("fomo_source_at", "s-epoch", FOMO, (), None,
                  False, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    FieldContract("fomo_block_number", "block", FOMO, (), None,
                  True, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,)),
    # -------- canonical pair market (merged via apply_market_observation;
    # zero_valid=False rows still admit the SAME-PAIR zero: merge_pair_
    # fields treats a same-pool zero liquidity/price as the rug signal)
    _market("price_usd", "usd/token", False,
            (ENTRY_SCORING, RADAR_GATES, EXIT_LADDER)),
    _market("liquidity_usd", "usd", False,
            (RADAR_GATES, SAFETY_GATES, EXIT_LADDER)),
    _market("fdv", "usd", False, (RADAR_GATES, ENTRY_SCORING)),
    # adapters still WRITE zero mcap deliberately (the virtual-curve
    # marker from _pair_market_cap/_gmgn_market_cap), but since 2B hole 1
    # the merge refuses it: zero mcap means unknown, never a reading
    _market("market_cap_usd", "usd", False,
            (RADAR_GATES, ENTRY_SCORING, EVIDENCE_CARD)),
    _market("vol_m5", "usd", False, (ENTRY_SCORING,)),
    _market("vol_h1", "usd", False, (ENTRY_SCORING,)),
    _market("vol_h24", "usd", False, (ENTRY_SCORING,)),
    _market("buys_m5", "count", False, (ENTRY_SCORING,)),
    _market("sells_m5", "count", False, (ENTRY_SCORING,)),
    _market("buys_h1", "count", False, (ENTRY_SCORING,)),
    _market("sells_h1", "count", False, (ENTRY_SCORING,)),
    _market("chg_m5", "pct", True, (ENTRY_SCORING,)),
    _market("chg_h1", "pct", True, (ENTRY_SCORING,)),
    _market("chg_h24", "pct", True, (ENTRY_SCORING,)),
    _market("pair_created_ms", "ms-epoch", False,
            (RADAR_GATES, ENTRY_SCORING)),
    _market("pair_address", "base58", False,
            (EXIT_LADDER, SAFETY_GATES, RADAR_GATES)),
    _market("dex", "text", False, (RADAR_GATES, SAFETY_GATES)),
    # -------- identity/social metadata
    _meta("symbol", "text", False, (DISPLAY,)),
    _meta("name", "text", False, (DISPLAY, ENTRY_SCORING)),
    _meta("socials", "count", False, (ENTRY_SCORING,)),
    _meta("websites", "count", False, (ENTRY_SCORING,)),
    _meta("boosts", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    # -------- executable truth (spec 2F: Jupiter is price/route truth).
    # Not a Token attribute: lives on PriceMark and Position (price_src
    # "jup" | "feed-fallback" is exactly this row's provider order)
    FieldContract("exec_price_usd", "usd/token", JUPITER, (DEXSCREENER,),
                  JUP_PRICE_FRESH_S, False, OVERWRITE_AUTHORITY,
                  (EXIT_LADDER, EXECUTION)),
    # roundtrip zero is a REAL verdict: you could buy but never sell
    FieldContract("roundtrip_pct", "pct-of-sol-retained", JUPITER, (),
                  TRIP_FRESH_S, True, OVERWRITE_PRIMARY_ONLY,
                  (SAFETY_GATES,)),
    # -------- chain state (immutable per process once read; the chain
    # itself may renounce later, so RPC may refresh its own reading)
    _rpc("mint_renounced", "bool", True, (SAFETY_GATES,)),
    _rpc("freeze_renounced", "bool", True, (SAFETY_GATES,)),
    _rpc("decimals", "count", True, (EXECUTION,)),
    _rpc("supply", "tokens-ui", False, (SAFETY_GATES,)),
    _rpc("token2022", "bool", True, (SAFETY_GATES,)),
    _rpc("t22_traps", "list", True, (SAFETY_GATES,)),
    _rpc("xfer_fee_bps", "bps", True, (SAFETY_GATES,)),
    # holder concentration: gmgn rate*100 fills only when the RPC read
    # answered None (safety.enrich fallback, unit-converted)
    FieldContract("top10_pct", "pct", RPC, (GMGN,), HOLDER_FRESH_S, True,
                  OVERWRITE_AUTHORITY, (SAFETY_GATES,)),
    # -------- rugcheck
    FieldContract("rug_score", "risk-0-100", RUGCHECK, (), RUG_FRESH_S,
                  True, OVERWRITE_PRIMARY_ONLY, (SAFETY_GATES,)),
    FieldContract("rug_risks", "list", RUGCHECK, (), RUG_FRESH_S, True,
                  OVERWRITE_PRIMARY_ONLY, (SAFETY_GATES,)),
    # -------- transaction-flow evidence off the tape window
    _tape("tape_organic", "organic-0-100", True,
          (SAFETY_GATES, ENTRY_SCORING, EVIDENCE_CARD)),
    _tape("tape_src", "text", False, (EVIDENCE_CARD,)),
    _tape("whale_buy", "usd", True, (ENTRY_SCORING,)),
    _tape("whale_net_sol", "sol", True, (ENTRY_SCORING, EXIT_LADDER)),
    _tape("dolphin_net_sol", "sol", True, (ENTRY_SCORING,)),
    _tape("large_buyers", "count", True, (ENTRY_SCORING,)),
    _tape("flow_breadth", "count", True, (ENTRY_SCORING,)),
    _tape("phase", "enum", False, (ENTRY_SCORING, EVIDENCE_CARD)),
    _tape("inflow_proven", "map-wallet-usd", True,
          (ENTRY_SCORING, EVIDENCE_CARD)),
    _tape("inflow_promising", "count", True, (ENTRY_SCORING,)),
    _tape("inflow_dumb", "count", True, (ENTRY_SCORING,)),
    _tape("smart_buyers", "set", True, (ENTRY_SCORING,)),
    # -------- wallet/KOL/X/AG context
    _social("in_roster", "count", True, (DISPLAY,)),
    _social("in_watch", "count", True, (DISPLAY,)),
    _social("confluence", "count", True, (ENTRY_SCORING, EVIDENCE_CARD)),
    _social("confl", "text", True, (ENTRY_SCORING, EVIDENCE_CARD)),
    # part 2b: evidence only — the consumer tuple is the machine-readable
    # proof that no entry path reads these
    _social("kol_in", "list", True, (EVIDENCE_CARD,)),
    _social("insider_in", "text", True, (EVIDENCE_CARD,)),
    # -------- gmgn evidence (normalized signals only; counts merge
    # monotonically across lanes inside one scan via _merge_gmgn)
    _gmgn("gmgn_rank", "rank-1-best", False, (DISPLAY,),
          overwrite=OVERWRITE_MONOTONIC_MIN),
    _gmgn("gmgn_hot_level", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_visiting_count", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_smart_degen_count", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_renowned_count", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_smart_buyers", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_kol_buyers", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_smart_buy_count", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_kol_buy_count", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_smart_buy_usd", "usd", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_kol_buy_usd", "usd", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_last_buy_at", "s-epoch", False, (DISPLAY,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_holder_count", "count", False,
          (ENTRY_SCORING, EXIT_LADDER),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_signal_count", "count", False, (ENTRY_SCORING,),
          overwrite=OVERWRITE_MONOTONIC_MAX),
    _gmgn("gmgn_signal_types", "set", False, (ENTRY_SCORING,)),
    _gmgn("gmgn_last_signal_at", "s-epoch", False, (DISPLAY,)),
    # rug_ratio 0 = clean is a real reading; None = unknown
    _gmgn("gmgn_rug_ratio", "fraction-0-1", True, (SAFETY_GATES,)),
    _gmgn("gmgn_rug_src", "text", True, (EVIDENCE_CARD,)),
    _gmgn("gmgn_rug_age_h", "hours", True, (EVIDENCE_CARD,)),
    _gmgn("gmgn_top10_holder_rate", "fraction-0-1", True,
          (SAFETY_GATES,)),
    _gmgn("gmgn_bundler_rate", "fraction-0-1", True, (SAFETY_GATES,)),
    _gmgn("gmgn_insider_rate", "fraction-0-1", True, (SAFETY_GATES,)),
    _gmgn("gmgn_sniper_count", "count", False, (SAFETY_GATES,)),
    _gmgn("gmgn_is_wash_trading", "bool", True, (SAFETY_GATES,)),
    _gmgn("gmgn_is_honeypot", "bool", True, (SAFETY_GATES,)),
    _gmgn("gmgn_creator_token_status", "text", False, (SAFETY_GATES,)),
    _gmgn("gmgn_launchpad", "text", False, (DISPLAY,)),
    _gmgn("gmgn_pool_exchange", "text", False, (DISPLAY,)),
    _gmgn("gmgn_kline_trend_pct", "pct", True, (ENTRY_SCORING,)),
    _gmgn("gmgn_kline_volume_usd", "usd", True, (ENTRY_SCORING,)),
    _gmgn("gmgn_kline_volatility_pct", "pct", True, (ENTRY_SCORING,)),
)}

# Linkage is recorded where values are actually written. These stamps do not
# expire independently of the observations they describe.
for _field, _provider, _fallbacks, _units in (
    ('mint_config_at', RPC, (), 's-epoch'),
    ('rug_score_at', RUGCHECK, (), 's-epoch'),
    ('top10_src', RPC, (GMGN,), 'text'),
    ('roundtrip_at', JUPITER, (), 's-epoch'),
    ('gmgn_risk_src', GMGN, (), 'text'),
    ('gmgn_risk_age_h', GMGN, (), 'hours'),
):
    FIELD_CONTRACTS[_field] = FieldContract(_field, _units, _provider,
        _fallbacks, None, True, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,))

# AG's existing cache can fill a missing creator-risk refusal, never displace
# a live or GMGN-cached result. The safety writer owns that contextual rule.
for _field in ('gmgn_rug_ratio', 'gmgn_rug_src', 'gmgn_rug_age_h'):
    _row = FIELD_CONTRACTS[_field]
    FIELD_CONTRACTS[_field] = FieldContract(_row.field, _row.units, GMGN,
        (SOCIAL,), _row.freshness_limit_s, _row.zero_valid,
        _row.overwrite, _row.consumers)

for _field, _units in (
    ('score', 'score-0-100'), ('safety', 'score-0-100'),
    ('momentum', 'score-0-100'), ('verdict', 'enum'), ('trend', 'score'),
    ('spark', 'text'), ('meta_heat', 'count'), ('shakeout', 'state'),
    ('chg_m30', 'pct'), ('graduated_at', 's-epoch'),
):
    FIELD_CONTRACTS[_field] = FieldContract(_field, _units, LOCAL, (),
        PAIR_MARKET_FRESH_S, True, OVERWRITE_PRIMARY_ONLY, (EVIDENCE_CARD,))


def contract_for(field: str) -> FieldContract:
    """The row for one field; unknown fields fail loudly, never default."""
    try:
        return FIELD_CONTRACTS[field]
    except KeyError:
        raise KeyError(f"no source contract for field {field!r}") from None


def may_overwrite(field: str, incumbent_provider: str,
                  challenger_provider: str, incumbent_is_fresh: bool,
                  ) -> bool:
    """Whether one provider's write may displace another's, per the matrix.

    Permission only — value rules (stale-never-replaces-fresh, zero,
    generation) belong to the 2B merge functions. A provider outside the
    row writes never; a provider always refreshes itself; a permitted
    provider always displaces an unpermitted incumbent; between permitted
    providers the earlier-listed one wins while the sitting value is
    fresh, and any permitted provider may replace a stale one.
    """
    contract = contract_for(field)
    providers = contract.providers
    if challenger_provider not in providers:
        return False
    if challenger_provider == incumbent_provider:
        return True
    if incumbent_provider not in providers:
        return True
    if providers.index(challenger_provider) \
            < providers.index(incumbent_provider):
        return True
    return not incumbent_is_fresh
