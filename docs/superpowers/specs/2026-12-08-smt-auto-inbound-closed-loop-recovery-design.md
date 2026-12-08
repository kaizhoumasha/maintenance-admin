# SMT AUTO 自动化工作流闭环治理设计

## Context

2026 年 12 月 7 日至 8 日的 KT11 联调暴露出一条具有系统性代表性的跨系统闭环断链：WMS 的 `putaway.material.decide@v1` 结果已经写入 `wms_http_exchange` 和 `reliable_message`，但 SMT AUTO 的 `AutoInboundDecisionRound` 没有被消费；人工恢复 ARM01 ECS Command 后，ECS 已返回真实 `PUT_FINISHED` Result，但盘片仍未生成 movement report，料箱也未释放。

同一任务还存在两个来源架。`110007` 取尽后，WMS 返回了 `source_rack_exhausted=true`，但没有 `next_source_action`。当前实现只在 response 中带有 `next_source_action` 时创建后继盘片，因此没有继续切换到仍在 `STATION_B/OUT52` 的 `110013`。来源架离场和下一来源架切换没有形成稳定的业务推进链。

本设计面向所有 `smt_auto` AUTO 入库任务，KT11 只是故障样本。设计沿用现有 WMS request、ECS command、Integration History、BIN_Roller 和 RackDispatch，不新增跨业务调度器，不删除历史身份，不把人工清线或设备 ACK 直接写成业务完成。

## Scope and Goal

本 SPEC 解决 SMT AUTO 自动化工作流的通用闭环，不为某个 task、plate、bin 或 rack 增加一次性分支。覆盖范围包括：

- 所有 AUTO inbound task 的 WMS request、response、decision round 和 pending progression。
- 所有来源架、盘片、料箱、扫码、ECS pick/put、movement report 和释放事实。
- 所有 `source_rack_exhausted`、来源架 departure、下一来源架选择和任务收口。
- API、worker、Beat、receiver、可靠消息和统一 Integration History 之间的唤醒与补偿。
- 联调恢复工具、运行诊断、数据修复边界和正式验收。

目标是建立可恢复、可重放、可观测的 SMT AUTO 自动化工作流：

1. 任一 WMS 或 ECS 结果落库后，都能可靠到达所属业务推进入口。
2. 每个业务事实只能沿原始 identity 消费一次，重复通知不会产生重复意图。
3. 盘片、料箱、来源架和任务各自按自己的生命周期收口，不互相隐式卡死。
4. 来源架取尽后，系统能独立完成离场并切换任务内有效的下一来源架。
5. 业务推进失败时能说明具体阶段、阻塞身份和恢复动作。
6. worker 重启、通知丢失、响应乱序、提交结果未知和重复回报都能恢复。
7. 新任务、旧任务和现场人工处理保持身份隔离。

## Non-goals

- 不新增 WES 物理位置查询或现场清线接口。
- 不把 ECS ACK 当作 `PUT_FINISHED`。
- 不根据 `source_rack_exhausted` 直接关闭来源架 RackJob。
- 不复制或改绑旧任务的盘片、料箱、Transport、ECS 或 RackJob 身份。
- 不把多个来源架合并成一个新的虚拟 RackJob。
- 不在本轮修改 WMS、ECS、RCS 的外部协议字段。

## Current code boundaries

| 责任 | 现有实现 | 本设计中的使用方式 |
|---|---|---|
| WMS request 与原始 response | `app/integrations/wms_request/`、`app/integrations/history.py` | 统一保存原 request、response、message 和 operation identity |
| WMS 结果读取 | `WmsRequests.get_result`、`app/businesses/smt_auto/_execution_facts.py:read_decision` | 所有业务轮次消费必须经过公开结果读口 |
| SMT AUTO decision round | `app/businesses/smt_auto/models.py`、`inbound.py` | 保存 response snapshot、消费时间和后续业务状态 |
| ECS Command 与 Result | `app/integrations/ecs_command/` | 按 owner、call key 和 command code 读取真实 Result |
| 盘片推进 | `app/businesses/smt_auto/inbound.py` | 生成 pick/put、消费 Result、生成 movement report |
| 料箱释放 | `app/businesses/_components/bin_roller/` | 盘片 report 收口后调用原料箱释放流程 |
| 来源架调度 | `app/businesses/_components/rack_dispatch/`、`smt_auto/rack_ports.py` | 生成 departure decision、消费 WMS READY、登记 DEPART |
| 周期性补偿 | `app/tasks/business_tasks.py`、Beat | 作为丢通知后的补偿扫描，不替代提交后唤醒 |

