"""Small stateful WMS peer used by opening-machine integration tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any

TASK_ISSUED = "opening_machine.task.issued@v1"
TASK_SUBMIT = "opening_machine.task.submit@v1"
TASK_QUANTITY_UPDATED = "opening_machine.task.quantity_updated@v1"
TASK_CANCELLED = "opening_machine.task.cancelled@v1"
TASK_STARTED = "opening_machine.task.started@v1"
STATION_EVENT = "opening_machine.station.event_report@v1"
REPLENISHMENT = "opening_machine.pallet.replenishment@v1"
CARTON_OPENED = "opening_machine.carton.opened@v1"
CARTON_VALIDATE = "opening_machine.carton.validate@v1"
DISCREPANCY = "opening_machine.carton.quantity_discrepancy_report@v1"
CARTON_SUPPLY_REPORT = "opening_machine.carton.supply_report@v1"
SUPPLY_REPORT = "opening_machine.task.supply_report@v1"
TASK_COMPLETED = "opening_machine.task.completed@v1"


@dataclass
class _Task:
    task_id: str
    workline_code: str
    product_code: str
    task_version: int
    requested_sets: int
    upper_qty: int
    lower_qty: int
    dispatch_sequence: int = 1
    completed_operation_id: str | None = None
    started: bool = False
    cancelled: bool = False
    execution_target_sets: int | None = None
    supply_report_operation_id: str | None = None
    outbound_cartons: dict[str, dict] = field(default_factory=dict)


def _piece_counts(totals: dict[str, Any]) -> bool:
    drawn, success, ng = (totals.get(key) for key in ("drawn_pcs", "success_pcs", "ng_pcs"))
    return (
        not any(
            not isinstance(value, int) or isinstance(value, bool) or value < 0
            for value in (drawn, success, ng)
        )
        and drawn == success + ng
    )


@dataclass
class OpeningMachineWmsMock:
    """Deterministic WMS behavior for the reviewed MVP contract.

    The mock keeps state in memory and is intentionally outside the formal catalog.
    """

    workline_code: str | None = None
    product_code: str | None = None
    _tasks: dict[str, _Task] = field(default_factory=dict)
    _replies: dict[str, tuple[str, tuple[int, str, dict[str, Any]]]] = field(default_factory=dict)

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _outgoing: dict[tuple, dict] = field(default_factory=dict)

    _validated: dict[tuple[str, str], tuple[str, int]] = field(default_factory=dict)
    _pending: dict[str, tuple[tuple, dict]] = field(default_factory=dict)

    def task_status(self, task_id: str) -> dict:
        return asdict(self._tasks[task_id])

    def prepare(self, action: str, task_id: str, operation_id: str, timestamp: int, **values):
        """Stage a local operator action without changing the peer until WES accepts it."""
        operation_ref = (task_id, action, values.get("task_version"))
        previous = self._outgoing.get(operation_ref)
        task = self._tasks.get(task_id)
        if previous is not None:
            if any(previous["data"].get(k) != v for k, v in values.items()):
                raise ValueError("conflicting task operation")
            return previous, None
        if task_id in self._pending:
            pending_key, pending = self._pending[task_id]
            if pending_key != operation_ref or any(
                pending["data"].get(k) != v for k, v in values.items()
            ):
                raise ValueError("retry the unresolved operation first")
            operation_id, timestamp = pending["operation_id"], pending["timestamp"]
        staged = OpeningMachineWmsMock(self.workline_code, self.product_code)
        if task is not None:
            staged._tasks[task_id] = replace(task)
        common = dict(operation_id=operation_id, task_id=task_id, timestamp=timestamp)
        if action == "submit":
            if task is not None:
                raise ValueError("task exists")
            workline_code = values.get("workline_code") or self.workline_code
            product_code = values.get("product_code") or self.product_code
            if not workline_code or not product_code:
                raise ValueError("workline_code and product_code are required")
            staged = OpeningMachineWmsMock(workline_code, product_code)
            submit_values = {
                key: value
                for key, value in values.items()
                if key not in {"workline_code", "product_code"}
            }
            envelope = staged.submit_task(**common, **submit_values)
        elif task is None:
            raise KeyError(task_id)
        elif action == "update":
            if values.pop("task_version") != task.task_version + 1:
                raise ValueError("unexpected task version")
            envelope = staged.update_task(**common, **values)
        elif action == "cancel":
            envelope = staged.cancel_task(**common)
        elif action == "complete":
            if not task.supply_report_operation_id:
                raise ValueError("missing supply report")
            envelope = staged.complete_task(
                **common, supply_report_operation_id=task.supply_report_operation_id
            )
            staged._tasks[task_id].completed_operation_id = operation_id
        else:
            raise ValueError("unknown operation")
        self._pending[task_id] = operation_ref, envelope
        return envelope, (operation_ref, staged._tasks[task_id])

    def finish_delivery(self, envelope, change, status: int):
        if change is None or status >= 500 or status in (408, 429):
            return
        key, task = change
        del self._pending[task.task_id]
        if status in (200, 202):
            self._tasks[task.task_id] = task
            self._outgoing[key] = envelope

    def issue_task(
        self,
        *,
        operation_id: str,
        task_id: str,
        requested_sets: int | None = None,
        upper_qty: int | None = None,
        lower_qty: int | None = None,
        task_version: int = 1,
        dispatch_sequence: int = 1,
        timestamp: int = 0,
    ) -> dict[str, Any]:
        requested_sets, upper_qty, lower_qty = self._normalize_quantities(
            requested_sets, upper_qty, lower_qty
        )
        if not self.workline_code or not self.product_code:
            raise ValueError("workline_code and product_code are required")
        self._tasks[task_id] = _Task(
            task_id,
            self.workline_code,
            self.product_code,
            task_version,
            requested_sets,
            upper_qty,
            lower_qty,
            dispatch_sequence=dispatch_sequence,
        )
        return self._envelope(
            operation_id,
            TASK_ISSUED,
            timestamp,
            {
                "task_id": task_id,
                "workline_code": self.workline_code,
                "product_code": self.product_code,
                "requested_sets": requested_sets,
                "upper_qty": upper_qty,
                "lower_qty": lower_qty,
                "task_version": task_version,
                "dispatch_sequence": dispatch_sequence,
            },
        )

    def complete_task(
        self,
        *,
        operation_id: str,
        task_id: str,
        supply_report_operation_id: str,
        timestamp: int = 0,
    ) -> dict[str, Any]:
        task = self._tasks[task_id]
        if (
            not task.started
            or task.cancelled
            or task.supply_report_operation_id != supply_report_operation_id
        ):
            raise ValueError("task is not ready for completion")
        return self._envelope(
            operation_id,
            TASK_COMPLETED,
            timestamp,
            {
                "task_id": task_id,
                "product_code": task.product_code,
                "supply_report_operation_id": supply_report_operation_id,
            },
        )

    def submit_task(self, **kwargs) -> dict[str, Any]:
        """Emit the SPEC task.submit operation while retaining the issued-task helper."""
        envelope = self.issue_task(**kwargs)
        envelope["operation"] = TASK_SUBMIT
        return envelope

    def update_task(
        self,
        *,
        operation_id: str,
        task_id: str,
        requested_sets: int | None = None,
        upper_qty: int | None = None,
        lower_qty: int | None = None,
        timestamp: int = 0,
    ) -> dict[str, Any]:
        task = self._tasks[task_id]
        if task.started or task.cancelled:
            raise ValueError("task is no longer mutable")
        requested_sets, upper_qty, lower_qty = self._normalize_quantities(
            requested_sets, upper_qty, lower_qty
        )
        task.task_version += 1
        task.requested_sets = requested_sets
        task.upper_qty = upper_qty
        task.lower_qty = lower_qty
        return self._envelope(
            operation_id,
            TASK_QUANTITY_UPDATED,
            timestamp,
            {
                "task_id": task_id,
                "task_version": task.task_version,
                "requested_sets": requested_sets,
                "upper_qty": upper_qty,
                "lower_qty": lower_qty,
            },
        )

    def cancel_task(self, *, operation_id: str, task_id: str, timestamp: int = 0) -> dict[str, Any]:
        task = self._tasks[task_id]
        if task.started or task.cancelled:
            raise ValueError("started task cannot be cancelled")
        task.cancelled = True
        return self._envelope(operation_id, TASK_CANCELLED, timestamp, {"task_id": task_id})

    def receive(self, message: dict[str, Any]) -> tuple[int, str, dict[str, Any]]:
        if not isinstance(message, dict):
            return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
        operation_id = message.get("operation_id")
        operation = message.get("operation")
        data = message.get("data")
        if (
            not isinstance(operation_id, str)
            or not operation_id
            or not isinstance(operation, str)
            or not isinstance(data, dict)
        ):
            return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
        try:
            digest = hashlib.sha256(
                json.dumps(
                    {"operation": operation, "data": data},
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    allow_nan=False,
                ).encode()
            ).hexdigest()
        except (TypeError, ValueError):
            return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
        original = self._replies.get(operation_id)
        if original is not None:
            if original[0] != digest:
                return 409, "CONFLICT", {"reason_code": "IDEMPOTENCY_CONFLICT"}
            status, code, response = original[1]
            if status >= 400 or operation == CARTON_VALIDATE:
                return original[1]
            return status, "DUPLICATE", response
        result = self._handle(operation, data, operation_id=operation_id)
        if result[0] != 503:
            self._replies[operation_id] = (digest, result)
        return result

    def _handle(
        self, operation: str, data: dict[str, Any], *, operation_id: str
    ) -> tuple[int, str, dict[str, Any]]:
        if operation == TASK_STARTED:
            task = self._tasks.get(data.get("task_id"))
            target = data.get("execution_target_sets")
            if task is None:
                workline_code = data.get("workline_code")
                product_code = data.get("product_code")
                task_version = data.get("task_version")
                if (
                    not isinstance(data.get("task_id"), str)
                    or not isinstance(workline_code, str)
                    or not workline_code
                    or not isinstance(product_code, str)
                    or not product_code
                    or not isinstance(task_version, int)
                    or isinstance(task_version, bool)
                    or task_version <= 0
                    or not isinstance(target, int)
                    or isinstance(target, bool)
                    or target <= 0
                ):
                    return 409, "CONFLICT", {"reason_code": "OPENING_BINDING_MISMATCH"}
                task = _Task(
                    task_id=data["task_id"],
                    workline_code=workline_code,
                    product_code=product_code,
                    task_version=task_version,
                    requested_sets=target,
                    upper_qty=target,
                    lower_qty=target,
                )
                self._tasks[task.task_id] = task
            if (
                data.get("workline_code") != task.workline_code
                or data.get("product_code") != task.product_code
            ):
                return 409, "CONFLICT", {"reason_code": "OPENING_BINDING_MISMATCH"}
            if (
                task.started
                or task.cancelled
                or data.get("task_version") != task.task_version
                or target != task.requested_sets
            ):
                return 409, "CONFLICT", {"reason_code": "OPENING_BINDING_MISMATCH"}
            task.started = True
            task.execution_target_sets = target
            return 200, "RECORDED", {}
        if operation == CARTON_VALIDATE:
            task = self._tasks.get(data.get("task_id"))
            if (
                task is None
                or not task.started
                or task.cancelled
                or data.get("expected_cover_type") not in {"UPPER", "LOWER"}
                or not isinstance(data.get("carton_id"), str)
                or not data["carton_id"]
                or not isinstance(data.get("barcode"), str)
                or not data["barcode"]
                or (
                    "planned_qty" in data
                    and (
                        not isinstance(data["planned_qty"], int)
                        or isinstance(data["planned_qty"], bool)
                        or data["planned_qty"] <= 0
                    )
                )
            ):
                return 200, "DECIDED", {"decision": "REJECT", "reason_code": "INVALID_DATA"}
            cover = data["expected_cover_type"]
            barcode = data["barcode"]
            if "," in barcode or barcode.startswith("P151-"):
                part, *fields = barcode.split(",")
                parts = {"P151-1531-000.AHF": "UPPER", "P151-1238-000.FHF": "LOWER"}
                quantities = [field[1:] for field in fields if field.startswith("Q")]
                qty = quantities[0] if len(quantities) == 1 else ""
                if (
                    parts.get(part) != cover
                    or not qty.isascii()
                    or not qty.isdecimal()
                    or len(qty) > 19
                    or not 0 < int(qty) < 2**63
                ):
                    return 200, "DECIDED", {"decision": "REJECT", "reason_code": "INVALID_DATA"}
                available = int(qty)
            else:
                available = 22 if cover == "UPPER" else 16
            self._validated[task.task_id, data["carton_id"]] = (cover, available)
            return (
                200,
                "DECIDED",
                {
                    "decision": "ALLOW",
                    "carton_id": data["carton_id"],
                    "product_code": task.product_code,
                    "cover_type": data["expected_cover_type"],
                    "material_code": f"{data['expected_cover_type']}-{task.product_code}",
                    "available_pcs": available,
                },
            )
        if operation == CARTON_OPENED:
            from .request.opening_machine_carton_opened_v1 import CartonOpened

            try:
                fact = CartonOpened.model_validate(data)
            except ValueError:
                return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
            task = self._tasks.get(fact.task_id)
            if (
                not task
                or not task.started
                or task.cancelled
                or fact.product_code != task.product_code
                or self._validated.get((fact.task_id, fact.carton_id))
                != (fact.cover_type, fact.outbound_qty)
                or any(fact.carton_id in other.outbound_cartons for other in self._tasks.values())
            ):
                return 409, "CONFLICT", {"reason_code": "REFERENCE_CONFLICT"}
            task.outbound_cartons[fact.carton_id] = {
                **fact.model_dump(),
                "operation_id": operation_id,
            }
            return 200, "RECORDED", {}
        if operation == REPLENISHMENT:
            return 200, "DECIDED", {"decision": "WAIT", "retry_after_ms": 5000}
        if operation in {CARTON_SUPPLY_REPORT, SUPPLY_REPORT}:
            task = self._tasks.get(data.get("task_id"))
            if task is None or data.get("product_code") != task.product_code:
                return 409, "CONFLICT", {"reason_code": "STATE_CONFLICT"}
            if (
                operation == SUPPLY_REPORT
                and data.get("execution_target_sets") != task.execution_target_sets
            ):
                return 409, "CONFLICT", {"reason_code": "REFERENCE_CONFLICT"}
            sides = ("upper", "lower") if operation == SUPPLY_REPORT else (data.get("cover_type"),)
            if operation == CARTON_SUPPLY_REPORT and sides[0] not in {"UPPER", "LOWER"}:
                return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
            if operation == CARTON_SUPPLY_REPORT:
                if not data.get("carton_id") or not _piece_counts(data):
                    return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
                return 200, "RECORDED", {}
            for side in sides:
                totals = data.get(side)
                if not isinstance(totals, dict) or not _piece_counts(totals):
                    return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
            if not task.started or task.cancelled or task.supply_report_operation_id is not None:
                return 409, "CONFLICT", {"reason_code": "STATE_CONFLICT"}
            if (data["upper"]["drawn_pcs"], data["lower"]["drawn_pcs"]) != (
                task.upper_qty,
                task.lower_qty,
            ):
                return 409, "CONFLICT", {"reason_code": "STATE_CONFLICT"}
            task.supply_report_operation_id = operation_id
            return 200, "RECORDED", {}
        if operation == DISCREPANCY:
            task = self._tasks.get(data.get("task_id"))
            values = (data.get("expected_remaining_pcs"), data.get("observed_remaining_pcs"))
            if task is None or not data.get("carton_id"):
                return 409, "CONFLICT", {"reason_code": "STATE_CONFLICT"}
            if any(
                not isinstance(value, int) or isinstance(value, bool) or value < 0
                for value in values
            ):
                return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
            return 200, "RECORDED", {}
        if operation == STATION_EVENT:
            return 200, "RECORDED", {}
        return 422, "REJECTED", {"reason_code": "UNSUPPORTED_OPERATION"}

    @staticmethod
    def _envelope(
        operation_id: str, operation: str, timestamp: int, data: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "operation_id": operation_id,
            "operation": operation,
            "timestamp": timestamp,
            "data": data,
        }

    @staticmethod
    def _normalize_quantities(
        requested_sets: int | None, upper_qty: int | None, lower_qty: int | None
    ) -> tuple[int, int, int]:
        values = (requested_sets, upper_qty, lower_qty)
        if any(
            value is not None
            and (not isinstance(value, int) or isinstance(value, bool) or value <= 0)
            for value in values
        ):
            raise ValueError("quantities must be positive integers")
        if requested_sets is None:
            if upper_qty is None or lower_qty is None:
                raise ValueError("requested_sets or both upper_qty and lower_qty are required")
            requested_sets = max(upper_qty, lower_qty)
        upper_qty = requested_sets if upper_qty is None else upper_qty
        lower_qty = requested_sets if lower_qty is None else lower_qty
        return requested_sets, upper_qty, lower_qty
