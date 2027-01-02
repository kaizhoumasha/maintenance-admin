# SMT sorting task 共享编排与物料重构 SPEC

**状态**　SMT sorting task 共享编排已进入实施，AUTO/MANUAL 共享任务、货架、料箱账本，尚未切换联调环境
**日期**：2026-12-30
**适用范围**：SMT-AUTO 与 SMT-MANUAL 的 sorting task、货架、料箱共享编排，以及各自 SCAN2 后的物料执行链路
**实施方式**：全新 schema 和全新业务实现，不兼容旧业务表和旧任务

## 1. 摘要

本 SPEC 重新定义 SMT sorting task 的业务持久化边界。任务、货架、料箱和任务级请求由 `app.businesses._components.sorting_task` 共享包负责，SMT-AUTO 与 SMT-MANUAL 只保留 SCAN2 到位后的业务触发和物料处理流程。核心原则是把三个不同层次的对象分开保存。

1. `sorting_racks` 保存 `sorting.task.plan_delta` 分配的全部任务货架成员，包含 KT 五层原料架、转运架、退料架和单层来料架。
2. `sorting_bins` 保存货架面到达工作位后，由 `bin.inbound_batch` 返回的真实 BIN member。
3. `sorting_materials` 保存一次物料执行工作项，覆盖授权、取料、扫码、WMS 决定、放料和 movement report。

三类 `material.decide` 共用 `sorting_materials`，不再维护三套物料主流程。它们的请求、响应和目标字段仍保留各自业务差异。外部 WMS/ECS 交互证据继续由平台证据表保存，业务表只保存稳定引用、必要快照和业务状态。

这是一次全面重构。新系统不恢复旧任务，不从旧任务继续执行，不导入旧数据，不双写旧表，也不建立旧任务到新任务的映射。旧数据按受控清理方案处理，必要的合规留存使用离线归档，不能作为新系统运行时依赖。

## 2. 当前依据和已知事实

### 2.1 代码和契约依据

当前代码和契约涉及的不只是三类 material.decide。新实现必须保留任务准入、工作计划、空取决定、物料决定、movement report 和任务完成确认这几个外部事实边界。

- [`putaway.material.decide@v1`](/Users/kaizhou/codeDev/maintenance-admin/app/businesses/smt_auto/request/putaway_material_decide_v1.py)
- [`outbound.bin.material.decide@v1`](/Users/kaizhou/codeDev/maintenance-admin/app/businesses/smt_auto/request/outbound_bin_material_decide_v1.py)
- [`outbound.rackslot.material.decide@v1`](/Users/kaizhou/codeDev/maintenance-admin/app/businesses/smt_auto/request/outbound_rackslot_material_decide_v1.py)
- `putaway.work_plan@v1`
- `outbound.bin.work_plan@v1`
- `outbound.return_rack.work_plan@v1`
- `putaway.source.empty_decide@v1`
- `outbound.source.empty_decide@v1`
- `putaway.material.movement_report@v1`
- `outbound.material.movement_report@v1`
- `sorting.task.prepare@v1`
- `sorting.task.completion_confirm@v1`
- [SMT-AUTO 集成契约](/Users/kaizhou/codeDev/maintenance-admin/docs/integrations/smt-auto-api.md)

请求共同包含任务身份、扫码条码、扫码时间和 `thickness_mm`。putaway 额外包含目标 BIN、实际来源和 `source_racks[]`。outbound BIN 包含 `bin_code + cell_id`。outbound RackSlot 包含 `rack_id + rack_face + slot_id`。

### 2.2 正式 wire 和 payload 冻结

重构只改变 WES 内部持久化、状态机、调度和并发实现，不改变已经与 WMS、ECS 确定的正式 wire/payload。以下内容必须保持原样。

- operation 名称、HTTP endpoint、envelope、`operation_id`、时间字段和 ACK 分类。
- 三类 `material.decide` 的请求字段、字段名、字段类型、必填性、数组结构和额外字段处理规则。
- `work_plan`、`empty_decide`、movement report、task prepare、completion confirm 的正式 payload。
- ECS command/result 的 `task_type`、`command_code`、`call_key`、设备参数、Result data 结构和成功数量约束。
- ECS/WMS 已确定的 `next_source_action`、`target_locator`、`ng_locator`、`source_disposition` 和扫码事件字段。

WES 可以改变内部路由。例如 outbound `BARCODE_INVALID` 继续接收现有 `REJECT` wire，并在内部按既定 NG 流程执行。它不能通过新增字段、改名字段、改变枚举、改变必填性或要求 WMS/ECS 发送新 payload 来实现该行为。无法用现有正式 payload 表达的行为必须先作为兼容性问题登记，不能在重构中擅自扩展协议。

### 2.3 联调服务器历史数据快照

只读核查得到的 operation 记录数量如下。

| operation | 记录数 | 可用于本 SPEC 的证据范围 |
|---|---:|---|
| `bin.inbound_batch@v1` | 213 | 可观察 BIN 入站批次结构 |
| `outbound.bin.material.decide@v1` | 41 | 可观察 outbound BIN 决定请求和响应结构 |
| `putaway.material.decide@v1` | 0 | 无真实历史样本，采用正式代码契约和文档 |
| `outbound.rackslot.material.decide@v1` | 0 | 无真实历史样本，采用正式代码契约和文档 |

这些数量只说明核查时的历史记录分布，不代表业务覆盖率、成功率或物理闭环完成率。putaway 和 RackSlot 的字段不能被描述为已由联调样本验证。

## 3. 第一性原理和边界

### 3.1 业务事实的最小定义

- 任务是编排边界，不是物料事实。
- 货架面是计划分配事实，不是 BIN。
- BIN member 是单个 BIN，不是货架供给面。
- 物料 work 是一次物料从来源经过扫码平台到目标位的执行事实，不是库存主数据，也不是单个 WMS operation 或单个 ECS command。
- WMS 决定是业务授权事实，ECS command/result 是设备交互事实，两者必须分别保留。
- movement report 是对 WMS 的业务结果反馈，不能用 ECS 成功或 HTTP ACK 代替。
- 父级取消是编排事实，不能覆盖已经发生的物理执行事实。

### 3.2 计划、来源和执行的方向

```text
sorting.task.plan_delta
        │
        ▼
  sorting_racks       只记录任务分配的货架成员
        │ 货架面到达 KT 工作位
        ▼
  bin.inbound_batch ── READY.bins[] ──> sorting_bins
                                         一行一个 BIN member
                                           │ BIN 到达 SCAN2
return_rack 到达退料架工作位 ────────────────┤
                                           ▼
                                      material.decide
                                           │ WMS 物料计划
                                           ▼
                                  sorting_materials
                                           │ 一行一个物料执行工作项
                                           ├─ ECS PICK / SCAN / PUT
                                           └─ movement_report
```

`sorting.task.plan_delta` 不直接生成 BIN，也不直接生成物料。货架成员可以是 KT 供箱面、入库来源货架、转运目标面、退料架面或单层来料架，具体角色使用 `assignment_kind` 和 `rack_role` 保存。`sorting_racks` 是任务内的分配与生命周期账本，不是跨任务的全局在位表。货架面到位后才消费 `bin.inbound_batch`。return rack 直接以物料来源工作，不虚构 BIN。

### 3.3 统一表和 JSON 的边界

三类决定共用一张 `sorting_materials`，原因是它们共享同一条执行生命周期和同一组设备证据引用。工作计划和空取决定不代表 material，它们写入 `sorting_decision_rounds`，并以 BIN、货架成员或 task 作为主体。差异使用 `flow_kind`、严格的来源/目标列以及 JSON 快照表达。

JSON 只用于以下内容。

- 原始 WMS 请求和响应快照。
- WMS 给出的动态来源、目标和设备参数。
- `source_racks[]`、`next_source_action` 等契约对象。
- 原始错误和外部诊断信息。
- 不参与核心过滤、状态转换和唯一性的外部扩展字段。

任务、流程类型、来源类型、目标类型、状态、operation identity、command identity 和完成条件必须使用类型明确的列。不得把这些核心字段藏在 JSON 中，也不拆成三个物料表或增加一次性 `sorting_material_actions` 表。

## 4. 目标和非目标

### 4.1 目标

1. 用一条清晰的数据链表达计划货架面、真实 BIN 和物料执行。
2. 让三类 `material.decide` 共享相同的授权、执行、报告和收口机制。
3. 保留并且只消费一次 `next_source_action`。
4. 在不改变既有 wire/payload 的前提下，将 outbound `BARCODE_INVALID` 的内部执行固定为 NG 流程。
5. 让父级取消不伪造物理完成，也不阻塞已在途证据消费。
6. 让每个业务状态都能回溯到 WMS、ECS 或 movement report 的显式证据。
7. 允许同一任务在不同 `plan_revision` 中再次出现同一货架面或同一 BIN，但同一 `plan_revision` 不重复创建同一个 BIN work。
8. 保留计划输入、准备请求、工作计划、空取决定和完成确认的完整历史，避免只保存最新状态。

### 4.2 非目标

- 不恢复或继续旧任务。
- 不兼容旧业务表，不双写，不做旧数据回填或映射。
- 不把库存主数据搬进 `sorting_materials`。
- 不由 WES 推断 WMS 业务决定、物理到位或设备安全互锁。
- 不创建业务层的 ECS action 表。ECS command/result 和 WMS request/response 继续使用平台证据表。
- 不由 WES 替 WMS 处理取消后的库存对账。
- 不在本 SPEC 中修改代码、运行 migration 或清理联调数据库。

## 5. 冻结的业务决策

### 5.1 任务和计划

- `sorting.task.plan_delta` 只写 `sorting_racks`。
- `sorting.task.plan_delta` 的原报文和应用结果写入 `sorting_task_inputs`，不能只在 task 上保留一个 `task_input_ref`。
- AUTO 和 MANUAL 的货架成员使用同一 identity，由 `task_id + plan_revision + assignment_kind + rack_id + rack_face` 表达，带储位的成员再包含 `slot_id`。`rack_assignment_id` 只是本地行主键，不参与业务成员 identity。
- `workline_code` 和 `task_type` 在 `sorting_tasks`、`sorting_racks`、`sorting_bins`、`sorting_materials` 中保存快照，便于审计和查询。
- 同一任务允许在更高 `plan_revision` 再次分配同一货架面或同一 BIN。唯一性必须包含 `plan_revision`。
- `PLAN_MEMBERS` 取消只影响明确 selector 命中的成员。`TASK` 取消才停止整个 task 的新动作。

### 5.2 BIN

- `bin.inbound_batch READY.bins[]` 必须只属于当前到位货架面。无法证明归属时拒绝写入 `sorting_bins`，保留外部证据供诊断。
- `sorting_bins` 一行代表一个物理 BIN arrival，只有 `association=TASK` 的行才是可参与任务流程的 BIN member。
- `sorting_bins` 同时保存 WMS member identity 和物理 BIN arrival identity。二者不能通过 BIN code 或时间邻近猜测关联。
- 同一 `task_id + plan_revision + bin_code` 只允许一个 BIN work。
- 同一 BIN 在同一 `plan_revision` 不会重复进入 SCAN2。重复扫码只记为重复事件，不创建新的 BIN work，也不重开已完成 BIN。
- SCAN2 release 成功是 BIN member 的业务完成点，成功消费后将 `sorting_bins.status` 设置为 `COMPLETED`。
- SCAN3、SCAN4 是独立退箱流，不能把已完成 BIN member 重新打开。
- return rack 到达退料架工作位后直接以一个 material member 进入物料流程。return rack 下没有 BIN。

### 5.3 物料

- `sorting_materials` 记录一次物料执行工作项。
- putaway 产生的后继物料必须由当前 material 的 `next_source_action` 授权。
- 当前 material 接受时，后继 material 与 `next_source_action` 的消费标记必须在同一事务写入。
- 重复唤醒只恢复已存在的后继，不得再次创建或重新消费同一后继授权。
- outbound `BARCODE_INVALID` 按普通 `REJECT` 进入 NG。它不创建第二个 material，不回到重新扫码分支。
- putaway `BARCODE_INVALID` 仍在同一个 material 和同一个原始 PICK 上走重扫流程，因为该流程是入库特有的既定业务差异。

### 5.4 取消

