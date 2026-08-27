"""Durable whole-wallet integrity gate for live trading startup."""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass

from .live_recovery import LiveOperationJournal
from .trader import Trader, TraderStateStatus


BASELINE = "live-state-integrity.json"
RECOVERY = "live-state-recovery.json"
IGNORABLE_DUST_RAW = 1
IGNORABLE_DUST_MIN_DECIMALS = 6


@dataclass(frozen=True)
class IntegrityReport:
    ok: bool
    reason: str
    items: tuple[tuple, ...] = ()


def _atomic_json(path: str, value) -> None:
    payload = (json.dumps(value, indent=1, sort_keys=True) + "\n").encode()
    try:
        with open(path, "rb") as current:
            if current.read() == payload:
                return
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    try:
        dfd = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _json_uint(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) \
        and value >= 0 else None


def _ignorable_dust(raw: int, decimals: int) -> bool:
    return raw <= IGNORABLE_DUST_RAW and decimals >= IGNORABLE_DUST_MIN_DECIMALS


def _canonical_tokens(holdings: dict, *, ignore_dust: bool = False
                      ) -> dict[str, dict[str, int]] | None:
    if not isinstance(holdings, dict) or not isinstance(
            holdings.get("tokens"), dict):
        return None
    tokens = {}
    try:
        for mint, value in holdings["tokens"].items():
            raw = _json_uint(value["raw"])
            decimals = _json_uint(value["decimals"])
            if (not isinstance(mint, str) or not mint or raw is None
                    or decimals is None or decimals > 18):
                return None
            if raw and not (ignore_dust and _ignorable_dust(raw, decimals)):
                tokens[mint] = {"raw": raw, "decimals": decimals}
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return tokens


def _item_key(item: dict) -> tuple:
    return tuple((key, json.dumps(value, sort_keys=True))
                 for key, value in sorted(item.items()))


