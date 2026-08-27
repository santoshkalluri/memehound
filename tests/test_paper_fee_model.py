"""The PAPER network-fee model.

Four questions this file exists to answer, each of which the code got wrong
at some point:

  1. Is the charged amount backed by measurement, or by a round number
     somebody liked?  (It was 105,000 lamports — ~30x the median cost of
     landing a Solana transaction, justified by an uncited 0.0005 SOL.)
  2. When the fee MEASUREMENT fails, does anything notice?  (It failed on
     30/30 live attempts and the usage meter recorded every one as "ok",
     because Jupiter answers a failed build with HTTP 200 and the error in
     the response body.)
  3. Can a reader of the ledger tell a row that paid a fee from one that
     did not?  (`pricing_era == 3` was used for this and is 86% wrong.)
  4. Does `price: 0.0` mean "dead coin" or "the fee ate the proceeds"?
     (Both, indistinguishably.)

Every test here drives the REAL pricing code. tests/conftest.py replaces
`_paper_entry_fill` and `_paper_exit_quote` with no-network stubs for any
test that does not carry the opt-in markers, which leaves almost the whole
suite blind to this arithmetic.
"""
import asyncio
import json
import os
import time

import pytest

from memehound import eras, fees, jupiter_meter, selfaudit, sources
from memehound.models import Token
from memehound.trader import PaperExitKind, Trader


MINT = "FEEMODEL1111111111111111111111111111111111111"
PAYER = "FeePayer111111111111111111111111111111111"


def run(coro):
    return asyncio.run(coro)


def ledger_rows(t):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def token(decimals=6):
    return Token(
        mint=MINT, symbol="FEE", price_usd=1.0, liquidity_usd=100_000,
        vol_m5=10_000, score=80, safety=80, momentum=70, verdict="green",
        roundtrip_pct=98.0, decimals=decimals, mint_renounced=True,
        freeze_renounced=True, seen_at=time.time())


def route_quote(raw, out):
    return {"inAmount": str(raw), "outAmount": str(out),
            "priceImpactPct": "0.01", "contextSlot": 123,
            "routePlan": [{"swapInfo": {"label": "Pump.fun Amm"}}]}


def fees_on(cfg, **over):
    cfg._d["fees"]["paper_network_fees"] = True
    cfg._d["fees"].update(over)
    return cfg


# ------------------------------------------------------------------ defect 1
# The constant. Measured from this repo's own data/ directory:
#   data/jito-tips.jsonl        5,943 landed-tip snapshots, 2026-07-11..08-01
#                               median of the p50 series = 3,546 lamports
#                               p90 = 8,701, p95 = 10,556 lamports
#   ledger prio_fee             14,648 Helius getPriorityFeeEstimate samples
#                               over 31.6 days; 99.6% sit on the 10,000
#                               microlamport/CU floor, so at a 200k-600k CU
#                               swap the priority component is 2,000-6,000
#                               lamports.
# Both independent proxies put the median cost of landing near 3,500
# lamports. 100,000 is not a conservative estimate of that; it is a
# different number.

def test_default_priority_fee_is_not_the_uncited_six_figure_constant():
    """The failure: 100,000 lamports of priority fee, ~28x the measured
    median landing cost, described in the code as an upper bound."""
    assert fees.DEFAULT_PRIORITY_FEE_LAMPORTS < 100_000
    assert (fees.BASE_FEE_LAMPORTS
            + fees.DEFAULT_PRIORITY_FEE_LAMPORTS) < 105_000


def test_default_priority_fee_sits_between_the_measured_median_and_p95():
    """A cost estimate should not UNDER-charge either: paper P&L that
    under-books fees flatters itself. The default is deliberately above the
    median and no higher than the measured p95 of landed tips."""
    assert (fees.DEFAULT_PRIORITY_FEE_LAMPORTS
            > fees.MEASURED_MEDIAN_LANDED_LAMPORTS)
    assert (fees.DEFAULT_PRIORITY_FEE_LAMPORTS
            <= fees.MEASURED_P95_LANDED_LAMPORTS)


