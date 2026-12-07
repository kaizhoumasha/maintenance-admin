# Task 3 report

## Changes

- Replaced `scripts/backfill_integration_history.py` with a retired entry point. `backfill_batch` and `reconcile` raise the stable `LEGACY_HISTORY_BACKFILL_RETIRED` contract error and do not open a database or write rows. CLI invocation returns exit code 2 with the same stable error code.
- Removed `migrations/integration_history_legacy_schema_v2.py`, which contained reverse DDL for recreating retired legacy tables.
- Made `integrationhistoryauthority` and `integrationhistorycontract` downgrades unconditional refusals with explicit restore-from-backup guidance. They no longer relax constraints, recreate legacy tables, or restore old raw columns.
- Removed backfill/checkpoint tests that exercised the retired writer and added focused retirement tests.

## Verification

- `uv run pytest tests/scripts/test_retired_integration_history_backfill.py tests/migrations/test_integration_history_retirement.py -q`
- Result: `6 passed`

## Scope note

The existing `test_shared_rack_dispatch.py` migration setup still imports the retired backfill helper in isolated historical fixtures. Those fixtures belong to the pre-retirement migration path and need to move to the destructive cleanup/new-authority setup in the follow-up migration task. No production database was touched.

## Follow-up fix

- Replaced the stale `scripts.backfill_integration_history` import in
  `tests/migrations/test_shared_rack_dispatch.py` with a fixture-local seed through
  `app.integrations.history.register`. The fixture marks only the retained original
  identities as `BACKFILL`, links matching transport submissions, and then admits the
  new authority migration.
- The deleted `tests/migrations/test_integration_history.py` still needs a focused
  replacement for the old contract scenarios covering runtime evidence, cleanup
  protection, failure atomicity, maintenance fencing, unavailable response evidence,
  and adopted transport payload integrity. Existing runtime-authority and retirement
  suites cover overlapping migration behavior, but the exact six scenarios were not
  restored in this follow-up.

## Follow-up verification

- `python -m py_compile tests/migrations/test_shared_rack_dispatch.py` passed.
- `uv run ruff check tests/migrations/test_shared_rack_dispatch.py` passed.
- `uv run pytest tests/migrations/test_shared_rack_dispatch.py --collect-only` collected 45 tests.
- Configured PostgreSQL migration execution was unavailable in this workspace, so the
  new fixture seed was not exercised against a live migration database.

## Safety-test replacement

- Added focused new-authority coverage for runtime evidence retention, cleanup ownership
  protection, projection failure atomicity, unavailable response attempt evidence, and
  adopted Transport payload preservation in `tests/reliable/test_integration_history_runtime_safety.py`.
- Added the PostgreSQL-only maintenance writer-fence check in
  `tests/migrations/test_integration_history_runtime_safety.py`.
- Verification: `5 passed, 5 skipped` for the reliable safety tests and `1 skipped` for
  the PostgreSQL migration fence test. The skips are expected because this environment
  has no configured `TEST_HISTORY_MIGRATION_DATABASE_URL`.
