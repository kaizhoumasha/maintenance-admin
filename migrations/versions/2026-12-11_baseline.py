"""Create the current runtime schema from an empty database."""

import re
from pathlib import Path

from alembic import op

from app.businesses.catalog import load_business_models
from app.models import Base

revision = "baseline_20261211"
down_revision = None
branch_labels = None
depends_on = None


def _split_sql(source: str):
    statements = []
    start = 0
    quote = None
    dollar = None
    index = 0
    while index < len(source):
        char = source[index]
        if dollar:
            if source.startswith(dollar, index):
                index += len(dollar)
                dollar = None
            else:
                index += 1
            continue
        if quote:
            if char == "'":
                if index + 1 < len(source) and source[index + 1] == "'":
                    index += 2
                    continue
                quote = None
            elif char == "\\":
                index += 2
                continue
            index += 1
            continue
        if char == "'":
            quote = char
            index += 1
            continue
        if char == "$":
            match = re.match(r"\$[A-Za-z_0-9]*\$", source[index:])
            if match:
                dollar = match.group(0)
                index += len(dollar)
                continue
        if char == ";":
            statement = source[start:index].strip()
            if statement:
                statements.append(statement)
            start = index + 1
        index += 1
    tail = source[start:].strip()
    if tail:
        statements.append(tail)
    return statements


def _postgres_upgrade(bind):
    source = Path(__file__).parents[1].joinpath("baseline_postgres.sql").read_text()
    source = "\n".join(
        line
        for line in source.splitlines()
        if not line.lstrip().startswith("--") and not line.lstrip().startswith("\\")
    )
    ignored = ("CREATE EXTENSION", "COMMENT ON EXTENSION", "SET ", "SELECT pg_catalog.set_config")
    for statement in _split_sql(source):
        if (
            statement.startswith("\\")
            or statement.startswith(ignored)
            or statement == "CREATE SCHEMA enterprise_backend"
            or "alembic_version" in statement
        ):
            continue
        bind.exec_driver_sql(statement)


def _sqlite_upgrade(bind):
    load_business_models()
    import app.businesses.smt_auto.models  # noqa: F401

    Base.metadata.create_all(bind)
    from migrations.http_exchange_views_v1 import create_http_views

    create_http_views(bind, initiator=True)

    bind.exec_driver_sql("""
        CREATE TRIGGER reliable_resume_retry_budget
        AFTER UPDATE OF status, not_received_count ON reliable_message
        FOR EACH ROW WHEN OLD.status = 'STALLED' AND NEW.status = 'PENDING'
            AND NEW.not_received_count = 0
        BEGIN
            UPDATE reliable_delivery_attempt
            SET counts_toward_retry_budget = false
            WHERE message_id = NEW.id AND counts_toward_retry_budget;
            UPDATE reliable_message SET settled_retry_budget = NULL WHERE id = NEW.id;
        END
    """)
    bind.exec_driver_sql("""
        CREATE TRIGGER reliable_stopped_dispatch
        AFTER UPDATE OF status ON reliable_message
        FOR EACH ROW WHEN OLD.status <> 'ABANDONED'
            AND OLD.scope_owner IS NOT NULL AND NEW.status = 'ABANDONED'
            AND NEW.lease_id IS NULL
        BEGIN
            UPDATE reliable_message
            SET lease_not_started = CASE WHEN OLD.status <> 'SENDING'
                    THEN true ELSE NEW.lease_not_started END,
                scope_stopped_lease_id = CASE
                    WHEN OLD.status = 'SENDING' AND OLD.lease_not_started IS FALSE
                    THEN OLD.lease_id ELSE NEW.scope_stopped_lease_id END,
                delivery_uncertain = CASE
                    WHEN OLD.status = 'SENDING' AND OLD.lease_not_started IS FALSE
                    THEN true ELSE NEW.delivery_uncertain END
            WHERE id = NEW.id;
        END
    """)


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        _postgres_upgrade(bind)
    else:
        _sqlite_upgrade(bind)


def downgrade():
    raise RuntimeError("the baseline schema is rebuilt from an empty development database")
