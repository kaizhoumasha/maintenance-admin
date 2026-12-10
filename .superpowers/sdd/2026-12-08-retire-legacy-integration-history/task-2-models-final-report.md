# Task 2 model export and import boundary report

## Scope

- Removed `IntegrationExchange`, `IntegrationRecord`, and `IntegrationReference` from `app.models` exports.
- Kept `app.models.integration_history` available for the remaining legacy history service and `app.integrations.history` implementation, which still own compatibility paths used by ECS and business runtime callers.
- Changed those remaining callers to import the legacy models explicitly from `app.models.integration_history`.
- Moved reply-byte encoding and integrity-error imports to runtime-owned modules so importing production task contracts does not initialize the retired model module transitively.
- Deferred history module imports in WMS request and Transport outbox assembly, Transport settle, business task runtime assembly, and the reliable lifespan until those paths execute.

## Validation

- `uv run ruff check` on all changed files: passed.
- `uv run ruff format --check` on all changed files: passed.
- `uv run pytest tests/architecture/test_contract_imports.py::test_runtime_model_import_does_not_load_retired_history_models tests/integrations/ecs_command/test_runtime_only.py -q`: **8 passed**.
- `python -m compileall -q` on changed application packages: passed.
- `git diff --check`: passed.

## Remaining boundary

`app.models.integration_history` and `app.integrations.history` remain because coarse-sorting, ECS result, reliable outbox, and integration-history query paths still call their APIs. The module is no longer imported by the production task-contract bootstrap tested above, and its three classes are no longer package exports.
