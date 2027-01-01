import os
import subprocess
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, Table
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.database import create_database_engine
from tests.helpers import run_alembic


def upgrade_postgres_to_head(url):
    upgrade_postgres_revision(url, "head")


def upgrade_postgres_revision(url, revision):
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def replay_coarse_sorting_history(engine):
    """Current baseline already contains the final coarse-sorting schema."""
    return None


@pytest.fixture(scope="session")
def sqlite_migration_start(tmp_path_factory):
    templates = {}

    async def copy(_revision, destination):
        if "head" not in templates:
            template = tmp_path_factory.mktemp("migration-start") / "state.db"
            result = await run_alembic(f"sqlite+aiosqlite:///{template}", "upgrade", "head")
            assert result.returncode == 0, result.stdout + result.stderr
            templates["head"] = template
        destination.write_bytes(templates["head"].read_bytes())

    return copy


@pytest.fixture
async def state_migration(request, tmp_path, sqlite_migration_start):
    key, backend, *_ = request.param
    if backend == "sqlite":
        url = f"sqlite+aiosqlite:///{tmp_path / 'state.db'}"
        await sqlite_migration_start("head", tmp_path / "state.db")
    else:
        url = os.getenv(key)
        if not url:
            pytest.skip(f"{key} must name a disposable migration database")
        target = make_url(url)
        main = os.getenv("TEST_DATABASE_URL")
        assert target.database and "migration" in target.database
        assert main is None or target.database != make_url(main).database
        url = await _clone_database(url)
        upgrade_postgres_to_head(url)
    engine = create_database_engine(url)

    async def migrate(direction, _revision):
        result = await run_alembic(url, direction, "head" if direction == "upgrade" else "base")
        assert result.returncode == 0, result.stdout + result.stderr

    try:
        yield SimpleNamespace(engine=engine, migrate=migrate, backend=backend)
    finally:
        await engine.dispose()


async def _clone_database(admin_url):
    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    name = "schema_test_" + uuid4().hex
    try:
        async with admin.connect() as connection:
            await connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
    finally:
        await admin.dispose()
    return make_url(admin_url).set(database=name).render_as_string(hide_password=False)


async def migration_database_ddl(pg_url, database, *, create):
    admin = create_async_engine(pg_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as connection:
            if create:
                await connection.exec_driver_sql(f'CREATE DATABASE "{database}"')
            else:
                await connection.exec_driver_sql(f'DROP DATABASE "{database}" WITH (FORCE)')
    finally:
        await admin.dispose()


async def ensure_revision_template(pg_url, revision, *, downgrade_base):
    return None


async def drop_migration_templates_async():
    return None


def drop_migration_templates():
    return None


@asynccontextmanager
async def cloned_revision_database(pg_url, revision, *, downgrade_base):
    url = await _clone_database(pg_url)
    try:
        upgrade_postgres_revision(url, revision)
        yield url
    finally:
        admin = create_async_engine(pg_url, isolation_level="AUTOCOMMIT")
        try:
            async with admin.connect() as connection:
                name = make_url(url).database
                await connection.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
        finally:
            await admin.dispose()


@asynccontextmanager
async def isolated_schema_database(pg_url, *, revision="head"):
    async with cloned_revision_database(pg_url, revision, downgrade_base=False) as url:
        engine = create_database_engine(url)
        try:
            yield url, engine
        finally:
            await engine.dispose()


async def source_table(connection, name):
    schema = "enterprise_backend" if connection.dialect.name == "postgresql" else None
    return await connection.run_sync(
        lambda sync: Table(name, MetaData(), schema=schema, autoload_with=sync, resolve_fks=False)
    )