def test_measured_constants_still_match_the_data_they_were_derived_from():
    """Anchors the whole chain to something outside the code.

    Every other assertion here compares one module constant against
    another, so a single careless edit could move them together and stay
    green. This one re-derives the landed-tip distribution from
    data/jito-tips.jsonl and fails if the numbers in fees.py drift from
    what the file actually says. Skipped where the data directory is not
    present (fresh box / CI), because the constants must still be usable
    there.
    """
    path = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(fees.__file__))), "data", "jito-tips.jsonl")
    if not os.path.exists(path):
        pytest.skip("data/jito-tips.jsonl not present")
    medians = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            value = row.get("p50")
            if isinstance(value, (int, float)):
                medians.append(value * 1e9)      # SOL -> lamports
    assert len(medians) >= 5_000, "sample shrank; re-derive before trusting"
    medians.sort()

    def pct(p):
        k = (len(medians) - 1) * p / 100.0
        lo = int(k)
        hi = min(lo + 1, len(medians) - 1)
        return medians[lo] + (medians[hi] - medians[lo]) * (k - lo)

    assert round(pct(50)) == pytest.approx(
        fees.MEASURED_MEDIAN_LANDED_LAMPORTS, abs=1)
    assert round(pct(95)) == pytest.approx(
        fees.MEASURED_P95_LANDED_LAMPORTS, abs=1)
    # and the shipped default is that p95, not a number chosen beside it
    assert fees.DEFAULT_PRIORITY_FEE_LAMPORTS == pytest.approx(
        pct(95), rel=0.06)


def test_shipped_config_defaults_are_the_audited_ones():
    """Guards the values an operator actually gets. The code-level default
    in PaperFeeModel is shadowed by config's, so asserting only the former
    proves nothing about a running bot."""
    from memehound import config
    fee_cfg = config.DEFAULTS["fees"]
    assert (fee_cfg["paper_priority_fee_fallback_lamports"]
            == fees.DEFAULT_PRIORITY_FEE_LAMPORTS)
    assert fee_cfg["paper_base_fee_lamports"] == fees.BASE_FEE_LAMPORTS
    assert fee_cfg["paper_fee_simulate"] is False


def test_base_fee_is_the_exact_protocol_amount_not_an_estimate():
    """5,000 lamports/signature is fixed by the runtime — it is the one part
    of the total that is not a guess, and must not drift."""
    assert fees.BASE_FEE_LAMPORTS == 5_000


def test_charged_amount_comes_from_config_not_a_literal_in_the_hot_path(cfg):
    """The old code carried its own `100_000` literal as a second default
    beside config's. Two defaults means one of them is a lie."""
    fees_on(cfg, paper_priority_fee_fallback_lamports=7_777,
            paper_base_fee_lamports=4_242)
    t = Trader(cfg, cfg.data_dir)
    total, evidence = run(t._paper_network_fee(route_quote(1, 1)))
    assert total == 4_242 + 7_777
    assert evidence["priority_fee_lamports"] == 7_777
    assert evidence["base_fee_lamports"] == 4_242


def test_default_config_charges_the_measured_total(cfg):
    fees_on(cfg)
    t = Trader(cfg, cfg.data_dir)
    total, evidence = run(t._paper_network_fee(route_quote(1, 1)))
    assert total == fees.DEFAULT_TOTAL_FEE_LAMPORTS
    assert evidence["total_fee_lamports"] == fees.DEFAULT_TOTAL_FEE_LAMPORTS
    assert evidence["fee_sol"] == fees.DEFAULT_TOTAL_FEE_LAMPORTS / 1e9


def test_evidence_does_not_call_itself_an_upper_bound(cfg):
    """The label `configured-upper-bound` asserted something the data does
    not support. Whatever the source string is, it must not claim a bound."""
    fees_on(cfg)
    _, evidence = run(
        Trader(cfg, cfg.data_dir)._paper_network_fee(route_quote(1, 1)))
    assert "upper-bound" not in evidence["source"]
    assert evidence["source"] == fees.SOURCE_MEASURED


# ------------------------------------------------------------------ defect 2
# The measurement never worked, and the meter was structurally unable to
# say so: Jupiter returns HTTP 200 with the failure inside the body, and
# sources.jup_swap recorded "ok" for any non-None response.

def test_meter_counts_a_body_level_swap_error_as_an_error(monkeypatch):
    """THE failure: 200 OK carrying `simulationError` was booked as `ok`,
    so `swap: {"failed": 0, "ok": 8}` could never reveal 8 broken calls."""
    seen = []
    monkeypatch.setattr(sources.jupiter_meter, "record",
                        lambda purpose, outcome="ok": seen.append(
                            (purpose, outcome)))

    async def post(_url, _payload, **_kw):
        return {"simulationError": {"InstructionError": [0, "Custom"]},
                "computeUnitLimit": 1_400_000}

    monkeypatch.setattr(sources.HTTP, "post_json", post)

    res = run(sources.jup_swap({"quoteResponse": {}}))

    assert seen == [("swap", "error")]
    assert res is not None       # only the LABEL changes; callers see the body


