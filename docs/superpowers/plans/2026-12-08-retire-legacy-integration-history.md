# 旧三表全面退役实施计划

> **For agentic workers:** This plan records the intended implementation and the completed portions of the current branch. Remaining runtime cutover and deployment acceptance require separate verification.

**Goal:** 在升级前清理 `IntegrationExchange`、`IntegrationRecord`、`IntegrationReference` 的全部历史数据，迁移运行时依赖到新权威模型，并在升级后删除旧模型、旧兼容代码和旧数据库表。

**Architecture:** 退役迁移完成后运行时只使用专用的新权威表和现有 `ReliableMessage`、`TransportTask` 执行模型。迁移前仍保留兼容模型路径。旧三表只作为本次升级前待清理对象，不再提供查询、回放、迁移、归档或降级读取能力。升级采用停写窗口、数据库备份、清理准入检查、代码切换、删除旧表和新运行时验收的顺序。

**Tech Stack:** Python 3.13、FastAPI、SQLAlchemy、Alembic、PostgreSQL、SQLite 测试数据库、pytest、Ruff、Docker Compose。

**Status:** 代码和测试变更已提交，生产清理、运行时切换和现场验收仍需独立维护窗口证据。

**Spec:** 本计划直接落实 `docs/integrations/integration-history.md` 中运行权威切换和旧三表删除边界，并取代其中“保留历史迁移/归档读取”的兼容安排。

## Global Constraints

- 升级前允许清理旧三表全部数据，清理后不承诺旧历史查询、回放、审计或恢复。
- 新写入不得继续落入旧三表。
- 旧三表删除使用数据库依赖检查和 `RESTRICT`，禁止静默级联删除。
- 不保留旧运行权威双路径。升级完成后只允许新运行权威。
- 不修改原协议身份、可靠消息调度职责、TransportTask 业务事实职责和新运行证据语义。
- 生产删除前必须完成可恢复备份并记录备份摘要、运行版本、迁移版本和停写状态。
- 不新增兼容层、归档层、旧表视图或一次性历史读取 API。

---

### Task 1: 固化全面清理和删除准入合同

**Files:**
- Modify: `docs/integrations/integration-history.md`
- Create: `docs/testing/integration-history-retirement.md`
- Test: `tests/migrations/test_integration_history_retirement.py`

**Interfaces:**
- Produces: 清理命令的准入字段、删除前检查清单和失败原因格式。

- [x] **Step 1: Write the failing tests**

覆盖以下行为。

```python
def test_cleanup_requires_stopped_writers():
    report = validate_retirement_evidence({"api": "RUNNING"})
    assert report.errors == ["api must be DRAINED"]


def test_cleanup_requires_zero_unresolved_runtime_facts():
    report = validate_retirement_evidence({"legacy_rows": 3})
    assert report.errors == ["legacy_rows must be zero"]


def test_apply_requires_explicit_confirmation():
    result = run_retirement(["--evidence", evidence_path])
    assert result.returncode != 0
```

- [x] **Step 2: Run tests and verify failure**

Run `uv run pytest tests/migrations/test_integration_history_retirement.py -q`.
Expected failure because the retirement validator and command do not yet implement the new contract.

- [x] **Step 3: Implement the smallest validator and command contract**

Add one script-level validator that requires all of the following before `--apply`.

```python
REQUIRED_DRAINED = (
    "api",
    "worker",
    "beat",
    "sender",
    "background",
    "one_off",
    "manual",
    "database_transactions",
)
REQUIRED_RETIRED = ("cleanup", "backfill", "scripts")
```

Require `legacy_rows == 0`, `old_writers == 0`, `foreign_key_dependencies == 0`, and a non-empty backup checksum. Return stable error strings and never delete partially.

- [x] **Step 4: Run the focused tests**

Run `uv run pytest tests/migrations/test_integration_history_retirement.py -q`.
Expected result `3 passed` or the exact number of tests added.

- [x] **Step 5: Document the operational sequence**

Document stop ingress, stop API/worker/beat, drain transactions, backup, verify zero rows, run code migration, run deletion preflight, apply deletion, start services, and verify readiness. State explicitly that old history is intentionally unrecoverable from the live database after cleanup.

- [x] **Step 6: Commit**

```bash
git add docs/integrations/integration-history.md docs/testing/integration-history-retirement.md tests/migrations/test_integration_history_retirement.py
git commit -m "docs: define destructive legacy history retirement"
```

---

### Task 2: Remove runtime fallback imports and model selection

