"""Migration contract on disposable databases, including the cutover guard."""

from uuid import uuid4

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.businesses.smt_auto.models import TABLES
from app.database import SCHEMA, create_database_engine
from tests.helpers import run_alembic
from tests.migration_helpers import migration_database_ddl


async def insert_task(connection, task_id, line):
    await connection.execute(
        text("""
        INSERT INTO sorting_task(task_id,task_type,business_type,work_line_id,
            workline_code,issued_operation_id,issued_timestamp,issued_data,status,
            queue_revision,dispatch_sequence,plan_revision,details_cleaned,pending,
            prepare_accepted,received_work)
        VALUES (:task_id,'AUTO','outbound',:line,:code,:operation,1,'{}','EXECUTING',
            1,1,1,false,true,true,'[]')
    """),
        dict(task_id=task_id, line=line, code=f"LINE{line}", operation=f"issue{line}"),
    )


async def check_material_integrity(connection):
    await insert_task(connection, "active", 1)
    await insert_task(connection, "other", 2)
    await connection.execute(
        TABLES["bin_work"].insert(),
        dict(
            sorting_bin_id=1,
            task_id="active",
            work_line_id=1,
            association="TASK",
            plan_revision=1,
            bin_code="B",
        ),
    )
    await connection.execute(
        TABLES["decision_round"].insert(),
        dict(
            decision_round_id=1,
            task_id="active",
            sorting_bin_id=1,
            business_type="outbound",
            purpose="WORK_PLAN",
            stage_key="bin:1:first",
            round_no=1,
            operation_id="plan1",
            message_id=1,
            operation="outbound.bin.work_plan@v1",
            request_snapshot={},
        ),
    )
    material = TABLES["material"]
    values = dict(
        task_id="active",
        work_line_id=1,
        workline_code="LINE1",
        task_type="AUTO",
        plan_revision=1,
        business_type="outbound",
        flow_kind="OUTBOUND_BIN",
        grant_kind="WORK_PLAN",
        grant_round_id=1,
        grant_operation_id="plan1",
        grant_snapshot={},
        source_kind="BIN_CELL",
        sorting_bin_id=1,
        source_bin_code="B",
        source_cell_id="C",
        source_locator_snapshot={},
        source_params={},
    )
    with pytest.raises(IntegrityError) as cross_task:
        async with connection.begin_nested():
            await connection.execute(material.insert(), {**values, "task_id": "other"})
    assert cross_task.value.orig.sqlstate == "23503"
    await connection.execute(material.insert(), values)
    with pytest.raises(IntegrityError) as duplicate:
        async with connection.begin_nested():
            await connection.execute(material.insert(), values)
    assert duplicate.value.orig.sqlstate == "23505"
    with pytest.raises(IntegrityError) as unproven:
        async with connection.begin_nested():
            await connection.execute(material.update().values(business_status="COMPLETED"))
    assert unproven.value.orig.sqlstate == "23514"


def check_schema(connection):
    inspector = inspect(connection)
    schema = SCHEMA if connection.dialect.name == "postgresql" else None
    tables = set(inspector.get_table_names(schema=schema))
    assert not any(name.startswith("smt_auto_") for name in tables)
    for table in TABLES.values():
        if table.name == "sorting_task":
            continue
        assert table.name in tables
        columns = inspector.get_columns(table.name, schema=schema)
        assert {c["name"]: c["nullable"] for c in columns} == {
            c.name: c.nullable for c in table.columns
        }
        indexes = inspector.get_indexes(table.name, schema=schema)
        assert {i.name for i in table.indexes} <= {i["name"] for i in indexes}
        foreign = inspector.get_foreign_keys(table.name, schema=schema)
        assert {tuple(fk.column_keys) for fk in table.foreign_key_constraints} == {
            tuple(fk["constrained_columns"]) for fk in foreign
        }


async def test_sorting_material_schema_on_empty_sqlite(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'sorting.sqlite'}"
    result = await run_alembic(url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    engine = create_database_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(check_schema)
    finally:
        await engine.dispose()


async def test_postgres_requires_empty_cutover_and_builds_owner_constraints(pg_url):
    database = f"sorting_migration_{uuid4().hex}"
    url = make_url(pg_url).set(database=database).render_as_string(hide_password=False)
    await migration_database_ddl(pg_url, database, create=True)
    engine = create_database_engine(url)
    try:
        result = await run_alembic(url, "upgrade", "om_wait_reason_20261227")
        assert result.returncode == 0, result.stderr
        async with engine.begin() as connection:
            await insert_task(connection, "active", 1)
        result = await run_alembic(url, "upgrade", "head")
        assert result.returncode != 0 and "requires an empty database" in result.stderr
        async with engine.begin() as connection:
            assert (
                await connection.exec_driver_sql("SELECT task_id FROM sorting_task")
            ).scalar_one() == "active"
            await connection.exec_driver_sql("DELETE FROM sorting_task WHERE task_id='active'")
        result = await run_alembic(url, "upgrade", "head")
        assert result.returncode == 0, result.stderr
        async with engine.connect() as connection:
            await connection.run_sync(check_schema)
            await check_material_integrity(connection)
    finally:
        await engine.dispose()
        await migration_database_ddl(pg_url, database, create=False)