@pytest.mark.parametrize("body", [
    {"error": "Cannot find token", "errorCode": "TOKEN_NOT_TRADABLE"},
    {"errorCode": "SOMETHING"},
    {},                                   # 200 with no transaction at all
    {"swapTransaction": ""},              # empty transaction
    ["not", "a", "dict"],
])
def test_meter_counts_every_shape_of_body_level_failure(body, monkeypatch):
    seen = []
    monkeypatch.setattr(sources.jupiter_meter, "record",
                        lambda purpose, outcome="ok": seen.append(outcome))

    async def post(_url, _payload, **_kw):
        return body

    monkeypatch.setattr(sources.HTTP, "post_json", post)
    run(sources.jup_swap({"quoteResponse": {}}))
    assert seen == ["error"]


def test_meter_still_counts_a_real_build_as_ok(monkeypatch):
    seen = []
    monkeypatch.setattr(sources.jupiter_meter, "record",
                        lambda purpose, outcome="ok": seen.append(outcome))

    async def post(_url, _payload, **_kw):
        return {"swapTransaction": "base64", "simulationError": None,
                "prioritizationFeeLamports": 9_000}

    monkeypatch.setattr(sources.HTTP, "post_json", post)
    run(sources.jup_swap({"quoteResponse": {}}))
    assert seen == ["ok"]


def test_meter_still_counts_a_transport_failure_as_failed(monkeypatch):
    seen = []
    monkeypatch.setattr(sources.jupiter_meter, "record",
                        lambda purpose, outcome="ok": seen.append(outcome))

    async def post(_url, _payload, **_kw):
        return None

    monkeypatch.setattr(sources.HTTP, "post_json", post)
    run(sources.jup_swap({"quoteResponse": {}}))
    assert seen == ["failed"]


def test_meter_state_can_hold_an_error_count(monkeypatch, tmp_path):
    """The meter's outcome vocabulary was ("ok", "failed") — literally no
    slot for "the server answered, and the answer was a failure"."""
    monkeypatch.setattr(jupiter_meter, "STATE_PATH",
                        str(tmp_path / "jupiter-spent-v2.json"))
    monkeypatch.setattr(jupiter_meter, "_state", None)
    monkeypatch.setattr(jupiter_meter, "_dirty", False)
    monkeypatch.setattr(jupiter_meter, "_last_flush", 0.0)

    assert "error" in jupiter_meter.OUTCOMES
    jupiter_meter.record("swap", "error")
    jupiter_meter.record("swap", "ok")
    st = jupiter_meter.snapshot()
    assert st["purposes"]["swap"]["error"] == 1
    assert st["calls"] == sum(st["outcomes"].values())   # invariant holds


def test_no_jupiter_swap_call_is_made_by_default(cfg, monkeypatch):
    """Each attempt burned a Developer-lane actual_trade POST to learn
    nothing. With the simulation off, the hot path must not call at all —
    even when a payer is configured."""
    called = []

    async def swap(body):
        called.append(body)
        return None

    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)
    fees_on(cfg, paper_fee_payer=PAYER)
    t = Trader(cfg, cfg.data_dir)

    total, evidence = run(t._paper_network_fee(route_quote(1, 1)))

    assert called == []
    assert total == fees.DEFAULT_TOTAL_FEE_LAMPORTS
    assert evidence["source"] == fees.SOURCE_MEASURED
    assert evidence["simulation"] == "disabled"
    assert "simulation_error" not in evidence


def test_enabled_simulation_failure_is_loud_not_silent(cfg, monkeypatch):
    """If the owner turns the simulation back on and it fails the way it
    always has, the row must say so AND the failure must be countable."""
    fees.reset_simulation_health()

    async def swap(_body):
        return {"simulationError": {"InstructionError": [0, "Custom"]},
                "computeUnitLimit": 1_400_000}

    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)
    fees_on(cfg, paper_fee_payer=PAYER, paper_fee_simulate=True)
    t = Trader(cfg, cfg.data_dir)

    total, evidence = run(t._paper_network_fee(route_quote(1, 1)))

    assert total == fees.DEFAULT_TOTAL_FEE_LAMPORTS
    assert evidence["source"] == fees.SOURCE_MEASURED
    assert evidence["simulation_error"] is True
    assert evidence["simulation"] == "failed"
    health = fees.simulation_health()
    assert health["failures"] == 1
    assert health["consecutive_failures"] == 1
    assert health["last_error"]


