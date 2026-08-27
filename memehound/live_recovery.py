"""Durable, append-only live-swap operation journal.

The journal contains transaction evidence, never private keys, signed payloads,
or API credentials.  Every appended snapshot is fsynced because each state
change borders an external side effect on Solana.
"""
from __future__ import annotations

import copy
import json
import os
import time
import uuid


STATES = frozenset({"prepared", "broadcast", "confirmed", "booked",
                    "failed", "abandoned"})
TERMINAL_STATES = frozenset({"booked", "failed", "abandoned"})
REQUIRED = frozenset({"id", "state", "side", "mint", "requested_raw",
                      "wallet", "quote", "context", "created_at",
                      "updated_at", "signature", "observed_fill"})
LEGAL_TRANSITIONS = {
    "prepared": frozenset({"prepared", "broadcast", "confirmed", "failed",
                            "abandoned"}),
    "broadcast": frozenset({"confirmed", "failed", "abandoned"}),
    "confirmed": frozenset({"confirmed", "booked"}),
    "booked": frozenset({"booked"}),
    "failed": frozenset({"failed"}),
    "abandoned": frozenset({"abandoned"}),
}
IMMUTABLE_FIELDS = frozenset({"id", "side", "mint", "requested_raw",
                              "requested_notional_sol", "requested_fraction",
                              "wallet", "quote", "context", "created_at"})


class PendingLiveOperationError(RuntimeError):
    """A second live operation was attempted before the first terminated."""


