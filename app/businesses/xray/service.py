"""Own each reel's facts and next intent, using the public integration services."""

import logging
from datetime import UTC, datetime
from functools import partial
from random import choice

from pydantic import ValidationError
from sqlalchemy import or_, select, tuple_
from sqlalchemy.exc import DBAPIError

from app.businesses._components.rack_dispatch.service import XRAY_SOURCES
from app.businesses._shared.exception_notify import ExceptionNotify, ExceptionNotifyResult
from app.businesses.runtime import Capabilities
from app.core.clock import unix_ms
from app.core.identifiers import uuid7
from app.diagnostics import log_exception
from app.integrations.ecs_callback import EventApplicationRef
from app.integrations.ecs_command.contracts import PauseReason
from app.integrations.ecs_command.service import CommandOwner
from app.models import Device, WorkLine
from app.reliable.lifecycle import EvidencePersistenceError, database_failure_code
from app.services.workline_service import business_configuration_issue
from app.transactions import after_commit
from app.xray_dispatch_trace import current_trace

from .contracts import DECISIONS
from .definition import DEFINITION, OUTPUT_ARM, XRAY
from .ecs_command import (
    ApplyCountDecision,
    ApplyPkgDecision,
    ApplyVerifyDecision,
    PutToBin,
    PutToRack,
)
from .evidence import (
    command_evidence,
    event_actions,
    failed,
    ng_conflicts,
    select_events,
    succeeded,
    terminal,
)
from .models import RackPreparation, Reel, ReelEvent, ReelOperation

OWNER = CommandOwner(DEFINITION.code)
COMMANDS = {"ENTRY": ApplyPkgDecision, "COUNT": ApplyCountDecision, "VERIFY": ApplyVerifyDecision}
TIMEOUTS = {"COUNT_REQUIRED": 70000, "BYPASS_COUNT": 25000, "NG": 20000}
logger = logging.getLogger(__name__)


def old_barcode(payload: dict) -> str | None:
    return payload.get("old_barcode") or payload.get("barcode")


def ecs_rack_face(rack_face: str) -> str:
    return {"90": "A", "270": "B"}.get(rack_face, rack_face)