def test_repeated_simulation_failure_is_reported_as_broken(cfg, monkeypatch):
    """30 consecutive failures must not read the same as one flake."""
    fees.reset_simulation_health()

    async def swap(_body):
        return {"simulationError": "boom"}

    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)
    fees_on(cfg, paper_fee_payer=PAYER, paper_fee_simulate=True)
    t = Trader(cfg, cfg.data_dir)
    for _ in range(fees.SIMULATION_BROKEN_AFTER):
        run(t._paper_network_fee(route_quote(1, 1)))

    health = fees.simulation_health()
    assert health["broken"] is True
    assert health["consecutive_failures"] == fees.SIMULATION_BROKEN_AFTER


def test_a_working_simulation_is_still_preferred_over_the_default(
        cfg, monkeypatch):
    """Disabling is a fallback, not a policy against measurement. A build
    that genuinely succeeds must still win."""
    fees.reset_simulation_health()

    async def swap(_body):
        return {"swapTransaction": "base64", "simulationError": None,
                "prioritizationFeeLamports": 6_100,
                "computeUnitLimit": 240_000}

    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)
    fees_on(cfg, paper_fee_payer=PAYER, paper_fee_simulate=True)
    t = Trader(cfg, cfg.data_dir)

    total, evidence = run(t._paper_network_fee(route_quote(1, 1)))

    assert total == fees.BASE_FEE_LAMPORTS + 6_100
    assert evidence["source"] == fees.SOURCE_BUILD
    assert evidence["compute_unit_limit"] == 240_000
    assert fees.simulation_health()["consecutive_failures"] == 0


def test_simulation_needs_a_payer_even_when_switched_on(cfg, monkeypatch):
    called = []

    async def swap(body):
        called.append(body)
        return None

    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)
    fees_on(cfg, paper_fee_payer="", paper_fee_simulate=True)
    _, evidence = run(
        Trader(cfg, cfg.data_dir)._paper_network_fee(route_quote(1, 1)))
    assert called == []
    assert evidence["simulation"] == "disabled"


# ------------------------------------------------------------------ defect 3
# Nothing could tell a fee-bearing row from a fee-free one.

def test_fee_off_leaves_the_row_shape_untouched(cfg):
    """The absence of a fee block still has to mean 'no fee model', so old
    rows keep their meaning. History is never rewritten."""
    t = Trader(cfg, cfg.data_dir)
    total, evidence = run(t._paper_network_fee(route_quote(1, 1)))
    assert total == 0
    assert evidence is None


def test_a_charged_row_says_so_positively(cfg):
    fees_on(cfg)
    _, evidence = run(
        Trader(cfg, cfg.data_dir)._paper_network_fee(route_quote(1, 1)))
    assert evidence["charged"] is True
    assert evidence["fee_model"] == fees.FEE_MODEL


@pytest.mark.real_paper_entry_quote
@pytest.mark.real_paper_exit_quote
def test_ledger_marks_the_fee_regime_on_every_row_it_wrote(cfg, monkeypatch):
    """`pricing_era == 3` is 86% wrong as a fee discriminator: era 3 began
    at 03:29 and fees at 14:36, so 119 of 137 era-3 closes never paid one.
    A row must carry the answer itself."""
    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return route_quote(raw, 50_000_000)

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    fees_on(cfg)
    t = Trader(cfg, cfg.data_dir)
    assert run(t.open(token(), 0.1, "test", "", 80.0))
    assert run(t.close(MINT, 1.0, "test-exit", 80.0))

    rows = ledger_rows(t)
    opens = [r for r in rows if r.get("kind") == "open"]
    closes = [r for r in rows if r.get("kind") == "close"]
    assert opens and closes
    for row in opens + closes:
        assert row["fee_era"] == fees.FEE_MODEL
    assert (opens[-1]["entry_quote"]["network_fee"]["total_fee_lamports"]
            == fees.DEFAULT_TOTAL_FEE_LAMPORTS)
    assert (closes[-1]["exit_quote"]["network_fee"]["total_fee_lamports"]
            == fees.DEFAULT_TOTAL_FEE_LAMPORTS)
    assert closes[-1]["exit_quote"]["network_fee"]["charged"] is True


