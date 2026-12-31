# SMT-AUTO sorting material 全面重构 SPEC

**状态**：设计冻结，暂不编码
**日期**：2026-12-30
**适用范围**：SMT-AUTO 入库、出库 BIN、出库 RackSlot 以及货架面、BIN、物料执行链路
**实施方式**：全新 schema 和全新业务实现，不兼容旧业务表和旧任务

## 1. 摘要

本 SPEC 重新定义 SMT-AUTO 的业务持久化边界。核心原则是把三个不同层次的对象分开保存。

1. `sorting_racks` 保存 `sorting.task.plan_delta` 分配的货架面。
2. `sorting_bins` 保存货架面到达工作位后，由 `bin.inbound_batch` 返回的真实 BIN member。
3. `sorting_materials` 保存一次物料执行工作项，覆盖授权、取料、扫码、WMS 决定、放料和 movement report。

三类 `material.decide` 共用 `sorting_materials`，不再维护三套物料主流程。它们的请求、响应和目标字段仍保留各自业务差异。外部 WMS/ECS 交互证据继续由平台证据表保存，业务表只保存稳定引用、必要快照和业务状态。

这是一次全面重构。新系统不恢复旧任务，不从旧任务继续执行，不导入旧数据，不双写旧表，也不建立旧任务到新任务的映射。旧数据按受控清理方案处理，必要的合规留存使用离线归档，不能作为新系统运行时依赖。

## 2. 当前依据和已知事实

### 2.1 代码和契约依据

三类请求的当前正式入口如下。

- [`putaway.material.decide@v1`](/Users/kaizhou/codeDev/maintenance-admin/app/businesses/smt_auto/request/putaway_material_decide_v1.py)
- [`outbound.bin.material.decide@v1`](/Users/kaizhou/codeDev/maintenance-admin/app/businesses/smt_auto/request/outbound_bin_material_decide_v1.py)
- [`outbound.rackslot.material.decide@v1`](/Users/kaizhou/codeDev/maintenance-admin/app/businesses/smt_auto/request/outbound_rackslot_material_decide_v1.py)
- [SMT-AUTO 集成契约](/Users/kaizhou/codeDev/maintenance-admin/docs/integrations/smt-auto-api.md)

请求共同包含任务身份、扫码条码、扫码时间和 `thickness_mm`。putaway 额外包含目标 BIN、实际来源和 `source_racks[]`。outbound BIN 包含 `bin_code + cell_id`。outbound RackSlot 包含 `rack_id + rack_face + slot_id`。

### 2.2 联调服务器历史数据快照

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
  sorting_racks       只记录任务分配的货架面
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

`sorting.task.plan_delta` 不直接生成 BIN，也不直接生成物料。货架面到位后才消费 `bin.inbound_batch`。return rack 直接以物料来源工作，不虚构 BIN。

### 3.3 统一表和 JSON 的边界

三类决定共用一张 `sorting_materials`，原因是它们共享同一条执行生命周期和同一组设备证据引用。差异使用 `flow_kind`、严格的来源/目标列以及 JSON 快照表达。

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
4. 将 outbound `BARCODE_INVALID` 固定为 NG 流程。
5. 让父级取消不伪造物理完成，也不阻塞已在途证据消费。
6. 让每个业务状态都能回溯到 WMS、ECS 或 movement report 的显式证据。
7. 允许同一任务在不同 `plan_revision` 中再次出现同一货架面或同一 BIN，但同一 `plan_revision` 不重复创建同一个 BIN work。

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
- 货架面身份为 `task_id + plan_revision + rack_id + rack_face`。
- `workline_code` 和 `task_type` 在 `sorting_tasks`、`sorting_racks`、`sorting_bins`、`sorting_materials` 中保存快照，便于审计和查询。
- 同一任务允许在更高 `plan_revision` 再次分配同一货架面或同一 BIN。唯一性必须包含 `plan_revision`。

### 5.2 BIN

- `bin.inbound_batch READY.bins[]` 必须只属于当前到位货架面。无法证明归属时拒绝写入 `sorting_bins`，保留外部证据供诊断。
- `sorting_bins` 一行代表一个真实 BIN member。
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

