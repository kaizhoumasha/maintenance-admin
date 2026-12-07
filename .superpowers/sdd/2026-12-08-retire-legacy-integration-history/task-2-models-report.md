# Task 2 model export and import report

## Completed

- Moved `JSON_VALUE` and `RECEIPT_SEQUENCE` from `app.models.integration_history` to `app.models.integration_runtime`.
- Moved the SQLite `_integration_receipt_sequence` create/drop listeners to `CallbackReceipt`, so receipt tests no longer need the retired exchange table module for runtime metadata.
- Updated `app.integrations.callback_receipts` and `tests.helpers` to import the sequence from `integration_runtime`.
- Added `tests/architecture/test_contract_imports.py::test_runtime_model_import_does_not_load_retired_history_models`. It checks that importing `app.models` exposes none of the three retired classes and does not load `app.models.integration_history` transitively.

## Remaining references

Runtime imports still exist in `app.integrations.history`, `app.integrations.wms_callback.snapshots`, and `app.services.integration_history_service`. The WMS path migration and the remaining history service migration must remove those references before deleting the three exports from `app.models.__init__` or deleting `app.models.integration_history`.

Alembic migration modules use `migrations.integration_history_*` helpers and do not import `app.models.integration_history`. `migrations.env` imports `Base` from `app.models`, so removing the legacy exports will keep migration metadata independent of the retired model module.

## Verification

- `uv run ruff check app/models/integration_runtime.py app/integrations/callback_receipts.py tests/architecture/test_contract_imports.py` passed.
- `uv run pytest tests/integrations/ecs_callback/test_receiver.py -q` passed with 37 passed and 36 skipped.
- The new import regression test currently fails on the existing exports. It is expected to pass after the remaining runtime references are migrated and the exports are removed.

Commit: `5575081 refactor: isolate runtime receipt model metadata`
