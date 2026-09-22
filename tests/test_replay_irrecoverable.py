"""The one-shot repair for the transaction-version-1 blindness
(2026-09-21): signatures released as irrecoverable are read from the
events db (read-only) and put back into the durable owed rows of
wallet-cursors.json, which the next daemon start re-queues. Runs against
a temp data dir only; the real data/ is never touched."""
import asyncio
import json
import os
from types import SimpleNamespace

import memehound.tracker as T
from memehound import replay_irrecoverable as RI
from memehound.logdb import LogDB
from memehound.wallet_cursor_store import WalletCursorStore

W1, W2 = "WALLET_ONE", "WALLET_TWO"
NOW = 1_790_000_000.0


def _release_row(t, wallet, sig, misses=12):
    return {"t": t, "stage": "ingest", "action": "irrecoverable-sig",
            "wallet": wallet, "decision": "irrecoverable",
            "reason": "transaction-fetch-miss-cap",
            "evidence": {"sig": sig, "misses": misses, "age_s": 17000.0,
                         "max_misses": 12, "max_age_s": 21600.0}}


def _data_dir(tmp_path):
    d = str(tmp_path / "data")
    os.makedirs(d)
    db = LogDB(os.path.join(d, "memehound.db"))
    db.write_events([
        _release_row(NOW - 3600, W1, "S_W1_A"),
        _release_row(NOW - 1800, W1, "S_W1_B"),
        _release_row(NOW - 600, W2, "S_W2_A"),
        _release_row(NOW - 3 * 86400, W1, "S_OLD"),          # outside 24h
        {"t": NOW - 100, "stage": "ingest", "action": "irrecoverable-sig",
         "wallet": W1, "decision": "irrecoverable",
         "reason": "poll-gap-irrecoverable",                # another kind
         "evidence": {"boundary": "X"}},
        {"t": NOW - 50, "stage": "ingest", "action": "miss", "wallet": W2,
         "decision": "retry-later", "reason": "transaction-fetch-miss",
         "evidence": {"sig": "S_STILL_RETRYING"}},
    ])
    db.close()
    # the daemon's own file: W1 has a cursor and a seen window, W2 no row
    daemon = WalletCursorStore(os.path.join(d, RI.CURSOR_FILE))
    daemon.note(W1, "S_W1_CURSOR", block_time=NOW - 7200)
    daemon.note_seen(W1, "S_W1_SEEN")
    daemon.flush(force=True)
    return d


def _cfg(d):
    return SimpleNamespace(
        data_dir=d, audit=SimpleNamespace(db_file="memehound.db"),
        recovery=SimpleNamespace(wallet_seen_persist_n=64),
        tracker=SimpleNamespace(
            max_tx_per_poll=6, min_sol_amount=0.1, sensor_tx_per_day=0,
            sensor_wallet_tx_per_day=0, sensor_ladder=[], max_event_age_s=0))


def _snapshot(d):
    p = os.path.join(d, RI.CURSOR_FILE)
    return open(p, "rb").read(), os.stat(p).st_mtime_ns


