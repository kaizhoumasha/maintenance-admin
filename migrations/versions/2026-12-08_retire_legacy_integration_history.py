"""Drop the retired generic integration history tables after attestation."""

from alembic import op
from alembic.util import CommandError
from sqlalchemy import text

revision = "retire_legacy_history_v1"
down_revision = "coarse_rack_face_optional_v1"
branch_labels = None
depends_on = None

TABLES = ("integration_reference", "integration_record", "integration_exchange")
SCHEMA = "enterprise_backend"


def _refused(message: str) -> CommandError:
    return CommandError(f"refusing legacy integration history retirement: {message}")


def _has_marker(bind) -> bool:
    return bool(
        bind.scalar(text("SELECT to_regclass('enterprise_backend.integration_history_retirement')"))
    )


def _require_marker(bind) -> None:
    if not bind.scalar(
        text(
            "SELECT EXISTS ("
            "SELECT 1 FROM enterprise_backend.integration_history_retirement "
            "WHERE evidence IS NOT NULL)"
        )
    ):
        raise _refused("retirement evidence is missing")


def _check_dependencies(bind) -> None:
    dependencies = (
        bind.execute(
            text(
                """
                WITH old AS (
                    SELECT c.oid
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'enterprise_backend'
                      AND c.relname IN (
                          'integration_exchange', 'integration_record', 'integration_reference'
                      )
                )
                SELECT 'view', (r.ev_class::regclass)::text
                FROM pg_depend d
                JOIN pg_rewrite r
                  ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid
                WHERE d.refclassid = 'pg_class'::regclass
                  AND d.refobjid IN (SELECT oid FROM old)
                  AND r.ev_class NOT IN (SELECT oid FROM old)
                UNION
                SELECT 'foreign_key', (c.conrelid::regclass)::text
                FROM pg_constraint c
                WHERE c.contype = 'f'
                  AND c.confrelid IN (SELECT oid FROM old)
                  AND c.conrelid NOT IN (SELECT oid FROM old)
                UNION
                SELECT 'routine', (p.oid::regprocedure)::text
                FROM pg_depend d
                JOIN pg_proc p ON d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                WHERE d.refclassid = 'pg_class'::regclass
                  AND d.refobjid IN (SELECT oid FROM old)
                ORDER BY 1, 2
                """
            )
        )
    ).all()
    if dependencies:
        details = ", ".join(f"{kind} {name}" for kind, name in dependencies)
        raise _refused(f"dependencies remain ({details})")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    names = ", ".join(f"{SCHEMA}.{name}" for name in TABLES)
    bind.exec_driver_sql(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE")
    counts = {name: bind.scalar(text(f"SELECT count(*) FROM {SCHEMA}.{name}")) for name in TABLES}
    if any(counts.values()):
        if not _has_marker(bind):
            raise _refused("retirement marker is missing")
        _require_marker(bind)
        details = ", ".join(f"{name}={count}" for name, count in counts.items() if count)
        raise _refused(f"legacy tables are not empty ({details})")
    if _has_marker(bind):
        _require_marker(bind)

    _check_dependencies(bind)
    bind.exec_driver_sql(f"DROP TABLE {names} RESTRICT")
    bind.exec_driver_sql(
        "DROP FUNCTION IF EXISTS enterprise_backend.block_retired_integration_write() RESTRICT"
    )


def downgrade() -> None:
    raise CommandError(
        "retired integration history cannot be recreated; restore the pre-retirement backup"
    )