- `sorting.task.cancel@v1` 有 `TASK` 和 `PLAN_MEMBERS` 两种范围。WES 只记录精确范围，不把成员取消扩展成 task 取消。
- WMS 可以取消货架面或 BIN。WES 只记录取消，不替 WMS 对单个 material 做库存对账。
- 父级取消写入父级记录的取消字段，并在物料上写入 `parent_cancelled_*` 关联字段。成员取消保留原 `cancel_operation_id` 和 selector 快照。
- 取消后不再创建新的物料、取料、放料或报告意图。
- task 级取消允许发送一次 `sorting.task.completion_confirm@v1` 作为任务级收口请求。该请求是取消后的业务对账事实，不是新的物理动作。
- 已创建的 ECS command、Result、WMS response 和 movement report 必须继续按原 identity 消费和记录。
- 取消不把未完成物理动作改写为 `COMPLETED`，也不删除证据。
- 没有未决外部义务时，物料可以以 `CANCELLED` 收口。若已有完整正常完成证据，则以 `COMPLETED` 收口并保留父级取消标记。证据冲突或缺失时，物料或成员进入 `REVIEW`，任务复核查询返回 `review_required=true`，不新增 `REVIEW` task status。
- 取消后的对账责任由 WMS 负责，WES 不因对账未完成卡住后续任务编排。

### 5.5 端到端流程澄清

以下流程以出库为例，入库上架复用同一条任务、货架、BIN、扫码和物料执行链，只替换 WMS operation 和来源目标方向。

1. WMS 发送 `ISSUE`，WES 写入 `sorting_tasks`，并保存原始任务输入。
2. 任务满足执行条件后，WES 发送 `sorting.task.prepare`。
3. WMS 接受后发送 `PLAN_DELTA`。WES 只在成功应用该版本后写入对应的 `sorting_racks`。
4. `sorting_racks` 的成员不要求按数组顺序到位，也不要求 CTU 投箱按数组顺序执行。数组下标只用于稳定展示和同一事务内的幂等定位。
5. WES 根据目标点容量和当前可调度状态挑选入场任务。容量是调度吞吐约束，不能把未到位的货架当成已到位，也不能用旧任务的未回库记录阻塞新任务。
6. 一个货架成员的流程是入场、RCS ACK、搬运中、到位通知、必要时旋转、再次 ACK、离场请求和离场 ACK。对 WES 来说，离场请求已经被 RCS 接受时，sorting 业务生命周期结束。物理回库通知只更新 RackDispatch 和证据记录，不重新打开该任务成员。
7. 每个工作点只保留一个当前在位投影。收到新的到位事实时，旧成员在 `sorting_racks` 中转为 `SUPERSEDED`，记录新旧 RackDispatch identity 和观察时间。旧成员的迟到 ECS、RCS 或 WMS 证据仍按原 identity 消费，不能用旧事实阻塞新成员。
8. KT 五层原料架到位后，WES 请求 `bin.inbound_batch`。WMS 返回的当前货架面 BIN 清单逐行写入 `sorting_bins`，随后为每个可投送 BIN 登记 CTU 搬运。BIN 清单和 CTU 投送均允许无序。
9. BIN 依次经过 SCAN1 和 SCAN2。SCAN1 只校验 `-B` 方向并记录扫码和释放事实。没有投箱记录时，WES 创建物理 arrival 记录并继续按 `NO_TASK` 或 `EXCEPTION` 分类，不能因为缺少投箱记录直接抛出业务错误。方向错误的 BIN 进入 NG 旁路。方向正确的 BIN 到 SCAN2 后，WES 请求出库 `WORK_PLAN`，SMT-MANUAL 使用 `work_admission_decide`，并把返回的物料记录写入 `sorting_materials.origin_source`。
10. SMT-AUTO 以 `outbound.bin.work_plan` 返回的物料为单位执行源侧取料、扫码平台扫码、`outbound.bin.material.decide` 和目标侧放料。当前物料的放料证据未收口时，可以预取下一个 `work_plan`，但不能复用物料 identity。
11. WES 持续请求 `outbound.bin.work_plan`，收到 `NO_WORK` 后释放当前 SCAN2 BIN。`NO_WORK` 只结束该 BIN 的取料授权，不能单独证明物理离场或任务完成。
12. 下一个 BIN 到达 SCAN2 后重复上述流程。若退料架已经有效到位，优先请求 `outbound.rackslot.material.decide`，退料架不构造虚拟 BIN。
13. 当所有可执行 BIN、货架和物料义务都收口后，WES 请求 `sorting.task.completion_confirm`。WMS 的确认结果与本地证据共同决定任务收口。
14. SCAN2 释放后的 BIN 继续经过 SCAN3、SCAN4 和 `Return_batch`。NG BIN 从 SCAN3 旁路进入 NG 区，不进入 SCAN4。SCAN3、SCAN4 的回箱事实不能重新打开已经完成的 BIN member。

WES 只负责自动化编排、identity 绑定、证据记录和可恢复的 pending。库存、业务决定和任务回收由 WMS 负责，设备防呆和物理互锁由 ECS/RCS 负责。WES 不为了等待外部回库而跨任务锁住点位。

## 6. 目标数据模型

本节描述业务字段。PostgreSQL 首版物理结构以 [冻结的建表 SQL](../../../migrations/sorting_materials_v1.sql) 为准，事件时间使用 UTC Unix 毫秒。

- 任务继续使用 AUTO 和 MANUAL 共享的 `sorting_task`。下文的 `sorting_tasks` 表示逻辑任务，AUTO 明细引用 `sorting_task.auto_task_id`。按 task 和 purpose 查找 prepare、completion 请求，不在共享表增加反向引用。
- 本地输入与请求的物理主键名为 `id`。本地主键和相应外键使用整数，延续内部调度、归档和事件引用。WMS operation、ECS command 的外部身份、字段名和类型保持不变。
- 六张新表替换旧 AUTO 明细。代码中入库、出库的类型化 ORM 类映射到同一张物料表和同一张决定轮次表。MANUAL 的独立明细和外部交互证据仍由原模块管理。

### 6.1 `sorting_tasks`

任务是整个排序作业的编排主体。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `task_id` | `varchar(100)` PK | 否 | 外部任务身份 |
| `task_type` | `varchar(32)` | 否 | `AUTO` 或 `MANUAL`。任务身份表由两个 owner 共享 |
| `business_type` | `varchar(32)` | 否 | `inbound` 或 `outbound` |
| `work_line_id` | bigint | 否 | 工作线身份 |
| `workline_code` | `varchar(100)` | 否 | 工作线编码快照 |
| `status` | enum | 否 | `QUEUED`、`PREPARING`、`EXECUTING`、`COMPLETED`、`CANCELLED` |
| `plan_revision` | bigint | 否 | 当前最高已应用计划版本，初始 0 |
| `queue_revision` | bigint | 否 | 队列版本 |
| `dispatch_sequence` | bigint | 否 | 工作线队列顺序 |
| `issued_operation_id` | varchar(200) | 否 | 原始 issued operation identity |
| `issued_at_ms` | bigint | 否 | task issued 事实时间 |
| `issued_snapshot` | jsonb | 否 | 原始任务准入快照 |
| `prepare_request_id` | integer FK | 是 | `sorting.task.prepare` 请求引用 |
| `completion_request_id` | integer FK | 是 | `sorting.task.completion_confirm` 请求引用 |
| `not_before_ms` | bigint | 是 | WMS 允许开始执行的最早时间 |
| `prepare_accepted_at_ms` | bigint | 是 | prepare 成功事实时间 |
| `confirmation_next_check_at_ms` | bigint | 是 | completion confirm 下一次检查时间 |
| `cancelled_at_ms` | bigint | 是 | 取消事实时间 |
| `cancel_operation_id` | varchar(200) | 是 | 最近一次 task 级取消 identity |
| `cancel_basis` | jsonb | 是 | 取消来源、operation、message 和原始快照引用 |
| `completed_at_ms` | bigint | 是 | 任务完成时间 |
| `completion_basis` | jsonb | 是 | 完成条件和引用的 rack/BIN/material/report |
| `direct_obligations_closed_at_ms` | bigint | 是 | task 直接外部义务收口时间 |
| `pending` | boolean | 否 | 是否仍有需要轮询的业务义务 |
| `next_check_at_ms` | bigint | 是 | 下一次公平检查时间 |

约束如下。`plan_revision >= 0`。AUTO 和 MANUAL 共用 task identity、工作线执行槽、task callback 路由、`sorting_racks`、`sorting_bins` 和任务级请求账本。两者在 SCAN2 料箱到位后进入各自的物料处理流程，`sorting_materials` 的使用按业务类型和流程定义。任务完成要求原确认范围内的 rack、BIN、material、必需 report 和 WMS completion confirm 全部收口。第 9.5 节定义的确认期间独立退箱不占用任务执行槽。`CANCELLED` 不表示物理动作完成。

索引如下。

- `(work_line_id, status)`
- `(status, pending, next_check_at_ms)`
- `(task_type, business_type, plan_revision)`
- `(work_line_id, status, dispatch_sequence, issued_operation_id)`

任务复核由 `AutoTaskService.task_review(session, task_id=...)` 按需查询。一次只读查询按任务号查找状态为 `REVIEW` 的物料、BIN、货架，按上述顺序和各自主键升序返回首个原因。物料使用 `review_reason`，BIN 使用 `production_hold_reason`，没有具体原因时分别返回 `MATERIAL_REVIEW`、`BIN_REVIEW`、`RACK_REVIEW`。存在待复核明细时 `review_required=true`，全部解除后返回 `false` 和空原因。两个字段均为查询结果，不增加任务状态或逐盘更新任务主表。

### 6.2 `sorting_task_inputs`

该表保存 task issued、queue_changed、plan_delta 和 cancel 的每次输入。它是输入历史和幂等边界，不用 task 当前列覆盖历史。它不是 `callback_receipt` 或 WMS HTTP 交换日志，完整传输证据仍由平台历史表保存，sorting 账本只保留业务应用所需的 identity、版本、结果和关联快照。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `input_id` | integer PK | 否 | 本地输入身份 |
| `task_id` | varchar(100) FK | 否 | 所属 task |
| `operation` | varchar(128) | 否 | `sorting.task.issued@v1`、`sorting.task.queue_changed@v1`、`sorting.task.plan_delta@v1` 或 `sorting.task.cancel@v1` |
| `operation_id` | varchar(200) | 否 | 原始 callback identity |
| `request_timestamp` | bigint | 否 | 原始请求时间 |
| `received_at_ms` | bigint | 否 | 首次保存时间 |
| `effective_digest` | varchar(128) | 否 | 规范化请求摘要 |
| `request_snapshot` | jsonb | 否 | 完整原始请求 |
| `disposition` | enum | 否 | `APPLIED`、`BLOCKED`、`REJECTED`、`DUPLICATE`、`REVIEW` |
| `block_reason` | varchar(128) | 是 | 阻塞原因 |
| `plan_revision` | bigint | 是 | plan_delta 版本 |
| `queue_revision` | bigint | 是 | queue_changed 版本 |
| `cancel_scope` | enum | 是 | `TASK` 或 `PLAN_MEMBERS` |
| `selector_snapshot` | jsonb | 是 | 精确取消 selector |
| `response_snapshot` | jsonb | 是 | WMS callback 业务响应 |
| `response_recorded_at_ms` | bigint | 是 | 响应保存时间 |
| `canonical_input_id` | integer FK | 是 | 重复输入指向首次 canonical input |
| `applied_at_ms` | bigint | 是 | 实际应用时间 |

约束如下。

- `UNIQUE(operation, operation_id)`。
- 已应用的 plan_delta 在同一 task 下按 `plan_revision` 唯一。
- 只有完全相同的摘要和原始请求才能标记 `DUPLICATE`。
- `PLAN_MEMBERS` 必须保存非空 selector，`TASK` 不得携带成员 selector。

### 6.3 `sorting_task_requests`

