from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.businesses._components.rack_dispatch.models import RackJob
from app.core.identifiers import uuid7
from app.models import ReliableMessage, WorkLine, WorkLinePosition
from app.tasks.business_tasks import _runtime, advance_pending

from . import TaskGrant, apply_outcome, evidence, origin, respond, store

SOURCES = ("AUTO_INBOUND_SOURCE", "AUTO_OUTBOUND_RETURN", "AUTO_OUTBOUND_TARGET")


@pytest.fixture
async def auto_rack():
    async with store("sqlite+aiosqlite://", owner="smt_auto") as (factory, dispatch):
        async with factory.begin() as session:
            yield session, dispatch


def auto_origin(source):
    return replace(origin(source), initial_face=None if source == SOURCES[0] else "90")


def facts(job, **kwargs):
    value = evidence(job, **kwargs)
    return {
        key: replace(
            fact,
            point=replace(fact.point, owner_domain="smt_auto"),
            coverage=tuple(replace(c, scope=("smt_auto", *c.scope[1:])) for c in fact.coverage),
        )
        for key, fact in value.items()
    }


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("http,code", [(202, "RECEIVED"), (200, "DUPLICATE")])
@pytest.mark.parametrize("destination", ["ZONE", "RACK_POSITION"])
async def test_auto_original_moves_and_departure_acceptance(
    auto_rack, source, http, code, destination
):
    db, dispatch = auto_rack
    original = auto_origin(source)
    job = await dispatch.register(db, original)
    assert await dispatch.register(db, replace(original, cycle_id=origin().cycle_id)) == job
    entry = await dispatch.prepare(
        db, job_id=job, kind="ENTER", source_ref="entry", face=original.initial_face
    )
    view = await dispatch.progress(db, job_id=job)
    assert entry and view.actions[-1].template == "F01"
    assert (await dispatch.advance(db, job_id=job, **facts(job), now_ms=1)).pending
    assert len((await dispatch.progress(db, job_id=job)).actions) == 1
    await apply_outcome(db, view.actions[-1], "SUCCEEDED")
    await dispatch.advance(db, job_id=job, **facts(job, demand="CONTINUE"), now_ms=2)
    rotation = await dispatch.prepare(db, job_id=job, kind="ROTATE", source_ref="turn", face="270")
    view = await dispatch.progress(db, job_id=job)
    if source == SOURCES[0]:
        assert rotation is None and len(view.actions) == 1
    else:
        assert rotation and view.actions[-1].template == "CK04"
        await apply_outcome(db, view.actions[-1], "SUCCEEDED")
    root = (await dispatch.advance(db, job_id=job, **facts(job), now_ms=3)).actions[-1]
    await respond(
        db,
        root.decision_operation_id,
        200,
        "DECIDED",
        {"result": "READY", "rack_destination": {"type": destination, "location_code": "Z"}},
    )
    depart = (await dispatch.advance(db, job_id=job, **facts(job), now_ms=4)).actions[-1]
    assert (depart.kind, depart.template) == ("DEPART", "F01")
    assert (await dispatch.advance(db, job_id=job, **facts(job), now_ms=5)).pending
    await respond(
        db,
        depart.submit_operation_id,
        http,
        code,
        {"transport_task_id": depart.transport_task_id},
    )
    assert (await dispatch.advance(db, job_id=job, **facts(job), now_ms=6)).state == "COMPLETED"


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize(
    "field,value",
    [
        ("task_id", None),
        ("point", None),
        ("workline_code", None),
        ("caller", None),
        ("resources", {}),
        ("initial_face", "too-long-face"),
    ],
)
async def test_auto_incomplete_origin_creates_no_job(auto_rack, source, field, value):
    db, dispatch = auto_rack
    with pytest.raises(ValueError):
        await dispatch.register(db, replace(auto_origin(source), **{field: value}))
    assert await dispatch.pending_upper_id(db, source_kinds=SOURCES) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("task_id", "different"),
        ("point", "other"),
        ("workline_code", "other"),
        ("caller", None),
        ("resources", {"role": "changed"}),
        ("initial_face", "270"),
    ],
)
async def test_auto_original_origin_cannot_drift(auto_rack, field, value):
    db, dispatch = auto_rack
    original = auto_origin(SOURCES[1])
    job = await dispatch.register(db, original)
    with pytest.raises(ValueError):
        await dispatch.register(db, replace(original, **{field: value}))
    assert (await dispatch.progress(db, job_id=job)).origin == original


