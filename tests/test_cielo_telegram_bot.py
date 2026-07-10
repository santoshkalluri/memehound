from memehound.cielo_telegram_bot import (
    build_command_plan,
    build_parser,
    format_add_command,
    format_delete_command,
    parse_cielo_wallet_alert,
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


def test_parse_cielo_wallet_alert_buy_maps_label_to_wallet():
    text = (
        "#mh Swapped 1.98 #SOL ($160.99) for 13.17M #BELLA "
        "On #PumpFun @ MC: $12.2k | Age: 2h #solana | Trade | ViewTx | Wallet | Chart"
    )

    row = parse_cielo_wallet_alert(text, label_to_wallet={"mh": SOL_WALLET})

    assert row == {
        "source": "cielo",
        "kind": "wallet_trade",
        "alert_types": ["cielo_wallet_trade"],
        "wallet": SOL_WALLET,
        "side": "BUY",
        "symbol": "BELLA",
        "token_amount": 13_170_000.0,
        "sol_amount": 1.98,
        "usd_value": 160.99,
        "market_cap_usd": 12_200.0,
        "age": "2h",
        "platform": "PumpFun",
        "raw_text": text,
    }


def test_parse_cielo_wallet_alert_sell_maps_label_to_wallet():
    text = (
        "#mh Swapped 13.17M #BELLA ($176.43) for 2.16 #SOL "
        "On #PumpFun @ MC: $13.4k | Age: 2h #solana | Trade | ViewTx | Wallet | Chart"
    )

    row = parse_cielo_wallet_alert(text, label_to_wallet={"mh": SOL_WALLET})

    assert row["source"] == "cielo"
    assert row["kind"] == "wallet_trade"
    assert row["wallet"] == SOL_WALLET
    assert row["side"] == "SELL"
    assert row["symbol"] == "BELLA"
    assert row["token_amount"] == 13_170_000.0
    assert row["sol_amount"] == 2.16
    assert row["usd_value"] == 176.43
    assert row["market_cap_usd"] == 13_400.0