class LiveStateIntegrity:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, BASELINE)
        self.recovery_path = os.path.join(data_dir, RECOVERY)

    def _write_recovery(self, items: list[dict]) -> IntegrityReport:
        priority = {
            "state_load": 0, "baseline_missing": 1, "baseline_corrupt": 1,
            "wallet_key_mismatch": 2, "journal_blocked": 3,
            "journal_pending": 4, "wallet_unavailable": 5,
            "saved_position_missing": 6, "unexplained_wallet_token": 6,
            "position_quantity_mismatch": 7,
            "position_evidence_missing": 7,
            "wallet_sol_mismatch": 8, "baseline_token_mismatch": 9,
            "journal_ledger_mismatch": 10, "journal_state_mismatch": 10,
            "ledger_malformed": 11, "ledger_position_mismatch": 12,
        }
        ordered = sorted(items, key=lambda row: (
            priority.get(row.get("kind"), 99), json.dumps(row, sort_keys=True)))
        _atomic_json(self.recovery_path, {
            "version": 1,
            "status": "consistent" if not ordered else "blocked",
            "items": ordered,
        })
        if not ordered:
            return IntegrityReport(True, "wallet, book, ledger and journal agree")
        first = ordered[0]
        kind = first["kind"]
        reasons = {
            "state_load": f"trader state is {first.get('status')}: "
                          f"{first.get('detail')}",
            "baseline_missing": "live state has not been explicitly initialized",
            "baseline_corrupt": "live state integrity baseline is malformed",
            "wallet_key_mismatch": "initialized wallet does not match armed key",
            "wallet_unavailable": "wallet holdings unavailable",
            "wallet_sol_mismatch": "wallet SOL balance differs from durable baseline",
            "unexplained_wallet_token": "unexplained wallet token balance",
            "saved_position_missing": "saved position absent from wallet",
            "position_quantity_mismatch": "saved position quantity differs from wallet",
            "position_evidence_missing": "saved position lacks reconstruction evidence",
            "baseline_token_mismatch": "wallet token balances differ from durable baseline",
            "journal_blocked": "durable operation journal is malformed or missing",
            "journal_pending": "unresolved operation remains in durable journal",
            "journal_ledger_mismatch": "operation journal and ledger disagree",
            "journal_state_mismatch": "operation journal and saved state disagree",
            "ledger_malformed": "canonical live ledger is malformed",
            "ledger_position_mismatch": "live ledger and saved position book disagree",
        }
        return IntegrityReport(False, reasons.get(kind, kind),
                               tuple(_item_key(item) for item in ordered))

    def _load_baseline(self) -> tuple[dict | None, str]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                baseline = json.load(fh)
        except FileNotFoundError:
            return None, "missing"
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return None, "corrupt"
        if not isinstance(baseline, dict) or baseline.get("version") != 1:
            return None, "corrupt"
        tokens = _canonical_tokens(baseline)
        try:
            wallet = baseline["wallet"]
            lamports = _json_uint(baseline["lamports"])
        except (KeyError, TypeError):
            return None, "corrupt"
        if (not isinstance(wallet, str) or not wallet or lamports is None
                or tokens is None):
            return None, "corrupt"
        return {**baseline, "wallet": wallet, "lamports": lamports,
                "tokens": tokens}, ""

    def replace_baseline(self, wallet: str, holdings: dict) -> None:
        tokens = _canonical_tokens(holdings)
        if not wallet or tokens is None:
            raise ValueError("invalid wallet holdings baseline")
        try:
            lamports = _json_uint(holdings["lamports"])
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid wallet SOL baseline") from exc
        if lamports is None:
            raise ValueError("invalid wallet SOL baseline")
        existing, _bad = self._load_baseline()
        if (existing and existing["wallet"] == wallet
                and existing["lamports"] == lamports
                and existing["tokens"] == tokens):
            return
        initialized_at = ((existing or {}).get("initialized_at")
                          or round(time.time(), 3))
        _atomic_json(self.path, {
            "version": 1,
            "wallet": wallet,
            "lamports": lamports,
            "tokens": tokens,
            "initialized_at": initialized_at,
            "updated_at": round(time.time(), 3),
        })

    def _operation_post_state(self, operation: dict) -> tuple[str, dict]:
        baseline, bad = self._load_baseline()
        if bad or baseline is None:
            raise RuntimeError("live state integrity baseline unavailable")
        if operation.get("wallet") != baseline["wallet"]:
            raise RuntimeError("operation wallet differs from integrity baseline")
        fill = operation.get("observed_fill")
        mint = operation.get("mint")
        try:
            pre_token_raw = _json_uint(fill["wallet_pre_token_raw"])
            token_raw = _json_uint(fill["wallet_post_token_raw"])
            pre_lamports = _json_uint(fill["wallet_pre_lamports"])
            lamports = _json_uint(fill["wallet_post_lamports"])
        except (KeyError, TypeError) as exc:
            raise RuntimeError(
                "operation lacks exact pre-state or post-state evidence") from exc
        if (not isinstance(mint, str) or not mint or pre_token_raw is None
                or token_raw is None or pre_lamports is None
                or lamports is None):
            raise RuntimeError("operation pre-state or post-state evidence is invalid")
        current = baseline["tokens"].get(mint, {})
        current_token = current.get("raw", 0)
        decimals = (operation.get("context") or {}).get("decimals",
                                                         current.get("decimals"))
        try:
            decimals = int(decimals)
        except (TypeError, ValueError, OverflowError):
            decimals = -1
        if baseline["lamports"] == lamports and current_token == token_raw:
            return baseline["wallet"], {
                "lamports": baseline["lamports"],
                "tokens": baseline["tokens"],
            }
        expected_pre_token = current_token
        inbound_dust = (operation.get("side") == "SELL"
                        and pre_token_raw >= expected_pre_token
                        and _ignorable_dust(
                            pre_token_raw - expected_pre_token, decimals))
        if (pre_lamports != baseline["lamports"]
                or (pre_token_raw != expected_pre_token and not inbound_dust)):
            raise RuntimeError(
                "operation pre-state differs from durable integrity baseline")
        tokens = dict(baseline["tokens"])
        if token_raw and not _ignorable_dust(token_raw, decimals):
            if decimals < 0:
                raise RuntimeError("operation lacks token decimals evidence")
            if not 0 <= decimals <= 18:
                raise RuntimeError("operation token decimals evidence is invalid")
            tokens[mint] = {"raw": token_raw, "decimals": decimals}
        else:
            tokens.pop(mint, None)
        return baseline["wallet"], {
            "lamports": lamports,
            "tokens": tokens,
        }

    def validate_operation_transition(self, operation: dict) -> None:
        self._operation_post_state(operation)

    def advance_operation(self, operation: dict) -> None:
        wallet, post_state = self._operation_post_state(operation)
        self.replace_baseline(wallet, post_state)

    def advance_failed_operation(
            self, wallet: str, holdings: dict, *, fee_lamports: int,
            tx_pre_lamports: int, tx_post_lamports: int) -> int:
        """Advance only a confirmed failed transaction's proven chain fee."""
        baseline, bad = self._load_baseline()
        if bad or baseline is None:
            raise RuntimeError("live state integrity baseline unavailable")
        if wallet != baseline["wallet"]:
            raise RuntimeError("operation wallet differs from integrity baseline")
        tokens = _canonical_tokens(holdings, ignore_dust=True)
        try:
            lamports = _json_uint(holdings["lamports"])
        except (KeyError, TypeError) as exc:
            raise RuntimeError("failed-operation wallet state unavailable") from exc
        if tokens is None or lamports is None:
            raise RuntimeError("failed-operation wallet state unavailable")
        if tokens != baseline["tokens"]:
            raise RuntimeError("failed operation token balances changed")
        fee_lamports = _json_uint(fee_lamports)
        tx_pre_lamports = _json_uint(tx_pre_lamports)
        tx_post_lamports = _json_uint(tx_post_lamports)
        if (fee_lamports is None or tx_pre_lamports is None
                or tx_post_lamports is None
                or tx_pre_lamports != baseline["lamports"]
                or tx_post_lamports != tx_pre_lamports - fee_lamports):
            raise RuntimeError("failed transaction fee evidence is invalid")
        if lamports != tx_post_lamports:
            raise RuntimeError(
                "failed-operation wallet state differs from transaction")
        self.replace_baseline(wallet, {"lamports": lamports, "tokens": tokens})
        return fee_lamports

    def precheck(self, trader, wallet: str) -> IntegrityReport:
        load = trader.state_load
        if load.status is not TraderStateStatus.VALID or load.dropped_rows:
            return self._write_recovery([{
                "kind": "state_load", "status": load.status.value,
                "detail": load.detail, "dropped_rows": load.dropped_rows,
            }])
        baseline, bad = self._load_baseline()
        if bad:
            return self._write_recovery([{
                "kind": "baseline_missing" if bad == "missing"
                else "baseline_corrupt",
            }])
        if baseline["wallet"] != wallet:
            return self._write_recovery([{
                "kind": "wallet_key_mismatch",
                "initialized_wallet": baseline["wallet"],
                "armed_wallet": wallet,
            }])
        return IntegrityReport(True, "startup integrity precheck passed")

    @staticmethod
    def position_raw(position) -> int | None:
        evidence = position.evidence if isinstance(position.evidence, dict) else {}
        try:
            raw = _json_uint(evidence["wallet_token_raw"])
        except (KeyError, TypeError):
            return None
        return raw

    @staticmethod
    def _ledger_state(trader) -> tuple[
            dict[str, dict], dict[str, list[dict]], list[dict]]:
        current: dict[str, dict] = {}
        operation_rows: dict[str, list[dict]] = {}
        errors: list[dict] = []
        for path in trader._ledger_paths():
            try:
                with open(path, encoding="utf-8") as fh:
                    lines = list(fh)
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append({"kind": "ledger_malformed",
                               "file": os.path.basename(path),
                               "detail": str(exc)})
                continue
            for line_no, line in enumerate(lines, 1):
                try:
                    row = json.loads(line)
                except (TypeError, ValueError, json.JSONDecodeError):
                    errors.append({"kind": "ledger_malformed",
                                   "file": os.path.basename(path),
                                   "line": line_no})
                    continue
                if not isinstance(row, dict):
                    errors.append({"kind": "ledger_malformed",
                                   "file": os.path.basename(path),
                                   "line": line_no})
                    continue
                operation_id = str(row.get("operation_id") or "")
                if row.get("mode") != "LIVE":
                    if operation_id:
                        errors.append({"kind": "ledger_malformed",
                                       "file": os.path.basename(path),
                                       "line": line_no,
                                       "detail": "operation id outside LIVE row"})
                    continue
                if row.get("kind") not in {"open", "close"} or not operation_id:
                    errors.append({"kind": "ledger_malformed",
                                   "file": os.path.basename(path),
                                   "line": line_no,
                                   "detail": "LIVE row is not an identified trade"})
                    continue
                mint = str(row.get("mint") or "")
                try:
                    if row.get("kind") == "open":
                        qty = float(row["qty"])
                        sol = float(row["sol"])
                        if (not mint or not math.isfinite(qty)
                                or not math.isfinite(sol) or qty <= 0 or sol < 0):
                            raise ValueError
                        book = current.setdefault(mint, {"qty": 0.0,
                                                         "sol": 0.0})
                        book["qty"] += qty
                        book["sol"] += sol
                        if operation_id:
                            operation_rows.setdefault(operation_id, []).append(row)
                    elif row.get("kind") == "close":
                        if mint not in current or "filled_qty" not in row:
                            raise ValueError
                        pre_raw = _json_uint(row.get("wallet_pre_token_raw"))
                        post_raw = _json_uint(row.get("wallet_post_token_raw"))
                        filled_raw = _json_uint(row.get("filled_raw"))
                        if (pre_raw is None or post_raw is None
                                or filled_raw is None or filled_raw <= 0
                                or post_raw >= pre_raw
                                or filled_raw != pre_raw - post_raw):
                            raise ValueError
                        filled = float(row["filled_qty"])
                        if not math.isfinite(filled) or filled <= 0:
                            raise ValueError
                        remainder = current[mint]["qty"] - filled
                        if remainder < -max(1e-12, current[mint]["qty"] * 1e-12):
                            raise ValueError
                        current[mint]["qty"] = max(0.0, remainder)
                        if row.get("booked_full") is True:
                            current.pop(mint, None)
                        elif current[mint]["qty"] <= 0:
                            raise ValueError
                        if operation_id:
                            operation_rows.setdefault(operation_id, []).append(row)
                except (KeyError, TypeError, ValueError, OverflowError):
                    errors.append({"kind": "ledger_malformed",
                                   "file": os.path.basename(path),
                                   "line": line_no})
        return current, operation_rows, errors

    async def verify(self, trader, journal: LiveOperationJournal, rpc,
                     wallet: str) -> IntegrityReport:
        items: list[dict] = []
        load = trader.state_load
        if load.status is not TraderStateStatus.VALID or load.dropped_rows:
            items.append({"kind": "state_load", "status": load.status.value,
                          "detail": load.detail,
                          "dropped_rows": load.dropped_rows})
            return self._write_recovery(items)
        baseline, bad = self._load_baseline()
        if bad:
            items.append({"kind": "baseline_missing" if bad == "missing"
                          else "baseline_corrupt"})
            return self._write_recovery(items)
        if baseline["wallet"] != wallet:
            items.append({"kind": "wallet_key_mismatch",
                          "initialized_wallet": baseline["wallet"],
                          "armed_wallet": wallet})
            return self._write_recovery(items)
        if journal.blocked_reason:
            items.append({"kind": "journal_blocked",
                          "detail": journal.blocked_reason})
        for operation in journal.pending():
            items.append({"kind": "journal_pending", "id": operation["id"],
                          "state": operation["state"]})
        holdings = await rpc.wallet_holdings(wallet)
        tokens = (_canonical_tokens(holdings, ignore_dust=True)
                  if holdings is not None else None)
        if holdings is None or tokens is None:
            items.append({"kind": "wallet_unavailable"})
            return self._write_recovery(items)
        try:
            lamports = _json_uint(holdings["lamports"])
        except (KeyError, TypeError):
            items.append({"kind": "wallet_unavailable"})
            return self._write_recovery(items)
        if lamports is None:
            items.append({"kind": "wallet_unavailable"})
            return self._write_recovery(items)
        if lamports != baseline["lamports"]:
            items.append({"kind": "wallet_sol_mismatch",
                          "expected": baseline["lamports"], "actual": lamports})

        position_token_problem = False
        for mint, value in tokens.items():
            if mint not in trader.positions:
                position_token_problem = True
                items.append({"kind": "unexplained_wallet_token", "mint": mint,
                              "raw": value["raw"],
                              "decimals": value["decimals"]})
        for mint, position in trader.positions.items():
            value = tokens.get(mint)
            if value is None:
                position_token_problem = True
                items.append({"kind": "saved_position_missing", "mint": mint})
                continue
            try:
                decimals = int(position.decimals)
                expected_raw = self.position_raw(position)
                expected_qty = (expected_raw / (10 ** decimals)
                                if expected_raw is not None else math.nan)
                qty = float(position.qty)
                qty_ok = math.isfinite(qty) and math.isclose(
                    qty, expected_qty, rel_tol=0.0,
                    abs_tol=max(math.ulp(qty), math.ulp(expected_qty),
                                0.5 / (10 ** decimals)))
            except (TypeError, ValueError, OverflowError):
                expected_raw = -1
                qty_ok = False
                decimals = -1
            if (decimals != value["decimals"] or not qty_ok
                    or expected_raw != value["raw"]):
                position_token_problem = True
                items.append({"kind": "position_quantity_mismatch",
                              "mint": mint, "expected_raw": expected_raw,
                              "actual_raw": value["raw"],
                              "saved_decimals": decimals,
                              "wallet_decimals": value["decimals"]})
            evidence = position.evidence if isinstance(position.evidence, dict) else {}
            if (not evidence.get("live_operation_id")
                    or float(position.entry_price or 0) <= 0
                    or float(position.sol_in or 0) <= 0):
                items.append({"kind": "position_evidence_missing", "mint": mint})
        if not position_token_problem and tokens != baseline["tokens"]:
            items.append({"kind": "baseline_token_mismatch"})

        ledger, ledger_operation_rows, ledger_errors = self._ledger_state(trader)
        items.extend(ledger_errors)
        state_mints = set(trader.positions)
        if set(ledger) != state_mints:
            items.append({"kind": "ledger_position_mismatch",
                          "ledger_mints": sorted(ledger),
                          "state_mints": sorted(state_mints)})
        else:
            for mint, position in trader.positions.items():
                row = ledger[mint]
                if (abs(row["qty"] - float(position.qty)) > 1e-9
                        or abs(row["sol"] - float(position.sol_in)) > 1e-12):
                    items.append({"kind": "ledger_position_mismatch",
                                  "mint": mint, "ledger_qty": row["qty"],
                                  "state_qty": float(position.qty),
                                  "ledger_sol": row["sol"],
                                  "state_sol": float(position.sol_in)})
        operations = journal.operations()
        for operation_id in ledger_operation_rows:
            operation = operations.get(operation_id)
            if not operation or operation.get("state") != "booked":
                items.append({"kind": "journal_ledger_mismatch",
                              "id": operation_id})
        for operation_id, operation in operations.items():
            if operation.get("wallet") != wallet:
                items.append({"kind": "journal_state_mismatch",
                              "id": operation_id,
                              "detail": "operation belongs to another wallet"})
            if operation["state"] != "booked":
                continue
            rows = ledger_operation_rows.get(operation_id) or []
            expected_kind = "open" if operation["side"] == "BUY" else "close"
            valid = (len(rows) == 1 and rows[0].get("kind") == expected_kind
                     and rows[0].get("mint") == operation.get("mint")
                     and rows[0].get("signature") == operation.get("signature"))
            if valid and operation["side"] == "SELL":
                fill = operation.get("observed_fill") or {}
                pre_raw = _json_uint(fill.get("wallet_pre_token_raw"))
                post_raw = _json_uint(fill.get("wallet_post_token_raw"))
                row = rows[0]
                valid = bool(
                    pre_raw is not None and post_raw is not None
                    and pre_raw > post_raw
                    and row.get("wallet_pre_token_raw") == pre_raw
                    and row.get("wallet_post_token_raw") == post_raw
                    and row.get("filled_raw") == pre_raw - post_raw)
            if not valid:
                items.append({"kind": "journal_ledger_mismatch",
                              "id": operation_id})
        for operation_id in trader._live_booked_ops:
            operation = operations.get(operation_id)
            if not operation or operation.get("state") != "booked":
                items.append({"kind": "journal_state_mismatch",
                              "id": operation_id})
        for mint, position in trader.positions.items():
            evidence = position.evidence if isinstance(position.evidence, dict) else {}
            operation_id = str(evidence.get("live_operation_id") or "")
            operation = operations.get(operation_id)
            if (not operation or operation.get("state") != "booked"
                    or operation.get("side") != "BUY"
                    or operation.get("mint") != mint):
                items.append({"kind": "journal_state_mismatch",
                              "id": operation_id, "mint": mint})
        return self._write_recovery(items)


