"""Pure-logic tests for the Cielo roster sync planner.

Nothing here touches Telegram. The live-path evidence is in CHANGELOG
2026-08-02; these lock the invariants that keep the planner from doing the one
destructive thing available to it — deleting a wallet the roster wants.
"""
import json
from pathlib import Path

import pytest

from memehound.cielo_sync import (
    ACK_RE,
    LiveList,
    SyncAlreadyRunning,
    build_sync_plan,
    exclusive_run,
    parse_list_reply,
    read_protected,
    read_roster,
    read_streamed,
    scrub_secrets,
    session_copy,
    write_audit_record,
)
from memehound.cielo_telegram_bot import build_parser


W = [
    "Gdaqp3ND6r3HVAWXpawkQU18EuQqwNxpaeeio8ASVAYd",
    "5Ex9E45CUWVETNu8q7LNSbhXFg3Pby6zSJeaM8BjBvZT",
    "A8VugmxtVMorvNHyt64Yw9zdeJ5EtqLEsZju2haNnB5C",
    "2GicMyfTW2rWZ94oVHPtcShMVeiCv5syMus9F6Ny8ERs",
    "AB9mRgc2oKqChHMYfm9MFhz8bVj3j9tFif2zQtP6Rsur",
]
EXTRA = [
    "AKygAHEW6TdKqKqNEBEY5Sm4o7EQMXuLJAcrbcHW9nVn",
    "CMCNp6oL2e2QWY65YpZt4DzGJuH7MufSiKvekGDGN8bp",
]

# Verbatim shape of a real Cielo /list reply, including the truncation footer.
LIST_REPLY = f"""✅mh06 - {EXTRA[0]}
/edit_312532531

✅mh07 - {EXTRA[1]}
/edit_312532532

✅mhsync01 - {W[0]}
/edit_315091009

---

See the full list on https://app.cielo.finance/my-wallets
"""


def _live(wallets, **kw):
    kw.setdefault("solana_used", len(wallets))
    kw.setdefault("solana_limit", 50)
    return LiveList(wallets={w: "lbl" for w in wallets}, **kw)


def test_parse_list_reply_extracts_addresses_and_truncation_flag():
    live = parse_list_reply(LIST_REPLY)

    assert set(live.wallets) == {EXTRA[0], EXTRA[1], W[0]}
    assert live.wallets[W[0]] == "mhsync01"
    assert live.truncated is True


def test_parse_list_reply_reports_hidden_wallets_from_capacity():
    live = LiveList(wallets={w: "x" for w in W}, solana_used=50,
                    solana_limit=50)

    # 50 tracked, 5 rendered -> 45 that /list never showed us.
    assert live.hidden_count == 45


def test_plan_removes_only_wallets_the_roster_does_not_want():
    live = _live(W[:2] + EXTRA)

    plan = build_sync_plan(W, live)

    assert set(plan.removes) == set(EXTRA)
    assert not set(plan.removes) & set(W)
    assert plan.refused is None


def test_plan_never_removes_a_rostered_wallet_even_when_capacity_is_full():
    live = _live(W, solana_used=50, solana_limit=50)

    plan = build_sync_plan(W, live)

    assert plan.removes == []
    assert plan.adds == []


def test_plan_issues_removes_before_adds_because_seats_are_capped():
    live = _live(EXTRA, solana_used=50, solana_limit=50)

    plan = build_sync_plan(W, live, max_commands=10, max_removals=5)
    commands = plan.commands()

    assert commands[0].startswith("/delete ")
    delete_count = sum(1 for c in commands if c.startswith("/delete "))
    assert all(c.startswith("/add ") for c in commands[delete_count:])


def test_plan_caps_adds_to_available_seats():
    # Full tracker, two removable extras -> at most two seats open up.
    live = _live(EXTRA, solana_used=50, solana_limit=50)

    plan = build_sync_plan(W, live)

    assert len(plan.adds) == 2
    assert any("seat" in note for note in plan.notes)