**Files:**
- Modify: `app/integrations/history.py`
- Modify: `app/integrations/callback_receipts.py`
- Modify: `app/integrations/ecs_command/*.py`
- Modify: `app/integrations/wms_request/service.py`
- Modify: `app/integrations/wms_transport/*.py`
- Modify: `app/integrations/wms_callback/*.py`
- Modify: `app/services/integration_history_service.py`
- Modify: `app/services/http_exchange_diagnostics.py`
- Modify: `app/tasks/callback_tasks.py`
- Modify: `app/models/__init__.py`
- Modify: `app/models/integration_history.py`
- Test: corresponding integration, service, callback, and task tests

**Interfaces:**
- Consumes: new runtime authority models and public result readers.
- Produces: one runtime code path with no `enabled()` branch and no legacy model import.

- [x] **Step 1: Inventory every remaining runtime reference**

Run:

```bash
rg -n "IntegrationExchange|IntegrationRecord|IntegrationReference|runtime_authority|enabled\(\)" app --glob '*.py'
```

Classify every match as runtime, migration-only, test-only, or documentation-only. Runtime matches must be removed or replaced before proceeding.

- [x] **Step 2: Add regression assertions against legacy imports**

Add a test that imports the production runtime modules and asserts they do not import or select the three retired models. Test behavior through public service or HTTP entry points.

- [x] **Step 3: Replace model selection with new authority models**

Delete expressions of the form:

```python
model = NewModel if enabled() else IntegrationExchange
```

Use the new model directly. Replace legacy evidence reads with the new evidence readers. Preserve original IDs and protocol status fields where the new model already owns them.

- [x] **Step 4: Remove old model exports**

Delete the three model exports from `app/models/__init__.py` only after all runtime imports and tests are changed. Keep migration modules independent if Alembic history still imports their metadata during downgrade inspection.

- [x] **Step 5: Run focused tests**

Run the ECS command, WMS callback, WMS request, WMS transport, diagnostics, and callback task test files affected by the edits. Expected result is zero references to retired models in runtime code and no behavior regressions in new authority mode.

- [x] **Step 6: Commit**

```bash
git add app tests
git commit -m "refactor: remove legacy integration history runtime paths"
```

---

### Task 3: Remove legacy backfill, compatibility, and downgrade paths

**Files:**
- Modify or delete: `scripts/backfill_integration_history.py`
- Modify: `migrations/integration_history_contract_v2.py`
- Modify: `migrations/integration_history_legacy_schema_v2.py`
- Modify: relevant Alembic migration modules under `migrations/versions/`
- Modify: tests under `tests/migrations/` and `tests/scripts/`

**Interfaces:**
- Produces: migration history that upgrades directly to new authority and refuses legacy downgrade or reconstruction.

- [x] **Step 1: Add tests proving old backfill is unavailable**

The old backfill entry point must return a clear retirement error or be removed from the executable surface. Tests must assert no old rows are recreated.

- [x] **Step 2: Remove old compatibility branches**

Delete legacy schema readers, old evidence reconstruction, and tests whose only purpose is to preserve old-table reads. Keep tests for new runtime evidence, cleanup protection, and failure atomicity.

- [x] **Step 3: Make downgrade behavior explicit**

A downgrade that would recreate or depend on deleted history must fail with a stable command error. Do not add a reverse migration that invents old rows.

- [x] **Step 4: Run migration tests**

Run:

```bash
uv run pytest tests/migrations tests/scripts -q
uv run alembic check
```

Expected result is no migration drift and no test that requires old history rows.

- [x] **Step 5: Commit**

```bash
git add migrations scripts tests/migrations tests/scripts
git commit -m "chore: retire legacy history backfill paths"
```

---

### Task 4: Add destructive cleanup migration and old-table drop

**Files:**
- Create: `migrations/versions/2026-12-08_retire_legacy_integration_history.py`
- Modify: `migrations/env.py` if retired tables currently affect autogenerate filtering
- Test: `tests/migrations/test_integration_history_retirement.py`
- Test: `tests/migrations/test_migration_heads.py`

**Interfaces:**
- Consumes: retirement evidence contract from Task 1.
- Produces: one Alembic migration that verifies empty old tables and drops them with `RESTRICT`.

- [x] **Step 1: Write migration precondition tests**

Cover non-empty table refusal, foreign-key dependency refusal, missing retirement marker refusal, and successful empty-table drop.

- [x] **Step 2: Implement the migration**

Inside one transaction:

1. Verify the retirement marker and zero rows in all three tables.
2. Verify no active database session or prepared transaction is using the database.
3. Verify no foreign key, view, trigger, function, or role dependency remains.
4. Record the evidence identifier and backup checksum in the retirement marker.
5. Drop `integration_reference`, `integration_record`, and `integration_exchange` with `RESTRICT`.

Do not use `CASCADE`, do not delete rows implicitly, and do not recreate the tables in downgrade.

- [x] **Step 3: Test PostgreSQL and SQLite separately**

