"""Stop new intents immediately. Drain only previously registered identities."""

from sqlalchemy import or_, select

from app.businesses._components.sorting_task.material_models import (
    SortingBin,
    SortingDecisionRound,
    SortingMaterial,
)
from app.integrations.ecs_command.contracts import ResultEnvelope

from ._execution_facts import notification_cleared, observe_arm_result, read_decision
from .ecs_command import ArmResult
from .inbound_contracts import Reject, Retry, SourceAbsent, Target
from .material_state import decision_received, finish_cancel, put_succeeded
from .outbound_contracts import EMPTY_DECISION, validate_material_decision
from .work_plan_contracts import Wait


async def reopen_target_bin(session, material):
    # Follow the exact grant chain. A delayed cancellation must never change a
    # newer WORK_PLAN for the same target bin.
    work = await session.get(SortingBin, material.sorting_bin_id)
    if (
        not work
        or work.task_id != material.task_id
        or work.terminal_basis
        or work.cancelled_at_ms is not None
    ):
        return
    seen = set()
    while material and material.id not in seen:
        seen.add(material.id)
        grant = await session.get(SortingDecisionRound, material.grant_round_id)
        if (
            grant is None
            or grant.task_id != work.task_id
            or grant.operation_id != material.grant_operation_id
        ):
            return
        if grant.purpose == "WORK_PLAN":
            if (
                grant.sorting_bin_id == work.id
                and grant.result == "READY"
                and not await session.scalar(
                    select(SortingDecisionRound.id).where(
                        SortingDecisionRound.previous_round_id == grant.id
                    )
                )
            ):
                grant.error_code = "SOURCE_WITHDRAWN"
            return
        if grant.material_id is None:
            return
        material = await session.get(SortingMaterial, grant.material_id)
        if (
            material is None
            or material.task_id != work.task_id
            or material.sorting_bin_id != work.id
        ):
            return


async def stop_materials(session, task_id, now_ms, basis, *, rack_ids=None):
    query = select(SortingMaterial).where(
        SortingMaterial.task_id == task_id,
        SortingMaterial.parent_cancelled_at_ms.is_(None),
    )
    if rack_ids is not None:
        if not rack_ids:
            return
        bins = select(SortingBin.id).where(
            SortingBin.task_id == task_id, SortingBin.sorting_rack_id.in_(rack_ids)
        )
        query = query.where(
            or_(
                SortingMaterial.sorting_rack_id.in_(rack_ids),
                SortingMaterial.sorting_bin_id.in_(bins),
            )
        )
    open_round = (
        select(SortingDecisionRound.id)
        .where(
            SortingDecisionRound.task_id == SortingMaterial.task_id,
            SortingDecisionRound.material_id == SortingMaterial.id,
            SortingDecisionRound.unresolved,
        )
        .exists()
    )
    for material, unresolved in await session.execute(
        query.add_columns(open_round).order_by(SortingMaterial.id).with_for_update()
    ):
        if (
            rack_ids is not None
            and material.flow_kind == "PUTAWAY"
            and material.sorting_rack_id in rack_ids
            and material.business_status == "OPEN"
            and material.next_source_material_id is None
        ):
            await reopen_target_bin(session, material)
        material.parent_cancelled_at_ms = now_ms
        material.parent_cancel_operation_id = basis.get("operation_id")
        material.parent_cancel_basis = basis
        finish_cancel(material, now_ms, unresolved=unresolved)


