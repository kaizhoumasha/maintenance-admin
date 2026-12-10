# SMT Force-Close 清线实施设计

> 状态：已确认设计基线  
> 日期：2026-12-10

## Goal

将 SMT AUTO 与 SMT MANUAL 的 force-close 从“取消逻辑任务”扩展为“登记并异步推进旧任务清线责任”，清理旧任务在 SCAN2 的料箱业务需求和非 KT 货架物理占位，同时保持新旧任务身份、WMS 请求、RackJob、Transport、ECS、回流和 drain 的隔离。

## Current state

当前 force-close 已完成以下动作：

1. 通过权限校验和任务归属解析进入业务组件。
2. 锁定任务记录。
3. 复用或创建唯一的 `sorting.task.completion_confirm@v1`。
4. 将任务置为 `CANCELLED`。
5. 写入取消原因和审计日志。
6. 将任务级 `pending` 置为等待后续结果收口的状态。

当前尚未把以下动作纳入 force-close：

- 当前 SCAN2 料箱的 `NO_WORK` 收口和 `MOVE_FORWARD`。
- force-close 后旧任务料箱的 `NO_WORK` 收口。
- 非 KT RackJob 的在位退场。
- 非 KT 已发送 ENTER 到位后的自动退场。
- 新旧任务在 SCAN2 接收时的明确身份切换。

## Confirmed semantics

### 1. Force-close is a cleanup-intent entry point

force-close 在一个由业务方拥有的 SERIALIZABLE 事务中完成：

```text
lock WorkLine
  → lock Devices by ID
  → lock old Task
  → lock related RackJobs and RackActions by ID
  → reuse or create completion_confirm
  → register bin and rack cleanup facts
  → set Task = CANCELLED
  → commit
```

HTTP 请求只确认清线意图已持久化，不等待 WMS、ECS、Transport 或现场物理动作完成。

任务级 `pending=false` 只表示任务级业务清线已经收口。它不表示 RackJob、Transport、ECS、回流或 drain 已完成。

### 2. SCAN2 bin cleanup

#### Existing bins

当前已经位于 SCAN2 或已创建 BIN_Roller 记录的料箱继续使用原 `task_id`。

AUTO：

- 按业务方向使用现有 `putaway.work_plan@v1` 或 `outbound.bin.work_plan@v1`。
- WMS 返回 `NO_WORK`。
- 复用现有 SCAN2 release 记录。
- 通过现有 `release_scan2()` 创建 ECS `MOVE_FORWARD`。

MANUAL：

- 使用 `manual_bin.work_admission_decide@v1`。
- WMS 返回 `NO_WORK`。
- 复用现有 SCAN2 release 记录。
- 通过现有 `release_scan2()` 创建 ECS `MOVE_FORWARD`。

约束：

- 同一个 arrival、bin work 或 admission/work-plan 不能产生第二个相同业务意图。
- 已有未决请求复用原 operation identity。
- WMS 结果必须通过公开结果读取器并按原 message、operation、operation_id 校验。
- 结果缺失、无效、超时或身份不匹配时保留 pending，不直接释放。
- MOVE_FORWARD 仍由 BIN_Roller 原有 release 流程创建和消费。

#### Later SCAN2 arrivals

force-close 后到达的料箱按以下优先级确定身份：

1. 已有 successor 逻辑任务并且已经成为当前有效任务，料箱归 successor。
2. 没有 successor，但旧任务仍有待清线料箱上下文，料箱归旧任务并请求 `NO_WORK`。
3. 没有合法任务上下文，沿现有 `NO_CONTEXT`、`NO_TASK` 或异常路径处理。

新任务不能复用旧任务的 task_id、WMS operation identity、ECS command identity、Transport identity 或料箱业务关联。

### 3. Rack cleanup

#### In-position non-KT racks

对于旧任务归属、已经在工作位的非 KT RackJob：

1. 保留原 RackJob 和 RackAction 身份。
2. 通过 RackDispatch 现有 `DEPARTURE_DECIDE` 机制向 WMS 请求退场目的地。
3. 退场决策满足现有身份、当前位置和版本校验后创建原 RackJob 链上的 `DEPART`。
4. 只有严格匹配的 submission acceptance 才能收口退场。

不能直接调用 Transport 创建脱离 RackDispatch 的搬运，也不能用 force-close 伪造货架已经离场。

#### In-flight ENTER non-KT racks

对于已经发送 ENTER、但尚未确认到位的非 KT RackJob：

1. 保留原 ENTER、Transport 和 RackAction 身份。
2. force-close 只登记清线责任。
3. 到位事实确认后，由 RackDispatch 自动进入退场决策。
4. 退场继续沿原 RackJob 身份创建 DEPART。

