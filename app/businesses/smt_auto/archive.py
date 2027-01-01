"""Inbound retention of original ownership and independent rack recovery evidence."""

from dataclasses import asdict

from sqlalchemy import delete, select, update

from app.businesses._components.rack_dispatch.contracts import (
    Coverage,
    DirectHandoff,
    FactRef,
    PointDemand,
)
from app.core.strict_json import canonical_digest
from app.integrations.wms_callback import CallbackResponse

from .models import (
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoInboundPlate,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
    SortingDecisionRound,
    SortingMaterial,
    SortingRack,
)

RETENTION_MS = 7 * 24 * 60 * 60 * 1000
_TERMINAL = {"COMPLETED", "CANCELLED"}
_DETAILS = (
    SortingDecisionRound,
    SortingMaterial,
    AutoBinWork,
    SortingRack,
    AutoTaskRequest,
    AutoTaskInput,
)


async def archive_guard(ctx, payload):
    task = await ctx.session.get(AutoTask, payload.task_id, populate_existing=True)
    if (
        task is not None
        and task.business_type == "inbound"
        and task.status in _TERMINAL
        and task.details_cleaned
        and task.details_cleaned_at_ms is not None
    ):
        return CallbackResponse(
            409,
            {
                "operation_id": ctx.operation_id,
                "code": "CONFLICT",
                "timestamp": task.details_cleaned_at_ms,
                "data": {"reason_code": "STATE_CONFLICT"},
            },
            "conflict",
        )
    return None


def _fact(data):
    return FactRef(data["kind"], tuple(data["key"]), tuple(data["version"]))


def archived_facts(task, progress, point):
    """Restore coverage only for the exact independently recoverable public job."""
    if not task.details_cleaned or task.status not in _TERMINAL:
        return None
    try:
        saved = task.rack_retention_basis[progress.id]
        if (
            task.business_type != "inbound"
            or task.direct_obligations_closed_at_ms != saved["closed_at"]
            or task.details_cleaned_at_ms is None
            or saved["point"] != asdict(point)
            or saved["origin"] != canonical_digest(asdict(progress.origin))
            or saved["position_action_id"] != progress.position_action_id
            or saved["position"] != progress.actual_position
            or saved["face"] != progress.actual_face
            or not set(saved["action_ids"]) <= {a.id for a in progress.actions}
        ):
            return None
        scope = (
            point.owner_domain,
            str(point.work_line_id),
            point.job_id,
            point.rack_id,
            point.point,
        )
        coverage = tuple(
            Coverage(
                row["collection"],
                tuple(row["scope"]),
                _fact(row["anchor"]),
                tuple(_fact(fact) for fact in row["rows"]),
            )
            for row in saved["coverage"]
        )
        if not coverage or any(row.scope != scope for row in coverage):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return PointDemand(point, "NONE", coverage), DirectHandoff(point, "CLEAR", coverage)


