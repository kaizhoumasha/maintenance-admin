# Task 2 report

## Scope

Migrated ECS lifecycle, result ingestion, and public result readers to the runtime authority models. The runtime paths now use `EcsCommand`, `EcsSendEvidence`, and `EcsResultEvidence` directly.

## Files changed

- `app/integrations/ecs_command/lifecycle.py`
  - Removed the `enabled()` model selection.
  - Read attempt evidence from `EcsSendEvidence`.
  - Read and validate the frozen command wire from `EcsCommand.request_wire`.
  - Persist send-attempt conclusions only to `EcsSendEvidence`.
- `app/integrations/ecs_command/result.py`
  - Looked up commands only in `EcsCommand`.
  - Read duplicate result evidence only from `EcsResultEvidence`.
  - Removed legacy response/evidence record writes while preserving result digest, receipt, status, and protocol identities.
- `app/integrations/ecs_command/results.py`
  - Public command/result readers now join `EcsCommand` and `EcsResultEvidence` directly.
- `tests/integrations/ecs_command/test_runtime_only.py`
  - Added import regression coverage for retired model imports in the three ECS runtime modules.

## Verification

- `python -m compileall -q app/integrations/ecs_command/lifecycle.py app/integrations/ecs_command/result.py app/integrations/ecs_command/results.py`
  - Passed.
- `git diff --check`
  - Passed.
- `uv run pytest -q tests/integrations/ecs_command/test_flow.py tests/integrations/ecs_command/test_result.py tests/integrations/ecs_command/test_restart.py tests/integrations/ecs_command/test_status_gate.py tests/integrations/ecs_command/test_query.py`
  - `123 passed, 134 skipped, 1 warning in 3.87s`
- `uv run pytest -q tests/integrations/ecs_command`
  - `378 passed, 304 skipped, 1 warning in 4.81s`
- `uv run pytest -q tests/integrations/ecs_command/test_runtime_only.py`
  - `3 passed in 1.99s`

## Remaining concerns

- Other application modules still contain legacy integration-history references. They are outside this ECS runtime-only change and must be removed before deleting the retired model exports.
- The ECS package test runs emitted one existing SQLAlchemy connection cleanup warning on SQLite. No test failed because of it.
- PostgreSQL-specific integration coverage was not available in this worktree run.

## Commit

`505d30682e078e7b8a21b9a4e538e1fec92f2f1a`