async def test_auto_rejects_unknown_source_and_wrong_owner():
    async with store("sqlite+aiosqlite://") as (factory, dispatch), factory.begin() as db:
        for source in (*SOURCES, "AUTO_OTHER"):
            with pytest.raises(ValueError):
                await dispatch.register(db, auto_origin(source))
        assert await dispatch.pending_upper_id(db, source_kinds=SOURCES) is None


@pytest.mark.parametrize("source", SOURCES)
async def test_auto_wrong_point_face_and_source_ref_create_no_new_intent(auto_rack, source):
    db, dispatch = auto_rack
    original = auto_origin(source)
    wrong = await dispatch.register(db, replace(original, point="unknown"))
    assert (
        await dispatch.prepare(
            db, job_id=wrong, kind="ENTER", source_ref="entry", face=original.initial_face
        )
        is None
    )
    job = await dispatch.register(
        db, replace(original, source_ref="valid", cycle_id=origin().cycle_id)
    )
    assert (
        await dispatch.prepare(db, job_id=job, kind="ENTER", source_ref="entry", face="270") is None
    )
    entry = await dispatch.prepare(
        db, job_id=job, kind="ENTER", source_ref="entry", face=original.initial_face
    )
    await dispatch.advance(db, job_id=job, **facts(job), now_ms=1)
    assert (
        await dispatch.prepare(
            db, job_id=job, kind="ENTER", source_ref="drifted", face=original.initial_face
        )
        is None
    )
    assert (
        await dispatch.prepare(
            db, job_id=job, kind="ENTER", source_ref="entry", face=original.initial_face
        )
        == entry
    )
    assert len((await dispatch.progress(db, job_id=job)).actions) == 1


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize(
    "condition", ["unknown", "wrong_owner", "wrong_point", "template", "cycle"]
)
async def test_auto_unconfirmed_original_evidence_cannot_advance(
    auto_rack, monkeypatch, source, condition
):
    db, dispatch = auto_rack
    original = auto_origin(source)
    job = await dispatch.register(db, original)
    await dispatch.prepare(
        db, job_id=job, kind="ENTER", source_ref="entry", face=original.initial_face
    )
    entry = (await dispatch.progress(db, job_id=job)).actions[-1]
    await apply_outcome(
        db, entry, "SUCCEEDED", point="wrong" if condition == "wrong_point" else "P"
    )
    if condition in ("template", "cycle"):
        read = dispatch.capabilities.transport.get_result

        async def mismatched(session, **identity):
            result = await read(session, **identity)
            return replace(
                result,
                **(
                    {"frozen": {**result.frozen, "rcs_template_id": "CTU01"}}
                    if condition == "template"
                    else {"cycle_id": "wrong"}
                ),
            )

        monkeypatch.setattr(dispatch.capabilities.transport, "get_result", mismatched)
    inputs = facts(job, demand="UNKNOWN" if condition == "unknown" else "NONE")
    if condition == "wrong_owner":
        inputs["demand"] = replace(
            inputs["demand"], point=replace(inputs["demand"].point, owner_domain="other")
        )
    view = await dispatch.advance(db, job_id=job, **inputs, now_ms=1)
    assert view.pending and len(view.actions) == 1