def _last_consumption(task, details):
    """A terminal task can still own late results, including after force close."""
    closed = max(task.closed_at_ms, task.direct_obligations_closed_at_ms or 0)
    if any(row.disposition == "BLOCKED" for row in details[AutoTaskInput]):
        return None
    for request in details[AutoTaskRequest]:
        if request.unresolved or request.consumed_at_ms is None:
            return None
        closed = max(closed, request.consumed_at_ms)
    for decision in details[SortingDecisionRound]:
        if (
            decision.business_type != "inbound"
            or decision.unresolved
            or decision.consumed_at_ms is None
            or decision.round_state in ("REQUESTED", "UNKNOWN", "CONFLICT")
        ):
            return None
        closed = max(closed, decision.consumed_at_ms)
    for rack in details[SortingRack]:
        if (
            rack.assignment_kind not in ("INBOUND_SOURCE_RACK", "BIN_SOURCE_FACE")
            or rack.work_line_id not in (None, task.work_line_id)
            or rack.pending
            or rack.status not in _TERMINAL
            or rack.arrival_state in ("REQUESTED", "UNKNOWN")
            or rack.departure_state in ("WAITING", "READY", "UNKNOWN")
        ):
            return None
        closed = max(closed, rack.closed_at_ms or 0, rack.departure_observed_at_ms or 0)
    for work in details[AutoBinWork]:
        if (
            work.work_line_id != task.work_line_id
            or work.association != "TASK"
            or work.pending
            or work.status not in _TERMINAL
            or work.production_hold_reason is not None
            or (work.release_command_code and work.release_consumed_at_ms is None)
        ):
            return None
        closed = max(closed, work.release_consumed_at_ms or 0)
    for plate in details[SortingMaterial]:
        if (
            plate.business_type != "inbound"
            or plate.work_line_id != task.work_line_id
            or plate.workline_code != task.workline_code
            or plate.pending
            or plate.business_status not in _TERMINAL
            or plate.review_reason is not None
            or plate.direct_obligations_closed_at_ms is None
            or plate.execution_state == "UNKNOWN"
            or plate.pick_state in ("PENDING", "SENT", "UNKNOWN")
            or plate.put_state in ("PENDING", "SENT", "UNKNOWN")
            or plate.report_state not in ("NOT_REQUIRED", "RECORDED", "DUPLICATE")
            or (plate.report_required and plate.report_consumed_at_ms is None)
            or (plate.report_message_id is not None and plate.report_consumed_at_ms is None)
            or (plate.pick_command_code and plate.pick_consumed_at_ms is None)
            or (plate.put_command_code and plate.put_consumed_at_ms is None)
        ):
            return None
        closed = max(
            closed,
            plate.direct_obligations_closed_at_ms,
            plate.pick_consumed_at_ms or 0,
            plate.put_consumed_at_ms or 0,
            plate.report_consumed_at_ms or 0,
        )
    return closed


def _physical_deletion_order(plates, rounds):
    dependencies = {}
    for plate in plates:
        dependencies[AutoInboundPlate, plate.id] = {
            node
            for node in (
                (AutoInboundDecisionRound, plate.grant_round_id),
                (AutoInboundPlate, plate.authorized_by_material_id),
            )
            if node[1] is not None
        }
    for round_ in rounds:
        dependencies[AutoInboundDecisionRound, round_.id] = {
            node
            for node in (
                (AutoInboundPlate, round_.plate_id),
                (AutoInboundPlate, round_.trigger_plate_id),
                (AutoInboundDecisionRound, round_.previous_round_id),
            )
            if node[1] is not None
        }
    order = []
    while dependencies:
        referenced = set().union(*dependencies.values())
        if not referenced <= dependencies.keys():
            return None
        leaves = dependencies.keys() - referenced
        if not leaves:
            return None
        order.append(leaves)
        for node in leaves:
            del dependencies[node]
    return order


