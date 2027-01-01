"""AUTO host evidence through the real shared WMS callback receiver and public outbox ports."""

from copy import deepcopy
from dataclasses import replace

import pytest
from pydantic import ConfigDict
from sqlalchemy import select

from app.businesses._components.sorting_task.contracts import Cancel
from app.businesses.smt_auto.models import (
    AutoInboundSourceMember,
    AutoOutboundSourceMember,
    AutoSupplyMember,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)
from app.core.strict_json import canonical_digest
from app.integrations.callback_receipts import find_receipt
from app.integrations.wms_callback import registry
from app.models import CallbackReceipt, WorkLine


async def start(flow, *, direction="inbound"):
    issued = flow.message(
        "issued",
        dict(
            task_id="task",
            task_type="AUTO",
            business_type=direction,
            workline_code="AUTO-TEST",
            queue_revision=1,
            dispatch_sequence=1,
        ),
    )
    assert (await flow.deliver(issued)).status_code == 202
    assert await flow.transactions.advance("PREPARE_NEXT", flow.line_id, now_ms=100) == "task"
    return flow.message(
        "plan_delta",
        dict(
            task_id="task",
            plan_revision=1,
            added_source_racks=[{"rack_id": "SOURCE-1"}, {"rack_id": "SOURCE-2"}],
            added_bin_source_racks=[{"rack_id": "BIN-1", "rack_face": ["90", "270"]}],
        ),
    )


async def snapshot(flow, body):
    async with flow.factory() as session:
        task = await session.get(AutoTask, "task")
        original = await session.scalar(
            select(AutoTaskInput).where(AutoTaskInput.operation_id == body["operation_id"])
        )
        receipt = await session.scalar(
            select(CallbackReceipt).where(
                CallbackReceipt.active.is_(True),
                CallbackReceipt.operation_id == body["operation_id"],
            )
        )
        from tests.helpers import get_receipt_by_id

        receipt = await get_receipt_by_id(session, receipt.receipt_id) if receipt else None
        members = list(
            await session.scalars(
                select(AutoInboundSourceMember).order_by(AutoInboundSourceMember.rack_array_index)
            )
        )
        prepares = list(await session.scalars(select(AutoTaskRequest)))
        return task, original, receipt, members, prepares


async def test_original_early_plan_is_durable_and_only_original_retry_applies(auto_receiver):
    f = auto_receiver
    plan = await start(f)
    first = await f.deliver(plan)
    assert first.status_code == 503
    task, original, receipt, members, prepares = await snapshot(f, plan)
    assert task.status == "PREPARING" and task.plan_revision == 0 and members == []
    assert original.disposition == "BLOCKED" and original.block_reason == "PREPARE_PENDING"
    assert original.request_timestamp == original.first_received_at_ms == plan["timestamp"]
    assert receipt.status_code == 503 and receipt.body == first.body
    identity = (prepares[0].message_id, prepares[0].operation_id)
    assert f.notices == ["smt_auto"]
    await f.accept_prepare()
    assert await f.transactions.advance("PREPARE_RESULT", "task", now_ms=200) == "PREPARING"
    task, original, receipt, members, prepares = await snapshot(f, plan)
    assert task.prepare_accepted and task.prepare_response_timestamp == 1
    assert task.prepare_accepted_at_ms == 200 and task.plan_revision == 0 and members == []
    assert original.disposition == "BLOCKED" and receipt.status_code == 503
    retry = await f.deliver(plan)
    assert retry.status_code == 202 and retry.body["data"] == {}
    task, original, receipt, members, prepares = await snapshot(f, plan)
    assert task.status == "EXECUTING" and task.plan_revision == original.applied_plan_revision == 1
    assert original.disposition == "APPLIED" and receipt.status_code == 202
    assert [(m.rack_id, m.rack_array_index, m.plan_input_id) for m in members] == [
        ("SOURCE-1", 0, original.id),
        ("SOURCE-2", 1, original.id),
    ]
    assert len(prepares) == 1 and (prepares[0].message_id, prepares[0].operation_id) == identity
    duplicate = await f.deliver(plan)
    assert duplicate.status_code == 200 and duplicate.body["data"] == {}
    assert f.notices == ["smt_auto", "smt_auto"]
    async with f.factory() as session:
        supply = list(
            await session.scalars(
                select(AutoSupplyMember).order_by(AutoSupplyMember.face_array_index)
            )
        )
        assert [(m.rack_id, m.rack_face, m.plan_input_id) for m in supply] == [
            ("BIN-1", "90", original.id),
            ("BIN-1", "270", original.id),
        ]


