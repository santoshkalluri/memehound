import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memehound import config  # noqa: E402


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


@pytest.fixture(autouse=True)
def _offline_prices(monkeypatch):
    """Tests never hit Jupiter: entry price confirmation sees 'no route',
    which is the permissive path. Divergence tests override per-case."""
    async def none(_mints):
        return {}
    monkeypatch.setattr("memehound.sources.jup_prices", none)


@pytest.fixture
def cfg(tmp_path):
    """Pure-default config with an isolated data dir. No network, no files."""
    c = config.load(str(tmp_path / "nonexistent.yaml"))
    c._d["data_dir"] = str(tmp_path / "data")
    return c
