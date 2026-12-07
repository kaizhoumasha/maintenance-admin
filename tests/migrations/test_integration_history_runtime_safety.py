import pytest
from sqlalchemy import text

from tests.helpers import run_alembic


@pytest.mark.parametrize(
    "state_migration",
    [("TEST_HISTORY_MIGRATION_DATABASE_URL", "postgresql", "http_exchange_runtime_expand")],
    indirect=True,
)
async def test_maintenance_migration_fences_legacy_writers(state_migration):
    url = state_migration.engine.url.render_as_string(hide_password=False)
    result = await run_alembic(
        url, "-x", "fence_legacy_writes=true", "upgrade", "http_exchange_runtime_authority"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    async with state_migration.engine.begin() as connection:
        with pytest.raises(Exception, match="writes retired"):
            await connection.execute(text("INSERT INTO integration_reference (id) VALUES (1)"))