def test_plan_respects_max_removals_cap():
    live = _live(EXTRA)

    plan = build_sync_plan(W, live, max_removals=1)

    assert len(plan.removes) == 1
    assert plan.refused is None
    assert any("max-removals" in note for note in plan.notes)


def test_plan_respects_max_commands_budget():
    live = _live(EXTRA, solana_used=2, solana_limit=50)

    plan = build_sync_plan(W, live, max_commands=3)

    assert plan.command_count == 3
    assert any("max-commands" in note for note in plan.notes)


def test_rostered_wallets_are_never_removed_under_any_cap_combination():
    """The one destructive outcome available to this tool is deleting a wallet
    the roster wants watched. Sweep the knobs and assert it cannot happen."""
    live = _live(W + EXTRA, solana_used=50, solana_limit=50)

    for max_commands in (1, 2, 5, 10, 50):
        for max_removals in (0, 1, 2, 5, 50):
            plan = build_sync_plan(
                W, live,
                max_commands=max_commands,
                max_removals=max_removals,
            )
            assert not set(plan.removes) & set(W), (
                max_commands, max_removals, plan.removes)
            assert plan.refused is None
            assert all(c.startswith(("/add ", "/delete "))
                       for c in plan.commands())


def test_plan_refuses_when_list_is_silent_but_tracker_reports_wallets():
    """MEASURED 2026-08-02: Cielo answered /start but not /list. Reading the
    silence as an empty tracker would have planned 50 blind adds."""
    live = LiveList(wallets={}, solana_used=50, solana_limit=50)

    plan = build_sync_plan(W, live)

    assert plan.refused is not None
    assert "0 wallets" in plan.refused
    assert plan.adds == [] and plan.removes == []


def test_plan_allows_a_genuinely_empty_tracker():
    live = LiveList(wallets={}, solana_used=0, solana_limit=50)

    plan = build_sync_plan(W, live, max_commands=50)

    assert plan.refused is None
    assert plan.adds == W


def test_plan_notes_truncation_so_adds_are_treated_as_best_effort():
    live = _live(EXTRA, truncated=True, solana_used=50, solana_limit=50)

    plan = build_sync_plan(W, live)

    assert any("truncated" in note for note in plan.notes)


def test_read_roster_skips_blanks_and_comments(tmp_path):
    path = tmp_path / "cielo-wallets.txt"
    path.write_text(f"# header\n{W[0]}\n\n{W[1]}\n{W[0]}\n", encoding="utf-8")

    assert read_roster(path) == [W[0], W[1]]


def test_read_roster_rejects_a_non_address_line(tmp_path):
    path = tmp_path / "cielo-wallets.txt"
    path.write_text("not-a-wallet\n", encoding="utf-8")

    with pytest.raises(ValueError):
        read_roster(path)


@pytest.mark.parametrize("argv,expected", [
    (["--session", "/a/x.session", "status"], "/a/x.session"),
    (["status", "--session", "/b/x.session"], "/b/x.session"),
    (["--session", "/a/x.session", "list"], "/a/x.session"),
    (["--session", "/a/x.session", "status", "--session", "/b/x.session"],
     "/b/x.session"),
])
def test_session_flag_survives_the_subcommand(argv, expected):
    """Regression: argparse copies a subparser's defaults over the parent
    namespace, so --session before the subcommand used to be silently
    discarded and every run opened the contended default session."""
    assert build_parser().parse_args(argv).session == expected


def test_runtime_flags_before_subcommand_are_all_honoured():
    args = build_parser().parse_args(
        ["--bot", "FooBot", "--limit", "3", "--wait-seconds", "9.5",
         "--env", "/e.env", "list"]
    )

    assert (args.bot, args.limit, args.wait_seconds, args.env) == (
        "FooBot", 3, 9.5, "/e.env")


