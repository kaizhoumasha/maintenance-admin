# SMT AUTO / MANUAL 现场优先强制关闭设计

## Context

WMS 可能已经强制取消 SMT AUTO 或 MANUAL 任务，但取消回调没有到达 WES。WES 需要关闭旧任务的 WMS 业务需求，同时保留已经下发的 AGV、CTU、Transport、ECS、料箱回流和货架动作。

现场允许人工处理旧任务造成的物理冲突。新任务不应被旧任务的历史业务数据、任务级 `pending` 或已关闭任务的 RackJob 历史永久阻塞。

## Goal

建立一套适用于 `smt_auto` 和 `smt_manual` 的最小强制关闭语义：

- WMS 负责关闭旧任务的新业务需求。
- WES 记录旧任务取消并释放逻辑任务执行槽。
- 已下发的异步物理动作继续沿原身份运行和收口。
- 后续 WMS 任务可以进入同一工作线的逻辑执行流程。
- 新旧任务的 WMS、ECS、Transport、料箱和货架身份保持隔离。
- 现场冲突由人工处理，不由 WES 伪造结果或改绑任务。

## First-principles model

系统同时存在三种不同生命周期：

```text
逻辑任务生命周期
  sorting_task / PREPARING / EXECUTING / CANCELLED / COMPLETED

业务需求生命周期
  completion_confirm / NO_BATCH / NO_WORK

异步物理责任生命周期
  RackJob / RackAction / TransportTask / ECS Result / SCAN3 / Return_batch / drain
```

强制关闭只结束前两类中的旧任务业务需求，不结束第三类已经提交的物理责任。

允许出现以下状态组合：

```text
sorting_task.status = CANCELLED
sorting_task.pending = false
RackJob.pending = true
TransportTask 仍等待原结果
Return_batch / drain 仍有独立 pending
```

`sorting_task.pending=false` 表示旧任务级 WMS 业务已经收口，不表示货架、AGV、CTU、Transport、ECS 或回流已经完成。

## Current code evidence

| 现有能力 | 代码证据 | 结论 |
|---|---|---|
| 强制关闭入口 | `app/controllers/sorting_tasks.py:15-65` | 已有受权限保护的入口和审计记录 |
| AUTO 强制关闭 | `app/businesses/smt_auto/task_service.py:60-110` | 先登记 completion，再写 `CANCELLED` |
| MANUAL 强制关闭 | `app/businesses/smt_manual/task_flow.py:46-112` | 先登记 completion，再写 `CANCELLED` |
| AUTO 取消后的 pending | `app/businesses/smt_auto/service.py:152-159` | `CANCELLED AND pending` 仍会被扫描 |
| MANUAL 取消后的 pending | `app/businesses/smt_manual/service.py:76-107` | 取消任务仍扫描未决 prepare/completion 和任务级人工通知 |
| 公共回流 | `docs/integrations/workline-bin-return-api.md:87-102` | SCAN3 按本点事实接管，不依赖父任务状态 |
| 可靠投递 | `app/reliable/outbox.py:214-295` | TASK 级 `stop_scope` 会停止全部未结束投递，不能用于无差别现场优先切换 |
| Rack 入口 | `app/businesses/_components/rack_dispatch/service.py:1248-1282` | ENTER 由 RackDispatch 统一创建并绑定原身份 |
| 当前物理门禁 | `app/businesses/_components/rack_dispatch/service.py:1080-1165` | 现有门禁会读取其他 pending RackJob 的外部责任 |

## Proposed behavior

### 1. WMS closes new business demand

强制关闭通过原任务身份登记或复用唯一的：

```text
sorting.task.completion_confirm@v1
```

WMS 负责返回：

| WMS 请求 | 强制关闭后的结果 | 语义 |
|---|---|---|
| `completion_confirm` | 终态结果 | 旧任务业务需求收口 |
| `bin.inbound_batch` | `NO_BATCH` | 不再创建新料箱批次 |
| AUTO `WORK_PLAN` | `NO_WORK` | 已存在料箱不再获得新生产计划 |
| MANUAL `manual_bin.work_admission_decide` | `NO_WORK` | 已存在料箱不再获得新人工准入 |