该表保存 `sorting.task.prepare@v1` 和 `sorting.task.completion_confirm@v1`。任务完成确认不能被 material 的最终状态替代。它表示未完成的业务意图、重试窗口和业务消费结果，不替代 `wms_http_exchange`、`transport_http_exchange` 或其他平台交互日志。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `request_id` | integer PK | 否 | 本地请求身份 |
| `task_id` | varchar(100) FK | 否 | 所属 task |
| `purpose` | enum | 否 | `PREPARE` 或 `COMPLETION_CONFIRM` |
| `operation` | varchar(128) | 否 | 原始 WMS operation |
| `operation_id` | varchar(200) | 否 | WMS 请求 identity |
| `message_id` | bigint | 否 | 平台 message identity |
| `requested_plan_revision` | bigint | 是 | completion confirm 使用的版本 |
| `request_snapshot` | jsonb | 否 | 完整请求 |
| `response_snapshot` | jsonb | 是 | 完整响应 |
| `request_state` | enum | 否 | `REQUESTED`、`WAITING`、`CONSUMED`、`CONFLICT`、`UNKNOWN` |
| `decision_code` | varchar(64) | 是 | WMS 结果码 |
| `completion_result` | jsonb | 是 | completion confirm 的业务结果快照 |
| `unresolved` | boolean | 否 | 是否仍待消费 |
| `retry_after_ms` | bigint | 是 | 重试间隔 |
| `next_eligible_at_ms` | bigint | 是 | 下一检查时间 |
| `response_recorded_at_ms` | bigint | 是 | 响应保存时间 |
| `consumed_at_ms` | bigint | 是 | 业务消费时间 |

约束和索引如下。

- `UNIQUE(operation, operation_id)`。
- `UNIQUE(message_id)`。
- 同一 task 同时最多一个未解决 PREPARE 和一个未解决 COMPLETION_CONFIRM。
- `COMPLETION_CONFIRM` 的请求快照必须保存当时的 `last_applied_plan_revision` 和 completion basis。

索引使用 `(task_id, purpose, unresolved, next_eligible_at_ms)`。

### 6.4 `sorting_racks`

一行代表任务计划分配的一个货架成员。带面货架成员是货架面，整架来源或直接取料成员不强行伪造 `rack_face`。该表记录任务实际使用的全部货架类型，不限于 KT 五层原料架。

货架类型和任务角色按下表落入同一张表。

| 物理货架 | 典型角色 | `assignment_kind` | 说明 |
|---|---|---|---|
| KT 五层原料架 | BIN 供给面 | `BIN_SOURCE_FACE` | 到位后请求 `bin.inbound_batch` |
| 转运架 | 出库目标面 | `OUTBOUND_TARGET_FACE` | 作为物料放料目标 |
| 退料架 | 出库来源面 | `OUTBOUND_RETURN_FACE` | 直接产生 RackSlot 物料，不生成 BIN |
| 单层来料架 | 入库来源架 | `INBOUND_SOURCE_RACK` | 入库上架的来源事实 |

`rack_array_index`、`face_array_index` 仅是 WMS 计划数组的稳定引用，不能成为到位、投箱或物料执行的顺序条件。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `rack_assignment_id` | integer PK | 否 | 本地货架成员分配身份 |
| `task_id` | varchar(100) FK | 否 | 所属任务 |
| `plan_revision` | bigint | 否 | 计划版本 |
| `plan_input_id` | integer FK | 否 | 应用该成员的 `sorting_task_inputs` |
| `work_line_id` | bigint | 否 | 工作线身份快照 |
| `workline_code` | varchar(100) | 否 | 工作线编码快照 |
| `task_type` | varchar(32) | 否 | 任务类型快照 |
| `assignment_kind` | enum | 否 | `BIN_SOURCE_FACE`、`INBOUND_SOURCE_RACK`、`OUTBOUND_TARGET_FACE`、`OUTBOUND_RETURN_FACE` |
| `rack_id` | varchar(100) | 否 | 货架身份 |
| `rack_face` | varchar(10) | 是 | 货架面，整架来源可以为空 |
| `slot_id` | varchar(100) | 是 | 直接取料储位 |
| `rack_role` | varchar(32) | 否 | `SUPPLY`、`TARGET`、`RETURN` |
| `plan_operation_id` | varchar(200) | 否 | 计划消息 operation identity |
| `plan_snapshot` | jsonb | 否 | 原始 plan_delta 相关字段 |
| `rack_job_id` | varchar(200) | 是 | 公共货架调度 job 引用 |
| `preparation_action_id` | varchar(200) | 是 | ENTER/ROTATE 准备动作引用 |
| `departure_job_id` | varchar(200) | 是 | 公共 RackDispatch 原始离场 job identity |
| `departure_action_id` | varchar(200) | 是 | 原始 `DEPARTURE_DECIDE` 或 `DEPART` action identity |
| `departure_state` | enum | 否 | `NOT_REQUESTED`、`WAITING`、`READY`、`ACCEPTED`、`UNKNOWN`、`CLOSED`、`CLOSED_BY_SCOPE` |
| `departure_submit_operation_id` | varchar(200) | 是 | 原始离场提交 operation identity |
| `departure_submit_message_id` | bigint | 是 | 原始离场提交平台 message identity |
| `departure_result_ref` | varchar(200) | 是 | 离场结果或交接证据引用 |
| `departure_basis` | jsonb | 是 | RackDispatch public port 返回的冻结依据 |
| `departure_observed_at_ms` | bigint | 是 | 最近一次离场事实观察时间 |
| `arrival_state` | enum | 否 | `NOT_REQUESTED`、`REQUESTED`、`ARRIVED`、`FAILED`、`UNKNOWN` |
| `status` | enum | 否 | `PLANNED`、`ACTIVE`、`COMPLETED`、`CANCELLED`、`SUPERSEDED`、`REVIEW` |
| `arrived_at_ms` | bigint | 是 | 到位事实时间 |
| `cancelled_at_ms` | bigint | 是 | 取消事实时间 |
| `cancelled_by_input_id` | integer FK | 是 | 精确取消输入 |
| `cancel_basis` | jsonb | 是 | 取消来源和证据引用 |
| `closed_at_ms` | bigint | 是 | 货架面业务收口时间 |
| `completion_basis` | jsonb | 是 | 面级收口依据 |
| `pending` | boolean | 否 | 是否仍有待办 |
| `next_check_at_ms` | bigint | 是 | 下一检查时间 |

唯一性按成员形态实现。整架成员使用 `(task_id, plan_revision, assignment_kind, rack_id)`，有面成员使用 `(task_id, plan_revision, assignment_kind, rack_id, rack_face)`，带储位成员再包含 `slot_id`。该规则同时适用于 AUTO 和 MANUAL，不能用业务类型引入第二套 identity。`rack_assignment_id` 只用于本地行引用和外部证据关联。成员取消只能改变命中的 assignment row，不能删除行。`SUPERSEDED` 表示同一工作点收到更新的到位事实，旧成员失去当前在位资格，但它的原始外部证据仍需按原 identity 保留和消费。

索引如下。

- `(task_id, plan_revision, status)`
- `(task_id, pending, next_check_at_ms, rack_assignment_id)`
- `(work_line_id, status, pending, next_check_at_ms)`
- `(rack_id, rack_face, status)`

`rack_job_id` 和 `preparation_action_id` 只能保存公共调度返回的稳定身份，不能由业务层拼接或按“当前最新货架 job”猜测。

`departure_*` 是 RackDispatch 的业务投影，不是 RackDispatch 内部表的替代品。离场请求、接纳和结果必须通过公开 port 获取原始 job/action identity。`ACCEPTED` 表示原始离场提交被正式接纳，对 sorting 业务已经足够结束当前货架成员生命周期。`CLOSED` 继续表示 RackDispatch 已按原始 identity 收口。物理回库可以在之后补写记录，不能重新打开 sorting 成员。`DEPARTURE_SUBMISSION_EXPIRED`、未知结果和未解决 predecessor 必须保留 `UNKNOWN` 或 `pending`，但不得阻塞一个已经有新到位事实的点位或新任务。

### 6.5 `sorting_bins`

一行代表一个物理 BIN arrival。`association=TASK` 的行同时代表一个真实 BIN member，它的来源只能是当前货架面到位后消费的 `bin.inbound_batch READY.bins[]`。`NO_TASK` 和 `EXCEPTION` 行只保留物理事实，不进入 material 流程。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `sorting_bin_id` | integer PK | 否 | BIN work 本地身份 |
| `task_id` | varchar(100) FK | 是 | 已关联 task 的 BIN work。NO_TASK arrival 可以为空 |
| `plan_revision` | bigint | 是 | 已关联 task 时的计划版本 |
| `work_line_id` | bigint | 否 | 物理 arrival 所属工作线 |
| `workline_code` | varchar(100) | 是 | 关联 task 的工作线编码快照，NO_TASK 可为空 |
| `task_type` | varchar(32) | 是 | 关联 task 的任务类型快照，NO_TASK 可为空 |
| `sorting_rack_id` | integer FK | 是 | 来源货架面 |
| `arrival_id` | varchar(200) | 否 | BinRoller 原始 arrival identity |
| `device_code` | varchar(100) | 否 | SCAN2 设备快照 |
| `raw_bin_code` | varchar(100) | 否 | 设备原始箱码 |
| `scanned_at_ms` | bigint | 否 | 物理 arrival 的扫码时间 |
| `association` | enum | 否 | `TASK`、`NO_TASK`、`EXCEPTION` |
| `origin_kind` | enum | 否 | `RACK_BATCH`、`DIRECT_BIN` |
| `bin_member_ref` | varchar(200) | 是 | `bin.inbound_batch` 中的 member identity，`TASK` 必填 |
| `bin_code` | varchar(100) | 是 | BIN 编码，`TASK` 必填 |
| `bin_location` | varchar(100) | 是 | WMS 原始 BIN 位置 |
| `cell_id` | varchar(100) | 是 | 当前工作 Cell |
| `inbound_batch_operation_id` | varchar(200) | 否 | 原批次 operation identity |
| `inbound_snapshot` | jsonb | 否 | 原始 member 及批次快照 |
| `arrival_snapshot` | jsonb | 否 | BinRoller passage 和 SCAN2 arrival 快照 |
| `status` | enum | 否 | `PENDING`、`AT_SCAN2`、`COMPLETED`、`CANCELLED`、`REVIEW`、`SUPERSEDED` |
| `confirmation_operation_id` | varchar(200) | 是 | 仅确认期间独立退箱关联的原 completion_confirm 身份，内部使用 |
| `scan2_release_ref` | varchar(200) | 是 | SCAN2 release 的 ECS/业务证据引用 |
| `scan2_release_command_code` | varchar(200) | 是 | 原 release command identity |
| `scan2_release_result_snapshot` | jsonb | 是 | 原始 release Result 快照 |
| `scan2_release_consumed_at_ms` | bigint | 是 | release Result 被业务消费的时间 |
| `scan2_released_at_ms` | bigint | 是 | SCAN2 release 成功时间 |
| `cancelled_at_ms` | bigint | 是 | BIN 取消时间 |
| `cancel_basis` | jsonb | 是 | 取消来源和证据引用 |
| `completion_basis` | jsonb | 是 | SCAN2 release 证据 |
| `pending` | boolean | 否 | 是否仍有待办 |
| `next_check_at_ms` | bigint | 是 | 下一检查时间 |

唯一约束如下。`UNIQUE(work_line_id, arrival_id)` 保证物理 arrival 幂等。已关联 task 的 BIN 另有部分唯一约束 `UNIQUE(task_id, plan_revision, bin_code)` 和 `UNIQUE(task_id, plan_revision, bin_member_ref)`，防止同一计划版本重复创建 BIN member。

任务内有效 BIN 按 `task_id`、`plan_revision` 和 `bin_code` 唯一确定。仅 `RACK_BATCH` 还要求 `sorting_rack_id`、`bin_member_ref` 和原批次依据。直接到位的 `DIRECT_BIN` 不构造货架身份。`NO_TASK`、`EXCEPTION` 只记录物理 arrival 和异常依据，不得被物料流程当作 WMS BIN member。

索引如下。

- `(task_id, plan_revision, status)`，只用于已关联 task 的 BIN work。
- `(task_id, pending, next_check_at_ms, sorting_bin_id)`。
- `(work_line_id, status, pending, next_check_at_ms)`，仅用于物理 arrival 和跨 task 的受控恢复检查。

状态规则如下。

