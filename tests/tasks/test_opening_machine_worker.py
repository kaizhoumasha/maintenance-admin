"""A real API sender, Redis worker, Beat and ECS peer drive the opening line."""

import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.businesses.opening_machine.models import (
    OpeningAction,
    OpeningCarton,
    OpeningSupplyEntry,
    OpeningTask,
)
from app.core import get_settings
from app.models import Permission, ReliableMessage, Role, User
from tests.helpers import bearer
from tests.migration_helpers import isolated_schema_database


async def stop(child):
    if child.returncode is None:
        child.terminate()
        try:
            await asyncio.wait_for(child.wait(), 10)
        except TimeoutError:
            child.kill()
            await child.wait()


@pytest.fixture
async def opening_stack(pg_url, real_redis, unused_tcp_port_factory, tmp_path):
    api_port, ecs_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    origin = f"http://127.0.0.1:{api_port}"
    queue = "opening-" + uuid4().hex
    # The API publishes to the same private queue as Beat. Keep the real five-second schedule.
    (tmp_path / "opening_runtime.py").write_text(f"""from celery.signals import task_postrun
from app.tasks.celery_app import celery_app
celery_app.conf.update(task_queues=None, task_routes=None)
celery_app.conf.update(task_default_queue="{queue}", task_always_eager=False)
schedule_name = "advance-business-opening_machine"
celery_app.conf.beat_schedule = {{schedule_name: celery_app.conf.beat_schedule[schedule_name]}}
celery_app.conf.beat_schedule[schedule_name]["options"]["headers"] = {{"opening_tick": True}}

@task_postrun.connect
def observe_tick(task, state, **kwargs):
    if state == "SUCCESS" and (task.request.headers or {{}}).get("opening_tick"):
        with open("completed-ticks", "a") as ticks:
            ticks.write(".")
""")
    (tmp_path / "opening_api.py").write_text(
        """import asyncio
from pathlib import Path

import opening_runtime
from app.main import app


@app.middleware("http")
async def delay_result_response(request, call_next):
    response = await call_next(request)
    if request.url.path == "/api/v1/callback/result" and Path("delay-result-response").exists():
        await asyncio.sleep(30)
    return response
"""
    )
    async with isolated_schema_database(pg_url) as (url, engine), AsyncExitStack() as stack:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as session:
            perm = await session.scalar(
                select(Permission).where(Permission.code == "dev:ecs:send_real")
            )
            operator = User(
                username="operator",
                email="op@example.com",
                hashed_password="disabled",
                roles=[
                    Role(
                        name="opening",
                        permissions=[perm or Permission(code="dev:ecs:send_real", name="Mock")],
                    )
                ],
            )
            session.add(operator)
            await session.flush()
            headers = bearer(operator.id)
        env = dict(
            PATH=os.environ["PATH"],
            PYTHONPATH=str(Path.cwd()),
            ENVIRONMENT="local",
            OPENING_ECS_LINES=json.dumps(
                {
                    "OPEN-MOCK-01": dict(
                        completion_device="MOCK-CLOSE",
                        pcs_per_board=2,
                        exception_notify=True,
                        report_carton_opened=True,
                    )
                }
            ),
            DATABASE_URL=url,
            REDIS_URL=os.environ["TEST_REDIS_URL"],
            JWT_SECRET_KEY=get_settings().JWT_SECRET_KEY,
            RELIABLE_TARGETS=json.dumps(
                {
                    "targets": {
                        protocol: {"protocol": protocol, "base_url": origin}
                        for protocol in ("wms-facts", "wms-decisions", "wms-transport")
                    }
                }
            ),
        )
        stack.push_async_callback(real_redis.delete, queue, "_kombu.binding." + queue)
        children = {}
        primary_api_name = "api"

        async def launch(name, *args):
            path = tmp_path / f"{name}.log"
            with path.open("w") as log:
                child = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    *args,
                    cwd=tmp_path,
                    env=env,
                    stdout=log,
                    stderr=asyncio.subprocess.STDOUT,
                )
            children[path] = child
            stack.push_async_callback(stop, child)

        async def until(read, check=bool):
            try:
                async with asyncio.timeout(120):
                    while True:
                        for path, child in children.items():
                            assert child.returncode is None, f"process exited: {path}"
                        try:
                            value = await read()
                            if check(value):
                                return value
                        except httpx.ConnectError:
                            pass
                        await asyncio.sleep(0.2)
            except TimeoutError:
                pytest.fail(f"Timed out waiting for {read.__name__}, logs in {tmp_path}")

        celery = ("celery", "-A", "opening_runtime:celery_app")

        async def start_worker(name):
            await launch(
                name,
                *celery,
                "worker",
                "-P",
                "solo",
                "-c",
                "1",
                "-l",
                "INFO",
                "--without-gossip",
                "--without-mingle",
            )

        async def start_beat(name):
            await launch(
                name,
                *celery,
                "beat",
                "-l",
                "INFO",
                "--schedule",
                str(tmp_path / f"{name}-schedule"),
            )

        async def restart_worker():
            for path, child in list(children.items()):
                if path.name == "worker.log":
                    await stop(child)
                    del children[path]
                    break
            await start_worker("worker-restarted")

        async def start_api(name, port=None):
            port = (
                api_port
                if port is None and name in {"api", "api-restarted"}
                else port or unused_tcp_port_factory()
            )
            await launch(name, "uvicorn", "opening_api:app", "--port", str(port))
            return port

        async def restart_api(name="api-restarted"):
            nonlocal primary_api_name
            if name == "api-restarted":
                for path, child in list(children.items()):
                    if path.name == f"{primary_api_name}.log":
                        await stop(child)
                        del children[path]
                        break
                port = await start_api(name)
                primary_api_name = name
                return port
            return await start_api(name)

        peer = await stack.enter_async_context(
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{ecs_port}", trust_env=False)
        )
        api = await stack.enter_async_context(
            httpx.AsyncClient(base_url=origin, headers=headers, trust_env=False)
        )
        await launch(
            "ecs",
            "scripts.opening_ecs_mock",
            "--prepare-line",
            "--port",
            str(ecs_port),
            "--wes-port",
            str(api_port),
        )
        await until(lambda: peer.get("/mock/commands"), lambda r: r.status_code == 200)
        await start_api("api")
        await until(lambda: api.get("/health"), lambda r: r.status_code == 200)
        await launch(
            "worker",
            *celery,
            "worker",
            "-P",
            "solo",
            "-c",
            "1",
            "-l",
            "INFO",
            "--without-gossip",
            "--without-mingle",
        )
        await launch("beat", *celery, "beat", "-l", "INFO")
        yield api, peer, factory, until, restart_worker, start_worker, start_beat, restart_api
        assert all(child.returncode is None for child in children.values())


@pytest.fixture
async def repeat_stopped_ticks(opening_stack, real_redis, tmp_path):
    """Exercise duplicate Beat scans while ECS owns the next step."""
    from app.tasks.periodic_wakeup import PeriodicWakeupLease, stopped_key

    until = opening_stack[3]
    marker = tmp_path / "completed-ticks"
    lease = PeriodicWakeupLease(os.environ["TEST_REDIS_URL"])

    async def stopped():
        return await real_redis.get(stopped_key("opening_machine"))

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    async def repeat(count):
        token = await until(stopped)
        before = await ticks()
        for _ in range(count):
            # Simulate a redundant wake only after the previous scan suspended Beat.
            assert await asyncio.to_thread(lease.resume_if_stopped, "opening_machine", token)
            token = await until(stopped, lambda value, old=token: value and value != old)
        await until(ticks, lambda value: value >= before + count)

    try:
        yield repeat
    finally:
        lease.redis.close()


