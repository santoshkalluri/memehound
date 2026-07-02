import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memehound import config  # noqa: E402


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
