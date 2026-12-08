# SMT AUTO 自动化工作流闭环实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让所有 SMT AUTO inbound 任务可靠消费 WMS/ECS 结果，独立完成盘片、料箱和来源架收口，并在多来源架场景下继续自动化流程。

**Architecture:** 复用现有 Integration History、WmsRequests、EcsCommands、SMT AUTO progression、BIN_Roller 和 RackDispatch。新增结果唤醒与阶段诊断，修正 plate/bin/rack 的业务边界，不新增跨业务调度器或影子身份。

**Tech Stack:** Python 3.13、FastAPI、SQLAlchemy async、Celery、PostgreSQL、pytest、pytest-asyncio。

**Spec:** `docs/superpowers/specs/2026-12-08-smt-auto-inbound-closed-loop-recovery-design.md`

## Global Constraints

- 保持原 task、plate、bin、WMS operation/message、ECS command/result、RackJob/Action identity。
- ECS ACK 不得当作设备 Result。
- 业务消费必须通过公开 result reader 和现有事务入口。
- 重复通知、重复 response、重复 Result 必须幂等。
- 不直接 SQL 伪造成功状态。
- 修改后运行受影响测试、Ruff、format check 和 diff check。

### Task 1: WMS response 唤醒与 decision round 消费

**Files:**
- Modify: `app/tasks/business_tasks.py`
- Modify: 现有 WMS response settlement / after-commit 发布入口，先用 `rg` 定位实际模块
- Modify: `app/businesses/smt_auto/service.py`
- Test: `tests/businesses/smt_auto/` 相关 wakeup 测试

- [x] 写测试证明 response 已在 reliable/history 中存在但通知丢失时，operation 精确唤醒能消费 decision round。
- [x] 写测试证明重复 operation notification 不创建重复 round 或重复后续 intent。
- [x] 运行目标测试确认先失败。
- [x] 让 response commit 后发布 `business_code`, `operation`, `operation_id`, `notified_at_ms`。
- [x] 让 SMT AUTO progression 通过 `WmsRequests.get_result` 校验并原子更新 round。
- [x] 运行目标测试确认通过。

### Task 2: ECS Result 消费与阶段诊断

**Files:**
- Modify: `app/businesses/smt_auto/_execution_facts.py`
- Modify: `app/businesses/smt_auto/inbound.py`
- Modify: `app/businesses/smt_auto/service.py`
- Test: `tests/businesses/smt_auto/test_inbound.py`、相关 ECS result 测试

- [ ] 写测试覆盖 ACK-only、有效 `PUT_FINISHED`、重复 Result、身份不匹配。
- [ ] 运行目标测试确认先失败。
- [ ] 统一通过 command owner/call key/command code 读取 effective Result。
- [ ] 在 plate 消费 Result 时写入 snapshot/ref/consumed timestamp。
- [ ] 为阻塞返回结构化 stage/reason。
- [ ] 运行目标测试确认通过。

### Task 3: movement report 与料箱释放

**Files:**
- Modify: `app/businesses/smt_auto/inbound.py`
- Modify: `app/businesses/_components/bin_roller/` 仅在需要公开既有 release 入口时
- Test: `tests/businesses/smt_auto/test_inbound.py`
- Test: `tests/businesses/bin_roller/` 相关 release 测试

- [ ] 写测试证明 `PUT_FINISHED` 后生成唯一 movement report。
- [ ] 写测试证明缺少 `next_source_action` 不阻止当前盘和料箱释放。
- [ ] 运行目标测试确认先失败。
- [ ] 让 report 只使用原 plate/source/barcode/target identity。
- [ ] report 接纳后调用既有 BIN_Roller release 流程。
- [ ] report 未决时保持 pending 且不重复发送。
- [ ] 运行目标测试确认通过。

### Task 4: source rack exhaustion、departure 和下一来源架

**Files:**
- Modify: `app/businesses/smt_auto/inbound.py`
- Modify: `app/businesses/smt_auto/work_plans.py`
- Modify: `app/businesses/smt_auto/rack_ports.py`
- Test: `tests/businesses/smt_auto/test_rack_ports.py`
- Test: `tests/businesses/smt_auto/test_inbound.py`

- [ ] 写测试证明 `source_rack_exhausted=true` 会触发 source clear/departure，而不跳过当前盘 report/release。
- [x] 写测试证明没有 `next_source_action` 时从同一 task 的有效 source members 选择下一架。
- [ ] 运行目标测试确认先失败。
- [ ] 实现 departure decision 的幂等登记和原 RackDispatch 身份复用。
- [ ] 实现下一来源架候选校验，禁止跨 task/跨 workline 接入。
- [ ] 运行目标测试确认通过。

### Task 5: 恢复工具与系统性回归

**Files:**
- Create: `scripts/recover_smt_auto_inbound.py`
- Modify: `docs/superpowers/specs/2026-12-08-smt-auto-inbound-closed-loop-recovery-design.md`
- Test: `tests/scripts/test_recover_smt_auto_inbound.py`
- Test: `tests/businesses/smt_auto/` workflow integration tests

- [ ] 写测试证明恢复工具只处理单 task、校验 identity、不会直接写成功字段。
- [ ] 运行目标测试确认先失败。
- [ ] 实现恢复工具调用业务服务，不直接 UPDATE 业务成功字段。
- [ ] 增加单架、多盘、双架、乱序结果、通知丢失、worker 重启和 force-close 回归场景。
- [ ] 运行受影响全套测试、Ruff、format check、diff check。
- [ ] 记录联调部署和新任务验收步骤。

## Verification

- `uv run pytest tests/businesses/smt_auto tests/businesses/bin_roller tests/scripts/test_recover_smt_auto_inbound.py -q`
- `uv run ruff check .`
- `uv run ruff format --check .`
- `git diff --check`
- 配置独立 PostgreSQL/Redis 后运行相关 PostgreSQL concurrency tests。
