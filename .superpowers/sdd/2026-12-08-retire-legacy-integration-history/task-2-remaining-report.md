# Task 2 remaining runtime cutover report

## Completed

- `app/services/http_exchange_diagnostics.py` now reads WMS protocol state from `ReliableMessage.protocol`, callback state from `CallbackReceipt`, and ECS state from `EcsCommand` without `enabled()` branching or retired integration-history imports.
- `app/integrations/ecs_command/dev.py` now reads command rows from `EcsCommand` directly and no longer imports `IntegrationExchange` or `enabled()`.
- `tests/integrations/ecs_command/test_runtime_only.py` covers both changed runtime modules in the retired-model import regression check.

## Deliberately left out

- `app/tasks/callback_tasks.py` remains unchanged. Its legacy diagnostic/history retention routines are still used by existing migration-era tests and callers. Removing those paths safely requires the broader retention cleanup work that is outside this focused change.
- Model exports and `app/models/integration_history.py` remain unchanged as requested.

## Verification

- `uv run pytest -q tests/integrations/ecs_command/test_runtime_only.py tests/migrations/test_http_exchange_runtime_authority.py` passed with `5 passed, 36 skipped`.
- `uv run pytest -q tests/integrations/ecs_command/test_model_create.py tests/controllers/test_dev_ecs_command.py` passed with `105 passed, 41 skipped`.
- `python -m compileall -q app/services/http_exchange_diagnostics.py app/integrations/ecs_command/dev.py tests/integrations/ecs_command/test_runtime_only.py` passed.
- `git diff --check` passed.

## Commit

`dcfc488 refactor: remove legacy runtime model selection`