- WMS 可以取消货架面或 BIN。WES 只记录取消，不替 WMS 对单个 material 做库存对账。
- 父级取消写入父级记录的取消字段，并在物料上写入 `parent_cancelled_*` 关联字段。
- 取消后不再创建新的物料、取料、放料或报告意图。
- 已创建的 ECS command、Result、WMS response 和 movement report 必须继续按原 identity 消费和记录。
- 取消不把未完成物理动作改写为 `COMPLETED`，也不删除证据。
- 没有未决外部义务时，物料可以以 `CANCELLED` 收口。若已有完整正常完成证据，则以 `COMPLETED` 收口并保留父级取消标记。证据冲突或缺失进入 `REVIEW`。
- 取消后的对账责任由 WMS 负责，WES 不因对账未完成卡住后续任务编排。

## 6. 目标数据模型

以下为新 schema 的业务表。每张表另有 `created_at`、`updated_at` 和数据库生成的审计时间列。时间字段使用 UTC Unix milliseconds 或带时区的 UTC timestamp，项目实现时选定一种并保持全库一致。

### 6.1 `sorting_tasks`

任务是整个排序作业的编排主体。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `task_id` | `varchar(100)` PK | 否 | 外部任务身份 |
| `task_type` | `varchar(32)` | 否 | `AUTO` |
| `business_type` | `varchar(32)` | 否 | `PUTAWAY` 或 `OUTBOUND` |
| `work_line_id` | `varchar(100)` | 否 | 工作线身份 |
| `workline_code` | `varchar(100)` | 否 | 工作线编码快照 |
| `status` | enum | 否 | `QUEUED`、`EXECUTING`、`COMPLETED`、`CANCELLED`、`REVIEW` |
| `plan_revision` | integer | 否 | 当前最高已应用计划版本，初始 0 |
| `task_input_ref` | varchar(200) | 是 | `sorting.task.plan_delta` 的平台证据引用 |
| `cancelled_at_ms` | bigint | 是 | 取消事实时间 |
| `cancel_basis` | jsonb | 是 | 取消来源、operation、message 和原始快照引用 |
| `completed_at_ms` | bigint | 是 | 任务完成时间 |
| `completion_basis` | jsonb | 是 | 完成条件和引用的 rack/BIN/material/report |
| `pending` | boolean | 否 | 是否仍有需要轮询的业务义务 |
| `next_check_at_ms` | bigint | 是 | 下一次公平检查时间 |

约束如下。`plan_revision >= 0`。任务只有在所有 rack、BIN、material 和必需 report 都处于终态，且没有未消费平台证据时才允许 `COMPLETED`。`CANCELLED` 不表示物理动作完成。

索引如下。

- `(work_line_id, status)`
- `(status, pending, next_check_at_ms)`
- `(task_type, business_type, plan_revision)`

### 6.2 `sorting_racks`

一行代表任务计划分配的一个货架面。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `rack_assignment_id` | uuid PK | 否 | 本地货架面分配身份 |
| `task_id` | varchar(100) FK | 否 | 所属任务 |
| `plan_revision` | integer | 否 | 计划版本 |
| `work_line_id` | varchar(100) | 否 | 工作线快照 |
| `workline_code` | varchar(100) | 否 | 工作线编码快照 |
| `task_type` | varchar(32) | 否 | 任务类型快照 |
| `rack_id` | varchar(100) | 否 | 货架身份 |
| `rack_face` | varchar(10) | 否 | 货架面 |
| `rack_role` | varchar(32) | 否 | `SUPPLY`、`RETURN` 或其他已注册角色 |
| `plan_operation_id` | varchar(200) | 否 | 计划消息 operation identity |
| `plan_snapshot` | jsonb | 否 | 原始 plan_delta 相关字段 |
| `rack_job_id` | varchar(200) | 是 | 公共货架调度 job 引用 |
| `preparation_action_id` | varchar(200) | 是 | ENTER/ROTATE 准备动作引用 |
| `arrival_state` | enum | 否 | `NOT_REQUESTED`、`REQUESTED`、`ARRIVED`、`FAILED`、`UNKNOWN` |
| `status` | enum | 否 | `PLANNED`、`ACTIVE`、`COMPLETED`、`CANCELLED`、`REVIEW` |
| `arrived_at_ms` | bigint | 是 | 到位事实时间 |
| `cancelled_at_ms` | bigint | 是 | 取消事实时间 |
| `cancel_basis` | jsonb | 是 | 取消来源和证据引用 |
| `closed_at_ms` | bigint | 是 | 货架面业务收口时间 |
| `completion_basis` | jsonb | 是 | 面级收口依据 |
| `pending` | boolean | 否 | 是否仍有待办 |
| `next_check_at_ms` | bigint | 是 | 下一检查时间 |