- 写入 `RACK_BATCH` 时必须能通过 `sorting_rack_id`、`inbound_batch_operation_id` 和 member 的 `source_locator` 证明 BIN 属于当前货架面。物理 arrival 关联通过 `arrival_id` 和 BinRoller 原始记录证明，不能按箱码或时间猜测。
- SCAN2 release 的原成功结果被消费后，在同一事务写 `scan2_release_result_snapshot`、`scan2_release_consumed_at_ms`、`status=COMPLETED`、`scan2_released_at_ms` 和 `completion_basis`。只有写入消费时间才算业务已消费，收到 ACK 或创建 command 不算完成。
- SCAN3/SCAN4 不更新为未完成，也不创建新的 BIN member。
- 取消只写取消事实，不清除原批次或 SCAN2 证据。

### 6.6 `sorting_materials`

一行代表一次物料执行工作项，覆盖一个授权到最终反馈的生命周期。

#### 6.6.1 主体、授权和来源

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `material_id` | integer PK | 否 | 本地物料 work 身份 |
| `task_id` | varchar(100) FK | 否 | 所属任务 |
| `work_line_id` | bigint | 否 | 工作线身份快照 |
| `workline_code` | varchar(100) | 否 | 工作线编码快照 |
| `task_type` | varchar(32) | 否 | 任务类型快照 |
| `plan_revision` | bigint | 否 | 授权所属计划版本 |
| `flow_kind` | enum | 否 | `PUTAWAY`、`OUTBOUND_BIN`、`OUTBOUND_RACKSLOT` |
| `grant_kind` | enum | 否 | `WORK_PLAN`、`NEXT_SOURCE_ACTION`、`EMPTY_RETRY` |
| `grant_round_id` | integer FK | 否 | 产生授权的决定轮次 |
| `grant_operation_id` | varchar(200) | 否 | 原 WMS operation identity |
| `grant_snapshot` | jsonb | 否 | 完整授权快照 |
| `authorized_by_material_id` | integer FK | 是 | `NEXT_SOURCE_ACTION` 的父 material |
| `source_kind` | enum | 否 | `RACK_BIN_CELL`、`BIN_CELL`、`RACK_SLOT` |
| `sorting_rack_id` | integer FK | 是 | 来源货架面 |
| `sorting_bin_id` | integer FK | 是 | 来源 BIN work |
| `source_rack_id` | varchar(100) | 是 | 实际来源货架 |
| `source_rack_face` | varchar(10) | 是 | 实际来源面 |
| `source_slot_id` | varchar(100) | 是 | RackSlot 来源储位 |
| `source_bin_code` | varchar(100) | 是 | 实际来源 BIN |
| `source_cell_id` | varchar(100) | 是 | 实际来源 Cell |
| `source_locator_snapshot` | jsonb | 否 | 来源完整快照 |
| `source_params` | jsonb | 否 | WMS/ECS 来源参数 |
| `source_rack_job_id` | varchar(200) | 是 | 来源货架的 RackDispatch job identity |
| `source_preparation_action_id` | varchar(200) | 是 | 来源 ENTER/ROTATE action identity |

来源约束如下。

- `PUTAWAY` 必须是 `RACK_BIN_CELL`，`sorting_rack_id` 和 `sorting_bin_id` 都非空。BIN identity 必须指向当前到位且已通过 `bin.inbound_batch` 关联的 BIN work。
- `OUTBOUND_BIN` 必须是 `BIN_CELL`，`sorting_bin_id`、`source_bin_code`、`source_cell_id` 非空，不能填来源货架面。
- `OUTBOUND_RACKSLOT` 必须是 `RACK_SLOT`，`sorting_rack_id`、`source_rack_id`、`source_rack_face`、`source_slot_id` 非空，不能填 BIN。
- putaway 的 `source_racks[]` 只保存于本次决定 round 的请求快照和可选 `next_source_action`，不能改写当前 material 的实际来源。
- `EMPTY_RETRY` 不直接由不存在的 material 产生。它必须引用一个 `EMPTY_DECIDE` round，该 round 保存零数量 PICK Result 和 WMS `RETRY` 授权。

#### 6.6.2 扫码和决定

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `barcode` | text | 是 | 原始完整条码 |
| `scanned_at_ms` | bigint | 是 | 原始扫码时间 |
| `thickness_mm` | numeric | 是 | ECS 实测厚度 |
| `scan_revision` | integer | 否 | 同一 PICK 下的扫码版本 |
| `scan_event_ref` | varchar(200) | 是 | SCAN_COMPLETED 证据引用 |
| `scan_attempt_count` | integer | 否 | 扫码尝试数 |
| `platform_scan_revision` | integer | 否 | 设备平台扫码版本 |
| `platform_scan_event_ref` | varchar(200) | 是 | 平台扫码事件 identity |
| `scan_basis` | jsonb | 是 | 扫码来源和关联依据 |
| `source_arrival_snapshot` | jsonb | 是 | 原始 PICK、设备和 arrival 关联快照 |
| `decision_state` | enum | 否 | `NOT_REQUESTED`、`PENDING`、`WAITING`、`ACCEPTED`、`REJECTED`、`BARCODE_RESCAN` |
| `current_decision_round_id` | integer FK | 是 | 当前决定轮次 |
| `final_decision_round_id` | integer FK | 是 | 最终决定轮次 |
| `decision_operation_id` | varchar(200) | 是 | 当前最终或原始 operation identity |
| `decision_message_id` | varchar(200) | 是 | 平台 WMS message identity |
| `decision_attempt_count` | integer | 否 | 决定请求轮数 |
| `decision_next_eligible_at_ms` | bigint | 是 | WAIT 下一次可请求时间 |
| `business_exception_code` | text | 是 | WMS 业务异常码 |
| `source_disposition` | enum | 是 | `CONTINUE` 或 `CLOSE` |

同一 material 只能有一个最终 `ACCEPT` 或 `REJECT`。WAIT 可以形成新的决定 round，但不得改写已经终局的决定。

#### 6.6.3 后继授权

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `next_source_action` | jsonb | 是 | putaway ACCEPT 返回的完整后继授权 |
| `next_source_action_digest` | varchar(128) | 是 | 规范化内容摘要，用于幂等核对 |
| `next_source_action_consumed_at_ms` | bigint | 是 | 后继授权消费时间 |
| `next_source_material_id` | integer FK | 是 | 由该授权创建的后继 material |

`next_source_action` 不是“建议”，而是一次性业务授权。后继 material 创建时必须完成以下步骤。

1. 锁定父 material。
2. 校验授权未消费且内容完整。
3. 写入后继 material，`grant_kind=NEXT_SOURCE_ACTION`、`authorized_by_material_id=父 material_id`。
4. 在同一事务写消费时间和后继 identity。

任何步骤失败都回滚。重复唤醒只能读取 `next_source_material_id`，不能重新创建后继。

#### 6.6.4 目标和准备

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `target_kind` | enum | 是 | 最终决定前为空。 `BIN_CELL`、`RACK_SLOT`、`NG_ZONE` |
| `target_bin_code` | varchar(100) | 是 | putaway 正常目标 BIN |
| `target_cell_id` | varchar(100) | 是 | putaway 正常目标 Cell |
| `target_rack_id` | varchar(100) | 是 | 正常目标货架 |
| `target_rack_face` | varchar(10) | 是 | 正常目标面 |
| `target_slot_id` | varchar(100) | 是 | 正常目标储位 |
| `target_zone_code` | varchar(100) | 是 | NG 目标区域 |
| `target_locator_snapshot` | jsonb | 是 | WMS 原始目标快照 |
| `target_params` | jsonb | 是 | 设备需要的动态目标参数 |
| `target_preparation` | enum | 是 | `ROTATE`、`REPLACE` |
| `target_rack_job_id` | varchar(200) | 是 | 目标货架的 RackDispatch job identity |
| `target_preparation_action_id` | varchar(200) | 是 | 公共货架准备动作引用 |
| `target_preparation_state` | enum | 是 | `NOT_REQUIRED`、`PENDING`、`APPLIED`、`FAILED`、`UNKNOWN` |

约束如下。

- putaway `ACCEPT` 只能是 `BIN_CELL`。
- outbound `ACCEPT` 只能是 `RACK_SLOT`。
- 任意 `REJECT` 只能是 `NG_ZONE`。
- `REJECT` 不写正常 target 字段。
- `target_params` 保留 WMS 原值，WES 不根据前盘结果自行计算层数、深度或容量。
- RackSlot 的目标准备只有在公共 RackDispatch 返回的 action phase 为 `APPLIED`、其 outcome.status 为 `SUCCEEDED`，且实际 point 和 face 与目标严格一致时，才允许 PUT。

#### 6.6.5 ECS 执行和物理结果

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `execution_state` | enum | 否 | `NOT_STARTED`、`PICKING`、`AT_SCAN`、`TARGET_PREPARING`、`PUT_PENDING`、`PUTTING`、`PUT_SUCCEEDED`、`FAILED`、`UNKNOWN` |
| `pick_state` | enum | 否 | `NOT_REQUESTED`、`PENDING`、`SENT`、`SUCCEEDED`、`FAILED`、`UNKNOWN` |
| `pick_call_key` | varchar(200) | 是 | ECS call key |
| `pick_command_code` | varchar(200) | 是 | ECS command identity |
| `pick_result_ref` | varchar(200) | 是 | ECS result evidence 引用 |
| `pick_consumed_at_ms` | bigint | 是 | result 消费时间 |
| `put_state` | enum | 否 | `NOT_REQUESTED`、`PENDING`、`SENT`、`SUCCEEDED`、`FAILED`、`UNKNOWN` |
| `put_call_key` | varchar(200) | 是 | ECS call key |
| `put_command_code` | varchar(200) | 是 | ECS command identity |
| `put_result_ref` | varchar(200) | 是 | ECS result evidence 引用 |
| `put_consumed_at_ms` | bigint | 是 | result 消费时间 |
| `physical_failure_code` | text | 是 | 设备失败码 |
| `physical_failure_basis` | jsonb | 是 | 失败和未知依据 |
| `source_closed_basis` | jsonb | 是 | 来源 `CLOSE` 的业务依据 |
| `physical_closure_basis` | jsonb | 是 | 物理收口依据 |
| `direct_obligations_closed_at_ms` | bigint | 是 | 直接义务收口时间 |

ACK、command 创建、transport 创建、设备 online、预计到位都不能单独把物理状态改为成功。`PUT_SUCCEEDED` 必须来自匹配 material identity 的 ECS Result，且满足本业务要求的成功数量和结果字段。

#### 6.6.6 movement report

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `report_required` | boolean | 否 | 是否必须向 WMS 报告 |
| `report_state` | enum | 否 | `NOT_REQUIRED`、`PENDING`、`RECORDED`、`DUPLICATE`、`UNKNOWN`、`CONFLICT` |
| `report_operation_id` | varchar(200) | 是 | report operation identity |
| `report_message_id` | bigint | 是 | report message identity |
| `report_response_ref` | varchar(200) | 是 | WMS report 响应证据引用 |
| `report_sent_at_ms` | bigint | 是 | report 发送时间 |
| `report_consumed_at_ms` | bigint | 是 | report 结果消费时间 |
| `report_basis` | jsonb | 是 | report 收口依据 |

`RECORDED` 和 `DUPLICATE` 都是业务成功收口。未知或冲突必须保留待办，不能伪造成功。

#### 6.6.7 业务状态、取消和轮询

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `business_status` | enum | 否 | `OPEN`、`COMPLETED`、`CANCELLED`、`REVIEW` |
| `parent_cancelled_at_ms` | bigint | 是 | 父级取消观察时间 |
| `parent_cancel_operation_id` | varchar(200) | 是 | 父级取消 identity |
| `parent_cancel_basis` | jsonb | 是 | 父级取消来源和引用 |
| `completion_basis` | jsonb | 是 | 业务完成依据 |
| `completed_at_ms` | bigint | 是 | 业务完成时间 |
| `review_reason` | varchar(128) | 是 | 进入人工审查的原因 |
| `pending` | boolean | 否 | 是否仍需继续消费或轮询 |
| `next_check_at_ms` | bigint | 是 | 下一检查时间 |

推荐索引如下。

- `(task_id, plan_revision, flow_kind, business_status)`
- `(task_id, pending, next_check_at_ms, material_id)`
- `(task_id, source_kind, source_rack_id, source_bin_code, source_cell_id)`
- `(task_id, decision_state, decision_next_eligible_at_ms)`
- `(task_id, report_state, pending, next_check_at_ms)`
- `(flow_kind, execution_state, pick_state, put_state)`