async def test_opening_rejected_pick_waits_for_removal_then_resupplies_once(opening_stack):
    api, peer, factory, until, *_ = opening_stack

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def scan(pick, barcode):
        path = f"/mock/commands/{pick}"
        (await peer.post(path + "/result", json={"result": "SUCCESS"})).raise_for_status()
        data = dict(source_command_code=pick, location="OP-STATION_SCAN1", barcode=barcode)
        body = dict(device_code="MOCK-SCAN1", data=data)
        (await peer.post(path + "/event", json=body)).raise_for_status()

    response = await api.post(
        "/api/v1/dev/opening-machine/wms/tasks",
        json=dict(task_id="ng", dispatch_sequence=1, upper_qty=2, lower_qty=1),
    )
    assert response.status_code == 202
    first = (await until(commands))[0]["command_code"]
    (await peer.put("/mock/available?value=false")).raise_for_status()
    lower = "P151-1238-000.FHF,Q22,M151-1238-000.FCC-04032-01-GP3,D,L2609,SCMC00120260225000312"
    await scan(first, lower)

    async def failed_delivery():
        async with factory() as session:
            return await session.scalar(
                select(ReliableMessage).where(ReliableMessage.last_http_status == 503)
            )

    failed = await until(failed_delivery)
    assert failed.protocol == "ecs-command"
    assert len(await commands()) == 1
    (await peer.put("/mock/available?value=true")).raise_for_status()

    async def decisions():
        return (await peer.get("/mock/decisions")).raise_for_status().json()

    decision = [{"source_command_code": first, "decision": "NG"}]
    assert await until(decisions) == decision
    assert len(await commands()) == 1
    async with factory() as session:
        task = await session.scalar(select(OpeningTask))
        assert task.wait_reason == "OUTBOUND_REJECTED"
        assert task.upper_processed_qty == 0 and not task.supply_report_operation_id
        assert not await session.scalar(select(OpeningCarton))

    body = dict(
        device_code="MOCK-NG", data=dict(location="STATION_INPUT01", source_command_code=first)
    )
    for _ in range(2):
        response = await peer.post(f"/mock/commands/{first}/event", json=body)
        assert response.status_code == 200
    replacement = (await until(commands, lambda rows: len(rows) >= 2))[1]
    assert replacement["task_type"] == "PICK_AND_PUT"
    assert replacement["command_code"] != first
    upper = "P151-1531-000.AHF,Q16,M151-1531-000.ACC-04031-01-GP3,D,L2642,SCMC00120261013000019"
    await scan(replacement["command_code"], upper)
    rows = await until(commands, lambda rows: len(rows) >= 3)
    assert [row["task_type"] for row in rows] == ["PICK_AND_PUT", "PICK_AND_PUT", "OPEN_CARTON"]
    assert rows[2]["params"]["source_command_code"] == replacement["command_code"]
    assert rows[2]["params"]["carton_id"] == upper
    assert await decisions() == decision
    async with factory() as session:
        delivered = await session.get(ReliableMessage, failed.id)
        assert delivered.status == "DONE" and delivered.attempts >= 2


async def test_opening_worker_recovers_deliveries_and_consumes_two_orders(opening_stack, tmp_path):
    api, peer, factory, until, _, _, _, _ = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    mode = "/api/v1/dev/mock-wms/mode"
    index = 0

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def waiting_for_event():
        marker = tmp_path / "completed-ticks"

        async def ticks():
            return marker.stat().st_size if marker.exists() else 0

        before = await ticks()
        await until(ticks, lambda count: count > before)
        assert len(await commands()) == index

    async def next_command(kind):
        nonlocal index
        command = (await until(commands, lambda items: len(items) > index))[index]
        index += 1
        assert command["task_type"] == kind
        if kind == "TASK_COMPLETED":
            assert command["device_code"] == "MOCK-CLOSE"
        return command["command_code"], command["params"]

    async def success(code):
        response = await peer.post(f"/mock/commands/{code}/result", json={"result": "SUCCESS"})
        assert response.status_code == 200, response.text

    origins = {}

    async def event(code, device, location, barcode, **fields):
        response = await peer.post(
            f"/mock/commands/{code}/event",
            json={
                "device_code": device,
                "data": dict(
                    source_command_code=origins[barcode],
                    location=location,
                    barcode=barcode,
                    **fields,
                ),
            },
        )
        assert response.status_code == 200, response.text

    async def submit(task_id, sequence, upper, lower):
        response = await api.post(
            tasks,
            json=dict(
                task_id=task_id, dispatch_sequence=sequence, upper_qty=upper, lower_qty=lower
            ),
        )
        assert response.status_code == 202, response.text

    async def outage():
        async with factory() as session:
            return await session.scalar(
                select(ReliableMessage).where(ReliableMessage.last_http_status == 503)
            )

    async def complete(task_id, upper, lower):
        async def task():
            async with factory() as session:
                return await session.scalar(
                    select(OpeningTask).where(OpeningTask.task_id == task_id)
                )

        ready = await until(task, lambda row: row.supply_report_operation_id and not row.pending)
        assert (ready.upper_processed_qty, ready.lower_processed_qty) == (upper, lower)
        async with factory() as session:
            entries = (
                await session.scalars(
                    select(OpeningSupplyEntry).where(OpeningSupplyEntry.task_id == task_id)
                )
            ).all()
            assert sorted((e.carton_id, e.drawn_pcs, e.pending) for e in entries) == [
                ("LOWER", lower, False),
                ("UPPER", upper, False),
            ]
        path = tasks + "/" + task_id
        assert (await api.get(path)).json()[
            "supply_report_operation_id"
        ] == ready.supply_report_operation_id
        assert (await api.post(path + "/complete")).status_code == 202
        code, params = await next_command("TASK_COMPLETED")
        assert params["task_id"] == task_id and (await task()).pending
        await success(code)
        await until(task, lambda row: row.state == "COMPLETED" and not row.pending)

    async def first_status():
        return (await api.get(tasks + "/first")).raise_for_status().json()

    (await peer.put("/mock/available?value=false")).raise_for_status()
    await submit("first", 1, 5, 3)
    original = await until(outage)
    assert original.protocol == "ecs-command" and not await commands()
    (await peer.put("/mock/available?value=true")).raise_for_status()
    for cover, qty in (("UPPER", 5), ("LOWER", 3)):
        pick, params = await next_command("PICK_AND_PUT")
        assert params["source"]["cover_type"] == cover
        assert params["source"]["bin_type"] == "548"
        origins[cover] = pick
        await success(pick)
        if cover == "UPPER":
            assert original.operation_id == pick
            await waiting_for_event()
            (await api.put(mode, json={"mode": "unavailable"})).raise_for_status()
        await event(pick, "MOCK-SCAN1", "OP-STATION_SCAN1", cover)
        if cover == "UPPER":
            validation = await until(outage)
            assert validation.operation == "opening_machine.carton.validate@v1"
            assert len(await commands()) == index
            (await api.put(mode, json={"mode": "accept"})).raise_for_status()
        opened, params = await next_command("OPEN_CARTON")
        assert params == dict(
            task_id="first",
            carton_id=cover,
            cover_type=cover,
            product_code="548",
            max_get_layers=(qty + 1) // 2,
            source_command_code=pick,
        )
        assert cover not in (await first_status())["outbound_cartons"]
        await success(opened)
        await success(opened)
        status = await until(
            first_status, lambda row, cover=cover: cover in row["outbound_cartons"]
        )
        outbound = status["outbound_cartons"][cover]
        assert outbound["command_code"] == opened
        assert outbound["outbound_qty"] == (22 if cover == "UPPER" else 16)
        assert len(await commands()) == index
        await event(
            opened, "MOCK-ROLL", "OP-BUFFER_BEFORE_WORK", cover, carton_id=cover, cover_type=cover
        )
        await event(opened, "MOCK-WORK", "OP-WORK01", cover, carton_id=cover, cover_type=cover)
        if cover == "UPPER":
            await event(
                opened,
                "MOCK-BUFFER",
                "OP-BUFFER01",
                cover,
                carton_id=cover,
                cover_type=cover,
                buffer_no=1,
            )
    await complete("first", 5, 3)
    async with factory() as session:
        boxes = {
            box.cover_type: (box.state, box.available_pcs)
            for box in await session.scalars(select(OpeningCarton))
        }
        assert boxes == {"UPPER": ("CACHED", 17), "LOWER": ("AT_WORK", 13)}
        retried = await session.get(ReliableMessage, validation.id)
        assert retried.status == "DONE" and retried.attempts >= 2
    await submit("second", 2, 17, 5)

    async def second_status():
        return (await api.get(tasks + "/second")).raise_for_status().json()

    held = await until(
        second_status, lambda row: row["wes_wait_reason"] == "BOTH_POSITIONS_OCCUPIED"
    )
    assert not held["started"]
    await waiting_for_event()
    adjusted = await api.put(
        tasks + "/second/quantities", json={"task_version": 2, "upper_qty": 17, "lower_qty": 13}
    )
    assert adjusted.status_code == 202, adjusted.text
    move, params = await next_command("MOVE_BACKWARD")
    assert params == {"source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}}
    await success(move)
    await success(move)
    await waiting_for_event()
    async with factory() as session:
        second = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "second"))
        assert (second.upper_processed_qty, second.lower_processed_qty) == (0, 13)
        assert second.supply_report_operation_id is None
        assert {
            c.cover_type: (c.state, c.available_pcs, c.source_command_code)
            for c in await session.scalars(select(OpeningCarton))
        } == {"UPPER": ("CACHED", 17, origins["UPPER"]), "LOWER": ("CONSUMED", 0, origins["LOWER"])}
    await event(move, "MOCK-WORK", "OP-WORK01", "UPPER", carton_id="UPPER", cover_type="UPPER")
    await event(move, "MOCK-WORK", "OP-WORK01", "UPPER", carton_id="UPPER", cover_type="UPPER")
    await complete("second", 17, 13)
    assert not (await second_status())["outbound_cartons"]
    assert len(await commands()) == index
    async with factory() as session:
        boxes = (await session.scalars(select(OpeningCarton))).all()
        assert len(boxes) == 2 and all(
            box.available_pcs == 0 and box.state == "CONSUMED" for box in boxes
        )
        actions = (
            await session.scalars(
                select(OpeningAction).where(OpeningAction.task_id.in_(("first", "second")))
            )
        ).all()
        assert (
            sorted((action.task_id, action.kind) for action in actions).count(
                ("second", "MOVE_BACKWARD")
            )
            == 1
        )
        assert not any(
            action.task_id == "second" and action.kind == "OPEN_CARTON" for action in actions
        )

    # A terminal physical failure cannot be recovered by retrying the same command.
    await submit("blocked", 3, 2, 1)
    pick, _ = await next_command("PICK_AND_PUT")
    path = f"/mock/commands/{pick}/result"
    failed = {"result": "FAILED", "error_detail": {"code": "PICK_FAILED", "msg": "check carton"}}
    assert (await peer.post(path, json=failed)).status_code == 200
    alarm, params = await next_command("EXCEPTION_NOTIFY")
    assert params["source_command_code"] == pick
    cleared = {
        "result": "SUCCESS",
        "clearance": {"resolution": "CLEARED", "operator_note": "checked"},
    }
    assert (await peer.post(f"/mock/commands/{alarm}/result", json=cleared)).status_code == 200
    assert (await peer.post(path, json={"result": "SUCCESS"})).status_code == 409
    await waiting_for_event()
    async with factory() as session:
        blocked = await session.scalar(select(OpeningTask).where(OpeningTask.task_id == "blocked"))
        assert blocked.pending and blocked.state == "STARTED"
        assert blocked.upper_processed_qty == blocked.lower_processed_qty == 0
        assert blocked.supply_report_operation_id is None


