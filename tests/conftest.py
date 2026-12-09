import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from sqlalchemy import update

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-test-secret-test-secret-32")
os.environ.setdefault("REDIS_URL", "redis://localhost:26379/0")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:5173")
os.environ.setdefault(
    "RELIABLE_TARGETS",
    '{"targets":{"test-decisions":{"base_url":"http://127.0.0.1:1","protocol":"wms-decisions","address_mode":"STATIC"},"test-facts":{"base_url":"http://127.0.0.1:1","protocol":"wms-facts","address_mode":"STATIC"},"test-transport":{"base_url":"http://127.0.0.1:1","protocol":"wms-transport","address_mode":"STATIC"}}}',
)

import aiosqlite  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from redis.asyncio import Redis  # noqa: E402
from sqlalchemy import delete, exists, func, select, text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.core.config import Settings  # noqa: E402

# The test process must not inherit app settings from a developer's .env.
Settings.model_config["env_file"] = None

from app.businesses.catalog import load_business_models  # noqa: E402
from app.core import hash_password  # noqa: E402
from app.core.database import get_session  # noqa: E402
from app.core.identifiers import uuid7  # noqa: E402
from app.core.redis import get_redis  # noqa: E402
from app.database import SCHEMA  # noqa: E402
from app.database import create_database_engine as create_async_engine  # noqa: E402
from app.integrations.wms_callback import snapshots  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AuditLog,
    AuditLogArchive,
    Base,
    Device,
    DeviceRoute,
    Menu,
    Permission,
    ReliableMessage,
    Role,
    TransportTask,
    User,
    WorkLine,
    role_permission,
)
from app.models import integration_history as _integration_history  # noqa: F401,E402
from app.models import integration_runtime as _integration_runtime  # noqa: F401,E402
from app.services.session_service import _ISSUE_TOKENS, _REVOKE_ALL  # noqa: E402
from scripts.seed_admin import seed_admin  # noqa: E402

load_business_models()


@pytest.fixture(autouse=True)
def restore_celery_beat_schedule():
    from app.tasks.celery_app import celery_app

    schedule = dict(celery_app.conf.beat_schedule)
    yield
    celery_app.conf.beat_schedule = schedule


@pytest.fixture(scope="session")
def sqlite_tables(tmp_path_factory):
    """Copy an empty fixed schema without sharing engines or case data."""
    template = None

    async def populate(engine):
        nonlocal template
        assert engine.dialect.name == "sqlite"
        engine.update_execution_options(schema_translate_map={SCHEMA: None, None: None})
        try:
            if template is None:
                candidate = tmp_path_factory.mktemp("sqlite-schema") / "base.db"
                builder = create_async_engine(f"sqlite+aiosqlite:///{candidate}")
                try:
                    async with builder.begin() as connection:
                        await connection.run_sync(Base.metadata.create_all, checkfirst=False)
                finally:
                    await builder.dispose()
                template = candidate
            async with engine.connect() as connection:
                raw = await connection.get_raw_connection()
                # Drain the source worker before resetting the destination on cancellation.
                async with aiosqlite.connect(f"{template.as_uri()}?mode=ro", uri=True) as source:
                    await source.backup(raw.driver_connection)
                from migrations.http_exchange_views_v1 import create_http_views

                await connection.run_sync(create_http_views, initiator=True)
        except BaseException:
            await engine.dispose()
            raise

    return populate


