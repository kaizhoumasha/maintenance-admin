# SMT AUTO / SMT MANUAL WES 侧强制关闭任务设计

> This draft is superseded by [`2026-12-03-smt-force-close-field-priority-design.md`](2026-12-03-smt-force-close-field-priority-design.md). The newer design adopts WMS-owned new-demand closure, logical task-slot handoff, asynchronous old physical responsibility, and field-priority conflict handling. Manual clearing, rack return, and handoff remain external field facts and do not imply a WES public maintenance endpoint.

## Context

WMS 可能已经强制取消 SMT 自动或人工任务，但取消回调没有到达 WES。WES 需要在保留原任务、料箱、货架、Transport、ECS 和回流事实的前提下，停止该任务继续产生新的业务意图，同时继续处理已经开始的现场责任。

当前普通 `sorting.task.cancel@v1` 不覆盖执行中的整单。`app/businesses/smt_auto/task_service.py:403-424` 只允许 `TASK` 取消发生在 `QUEUED` 或 `PREPARING` 且 `plan_revision == 0` 的任务。当前系统已有作用域投递停止和货架作用域关闭能力，但两者都不能单独表达“任务已关闭、原物理责任继续收口”。

本设计同时适用于 `smt_auto` 和 `smt_manual`，不改变普通 WMS 取消合同。

## Why this matters

- WES 运维需要处理没有回调的 WMS 强制取消，避免任务继续产生新料箱、新生产和新搬运。
- 已投入滚筒、已进入 `SCAN3 → SCAN4`、已进入 `Return_batch`、已进入 `drain`、已开始人工处理或已发送 `ENTER/ROTATE` 的对象仍然有现场责任，不能因任务状态变化而丢失。
- 后续任务应根据实际资源事实继续执行，不能被旧任务的取消状态永久阻塞，也不能接管旧任务的箱、架、Transport 或回流身份。

## Current State

| 领域 | 当前实现 | 强制关闭缺口 |
|---|---|---|
| 任务取消 | `smt_auto.task_service.AutoTaskService.accept_task_cancel` 处理 WMS `sorting.task.cancel@v1` | 不允许执行中的 AUTO 整单取消，且不能承接 WMS 回调缺失的受控补录 |
| WMS completion | `sorting.task.completion_confirm@v1` 已注册为 DECISION 请求 | 没有统一规定强制关闭后如何解释 `NO_WORK` |
| WMS inbound batch | 公共料箱回流合同支持 `READY / NO_BATCH` | 需要明确 `NO_BATCH` 只关闭新料箱批次，不关闭已存在料箱或货架物理责任 |
| 投递停止 | `app/reliable/outbox.py:214-295` 的 `stop_scope` 将未结束投递置为 `ABANDONED`，保留已发送不确定性 | 需要由强制关闭入口统一调用，并区分未发送和可能已发送 |
| Rack 调度 | `app/businesses/_components/rack_dispatch/service.py:407-436` 的 `close_scope` 将待处理 RackJob 置为 `CLOSED_BY_SCOPE` | 需要保留已发送 `ENTER/ROTATE` 的原结果、位置未知和清场责任 |
| 公共回流 | `docs/integrations/workline-bin-return-api.md:87-102` 规定 SCAN3 按实际到位事实独立接管，父任务完成或取消不清空 FIFO | 强制关闭设计必须禁止任务状态阻断 `SCAN3 → SCAN4 → Return_batch → drain` |
| SMT MANUAL | `docs/integrations/manual-picking-api.md:392-398` 规定 `manual_bin.work_admission_decide` 的 `NO_WORK` 只表示正常直通 | 需要将取消后的已进入 SCAN2 料箱与未创建的新料箱区分处理 |

## Proposed Change

新增一个 WES 侧受控的通用强制关闭能力，服务于 `smt_auto` 和 `smt_manual`。能力写入原任务的强制关闭事实，并在同一事务中停止新调度、停止未发送的新投递、关闭未开始的 RackJob 生产调度，同时登记 WMS 收口和原责任继续推进所需的 pending。

强制关闭不是设备急停，不伪造 Transport、ECS、WMS 或人工完成事实，也不把任务取消作为资源释放依据。

### 1. Public capability contract

建议提供内部服务能力：

```text
force_close_task(
    task_id,
    reason,
    source,
    operator,
    evidence,
)
```

字段约束：

- `task_id` 必须唯一匹配一条 `sorting_task`。
- `reason`、`source`、`operator` 必须非空并写入审计事实。
- `evidence` 保存 WMS 确认编号、工单号或人工确认说明，不用于替代业务结果。
- 能力只允许 `smt_auto` 或 `smt_manual` 任务。
- 重复调用必须幂等。相同关闭事实返回原结果，内容漂移返回冲突。
- 不复用 `sorting.task.cancel@v1` 的入站收据，不伪造 WMS 回调。

