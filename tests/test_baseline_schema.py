from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database import create_database_engine
from app.models import Menu, Permission, Role, WorkLine, WorkLinePosition
from scripts.seed_base import seed_base
from tests.helpers import run_alembic


async def test_empty_database_builds_current_schema_and_seed_is_idempotent(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'baseline.sqlite'}"
    result = await run_alembic(url, "upgrade", "head")
    assert result.returncode == 0, result.stdout + result.stderr

    engine = create_database_engine(url)
    try:
        async with engine.begin() as connection:
            tables = await connection.run_sync(lambda sync: set(inspect(sync).get_table_names()))
        assert {"permission", "role", "menu", "work_lines", "reliable_message"} <= tables

        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory.begin() as session:
            await seed_base(session)
        async with factory.begin() as session:
            line = await session.get(WorkLine, 1)
            line.line_name = "联调环境自定义名称"
        async with factory.begin() as session:
            await seed_base(session)
        async with factory() as session:
            assert len((await session.scalars(select(Permission))).all()) == 37
            assert len((await session.scalars(select(Menu))).all()) == 12
            assert len((await session.scalars(select(Role))).all()) == 1
            assert len((await session.scalars(select(WorkLinePosition))).all()) == 19
            assert (await session.get(WorkLine, 1)).line_name == "联调环境自定义名称"
    finally:
        await engine.dispose()
