"""Cold attack 2026-09-21 (record F, A4(c)): a second WalletCursorStore on
the daemon's wallet-cursors.json (a passive `run.py scout` demoting a
wallet) rewrote the whole file from its own stale snapshot: the daemon's
newer cursors and seen windows were rolled back on disk. The App no
longer gives a passive process a store at all; this is the belt in the
store itself: a flush that finds the file changed underneath it merges
from disk — the rows THIS instance touched win, every other row is
taken from disk — instead of overwriting."""
import json
import os

from memehound.wallet_cursor_store import WalletCursorStore


def _rows(path):
    return json.load(open(path))["wallets"]


def test_second_writer_never_rolls_back_rows_it_did_not_touch(tmp_path):
    path = os.path.join(str(tmp_path), "wallet-cursors.json")
    daemon = WalletCursorStore(path)
    for w in ("W1", "W2", "W3"):
        daemon.note(w, f"{w}_old", block_time=1.0)
    daemon.flush(force=True)
    passive = WalletCursorStore(path)           # run.py scout starts here
    daemon.note("W1", "W1_NEW", block_time=2.0)  # the daemon keeps polling
    daemon.note_seen("W1", "W1_ws_sig")
    daemon.flush(force=True)
    passive.forget("W3")                         # untrack -> forget -> flush
    on_disk = _rows(path)
    assert on_disk["W1"]["sig"] == "W1_NEW", "daemon cursor rolled back on disk"
    assert on_disk["W1"]["recent"] == ["W1_ws_sig"], "seen window rolled back"
    assert "W3" not in on_disk
    assert passive.merges == 1
    # and the daemon's next flush is unaffected: its own rows still win
    daemon.note("W2", "W2_NEW", block_time=3.0)
    daemon.flush(force=True)
    on_disk = _rows(path)
    assert on_disk["W2"]["sig"] == "W2_NEW" and on_disk["W1"]["sig"] == "W1_NEW"


def test_sole_writer_never_merges(tmp_path):
    path = os.path.join(str(tmp_path), "wallet-cursors.json")
    store = WalletCursorStore(path)
    store.note("W1", "S1", block_time=1.0)
    store.flush(force=True)
    store.note("W1", "S2", block_time=2.0)
    store.forget("W1")
    store.flush(force=True)
    assert store.merges == 0
    assert _rows(path) == {}


def test_deleted_file_is_rewritten_in_full_not_merged_against_nothing(tmp_path):
    path = os.path.join(str(tmp_path), "wallet-cursors.json")
    store = WalletCursorStore(path)
    for w in ("W1", "W2"):
        store.note(w, f"{w}_sig", block_time=1.0)
    store.flush(force=True)
    os.remove(path)                     # operator reset while running
    store.note("W3", "W3_sig", block_time=2.0)
    store.flush(force=True)
    assert store.merges == 0
    assert set(_rows(path)) == {"W1", "W2", "W3"}