WES 不新增第二套“旧任务禁止生产”状态机。WMS 结果是关闭新业务需求的依据。

### 2. WES closes logical task state

调用顺序固定为：

```text
lock sorting_task
    ↓
send or reuse completion_confirm
    ↓
set status = CANCELLED
set cancel_reason = WES_FORCE_CLOSE
    ↓
set sorting_task.pending = false after task-level closure result is consumed
    ↓
commit
```

`pending=false` 不等待 RackJob 清场，也不等待 `Return_batch`、`drain`、AGV、CTU、Transport 或 ECS 物理结果。

如果 WMS `completion_confirm` 已经是终态，且旧任务没有未决任务级 prepare、completion、人工任务通知或已存在料箱业务需求，则任务级 `pending` 立即可以清零。

### 3. Existing asynchronous physical work continues

以下工作必须继续使用原任务身份：

- 已发送的 `ENTER`、`ROTATE`、`DEPART`。
- 已投入滚筒的料箱。
- 已进入 `SCAN3 → SCAN4` 的料箱。
- `Return_batch`。
- `drain`。
- 已开始的人工处理。
- 原 Transport 结果。
- 原 ECS Result。
- 原货架清场动作。

旧任务物理责任不会因为 `sorting_task.pending=false` 被删除或停止。

### 4. Logical task slot handoff

旧任务进入 `CANCELLED` 后，应释放工作线的逻辑任务执行槽，使后续 WMS 任务可以进入 `PREPARING` / `EXECUTING`。

这不意味着同线多任务逻辑并行。逻辑任务仍然串行：

```text
T1 CANCELLED → 释放逻辑槽 → T2 成为当前逻辑任务
```

物理动作可以异步存续：

```text
T1 的 AGV / CTU / Transport / ECS / Return / drain 继续
T2 的新业务流程独立运行
```

现场冲突由人工处理。WES 不因旧任务历史业务状态阻止新任务，也不把旧任务结果改绑到新任务。

### 5. Current-resource policy

新任务不读取旧任务的以下业务数据作为任务级门禁：

- 旧 `sorting_task.pending`。
- 旧 `completion_confirm` 历史。
- 旧任务普通 WMS 请求。
- 旧任务已完成料箱。
- 旧任务已完成 RackJob 历史。

新任务仍然必须使用新的身份：

- 新 `task_id`。
- 新 WMS operation identity。
- 新 Transport identity。
- 新 ECS command identity。
- 新料箱和货架业务关联。

旧结果只能归还旧任务。现场确认冲突时，人工处理现场，不在 WES 中伪造旧任务完成或删除历史身份。

### 6. RackJob handling

强制关闭不删除 RackJob。

- 未开始、未发送的新动作可以停止。
- 已登记、已发送或已到位的 RackJob 保留原状态和原动作身份。
- RackJob 不再占用逻辑任务槽。
- RackJob 自己继续等待原 Transport 结果或现场处理。
- RackJob 历史不参与新任务的业务级任务门禁。

如果现场人工确认货架已经离场，允许通过受控维护事实关闭旧 RackJob：

```json
{
  "kind": "MANUAL_STORAGE_HANDOFF",
  "rack_id": "510012",
  "location_code": "STORAGE",
  "operator": "integration-admin",
  "confirmed_at_ms": 0
}
```

该事实用于关闭旧 RackJob 的物理责任，不用于改绑新任务，也不替代原 Transport 结果。

## Data and identity rules

1. `sorting_task` 只拥有逻辑任务状态和任务级 pending。
2. RackDispatch 只拥有 RackJob、RackAction 和货架物理事实。
3. TransportTask 只拥有搬运提交和结果事实。
4. BIN_Roller 只拥有料箱、回流、FIFO、Return_batch 和 drain 进度。
5. 所有外部结果按原 `task_id`、`operation_id`、`transport_task_id` 或 ECS identity 消费。
6. 新旧任务之间不复制、改绑或覆盖原身份。

## Acceptance criteria