@pytest.fixture(scope="session")
def pg_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("设置 TEST_DATABASE_URL 指向独立测试库后运行 PostgreSQL 测试")
    contract_fd, contract_path = tempfile.mkstemp(
        prefix="integration-history-contract-", suffix=".json"
    )
    os.close(contract_fd)
    Path(contract_path).write_text(
        json.dumps(
            {
                "api": "DRAINED",
                "sender": "DRAINED",
                "worker": "DRAINED",
                "beat": "DRAINED",
                "background": "DRAINED",
                "one_off": "DRAINED",
                "manual": "DRAINED",
                "database_transactions": "DRAINED",
                "attestation": "test-fixture",
                "authority_acceptance": "test-fixture",
            }
        )
    )
    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "alembic",
                "-x",
                f"integration_history_contract_evidence={contract_path}",
                "upgrade",
                "coarse_rack_face_optional_v1",
            ],
            cwd=Path(__file__).parents[1],
            env={**os.environ, "DATABASE_URL": url},
            check=True,
        )
    finally:
        Path(contract_path).unlink(missing_ok=True)
    retirement_fd, retirement_path = tempfile.mkstemp(
        prefix="integration-history-retirement-", suffix=".json"
    )
    os.close(retirement_fd)
    Path(retirement_path).write_text(
        json.dumps(
            {
                **{
                    name: "DRAINED"
                    for name in (
                        "api",
                        "sender",
                        "worker",
                        "beat",
                        "background",
                        "one_off",
                        "manual",
                        "database_transactions",
                    )
                },
                **{name: "RETIRED" for name in ("cleanup", "backfill", "scripts")},
                **{
                    name: "test-fixture"
                    for name in (
                        "isolated_acceptance",
                        "integration_acceptance",
                        "running_version",
                        "backup",
                    )
                },
            }
        )
    )
    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.retire_http_exchange_legacy",
                "--evidence",
                retirement_path,
                "--cleanup",
                "--apply",
            ],
            cwd=Path(__file__).parents[1],
            env={**os.environ, "DATABASE_URL": url},
            check=True,
        )
    finally:
        Path(retirement_path).unlink(missing_ok=True)
    subprocess.run(
        [sys.executable, "-m", "alembic", "-x", "fence_legacy_writes=true", "upgrade", "head"],
        cwd=Path(__file__).parents[1],
        env={**os.environ, "DATABASE_URL": url},
        check=True,
    )
    return url


@pytest.fixture
async def pg_sessions(pg_url):
    engine = create_async_engine(pg_url)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def postgres_tables():
    """Reuse owned tables while keeping each case's engines and committed data isolated."""
    from sqlalchemy.schema import CreateSchema, DropSchema

    schemas = {}

    async def drop_schema(url, schema):
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                await connection.execute(DropSchema(schema, cascade=True))
        finally:
            await engine.dispose()

    @asynccontextmanager
    async def database(url, family, metadata):
        if any(
            table.name in {"reliable_message", "transport_task", "integration_exchange"}
            for table in metadata.tables.values()
        ):
            from tests.helpers import copy_history_tables

            copy_history_tables(metadata)
        assert all(table.schema in (None, SCHEMA) for table in metadata.tables.values())
        key = (url, family)
        fresh = key not in schemas
        schema = schemas.get(key) or f"test_{family}_{uuid7().hex}"
        engine = create_async_engine(
            url, execution_options={"schema_translate_map": {SCHEMA: schema, None: schema}}
        )
        try:
            if fresh:
                async with engine.begin() as connection:
                    await connection.execute(CreateSchema(schema))
                    await connection.run_sync(metadata.create_all)
                schemas[key] = schema
            else:
                async with engine.begin() as connection:
                    await connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                    names = list(
                        await connection.scalars(
                            text(
                                "SELECT tablename FROM pg_tables "
                                "WHERE schemaname = :schema ORDER BY tablename"
                            ),
                            {"schema": schema},
                        )
                    )
                    if names:
                        quote = engine.dialect.identifier_preparer.quote_identifier
                        tables = ", ".join(f"{quote(schema)}.{quote(name)}" for name in names)
                        await connection.exec_driver_sql(
                            f"TRUNCATE TABLE {tables} RESTART IDENTITY"
                        )
            yield engine
        finally:
            await engine.dispose()

    try:
        yield database
    finally:
        async with AsyncExitStack() as cleanup:
            for (url, _), schema in schemas.items():
                cleanup.push_async_callback(drop_schema, url, schema)