async def test_opening_worker_retries_while_ecs_is_online_but_in_error(opening_stack, tmp_path):
    api, peer, factory, until, _, _, _, _ = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=ERROR")
    response = await api.post(
        tasks,
        json={"task_id": "error-recovery", "dispatch_sequence": 1, "upper_qty": 1, "lower_qty": 1},
    )
    assert response.status_code == 202, response.text

    first_tick = await until(ticks)
    assert first_tick > 0
    await until(lambda: ticks(), lambda count: count >= first_tick + 1)
    assert await commands() == []

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "error-recovery")
        )
        assert task is not None and task.pending is True

    await peer.put("/mock/status?status=IDLE")
    command = await until(commands, lambda items: len(items) == 1)
    assert command[0]["task_type"] == "PICK_AND_PUT"


async def test_opening_worker_status_flaps_and_duplicate_ticks_remain_idempotent(
    opening_stack, tmp_path, repeat_stopped_ticks
):
    api, peer, factory, until, _, _, _, _ = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=ERROR")
    response = await api.post(
        tasks,
        json={
            "task_id": "flapping-recovery",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text

    first_tick = await until(ticks)
    await until(ticks, lambda count: count >= first_tick + 1)
    assert await commands() == []

    await peer.put("/mock/status?status=IDLE")
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    assert command[0]["task_type"] == "PICK_AND_PUT"

    await peer.put("/mock/status?status=ERROR")
    await repeat_stopped_ticks(2)
    assert [item["command_code"] for item in await commands()] == [command_code]

    await peer.put("/mock/status?status=IDLE")
    await repeat_stopped_ticks(2)
    assert [item["command_code"] for item in await commands()] == [command_code]

    async with factory() as session:
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "flapping-recovery",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(actions) == 1
        assert actions[0].command_code == command_code


async def test_opening_worker_restart_recovers_status_gate_without_duplicate_scan(
    opening_stack, tmp_path, repeat_stopped_ticks
):
    api, peer, factory, until, restart_worker, _, _, _ = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=ERROR")
    response = await api.post(
        tasks,
        json={
            "task_id": "restart-recovery",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text

    first_tick = await until(ticks)
    await until(ticks, lambda count: count >= first_tick + 1)
    assert await commands() == []

    await restart_worker()
    restarted_tick = await until(ticks, lambda count: count >= first_tick + 2)
    assert restarted_tick >= first_tick + 2
    assert await commands() == []

    await peer.put("/mock/status?status=IDLE")
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    assert command[0]["task_type"] == "PICK_AND_PUT"

    await repeat_stopped_ticks(2)
    assert [item["command_code"] for item in await commands()] == [command_code]

    async with factory() as session:
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "restart-recovery",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(actions) == 1
        assert actions[0].command_code == command_code


async def test_opening_multiple_workers_and_beats_converge_after_worker_exit(
    opening_stack, tmp_path, repeat_stopped_ticks
):
    api, peer, factory, until, restart_worker, start_worker, start_beat, _ = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await start_worker("worker-parallel")
    await start_beat("beat-parallel")
    await peer.put("/mock/status?status=ERROR")
    response = await api.post(
        tasks,
        json={
            "task_id": "parallel-recovery",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text

    first_tick = await until(ticks)
    await until(ticks, lambda count: count >= first_tick + 2)
    assert await commands() == []

    await peer.put("/mock/status?status=IDLE")
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    assert command[0]["task_type"] == "PICK_AND_PUT"

    await peer.put("/mock/status?status=ERROR")
    await restart_worker()
    await repeat_stopped_ticks(2)
    assert [item["command_code"] for item in await commands()] == [command_code]

    await peer.put("/mock/status?status=IDLE")
    await repeat_stopped_ticks(2)
    assert [item["command_code"] for item in await commands()] == [command_code]

    async with factory() as session:
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "parallel-recovery",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(actions) == 1
        assert actions[0].command_code == command_code


async def test_opening_duplicate_result_callbacks_keep_one_postgres_evidence_row(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, _, _, _ = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "duplicate-result",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]

    responses = await asyncio.gather(
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
    )
    assert sorted(response.status_code for response in responses) == [200, 200]

    from app.models import EcsResultEvidence

    async with factory() as session:
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        assert len(evidence) == 1
        assert evidence[0].applied is True


async def test_opening_api_restart_and_competing_replays_keep_postgres_evidence_consistent(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "api-restart-recovery",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]

    responses = await asyncio.gather(
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
    )
    assert sorted(response.status_code for response in responses) == [200, 200]

    await restart_api()
    await start_worker("worker-after-api-restart")
    await start_beat("beat-after-api-restart")
    await peer.put("/mock/status?status=ERROR")
    before = await ticks()
    await until(ticks, lambda count: count >= before + 2)

    responses = await asyncio.gather(
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
    )
    assert sorted(response.status_code for response in responses) == [200, 200]

    async with factory() as session:
        from app.models import EcsResultEvidence

        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        assert len(evidence) == 1
        assert evidence[0].applied is True


async def test_opening_injected_live_result_wire_replays_after_api_recovery(
    opening_stack, tmp_path
):
    """Replay an operator-provided ECS wire without sending any command to the site."""
    wire_file = os.getenv("OPENING_ECS_RESULT_WIRE_FILE")
    if not wire_file:
        pytest.skip("set OPENING_ECS_RESULT_WIRE_FILE to an approved captured ECS Result wire")

    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"

    wire = json.loads(await asyncio.to_thread(Path(wire_file).read_text))
    assert isinstance(wire, dict)
    assert {"command_code", "device_code", "result", "finish_time", "data"} <= wire.keys()

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "injected-live-result-replay",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    if wire["command_code"] == "__COMMAND_CODE__":
        wire["command_code"] = command[0]["command_code"]
    if wire["device_code"] == "__DEVICE_CODE__":
        wire["device_code"] = command[0]["device_code"]
    assert wire["command_code"] == command[0]["command_code"]
    assert wire["device_code"] == command[0]["device_code"]

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200, first.text
    recovery_port = await restart_api()
    recovery_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{recovery_port}", trust_env=False)
    try:
        await until(lambda: recovery_api.get("/health"), lambda result: result.status_code == 200)
        await start_worker("worker-injected-live-result")
        await start_beat("beat-injected-live-result")
        replay = await recovery_api.post("/api/v1/callback/result", json=wire)
        assert replay.status_code == 200, replay.text
        assert replay.content == first.content
    finally:
        await recovery_api.aclose()

    async with factory() as session:
        from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

        command_row = await session.get(EcsCommand, wire["command_code"])
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(
                    EcsResultEvidence.command_code == wire["command_code"]
                )
            )
        ).all()
        assert len(evidence) == 1
        receipt = (
            await session.scalars(
                select(CallbackReceipt).where(
                    CallbackReceipt.operation == "ecs.result",
                    CallbackReceipt.operation_id == evidence[0].semantic_digest,
                    CallbackReceipt.active.is_(True),
                )
            )
        ).all()
        assert len(receipt) == 1
        assert evidence[0].applied is True
        assert command_row.applied_result_id == evidence[0].semantic_digest
        assert receipt[0].reply_wire == evidence[0].response_wire == first.content


async def test_opening_injected_result_survives_multiple_api_exits_and_competing_scans(
    opening_stack,
):
    """Repeated API loss and cross-process replay converge on one durable result."""
    wire_file = os.getenv("OPENING_ECS_RESULT_WIRE_FILE")
    if not wire_file:
        pytest.skip("set OPENING_ECS_RESULT_WIRE_FILE to an approved captured ECS Result wire")

    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    wire = json.loads(await asyncio.to_thread(Path(wire_file).read_text))
    assert isinstance(wire, dict)
    assert {"command_code", "device_code", "result", "finish_time", "data"} <= wire.keys()

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        "/api/v1/dev/opening-machine/wms/tasks",
        json={
            "task_id": "injected-result-multi-recovery",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    if wire["command_code"] == "__COMMAND_CODE__":
        wire["command_code"] = command[0]["command_code"]
    if wire["device_code"] == "__DEVICE_CODE__":
        wire["device_code"] = command[0]["device_code"]
    assert wire["command_code"] == command[0]["command_code"]
    assert wire["device_code"] == command[0]["device_code"]

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200, first.text
    expected_body = first.content

    for round_number in range(3):
        recovery_port = await restart_api()
        recovery_api = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{recovery_port}", trust_env=False
        )
        try:
            await until(
                lambda client=recovery_api: client.get("/health"),
                lambda result: result.status_code == 200,
            )
            responses = await asyncio.gather(
                recovery_api.post("/api/v1/callback/result", json=wire),
                recovery_api.post("/api/v1/callback/result", json=wire),
                recovery_api.post("/api/v1/callback/result", json=wire),
            )
            assert all(item.status_code == 200 for item in responses)
            assert all(item.content == expected_body for item in responses)
        finally:
            await recovery_api.aclose()

        await start_worker(f"worker-injected-recovery-{round_number}-1")
        await start_worker(f"worker-injected-recovery-{round_number}-2")
        await start_beat(f"beat-injected-recovery-{round_number}-1")
        await start_beat(f"beat-injected-recovery-{round_number}-2")

    async with factory() as session:
        from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

        command_row = await session.get(EcsCommand, wire["command_code"])
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(
                    EcsResultEvidence.command_code == wire["command_code"]
                )
            )
        ).all()
        assert len(evidence) == 1
        receipts = (
            await session.scalars(
                select(CallbackReceipt).where(
                    CallbackReceipt.operation == "ecs.result",
                    CallbackReceipt.operation_id == evidence[0].semantic_digest,
                    CallbackReceipt.active.is_(True),
                )
            )
        ).all()
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "injected-result-multi-recovery")
        )
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "injected-result-multi-recovery",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(receipts) == 1
        assert evidence[0].applied is True
        assert evidence[0].response_wire == expected_body
        assert receipts[0].reply_wire == expected_body
        assert command_row.applied_result_id == evidence[0].semantic_digest
        assert task.state == "STARTED"
        assert task.pending is True
        assert len(actions) == 1