1. AUTO 和 MANUAL 强制关闭都先登记或复用唯一 `completion_confirm`，再写 `CANCELLED`。
2. `completion_confirm` 终态消费后，任务级 `sorting_task.pending` 可以变为 `false`，不等待 RackJob、Return_batch、drain 或 Transport 清场。
3. 旧任务已下发的 AGV、CTU、Transport、ECS、SCAN3、Return_batch 和 drain 继续按原身份推进。
4. 后续 WMS 任务可以取得同一工作线的逻辑执行槽。
5. 后续任务不读取旧任务业务历史作为任务级门禁。
6. 旧任务结果不会改绑到后续任务。
7. WMS `NO_BATCH` 和 `NO_WORK` 继续分别关闭新料箱批次和已存在料箱的新业务需求。
8. RackJob 仍保留原历史和异步责任，不因任务 pending 清零而被删除。
9. 现场人工搬回可通过 `MANUAL_STORAGE_HANDOFF` 关闭旧 RackJob，且原 Transport 和 WMS 证据仍可查询。
10. 普通 `sorting.task.cancel@v1`、正常 completion-confirm、SCAN3/SCAN4、Return_batch、drain 和 Transport 结果消费行为不回归。

## Failure handling

| 失败 | 处理 |
|---|---|
| completion_confirm 发送失败 | 整个事务回滚，任务不进入强制取消 |
| 重复强制取消 | 复用原 completion-confirm identity，不新增 WMS 意图 |
| WMS 返回 `NO_WORK` / `NO_BATCH` 以外的结果 | 保留原请求 pending，继续按原公开结果恢复 |
| 旧 Transport 结果迟到 | 只消费到旧任务原 identity，不推进新任务 |
| 现场物理冲突 | 不伪造状态，由人工处理现场 |
| 旧 RackJob 无法自动确认离场 | 保留原 RackJob，允许新逻辑任务继续，不删除历史 |

## Out of scope

- 设备急停、PLC HOLD 或 RCS 人工控制。
- WES 自动判断现场货架已经离场。
- 把旧任务物理结果改绑到新任务。
- 删除旧任务 RackJob、TransportTask、ECS 或回流历史。
- 将同一工作线改造成逻辑多任务并行调度。
- 新建第二套 SCAN3、SCAN4、Return_batch 或 drain 状态机。

## Files reference

| 文件 | 责任 |
|---|---|
| `app/controllers/sorting_tasks.py` | 强制关闭入口、权限和审计 |
| `app/businesses/_components/sorting_task/service.py` | 共享强制关闭委托 |
| `app/businesses/smt_auto/task_service.py` | AUTO completion-confirm 与取消状态 |
| `app/businesses/smt_manual/task_flow.py` | MANUAL completion-confirm、取消状态和任务 pending |
| `app/businesses/smt_manual/service.py` | MANUAL pending 扫描和逻辑槽推进 |
| `app/businesses/_components/rack_dispatch/service.py` | RackJob/RackAction 物理责任和异步推进 |
| `app/businesses/_components/bin_roller/rack_flow.py` | RACK_CYCLE 和供架动作 |
| `app/businesses/_components/bin_roller/return_flow.py` | Return_batch 和 drain |
| `app/businesses/_components/bin_roller/scan_flow.py` | SCAN3/SCAN4 事实接管 |
| `tests/businesses/smt_manual/test_pending.py` | 取消任务 pending 清零及 RackJob 独立 pending 回归 |

## Rollback

回滚代码即可撤销新行为。已写入的取消事实、WMS 请求、Transport、ECS 和 RackJob 历史不删除，不把旧任务恢复为可继续新生产的状态。

## Effort estimate

| 组件 | 估算 |
|---|---:|
| 强制关闭顺序和任务级 pending 收口 | 0.5 人日 |
| 逻辑任务槽与旧物理责任隔离 | 1.5 人日 |
| AUTO/MANUAL/RackDispatch/BIN_Roller 回归 | 2 人日 |
| 维护交接事实与联调验证 | 1 人日 |
| 合计 | 5 人日 |