@pytest.mark.parametrize("source", SOURCES)
async def test_auto_wait_uses_fixed_due_time(auto_rack, source):
    db, dispatch = auto_rack
    original = auto_origin(source)
    job = await dispatch.register(db, original)
    await dispatch.prepare(
        db, job_id=job, kind="ENTER", source_ref="entry", face=original.initial_face
    )
    await apply_outcome(db, (await dispatch.progress(db, job_id=job)).actions[-1], "SUCCEEDED")
    root = (await dispatch.advance(db, job_id=job, **facts(job), now_ms=1)).actions[-1]
    await respond(
        db, root.decision_operation_id, 200, "DECIDED", {"result": "WAIT", "retry_after_ms": 100}
    )
    wait = await dispatch.advance(db, job_id=job, **facts(job), now_ms=2)
    await dispatch.note_facts_changed(db, job_ids=(job,))
    before = await dispatch.advance(db, job_id=job, **facts(job, version="2"), now_ms=101)
    assert len(before.actions) == len(wait.actions)
    due = await dispatch.advance(db, job_id=job, **facts(job, version="2"), now_ms=102)
    assert len(due.actions) == len(wait.actions) + 1


async def test_auto_prepare_rollback_leaves_no_actions_or_transport_intents(auto_rack):
    from sqlalchemy import func, select

    from app.models import ReliableMessage, TransportTask

    db, dispatch = auto_rack
    original = auto_origin(SOURCES[1])
    job = await dispatch.register(db, original)
    with pytest.raises(RuntimeError):
        async with db.begin_nested():
            assert await dispatch.prepare(
                db, job_id=job, kind="ENTER", source_ref="entry", face="90"
            )
            raise RuntimeError("abort host transaction")
    assert not (await dispatch.progress(db, job_id=job)).actions
    assert await db.scalar(select(func.count()).select_from(TransportTask)) == 0
    assert await db.scalar(select(func.count()).select_from(ReliableMessage)) == 0


async def test_auto_new_task_ignores_old_task_responsibility_for_entry(auto_rack):
    db, dispatch = auto_rack

    async def allows_task_entry(session, *, work_line_id, task_id):
        return work_line_id == 12 and task_id in {"old-task", "task"}

    dispatch.task_admission = SimpleNamespace(allows_task_entry=allows_task_entry)
    old = await dispatch.register(
        db, replace(auto_origin("AUTO_INBOUND_SOURCE"), task_id="old-task")
    )
    old_entry = await dispatch.prepare(
        db, job_id=old, kind="ENTER", source_ref="old-entry", face=None
    )
    assert old_entry
    old_job = await db.get(RackJob, old)
    old_job.actual_position = {"kind": "RACK_POSITION", "location_code": "P"}
    old_job.position_action_id = old_entry
    new = await dispatch.register(
        db,
        replace(
            auto_origin("AUTO_INBOUND_SOURCE"),
            source_ref="new-source",
            cycle_id=str(uuid7()),
        ),
    )
    assert await dispatch.prepare(db, job_id=new, kind="ENTER", source_ref="new-entry", face=None)


async def register_departure(db, dispatch, source):
    original = auto_origin(source)
    job = await dispatch.register(db, original)
    await dispatch.prepare(
        db, job_id=job, kind="ENTER", source_ref="entry", face=original.initial_face
    )
    await apply_outcome(db, (await dispatch.progress(db, job_id=job)).actions[-1], "SUCCEEDED")
    root = (await dispatch.advance(db, job_id=job, **facts(job), now_ms=1)).actions[-1]
    await respond(
        db,
        root.decision_operation_id,
        200,
        "DECIDED",
        {"result": "READY", "rack_destination": {"type": "ZONE", "location_code": "Z"}},
    )
    depart = (await dispatch.advance(db, job_id=job, **facts(job), now_ms=2)).actions[-1]
    return job, root, depart


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize(
    "invalid", ["template", "owner_domain", "cycle_id", "operation_id", "message_id"]
)
async def test_auto_departure_requires_exact_original_acceptance(
    auto_rack, monkeypatch, source, invalid
):
    db, dispatch = auto_rack
    job, _, depart = await register_departure(db, dispatch, source)
    await respond(
        db,
        depart.submit_operation_id,
        202,
        "RECEIVED",
        {"transport_task_id": depart.transport_task_id},
    )
    read = dispatch.capabilities.transport.get_submission_acceptance

    async def mismatched(session, **identity):
        result = await read(session, **identity)
        changes = (
            {"request_raw": result.basis.request_raw.replace('"F01"', '"CTU03"')}
            if invalid == "template"
            else {invalid: "wrong"}
        )
        return replace(result, basis=replace(result.basis, **changes))

    monkeypatch.setattr(dispatch.capabilities.transport, "get_submission_acceptance", mismatched)
    view = await dispatch.advance(db, job_id=job, **facts(job), now_ms=3)
    assert view.state == "RELEASING" and view.pending and len(view.actions) == 3