@pytest.mark.parametrize("change", ["timestamp", "content"])
async def test_blocked_original_identity_conflicts_stay_stable(auto_receiver, change):
    f = auto_receiver
    plan = await start(f)
    pending = await f.deliver(plan)
    changed = deepcopy(plan)
    if change == "timestamp":
        changed["timestamp"] += 1
    else:
        changed["data"]["added_source_racks"].reverse()
    for _ in range(2):
        conflict = await f.deliver(changed)
        assert conflict.status_code == 409 and conflict.body["data"] == {
            "reason_code": "IDEMPOTENCY_CONFLICT"
        }
    _, original, receipt, members, _ = await snapshot(f, plan)
    assert (
        original.effective_request == plan["data"]
        and original.request_timestamp == plan["timestamp"]
    )
    assert original.disposition == "BLOCKED" and members == [] and receipt.body == pending.body


async def test_cancel_ignores_notes_without_changing_the_receipt_identity(auto_receiver):
    flow = auto_receiver
    await start(flow)
    body = flow.message("cancel", {"task_id": "task", "cancel_scope": "TASK"})
    for data in (
        {"plan_revision": 1},
        {"source_racks": [{"rack_id": "SOURCE-1", "plan_revision": 1}]},
        {
            "cancel_scope": "PLAN_MEMBERS",
            "source_racks": [{"rack_id": "SOURCE-1", "plan_revision": 1, "slot_ids": ["S1"]}],
        },
        {
            "cancel_scope": "PLAN_MEMBERS",
            "source_racks": [
                {"rack_id": "SOURCE-1", "plan_revision": 1, "location_code": "STATION_A"}
            ],
        },
    ):
        invalid = flow.message("cancel", body["data"] | data)
        response = await flow.deliver(invalid)
        assert response.status_code == 422
        assert response.body["data"] == {"reason_code": "INVALID_DATA"}

    first = await flow.deliver(body | {"data": body["data"] | {"diagnostic_note": "first"}})
    assert first.status_code == 202
    replay = await flow.deliver(body | {"data": body["data"] | {"diagnostic_note": "retry"}})
    assert replay.status_code == 200
    assert replay.body == first.body | {"code": "DUPLICATE"}
    assert (await flow.deliver(body | {"timestamp": body["timestamp"] + 1})).status_code == 409
    async with flow.factory() as session:
        receipt = await find_receipt(session, body["operation"], body["operation_id"])
        assert receipt.effective_digest == canonical_digest(body)
        assert (await session.get(AutoTask, "task")).status == "CANCELLED"


async def test_cancel_replays_old_extra_field_rejection_before_archive_guard(
    auto_receiver, monkeypatch
):
    flow = auto_receiver
    await start(flow)
    body = flow.message(
        "cancel", {"task_id": "task", "cancel_scope": "TASK", "diagnostic_note": "old"}
    )
    operation = registry.lookup(body["operation"])

    class LegacyCancel(Cancel):
        model_config = ConfigDict(extra="forbid")

    with monkeypatch.context() as old:
        old.setitem(
            registry._registry, body["operation"], replace(operation, data_model=LegacyCancel)
        )
        first = await flow.deliver(body)

    async def unexpected_guard(*args):
        pytest.fail("a previous payload rejection must bypass archive and business rules")

    monkeypatch.setitem(
        registry._registry, body["operation"], replace(operation, archive_guard=unexpected_guard)
    )
    assert first.status_code == 422 and first.body["data"] == {"reason_code": "INVALID_DATA"}
    replay = await flow.deliver(body)
    assert replay.status_code == 422 and replay.prepared_body == first.prepared_body
    assert replay.receipt_id == first.receipt_id
    changed = body | {"data": body["data"] | {"diagnostic_note": "changed"}}
    assert (await flow.deliver(changed)).status_code == 409
    async with flow.factory() as session:
        receipt = await find_receipt(session, body["operation"], body["operation_id"])
        assert receipt.raw_digest == canonical_digest(body)
        assert receipt.compare_mode == "RAW" and receipt.effective_digest is None
        assert (await session.get(AutoTask, "task")).status == "PREPARING"