强制关闭事实至少包含：

```text
task_id
owner_domain
reason
source
operator
evidence
closed_at_ms
operation_id / request_id
```

实现可以复用现有任务输入和历史记录模型，但必须能够区分 WMS 原始取消回调与 WES 强制关闭。

### 2. Transaction boundary

强制关闭在一个调用方事务内按以下顺序执行：

1. 锁定 `sorting_task`。
2. 核对任务宿主、任务类型、方向和当前状态。
3. 写入强制关闭事实。
4. 将任务状态置为 `CANCELLED`。
5. 调用 `Outbox.stop_scope(ScopeRef(owner_domain, "TASK", task_id), reason)`，停止作用域内未结束的新投递。
6. 调用 `RackDispatch.close_scope`，停止作用域内未开始的货架生产调度。
7. 标记新业务调度关闭，但保留已开始料箱、回流、人工和物理责任的 pending。
8. 登记唯一的 `sorting.task.completion_confirm@v1` 待办。
9. 提交后唤醒对应宿主的 pending 扫描。

`Outbox.stop_scope` 的 `ABANDONED` 只表示 WES 停止后续投递。若原投递已经过发送门槛、可能在途或结果未知，原结果、位置事实和恢复责任必须继续保留。

### 3. WMS business closure

#### 3.1 `completion_confirm`

强制关闭后请求原任务关联的 `sorting.task.completion_confirm@v1`。

该请求只表达“WMS 不再为此任务安排新的工作”。成功 ACK 不得直接作为所有箱的终局。WES 仍按原箱和原请求消费后续结果。

#### 3.2 `bin.inbound_batch → NO_BATCH`

对已有货架上下文继续请求 `bin.inbound_batch`。WMS 返回 `NO_BATCH` 后：

- 关闭该货架的新料箱批次需求。
- 不再创建新的料箱身份。
- 不再创建新的 `SCAN2`、`WORK_PLAN` 或 `manual_bin.work_admission_decide`。
- 不再为新批次创建新的生产和搬运意图。

`NO_BATCH` 不代表货架搬运完成、货架已离场、已投入料箱完成、Return_batch 完成或清线完成。

#### 3.3 Existing bin after `SCAN2`

已经存在并进入工作位 `SCAN2` 的料箱继续沿原任务和原经过请求 WMS：

- `smt_auto` 请求自动出库 `WORK_PLAN`。
- `smt_manual` 请求 `manual_bin.work_admission_decide`。

WMS 对已强制关闭任务中的此类料箱返回 `NO_WORK`。WES 将 `NO_WORK` 解释为该料箱不再产生新的生产或人工准入需求，但保留 `SCAN2`、箱号、扫码、已登记授权和已开始物理动作。

`NO_WORK` 不得直接表示料箱完成、回架完成、ECS 完成或 Transport 完成。

### 4. Bin and production obligations

| 料箱阶段 | 强制关闭后的规则 |
|---|---|
| 尚未由 `bin.inbound_batch` 创建 | WMS 返回 `NO_BATCH`，不创建新料箱 |
| 已创建但未进入 `SCAN2` | 不创建新的工作需求，沿已有事实保留并按业务收口 |
| 已进入 `SCAN2` | 请求原 `WORK_PLAN` 或 `manual_bin.work_admission_decide`，由 WMS 返回 `NO_WORK` |
| 已取得工作计划或人工准入结果 | 继续原生产、人工处理、报告和释放责任 |
| 已投入滚筒或已开始生产 | 继续沿原箱号、原经过和原命令推进到业务终局 |
| 已进入 `SCAN3` | 由公共回流能力独立接管，不依赖 `sorting_task` 状态 |
| 已进入 `Return_batch` 或 `drain` | 继续原回流和清线责任 |

已开始的料箱不能因 `CANCELLED`、`NO_WORK` 或 `NO_BATCH` 被删除、改绑或伪造完成。

### 5. `SCAN3 → SCAN4` and public return

SCAN3 按本点实际到位事实建立或识别回流，不回查父任务状态、SCAN1、SCAN2、WMS 作业决定或上游 Result。任务强制关闭后仍允许：

- SCAN3 事件受理。
- SCAN3 → SCAN4 的原流程推进。
- `Return_batch` 请求和结果消费。
- `drain` 请求和结果消费。
- 回货架 Transport、到位、交接、清线和异常恢复。

后续回货架不依赖 `sorting_task.status`。`CANCELLED` 只阻止新的任务级生产调度，不阻止已经进入公共回流链的料箱。

旧任务的 SCAN3、SCAN4、FIFO、Return_batch 和 drain 身份必须保持原关联。新任务不能消费、改绑或重建旧回流事实。

### 6. Rack `ENTER / ROTATE`

#### 6.1 Registered but never sent