唯一约束如下。`UNIQUE(task_id, plan_revision, rack_id, rack_face)`。

索引如下。

- `(task_id, plan_revision, status)`
- `(work_line_id, status, pending, next_check_at_ms)`
- `(rack_id, rack_face, status)`

`rack_job_id` 和 `preparation_action_id` 只能保存公共调度返回的稳定身份，不能由业务层拼接或按“当前最新货架 job”猜测。

### 6.3 `sorting_bins`

一行代表一个真实 BIN member。它的来源只能是当前货架面到位后消费的 `bin.inbound_batch READY.bins[]`。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `sorting_bin_id` | uuid PK | 否 | BIN work 本地身份 |
| `task_id` | varchar(100) FK | 否 | 所属任务 |
| `plan_revision` | integer | 否 | 计划版本 |
| `sorting_rack_id` | uuid FK | 否 | 来源货架面 |
| `bin_member_ref` | varchar(200) | 否 | `bin.inbound_batch` 中的 member identity |
| `bin_code` | varchar(100) | 否 | BIN 编码 |
| `bin_location` | varchar(100) | 是 | WMS 原始 BIN 位置 |
| `cell_id` | varchar(100) | 是 | 当前工作 Cell |
| `inbound_batch_operation_id` | varchar(200) | 否 | 原批次 operation identity |
| `inbound_snapshot` | jsonb | 否 | 原始 member 及批次快照 |
| `status` | enum | 否 | `PENDING`、`AT_SCAN2`、`COMPLETED`、`CANCELLED`、`REVIEW` |
| `scan2_release_ref` | varchar(200) | 是 | SCAN2 release 的 ECS/业务证据引用 |
| `scan2_released_at_ms` | bigint | 是 | SCAN2 release 成功时间 |
| `cancelled_at_ms` | bigint | 是 | BIN 取消时间 |
| `cancel_basis` | jsonb | 是 | 取消来源和证据引用 |
| `completion_basis` | jsonb | 是 | SCAN2 release 证据 |
| `pending` | boolean | 否 | 是否仍有待办 |
| `next_check_at_ms` | bigint | 是 | 下一检查时间 |

唯一约束如下。`UNIQUE(task_id, plan_revision, bin_code)`。推荐再约束 `UNIQUE(task_id, plan_revision, bin_member_ref)`，防止同一批次 member 被重复消费。

状态规则如下。

- 写入时必须能通过 `sorting_rack_id` 和 `inbound_batch_operation_id` 证明 BIN 属于当前货架面。
- SCAN2 release 的原成功结果被消费后，在同一事务写 `status=COMPLETED`、`scan2_released_at_ms` 和 `completion_basis`。
- SCAN3/SCAN4 不更新为未完成，也不创建新的 BIN member。
- 取消只写取消事实，不清除原批次或 SCAN2 证据。

### 6.4 `sorting_materials`

一行代表一次物料执行工作项，覆盖一个授权到最终反馈的生命周期。