async def drain_material(session, flow, material, owner, now_ms):
    for phase in ("pick", "put"):
        code = getattr(material, phase + "_command_code")
        if not code or getattr(material, phase + "_consumed_at_ms") is not None:
            continue
        await observe_arm_result(flow.ecs, session, material, phase, owner=owner)
        raw = getattr(material, phase + "_result_snapshot")
        if not raw:
            continue
        result = ResultEnvelope.model_validate(raw)
        command = (material.source_arrival_snapshot or {}).get(phase + "_command")
        if phase == "put" and material.flow_kind == "PUTAWAY":
            command = (material.target_snapshot or {}).get("put_command")
        if (
            not command
            or result.command_code != code
            or result.device_code != command.get("device_code")
        ):
            continue
        data = ArmResult.model_validate(result.data)
        if result.result == "SUCCESS" and data.actual_qty == 1:
            if phase == "put":
                put_succeeded(material, result, now_ms)
            else:
                material.pick_state = "SUCCEEDED"
                material.pick_consumed_at_ms = now_ms
                material.execution_state = "AT_SCAN"
        elif result.result == "FAILED":
            setattr(material, phase + "_state", "FAILED")
            setattr(material, phase + "_consumed_at_ms", now_ms)
            material.execution_state = "FAILED"
            material.physical_failure_code = data.pick_and_put_result
            material.physical_failure_basis = raw
    snapshot = material.source_arrival_snapshot or {}
    notify = snapshot.get("exception_notify")
    if (
        notify
        and notify.get("consumed_at_ms") is None
        and await notification_cleared(flow.ecs, session, owner, notify)
    ):
        material.source_arrival_snapshot = {
            **snapshot,
            "exception_notify": {**notify, "consumed_at_ms": now_ms},
        }
    unresolved = await drain_decisions(session, flow, material, now_ms)
    finish_cancel(material, now_ms, unresolved=unresolved)
    return material


async def drain_decisions(session, flow, material, now_ms, *, superseded_only=False):
    """Consume terminal responses without granting new work or changing a newer scan."""
    query = select(SortingDecisionRound).where(
        SortingDecisionRound.task_id == material.task_id,
        SortingDecisionRound.material_id == material.id,
        SortingDecisionRound.unresolved,
    )
    if superseded_only:
        query = query.where(
            SortingDecisionRound.purpose == "MATERIAL_DECIDE",
            SortingDecisionRound.id < material.current_decision_round_id,
        )
    unresolved = False
    for decision in await session.scalars(
        query.order_by(SortingDecisionRound.id).with_for_update()
    ):
        response = await read_decision(flow.requests, session, decision)
        if response is None:
            unresolved = True
            continue
        data = response.response_data
        if decision.purpose == "MATERIAL_DECIDE":
            try:
                if material.flow_kind != "PUTAWAY":
                    validate_material_decision("bin" if material.bin_work_id else "rack", data)
                elif data["result"] == "WAIT":
                    Wait.model_validate(data)
                elif data["result"] == "REJECT":
                    Reject.model_validate(data)
                elif (
                    data["result"] != "ACCEPT"
                    or Target.model_validate(data["target"]).bin_code
                    != decision.request_data["target_bin_code"]
                ):
                    raise ValueError("invalid target")
            except (TypeError, KeyError, ValueError):
                unresolved = True
                continue
        elif decision.purpose == "EMPTY_DECIDE":
            try:
                if material.flow_kind == "PUTAWAY":
                    {"RETRY": Retry, "SOURCE_ABSENT": SourceAbsent, "WAIT": Wait}[
                        data["result"]
                    ].model_validate(data)
                else:
                    EMPTY_DECISION.validate_python(data)
            except (TypeError, KeyError, ValueError):
                unresolved = True
                continue
            if data["result"] == "WAIT":
                decision.wait_recorded_at_ms = now_ms
                decision.retry_after_ms = data["retry_after_ms"]
                decision.next_eligible_at_ms = now_ms + decision.retry_after_ms
        decision.response_snapshot = dict(
            http_status=200,
            code="DECIDED",
            data=response.response_data,
            timestamp=response.response_timestamp,
        )
        decision.response_recorded_at_ms = decision.consumed_at_ms = now_ms
        decision.unresolved = False
        if (
            decision.purpose == "MATERIAL_DECIDE"
            and decision.id == material.current_decision_round_id
        ):
            decision_received(material, decision)
            if material.decision_state in ("ACCEPTED", "REJECTED"):
                material.final_decision_round_id = decision.id
            if isinstance(data.get("next_source_action"), dict):
                material.next_source_action = data["next_source_action"]
    return unresolved
