import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.businesses.opening_machine.ecs_event.carton_arrived import (
    CartonArrivedData,
    carton_arrived,
)
from app.businesses.opening_machine.models import OpeningAction, OpeningCarton, OpeningTask
from app.models import WorkLine
from tests.migration_helpers import isolated_schema_database


class _Session:
    def __init__(self, *values):
        self.values = list(values)

    async def scalar(self, query):
        return self.values.pop(0)


def _line():
    return WorkLine(
        id=101, line_code="OPEN-LINE-01", line_name="Opening", business_code="opening_machine"
    )


def _applied(task_id, carton_id, kind, code):
    return OpeningAction(
        id=code,
        task_id=task_id,
        carton_id=carton_id,
        kind=kind,
        sequence_no=1,
        state="APPLIED",
        action_ref=code,
        command_code=code,
        device_code="TEST",
        request_data={},
        pending=kind == "MOVE_BACKWARD",
    )


def _context(session, notes, role="WORK"):
    return SimpleNamespace(
        session=session,
        work_line_id=101,
        device_role=role,
        note=lambda reason_code, **detail: notes.append((reason_code, detail)),
    )


@pytest.mark.asyncio
async def test_carton_arrived_at_work_updates_location_and_task_binding():
    carton = SimpleNamespace(
        carton_id="C-001",
        barcode="BC-001",
        cover_type="UPPER",
        location="OP-BUFFER01",
        state="CACHED",
        task_id="OLD-TASK",
    )
    task = SimpleNamespace(upper_carton_id=None, lower_carton_id=None, pending=False)
    notes = []

    await carton_arrived(
        _context(
            _Session(carton, _applied("NEW-TASK", "C-001", "MOVE_BACKWARD", "move-1"), task), notes
        ),
        CartonArrivedData(
            location="OP-WORK01",
            carton_id="C-001",
            cover_type="UPPER",
            barcode="BC-001",
            source_command_code="move-1",
        ),
    )

    assert carton.location == "OP-WORK01"
    assert carton.state == "AT_WORK"
    assert task.upper_carton_id == "C-001"
    assert task.pending is True
    assert notes == []


@pytest.mark.asyncio
async def test_carton_arrived_at_buffer_requires_buffer_number():
    carton = SimpleNamespace(
        carton_id="C-002",
        barcode="BC-002",
        cover_type="LOWER",
        location="OP-WORK01",
        state="AT_WORK",
        task_id="TASK-2",
    )
    notes = []

    await carton_arrived(
        _context(_Session(carton), notes),
        CartonArrivedData(
            location="OP-BUFFER01",
            carton_id="C-002",
            cover_type="LOWER",
            barcode="BC-002",
            source_command_code="cache-1",
        ),
    )

    assert carton.location == "OP-WORK01"
    assert carton.state == "AT_WORK"
    assert notes == [("OPENING_CARTON_BUFFER_NUMBER_MISSING", {"carton_id": "C-002"})]


@pytest.mark.asyncio
async def test_carton_arrived_identity_conflict_is_acknowledged_without_mutation():
    carton = SimpleNamespace(
        carton_id="C-003",
        barcode="BC-003",
        cover_type="UPPER",
        location="OP-WORK01",
        state="AT_WORK",
        task_id="TASK-3",
    )
    notes = []

    await carton_arrived(
        _context(_Session(carton), notes),
        CartonArrivedData(
            location="OP-BUFFER01",
            carton_id="C-003",
            cover_type="LOWER",
            barcode="BC-003",
            source_command_code="cache-2",
            buffer_no=1,
        ),
    )

    assert carton.location == "OP-WORK01"
    assert carton.state == "AT_WORK"
    assert notes == [("OPENING_CARTON_COVER_CONFLICT", {"carton_id": "C-003"})]