#### 6.4.1 主体、授权和来源

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `material_id` | uuid PK | 否 | 本地物料 work 身份 |
| `task_id` | varchar(100) FK | 否 | 所属任务 |
| `work_line_id` | varchar(100) | 否 | 工作线快照 |
| `workline_code` | varchar(100) | 否 | 工作线编码快照 |
| `task_type` | varchar(32) | 否 | 任务类型快照 |
| `plan_revision` | integer | 否 | 授权所属计划版本 |
| `flow_kind` | enum | 否 | `PUTAWAY`、`OUTBOUND_BIN`、`OUTBOUND_RACKSLOT` |
| `grant_kind` | enum | 否 | `WORK_PLAN`、`NEXT_SOURCE_ACTION`、`EMPTY_RETRY` |
| `grant_origin` | enum | 否 | 授权的具体业务来源 |
| `grant_round_id` | uuid FK | 是 | 产生授权的决定轮次 |
| `grant_operation_id` | varchar(200) | 是 | 原 WMS operation identity |
| `grant_snapshot` | jsonb | 否 | 完整授权快照 |
| `authorized_by_material_id` | uuid FK | 是 | `NEXT_SOURCE_ACTION` 的父 material |
| `source_kind` | enum | 否 | `RACK_BIN_CELL`、`BIN_CELL`、`RACK_SLOT` |
| `sorting_rack_id` | uuid FK | 是 | 来源货架面 |
| `sorting_bin_id` | uuid FK | 是 | 来源 BIN work |
| `source_rack_id` | varchar(100) | 是 | 实际来源货架 |
| `source_rack_face` | varchar(10) | 是 | 实际来源面 |
| `source_slot_id` | varchar(100) | 是 | RackSlot 来源储位 |
| `source_bin_code` | varchar(100) | 是 | 实际来源 BIN |
| `source_cell_id` | varchar(100) | 是 | 实际来源 Cell |
| `source_locator_snapshot` | jsonb | 否 | 来源完整快照 |
| `source_params` | jsonb | 否 | WMS/ECS 来源参数 |

来源约束如下。

- `PUTAWAY` 必须是 `RACK_BIN_CELL`，`sorting_rack_id` 非空，`sorting_bin_id` 可按实际入库流程为空或指向当前 BIN work。
- `OUTBOUND_BIN` 必须是 `BIN_CELL`，`sorting_bin_id`、`source_bin_code`、`source_cell_id` 非空，不能填来源货架面。
- `OUTBOUND_RACKSLOT` 必须是 `RACK_SLOT`，`sorting_rack_id`、`source_rack_id`、`source_rack_face`、`source_slot_id` 非空，不能填 BIN。
- putaway 的 `source_racks[]` 只保存于本次决定 round 的请求快照和可选 `next_source_action`，不能改写当前 material 的实际来源。

#### 6.4.2 扫码和决定

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `barcode` | text | 是 | 原始完整条码 |
| `scanned_at_ms` | bigint | 是 | 原始扫码时间 |
| `thickness_mm` | numeric | 是 | ECS 实测厚度 |
| `scan_revision` | integer | 否 | 同一 PICK 下的扫码版本 |
| `scan_event_ref` | varchar(200) | 是 | SCAN_COMPLETED 证据引用 |
| `scan_attempt_count` | integer | 否 | 扫码尝试数 |
| `scan_basis` | jsonb | 是 | 扫码来源和关联依据 |
| `decision_state` | enum | 否 | `NOT_REQUESTED`、`PENDING`、`WAITING`、`ACCEPTED`、`REJECTED`、`BARCODE_RESCAN` |
| `current_decision_round_id` | uuid FK | 是 | 当前决定轮次 |
| `final_decision_round_id` | uuid FK | 是 | 最终决定轮次 |
| `decision_operation_id` | varchar(200) | 是 | 当前最终或原始 operation identity |
| `decision_message_id` | varchar(200) | 是 | 平台 WMS message identity |
| `decision_attempt_count` | integer | 否 | 决定请求轮数 |
| `decision_next_eligible_at_ms` | bigint | 是 | WAIT 下一次可请求时间 |
| `business_exception_code` | varchar(64) | 是 | WMS 业务异常码 |
| `source_disposition` | enum | 是 | `CONTINUE` 或 `CLOSE` |