async def initialize_live_state(cfg, rpc, wallet: str, *,
                                acknowledge: bool = False) -> IntegrityReport:
    """Deliberately initialize an empty live book without arming trading."""
    if not acknowledge:
        return IntegrityReport(False, "explicit acknowledgement is required")
    if not isinstance(wallet, str) or not wallet:
        return IntegrityReport(False, "wallet is required")
    gate = LiveStateIntegrity(cfg.data_dir)
    baseline, baseline_bad = gate._load_baseline()
    if baseline_bad == "corrupt":
        return IntegrityReport(False, "live state integrity baseline is malformed")
    if baseline and baseline["wallet"] != wallet:
        return IntegrityReport(False, "initialized wallet does not match requested wallet")
    journal = LiveOperationJournal(cfg.data_dir)
    if journal.blocked_reason:
        return IntegrityReport(False, journal.blocked_reason)
    if journal.pending():
        return IntegrityReport(False, "unresolved operation journal is not empty")
    holdings = await rpc.wallet_holdings(wallet)
    tokens = _canonical_tokens(holdings) if holdings is not None else None
    if holdings is None or tokens is None:
        return IntegrityReport(False, "wallet holdings unavailable")
    try:
        lamports = _json_uint(holdings["lamports"])
    except (KeyError, TypeError):
        return IntegrityReport(False, "wallet holdings unavailable")
    if lamports is None:
        return IntegrityReport(False, "wallet holdings unavailable")
    if tokens:
        return IntegrityReport(False, "wallet is not empty")
    trader = Trader(cfg, cfg.data_dir)
    if trader.state_load.status in {TraderStateStatus.CORRUPT,
                                    TraderStateStatus.PARTIAL}:
        return IntegrityReport(False, "corrupt or partial state requires separate acknowledgement")
    if trader.state_load.status is TraderStateStatus.VALID and trader.positions:
        return IntegrityReport(False, "valid saved positions require reconciliation")
    ledger, operation_rows, errors = LiveStateIntegrity._ledger_state(trader)
    if errors or ledger or operation_rows:
        return IntegrityReport(False, "live ledger has unresolved exposure")
    if baseline:
        if (baseline["lamports"] != lamports
                or baseline["tokens"] != tokens):
            return IntegrityReport(False, "initialized wallet no longer matches baseline")
        gate._write_recovery([])
        return IntegrityReport(True, "already initialized; live trading remains unarmed")
    if trader.state_load.status is TraderStateStatus.MISSING:
        trader.positions.clear()
        trader.closed.clear()
        trader._live_booked_ops.clear()
        trader.persist = True
        trader.save()
    gate.replace_baseline(wallet, {"lamports": lamports,
                                   "tokens": {}})
    gate._write_recovery([])
    return IntegrityReport(True, "initialized; live trading remains unarmed")


