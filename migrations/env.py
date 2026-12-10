import asyncio
from importlib import import_module

from alembic import context
from alembic.util import CommandError
from sqlalchemy.engine import make_url

from app.businesses.catalog import load_business_models
from app.core import get_settings
from app.database import SCHEMA
from app.database import create_database_engine as create_async_engine
from app.models import Base

load_business_models()
import_module("app.businesses.smt_auto.models")
target_metadata = Base.metadata
url = get_settings().DATABASE_URL


def _run(connection) -> None:
    with connection.begin():
        _run_transaction(connection)


def _run_transaction(connection) -> None:
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            transactional_ddl=True,
            version_table_schema=None,
        )
    else:
        connection.exec_driver_sql(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"')
        connection.exec_driver_sql(f'SET LOCAL search_path TO "{SCHEMA}"')
        connection.dialect.default_schema_name = SCHEMA
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            transactional_ddl=True,
            include_schemas=True,
            version_table_schema=SCHEMA,
        )
    with context.begin_transaction():
        context.run_migrations()


async def _run_online() -> None:
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        await conn.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    if make_url(url).get_backend_name() == "postgresql":
        raise CommandError("PostgreSQL schema migration requires online execution")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(_run_online())