同一 material 只能有一个最终 `ACCEPT` 或 `REJECT`。WAIT 可以形成新的决定 round，但不得改写已经终局的决定。

#### 6.4.3 后继授权

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `next_source_action` | jsonb | 是 | putaway ACCEPT 返回的完整后继授权 |
| `next_source_action_digest` | varchar(128) | 是 | 规范化内容摘要，用于幂等核对 |
| `next_source_action_consumed_at_ms` | bigint | 是 | 后继授权消费时间 |
| `next_source_material_id` | uuid FK | 是 | 由该授权创建的后继 material |

`next_source_action` 不是“建议”，而是一次性业务授权。后继 material 创建时必须完成以下步骤。

1. 锁定父 material。
2. 校验授权未消费且内容完整。
3. 写入后继 material，`grant_kind=NEXT_SOURCE_ACTION`、`authorized_by_material_id=父 material_id`。
4. 在同一事务写消费时间和后继 identity。

任何步骤失败都回滚。重复唤醒只能读取 `next_source_material_id`，不能重新创建后继。

#### 6.4.4 目标和准备

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `target_kind` | enum | 否 | `BIN_CELL`、`RACK_SLOT`、`NG_ZONE` |
| `target_bin_code` | varchar(100) | 是 | putaway 正常目标 BIN |
| `target_cell_id` | varchar(100) | 是 | putaway 正常目标 Cell |
| `target_rack_id` | varchar(100) | 是 | 正常目标货架 |
| `target_rack_face` | varchar(10) | 是 | 正常目标面 |
| `target_slot_id` | varchar(100) | 是 | 正常目标储位 |
| `target_zone_code` | varchar(100) | 是 | NG 目标区域 |
| `target_locator_snapshot` | jsonb | 是 | WMS 原始目标快照 |
| `target_params` | jsonb | 是 | 设备需要的动态目标参数 |
| `target_preparation` | enum | 是 | `ROTATE`、`REPLACE` |
| `target_preparation_action_id` | varchar(200) | 是 | 公共货架准备动作引用 |
| `target_preparation_state` | enum | 是 | `NOT_REQUIRED`、`PENDING`、`SUCCEEDED`、`FAILED`、`UNKNOWN` |

约束如下。

- putaway `ACCEPT` 只能是 `BIN_CELL`。
- outbound `ACCEPT` 只能是 `RACK_SLOT`。
- 任意 `REJECT` 只能是 `NG_ZONE`。
- `REJECT` 不写正常 target 字段。
- `target_params` 保留 WMS 原值，WES 不根据前盘结果自行计算层数、深度或容量。

#### 6.4.5 ECS 执行和物理结果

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
| `physical_failure_code` | varchar(128) | 是 | 设备失败码 |
| `physical_failure_basis` | jsonb | 是 | 失败和未知依据 |

ACK、command 创建、transport 创建、设备 online、预计到位都不能单独把物理状态改为成功。`PUT_SUCCEEDED` 必须来自匹配 material identity 的 ECS Result，且满足本业务要求的成功数量和结果字段。

#### 6.4.6 movement report

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `report_required` | boolean | 否 | 是否必须向 WMS 报告 |
| `report_state` | enum | 否 | `NOT_REQUIRED`、`PENDING`、`RECORDED`、`DUPLICATE`、`UNKNOWN`、`CONFLICT` |
| `report_operation_id` | varchar(200) | 是 | report operation identity |
| `report_message_id` | varchar(200) | 是 | report message identity |
| `report_response_ref` | varchar(200) | 是 | WMS report 响应证据引用 |
| `report_sent_at_ms` | bigint | 是 | report 发送时间 |
| `report_consumed_at_ms` | bigint | 是 | report 结果消费时间 |
| `report_basis` | jsonb | 是 | report 收口依据 |

`RECORDED` 和 `DUPLICATE` 都是业务成功收口。未知或冲突必须保留待办，不能伪造成功。

