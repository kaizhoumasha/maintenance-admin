from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from tests.helpers import run_alembic
from tests.migration_helpers import (
    migration_database_ddl,
    upgrade_postgres_revision,
)


async def test_opening_machine_postgres_migrates_from_baseline_to_head(pg_url):
    database = f"opening_migration_{uuid4().hex}"
    await migration_database_ddl(pg_url, database, create=True)
    url = make_url(pg_url).set(database=database).render_as_string(hide_password=False)
    try:
        upgrade_postgres_revision(url, "baseline_20261211")
        engine = create_async_engine(url)
        try:
            async with engine.connect() as connection:
                baseline = await connection.scalar(
                    text("SELECT version_num FROM enterprise_backend.alembic_version")
                )
                assert baseline == "baseline_20261211"
                baseline_tables = set(
                    (
                        await connection.execute(
                            text(
                                "SELECT table_name FROM information_schema.tables "
                                "WHERE table_schema = 'enterprise_backend' "
                                "AND table_name LIKE 'opening_machine_%'"
                            )
                        )
                    ).scalars()
                )
                assert {
                    "opening_machine_task",
                    "opening_machine_carton",
                    "opening_machine_action",
                } <= baseline_tables
                await connection.execute(
                    text(
                        "INSERT INTO enterprise_backend.opening_machine_action "
                        "(id, task_id, kind, sequence_no, state, call_key, device_code, "
                        "request_data) "
                        "VALUES ('legacy-action', 'legacy-task', 'PICK_LAYER_QUOTA', 1, "
                        "'APPLIED', 'legacy-call', 'ARM03', '{}')"
                    )
                )
                await connection.commit()
        finally:
            await engine.dispose()

        upgrade_postgres_revision(url, "head")
        engine = create_async_engine(url)
        try:
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(
                        text("SELECT version_num FROM enterprise_backend.alembic_version")
                    )
                    == ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
                )
                task_columns = set(
                    (
                        await connection.execute(
                            text(
                                "SELECT column_name FROM information_schema.columns "
                                "WHERE table_schema = 'enterprise_backend' "
                                "AND table_name = 'opening_machine_task'"
                            )
                        )
                    ).scalars()
                )
                assert {
                    "upper_qty",
                    "lower_qty",
                    "wait_reason",
                    "upper_processed_qty",
                    "lower_processed_qty",
                } <= task_columns
                carton_columns = set(
                    (
                        await connection.execute(
                            text(
                                "SELECT column_name FROM information_schema.columns "
                                "WHERE table_schema = 'enterprise_backend' "
                                "AND table_name = 'opening_machine_carton'"
                            )
                        )
                    ).scalars()
                )
                assert {"location", "source_command_code"} <= carton_columns
                kind_definition = await connection.scalar(
                    text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = 'enterprise_backend.opening_machine_action'::regclass "
                        "AND conname = "
                        "'opening_machine_action_opening_machine_action_kind_check_check'"
                    )
                )
                assert "CARTON_LOAD_REQUEST" in kind_definition
                assert "MOVE_BACKWARD" in kind_definition
                assert "TASK_COMPLETED" in kind_definition
                assert "PICK_LAYER_QUOTA" in kind_definition
                assert (
                    await connection.scalar(
                        text(
                            "SELECT kind FROM enterprise_backend.opening_machine_action "
                            "WHERE id = 'legacy-action'"
                        )
                    )
                    == "PICK_LAYER_QUOTA"
                )
        finally:
            await engine.dispose()
    finally:
        await migration_database_ddl(pg_url, database, create=False)


async def test_opening_machine_sqlite_migration_matches_final_contract(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'opening-machine.sqlite'}"
    baseline = await run_alembic(url, "upgrade", "baseline_20261211")
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    head = await run_alembic(url, "upgrade", "head")
    assert head.returncode == 0, head.stdout + head.stderr

    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == (
                ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
            )
            columns = set(
                (
                    await connection.execute(text("PRAGMA table_info('opening_machine_task')"))
                ).mappings()
            )
            assert {
                "upper_qty",
                "lower_qty",
                "wait_reason",
                "upper_processed_qty",
                "lower_processed_qty",
            } <= {row["name"] for row in columns}
    finally:
        await engine.dispose()