class XrayService:
    def __init__(
        self,
        capabilities: Capabilities,
        requests,
        racks,
        *,
        outlet_ng_locations,
    ):
        self.capabilities = capabilities
        self.requests = requests
        self.racks = racks
        self.outlet_ng_locations = outlet_ng_locations
        self.components = {"rack_dispatch": racks.dispatch}
        self.clock = lambda: datetime.now(UTC)

    async def accept(self, ctx, stage, payload):
        session = ctx.session
        outlet_ng = stage == "OUTLET_NG"
        issue = await business_configuration_issue(
            session,
            ctx.binding,
            OWNER.domain,
            definition_lookup=lambda _: DEFINITION,
            required_device_roles=(XRAY, OUTPUT_ARM) if outlet_ng else (XRAY,),
        )
        if issue:
            ctx.note(issue)
            return
        # The receiver already holds the WorkLine and the original Device locks.
        line = await session.get(WorkLine, ctx.work_line_id)
        query = select(Reel).where(Reel.work_line_id == line.id, Reel.reel_id == payload.reel_id)
        if outlet_ng:
            query = query.where(
                Reel.device_code == line.device_bindings[XRAY],
                Reel.actions["OUTLET"]["command_code"].as_string() == payload.command_code,
                Reel.actions["OUTLET"]["device_code"].as_string() == ctx.device_code,
            )
        else:
            query = query.where(Reel.device_id == ctx.binding.device_id)
        reel = await session.scalar(query.with_for_update())
        if outlet_ng:
            if reel is None:
                ctx.note("OUTLET_NG_COMMAND_MISMATCH")
                return
            if payload.barcode != reel.actions["OUTLET"]["params"]["barcode"]:
                ctx.note("OUTLET_NG_BARCODE_MISMATCH")
                return
            expected_location = self.outlet_ng_locations.get(reel.workline_code)
            if expected_location is None:
                ctx.note("OUTLET_NG_LOCATION_UNCONFIGURED")
                return
            if payload.ng_location_code != expected_location:
                ctx.note("OUTLET_NG_LOCATION_MISMATCH")
                return
        if reel is None:
            reel = Reel(
                id=str(uuid7()),
                work_line_id=line.id,
                workline_code=line.line_code,
                device_id=ctx.binding.device_id,
                device_code=ctx.device_code,
                reel_id=payload.reel_id,
            )
            session.add(reel)
            await session.flush()
        data = payload.model_dump(mode="json", exclude_none=True)
        original = await session.scalar(
            select(ReelEvent)
            .where(
                ReelEvent.device_id == ctx.binding.device_id, ReelEvent.event_id == payload.event_id
            )
            .order_by(ReelEvent.receipt_id)
            .limit(1)
        )
        canonical = ctx.receipt_id
        if original is not None:
            if (original.reel_key, original.stage, original.timestamp, original.payload) == (
                reel.id,
                stage,
                ctx.timestamp,
                data,
            ):
                canonical = original.receipt_id
            else:
                reel.conflict = "EVENT_IDENTITY_CONFLICT"
                if original.work_line_id == line.id and original.reel_key != reel.id:
                    other = await session.get(Reel, original.reel_key, with_for_update=True)
                    other.conflict = reel.conflict
                    other.pending = True
                    other.next_check_at_ms = 0
                ctx.note(reel.conflict)
        session.add(
            ReelEvent(
                receipt_id=ctx.receipt_id,
                reel_key=reel.id,
                work_line_id=line.id,
                device_id=ctx.binding.device_id,
                event_id=payload.event_id,
                stage=stage,
                timestamp=ctx.timestamp,
                payload=data,
            )
        )
        reel.pending = True
        reel.next_check_at_ms = 0
        ctx.bind_application(EventApplicationRef("xray_reel", reel.id, canonical))

    async def scan_pending(self, *, limit=100):
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        return (
            await self._scan(RackPreparation, self._advance_preparation, limit)
            + await self._scan(Reel, self._advance, limit)
            + await self._scan_rack_jobs(limit)
        )

    async def periodic_terminal(self) -> bool:
        async with self.capabilities.session_factory() as session:
            for table in (RackPreparation, Reel):
                # A null deadline parks evidence for manual review or a new event.
                scheduled = table.pending & table.next_check_at_ms.is_not(None)
                if await session.scalar(select(table.id).where(scheduled).limit(1)) is not None:
                    return False
            if await self.racks.dispatch.pending_upper_id(session, source_kinds=XRAY_SOURCES):
                return False
        return True

    async def _scan_rack_jobs(self, limit):
        dispatch = self.racks.dispatch
        factory = self.capabilities.session_factory
        async with factory() as session:
            upper = await dispatch.pending_upper_id(session, source_kinds=XRAY_SOURCES)
        cursor, scanned = None, 0
        while upper is not None:
            async with factory() as session:
                ids = await dispatch.pending_ids(
                    session, source_kinds=XRAY_SOURCES, upper_id=upper, after_id=cursor, limit=limit
                )
            if not ids:
                break
            for identity in ids:
                await self._advance_pending_item(self._monitor_rack_job, identity)
            cursor = ids[-1]
            scanned += len(ids)
        return scanned

    async def _monitor_rack_job(self, session, identity):
        dispatch = self.racks.dispatch
        job = await dispatch.progress(session, job_id=identity)
        if job is None:
            return
        _, _, _, point = await self._lock_line(session, job.origin.work_line_id)
        if (
            job.pending
            and point
            and point.latest
            and point.latest.pending
            and point.latest.point == job.origin.point
        ):
            return
        await self.racks.observe(session, job, unix_ms(self.clock()))

    async def _scan(self, table, advance, limit):
        factory = self.capabilities.session_factory
        due = table.next_check_at_ms
        cutoff = unix_ms(self.clock())
        eligible = table.pending & (due <= cutoff)
        async with factory() as session:
            upper = await session.scalar(
                select(table.id).where(eligible).order_by(table.id.desc()).limit(1)
            )
        if upper is None:
            return 0
        cursor, scanned = None, 0
        while True:
            query = select(due, table.id).where(eligible, table.id <= upper)
            if cursor is not None:
                query = query.where(tuple_(due, table.id) > cursor)
            async with factory() as session:
                page = (await session.execute(query.order_by(due, table.id).limit(limit))).all()
            if not page:
                return scanned
            for _, identity in page:
                await self._advance_pending_item(advance, identity)
            cursor = tuple(page[-1])
            scanned += len(page)

    async def _advance_pending_item(self, advance, identity):
        try:
            await self._transaction(advance, identity)
        except Exception as error:
            log_exception(
                logger,
                "X-Ray advance failed",
                error,
                component="xray",
                phase="advance",
                context={"request_id": identity, "source": advance.__name__},
            )

    async def advance(self, identity):
        return await self._transaction(self._advance, identity)

    async def _transaction(self, advance, identity):
        for attempt in range(3):
            try:
                async with self.capabilities.session_factory() as session, session.begin():
                    if session.get_bind().dialect.name == "postgresql":
                        await session.connection(
                            execution_options={"isolation_level": "SERIALIZABLE"}
                        )
                    return await advance(session, identity)
            except (DBAPIError, EvidencePersistenceError) as error:
                if database_failure_code(error) != "40001":
                    raise
                if attempt == 2:
                    return "RETRY_LATER"

    async def _advance_preparation(self, session, identity):
        line_id = await session.scalar(
            select(RackPreparation.work_line_id).where(RackPreparation.id == identity)
        )
        if line_id is None:
            return "NOT_FOUND"
        _, _, _, point = await self._lock_line(session, line_id)
        prep = await session.get(RackPreparation, identity, with_for_update=True)
        if not prep or not prep.pending:
            return "COMPLETE"
        now_ms = unix_ms(self.clock())
        if prep.next_check_at_ms is None or prep.next_check_at_ms > now_ms:
            return "NOT_DUE"
        intent = await session.get(ReelOperation, prep.operation_id)
        reel = await session.get(Reel, intent.reel_key) if intent else None
        if reel is not None and not reel.conflict:
            # This pending queue can run before the reel queue sees newly committed facts.
            await self._read_evidence(session, reel)
        return await self.racks.advance(session, prep, point, now_ms, intent=intent, reel=reel)

    async def _lock_line(self, session, line_id):
        line = await session.get(WorkLine, line_id, with_for_update=True)
        codes = line.device_bindings if line else {}
        devices = {
            device.device_code: device
            for device in await session.scalars(
                select(Device)
                .where(
                    Device.work_line_id == line_id,
                    Device.device_code.in_(
                        [
                            code
                            for code in (codes.get(XRAY), codes.get(OUTPUT_ARM))
                            if code is not None
                        ]
                    ),
                )
                .order_by(Device.id)
                .with_for_update()
            )
        }
        arm = devices.get(codes.get(OUTPUT_ARM))
        point = await self.racks.lock_point(session, line, arm)
        return line, devices, arm, point

    async def _advance(self, session, identity):
        line_id = await session.scalar(select(Reel.work_line_id).where(Reel.id == identity))
        if line_id is None:
            return "NOT_FOUND"
        line, devices, arm, point = await self._lock_line(session, line_id)
        reel = await session.get(Reel, identity, with_for_update=True)
        if not reel.pending:
            return reel.wait_reason
        if reel.next_check_at_ms is None or reel.next_check_at_ms > unix_ms(self.clock()):
            return "NOT_DUE"
        reel.next_check_at_ms = 0
        original = devices.get(reel.device_code)
        configured = (
            line is not None
            and line.is_enabled
            and line.business_code == OWNER.domain
            and line.line_code == reel.workline_code
            and line.device_bindings.get(XRAY) == reel.device_code
            and original is not None
            and original.id == reel.device_id
        )

        prior_reason = reel.wait_reason
        reel.wait_reason = await self._progress(session, reel, arm, point, configured=configured)
        if reel.wait_reason != prior_reason and reel.wait_reason in {
            "OUTLET_WAIT",
            "OUTLET_DECISION_PENDING",
            "ARM_UNAVAILABLE",
            "ARM_BUSY",
            "TRANSIT_BIN_UNCONFIGURED",
            "RACK_READINESS_REQUIRED",
            "RACK_POINT_UNCONFIGURED",
            "RACK_POINT_MISMATCH",
            "RACK_CONFIGURATION_CHANGED",
            "RACK_POSITION_CONFLICT",
            "PUT_UNRESOLVED",
        }:
            logger.warning(
                "X-Ray outlet waiting",
                extra={
                    "workline_code": reel.workline_code,
                    "xray_reel_key": reel.id,
                    "wait_reason": reel.wait_reason,
                },
            )
        return reel.wait_reason

    async def _read_evidence(self, session, reel):
        events = list(
            await session.scalars(
                select(ReelEvent)
                .where(ReelEvent.reel_key == reel.id)
                .order_by(ReelEvent.receipt_id)
            )
        )
        facts, requests, conflict = select_events(events)
        actions = reel.actions
        views = {
            stage: await self.capabilities.ecs.get_command(
                session, owner=OWNER, command_code=action["command_code"]
            )
            for stage, action in actions.items()
        }
        reel.conflict = reel.conflict or conflict or command_evidence(reel, actions, views)
        if "ENTRY" in facts and not reel.conflict:
            for stage in set(event_actions(facts)):
                view = views.get(stage)
                if view and view.delivery_status in {"EXPIRED", "FAILED", "ABANDONED"}:
                    if await self.capabilities.ecs.is_delivery_proven_unaccepted(
                        session, owner=OWNER, command_code=view.command_code
                    ):
                        reel.conflict = "EVENT_FOR_UNACCEPTED_COMMAND"
                        break
        return facts, requests, views

    async def _progress(self, session, reel, arm, point, *, configured):
        facts, requests, views = await self._read_evidence(session, reel)
        report = await self._latest(session, reel, "REPORT")
        if report is not None and report.response is None:
            await self._read_response(session, report)
        reason = await self._advance_stage(
            session, reel, arm, point, configured, facts, requests, views, report
        )
        if not reel.pending or (
            reel.conflict
            and (report is None or report.response is not None)
            and not await self._awaiting_command_results(session, views)
        ):
            reel.next_check_at_ms = None
        return reason

    async def _advance_stage(
        self, session, reel, arm, point, configured, facts, requests, views, report
    ):
        actions = reel.actions
        if "ENTRY" not in facts:
            return "ENTRY_UNAVAILABLE"
        if reel.conflict:
            return reel.conflict
        if await self._confirm_destination(session, reel, facts, actions, views, report):
            return reel.conflict or ("COMPLETE" if not reel.pending else "DESTINATION_CONFIRMED")
        if "OUTLET_NG" in facts:
            return "PUT_UNRESOLVED"
        outlet = actions.get("OUTLET")
        put_result = terminal(views, "OUTLET")
        if outlet and failed(put_result):
            cleared = await self._exception_cleared(session, reel, views)
            if cleared:
                reel.arm_device_code = None
                reel.pending = False
                return "MANUAL_CLEARED"
            await self._notify_failed_put(session, reel, outlet)
            return "PUT_UNRESOLVED"
        if not configured:
            return "ORIGINAL_BINDING_UNAVAILABLE"
        if "NG" in actions:
            return "NG_RESULT_PENDING"
        if facts["ENTRY"].payload["scan_status"] == "NG":
            return "TECHNICAL_DISCHARGE_PENDING"

        stage = self._current_stage(facts, actions, views)
        if stage is None:
            return "STAGE_EVIDENCE_PENDING"
        source = facts[stage]
        request = requests.get(source.event_id)
        if request is not None and stage != "OUTLET":
            existing = actions.get(stage)
            if existing and not await self.capabilities.ecs.is_delivery_proven_unaccepted(
                session, owner=OWNER, command_code=existing["command_code"]
            ):
                return "NORMAL_COMMAND_UNRESOLVED"
            data = request.payload
            await self._ng(
                session,
                reel,
                stage,
                request,
                None,
                data["reason_code"],
                data["reason_message"],
                barcode=old_barcode(source.payload),
            )
            return "NG_RESULT_PENDING"
        if stage in actions:
            return "PUT_UNRESOLVED" if stage == "OUTLET" else "STAGE_EVIDENCE_PENDING"

        intent = await self._latest(session, reel, stage)
        if intent is None:
            return await self._request_decision(session, reel, stage, source, intent, point, facts)
        if intent.source_event_id != source.event_id:
            reel.conflict = "DECISION_SOURCE_CONFLICT"
            return reel.conflict
        if intent.response is None:
            await self._read_response(session, intent)
        if intent.response is None:
            return "OUTLET_DECISION_PENDING" if stage == "OUTLET" else "DECISION_PENDING"
        decision = intent.response
        outcome = decision["result"]
        if outcome == "WAIT":
            if intent.retry_at is not None:
                if intent.retry_at <= unix_ms(self.clock()):
                    return await self._request_decision(
                        session, reel, stage, source, intent, point, facts
                    )
                if not await self._awaiting_command_results(session, views):
                    reel.next_check_at_ms = intent.retry_at
            return "OUTLET_WAIT" if stage == "OUTLET" else "BUSINESS_WAIT"
        if stage == "OUTLET":
            reason = await self._put(
                session,
                reel,
                arm,
                source,
                intent,
                decision,
                point,
                original_barcode=old_barcode(facts["ENTRY"].payload),
            )
            if reason == "RACK_PREPARATION_PENDING" and point and point.latest:
                due = point.latest.next_check_at_ms
                if (
                    due
                    and due > unix_ms(self.clock())
                    and not await self._awaiting_command_results(session, views)
                ):
                    reel.next_check_at_ms = due
            return reason
        if outcome == "NG":
            await self._ng(
                session,
                reel,
                stage,
                source,
                intent,
                decision["reason_code"],
                decision["reason_message"],
            )
            return "NG_RESULT_PENDING"
        if stage == "VERIFY":
            if source.payload["scan_status"] != "OK":
                reel.conflict = "VERIFY_ALLOW_WITHOUT_DUAL_BARCODE"
                return reel.conflict
        if stage == "COUNT" and outcome == "OK":
            if decision["label_variables"]["ID"] != source.payload["template_id"]:
                reel.conflict = "COUNT_TEMPLATE_MISMATCH"
                return reel.conflict
        params = {
            "decision": outcome,
            "barcode": source.payload["new_barcode"]
            if stage == "VERIFY"
            else old_barcode(source.payload),
        }
        if outcome == "COUNT_REQUIRED":
            thickness = decision.get("reel_thickness")
            if thickness is None:
                reel.conflict = "COUNT_THICKNESS_MISSING"
                return reel.conflict
            params["reel_thickness"] = thickness
        if stage == "COUNT":
            params["label"] = {"variables": decision["label_variables"]}
        timeout = (
            TIMEOUTS[outcome] if outcome in TIMEOUTS else (40000 if stage == "COUNT" else 25000)
        )
        await self._command(
            session, reel, stage, source, intent, reel.device_code, COMMANDS[stage], timeout, params
        )
        return "STAGE_EVIDENCE_PENDING"

    @staticmethod
    def _current_stage(facts, actions, views):
        if "ENTRY" not in actions:
            return "ENTRY"
        entry_action = actions["ENTRY"]["params"]["decision"]
        if entry_action == "BYPASS_COUNT":
            if "OUTLET" in facts and not failed(terminal(views, "ENTRY")):
                return "OUTLET"
            return None if terminal(views, "ENTRY") else "ENTRY"
        count = facts.get("COUNT")
        if count is None:
            return None if terminal(views, "ENTRY") else "ENTRY"
        if count.payload["count_status"] != "OK":
            return None
        if "COUNT" not in actions:
            return "COUNT"
        if "VERIFY" not in facts:
            return None if terminal(views, "COUNT") else "COUNT"
        if "VERIFY" not in actions:
            return "VERIFY"
        if "OUTLET" in facts and not failed(terminal(views, "VERIFY")):
            return "OUTLET"
        return None if terminal(views, "VERIFY") else "VERIFY"

    async def _confirm_destination(self, session, reel, facts, actions, views, report):
        ng_event = facts.get("NG")
        ng_result, put_result = terminal(views, "NG"), terminal(views, "OUTLET")
        ng_action = actions.get("NG")
        placed = succeeded(put_result)
        discharged = ng_event is not None or succeeded(ng_result)
        outlet_ng = facts.get("OUTLET_NG")
        if outlet_ng is not None:
            data = outlet_ng.payload
            action = actions.get("OUTLET")
            view = views.get("OUTLET")
            destination = {
                "type": "NG",
                "stage": "OUTLET",
                "ng_location_code": data["ng_location_code"],
            }
            if (
                discharged
                or placed
                or "OUTLET" not in facts
                or action is None
                or view is None
                or view.needs_reconciliation
                or view.task_type not in {"PUT_TO_RACK", "PUT_TO_BIN"}
                or data["barcode"] != action["params"]["barcode"]
                or (
                    reel.destination != destination
                    if reel.destination is not None
                    else reel.arm_device_code != action["device_code"]
                )
            ):
                reel.conflict = "DESTINATION_CONFLICT"
                return True
            if not failed(put_result):
                return False
            reel.arm_device_code = None
            ng_event = outlet_ng
            discharged = True
        elif discharged:
            stage = ng_event.payload["stage"] if ng_event else ng_action["phase"]
            if (
                placed
                or "OUTLET" in facts
                or ng_conflicts(stage, facts, actions, views)
                or (ng_event and succeeded(ng_result) and stage != ng_action["phase"])
                or (reel.destination and reel.destination != {"type": "NG", "stage": stage})
            ):
                reel.conflict = "DESTINATION_CONFLICT"
                return True
            destination = {"type": "NG", "stage": stage}
        elif placed:
            destination = actions["OUTLET"].get("rack_locator", {"type": "TRANSIT_BIN"})
            if reel.destination and reel.destination != destination:
                reel.conflict = "DESTINATION_CONFLICT"
                return True
            reel.arm_device_code = None
        else:
            return reel.destination is not None

        reel.destination = destination
        if report is None:
            base = {"workline_code": reel.workline_code}
            if discharged:
                data = ng_event.payload if ng_event else {}
                operation, model = self.requests["NG_REPORT"]
                payload = model(
                    **base,
                    stage=destination["stage"],
                    barcode=old_barcode(facts["ENTRY"].payload) or old_barcode(data),
                    occurred_at=ng_event.timestamp if ng_event else ng_result["finish_time"],
                    reason_code=(
                        data.get("reason_code", "DEVICE_NG_DISCHARGED")
                        if ng_event
                        else ng_action["reason_code"]
                    ),
                    reason_message=data["reason"] if ng_event else ng_action["params"]["reason"],
                )
                await self._send(session, reel, "REPORT", operation, payload, ng_event)
            else:
                outlet = facts["OUTLET"].payload
                operation, model = self.requests["PUT_REPORT"]
                payload = model(
                    **base,
                    barcode=outlet.get("new_barcode") or old_barcode(outlet),
                    to_locator=destination,
                    occurred_at=put_result["finish_time"],
                )
                await self._send(session, reel, "REPORT", operation, payload)
        else:
            reel.pending = report.response is None or await self._awaiting_command_results(
                session, views
            )
        return True

    async def _awaiting_command_results(self, session, views):
        for view in views.values():
            if view is None or view.result is not None:
                continue
            if view.delivery_status not in {"FAILED", "EXPIRED", "ABANDONED"}:
                return True
            if not await self.capabilities.ecs.is_delivery_proven_unaccepted(
                session, owner=OWNER, command_code=view.command_code
            ):
                return True
        return False

    async def _request_decision(self, session, reel, stage, source, intent, point, facts=None):
        if intent and intent.source_event_id != source.event_id:
            reel.conflict = "DECISION_SOURCE_CONFLICT"
            return reel.conflict
        await self._send(
            session,
            reel,
            stage,
            self.requests[stage][0],
            self._decision_request(reel, stage, source, facts),
            source,
            intent,
            rack_basis=point.request_basis if stage == "OUTLET" and point else None,
        )
        return "DECISION_PENDING"

    def ecs_dispatch_authorizer(self, command):
        if command.task_type != "PUT_TO_RACK":
            return None
        return partial(self._authorize_rack_put, command=command)

    def transport_dispatch_authorizer(self, task):
        if task.kind == "RACK_MOVE" and task.frozen.get("source", {}).get("kind") == "RACK":
            return partial(self.racks.dispatch.authorize_queued_entry, task=task)
        return None

    async def _authorize_rack_put(self, session, *, command):
        reel_key, _, stage = (command.call_key or "").rpartition(":")
        if not reel_key or stage != "OUTLET":
            return PauseReason.PRE_GATE_VALIDATION
        reel = await session.get(Reel, reel_key)
        outlet = (reel.actions or {}).get("OUTLET") if reel is not None else None
        if (
            not isinstance(outlet, dict)
            or outlet.get("command_code") != command.command_code
            or outlet.get("device_code") != command.device_code
            or not isinstance(point := outlet.get("rack_point"), str)
            or not point
        ):
            return PauseReason.PRE_GATE_VALIDATION
        # The HTTP guard uses its own transaction. Keep rack progression fenced until it exits.
        line = await session.get(WorkLine, reel.work_line_id, with_for_update={"read": True})
        if (
            line is None
            or not line.is_enabled
            or line.business_code != OWNER.domain
            or line.position_bindings.get("RETURN_RACK") != point
            or line.device_bindings.get(OUTPUT_ARM) != command.device_code
        ):
            return PauseReason.PRE_GATE_VALIDATION
        if await self.racks.dispatch.has_position_conflict(
            session, point=point, lock_xray_arrivals=True
        ):
            return PauseReason.RACK_POSITION_CONFLICT
        return None

    async def _put(self, session, reel, arm, source, intent, decision, point, *, original_barcode):
        context = {}
        if decision["result"] == "ACCEPT" and decision["target_locator"]["type"] == "TRANSIT_BIN":
            model = PutToBin
            line = await session.get(WorkLine, reel.work_line_id)
            location_id = line.position_bindings.get("TRANSIT_BIN") if line else None
            if not isinstance(location_id, str) or not location_id:
                return "TRANSIT_BIN_UNCONFIGURED"
            target = {
                "location_id": location_id,
                "location_type": "ONE_LAYER_RACK",
                "bin_type": "1",
                "bin_location": choice(tuple("ABCD")),
                "bin_cell_location": 8,
            }
        else:
            reason, rack = await self.racks.target(
                session,
                reel,
                point,
                intent,
                unix_ms(self.clock()),
                barcode=original_barcode,
            )
            if reason == "RACK_REDECIDE":
                return await self._request_decision(session, reel, "OUTLET", source, intent, point)
            if rack is None:
                return reason
            target, context = rack
            model = PutToRack
        if arm is None:
            return "ARM_UNAVAILABLE"
        if await session.scalar(
            select(Reel.id)
            .where(
                Reel.arm_device_code.is_not(None),
                or_(
                    Reel.work_line_id == reel.work_line_id, Reel.arm_device_code == arm.device_code
                ),
                Reel.id != reel.id,
            )
            .limit(1)
        ):
            return "ARM_BUSY"
        if model is PutToRack and await self.racks.dispatch.has_position_conflict(
            session, point=context["rack_point"], lock_xray_arrivals=True
        ):
            return "RACK_POSITION_CONFLICT"
        if model is PutToRack:
            target = {**target, "rack_face": ecs_rack_face(target["rack_face"])}
        await self._command(
            session,
            reel,
            "OUTLET",
            source,
            intent,
            arm.device_code,
            model,
            90000,
            {
                "target": target,
                "barcode": source.payload.get("new_barcode") or old_barcode(source.payload),
            },
            **context,
        )
        reel.arm_device_code = arm.device_code
        return "PUT_UNRESOLVED"

    async def _notify_failed_put(self, session, reel, outlet):
        if reel.actions.get("EXCEPTION_NOTIFY"):
            return
        model = ExceptionNotify(
            exception_code="PUT_FAILED",
            action_required="MANUAL_CHECK",
            source_command_code=outlet["command_code"],
        )
        try:
            async with session.begin_nested():
                call_key = f"{reel.id}:EXCEPTION_NOTIFY"
                view = await self.capabilities.ecs.create(
                    session,
                    owner=OWNER,
                    call_key=call_key,
                    device_code=outlet["device_code"],
                    timeout_ms=0,
                    command=model,
                )
                reel.actions = {
                    **reel.actions,
                    "EXCEPTION_NOTIFY": {
                        "command_code": view.command_code,
                        "call_key": call_key,
                        "device_code": outlet["device_code"],
                        "source_command_code": outlet["command_code"],
                    },
                }
        except Exception as error:
            log_exception(
                logger,
                "X-Ray exception notification was not persisted",
                error,
                component="xray",
                phase="exception_notify",
                context={"request_id": reel.id},
            )

    async def _exception_cleared(self, session, reel, views):
        action = reel.actions.get("EXCEPTION_NOTIFY")
        if not action:
            return False
        view = views.get("EXCEPTION_NOTIFY")
        if view is None:
            view = await self.capabilities.ecs.get_command(
                session, owner=OWNER, command_code=action["command_code"]
            )
        if view is None or view.result is None or view.result.get("result") != "SUCCESS":
            return False
        try:
            resolution = ExceptionNotifyResult.model_validate(view.result.get("data"))
            return resolution.resolution == "CLEARED"
        except ValidationError:
            return False

    async def _ng(self, session, reel, stage, source, intent, code, message, *, barcode=None):
        params = {
            "decision": "NG",
            "reason": message,
            "barcode": barcode or old_barcode(source.payload),
        }
        await self._command(
            session,
            reel,
            "NG",
            source,
            intent,
            reel.device_code,
            COMMANDS[stage],
            TIMEOUTS["NG"],
            params,
            phase=stage,
            reason_code=code,
        )

    async def _command(
        self,
        session,
        reel,
        action,
        source,
        intent,
        device_code,
        model,
        timeout_ms,
        fields,
        **context,
    ):
        params = model(source_event_id=source.event_id, **fields)
        call_key = f"{reel.id}:{action}"
        view = await self.capabilities.ecs.create(
            session,
            owner=OWNER,
            call_key=call_key,
            device_code=device_code,
            timeout_ms=timeout_ms,
            command=params,
        )
        reel.actions = {
            **reel.actions,
            action: {
                "command_code": view.command_code,
                "message_id": view.message_id,
                "call_key": call_key,
                "device_code": device_code,
                "params": params.model_dump(mode="json", exclude_none=True),
                "operation_id": intent.operation_id if intent else None,
                **context,
            },
        }
        if trace := current_trace.get():
            after_commit(
                session,
                partial(
                    trace.log,
                    "ecs_command_registered",
                    wms_operation_id=intent.operation_id if intent else None,
                    command_code=view.command_code,
                ),
            )

    @staticmethod
    async def _latest(session, reel, stage):
        return await session.scalar(
            select(ReelOperation)
            .where(ReelOperation.reel_key == reel.id, ReelOperation.stage == stage)
            .order_by(ReelOperation.round.desc())
            .limit(1)
        )

    async def _send(
        self,
        session,
        reel,
        stage,
        operation,
        payload,
        source=None,
        previous=None,
        *,
        rack_basis=None,
    ):
        identity = str(uuid7())
        reference = await self.capabilities.wms.send(session, payload, operation_id=identity)
        session.add(
            ReelOperation(
                operation_id=identity,
                operation=operation,
                reel_key=reel.id,
                stage=stage,
                message_id=reference.message_id,
                round=previous.round + 1 if previous else 1,
                source_event_id=source.event_id if source else None,
                rack_basis=rack_basis,
            )
        )

    async def _read_response(self, session, intent):
        saved = await self.capabilities.wms.get_result(
            session,
            message_id=intent.message_id,
            operation=intent.operation,
            operation_id=intent.operation_id,
        )
        if saved.response_state != "VALID":
            return
        if intent.stage == "REPORT":
            if saved.response_code in ("RECORDED", "DUPLICATE") and saved.response_data == {}:
                intent.response = {"code": saved.response_code}
            return
        if saved.response_code != "DECIDED":
            return
        try:
            decision = DECISIONS[intent.stage].validate_python(saved.response_data)
        except ValidationError:
            return
        if decision.result == "WAIT":
            received_at = saved.response_received_at_ms
            if received_at is None:
                return
            intent.retry_at = received_at + decision.retry_after_ms
        intent.response = decision.model_dump(mode="json")

    def _decision_request(self, reel, stage, event, facts):
        model = self.requests[stage][1]
        data = event.payload
        base = dict(
            workline_code=reel.workline_code,
            barcode=old_barcode(data),
        )
        if stage == "ENTRY":
            return model(**base, scanned_at=event.timestamp)
        if stage == "COUNT":
            return model(
                **base,
                actual_qty=data["qty"],
                template_id=data["template_id"],
                observed_at=event.timestamp,
            )
        if stage == "VERIFY":
            return model(
                **base,
                scan_status=data["scan_status"],
                actual_qty=facts["COUNT"].payload["qty"],
                new_barcode=data.get("new_barcode"),
                reason_code=data.get("reason_code"),
                reason_message=data.get("reason_message"),
                scanned_at=event.timestamp,
            )
        return model(
            workline_code=reel.workline_code,
            barcode=data.get("new_barcode") or old_barcode(data),
            mode=data["mode"],
            new_barcode=data.get("new_barcode"),
            observed_at=event.timestamp,
        )
