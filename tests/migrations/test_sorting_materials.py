"""Migration contract on disposable databases, including the cutover guard."""

from uuid import uuid4

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.businesses.smt_auto.models import TABLES
from app.database import SCHEMA, create_database_engine
from app.models import WorkLine
from scripts.clear_workline_execution_history import clear
from tests.helpers import run_alembic
from tests.migration_helpers import isolated_schema_database, migration_database_ddl

LEGACY_TABLES = {
    "smt_auto_inbound_plate",
    "smt_auto_outbound_plate",
    "smt_auto_inbound_decision_round",
    "smt_auto_outbound_decision_round",
    "smt_auto_bin_work",
    "smt_auto_inbound_source_member",
    "smt_auto_outbound_source_member",
    "smt_auto_supply_member",
    "smt_auto_task_request",
    "smt_auto_task_input",
}

# sorting_task is shared by SMT-AUTO and SMT-MANUAL.  The cutover retires the
# former private detail ledgers for both owners in favor of shared sorting_*.
SORTING_TASK_LEGACY_TABLES = {
    "smt_manual_input",
    "smt_manual_request",
    "smt_manual_task_member",
    "smt_manual_bin",
}
LEGACY_TABLES |= SORTING_TASK_LEGACY_TABLES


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
    racks = TABLES["rack"]
    assert "id" not in racks.c
    await connection.execute(
        racks.insert(),
        dict(
            task_id="active",
            plan_revision=1,
            assignment_kind="OUTBOUND_RETURN_FACE",
            rack_id="RACK-1",
            rack_face="A",
        ),
    )
    with pytest.raises(IntegrityError) as duplicate_identity:
        async with connection.begin_nested():
            await connection.execute(
                racks.insert(),
                dict(
                    task_id="active",
                    plan_revision=1,
                    assignment_kind="OUTBOUND_RETURN_FACE",
                    rack_id="RACK-1",
                    rack_face="A",
                ),
            )
    assert duplicate_identity.value.orig.sqlstate == "23505"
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
    assert not LEGACY_TABLES & tables
    assert {"sorting_racks", "sorting_bins", "sorting_materials"} <= tables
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
        result = await run_alembic(url, "downgrade", "om_wait_reason_20261227")
        assert result.returncode != 0 and "restore the previous database" in result.stderr
        async with engine.connect() as connection:
            await connection.run_sync(check_schema)
    finally:
        await engine.dispose()
        await migration_database_ddl(pg_url, database, create=False)


async def test_workline_inspection_preserves_pending_and_unowned_history(pg_url):
    async with isolated_schema_database(pg_url) as (url, engine):
        async with engine.begin() as connection:
            await connection.execute(
                WorkLine.__table__.insert(), dict(id=1, line_code="LINE1", line_name="line")
            )
            await insert_task(connection, "pending", 1)
            await insert_task(connection, "old-line", 2)
            await insert_task(connection, "unrelated", 10)
            await connection.exec_driver_sql(
                "UPDATE sorting_task SET status='CANCELLED', pending=true"
            )
            await connection.exec_driver_sql(
                "UPDATE sorting_task SET workline_code='LINE1' WHERE task_id='old-line'"
            )
            await connection.execute(
                TABLES["bin_work"].insert(),
                [
                    dict(work_line_id=1, association="NO_TASK", arrival_id="unowned"),
                    dict(work_line_id=10, association="EXCEPTION", arrival_id="other"),
                ],
            )

        counts = await clear(url, "LINE1", dry_run=True)
        assert counts["sorting_tasks"] == counts["pending_tasks"] == 1
        assert counts["stale_tasks"] == 1
        assert counts["unowned_bins"] == 1
        assert counts["ecs_commands"] == counts["transport_tasks"] == 0
        with pytest.raises(RuntimeError, match="read-only"):
            await clear(url, "LINE1", dry_run=False)
        async with engine.connect() as connection:
            assert set(
                (
                    await connection.exec_driver_sql(
                        "SELECT task_id FROM sorting_task WHERE pending"
                    )
                ).scalars()
            ) == {"pending", "old-line", "unrelated"}
            assert set(
                (await connection.exec_driver_sql("SELECT arrival_id FROM sorting_bins")).scalars()
            ) == {"unowned", "other"}
