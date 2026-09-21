import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memehound import config  # noqa: E402


@pytest.fixture(autouse=True)
def _no_daemon_in_process_table(monkeypatch):
    """App() now decides passivity from the process table (cold attack
    F1b): a test must never inherit "a daemon runs on this box". Tests of
    daemon_pid itself patch _pid_is_watch again on top of this."""
    from memehound import app as app_mod
    monkeypatch.setattr(app_mod, "_pid_is_watch", lambda pid: False)
    app_mod._daemon_pid_cache.clear()
    # round 5 (F4.1): scan/scout/grade also ask systemd whether the
    # daemon's unit owns the data dir; a test never inherits this box's
    # live unit. Tests of the witness itself patch it again on top.
    monkeypatch.setattr(app_mod, "_daemon_unit_state", lambda: "inactive",
                        raising=False)
    # round 5 (D4.1): the trade watchdog's per-process alarm counter
    getattr(app_mod, "_WATCHDOG_RAM", {}).clear()
    getattr(app_mod, "_WATCHDOG_UNSAVABLE_TOLD", set()).clear()


@pytest.fixture(autouse=True)
def _gmgn_meter_offline(tmp_path, monkeypatch):
    """Tests never touch the live GMGN counter. Two tests
    (test_gmgn_rate_limit_backoff_*) drive the real `_gmgn_json`, so without
    this every `pytest` run would add phantom calls to the day's real
    data/gmgn-spent.json and corrupt the baseline it exists to measure."""
    from memehound import gmgn_meter
    monkeypatch.setattr(gmgn_meter, "STATE_PATH",
                        str(tmp_path / "gmgn-spent.json"))
    monkeypatch.setattr(gmgn_meter, "_state", None)


@pytest.fixture(autouse=True)
def _jupiter_meter_offline(tmp_path, monkeypatch):
    """Tests never touch the live Jupiter counter: any test that drives
    jup_prices/jup_quote/live._swap against a mock would otherwise add
    phantom calls to the real data/jupiter-spent.json."""
    from memehound import jupiter_meter
    monkeypatch.setattr(jupiter_meter, "STATE_PATH",
                        str(tmp_path / "jupiter-spent.json"))
    monkeypatch.setattr(jupiter_meter, "_state", None)


@pytest.fixture(autouse=True)
def _jupiter_scheduler_offline(monkeypatch):
    """No test inherits a key or an event-loop-bound worker from another."""
    from memehound import sources
    from memehound.jupiter_priority import JupiterPriorityScheduler
    monkeypatch.setattr(sources, "_JUPITER_SCHEDULER",
                        JupiterPriorityScheduler())


@pytest.fixture(autouse=True)
def _gmgn_budget_cache_offline(tmp_path, monkeypatch):
    """Tests never read the live GMGN meter files through gmgn_budget, and
    never touch the real data/gmgn-rug-cache.json: both would leak live spend
    or phantom verdicts between the suite and production."""
    from memehound import gmgn_budget, gmgn_cache
    monkeypatch.setattr(gmgn_budget, "METER_PATHS",
                        [str(tmp_path / "gmgn-spent.json"),
                         str(tmp_path / "gmgn-walletminer-spent.json")])
    monkeypatch.setattr(gmgn_budget, "_cache", {})
    monkeypatch.setattr(gmgn_budget, "DAY_WEIGHT_CEILING", 0)
    monkeypatch.setattr(gmgn_budget, "MINER_WEIGHT_CEILING", 0)
    monkeypatch.setattr(gmgn_budget, "ROLE", "bot")
    monkeypatch.setattr(gmgn_cache, "STATE_PATH",
                        str(tmp_path / "gmgn-rug-cache.json"))
    monkeypatch.setattr(gmgn_cache, "_state", None)
    monkeypatch.setattr(gmgn_cache, "_mint_creator", {})
    monkeypatch.setattr(gmgn_cache, "_index_at", 0.0)
    monkeypatch.setattr(gmgn_cache, "_index_loader", None)
    monkeypatch.setattr(gmgn_cache, "ENABLED", False)
    # round 5 (F4.2): the passive App flips the cache read-only and points
    # it under cfg.data_dir; neither may leak between tests
    monkeypatch.setattr(gmgn_cache, "READ_ONLY", False, raising=False)
    monkeypatch.setattr(gmgn_cache, "AG_STATE_PATH",
                        str(tmp_path / "ag-drain-cache.json"))
    monkeypatch.setattr(gmgn_cache, "_ag_state", None)


@pytest.fixture(autouse=True)
def _offline_prices(monkeypatch):
    """Tests never hit Jupiter: entry price confirmation sees 'no route',
    which is the permissive path. Divergence tests override per-case."""
    async def none(_mints, **_kwargs):
        return {}
    monkeypatch.setattr("memehound.sources.jup_prices", none)