@pytest.mark.parametrize("recovery", ["disabled", "cancelled"])
async def test_original_prepare_recovery_survives_disabled_or_cancelled_line(
    auto_receiver, recovery
):
    f = auto_receiver
    plan = await start(f)
    assert (await f.deliver(plan)).status_code == 503
    before = (await snapshot(f, plan))[4][0]
    if recovery == "cancelled":
        cancel = f.message("cancel", dict(task_id="task", cancel_scope="TASK"))
        assert (await f.deliver(cancel)).status_code == 202
    async with f.factory.begin() as session:
        line = await session.get(WorkLine, f.line_id)
        line.is_enabled, line.business_code = False, "changed-owner"
    await f.accept_prepare()
    status = await f.transactions.advance("PREPARE_RESULT", "task", now_ms=200)
    task, original, receipt, members, prepares = await snapshot(f, plan)
    assert status == ("CANCELLED" if recovery == "cancelled" else "PREPARING")
    assert task.workline_code == "AUTO-TEST" and task.work_line_id == f.line_id
    assert (
        prepares[0].message_id == before.message_id
        and prepares[0].operation_id == before.operation_id
    )
    assert not prepares[0].unresolved and prepares[0].consumed_at_ms == 200
    assert original.disposition == "BLOCKED" and receipt.status_code == 503 and members == []
    assert await f.transactions.advance("PREPARE_NEXT", f.line_id, now_ms=201) is None
    if recovery == "cancelled":
        assert not task.pending and (await f.deliver(plan)).status_code == 409
    else:
        async with f.factory.begin() as session:
            line = await session.get(WorkLine, f.line_id)
            line.business_code = "smt_auto"
        assert (await f.deliver(plan)).status_code == 409
        async with f.factory.begin() as session:
            (await session.get(WorkLine, f.line_id)).is_enabled = True
        assert (await f.deliver(plan)).status_code == 202


async def test_outbound_members_share_original_atomic_receiver_application(auto_receiver):
    f = auto_receiver
    await start(f, direction="outbound")
    plan = f.message(
        "plan_delta",
        dict(
            task_id="task",
            plan_revision=1,
            target_rack={"rack_id": "TARGET", "rack_face": "90"},
            added_bin_source_racks=[{"rack_id": "BIN", "rack_face": ["90", "270"]}],
            added_return_racks=[{"rack_id": "RETURN", "rack_faces": ["90", "270"]}],
        ),
    )
    assert (await f.deliver(plan)).status_code == 503
    await f.accept_prepare()
    await f.transactions.advance("PREPARE_RESULT", "task", now_ms=200)
    assert (await f.deliver(plan, rollback=True)).status_code == 202
    async with f.factory() as session:
        for model in (AutoSupplyMember, AutoOutboundSourceMember):
            assert list(await session.scalars(select(model))) == []
    assert (await f.deliver(plan)).status_code == 202
    task, original, receipt, _, _ = await snapshot(f, plan)
    assert task.plan_revision == original.applied_plan_revision == 1 and receipt.status_code == 202
    async with f.factory() as session:
        for model, rack in ((AutoSupplyMember, "BIN"), (AutoOutboundSourceMember, "RETURN")):
            members = list(await session.scalars(select(model).order_by(model.id)))
            assert [(m.rack_id, m.rack_face, m.plan_input_id) for m in members] == [
                (rack, "90", original.id),
                (rack, "270", original.id),
            ]
    assert (await f.deliver(plan)).status_code == 200


async def test_prepare_acceptance_does_not_install_a_local_first_plan_deadline(auto_receiver):
    f = auto_receiver
    issued = f.message(
        "issued",
        dict(
            task_id="task",
            task_type="AUTO",
            business_type="inbound",
            workline_code="AUTO-TEST",
            queue_revision=1,
            dispatch_sequence=1,
        ),
    )
    assert (await f.deliver(issued)).status_code == 202
    assert await f.transactions.advance("PREPARE_NEXT", f.line_id, now_ms=1) == "task"
    await f.accept_prepare()
    assert await f.transactions.advance("PREPARE_RESULT", "task", now_ms=0) == "PREPARING"
    async with f.factory.begin() as session:
        task = await session.get(AutoTask, "task")
        assert task.prepare_accepted_at_ms == 0
        assert task.first_plan_wait_ms is None
        assert task.first_plan_deadline_ms is None
        await f.transactions.host.advance_prepare(session, task_id="task", now_ms=5000)
        assert task.prepare_accepted_at_ms == 0
        assert task.first_plan_wait_ms is None
        assert task.first_plan_deadline_ms is None