## Invariants

### Identity

每条业务结果必须保持以下原身份：

```text
WMS operation_id + message_id
ECS command_code + call_key
plate_id + task_id
bin_work_id + arrival_id
RackJob.id + RackAction.id
```

重复 response、重复 ECS Result 和重复通知必须幂等，不得创建第二个 plate、第二个 put command、第二个 movement report 或第二个 departure root。

### Transaction

每次业务推进在调用方提供的独立事务中完成：

1. 锁 WorkLine。
2. 锁目标 task、bin、plate、decision round 和相关 RackJob。
3. 在首次 SQL 前设置既定隔离级别。
4. 读取并校验原始 response/Result。
5. 同事务写业务消费事实和下一步 intent。
6. 提交后发布业务唤醒。

序列化失败必须在新 session 中重试完整事务，不能只重试单条更新。

### ACK 与 Result

ECS HTTP `ACK` 只证明命令接收，不代表设备动作完成。只有 `ecs_result_evidence.effective_payload` 中的有效 Result 才能推进盘片：

```json
{
  "result": "SUCCESS",
  "data": {
    "actual_qty": 1,
    "pick_and_put_result": "PUT_FINISHED"
  }
}
```

## System workflow architecture

自动化工作流由五个独立但可关联的事实层组成：

```text
WMS/ECS receiver
    ↓ 持久化原始 response/result
Integration History + Reliable Message
    ↓ commit 后 business wakeup
SMT AUTO progression
    ↓ 原子消费与登记下一意图
Plate / Bin / RackDispatch facts
    ↓ 各自收口
WMS report + rack departure + task completion
```

每一层必须具备：

- 自己的持久身份和唯一约束。
- 明确的输入、输出和 pending 条件。
- 可重复调用的消费函数。
- 独立的失败和重试语义。
- 对外可查询的阶段状态和阻塞原因。

系统不允许通过查询“当前最新任务”“最新货架”或“最后一条消息”推断归属。所有关联必须来自保存的 task、plate、bin、RackJob、operation_id、message_id、command_code 或 call_key。

### Workflow coordinator boundary

平台只负责装配资源、发布业务唤醒和运行 Beat。SMT AUTO 业务负责：

- 查询自己的 pending facts。
- 消费自己的 WMS/ECS 结果。
- 判断盘片、料箱和来源架是否收口。
- 登记下一步业务意图。

平台不能读取 SMT AUTO 私有表替业务作出决定。业务不能创建第二套可靠消息、第二个 Result reader 或第二个 RackDispatch。

## Target state machine

### Material decision

```text
MATERIAL_DECIDE unresolved
    ↓ WMS response found
MATERIAL_DECIDE consumed
    ↓ result=ACCEPT
plate target snapshot + put intent
    ↓ ECS PUT_FINISHED
plate put result consumed
    ↓ movement report accepted
plate closed + bin release eligible
```

`source_rack_exhausted=true` 只表示当前来源架没有后续生产需求。它不能阻止当前 plate 的 put、report 和 bin release。

### Source rack exhaustion

```text
当前 plate ACCEPT
    ├─ 当前 plate 继续 PUT → REPORT → close
    └─ source_rack_exhausted=true
          ↓ source_clear
       rack.departure_decide@v1
          ↓ WMS READY
       DEPART accepted
          ↓
       原来源架责任收口
```

来源架离场与当前盘 report 使用独立 identity。离场决定未完成时，当前 plate 仍可以完成业务收口。

### Next source rack

当当前盘关闭且 source rack 已取尽时，下一来源架选择顺序如下：

