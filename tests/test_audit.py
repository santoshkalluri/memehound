"""Structured decision audit trail."""
import asyncio
import gzip
import json
import os
import time

from memehound.audit import AuditTrail
from memehound.models import Token, WalletEvent
from memehound.scanner import Scanner


def rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh]


def test_audit_trail_writes_compact_jsonl(cfg):
    audit = AuditTrail(cfg)
    audit.write("radar", "candidate", mint="M", decision="reject",
                reason="low-liquidity", evidence={"sources": {"b", "a"}})

    out = rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    assert out[-1]["stage"] == "radar"
    assert out[-1]["action"] == "candidate"
    assert out[-1]["decision"] == "reject"
    assert out[-1]["evidence"]["sources"] == ["a", "b"]


def test_audit_trail_mirrors_events_to_sqlite(cfg):
    import sqlite3

    audit = AuditTrail(cfg)
    audit.write("copy", "skip", mint="MINT", wallet="WALLET",
                decision="skip", reason="entry-slip",
                evidence={"slip_pct": 12.5})
    audit.flush(timeout=2)
    audit.close()

    db_path = os.path.join(cfg.data_dir, "memehound.db")
    con = sqlite3.connect(db_path)
    row = con.execute(
        "select stage, action, decision, reason, mint, wallet, payload_json "
        "from events"
    ).fetchone()
    con.close()

    assert row[:6] == ("copy", "skip", "skip", "entry-slip", "MINT",
                       "WALLET")
    assert json.loads(row[6])["evidence"]["slip_pct"] == 12.5



def test_logdb_retention_writes_gzip_then_deletes(tmp_path):
    from memehound.logdb import LogDB

    db = tmp_path / "memehound.db"
    arc = tmp_path / ("archive")
    log = LogDB(
        str(db),
        retention={
            "enabled": True,
            "max_rows": 2,
            "archive_dir": str(arc),
            "batch_rows": 10,
        },
    )
    log.write_events([
        {"t": 1, "stage": "radar", "action": "old", "mint": "OLD"},
        {"t": 2, "stage": "radar", "action": "keep", "mint": "KEEP1"},
        {"t": 3, "stage": "radar", "action": "keep", "mint": "KEEP2"},
    ])

    rows = log.con.execute(
        "select mint from events order by id"
    ).fetchall()
    log.close()
    gz = list(arc.rglob("*.jsonl.gz"))

    assert rows == [("KEEP1",), ("KEEP2",)]
    assert len(gz) == 1
    fh = gzip.open(gz[0], "rt", encoding="utf-8")
    try:
        old_rows = [json.loads(line) for line in fh]
    finally:
        fh.close()
    assert old_rows[0]["mint"] == "OLD"
    assert old_rows[0]["_archive"]["table"] == "events"

def test_audit_database_can_be_disabled(cfg):
    cfg.audit._d["db_enabled"] = False

    AuditTrail(cfg).write("radar", "candidate", mint="M")

    assert os.path.exists(os.path.join(cfg.data_dir, "decisions.jsonl"))
    assert not os.path.exists(os.path.join(cfg.data_dir, "memehound.db"))


def test_audit_sqlite_failure_does_not_block_jsonl(cfg, monkeypatch):
    def fail(_self, _rows):
        raise RuntimeError("sqlite down")

    monkeypatch.setattr("memehound.logdb.LogDB.write_events", fail)

    audit = AuditTrail(cfg)
    audit.write("radar", "candidate", mint="M", decision="watch")
    audit.flush(timeout=2)

    out = rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    assert out[-1]["mint"] == "M"
    assert out[-1]["decision"] == "watch"
    assert audit.bus.stats()["sqlite"]["errors"] == 1
    assert "sqlite down" in audit.bus.stats()["sqlite"]["last_error"]
    audit.close()


def test_token_snapshot_includes_market_cap():
    from memehound.audit import token_snapshot

    tok = Token(mint="M", symbol="DOG", fdv=1_250_000,
                market_cap_usd=1_200_000)

    assert token_snapshot(tok)["fdv"] == 1_250_000
    assert token_snapshot(tok)["market_cap_usd"] == 1_200_000


