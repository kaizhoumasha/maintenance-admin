"""Small stateful WMS peer used by opening-machine integration tests."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

TASK_ISSUED = "opening_machine.task.issued@v1"
TASK_QUANTITY_UPDATED = "opening_machine.task.quantity_updated@v1"
TASK_CANCELLED = "opening_machine.task.cancelled@v1"
TASK_STARTED = "opening_machine.task.started@v1"
STATION_EVENT = "opening_machine.station.event_report@v1"
REPLENISHMENT = "opening_machine.pallet.replenishment@v1"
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
    started: bool = False
    cancelled: bool = False
    execution_target_sets: int | None = None


@dataclass
class OpeningMachineWmsMock:
    """Deterministic WMS behavior for the reviewed MVP contract.

    The mock keeps state in memory and is intentionally outside the formal catalog.
    """

    workline_code: str
    product_code: str
    _tasks: dict[str, _Task] = field(default_factory=dict)
    _replies: dict[str, tuple[str, tuple[int, str, dict[str, Any]]]] = field(default_factory=dict)

    def issue_task(
        self,
        *,
        operation_id: str,
        task_id: str,
        requested_sets: int,
        task_version: int = 1,
        dispatch_sequence: int = 1,
        timestamp: int = 0,
    ) -> dict[str, Any]:
        if (
            not isinstance(requested_sets, int)
            or isinstance(requested_sets, bool)
            or requested_sets <= 0
        ):
            raise ValueError("requested_sets must be a positive integer")
        self._tasks[task_id] = _Task(
            task_id, self.workline_code, self.product_code, task_version, requested_sets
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
        if not task.started or task.cancelled:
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

    def update_task(
        self, *, operation_id: str, task_id: str, requested_sets: int, timestamp: int = 0
    ) -> dict[str, Any]:
        task = self._tasks[task_id]
        if (
            task.started
            or task.cancelled
            or not isinstance(requested_sets, int)
            or isinstance(requested_sets, bool)
            or requested_sets <= 0
        ):
            raise ValueError("task is no longer mutable")
        task.task_version += 1
        task.requested_sets = requested_sets
        return self._envelope(
            operation_id,
            TASK_QUANTITY_UPDATED,
            timestamp,
            {
                "task_id": task_id,
                "task_version": task.task_version,
                "requested_sets": requested_sets,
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
            return status, "DUPLICATE", response
        result = self._handle(operation, data)
        if result[0] != 503:
            self._replies[operation_id] = (digest, result)
        return result

    def _handle(self, operation: str, data: dict[str, Any]) -> tuple[int, str, dict[str, Any]]:
        if operation == TASK_STARTED:
            task = self._tasks.get(data.get("task_id"))
            target = data.get("execution_target_sets")
            if (
                task is None
                or data.get("workline_code") != self.workline_code
                or data.get("product_code") != self.product_code
            ):
                return 409, "CONFLICT", {"reason_code": "OPENING_BINDING_MISMATCH"}
            if (
                task.started
                or task.cancelled
                or data.get("task_version") != task.task_version
                or target != task.requested_sets + task.requested_sets % 2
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
            ):
                return 200, "DECIDED", {"decision": "REJECT", "reason_code": "INVALID_DATA"}
            return (
                200,
                "DECIDED",
                {
                    "decision": "ALLOW",
                    "carton_id": data["carton_id"],
                    "product_code": self.product_code,
                    "cover_type": data["expected_cover_type"],
                    "material_code": f"{data['expected_cover_type']}-{self.product_code}",
                    "available_pcs": 22 if data["expected_cover_type"] == "UPPER" else 16,
                },
            )
        if operation == REPLENISHMENT:
            return 200, "DECIDED", {"decision": "WAIT", "retry_after_ms": 5000}
        if operation in {CARTON_SUPPLY_REPORT, SUPPLY_REPORT}:
            task = self._tasks.get(data.get("task_id"))
            if task is None or data.get("product_code") != self.product_code:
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
                if not data.get("carton_id"):
                    return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
                totals = data
                drawn, success, ng = (
                    totals.get(key) for key in ("drawn_pcs", "success_pcs", "ng_pcs")
                )
                if (
                    any(
                        not isinstance(value, int) or isinstance(value, bool) or value < 0
                        for value in (drawn, success, ng)
                    )
                    or drawn != success + ng
                ):
                    return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
                return 200, "RECORDED", {}
            for side in sides:
                totals = data.get(side)
                if not isinstance(totals, dict):
                    return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
                drawn, success, ng = (
                    totals.get(key) for key in ("drawn_pcs", "success_pcs", "ng_pcs")
                )
                if (
                    any(
                        not isinstance(value, int) or isinstance(value, bool) or value < 0
                        for value in (drawn, success, ng)
                    )
                    or drawn != success + ng
                ):
                    return 422, "REJECTED", {"reason_code": "INVALID_DATA"}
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