@pytest.fixture(autouse=True)
def _offline_paper_entry_fill(monkeypatch, request):
    """Unrelated trader tests use a no-network exact-price paper fixture.

    Exact-quote tests opt into the real helper and stub Jupiter explicitly.
    This prevents hundreds of strategy tests from touching the network while
    keeping the production fail-closed path covered by dedicated regressions.
    The default mirrors era 3's no-second-haircut model; a test of historical
    era-2 math must opt in with ``legacy_paper_entry_fill``.
    """
    if request.node.get_closest_marker("real_paper_entry_quote"):
        return

    async def fill(self, tok, sol, sol_price):
        price = float(tok.price_usd or 0.0)
        if not price or not sol_price:
            return None
        legacy = request.node.get_closest_marker("legacy_paper_entry_fill")
        entry = price * (1 + self.cfg.copy.sim_haircut_pct / 100.0) \
            if legacy else price
        usd_in = sol * sol_price
        qty = usd_in / entry
        return {
            "qty": qty,
            "usd_in": usd_in,
            "entry_price": entry,
            "evidence": {
                "source": ("pytest-legacy-paper-fill" if legacy
                           else "pytest-exact-paper-fill"),
                "requested_in_raw": int(sol * 1e9),
                "requested_sol": sol,
                "out_amount_raw": int(qty * 10 ** tok.decimals),
                "out_decimals": tok.decimals,
            },
        }

    monkeypatch.setattr("memehound.trader.Trader._paper_entry_fill", fill)


@pytest.fixture(autouse=True)
def _offline_paper_exit_quote(monkeypatch, request):
    """Unrelated strategy tests get deterministic executable PAPER exits.

    Dedicated era-3 tests opt into the real strict Jupiter helper. Historical
    strategy assertions keep their old simulated fill so this fixture isolates
    the accounting-boundary change from exit-policy behavior.
    """
    if request.node.get_closest_marker("real_paper_exit_quote"):
        return
    from memehound.trader import (PaperExitKind, PaperExitQuote,
                                  _raw_token_qty)

    async def quoted(self, mint, qty, decimals, sol_price,
                     requested_raw=None, *,
                     trigger_price=0.0):
        raw = requested_raw or _raw_token_qty(qty, decimals)
        sold = raw / (10 ** decimals) if raw else 0.0
        if not raw or not sol_price:
            return PaperExitQuote(PaperExitKind.INVALID,
                                  reason="pytest-invalid-exit")
        if trigger_price <= 0:
            return PaperExitQuote(
                PaperExitKind.NO_ROUTE, requested_raw=raw, sold_qty=sold,
                reason="pytest-no-route",
                evidence={"source": "pytest-no-route",
                          "requested_raw": raw})
        haircut = self.cfg.copy.sim_haircut_pct / 100.0
        fill = trigger_price * (1 - haircut)
        proceeds = fill * sold
        return PaperExitQuote(
            PaperExitKind.QUOTE, requested_raw=raw, sold_qty=sold,
            out_lamports=max(1, int(proceeds / sol_price * 1e9)),
            proceeds_usd=proceeds, fill_price=fill,
            evidence={"source": "pytest-exact-paper-exit",
                      "requested_raw": raw})

    monkeypatch.setattr("memehound.trader.Trader._paper_exit_quote", quoted)


@pytest.fixture
def cfg(tmp_path):
    """Pure-default config with an isolated data dir. No network, no files."""
    c = config.load(str(tmp_path / "nonexistent.yaml"))
    c._d["data_dir"] = str(tmp_path / "data")
    return c


@pytest.fixture(autouse=True)
def _round3_process_flags_and_stamps(tmp_path, monkeypatch):
    """Cold attack round 3 (2026-09-21): the passive App flips two
    module flags (revalpool.READ_ONLY, gmgn_meter.READ_ONLY_PATH) and
    pulsecheck writes its tmpfs restart stamp under RESTART_STAMP_DIR.
    None of that may leak between tests or into /run/user."""
    from memehound import pulsecheck, revalpool, wallet_cursor_store
    monkeypatch.setattr(revalpool, "READ_ONLY", False)
    monkeypatch.setattr(pulsecheck, "RESTART_STAMP_DIR",
                        str(tmp_path / "run"))
    # round 4 (A3.2): the cursor store's frozen-checkpoint stamp lives on
    # tmpfs too; keyed by file path, but never in /run/user from a test
    monkeypatch.setattr(wallet_cursor_store, "STALE_STAMP_DIR",
                        str(tmp_path / "run"), raising=False)
    # round 4 (F3.1): the passive App flips module-level read-only flags
    # and points the Jupiter meter under the data dir; none may leak
    from memehound import gradegovernor, jupiter_meter, supplybook, walletcache
    monkeypatch.setattr(walletcache, "READ_ONLY", False, raising=False)
    monkeypatch.setattr(supplybook, "READ_ONLY", False, raising=False)
    monkeypatch.setattr(gradegovernor, "READ_ONLY", False, raising=False)
    monkeypatch.setattr(jupiter_meter, "READ_ONLY", False, raising=False)
    monkeypatch.setattr(jupiter_meter, "STATE_PATH",
                        str(tmp_path / "jupiter-spent-v2.json"))