async def test_opening_injected_result_order_interleaving_preserves_projection_after_restarts(
    opening_stack,
):
    """Interleaved duplicate Result batches keep evidence and task projection stable."""
    wire_file = os.getenv("OPENING_ECS_RESULT_WIRE_FILE")
    if not wire_file:
        pytest.skip("set OPENING_ECS_RESULT_WIRE_FILE to an approved captured ECS Result wire")

    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    wire = json.loads(await asyncio.to_thread(Path(wire_file).read_text))
    assert isinstance(wire, dict)
    assert {"command_code", "device_code", "result", "finish_time", "data"} <= wire.keys()

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        "/api/v1/dev/opening-machine/wms/tasks",
        json={
            "task_id": "injected-result-order-interleaving",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    if wire["command_code"] == "__COMMAND_CODE__":
        wire["command_code"] = command[0]["command_code"]
    if wire["device_code"] == "__DEVICE_CODE__":
        wire["device_code"] = command[0]["device_code"]
    assert wire["command_code"] == command[0]["command_code"]
    assert wire["device_code"] == command[0]["device_code"]

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200, first.text
    expected_body = first.content

    for round_number in range(4):
        recovery_port = await restart_api()
        recovery_api = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{recovery_port}", trust_env=False
        )
        try:
            await until(
                lambda client=recovery_api: client.get("/health"),
                lambda result: result.status_code == 200,
            )
            if round_number % 2:
                responses = await asyncio.gather(
                    recovery_api.post("/api/v1/callback/result", json=wire),
                    recovery_api.post("/api/v1/callback/result", json=wire),
                )
            else:
                responses = await asyncio.gather(
                    recovery_api.post("/api/v1/callback/result", json=wire),
                    recovery_api.post("/api/v1/callback/result", json=wire),
                    recovery_api.post("/api/v1/callback/result", json=wire),
                )
            assert all(item.status_code == 200 for item in responses)
            assert all(item.content == expected_body for item in responses)
        finally:
            await recovery_api.aclose()

        await start_worker(f"worker-injected-order-{round_number}")
        await start_beat(f"beat-injected-order-{round_number}")

        async with factory() as session:
            from app.models import EcsCommand, EcsResultEvidence

            command_row = await session.get(EcsCommand, wire["command_code"])
            evidence = (
                await session.scalars(
                    select(EcsResultEvidence).where(
                        EcsResultEvidence.command_code == wire["command_code"]
                    )
                )
            ).all()
            assert len(evidence) == 1
            assert evidence[0].applied is True
            assert evidence[0].response_wire == expected_body
            assert command_row.applied_result_id == evidence[0].semantic_digest

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "injected-result-order-interleaving")
        )
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "injected-result-order-interleaving",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert task.state == "STARTED"
        assert task.pending is True
        assert len(actions) == 1


