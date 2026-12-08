# Task 5 report

## Changes

- Removed `INTEGRATION_RUNTIME_AUTHORITY` from application settings.
- Normal runtime reconciliation now always uses the new integration-history authority.
- Kept `check_reconciled(..., use_runtime=...)` for migration-only callers and isolated legacy fixture coverage.
- Removed the retired setting from application configuration. Unknown environment keys remain ignored by the existing `extra="ignore"` policy.
- Removed the obsolete Compose interpolation and updated the integration-history deployment guidance.

## Verification

- `uv run pytest tests/core/test_config.py -q` — 12 passed.
- `uv run ruff check app/core/config.py app/integrations/runtime_authority.py tests/core/test_config.py` — passed.
- `git diff --check` — passed.

## Deliberate compatibility

The migration helper still accepts its explicit `use_runtime` argument because migration tests exercise both database states. Production startup no longer reads a configuration switch and always uses the runtime authority path.