def test_scanner_audits_discovered_candidates(cfg, monkeypatch):
    async def profiles():
        return ["LOW", "GOOD"]

    async def boosts():
        return {}

    async def pools(_kind):
        return {}

    async def pump():
        return []

    async def pairs(_mints):
        created = int((time.time() - 300) * 1000)
        return {
            "LOW": {
                "symbol": "LOW", "price_usd": 1.0,
                "liquidity_usd": 100.0, "vol_m5": 10.0,
                "vol_h1": 20.0, "pair_created_ms": created,
                "pair_address": "PLOW",
            },
            "GOOD": {
                "symbol": "GOOD", "price_usd": 1.0,
                "liquidity_usd": 50_000.0, "vol_m5": 5_000.0,
                "vol_h1": 10_000.0, "buys_m5": 20, "sells_m5": 5,
                "chg_m5": 5.0, "pair_created_ms": created,
                "pair_address": "PGOOD",
            },
        }

    async def enrich(_self, tok):
        # fail-closed scoring rejects unverified tokens, so the stub must
        # supply the affirmative evidence real enrichment would
        tok.mint_renounced = True
        tok.freeze_renounced = True
        tok.roundtrip_pct = 98.0
        return None

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", boosts)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", pools)
    monkeypatch.setattr("memehound.scanner.S.pump_recent", pump)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    monkeypatch.setattr("memehound.safety.Enricher.enrich", enrich)

    scanner = Scanner(cfg, rpc=object(), audit=AuditTrail(cfg))
    ranked = asyncio.new_event_loop().run_until_complete(scanner.scan())

    assert [t.mint for t in ranked] == ["GOOD"]
    out = rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    by_mint = {r["mint"]: r for r in out if r["stage"] == "radar"}
    assert by_mint["LOW"]["decision"] == "reject"
    assert "low-liquidity" in by_mint["LOW"]["reason"]
    assert by_mint["GOOD"]["decision"] in {"watch", "green"}
    assert by_mint["GOOD"]["rank"] == 1


def test_scanner_audits_retained_candidates_each_scan(cfg, monkeypatch):
    calls = {"n": 0}

    async def profiles():
        calls["n"] += 1
        return ["GOOD"] if calls["n"] == 1 else []

    async def boosts():
        return {}

    async def pools(_kind):
        return {}

    async def pump():
        return []

    async def pairs(_mints):
        created = int((time.time() - 300) * 1000)
        return {"GOOD": {"symbol": "GOOD", "price_usd": 1.0,
                         "liquidity_usd": 50_000.0, "vol_m5": 5_000.0,
                         "vol_h1": 10_000.0, "buys_m5": 20, "sells_m5": 5,
                         "chg_m5": 5.0, "pair_created_ms": created,
                         "pair_address": "PGOOD"}}

    async def enrich(_self, _tok):
        return None

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", boosts)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", pools)
    monkeypatch.setattr("memehound.scanner.S.pump_recent", pump)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    monkeypatch.setattr("memehound.safety.Enricher.enrich", enrich)

    scanner = Scanner(cfg, rpc=object(), audit=AuditTrail(cfg))
    loop = asyncio.new_event_loop()
    loop.run_until_complete(scanner.scan())
    loop.run_until_complete(scanner.scan())

    out = [r for r in rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
           if r.get("stage") == "radar" and r.get("mint") == "GOOD"]
    assert {r["scan"] for r in out} == {1, 2}


def test_scanner_rejects_stale_retained_market_data(cfg, monkeypatch):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    async def enrich(_self, _tok):
        return None

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.pump_recent", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", empty_dict)
    monkeypatch.setattr("memehound.safety.Enricher.enrich", enrich)

    cfg.radar._d["max_stale_s"] = 60
    scanner = Scanner(cfg, rpc=object(), audit=AuditTrail(cfg))
    created = int((time.time() - 300) * 1000)
    stale = Token(mint="STALE", symbol="STALE", price_usd=0.7,
                  liquidity_usd=60_000, fdv=700_000_000, vol_m5=5_000,
                  vol_h1=30_000, buys_m5=20, sells_m5=5,
                  chg_m5=20.0, pair_created_ms=created,
                  pair_address="PAIR")
    stale.seen_at = time.time() - 120
    scanner.tokens[stale.mint] = stale

    ranked = asyncio.new_event_loop().run_until_complete(scanner.scan())

    assert ranked == []
    out = [r for r in rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
           if r.get("stage") == "radar" and r.get("mint") == "STALE"]
    assert out[-1]["decision"] == "reject"
    assert out[-1]["reason"] == "stale-market"
    assert out[-1]["evidence"]["market_age_s"] >= 60


def test_audit_status_reports_missing_and_fresh(cfg):
    from memehound.app import audit_status

    line, problem = audit_status(cfg)
    assert "no decisions" in line and problem == "no audit"

    AuditTrail(cfg).write("radar", "candidate", mint="M")
    line, problem = audit_status(cfg)
    assert line.startswith("audit      ✓ decisions")
    assert problem is None


def test_logdb_status_reports_event_count(cfg):
    from memehound.app import logdb_status

    line, problem = logdb_status(cfg)
    assert "no memehound.db" in line and problem == "no log db"

    audit = AuditTrail(cfg)
    audit.write("radar", "candidate", mint="M")
    audit.flush(timeout=2)
    audit.close()

    line, problem = logdb_status(cfg)
    assert line.startswith("log db     ✓ 1 events")
    assert problem is None


