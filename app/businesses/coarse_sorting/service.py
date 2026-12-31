"""Accept scan facts and advance their original validation and conveyor command."""

import logging
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy import JSON, Table, and_, func, literal, or_, select
from sqlalchemy.exc import DBAPIError

from app.businesses._components.rack_dispatch.service import RackDispatch
from app.businesses._shared.exception_notify import ExceptionNotifyResult
from app.businesses.runtime import Capabilities, require_runtime
from app.core.identifiers import uuid7
from app.core.strict_json import canonical_digest
from app.diagnostics import log_exception
from app.integrations.ecs_callback.binding import DeviceBinding
from app.integrations.ecs_callback.registry import EcsEventContext
from app.integrations.ecs_command import CommandOwner
from app.integrations.ecs_command.contracts import ResultEnvelope
from app.integrations.wms_request import RequestPayload
from app.models import Device, WorkLine
from app.reliable.lifecycle import EvidencePersistenceError, database_failure_code
from app.services.workline_service import business_configuration_issue, read_workline

from .continuation import notify_for_command, notify_for_validation
from .contracts import (
    ALLOCATE,
    REPORT,
    VALIDATE,
    Allocated,
    Depart,
    Replace,
    Replenish,
    ScanCompletedData,
    ValidateBindDecision,
    Wait,
    allocation_decision,
)
from .definition import DEFINITION
from .ecs_command import MoveForward, MoveToNg, MoveToNgResult, PutToBin, PutToBinResult

logger = logging.getLogger(__name__)
OWNER = CommandOwner("coarse_sorting")
DIRECT_PUT_STATES = ("AWAITING_ALLOCATION", "AWAITING_RACK", "AWAITING_PUT", "AWAITING_REPORT")
WAIT_INTERVAL = timedelta(milliseconds=5000)


@dataclass(frozen=True)
class DirectPutContracts:
    allocate: type[RequestPayload]
    report: type[RequestPayload]