class LiveOperationJournal:
    """Replay the latest fsynced snapshot for each stable operation ID."""

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, "live-operations.jsonl")
        self.marker_path = os.path.join(data_dir, "live-operations.required")
        self.blocked_reason = ""
        self._ops: dict[str, dict] = {}
        self._load()

    def _quarantine(self, detail: str) -> None:
        self.blocked_reason = f"malformed live recovery journal: {detail}"
        if not os.path.exists(self.path):
            return
        stamp = (time.strftime("%Y%m%d%H%M%S")
                 + f"-{time.time_ns() % 1_000_000_000:09d}")
        quarantine = self.path + ".quarantine-" + stamp
        try:
            with open(self.path, "rb") as source:
                payload = source.read()
            fd = os.open(quarantine, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o600)
            with os.fdopen(fd, "wb") as target:
                target.write(payload)
                target.flush()
                os.fsync(target.fileno())
            os.chmod(quarantine, 0o600)
        except OSError:
            pass

    @staticmethod
    def _validate(row) -> str:
        if not isinstance(row, dict):
            return "record is not an object"
        missing = REQUIRED - set(row)
        if missing:
            return "missing " + ",".join(sorted(missing))
        if not isinstance(row.get("id"), str) or not row["id"]:
            return "invalid operation id"
        if row.get("state") not in STATES:
            return "invalid state"
        if row.get("side") not in {"BUY", "SELL"}:
            return "invalid side"
        if not isinstance(row.get("quote"), dict):
            return "invalid quote context"
        if not isinstance(row.get("context"), dict):
            return "invalid booking context"
        if not isinstance(row.get("signature"), str):
            return "invalid signature"
        if row.get("observed_fill") is not None and not isinstance(
                row["observed_fill"], dict):
            return "invalid observed fill"
        state = row["state"]
        signature = row["signature"]
        if row["observed_fill"] is not None \
                and state not in {"confirmed", "booked"}:
            return f"{state} operation cannot contain an observed fill"
        if state in {"broadcast", "confirmed", "booked", "failed"} \
                and not signature:
            return f"{state} operation has no signature"
        if state == "booked" and not isinstance(row["observed_fill"], dict):
            return "booked operation has no observed fill"
        if state == "abandoned" and signature:
            last_valid = row.get("last_valid_block_height")
            observed = row.get("observed_block_height")
            if (not isinstance(last_valid, int)
                    or isinstance(last_valid, bool)
                    or not isinstance(observed, int)
                    or isinstance(observed, bool)
                    or observed <= last_valid
                    or row.get("terminal_reason") != "blockhash expired"):
                return "signed abandon lacks proven blockhash expiry"
        return ""

    @staticmethod
    def _validate_history(current: dict | None, row: dict) -> str:
        """Validate one append against the preceding durable snapshot."""
        if current is None:
            if row["state"] != "prepared":
                return "first operation record is not prepared"
            return ""
        for field in IMMUTABLE_FIELDS:
            if row.get(field) != current.get(field):
                return f"immutable field changed: {field}"
        old_state = current["state"]
        new_state = row["state"]
        old_signature = current["signature"]
        new_signature = row["signature"]
        if old_signature and new_signature != old_signature:
            return "signature evidence changed"
        old_fill = current["observed_fill"]
        new_fill = row["observed_fill"]
        if old_fill is not None and new_fill != old_fill:
            return "observed fill evidence changed"
        if old_fill is None and new_fill is not None and new_state != "confirmed":
            return "observed fill first appeared outside confirmed state"
        if new_state not in LEGAL_TRANSITIONS[old_state]:
            return f"illegal transition {old_state}->{new_state}"
        if old_state == "prepared" and new_state == "prepared":
            if current["signature"] or not row["signature"]:
                return "prepared self-transition did not add signature"
        if old_state == "confirmed" and new_state == "confirmed":
            if current["observed_fill"] is not None \
                    or not isinstance(row["observed_fill"], dict):
                return "confirmed self-transition did not add observed fill"
        if old_state in TERMINAL_STATES:
            comparable_current = {**current, "updated_at": row["updated_at"]}
            if row != comparable_current:
                return "terminal operation was modified"
        return ""

    def _load(self) -> None:
        if os.path.exists(self.marker_path) and not os.path.exists(self.path):
            self.blocked_reason = "required live recovery journal is missing"
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                lines = list(fh)
        except FileNotFoundError:
            return
        except OSError as exc:
            self._quarantine(str(exc))
            return
        if not lines:
            self._quarantine("journal is empty")
            return
        loaded: dict[str, dict] = {}
        for line_no, line in enumerate(lines, 1):
            try:
                row = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                self._quarantine(f"invalid JSON at line {line_no}")
                return
            bad = self._validate(row)
            if bad:
                self._quarantine(f"line {line_no}: {bad}")
                return
            bad = self._validate_history(loaded.get(row["id"]), row)
            if bad:
                self._quarantine(f"line {line_no}: {bad}")
                return
            loaded[row["id"]] = row
        self._ops = loaded

    def _append(self, row: dict) -> dict:
        if self.blocked_reason:
            raise RuntimeError(self.blocked_reason)
        # Nested quote/context/fill objects belong to the journal after this
        # boundary.  Callers may enrich their own fill dict after transition;
        # that must never rewrite the in-memory snapshot behind an fsynced row.
        row = copy.deepcopy(row)
        os.makedirs(self.data_dir, exist_ok=True)
        existed = os.path.exists(self.path)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":"), sort_keys=True)
                     + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if not os.path.exists(self.marker_path):
            with open(self.marker_path, "x", encoding="utf-8") as marker:
                marker.write("live recovery journal required\n")
                marker.flush()
                os.fsync(marker.fileno())
        if not existed:
            try:
                dfd = os.open(self.data_dir, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        self._ops[row["id"]] = row
        return copy.deepcopy(row)

    def prepare(self, **fields) -> dict:
        if self.pending():
            raise PendingLiveOperationError(
                "an unresolved live operation already exists")
        reserved = {"id", "state", "created_at", "updated_at"} & set(fields)
        if reserved:
            raise ValueError("reserved live operation fields: "
                             + ",".join(sorted(reserved)))
        now = time.time()
        row = {
            "id": uuid.uuid4().hex,
            "state": "prepared",
            "created_at": now,
            "updated_at": now,
            "signature": "",
            "observed_fill": None,
            **fields,
        }
        bad = self._validate(row)
        if bad:
            raise ValueError(bad)
        return self._append(row)

    def transition(self, operation_id: str, state: str, **fields) -> dict:
        if state not in STATES:
            raise ValueError(f"invalid live operation state: {state}")
        current = self._ops.get(operation_id)
        if current is None:
            raise KeyError(operation_id)
        changed_immutable = IMMUTABLE_FIELDS & set(fields)
        if changed_immutable:
            raise ValueError("immutable live operation fields: "
                             + ",".join(sorted(changed_immutable)))
        if state not in LEGAL_TRANSITIONS[current["state"]]:
            raise ValueError(
                f"illegal live operation transition: {current['state']}->{state}")
        if current["state"] in TERMINAL_STATES:
            if any(current.get(key) != value for key, value in fields.items()):
                raise ValueError(f"terminal live operation {operation_id}")
            return copy.deepcopy(current)
        row = {**current, **fields, "state": state, "updated_at": time.time()}
        bad = self._validate(row)
        if bad:
            raise ValueError(bad)
        bad = self._validate_history(current, row)
        if bad:
            raise ValueError(bad)
        return self._append(row)

    def operations(self) -> dict[str, dict]:
        return copy.deepcopy(self._ops)

    def pending(self) -> list[dict]:
        return [copy.deepcopy(row) for row in self._ops.values()
                if row["state"] not in TERMINAL_STATES]