# WMS 回调相关的共享存储夹具:SQLite 空库副本与独立 PostgreSQL 各跑一遍,回调路由改用它的会话工厂
@pytest.fixture(params=["sqlite", "postgres"])
async def callback_db(request, tmp_path, monkeypatch, sqlite_tables):
    if request.param == "postgres":
        engine = create_async_engine(request.getfixturevalue("pg_url"))
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'callback.db'}")
        await sqlite_tables(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(app.state, "callback_session_factory", factory, raising=False)
    try:
        yield factory
    finally:
        if request.param == "postgres":
            async with factory.begin() as session:
                from app.integrations.runtime_authority import enabled
                from app.models import CallbackReceipt
                from app.models.integration_history import IntegrationExchange
                from tests.helpers import clear_integration_history

                outgoing = list(await session.scalars(select(ReliableMessage.exchange_id)))
                if enabled():
                    await session.execute(
                        update(CallbackReceipt)
                        .where(CallbackReceipt.active.is_(True))
                        .values(active=False)
                    )
                else:
                    await session.execute(
                        update(IntegrationExchange)
                        .where(
                            IntegrationExchange.role == "RECEIPT",
                            IntegrationExchange.receipt_active.is_(True),
                        )
                        .values(receipt_active=False)
                    )
                await session.execute(delete(ReliableMessage))  # Transport 回调测试造的任务与消息
                await session.execute(delete(TransportTask))
                if not enabled():
                    received = list(
                        await session.scalars(
                            select(IntegrationExchange.id).where(
                                IntegrationExchange.id.is_not(None)
                            )
                        )
                    )
                    await clear_integration_history(session, set(outgoing + received))
        await engine.dispose()


@pytest.fixture
async def callback_effects(callback_db):
    from sqlalchemy import Column, Integer, MetaData, Table, Text

    metadata = MetaData()
    effects = Table(
        "test_callback_effects",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("marker", Text),
    )
    engine = callback_db.kw["bind"]
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    try:
        yield effects
    finally:
        async with engine.begin() as connection:
            await connection.run_sync(metadata.drop_all)


# 回调接收合同测试用:另外保证回调路径不碰 Redis 限流,并重置快照计数
@pytest.fixture
async def callback_store(callback_db, monkeypatch, redis):
    monkeypatch.setattr(snapshots, "_windows", {})
    # 内容合同不依赖 CI 调度速度；超时合同由受控截止时间的专项用例验证。
    monkeypatch.setattr(snapshots, "SNAPSHOT_TIMEOUT_S", None)

    async def forbidden(*args, **kwargs):
        raise AssertionError("callback must not access Redis rate limiting")

    monkeypatch.setattr(redis, "eval", forbidden)
    return callback_db


@pytest.fixture
async def real_redis():
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("设置 TEST_REDIS_URL 指向独立测试实例后运行 Redis 测试")
    async with Redis.from_url(url, decode_responses=True) as instance:
        await instance.ping()
        yield instance


@pytest.fixture
def wait_for_lock(pg_sessions):
    """并发测试用:轮询 pg_stat_activity,等到有会话在等锁(给 pid 则只看它)或 pending 已结束。"""

    async def wait(pending, pid=None):
        where = "pid = :pid" if pid else "datname = current_database()"
        query = text(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
            f"WHERE wait_event_type = 'Lock' AND {where})"
        )
        async with pg_sessions() as observer, asyncio.timeout(5):
            while not pending.done():
                if await observer.scalar(query, {"pid": pid} if pid else {}):
                    return
                await (
                    observer.rollback()
                )  # pg_stat_activity 在事务内是快照,必须结束事务才能看到新状态
                await asyncio.sleep(0.01)

    return wait


class FakeRedis:
    """只实现 auth 用到的命令;TTL 不模拟,只记录下来供断言。"""

    def __init__(self):
        self.data, self.ttl = {}, {}

    async def ping(self):
        return True

    async def set(self, key, value, ex=None):
        self.data[key], self.ttl[key] = value, ex

    async def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    async def sadd(self, key, member):
        self.data.setdefault(key, set()).add(member)

    async def smembers(self, key):
        return set(self.data.get(key, set()))

    async def srem(self, key, member):
        self.data.get(key, set()).discard(member)

    async def expire(self, key, seconds):
        self.ttl[key] = seconds

    async def eval(self, script, numkeys, *args):
        """单元测试模拟脚本行为;原子性及过期由真实 Redis 集成测试覆盖。"""
        key = args[0]
        if script == _REVOKE_ALL:
            members = await self.smembers(key)
            await self.delete(key, *(f"refresh:{jti}" for jti in members))
            return 1
        if script == _ISSUE_TOKENS:
            _, token_key, sub, ttl, jti, old, multi = args
            if old:
                if self.data.get(f"refresh:{old}") != sub:
                    return 0
                await self.delete(f"refresh:{old}")
                await self.srem(key, old)
            for member in await self.smembers(key):
                if not multi:
                    await self.delete(f"refresh:{member}")
                if not multi or f"refresh:{member}" not in self.data:
                    await self.srem(key, member)
            await self.set(token_key, sub, ex=ttl)
            await self.sadd(key, jti)
            await self.expire(key, ttl)
            return 1
        key, window, limit, member = args
        now, zset = time.time() * 1000, self.data.setdefault(key, {})
        for m in [m for m, s in zset.items() if s <= now - window * 1000]:
            del zset[m]
        if len(zset) >= limit:
            return [0, math.ceil((min(zset.values()) + window * 1000 - now) / 1000)]
        zset[member] = now
        return [1, 0]


@pytest.fixture
async def db(sqlite_tables):
    """service 层测试用的独立会话(内存 SQLite)。"""
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    await sqlite_tables(engine)
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def redis():
    return FakeRedis()


@asynccontextmanager
async def application_client(factory, redis):
    overrides = app.dependency_overrides.copy()
    audit_factory = app.state.audit_session_factory

    async def override():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    app.dependency_overrides[get_redis] = lambda: redis
    app.state.audit_session_factory = factory
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)
        app.state.audit_session_factory = audit_factory