@pytest.mark.asyncio
async def test_carton_arrived_unknown_carton_is_acknowledged():
    notes = []
    await carton_arrived(
        _context(_Session(None), notes),
        CartonArrivedData(
            location="OP-WORK01",
            carton_id="C-404",
            cover_type="UPPER",
            barcode="BC-404",
            source_command_code="open-404",
        ),
    )
    assert notes == [("OPENING_CARTON_NOT_FOUND", {"carton_id": "C-404"})]


@pytest.mark.asyncio
async def test_carton_arrived_persists_cache_state_in_database(tmp_path, sqlite_tables):
    async with AsyncExitStack() as stack:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'carton-arrived.db'}")
        stack.push_async_callback(engine.dispose)
        await sqlite_tables(engine)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

        async with session_factory.begin() as session:
            session.add(_line())
            session.add(_applied("TASK-CACHE", "C-CACHE", "CARTON_LOAD_REQUEST", "pick-cache"))
            session.add(
                OpeningTask(
                    id="task-row-cache",
                    state="STARTED",
                    upper_processed_qty=5,
                    task_id="TASK-CACHE",
                    workline_code="OPEN-LINE-01",
                    product_code="548",
                    task_version=1,
                    requested_sets=5,
                    dispatch_sequence=1,
                    pending=False,
                )
            )
            session.add(
                OpeningCarton(
                    id="carton-row-cache",
                    source_command_code="pick-cache",
                    carton_id="C-CACHE",
                    task_id="TASK-CACHE",
                    product_code="548",
                    cover_type="UPPER",
                    barcode="BC-CACHE",
                    available_pcs=12,
                    location="OP-WORK01",
                    state="AT_WORK",
                )
            )

        notes = []
        async with session_factory.begin() as session:
            await carton_arrived(
                _context(session, notes, "REMAINING_BUFFER"),
                CartonArrivedData(
                    location="OP-BUFFER01",
                    carton_id="C-CACHE",
                    cover_type="UPPER",
                    barcode="BC-CACHE",
                    source_command_code="pick-cache",
                    buffer_no=1,
                ),
            )

        async with session_factory() as session:
            carton = await session.scalar(
                select(OpeningCarton).where(OpeningCarton.carton_id == "C-CACHE")
            )
            task = await session.scalar(
                select(OpeningTask).where(OpeningTask.task_id == "TASK-CACHE")
            )

        assert carton.location == "OP-BUFFER01"
        assert carton.state == "CACHED"
        assert carton.source_command_code == "pick-cache"
        assert task.pending is True
        assert task.upper_carton_id == "C-CACHE"
        assert notes == []


@pytest.mark.asyncio
async def test_carton_arrived_rejects_second_carton_in_same_business_location(
    tmp_path, sqlite_tables
):
    async with AsyncExitStack() as stack:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'carton-location.db'}")
        stack.push_async_callback(engine.dispose)
        await sqlite_tables(engine)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

        async with session_factory.begin() as session:
            session.add_all(
                [
                    _line(),
                    OpeningTask(
                        id="task-occupied",
                        task_id="TASK-OCCUPIED",
                        workline_code="OPEN-LINE-01",
                        product_code="548",
                        task_version=1,
                        requested_sets=4,
                        dispatch_sequence=1,
                    ),
                    OpeningCarton(
                        id="carton-row-occupied",
                        carton_id="C-OCCUPIED",
                        task_id="TASK-OCCUPIED",
                        product_code="548",
                        cover_type="UPPER",
                        barcode="BC-OCCUPIED",
                        available_pcs=4,
                        location="OP-BUFFER01",
                        state="CACHED",
                    ),
                    OpeningCarton(
                        id="carton-row-second",
                        carton_id="C-SECOND",
                        task_id="TASK-SECOND",
                        product_code="548",
                        cover_type="LOWER",
                        barcode="BC-SECOND",
                        available_pcs=4,
                        location="OP-WORK01",
                        state="AT_WORK",
                    ),
                ]
            )

        notes = []
        async with session_factory.begin() as session:
            await carton_arrived(
                _context(session, notes, "REMAINING_BUFFER"),
                CartonArrivedData(
                    location="OP-BUFFER01",
                    carton_id="C-SECOND",
                    cover_type="LOWER",
                    barcode="BC-SECOND",
                    source_command_code="move-second",
                    buffer_no=1,
                ),
            )

        async with session_factory() as session:
            second = await session.scalar(
                select(OpeningCarton).where(OpeningCarton.carton_id == "C-SECOND")
            )
        assert second.location == "OP-WORK01"
        assert second.state == "AT_WORK"
        assert notes == [
            (
                "OPENING_CARTON_LOCATION_OCCUPIED",
                {"location": "OP-BUFFER01", "carton_id": "C-OCCUPIED"},
            )
        ]


