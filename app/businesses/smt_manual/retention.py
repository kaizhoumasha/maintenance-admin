"""Original manual work can outlive the task and its periodic scheduling."""

from sqlalchemy import String, cast, func, literal, select, union_all

from app.businesses._components.bin_roller.models import (
    BinPassage,
    BinReturn,
    FaceWork,
    WorklineState,
)
from app.businesses._components.rack_dispatch.models import RackAction, RackJob
from app.integrations.ecs_command.protocol import PROTOCOL as ECS
from app.integrations.wms_transport.protocol import PROTOCOL as TRANSPORT

from .models import ManualRequest, ManualTask


def _unreleased_entry():
    # Older cancelled entries may contain only the last observed rejection.
    # That is not proof that the original submission responsibility was released.
    basis = RackJob.closure_basis
    proof = basis["responsibility_release"]
    released = (
        (RackJob.current_action_id == RackAction.id)
        & (basis["action_id"].as_string() == RackAction.id)
        & (proof["kind"].as_string() == "SUBMIT_REJECTION")
        & (proof["transport_task_id"].as_string() == RackAction.transport_task_id)
        & (proof["operation_id"].as_string() == RackAction.submit_operation_id)
        & (proof["submission_target"].as_string() == RackAction.submit_target)
        & (
            cast(proof["submission_message_id"], String)
            == cast(RackAction.submit_message_id, String)
        )
        & (proof["response_data"]["transport_task_id"].as_string() == RackAction.transport_task_id)
        & (
            (
                (cast(proof["http_status"], String) == "422")
                & (proof["response_code"].as_string() == "REJECTED")
            )
            | (
                (cast(proof["http_status"], String) == "409")
                & (proof["response_code"].as_string() == "CONFLICT")
            )
        )
    )
    return (
        (RackJob.state == "NOT_ARRIVED")
        & (RackAction.kind == "ENTER")
        & (RackAction.phase == "REGISTERED")
        & ~func.coalesce(released, False)
    )


def manual_references():
    message = func.coalesce(RackAction.message_id, RackAction.submit_message_id)
    return union_all(
        select(RackJob.work_line_id, message.label("message_id"))
        .join(RackAction, RackAction.job_id == RackJob.id)
        .where(
            RackJob.owner_domain == "smt_manual",
            message.is_not(None),
            RackJob.pending | _unreleased_entry(),
        ),
        select(ManualRequest.work_line_id, ManualRequest.message_id).where(
            (ManualRequest.state.in_(("REQUESTED", "CONFLICT")))
            | select(ManualTask.task_id)
            .where(
                ManualTask.task_id == ManualRequest.task_id,
                ManualTask.status.in_(("PREPARING", "EXECUTING")),
            )
            .exists()
        ),
    ).subquery()


def manual_http_ids():
    # Reliable cleanup already collects roller references through its scoped readers.
    return union_all(
        select(manual_references().c.message_id),
        *(
            select(column).where(
                FaceWork.owner_domain == "smt_manual",
                FaceWork.closed_at.is_(None),
                column.is_not(None),
            )
            for column in (FaceWork.feed_message_id, FaceWork.return_message_id)
        ),
        select(WorklineState.drain_message_id).where(
            WorklineState.owner_domain == "smt_manual",
            WorklineState.drain_phase != "IDLE",
            WorklineState.drain_message_id.is_not(None),
        ),
    ).subquery()


def roller_delivery_keys():
    """ECS uses command_code and Transport uses transport_task_id as business_key."""
    return union_all(
        *(
            select(literal(protocol), key).where(
                model.owner_domain == "smt_manual", model.closed_at.is_(None), key.is_not(None)
            )
            for protocol, model, key in (
                (ECS, BinPassage, BinPassage.scan1_command_code),
                (ECS, BinPassage, BinPassage.release_command_code),
                (ECS, BinReturn, BinReturn.scan3_command_code),
                (ECS, BinReturn, BinReturn.scan4_command_code),
                (TRANSPORT, FaceWork, FaceWork.current_transport_task_id),
                (TRANSPORT, BinReturn, BinReturn.transport_task_id),
            )
        )
    )


async def wms_message_references(session, *, candidate_ids, line_ids=None):
    refs = manual_references()
    query = select(refs).where(refs.c.message_id.in_(candidate_ids))
    if line_ids is not None:
        query = query.where(refs.c.work_line_id.in_(line_ids))
    return tuple(await session.execute(query))
