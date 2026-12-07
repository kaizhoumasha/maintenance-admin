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