同一授权轮次只能生成一个工作项。数据库对 `grant_round_id` 和 `authorized_by_material_id` 分别设置唯一约束，保证同一 READY、EMPTY_RETRY 或 next_source_action 只能创建一个后继。同一格可连续取多盘，每个新 PICK 的扫码版本都可从 1 开始，所以来源位置和扫码版本仅用于检索，不能替代授权身份。

### 6.7 `sorting_decision_rounds`

该表保存 WMS 工作计划、空取决定和 material.decide 的完整轮次，包含 WAIT 链和最终结果。它不是 HTTP exchange 的替代品。`sorting_task_requests` 负责 task prepare 和 completion confirm，两者不能混入此表。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `decision_round_id` | integer PK | 否 | 本地决定轮次身份 |
| `task_id` | varchar(100) FK | 否 | 所属 task |
| `purpose` | enum | 否 | `WORK_PLAN`、`EMPTY_DECIDE`、`MATERIAL_DECIDE` |
| `subject_kind` | enum | 否 | `RACK_MEMBER`、`BIN` 或 `MATERIAL` |
| `sorting_rack_id` | integer FK | 是 | rack subject |
| `sorting_bin_id` | integer FK | 是 | BIN subject |
| `material_id` | integer FK | 是 | material subject |
| `flow_kind` | enum | 是 | `PUTAWAY`、`OUTBOUND_BIN`、`OUTBOUND_RACKSLOT` |
| `stage_key` | varchar(200) | 否 | 同一主体的稳定阶段键 |
| `round_no` | integer | 否 | 阶段轮次，从 1 开始 |
| `normal_continuation` | boolean | 否 | 是否为已授权正常续问 |
| `operation` | varchar(128) | 否 | WMS operation 名称 |
| `operation_id` | varchar(200) | 否 | WMS 请求 identity |
| `message_id` | bigint | 否 | 平台 message identity |
| `previous_round_id` | integer FK | 是 | WAIT 或续问前一轮 |
| `request_snapshot` | jsonb | 否 | 完整 WMS 请求 |
| `source_rack_bindings` | jsonb | 是 | 来源架与公共调度 action 的冻结关联 |
| `response_snapshot` | jsonb | 是 | 完整 WMS 响应 |
| `round_state` | enum | 否 | `REQUESTED`、`WAITING`、`ACCEPTED`、`REJECTED`、`RETRY`、`SOURCE_DONE`、`UNKNOWN`、`CONFLICT` |
| `result` | enum | 是 | `READY`、`ACCEPT`、`REJECT`、`WAIT`、`RETRY`、`SOURCE_DONE`、`NO_WORK` |
| `unresolved` | boolean | 否 | 是否仍待消费 |
| `retry_after_ms` | bigint | 是 | WAIT 的重试间隔 |
| `next_eligible_at_ms` | bigint | 是 | 下一检查时间 |
| `requested_at_ms` | bigint | 否 | 请求时间 |
| `response_received_at_ms` | bigint | 是 | 响应保存时间 |
| `consumed_at_ms` | bigint | 是 | 业务消费时间 |
| `error_code` | varchar(128) | 是 | 技术错误或冲突码 |

主体约束如下。

- `WORK_PLAN` 可以关联 BIN 或货架成员，不能关联 material。`outbound.return_rack.work_plan@v1` 必须使用 `RACK_MEMBER`，不能创建虚构 BIN。
- `EMPTY_DECIDE` 可以关联 BIN、货架成员或 material 的来源主体，不能凭空创建 material。
- `MATERIAL_DECIDE` 必须关联一个 material。
- `previous_round_id`、`task_id`、subject identity 和 `operation` 必须属于同一 owner 和同一任务。

operation 允许以下集合。

```text
putaway.work_plan@v1
outbound.bin.work_plan@v1
outbound.return_rack.work_plan@v1
putaway.source.empty_decide@v1
outbound.source.empty_decide@v1
putaway.material.decide@v1
outbound.bin.material.decide@v1
outbound.rackslot.material.decide@v1
```

约束和索引如下。

- `UNIQUE(operation, operation_id)`。
- `UNIQUE(task_id, purpose, stage_key, round_no)`。
- 同一 `task_id + purpose + stage_key` 最多一个 `unresolved` round。
- `(task_id, subject_kind, stage_key, round_no DESC)`。
- `(task_id, unresolved, next_eligible_at_ms, decision_round_id)`。

WMS 的 `operation_id` 是 WMS 请求幂等 identity，不使用第一阶段 PICK 的 `command_code` 作为 material.decide 主键。PICK command、PUT command、WMS operation 和本地 material 各自保留身份，通过显式外键或引用关联。

### 6.8 旧实体边界

本次不把任何旧 `smt_auto_*` 或 `smt_manual_*` 实体带入新模型，也不做旧表迁移映射、兼容视图、兼容写入口或回填目标。新模型只由本 SPEC 定义的业务表组成。人工流程另行定义，不与 AUTO material 共用状态机。

## 7. 三类 material.decide 的统一点和差异点

### 7.1 统一点

三类流程都遵循以下步骤。

1. 校验当前授权和来源身份。
2. 记录完整 request snapshot，并创建 `sorting_decision_rounds`。
3. 通过 WMS reliable outbox 发送决定请求。
4. 保存完整 response snapshot 和平台 evidence reference。
5. `WAIT` 形成下一轮，保持同一 material 和同一业务扫码事实。
6. 最终 `ACCEPT` 或 `REJECT` 只允许一次。
7. ACCEPT 保存目标和可选准备动作，然后执行 PUT。
8. REJECT 保存 NG 目标和来源处置，然后执行 NG PUT。
9. 消费匹配的 ECS Result。
10. 按 flow 规则发送或跳过 movement report。
11. 在所有必需外部证据收口后更新 material 和父级状态。

WES 不根据条码、时间邻近、最近货架或最近 command 猜测关联。没有唯一关联就保留 `UNKNOWN` 或 `CONFLICT`。

### 7.2 差异表

| 项目 | `putaway.material.decide@v1` | `outbound.bin.material.decide@v1` | `outbound.rackslot.material.decide@v1` |
|---|---|---|---|
| 触发 | BIN 到 SCAN2，入库取料扫码完成 | BIN 到出库工作位，取料扫码完成 | return rack 到退料架工作位，直接取指定货架储位 |
| 来源 | `rack + bin + cell` | `bin + cell` | `rack + face + slot` |
| 业务来源类型 | `RACK_BIN_CELL` | `BIN_CELL` | `RACK_SLOT` |
| 请求额外字段 | `target_bin_code`、`source`、`source_racks[]` | 无 | 无 |
| ACCEPT 目标 | `target`，含 BIN 动态参数 | `target_locator`，含目标 RackSlot | `target_locator`，含目标 RackSlot |
| 目标准备 | 按入库目标参数执行，不使用 outbound `target_preparation` | 可选 `ROTATE`/`REPLACE` | 可选 `ROTATE`/`REPLACE` |
| 后继授权 | 可返回并必须消费 `next_source_action` | 不允许携带 `next_source_action` | 不允许携带 `next_source_action` |
| REJECT disposition | `CONTINUE` 或 `CLOSE`，`SOURCE_CELL_MISMATCH` 只能 `CLOSE` | `CONTINUE` 或 `CLOSE` | 只能 `CLOSE` |
| `BARCODE_INVALID` | 同一 PICK 重扫，不进 NG | 进入 NG，不重扫 | 进入 NG，不重扫 |
| ACCEPT report | 必须发送 putaway movement report | 必须发送 outbound movement report | 必须发送 outbound movement report |
| 普通 REJECT | NG PUT 成功后不发送 putaway report | NG PUT 成功后发送 outbound report | NG PUT 成功后发送 outbound report |
| NG 目标 | `STATION_NG` | WMS `ng_locator` | WMS `ng_locator` |

### 7.3 response 结构处理

三类响应不强行转换成一个同形 JSON。统一层只提取以下业务投影。

```text
result
business_exception_code?
source_disposition?
target_kind?
target_locator?
target_params?
next_source_action?
retry_after_ms?
```

完整原文保存在 `sorting_decision_rounds.response_snapshot`。putaway 的 `target` 和 `next_source_action` 结构与 outbound 的 `target_locator` 不同，不能互相套用。RackSlot 的源身份和 outbound BIN 的 `bin_code/cell_id` 也不能互相填充。

每个 operation 使用自己的 request/response adapter。adapter 必须对正式字段做类型和分支校验，保留原始 snapshot，并把参与内部路由的已知字段投影到明确列。未知额外字段按现有正式契约忽略其业务含义，但不得因为通用模型的 `extra="ignore"` 丢失原始 snapshot，也不得把一个方向的字段静默投影到另一个方向。`business_exception_code` 既要保留在 snapshot，也要在正式响应提供时投影到 `sorting_materials.business_exception_code`。

当前正式文档把 outbound `BARCODE_INVALID` 描述为重新扫码。本 SPEC 冻结的是 WES 内部执行策略，不能改动现有 WMS/ECS wire/payload。实现新 schema 和新服务时，继续使用现有 `REJECT` response 和既有字段，在 WES 内部将 outbound `BARCODE_INVALID` 路由为 `NG PUT -> outbound movement_report`。如果现有 response 无法可靠识别该分支，必须保持原重扫行为并单独走协议变更流程。

### 7.4 外部 operation 的业务主体

每个 operation 都必须带上它实际作用的主体，不能使用“当前 task”或“最近一次 material”代替主体身份。

| operation | 业务主体 |
|---|---|
| `putaway.work_plan@v1` | `sorting_bins` 中的 BIN |
| `outbound.bin.work_plan@v1` | `sorting_bins` 中的 BIN |
| `outbound.return_rack.work_plan@v1` | `sorting_racks` 中的 return rack member |
| `putaway.source.empty_decide@v1` | 物料来源 BIN 或来源货架成员 |
| `outbound.source.empty_decide@v1` | 物料来源 BIN 或 return rack member |
| 三类 `material.decide` | 一个 `sorting_materials` work |
| `putaway.material.movement_report@v1`、`outbound.material.movement_report@v1` | 一个已完成 PUT 的 `sorting_materials` work |
| `sorting.task.completion_confirm@v1` | 一个 `sorting_tasks` task |

operation identity、message identity 和对应主体必须在同一业务事务中落库。HTTP 交换记录仍由平台 evidence 保存，业务表只保存稳定引用和必要快照。

## 8. 状态机

### 8.1 决定轮次

```text
REQUESTED
   ├─ response ACCEPT ──> ACCEPTED
   ├─ response REJECT ──> REJECTED
   ├─ response WAIT ────> WAITING ──(到期)──> 新 REQUESTED
   ├─ unknown/timeout ──> UNKNOWN ──(恢复原 identity)──> ACCEPTED/REJECTED/WAITING
   └─ identity conflict ─> CONFLICT
```

技术未知只能恢复原 operation identity 和原请求，不以新 identity 伪造新的业务决定。

工作计划和空取 round 的业务结果必须单独处理。

- `WORK_PLAN/READY` 只授予一次 READY material grant。没有 READY 不得创建 material。
- `WORK_PLAN/NO_WORK` 只结束当前 BIN 或货架成员的取料授权，不证明物理离场或 task 完成。
- `EMPTY_DECIDE/RETRY` 只授予一次 `EMPTY_RETRY`。它引用零数量 PICK Result，不创建虚构 material。
- `EMPTY_DECIDE/SOURCE_DONE` 关闭当前来源的后续取料义务，不改写已经完成的 material。
- `WAIT` 只在 `next_eligible_at_ms` 到期后续问。回调和周期扫描都必须复用同一 round 链。

任务级状态还必须经过 WMS completion confirm。

```text
QUEUED -> PREPARING -> EXECUTING
EXECUTING -> (业务事实完整 + completion_confirm=COMPLETED) -> COMPLETED
QUEUED/PREPARING/EXECUTING -> CANCELLED
CANCELLED -> (取消收口证据完整) -> CANCELLED
```

`completion_confirm` 返回 `PLAN_REVISION_STALE`、`BUSINESS_IN_PROGRESS` 或未知结果时，task 保持 `pending`。task 取消后的 completion confirm 允许记录取消收口，但不能把未消费的物理 command/result 当作完成。