class Archive:
    def __init__(self, flow, racks):
        self.flow = flow
        self.racks = racks

    async def _force_close_verified(self, session, task, requests):
        original = next((row for row in reversed(requests) if row.purpose == "COMPLETION"), None)
        if (
            self.flow is None
            or original is None
            or original.operation != "sorting.task.completion_confirm@v1"
            or original.requested_plan_revision != task.plan_revision
            or original.request_data
            != {"task_id": task.task_id, "last_applied_plan_revision": task.plan_revision}
            or original.completion_result != {"result": "COMPLETED"}
        ):
            return False
        result = await self.flow.requests.get_result(
            session,
            message_id=original.message_id,
            operation=original.operation,
            operation_id=original.operation_id,
        )
        return (
            (result.message_id, result.operation, result.operation_id)
            == (original.message_id, original.operation, original.operation_id)
            and result.availability == "FOUND"
            and result.response_state == "VALID"
            and result.http_status == 200
            and result.response_code == "DECIDED"
            and result.response_data == original.completion_result
            and original.response_snapshot
            == dict(
                http_status=200,
                code="DECIDED",
                timestamp=result.response_timestamp,
                data=result.response_data,
            )
            and await self.flow._released_bins(session, task) is not None
        )

    async def clean(
        self, session, *, task_id, now_ms, nowait=False, archive_ticket: str | None = None
    ):
        """Only an offline operator can supply a verified backup reference for this task."""
        from app.businesses._components.rack_dispatch.service import AUTO_SOURCES, ROLLER_SOURCES

        from .locking import lock_line

        task = await session.get(AutoTask, task_id)
        if task is None or task.business_type != "inbound" or task.status not in _TERMINAL:
            return False
        dispatch = self.racks.dispatch
        await lock_line(session, dispatch, task.work_line_id, task_id=task_id, nowait=nowait)
        await session.refresh(task)
        if (
            task.business_type != "inbound"
            or task.status not in _TERMINAL
            or task.details_cleaned
            or task.closed_at_ms is None
            or task.pending
            or not isinstance(archive_ticket, str)
            or not archive_ticket.strip()
        ):
            return False
        details = {
            model: tuple(
                await session.scalars(
                    select(model)
                    .where(model.task_id == task_id)
                    .order_by(model.id)
                    .execution_options(populate_existing=True)
                )
            )
            for model in _DETAILS
        }
        closed = _last_consumption(task, details)
        if closed is None or now_ms < closed + RETENTION_MS:
            return False
        if task.status == "CANCELLED":
            if task.plan_revision != 0:
                if not await self._force_close_verified(session, task, details[AutoTaskRequest]):
                    return False
            elif not any(
                row.operation == "sorting.task.cancel@v1"
                and row.disposition == "APPLIED"
                and row.effective_request.get("cancel_scope") == "TASK"
                for row in details[AutoTaskInput]
            ):
                return False
            elif task.prepare_accepted_at_ms is not None:
                if (
                    self.flow is None
                    or await self.flow.cancelled_retention_closed_at(session, task, now_ms=now_ms)
                    is None
                ):
                    return False
            elif any(rows for model, rows in details.items() if model is not AutoTaskInput):
                return False
        elif self.flow is None or not await self.flow.retention_basis(session, task, now_ms=now_ms):
            return False
        if await dispatch.jobs(
            session,
            work_line_id=task.work_line_id,
            source_kinds=(*AUTO_SOURCES, *ROLLER_SOURCES),
            task_id=task_id,
            pending=True,
        ):
            return False
        order = _physical_deletion_order(details[SortingMaterial], details[SortingDecisionRound])
        if order is None:
            return False
        await session.execute(
            update(AutoInboundPlate)
            .where(AutoInboundPlate.task_id == task_id)
            .values(
                final_decision_round_id=None,
                current_decision_round_id=None,
                next_source_material_id=None,
                next_source_action_consumed_at_ms=None,
            )
        )
        await session.execute(
            update(AutoTaskInput)
            .where(AutoTaskInput.task_id == task_id)
            .values(canonical_input_id=None)
        )
        for leaves in order:
            for model in (AutoInboundPlate, AutoInboundDecisionRound):
                ids = [record_id for row_model, record_id in leaves if row_model is model]
                if ids:
                    await session.execute(
                        delete(model).where(model.task_id == task_id, model.id.in_(ids))
                    )
        for model, rows in details.items():
            if not rows:
                continue
            if model not in (SortingMaterial, SortingDecisionRound):
                await session.execute(delete(model).where(model.task_id == task_id))
            if (
                await session.scalar(select(model.id).where(model.task_id == task_id).limit(1))
                is not None
            ):
                raise RuntimeError("incomplete sorting task archive")
        task.direct_obligations_closed_at_ms = closed
        task.rack_retention_basis = {"archive_ticket": archive_ticket.strip()}
        task.issued_data = {}
        task.confirmation_basis = None
        task.details_cleaned = True
        task.details_cleaned_at_ms = now_ms
        return True