@pytest.mark.parametrize("source", SOURCES[1:])
@pytest.mark.parametrize("kind", ["ENTER", "ROTATE"])
async def test_auto_preparation_requires_exact_arrival_face(auto_rack, source, kind):
    db, dispatch = auto_rack
    original = replace(auto_origin(source), initial_face="A")
    job = await dispatch.register(db, original)
    await dispatch.prepare(db, job_id=job, kind="ENTER", source_ref="entry", face="A")
    action = (await dispatch.progress(db, job_id=job)).actions[-1]
    if kind == "ROTATE":
        await apply_outcome(db, action, "SUCCEEDED")
        await dispatch.advance(db, job_id=job, **facts(job, demand="CONTINUE"), now_ms=1)
        assert await dispatch.prepare(db, job_id=job, kind="ROTATE", source_ref="turn", face="B")
        action = (await dispatch.progress(db, job_id=job)).actions[-1]
    await apply_outcome(db, replace(action, target_face="other"), "SUCCEEDED")
    view = await dispatch.advance(db, job_id=job, **facts(job), now_ms=2)
    assert view.pending and view.review_reason in (
        "POSITION_CONFLICT",
        "ORIGINAL_RESULT_UNAVAILABLE",
    )
    assert all(a.kind != "DEPARTURE_DECIDE" for a in view.actions)


@pytest.fixture
async def auto_departure(callback_db, request):
    service = _runtime(callback_db, "smt_auto").services["smt_auto"]
    dispatch = service.dispatch
    dispatch.task_admission = TaskGrant()
    async with callback_db.begin() as db:
        db.add(
            WorkLine(
                id=12,
                line_code="LINE",
                line_name="LINE",
                business_code="smt_auto",
                position_bindings={"RETURN_RACK": "P"},
            )
        )
        await db.flush()
        db.add(WorkLinePosition(work_line_id=12, position_code="P", capacity=None))
        job, ready, depart = await register_departure(
            db, dispatch, getattr(request, "param", SOURCES[2])
        )
        message = await db.get(ReliableMessage, depart.submit_message_id)
        message.status = "EXPIRED"
        message.delivery_uncertain = True
        message.last_verdict = "UNKNOWN"
        message.last_http_status = 422
    return service, job, ready, depart


async def accept_departure(db, depart):
    await respond(
        db,
        depart.submit_operation_id,
        202,
        "RECEIVED",
        {"transport_task_id": depart.transport_task_id},
    )