def _paper_acknowledgement_blocker(data_dir: str) -> str:
    """Read-only proof that corrupt-state acknowledgement is paper-only."""
    if os.path.exists(os.path.join(data_dir, BASELINE)):
        return "live integrity baseline exists; corrupt-state acknowledgement refused"
    if (os.path.exists(os.path.join(data_dir, "live-operations.jsonl"))
            or os.path.exists(os.path.join(
                data_dir, "live-operations.required"))):
        return "live operation journal exists; corrupt-state acknowledgement refused"
    try:
        names = os.listdir(data_dir)
    except FileNotFoundError:
        names = []
    except OSError:
        return "cannot prove ledger is paper-only"
    ledger_names = [name for name in names if name == "ledger.jsonl" or (
        name.startswith("ledger.jsonl.")
        and name[len("ledger.jsonl."):].isdigit())]
    for name in ledger_names:
        try:
            with open(os.path.join(data_dir, name), encoding="utf-8") as fh:
                lines = list(fh)
        except OSError:
            return "cannot prove ledger is paper-only"
        for line in lines:
            try:
                row = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                return "cannot prove ledger is paper-only"
            if not isinstance(row, dict):
                return "cannot prove ledger is paper-only"
            if row.get("mode") == "LIVE":
                return "live ledger exposure exists; corrupt-state acknowledgement refused"
    return ""


def acknowledge_corrupt_state(cfg, *, acknowledge: bool = False
                              ) -> IntegrityReport:
    if not acknowledge:
        return IntegrityReport(False, "explicit acknowledgement is required")
    blocker = _paper_acknowledgement_blocker(cfg.data_dir)
    if blocker:
        return IntegrityReport(False, blocker)
    trader = Trader(cfg, cfg.data_dir)
    if trader.state_load.status not in {TraderStateStatus.CORRUPT,
                                        TraderStateStatus.PARTIAL}:
        return IntegrityReport(False, "state is not corrupt or partial")
    quarantine = trader.state_load.quarantine_path
    if not quarantine or not os.path.exists(quarantine):
        return IntegrityReport(False, "corrupt bytes were not safely quarantined")
    trader.positions.clear()
    trader.closed.clear()
    trader._live_booked_ops.clear()
    trader.persist = True
    trader.save()
    return IntegrityReport(True, "corrupt state acknowledged; empty paper state saved")