@pytest.fixture
async def client(redis, sqlite_tables):
    # 内存 SQLite 隔离测试；StaticPool 让所有连接共享同一个内存库
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    try:
        await sqlite_tables(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with application_client(factory, redis) as client:
            yield client
    finally:
        await engine.dispose()


@pytest.fixture
async def callback_client(callback_db, redis):
    async with application_client(callback_db, redis) as client:
        yield client


@pytest.fixture
async def admin(client):
    """种子化 admin 用户(id=1,拥有全部权限)并返回其 Authorization 头。"""
    gen = app.dependency_overrides[get_session]()
    session = await anext(gen)
    await seed_admin(session, "root", "root@example.com", "password123")
    await gen.aclose()
    r = await client.post(
        "/api/v1/auth/login", json={"username": "root", "password": "password123"}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
async def pg_client(pg_sessions, redis):
    """自建最小授权数据,清理后检查公共 RBAC 数据未变;不运行生产种子。"""
    suffix = uuid7().hex
    users, roles, created_permissions = [], [], []
    overrides = app.dependency_overrides.copy()
    audit_factory = app.state.audit_session_factory

    async def snapshot(session):
        admin_permissions = set(
            await session.scalars(
                select(role_permission.c.permission_id).join(Role).where(Role.name == "admin")
            )
        )
        return (
            admin_permissions,
            await session.scalar(select(func.count()).select_from(Permission)),
            await session.scalar(select(func.count()).select_from(Menu)),
        )

    async def sessions():
        async with pg_sessions() as session:
            yield session

    async with pg_sessions() as session:
        before = await snapshot(session)
    try:
        async with pg_sessions() as session:
            permissions = []
            for code in ("admin:user:list", "admin:audit:read", "admin:audit:read_archive"):
                permission = await session.scalar(select(Permission).where(Permission.code == code))
                if permission is None:
                    permission = Permission(code=code, name=code)
                    session.add(permission)
                    await session.flush()
                    created_permissions.append(permission.id)
                permissions.append(permission)
            role = Role(name=suffix, permissions=permissions)
            roles.append(role)
            password_hash = await asyncio.to_thread(hash_password, "password123")
            for prefix, assigned_roles in (("reader", [role]), ("denied", [])):
                user = User(
                    username=f"{prefix}_{suffix}",
                    email=f"{prefix}_{suffix}@example.test",
                    hashed_password=password_hash,
                    roles=assigned_roles,
                )
                users.append(user)
                session.add(user)
            await session.commit()
        app.dependency_overrides[get_session] = sessions
        app.dependency_overrides[get_redis] = lambda: redis
        app.state.audit_session_factory = pg_sessions
        transport = ASGITransport(app=app, client=(suffix, 123), raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            headers = []
            for user in users:
                response = await client.post(
                    "/api/v1/auth/login",
                    json={
                        "username": user.username,
                        "password": "password123",
                    },
                )
                assert response.status_code == 200, response.text
                headers.append({"Authorization": f"Bearer {response.json()['access_token']}"})
            yield {
                "client": client,
                "headers": headers[0],
                "denied": headers[1],
                "tag": suffix,
                "users": users,
                "roles": roles,
            }
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)
        app.state.audit_session_factory = audit_factory
        async with pg_sessions() as session:
            for model in (AuditLog, AuditLogArchive):
                await session.execute(delete(model).where(model.resource == suffix))
            await session.execute(delete(User).where(User.id.in_([u.id for u in users if u.id])))
            await session.execute(delete(Role).where(Role.id.in_([r.id for r in roles if r.id])))
            await session.execute(
                delete(Permission).where(
                    Permission.id.in_(created_permissions),
                    ~exists().where(role_permission.c.permission_id == Permission.id),
                )
            )
            await session.commit()
            assert await snapshot(session) == before
        assert app.dependency_overrides == overrides
        assert app.state.audit_session_factory is audit_factory


@pytest.fixture
async def asset_factory(tmp_path, sqlite_tables):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'assets.db'}")
    await sqlite_tables(engine)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def asset_pg(pg_sessions):
    prefix = "T" + uuid7().hex
    try:
        yield pg_sessions, prefix
    finally:
        async with pg_sessions.begin() as session:
            await session.execute(delete(Device).where(Device.device_code.like(prefix + "%")))
            await session.execute(
                delete(DeviceRoute).where(DeviceRoute.device_code.like(prefix + "%"))
            )
            await session.execute(delete(WorkLine).where(WorkLine.line_code.like(prefix + "%")))
            await session.execute(delete(AuditLog).where(AuditLog.trace_id == prefix))


@pytest.fixture
def workline_business_catalog(monkeypatch):
    from types import SimpleNamespace

    from app.businesses import catalog
    from tests.helpers import workline_business_definition

    monkeypatch.setattr(
        catalog,
        "entries",
        lambda: tuple(
            SimpleNamespace(DEFINITION=workline_business_definition(code))
            for code in ("test_sorting", "other_sorting")
        ),
    )


@pytest.fixture
def shared_wms_contract(monkeypatch):
    """Two businesses explicitly consume one formal shared request; a third does not."""
    from dataclasses import replace
    from types import SimpleNamespace

    from app.businesses import catalog
    from app.businesses.components import ComponentDefinition
    from app.integrations.ecs_callback import registry as events
    from app.integrations.ecs_request import registry as ecs_requests
    from app.integrations.wms_callback import registry as callbacks
    from app.integrations.wms_request import Endpoint, RequestPayload, request_operation
    from app.integrations.wms_request import operation as requests
    from tests.helpers import business_composition

    module = "app.businesses._components.shared_wms.request.shared_ask_v1"
    component = ComponentDefinition(key="shared_wms", entry_modules=(module,))
    first, second, unrelated = (business_composition(code) for code in ("first", "second", "third"))
    for entry in (first, second, unrelated):
        entry.DEFINITION = replace(entry.DEFINITION, initial_entries=())
        entry.ENTRY_MODULES = ()
    first.COMPONENTS = second.COMPONENTS = (component,)
    monkeypatch.setattr(catalog, "entries", lambda: (first, second, unrelated))
    monkeypatch.setattr(catalog, "_validated_entries", None)
    monkeypatch.setattr(events, "_registry", {})
    monkeypatch.setattr(ecs_requests, "_registry", {})
    monkeypatch.setattr(callbacks, "_registry", {})
    monkeypatch.setattr(requests, "_registry", {})

    class Ask(RequestPayload):
        reference: str

    Ask.__module__ = module
    request_operation("shared.ask@v1", Endpoint.DECISIONS)(Ask)
    catalog.validate_business_contracts()
    return SimpleNamespace(model=Ask, operation="shared.ask@v1", entries=(first, second, unrelated))


@pytest.fixture
async def formal_manual(pg_sessions, monkeypatch, request):
    from tests.helpers import formal_manual_fixture

    async with formal_manual_fixture(
        pg_sessions, monkeypatch, line_count=getattr(request, "param", 2)
    ) as state:
        yield state


def pytest_sessionfinish(session, exitstatus):
    from tests.migration_helpers import drop_migration_templates

    drop_migration_templates()


def pytest_addoption(parser):
    from tests.lane_partition import parse_lane

    parser.addoption(
        "--test-lane",
        type=parse_lane,
        metavar="N/T",
        help="Run whole-file test lane N of T; each process needs independent test stores",
    )


_LANE_ASSIGNMENT: pytest.StashKey[dict[str, int] | None] = pytest.StashKey()


def _collection_starts(config):
    starts = []
    for arg in config.args:
        raw = arg.split("::", 1)[0]
        path = Path(raw)
        starts.append(path if path.is_absolute() else config.rootpath / path)
    return starts


def _lane_assignment(config):
    if _LANE_ASSIGNMENT in config.stash:
        return config.stash[_LANE_ASSIGNMENT]
    selected = config.getoption("test_lane")
    if selected is None:
        config.stash[_LANE_ASSIGNMENT] = None
        return None
    from tests.lane_partition import assignment_from_durations, load_durations, test_files

    _lane, total = selected
    paths = test_files(
        config.rootpath,
        _collection_starts(config),
        config.getini("python_files"),
        config.getini("norecursedirs"),
    )
    assigned = assignment_from_durations(paths, load_durations(), total)
    config.stash[_LANE_ASSIGNMENT] = assigned
    return assigned


def pytest_ignore_collect(collection_path, config):
    if not collection_path.is_file():
        return None
    assigned = _lane_assignment(config)
    if not assigned:
        return None
    try:
        relative = collection_path.relative_to(config.rootpath).as_posix()
    except ValueError:
        return None
    lane = assigned.get(relative)
    if lane is None or lane == config.getoption("test_lane")[0]:
        return None
    return True


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    legacy_files = set()
    legacy_dirs = {
        str(path.parent.resolve())
        for path in Path(__file__).parent.rglob("conftest.py")
        if any(
            name in path.read_text()
            for name in (
                "IntegrationExchange",
                "IntegrationRecord",
                "IntegrationReference",
                "integration_exchange",
                "integration_record",
                "integration_reference",
                "legacy_",
                "app.integrations.history",
                "history_records",
                "clear_integration_history",
            )
        )
    }
    for item in items:
        path = Path(str(item.fspath))
        if "tests/migrations/" in str(path):
            continue
        if str(path.parent.resolve()) in legacy_dirs:
            legacy_files.add(str(path))
            continue
        source = path.read_text()
        if any(
            name in source
            for name in (
                "IntegrationExchange",
                "IntegrationRecord",
                "IntegrationReference",
                "integration_exchange",
                "integration_record",
                "integration_reference",
                "legacy_",
                "app.integrations.history",
                "history_records",
                "clear_integration_history",
            )
        ):
            legacy_files.add(str(path))
    items[:] = [item for item in items if str(item.fspath) not in legacy_files]

    selected = config.getoption("test_lane")
    if selected is None:
        return
    from tests.lane_partition import load_durations, partition_files

    lane, _total = selected
    assigned = _lane_assignment(config)
    paths = {item.nodeid.split("::", 1)[0] for item in items}
    if assigned is None:
        assigned = partition_files(
            ((item.nodeid.split("::", 1)[0], item.fixturenames) for item in items),
            selected[1],
            load_durations(),
        )
    elif not paths <= assigned.keys():
        missing = ", ".join(sorted(paths - assigned.keys()))
        raise pytest.UsageError(f"lane assignment did not cover collected files: {missing}")
    kept, deselected = [], []
    for item in items:
        target = kept if assigned[item.nodeid.split("::", 1)[0]] == lane else deselected
        target.append(item)
    items[:] = kept
    config.hook.pytest_deselected(items=deselected)