1. 优先使用 WMS response 中经过严格校验的 `next_source_action`。
2. 缺少 `next_source_action` 时，从当前 task 的有效 `smt_auto_inbound_source_member` 读取未撤回、未完成的其他来源架。
3. 按 `plan_revision`、`rack_array_index` 和有效 source binding 选择下一架。
4. 选择结果必须通过当前任务、工作线、RackJob、位置和 source binding 校验。
5. 没有可用下一架时，任务进入等待当前来源架离场或等待新 WMS work plan 的状态。

不得只因为 `next_source_action` 缺失就停止整个任务，也不得把其他任务的 source member 接入当前任务。

## WMS response wakeup

### Required behavior

WMS response 接收事务提交后，发布：

```text
business_code=smt_auto
operation=<original operation>
operation_id=<original operation_id>
notified_at_ms=<response timestamp>
```

SMT AUTO wakeup handler 必须：

1. 按 operation_id 查找唯一 request/decision round。
2. 使用 `WmsRequests.get_result` 读取原始 terminal response。
3. 校验 message_id、operation、operation_id、response code 和 response timestamp。
4. 在业务事务中更新 `response_snapshot`、`response_recorded_at_ms`、`consumed_at_ms` 和 `unresolved`。
5. 推进 plate 或 task 的下一意图。
6. 外层 commit 后再发下一次 wakeup。

Beat 每 5 秒扫描所有 pending SMT AUTO work，作为重复通知、进程重启和发布失败的恢复路径。

### Failure handling

如果 response 已在统一历史中但 business round 未更新，wakeup handler 必须记录：

```text
reason=RESULT_PRESENT_ROUND_UNCONSUMED
operation_id
message_id
round_id
task_id
```

不能静默返回 0。

## ECS Result consumption

`Inbound.advance` 在处理 plate 时必须先调用现有 `observe_arm_result`，再校验：

- command code 与 plate.put_command_code 一致。
- call key 对应当前 plate/task。
- Result owner 为 `smt_auto`。
- Result 的 `actual_qty` 与 `pick_and_put_result` 一致。
- barcode/scanned_at 满足当前盘的扫码约束。

消费成功后同一事务写入：

```text
put_result_snapshot
put_result_ref
put_consumed_at_ms
```

Result 已存在但不能消费时，必须记录阻塞原因：

```text
ECS_RESULT_NOT_FOUND
ECS_RESULT_IDENTITY_MISMATCH
ECS_RESULT_INVALID_PAYLOAD
ECS_RESULT_ALREADY_CONSUMED
```

## Movement report and bin release

### Report preconditions

当前盘生成 `putaway.material.movement_report@v1` 的条件：

- pick Result 已消费。
- put Result 已消费，且 `PUT_FINISHED`、`actual_qty=1`。
- WMS material decision 为有效 `ACCEPT`。
- target snapshot 与 WMS target 一致。
- barcode 与 pick Result 一致。
- report operation identity 尚未创建。

### Bin release preconditions

料箱释放必须满足：

```text
所有当前 plate 的 pick/put 业务结果已消费
AND 每个已完成 plate 的 movement_report 已被 WMS 接纳
AND 没有未决 material decision
AND 没有未决后继 plate
AND Bin_Roller 原始 arrival 仍与 task/bin/scan2 identity 匹配
```

`next_source_action` 缺失不能阻止当前料箱释放。

### Report failure

WMS report 失败或响应未知时：

- 保留 plate pending。
- 不释放料箱。
- 不创建重复 report。
- 保留原 request/response identity。
- 由 operation notification 和 Beat 重试读取原始结果。

## Rack departure

### Source clear

AUTO inbound source 的 `source_clear` 必须在以下条件下返回 true：

- 当前来源架的所有 plate 已完成或合法终止。
- 当前来源架没有未决 material decision。
- 当前来源架没有未消费的 ECS Result。
- 当前来源架没有未决 movement report。
- 料箱 release 已完成或原始事实明确证明无需释放。
- 不存在当前来源架的后继 plate。

### Departure decision

RackDispatch 负责唯一的 `rack.departure_decide@v1` root：

- departure request 使用原 workline、rack、current location。
- 不把 task_id 添加到公共 wire。
- WMS READY response 只创建或复用一个 DEPART action。
- DEPART 的有效提交接纳完成调度责任收口。
- DEPART 接纳不伪造 ECS 物理完成或最终位置。