@pytest.mark.asyncio
async def test_postgres_carton_arrived_serializes_same_location_callbacks(pg_url):
    async with isolated_schema_database(pg_url) as (_, engine):
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory.begin() as session:
            session.add_all(
                [
                    _line(),
                    _applied(
                        "TASK-CONCURRENT-1",
                        "C-CONCURRENT-1",
                        "MOVE_BACKWARD",
                        "move-TASK-CONCURRENT-1",
                    ),
                    _applied(
                        "TASK-CONCURRENT-2",
                        "C-CONCURRENT-2",
                        "MOVE_BACKWARD",
                        "move-TASK-CONCURRENT-2",
                    ),
                    OpeningTask(
                        id="task-concurrent-1",
                        state="STARTED",
                        task_id="TASK-CONCURRENT-1",
                        workline_code="OPEN-LINE-01",
                        product_code="548",
                        task_version=1,
                        requested_sets=5,
                        dispatch_sequence=1,
                        pending=False,
                    ),
                    OpeningTask(
                        id="task-concurrent-2",
                        state="STARTED",
                        task_id="TASK-CONCURRENT-2",
                        workline_code="OPEN-LINE-01",
                        product_code="548",
                        task_version=1,
                        requested_sets=5,
                        dispatch_sequence=2,
                        pending=False,
                    ),
                    OpeningCarton(
                        id="carton-concurrent-1",
                        carton_id="C-CONCURRENT-1",
                        task_id="TASK-CONCURRENT-1",
                        product_code="548",
                        cover_type="UPPER",
                        barcode="BC-CONCURRENT-1",
                        available_pcs=5,
                        location="OP-BUFFER01",
                        state="CACHED",
                    ),
                    OpeningCarton(
                        id="carton-concurrent-2",
                        carton_id="C-CONCURRENT-2",
                        task_id="TASK-CONCURRENT-2",
                        product_code="548",
                        cover_type="LOWER",
                        barcode="BC-CONCURRENT-2",
                        available_pcs=5,
                        location="OP-BUFFER01",
                        state="CACHED",
                    ),
                ]
            )

        async def deliver(carton_id, barcode, task_id):
            notes = []
            async with session_factory.begin() as session:
                await carton_arrived(
                    _context(session, notes),
                    CartonArrivedData(
                        location="OP-WORK01",
                        carton_id=carton_id,
                        cover_type="UPPER" if carton_id.endswith("1") else "LOWER",
                        barcode=barcode,
                        source_command_code=f"move-{task_id}",
                    ),
                )
            return notes

        results = await asyncio.gather(
            deliver("C-CONCURRENT-1", "BC-CONCURRENT-1", "TASK-CONCURRENT-1"),
            deliver("C-CONCURRENT-2", "BC-CONCURRENT-2", "TASK-CONCURRENT-2"),
        )

        async with session_factory() as session:
            cartons = (
                await session.scalars(
                    select(OpeningCarton)
                    .where(OpeningCarton.carton_id.in_(("C-CONCURRENT-1", "C-CONCURRENT-2")))
                    .order_by(OpeningCarton.carton_id)
                )
            ).all()
        assert sum(carton.location == "OP-WORK01" for carton in cartons) == 1
        assert sum(bool(notes) for notes in results) == 1
        assert any(notes[0][0] == "OPENING_CARTON_LOCATION_OCCUPIED" for notes in results if notes)