原动作可以停止投递并标记为 `ABANDONED`。不得据此写入到位、离场或物理取消事实。

#### 6.2 Sent or possibly in flight

原动作身份、Transport、请求、结果和未知责任继续保留：

- 继续接收原 Transport 结果。
- 成功时保存精确位置和面。
- 失败或位置未知时沿原恢复流程处理。
- 不创建替代 `ENTER` 或 `ROTATE`。
- 不因任务取消直接释放货架或工作位资源。

#### 6.3 Reliably succeeded

保留原到位事实。`NO_BATCH` 只关闭新批次需求。只有已投入料箱、Return_batch、drain、人工处理、报告、交接和未知结果全部满足清场条件后，才能沿 RackDispatch 规则登记唯一清场或离场动作。

`CLOSED_BY_SCOPE` 不等于货架已离场。

### 7. Manual handling and line clearing (historical boundary)

本节描述现场外部责任的历史边界，不代表 WES 提供人工清线、搬回或交接公共接口。

`smt_manual` 强制关闭后继续处理：

- 已人工准入的料箱。
- 已开始人工取料的料箱。
- 已开始人工回架的料箱。
- 等待人工完成确认的料箱。
- 需要人工清线的料箱、货架或工作位。

停止范围仅包括新的人工准入、新的人工生产需求、新的来源选择和不对应原事实的清线动作。人工完成事实必须保留原任务、原箱号、原工作位和原回流关联。

### 8. Task and resource state model

`sorting_task.status = CANCELLED` 只关闭任务级新调度。强制关闭需要独立追踪以下维度：

| 维度 | 终局依据 |
|---|---|
| 任务调度 | 强制关闭事实已提交 |
| WMS 新料箱需求 | `NO_BATCH` |
| 已存在料箱工作需求 | `NO_WORK` 或原业务终局 |
| 生产责任 | 原生产、报告、释放和异常事实闭合 |
| 公共回流 | SCAN4、FIFO、Return_batch、drain 和回架责任闭合 |
| 货架物理责任 | 原 ENTER/ROTATE、位置、交接、清场和未知结果闭合 |
| 人工责任 | 人工处理和清线事实闭合 |

任务可以先进入 `CANCELLED`，但 pending 不能被直接清空。业务归档至少需要：

```text
task_cancelled
AND wms_new_work_closed
AND started_bin_obligations_closed
AND return_batch_closed
AND drain_closed
AND rack_physical_obligations_closed
AND external_manual_clearance_fact_recorded
```

资源释放必须依据明确的物理责任事实，不能只依据 `task.status == CANCELLED`。

### 9. Follow-up task admission

后续任务按资源事实独立准入：

- 可以进入队列，不因旧任务 `CANCELLED` 被全线阻塞。
- 不得占用旧任务仍持有的滚筒入口、货架、货架面、回流位置或清线资源。
- 不得消费旧任务的箱、架、Transport、ECS、SCAN3、SCAN4、Return_batch 或 drain 事实。
- 旧任务释放资源后，新任务依据新的、明确的资源事实重新校验。
- 与旧任务无关的工作线、点位和设备不受影响。

资源释放条件是：

```text
resource_free = physical_obligation_closed
```

不是：

```text
task.status == CANCELLED
```

## Acceptance Criteria

1. 对 `smt_auto` 和 `smt_manual` 的 `EXECUTING` 任务，强制关闭可在一个事务内写入关闭事实并将任务置为 `CANCELLED`。
2. 强制关闭停止该任务作用域内未结束的新 WMS、Transport、ECS 和 Rack 投递，未发送项为 `ABANDONED`，已发送或可能在途项保留原身份和结果责任。
3. 强制关闭只创建一条原任务关联的 `sorting.task.completion_confirm@v1` 待办，重复扫描不创建新请求。
4. WMS `bin.inbound_batch → NO_BATCH` 后，不再创建新的料箱、SCAN2、WORK_PLAN 或人工准入请求。
5. 已进入 SCAN2 的自动料箱继续请求原 `WORK_PLAN`，人工料箱继续请求 `manual_bin.work_admission_decide`，WMS `NO_WORK` 后只关闭新工作需求。
6. 已投入滚筒、已开始生产、已进入 `Return_batch` 或 `drain` 的料箱继续沿原身份推进，任务取消不会删除、改绑或伪造完成。
7. `SCAN3 → SCAN4` 在任务 `CANCELLED` 后仍能按本点事实正常推进，且可继续 `Return_batch`、`drain` 和回货架。
8. 已发送或可能在途的 `ENTER/ROTATE` 继续接收原 Transport 结果，任务取消不会创建替代动作或直接释放货架。
9. 已成功到位的货架只有在原料箱、回流、清线、报告、交接和未知结果责任闭合后才允许清场或离场。
10. 后续任务可以排队，但不能消费旧任务责任或占用旧任务仍未释放的物理资源；无关工作线和资源不受影响。
11. 强制关闭重复执行返回原结果，内容漂移返回冲突，不新增外部请求或动作。
12. 现有普通 `sorting.task.cancel@v1`、正常 `completion_confirm`、SCAN3/SCAN4、Return_batch、drain 和 Transport 结果消费行为保持兼容。