不能在尚未确认到位时直接生成 DEPART，也不能把 ENTER 标记为已完成。

#### Unsent actions

仅对已登记但尚未发送的动作，按现有 scoped stop/release 规则停止未发送责任。已发送动作、原始证据和结果历史必须保留。

#### KT exclusion

KT 点位不进入本次通用非 KT 清线规则，继续沿既有专用流程推进。

### 4. Logical task handoff

旧任务进入 `CANCELLED` 后释放工作线的逻辑任务槽：

- `read_current_task()` 不再将旧任务作为当前有效任务。
- successor 可以进入 `PREPARING` 或 `EXECUTING`。
- 旧任务的物理责任可以继续 pending。
- 旧任务的 RackJob 历史不作为新任务的业务级 task-slot 门禁。
- 物理资源事实仍由 RackDispatch 的原始身份和现场规则处理。

新旧任务允许出现以下状态组合：

```text
T1 = CANCELLED
T1 bins/RackJobs = pending
T2 = PREPARING or EXECUTING
T1 and T2 keep separate external identities
```

### 5. Idempotency and failure handling

- 重复 force-close 复用原 completion-confirm 和已登记清线事实。
- WMS 发送失败时事务整体回滚，任务不能进入 force-close 状态。
- WMS 返回非 `NO_WORK` 的结果按现有公开结果协议处理，不能直接 MOVE_FORWARD。
- Rack departure decision 缺失、无效或目的地冲突时保留 RackJob pending 并进入可观测 review 状态。
- 旧 Transport/ECS 结果只消费到旧身份。
- 任何 40001，包括 commit 阶段，最多以新 session 重试三次。
- 通知和异步推进遵循 `after_commit`，不在未提交事务中唤醒下游。

### 6. Files and ownership

| Area | Responsibility |
|---|---|
| `app/controllers/sorting_tasks.py` | 权限、请求、审计和业务调用 |
| `app/businesses/_components/sorting_task/` | ForceCloseRequest 和共享任务入口 |
| `app/businesses/smt_auto/task_service.py` | AUTO 任务取消、completion-confirm 和任务 pending |
| `app/businesses/smt_auto/task_flow.py` | AUTO bin/work-plan 收口 |
| `app/businesses/smt_auto/roller_ports.py` | AUTO SCAN2 任务归属 |
| `app/businesses/smt_manual/task_flow.py` | MANUAL 任务取消和任务 pending |
| `app/businesses/smt_manual/manual_bin_flow.py` | MANUAL admission 和 SCAN2 收口 |
| `app/businesses/smt_manual/roller_ports.py` | MANUAL SCAN2 任务归属 |
| `app/businesses/_components/bin_roller/` | SCAN2 release 和 MOVE_FORWARD |
| `app/businesses/_components/rack_dispatch/service.py` | RackJob 退场决策和 DEPART |
| `tests/businesses/smt_auto/` | AUTO 清线和任务交接 |
| `tests/businesses/smt_manual/` | MANUAL 清线和任务交接 |
| RackDispatch tests | 在位、在途、未发送、KT 排除和幂等 |

不新增独立 cleanup 状态机，除非现有任务、料箱和 RackJob 记录无法表达清线事实。

## Acceptance criteria

1. force-close 重试不重复创建 completion-confirm、admission、work-plan 或 departure intent。
2. 当前 SCAN2 料箱最终收到 `NO_WORK` 并沿原身份创建 `MOVE_FORWARD`。
3. force-close 后旧任务料箱收到 `NO_WORK` 并释放。
4. 新任务料箱不会归入旧任务。
5. 在位非 KT RackJob 通过 `DEPARTURE_DECIDE → DEPART` 退场。
6. 已发送但未到位的 ENTER 到位后自动进入退场。
7. 未发送动作可以停止，已发送动作身份保留。
8. KT RackJob 不进入通用清线规则。
9. 新任务可以取得逻辑任务槽。
10. 旧 RackJob、Transport、ECS、Return 和 drain 结果不改绑到新任务。
11. PostgreSQL SERIALIZABLE 并发和 40001 重试通过。
12. 普通 cancel、正常 completion、SCAN2/SCAN3/SCAN4、Rack departure 和 Transport 消费无回归。

## Out of scope

- 设备急停、PLC HOLD 或 RCS 人工控制。
- 伪造货架已到位、已离场或 Transport 已完成。
- 删除 RackJob、TransportTask、ECS、回流或 drain 历史。
- 同一工作线的逻辑多任务并行。
- 新建第二套 SCAN2、SCAN3、SCAN4、Return_batch 或 drain 状态机。

