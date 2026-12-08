import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.util import CommandError
from sqlalchemy import text

from tests.helpers import run_alembic

ROOT = Path(__file__).parents[2]


def load_migration(name):
    path = ROOT / "migrations" / "versions" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "name,needle",
    [
        (
            "2026-11-06_integration_history_authority.py",
            "integration history authority downgrade is retired",
        ),
        (
            "2026-11-06_integration_history_contract.py",
            "integration history contract downgrade is retired",
        ),
    ],
)
def test_history_downgrades_refuse_reconstruction(name, needle):
    migration = load_migration(name)
    with pytest.raises(CommandError, match=needle):
        migration.downgrade()


def test_legacy_schema_reconstruction_module_is_removed():
    assert not (ROOT / "migrations" / "integration_history_legacy_schema_v2.py").exists()


REVISION = "retire_legacy_history_v1"
PREVIOUS = "coarse_rack_face_optional_v1"
TABLES = ("integration_reference", "integration_record", "integration_exchange")


async def _prepare_marker(engine):
    async with engine.begin() as connection:
        await connection.execute(
            text(
                """
                CREATE TABLE enterprise_backend.integration_history_retirement (
                    retired_at timestamptz NOT NULL DEFAULT now(), evidence jsonb NOT NULL
                )
                """
            )
        )
        await connection.execute(
            text(
                """
                INSERT INTO enterprise_backend.integration_history_retirement(evidence)
                VALUES (CAST(:evidence AS jsonb))
                """
            ),
            {"evidence": json.dumps({"backup": "fixture"})},
        )


async def _insert_legacy_exchange(engine):
    exchange_id = str(uuid4())
    async with engine.begin() as connection:
        await connection.execute(
            text(
                """
                INSERT INTO enterprise_backend.integration_exchange(
                    id, schema_version, role, protocol, direction, interaction_kind,
                    identity_kind, identity_value, created_at, recorded_at,
                    capture_origin, coverage
                ) VALUES (
                    :id, 1, 'DIAGNOSTIC', 'fixture', 'INBOUND', 'REQUEST',
                    'fixture', :identity, now(), now(), 'LIVE', 'DECLARED'
                )
                """
            ),
            {"id": exchange_id, "identity": exchange_id},
        )


@pytest.mark.parametrize(
    "state_migration",
    [("TEST_HISTORY_MIGRATION_DATABASE_URL", "postgresql", PREVIOUS)],
    indirect=True,
)
async def test_retirement_migration_requires_marker(state_migration):
    url = state_migration.engine.url.render_as_string(hide_password=False)
    result = await run_alembic(url, "-x", "fence_legacy_writes=true", "upgrade", REVISION)
    assert result.returncode != 0
    assert "retirement marker is missing" in result.stdout + result.stderr
    async with state_migration.engine.connect() as connection:
        assert await connection.scalar(
            text("SELECT to_regclass('enterprise_backend.integration_exchange')")
        )


@pytest.mark.parametrize(
    "state_migration",
    [("TEST_HISTORY_MIGRATION_DATABASE_URL", "postgresql", PREVIOUS)],
    indirect=True,
)
async def test_retirement_migration_refuses_non_empty_legacy_tables(state_migration):
    await _prepare_marker(state_migration.engine)
    await _insert_legacy_exchange(state_migration.engine)
    url = state_migration.engine.url.render_as_string(hide_password=False)
    result = await run_alembic(url, "upgrade", REVISION)
    assert result.returncode != 0
    assert "legacy tables are not empty" in result.stdout + result.stderr
    async with state_migration.engine.connect() as connection:
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM enterprise_backend.integration_exchange")
            )
            == 1
        )


@pytest.mark.parametrize(
    "state_migration",
    [("TEST_HISTORY_MIGRATION_DATABASE_URL", "postgresql", PREVIOUS)],
    indirect=True,
)
async def test_retirement_migration_refuses_dependencies(state_migration):
    await _prepare_marker(state_migration.engine)
    async with state_migration.engine.begin() as connection:
        await connection.execute(
            text(
                """
                CREATE VIEW enterprise_backend.retirement_dependency_view AS
                SELECT id FROM enterprise_backend.integration_exchange
                """
            )
        )
    url = state_migration.engine.url.render_as_string(hide_password=False)
    result = await run_alembic(url, "upgrade", REVISION)
    assert result.returncode != 0
    assert "dependencies remain" in result.stdout + result.stderr
    async with state_migration.engine.begin() as connection:
        await connection.execute(text("DROP VIEW enterprise_backend.retirement_dependency_view"))


@pytest.mark.parametrize(
    "state_migration",
    [("TEST_HISTORY_MIGRATION_DATABASE_URL", "postgresql", PREVIOUS)],
    indirect=True,
)
async def test_retirement_migration_drops_empty_legacy_tables(state_migration):
    await _prepare_marker(state_migration.engine)
    url = state_migration.engine.url.render_as_string(hide_password=False)
    result = await run_alembic(url, "-x", "fence_legacy_writes=true", "upgrade", REVISION)
    assert result.returncode == 0, result.stdout + result.stderr
    async with state_migration.engine.connect() as connection:
        for name in TABLES:
            assert (
                await connection.scalar(
                    text("SELECT to_regclass(:name)"),
                    {"name": f"enterprise_backend.{name}"},
                )
                is None
            )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM enterprise_backend.integration_history_retirement")
            )
            == 1
        )
        assert (
            await connection.scalar(
                text(
                    "SELECT to_regprocedure('enterprise_backend.block_retired_integration_write()')"
                )
            )
            is None
        )

    refused = await run_alembic(url, "downgrade", PREVIOUS)
    assert refused.returncode != 0
    assert "cannot be recreated" in refused.stdout + refused.stderr
