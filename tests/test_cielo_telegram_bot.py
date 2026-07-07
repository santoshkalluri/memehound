from memehound.cielo_telegram_bot import (
    build_command_plan,
    build_parser,
    format_add_command,
    format_delete_command,
    parse_capacity,
    redact_addresses,
)


SOL_WALLET = "14AaFfRKHTWrbC2FDyWwBzBEp3xG3B5Q7EnCEso7h2P"
EVM_WALLET = "0x71d60DBd86F18A91D8fAF109C90D78c82f5C864B"


def test_parse_capacity_extracts_solana_and_evm_wallet_limits():
    text = """
    Current plan: Free
    Solana: 0/50 wallets
    EVM: 12/250 wallets
    """

    assert parse_capacity(text) == {
        "solana_used": 0,
        "solana_limit": 50,
        "evm_used": 12,
        "evm_limit": 250,
    }


def test_format_add_command_accepts_optional_label():
    assert (
        format_add_command(SOL_WALLET, "alpha one")
        == f"/add {SOL_WALLET} alpha one"
    )


def test_format_add_command_rejects_ambiguous_bulk_label():
    try:
        format_add_command(SOL_WALLET, "alpha, beta")
    except ValueError as exc:
        assert "comma" in str(exc)
    else:
        raise AssertionError("label with comma should be rejected")


def test_format_delete_command_supports_evm_and_solana_addresses():
    assert format_delete_command(SOL_WALLET) == f"/delete {SOL_WALLET}"
    assert format_delete_command(EVM_WALLET) == f"/delete {EVM_WALLET}"


def test_write_command_plan_requires_confirmation():
    plan = build_command_plan("add", wallet=SOL_WALLET, label="alpha", yes=False)

    assert plan.write is True
    assert plan.safe_to_send is False
    assert plan.command == f"/add {SOL_WALLET} alpha"


def test_read_command_plan_is_safe_without_confirmation():
    plan = build_command_plan("list", yes=False)

    assert plan.write is False
    assert plan.safe_to_send is True
    assert plan.command == "/list"


def test_redact_addresses_masks_solana_and_evm_addresses():
    text = f"Solana {SOL_WALLET} EVM {EVM_WALLET}"

    redacted = redact_addresses(text)

    assert SOL_WALLET not in redacted
    assert EVM_WALLET not in redacted
    assert "14AaFf...7h2P" in redacted
    assert "0x71d6...864B" in redacted


def test_parser_accepts_runtime_flags_after_subcommand():
    args = build_parser().parse_args(["list", "--wait-seconds", "2", "--limit", "6"])

    assert args.action == "list"
    assert args.wait_seconds == 2
    assert args.limit == 6