def test_runtime_flag_defaults_still_apply_when_absent():
    args = build_parser().parse_args(["list"])

    assert args.bot == "EVMTrackerBot"
    assert args.limit == 8
    assert args.session == "data/telegram-bonkbot.session"


# ---------------------------------------------------------------------------
# Audit trail + session handling. These are the two things that make a
# SCHEDULED run recoverable: Cielo has no history API, so the record written
# here is the only evidence a removal ever happened, and the live session file
# must never be the one Telethon writes to.
# ---------------------------------------------------------------------------

def test_audit_record_is_written_and_never_clobbers_a_previous_run(tmp_path):
    first = write_audit_record({"run_id": "20260802T120000Z", "n": 1}, tmp_path)
    second = write_audit_record({"run_id": "20260802T120000Z", "n": 2}, tmp_path)

    assert first != second, "a second run must not overwrite the first record"
    assert json.loads(first.read_text())["n"] == 1
    assert json.loads(second.read_text())["n"] == 2
    assert len(list(tmp_path.glob("run-*.json"))) == 2


def test_audit_record_keeps_wallet_addresses(tmp_path):
    """Addresses are public AND load-bearing: without them the record cannot
    be used to reverse a wrong removal."""
    path = write_audit_record(
        {"run_id": "r1", "sent": [f"/delete {W[0]}"]}, tmp_path)

    assert W[0] in path.read_text()


@pytest.mark.parametrize("secret", [
    "api-key=abcdef0123456789",
    "API_HASH: 0123456789abcdef0123456789abcdef",
    "session = /home/u/data/telegram-cielo.session",
    "+1 415 555 0123",
    "0123456789abcdef0123456789abcdef",
])
def test_scrub_secrets_removes_credential_shaped_text(secret):
    assert "REDACTED" in scrub_secrets(f"hello {secret} world")


def test_scrub_secrets_leaves_a_normal_list_reply_alone():
    assert scrub_secrets(LIST_REPLY) == LIST_REPLY


def test_session_copy_never_opens_the_original_and_cleans_up(tmp_path):
    original = tmp_path / "telegram-cielo.session"
    original.write_bytes(b"SQLite format 3\x00original")
    workdir_root = tmp_path / "work"

    with session_copy(original, workdir_root) as copied:
        copied_path = Path(copied)
        assert copied_path != original
        assert copied_path.read_bytes() == original.read_bytes()
        assert workdir_root in copied_path.parents
        copied_path.write_bytes(b"SQLite format 3\x00mutated")

    assert original.read_bytes() == b"SQLite format 3\x00original", \
        "the live session must be byte-identical after a run"
    assert not list(workdir_root.glob("sess-*")), "temp dir must be removed"


def test_session_copy_removes_its_workdir_even_when_the_run_raises(tmp_path):
    original = tmp_path / "s.session"
    original.write_bytes(b"x")
    workdir_root = tmp_path / "work"

    with pytest.raises(RuntimeError):
        with session_copy(original, workdir_root):
            raise RuntimeError("boom")

    assert not list(workdir_root.glob("sess-*"))


def test_session_copy_refuses_a_missing_session(tmp_path):
    with pytest.raises(SystemExit):
        with session_copy(tmp_path / "nope.session", tmp_path / "work"):
            pass


# ---------------------------------------------------------------------------
# The live copy roster (data/tracked.json) is a SECOND protected list. It is
# maintained separately from the transport allocator, so a wallet can be
# actively copied while absent from cielo-wallets.txt. MEASURED 2026-08-02:
# 4 of the 37 removable extras on Cielo were on it, and one such wallet
# (AKygAHEW…9nVn) had already been deleted earlier that day on a check that
# only consulted the three transport lists.
# ---------------------------------------------------------------------------

def test_a_copy_roster_wallet_is_never_a_removal_candidate():
    live = _live(W[:1] + EXTRA)
    plan = build_sync_plan(W[:1], live, protected={EXTRA[0]})

    assert EXTRA[0] not in plan.removes
    assert EXTRA[1] in plan.removes
    assert any("copy roster" in n for n in plan.notes)


