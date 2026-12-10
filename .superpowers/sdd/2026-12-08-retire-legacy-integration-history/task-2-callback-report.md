# Task 2 callback task cutover

## Changed

- Removed `IntegrationExchange`, `IntegrationRecord`, `IntegrationReference`, and `enabled()` runtime branches from `app/tasks/callback_tasks.py`.
- Kept `run_cleanup`, `run_history_cleanup`, and `run_receipt_cleanup` public names. The first two delegate to runtime HTTP exchange cleanup. Receipt cleanup uses `CallbackReceipt` and `RuntimeRetentionHold` only.
- Kept business-owner retention protection through runtime hold references and existing business retention readers.
- Made `cleanup_exchanges` return its deletion count so callback cleanup entry points report work performed.
- Reworked callback task tests to assert runtime receipt retention and absence of legacy-history dependency.

## Verification

- `uv run ruff check app/tasks/callback_tasks.py app/integrations/http_exchanges.py tests/tasks/test_callback_tasks.py`
- `uv run pytest tests/tasks/test_callback_tasks.py tests/tasks/test_reliable_tasks.py -q`
- Result: 8 passed, 1 skipped.

## Known gap

The broader integration-history retention suite still exercises retired three-table fixtures and was not migrated in this task. The focused callback and reliable task suites pass against the runtime path.
