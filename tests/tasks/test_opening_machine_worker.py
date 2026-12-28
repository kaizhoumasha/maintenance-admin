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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.businesses.opening_machine.models import OpeningCarton, OpeningTask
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
    (tmp_path / "opening_api.py").write_text("import opening_runtime\nfrom app.main import app\n")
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
                        load_contract="OPEN_ONLY_THEN_LOAD_RESULT_AFTER_TRANSFER",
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
                async with asyncio.timeout(60):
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
        await launch("api", "uvicorn", "opening_api:app", "--port", str(api_port))
        await until(lambda: api.get("/health"), lambda r: r.status_code == 200)
        celery = ("celery", "-A", "opening_runtime:celery_app")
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
        yield api, peer, factory, until
        assert all(child.returncode is None for child in children.values())


async def test_opening_worker_recovers_deliveries_and_consumes_two_orders(opening_stack, tmp_path):
    api, peer, factory, until = opening_stack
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
        assert params["carton_id"] == cover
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
        load, params = await next_command("CARTON_LOAD_REQUEST")
        assert params["planned_qty"] == qty
        await success(load)
        await success(load)
        if cover == "UPPER":
            await event(
                load,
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
    work, params = await next_command("CARTON_LOAD_REQUEST")
    assert (params["carton_id"], params["planned_qty"]) == ("LOWER", 13)
    await success(work)
    move, params = await next_command("MOVE_BACKWARD")
    assert params == {"source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"}}
    await success(move)
    await waiting_for_event()
    await event(move, "MOCK-WORK", "OP-WORK01", "UPPER", carton_id="UPPER", cover_type="UPPER")
    load, params = await next_command("CARTON_LOAD_REQUEST")
    assert (params["carton_id"], params["planned_qty"]) == ("UPPER", 17)
    await success(load)
    await complete("second", 17, 13)
    assert not (await second_status())["outbound_cartons"]
    assert len(await commands()) == index
    async with factory() as session:
        boxes = (await session.scalars(select(OpeningCarton))).all()
        assert len(boxes) == 2 and all(
            box.available_pcs == 0 and box.state == "CONSUMED" for box in boxes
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