async def test_opening_injected_result_cross_process_recovery_keeps_receipt_projection_consistent(
    opening_stack,
):
    """Primary and peer API processes converge after repeated Result replay rounds."""
    wire_file = os.getenv("OPENING_ECS_RESULT_WIRE_FILE")
    if not wire_file:
        pytest.skip("set OPENING_ECS_RESULT_WIRE_FILE to an approved captured ECS Result wire")

    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    wire = json.loads(await asyncio.to_thread(Path(wire_file).read_text))
    assert isinstance(wire, dict)
    assert {"command_code", "device_code", "result", "finish_time", "data"} <= wire.keys()

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        "/api/v1/dev/opening-machine/wms/tasks",
        json={
            "task_id": "injected-result-cross-process",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    if wire["command_code"] == "__COMMAND_CODE__":
        wire["command_code"] = command[0]["command_code"]
    if wire["device_code"] == "__DEVICE_CODE__":
        wire["device_code"] = command[0]["device_code"]
    assert wire["command_code"] == command[0]["command_code"]
    assert wire["device_code"] == command[0]["device_code"]

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200, first.text
    expected_body = first.content

    for round_number in range(3):
        recovery_port = await restart_api()
        primary = httpx.AsyncClient(base_url=f"http://127.0.0.1:{recovery_port}", trust_env=False)
        peer_port = await restart_api(f"api-injected-peer-{round_number}")
        secondary = httpx.AsyncClient(base_url=f"http://127.0.0.1:{peer_port}", trust_env=False)
        try:
            await until(
                lambda client=primary: client.get("/health"),
                lambda result: result.status_code == 200,
            )
            await until(
                lambda client=secondary: client.get("/health"),
                lambda result: result.status_code == 200,
            )
            responses = await asyncio.gather(
                primary.post("/api/v1/callback/result", json=wire),
                secondary.post("/api/v1/callback/result", json=wire),
                secondary.post("/api/v1/callback/result", json=wire),
                primary.post("/api/v1/callback/result", json=wire),
            )
            assert all(item.status_code == 200 for item in responses)
            assert all(item.content == expected_body for item in responses)
        finally:
            await primary.aclose()
            await secondary.aclose()

        await start_worker(f"worker-injected-cross-process-{round_number}")
        await start_beat(f"beat-injected-cross-process-{round_number}")

        async with factory() as session:
            from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

            command_row = await session.get(EcsCommand, wire["command_code"])
            evidence = (
                await session.scalars(
                    select(EcsResultEvidence).where(
                        EcsResultEvidence.command_code == wire["command_code"]
                    )
                )
            ).all()
            assert len(evidence) == 1
            receipts = (
                await session.scalars(
                    select(CallbackReceipt).where(
                        CallbackReceipt.operation == "ecs.result",
                        CallbackReceipt.operation_id == evidence[0].semantic_digest,
                        CallbackReceipt.active.is_(True),
                    )
                )
            ).all()
            task = await session.scalar(
                select(OpeningTask).where(OpeningTask.task_id == "injected-result-cross-process")
            )
            assert len(receipts) == 1
            assert evidence[0].response_wire == expected_body
            assert receipts[0].reply_wire == expected_body
            assert evidence[0].applied is True
            assert command_row.applied_result_id == evidence[0].semantic_digest
            assert task.state == "STARTED"
            assert task.pending is True


async def test_opening_injected_result_survives_rapid_api_exits_with_scan_interleaving(
    opening_stack,
):
    """Rapid consecutive API exits do not split replay evidence or task projection."""
    wire_file = os.getenv("OPENING_ECS_RESULT_WIRE_FILE")
    if not wire_file:
        pytest.skip("set OPENING_ECS_RESULT_WIRE_FILE to an approved captured ECS Result wire")

    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    wire = json.loads(await asyncio.to_thread(Path(wire_file).read_text))
    assert isinstance(wire, dict)
    assert {"command_code", "device_code", "result", "finish_time", "data"} <= wire.keys()

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        "/api/v1/dev/opening-machine/wms/tasks",
        json={
            "task_id": "injected-result-rapid-api-exits",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    if wire["command_code"] == "__COMMAND_CODE__":
        wire["command_code"] = command[0]["command_code"]
    if wire["device_code"] == "__DEVICE_CODE__":
        wire["device_code"] = command[0]["device_code"]
    assert wire["command_code"] == command[0]["command_code"]
    assert wire["device_code"] == command[0]["device_code"]

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200, first.text
    expected_body = first.content

    await restart_api()
    second_recovery_port = await restart_api()
    second_recovery = httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{second_recovery_port}", trust_env=False
    )
    try:
        await until(
            lambda client=second_recovery: client.get("/health"),
            lambda result: result.status_code == 200,
        )
        responses = await asyncio.gather(
            second_recovery.post("/api/v1/callback/result", json=wire),
            second_recovery.post("/api/v1/callback/result", json=wire),
            second_recovery.post("/api/v1/callback/result", json=wire),
        )
        assert all(item.status_code == 200 for item in responses)
        assert all(item.content == expected_body for item in responses)
    finally:
        await second_recovery.aclose()

    await start_worker("worker-injected-rapid-api-1")
    await start_worker("worker-injected-rapid-api-2")
    await start_beat("beat-injected-rapid-api-1")
    await start_beat("beat-injected-rapid-api-2")

    async with factory() as session:
        from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

        command_row = await session.get(EcsCommand, wire["command_code"])
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(
                    EcsResultEvidence.command_code == wire["command_code"]
                )
            )
        ).all()
        assert len(evidence) == 1
        receipts = (
            await session.scalars(
                select(CallbackReceipt).where(
                    CallbackReceipt.operation == "ecs.result",
                    CallbackReceipt.operation_id == evidence[0].semantic_digest,
                    CallbackReceipt.active.is_(True),
                )
            )
        ).all()
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "injected-result-rapid-api-exits")
        )
        assert len(receipts) == 1
        assert evidence[0].applied is True
        assert evidence[0].response_wire == expected_body
        assert receipts[0].reply_wire == expected_body
        assert command_row.applied_result_id == evidence[0].semantic_digest
        assert task.state == "STARTED"
        assert task.pending is True


