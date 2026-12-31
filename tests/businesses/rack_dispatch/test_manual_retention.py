from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.businesses._components.rack_dispatch.models import RackJob
from app.core.identifiers import uuid7
from app.integrations.http_exchanges import reconcile_outbound
from app.models import (
    ReliableDeliveryAttempt,
    ReliableMessage,
    TransportHttpExchange,
    WorkLine,
    WorkLinePosition,
)
from app.tasks.business_tasks import _runtime
from app.tasks.callback_tasks import run_history_cleanup
from app.tasks.reliable_tasks import run_cleanup

from . import TaskGrant, origin


@pytest.mark.parametrize("closed", [False, True])
async def test_uncertain_manual_move_keeps_message_and_http_until_release(callback_db, closed):
    dispatch = _runtime(callback_db, "smt_manual").services["smt_manual"].rack_dispatch
    dispatch.task_admission = TaskGrant()
    now = datetime.now(UTC)
    future = now + timedelta(days=91)
    async with callback_db.begin() as db:
        db.add(
            WorkLine(
                id=12,
                line_code="LINE",
                line_name="LINE",
                business_code="smt_manual",
                position_bindings={"RETURN_RACK": "P"},
            )
        )
        await db.flush()
        db.add(WorkLinePosition(work_line_id=12, position_code="P", capacity=None))
        await db.flush()
        job = await dispatch.register(db, origin())
        await dispatch.prepare(db, job_id=job, kind="ENTER", source_ref="entry", face="90")
        action = (await dispatch.progress(db, job_id=job)).actions[-1]
        message = await db.get(ReliableMessage, action.submit_message_id)
        message.status, message.delivery_uncertain = "EXPIRED", True
        db.add(
            ReliableDeliveryAttempt(
                id=uuid7(),
                message_id=message.id,
                lease_id=str(uuid7()),
                protocol=message.protocol,
                exchange_id=message.exchange_id,
                request_record_id=message.request_record_id,
                operation=message.operation,
                operation_id=message.operation_id,
                **{"business_key": message.business_key},
                peer_endpoint="test",
                traffic_source="MOCK",
                http_method="POST",
                endpoint_path="/test",
                started_at=now,
                finished_at=now,
                attempt_state="FINISHED",
                request_wire=message.frozen_request_wire,
                response_wire=b'{"code":"REJECTED"}',
                response_record_id=uuid7(),
                response_http_status=422,
                response_state="RESPONSE_OBSERVED",
            )
        )
        rack = await db.get(RackJob, job)
        if closed:
            rack.state = rack.closure_reason = "NOT_ARRIVED"
            rack.pending = False
            rack.completed_at_ms = 5
            rack.closure_basis = {
                "action_id": action.id,
                "submission_rejection": {"retained_response": True},
            }
    assert await reconcile_outbound(callback_db, now=now) == 1
    assert await run_history_cleanup(callback_db, 90, now=future) == 0
    assert await run_cleanup(callback_db, 90, now=future) == 0
    async with callback_db.begin() as db:
        assert await db.scalar(select(TransportHttpExchange.response_wire))
        rack = await db.get(RackJob, job)
        rack.state = rack.closure_reason = "NOT_ARRIVED"
        rack.pending = False
        rack.completed_at_ms = 5
        rack.closure_basis = {
            "action_id": action.id,
            "responsibility_release": {
                "kind": "SUBMIT_REJECTION",
                "submission_message_id": action.submit_message_id,
                "transport_task_id": action.transport_task_id,
                "operation_id": action.submit_operation_id,
                "submission_target": action.submit_target,
                "http_status": 422,
                "response_code": "REJECTED",
                "response_data": {"transport_task_id": action.transport_task_id},
            },
        }
        original = rack.closure_basis
        rack.closure_basis = {
            **original,
            "responsibility_release": {
                **original["responsibility_release"],
                "submission_message_id": str(action.submit_message_id),
            },
        }
    assert await run_history_cleanup(callback_db, 90, now=future) == 0
    assert await run_cleanup(callback_db, 90, now=future) == 0
    async with callback_db.begin() as db:
        (await db.get(RackJob, job)).closure_basis = original
    assert await run_history_cleanup(callback_db, 90, now=future) == 1
    assert await run_cleanup(callback_db, 90, now=future) == 1