## Testing Plan

| 层级 | 覆盖内容 | 预期增量 |
|---|---|---:|
| Unit | 强制关闭幂等、状态门禁、未发送与可能已发送投递分类、`NO_BATCH` 和 `NO_WORK` 解释 | 至少 8 |
| Integration | AUTO/MANUAL 同事务关闭、completion_confirm 唯一性、RackJob 关闭、Outbox stop_scope、原结果继续消费 | 至少 8 |
| Integration | SCAN2 已开始料箱在取消后收到 `NO_WORK`，SCAN3→SCAN4→Return_batch→drain 在取消后继续 | 至少 6 |
| Integration | 已发送 ENTER/ROTATE 的成功、失败、未知和迟到结果，后续任务资源准入隔离 | 至少 6 |
| PostgreSQL concurrency | 关闭事务与 pending 扫描、后续任务准入、Transport 结果消费并发 | 至少 3 |

每条测试必须声明：

```text
protects=<被保护的可观察行为>
fails_when=<测试拒绝的错误结果>
no_claim=<绿色结果不能证明的内容>
```

测试不得把 SQLite、Mock ACK 或数据库状态变化当作真实设备停止、真实 WMS 收口或现场物理完成证据。

## Rollback Plan

- 代码回滚通过回滚实现提交完成。
- 已写入的强制关闭事实、原请求、结果、Transport、ECS 和 Rack 事实不得删除或回滚为“未发生”。
- 若新能力异常，应暂停新的强制关闭入口，保留已有关闭任务的原 pending 和结果消费，使用现有恢复入口处理未决责任。
- 不允许通过数据库批量把 `CANCELLED` 改回 `EXECUTING`，也不允许重建或重发原外部身份。

## Out of Scope

- 设备急停、PLC HOLD、机械臂现场控制。
- 伪造 WMS `NO_WORK`、`NO_BATCH`、Transport 成功或 ECS Result。
- 为强制关闭新增第二套 SCAN3、SCAN4、Return_batch 或 drain 状态机。
- 将旧任务责任改绑到后续任务。
- 全线级别的批量停止或全局资源锁。
- 通过父任务完成或取消直接清空公共 FIFO、Return_batch、drain 或人工清线责任。

## Files Reference

| 文件 | 设计涉及 |
|---|---|
| `app/businesses/_components/sorting_task/models.py` | 任务状态和强制关闭事实的持久化边界 |
| `app/businesses/_components/sorting_task/service.py` | 通用任务强制关闭入口、幂等和任务级门禁 |
| `app/businesses/smt_auto/task_service.py` | AUTO 任务宿主、原任务输入和已开始料箱识别 |
| `app/businesses/smt_manual/task_flow.py` | MANUAL 任务宿主和人工责任收口 |
| `app/businesses/_components/sorting_task/request/sorting_task_completion_confirm_v1.py` | completion_confirm 请求合同和原任务关联 |
| `app/reliable/outbox.py` | 复用 `stop_scope` 停止未结束投递 |
| `app/businesses/_components/rack_dispatch/service.py` | RackJob 作用域关闭和原动作结果责任 |
| `app/businesses/_components/bin_roller/return_flow.py` | Return_batch、drain、回流和清线推进 |
| `app/businesses/_components/bin_roller/scan_flow.py` | SCAN3 / SCAN4 的任务状态独立边界 |
| `app/businesses/smt_auto/work_plans.py` | AUTO `WORK_PLAN`、`NO_WORK` 和已开始箱责任 |
| `app/businesses/smt_manual/manual_bin_flow.py` | MANUAL `manual_bin.work_admission_decide` 和 `NO_WORK` |
| `docs/integrations/workline-bin-return-api.md` | 公共 SCAN3→SCAN4→Return_batch→drain 合同 |
| `docs/integrations/manual-picking-api.md` | MANUAL 准入、completion_confirm 和任务边界 |
| `docs/integrations/smt-auto-api.md` | AUTO 生产、工作计划和任务完成边界 |

## Effort Estimate

| 组件 | 估算 |
|---|---:|
| 共享 sorting_task 强制关闭事实、服务入口和幂等 | 1.5 天 |
| AUTO / MANUAL 责任状态接缝和 WMS 收口 | 2 天 |
| BIN_Roller、RackDispatch、Outbox 作用域接入 | 1.5 天 |
| PostgreSQL 并发与回归测试 | 2 天 |
| 文档、运维入口和验收记录 | 0.5 天 |
| 合计 | 7.5 人日 |