#### 6.4.7 业务状态、取消和轮询

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `business_status` | enum | 否 | `OPEN`、`COMPLETED`、`CANCELLED`、`REVIEW` |
| `parent_cancelled_at_ms` | bigint | 是 | 父级取消观察时间 |
| `parent_cancel_basis` | jsonb | 是 | 父级取消来源和引用 |
| `completion_basis` | jsonb | 是 | 业务完成依据 |
| `completed_at_ms` | bigint | 是 | 业务完成时间 |
| `review_reason` | varchar(128) | 是 | 进入人工审查的原因 |
| `pending` | boolean | 否 | 是否仍需继续消费或轮询 |
| `next_check_at_ms` | bigint | 是 | 下一检查时间 |

推荐索引如下。

- `(task_id, plan_revision, flow_kind, business_status)`
- `(pending, next_check_at_ms, material_id)`
- `(source_kind, source_rack_id, source_bin_code, source_cell_id)`
- `(decision_state, decision_next_eligible_at_ms)`
- `(report_state, pending, next_check_at_ms)`

推荐唯一约束如下。

```text
UNIQUE(task_id, plan_revision, flow_kind, source identity, scan_revision)
```

其中 `source identity` 按 `flow_kind` 具体展开，不用可空列组成一个依赖数据库 NULL 行为的万能唯一键。实现时应为三类来源分别建立部分唯一索引，保证同一授权不会生成两个 material。

### 6.5 `sorting_decision_rounds`

该表保存一次 WMS 决定请求的完整轮次，包含 WAIT 链和最终结果。它不是第三套业务状态，也不是 HTTP exchange 的替代品。

| 字段 | 类型 | 空值 | 说明 |
|---|---|---|---|
| `decision_round_id` | uuid PK | 否 | 本地决定轮次身份 |
| `material_id` | uuid FK | 否 | 所属 material |
| `task_id` | varchar(100) FK | 否 | 冗余查询键 |
| `flow_kind` | enum | 否 | 物料类型快照 |
| `operation` | varchar(128) | 否 | 三类 operation 名称 |
| `operation_id` | varchar(200) | 否 | WMS 请求 identity |
| `attempt_no` | integer | 否 | 同一 material 的决定轮次 |
| `previous_round_id` | uuid FK | 是 | WAIT 续问前一轮 |
| `request_snapshot` | jsonb | 否 | 完整 WMS 请求 |
| `response_snapshot` | jsonb | 是 | 完整 WMS 响应 |
| `round_state` | enum | 否 | `REQUESTED`、`WAITING`、`ACCEPTED`、`REJECTED`、`UNKNOWN`、`CONFLICT` |
| `result` | enum | 是 | `ACCEPT`、`REJECT`、`WAIT` |
| `retry_after_ms` | bigint | 是 | WAIT 的重试间隔 |
| `requested_at_ms` | bigint | 否 | 请求时间 |
| `response_received_at_ms` | bigint | 是 | 响应保存时间 |
| `consumed_at_ms` | bigint | 是 | 业务消费时间 |
| `message_id` | varchar(200) | 是 | 平台消息引用 |
| `evidence_ref` | varchar(200) | 是 | HTTP exchange 或 reliable message 引用 |
| `error_code` | varchar(128) | 是 | 技术错误或冲突码 |

约束和索引如下。

- `UNIQUE(operation, operation_id)`。
- `UNIQUE(material_id, attempt_no)`。
- `(material_id, attempt_no DESC)`。
- `(round_state, response_received_at_ms)`。
- `operation` 只能是 `putaway.material.decide@v1`、`outbound.bin.material.decide@v1` 或 `outbound.rackslot.material.decide@v1`。

WMS 的 `operation_id` 是 WMS 请求幂等 identity，不使用第一阶段 PICK 的 `command_code` 作为 material.decide 主键。PICK command、PUT command、WMS operation 和本地 material 各自保留身份，通过显式外键或引用关联。

### 6.6 旧实体边界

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