async def test_prepare_reuses_operation_id_after_serialization_failure(auto_receiver, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy.exc import DBAPIError

    flow = auto_receiver
    original = flow.transactions.host.prepare_next
    ids = []

    async def interrupted(session, **kw):
        task_id = await original(session, **kw)
        ids.append(await session.scalar(select(AutoTaskRequest.operation_id)))
        if len(ids) == 1:
            raise DBAPIError(None, None, SimpleNamespace(sqlstate="40001"), False)
        return task_id

    monkeypatch.setattr(flow.transactions.host, "prepare_next", interrupted)
    await start(flow)
    assert len(ids) == 2 and ids[0] == ids[1]


@pytest.mark.parametrize("auto_receiver", ["postgres"], indirect=True)
@pytest.mark.parametrize("gap", [False, True])
async def test_missing_revision_blocks_confirmation_until_original_replay(auto_receiver, gap):
    from app.businesses.smt_auto.task_flow import TaskFlow

    f = auto_receiver
    await start(f)
    await f.accept_prepare()
    assert await f.transactions.advance("PREPARE_RESULT", "task", now_ms=200) == "PREPARING"

    def delta(v):
        return f.message(
            "plan_delta",
            dict(task_id="task", plan_revision=v, added_source_racks=[dict(rack_id=f"S{v}")]),
        )

    assert (await f.deliver(delta(1))).status_code == 202
    if gap:
        third = delta(3)
        assert (await f.deliver(third)).status_code == 409
        _, row, _, _, _ = await snapshot(f, third)
        assert (row.disposition, row.block_reason) == ("BLOCKED", "MISSING_REVISION")
    cancel = f.message(
        "cancel",
        dict(
            task_id="task",
            cancel_scope="PLAN_MEMBERS",
            source_racks=[dict(plan_revision=1, rack_id="S1")],
        ),
    )
    assert (await f.deliver(cancel)).status_code == 202
    flow = TaskFlow(f.transactions.host.wms)
    async with f.factory.begin() as s:
        state = await flow.advance(s, task_id="task", now_ms=300)
        sent = await s.scalar(
            select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
        )
        assert state == ("WAITING" if gap else "CONFIRMING")
        assert (sent is None) == gap
    if gap:
        assert (await f.deliver(delta(2))).status_code == 202
        assert (await f.deliver(third)).status_code == 202
        assert (await snapshot(f, third))[0].plan_revision == 3
        cancel = f.message(
            "cancel",
            dict(
                task_id="task",
                cancel_scope="PLAN_MEMBERS",
                source_racks=[dict(plan_revision=v, rack_id=f"S{v}") for v in (2, 3)],
            ),
        )
        assert (await f.deliver(cancel)).status_code == 202
        async with f.factory.begin() as session:
            assert await flow.advance(session, task_id="task", now_ms=400) == "CONFIRMING"
            sent = await session.scalar(
                select(AutoTaskRequest).where(AutoTaskRequest.purpose == "COMPLETION")
            )
            assert sent.requested_plan_revision == 3


async def test_rejected_original_revision_stops_blocking_completion(auto_receiver):
    from app.businesses.smt_auto.task_flow import TaskFlow

    f = auto_receiver
    await start(f, direction="outbound")
    await f.accept_prepare()
    await f.transactions.advance("PREPARE_RESULT", "task", now_ms=200)

    def delta(revision, **members):
        return f.message("plan_delta", dict(task_id="task", plan_revision=revision, **members))

    first = delta(1, added_return_racks=[dict(rack_id="R", rack_faces=["90"])])
    second = delta(2, target_rack=dict(rack_id="T2", rack_face="90"))
    third = delta(3, target_rack=dict(rack_id="T3", rack_face="90"))
    assert (await f.deliver(first)).status_code == 202
    assert (await f.deliver(third)).status_code == 409
    assert (await f.deliver(second)).status_code == 202
    assert (await f.deliver(third, rollback=True)).status_code == 422
    _, blocked, receipt, *_ = await snapshot(f, third)
    assert (blocked.disposition, blocked.block_reason, receipt.status_code) == (
        "BLOCKED",
        "MISSING_REVISION",
        409,
    )
    for _ in range(2):
        assert (await f.deliver(third)).status_code == 422
    task, rejected, receipt, *_ = await snapshot(f, third)
    assert task.plan_revision == 2 and receipt.status_code == 422
    assert rejected.id == blocked.id and rejected.disposition == "REJECTED"
    assert rejected.block_reason is None and rejected.applied_plan_revision is None
    cancel = f.message(
        "cancel",
        dict(
            task_id="task",
            cancel_scope="PLAN_MEMBERS",
            direct_pick_sources=[dict(plan_revision=1, rack_id="R", rack_face="90")],
        ),
    )
    assert (await f.deliver(cancel)).status_code == 202
    async with f.factory.begin() as session:
        flow = TaskFlow(f.transactions.host.wms)
        assert await flow.advance(session, task_id="task", now_ms=400) == "CONFIRMING"
