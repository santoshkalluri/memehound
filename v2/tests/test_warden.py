import json
import time

from v2 import warden as W
from v2.warden import Warden

T0 = time.time()


class FakeProvider:
    name = "cielo"
    capacity = 10          # managed 5 after 5 reserved wildcards

    def __init__(self):
        self.calls = []
        self.tracked = set()

    def add(self, w):
        self.calls.append(("add", w))
        self.tracked.add(w)
        return True, "Wallet added👍"

    def remove(self, w):
        self.calls.append(("remove", w))
        self.tracked.discard(w)
        return True, "deleted"

    def list(self):
        return sorted(self.tracked)


def make(tmp_path, desired, monkeypatch):
    monkeypatch.setattr(W, "MUTATION_SPACING_S", 0.0)
    monkeypatch.setattr(W, "RESERVED_WILDCARDS", 5)
    (tmp_path / "transports.json").write_text(json.dumps({"cielo": desired}))
    return Warden(str(tmp_path), FakeProvider(), repo=".")


def test_bootstrap_fills_to_managed_capacity(tmp_path, monkeypatch):
    wd = make(tmp_path, [f"W{i}" for i in range(20)], monkeypatch)
    plan = wd.plan_window(bootstrap=True)
    assert [p["op"] for p in plan] == ["add"] * 5      # cap 10 - 5 reserved
    wd.apply(plan, live=True)
    assert len(wd.state["roster"]) == 5


def test_window_swap_budget_and_tenure(tmp_path, monkeypatch):
    wd = make(tmp_path, [f"N{i}" for i in range(5)], monkeypatch)
    old = T0 - 3 * 86400                                # past tenure
    young = T0 - 3600                                   # protected by tenure
    wd.state["roster"] = {f"O{i}": {"added_at": old} for i in range(4)}
    wd.state["roster"]["Y0"] = {"added_at": young}
    plan = wd.plan_window(now=T0)
    removes = [p for p in plan if p["op"] == "remove"]
    adds = [p for p in plan if p["op"] == "add"]
    assert len(removes) == 3 and len(adds) == 3         # budget respected
    assert all(p["wallet"].startswith("O") for p in removes)   # Y0 protected
    assert adds[0]["wallet"] == "N0"                    # best first


def test_pins_never_evicted(tmp_path, monkeypatch):
    wd = make(tmp_path, [f"N{i}" for i in range(6)], monkeypatch)
    wd.state["roster"] = {
        "PIN": {"added_at": T0 - 10 * 86400, "pinned": True},
        "O1": {"added_at": T0 - 10 * 86400},
    }
    plan = wd.plan_window(now=T0)
    assert "PIN" not in [p["wallet"] for p in plan if p["op"] == "remove"]


def test_wildcard_pool_capped_and_expires(tmp_path, monkeypatch):
    wd = make(tmp_path, [], monkeypatch)
    for i in range(5):
        wd.apply(wd.wildcard(f"WAKE{i}"), live=True)
    assert wd.wildcard("WAKE9") == []                   # pool exhausted
    # age one past TTL: next window evicts it
    wd.state["roster"]["WAKE0"]["added_at"] = T0 - 80 * 3600
    plan = wd.plan_window(now=T0)
    assert {"op": "remove", "wallet": "WAKE0",
            "reason": "wildcard-expired"} in plan


def test_resync_adopts_manual_adds_as_pins(tmp_path, monkeypatch):
    wd = make(tmp_path, [], monkeypatch)
    wd.provider.tracked = {"MANUAL1"}
    out = wd.resync(adopt=True)
    assert out["unknown_adopted"] == ["MANUAL1"]
    assert wd.state["roster"]["MANUAL1"]["pinned"] is True
    plan = wd.plan_window(now=T0 + 10 * 86400)          # never relegated
    assert "MANUAL1" not in [p["wallet"] for p in plan]


def test_dry_run_touches_nothing(tmp_path, monkeypatch):
    wd = make(tmp_path, ["A", "B"], monkeypatch)
    plan = wd.plan_window(bootstrap=True)
    wd.apply(plan, live=False)
    assert wd.provider.calls == []
    assert wd.state["roster"] == {}


def test_cap_reached_aborts_remaining_plan(tmp_path, monkeypatch):
    wd = make(tmp_path, [f"W{i}" for i in range(5)], monkeypatch)

    def capped_add(w):
        wd.provider.calls.append(("add", w))
        return False, "CAP-REACHED: You have reached the maximum number of wallets"
    wd.provider.add = capped_add
    plan = wd.plan_window(bootstrap=True)
    out = wd.apply(plan, live=True)
    assert out["failed"] == 1                     # aborted, not 5 failures
    assert len(wd.provider.calls) == 1