@pytest.mark.real_paper_entry_quote
@pytest.mark.real_paper_exit_quote
def test_rows_written_with_fees_off_carry_no_fee_stamp(cfg, monkeypatch):
    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return route_quote(raw, 50_000_000)

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    t = Trader(cfg, cfg.data_dir)
    assert run(t.open(token(), 0.1, "test", "", 80.0))
    for row in ledger_rows(t):
        assert "fee_era" not in row


def _close_row(*, era, pnl, fee_lamports=None, fee_era=None):
    row = {"kind": "close", "pricing_era": era, "pnl_usd": pnl,
           "t": time.time()}
    if fee_era is not None:
        row["fee_era"] = fee_era
    if fee_lamports is not None:
        row["exit_quote"] = {"network_fee": {
            "total_fee_lamports": fee_lamports,
            "charged": fee_lamports > 0}}
    return row


def test_realized_split_never_folds_era_three_into_era_two(tmp_path):
    """Regression guard: `era >= HONEST_ERA` would blend the two rulers."""
    path = tmp_path / "ledger.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        _close_row(era=2, pnl=1.0),
        _close_row(era=3, pnl=2.0),
        _close_row(era=0, pnl=-4.0),
    ]) + "\n")
    eras._CACHE.clear()
    split = eras.realized_split(str(tmp_path))
    assert split["era2_usd"] == 1.0 and split["era2_closes"] == 1
    assert split["exact_route_usd"] == 2.0 and split["exact_route_closes"] == 1
    assert split["pre_usd"] == -4.0 and split["pre_closes"] == 1


def test_realized_split_separates_fee_bearing_from_fee_free_closes(tmp_path):
    """The point of the whole exercise: a study must not be able to compare
    a fee-bearing total against a fee-free one without noticing."""
    path = tmp_path / "ledger.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in [
        _close_row(era=3, pnl=10.0),                      # era 3, pre-fees
        _close_row(era=3, pnl=-2.0, fee_lamports=15_000,  # era 3, fee-bearing
                   fee_era=fees.FEE_MODEL),
        _close_row(era=3, pnl=-1.0, fee_lamports=0,       # fee model on, no
                   fee_era=fees.FEE_MODEL),               # route -> no charge
        _close_row(era=2, pnl=5.0),
    ]) + "\n")
    eras._CACHE.clear()
    split = eras.realized_split(str(tmp_path))

    assert split["exact_route_usd"] == 7.0
    assert split["fee_closes"] == 1
    assert split["fee_usd"] == -2.0
    assert split["fee_free_closes"] == 3
    assert round(split["fee_usd"] + split["fee_free_usd"], 2) == \
        round(split["era2_usd"] + split["exact_route_usd"]
              + split["pre_usd"], 2)


# ------------------------------------------------------------------ defect 4
# price == 0.0 meant "dead coin / no route" for the whole life of this
# ledger. A dust exit whose proceeds are below the fee now books it too.

@pytest.mark.real_paper_exit_quote
def test_dust_exit_zero_price_is_labelled_fee_exceeds_proceeds(
        cfg, monkeypatch):
    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return route_quote(raw, 1)          # 1 lamport gross, fee is 15,000

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    fees_on(cfg)
    t = Trader(cfg, cfg.data_dir)

    result = run(t._paper_exit_quote(MINT, 2.5, 6, 80.0))

    assert result.kind is PaperExitKind.QUOTE
    assert result.fill_price == 0.0
    assert result.evidence["zero_price_reason"] == "fee-exceeds-proceeds"
    assert result.evidence["net_out_lamports"] < 0
    assert result.evidence["out_amount_lamports"] == 1


@pytest.mark.real_paper_exit_quote
def test_a_routed_exit_that_clears_the_fee_carries_no_zero_price_reason(
        cfg, monkeypatch):
    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return route_quote(raw, 50_000_000)

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    fees_on(cfg)
    result = run(
        Trader(cfg, cfg.data_dir)._paper_exit_quote(MINT, 2.5, 6, 80.0))

    assert result.fill_price > 0
    assert "zero_price_reason" not in result.evidence


