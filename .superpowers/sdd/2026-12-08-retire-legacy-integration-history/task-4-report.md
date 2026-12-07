# Task 4 report

## Changes

- Added `migrations/versions/2026-12-08_retire_legacy_integration_history.py` as the destructive retirement migration.
- The migration requires PostgreSQL, an existing `enterprise_backend.integration_history_retirement` marker with evidence, zero rows in all three legacy tables, and no dependent views, foreign keys, or routines.
- It locks the legacy tables and drops them with `RESTRICT`, then removes the retired write-fence function with `RESTRICT`. It never uses `CASCADE`.
- Downgrade always raises a restore-from-backup `CommandError` and never recreates legacy tables.
- Updated `scripts/retire_http_exchange_legacy.cleanup(..., apply=True)` to write or replace the retirement evidence marker after successful zero-row cleanup so the documented cleanup-then-upgrade sequence can reach the migration.
- Added focused PostgreSQL migration tests for missing marker, non-empty refusal, dependency refusal, successful drop, and downgrade refusal. Existing retirement downgrade tests were preserved.

## Verification

- `uv run pytest tests/migrations/test_integration_history_retirement.py -q` — 3 passed, 4 skipped. PostgreSQL cases skip because `TEST_HISTORY_MIGRATION_DATABASE_URL` is not configured here.
- `uv run ruff check migrations/versions/2026-12-08_retire_legacy_integration_history.py scripts/retire_http_exchange_legacy.py tests/migrations/test_integration_history_retirement.py` — passed.
- `git diff --check` — passed.
- `uv run alembic check` could not run because this workspace has no `DATABASE_URL`, `REDIS_URL`, or `JWT_SECRET_KEY` environment values.

## Scope note

The migration is intentionally PostgreSQL-only. The legacy table dependency query reports external views, foreign keys, and routines before any drop is attempted.