async def test_opening_commit_interruption_rolls_back_and_replay_converges(opening_stack, tmp_path):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "commit-interruption",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]

    async with factory.begin() as session:
        await session.execute(
            text(
                """
                CREATE OR REPLACE FUNCTION test_sleep_before_evidence_commit()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM pg_sleep(30);
                    RETURN NEW;
                END;
                $$
                """
            )
        )
        await session.execute(
            text(
                """
                CREATE CONSTRAINT TRIGGER test_evidence_commit_sleep
                AFTER INSERT ON ecs_result_evidence
                DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION test_sleep_before_evidence_commit()
                """
            )
        )

    callback = asyncio.create_task(
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        )
    )
    try:
        async with asyncio.timeout(15):
            while True:
                async with factory() as session:
                    blocked = await session.scalar(
                        text(
                            """
                            SELECT count(*)
                            FROM pg_stat_activity
                            WHERE query ILIKE '%test_sleep_before_evidence_commit%'
                               OR query ILIKE '%pg_sleep(30)%'
                            """
                        )
                    )
                if blocked:
                    break
                await asyncio.sleep(0.1)
    except TimeoutError:
        callback.cancel()
        await callback
        pytest.fail("callback did not reach the deferred commit trigger")

    await restart_api()
    try:
        response = await asyncio.wait_for(callback, 20)
    except httpx.HTTPError:
        response = None
    assert response is None or response.status_code in {503, 502}, (
        response.text if response is not None else None
    )

    from app.models import EcsCommand, EcsResultEvidence

    async with factory() as session:
        assert not await session.scalar(
            select(
                select(EcsResultEvidence)
                .where(EcsResultEvidence.command_code == command_code)
                .exists()
            )
        )
        command = await session.get(EcsCommand, command_code)
        assert command.applied_result_id is None

    async with factory.begin() as session:
        await session.execute(
            text("DROP TRIGGER test_evidence_commit_sleep ON ecs_result_evidence")
        )
        await session.execute(text("DROP FUNCTION test_sleep_before_evidence_commit()"))

    await start_worker("worker-after-commit-interruption")
    await start_beat("beat-after-commit-interruption")
    before = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before + 4)

    responses = await asyncio.gather(
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
    )
    assert sorted(response.status_code for response in responses) == [200, 200]

    async with factory() as session:
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        command = await session.get(EcsCommand, command_code)
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "commit-interruption",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(evidence) == 1
        assert evidence[0].applied is True
        assert command.applied_result_id == evidence[0].semantic_digest
        assert len(actions) == 1


async def test_opening_committed_result_survives_api_exit_before_ack(opening_stack, tmp_path):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"
    delay = tmp_path / "delay-result-response"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "committed-before-ack",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]

    from app.models import EcsCommand, EcsResultEvidence

    delay.touch()
    callback = asyncio.create_task(
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        )
    )
    try:
        async with asyncio.timeout(15):
            while True:
                async with factory() as session:
                    evidence = await session.scalar(
                        select(EcsResultEvidence).where(
                            EcsResultEvidence.command_code == command_code,
                            EcsResultEvidence.applied.is_(True),
                        )
                    )
                if evidence is not None:
                    break
                await asyncio.sleep(0.1)
    except TimeoutError:
        callback.cancel()
        await callback
        pytest.fail("Result was not committed before the API response window")

    await restart_api()
    try:
        await asyncio.wait_for(callback, 20)
    except httpx.HTTPError:
        pass
    finally:
        delay.unlink(missing_ok=True)

    await start_worker("worker-after-commit-before-ack")
    await start_beat("beat-after-commit-before-ack")
    before = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before + 4)

    responses = await asyncio.gather(
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
        peer.post(
            f"/mock/commands/{command_code}/result?replay=true",
            json={"result": "SUCCESS"},
        ),
    )
    assert sorted(response.status_code for response in responses) == [200, 200]

    async with factory() as session:
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        command = await session.get(EcsCommand, command_code)
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "committed-before-ack",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(evidence) == 1
        assert evidence[0].applied is True
        assert command.applied_result_id == evidence[0].semantic_digest
        assert len(actions) == 1


async def test_opening_lost_ack_replays_evidence_across_api_processes(opening_stack, tmp_path):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"
    delay = tmp_path / "delay-result-response"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "lost-ack-cross-process",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_000,
        "data": {},
    }

    from app.models import EcsCommand, EcsResultEvidence

    delay.touch()
    lost_ack = asyncio.create_task(api.post("/api/v1/callback/result", json=wire))
    try:
        async with asyncio.timeout(15):
            while True:
                async with factory() as session:
                    evidence = await session.scalar(
                        select(EcsResultEvidence).where(
                            EcsResultEvidence.command_code == command_code,
                            EcsResultEvidence.applied.is_(True),
                        )
                    )
                if evidence is not None:
                    break
                await asyncio.sleep(0.1)
    except TimeoutError:
        lost_ack.cancel()
        await lost_ack
        pytest.fail("the successful result commit was not observed")

    lost_ack.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lost_ack
    delay.unlink(missing_ok=True)

    second_port = await restart_api("api-cross-process")
    second_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{second_port}", trust_env=False)
    try:
        await until(lambda: second_api.get("/health"), lambda result: result.status_code == 200)
        responses = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await second_api.aclose()
    assert sorted(response.status_code for response in responses) == [200, 200]

    await start_worker("worker-after-lost-ack")
    await start_beat("beat-after-lost-ack")
    before = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before + 4)

    async with factory() as session:
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        command = await session.get(EcsCommand, command_code)
        assert len(evidence) == 1
        assert evidence[0].applied is True
        assert command.applied_result_id == evidence[0].semantic_digest


async def test_opening_evidence_replay_restores_task_projection_across_processes(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"
    delay = tmp_path / "delay-result-response"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "evidence-task-projection",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_001,
        "data": {},
    }

    from app.models import EcsCommand, EcsResultEvidence

    delay.touch()
    lost_ack = asyncio.create_task(api.post("/api/v1/callback/result", json=wire))
    try:
        async with asyncio.timeout(15):
            while True:
                async with factory() as session:
                    evidence = await session.scalar(
                        select(EcsResultEvidence).where(
                            EcsResultEvidence.command_code == command_code,
                            EcsResultEvidence.applied.is_(True),
                        )
                    )
                if evidence is not None:
                    break
                await asyncio.sleep(0.1)
    except TimeoutError:
        lost_ack.cancel()
        await lost_ack
        pytest.fail("the committed evidence was not visible")
    lost_ack.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lost_ack
    delay.unlink(missing_ok=True)

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "evidence-task-projection")
        )
        before = (task.state, task.pending, task.started_operation_id)
        assert before[0] == "STARTED"
        assert before[1] is True

    second_port = await restart_api("api-evidence-replay")
    second_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{second_port}", trust_env=False)
    try:
        await until(lambda: second_api.get("/health"), lambda result: result.status_code == 200)
        responses = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await second_api.aclose()
    assert sorted(response.status_code for response in responses) == [200, 200, 200]

    await start_worker("worker-evidence-projection")
    await start_beat("beat-evidence-projection")
    before_ticks = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before_ticks + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before_ticks + 5)

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "evidence-task-projection")
        )
        command = await session.get(EcsCommand, command_code)
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "evidence-task-projection",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        after = (task.state, task.pending, task.started_operation_id)
        assert after == before
        assert command.applied_result_id == evidence[0].semantic_digest
        assert len(evidence) == 1
        assert evidence[0].applied is True
        assert len(actions) == 1