async def test_expired_auto_departure_pauses_until_original_acceptance(callback_db, auto_departure):
    service, job, _, depart = auto_departure
    assert not await service.periodic_terminal()
    first = await advance_pending(callback_db, "smt_auto", evaluate_terminal=True)
    async with callback_db.begin() as db:
        view = await service.dispatch.progress(db, job_id=job)
        assert view.review_reason == "DEPART_SUBMISSION_EXPIRED"
        assert view.pending and view.release_requested and view.state == "RELEASING"
        assert view.actions[-1] == depart and depart.phase == "REGISTERED"
        assert view.closure_reason is None and view.completed_at_ms is None
        assert await service.dispatch.pending_upper_id(db, source_kinds=SOURCES) == job
    assert first.terminal and first.progressed == 1
    assert await service.periodic_terminal()
    async with callback_db.begin() as db:
        await apply_outcome(db, depart, "SUCCEEDED", point="Z")
    assert await service.periodic_terminal()
    assert await service.scan_pending() == 0
    async with callback_db.begin() as db:
        view = await service.dispatch.progress(db, job_id=job)
        assert view.pending and view.actions[-1] == depart
        assert (await db.get(ReliableMessage, depart.submit_message_id)).status == "EXPIRED"
        assert len(list(await db.scalars(select(ReliableMessage.id)))) == 3
        await accept_departure(db, depart)
    assert not await service.periodic_terminal()
    assert await advance_pending(callback_db, "smt_auto") == 1
    async with callback_db.begin() as db:
        view = await service.dispatch.progress(db, job_id=job)
        assert not view.pending and view.review_reason is None
        assert view.closure_reason == "DEPARTURE_ACK"
        assert view.actions[-1].acceptance_basis["message_id"] == depart.submit_message_id
    assert await service.periodic_terminal()


async def test_expired_auto_departure_does_not_hide_other_work(
    callback_db, auto_departure, monkeypatch
):
    from app.businesses._components import pending_snapshot

    service, job, _, _ = auto_departure
    await service.advance("RACK", job)
    async with callback_db.begin() as db:
        other = await service.dispatch.register(
            db, replace(auto_origin(SOURCES[0]), rack_id="other")
        )
    assert not await service.periodic_terminal()
    monkeypatch.setattr(pending_snapshot, "PENDING_SNAPSHOT_BATCH_SIZE", 1)
    seen = []

    async def advance(kind, record_id, **kwargs):
        seen.append((kind, record_id))

    monkeypatch.setattr(service, "advance", advance)
    await service.scan_pending()
    assert seen == [("RACK", other)]


@pytest.mark.parametrize(
    "field,value",
    [
        ("submission_delivery_status", "PENDING"),
        ("submission_delivery_status", "SENDING"),
        ("submission_state", "UNAVAILABLE"),
        ("submission_message_id", -1),
        ("submission_target", "wrong"),
        ("cycle_id", "another-cycle"),
        ("has_submission_acceptance", True),
    ],
)
async def test_auto_pause_rechecks_original_evidence(auto_departure, monkeypatch, field, value):
    service, job, _, _ = auto_departure
    transport = service.capabilities.transport
    read = transport.get_result

    async def changed(db, **kwargs):
        return replace(await read(db, **kwargs), **{field: value})

    with monkeypatch.context() as patch:
        patch.setattr(transport, "get_result", changed)
        assert (await service.advance("RACK", job)).review_reason is None
        assert not await service.periodic_terminal()
    await service.advance("RACK", job)
    assert await service.periodic_terminal()
    monkeypatch.setattr(transport, "get_result", changed)
    assert not await service.periodic_terminal()
    assert (await service.advance("RACK", job)).review_reason is None


async def test_pending_auto_departure_keeps_original_messages_until_acceptance(
    callback_db, auto_departure
):
    from app.tasks.reliable_tasks import run_cleanup
    from tests.helpers import seed_reliable_message

    service, job, ready, depart = auto_departure
    future = datetime.now(UTC) + timedelta(days=91)
    await service.advance("RACK", job)
    async with callback_db.begin() as db:
        now = datetime.now(UTC)
        unrelated = await seed_reliable_message(
            db,
            target="test",
            operation="opaque",
            operation_id=str(uuid7()),
            request_raw=b"test",
            status="EXPIRED",
            next_attempt_at=now,
            created_at=now,
            updated_at=now,
        )
    assert await run_cleanup(callback_db, 90, now=future, batch=1) == 1
    async with callback_db.begin() as db:
        assert await db.get(ReliableMessage, unrelated.id) is None
        decision = await db.get(ReliableMessage, ready.message_id)
        submit = await db.get(ReliableMessage, depart.submit_message_id)
        assert decision and decision.terminal_response_wire
        assert submit and submit.frozen_request_wire and submit.status == "EXPIRED"
        await accept_departure(db, depart)
    assert (await service.advance("RACK", job)).closure_reason == "DEPARTURE_ACK"
    assert await run_cleanup(callback_db, 90, now=future, batch=1) == 2


