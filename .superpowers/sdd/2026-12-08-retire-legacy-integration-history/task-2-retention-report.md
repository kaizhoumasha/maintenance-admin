# Task 2 callback retention follow-up

## Changed

- Updated `callback.cleanup_snapshots` to use `INTEGRATION_HISTORY_RETENTION_DAYS` when invoking the runtime HTTP cleanup.
- The default 90-day history window now governs new `ReliableDeliveryAttempt` and HTTP projection evidence. The retired 7-day callback snapshot setting is no longer passed to runtime evidence cleanup.
- `callback.cleanup_receipts` already uses `RELIABLE_RETENTION_DAYS` for receipt eligibility and `INTEGRATION_HISTORY_RETENTION_DAYS` for HTTP history cleanup, so no additional change was needed there.

## Verification

- `uv run pytest tests/tasks/test_callback_tasks.py -q` — 6 passed.
- `uv run ruff check app/tasks/callback_tasks.py tests/tasks/test_callback_tasks.py` — passed.
- `git diff --check` — passed.

## Scope note

The regression test locks the Celery caller to the 90-day setting. Broader integration-history retention suites still contain retired legacy-history fixtures and were not migrated in this follow-up.
