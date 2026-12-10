# Task 2 WMS runtime cutover report

## Scope

Completed the unfinished WMS runtime cutover in the existing working tree.

- Removed legacy `IntegrationExchange` / `IntegrationRecord` runtime branches from WMS callback snapshots, WMS request replacement gating, transport acceptance, transport callback application, transport result projections, transport registration, and reliable-message cleanup.
- Routed diagnostic callback snapshots to `WmsHttpExchange` using the runtime wire/body fields.
- Persisted transport acceptance observations through `ReliableDeliveryAttempt` and the runtime HTTP exchange observation path.
- Kept transport callback application and owner wakeups based on `TransportTask` runtime state and callback receipt identity.
- Updated focused tests to exercise the runtime-only authority and removed obsolete runtime-authority toggles.

## Validation

- `uv run ruff check` on all changed application and focused test files: passed.
- `git diff --check`: passed.
- Focused WMS, transport, request, callback, result, and reliable-task tests: **179 passed, 134 skipped**.
- Skips are environment-gated tests requiring configured PostgreSQL/Redis fixtures.

## Remaining limits

The legacy integration-history compatibility tests remain outside this runtime-only task and still describe the retired diagnostic tables. PostgreSQL migration coverage was skipped because the required test database was not configured in this environment.
