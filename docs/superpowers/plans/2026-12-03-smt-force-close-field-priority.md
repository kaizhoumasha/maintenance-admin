# SMT AUTO / MANUAL 现场优先强制关闭 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让强制关闭后的任务级 WMS 业务收口、逻辑任务槽释放和旧异步物理责任继续推进，同时让后续任务不被旧任务业务历史阻塞。

**Architecture:** 复用现有 `completion_confirm`、`CANCELLED`、pending 扫描、RackDispatch 和 BIN_Roller。任务级 `pending` 只表示任务业务收口，RackJob/Transport/BIN_Roller 继续拥有独立物理责任。现场冲突不由 WES 伪造解决。

**Tech Stack:** Python 3.13, FastAPI, SQLAlchemy async, PostgreSQL, pytest, pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-12-03-smt-force-close-field-priority-design.md`

## Global Constraints

- 复用现有 WMS `sorting.task.completion_confirm@v1`，不新增第二套 WMS 收口协议。
- 逻辑任务仍按工作线串行，旧任务已下发的 AGV/CTU/Transport/ECS/回流责任异步继续。
- `sorting_task.pending=false` 不等待 RackJob、Return_batch、drain 或 Transport 清场。
- 新旧任务身份必须独立，迟到结果不得改绑后续任务。
- 不删除旧任务 RackJob、RackAction、TransportTask、ECS 或回流历史。
- PostgreSQL 事务使用现有工作线、RackJob、Action 锁序和 40001 重试约定。

## Files and responsibilities

| 文件 | 计划责任 |
|---|---|
| `app/businesses/smt_manual/task_flow.py` | 修正取消任务收到 WMS `COMPLETED` 后的任务级 pending 收口 |
| `app/businesses/smt_auto/task_service.py` / `task_flow.py` | 对齐 AUTO 强制关闭和 completion-confirm 终态语义 |
| `app/businesses/smt_manual/service.py` | 保持取消任务 pending 扫描只处理任务级未决责任 |
| `app/businesses/_components/rack_dispatch/service.py` | 让旧 RackJob 物理责任与逻辑任务槽分离 |
| `app/businesses/_components/bin_roller/rack_flow.py` | 继续推进旧 RACK_CYCLE，不依赖新任务业务历史 |
| `app/businesses/_components/bin_roller/return_flow.py` | 保持旧 Return_batch/drain 异步推进 |
| `tests/businesses/smt_manual/test_pending.py` | 任务 pending 清零、RackJob pending 保留 |
| `tests/businesses/smt_auto/` | AUTO 强制关闭和后续任务准入回归 |
| `tests/businesses/smt_manual/` | MANUAL 强制关闭、回流和逻辑槽回归 |

### Task 1: Lock the task-level closure contract

**Files:**
- Modify: `app/businesses/smt_manual/task_flow.py:780-845`
- Modify: `app/businesses/smt_auto/task_flow.py:830-878`
- Test: `tests/businesses/smt_manual/test_pending.py`
- Test: `tests/businesses/smt_auto/test_completion.py`

**Interfaces:**
- Consumes: existing `CompletionConfirm`, `CompletionDecision`, `TaskRepository.save_task`.
- Produces: cancelled task receives terminal WMS completion and sets only `sorting_task.pending=False`.

- [x] **Step 1: Add the MANUAL regression test**

Extend `test_force_closed_task_clears_task_pending_after_completion_confirm` so the fixture has an active RackJob and asserts both facts:

```python
assert task["status"] == "CANCELLED"
assert task["pending"] is False
assert (await flow.rows("rack"))[0]["pending"] is True
```

- [x] **Step 2: Run the focused test**

Run:

```bash
uv run pytest tests/businesses/smt_manual/test_pending.py -k force_closed_task_clears_task_pending_after_completion_confirm -q
```

Expected: the PostgreSQL test runs when `TEST_DATABASE_URL` is configured. Without it, pytest reports the existing PostgreSQL skip.

- [x] **Step 3: Implement the minimal MANUAL transition**

In `SmtManualTaskFlow.advance_task`, after the completion decision is validated and before the normal `COMPLETED` branch, use:

```python
if cancelled and decision.result == "COMPLETED":
    await self.repository.save_task(session, task_id, pending=False)