@dataclass(frozen=True)
class CoarseSortingService:
    scan_table: Table
    capabilities: Capabilities
    validate_bind: type[RequestPayload]
    action_table: Table | None = None
    direct_put_contracts: DirectPutContracts | None = None
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ng_locations: Mapping[str, str] | None = None
    preparation_table: Table | None = None
    rack_dispatch: RackDispatch | None = None

    @property
    def direct_put(self) -> bool:
        return self.direct_put_contracts is not None

    @property
    def components(self):
        return {"rack_dispatch": self.rack_dispatch} if self.rack_dispatch else {}

    async def accept_scan(self, ctx: EcsEventContext, payload: ScanCompletedData) -> None:
        from app.integrations.history import link_receipt

        async def reference(identity):
            await link_receipt(
                ctx.session,
                receipt_id=ctx.receipt_id,
                reference_kind="BUSINESS_TASK",
                namespace="coarse_sorting",
                value=identity,
                relation_role="SCAN_ACCEPTANCE",
                at=self.clock(),
            )

        table = self.scan_table
        original = await ctx.session.scalar(
            select(table.c.id).where(table.c.event_digest == ctx.digest)
        )
        if original is not None:
            await reference(original)
            return

        binding = ctx.binding
        if binding.device_role != "INPUT_ARM":
            ctx.note("DEVICE_ROLE_MISMATCH")
            return
        runtime = require_runtime(ctx)
        issue = await business_configuration_issue(
            ctx.session,
            binding,
            "coarse_sorting",
            definition_lookup=runtime.definitions.__getitem__,
        )
        if issue:
            ctx.note(issue)
            return
        line = await read_workline(ctx.session, binding.work_line_id)
        scan_id = str(uuid7())
        scan_payload = {
            "barcode": payload.barcode,
            "reel_diameter": payload.size_inch,
            "reel_thickness": payload.thickness_mm,
        }
        await ctx.session.execute(
            table.insert().values(
                id=scan_id,
                event_digest=ctx.digest,
                receipt_id=ctx.receipt_id,
                work_line_id=binding.work_line_id,
                workline_code=line.line_code,
                device_id=binding.device_id,
                device_code=binding.device_code,
                device_role=binding.device_role,
                device_version=binding.device_version,
                work_line_version=binding.work_line_version,
                binding_revision=binding.revision,
                timestamp=ctx.timestamp,
                payload=scan_payload,
                received_at=datetime.now(UTC),
                pending=True,
                wait_reason="AWAITING_VALIDATION_STAGE",
            )
        )

        await reference(scan_id)

    async def advance(self, scan_id: str) -> str:
        """Retry serialization failures as whole transactions on fresh sessions."""
        for attempt in range(3):
            try:
                async with self.capabilities.session_factory() as session, session.begin():
                    if session.get_bind().dialect.name == "postgresql":
                        await session.connection(
                            execution_options={
                                "isolation_level": "SERIALIZABLE"
                                if self.direct_put or self.ng_locations is not None
                                else "REPEATABLE READ"
                            }
                        )
                    return await self._advance(session, scan_id)
            except (DBAPIError, EvidencePersistenceError) as error:
                if database_failure_code(error) != "40001" or attempt == 2:
                    raise

    async def _advance(self, session, scan_id):
        table = self.scan_table
        query = select(table).where(table.c.id == scan_id)
        located = (await session.execute(query)).mappings().one_or_none()
        if located is None:
            return "NOT_FOUND"
        line = await session.scalar(
            select(WorkLine).where(WorkLine.id == located["work_line_id"]).with_for_update()
        )
        conveyor_code = located["conveyor_device_code"] or (
            line.device_bindings.get("CONVEYOR") if line else None
        )
        output_code = line.device_bindings.get("OUTPUT_ARM") if line and self.direct_put else None
        devices = list(
            await session.scalars(
                select(Device)
                .where(
                    or_(
                        Device.id == located["device_id"],
                        Device.id == located["conveyor_device_id"],
                        Device.device_code == conveyor_code,
                        Device.device_code == output_code if output_code else False,
                    )
                )
                .order_by(Device.id)
                .with_for_update()
            )
        )
        if self.preparation_table is not None:
            await self._lock_point(session, located["work_line_id"])
        row = (await session.execute(query.with_for_update())).mappings().one()

        async def save(reason, **values):
            values = {key: value for key, value in values.items() if row[key] != value}
            if values or row["wait_reason"] != reason:
                await session.execute(
                    table.update()
                    .where(table.c.id == scan_id)
                    .values(wait_reason=reason, updated_at=self.clock(), **values)
                )
            return reason

        if not row["pending"]:
            return row["wait_reason"]
        known_ng = (
            row["state"] == "AWAITING_NG"
            or row["wait_reason"] == "AWAITING_NG_STAGE"
            or row["ng_reason_code"] is not None
            or (row["validation_response"] or {}).get("response_data", {}).get("result") == "NG"
        )
        if known_ng and self.ng_locations is None:
            return row["wait_reason"]
        if not self.direct_put and row["state"] in DIRECT_PUT_STATES:
            return row["wait_reason"]
        if row["state"] == "AWAITING_RACK" and self.preparation_table is None:
            return row["wait_reason"]
        actions = await self._lock_actions(session, row)
        action = actions.get(row["current_action_id"])
        report_started = (
            self.direct_put
            and row["state"] in ("AWAITING_PUT", "AWAITING_REPORT")
            and action
            and action["kind"] == "REPORT_COMPLETION"
        )
        input_arm = next((d for d in devices if d.id == row["device_id"]), None)
        if known_ng:
            if action and action["kind"] == "MOVE_TO_NG":
                return await self._advance_ng_result(session, row, action, save)
            return await self._resume_ng_validation(session, row, action, line, input_arm, save)
        if report_started:
            return await self._advance_report(session, row, action, actions, save)
        if self.direct_put and row["state"] in ("AWAITING_PUT", "AWAITING_REPORT"):
            return await self._advance_put(session, row, action, actions, save)

        if not row["command_code"] and (
            row["state"] in {"AWAITING_MOVE", "AWAITING_ALLOCATION"}
            or row["binding_id"] is not None
            or row["move_result"] is not None
        ):
            return await save("MOVE_RECONCILIATION_REQUIRED", state="AWAITING_MOVE")
        issue, conveyor = await self._configuration_issue(
            session,
            row,
            line,
            devices,
            conveyor_code,
            first_allocation=(
                self.direct_put
                and row["command_code"] is not None
                and row["rack_binding_version"] is None
            ),
        )
        output = next((d for d in devices if d.device_code == output_code), None)
        if self.preparation_table is not None and row["state"] == "AWAITING_RACK":
            if issue:
                return await save(issue)
            return await self._resume_rack(session, row, action, line, output, save)
        if self.direct_put and row["state"] == "AWAITING_ALLOCATION":
            if action and action["kind"] == "ALLOCATE_STORAGE":
                return await self._advance_allocation(
                    session, row, action, line, output, issue, save
                )
        if issue and not (
            (self.direct_put and (row["command_code"] or row["validation_operation_id"]))
            or (
                self.ng_locations is not None
                and row["command_code"] is None
                and row["validation_operation_id"] is not None
            )
        ):
            return await save(issue)
        if row["command_code"] is not None:
            command = await self.capabilities.ecs.get_command(
                session, owner=OWNER, command_code=row["command_code"]
            )
            observed = asdict(command) if command else None
            if observed is None and self.direct_put and row["state"] == "AWAITING_ALLOCATION":
                observed = row["move_result"]
            if observed is None:
                return await save("MOVE_RECONCILIATION_REQUIRED")
            result = observed.get("result")
            if result is not None:
                if action and action["kind"] == "MOVE_FORWARD":
                    await self._consume(session, action, self._ecs_evidence(observed))
                if (
                    isinstance(result, dict)
                    and result.get("result") == "FAILED"
                    and self.ng_locations is not None
                    and row["binding_id"]
                ):
                    return await self._stop_failed_move(
                        session,
                        row,
                        action,
                        save,
                        observed,
                    )
                if self._move_complete(observed, row):
                    if self.direct_put:
                        if (
                            action is None
                            or action["kind"] != "MOVE_FORWARD"
                            or action["command_owner"] != OWNER.domain
                            or action["command_code"] != row["command_code"]
                            or action["device_code"] != row["conveyor_device_code"]
                            or action["call_key"] != f"{scan_id}:MOVE_FORWARD"
                        ):
                            return await save("MOVE_RECONCILIATION_REQUIRED", move_result=observed)
                        if issue:
                            return await save(issue, move_result=observed)
                        if action["resource_snapshot"] != self._device_snapshot(
                            conveyor, row["work_line_version"], "CONVEYOR"
                        ):
                            return await save("MOVE_RECONCILIATION_REQUIRED", move_result=observed)
                        return await self._allocate(
                            session, row, action, line, output, save, move_result=observed
                        )
                    return await save(
                        "AWAITING_ALLOCATION_STAGE",
                        state="AWAITING_ALLOCATION",
                        move_result=observed,
                    )
                return await save("MOVE_RECONCILIATION_REQUIRED", move_result=observed)
            if observed["status"] in {
                "RECONCILING",
                "REJECTED",
                "EXPIRED",
                "FAILED",
            }:
                return await save("MOVE_RECONCILIATION_REQUIRED")
            return await save("AWAITING_MOVE_RESULT")
        if row["validation_operation_id"] is None:
            if row["wait_reason"] in {
                "AWAITING_VALIDATION_RESULT",
                "VALIDATION_RECONCILIATION_REQUIRED",
            } or any(
                row[key] is not None
                for key in (
                    "validation_message_id",
                    "validation_response",
                    "binding_id",
                    "current_action_id",
                )
            ):
                return await save("VALIDATION_RECONCILIATION_REQUIRED")
            payload = row["payload"]
            operation_id = str(uuid7())
            model = self.validate_bind(
                workline_code=row["workline_code"],
                barcode=payload["barcode"],
                reel_diameter=payload["reel_diameter"],
                reel_thickness=payload["reel_thickness"],
            )
            reference = await self.capabilities.wms.send(
                session,
                model,
                operation_id=operation_id,
            )
            action_id = await self._insert_action(
                session,
                row,
                "VALIDATE_BIND",
                model.model_dump(),
                operation=VALIDATE,
                operation_id=operation_id,
                message_id=reference.message_id,
            )
            return await save(
                "AWAITING_VALIDATION_RESULT",
                current_action_id=action_id,
                validation_operation_id=operation_id,
                validation_message_id=reference.message_id,
                conveyor_device_id=conveyor.id,
                conveyor_device_code=conveyor.device_code,
                conveyor_device_version=conveyor.version,
            )
        if row["validation_message_id"] is None:
            return await save("VALIDATION_RECONCILIATION_REQUIRED")
        result = await self.capabilities.wms.get_result(
            session,
            message_id=row["validation_message_id"],
            operation=VALIDATE,
            operation_id=row["validation_operation_id"],
        )
        if not self._valid_response(result, "DECIDED"):
            return await save(self._request_wait_reason(result, "VALIDATION"))
        try:
            decision = ValidateBindDecision.model_validate(result.response_data)
        except ValidationError:
            return await save(
                "VALIDATION_RECONCILIATION_REQUIRED", validation_response=asdict(result)
            )
        if decision.result == "NG":
            evidence = self._wms_evidence(result)
            if self.ng_locations is not None:
                try:
                    async with session.begin_nested():
                        await self._notify_exception(
                            session,
                            row,
                            action,
                            row["device_code"],
                            notify_for_validation(result, decision.reason_code),
                        )
                except Exception as error:
                    log_exception(
                        logger,
                        "Coarse sorting exception notification was not persisted",
                        error,
                        component="coarse_sorting",
                        phase="exception_notify",
                        context={"request_id": row["id"]},
                    )
                return await self._register_ng(
                    session,
                    row,
                    action,
                    line,
                    input_arm,
                    evidence,
                    save,
                    validation_response=asdict(result),
                )
            if action and action["kind"] == "VALIDATE_BIND":
                await self._consume(session, action, evidence)
            return await save(
                "AWAITING_NG_STAGE",
                state="AWAITING_NG",
                validation_response=asdict(result),
                ng_reason_code=decision.reason_code,
            )
        if action and action["kind"] == "VALIDATE_BIND":
            await self._consume(session, action, self._wms_evidence(result))
        if issue:
            return await save(issue, validation_response=asdict(result))
        model = MoveForward(barcode=row["payload"]["barcode"])
        call_key = f"{scan_id}:MOVE_FORWARD"
        command = await self.capabilities.ecs.create(
            session,
            owner=OWNER,
            call_key=call_key,
            device_code=conveyor.device_code,
            timeout_ms=30000,
            command=model,
        )
        action_id = await self._insert_action(
            session,
            row,
            "MOVE_FORWARD",
            model.model_dump(),
            predecessor=action,
            command_owner=OWNER.domain,
            call_key=call_key,
            command_code=command.command_code,
            device_code=conveyor.device_code,
            resource_snapshot=self._device_snapshot(conveyor, row["work_line_version"], "CONVEYOR"),
        )
        return await save(
            "AWAITING_MOVE_RESULT",
            state="AWAITING_MOVE",
            current_action_id=action_id,
            validation_response=asdict(result),
            binding_id=decision.binding_id,
            command_code=command.command_code,
        )

    async def _configuration_issue(
        self, session, row, line, devices, conveyor_code, *, first_allocation=False
    ):
        device = next((d for d in devices if d.id == row["device_id"]), None)
        conveyor = next((d for d in devices if d.device_code == conveyor_code), None)
        version = row["rack_binding_version"] or row["work_line_version"]
        binding = self._input_binding(row, line, device)
        if (
            binding is None
            or conveyor is None
            or (not first_allocation and line.version != version)
            or (
                first_allocation
                and (
                    line.version < version
                    or row["conveyor_device_id"] is None
                    or row["conveyor_device_version"] is None
                )
            )
            or conveyor.work_line_id != line.id
            or line.device_bindings.get("CONVEYOR") != conveyor.device_code
            or (
                row["conveyor_device_id"] is not None
                and (
                    conveyor.id != row["conveyor_device_id"]
                    or conveyor.version != row["conveyor_device_version"]
                )
            )
        ):
            return "ORIGINAL_BINDING_CHANGED", None
        if self.direct_put and not line.is_enabled:
            return "WORKLINE_DISABLED", None
        issue = await business_configuration_issue(
            session, binding, "coarse_sorting", definition_lookup=lambda _: DEFINITION
        )
        return issue, conveyor

    @staticmethod
    def _input_binding(row, line, device):
        if (
            line is None
            or device is None
            or line.line_code != row["workline_code"]
            or row["device_role"] != "INPUT_ARM"
            or device.version != row["device_version"]
            or device.device_code != row["device_code"]
            or device.work_line_id != line.id
            or line.device_bindings.get("INPUT_ARM") != device.device_code
        ):
            return None
        binding = DeviceBinding(
            device_id=device.id,
            device_code=device.device_code,
            device_version=device.version,
            work_line_id=line.id,
            work_line_version=line.version,
            device_role="INPUT_ARM",
            device_bindings=line.device_bindings,
            position_bindings=line.position_bindings,
        )
        original = replace(binding, work_line_version=row["work_line_version"])
        if original.revision != row["binding_revision"]:
            return None
        return binding

    @staticmethod
    def _move_complete(command, row):
        if not command or not isinstance(result := command.get("result"), dict):
            return False
        data = result.get("data")
        return (
            command.get("command_code") == row["command_code"]
            and command.get("task_type") == "MOVE_FORWARD"
            and command.get("device_code") == row["conveyor_device_code"]
            and command.get("status") == "SUCCEEDED"
            and result.get("command_code") == row["command_code"]
            and result.get("device_code") == row["conveyor_device_code"]
            and result.get("result") == "SUCCESS"
            and type(result.get("finish_time")) is int
            and 0 <= result["finish_time"] <= 2**63 - 1
            and isinstance(data, dict)
            and type(data.get("actual_qty")) is int
            and data["actual_qty"] == 1
        )

    @staticmethod
    def _device_snapshot(device, work_line_version, role):
        return {
            "device_id": device.id,
            "device_code": device.device_code,
            "device_version": device.version,
            "role": role,
            "work_line_version": work_line_version,
        }

    async def _lock_actions(self, session, row):
        table = self.action_table
        if table is None or row["current_action_id"] is None:
            return {}
        ids = [row["current_action_id"], row["allocation_action_id"]]
        identified = table.c.id.in_(ids)
        if row["state"] in ("AWAITING_PUT", "AWAITING_REPORT"):
            predecessor = (
                select(table.c.predecessor_action_id)
                .where(table.c.id == row["current_action_id"], table.c.kind == "REPORT_COMPLETION")
                .scalar_subquery()
            )
            identified = or_(identified, table.c.id == predecessor)
        result = await session.execute(
            select(table)
            .where(table.c.job_id == row["id"], identified)
            .order_by(table.c.id)
            .with_for_update()
        )
        return {action["id"]: action for action in result.mappings()}

    async def _insert_action(
        self,
        session,
        row,
        kind,
        request_data,
        *,
        predecessor=None,
        action_id=None,
        round_no=1,
        **references,
    ):
        table = self.action_table
        if table is None:
            return None
        action_id = action_id or str(uuid7())
        values = dict(
            id=action_id,
            job_id=row["id"],
            kind=kind,
            round_no=round_no,
            predecessor_action_id=predecessor["id"] if predecessor else None,
            request_data=request_data,
            evidence_history=[],
            created_at=self.clock(),
            **references,
        )
        await session.execute(table.insert().values(**values))
        from app.integrations.history import SourceRef, link_source

        source = (
            SourceRef("WMS_MESSAGE", str(references["message_id"]))
            if references.get("message_id")
            else SourceRef("ECS_COMMAND", references["command_code"])
            if references.get("command_code")
            else None
        )
        if source is not None:
            for kind, namespace, value, role in (
                ("BUSINESS_ACTION", "coarse_sorting", action_id, "ORIGINAL_INTENT"),
                ("BUSINESS_TASK", "coarse_sorting", row["id"], "OWNER"),
                ("WORKLINE", "id", str(row["work_line_id"]), "OWNER"),
            ):
                await link_source(
                    session,
                    source=source,
                    owner_domain="coarse_sorting",
                    reference_kind=kind,
                    namespace=namespace,
                    value=value,
                    relation_role=role,
                    at=self.clock(),
                )
        return action_id

    async def _consume(self, session, action, evidence):
        history = action["evidence_history"]
        evidence = {key: value for key, value in evidence.items() if key != "consumed_at"}
        if any(
            {k: v for k, v in prior.items() if k != "consumed_at"} == evidence for prior in history
        ):
            return
        from app.integrations.history import SourceRef, record_consumption

        source = None
        if evidence.get("command_code"):
            source = SourceRef("ECS_COMMAND", evidence["command_code"], evidence.get("digest"))
        elif evidence.get("transport_task_id"):
            source = SourceRef(
                "TRANSPORT_TASK", evidence["transport_task_id"], evidence.get("outcome_revision")
            )
        elif action.get("transport_task_id") and evidence.get("acceptance_basis"):
            source = SourceRef("TRANSPORT_TASK", action["transport_task_id"])
        elif action.get("message_id"):
            source = SourceRef("WMS_MESSAGE", str(action["message_id"]))
        now = self.clock()
        if source is not None:
            await record_consumption(
                session,
                owner_domain="coarse_sorting",
                action_id=action["id"],
                source=source,
                consumed_at=now,
            )
        table = self.action_table
        await session.execute(
            table.update()
            .where(table.c.id == action["id"])
            .values(
                evidence_history=[*history, {**evidence, "consumed_at": now.isoformat()}],
                last_consumed_at=now,
            )
        )

    @staticmethod
    def _ecs_evidence(command):
        return {
            "command_code": command["command_code"],
            "digest": canonical_digest(command["result"]),
            "data": command["result"],
        }

    @staticmethod
    def _wms_evidence(result):
        evidence = {
            "operation_id": result.operation_id,
            "code": result.response_code,
            "timestamp": result.response_timestamp,
            "data": result.response_data,
        }
        if result.operation == VALIDATE and result.response_data.get("result") == "NG":
            evidence.update(operation=result.operation, message_id=result.message_id)
        return evidence

    async def _send_request(self, session, row, predecessor, kind, operation, model, **values):
        operation_id = str(uuid7())
        reference = await self.capabilities.wms.send(session, model, operation_id=operation_id)
        return await self._insert_action(
            session,
            row,
            kind,
            model.model_dump(),
            predecessor=predecessor,
            operation=operation,
            operation_id=operation_id,
            message_id=reference.message_id,
            **values,
        )

    async def _read_request(self, session, action):
        return await self.capabilities.wms.get_result(
            session,
            message_id=action["message_id"],
            operation=action["operation"],
            operation_id=action["operation_id"],
        )

    @staticmethod
    def _request_wait_reason(result, phase):
        if (
            result.availability == "FOUND"
            and not result.delivery_terminal
            and not result.delivery_uncertain
        ):
            return f"AWAITING_{phase}_RESULT"
        return f"{phase}_RECONCILIATION_REQUIRED"

    @staticmethod
    def _valid_response(result, *codes):
        return (
            result.availability == "FOUND"
            and result.response_state == "VALID"
            and result.http_status == 200
            and result.response_code in codes
        )

    async def _resume_ng_validation(self, session, row, action, line, input_arm, save):
        if not action or action["kind"] != "VALIDATE_BIND" or not row["validation_message_id"]:
            return await save("NG_RECONCILIATION_REQUIRED")
        result = await self.capabilities.wms.get_result(
            session,
            message_id=row["validation_message_id"],
            operation=VALIDATE,
            operation_id=row["validation_operation_id"],
        )
        if self._valid_response(result, "DECIDED"):
            return await self._register_ng(
                session,
                row,
                action,
                line,
                input_arm,
                self._wms_evidence(result),
                save,
                validation_response=asdict(result),
            )
        if result.availability != "NOT_FOUND":
            return await save("NG_RECONCILIATION_REQUIRED")
        evidence = self._retained_validation_evidence(row, action)
        if evidence is None:
            return await save("NG_RECONCILIATION_REQUIRED")
        return await self._register_ng(session, row, action, line, input_arm, evidence, save)

    @staticmethod
    def _retained_validation_evidence(row, action):
        saved = row["validation_response"]
        if saved is None:
            history = action["evidence_history"]
            return history[-1] if history else None
        # A backfilled action cannot confer provenance the original snapshot lacks.
        if not (
            isinstance(saved, dict)
            and saved.get("availability") == "FOUND"
            and saved.get("operation") == VALIDATE
            and saved.get("operation_id") == row["validation_operation_id"]
            and saved.get("message_id") == row["validation_message_id"]
            and saved.get("response_state") == "VALID"
            and saved.get("http_status") == 200
            and saved.get("response_code") == "DECIDED"
        ):
            return None
        return {
            "operation": saved["operation"],
            "operation_id": saved["operation_id"],
            "message_id": saved["message_id"],
            "code": saved["response_code"],
            "timestamp": saved.get("response_timestamp"),
            "data": saved.get("response_data"),
        }

    async def _notify_exception(self, session, row, predecessor, device_code, model):
        if not device_code or self.action_table is None:
            return None
        existing = await session.scalar(
            select(self.action_table.c.id).where(
                self.action_table.c.job_id == row["id"],
                self.action_table.c.kind == "EXCEPTION_NOTIFY",
            )
        )
        if existing is not None:
            return existing
        call_key = f"{row['id']}:EXCEPTION_NOTIFY:{model.exception_code}"
        command = await self.capabilities.ecs.create(
            session,
            owner=OWNER,
            call_key=call_key,
            device_code=device_code,
            timeout_ms=0,
            command=model,
        )
        return await self._insert_action(
            session,
            row,
            "EXCEPTION_NOTIFY",
            model.model_dump(),
            predecessor=predecessor,
            command_owner=OWNER.domain,
            call_key=call_key,
            command_code=command.command_code,
            device_code=device_code,
        )

    async def _exception_cleared(self, session, row):
        if self.action_table is None:
            return False
        action = (
            (
                await session.execute(
                    select(self.action_table)
                    .where(
                        self.action_table.c.job_id == row["id"],
                        self.action_table.c.kind == "EXCEPTION_NOTIFY",
                    )
                    .order_by(self.action_table.c.created_at.desc(), self.action_table.c.id.desc())
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )
        if action is None:
            return False
        command = await self.capabilities.ecs.get_command(
            session, owner=OWNER, command_code=action["command_code"]
        )
        if command is None or command.result is None or command.result.get("result") != "SUCCESS":
            return False
        try:
            resolution = ExceptionNotifyResult.model_validate(command.result.get("data"))
        except ValidationError:
            return False
        if resolution.resolution != "CLEARED":
            return False
        await self._consume(session, action, self._ecs_evidence(asdict(command)))
        return True

    async def _ensure_exception_notify(self, session, row, predecessor, device_code, model):
        if await self._exception_cleared(session, row):
            return True
        try:
            async with session.begin_nested():
                await self._notify_exception(session, row, predecessor, device_code, model)
        except Exception as error:
            log_exception(
                logger,
                "Coarse sorting exception notification was not persisted",
                error,
                component="coarse_sorting",
                phase="exception_notify",
                context={"request_id": row["id"]},
            )
        return False

    async def _divert_failed_move(
        self,
        session,
        row,
        action,
        line,
        input_arm,
        save,
        device_code,
        *,
        reason_code="MOVE_FAILED",
        notify_model=None,
        **saved,
    ):
        issue = await self._ng_configuration_issue(session, row, line, input_arm)
        if issue:
            return await save(issue)
        location = line.position_bindings.get("NG_COMPLETION")
        if not location:
            return await save("NG_PLATFORM_CONFIGURATION_REQUIRED")
        action_id = str(uuid7())
        call_key = action_id
        model = MoveToNg(barcode=row["payload"]["barcode"], reason_code=reason_code)
        command = await self.capabilities.ecs.create(
            session,
            owner=OWNER,
            call_key=call_key,
            device_code=input_arm.device_code,
            timeout_ms=30000,
            command=model,
        )
        await self._insert_action(
            session,
            row,
            "MOVE_TO_NG",
            model.model_dump(),
            predecessor=action,
            action_id=action_id,
            command_owner=OWNER.domain,
            call_key=call_key,
            command_code=command.command_code,
            device_code=input_arm.device_code,
            resource_snapshot={
                **self._device_snapshot(input_arm, line.version, "INPUT_ARM"),
                "completion_location": location,
            },
        )
        reason = await save(
            "AWAITING_NG_RESULT",
            state="AWAITING_NG",
            current_action_id=action_id,
            binding_id=None,
            ng_reason_code=reason_code,
            **saved,
        )
        if notify_model is not None:
            try:
                async with session.begin_nested():
                    await self._notify_exception(
                        session,
                        row,
                        {"id": action_id},
                        device_code,
                        notify_model,
                    )
            except Exception as error:
                log_exception(
                    logger,
                    "Coarse sorting exception notification was not persisted",
                    error,
                    component="coarse_sorting",
                    phase="exception_notify",
                    context={"request_id": row["id"]},
                )
        return reason

    async def _stop_failed_move(self, session, row, action, save, observed):
        if await self._ensure_exception_notify(
            session,
            row,
            action,
            row["conveyor_device_code"],
            notify_for_command(observed, exception_code="MOVE_FAILED"),
        ):
            return await save("MANUAL_CLEARED", pending=False, move_result=observed)
        reason = await save("MOVE_RECONCILIATION_REQUIRED", move_result=observed)
        try:
            async with session.begin_nested():
                await self._notify_exception(
                    session,
                    row,
                    action,
                    row["conveyor_device_code"],
                    notify_for_command(observed, exception_code="MOVE_FAILED"),
                )
        except Exception as error:
            log_exception(
                logger,
                "Coarse sorting exception notification was not persisted",
                error,
                component="coarse_sorting",
                phase="exception_notify",
                context={"request_id": row["id"]},
            )
        return reason

    async def _register_ng(self, session, row, action, line, input_arm, evidence, save, **values):
        scan_facts = dict(row["payload"])
        if (
            not action
            or action["kind"] != "VALIDATE_BIND"
            or action["operation"] != VALIDATE
            or action["operation_id"] != row["validation_operation_id"]
            or action["message_id"] != row["validation_message_id"]
            or action["request_data"] != {"workline_code": row["workline_code"], **scan_facts}
            or evidence.get("operation") != action["operation"]
            or evidence.get("operation_id") != action["operation_id"]
            or evidence.get("message_id") != action["message_id"]
            or evidence.get("code") != "DECIDED"
            or type(evidence.get("timestamp")) is not int
            or row["binding_id"] is not None
            or row["command_code"] is not None
        ):
            return await save("NG_RECONCILIATION_REQUIRED")
        try:
            decision = ValidateBindDecision.model_validate(evidence.get("data"))
        except ValidationError:
            return await save("NG_RECONCILIATION_REQUIRED")
        if decision.result != "NG" or row["ng_reason_code"] not in (None, decision.reason_code):
            return await save("NG_RECONCILIATION_REQUIRED")
        history = action["evidence_history"]
        if any(entry.get("data") != evidence["data"] for entry in history):
            return await save("NG_RECONCILIATION_REQUIRED")
        if not history:
            await self._consume(session, action, evidence)
        values["ng_reason_code"] = decision.reason_code

        issue = await self._ng_configuration_issue(session, row, line, input_arm)
        if issue:
            return await save(issue, **values)
        location = line.position_bindings.get("NG_COMPLETION")
        if not location:
            return await save("NG_PLATFORM_CONFIGURATION_REQUIRED", **values)
        try:
            model = MoveToNg(barcode=row["payload"]["barcode"], reason_code=decision.reason_code)
        except ValidationError:
            return await save("NG_RECONCILIATION_REQUIRED", **values)
        action_id = str(uuid7())
        command = await self.capabilities.ecs.create(
            session,
            owner=OWNER,
            call_key=action_id,
            device_code=input_arm.device_code,
            timeout_ms=30000,
            command=model,
        )
        await self._insert_action(
            session,
            row,
            "MOVE_TO_NG",
            model.model_dump(),
            predecessor=action,
            action_id=action_id,
            command_owner=OWNER.domain,
            call_key=action_id,
            command_code=command.command_code,
            device_code=input_arm.device_code,
            resource_snapshot={
                **self._device_snapshot(input_arm, line.version, "INPUT_ARM"),
                "completion_location": location,
            },
        )
        return await save(
            "AWAITING_NG_RESULT", state="AWAITING_NG", current_action_id=action_id, **values
        )

    async def _ng_configuration_issue(self, session, row, line, input_arm):
        binding = self._input_binding(row, line, input_arm)
        if (
            binding is None
            or binding.work_line_version != row["work_line_version"]
            or list(binding.device_bindings.values()).count(binding.device_code) != 1
        ):
            return "ORIGINAL_BINDING_CHANGED"
        if not line.is_enabled:
            return "WORKLINE_DISABLED"
        return await business_configuration_issue(
            session,
            binding,
            OWNER.domain,
            definition_lookup=lambda _: DEFINITION,
            required_device_roles=("INPUT_ARM",),
            required_position_slots=(),
        )

    async def _advance_ng_result(self, session, row, action, save):
        if (
            row["state"] != "AWAITING_NG"
            or not row["ng_reason_code"]
            or action["command_owner"] != OWNER.domain
            or action["call_key"] != action["id"]
            or action["device_code"] != row["device_code"]
            or action["request_data"]
            != {
                "barcode": row["payload"]["barcode"],
                "reason_code": row["ng_reason_code"],
            }
            or not isinstance(snapshot := action["resource_snapshot"], dict)
            or not snapshot.get("completion_location")
        ):
            return await save("NG_RECONCILIATION_REQUIRED")
        command = await self.capabilities.ecs.get_by_call(
            session, owner=OWNER, call_key=action["call_key"]
        )
        if (
            command is None
            or command.command_code != action["command_code"]
            or command.task_type != "MOVE_TO_NG"
            or command.device_code != action["device_code"]
        ):
            return await save("NG_RECONCILIATION_REQUIRED")
        result = command.result
        if result is None:
            if not command.needs_reconciliation and command.status in {
                "QUEUED",
                "DISPATCHING",
                "WAITING_RESULT",
            }:
                return await save("AWAITING_NG_RESULT")
            return await save("NG_RECONCILIATION_REQUIRED")
        if (
            result.get("command_code") != action["command_code"]
            or result.get("device_code") != action["device_code"]
        ):
            return await save("NG_RECONCILIATION_REQUIRED")
        await self._consume(session, action, self._ecs_evidence(asdict(command)))
        if (
            command.status != "SUCCEEDED"
            or command.delivery_status != "DONE"
            or result.get("result") != "SUCCESS"
        ):
            return await save("NG_RECONCILIATION_REQUIRED")
        try:
            completed = MoveToNgResult.model_validate(result.get("data"))
        except ValidationError:
            return await save("NG_RECONCILIATION_REQUIRED")
        if completed.actual_qty != 1 or completed.location != snapshot["completion_location"]:
            return await save("NG_RECONCILIATION_REQUIRED")
        return await save(
            "NG_COMPLETED", state="NG_COMPLETED", pending=False, completed_at=self.clock()
        )

    def _output_snapshot(self, line, output):
        if (
            line is None
            or output is None
            or output.work_line_id != line.id
            or list(line.device_bindings.values()).count(output.device_code) != 1
            or not (location := line.position_bindings.get("PUT_COMPLETION"))
        ):
            return None
        return {
            **self._device_snapshot(output, line.version, "OUTPUT_ARM"),
            "completion_location": location,
        }

    async def _allocate(self, session, row, action, line, output, save, **values):
        snapshot = self._output_snapshot(line, output)
        if snapshot is None:
            return await save("OUTPUT_ARM_CONFIGURATION_REQUIRED", **values)
        if action["kind"] == "ALLOCATE_STORAGE" and action["resource_snapshot"] != snapshot:
            return await save("ORIGINAL_OUTPUT_ARM_CHANGED", **values)
        position = line.position_bindings.get("OUTPUT_RACK")
        if not position or (row["rack_position_code"] and row["rack_position_code"] != position):
            return await save("ORIGINAL_RACK_POSITION_CHANGED", **values)
        latest = await self._latest_preparation(session, row["work_line_id"], position)
        if latest and latest["state"] not in ("READY", "DEPART_ACCEPTED"):
            return await save(
                "AWAITING_RACK",
                state="AWAITING_RACK",
                rack_preparation_id=latest["id"],
                rack_position_code=position,
                rack_binding_version=line.version,
                **values,
            )
        input_preparation = values.pop("input_preparation_id", None)
        if input_preparation is None and action["kind"] == "ALLOCATE_STORAGE":
            input_preparation = action.get("input_preparation_id")
        try:
            model = self.direct_put_contracts.allocate(
                workline_code=row["workline_code"], binding_id=row["binding_id"]
            )
        except ValidationError:
            return await save("ALLOCATION_RECONCILIATION_REQUIRED", **values)
        action_id = await self._send_request(
            session,
            row,
            action,
            "ALLOCATE_STORAGE",
            ALLOCATE,
            model,
            rack_generation_no=latest["generation_no"] if latest else 0,
            input_preparation_id=input_preparation,
            resource_snapshot=snapshot,
            round_no=action["round_no"] + 1 if action["kind"] == "ALLOCATE_STORAGE" else 1,
        )
        return await save(
            "AWAITING_ALLOCATION_RESULT",
            state="AWAITING_ALLOCATION",
            current_action_id=action_id,
            rack_position_code=position,
            rack_binding_version=line.version,
            next_check_at=None,
            **values,
        )

    async def _advance_allocation(self, session, row, action, line, output, issue, save):
        if action["operation"] != ALLOCATE or action["request_data"] != {
            "workline_code": row["workline_code"],
            "binding_id": row["binding_id"],
        }:
            return await save("ALLOCATION_RECONCILIATION_REQUIRED")
        if row["next_check_at"] is not None and self.preparation_table is not None:
            latest = await self._latest_preparation(
                session, row["work_line_id"], row["rack_position_code"]
            )
            if latest and latest["generation_no"] > action["rack_generation_no"]:
                await self._associate_preparation(session, action, latest)
                return await save(
                    "AWAITING_RACK",
                    state="AWAITING_RACK",
                    rack_preparation_id=latest["id"],
                    next_check_at=None,
                )
        if row["next_check_at"] is not None:
            # SQLite returns naive UTC timestamps from DateTime(timezone=True).
            due = row["next_check_at"].replace(tzinfo=UTC)
            if self.clock() < due:
                return "NO_AVAILABLE_RACK"
            if (
                not action["evidence_history"]
                or action["evidence_history"][-1]["data"].get("result") != "WAIT"
            ):
                return await save("ALLOCATION_RECONCILIATION_REQUIRED")
            if issue:
                return await save(issue)
            return await self._allocate(session, row, action, line, output, save)
        result = await self._read_request(session, action)
        if not self._valid_response(result, "DECIDED"):
            if result.availability == "NOT_FOUND" and action["evidence_history"]:
                evidence = action["evidence_history"][-1]
            else:
                return await save(self._request_wait_reason(result, "ALLOCATION"))
        else:
            evidence = self._wms_evidence(result)
        try:
            decision = allocation_decision.validate_python(evidence["data"])
        except ValidationError:
            return await save("ALLOCATION_RECONCILIATION_REQUIRED")
        await self._consume(session, action, evidence)
        if decision.workline_code != row["workline_code"]:
            return await save("ALLOCATION_WORKLINE_MISMATCH")
        latest = None
        if self.preparation_table is not None:
            latest = await self._latest_preparation(
                session, row["work_line_id"], row["rack_position_code"]
            )
            if latest and latest["generation_no"] > action["rack_generation_no"]:
                await self._associate_preparation(session, action, latest)
                return await save(
                    "AWAITING_RACK",
                    state="AWAITING_RACK",
                    rack_preparation_id=latest["id"],
                    next_check_at=None,
                )
            rack = getattr(decision, "rack_id", None) or getattr(
                getattr(decision, "current_rack", None), "rack_id", None
            )
            if latest and latest["state"] == "DEPART_ACCEPTED" and rack == latest["old_rack_id"]:
                return await save("RACK_STATE_CONFLICT")
            if (
                rack
                and not isinstance(decision, Allocated)
                and await self._rack_conflict(session, row, rack, latest)
            ):
                return await save("RACK_STATE_CONFLICT")
            if action.get("input_preparation_id"):
                basis = (
                    (
                        await session.execute(
                            select(self.preparation_table).where(
                                self.preparation_table.c.id == action["input_preparation_id"]
                            )
                        )
                    )
                    .mappings()
                    .one()
                )
                if (
                    basis["state"] == "READY"
                    and (
                        (rack and rack != basis["incoming_rack_id"])
                        or isinstance(decision, Replenish)
                    )
                ) or (basis["state"] == "DEPART_ACCEPTED" and rack == basis["old_rack_id"]):
                    return await save("RACK_STATE_CONFLICT")
            if isinstance(decision, (Replenish, Replace, Depart)):
                if issue:
                    return await save(issue)
                if (
                    row["rack_position_code"] != line.position_bindings.get("OUTPUT_RACK")
                    or row["rack_binding_version"] != line.version
                ):
                    return await save("ORIGINAL_RACK_POSITION_CHANGED")
                if self._output_snapshot(line, output) != action["resource_snapshot"]:
                    return await save("ORIGINAL_OUTPUT_ARM_CHANGED")
                return await self._create_preparation(session, row, action, decision, latest, save)
        if isinstance(decision, Wait):
            return await save("NO_AVAILABLE_RACK", next_check_at=self.clock() + WAIT_INTERVAL)
        if not isinstance(decision, Allocated):
            return await save("RACK_PREPARATION_STAGE_REQUIRED")
        if issue:
            return await save(issue)
        snapshot = self._output_snapshot(line, output)
        if snapshot is None:
            return await save("OUTPUT_ARM_CONFIGURATION_REQUIRED")
        if snapshot != action["resource_snapshot"]:
            return await save("ORIGINAL_OUTPUT_ARM_CHANGED")
        if (
            row["rack_position_code"] != line.position_bindings.get("OUTPUT_RACK")
            or row["rack_binding_version"] != line.version
        ):
            return await save("ORIGINAL_RACK_POSITION_CHANGED")

        if await self._rack_conflict(session, row, decision.rack_id, latest, check_shared=True):
            return await save("RACK_STATE_CONFLICT")

        try:
            model = PutToBin(
                barcode=row["payload"].get("barcode"),
                bin_location=decision.bin_location,
                bin_cell_location=decision.cell_index,
                bin_type=decision.bin_type,
                reel_totalthickness=decision.reel_totalthickness,
            )
        except ValidationError:
            return await save("PUT_RECONCILIATION_REQUIRED")
        action_id = str(uuid7())
        command = await self.capabilities.ecs.create(
            session,
            owner=OWNER,
            call_key=action_id,
            device_code=output.device_code,
            timeout_ms=30000,
            command=model,
        )
        await self._insert_action(
            session,
            row,
            "PUT_TO_BIN",
            model.model_dump(),
            predecessor=action,
            action_id=action_id,
            command_owner=OWNER.domain,
            call_key=action_id,
            command_code=command.command_code,
            device_code=output.device_code,
            resource_snapshot=snapshot,
        )
        return await save(
            "AWAITING_PUT_RESULT",
            state="AWAITING_PUT",
            current_action_id=action_id,
            allocation_action_id=action["id"],
        )

    @staticmethod
    def _put_identity(action):
        return {
            "owner_domain": action["command_owner"],
            "call_key": action["call_key"],
            "command_code": action["command_code"],
            "task_type": "PUT_TO_BIN",
            "device_code": action["device_code"],
        }

    @staticmethod
    def _put_result_matches(action, result):
        snapshot = action.get("resource_snapshot")
        return (
            action["kind"] == "PUT_TO_BIN"
            and action["command_owner"] == OWNER.domain
            and bool(action["call_key"])
            and bool(action["command_code"])
            and isinstance(result, dict)
            and result.get("command_code") == action["command_code"]
            and result.get("device_code") == action["device_code"]
            and isinstance(snapshot, dict)
            and snapshot.get("device_code") == action["device_code"]
            and snapshot.get("role") == "OUTPUT_ARM"
        )

    def _put_completed(self, action, result):
        if not self._put_result_matches(action, result) or result.get("result") != "SUCCESS":
            return False
        try:
            placed = PutToBinResult.model_validate(
                result.get("data"), context={"result": "SUCCESS"}
            )
        except ValidationError:
            return False
        return (
            type(result.get("finish_time")) is int
            and result["finish_time"] >= 0
            and placed.actual_qty == 1
            and bool(placed.location)
            and placed.location == action["resource_snapshot"].get("completion_location")
        )

    def _put_failed(self, action, result):
        if (
            not self._put_result_matches(action, result)
            or result.get("result") != "FAILED"
            or not PutToBinResult.confirmed_failure_data(result.get("data"))
        ):
            return False
        try:
            ResultEnvelope.model_validate(result)
        except ValidationError:
            return False
        return True

    def _saved_put_result(self, action, job):
        if (
            not job
            or job["id"] != action["job_id"]
            or job["allocation_action_id"] != action["predecessor_action_id"]
        ):
            return None
        for proof in action["evidence_history"]:
            result = proof.get("data")
            if (
                proof.get("applied_put") == self._put_identity(action)
                and proof.get("command_code") == action["command_code"]
            ):
                if (
                    job["put_result"] == "SUCCESS"
                    and self._put_completed(action, result)
                    and job["placed_at_ms"] == result["finish_time"]
                ) or (
                    job["put_result"] == "FAILED"
                    and job["placed_at_ms"] is None
                    and self._put_failed(action, result)
                ):
                    if proof.get("digest") != canonical_digest(result):
                        continue
                    return result
        return None

    def _put_report(self, row, action, allocation, result):
        if (
            allocation is None
            or allocation["job_id"] != row["id"]
            or action["job_id"] != row["id"]
            or allocation["kind"] != "ALLOCATE_STORAGE"
            or allocation["operation"] != ALLOCATE
            or allocation["id"] != row["allocation_action_id"]
            or action["predecessor_action_id"] != allocation["id"]
            or allocation["request_data"]
            != {"workline_code": row["workline_code"], "binding_id": row["binding_id"]}
            or not allocation["evidence_history"]
        ):
            return None
        evidence = allocation["evidence_history"][-1]
        if (
            evidence.get("operation_id") != allocation["operation_id"]
            or evidence.get("code") != "DECIDED"
        ):
            return None
        try:
            decision = Allocated.model_validate(evidence.get("data"))
            original = PutToBin.model_validate(action["request_data"])
            if (
                original.barcode != row["payload"].get("barcode")
                or decision.workline_code != row["workline_code"]
                or decision.bin_location != original.bin_location
                or decision.cell_index != original.bin_cell_location
                or str(decision.bin_type) != original.bin_type
                or decision.reel_totalthickness != original.reel_totalthickness
            ):
                return None
            failed = result["result"] == "FAILED"
            if failed and row["placed_at_ms"] is not None:
                return None
            return self.direct_put_contracts.report(
                workline_code=row["workline_code"],
                binding_id=row["binding_id"],
                bin_code=decision.bin_code,
                bin_location=decision.bin_location,
                cell_id=decision.cell_id,
                cell_index=decision.cell_index,
                completed_at=result["finish_time"],
                result=result["result"],
                error_detail=result.get("error_detail"),
                placement_status="CONFIRMED_NOT_PLACED" if failed else "CONFIRMED_PLACED",
            )
        except ValidationError:
            return None

    async def _advance_put(self, session, row, action, actions, save):
        allocation = actions.get(row["allocation_action_id"])
        if (
            not action
            or action["kind"] != "PUT_TO_BIN"
            or action["command_owner"] != OWNER.domain
            or not action["call_key"]
        ):
            return await save("PUT_RECONCILIATION_REQUIRED")
        evidence = None
        if row["put_result"] is not None:
            result = await self._original_put_result(session, action, row)
            if result is None:
                return await save("PUT_RECONCILIATION_REQUIRED")
        else:
            command = await self.capabilities.ecs.get_command(
                session, owner=OWNER, command_code=action["command_code"]
            )
            if (
                command is None
                or command.task_type != "PUT_TO_BIN"
                or command.device_code != action["device_code"]
            ):
                return await save("PUT_RECONCILIATION_REQUIRED")
            original_call = await self.capabilities.ecs.get_by_call(
                session, owner=OWNER, call_key=action["call_key"]
            )
            if (
                original_call is None
                or original_call.command_code != action["command_code"]
                or command.command_code != action["command_code"]
            ):
                return await save("PUT_RECONCILIATION_REQUIRED")
            result = command.result
            if result is None:
                reason = (
                    "AWAITING_PUT_RESULT"
                    if command.status in {"QUEUED", "DISPATCHING", "WAITING_RESULT"}
                    else "PUT_RECONCILIATION_REQUIRED"
                )
                return await save(reason)
            evidence = self._ecs_evidence(asdict(command))
            if not self._put_outcome_matches(action, command):
                await self._consume(session, action, evidence)
                return await save("PUT_RECONCILIATION_REQUIRED")
        outcome = result["result"]
        placed_at = result["finish_time"] if outcome == "SUCCESS" else None
        if row["put_result"] not in (None, outcome) or row["placed_at_ms"] not in (None, placed_at):
            return await save("PUT_RECONCILIATION_REQUIRED")
        if evidence is not None:
            await self._consume(
                session,
                action,
                {**evidence, "applied_put": self._put_identity(action)},
            )
        if outcome == "FAILED":
            await self._ensure_exception_notify(
                session,
                row,
                action,
                action["device_code"],
                notify_for_command(
                    {"command_code": action["command_code"]},
                    exception_code="PUT_TO_BIN_FAILED",
                ),
            )
        values = dict(
            state="AWAITING_REPORT",
            put_result=outcome,
            report_status="PENDING",
            placed_at_ms=placed_at,
        )
        model = self._put_report(row, action, allocation, result)
        if model is None:
            return await save("PUT_RECONCILIATION_REQUIRED", **values)
        action_id = await self._send_request(
            session, row, action, "REPORT_COMPLETION", REPORT, model
        )
        return await save("AWAITING_REPORT_RESULT", current_action_id=action_id, **values)

    async def _advance_report(self, session, row, action, actions, save):
        if not action or action["kind"] != "REPORT_COMPLETION" or action["operation"] != REPORT:
            return await save("REPORT_RECONCILIATION_REQUIRED")
        put = actions.get(action["predecessor_action_id"])
        original = await self._original_put_result(session, put, row) if put is not None else None
        if original is None:
            return await save("PUT_RECONCILIATION_REQUIRED")
        outcome = row["put_result"]
        if row["state"] == "AWAITING_PUT":
            if original["result"] != "FAILED" or row["placed_at_ms"] is not None:
                return await save("PUT_RECONCILIATION_REQUIRED")
            outcome = "FAILED"
            await self._consume(
                session,
                put,
                {
                    **self._ecs_evidence({"command_code": put["command_code"], "result": original}),
                    "applied_put": self._put_identity(put),
                },
            )
            await save(
                row["wait_reason"],
                state="AWAITING_REPORT",
                put_result=outcome,
                report_status="PENDING",
            )
        placed_at = original["finish_time"] if outcome == "SUCCESS" else None
        if outcome != original["result"] or row["placed_at_ms"] != placed_at:
            return await save("PUT_RECONCILIATION_REQUIRED")
        expected = self._put_report(row, put, actions.get(row["allocation_action_id"]), original)
        if expected is None:
            return await save("PUT_RECONCILIATION_REQUIRED")
        request_data = action["request_data"]
        if request_data != expected.model_dump():
            # The original success-only contract froze the target and finish time.
            if (
                outcome != "SUCCESS"
                or request_data
                != expected.model_dump(
                    include={
                        "workline_code",
                        "binding_id",
                        "bin_code",
                        "bin_location",
                        "cell_id",
                        "cell_index",
                        "completed_at",
                    }
                )
                or type(request_data["cell_index"]) is not int
                or type(request_data["completed_at"]) is not int
            ):
                return await save("PUT_RECONCILIATION_REQUIRED")
        result = await self._read_request(session, action)
        if not self._valid_response(result, "RECORDED", "DUPLICATE") or result.response_data != {}:
            return await save(self._request_wait_reason(result, "REPORT"))
        await self._consume(session, action, self._wms_evidence(result))
        return await save(
            "COMPLETED",
            state="COMPLETED",
            report_status="COMPLETED",
            pending=False,
            completed_at=self.clock(),
        )

    async def _lock_point(self, session, work_line_id):
        jobs = await self.rack_dispatch.admission_jobs(session, work_line_id=work_line_id)
        ids = tuple(job.id for job in jobs)
        await self.rack_dispatch.lock_admission_jobs(session, job_ids=ids)
        table = self.preparation_table
        await session.execute(
            select(table)
            .where(table.c.work_line_id == work_line_id)
            .order_by(table.c.id)
            .with_for_update()
        )

    async def _latest_preparation(self, session, line_id, point):
        if self.preparation_table is None:
            return None
        table = self.preparation_table
        return (
            (
                await session.execute(
                    select(table)
                    .where(table.c.work_line_id == line_id, table.c.rack_position_code == point)
                    .order_by(table.c.generation_no.desc())
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )

    async def _associate_preparation(self, session, action, preparation):
        if action["kind"] == "ALLOCATE_STORAGE" and action.get("result_preparation_id") is None:
            await session.execute(
                self.action_table.update()
                .where(self.action_table.c.id == action["id"])
                .values(result_preparation_id=preparation["id"])
            )

    async def _create_preparation(self, session, row, action, decision, latest, save):
        old = getattr(getattr(decision, "current_rack", None), "rack_id", None)
        incoming = getattr(decision, "incoming_rack", None)
        if incoming and incoming.rack_id == old:
            return await save("PREPARATION_PLAN_CONFLICT")
        # Read the whole point's responsibility set in the same serializable snapshot.
        jobs, actions = self.scan_table, self.action_table
        predecessors = list(
            await session.scalars(
                select(actions.c.id)
                .join(jobs, actions.c.job_id == jobs.c.id)
                .where(
                    jobs.c.work_line_id == row["work_line_id"],
                    jobs.c.rack_position_code == row["rack_position_code"],
                    actions.c.kind == "PUT_TO_BIN",
                    jobs.c.state != "COMPLETED",
                    or_(jobs.c.placed_at_ms.is_(None), jobs.c.state == "AWAITING_REPORT"),
                )
                .order_by(actions.c.id)
            )
        )
        identity = str(uuid7())
        await session.execute(
            self.preparation_table.insert().values(
                id=identity,
                work_line_id=row["work_line_id"],
                workline_code=row["workline_code"],
                rack_position_code=row["rack_position_code"],
                rack_binding_version=row["rack_binding_version"],
                generation_no=(latest["generation_no"] if latest else 0) + 1,
                mode="DEPART_ONLY" if incoming is None else "REPLACE" if old else "REPLENISH",
                old_rack_id=old,
                incoming_rack_id=incoming.rack_id if incoming else None,
                incoming_target_face=incoming.target_face if incoming else None,
                source_allocation_action_id=action["id"],
                predecessor_action_ids=predecessors,
                state="AWAITING_DEPARTURE" if old else "MOVING_IN",
                created_at=self.clock(),
                updated_at=self.clock(),
            )
        )
        await self._associate_preparation(session, action, {"id": identity})
        return await save(
            "AWAITING_RACK", state="AWAITING_RACK", rack_preparation_id=identity, next_check_at=None
        )

    async def _resume_rack(self, session, row, action, line, output, save):
        latest = await self._latest_preparation(
            session, row["work_line_id"], row["rack_position_code"]
        )
        if not latest or not row["rack_preparation_id"]:
            return await save("PREPARATION_RECONCILIATION_REQUIRED")
        if latest["state"] not in ("READY", "DEPART_ACCEPTED"):
            return await save("AWAITING_RACK", rack_preparation_id=latest["id"])
        return await self._allocate(
            session,
            row,
            action,
            line,
            output,
            save,
            input_preparation_id=latest["id"],
            rack_preparation_id=latest["id"],
        )

    async def advance_preparation(self, preparation_id: str) -> str:
        if self.preparation_table is None:
            return "RACK_PREPARATION_STAGE_REQUIRED"
        for attempt in range(3):
            try:
                async with self.capabilities.session_factory() as session, session.begin():
                    if session.get_bind().dialect.name == "postgresql":
                        await session.connection(
                            execution_options={"isolation_level": "SERIALIZABLE"}
                        )
                    return await self._advance_preparation(session, preparation_id)
            except (DBAPIError, EvidencePersistenceError) as error:
                if database_failure_code(error) != "40001" or attempt == 2:
                    raise

    def _put_outcome_matches(self, put, command):
        return (command.status == "SUCCEEDED" and self._put_completed(put, command.result)) or (
            command.status == "FAILED" and self._put_failed(put, command.result)
        )

    async def _original_put_result(self, session, put, job):
        if put["job_id"] != job["id"] or put["kind"] != "PUT_TO_BIN":
            return None
        command = await self.capabilities.ecs.get_command(
            session, owner=OWNER, command_code=put["command_code"]
        )
        original_call = (
            await self.capabilities.ecs.get_by_call(session, owner=OWNER, call_key=put["call_key"])
            if put["call_key"]
            else None
        )
        if command is None and original_call is None:
            return self._saved_put_result(put, job)
        if (
            command
            and original_call
            and command.command_code == original_call.command_code == put["command_code"]
            and command.task_type == "PUT_TO_BIN"
            and command.device_code == put["device_code"]
            and self._put_outcome_matches(put, command)
        ):
            return command.result
        return None

    async def _original_put_settled(self, session, put, job, allocation):
        result = await self._original_put_result(session, put, job)
        if result is None:
            return False
        command = await self.capabilities.ecs.get_command(
            session, owner=OWNER, command_code=put["command_code"]
        )
        if command is not None and command.needs_reconciliation:
            return False
        return (
            result["result"] == "SUCCESS"
            or self._put_report(job, put, allocation, result) is not None
        )

    async def _advance_preparation(self, session, preparation_id):
        from app.businesses._components.rack_dispatch.contracts import (
            Coverage,
            DirectHandoff,
            FactRef,
            JobOrigin,
            PointDemand,
            PointRef,
        )
        from app.integrations.wms_transport import TransportCaller

        table, actions, jobs = self.preparation_table, self.action_table, self.scan_table
        query = select(table).where(table.c.id == preparation_id)
        located = (await session.execute(query)).mappings().one_or_none()
        if located is None:
            return "NOT_FOUND"
        line = await session.scalar(
            select(WorkLine).where(WorkLine.id == located["work_line_id"]).with_for_update()
        )
        devices = list(
            await session.scalars(
                select(Device)
                .where(Device.work_line_id == located["work_line_id"])
                .order_by(Device.id)
                .with_for_update()
            )
        )
        await self._lock_point(session, located["work_line_id"])
        prep = (await session.execute(query.with_for_update())).mappings().one()
        host_rows = (
            (
                await session.execute(
                    select(jobs)
                    .where(jobs.c.work_line_id == prep["work_line_id"])
                    .order_by(jobs.c.id)
                    .with_for_update()
                )
            )
            .mappings()
            .all()
        )
        scoped_jobs = {
            row["id"]: row
            for row in host_rows
            if row["rack_position_code"] == prep["rack_position_code"]
        }
        frozen = literal(prep["predecessor_action_ids"], type_=JSON)
        if session.get_bind().dialect.name == "postgresql":
            frozen_ids = select(func.json_array_elements_text(frozen))
        else:
            frozen_ids = select(func.json_each(frozen).table_valued("value").c.value)
        point_puts = (
            select(actions.c.id, jobs.c.allocation_action_id)
            .join(jobs, actions.c.job_id == jobs.c.id)
            .where(
                jobs.c.work_line_id == prep["work_line_id"],
                jobs.c.rack_position_code == prep["rack_position_code"],
                actions.c.kind == "PUT_TO_BIN",
                or_(
                    and_(
                        jobs.c.state != "COMPLETED",
                        or_(jobs.c.placed_at_ms.is_(None), jobs.c.state == "AWAITING_REPORT"),
                    ),
                    actions.c.id.in_(frozen_ids),
                ),
            )
            .cte()
        )
        local = list(
            (
                await session.execute(
                    select(actions)
                    .where(
                        or_(
                            actions.c.preparation_id == preparation_id,
                            actions.c.id == prep["source_allocation_action_id"],
                            actions.c.id.in_(select(point_puts.c.id)),
                            actions.c.id.in_(select(point_puts.c.allocation_action_id)),
                        )
                    )
                    .order_by(actions.c.id)
                    .with_for_update()
                )
            ).mappings()
        )

        async def save(reason, **values):
            await session.execute(
                table.update()
                .where(table.c.id == preparation_id)
                .values(wait_reason=reason, updated_at=self.clock(), **values)
            )
            return reason

        if prep["state"] in ("READY", "DEPART_ACCEPTED"):
            return prep["state"]
        current = next((a for a in local if a["id"] == prep["current_action_id"]), None)
        if prep["current_action_id"] is not None and current is None:
            return await save("PREPARATION_RECONCILIATION_REQUIRED")
        if current is None and (
            prep["state"] == "MOVING_OUT"
            or any(
                a["preparation_id"] == prep["id"]
                and (prep["state"] == "AWAITING_DEPARTURE" or a["kind"] == "MOVE_RACK_IN")
                for a in local
            )
        ):
            return await save("PREPARATION_RECONCILIATION_REQUIRED")
        issue = (
            not line
            or not line.is_enabled
            or line.business_code != "coarse_sorting"
            or line.line_code != prep["workline_code"]
            or line.version != prep["rack_binding_version"]
            or line.position_bindings.get("OUTPUT_RACK") != prep["rack_position_code"]
            or not devices
        )
        # Re-read the point predicates, even when the fixed predecessor set is empty.
        latest = await self._latest_preparation(
            session, prep["work_line_id"], prep["rack_position_code"]
        )
        local_by_id = {a["id"]: a for a in local}
        original_puts = {
            a["id"]: a for a in local if a["kind"] == "PUT_TO_BIN" and a["job_id"] in scoped_jobs
        }
        clear = set(prep["predecessor_action_ids"]).issubset(original_puts)
        for put in original_puts.values():
            host = scoped_jobs[put["job_id"]]
            good = await self._original_put_settled(
                session, put, host, local_by_id.get(host["allocation_action_id"])
            )
            clear = clear and good
        allow = not issue and clear and latest and latest["id"] == prep["id"]
        source = next((a for a in local if a["id"] == prep["source_allocation_action_id"]), None)
        if (
            not source
            or source["kind"] != "ALLOCATE_STORAGE"
            or source["result_preparation_id"] != prep["id"]
        ):
            return await save("PREPARATION_RECONCILIATION_REQUIRED")
        output = next(
            (
                d
                for d in devices
                if line and d.device_code == line.device_bindings.get("OUTPUT_ARM")
            ),
            None,
        )
        issue = issue or self._output_snapshot(line, output) != source["resource_snapshot"]
        allow = bool(allow and not issue)
        try:
            plan = allocation_decision.validate_python(source["evidence_history"][-1]["data"])
            valid_plan = (
                isinstance(plan, (Replenish, Replace, Depart))
                and plan.workline_code == prep["workline_code"]
                and getattr(getattr(plan, "incoming_rack", None), "rack_id", None)
                == prep["incoming_rack_id"]
                and getattr(getattr(plan, "incoming_rack", None), "target_face", None)
                == prep["incoming_target_face"]
                and getattr(getattr(plan, "current_rack", None), "rack_id", None)
                == prep["old_rack_id"]
            )
        except (ValidationError, KeyError, IndexError, TypeError):
            valid_plan = False
        if not valid_plan:
            return await save("PREPARATION_PLAN_CONFLICT")
        dispatch = self.rack_dispatch
        owned = await dispatch.jobs(
            session,
            work_line_id=prep["work_line_id"],
            source_kinds=("COARSE_INCOMING", "COARSE_WMS_PRESENT"),
        )
        entering = prep["state"] == "MOVING_IN"
        rack_id = prep["incoming_rack_id"] if entering else prep["old_rack_id"]
        public = (
            await dispatch.progress(session, job_id=current["rack_job_id"]) if current else None
        )
        if public and (
            public.origin.work_line_id != prep["work_line_id"]
            or public.origin.workline_code != prep["workline_code"]
            or public.origin.point != prep["rack_position_code"]
            or public.origin.rack_id != rack_id
        ):
            return await save("RACK_RECONCILIATION_REQUIRED")
        if public is None and current:
            return await save("RACK_RECONCILIATION_REQUIRED")
        if public is None:
            if not allow:
                return await save(
                    "ORIGINAL_RACK_CONFIGURATION_CHANGED" if issue else "AWAITING_PREDECESSORS"
                )
            public = next(
                (
                    j
                    for j in owned
                    if j.pending
                    and j.origin.rack_id == rack_id
                    and j.origin.point == prep["rack_position_code"]
                ),
                None,
            )
            if public is None:
                proof = {
                    "source_ref": source["id"],
                    "point": prep["rack_position_code"],
                    "operation": source["operation"],
                    "operation_id": source["operation_id"],
                    "message_id": source["message_id"],
                    "decision": source["evidence_history"][-1]["data"],
                }
                identity = prep["id"] if entering else str(uuid7())
                origin = JobOrigin(
                    "COARSE_INCOMING" if entering else "COARSE_WMS_PRESENT",
                    prep["id"] if entering else source["id"],
                    prep["work_line_id"],
                    rack_id,
                    None,
                    prep["workline_code"],
                    prep["rack_position_code"],
                    prep["incoming_target_face"] if entering else None,
                    TransportCaller(prep["workline_code"], prep["rack_position_code"]),
                    identity,
                    {
                        "positions": {"OUTPUT_RACK": prep["rack_position_code"]},
                        **({"wms_presence": proof} if not entering else {}),
                    },
                )
                await dispatch.register(session, origin)
                public = await dispatch.progress(session, job_id=identity)
            if entering:
                action_id = await dispatch.prepare(
                    session,
                    job_id=public.id,
                    kind="ENTER",
                    source_ref=prep["id"],
                    face=prep["incoming_target_face"],
                )
                if not action_id:
                    return await save("RACK_ENTRY_BLOCKED")
                public = await dispatch.progress(session, job_id=public.id)
        point = PointRef(
            "coarse_sorting", prep["work_line_id"], public.id, rack_id, prep["rack_position_code"]
        )
        coverage = Coverage(
            "coarse_preparation",
            (
                "coarse_sorting",
                str(prep["work_line_id"]),
                public.id,
                rack_id,
                prep["rack_position_code"],
            ),
            FactRef("preparation", (prep["id"],), (str(prep["generation_no"]),)),
            tuple(
                FactRef("put", (a["id"],), ("CLEAR" if clear else "UNKNOWN",))
                for a in original_puts.values()
                if scoped_jobs[a["job_id"]]["placed_at_ms"] is None
            ),
        )
        public = await dispatch.advance(
            session,
            job_id=public.id,
            demand=PointDemand(point, "CONTINUE" if entering else "NONE", (coverage,)),
            handoff=DirectHandoff(point, "CLEAR" if clear else "BLOCKED", (coverage,)),
            now_ms=int(self.clock().timestamp() * 1000),
            allow_new_departure=bool(allow and not entering),
        )
        current = await self._mirror_rack_actions(session, prep, public, local)
        if not current:
            return await save(public.review_reason or "AWAITING_PREDECESSORS")
        if entering:
            original = next(a for a in public.actions if a.id == current["rack_action_id"])
            result = await dispatch.final_result(session, job_id=public.id, action_id=original.id)
            if result:
                await self._consume(
                    session,
                    current,
                    {
                        "transport_task_id": result.transport_task_id,
                        "outcome_revision": result.outcome_revision,
                        "outcome": result.outcome,
                        "arrival_face_reported": result.arrival_face_reported,
                    },
                )
            if clear and self._original_arrival_matches(
                public, original, result, prep["incoming_target_face"]
            ):
                return await save(
                    "READY", state="READY", current_action_id=current["id"], ready_at=self.clock()
                )
            return await save(
                "RACK_RECONCILIATION_REQUIRED"
                if result and result.outcome
                else "AWAITING_RACK_RESULT",
                current_action_id=current["id"],
            )
        if public.closure_reason == "DEPARTURE_ACK" and not public.pending:
            if prep["mode"] == "DEPART_ONLY":
                return await save(
                    "DEPART_ACCEPTED", state="DEPART_ACCEPTED", current_action_id=current["id"]
                )
            if not allow:
                return await save(
                    "ORIGINAL_RACK_CONFIGURATION_CHANGED" if issue else "AWAITING_PREDECESSORS",
                    state="MOVING_OUT",
                    current_action_id=current["id"],
                )
            # Keep the accepted old job separate from the incoming rack's original cycle.
            await session.execute(
                table.update()
                .where(table.c.id == prep["id"])
                .values(state="MOVING_IN", current_action_id=None)
            )
            reason = await self._advance_preparation(session, preparation_id)
            fresh = (await session.execute(query)).mappings().one()
            if fresh["current_action_id"] is None:
                await session.execute(
                    table.update()
                    .where(table.c.id == prep["id"])
                    .values(state="MOVING_OUT", current_action_id=current["id"])
                )
            return reason
        kind = current["kind"]
        return await save(
            public.review_reason
            or (
                "AWAITING_DEPARTURE_RESULT"
                if kind == "DEPARTURE_DECIDE"
                else "AWAITING_RACK_ACCEPTANCE"
            ),
            state="AWAITING_DEPARTURE" if kind == "DEPARTURE_DECIDE" else "MOVING_OUT",
            current_action_id=current["id"],
        )

    async def _mirror_rack_actions(self, session, prep, public, local):
        owned = [a for a in local if a["preparation_id"] == prep["id"]]
        predecessor = next((a for a in owned if a["id"] == prep["current_action_id"]), None)
        if predecessor is None and prep["state"] == "MOVING_IN":
            predecessor = next((a for a in owned if a["kind"] == "MOVE_RACK_OUT"), None)
        for original in public.actions:
            kind = {
                "ENTER": "MOVE_RACK_IN",
                "DEPART": "MOVE_RACK_OUT",
                "DEPARTURE_DECIDE": "DEPARTURE_DECIDE",
            }.get(original.kind)
            if kind is None or (original.kind == "ENTER" and prep["state"] != "MOVING_IN"):
                continue
            current = next((a for a in owned if a["rack_action_id"] == original.id), None)
            if current is None:
                refs = (
                    dict(
                        operation=original.operation,
                        operation_id=original.decision_operation_id,
                        message_id=original.message_id,
                    )
                    if original.kind == "DEPARTURE_DECIDE"
                    else dict(
                        transport_task_id=original.transport_task_id,
                        client_request_id=original.client_request_id,
                        cycle_id=public.origin.cycle_id,
                        transport_caller=asdict(original.caller),
                        resource_snapshot={
                            "rack_id": public.origin.rack_id,
                            "template": original.template,
                            "source": original.source,
                            "target": original.target,
                            "target_face": original.target_face,
                        },
                    )
                )
                current = dict(
                    id=str(uuid7()),
                    job_id=None,
                    preparation_id=prep["id"],
                    kind=kind,
                    round_no=1 + sum(a["kind"] == kind for a in owned),
                    predecessor_action_id=predecessor["id"] if predecessor else None,
                    rack_job_id=public.id,
                    rack_action_id=original.id,
                    request_data=original.request
                    or {
                        "source": original.source,
                        "target": original.target,
                        "target_face": original.target_face,
                    },
                    evidence_history=[],
                    created_at=self.clock(),
                    **refs,
                )
                await session.execute(self.action_table.insert().values(**current))
                from app.integrations.history import SourceRef, link_source

                source = (
                    SourceRef("WMS_MESSAGE", str(original.message_id))
                    if original.kind == "DEPARTURE_DECIDE"
                    else SourceRef("TRANSPORT_TASK", original.transport_task_id)
                )
                for kind, namespace, value, role in (
                    ("BUSINESS_ACTION", "coarse_sorting", current["id"], "ORIGINAL_INTENT"),
                    ("BUSINESS_PREPARATION", "coarse_sorting", prep["id"], "OWNER"),
                    ("WORKLINE", "id", str(prep["work_line_id"]), "OWNER"),
                ):
                    await link_source(
                        session,
                        source=source,
                        owner_domain="coarse_sorting",
                        reference_kind=kind,
                        namespace=namespace,
                        value=value,
                        relation_role=role,
                        at=self.clock(),
                    )
                owned.append(current)
            if original.decision:
                await self._consume(
                    session,
                    current,
                    {"operation_id": original.decision_operation_id, "data": original.decision},
                )
            if original.acceptance_basis:
                await self._consume(
                    session, current, {"acceptance_basis": original.acceptance_basis}
                )
            predecessor = current
        return predecessor

    @staticmethod
    def _original_arrival_matches(public, original, result, target_face):
        return (
            public.pending
            and public.review_reason is None
            and original.kind == "ENTER"
            and original.phase == "APPLIED"
            and public.position_action_id == original.id
            and result is not None
            and result.availability == "FOUND"
            and result.closure == "CLOSED"
            and not result.has_pending_outcome
            and (
                target_face is None
                or (
                    result.arrival_face_reported
                    and result.outcome["arrival_face"] == public.actual_face == target_face
                )
            )
            and original.outcome_revision == result.outcome_revision
            and original.outcome == result.outcome
            and result.outcome is not None
            and result.outcome["status"] == "SUCCEEDED"
            and result.outcome["rack_id"] == public.origin.rack_id
            and result.outcome["final_position"]
            == public.actual_position
            == {"kind": "RACK_POSITION", "location_code": public.origin.point}
        )

    async def _rack_conflict(self, session, row, rack_id, latest, *, check_shared=False):
        point = row["rack_position_code"]
        current_id = None
        if self.rack_dispatch is not None:
            public_jobs = await self.rack_dispatch.jobs(
                session,
                work_line_id=row["work_line_id"],
                source_kinds=("COARSE_INCOMING", "COARSE_WMS_PRESENT"),
            )
            same_rack = [
                j for j in public_jobs if j.origin.point == point and j.origin.rack_id == rack_id
            ]
            departed = {
                j.id for j in same_rack if any(a.kind == "DEPARTURE_DECIDE" for a in j.actions)
            }
            if latest and latest["state"] == "READY" and latest["incoming_rack_id"] == rack_id:
                current = next(
                    (
                        j
                        for j in same_rack
                        if j.pending
                        and j.id not in departed
                        and j.origin.source_kind == "COARSE_INCOMING"
                        and j.origin.source_ref == latest["id"]
                    ),
                    None,
                )
                if current is None:
                    return True
                enter = next((a for a in current.actions if a.kind == "ENTER"), None)
                if enter is None:
                    return True
                result = await self.rack_dispatch.final_result(
                    session, job_id=current.id, action_id=enter.id
                )
                if not self._original_arrival_matches(
                    current, enter, result, latest["incoming_target_face"]
                ):
                    return True
                current_id = current.id
            elif departed:
                return True
        return check_shared and await RackDispatch.has_conflicting_responsibility(
            session, point=point, rack_id=rack_id, exclude_job_id=current_id
        )

    async def advance_idle_rack(self, rack_job_id: str) -> str:
        if self.rack_dispatch is None:
            return "RACK_PREPARATION_STAGE_REQUIRED"
        for attempt in range(3):
            try:
                async with self.capabilities.session_factory() as session, session.begin():
                    if session.get_bind().dialect.name == "postgresql":
                        await session.connection(
                            execution_options={"isolation_level": "SERIALIZABLE"}
                        )
                    return await self._advance_idle_rack(session, rack_job_id)
            except (DBAPIError, EvidencePersistenceError) as error:
                if database_failure_code(error) != "40001" or attempt == 2:
                    raise

    async def _advance_idle_rack(self, session, rack_job_id):
        from app.businesses._components.rack_dispatch.contracts import (
            Coverage,
            DirectHandoff,
            FactRef,
            PointDemand,
            PointRef,
        )

        dispatch = self.rack_dispatch
        public = await dispatch.progress(session, job_id=rack_job_id)
        if not public or public.origin.source_kind not in ("COARSE_INCOMING", "COARSE_WMS_PRESENT"):
            return "NOT_FOUND"
        line_id = public.origin.work_line_id
        line = await session.scalar(
            select(WorkLine).where(WorkLine.id == line_id).with_for_update()
        )
        devices = list(
            await session.scalars(
                select(Device)
                .where(Device.work_line_id == line_id)
                .order_by(Device.id)
                .with_for_update()
            )
        )
        await self._lock_point(session, line_id)
        public = await dispatch.progress(session, job_id=rack_job_id)
        if not public.pending:
            return public.closure_reason or public.state
        jobs, actions, preparations = self.scan_table, self.action_table, self.preparation_table
        hosts = list(
            (
                await session.execute(
                    select(jobs)
                    .where(jobs.c.work_line_id == line_id)
                    .order_by(jobs.c.id)
                    .with_for_update()
                )
            ).mappings()
        )
        local = list(
            (
                await session.execute(
                    select(actions)
                    .where(
                        or_(
                            actions.c.job_id.in_(
                                select(jobs.c.id).where(jobs.c.work_line_id == line_id)
                            ),
                            actions.c.rack_job_id == rack_job_id,
                        )
                    )
                    .order_by(actions.c.id)
                    .with_for_update()
                )
            ).mappings()
        )
        point = public.origin.point
        latest = await self._latest_preparation(session, line_id, point)
        related = {a["preparation_id"] for a in local if a["rack_job_id"] == rack_job_id}
        if (
            latest
            and latest["id"] in related
            and latest["state"] not in ("READY", "DEPART_ACCEPTED")
        ):
            return "AWAITING_PREPARATION"
        origin_preparation = (
            (
                await session.execute(
                    select(preparations)
                    .where(
                        preparations.c.id.in_(
                            select(actions.c.preparation_id).where(
                                actions.c.rack_job_id == rack_job_id
                            )
                        ),
                        preparations.c.work_line_id == line_id,
                        preparations.c.rack_position_code == point,
                    )
                    .order_by(preparations.c.generation_no.desc())
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )
        output = next(
            (
                d
                for d in devices
                if line and d.device_code == line.device_bindings.get("OUTPUT_ARM")
            ),
            None,
        )
        source = next(
            (
                a
                for a in local
                if origin_preparation
                and a["id"] == origin_preparation["source_allocation_action_id"]
            ),
            None,
        )
        issue = (
            not origin_preparation
            or not line
            or not line.is_enabled
            or line.business_code != "coarse_sorting"
            or line.line_code != public.origin.workline_code
            or line.position_bindings.get("OUTPUT_RACK") != point
            or line.version != origin_preparation["rack_binding_version"]
            or not source
            or source["resource_snapshot"] != self._output_snapshot(line, output)
        )
        local_by_id = {a["id"]: a for a in local}
        incoming_generation = None
        if (
            not issue
            and public.origin.source_kind == "COARSE_INCOMING"
            and origin_preparation["id"] == public.origin.source_ref
            and origin_preparation["workline_code"] == public.origin.workline_code
            and origin_preparation["state"] == "READY"
            and origin_preparation["incoming_rack_id"] == public.origin.rack_id
            and (arrival := local_by_id.get(origin_preparation["current_action_id"]))
            and arrival["kind"] == "MOVE_RACK_IN"
            and arrival["preparation_id"] == origin_preparation["id"]
            and arrival["rack_job_id"] == public.id
            and public.position_action_id == arrival["rack_action_id"]
            and public.actual_position == {"kind": "RACK_POSITION", "location_code": point}
            and (
                origin_preparation["incoming_target_face"] is None
                or public.actual_face == origin_preparation["incoming_target_face"]
            )
            and any(
                a.kind == "ENTER" and a.phase == "APPLIED" and a.id == public.position_action_id
                for a in public.actions
            )
        ):
            incoming_generation = origin_preparation["generation_no"]
        clear, demand = True, "NONE"
        for host in hosts:
            if host["rack_position_code"] not in (None, point) or host["state"] == "NG_COMPLETED":
                continue
            puts = [a for a in local if a["job_id"] == host["id"] and a["kind"] == "PUT_TO_BIN"]
            if host["state"] == "AWAITING_REPORT":
                clear, demand = False, "UNKNOWN"
                continue
            if host["state"] in ("AWAITING_PUT", "COMPLETED"):
                allocation = local_by_id.get(host["allocation_action_id"])
                if (
                    incoming_generation is not None
                    and host["state"] == "COMPLETED"
                    and not host["pending"]
                    and host["rack_position_code"] == point
                    and allocation
                    and allocation["job_id"] == host["id"]
                    and allocation["kind"] == "ALLOCATE_STORAGE"
                    and allocation["operation"] == ALLOCATE
                    and allocation["rack_generation_no"] is not None
                    and allocation["rack_generation_no"] < incoming_generation
                    and puts
                    and all(
                        put["predecessor_action_id"] == allocation["id"]
                        and put["command_owner"] == OWNER.domain
                        for put in puts
                    )
                ):
                    continue
                complete = bool(puts) and all(
                    [
                        host["allocation_action_id"] == put["predecessor_action_id"]
                        and await self._original_put_settled(session, put, host, allocation)
                        for put in puts
                    ]
                )
                if not complete:
                    clear, demand = False, "UNKNOWN"
            elif host["state"] != "AWAITING_NG":
                demand = "UNKNOWN"
        started = any(a.kind == "DEPARTURE_DECIDE" for a in public.actions)
        coverage = Coverage(
            "coarse_idle",
            ("coarse_sorting", str(line_id), public.id, public.origin.rack_id, point),
            FactRef("rack_job", (public.id,), (str(public.facts_revision),)),
            tuple(
                FactRef("job", (r["id"],), (r["state"], str(r["current_action_id"]))) for r in hosts
            ),
        )
        ref = PointRef("coarse_sorting", line_id, public.id, public.origin.rack_id, point)
        advanced = await dispatch.advance(
            session,
            job_id=public.id,
            demand=PointDemand(ref, "NONE" if started else demand, (coverage,)),
            handoff=DirectHandoff(ref, "CLEAR" if clear else "BLOCKED", (coverage,)),
            now_ms=int(self.clock().timestamp() * 1000),
            allow_new_departure=not issue,
        )
        return advanced.closure_reason or advanced.review_reason or advanced.state

    def _pending_scan_ids(self):
        """Include enabled stages even when their next retry is not due yet."""
        table = self.scan_table
        pending = select(table.c.id).where(table.c.pending.is_(True))
        if self.ng_locations is None:
            pending = pending.where(
                table.c.state != "AWAITING_NG",
                table.c.wait_reason != "AWAITING_NG_STAGE",
                table.c.ng_reason_code.is_(None),
            )
        if not self.direct_put:
            pending = pending.where(
                table.c.wait_reason != "AWAITING_ALLOCATION_STAGE",
                table.c.state.not_in(DIRECT_PUT_STATES),
            )
        return pending

    async def scan_pending(self, *, limit=100) -> int:
        """Bound this sweep to existing pending IDs; new work gets its own wakeup."""
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        table = self.scan_table
        now = self.clock()
        due = or_(table.c.next_check_at.is_(None), table.c.next_check_at <= now)
        if self.preparation_table is not None:
            action = self.action_table.alias("pending_allocation")
            preparation = self.preparation_table.alias("pending_preparation")
            due = or_(
                due,
                select(1)
                .select_from(preparation)
                .join(action, action.c.id == table.c.current_action_id)
                .where(
                    and_(
                        preparation.c.work_line_id == table.c.work_line_id,
                        preparation.c.rack_position_code == table.c.rack_position_code,
                        preparation.c.generation_no > action.c.rack_generation_no,
                    )
                )
                .exists(),
            )
        pending = self._pending_scan_ids().where(due)
        scans = [(table, pending, self.advance)]
        if self.preparation_table is not None:
            prep = self.preparation_table
            scans.append(
                (
                    prep,
                    select(prep.c.id).where(prep.c.state.not_in(("READY", "DEPART_ACCEPTED"))),
                    self.advance_preparation,
                )
            )
            scans.append((None, None, self.advance_idle_rack))
        cursors = []
        async with self.capabilities.session_factory() as session:
            for subject, query, advance in scans:
                upper = (
                    await self.rack_dispatch.pending_upper_id(
                        session, source_kinds=("COARSE_INCOMING", "COARSE_WMS_PRESENT")
                    )
                    if subject is None
                    else await session.scalar(query.order_by(subject.c.id.desc()).limit(1))
                )
                if upper is not None:
                    cursors.append([subject, query, advance, "", upper])
        total = 0
        while cursors:
            for cursor in list(cursors):
                subject, query, advance, last_id, upper = cursor
                async with self.capabilities.session_factory() as session:
                    ids = (
                        await self.rack_dispatch.pending_ids(
                            session,
                            source_kinds=("COARSE_INCOMING", "COARSE_WMS_PRESENT"),
                            after_id=last_id,
                            upper_id=upper,
                            limit=limit,
                        )
                        if subject is None
                        else list(
                            await session.scalars(
                                query.where(subject.c.id > last_id, subject.c.id <= upper)
                                .order_by(subject.c.id)
                                .limit(limit)
                            )
                        )
                    )
                if not ids:
                    cursors.remove(cursor)
                    continue
                for identity in ids:
                    try:
                        await advance(identity)
                    except Exception as error:
                        log_exception(
                            logger,
                            "Coarse sorting advance failed",
                            error,
                            component="coarse_sorting",
                            phase="advance",
                            context={"request_id": identity},
                        )
                    total += 1
                cursor[3] = ids[-1]
        return total

    async def periodic_terminal(self) -> bool:
        async with self.capabilities.session_factory() as session:
            if await session.scalar(self._pending_scan_ids().limit(1)) is not None:
                return False
            if self.preparation_table is not None and await session.scalar(
                select(self.preparation_table.c.id)
                .where(self.preparation_table.c.state.not_in(("READY", "DEPART_ACCEPTED")))
                .limit(1)
            ):
                return False
            if self.rack_dispatch and await self.rack_dispatch.pending_upper_id(
                session, source_kinds=("COARSE_INCOMING", "COARSE_WMS_PRESENT")
            ):
                return False
        return True


async def read_scan(session, digest: str) -> dict | None:
    """Read the persisted scan, including its PUT outcome and WMS report status."""
    from .models import CoarseSortingScan

    table = CoarseSortingScan.__table__
    row = (
        (await session.execute(select(table).where(table.c.event_digest == digest)))
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    view = {
        key: value
        for key, value in row.items()
        if key
        not in {
            "state",
            "next_check_at",
            "rack_position_code",
            "rack_binding_version",
            "current_action_id",
            "allocation_action_id",
            "rack_preparation_id",
            "placed_at_ms",
            "updated_at",
            "completed_at",
            "ng_reason_code",
        }
    }
    view["payload"] = dict(view["payload"])
    return view