# ---------------------------------------------------------------------------
# ...but the hazard is losing SIGHT of a copied wallet, not losing its Cielo
# seat. MEASURED 2026-08-02 evening: once cielo-wallets.txt was repointed to 50
# wallets with ZERO overlap with v1's own Helius feed, blanket protection
# pinned 13 of the 50 seats to wallets already streamed at priority 0 — the
# sync could reach 32/50 and no further. A copy-roster wallet v1 streams itself
# stays watched after its seat is freed, so it is an ordinary removal
# candidate; one nothing else streams is still untouchable.
# ---------------------------------------------------------------------------

def test_a_copy_roster_wallet_v1_streams_itself_is_removable():
    live = _live(W[:1] + EXTRA)
    plan = build_sync_plan(W[:1], live, protected=set(EXTRA),
                           streamed={EXTRA[0]})

    assert EXTRA[0] in plan.removes           # streamed elsewhere -> freeable
    assert EXTRA[1] not in plan.removes       # Cielo is its only eye
    assert plan.released == [EXTRA[0]]
    assert plan.pinned == [EXTRA[1]]
    assert any("streamed NOWHERE else" in n for n in plan.notes)
    assert any("own Helius feed" in n for n in plan.notes)


def test_an_unknown_streamed_set_pins_the_entire_copy_roster():
    """The old blanket behaviour is the fallback, never an empty protection."""
    live = _live(W[:1] + EXTRA)
    plan = build_sync_plan(W[:1], live, protected=set(EXTRA), streamed=set())

    assert not set(plan.removes) & set(EXTRA)
    assert sorted(plan.pinned) == sorted(EXTRA)
    assert plan.released == []
    assert any("EMPTY or unknown" in n for n in plan.notes)


def test_streamed_defaults_to_unknown_when_the_caller_omits_it():
    live = _live(W[:1] + EXTRA)
    plan = build_sync_plan(W[:1], live, protected=set(EXTRA))

    assert not set(plan.removes) & set(EXTRA)


def test_released_wallets_still_obey_the_removal_cap():
    """Freeing seats must never widen the blast radius past --max-removals."""
    live = _live(W + EXTRA)
    for max_removals in range(0, 9):
        plan = build_sync_plan(
            W[:1], live, max_removals=max_removals,
            protected=set(EXTRA), streamed=set(EXTRA) | set(W))
        assert len(plan.removes) <= max_removals, plan.removes
        assert plan.refused is None or not plan.removes


def test_released_records_only_what_this_run_actually_sends():
    """The audit record must not claim a release the run never sent."""
    live = _live(W[:1] + EXTRA)
    plan = build_sync_plan(W[:1], live, max_commands=1, max_removals=1,
                           protected=set(EXTRA), streamed=set(EXTRA))

    assert len(plan.removes) == 1
    assert plan.released == plan.removes


def test_a_streamed_roster_wallet_is_still_never_removed():
    """Invariant 1 outranks everything: the target list is never touched."""
    live = _live(W[:2])
    plan = build_sync_plan(W[:2], live, protected=set(W), streamed=set(W))

    assert plan.removes == []


def test_read_streamed_reuses_the_allocators_own_rule(tmp_path):
    """Same function the transport allocator uses, so the two cannot drift."""
    (tmp_path / "tracked.json").write_text(json.dumps({W[0]: {"since": 1}}))
    (tmp_path / "sensors.json").write_text(json.dumps({W[1]: {}}))
    (tmp_path / "slow-tracked.json").write_text(json.dumps({W[2]: {}}))
    (tmp_path / "graded.json").write_text(json.dumps({
        W[3]: {"net_sol": 9.0, "closed_trades": 5},    # earns the watch tier
        W[4]: {"net_sol": 9.0, "closed_trades": 2},    # too few closed trades
    }))

    streamed = read_streamed(tmp_path)

    assert {W[0], W[1], W[2], W[3]} <= streamed
    assert W[4] not in streamed

    from v2.bridge import compute_streamed
    assert streamed == compute_streamed(str(tmp_path))