```

Do not call RackDispatch close, delete RackJob rows, or change BIN_Roller pending rows in this branch.

- [x] **Step 4: Add the AUTO parity test**

Use the existing AUTO completion fixture to assert a cancelled task with a terminal `COMPLETED` completion result remains `CANCELLED` while its task-level pending becomes false. Keep any existing plate, RackJob, and Transport pending assertions unchanged.

- [x] **Step 5: Run both focused tests**

Run:

```bash
uv run pytest tests/businesses/smt_manual/test_pending.py tests/businesses/smt_auto/test_completion.py -k "force_close or cancelled" -q
```

Expected: no failure. PostgreSQL-only cases require the repository’s disposable `TEST_DATABASE_URL`.

- [ ] **Step 6: Commit**

```bash
git add app/businesses/smt_manual/task_flow.py app/businesses/smt_auto/task_flow.py tests/businesses/smt_manual/test_pending.py tests/businesses/smt_auto/test_completion.py
git commit -m "fix: close cancelled task pending after WMS completion"
```

### Task 2: Separate logical task-slot release from physical responsibility

**Files:**
- Verify: `app/businesses/smt_manual/service.py:76-107`
- Verify: `app/businesses/smt_auto/service.py:152-159`
- Inspect: `app/businesses/smt_manual/roller_ports.py`, `app/businesses/smt_auto/roller_ports.py`
- Test: `tests/businesses/smt_manual/test_pending.py`
- Test: `tests/businesses/smt_auto/test_task_service.py`

**Interfaces:**
- Consumes: task owner status and existing pending snapshots.
- Produces: cancelled task no longer occupies the logical task candidate, while old RackJob/BIN_Roller records remain independently scannable.

- [x] **Step 1: Verify the existing successor-task coverage**

Use the existing two-task/two-workline fixtures to verify that a cancelled predecessor with `RackJob.pending=True` does not prevent a successor task from becoming the current logical task when the predecessor has no new task-level WMS request.

The assertion must distinguish logical task selection from physical RackJob state:

```python
assert successor.status in {"PREPARING", "EXECUTING"}
assert predecessor_rack.pending is True
```

- [x] **Step 2: Run it and capture the current failure**

Run the exact focused test with `-q`. Expected failure must identify the task-slot or current-task predicate that still treats the old cancelled task as the current logical task.

- [x] **Step 3: Adjust only the logical-task candidate query**

  Update the failing query at the exact predicate identified in Step 2. Keep `CANCELLED` in task-level pending scans only when its own completion/prepare/manual request is still unresolved. Do not remove RackJob or BIN_Roller candidates from their own pending queries. Do not add a global “ignore old RackJob” flag.

- [x] **Step 4: Run the successor and old-responsibility tests**

Run:

```bash
uv run pytest tests/businesses/smt_manual/test_pending.py tests/businesses/smt_manual/test_two_worklines.py tests/businesses/smt_auto/test_task_service.py -q
```

Expected: successor task can advance, old asynchronous responsibilities remain discoverable.

- [ ] **Step 5: Commit**

```bash
git add app/businesses/smt_manual/service.py app/businesses/smt_auto/service.py app/businesses/smt_manual/roller_ports.py app/businesses/smt_auto/roller_ports.py tests/businesses/smt_manual/test_pending.py tests/businesses/smt_manual/test_two_worklines.py tests/businesses/smt_auto/test_pending.py
git commit -m "fix: release logical task slot after force close"
```

### Task 3: Preserve old asynchronous flows while new task starts

**Files:**
- Inspect/modify: `app/businesses/_components/bin_roller/rack_flow.py`
- Inspect/modify: `app/businesses/_components/bin_roller/return_flow.py`
- Inspect/modify: `app/businesses/_components/bin_roller/scan_flow.py`
- Inspect/modify only when a regression fails: `app/businesses/_components/rack_dispatch/service.py`
- Test: `tests/businesses/smt_manual/test_recovery.py`
- Test: `tests/businesses/smt_manual/test_completion_recovery.py`
- Test: `tests/businesses/rack_dispatch/test_field_priority.py`

**Interfaces:**
- Consumes: original `scope_id`, `RackJob`, `RackAction`, Transport result readers, and BIN_Roller pending entries.
- Produces: old task’s `RACK_CYCLE`, `SCAN3 → SCAN4`, `Return_batch`, and `drain` continue under the old identity after successor task admission.

The field-priority rule is implemented at RackDispatch entry admission: a task-owned new job ignores physical responsibility from another task while still retaining same-task checks and taskless drain checks. Position-conflict evidence queries receive the same `ignore_task_id` filter.

- [x] **Step 1: Verify the existing interleaving coverage**

Use the existing recovery and rack-cancellation fixtures to verify a cancelled predecessor with an applied ENTER and an open RackJob can still be advanced without rewriting records to a successor task.

- [x] **Step 2: Run the test to identify any task-state gate**

Run the focused recovery test. Expected failures must be a real `CANCELLED` gate in the old physical flow, not a generic fixture failure.

- [x] **Step 3: Apply the field-priority admission filter**

In `RackDispatch._entry_available`, skip other task-owned RackJobs when evaluating a new task-owned job. In `RackDispatch._position_conflict`, when `ignore_task_id` is supplied, retain taskless facts and the same task while excluding other task IDs. Do not remove original-result validation, Transport identity checks, or position facts.

- [x] **Step 4: Run the recovery subset**

```bash
uv run pytest tests/businesses/smt_manual/test_recovery.py tests/businesses/smt_manual/test_completion_recovery.py tests/businesses/smt_manual/test_rack_cancellation.py -q
```

Expected: old physical responsibility continues, new task identity remains isolated.

The focused field-priority regression is:

```bash
uv run pytest tests/businesses/rack_dispatch/test_field_priority.py -q
```

- [ ] **Step 5: Commit**

```bash
git add app/businesses/_components/bin_roller/rack_flow.py app/businesses/_components/bin_roller/return_flow.py app/businesses/_components/bin_roller/scan_flow.py app/businesses/_components/rack_dispatch/service.py tests/businesses/smt_manual/test_recovery.py tests/businesses/smt_manual/test_completion_recovery.py tests/businesses/smt_manual/test_rack_cancellation.py
git commit -m "fix: preserve cancelled task physical recovery"
```

### Task 4: Field-priority maintenance handoff and deployment verification

**Files:**
- Inspect: `app/controllers/maintenance.py`, `app/services/`
- Test: `tests/businesses/smt_manual/`
- Documentation: `docs/integrations/manual-picking-api.md`, `docs/integrations/workline-bin-return-api.md`

**Interfaces:**
- Consumes: existing RackDispatch closure basis and audit logging patterns.
- Produces: a reviewable maintenance procedure for manually returned racks, preserving original evidence and avoiding direct row deletion.

- [x] **Step 1: Confirm whether a public maintenance handoff endpoint already exists**

Search `app/controllers/maintenance.py`, `app/services/`, and the RackDispatch service for an existing endpoint or service that records manual rack handoff. Record the search result in the implementation notes. Do not invent a new endpoint without an approved API requirement.

- [x] **Step 2: Add the contract regression or documentation rule**

Document that `sorting_task.pending=false` may coexist with `RackJob.pending=true`, while manual storage handoff remains an external field procedure and preserves original Transport and WMS identities.

- [x] **Step 3: Run lint and focused tests**

```bash
uv run ruff check app tests
uv run ruff format --check app tests
uv run pytest tests/businesses/smt_manual/test_pending.py tests/businesses/smt_manual/test_recovery.py -q
```

- [ ] **Step 4: Commit the documentation or existing-entrypoint change**

```bash
git add app/controllers/maintenance.py app/services docs/integrations/manual-picking-api.md docs/integrations/workline-bin-return-api.md tests/businesses/smt_manual
git commit -m "docs: define field-priority rack handoff"
```

## Dependency graph

```text
Task 1: task-level pending semantics
    ↓
Task 2: logical task-slot release
    ↓
Task 3: old asynchronous physical recovery
    ↓
Task 4: maintenance handoff and deployment verification
```

Do not start Task 3 until Task 2 proves the successor task can enter without deleting or rewriting the predecessor’s RackJob. Task 4 depends on the final ownership boundaries from Tasks 1–3.

## Verification checklist

- `sorting_task.pending=false` after cancelled task’s terminal `completion_confirm` is consumed.
- RackJob pending remains independent.
- Successor task can become the current logical task.
- Old RCS/AGV/CTU/Transport/ECS/Return/drain identities remain unchanged.
- `NO_BATCH` and `NO_WORK` remain WMS-owned new-demand closure results.
- No test or implementation deletes old physical history.
- PostgreSQL-specific tests run with a disposable `TEST_DATABASE_URL` before claiming completion.