以上估算不包含真实 WMS、ECS、Transport、设备和现场联调时间。

## Definition of Done

1. AUTO 和 MANUAL 都能通过同一公共能力完成受控强制关闭。
2. `NO_BATCH`、`NO_WORK`、SCAN3→SCAN4、Return_batch、drain 和 ENTER/ROTATE 的责任边界都有自动化测试，人工清线由现场流程负责。
3. 取消任务不会产生新的任务级生产意图，已开始责任仍能在重启、重复通知和迟到结果下恢复。
4. 后续任务按实际资源事实独立准入，旧任务责任不会被消费或改绑。
5. PostgreSQL 并发测试通过，且未把 SQLite 或 Mock 结果当作物理完成证据。
6. 现有普通取消、正常完成确认和公共回流合同回归通过。

## Decision ledger

### R1: 强制关闭后的投递停止边界

Finding: F1, CRITICAL, confidence 9/10, `docs/superpowers/specs/2026-12-01-smt-force-close-task-design.md:75-87`, plan-eng-review

Plan baseline: 原方案要求调用 `Outbox.stop_scope` 停止 TASK 作用域内未结束投递，再登记 `completion_confirm`。

Runtime evidence: `app/reliable/outbox.py:223-295` 会遍历作用域内所有消息，将非终态消息置为 `ABANDONED`。现有 `bin.inbound_batch`、已开始料箱请求和部分回流请求可能属于同一任务作用域或已通过原身份登记，不能统一停止。

Comparison grid:

| 行为 | 当前方案 | A | B |
|---|---|---|---|
| 新任务级生产/搬运意图 | 停止 | 停止 | 停止 |
| completion_confirm | 关闭后登记 | 保留并发送 | 先停止后重建 |
| bin.inbound_batch / 已开始责任 | 可能被统一 ABANDONED | 保留原请求并继续收口 | 依赖恢复重建 |
| Return_batch / drain / SCAN3→SCAN4 | 设计要求继续 | 继续 | 先停后恢复 |
| 外部身份 | 保留 | 保留 | 需要可靠重建 |
| 实现复杂度 | 未明确 | 增加停止分类/允许清单 | 增加恢复状态机和重建条件 |

Question D1: 强制关闭后的投递停止边界
Header: 投递停止边界
Options:
A) 仅停止新调度投递（推荐）
采用显式停止分类或允许清单。`completion_confirm`、`NO_BATCH` 所需 `bin.inbound_batch`、已开始料箱请求、SCAN3→SCAN4、Return_batch、drain、人工处理和已发送 ENTER/ROTATE 的原身份继续消费。
B) 先全部停止，再由恢复逻辑重建收口请求
复用现有 `stop_scope`，之后为收口请求增加重建状态和原身份恢复判断。实现路径集中，但会增加重建、重复请求和发送门槛未知的处理风险。
C) 暂缓强制关闭实现
保留现有普通取消合同，避免引入错误的停止语义。当前 WMS 强制取消仍需要人工临时处理，不能形成可审计的通用能力。

State: approved
Actual answer: A, user answer 2026-12-01
Accepted scope: 只停止新的任务级调度投递，保留 WMS 收口、已开始料箱、SCAN3→SCAN4、Return_batch、drain、人工处理和已发送货架动作。
History: 初始方案把 TASK 作用域内未结束投递整体交给 `stop_scope`，因无法区分新意图与既有责任而修正。

### R2: 任务执行槽与物理资源释放是否拆分

Finding: F2, CRITICAL, confidence 9/10, `app/businesses/_components/sorting_task/models.py:20-28`, plan-eng-review

Plan baseline: 原方案要求后续任务可以排队，并依据物理事实判断资源是否释放，但没有规定 `CANCELLED` 任务如何退出现有工作线执行槽。

Runtime evidence: `SortingTaskRecord` 的唯一执行槽索引只覆盖 `PREPARING` 和 `EXECUTING`。`smt_auto.service._pending` 会继续扫描 `CANCELLED AND pending`，而 `BIN_Roller` 和 RackDispatch 仍可能有原任务责任。

Comparison grid:

| 行为 | 当前方案 | A | B |
|---|---|---|---|
| 任务队列执行槽 | 未定义 | `CANCELLED` 释放任务槽 | `CANCELLED` 继续占槽 |
| 物理资源 | 按文字要求保留 | 独立资源门禁保留 | 由执行槽间接阻塞 |
| 后续任务 | 可能与旧任务状态冲突 | 可排队，命中资源才等待 | 整条工作线等待 |
| 数据模型 | 无独立释放依据 | 增加可查询资源占用/责任判定 | 继续复用任务状态，语义混合 |