def test_resync_resolves_truncated_addresses(tmp_path, monkeypatch):
    full = "GUy4AztJKQyyMDnb8pDHGetuyA21eL7UQY3LXQfbeQcj"
    wd = make(tmp_path, [full], monkeypatch)
    wd.provider.list = lambda: ["GUy4Az...beQcj", "ZZxx11...yyQQ"]
    out = wd.resync(adopt=True)
    assert out["actual"] == 1
    assert wd.state["roster"][full]["pinned"] is True
    assert out["unresolved_truncations"] == ["ZZxx11...yyQQ"]


def test_serve_wildcards_consumes_queue(tmp_path, monkeypatch):
    wd = make(tmp_path, [], monkeypatch)
    q = tmp_path / "wildcard-queue.jsonl"
    lines = [json.dumps({"t": T0, "wallet": f"WAKE{i}",
                         "reason": "wake after 20d"}) for i in range(7)]
    q.write_text("\n".join(lines) + "\n")
    out = wd.serve_wildcards(live=True)
    assert out["served"] == 5 and out["skipped"] == 2     # pool cap 5
    assert not q.exists() or q.read_text() == ""
    assert sum(1 for m in wd.state["roster"].values() if m.get("wildcard")) == 5


def test_serve_wildcards_skips_malformed_rows_without_stranding_work(
        tmp_path, monkeypatch):
    wd = make(tmp_path, [], monkeypatch)
    q = tmp_path / "wildcard-queue.jsonl"
    q.write_text(
        json.dumps({"reason": "missing wallet"}) + "\n" +
        json.dumps({"wallet": "WAKE1", "reason": "wake after 20d"}) + "\n"
    )

    out = wd.serve_wildcards(live=True)

    assert out["served"] == 1
    assert out["malformed"] == 1
    assert not q.exists()
    assert not (tmp_path / "wildcard-queue.jsonl.work").exists()
    assert "WAKE1" in wd.state["roster"]


def test_serve_wildcards_requeues_provider_failures(tmp_path, monkeypatch):
    wd = make(tmp_path, [], monkeypatch)

    def fail_add(w):
        wd.provider.calls.append(("add", w))
        return False, "temporary provider failure"
    wd.provider.add = fail_add
    q = tmp_path / "wildcard-queue.jsonl"
    q.write_text(json.dumps({"wallet": "WAKE1", "reason": "wake"}) + "\n")

    out = wd.serve_wildcards(live=True)

    assert out["served"] == 0
    assert out["failed"] == 1
    assert out["requeued"] == 1
    assert "WAKE1" not in wd.state["roster"]
    assert json.loads(q.read_text())["wallet"] == "WAKE1"
    assert not (tmp_path / "wildcard-queue.jsonl.work").exists()


def test_serve_wildcards_processes_existing_work_before_new_queue(
        tmp_path, monkeypatch):
    wd = make(tmp_path, [], monkeypatch)
    q = tmp_path / "wildcard-queue.jsonl"
    work = tmp_path / "wildcard-queue.jsonl.work"
    q.write_text(json.dumps({"wallet": "NEW", "reason": "new"}) + "\n")
    work.write_text(json.dumps({"wallet": "OLD", "reason": "old"}) + "\n")

    out = wd.serve_wildcards(live=True)

    assert out["served"] == 1
    assert "OLD" in wd.state["roster"]
    assert "NEW" not in wd.state["roster"]
    assert json.loads(q.read_text())["wallet"] == "NEW"
    assert not work.exists()


def test_gmgn_android_provider_list_parses_wallet_control_json(monkeypatch):
    provider = W.GmgnAndroidProvider("/repo")
    calls = []

    def fake_run(*args, tail=2000):
        calls.append((args, tail))
        return True, json.dumps({
            "provider": "gmgn_android",
            "action": "list",
            "ok": True,
            "status": "listed",
            "wallets": [
                "ERZrPce39muZPQXwJrmNvCSYgswZHCsRBLo7urBpCHc9",
                "7BcJKZHJEvt16rFgSKz7Qj2onLqD7np9Dh7BDSjNqLdM",
            ],
        })

    monkeypatch.setattr(provider, "_run", fake_run)

    assert provider.list() == [
        "ERZrPce39muZPQXwJrmNvCSYgswZHCsRBLo7urBpCHc9",
        "7BcJKZHJEvt16rFgSKz7Qj2onLqD7np9Dh7BDSjNqLdM",
    ]
    assert calls == [(("list",), None)]


def test_v2_warden_service_runs_wildcard_serve_and_gmgn_window():
    from pathlib import Path
    text = Path("systemd/memehound-v2-warden.service").read_text()
    assert "MEMEHOUND_GMGN_ANDROID_LIST_LIVE=1" in text
    assert "-m v2.warden serve --provider cielo" in text
    assert "-m v2.warden resync --provider gmgn_tg" in text
    assert "-m v2.warden window --provider gmgn_tg" in text
    assert "--limit 3 --apply" in text