当前正式文档把 outbound `BARCODE_INVALID` 描述为重新扫码。该规则已被本 SPEC 的冻结决策替代。实现新 schema 和新服务时，WMS/ECS 契约必须同步改为 outbound `BARCODE_INVALID -> REJECT -> NG PUT -> outbound movement_report`，不能保留旧分支。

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
```

SCAN2 release 的成功消费是唯一的 BIN 业务完成转换。SCAN3/SCAN4 只能写独立退箱证据。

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

- 写入当前 material 的 `business_exception_code=BARCODE_INVALID`。
- 以 `REJECT` 进入 NG 目标。
- 不创建第二个 material，不重做 PICK，不等待第二次扫码。
- NG PUT 成功后发送 outbound movement report。
- report 收口后按 BIN 的 `CONTINUE/CLOSE` 或 RackSlot 的 `CLOSE` 继续父级编排。

## 10. 父级取消和在途证据

取消处理按以下顺序执行。

1. 锁定 task、rack/bin/material 及相关 evidence identity。
2. 写入取消来源、时间、operation/message 和原始快照引用。
3. 禁止新业务授权和新 ECS/WMS intent。
4. 扫描已有 pending command、result、WMS response 和 report。
5. 继续消费已有证据，按原 identity 更新执行状态。
6. 证据全部收口后，根据完成证据、取消事实和冲突情况决定 `COMPLETED`、`CANCELLED` 或 `REVIEW`。
7. 取消对账由 WMS 继续处理，WES 只保留证据和状态，不阻塞其他新任务。

取消不允许以下行为。

- 把 `PUTTING` 直接改成 `PUT_SUCCEEDED`。
- 把没有 ECS Result 的动作记为物理完成。
- 删除已发出的 WMS/ECS 记录。
- 用新的 command code 或新的 operation id 替代原 identity。
- 因取消而消费不存在的 `next_source_action`。

## 11. 幂等、并发和事务边界

### 11.1 幂等键

- 任务计划：`task_id + plan_revision + plan_operation_id`。
- 货架面：`task_id + plan_revision + rack_id + rack_face`。
- BIN member：`task_id + plan_revision + bin_code`。
- material.decide：`operation + operation_id`。
- 本地决定轮次：`material_id + attempt_no`。
- ECS PICK/PUT：各自的固定 `call_key` 和 `command_code`，不互用。
- movement report：使用其自身 operation identity，不能以 PICK command 代替。

### 11.2 必须原子提交的组合

以下组合必须在同一业务事务中提交。

- `plan_delta` 证据和新 `sorting_racks`。
- `bin.inbound_batch` 证据和新 `sorting_bins`。
- SCAN2 release 结果消费和 `sorting_bins.status=COMPLETED`。
- WMS ACCEPT、`next_source_action` 保存、后继 material 创建和消费标记。
- ECS Result 消费和 material execution state 更新。
- movement report 结果消费和 report state 更新。
- 父级取消记录与禁止新动作的业务状态更新。

事务失败必须整体回滚。重试使用新数据库会话，不能在已失败的会话中继续写。

### 11.3 未知和冲突

未知、超时、重复、冲突分别保留不同状态和证据。不得以“最终有一条成功记录”“设备在线”“HTTP 200 ACK”“最近一次响应”推断物理完成或替代原 identity。

## 12. 索引、外键和删除策略

### 12.1 外键

- 所有 `sorting_racks.task_id`、`sorting_bins.task_id`、`sorting_materials.task_id`、`sorting_decision_rounds.task_id` 外键指向 `sorting_tasks.task_id`。
- `sorting_bins.sorting_rack_id` 外键指向 `sorting_racks.rack_assignment_id`。
- `sorting_materials.sorting_rack_id`、`sorting_materials.sorting_bin_id` 外键分别指向对应业务主体。
- material 的 `authorized_by_material_id` 和 `next_source_material_id` 是同表自引用。
- decision round 的 `material_id`、`previous_round_id` 使用外键。
- 外部 ECS/WMS identity 不能直接作为数据库外键，使用不可变引用列并由平台证据查询验证。

### 12.2 删除

运行中的业务表禁止级联删除。任务清理只能在任务处于终态、没有待消费 evidence 且完成离线归档后执行。正常运行不物理删除 material、decision round、取消和冲突证据。

## 13. 全新 schema 和旧数据清理方案

本次没有兼容迁移。迁移目标是一个干净的新运行时。

:codex-annotation{index="1" id="8a579649-5816-419e-8e5f-441a4cd2a370"}

### 13.1 发布步骤

1. 停止旧 API、worker、beat，禁止旧代码继续写入。
2. 对联调数据库做完整备份，并核对备份可读性。
3. 按明确的 SMT-AUTO 表清单清理旧业务数据和会导致新系统误认身份的旧交互记录。其他业务域的数据不在本次清理范围。
4. 创建新业务 schema 和所需平台证据引用结构。
5. 执行全新 Alembic migration，目标为唯一 head。
6. 启动新 API、worker、beat。
7. 检查 Alembic head、API `/ready`、worker ping 和任务扫描器。
8. 只通过正式入口创建新任务，不导入旧任务、不回填旧计划、不恢复旧 command/result/report。
9. 按第 14 节验收新链路。

### 13.2 明确禁止

- 不恢复旧任务。
- 不从旧任务继续执行。
- 不导入旧业务行。
- 不做旧表到新表的映射。
- 不双写旧表。
- 不用旧 operation、command、report 续接新任务。
- 不在清理失败时启动新业务服务。

如需保留审计，旧数据库备份作为离线归档保存。新系统不得查询该归档来决定任务、货架面、BIN、material 或 report 的当前状态。

## 14. 联调验收标准

### 14.1 计划和货架面

- 收到一次有效 `sorting.task.plan_delta` 后只创建对应 `sorting_racks`。
- 重复 delivery 不增加货架面。
- 同任务更高 `plan_revision` 可以创建新的同架面版本。
- 货架取消只更新取消事实，不伪造到位或完成。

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

## 15. 实施顺序

1. 建立新业务 schema、约束、索引和平台 evidence 引用。
2. 实现任务和 `sorting_racks` 写入。
3. 实现货架到位后的 `bin.inbound_batch` 消费和 `sorting_bins`。
4. 实现 SCAN2 release 到 BIN `COMPLETED`。
5. 实现统一 material executor 和 decision round。
6. 分别接入 putaway、outbound BIN、outbound RackSlot 的请求/响应适配器。
7. 实现 ECS PICK/PUT result 消费和 movement report。
8. 实现 `next_source_action` 原子消费。
9. 实现父级取消的停止新动作、继续消费在途证据和最终收口。
10. 执行单元、集成、联调和物理现场验收。

每一步都必须先有行为测试，再接入下一层。实现过程中不得为了兼容旧任务而增加分支、旧表读路径或双写路径。

## 16. 风险和实现前置确认

以下不是本 SPEC 的业务未决项，但在编码前必须落实为契约或测试。

1. 当前文档中的 outbound `BARCODE_INVALID` 仍是重扫描述，实施前必须把 WMS/ECS 联调契约改成 NG，并明确 `business_exception_code` 的传递位置。
2. 三类决定的响应结构不同，适配器不能共享一个会丢失字段的 Pydantic response model。共享的是生命周期和投影协议。
3. 当前历史没有 putaway 和 RackSlot 决定样本，首次联调必须把完整 request/response 快照纳入验收证据。
4. movement report 的 operation identity 必须由各自 WMS 契约提供，不能复用第一阶段 PICK `command_code`。
5. return rack 的来源是直接 material，不得创建虚构 BIN 或用 BIN member 唯一键代替 rack slot 身份。
6. WMS 取消后的库存对账由 WMS 负责。WES 的取消状态只能表达已观察事实和未决外部证据，不能声称库存已经对账完成。

## 17. 结论

新系统以 `sorting_racks -> sorting_bins -> sorting_materials -> sorting_decision_rounds` 作为核心业务链，以平台 ECS/WMS evidence 作为外部交互证据。三类 material.decide 共用执行主体，保留自身请求和响应差异。`next_source_action` 是一次性授权，必须原子消费。outbound `BARCODE_INVALID` 进入 NG。父级取消独立记录，不伪造物理完成。旧数据清理后从空 schema 开始，旧任务不恢复、不继续，后续联调只验证新链路。