Question D2: 任务执行槽与物理资源释放
Header: 任务槽和物理资源
Options:
A) 保留任务槽拆分资源门禁（推荐）
`CANCELLED` 释放任务级执行槽，旧任务通过 WorkLine、RackDispatch、BIN_Roller 和 Transport 的独立事实继续占用具体资源。后续任务按资源冲突逐项等待。
B) `CANCELLED` 仍占执行槽
实现更少，但旧任务的回流和清线会阻塞整条工作线，无法满足后续任务继续执行的目标。
C) 依赖各宿主现有判断
不增加公共模型，但 AUTO 和 MANUAL 会形成不同的资源释放语义，无法保证共享组件的一致性。

State: approved
Actual answer: A, user answer 2026-12-01
Accepted scope: 任务槽和物理资源释放拆分，`CANCELLED` 可释放任务槽，具体资源必须由独立责任事实判断。
History: 初始设计只写了“后续任务可排队”，未说明执行槽索引与物理资源门禁的关系。

## Engineering Review Correction

本次工程评审将原设计从“新增关闭协调器、独立责任状态模型、作用域停止分类和资源释放模型”收敛为最小改动。

第一性原理是：现有状态机已经分别拥有“停止新任务”和“继续原责任”的逻辑。强制关闭只需要补一个 WES 侧入口，把已有 `completion_confirm` 和已有 `CANCELLED` 状态按正确顺序组合起来。新增第二套停止/责任状态机会重复 BIN_Roller、RackDispatch、Outbox 和宿主业务的判断，违反 KISS、YAGNI 和单一事实所有权。

### Existing behavior that already covers the requirement

| 现有能力 | 证据 | 对强制关闭的意义 |
|---|---|---|
| AUTO pending 扫描包含 `CANCELLED AND pending` | `app/businesses/smt_auto/service.py:152-159` | 取消后仍能继续扫描原责任 |
| AUTO 已存在料箱允许 `EXECUTING / CANCELLED` | `app/businesses/smt_auto/work_plans.py:155-173` | 已进入工作位的箱可继续请求原业务结果 |
| AUTO 已开始 BIN 在取消后仍可取料 | `app/businesses/smt_auto/outbound.py:598-610` | 不需要新增强制关闭专用执行分支 |
| MANUAL advance 接受 `CANCELLED` | `app/businesses/smt_manual/task_flow.py:519-525` | 人工准入、完成和原责任可继续恢复 |
| MANUAL pending 扫描保留未决取消任务 | `app/businesses/smt_manual/service.py:76-95` | 取消后的 completion/prepare 结果仍可消费 |
| SCAN3 按本点事实独立接管 | `docs/integrations/workline-bin-return-api.md:87-102` | `SCAN3 → SCAN4 → Return_batch → drain` 不依赖任务状态 |
| `Outbox.stop_scope` 会停止作用域内全部未结束投递 | `app/reliable/outbox.py:223-295` | 强制关闭不应直接调用，避免误停收口请求 |

### Minimal design after review

强制关闭入口只做以下操作，并且必须在一个调用方事务内完成：

1. 锁定原 `sorting_task`。
2. 核对任务属于 `smt_auto` 或 `smt_manual`，且当前不是 `COMPLETED`。
3. 复用宿主已有 completion-confirm 逻辑，先登记并发送唯一的 `sorting.task.completion_confirm@v1`。
4. 将 `sorting_task.status` 改为 `CANCELLED`。
5. 写入现有 `cancel_reason`，固定值为 `WES_FORCE_CLOSE`，或记录带来源的等价主动取消原因。
6. 保留 `pending=true`，让现有宿主扫描继续消费 completion、SCAN2、BIN、回流、人工和物理责任。

强制关闭入口不新增独立关闭协调器状态机、独立责任表、`stop_scope` 变体、`RackDispatch.close_scope` 变体或新的 SCAN3、SCAN4、Return_batch、drain 流程。

### Required ordering

```text
lock sorting_task
    ↓
send or reuse completion_confirm
    ↓
set status = CANCELLED
    ↓
set cancel_reason = WES_FORCE_CLOSE
    ↓
commit
    ↓
existing AUTO / MANUAL pending continues
```

不能先把 AUTO 任务改为 `CANCELLED` 再调用现有 `advance()` 发送 completion_confirm。`app/businesses/smt_auto/task_flow.py:798-805` 在 `CANCELLED` 时直接返回，后续 completion-confirm 发送分支不会执行。MANUAL 已允许取消任务继续进入 `advance_task`，但仍应保持统一的先登记 completion、后写取消状态顺序。

### Revised acceptance criteria

