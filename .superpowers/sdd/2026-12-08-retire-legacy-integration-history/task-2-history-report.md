# Task 2 history service cutover report

## Changed

- `app/controllers/integration_history.py` now serves exchange, record, and body reads exclusively through `http_exchange_history`.
- Removed the controller's dialect and `enabled()` fallback to `integration_history_service`.
- `app/services/http_exchange_history.py` now owns its pagination, UTC normalization, validation, and record-field definitions. It no longer imports `integration_history_service` transitively.
- Extended the runtime import regression test to cover the HTTP history service and controller, and to fail if the retired history service is loaded.

The legacy ORM exports remain in `app/models/__init__.py` for the remaining runtime writers that are being cut over separately. This commit does not delete those exports.

## Verification

- `uv run ruff check app/controllers/integration_history.py app/services/http_exchange_history.py tests/integrations/ecs_command/test_runtime_only.py` passed.
- `python -m compileall -q app/controllers/integration_history.py app/services/http_exchange_history.py tests/integrations/ecs_command/test_runtime_only.py` passed.
- `git diff --check` passed.
- `uv run pytest -q tests/integrations/ecs_command/test_runtime_only.py` passed with `7 passed`.

`tests/controllers/test_integration_history.py` was run and stopped at the existing legacy-table fixture case. The updated controller correctly uses the new HTTP projection, while that test still seeds `IntegrationExchange` and its SQLite fixture does not create `integration_exchange_summary`. The legacy fixture suite needs the broader test migration before it can pass against the retired runtime path.