def test_app_alert_is_mirrored_into_audit_log(cfg):
    from collections import deque
    import sqlite3

    from memehound.app import App

    app = App.__new__(App)
    app.cfg = cfg
    app.headless = False
    app.loglines = deque(maxlen=30)
    app.audit = AuditTrail(cfg)

    app.alert("plain alert for audit")
    app.audit.flush(timeout=2)
    app.audit.close()

    alert_rows = rows(os.path.join(cfg.data_dir, "alerts.jsonl"))
    assert alert_rows[-1]["msg"] == "plain alert for audit"

    audit_rows = rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    assert audit_rows[-1]["stage"] == "alert"
    assert audit_rows[-1]["message"] == "plain alert for audit"

    con = sqlite3.connect(os.path.join(cfg.data_dir, "memehound.db"))
    db_row = con.execute(
        "select stage, action, decision, reason from events"
    ).fetchone()
    con.close()
    assert db_row == ("alert", "message", "alert", "plain alert for audit")


def test_audit_trail_uses_background_db_writer(cfg, monkeypatch):
    import time

    calls = []

    def slow_write(_self, rows):
        calls.append(len(rows))
        time.sleep(0.15)

    monkeypatch.setattr("memehound.logdb.LogDB.write_events", slow_write)

    audit = AuditTrail(cfg)
    started = time.monotonic()
    audit.write("radar", "candidate", mint="FAST", decision="watch")
    elapsed = time.monotonic() - started
    audit.flush(timeout=2)
    audit.close()

    assert elapsed < 0.05
    assert calls == [1]
    out = rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    assert out[-1]["mint"] == "FAST"
    assert not os.path.exists(os.path.join(cfg.data_dir, "memehound.db"))


def test_audit_raw_archive_receives_raw_payloads(cfg):
    import gzip

    cfg.event_bus._d["raw_archive_enabled"] = True

    audit = AuditTrail(cfg)
    audit.write("api", "response", provider="unit", raw={"answer": 42})
    audit.flush(timeout=2)
    audit.close()

    files = list((__import__("pathlib").Path(cfg.data_dir) / "raw").glob(
        "**/*.jsonl.gz"))
    assert len(files) == 1
    with gzip.open(files[0], "rt", encoding="utf-8") as f:
        row = json.loads(f.readline())
    assert row["provider"] == "unit"
    assert row["raw"] == {"answer": 42}


def test_trader_copy_skip_includes_token_evidence(cfg):
    from memehound.trader import Trader

    tok = Token(mint="MINT1", symbol="T", price_usd=0.10,
                liquidity_usd=50_000, vol_m5=10_000, score=80.0,
                safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                decimals=6, mint_renounced=True, freeze_renounced=True)

    async def resolve(_mint):
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve, audit=AuditTrail(cfg))
    ev = WalletEvent(wallet="LEAD", side="BUY", mint="MINT1",
                     token_amount=1000.0, sol_amount=1.0, sig="s",
                     ts=time.time())
    asyncio.new_event_loop().run_until_complete(t.on_wallet_event(ev, 80.0))

    out = rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    slip = [r for r in out if r.get("stage") == "copy"
            and r.get("reason") == "entry-slip"]
    assert slip and slip[-1]["evidence"]["token"]["mint"] == "MINT1"
    assert slip[-1]["evidence"]["max_entry_slip_pct"] == 10


def test_launch_create_sig_fallback_is_audited(cfg, monkeypatch):
    from solders.pubkey import Pubkey

    from memehound.launch import LaunchLane

    mint = str(Pubkey(bytes(range(32))))

    class Rpc:
        async def transaction(self, _sig):
            return {
                "blockTime": time.time(),
                "transaction": {"message": {"accountKeys": [
                    {"pubkey": "DEV", "signer": True}]}},
                "meta": {"err": None, "postTokenBalances": [
                    {"mint": mint}],
                    "preBalances": [], "postBalances": []},
            }

    class Trader:
        executor = None
        positions = {}

    async def solp():
        return 80.0

    monkeypatch.setattr("memehound.launch.S.sol_price", solp)
    lane = LaunchLane(cfg, Rpc(), Trader(), lambda *_: None,
                      audit=AuditTrail(cfg))
    asyncio.new_event_loop().run_until_complete(lane._handle_create("sig1"))

    out = rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    create = [r for r in out if r.get("stage") == "launch"
              and r.get("action") == "create"]
    assert create[-1]["mint"] == mint
    assert create[-1]["reason"] == "create-sig-fallback"