async def test_expired_auto_departure_keeps_http_evidence_until_acceptance(
    callback_db, auto_departure
):
    from app.integrations.http_exchanges import reconcile_outbound
    from app.models import ReliableDeliveryAttempt, TransportHttpExchange, WmsHttpExchange
    from app.tasks.callback_tasks import run_cleanup, run_history_cleanup

    service, job, ready, depart = auto_departure
    now = datetime.now(UTC)
    future = now + timedelta(days=91)
    raw = b'{"code":"REJECTED","data":{"reason_code":"NO_POSITION"}}'
    async with callback_db.begin() as db:
        for identity in (ready.message_id, depart.submit_message_id):
            message = await db.get(ReliableMessage, identity)
            owner = message.business_key
            db.add(
                ReliableDeliveryAttempt(
                    id=uuid7(),
                    message_id=identity,
                    lease_id=str(uuid7()),
                    protocol=message.protocol,
                    exchange_id=message.exchange_id,
                    request_record_id=message.request_record_id,
                    operation=message.operation,
                    operation_id=message.operation_id,
                    business_key=owner,
                    peer_endpoint="test",
                    traffic_source="MOCK",
                    http_method="POST",
                    endpoint_path="/test",
                    started_at=now,
                    finished_at=now,
                    attempt_state="FINISHED",
                    request_wire=message.frozen_request_wire,
                    response_wire=message.terminal_response_wire or raw,
                    response_record_id=uuid7(),
                    response_http_status=message.last_http_status,
                    response_state="RESPONSE_OBSERVED",
                )
            )
    assert await reconcile_outbound(callback_db, now=now) == 2
    await service.advance("RACK", job)
    for clean in (run_cleanup, run_history_cleanup):
        assert await clean(callback_db, 90, now=future, batch=1) == 0
    async with callback_db.begin() as db:
        assert await db.scalar(select(WmsHttpExchange.response_wire))
        assert await db.scalar(select(TransportHttpExchange.response_wire)) == raw
        await accept_departure(db, depart)
    assert (await service.advance("RACK", job)).closure_reason == "DEPARTURE_ACK"
    assert await run_history_cleanup(callback_db, 90, now=future, batch=1) == 2


@pytest.mark.parametrize("state", ["INVALID", "IDENTITY_MISMATCH"])
async def test_invalid_acceptance_cannot_pause_auto_departure(auto_departure, monkeypatch, state):
    service, job, _, _ = auto_departure
    transport = service.capabilities.transport
    read = transport.get_submission_acceptance

    async def invalid(db, **kwargs):
        return replace(await read(db, **kwargs), state=state)

    await service.advance("RACK", job)
    assert await service.periodic_terminal()
    monkeypatch.setattr(transport, "get_submission_acceptance", invalid)
    assert not await service.periodic_terminal()
    assert (await service.advance("RACK", job)).review_reason is None


async def test_auto_evidence_read_error_keeps_scan_eligible(auto_departure, monkeypatch):
    service, job, _, _ = auto_departure
    await service.advance("RACK", job)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("transport evidence unavailable")

    monkeypatch.setattr(service.capabilities.transport, "get_result", unavailable)
    assert not await service.periodic_terminal()
    assert await service.scan_pending() == 1