async def test_opening_duplicate_result_order_and_projection_are_consistent(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "ordered-result-replay",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_002,
        "data": {},
    }

    from app.models import EcsCommand, EcsResultEvidence

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200
    expected_body = first.content

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "ordered-result-replay")
        )
        before = (task.state, task.pending, task.started_operation_id)
        assert before[0] == "STARTED"

    await restart_api()
    second_port = await restart_api("api-order-replay")
    second_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{second_port}", trust_env=False)
    try:
        await until(lambda: second_api.get("/health"), lambda result: result.status_code == 200)
        replay_responses = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
            api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await second_api.aclose()
    assert all(response.status_code == 200 for response in replay_responses)
    assert all(response.content == expected_body for response in replay_responses)

    await start_worker("worker-order-replay")
    await start_worker("worker-order-replay-2")
    await start_beat("beat-order-replay")
    await start_beat("beat-order-replay-2")
    before_ticks = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before_ticks + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before_ticks + 6)

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "ordered-result-replay")
        )
        command = await session.get(EcsCommand, command_code)
        evidence = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "ordered-result-replay",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert (task.state, task.pending, task.started_operation_id) == before
        assert command.applied_result_id == evidence[0].semantic_digest
        assert len(evidence) == 1
        assert evidence[0].applied is True
        assert evidence[0].response_wire == expected_body
        assert len(actions) == 1


async def test_opening_replay_fault_recovery_keeps_projection_eventual_consistency(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"
    delay = tmp_path / "delay-result-response"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "replay-fault-recovery",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_003,
        "data": {},
    }

    from app.models import EcsCommand, EcsResultEvidence

    delay.touch()
    interrupted = asyncio.create_task(api.post("/api/v1/callback/result", json=wire))
    try:
        async with asyncio.timeout(15):
            while True:
                async with factory() as session:
                    evidence = await session.scalar(
                        select(EcsResultEvidence).where(
                            EcsResultEvidence.command_code == command_code,
                            EcsResultEvidence.applied.is_(True),
                        )
                    )
                if evidence is not None:
                    break
                await asyncio.sleep(0.1)
    except TimeoutError:
        interrupted.cancel()
        await interrupted
        pytest.fail("evidence commit was not observed before API recovery")

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "replay-fault-recovery")
        )
        before = (task.state, task.pending, task.started_operation_id)
        assert before[0] == "STARTED"
        expected_wire = evidence.response_wire

    await restart_api()
    try:
        await asyncio.wait_for(interrupted, 10)
    except (asyncio.CancelledError, httpx.HTTPError, TimeoutError):
        pass
    delay.unlink(missing_ok=True)

    recovery_port = await restart_api("api-replay-recovery")
    recovery_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{recovery_port}", trust_env=False)
    try:
        await until(lambda: recovery_api.get("/health"), lambda result: result.status_code == 200)
        responses = await asyncio.gather(
            recovery_api.post("/api/v1/callback/result", json=wire),
            api.post("/api/v1/callback/result", json=wire),
            recovery_api.post("/api/v1/callback/result", json=wire),
            api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await recovery_api.aclose()
    assert all(response.status_code == 200 for response in responses)
    assert all(response.content == expected_wire for response in responses)

    await start_worker("worker-replay-fault")
    await start_worker("worker-replay-fault-2")
    await start_beat("beat-replay-fault")
    await start_beat("beat-replay-fault-2")
    before_ticks = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before_ticks + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before_ticks + 6)

    async with factory() as session:
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "replay-fault-recovery")
        )
        command = await session.get(EcsCommand, command_code)
        evidence_rows = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "replay-fault-recovery",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert (task.state, task.pending, task.started_operation_id) == before
        assert command.applied_result_id == evidence_rows[0].semantic_digest
        assert len(evidence_rows) == 1
        assert evidence_rows[0].applied is True
        assert evidence_rows[0].response_wire == expected_wire
        assert len(actions) == 1


async def test_opening_replay_restart_persists_receipt_and_evidence_under_competition(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "receipt-evidence-competition",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_004,
        "data": {},
    }

    from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200
    expected_wire = first.content

    await restart_api()
    second_port = await restart_api("api-receipt-replay")
    second_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{second_port}", trust_env=False)
    try:
        await until(lambda: second_api.get("/health"), lambda result: result.status_code == 200)
        responses = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await second_api.aclose()
    assert all(response.status_code == 200 for response in responses)
    assert all(response.content == expected_wire for response in responses)

    await start_worker("worker-receipt-evidence")
    await start_worker("worker-receipt-evidence-2")
    await start_beat("beat-receipt-evidence")
    await start_beat("beat-receipt-evidence-2")
    before_ticks = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before_ticks + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before_ticks + 6)

    async with factory() as session:
        evidence_rows = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        assert len(evidence_rows) == 1
        evidence = evidence_rows[0]
        receipts = (
            await session.scalars(
                select(CallbackReceipt).where(
                    CallbackReceipt.operation == "ecs.result",
                    CallbackReceipt.operation_id == evidence.semantic_digest,
                    CallbackReceipt.active.is_(True),
                )
            )
        ).all()
        command = await session.get(EcsCommand, command_code)
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "receipt-evidence-competition")
        )
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "receipt-evidence-competition",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(receipts) == 1
        assert receipts[0].status_code == 200
        assert receipts[0].reply_wire == expected_wire
        assert evidence.applied is True
        assert evidence.response_wire == expected_wire
        assert command.applied_result_id == evidence.semantic_digest
        assert task.state == "STARTED"
        assert task.pending is True
        assert len(actions) == 1


async def test_opening_multiple_api_recovery_rounds_preserve_evidence_projection(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "multiple-api-recovery-rounds",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_005,
        "data": {},
    }

    from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200
    expected_wire = first.content
    await restart_api()

    second_port = await restart_api("api-recovery-round-1")
    second_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{second_port}", trust_env=False)
    try:
        await until(lambda: second_api.get("/health"), lambda result: result.status_code == 200)
        round_one = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            second_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await second_api.aclose()
    assert all(response.status_code == 200 for response in round_one)
    assert all(response.content == expected_wire for response in round_one)

    third_port = await restart_api("api-recovery-round-2")
    third_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{third_port}", trust_env=False)
    try:
        await until(lambda: third_api.get("/health"), lambda result: result.status_code == 200)
        round_two = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            third_api.post("/api/v1/callback/result", json=wire),
            third_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await third_api.aclose()
    assert all(response.status_code == 200 for response in round_two)
    assert all(response.content == expected_wire for response in round_two)

    await start_worker("worker-multiple-api-recovery")
    await start_worker("worker-multiple-api-recovery-2")
    await start_beat("beat-multiple-api-recovery")
    await start_beat("beat-multiple-api-recovery-2")
    before_ticks = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before_ticks + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before_ticks + 6)

    async with factory() as session:
        evidence_rows = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        assert len(evidence_rows) == 1
        evidence = evidence_rows[0]
        receipts = (
            await session.scalars(
                select(CallbackReceipt).where(
                    CallbackReceipt.operation == "ecs.result",
                    CallbackReceipt.operation_id == evidence.semantic_digest,
                    CallbackReceipt.active.is_(True),
                )
            )
        ).all()
        command = await session.get(EcsCommand, command_code)
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "multiple-api-recovery-rounds")
        )
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "multiple-api-recovery-rounds",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(receipts) == 1
        assert receipts[0].status_code == 200
        assert receipts[0].reply_wire == expected_wire
        assert evidence.applied is True
        assert evidence.response_wire == expected_wire
        assert command.applied_result_id == evidence.semantic_digest
        assert task.state == "STARTED"
        assert task.pending is True
        assert len(actions) == 1