### 8.2 物料主状态

```text
OPEN
 ├─ 授权有效 + 所有 ECS/WMS/report 证据收口 ──> COMPLETED
 ├─ 父级取消 + 无未决外部义务 ───────────────> CANCELLED
 ├─ 证据冲突、无法唯一关联或不可恢复未知 ────> REVIEW
 └─ 其余情况 ───────────────────────────────> OPEN
```

`parent_cancelled_at_ms` 可以在任何阶段写入，但不会直接触发 `COMPLETED`。`execution_state`、`decision_state` 和 `report_state` 继续表达各自真实阶段。

### 8.3 执行状态

```text
NOT_STARTED -> PICKING -> AT_SCAN
AT_SCAN -> TARGET_PREPARING -> PUT_PENDING -> PUTTING -> PUT_SUCCEEDED
AT_SCAN -> FAILED
PICKING/PUTTING -> UNKNOWN
UNKNOWN -> 原 command/result 证据恢复后回到对应确定状态
```

- `PICKING` 和 `PUTTING` 的成功必须由匹配的 ECS Result 证明。
- `UNKNOWN` 不得通过重新创建 command 消除。
- 已发送 command 的父级取消不删除 command，不替换 call key。

### 8.4 movement report 状态

```text
NOT_REQUIRED -> (业务结束)
PENDING -> RECORDED
PENDING -> DUPLICATE
PENDING -> UNKNOWN -> RECORDED/DUPLICATE
PENDING -> CONFLICT -> REVIEW
```

### 8.5 BIN 状态

```text
PENDING -> AT_SCAN2 -> COMPLETED
PENDING/AT_SCAN2 -> CANCELLED
任何状态 -> REVIEW 仅限关联或证据冲突
早扫观察 REVIEW -> SUPERSEDED 仅限同一成员授权后有效重扫，或精确撤回且证实未投送
```

未投送的早扫保留原回调和到位证据。只有早扫已唯一指向一个待投送成员、同任务同线同设备同码发生更新的扫码、且原批次清单和实际投送游标或已登记搬运指令能证明授权时，才受理新扫码并关联原成员。早扫记录保存新到位引用，以 `SUPERSEDED` 退出复核，不伪造取消或 ECS 放行。原通行记录仍可消费尚未到达的 SCAN1 Result。未获授权的重复扫码仍幂等，冲突继续复核。

对唯一指向同一成员的早扫，按任务、工作线、原成员 ID、设备和原始箱码复用首次通行与复核记录。首次回调、到位时间和 SCAN1 责任保持原样。授权前后续扫码只在时间更新时写入 `exception_basis.latest_scanned_at`，缺省取首次观察时间。每次回调按原协议保留证据。即使中间穿插其他 BIN，迟到或等时事件也不得另建通行、占用成员或触发 WORK_PLAN。仅在获得投送授权后收到严格晚于已观察最大时间的扫码，才可关联该成员。未撤回成员正常登记一次首问。若更高版本已对同码 BIN 取得投送授权，必须重新核对授权成员的唯一性。仅有新成员获授权时，绑定新成员并保留旧版独立复核，禁止借新到位解除旧版观察。

未投送时精确撤回，只有原始 READY 清单、任务、供给面版本、BIN 和撤回输入均匹配，且早扫唯一指向该已撤回成员，才可在供给面关闭事务中解除早扫复核。要求投送游标为零，无搬运步骤、在途请求、生产到位或放行指令。观察保留原成员和撤回输入引用，成员保持 CANCELLED，不计入实际投送数，原 SCAN1 待办继续消费。缺少上述依据时仍保留复核。

已投送或原搬运指令已登记时，撤回本身不能解除早扫复核。收到有效重扫后，须核实原 READY 清单和投送范围、同一任务同一版本的货架分配、原 BIN 及其 `PLAN_MEMBERS` 撤回输入与货架撤回引用一致，且没有已登记的放行指令。将新到位绑定到原 CANCELLED 成员，原观察以 SUPERSEDED 退出复核并引用新到位。不得新增 WORK_PLAN、PICK、放行或虚构 Result。原 SCAN1 继续独立消费。缺少撤回证据时保留复核并复用原通行。其余条件满足时允许登记 completion_confirm，成功后同线下一任务可进入准备。

SCAN2 release 的成功消费是唯一的 BIN 业务完成转换。SCAN3/SCAN4 只能写独立退箱证据。

### 8.6 货架点位投影

`sorting_racks` 不建立跨任务的物理占位锁。到位事实按工作线和点位形成当前投影，同一点位新的有效到位事实优先。旧成员进入 `SUPERSEDED`，保留 `terminal_basis` 中的新旧 RackDispatch identity。旧成员在 sorting 业务表中的 `pending` 可以结束，原始 RackDispatch 和平台证据仍按自己的 identity 继续消费。它们不再表示该点位仍被旧任务占用。

## 9. 收口规则

### 9.1 正常 ACCEPT

1. WMS 返回最终 ACCEPT。
2. 保存目标原值和设备参数。
3. 必要时准备目标货架，保存准备动作 identity。
4. 下发 PUT。
5. 消费匹配成功 Result。
6. 按 flow 发送 movement report。
7. report 为 `RECORDED` 或 `DUPLICATE` 后 material 才能正常完成。

### 9.2 普通 REJECT

1. 保存 `REJECT`、`ng_locator` 和 `source_disposition`。
2. 下发扫码平台到 NG 的 PUT。
3. 消费成功 Result。
4. putaway 普通 REJECT 不发 movement report。
5. outbound BIN 和 outbound RackSlot 的 REJECT，包括 outbound `BARCODE_INVALID`，发送 outbound movement report。
6. `source_disposition=CLOSE` 只关闭当前来源 member，不推定整个任务、BIN 或货架面完成。

### 9.3 putaway `BARCODE_INVALID`

- 保持同一个 `material_id`、同一个 PICK command 和同一个物理盘身份。
- 每次新扫码写入新的 `scan_revision` 和扫码证据。
- 形成新的 putaway material.decide round。
- 不生成 NG PUT，不发 NG report。
- 直到 WMS 最终 ACCEPT 或其他明确 REJECT，禁止沿旧条码或旧决定推进。

### 9.4 outbound `BARCODE_INVALID`

- 从既有 WMS `REJECT` response snapshot 读取已经定义的异常标识，并在内部记录 `business_exception_code=BARCODE_INVALID`。不得为此向正式 response 增加字段或改变字段必填性。
- 以 `REJECT` 进入 NG 目标。
- 不创建第二个 material，不重做 PICK，不等待第二次扫码。
- NG PUT 成功后发送 outbound movement report。
- report 收口后按 BIN 的 `CONTINUE/CLOSE` 或 RackSlot 的 `CLOSE` 继续父级编排。

### 9.5 完成确认与本地完成

现场 WMS 收到有效的 `completion_confirm` 即收尾，回收未完成项目供后续任务重新分配，固定返回 `COMPLETED`。WES 在发送前核验本地工作，不能依靠 WMS 拦截提前收尾。确认依据只冻结已应用计划身份和对应的执行事实。同版成员撤回、无匹配成员的撤回和重复通知不产生新的计划义务，保留其记录，不重发确认。新任务按自身任务号和新授权启动。未使用的目标架以 `UNUSED_TARGET` 记录业务收口，保留原到位状态。

现场行为不改变正式报文约定。未收到有效响应时不能推定成功，原响应出现不同的已定义分支时仍按协议消费。

原生产终局和唯一 SCAN2 放行意图已同事务保存，且其他前置满足时，即可登记 `sorting.task.completion_confirm`。WMS 返回 COMPLETED 后保存原响应、身份和首次记录时间。只要任一必要的直接执行义务仍未闭合，任务保持 EXECUTING，继续复核同一份确认，禁止重发。复核发现同一身份的响应与首次记录不一致时保留原快照并返回冲突。原确认范围内的应放行 BIN 必须消费严格匹配、无 hold、无需对账的原成功 Result 才能完成本地任务。SCAN3/4 退箱独立推进。

登记确认和复核成功响应时，检查本任务高于已应用版本的 `BLOCKED plan_delta`。仍待重验的 `MISSING_REVISION`、`PREPARE_PENDING` 和 `WORKLINE_DISABLED` 都阻止收尾。WMS 补齐缺版并沿原身份重报后重新判定。已应用、被覆盖、重复或确定拒绝的输入不产生额外等待。

原身份、摘要、请求时间和原回执都匹配的待重验输入，若重验明确拒绝，先回滚尝试应用计划的写入，再将原输入标为 REJECTED、清除阻塞原因并与 422 回执同事务提交。计划版本不变。外层回滚同时保留原阻塞和原回执，提交后重报复用拒绝结果。身份冲突或仍缺版不得解除等待。

确认期间同版新到且尚未申请首轮 WORK_PLAN 的有效 BIN 按以下规则处理，覆盖原接口文档 §3.7.3 中该类 BIN 暂缓首问的时序。操作名称、字段和报文类型保持不变。

1. 保存原任务与未决确认身份，按方向正常登记一次 `outbound.bin.work_plan@v1` 或 `putaway.work_plan@v1`。重复扫码复用原到位。缺少有效投送依据、不同版本、取消或无效扫码仍按原限制处理。
2. 只在收到真实有效的 `NO_WORK` 后，按原到位身份下发唯一 SCAN2 放行。原成功 Result 被消费后标记该 BIN 完成，SCAN3/4 独立退箱。不凭 WMS 任务成功推断 NO_WORK 或 ECS 成功。
3. 原确认成功后，这些独立 BIN 的 WORK_PLAN、放行和退箱可继续在原 task_id 下推进，不改变原确认依据，不阻塞下一任务。旧任务归档仍须核验原始决定和放行结果。不得将旧箱改绑新任务。等待响应或 WAIT 遵守原决策重试规则。
4. 如出现意外 READY，确认未决时暂缓使用该授权。已确认收尾则登记 `UNEXPECTED_RETURN_READY` 供复核，不发 PICK 或虚构退箱。收到有效非终局确认则退出独立退箱范围，按原协议恢复。其他已授权执行义务和更高版本仍受原复核条件约束。

## 10. 父级取消和在途证据

SMT-AUTO 按原 task_id、成员版本和选择器停止受影响对象的新增授权，包含已开工来源、已获但尚未执行的后继、目标准备、投箱、放行及新报告。保留并消费已登记的 WMS、ECS 和 Transport 原身份与迟到结果，未受影响的同级成员继续。重复扫码保留原到位关联。已取消且从未登记放行的 BIN 无需补发 NG 放行。WMS 整单取消仍仅限 QUEUED/PREPARING 且版本为 0，执行中按成员撤回或由管理员强制关闭。硬件互锁由 ECS 负责。

取消处理按范围执行。

1. 锁定 task、被 selector 命中的 rack/BIN/material 及相关 evidence identity。
2. 写入取消来源、时间、operation/message、cancel scope、selector 和原始快照引用。
3. `TASK` scope 禁止整个 task 的新业务授权和新物理 intent。`PLAN_MEMBERS` scope 只禁止命中成员的新 intent，未命中的成员继续运行。
4. 扫描已有 pending command、result、WMS response 和 report。
5. 继续消费已有证据，按原 identity 更新执行状态。
6. task scope 允许登记一次 `sorting.task.completion_confirm@v1`，成员 scope 不得借此关闭整个 task。
7. 证据全部收口后，根据完成证据、取消事实和冲突情况决定 material、BIN、rack 和 task 的终态。
8. 取消对账由 WMS 继续处理，WES 只保留证据和状态，不阻塞其他新任务。

取消不允许以下行为。

- 把 `PUTTING` 直接改成 `PUT_SUCCEEDED`。
- 把没有 ECS Result 的动作记为物理完成。
- 删除已发出的 WMS/ECS 记录。
- 用新的 command code 或新的 operation id 替代原 identity。
- 因取消而消费不存在的 `next_source_action`。

## 11. 幂等、并发和事务边界

### 11.0 运行时编排和并发边界

新业务继续使用 catalog-owned progression，由 API、worker 和 Beat 共享同一个 business-owned `advance_pending` 入口。业务不能自行创建第二个 Celery progression、结果反查任务或第二个 outbox sender。

