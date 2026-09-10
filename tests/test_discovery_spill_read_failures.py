import builtins
import hashlib
import os

import pytest

from memehound.discovery_work import DiscoverySpill, is_solana_mint


def _mint(i):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    raw = hashlib.sha256(str(i).encode()).digest()
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = alphabet[r] + out
    out = "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out
    assert is_solana_mint(out)
    return out


def _seed(path):
    spill = DiscoverySpill(str(path))
    rows = [(_mint(i), "pumpportal-backfill:create") for i in range(201)]
    for row in rows:
        assert spill.append(*row)
    return spill, rows


def _fail_reads(monkeypatch, path):
    real_open = builtins.open
    calls = []

    def failing_open(file, mode="r", *args, **kwargs):
        if os.fspath(file) == str(path) and mode == "rb":
            calls.append(mode)
            raise OSError(5, "read fault")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", failing_open)
    return calls


def test_ack_read_failure_preserves_undrained_rows_and_retries(tmp_path,
                                                            monkeypatch):
    path = tmp_path / "spill.jsonl"
    spill, rows = _seed(path)
    before = path.read_bytes()
    assert spill.drain() == rows[:200]
    with monkeypatch.context() as fault:
        calls = _fail_reads(fault, path)
        assert spill.ack() is False
        assert calls == ["rb"]
    assert path.read_bytes() == before
    assert spill._taken == 200
    assert spill.health()["rows"] == 201
    assert spill.health()["failed_total"] == 1
    assert spill.health()["acked_total"] == 0
    assert DiscoverySpill(str(path)).drain(limit=201) == rows
    assert spill.ack() is True
    assert spill._taken == 0
    assert spill.health()["acked_total"] == 200
    assert DiscoverySpill(str(path)).drain() == rows[200:]


def test_drain_read_failure_keeps_pending_ack_and_rows(tmp_path, monkeypatch):
    path = tmp_path / "spill.jsonl"
    spill, rows = _seed(path)
    before = path.read_bytes()
    assert spill.drain() == rows[:200]
    with monkeypatch.context() as fault:
        calls = _fail_reads(fault, path)
        with pytest.raises(OSError, match="read fault"):
            spill.drain()
        assert calls == ["rb"]
    assert path.read_bytes() == before
    assert spill._taken == 200
    assert spill.health()["drained_total"] == 200
    assert spill.health()["failed_total"] == 1
    assert spill.ack() is True
    assert DiscoverySpill(str(path)).drain() == rows[200:]


def test_never_created_spill_is_empty_without_failure(tmp_path):
    path = tmp_path / "spill.jsonl"
    spill = DiscoverySpill(str(path))
    assert spill.drain() == []
    assert spill.ack() is True
    assert spill.health()["failed_total"] == 0
    assert not path.exists()


def test_missing_spill_with_pending_rows_is_not_empty_success(tmp_path):
    path = tmp_path / "spill.jsonl"
    backup = tmp_path / "spill.saved"
    spill, rows = _seed(path)
    assert spill.drain() == rows[:200]
    path.rename(backup)
    assert spill.ack() is False
    assert not path.exists()
    assert spill._taken == 200
    with pytest.raises(FileNotFoundError):
        spill.drain()
    assert spill.health()["failed_total"] == 2
    assert spill.health()["rows"] == 201
    backup.rename(path)
    assert spill.ack() is True
    assert DiscoverySpill(str(path)).drain() == rows[200:]