async def test_opening_continuous_api_exits_recover_evidence_and_projection(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"
    delay = tmp_path / "delay-result-response"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "continuous-api-exits",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_006,
        "data": {},
    }

    from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

    delay.touch()
    first_exit = asyncio.create_task(api.post("/api/v1/callback/result", json=wire))
    try:
        async with asyncio.timeout(15):
            while True:
                async with factory() as session:
                    evidence = await session.scalar(
                        select(EcsResultEvidence).where(
                            EcsResultEvidence.command_code == command_code,
                            EcsResultEvidence.applied.is_(True),
                        )
                    )
                if evidence is not None:
                    break
                await asyncio.sleep(0.1)
    except TimeoutError:
        first_exit.cancel()
        await first_exit
        pytest.fail("first evidence commit was not observed")
    await restart_api()
    try:
        await asyncio.wait_for(first_exit, 10)
    except (asyncio.CancelledError, httpx.HTTPError, TimeoutError):
        pass
    delay.unlink(missing_ok=True)

    recovery_port = await restart_api("api-continuous-recovery")
    recovery_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{recovery_port}", trust_env=False)
    try:
        await until(lambda: recovery_api.get("/health"), lambda result: result.status_code == 200)
        round_one = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            recovery_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await recovery_api.aclose()
    assert all(response.status_code == 200 for response in round_one)

    delay.touch()
    second_exit = asyncio.create_task(api.post("/api/v1/callback/result", json=wire))
    await asyncio.sleep(1)
    await restart_api()
    try:
        await asyncio.wait_for(second_exit, 10)
    except (asyncio.CancelledError, httpx.HTTPError, TimeoutError):
        pass
    delay.unlink(missing_ok=True)

    final_port = await restart_api("api-continuous-final")
    final_api = httpx.AsyncClient(base_url=f"http://127.0.0.1:{final_port}", trust_env=False)
    try:
        await until(lambda: final_api.get("/health"), lambda result: result.status_code == 200)
        round_two = await asyncio.gather(
            api.post("/api/v1/callback/result", json=wire),
            final_api.post("/api/v1/callback/result", json=wire),
            final_api.post("/api/v1/callback/result", json=wire),
        )
    finally:
        await final_api.aclose()
    assert all(response.status_code == 200 for response in round_two)

    await start_worker("worker-continuous-api-exits")
    await start_worker("worker-continuous-api-exits-2")
    await start_beat("beat-continuous-api-exits")
    await start_beat("beat-continuous-api-exits-2")
    before_ticks = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before_ticks + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before_ticks + 6)

    async with factory() as session:
        evidence_rows = (
            await session.scalars(
                select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
            )
        ).all()
        assert len(evidence_rows) == 1
        evidence = evidence_rows[0]
        receipts = (
            await session.scalars(
                select(CallbackReceipt).where(
                    CallbackReceipt.operation == "ecs.result",
                    CallbackReceipt.operation_id == evidence.semantic_digest,
                    CallbackReceipt.active.is_(True),
                )
            )
        ).all()
        command = await session.get(EcsCommand, command_code)
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == "continuous-api-exits")
        )
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "continuous-api-exits",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(receipts) == 1
        assert receipts[0].status_code == 200
        assert receipts[0].reply_wire == evidence.response_wire
        assert evidence.applied is True
        assert command.applied_result_id == evidence.semantic_digest
        assert task.state == "STARTED"
        assert task.pending is True
        assert len(actions) == 1


async def test_opening_recovery_rounds_keep_intermediate_postgres_invariants(
    opening_stack, tmp_path
):
    api, peer, factory, until, _, start_worker, start_beat, restart_api = opening_stack
    tasks = "/api/v1/dev/opening-machine/wms/tasks"
    marker = tmp_path / "completed-ticks"
    delay = tmp_path / "delay-result-response"

    async def commands():
        return (await peer.get("/mock/commands")).raise_for_status().json()

    async def ticks():
        return marker.stat().st_size if marker.exists() else 0

    await peer.put("/mock/status?status=IDLE")
    response = await api.post(
        tasks,
        json={
            "task_id": "recovery-round-invariants",
            "dispatch_sequence": 1,
            "upper_qty": 1,
            "lower_qty": 1,
        },
    )
    assert response.status_code == 202, response.text
    command = await until(commands, lambda items: len(items) == 1)
    command_code = command[0]["command_code"]
    wire = {
        "command_code": command_code,
        "device_code": command[0]["device_code"],
        "result": "SUCCESS",
        "finish_time": 1_800_000_000_007,
        "data": {},
    }

    from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence

    async def invariants(expected_wire):
        async with factory() as session:
            evidence_rows = (
                await session.scalars(
                    select(EcsResultEvidence).where(EcsResultEvidence.command_code == command_code)
                )
            ).all()
            receipts = (
                await session.scalars(
                    select(CallbackReceipt).where(
                        CallbackReceipt.operation == "ecs.result",
                        CallbackReceipt.operation_id == evidence_rows[0].semantic_digest,
                        CallbackReceipt.active.is_(True),
                    )
                )
            ).all()
            command_row = await session.get(EcsCommand, command_code)
            task = await session.scalar(
                select(OpeningTask).where(OpeningTask.task_id == "recovery-round-invariants")
            )
            assert len(evidence_rows) == 1
            assert len(receipts) == 1
            assert evidence_rows[0].applied is True
            assert evidence_rows[0].response_wire == expected_wire
            assert receipts[0].reply_wire == expected_wire
            assert command_row.applied_result_id == evidence_rows[0].semantic_digest
            assert (task.state, task.pending) == ("STARTED", True)

    first = await api.post("/api/v1/callback/result", json=wire)
    assert first.status_code == 200
    expected_wire = first.content
    await invariants(expected_wire)

    for round_no in (1, 2):
        delay.touch()
        interrupted = asyncio.create_task(api.post("/api/v1/callback/result", json=wire))
        await asyncio.sleep(0.8)
        await restart_api()
        try:
            await asyncio.wait_for(interrupted, 10)
        except (asyncio.CancelledError, httpx.HTTPError, TimeoutError):
            pass
        delay.unlink(missing_ok=True)

        recovery_port = await restart_api(f"api-invariant-recovery-{round_no}")
        recovery_api = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{recovery_port}", trust_env=False
        )
        try:
            await until(
                lambda recovery_api=recovery_api: recovery_api.get("/health"),
                lambda result: result.status_code == 200,
            )
            responses = await asyncio.gather(
                api.post("/api/v1/callback/result", json=wire),
                recovery_api.post("/api/v1/callback/result", json=wire),
            )
        finally:
            await recovery_api.aclose()
        assert all(response.status_code == 200 for response in responses)
        assert all(response.content == expected_wire for response in responses)
        await invariants(expected_wire)

    await start_worker("worker-recovery-round-invariants")
    await start_worker("worker-recovery-round-invariants-2")
    await start_beat("beat-recovery-round-invariants")
    await start_beat("beat-recovery-round-invariants-2")
    before_ticks = await ticks()
    await peer.put("/mock/status?status=ERROR")
    await until(ticks, lambda count: count >= before_ticks + 2)
    await peer.put("/mock/status?status=IDLE")
    await until(ticks, lambda count: count >= before_ticks + 6)
    await invariants(expected_wire)

    async with factory() as session:
        actions = (
            await session.scalars(
                select(OpeningAction).where(
                    OpeningAction.task_id == "recovery-round-invariants",
                    OpeningAction.kind == "PICK_AND_PUT",
                )
            )
        ).all()
        assert len(actions) == 1