def test_read_streamed_raises_rather_than_returning_an_empty_set(tmp_path):
    """A missing graded.json must reach the caller, not look like 'nothing'."""
    with pytest.raises(Exception):
        read_streamed(tmp_path)


def test_protection_holds_across_every_cap_combination():
    live = _live(W + EXTRA)
    for max_commands in range(0, 9):
        for max_removals in range(0, 9):
            plan = build_sync_plan(
                W[:1], live, max_commands=max_commands,
                max_removals=max_removals, protected=set(EXTRA))
            assert not (set(plan.removes) & set(EXTRA)), (
                max_commands, max_removals, plan.removes)


def test_plan_still_removes_unprotected_extras():
    live = _live(W[:1] + EXTRA)
    plan = build_sync_plan(W[:1], live, protected=set())

    assert set(plan.removes) == set(EXTRA)


def test_read_protected_accepts_the_tracked_json_map(tmp_path):
    path = tmp_path / "tracked.json"
    path.write_text(json.dumps({W[0]: {"since": 1}, W[1]: {"since": 2}}))

    assert read_protected(path) == {W[0], W[1]}


def test_read_protected_is_empty_when_the_file_is_absent(tmp_path):
    assert read_protected(tmp_path / "nope.json") == set()


def test_read_protected_raises_rather_than_protecting_nothing(tmp_path):
    """A corrupt roster must fail the run, not silently protect zero wallets."""
    path = tmp_path / "tracked.json"
    path.write_text("{not json")

    with pytest.raises(Exception):
        read_protected(path)


# ---------------------------------------------------------------------------
# Once the sync is on a timer, an operator running it by hand is no longer
# hypothetical. Two instances would plan against the same /list and send
# contradictory add/remove commands to the same 50 seats.
# ---------------------------------------------------------------------------

def test_a_second_sync_refuses_while_the_first_holds_the_lock(tmp_path):
    lock = tmp_path / "sync.lock"

    with exclusive_run(lock):
        with pytest.raises(SyncAlreadyRunning):
            with exclusive_run(lock):
                pass


def test_the_lock_is_released_for_the_next_run(tmp_path):
    lock = tmp_path / "sync.lock"

    with exclusive_run(lock):
        pass
    with exclusive_run(lock):        # must not raise
        pass


def test_the_lock_is_released_even_when_the_run_raises(tmp_path):
    lock = tmp_path / "sync.lock"

    with pytest.raises(RuntimeError):
        with exclusive_run(lock):
            raise RuntimeError("boom")
    with exclusive_run(lock):
        pass


# ---------------------------------------------------------------------------
# What counts as an acknowledgement. Cielo pushes wallet SWAP ALERTS into the
# same chat as its command replies, and on 2026-08-02 one arrived between a
# /delete and its ack and was recorded as the reply. "Any incoming message" is
# therefore not an acknowledgement, and treating it as one would let a
# genuinely unanswered command look answered.
# ---------------------------------------------------------------------------

ALERT = ("#mh6XQX\n⭐️ 🔴 Swapped 18.26M #GINNAN ($138.97) for 1.9 #SOL "
         "On #FLASH @ MC: $7.6k | Age: 809d\n#solana | 📊Trade | ViewTx |")


def test_a_wallet_alert_is_not_an_acknowledgement():
    assert not ACK_RE.search(ALERT)


@pytest.mark.parametrize("reply", [
    f"Wallet {W[0]} deleted 👍",
    "Wallet added👍",
    "Wallet already tracked",
    "You have reached the maximum number of wallets",
])
def test_real_bot_replies_are_recognised_as_acknowledgements(reply):
    assert ACK_RE.search(reply)


def test_silence_is_not_an_acknowledgement():
    assert not ACK_RE.search("")