- 外部 callback、WMS response、ECS ACK/Result 和 Transport 事实提交后，通过 `after_commit` 发 immediate wakeup。
- Beat 每 5 秒发起一次 periodic fallback。Redis lease 只用于合并同一 business 的并发唤醒，不是业务状态真相。
- worker 崩溃、Redis 短暂失败或 periodic lease 超时不能丢失数据库中的 `pending`。60 秒 recheck 负责恢复被错误停发的 business。
- periodic terminal 只有在数据库 pending 扫描、RackDispatch pending（包括 `DEPARTURE_SUBMISSION_EXPIRED` 的恢复检查）、BinRoller pending 和未消费平台证据都为空时才能停发。离场提交暂停后，恢复条件必须重新从原始 RackDispatch job/action 读取，不能新建一条替代 job。

业务事务按仓库已有锁序执行。需要物理推进的短写事务在第一条 SQL 前设置 `SERIALIZABLE`，只读候选扫描优先使用索引覆盖的 `READ COMMITTED`，需要一致证据快照的 SCAN2 release 和只读快照使用 `REPEATABLE READ`。不能把 WMS/ECS/Transport 网络等待、序列化请求或响应解析放在持有 WorkLine、Device、RackDispatch 或业务行锁的事务中。锁顺序固定为 WorkLine、按 ID 排序的 Devices、按 ID 排序的 RackJobs、按固定类型和主键排序的业务主体、按 ID 排序的 RackActions，最后写入当前 material 或 round。

`40001` 包括 commit 阶段都必须在新的 session 中完整重试，最多三次。重试必须保留原 operation、operation_id、call_key、command_code 和 outbox identity，并使用有限指数退避和随机抖动，退避上限由运行时配置固定，不能无限等待或现场重建身份。`55P03` 表示短时物理资源繁忙，不是业务失败。捕获后必须回滚当前事务、保留 `pending`，有重试时间字段的主体按实际争用时间写入带抖动的 `next_check_at_ms`。共享货架和滚筒组件没有该字段时，Celery 只为原候选写入短期 Redis 退避标记，Redis 不可用时仍由下一轮数据库扫描恢复。不能把 task、material 或证据置为 `FAILED`，也不能在同一会话继续执行。

新业务必须通过 `BinRoller` 和 `RackDispatch` 的公开 port 读写物理事实，不直接查询或写组件内部表。ECS 负责设备、货架和传输安全锁，WES 只登记业务授权和证据引用。

同格预取已 READY 后，前盘决定 CLOSE 时，先核对同一任务、BIN 和格位。仅对尚未登记 PICK 的相关预取物料及其授权轮次依次使用 NOWAIT 加锁，复核原授权、格位、PICK 与撤回状态后再写。遇锁冲突整事务回滚，按现有候选退避。不同格位不扩大锁范围，已发 PICK 继续消费原结果。

### 11.0.1 任务级隔离和候选扫描

所有新业务表都必须带 `task_id`，唯一例外是尚未绑定任务的物理 arrival，其 `task_id` 允许为空。任何候选查询、更新、pending sweep 和回调关联都必须先按明确的 `task_id`、主体 identity 或 operation identity 过滤，禁止按“最近 task”“工作线唯一 task”“最近 BIN code”猜测归属。外部回调必须从不可变 operation identity 解析 task_id，再读取该 task 的行。

business-level wakeup、Redis lease 和 Beat fallback 继续沿用近期实现，但它们只负责合并唤醒和发现有限候选页，不能把整条工作线的业务行放进一个长事务。候选页提交后，按 task_id 分区执行短事务，每个 work item 使用独立 session 和自身行/identity claim。task 聚合状态变更才短时锁定 task 行，不能用 task-wide lock 串行化同一 task 的所有 material。不同 task 可以并行推进，同一 task 的不同 material 也可以并行推进。相同 material、相同 BIN member、相同 rack member 的消费仍由唯一键和短事务锁保证幂等。

候选扫描使用 `(task_id, pending, next_check_at_ms, <主键>)` 及对应的 operation/状态索引，采用分页和 `SKIP LOCKED` 只跳过当前被其他 worker 处理的业务候选，不把跳过视为失败。终态 task 从候选集合排除，但其未决物理证据仍按原 identity 消费。旧 task 的 unresolved 行不得阻塞新 task 的 WMS material decide 或 ECS intent。只有 RackDispatch、BinRoller、WorkLine 或 Device 明确返回的实际物理 `BUSY/WAIT` 才能延迟新 task，延迟必须是可重试的 pending，而不是旧业务状态造成的资格拒绝。

AUTO 发现 QUEUED 候选时，按所属工作线和业务域先排除未到 WMS `not_before_ms` 的任务，再按 `dispatch_sequence`、`issued_timestamp`、`task_id` 选择队首。Worker 的 `next_check_at_ms` 只控制本次是否推进该队首，不能让队尾越过退避中的队首。队首被锁时本轮跳过，终态检查仍保留未来待办。推进时在工作线锁内复核候选仍为队首，只对该任务使用 NOWAIT，过期候选不替其他任务登记 PREPARE。MANUAL 保持原选取和加锁行为。

### 11.0.2 双机械臂流水

同一轮扫描内，共用同一工作线排他锁的候选按任务分组，每条指令各用一个短事务登记。前一条提交后立即推进下一条，不等待 ECS ACK、Result 或报告。不同任务、独立的组件候选有界并发。若同格预取与 `CLOSE` 交错，则停止尚未登记 PICK 的该格授权，已登记的 PICK 继续消费原结果。NG 报告完成后可从同一 BIN 续问其他格或取得 `NO_WORK`。

在 ECS command contract 允许两个 command 同时存在的前提下，物料 N 到达扫码平台并保存扫码事实后，WES 可以并行推进以下两条独立链路。

```text
物料 N 到达 SCAN_PLATFORM
  ├─ 请求 N 的 material.decide；收到 ACCEPT/REJECT 后登记并下发 N 的 PUT 或 NG PUT
  └─ 同时请求下一来源的 WORK_PLAN；取得 READY 后登记并下发物料 N+1 的 PICK
```

PICK 与 PUT 使用不同的 command identity、`call_key` 和 evidence 引用。N+1 的 PICK 不得等待 N 的 PUT Result 或 movement report，N 的 PUT 也不得复用 N+1 的来源参数。`next_source_action` 仍是 putaway 的一次性授权，必须原子消费，不能因为并发提前消费或重复消费。WES 只负责授权、身份、状态和证据，ECS/PLC 负责防呆、防撞和底层互锁。

每个 material 行只允许自身 PICK 先到达扫码平台，再由自身 material.decide 授权 PUT。任务级“当前 material”单槽、全局 material 锁或“上一盘完成后才能请求下一盘”的前置条件都禁止。若某个 ECS command contract 不允许 PICK 和 PUT 同时在途，必须在实施前登记为物理契约阻塞点，不能由 WES 伪造并发支持。

### 11.1 幂等键

- 任务计划：`task_id + plan_revision + plan_operation_id`。
- 任务输入：`operation + operation_id`，应用版本按 task 和 plan revision 唯一。
- 货架成员：AUTO 和 MANUAL 共用整架、货架面或储位对应的 `task_id + plan_revision + assignment_kind + rack_id + rack_face (+ slot_id)` identity。`rack_assignment_id` 只作为本地行主键。
- BIN member：`work_line_id + arrival_id`，已关联 task 的业务 member 再按 `task_id + plan_revision + bin_code` 唯一。
- material.decide：`operation + operation_id`。
- 本地决定轮次：`task_id + purpose + stage_key + round_no`。
- ECS PICK/PUT：各自的固定 `call_key` 和 `command_code`，不互用。
- movement report：使用其自身 operation identity，不能以 PICK command 代替。

### 11.2 必须原子提交的组合

以下组合必须在同一业务事务中提交。

- callback receipt、`sorting_task_inputs` 应用结果和新 `sorting_racks`。
- task prepare/completion request intent 和 `sorting_task_requests`。
- `bin.inbound_batch` 证据和新 `sorting_bins`。
- SCAN2 release 结果消费和 `sorting_bins.status=COMPLETED`。
- WORK_PLAN/EMPTY_DECIDE response 消费和对应 round 状态更新。
- WMS ACCEPT、`next_source_action` 保存、后继 material 创建和消费标记。
- ECS Result 消费和 material execution state 更新。
- movement report 结果消费和 report state 更新。
- 父级取消记录与禁止新动作的业务状态更新。

事务失败必须整体回滚。外部发送只通过 reliable outbox，发送不在业务事务中直接执行。提交后的通知失败不能回滚已保存事实，pending 扫描必须能够恢复。重试使用新数据库会话，不能在已失败的会话中继续写。

### 11.3 未知和冲突

未知、超时、重复、冲突分别保留不同状态和证据。不得以“最终有一条成功记录”“设备在线”“HTTP 200 ACK”“最近一次响应”推断物理完成或替代原 identity。

## 12. 索引、外键和删除策略

### 12.1 外键

- 所有 `sorting_task_inputs.task_id`、`sorting_task_requests.task_id`、`sorting_racks.task_id`、`sorting_bins.task_id`、`sorting_materials.task_id`、`sorting_decision_rounds.task_id` 外键都指向共享表的 `sorting_task.task_id`。
- 同一 task 和 purpose 只允许一个未决任务请求。
- `sorting_racks.plan_input_id`、`sorting_racks.cancelled_by_input_id` 外键与 task_id 一起指向 `sorting_task_inputs(id, task_id)`。
- `sorting_task_inputs.canonical_input_id` 外键指向自身。
- `sorting_bins.sorting_rack_id` 外键指向 `sorting_racks.rack_assignment_id`。
- `sorting_materials.sorting_rack_id`、`sorting_materials.sorting_bin_id` 外键分别指向对应业务主体。
- material 的 `authorized_by_material_id` 和 `next_source_material_id` 是同表自引用。
- decision round 的 `sorting_rack_id`、`sorting_bin_id`、`material_id`、`previous_round_id` 使用外键。
- 外部 ECS/WMS identity 不能直接作为数据库外键，使用不可变引用列并由平台证据查询验证。

### 12.2 删除

运行中的业务表禁止级联删除。AUTO 入库归档仅在线下核验备份后按单个 task_id 执行，调用方提供可追查的 archive_ticket。保留期从最后一项直接义务和证据消费中较晚的时间起算，至少七天。未完成的离场、未消费回执、未知状态或缺失原始依据均阻止清理。Celery 不自动删除，整线清理脚本只允许只读盘点。任务清理只能在任务处于终态、没有待消费 evidence 且完成离线归档后执行。正常运行不物理删除 material、decision round、取消和冲突证据。

## 13. 全新 schema 和旧数据清理方案

迁移 `sorting_materials_20261231` 只允许在空库执行。切换前须在旧库单独核实全部任务和在途证据，旧库核验通过后仍须新建目标库。迁移对目标库的共享任务表及十张旧 AUTO 表以 NOWAIT 加锁，任一表非空即失败，包含已完成或已取消的任务。禁用原地降级，回退时将旧应用和旧库一起恢复。迁移不自动检查另一台服务器上的旧库，也不会替现场清理数据。

### 13.1 发布步骤

1. 停止旧 API、worker、beat，禁止旧代码继续写入。
2. 对联调数据库做完整备份，并核对备份可读性。
3. 只读核对旧库当前所有 `sorting_task` 都处于 `COMPLETED` 或 `CANCELLED`，且 `pending=false`、没有未解决 task request、ECS/WMS/Transport evidence、RackDispatch action 或 BinRoller arrival。只要存在一个非终态或未解决外部义务，停止切换，不创建新 schema。
4. 确认 callback receipt、reliable outbox、ECS Result、WMS response、Transport/RackDispatch evidence 已进入停机窗口，且没有仍需被旧进程消费的外部消息。
5. 使用全新的目标数据库，禁止把旧库作为迁移目标。
6. 保留旧库用于回退。`sorting_task`、callback receipt、reliable message、ECS/WMS/Transport evidence 等共享表禁止直接 `TRUNCATE`，禁止删除仍被任何未解决 command、result、report、RackDispatch action 或 retention hold 引用的行。
7. 执行全新 Alembic migration，目标为唯一 head。清理脚本和 migration 必须在事务中先做前置计数、删除后计数和引用完整性检查，任一步失败都回滚并禁止启动新服务。
8. 启动新 API、worker、beat。
9. 检查 Alembic head、API `/ready`、worker ping、periodic wakeup lease 和 pending 扫描器。
10. 只通过正式入口创建新任务，不导入旧任务、不回填旧计划、不恢复旧 command/result/report。
11. 按第 14 节验收新链路。

