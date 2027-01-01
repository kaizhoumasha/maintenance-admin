"""The actual AUTO composition recovers durable work through Redis and a real worker."""

import asyncio
import base64
import json
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import delete, select, update

from app.businesses._components.bin_roller.models import TABLES as ROLLER_TABLES
from app.businesses.smt_auto.models import (
    AutoBinWork,
    AutoOutboundDecisionRound,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)
from app.core.identifiers import uuid7
from app.http_client import DeliveryState, HttpResult
from app.integrations import history as history_records
from app.integrations.wms_request import ADAPTERS, DECISIONS_PROTOCOL
from app.models import CallbackReceipt, Device, DeviceRoute, EcsCommand, ReliableMessage, WorkLine
from app.reliable.config import TargetConfig
from app.reliable.store import AttemptOutcome, MessageStore
from app.reliable.types import MessageStatus
from app.tasks.periodic_wakeup import IMMEDIATE_TRIGGER_KIND, TRIGGER_KIND_HEADER


async def test_committed_auto_receiver_wakes_worker_and_beat_recovers_original_prepare(
    pg_sessions, pg_worker_url, real_redis, tmp_path
):
    process_timeout_s = 40
    poll_timeout_s = 60
    poll_interval_s = 0.2
    task_id = str(uuid7())
    operation_id, cancel_id = str(uuid7()), str(uuid7())
    line_code = f"auto-{task_id[-12:]}"
    queue = f"{line_code}-queue"
    device_code, route_id = f"{line_code}-scan2", str(uuid7())
    target = TargetConfig(line_code, "http://127.0.0.1:1", DECISIONS_PROTOCOL)
    async with pg_sessions.begin() as session:
        line = WorkLine(
            line_code=line_code,
            line_name=line_code,
            business_code="smt_auto",
            is_enabled=True,
            device_bindings={"SCAN2": device_code},
            position_bindings={"INBOUND_LEFT": "OUT01", "INBOUND_RIGHT": "OUT02"},
        )
        session.add(line)
        await session.flush()
        line_id = line.id
        session.add(DeviceRoute(id=route_id, device_code=device_code, ecs_origin=target.base_url))
        await session.flush()
        session.add(
            Device(
                device_code=device_code,
                display_name=device_code,
                work_line_id=line_id,
                current_route_id=route_id,
            )
        )

    (tmp_path / "auto_celery.py").write_text("""import os

from app.tasks.celery_app import celery_app

celery_app.conf.update(task_queues=None, task_routes=None)
celery_app.conf.update(task_always_eager=False, task_default_queue=os.environ["AUTO_QUEUE"])
key = "advance-business-smt_auto"
celery_app.conf.beat_schedule = {key: celery_app.conf.beat_schedule[key]}
""")
    env = {
        **os.environ,
        "DATABASE_URL": pg_worker_url,
        "REDIS_URL": os.environ["TEST_REDIS_URL"],
        "PYTHONPATH": os.pathsep.join((str(tmp_path), str(Path.cwd()))),
        "ENVIRONMENT": "production",
        "RELIABLE_TARGETS": json.dumps(
            {
                "targets": {
                    target.name: {"base_url": target.base_url, "protocol": target.protocol},
                    f"{line_code}-facts": {
                        "base_url": target.base_url,
                        "protocol": "wms-facts",
                    },
                    f"{line_code}-transport": {
                        "base_url": target.base_url,
                        "protocol": "wms-transport",
                    },
                }
            }
        ),
        "AUTO_QUEUE": queue,
        "AUTO_DEVICE": device_code,
        "AUTO_RECEIPT": json.dumps(
            {
                "operation": "sorting.task.issued@v1",
                "operation_id": operation_id,
                "timestamp": 1,
                "data": {
                    "task_id": task_id,
                    "task_type": "AUTO",
                    "business_type": "outbound",
                    "workline_code": line_code,
                    "queue_revision": 1,
                    "dispatch_sequence": 1,
                },
            }
        ),
    }

    @asynccontextmanager
    async def process(name, *args):
        path = tmp_path / f"{name}.log"
        with path.open("w") as log:
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                *args,
                cwd=tmp_path,
                env=env,
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                yield child, path
            finally:
                if child.returncode is None:
                    child.terminate()
                    try:
                        await asyncio.wait_for(child.wait(), timeout=8)
                    except TimeoutError:
                        child.kill()
                        await child.wait()

    async def read_until(predicate, *processes):
        try:
            async with asyncio.timeout(poll_timeout_s):
                while True:
                    for child, path in processes:
                        assert child.returncode is None, path.read_text()
                    async with pg_sessions() as session:
                        task = await session.get(AutoTask, task_id)
                        original = tuple(
                            await session.scalars(
                                select(AutoTaskRequest).where(AutoTaskRequest.task_id == task_id)
                            )
                        )
                    if task and len(original) == 1 and predicate(task, original[0]):
                        return task, original[0]
                    await asyncio.sleep(poll_interval_s)
        except TimeoutError as error:
            logs = "\n\n".join(f"{path}:\n{path.read_text()}" for _, path in processes)
            raise AssertionError(f"timed out waiting for AUTO task state\n{logs}") from error

    async def settle(message_id, operation_id, status, code, data):
        store = MessageStore(pg_sessions, records=history_records)
        claims = await store.claim(1, {target.name: target})
        assert len(claims) == 1 and claims[0].message_id == message_id
        result = HttpResult(
            DeliveryState.HTTP_RESPONSE_COMPLETE,
            None,
            status,
            (),
            json.dumps(
                {
                    "operation_id": operation_id,
                    "timestamp": 2,
                    "code": code,
                    "data": data,
                }
            ).encode(),
        )
        verdict = ADAPTERS[DECISIONS_PROTOCOL].classify_response(claims[0].message, result)
        assert await store.finish(
            claims[0], AttemptOutcome(MessageStatus.DONE, result=result, verdict=verdict)
        )

    async def driver(name, code):
        async with process(name, "-c", code) as (child, path):
            assert await asyncio.wait_for(child.wait(), timeout=process_timeout_s) == 0, (
                path.read_text()
            )

    async def wait_for_worker_success(worker, task_id):
        child, path = worker
        received = f"Task business.advance_pending[{task_id}] received"
        succeeded = f"Task business.advance_pending[{task_id}] succeeded"
        try:
            async with asyncio.timeout(poll_timeout_s):
                while True:
                    assert child.returncode is None, path.read_text()
                    log = path.read_text()
                    if received in log and succeeded in log:
                        return
                    await asyncio.sleep(poll_interval_s)
        except TimeoutError as error:
            raise AssertionError(
                f"timed out waiting for SCAN_COMPLETED wakeup worker execution\n{path.read_text()}"
            ) from error

    async def wait_for_periodic_success(worker, beat, excluded_task_id):
        worker_child, worker_path = worker
        beat_child, beat_path = beat
        received_pattern = re.compile(r"Task business\.advance_pending\[([^]]+)\] received")
        try:
            async with asyncio.timeout(poll_timeout_s):
                while True:
                    assert worker_child.returncode is None, worker_path.read_text()
                    assert beat_child.returncode is None, beat_path.read_text()
                    worker_log = worker_path.read_text()
                    beat_log = beat_path.read_text()
                    periodic_sent = "Sending due task advance-business-smt_auto" in beat_log
                    received_ids = set(received_pattern.findall(worker_log))
                    for task_id in received_ids - {excluded_task_id}:
                        if (
                            periodic_sent
                            and f"Task business.advance_pending[{task_id}] succeeded" in worker_log
                        ):
                            return task_id
                    await asyncio.sleep(poll_interval_s)
        except TimeoutError as error:
            raise AssertionError(
                "timed out waiting for Beat-triggered AUTO progression\n"
                f"worker={worker_path.read_text()}\nbeat={beat_path.read_text()}"
            ) from error

    async def poll_record(model, condition, predicate, *processes):
        async with asyncio.timeout(poll_timeout_s):
            while True:
                for child, path in processes:
                    assert child.returncode is None, path.read_text()
                async with pg_sessions() as session:
                    rows = tuple(await session.scalars(select(model).where(condition)))
                if len(rows) == 1 and predicate(rows[0]):
                    return rows[0]
                await asyncio.sleep(poll_interval_s)

    try:
        async with process(
            "receiver",
            "-c",
            """
import os
import auto_celery
from app.business_wakeups import notify_business_committed
from app.integrations.wms_callback.receiver import receive
from app.tasks._db import run_with_factory
from app.tasks.business_tasks import _runtime

async def deliver(factory):
    async with factory.begin() as session:
        response = await receive(
            session, os.environ["AUTO_RECEIPT"].encode(), runtime=_runtime(factory, None),
            on_business_committed=notify_business_committed,
        )
        assert response.status_code == 202, response.body

run_with_factory(os.environ["DATABASE_URL"], deliver)
""",
        ) as (child, path):
            assert await asyncio.wait_for(child.wait(), timeout=process_timeout_s) == 0, (
                path.read_text()
            )
        assert await real_redis.llen(queue) == 1
        worker_args = (
            "-m",
            "celery",
            "-A",
            "auto_celery:celery_app",
            "worker",
            "-l",
            "INFO",
            "-P",
            "solo",
            "-c",
            "1",
            "-Q",
            queue,
            "-n",
            queue + "@localhost",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
        )
        async with process("worker", *worker_args) as worker:
            _, original = await read_until(lambda task, _: task.status == "PREPARING", worker)
        await settle(original.message_id, original.operation_id, 202, "PREPARE_ACCEPTED", {})
        assert await real_redis.llen(queue) == 0
        async with (
            process("worker-restarted", *worker_args) as worker,
            process(
                "beat-restarted",
                "-m",
                "celery",
                "-A",
                "auto_celery:celery_app",
                "beat",
                "-l",
                "INFO",
                "--schedule",
                str(tmp_path / "beat-restarted"),
                "--pidfile",
                str(tmp_path / "beat-restarted.pid"),
            ) as beat,
        ):
            task, recovered = await read_until(
                lambda task, request: (
                    task.prepare_accepted_at_ms is not None and not request.unresolved
                ),
                worker,
                beat,
            )
        await driver(
            "scan2",
            """
import asyncio
import json
import os

import auto_celery
from sqlalchemy import select

from app.business_wakeups import notify_business_committed
from app.businesses import catalog
from app.businesses.smt_auto import service as smt_auto_service
from app.businesses.smt_auto.locking import WorkLineBusy
from app.businesses.smt_auto.models import AutoBinWork, AutoOutboundDecisionRound, AutoTask
from app.integrations.ecs_callback.receiver import receive_ecs_event
from app.services.device_bindings import resolve_binding
from app.models import ReliableMessage
from app.tasks._db import run_with_factory
from app.tasks.business_tasks import _runtime

async def deliver(factory):
    runtime = _runtime(factory, "smt_auto")
    async with factory.begin() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        response = await receive_ecs_event(
            session, json.dumps({
                "device_code": os.environ["AUTO_DEVICE"], "event_type": "SCAN_COMPLETED",
                "timestamp": 3, "data": {"bin_code": "A000000001-C"},
            }).encode(),
            resolve_binding=resolve_binding, resolve_input_target=catalog.input_target,
            runtime=runtime, on_business_committed=notify_business_committed,
        )
        assert response.status_code == 200, response.body
        work_id = await session.scalar(
            select(AutoBinWork.id).where(AutoBinWork.device_code == os.environ["AUTO_DEVICE"])
        )
        assert work_id is not None
    host = runtime.services["smt_auto"]
    barrier = asyncio.Barrier(2)
    original_lock_line = smt_auto_service.lock_line

    async def synchronized_lock_line(session, dispatch, work_line_id, **kwargs):
        await asyncio.wait_for(barrier.wait(), timeout=10)
        return await original_lock_line(session, dispatch, work_line_id, **kwargs)

    smt_auto_service.lock_line = synchronized_lock_line
    try:
        outcomes = await asyncio.gather(
            host.advance("BIN", work_id), host.advance("BIN", work_id), return_exceptions=True
        )
    finally:
        smt_auto_service.lock_line = original_lock_line

    busy = [outcome for outcome in outcomes if isinstance(outcome, WorkLineBusy)]
    assert len(busy) == 1
    assert sum(not isinstance(outcome, BaseException) for outcome in outcomes) == 1
    assert all(
        not isinstance(outcome, BaseException) or isinstance(outcome, WorkLineBusy)
        for outcome in outcomes
    )
    async with factory.begin() as verify:
        work = await verify.get(AutoBinWork, work_id)
        rounds = tuple(
            await verify.scalars(
                select(AutoOutboundDecisionRound).where(
                    AutoOutboundDecisionRound.bin_work_id == work_id
                )
            )
        )
        assert work is not None and work.pending is True
        task = await verify.get(AutoTask, work.task_id)
        assert task is not None and task.status == "PREPARING" and task.plan_revision == 0
        assert len(rounds) == 1
        round_ = rounds[0]
        assert (
            round_.purpose,
            round_.round_no,
            round_.operation,
            round_.bin_work_id,
            round_.unresolved,
        ) == ("WORK_PLAN", 1, "outbound.bin.work_plan@v1", work_id, True)
        messages = tuple(
            await verify.scalars(
                select(ReliableMessage).where(
                    ReliableMessage.operation == round_.operation,
                    ReliableMessage.operation_id == round_.operation_id,
                )
            )
        )
        assert len(messages) == 1 and messages[0].id == round_.message_id

run_with_factory(os.environ["DATABASE_URL"], deliver)
""",
        )
        assert await real_redis.llen(queue) == 1
        queued_wakeup = await real_redis.lindex(queue, 0)
        assert queued_wakeup is not None
        queued_message = json.loads(queued_wakeup)
        assert queued_message["headers"]["task"] == "business.advance_pending"
        assert queued_message["headers"][TRIGGER_KIND_HEADER] == IMMEDIATE_TRIGGER_KIND
        queued_body = json.loads(base64.b64decode(queued_message["body"]))
        assert queued_body[0] == ["smt_auto"] and queued_body[1] == {}
        scan_wakeup_task_id = queued_message["headers"]["id"]
        async with (
            process("worker-after-scan2", *worker_args) as worker,
            process(
                "beat-after-scan2",
                "-m",
                "celery",
                "-A",
                "auto_celery:celery_app",
                "beat",
                "-l",
                "INFO",
                "--schedule",
                str(tmp_path / "beat-after-scan2"),
                "--pidfile",
                str(tmp_path / "beat-after-scan2.pid"),
            ) as beat,
        ):
            for _ in range(int(10 / poll_interval_s)):
                if not await real_redis.llen(queue):
                    break
                await asyncio.sleep(poll_interval_s)
            assert await real_redis.llen(queue) == 0
            await wait_for_worker_success(worker, scan_wakeup_task_id)
            worker_log = worker[1].read_text()
            assert (
                worker_log.count(f"Task business.advance_pending[{scan_wakeup_task_id}] received")
                == 1
            )
            assert (
                worker_log.count(f"Task business.advance_pending[{scan_wakeup_task_id}] succeeded")
                == 1
            )
            await wait_for_periodic_success(worker, beat, scan_wakeup_task_id)
            decision = await poll_record(
                AutoOutboundDecisionRound,
                AutoOutboundDecisionRound.task_id == task_id,
                lambda record: record.operation == "outbound.bin.work_plan@v1",
                worker,
                beat,
            )
            async with pg_sessions() as verify:
                persisted_rounds = tuple(
                    await verify.scalars(
                        select(AutoOutboundDecisionRound).where(
                            AutoOutboundDecisionRound.task_id == task_id
                        )
                    )
                )
                persisted_work = await verify.scalar(
                    select(AutoBinWork).where(AutoBinWork.task_id == task_id)
                )
                persisted_messages = tuple(
                    await verify.scalars(
                        select(ReliableMessage).where(
                            ReliableMessage.operation == persisted_rounds[0].operation,
                            ReliableMessage.operation_id == persisted_rounds[0].operation_id,
                        )
                    )
                )
            assert len(persisted_rounds) == 1
            assert persisted_rounds[0].id == decision.id
            assert persisted_work is not None and persisted_work.pending is True
            assert len(persisted_messages) == 1
            assert persisted_messages[0].id == persisted_rounds[0].message_id
            await settle(
                decision.message_id, decision.operation_id, 200, "DECIDED", {"result": "NO_WORK"}
            )
            work = await poll_record(
                AutoBinWork,
                AutoBinWork.task_id == task_id,
                lambda record: record.release_command_code is not None,
                worker,
                beat,
            )
            env["AUTO_CANCEL"] = json.dumps(
                {
                    "operation": "sorting.task.cancel@v1",
                    "operation_id": cancel_id,
                    "timestamp": 4,
                    "data": {"task_id": task_id, "cancel_scope": "TASK"},
                }
            )
            await driver(
                "cancel",
                """
import os
import auto_celery
from app.business_wakeups import notify_business_committed
from app.integrations.wms_callback.receiver import receive
from app.tasks._db import run_with_factory
from app.tasks.business_tasks import _runtime

async def deliver(factory):
    async with factory.begin() as session:
        response = await receive(
            session, os.environ["AUTO_CANCEL"].encode(), runtime=_runtime(factory, None),
            on_business_committed=notify_business_committed,
        )
        assert response.status_code == 202, response.body

run_with_factory(os.environ["DATABASE_URL"], deliver)
""",
            )
            env["AUTO_COMMAND"] = work.release_command_code
            await driver(
                "scan2-result",
                """
import json
import os

import auto_celery
from app.business_wakeups import ecs_result_committed
from app.integrations.ecs_command.protocol import PROTOCOL
from app.integrations.ecs_command.result import receive_ecs_result
from app.reliable.store import MessageStore
from app.tasks._db import run_with_factory
from app.tasks.business_tasks import _runtime

async def deliver(factory):
    runtime = _runtime(factory, "smt_auto")
    host = runtime.services["smt_auto"]
    commands = host.capabilities.ecs
    outbox = commands.outbox
    target = outbox.targets[commands.target]
    from app.integrations import history as history_records
    store = MessageStore(
        factory, lifecycles={PROTOCOL: outbox.lifecycles[PROTOCOL]}, records=history_records
    )
    claims = await store.claim(1, {target.name: target})
    assert len(claims) == 1 and claims[0].message.business_key == os.environ["AUTO_COMMAND"]
    assert await store.before_send(claims[0], target)
    async with factory.begin() as session:
        response = await receive_ecs_result(session, json.dumps({
            "command_code": os.environ["AUTO_COMMAND"], "device_code": os.environ["AUTO_DEVICE"],
            "result": "SUCCESS", "finish_time": 4, "data": {},
        }).encode(), commands, on_result=ecs_result_committed)
        assert response.status_code == 200, response.body

run_with_factory(os.environ["DATABASE_URL"], deliver)
""",
            )
            recovered_work = await poll_record(
                AutoBinWork,
                AutoBinWork.task_id == task_id,
                lambda record: record.release_consumed_at_ms is not None,
                worker,
                beat,
            )
            assert recovered_work.arrival_id == work.arrival_id
            assert recovered_work.release_command_code == work.release_command_code
            assert recovered_work.release_result_ref and not recovered_work.pending
        assert recovered.id == original.id
        assert (recovered.operation_id, recovered.message_id) == (
            original.operation_id,
            original.message_id,
        )
        assert task.first_plan_deadline_ms is None
    finally:
        async with pg_sessions.begin() as session:
            message_ids = select(AutoTaskRequest.message_id).where(
                AutoTaskRequest.task_id == task_id
            )
            decision_ids = select(AutoOutboundDecisionRound.message_id).where(
                AutoOutboundDecisionRound.task_id == task_id
            )
            command_codes = select(EcsCommand.command_code).where(
                EcsCommand.device_code == device_code
            )
            await session.execute(
                delete(ReliableMessage).where(
                    ReliableMessage.id.in_(decision_ids)
                    | ReliableMessage.business_key.in_(command_codes)
                )
            )
            await session.execute(
                delete(AutoOutboundDecisionRound).where(
                    AutoOutboundDecisionRound.task_id == task_id
                )
            )
            await session.execute(delete(AutoBinWork).where(AutoBinWork.task_id == task_id))
            for key in ("bin_passage", "workline_state"):
                table = ROLLER_TABLES[key]
                await session.execute(delete(table).where(table.c.work_line_id == line_id))
            await session.execute(
                update(CallbackReceipt)
                .where(
                    CallbackReceipt.active.is_(True),
                )
                .values(active=False)
                .where(CallbackReceipt.device_code == device_code)
            )
            await session.execute(delete(Device).where(Device.device_code == device_code))
            await session.execute(delete(DeviceRoute).where(DeviceRoute.id == route_id))
            await session.execute(
                delete(ReliableMessage).where(ReliableMessage.id.in_(message_ids))
            )
            await session.execute(delete(AutoTaskRequest).where(AutoTaskRequest.task_id == task_id))
            await session.execute(delete(AutoTaskInput).where(AutoTaskInput.task_id == task_id))
            await session.execute(delete(AutoTask).where(AutoTask.task_id == task_id))
            await session.execute(
                update(CallbackReceipt)
                .where(
                    CallbackReceipt.active.is_(True),
                )
                .values(active=False)
                .where(CallbackReceipt.operation_id.in_((operation_id, cancel_id)))
            )
            await session.execute(delete(WorkLine).where(WorkLine.id == line_id))
        await real_redis.delete(queue)