def test_parse_since():
    assert RI.parse_since("24h") == 86400.0
    assert RI.parse_since("90m") == 5400.0
    assert RI.parse_since("2d") == 172800.0
    assert RI.parse_since("3600") == 3600.0
    for bad in ("", "0h", "-1h", "soon", "1w"):
        try:
            RI.parse_since(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_released_sigs_reads_only_the_cap_releases_in_window(tmp_path):
    d = _data_dir(tmp_path)
    rows = RI.released_sigs(os.path.join(d, "memehound.db"), 86400.0, NOW)
    assert [(r["wallet"], r["sig"]) for r in rows] == [
        (W1, "S_W1_A"), (W1, "S_W1_B"), (W2, "S_W2_A")]
    assert rows[0]["misses"] == 12
    assert RI.released_sigs(os.path.join(d, "absent.db"), 86400.0, NOW) == []


def test_dry_run_lists_and_writes_nothing(tmp_path):
    d = _data_dir(tmp_path)
    before = _snapshot(d)
    said = []
    rc = RI.main(_cfg(d), since="24h", dry_run=True,
                 daemon_check=lambda _d: "pid 1", out=said.append, now=NOW)
    assert rc == 0
    text = "\n".join(said)
    assert "3 signature(s) of 2 wallet(s)" in text
    assert "S_W1_A" in text and "S_W2_A" in text and "S_OLD" not in text
    assert "dry run: nothing written" in text
    assert _snapshot(d) == before


def test_refuses_while_the_daemon_runs(tmp_path):
    d = _data_dir(tmp_path)
    before = _snapshot(d)
    said = []
    rc = RI.main(_cfg(d), since="24h", dry_run=False,
                 daemon_check=lambda _d: "pid 3669211", out=said.append,
                 now=NOW)
    assert rc == 2
    assert "refused" in "\n".join(said) and "pid 3669211" in "\n".join(said)
    assert _snapshot(d) == before


def test_refuses_an_unreadable_cursor_file_without_quarantining_it(tmp_path):
    d = _data_dir(tmp_path)
    p = os.path.join(d, RI.CURSOR_FILE)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    said = []
    rc = RI.main(_cfg(d), since="24h", dry_run=False,
                 daemon_check=lambda _d: None, out=said.append, now=NOW)
    assert rc == 2 and "unreadable" in "\n".join(said)
    assert open(p, encoding="utf-8").read() == "{not json"   # still there
    assert not [f for f in os.listdir(d) if "quarantine" in f.lower()
                or f.startswith(RI.CURSOR_FILE + ".")]


def test_requeue_writes_owed_rows_the_tracker_restores(tmp_path):
    d = _data_dir(tmp_path)
    said = []
    rc = RI.main(_cfg(d), since="24h", dry_run=False,
                 daemon_check=lambda _d: None, out=said.append, now=NOW)
    assert rc == 0, said
    assert "re-queued 3 signature(s) for 2 wallet(s)" in "\n".join(said)
    on_disk = json.load(open(os.path.join(d, RI.CURSOR_FILE)))["wallets"]
    assert on_disk[W1]["sig"] == "S_W1_CURSOR"           # cursor untouched
    assert on_disk[W1]["recent"] == ["S_W1_SEEN"]         # window untouched
    assert on_disk[W1]["owed"] == ["S_W1_A", "S_W1_B"]
    assert on_disk[W2]["sig"] is None and on_disk[W2]["owed"] == ["S_W2_A"]
    # a second run re-queues nothing twice — and says so as "skipped",
    # not as success (outside review 2026-09-22, 1C)
    said.clear()
    rc = RI.main(_cfg(d), since="24h", dry_run=False,
                 daemon_check=lambda _d: None, out=said.append, now=NOW)
    assert rc == 2 and "nothing re-queued" in "\n".join(said)
    assert "3 already owed" in "\n".join(said)
    on_disk = json.load(open(os.path.join(d, RI.CURSOR_FILE)))["wallets"]
    assert on_disk[W1]["owed"] == ["S_W1_A", "S_W1_B"]

    # the next daemon start: the real Tracker restores the rows and owes
    # the fetches again (retry lane), without counting a miss
    class _Rpc:
        def unavailable(self, m):
            return False

    class Aud:
        rows = []

        def write(self, stage, action, **f):
            self.rows.append({"stage": stage, "action": action, **f})
    aud = Aud()
    tr = T.Tracker(_cfg(d), _Rpc(), audit=aud)
    tr.cursor_store = WalletCursorStore(os.path.join(d, RI.CURSOR_FILE))
    tr.cursor_max_age_s = 6 * 3600.0
    tr.track(W1, priority=0)
    tr.track(W2, priority=0)
    assert tr.cursor[W1] == "S_W1_CURSOR"
    assert {(w, s) for w, s in tr._fetch_retry} == {
        (W1, "S_W1_A"), (W1, "S_W1_B"), (W2, "S_W2_A")}
    assert not tr._fetch_miss
    assert tr._retries_owed(W1) and tr._retries_owed(W2)
    assert not asyncio.iscoroutine(tr._fetch_retry)   # sanity: plain state


# ---------------------------------------------------------------------------
# outside review 2026-09-22 (1C): the command said success for an obligation
# the very next daemon start discards. A wallet row older than the cursor
# max age (recovery.wallet_max_gap_age_s) is expired: the tracker's restore
# skips it as gap-older-than-max-age. Re-running the command on such a row
# answered "0 re-queued, N already owed" with rc 0, and writing a NEW owed
# signature into an expired row would have re-stamped it (un-expiring a
# stale cursor span the policy calls irrecoverable). Now: expired rows are
# refused (rc 2, named, nothing written to them); already-owed fresh rows
# are reported as skipped, and a run that re-queues nothing is not success.

def _age_row(d, wallet, age_s):
    p = os.path.join(d, RI.CURSOR_FILE)
    doc = json.load(open(p))
    doc["wallets"][wallet]["updated_at"] = NOW - age_s
    json.dump(doc, open(p, "w"))


def _cfg_max_age(d, max_age_s):
    cfg = _cfg(d)
    cfg.recovery.wallet_max_gap_age_s = max_age_s
    return cfg


def _restore_verdicts(d, max_age_s):
    class _Rpc:
        def unavailable(self, m):
            return False

    class Aud:
        rows = []

        def write(self, stage, action, **f):
            self.rows.append({"stage": stage, "action": action, **f})
    aud = Aud()
    tr = T.Tracker(_cfg(d), _Rpc(), audit=aud)
    tr.cursor_store = WalletCursorStore(os.path.join(d, RI.CURSOR_FILE))
    tr.cursor_max_age_s = max_age_s
    tr.track(W1, priority=0)
    tr.track(W2, priority=0)
    return {r["wallet"]: r["reason"] for r in aud.rows
            if r["action"] == "cursor-restore"}, tr


def test_repeat_run_on_an_expired_row_is_refused_not_success(tmp_path):
    d = _data_dir(tmp_path)
    cfg = _cfg_max_age(d, 6 * 3600.0)
    assert RI.main(cfg, since="24h", dry_run=False,
                   daemon_check=lambda _d: None, out=lambda _s: None,
                   now=NOW) == 0
    _age_row(d, W1, 8 * 3600.0)               # 8h pass; W2 stays fresh
    before = _snapshot(d)
    said = []
    rc = RI.main(cfg, since="24h", dry_run=False,
                 daemon_check=lambda _d: None, out=said.append, now=NOW)
    text = "\n".join(said)
    assert rc == 2, text
    assert "refused" in text and "gap-older-than-max-age" in text
    assert "S_W1_A" in text and "S_W1_B" in text     # the expired ones named
    assert "skipped" in text and "S_W2_A" in text    # already owed = skipped
    assert "nothing re-queued" in text
    assert _snapshot(d) == before                     # nothing written
    # what the command now says matches what the start does
    verdicts, tr = _restore_verdicts(d, 6 * 3600.0)
    assert verdicts[W1] == "gap-older-than-max-age"
    assert {(w, s) for w, s in tr._fetch_retry} == {(W2, "S_W2_A")}


def test_new_signature_is_never_written_into_an_expired_row(tmp_path):
    """Writing would re-stamp the row and un-expire a stale cursor span."""
    d = _data_dir(tmp_path)
    _age_row(d, W1, 8 * 3600.0)               # the daemon's W1 row is stale
    row_before = json.load(open(os.path.join(d, RI.CURSOR_FILE)))["wallets"][W1]
    said = []
    rc = RI.main(_cfg_max_age(d, 6 * 3600.0), since="24h", dry_run=False,
                 daemon_check=lambda _d: None, out=said.append, now=NOW)
    text = "\n".join(said)
    assert rc == 2, text
    on_disk = json.load(open(os.path.join(d, RI.CURSOR_FILE)))["wallets"]
    assert on_disk[W1] == row_before                  # untouched, still expired
    assert on_disk[W2]["owed"] == ["S_W2_A"]          # the fresh one landed
    assert "re-queued 1 signature(s)" in text
    assert "refused" in text and "S_W1_A" in text


def test_all_already_owed_is_reported_as_skipped_not_success(tmp_path):
    d = _data_dir(tmp_path)
    cfg = _cfg_max_age(d, 6 * 3600.0)
    assert RI.main(cfg, since="24h", dry_run=False,
                   daemon_check=lambda _d: None, out=lambda _s: None,
                   now=NOW) == 0
    said = []
    rc = RI.main(cfg, since="24h", dry_run=False,
                 daemon_check=lambda _d: None, out=said.append, now=NOW)
    text = "\n".join(said)
    assert rc == 2, text
    assert "skipped" in text and "3 already owed" in text
    assert "nothing re-queued" in text