### 13.2 明确禁止

- 不恢复旧任务。
- 不从旧任务继续执行。
- 不导入旧业务行。
- 不做旧表到新表的映射。
- 不双写旧表。
- 不用旧 operation、command、report 续接新任务。
- 不直接清空或截断共享平台 evidence 表。
- 不绕过 retention hold、owner scope 或未解决引用检查删除任何旧行。
- 不在清理失败时启动新业务服务。

如需保留审计，旧数据库备份作为离线归档保存。新系统不得查询该归档来决定任务、货架面、BIN、material 或 report 的当前状态。

## 14. 联调验收标准

### 14.1 计划和货架面

- 收到一次有效 `sorting.task.plan_delta` 后只创建对应 `sorting_racks`。
- KT 五层原料架、转运架、退料架和单层来料架都以各自 `assignment_kind` 写入 `sorting_racks`。
- 重复 delivery 不增加货架面。
- 同任务更高 `plan_revision` 可以创建新的同架面版本。
- 货架取消只更新取消事实，不伪造到位或完成。
- 同一点位收到新的有效到位事实后，旧成员进入 `SUPERSEDED`，新成员不等待旧成员物理回库。

### 14.2 BIN

- 货架面到位后只消费属于该货架面的 `READY.bins[]`。
- 每个真实 BIN member 只创建一行 `sorting_bins`。
- SCAN2 release 成功后该行变为 `COMPLETED`。
- 重复 SCAN2 不重复创建或重开 BIN。
- SCAN3/SCAN4 不改变 BIN member 的完成状态。

### 14.3 三类 material.decide

- putaway 的来源、目标动态参数和 `source_racks[]` 原样保留。
- outbound BIN 不携带 rack 来源字段。
- outbound RackSlot 不携带 BIN 字段，保留 rack face 和 slot。
- ACCEPT、WAIT、REJECT 分支只能保存其自身字段。
- 同一 material 最多一个最终 ACCEPT 或 REJECT。
- WAIT 续问保持 material identity 和业务扫码事实不变。

### 14.4 后继和条码

- putaway `next_source_action` 只能消费一次。
- 同一后继授权重复唤醒不创建第二个 material。
- putaway `BARCODE_INVALID` 不进 NG，沿同一 PICK 重扫。
- outbound BIN/RackSlot `BARCODE_INVALID` 进入 NG，不生成第二个 material。
- outbound NG 成功后发送 movement report。

### 14.5 取消和未知

- 父级取消后禁止新意图，但继续消费已发出的 command/result/report。
- 没有 Result 不得写物理成功。
- HTTP ACK、command 创建和设备 online 不能作为完成依据。
- WMS 取消不会阻塞新任务调度。
- 外部证据冲突进入 `REVIEW`，不得通过覆盖旧行消除冲突。

### 14.6 清洁启动

- 新数据库不含可被新运行时读取的旧任务、旧货架面、旧 BIN、旧 material 和旧 report。
- API `/ready` 正常，worker ping 正常，Alembic 只有一个 head。
- 新任务的第一条链路可以从 plan_delta 开始，不依赖旧记录。

### 14.7 性能和并发

- 两个不同 `task_id` 的 pending work 可以同时推进，一个 task 的 `55P03` 或 `40001` 不会把另一个 task 标为失败或阻塞其 WMS/ECS intent。
- pending 扫描按 task 和有限分页执行，不扫描并锁定整条工作线的历史 detail rows；查询计划命中 task-scoped index。
- `40001` 重试使用新 session、原 identity 和有上限的 jitter，`55P03` 只产生可重试 pending，不产生业务失败。
- 入库 DECIDE 仅对本任务未撤回的候选来源按主键顺序取 NOWAIT 锁。有效来源被占用时整次推进回滚并释放工作线，保留原待办。禁止用 SKIP LOCKED 拼接不完整的 source_racks。解除争用后只登记一次完整决策，已撤回来源被锁不影响推进。
- 消费 putaway ACCEPT 中的 `next_source_action` 时，按本任务、原货架分配、货架号、RackJob 和准备动作精确复核后继来源，使用 NOWAIT。跨架争用时回滚本次消费和双臂指令登记，立即释放工作线，保留原决定待重试。解锁后仅消费一次授权，各登记一次本盘 PUT 和后继 PICK。同架或没有后继时，其他货架被锁不影响当前 PUT。
- 同线队首被锁时，直接推进队尾和完整扫描均不得持有工作线等待队首。解除争用后仅最先到期且排序在前的任务进入 PREPARING。
- 物料 N 到达扫码平台后，N 的 material.decide/PUT 与 N+1 的 WORK_PLAN/PICK 可以同时在途；两套 ECS command identity、Result 和证据互不覆盖。
- 任一 WMS/ECS/Transport 网络慢或失败时，数据库物理资源锁已释放，重试只恢复原 pending work。

## 15. 实施顺序

1. 建立新业务 schema、约束、索引和平台 evidence 引用。
2. 实现任务和 `sorting_racks` 写入。
3. 实现货架到位后的 `bin.inbound_batch` 消费和 `sorting_bins`。
4. 实现 SCAN2 release 到 BIN `COMPLETED`。
5. 实现 task-scoped pending scan、短事务锁边界、40001/55P03 恢复和有限并发执行器。
6. 实现统一 material executor 和 decision round。
7. 分别接入 putaway、outbound BIN、outbound RackSlot 的请求/响应适配器。
8. 实现 ECS PICK/PUT result 消费、双机械臂流水和 movement report。
9. 实现 `next_source_action` 原子消费。
10. 实现父级取消的停止新动作、继续消费在途证据和最终收口。
11. 执行单元、集成、联调和物理现场验收。

每一步都必须先有行为测试，再接入下一层。实现过程中不得为了兼容旧任务而增加分支、旧表读路径或双写路径。

## 16. 风险和实现前置确认

以下不是本 SPEC 的业务未决项，但在编码前必须落实为契约或测试。

1. 当前正式文档仍描述 outbound `BARCODE_INVALID` 的重扫路径。重构不能修改该正式 wire/payload。实现前必须确认现有 REJECT response 已包含足够的既有字段，WES 仅在内部把该结果路由到 NG。若现有 payload 无法无损区分该分支，先保留原行为并提交协议兼容变更，不能在本次重构中添加字段。
2. 三类决定的响应结构不同，适配器不能共享一个会丢失字段的 Pydantic response model。共享的是生命周期和投影协议。
3. 当前历史没有 putaway 和 RackSlot 决定样本，首次联调必须把完整 request/response 快照纳入验收证据。
4. movement report 的 operation identity 必须由各自 WMS 契约提供，不能复用第一阶段 PICK `command_code`。
5. return rack 的来源是直接 material，不得创建虚构 BIN 或用 BIN member 唯一键代替 rack slot 身份。
6. WMS 取消后的库存对账由 WMS 负责。WES 的取消状态只能表达已观察事实和未决外部证据，不能声称库存已经对账完成。

## 17. 结论

新系统以 `sorting_racks -> sorting_bins -> sorting_materials -> sorting_decision_rounds` 作为核心业务链，以平台 ECS/WMS evidence 作为外部交互证据。三类 material.decide 共用执行主体，保留自身请求和响应差异。`next_source_action` 是一次性授权，必须原子消费。outbound `BARCODE_INVALID` 进入 NG。父级取消独立记录，不伪造物理完成。旧数据清理后从空 schema 开始，旧任务不恢复、不继续，后续联调只验证新链路。

## GSTACK REVIEW REPORT

审查目标是本文件，基线为 `origin/develop` / `HEAD=2a06bbf`。审查范围覆盖当前 SMT-AUTO 事务、锁、pending progression、三类 material.decide adapter、现有集成契约以及本 SPEC 的数据模型、状态机、并发和发布步骤。没有修改业务代码，没有运行 migration，没有访问或修改数据库。

### Findings

| Review | Trigger | Why | Runs | Status | Findings |
|---|---|---|---:|---|---|
| Architecture | 任务级隔离和双臂流水 | 原方案需要明确旧 task 不阻塞新 task，以及 N/N+1 的并发边界 | 1 | RESOLVED | 已加入 task-scoped candidate scan、短事务、task-level lease、55P03 重入队和双机械臂流水约束 |
| Code Quality | `app/businesses/smt_auto/locking.py:121-143` | 当前 `task_id` 缺省时会锁定工作线下多个 task 的业务行，重写若复用此模式会扩大锁范围 | 1 | RESOLVED IN SPEC | SPEC 明确禁止按整条工作线锁 detail rows，要求先按 task_id 分页并独立 session 执行 |
| Performance | `app/tasks/business_tasks.py:75-120`、`app/businesses/smt_auto/transactions.py:37-106` | 当前 progression advisory lock 包住完整扫描，物理推进默认 SERIALIZABLE，且 40001 重试无 jitter，无法直接满足跨 task 并行和低冲突目标 | 1 | RESOLVED IN SPEC | SPEC 保留现有 wakeup/lease，但要求 advisory lock 只保护有限候选发现，物理推进按 task 分区，SERIALIZABLE 仅用于必要短事务，重试使用有上限 jitter |
| Test gaps | `app/businesses/smt_auto/locking.py:34-43`、`app/businesses/smt_auto/service.py:279-283` | 现有 55P03 转成 `WorkLineBusy` 后会跳过本轮，重写必须证明它保留 pending 并在后续重试，不得变成业务失败 | 1 | RESOLVED IN SPEC | 已加入 55P03 的回滚、next_check、重入队和跨 task 不阻塞验收场景 |
| Contract compatibility | `app/businesses/smt_auto/outbound_contracts.py:62-71,97-105` | 正式 response 示例含 `business_exception_code`，当前模型未显式声明且 `extra="ignore"`，直接复用会丢失 outbound BARCODE_INVALID 的内部路由依据 | 1 | RESOLVED IN SPEC | 已要求按 operation 使用独立 adapter，保留原 snapshot，并把已知字段投影到明确列，不改变 wire/payload |

### Code evidence quotes

- 锁范围：`app/businesses/smt_auto/locking.py:121-124` contains `task_scope = select(AutoTask.task_id).where(AutoTask.work_line_id == work_line_id)` followed by the optional task filter. `app/businesses/smt_auto/locking.py:137-143` then locks each model for the resulting task set.
- progression guard：`app/tasks/business_tasks.py:116-120` calls `async with _scan_guard(...)` and then constructs the runtime inside that guard, so the progression implementation decides how long the advisory lock is held.
- isolation and retry：`app/businesses/smt_auto/transactions.py:55-65` selects `"SERIALIZABLE"` for every kind outside the explicit read/report set. `app/businesses/smt_auto/transactions.py:103-106` retries only when `database_failure_code(error) == "40001"`, with no backoff in this layer.
- response loss risk：`app/businesses/smt_auto/outbound_contracts.py:62-71` defines `BinReject` and `RackReject` without a `business_exception_code` field. `app/businesses/smt_auto/outbound_contracts.py:97-105` validates with `extra="ignore"`, so the raw input must be retained separately if that field is needed for routing.

### Evidence and implementation gates

- 当前代码确实存在工作线范围的锁和 business-level progression guard。它们是重写时需要避免的实现模式，不代表新 SPEC 允许继续沿用。
- 当前正式文档和 response 示例包含 `business_exception_code`。实施时必须用真实 response snapshot 验证适配器可以读取该字段，不能只验证 Pydantic 分支是否通过。
- 必须在 ECS/ECS mock 的正式 command contract 上验证 PICK 与 PUT 可以同时在途。若契约不允许，双臂并发目标在物理契约层阻塞，不能由 WES 伪造。
- 新数据库切换继续以所有现有 sorting task 已为 `COMPLETED` 或 `CANCELLED`，且没有未解决外部义务为硬前置条件。

### Verdict

**VERDICT: SPEC 可进入实现准备，先按本审查中新增的性能、隔离、适配和并发约束建立测试清单。**

NO UNRESOLVED DECISIONS