## Recovery operation

新增受控维护脚本，建议命名：

```text
scripts/recover_smt_auto_inbound.py
```

脚本只允许处理一个明确 task_id，并执行：

1. 读取任务、plate、bin、decision round、ECS Result、RackJob 和 WMS history。
2. 校验所有 identity。
3. 如果真实 ECS Result 存在，调用业务 Result consumption service。
4. 如果 report 尚未登记，调用业务 report registration service。
5. 重新运行 source_clear 和 RackDispatch advance。
6. 输出每个阶段的 observed、applied、blocked 和 reason。
7. 任一关键事实缺失时停止，不写成功状态。

脚本不得直接把以下字段写成完成：

```text
put_result_ref
put_consumed_at_ms
report_consumed_at_ms
release_result_ref
RackJob COMPLETED
sorting_task COMPLETED
```

这些字段只能由业务服务根据真实 response/Result 写入。

## Observability

每次 SMT AUTO advance 必须输出结构化阶段结果：

```text
business=smt_auto
task_id
work_line_id
plate_id
bin_work_id
rack_job_id
stage
decision
reason
blocking_identity
operation_id
command_code
```

允许的 decision：

```text
APPLIED
WAITING
BLOCKED
NO_WORK
DUPLICATE
```

至少覆盖以下 reason：

```text
WMS_RESPONSE_NOT_FOUND
RESULT_PRESENT_ROUND_UNCONSUMED
ECS_RESULT_NOT_FOUND
ECS_RESULT_IDENTITY_MISMATCH
MATERIAL_DECISION_INVALID
PUT_RESULT_NOT_CONSUMED
MOVEMENT_REPORT_PENDING
BIN_RELEASE_PENDING
SOURCE_RACK_NOT_CLEAR
SOURCE_RACK_EXHAUSTED
NEXT_SOURCE_MEMBER_WAITING
NO_NEXT_SOURCE_MEMBER
DEPARTURE_DECISION_PENDING
```

worker 不得只返回数字而没有阶段原因。

## System implementation scope

### Application files

- `app/integrations/wms_request/results.py`
  - 统一 response reader 与 operation identity 校验。
- `app/integrations/wms_callback/receiver.py` 或现有 response settlement 入口
  - commit 后 SMT AUTO wakeup。
- `app/tasks/business_tasks.py`
  - 支持 operation/operation_id 精确唤醒，并保留 Beat sweep。
- `app/businesses/smt_auto/_execution_facts.py`
  - Result 读取和 identity 诊断。
- `app/businesses/smt_auto/inbound.py`
  - plate Result consumption、report、bin release、next source fallback。
- `app/businesses/smt_auto/rack_ports.py`
  - source clear、departure handoff 和来源架切换。
- `app/businesses/smt_auto/service.py`
  - advance 入口和阶段诊断。
- `app/businesses/_components/bin_roller/`
  - 只在需要公开现有 release 入口时修改，不新增第二套释放状态机。

### Schema and migration

首选不增加业务表。只有当现有列无法保存通知去重或诊断 identity 时，才新增最小迁移：

- 不新增 plate、bin、RackJob 的影子表。
- 不改变现有外部 wire。
- 不删除或重写 Integration History。
- 新迁移保持唯一 Alembic head。

## Test matrix

### WMS result consumption

- response 已存在，round unresolved，通知到达后消费。
- response 已存在，通知丢失，Beat sweep 消费。
- 重复 response 不创建新 round。
- response message_id 不匹配时阻塞并记录原因。

### ECS result consumption

- PUT_FINISHED 先到、WMS ACCEPT 后到。
- WMS ACCEPT 先到、PUT_FINISHED 后到。
- ECS ACK 只有 ACK 时保持等待。
- 有效 Result 重放不重复消费。
- Result owner、call key、command code 不匹配时拒绝推进。

### Plate and bin

- PUT_FINISHED 生成唯一 movement report。
- report response 未到时保持 pending。
- report 成功后释放 bin。
- 没有 next_source_action 时当前 bin 仍能释放。
- 已完成当前盘但存在另一来源架时不错误关闭 task。

### Rack transition