1. WES 侧强制关闭对 AUTO 和 MANUAL 复用既有 completion-confirm 发送和结果消费逻辑。
2. 强制关闭在同一事务内先登记或复用唯一 `completion_confirm`，再将任务改为 `CANCELLED` 并写入 `cancel_reason = WES_FORCE_CLOSE`。
3. 强制关闭不调用会停止全部 TASK 投递的 `Outbox.stop_scope`，不新增替代停止器。
4. 取消后现有 AUTO/MANUAL pending 继续消费已开始料箱、原请求和原结果。
5. `bin.inbound_batch → NO_BATCH`、SCAN2 后 `WORK_PLAN / manual_bin.work_admission_decide → NO_WORK`、SCAN3→SCAN4、Return_batch、drain 和已发送 ENTER/ROTATE 继续沿现有合同推进，人工清线由现场流程负责。
6. 重复强制关闭不重复发送 `completion_confirm`，已存在未决请求时复用原身份。
7. 普通 `sorting.task.cancel@v1`、正常 completion-confirm 和公共回流行为不变。

### Revised implementation tasks

- **P1** 在共享 `sorting_task` 服务增加 WES 强制关闭入口，复用宿主 completion-confirm 方法，补齐事务顺序和幂等检查。
- **P1** 为 AUTO 增加强制关闭回归，证明 completion-confirm 在写入 `CANCELLED` 前登记，且取消后 pending 仍能消费原责任。
- **P1** 为 MANUAL 增加强制关闭回归，证明取消后 completion、SCAN2、SCAN3→SCAN4、Return_batch 和 drain 不被阻断。
- **P2** 增加重复调用和已存在 completion-confirm 请求的身份复用测试。
- **P2** 删除原 SPEC 中独立关闭事实表、投递分类停止器和资源状态模型的实现要求。

### Revised effort

| 组件 | 估算 |
|---|---:|
| 共享入口和事务顺序 | 0.5 人日 |
| AUTO / MANUAL 回归测试 | 1 人日 |
| 文档和运维入口 | 0.25 人日 |
| 合计 | 1.75 人日 |

估算不包含真实 WMS、ECS、Transport 和现场联调。

### Scope challenge disposition

原方案范围已缩减。保留的行为只有“登记 completion_confirm、标记主动取消、复用现有 CANCELLED 兼容路径”。独立责任状态、任务资源协调器、投递分类停止器和新的物理资源释放模型全部移出本次实现。

R1 和 R2 的原批准方案由本次用户澄清 supersede。R1 不再引入投递分类停止器，R2 不再引入独立资源释放模型。

## Review Findings

### Architecture review

[CRITICAL] (confidence: 9/10) `app/businesses/smt_auto/task_flow.py:798-805` — 原 SPEC 的事务顺序会导致 AUTO 在先改为 `CANCELLED` 后无法发送 `completion_confirm`。修正为先复用宿主 completion-confirm，再写 `CANCELLED`。

[INFORMATIONAL] (confidence: 9/10) `app/reliable/outbox.py:223-295` — 直接调用 TASK 级 `stop_scope` 会把同作用域的收口投递一并置为 `ABANDONED`。已按用户选择 A 移除该要求。

Design twice:

- Shape A, 原设计的共享关闭协调器、独立责任状态、投递分类和资源释放模型。
- Shape B, 最小组合入口，复用现有 completion-confirm、`CANCELLED`、pending、BIN_Roller 和 RackDispatch。

选择 Shape B。它把关闭意图隐藏在共享任务入口，把业务责任继续交给现有 owner，公共接口只有一个强制关闭动作。Shape A 暴露了多个新状态和跨组件协调边界，重复已有状态机。

### Code quality review

现有 AUTO、MANUAL、BIN_Roller 和公共回流已经存在多个 `CANCELLED` 分支。新增协调器会制造第二个取消语义源，违反 DRY 和单一事实所有权。实现应只补共享入口和两宿主的 completion-confirm 接缝，不复制各自的箱、回流或货架判断。

### Test review

Coverage diagram:

```text
WES force-close
  ├─ lock task
  ├─ existing completion_confirm
  │    ├─ duplicate existing request → reuse original identity
  │    ├─ new request → one outbox message
  │    └─ send failure → transaction rollback, task remains unchanged
  ├─ set CANCELLED + WES_FORCE_CLOSE
  └─ existing pending
       ├─ AUTO SCAN2 → WORK_PLAN → NO_WORK      [GAP]
       ├─ MANUAL SCAN2 → admission → NO_WORK    [GAP]
       ├─ SCAN3 → SCAN4 → Return_batch → drain  [GAP]
       └─ sent ENTER/ROTATE result              [GAP]
```

Required tests are the revised implementation tasks. Existing unit tests cover individual `CANCELLED` branches, but they do not prove the new cross-host entry ordering or duplicate force-close behavior.

### Performance review

No new polling loop or new state table is required after scope reduction. The entry reuses existing per-task completion lookup and pending scans. The main performance risk is duplicate completion lookup under concurrent maintenance requests, handled by locking the task row and reusing the existing request identity.

### Failure modes