async def test_auto_departure_with_changed_decision_identity_is_not_paused(
    callback_db, auto_departure
):
    from app.businesses._components.rack_dispatch.models import RackAction

    service, job, ready, _ = auto_departure
    await service.advance("RACK", job)
    async with callback_db.begin() as db:
        row = await db.get(RackAction, ready.id)
        row.decision_operation_id = str(uuid7())
    assert not await service.periodic_terminal()
    view = await service.advance("RACK", job)
    assert view.pending and view.review_reason != "DEPART_SUBMISSION_EXPIRED"


async def test_saved_late_ack_resumes_auto_without_changing_expired_delivery(
    callback_db, auto_departure
):
    import json

    from app.http_client import DeliveryState, HttpResult
    from app.integrations.wms_transport import TransportSubmitAdapter
    from app.integrations.wms_transport.acceptance import submission_observer
    from app.reliable import OutgoingMessage
    from app.reliable.store import AttemptOutcome, Claim

    service, job, _, depart = auto_departure
    await service.advance("RACK", job)
    assert await service.periodic_terminal()
    async with callback_db.begin() as db:
        row = await db.get(ReliableMessage, depart.submit_message_id)
        original = OutgoingMessage(
            row.target,
            row.operation,
            row.operation_id,
            row.frozen_request_wire,
            row.business_key,
            row.trace_id,
            row.created_at,
            row.expires_at,
        )
    body = json.dumps(
        dict(
            operation_id=original.operation_id,
            code="DUPLICATE",
            timestamp=100,
            data={"transport_task_id": depart.transport_task_id},
        )
    ).encode()
    response = HttpResult(DeliveryState.HTTP_RESPONSE_COMPLETE, None, 200, (), body)
    verdict = TransportSubmitAdapter().classify_response(original, response)
    notices = []
    observe = submission_observer(
        service.capabilities.transport.outbox.targets, callback_db, notices.append
    )
    await observe(
        Claim(row.id, original, str(uuid7()), datetime.now(UTC), 1),
        AttemptOutcome("DONE", result=response, verdict=verdict),
    )
    assert notices == ["smt_auto"]
    assert not await service.periodic_terminal()
    assert await service.scan_pending() == 1
    async with callback_db.begin() as db:
        assert (await db.get(ReliableMessage, row.id)).status == "EXPIRED"
        view = await service.dispatch.progress(db, job_id=job)
        assert view.closure_reason == "DEPARTURE_ACK"
        assert view.actions[-1].acceptance_basis["response_code"] == "DUPLICATE"


@pytest.mark.parametrize("auto_departure", [SOURCES[0]], indirect=True)
async def test_due_inbound_archive_waits_for_its_own_expired_departure(
    callback_db, auto_departure, monkeypatch
):
    from app.businesses.smt_auto.models import AutoTask

    service, job, _, depart = auto_departure
    await service.advance("RACK", job)
    assert await service.periodic_terminal()

    async def closed_task(task_id):
        async with callback_db.begin() as db:
            db.add(
                AutoTask(
                    task_id=task_id,
                    business_type="inbound",
                    work_line_id=12,
                    workline_code="LINE",
                    issued_operation_id=str(uuid7()),
                    issued_timestamp=1,
                    issued_data={},
                    dispatch_sequence=1,
                    status="COMPLETED",
                    pending=False,
                    closed_at_ms=1,
                    direct_obligations_closed_at_ms=1,
                )
            )

    await closed_task("task")
    assert await service.periodic_terminal()
    assert await service.scan_pending() == 0
    await closed_task("another-task")
    assert not await service.periodic_terminal()
    seen = []

    async def record_archive(db, *, task_id, now_ms, nowait=False):
        seen.append(task_id)
        return False

    monkeypatch.setattr(service.archive, "clean", record_archive)
    await service.scan_pending()
    assert seen == ["another-task"]
    async with callback_db.begin() as db:
        await accept_departure(db, depart)
    assert (await service.advance("RACK", job)).closure_reason == "DEPARTURE_ACK"
    seen.clear()
    await service.scan_pending()
    assert set(seen) == {"task", "another-task"}