- source_rack_exhausted 触发 source_clear。
- source_clear 后只创建一个 departure root。
- departure READY 后只登记一个 DEPART。
- 110007 取尽后从有效 source members 切换到 110013。
- 下一来源架缺少 bin/cell 授权时等待 WMS，不生成未授权 ARM02。

### Recovery and concurrency

- 通知与 Beat 并发只消费一次。
- ECS Result 与 WMS response 乱序。
- report 提交后 response 未知。
- 40001 在 plate、bin、RackJob 事务中全事务重试。
- worker 重启后能从统一历史和 pending facts 恢复。

## Cross-workflow acceptance scenarios

KT11 场景只是最小复现。正式验收必须覆盖所有 AUTO inbound workflow variants：

1. 单来源架、单盘、正常 pick/put/report/release。
2. 单来源架、多盘，来源架取尽后正常收口。
3. 双来源架，第一架取尽后切换第二架。
4. WMS response 先到、ECS Result 后到。
5. ECS Result 先到、WMS response 后到。
6. WMS response 已落库但 business wakeup 丢失。
7. ECS Result 已落库但 business wakeup 丢失。
8. WMS WAIT、REJECT、ACCEPT、source exhausted。
9. ECS PICK_FAILED、PUT_FAILED、PUT_FINISHED、PICK_EMPTY。
10. 任务 force-close 后旧物理责任继续、后续任务独立运行。
11. worker/Beat 重启、重复通知和提交结果未知。
12. 同一 workline 上来源架离场与新 task 竞争。

每个场景都必须验证 task、plate、bin、RackJob、WMS message、ECS command 和 report 的身份隔离及最终收口。

## KT11 regression scenario

使用新的隔离任务验证以下完整顺序。该场景只作为系统性验收矩阵中的一个回归样本：

```text
1. 110007 在 OUT51 到位。
2. 110013 在 OUT52 到位。
3. ARM02 从 110007 取盘。
4. WMS 返回 material ACCEPT + source_rack_exhausted=true。
5. ARM01 返回 PUT_FINISHED。
6. WES 生成并发送 movement_report。
7. WMS 接纳 report。
8. WES 释放当前料箱。
9. WES 为 110007 申请 departure decision。
10. WMS 返回离场目标。
11. WES 接纳 DEPART。
12. WES 从有效 source members 选择 110013。
13. WES 生成下一盘授权并下发 ARM02。
14. 新盘重复 3～8 的闭环。
```

验收必须同时核对：

- WMS request/response 原身份。
- ECS command/result 原身份。
- plate、bin、RackJob 的 pending 和消费字段。
- OUT51、OUT52、KT11 的 RackDispatch 状态。
- movement report 和 departure 的唯一性。
- worker 日志中的每阶段 decision/reason。

## Rollout and rollback

### Rollout

1. 在隔离 PostgreSQL 复现 KT11 数据形态。
2. 先部署结果唤醒和诊断改动。
3. 验证旧 pending facts 可恢复，不发送新 ECS 命令。
4. 部署 plate/report/bin release 改动。
5. 用新任务完成单架闭环。
6. 再启用来源架 departure 和多来源架切换。
7. 最后处理现有联调任务的受控恢复。

### Rollback

代码回滚不删除已保存的 WMS、ECS、Transport、plate、bin 和 RackJob 事实。回滚后：

- 已有 pending facts 保留。
- 不重复发送已登记的 command/report/departure。
- 只允许从原 identity 继续恢复。
- 如果新 schema 已写入数据，必须先执行对应降级保护检查，禁止有损降级。

## Success criteria

- WMS response 已存在时，SMT AUTO 最迟在一次 Beat 周期内完成业务 round 消费。
- ECS 有效 `PUT_FINISHED` Result 已存在时，最迟在一次 advance 内写入 plate put consumption。
- 盘片 report 和料箱 release 不依赖 `next_source_action`。
- 来源架取尽后能够独立完成 departure，并切换到任务内有效的下一来源架。
- 同一 operation、command、plate、report、departure 在重放和并发下最多产生一个业务事实。
- 所有阻塞状态都有可定位的结构化 reason。
- KT11 完整验收场景通过，且没有直接 SQL 伪造成功状态。