| Failure | Handling | User-visible result |
|---|---|---|
| completion-confirm send fails | transaction rolls back before status change | task remains in original state and can be retried |
| duplicate force-close | locked task/request lookup returns original identity | no duplicate WMS request |
| late WMS result | existing public result reader consumes original identity | original task responsibility continues |
| SCAN3 after cancellation | existing point-fact path accepts event | return flow continues |

No silent critical gap remains in the revised design. The ordering and cross-host regressions remain implementation gates.

## NOT in scope

- 独立强制关闭事实表。
- 新的 Outbox 停止分类器。
- 新的 RackDispatch 资源状态机。
- 设备急停、PLC HOLD 或现场人工清线端点。

## What already exists

复用 `sorting_task` 的任务状态和 `cancel_reason`，AUTO/MANUAL 的 completion-confirm 请求记录与结果消费，已有 `CANCELLED` pending 分支，以及 BIN_Roller 的 SCAN3→SCAN4、Return_batch、drain 和清线流程。实现不新增第二套责任判断。

## Implementation Tasks

- [ ] **T1 (P1, human: ~2h / CC: ~10min)** — sorting_task — 增加 WES 强制关闭入口，先复用 completion-confirm，再写 `CANCELLED` 和 `WES_FORCE_CLOSE`。
  - Surfaced by: Architecture review — AUTO `advance()` 在 `CANCELLED` 时提前返回。
  - Files: `app/businesses/_components/sorting_task/`, `app/businesses/smt_auto/`, `app/businesses/smt_manual/`
  - Verify: AUTO/MANUAL 事务测试，确认一条 completion-confirm 和最终 `CANCELLED`。
- [ ] **T2 (P1, human: ~3h / CC: ~15min)** — regression tests — 覆盖取消后的 AUTO/MANUAL pending、SCAN3→SCAN4、Return_batch 和 drain。
  - Surfaced by: Test review — 新入口的跨模块行为没有现有覆盖。
  - Files: `tests/businesses/smt_auto/`, `tests/businesses/smt_manual/`, `tests/businesses/smt_manual/test_pending.py`
  - Verify: `uv run pytest` 定向执行相关测试，配置 PostgreSQL 时补并发验证。
- [ ] **T3 (P2, human: ~1h / CC: ~5min)** — idempotency — 重复强制关闭复用原 completion-confirm 身份。
  - Surfaced by: Architecture review — 维护端重复提交必须不产生第二个 WMS 意图。
  - Files: `tests/businesses/smt_auto/`, `tests/businesses/smt_manual/`
  - Verify: 重复调用只保留一个请求身份。

## Reality rows

REALITY: premise-table pass current-state claims have file:line receipts in the current-state table and review evidence; unverified=0 `docs/superpowers/specs/2026-12-01-smt-force-close-task-design.md:17-27`
REALITY: already-done pass existing CANCELLED and public return behavior was checked before proposing new code `app/businesses/smt_auto/service.py:152-159`
REALITY: surface-check pass named code symbols and existing operation contracts were found in source; no new CLI or HTTP route is asserted `app/businesses/_components/sorting_task/request/sorting_task_completion_confirm_v1.py:6-9`
REALITY: binding-decisions pass user-selected minimal design supersedes the earlier R1/R2 structure choices and is recorded in this file `docs/superpowers/specs/2026-12-01-smt-force-close-task-design.md:359-363`
REALITY: numbers pass effort values are explicitly estimates and current test counts are not claimed `docs/superpowers/specs/2026-12-01-smt-force-close-task-design.md:301-310`
REALITY: deferred-asks pass independent resource state, stop classifier and physical control are listed under NOT in scope `docs/superpowers/specs/2026-12-01-smt-force-close-task-design.md:389-394`
REALITY: pr-count pass implementation is scoped as one change with three tasks and no split PR proposal `docs/superpowers/specs/2026-12-01-smt-force-close-task-design.md:373-385`

## Unresolved decisions that may bite you later

None. The user superseded the prior R1/R2 structure choices with the minimal design.

## GSTACK REVIEW REPORT

| Review | Trigger | Why | Runs | Status | Findings |
|---|---|---|---:|---|---|
| CEO Review | — | Scope & strategy | 0 | — | — |
| Outside Review | unavailable | Independent 2nd opinion | 0 | unavailable | Codex native outside read-only path unavailable |
| Eng Review | `/plan-eng-review` | Architecture & tests (required) | 1 | ISSUES OPEN | 3 findings, 1 critical ordering issue resolved in revised design |
| Design Review | — | UI/UX gaps | 0 | — | — |
| DX Review | — | Developer experience gaps | 0 | — | — |

**OUTSIDE COVERAGE:** unavailable, no external provider run. Native fallback was not used because this review only has the current reviewer and the host has no bounded read-only outside subagent path.

**VERDICT:** ENG REVIEW REQUIRES THE REVISED MINIMAL DESIGN BEFORE IMPLEMENTATION

NO UNRESOLVED DECISIONS
