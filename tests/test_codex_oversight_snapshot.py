import json
import subprocess
import sys
from pathlib import Path


def test_codex_oversight_snapshot_redacts_and_summarizes(tmp_path):
    root = tmp_path
    data = root / "data"
    data.mkdir()
    (root / "config.yaml").write_text(
        "rpc_url: https://example.invalid/SECRET_RPC\n"
        "birdeye_key: SECRET_BIRDEYE\n"
        "copy:\n"
        "  max_open_positions: 3\n"
        "  paper_daily_sol_budget: 25\n"
        "exits:\n"
        "  stop_loss_pct: -35\n",
        encoding="utf-8",
    )
    (data / "radar.json").write_text(
        json.dumps({"rows": [{"mint": "M1", "symbol": "DOG",
                              "score": 88, "liquidity_usd": 12345,
                              "sources": ["gmgn-smartmoney"]}]}),
        encoding="utf-8",
    )
    (data / "trader_state.json").write_text(
        json.dumps({"day": "2026-07-04", "day_spent_sol": 1.2,
                    "day_realized_usd": -7.5, "positions": {"M1": {}},
                    "closed": [1, 2], "consec_losses": 2}),
        encoding="utf-8",
    )
    (data / "ledger.jsonl").write_text(
        json.dumps({"t": 1, "kind": "open", "symbol": "DOG"}) + "\n",
        encoding="utf-8",
    )
    (data / "decisions.jsonl").write_text(
        json.dumps({"t": 2, "stage": "copy", "decision": "skip",
                    "reason": "entry-slip"}) + "\n",
        encoding="utf-8",
    )
    (data / "watch.log").write_text("09:00 scan\n09:01 SECRET_RPC\n",
                                    encoding="utf-8")
    (data / "trade-watchdog.log").write_text("watchdog line\n",
                                             encoding="utf-8")

    script = Path(__file__).resolve().parent.parent / "scripts" / (
        "codex-oversight-snapshot.py"
    )
    proc = subprocess.run(
        [sys.executable, str(script), "--root", str(root)],
        check=True,
        capture_output=True,
        text=True,
    )
    blob = json.loads(proc.stdout)
    raw = json.dumps(blob)

    assert blob["trader_state"]["open_positions"] == 1
    assert blob["radar"]["top"][0]["symbol"] == "DOG"
    assert blob["decisions"]["skip_reason_counts"]["copy:entry-slip"] == 1
    assert blob["config"]["copy"]["max_open_positions"] == 3
    assert "SECRET_RPC" not in raw
    assert "SECRET_BIRDEYE" not in raw