@pytest.mark.real_paper_exit_quote
def test_no_route_zero_price_is_not_labelled_a_dust_exit(cfg, monkeypatch):
    """A dead coin and a dust exit both book 0.0. They must not look the
    same in the row."""
    async def jup(_in, _out, _raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "no_route"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    fees_on(cfg)
    result = run(
        Trader(cfg, cfg.data_dir)._paper_exit_quote(MINT, 2.5, 6, 80.0))

    assert result.kind is not PaperExitKind.QUOTE
    assert (result.evidence or {}).get("zero_price_reason") != \
        "fee-exceeds-proceeds"


@pytest.mark.real_paper_exit_quote
def test_zero_price_reason_survives_into_the_ledger_row(cfg, monkeypatch):
    """The label is worthless if it never reaches disk."""
    fees_on(cfg)
    t = Trader(cfg, cfg.data_dir)

    async def entry(_self, _tok, sol, sol_price):
        qty = 10.0
        return {"qty": qty, "usd_in": sol * sol_price,
                "entry_price": sol * sol_price / qty,
                "evidence": {"source": "test-entry",
                             "out_amount_raw": int(qty * 10 ** 6)}}

    t._paper_entry_fill = entry.__get__(t, Trader)
    assert run(t.open(token(), 0.1, "test", "", 80.0))

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return route_quote(raw, 1)

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 1.0, "dust", 80.0))

    close = [r for r in ledger_rows(t) if r.get("kind") == "close"][-1]
    assert close["price"] == 0.0
    assert close["exit_quote"]["zero_price_reason"] == "fee-exceeds-proceeds"


# ------------------------------------------------------------- defect 2 (b)
# Recording the failure is only half of it. The meter learned the word
# "error" (above), but for six hours NOTHING READ IT: `simulation_health()`
# had no consumer outside this file, and no surface — brief, pulse, ui,
# self-audit — looked at the swap counters. A failure that is written to a
# JSON file nobody opens is still a silent failure. These tests fix the
# owner-visible half: a persistently failing fee simulation must raise a
# self-audit ALARM, which is the one signal the morning brief carries.

def _meter_file(data_dir, *, calls=0, ok=0, error=0, failed=0):
    """Write the day's Jupiter meter exactly as jupiter_meter flushes it."""
    blob = {"day": 1, "calls": calls,
            "outcomes": {"ok": ok, "failed": failed, "error": error},
            "purposes": {p: {"calls": 0, "ok": 0, "failed": 0, "error": 0}
                         for p in ("price", "quote", "swap", "other")},
            "updated": "2026-08-12T00:00:00Z"}
    blob["purposes"]["swap"] = {"calls": calls, "ok": ok,
                                "failed": failed, "error": error}
    path = os.path.join(data_dir, "jupiter-spent-v2.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(blob, handle)
    return path


def test_a_persistent_swap_build_failure_raises_an_audit_alarm(tmp_path):
    """THE production condition, reproduced: every swap build comes back
    200-with-an-error. 28 of 28 real attempts did this and the owner had no
    way to find out. This must now be an alarm, not a number in a file."""
    data = str(tmp_path)
    _meter_file(data, calls=28, ok=0, error=28)

    chk = selfaudit.check_fee_simulation_health(data)

    assert chk.alarm is True
    assert chk.ok is True                  # it RAN; it found something bad
    assert "28" in chk.result


def test_a_healthy_swap_record_does_not_alarm(tmp_path):
    data = str(tmp_path)
    _meter_file(data, calls=28, ok=28)

    chk = selfaudit.check_fee_simulation_health(data)

    assert chk.alarm is False
    assert chk.ok is True


def test_the_shipped_default_makes_no_swap_calls_and_is_not_an_alarm(tmp_path):
    """With the probe off there is nothing to fail. That must read as a
    clean pass, not as an alarm and not as a check that could not run."""
    data = str(tmp_path)
    _meter_file(data, calls=0)

    chk = selfaudit.check_fee_simulation_health(data)

    assert chk.alarm is False
    assert chk.ok is True


def test_a_missing_meter_file_is_not_a_silent_pass(tmp_path):
    """`ok=False` is the house signal for "could not run". A check that
    cannot read its source must never be counted as a pass."""
    chk = selfaudit.check_fee_simulation_health(str(tmp_path))

    assert chk.alarm is False
    assert chk.ok is False


def test_the_fee_simulation_check_is_wired_into_the_audit(tmp_path):
    """A check nothing calls is exactly the bug this whole file is about."""
    data = str(tmp_path)
    _meter_file(data, calls=28, ok=0, error=28)

    report = selfaudit.run_audit(data, now=time.time(),
                                 quotes={}, liquidity={})

    names = [c["name"] for c in report["checks"]]
    assert "fee_simulation_health" in names
    assert report["alarms"] >= 1
    assert "fee" in report["summary"].lower()