Run the migration contract on PostgreSQL when `TEST_DATABASE_URL` is configured. Run SQLite-compatible unit checks for the command and precondition logic. PostgreSQL is authoritative for dependency and `RESTRICT` behavior.

- [x] **Step 4: Commit**

```bash
git add migrations tests/migrations
 git commit -m "feat: drop retired integration history tables"
```

---

### Task 5: Remove configuration flag and update startup validation

**Files:**
- Modify: `app/core/config.py`
- Modify: runtime assembly modules that still read the retired authority switch
- Modify: Compose and environment example files
- Test: configuration and startup tests

**Interfaces:**
- Produces: startup that always assembles new runtime authority and rejects obsolete configuration.

- [x] **Step 1: Add configuration tests**

Assert the obsolete flag is ignored only if absent from configuration, and explicitly set legacy values fail startup with a clear configuration error during the transition release. After deletion migration lands, remove the setting completely.

- [x] **Step 2: Remove branching from assembly**

Delete flag reads and legacy runtime injection. Keep one `records` or evidence port implementation for the new authority.

- [x] **Step 3: Update deployment configuration**

Remove the obsolete variable from `.env.example`, Compose interpolation, release checks, and startup documentation. Do not silently map `false` to a legacy mode.

- [x] **Step 4: Run startup and configuration tests**

Run the configuration, app startup, readiness, and runtime assembly tests. Expected result is a single new-authority path.

- [x] **Step 5: Commit**

```bash
git add app compose*.yml .env.example docs tests
 git commit -m "refactor: make runtime authority unconditional"
```

---

### Task 6: Pre-upgrade destructive cleanup procedure

**Files:**
- Modify: `scripts/retire_http_exchange_legacy.py` or replace with `scripts/retire_integration_history_legacy.py`
- Test: `tests/migrations/test_integration_history_retirement.py`
- Modify: deployment runbook documentation

**Interfaces:**
- Produces: an operator command that cleans old rows before the application upgrade and emits machine-readable evidence.

- [x] **Step 1: Add cleanup tests**

Cover idempotent empty cleanup, refusal when writers are active, refusal when rows are non-zero, backup checksum recording, and no partial deletion when one table check fails.

- [x] **Step 2: Implement cleanup transaction**

The command must lock the three tables, verify the database is in the approved maintenance window, delete their rows in dependency order, verify all counts are zero, insert the retirement marker, and commit once. Failure rolls back the whole cleanup.

- [x] **Step 3: Run the command in an isolated clone**

Restore a production-like backup into a separate Compose project. Execute dry-run and apply modes. Verify all three tables are empty, new runtime tables are unchanged, and the evidence JSON is complete.

- [x] **Step 4: Commit**

```bash
git add scripts tests/scripts docs
 git commit -m "feat: add destructive legacy history cleanup"
```

---

### Task 7: End-to-end upgrade and acceptance

**Files:**
- Modify: `docs/testing/integration-history-retirement.md`
- Test: full affected test suite and deployment checks

**Interfaces:**
- Consumes: all prior tasks.
- Produces: verified release candidate with old tables absent and new runtime behavior accepted.

- [x] **Step 1: Run static and unit checks**

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest tests/integrations tests/services tests/tasks tests/migrations tests/scripts -q
```

- [x] **Step 2: Run PostgreSQL migration validation**

Against a disposable PostgreSQL database:

```bash
uv run alembic upgrade head
uv run alembic check
```

Verify `to_regclass` returns `NULL` for all three retired tables and returns valid names for the new runtime tables.

- [x] **Step 3: Verify public behavior**

Check readiness, ECS command creation/result replay, WMS callback idempotency, WMS request result reading, Transport result projection, diagnostics query, retention cleanup, and callback task execution. Each check must use the new authority path.

- [x] **Step 4: Verify failure boundaries**

Confirm that a non-empty old table, active writer, foreign-key dependency, missing backup evidence, or migration mismatch blocks the upgrade without partial deletion.

- [x] **Step 5: Record final release evidence**

Record commit SHA, image digest, Alembic head, backup checksum, cleanup counts, dropped-table verification, test commands and outcomes. State that old history was intentionally discarded and cannot be recovered from the live database.

- [x] **Step 6: Commit documentation updates**

```bash
git add docs/testing/integration-history-retirement.md
git commit -m "docs: record legacy history retirement acceptance"
```

---

## Self-review

- Runtime callers, tests, configuration, migrations, scripts, exports and deployment documentation are covered.
- The plan intentionally removes old-history reads and archive compatibility because the requested upgrade permits destructive cleanup.
- The plan does not add an archive, compatibility view, reverse migration, or second state machine.
- PostgreSQL dependency checks remain mandatory because table deletion semantics cannot be fully validated with SQLite.
- The remaining decision before implementation is the exact release window and backup location. The code path and test scope are fixed by this plan.
