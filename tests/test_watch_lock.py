import os

import pytest

from memehound.app import acquire_watch_lock


def test_second_instance_refused(tmp_path):
    fd = acquire_watch_lock(str(tmp_path))
    try:
        with pytest.raises(SystemExit, match="refusing to double-trade"):
            acquire_watch_lock(str(tmp_path))
    finally:
        os.close(fd)


def test_lock_reacquirable_after_release(tmp_path):
    fd = acquire_watch_lock(str(tmp_path))
    os.close(fd)
    fd2 = acquire_watch_lock(str(tmp_path))
    os.close(fd2)


def test_lock_file_records_pid(tmp_path):
    fd = acquire_watch_lock(str(tmp_path))
    try:
        with open(tmp_path / "watch.lock", encoding="utf-8") as f:
            assert int(f.read().strip()) == os.getpid()
    finally:
        os.close(fd)
