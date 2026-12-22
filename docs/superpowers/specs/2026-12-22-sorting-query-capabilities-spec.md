# 建立四类通用历史查询能力并重构 SORTING-TASK 业务查询

## Context

管理员和运维人员需要从已保存的运行事实中查看货架搬运、料箱搬运、设备交互、WMS 交互以及 SORTING-TASK 业务状态。当前系统已经保存这些事实，但读取入口分散在 SMT 快照逻辑、Transport 结果投影和 HTTP exchange 历史查询中。前端如果自行拼接这些入口，就会重复实现关联、阶段解释和异常判断。

本规格采用分层方案。Transport、BIN_Roller、设备交互和 WMS 交互先形成四类独立的通用只读查询能力。SORTING-TASK 查询最后实现，负责组合四类能力并解释业务阶段。当前 SORTING-TASK 快照接口允许直接清理，不保留旧路由或旧响应结构的向上兼容。

本次只查询和分析当前记录表中的历史数据。不新增统一历史事实表，不修改写入链路，不恢复旧的 `integration_exchange`、`integration_record`、`integration_reference` 物理模型。SSE 实时变更通知属于后续独立任务。

## Stakeholders and value

- 管理员和运维人员需要判断任务当前停留的业务阶段，并查看已经记录的证据。
- 前端监控页面需要一个业务入口，不应直接组合多个底层事实查询。
- 后端维护人员需要复用四类领域查询，避免不同页面重复实现相同的历史关联规则。
- 故障分析需要明确区分已记录事实、没有记录的事实和无法建立显式关联的事实。

## Verified current state

验证日期为 2026-12-22。

| 领域 | 当前事实来源 | 已有读取能力 | 本次缺口 |
|---|---|---|---|
| SORTING-TASK | `sorting_task`、`smt_manual`、`smt_auto` 业务表 | `app/services/sorting_task_snapshot.py` 按工作线和业务编码分发快照，`app/controllers/worklines.py` 提供 `GET /work-lines/{workline_id}/sorting-task` | 旧快照结构需要清理。新的任务级监控查询尚未实现 |
| Transport | `transport_task`、`reliable_message`、`reliable_delivery_attempt`、`transport_http_exchange`、`rack_dispatch_job`、`rack_dispatch_action` | `app/integrations/wms_transport/results.py` 已区分登记、提交、结果、位置观察和闭合，`rack_dispatch_action.kind` 已保存 `ENTER`、`ROTATE`、`DEPART` 生命周期事实 | 缺少独立的通用当前态、详情和历史查询边界，也没有在结果中明确体现货架入场、旋转和离场类型 |
| BIN_Roller | `bin_roller_bin_passage`、`bin_roller_face_work`、`bin_roller_bin_return`、`bin_roller_workline_state` | 四张运行表分别保存扫描、阶段、运输引用、闭合和 drain 状态 | 缺少统一的公共查询协议，不能把四张表压缩为一个万能状态 |
| 设备交互 | `ecs_http_exchange`、`callback_receipt`、`ecs_command`、`ecs_send_evidence`、`ecs_result_evidence`、`reliable_message`、`reliable_delivery_attempt` | `app/controllers/integration_history.py` 和 `app/services/http_exchange_history.py` 支持交互历史摘要 | 缺少以 EVENT、Command、Send Evidence、Result Evidence 为中心的设备语义查询 |
| WMS 交互 | `wms_http_exchange`、`reliable_message`、`reliable_delivery_attempt`、`callback_receipt` | 已有 HTTP exchange 投影和回调接收事实 | 缺少按 operation、message、receipt 和 Transport 关联组织的 WMS 查询 |

`app/services/http_exchange_history.py` 查询的 `integration_exchange_summary` 和 `integration_record_summary` 是由当前运行表派生的兼容视图。它们不代表本次要恢复的旧物理实体。旧设计文档中关于三个旧实体的迁移内容不属于本次工作。

## What is working well and must remain unchanged

1. `app/controllers/worklines.py` 的快照读取已经使用 PostgreSQL `REPEATABLE READ, READ ONLY` 事务。新查询沿用这一只读一致性边界。
2. `app/services/sorting_task_snapshot.py` 已按 `smt_manual` 和 `smt_auto` 分发。新的业务查询继续以现有业务编码为入口，不创建第二套任务身份模型。
3. `TransportTaskResult.project()` 已区分提交、结果、位置观察和闭合。新查询必须保留这些语义边界。
4. BIN_Roller 四张运行表代表不同事实边界。查询层不得合并成一个持久化快照表。
5. HTTP body 的现有权限和审计边界保持不变。新查询只返回摘要和证据引用。
6. Transport、BIN_Roller、ECS、WMS 和 SORTING-TASK 的写入、发送、回调接收、结果应用和任务推进逻辑保持不变。

## Goals

1. 提供四类可独立复用的通用只读查询能力。
2. 统一分页、观察时间、完整性和限制说明的响应协议。
3. 在四类通用查询稳定后清理旧 SORTING-TASK 快照入口。
4. 最后实现 SORTING-TASK 业务查询编排，面向前端监控页面输出业务 DTO。
5. 所有业务判断都能回溯到当前记录中的显式证据。
6. 用测试验证查询无副作用、关联不猜测、权限不越界和历史语义不混淆。

## Non-goals

- 新增统一历史事实表。
- 创建或迁移 `integration_exchange`、`integration_record`、`integration_reference` 物理模型。
- 保留旧 `GET /work-lines/{workline_id}/sorting-task` 路由或旧 `SortingTaskSnapshotResponse` 结构。
- 修改任何写入、发送、回调、重试、结果应用或任务推进逻辑。
- 通过查询触发 Transport 注册、WMS 重试、ECS 重发、Result 消费、BIN_Roller 推进或历史补写。
- 通过时间邻近、相同文本、最终状态或设备编码猜测跨领域关系。
- SSE、WebSocket、消息推送和实时订阅。
- 前端页面实现和视觉改造。
- 新增原始 HTTP body 读取权限。

## Target architecture

```text
TransportQuery ───────────────┐
BinRollerQuery ────────────────┤
DeviceInteractionQuery ────────┼──> SortingTaskQuery ──> 前端监控接口
WmsInteractionQuery ───────────┘
```

四类通用查询提供领域事实。`SortingTaskQuery` 负责查询 SortingTask 自身、识别 `smt_manual` 或 `smt_auto`、调用领域查询、解释业务阶段、归纳业务异常并合并完整性限制。

SORTING-TASK 不直接复制四类查询的底层 SQL。它只通过查询服务边界消费领域结果和现有 SortingTask 业务事实。

## Shared query contract

所有新查询使用统一响应外壳。

```json
{
  "items": [],
  "summary": {},
  "page": {
    "next_cursor": null,
    "has_more": false
  },
  "observed_at": "2026-12-22T10:00:00.000000Z",
  "completeness": {
    "state": "COMPLETE",
    "limitations": []
  }
}
```

`completeness.state` 允许以下值。

- `COMPLETE` 表示请求范围内的必要记录已经读取，关联依据完整。
- `PARTIAL` 表示部分记录或部分关联事实缺失，剩余结果仍可展示。
- `UNKNOWN` 表示现有记录不足以判断目标事实。
- `NOT_RECORDED` 表示目标事实没有被当前系统保存。它只能用于事实字段或 limitation code，不能解释为事实没有发生。

限制项至少包含以下字段。

```json
{
  "code": "RELATION_NOT_RECORDED",
  "domain": "device",
  "message": "当前记录未保存该设备事件与任务的直接关联"
}
```

查询协议固定如下。

- `limit` 默认 50，范围为 1 到 200。
- 历史查询使用不透明 cursor。cursor 必须由服务端签名或使用不可伪造的完整性校验，并携带过滤条件规范化后的指纹、排序版本、第一页生成时的 `observed_upper_bound` 和最后一条记录的完整排序键与稳定 ID；篡改、过滤条件变化、排序版本不兼容或超出有效格式时返回 400。
- 默认排序为 `occurred_at DESC, stable_id DESC`。没有 `occurred_at` 时使用领域定义的记录时间和稳定 ID。后续页使用 keyset 条件，并限制在 cursor 的 `observed_upper_bound` 内，因此第一页之后写入的记录不会出现在同一 cursor 链中，也不会造成已有记录因 offset 位移而重复或跳过。
- `from_at` 和 `until_at` 必须同时出现。
- 时间窗口最大 90 天。未提供时间范围时默认查询最近 90 天。
- 所有时间以 UTC 输出，沿用现有 `UtcTime` 序列化方式。
- 一个请求内的查询在单次只读一致性事务中执行。
- 数据库异常、查询超时和权限错误返回相应 5xx 或 403，不伪装成 `PARTIAL`。
- 已知留存缺失、诊断记录缺失和无显式关联使用 `PARTIAL`、`UNKNOWN` 或 `NOT_RECORDED`，并附带限制项。
- 查询代码必须保持只读，不调用具有业务副作用的方法。

四类通用查询的结果必须携带后续业务编排需要的稳定关联身份，包括适用时的 `transport_task_id`、`operation_id`、`scope_id`、`step_id`、`message_id`、`receipt_id`、`command_code` 和 `source_event_receipt_id`。

### Cursor ownership and time normalization

新监控查询不得复用 `app/services/pagination.py` 中只编码数据库 ID 的旧 `paginate_cursor`，也不得复用 `app/schemas/query.py:88-92` 仅允许 64 字符的 `CursorParams`。旧 helper 没有过滤条件、排序版本、观察上界和服务端完整性校验，不能满足本协议。

`app/services/queries/common.py` 是新 cursor 的唯一实现者。cursor 载荷至少包含 `query_kind`、规范化过滤条件指纹、时间范围、排序版本、`observed_upper_bound`、最后一条记录的 `sort_at`、`stable_id` 和 `time_basis`。服务端使用现有受保护的应用密钥，通过独立的 domain separator 生成签名；cursor 不是认证 token，也不能被其他认证流程接受。新监控 schema 为 cursor 预留足够的长度（至少 2048 个 ASCII 字符），并在签名验证前拒绝超长输入。

每一条可分页事实都必须在查询投影中计算两个不同的时间键：

- `sort_at` 用于结果排序。优先使用领域事实的 `occurred_at`，缺失时按领域固定表格回退到该行可靠的记录时间，并将来源写入 `time_basis`。回退到记录时间不能声称这是源事件发生时间。
- `visibility_at` 用于快照边界。它表示该行首次可被本系统查询到的保存时间，不能使用可被后续更新改变的 `updated_at`。

第一页把服务端生成的 UTC `observed_upper_bound` 固定为请求开始时的观察时间，并要求 `visibility_at <= observed_upper_bound`。后续页继续使用相同上界和 keyset 条件 `(sort_at, stable_id) < (last_sort_at, last_stable_id)`。这样，第一页之后保存的新行不会进入同一 cursor 链，即使它的业务 `occurred_at` 早于上界也不会进入。没有可靠 `sort_at` 但有不可变 `visibility_at` 的记录使用 `visibility_at` 排序并标记 `ROW_CREATED_AT`。只有可变 `updated_at` 的当前态行（例如 `WorklineState`）不进入历史分页，只能在 current 接口返回。两者都没有的历史记录不能伪造时间窗命中，历史列表/时间线排除这些行，同时在 `summary` 返回 `unknown_time_count`，并附带 `TIME_NOT_RECORDED` 限制；详情接口仍可返回该事实及 `sort_at=null`。这条规则适用于 `EcsSendEvidence`、`EcsResultEvidence` 等可选源时间为空的事实，避免使用命令创建时间或查询时间冒充事件时间。`stable_id` 必须按领域固定为不可变、可比较的公开身份，并在编码和比较时使用同一规范化格式。

## Four common query capabilities

### TransportQuery

TransportQuery 提供列表、当前详情和已记录证据历史三类接口。

```text
GET /api/v1/transports
GET /api/v1/transports/{transport_task_id}
GET /api/v1/transports/{transport_task_id}/history
```

#### 列表接口

`GET /api/v1/transports` 支持以下查询参数。

| 参数 | 类型 | 语义 |
|---|---|---|
| `workline_id` | string | 精确匹配 `transport_task.workline_id` |
| `owner_domain` | string | 精确匹配任务所有域 |
| `kind` | enum | `RACK_MOVE`、`RACK_ROTATE`、`BIN_MOVE`、`BIN_EXCHANGE` |
| `rack_lifecycle_type` | enum | `ENTRY`、`ROTATION`、`DEPARTURE`、`UNKNOWN`，只适用于货架搬运 |
| `cycle_id` | string | 精确匹配同一货架生命周期的本地分组键 |
| `state` | enum | 按提交、结果或闭合状态过滤，不把多个阶段压缩成一个物理完成状态 |
| `from_at` / `until_at` | datetime | 按创建或记录时间过滤，必须同时提供 |
| `limit` | integer | 默认 50，范围 1 到 200 |
| `cursor` | string | 不透明分页游标 |

列表项返回摘要字段，详情接口返回完整当前投影。所有列表排序必须稳定，使用 `created_at DESC, transport_task_id DESC`，历史接口使用 `occurred_at DESC, evidence_id DESC`。

#### 货架生命周期类型

`rack_lifecycle_type` 使用货架搬运生命周期术语，不表达仓储接收语义。允许值为 `ENTRY`、`ROTATION`、`DEPARTURE`、`UNKNOWN`。`BIN_MOVE` 和 `BIN_EXCHANGE` 的该字段为 `null`。

类型必须从 `rack_dispatch_action.kind` 与 `rack_dispatch_action.transport_task_id` 的唯一显式关联得到。

| `rack_dispatch_action.kind` | `rack_lifecycle_type` |
|---|---|
| `ENTER` | `ENTRY` |
| `ROTATE` | `ROTATION` |
| `DEPART` | `DEPARTURE` |

`DEPARTURE_DECIDE` 是离场决策事实，不是实际搬运类型。它只能作为关联证据返回，不能单独把 TransportTask 分类为 `DEPARTURE`。如果没有唯一的 `rack_dispatch_action` 关联，返回 `UNKNOWN`，并添加 `RACK_LIFECYCLE_NOT_RECORDED` 或 `RACK_LIFECYCLE_RELATION_AMBIGUOUS` 限制项。不得根据 `kind=RACK_MOVE`、`kind=RACK_ROTATE`、operation 文本或时间顺序猜测生命周期类型。

#### 当前详情字段

```json
{
  "transport_task_id": "transport-001",
  "client_request_id": "client-001",
  "operation_id": "operation-001",
  "kind": "RACK_MOVE",
  "workline_id": "12",
  "station_id": "station-01",
  "owner_domain": "smt_auto",
  "created_at": "2026-12-22T10:00:00.000000Z",
  "cycle_id": "cycle-001",
  "rack_lifecycle": {
    "relation": "MATCHED",
    "type": "ENTRY",
    "rack_id": "rack-001",
    "dispatch_job_id": "job-001",
    "dispatch_action_id": "action-001",
    "dispatch_action_kind": "ENTER",
    "action_phase": "APPLIED",
    "action_ordinal": 1
  },
  "submission": {
    "state": "ACCEPTED",
    "exchange_id": "exchange-001",
    "acceptance_request_record_id": "record-001",
    "acceptance_response_record_id": "record-002",
    "delivery_state": "SENT",
    "delivery_uncertain": false,
    "attempt_count": 1,
    "response": {
      "state": "ACKNOWLEDGED",
      "http_status": 200,
      "protocol_code": "OK",
      "record_id": "record-003"
    }
  },
  "outcome": {
    "state": "APPLIED",
    "pending": false,
    "pending_revision": null,
    "applied_revision": 3,
    "applied_result_receipt_id": 101,
    "applied_trigger_receipt_id": 100,
    "position_observation": {},
    "member_facts": {}
  },
  "closure": {
    "state": "CLOSED",
    "reason": "RECORDED_OUTCOME",
    "basis": {}
  },
  "evidence_refs": []
}
```

字段来源和语义必须保持以下边界。

| 字段 | 来源 | 语义和可为空条件 |
|---|---|---|
| `transport_task_id` | `transport_task.transport_task_id` | Transport 任务稳定身份，永不使用数据库自增 `id` 作为公开任务身份 |
| `client_request_id` | `transport_task.client_request_id` | 调用方幂等身份；任务存在时必填 |
| `operation_id` | `transport_task.operation_id` | 原始业务操作身份；任务存在时必填 |
| `kind` | `transport_task.kind` | 只描述 `RACK_MOVE`、`RACK_ROTATE`、`BIN_MOVE` 或 `BIN_EXCHANGE` 协议类型，不表达生命周期阶段 |
| `workline_id` / `station_id` / `owner_domain` | `transport_task` | 任务归属；`station_id` 和 `owner_domain` 可以为 null |
| `created_at` | `transport_task.created_at` | 任务登记时间，不等于发送时间、接纳时间或物理完成时间 |
| `cycle_id` | `transport_task.cycle_id` | 同一货架生命周期的本地分组键；非货架任务可以为 null |
| `rack_lifecycle` | `rack_dispatch_action` 与 `rack_dispatch_job` 的唯一显式关联 | 只有匹配到唯一 `transport_task_id` 才返回 `MATCHED`；未记录、歧义和非货架任务分别返回 `NOT_RECORDED`、`AMBIGUOUS` 或 `NOT_APPLICABLE` |
| `submission.state` | `submission_acceptance`、`reliable_message` 和投递证据 | 只表达登记、接纳、投递和响应事实，不表达物理完成 |
| `submission.exchange_id` | `transport_task.submission_exchange_id` 或可靠消息交换身份 | 没有提交交换记录时为 null |
| `submission.acceptance_*` | `acceptance_request_record_id`、`acceptance_response_record_id` 和接纳快照 | 接纳记录缺失时为 null，不能用 HTTP 200 补齐 |
| `submission.delivery_state` | `reliable_message.status` 和 `reliable_delivery_attempt.attempt_state` | 表达可靠投递状态；`SENT` 只表示发送证据存在，不表示对端业务完成 |
| `submission.response` | `transport_http_exchange` 或投递尝试响应字段 | HTTP、协议和记录 ID 可以分别为 null；没有响应记录时 state 为 `NONE` 或 `UNKNOWN` |
| `outcome.pending` | `transport_task.pending_outcome` | 有更高版本结果等待应用时为 true；不表示结果已经应用 |
| `outcome.applied_revision` | `transport_task.applied_outcome_revision` | 已应用结果 revision；为 null 表示没有已应用结果 |
| `outcome.applied_result_receipt_id` / `applied_trigger_receipt_id` | `transport_task` | 只引用实际保存的 receipt；没有引用时为 null |
| `outcome.position_observation` | `transport_task.position_observation` | 已保存的位置观察；不能由 outcome 或 HTTP response 推导 |
| `outcome.member_facts` | `transport_task.member_positions` 和应用结果 | 只返回已保存的料箱成员事实 |
| `closure` | Query projection from recorded facts | 只有存在可证明的闭合依据才返回 `CLOSED`；否则返回 `OPEN` 或 `UNDETERMINED`，不能由 HTTP 成功、回调接收或结果存在单独推导 |
| `evidence_refs` | 各事实表的稳定 ID | 只包含来源类型、来源 ID、时间和可选 revision，不返回原始 HTTP body |

状态字段必须允许 `null`、`NONE`、`UNKNOWN` 和 `UNDETERMINED` 的明确差异。`null` 表示该来源没有对应字段；`NONE` 表示查询范围内明确没有该类证据；`UNKNOWN` 表示记录不足以判断；`UNDETERMINED` 表示任务仍存在但闭合结论无法从当前事实证明。

#### 历史接口

`GET /api/v1/transports/{transport_task_id}/history` 返回已记录证据时间线，而不是推测出的状态机转换。`event_type` 只允许以下值：

| `event_type` | 事实来源 | 生成条件 | `occurred_at` |
|---|---|---|---|
| `TASK_REGISTERED` | `transport_task` | 任务记录存在 | `transport_task.created_at` |
| `SUBMISSION_ACCEPTANCE_RECORDED` | `transport_task.submission_acceptance` | 接纳快照存在且通过身份校验 | 接纳快照的 `accepted_at` |
| `DELIVERY_ATTEMPT_STARTED` | `reliable_delivery_attempt` | 投递尝试记录存在 | `started_at` |
| `DELIVERY_ATTEMPT_FINISHED` | `reliable_delivery_attempt` | `finished_at` 不为空 | `finished_at` |
| `HTTP_RESPONSE_OBSERVED` | `reliable_delivery_attempt` 或 `transport_http_exchange` | response record 或 response wire 被保存 | `response_observed_at`，缺失时使用完成时间 |
| `SUBMISSION_RECONCILED` | `transport_http_exchange` | 出站提交被投影到 Transport HTTP 交换记录 | `finished_at` |
| `RESULT_CALLBACK_RECEIVED` | `transport_http_exchange` / `callback_receipt` | `interaction_kind=RESULT_CALLBACK` 且有 Transport 任务显式匹配 | callback 的记录时间 |
| `POSITION_CALLBACK_RECEIVED` | `transport_http_exchange` / `callback_receipt` | `interaction_kind=POSITION_CALLBACK` 且有 Transport 任务显式匹配 | callback 的记录时间 |
| `OUTCOME_RECORDED` | `pending_outcome` 或 callback 证据 | 结果已保存但尚未成为 applied outcome | receipt 或 callback 记录时间 |
| `OUTCOME_APPLIED` | `applied_outcome` 与 `applied_result_receipt_id` | applied outcome revision 和来源 receipt 同时存在 | 来源 receipt 或 callback 记录时间 |
| `POSITION_OBSERVATION_RECORDED` | `position_observation` | 位置观察及其 receipt 引用已保存 | observation receipt 或 callback 记录时间 |

每个历史项至少包含：

```json
{
  "evidence_id": "attempt-001",
  "event_type": "HTTP_RESPONSE_OBSERVED",
  "occurred_at": "2026-12-22T10:01:00.000000Z",
  "recorded_at": "2026-12-22T10:01:00.100000Z",
  "source": {
    "kind": "TRANSPORT_HTTP_EXCHANGE",
    "id": "exchange-001",
    "revision": 2
  },
  "transport_task_id": "transport-001",
  "rack_lifecycle_type": "ENTRY",
  "state": {
    "delivery": "SENT",
    "protocol": "ACKNOWLEDGED",
    "application": "NOT_APPLIED"
  },
  "evidence_refs": []
}
```

历史项只能由上述事实来源和 RackDispatch 显式关联生成。没有独立记录的字段变更不生成伪造 diff；没有独立的闭合事件时不生成 `TASK_CLOSED`。当前详情中的 `closure` 是投影结果，不是历史事件。相同来源 ID、来源 revision 和 event type 不得重复返回；不同来源的证据必须分别保留。

必须保留登记、接纳、发送、响应、结果记录、结果应用和闭合之间的差异。HTTP 成功不能单独映射为货架物理完成。对于同一 `cycle_id`，查询结果应能按 `ENTRY`、`ROTATION`、`DEPARTURE` 展示各阶段的独立 TransportTask 及其证据。缺少生命周期显式关联时，必须保留 `UNKNOWN`，不能把未知类型折叠进任意一种已知类型。

### BinRollerQuery

BinRollerQuery 必须保留四张运行表的事实边界。`BinPassage`、`FaceWork`、`BinReturn` 和 `WorklineState` 不是同一种通用状态对象，查询结果必须通过 `fact_type` 明确区分来源；跨表关联只能使用保存的 scope、外键或业务引用，不能使用时间邻近、料箱号相同、操作文本相似或当前状态顺序猜测关联。

接口如下。

```text
GET /api/v1/bin-roller/scopes
GET /api/v1/bin-roller/scopes/{scope_id}
GET /api/v1/bin-roller/scopes/{scope_id}/history
GET /api/v1/bin-roller/work-lines/{workline_id}/current
```

`/scopes` 返回四类事实的统一列表摘要；`/{scope_id}` 是按 `owner_domain + workline_id + scope_id` 聚合的 scope 视图，只返回能够由显式 scope 关系证明属于该 scope 的事实，不把 `scope_id` 当作单行主键；`/history` 返回保存的证据观察，不承诺还原没有行版本表支持的完整状态机；`work-lines/{workline_id}/current` 返回该 owner/workline 下当前未闭合的 BinPassage、FaceWork、BinReturn，以及 WorklineState 当前行。所有接口使用统一响应外壳、UTC 时间、默认 `limit=50`、最大 `limit=200` 和不透明 cursor。详情若要定位单行，必须额外携带 `fact_type + id`，不能仅凭 scope_id 选择一行。

支持以下过滤器：

- `owner_domain`、`workline_id`：必须作为隔离条件，不能由请求体中的 scope 字符串覆盖。
- `scope_kind`：仅适用于 `BinPassage`，取 `TASK` 或 `LINE`。
- `scope_id`：只匹配表中保存的 scope_id；它是领域内局部聚合身份。只有结合 `fact_type`/`scope_kind` 和写入方的显式语义，才能解释为任务或 line run；不能把同一个字符串自动等同于 SortingTask、TransportTask 或其他表的 ID。
- `bin_code`：只匹配表中已保存的规范料箱号；原始扫描文本不从查询接口重新解析。
- `purpose`、`phase`：仅适用于 `FaceWork`，分别取 `SUPPLY`/`DRAIN` 和模型约束中的六个 phase。
- `return_state`：仅适用于 `BinReturn`，取 `OBSERVED`、`WAITING`、`READY`、`ALLOCATING`、`MOVING` 或 `WAIT_FACT`。
- `open_only`：只筛选 `closed_at IS NULL` 的三类 Scope 行；WorklineState 始终是当前行，不能把 `closed_at` 规则套到它。
- `from_at`、`until_at`：必须同时提供，按可查询的事实时间过滤，最长 90 天；没有可靠时间来源的证据不得伪装成命中时间窗。

#### 统一 Scope 字段语义

三张 Scope 表（BinPassage、FaceWork、BinReturn）共用以下字段；WorklineState 只在单独字段表中定义身份和当前状态。查询结果必须保留原始 `fact_type`：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `id` | 当前表主键，是该表事实行的稳定查询身份 | 不为空 | 不能当作跨表或物理料箱身份 |
| `owner_domain`、`work_line_id` | 写入时保存的领域和工作线隔离键 | 不为空 | 不能从 scope_id、Transport caller 或事件文本推导 |
| `scope_id` | 当前事实所属的局部任务或 line run 标识；具体含义由 `fact_type`、`scope_kind` 和写入方约定共同确定 | 不为空且非空字符串 | 不能脱离事实类型自动解释成 SortingTask ID、TransportTask ID 或其他表的 ID |
| `revision` | 当前行的单调递增修订计数；每次 repository update/close 会增加 | 不为空，初始值为 0 | 不能展开成 `revision` 个历史版本，也不能恢复变更前字段 |
| `created_at` | 事实行登记时间 | 不为空 | 不是扫描发生时间、命令发送时间或物理完成时间 |
| `updated_at` | 当前行最后一次保存变更的时间 | 不为空 | 不能作为所有历史事件的发生时间 |
| `closed_at`、`close_reason` | 显式闭合记录及闭合原因；两者必须同时存在或同时为空 | 未闭合时均为 null | 不能从最终 phase/state、HTTP 成功或 result 存在推导闭合 |

#### BinPassage 字段语义

`fact_type=BIN_PASSAGE` 时返回：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `scope_kind` | 表中保存的 `TASK` 或 `LINE`，表示 passage 所属聚合范围 | 不为空 | 不能从 scope_id 的格式猜测 |
| `bin_code` | 已保存的规范料箱号；可为空表示原始扫描未能得到规范料箱身份 | 可为空 | 不能用 scan 事件的相似文本补填 |
| `scan1_event_id`/`scan1_visit_key` | SCAN1 的显式事件和访问键；两者必须成对 | 可同时为空，仅当有 SCAN2；否则必须成对存在 | 不能把有 SCAN1 解释成已到达、已入位或已完成 |
| `scan2_event_id`/`scan2_visit_key` | SCAN2 的显式事件和访问键；两者必须成对 | 可同时为空 | 不能把缺少 SCAN2 解释成扫描失败或料箱未到达 |
| `scan1_command_code` | 由 SCAN1 触发的 ECS 方向命令引用 | 可为空 | 命令引用不代表发送成功、设备执行成功或物理位置改变 |
| `scan1_consumed_result_id` | 已消费且通过应用校验的 SCAN1 Result 内容指纹/消费标记；不是可重新查询的 Result 主键 | 可为空 | 不能从该标记反推出完整 Result、物理位置或历史消费时间 |
| `production_record_id` | SCAN2 被生产领域接收后保存的业务记录引用 | 可为空 | 不能从 scan2 存在或命令成功补填 |
| `release_command_code`、`release_consumed_result_id` | SCAN2 放行命令及其消费标记 | 可分别为空，但消费标记存在时命令必须存在 | 不能把放行命令、HTTP ACK 或消费标记解释成料箱已离开 |

#### FaceWork 字段语义

`fact_type=FACE_WORK` 时返回：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `purpose` | `SUPPLY` 表示任务供料面，`DRAIN` 表示工作线排空面 | 不为空 | 不能由 rack_id、phase 或 scope_kind 反推 |
| `plan_revision`、`change_id`、`demand_state` | SUPPLY 的计划版本、变更身份和需求状态；DRAIN 必须为空 | SUPPLY 必须存在；DRAIN 必须为空 | 不能用当前计划或当前任务补历史计划字段 |
| `rack_id`、`rack_face` | 目标货架及面位 | 不为空 | 不能推导货架当前物理位置 |
| `rack_job_id`、`preparation_action_id` | RackDispatch 显式作业和准备动作引用 | 可为空 | 不能由 TransportTask、rack_id 或时间邻近创建关联 |
| `phase` | 当前已保存阶段：`WAIT_RACK`、`WAIT_FEED_DECISION`、`FEED_MOVE`、`RETURN_WINDOW`、`WAIT_RETURN_DECISION`、`RETURN_MOVE` | 不为空；闭合行保留最后 phase | 不能从当前 phase 生成上一阶段或阶段转换时间 |
| `feed_operation_id`、`feed_message_id`、`feed_cursor` | WMS 供料请求身份、可靠消息引用和已保存的供料游标 | 按流程可为空；cursor 可为 0 | 消息存在或 cursor 前进不代表 WMS 成功、料箱已物理搬运或供料已完成 |
| `window_id`、`window_kind` | 当前 return window 身份及 `SEGMENT`/`FACE_END`/`PURE_RETURN` 类型 | 成对为空或存在 | 被清空的 window 不表示从未创建；不能推导历史 window 列表 |
| `step_id` | 当前开放执行步骤身份 | 非执行阶段通常为空；闭合行可保留或被清理 | 不能由当前 step 推导已完成步骤数量 |
| `return_operation_id`、`return_message_id`、`return_members` | WMS 回流决策请求、消息和保存的候选成员快照 | 可为空 | 不代表决策成功、成员已回流或成员顺序在历史上始终不变 |
| `current_client_request_id`、`current_transport_task_id` | 当前未完成或待消费的 BIN_MOVE 关联 | 可为空；仅是当前引用 | 清空不证明从未发送；存在不证明 Transport 已完成 |
| `consumed_outcome_revision` | FaceWork 已消费的 Transport outcome revision | 可为空 | 不能推导 outcome 的完整内容或物理完成时间 |
| `review_reason` | 写入链路保存的人工复核/异常原因 | 可为空 | 不能把 null 解释成“无异常”或自行生成异常原因 |

#### BinReturn 字段语义

`fact_type=BIN_RETURN` 时返回：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `bin_code` | 回流事实保存的规范料箱号 | 可为空 | 不能从 SCAN3/SCAN4 原始文本猜测 |
| `scan3_event_id`/`scan3_visit_key`、`scan4_event_id`/`scan4_visit_key` | SCAN3/SCAN4 的显式事件与访问键，分别成对 | 每一对可同时为空，但至少一对存在 | 不能从 event id 顺序推导物理路径或完整扫描序列 |
| `scan3_command_code`、`scan3_consumed_result_id`、`scan4_command_code`、`scan4_consumed_result_id` | 两个扫描点的 ECS 命令和消费标记 | 消费标记存在时对应命令必须存在 | 不能将命令、ACK 或消费标记解释为料箱已到目标位置 |
| `first_scan4_event_id`、`first_scan4_received_at`、`fifo_visit_key` | 首次有效 SCAN4 的 FIFO 锚点，三者必须同时存在或同时为空 | 可为空 | 不能由当前 scan4_event_id 补出首次 FIFO 事实 |
| `is_current` | 当前回流根标记；不是物理位置标记 | 不为空 | `false` 不说明被哪个新事实替代，除非有显式关联 |
| `return_state` | 当前回流工作状态：`OBSERVED`、`WAITING`、`READY`、`ALLOCATING`、`MOVING`、`WAIT_FACT` | 不为空 | 不能解释为设备或料箱的物理状态 |
| `selected_face_work_id`、`selected_step_id` | 通过复合外键保存的 FaceWork 选择和步骤关联 | 成对为空或存在 | 不能由相同 rack/bin 或时间顺序建立选择关系 |
| `transport_task_id`、`client_request_id`、`caller` | 当前回流 BIN_MOVE 的任务、幂等请求和调用方快照 | 可为空；执行态按约束必须成套 | 不能从 caller 推导任务完成，清空也不代表没有历史搬运 |
| `consumed_outcome_revision` | BinReturn 已消费的 Transport outcome revision | 可为空 | 不能推导未保存的 member fact、目标位置或完成时间 |

#### WorklineState 字段语义

`fact_type=WORKLINE_STATE` 时返回复合身份 `owner_domain + work_line_id`，而不是 Scope 行：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `line_run_id` | 当前工作线运行实例身份；启动新排空运行时保存 | IDLE 且无运行时可为空 | 不能把 null 解释为没有历史运行 |
| `revision`、`updated_at` | 当前工作线行修订计数和最后更新时间 | 不为空 | 不能从 revision 还原过去的 drain phase、cursor 或 operation |
| `drain_phase` | 当前排空阶段：`IDLE`、`REQUESTED`、`WAIT`、`USING` | 不为空 | 不能从 USING 推导已经完成排空 |
| `drain_operation_id`、`drain_message_id` | 当前排空 WMS 操作和可靠消息引用 | IDLE 时必须为空，非 IDLE 时必须存在 | 消息存在不代表 WMS 已返回成功决策 |
| `drain_retry_at` | WAIT 阶段保存的下一次重试时间 | 仅 WAIT 可存在 | 不能推导重试实际发生或后续结果 |
| `candidate_cursor` | 当前排空决策候选游标 | IDLE 时为空，非 IDLE 时非负 | 不能解释为已完成候选数量或货架已离场数量 |
| `drain_review_reason` | 写入链路保存的排空复核原因 | 可为空 | 不能由 IDLE、超时或缺少记录自行生成原因 |

#### BinRoller 历史条目

历史接口返回“可证明的证据观察”，不是从当前行重建的完整状态机。每项至少包含 `evidence_id`、`event_type`、`occurred_at`、`recorded_at`、`time_basis`、`source.kind`、`source.id`、可用时的 `source.revision`、`fact_type` 和 `evidence_refs`。`time_basis` 取 `SOURCE_EVENT_TIME`、`SOURCE_RECEIVED_AT`、`ROW_CREATED_AT` 或 `ROW_UPDATED_AT`，前两者才表示源事件时间；使用行时间时必须明确它只是观察/登记时间。

允许的 `event_type` 与生成规则如下：

| `event_type` | 事实来源 | 生成条件 | `occurred_at` 与 `time_basis` |
|---|---|---|---|
| `SCOPE_REGISTERED` | BinPassage、FaceWork 或 BinReturn 当前行 | 行存在 | `created_at` / `ROW_CREATED_AT` |
| `PASSAGE_SCAN1_RECORDED`、`PASSAGE_SCAN2_RECORDED` | BinPassage 关联的 ECS callback/event 记录 | 对应 event id 与 visit key 成对存在，且源事件可读 | 源 event timestamp / `SOURCE_EVENT_TIME`；`recorded_at` 为源 receipt 接收时间 |
| `PASSAGE_DIRECTION_COMMAND_RECORDED` | BinPassage 当前行 | `scan1_command_code` 或 `release_command_code` 存在 | `updated_at` / `ROW_UPDATED_AT`；不得冒充命令发送时间 |
| `PASSAGE_RESULT_CONSUMED` | BinPassage 当前行 | 对应 command 和 consumed result marker 同时存在 | `updated_at` / `ROW_UPDATED_AT`；不得冒充 Result 发生时间 |
| `PASSAGE_CLOSED` | BinPassage 当前行 | `closed_at` 和 `close_reason` 同时存在 | `closed_at` / `ROW_UPDATED_AT`，表示应用记录闭合的时间，不是物理完成时间 |
| `FACE_WORK_REGISTERED` | FaceWork 当前行 | 行存在 | `created_at` / `ROW_CREATED_AT` |
| `FACE_RACK_PREPARATION_LINKED` | FaceWork 当前行和显式 RackDispatch 引用 | `rack_job_id` 与 `preparation_action_id` 均存在 | `updated_at` / `ROW_UPDATED_AT` |
| `FACE_FEED_REQUEST_RECORDED`、`FACE_RETURN_REQUEST_RECORDED` | FaceWork 当前行 | 对应 operation id 与 message id 成对存在 | `updated_at` / `ROW_UPDATED_AT` |
| `FACE_PHASE_OBSERVED` | FaceWork 当前行 | `phase` 可读 | `updated_at` / `ROW_UPDATED_AT`；这是当前观察，不是阶段转换 |
| `FACE_WINDOW_OBSERVED` | FaceWork 当前行 | `window_id` 与 `window_kind` 成对存在 | `updated_at` / `ROW_UPDATED_AT`；不能还原已清除的窗口 |
| `FACE_TRANSPORT_LINKED` | FaceWork 当前行 | current client request 和 Transport task 同时存在 | `updated_at` / `ROW_UPDATED_AT`；仅证明当前引用存在 |
| `FACE_OUTCOME_CONSUMED` | FaceWork 当前行 | `consumed_outcome_revision` 存在 | `updated_at` / `ROW_UPDATED_AT`；不包含未保存的 outcome 内容 |
| `FACE_REVIEW_RECORDED` | FaceWork 当前行 | `review_reason` 非空 | `updated_at` / `ROW_UPDATED_AT` |
| `FACE_WORK_CLOSED` | FaceWork 当前行 | `closed_at` 和 `close_reason` 同时存在 | `closed_at` / `ROW_UPDATED_AT`，表示应用记录闭合的时间，不是供料或回流完成时间 |
| `RETURN_SCAN3_RECORDED`、`RETURN_SCAN4_RECORDED` | BinReturn 关联的 ECS callback/event 记录 | 对应 event id 与 visit key 成对存在，且源事件可读 | 源 event timestamp / `SOURCE_EVENT_TIME`；`recorded_at` 为 receipt 接收时间 |
| `RETURN_SCAN4_FIFO_ANCHORED` | BinReturn 当前行 | `first_scan4_event_id`、`first_scan4_received_at`、`fifo_visit_key` 均存在 | `first_scan4_received_at` / `SOURCE_RECEIVED_AT` |
| `RETURN_STATE_OBSERVED` | BinReturn 当前行 | `return_state` 可读 | `updated_at` / `ROW_UPDATED_AT`；不是状态转换记录 |
| `RETURN_FACE_SELECTED` | BinReturn 当前行 | selected FaceWork 和 step 成对存在且复合关联有效 | `updated_at` / `ROW_UPDATED_AT` |
| `RETURN_TRANSPORT_LINKED` | BinReturn 当前行 | Transport task、client request 和 caller 均存在 | `updated_at` / `ROW_UPDATED_AT` |
| `RETURN_OUTCOME_CONSUMED` | BinReturn 当前行 | `consumed_outcome_revision` 存在 | `updated_at` / `ROW_UPDATED_AT` |
| `BIN_RETURN_CLOSED` | BinReturn 当前行 | `closed_at` 和 `close_reason` 同时存在 | `closed_at` / `ROW_UPDATED_AT`，表示应用记录闭合的时间，不是料箱物理到位时间 |
| `WORKLINE_STATE_OBSERVED` | WorklineState 当前行 | 行存在 | `updated_at` / `ROW_UPDATED_AT` |
| `WORKLINE_DRAIN_REQUEST_RECORDED` | WorklineState 当前行 | drain operation 和 message 同时存在 | `updated_at` / `ROW_UPDATED_AT`；不是 WMS 响应时间 |
| `WORKLINE_DRAIN_PHASE_OBSERVED` | WorklineState 当前行 | `drain_phase` 可读 | `updated_at` / `ROW_UPDATED_AT`；不是阶段转换记录 |
| `WORKLINE_DRAIN_CURSOR_OBSERVED` | WorklineState 当前行 | `candidate_cursor` 非空 | `updated_at` / `ROW_UPDATED_AT` |
| `WORKLINE_REVIEW_RECORDED` | WorklineState 当前行 | `drain_review_reason` 非空 | `updated_at` / `ROW_UPDATED_AT` |

查询不得为每个 `revision` 生成一条历史，也不得生成没有对应源记录的 `PHASE_CHANGED`、`STATE_CHANGED`、`TRANSPORT_COMPLETED`、`BIN_PLACED`、`SCOPE_CLOSED` 或字段级 diff。当前行被清空的 operation、window、step、Transport、selection 或 outcome 引用只能返回“当前不可用/未记录”的限制，不能恢复其过去值。若请求要求完整状态迁移而现有表没有行版本或独立事件记录，响应 `completeness.state=PARTIAL` 或 `NOT_RECORDED`，并列出限制码；这不是数据库查询失败。

### DeviceInteractionQuery

DeviceInteractionQuery 只读取设备交互已经保存的五类事实，并通过 `fact_type` 保持边界：`EVENT`、`COMMAND`、`SEND_EVIDENCE`、`RESULT_EVIDENCE` 和 `HTTP_EXCHANGE`。这些事实可以通过显式 receipt、command code、result digest、exchange ID、message/lease 引用关联；不能通过 `device_code`、时间邻近、task_type、endpoint 文本或 HTTP 状态码猜测关联。

接口如下。

```text
GET /api/v1/device-interactions
GET /api/v1/device-interactions/{interaction_id}
GET /api/v1/devices/{device_code}/interactions
```

`/device-interactions` 返回五类事实的统一摘要列表；`/{interaction_id}` 读取列表项携带的带类型不透明身份，不能把不同事实表中的同名字符串视为同一身份；`/devices/{device_code}/interactions` 只按设备代码过滤显式保存的设备字段，不把设备代码作为跨表关联键。所有接口使用统一响应外壳、UTC 时间、默认 `limit=50`、最大 `limit=200` 和不透明 cursor。

支持以下过滤器：

- `device_code`、`owner_domain`：只匹配对应事实中保存的字段；EVENT 的 `owner_domain` 可能为空，空值必须保留为 `UNKNOWN` 或 `NOT_RECORDED`。
- `interaction_kind`：仅适用于 `ECS_HTTP_EXCHANGE`，取 `COMMAND`、`RESULT`、`EVENT`、`STATUS` 或 `REQUEST`。
- `event_type`：仅适用于 EVENT receipt 或 ECS HTTP EVENT 记录，必须来自保存的 event envelope/HTTP projection 字段。
- `result_state`：只匹配保存的 ECS Result 的 `SUCCESS`/`FAILED`，或 Command 当前保存的 `SUCCEEDED`/`FAILED`/`RECONCILING` 等状态；不能把这些值统一解释成设备物理状态。
- `command_code`、`receipt_id`、`exchange_id`、`source_event_receipt_id`、`trigger_command_code`、`from_at`、`until_at`、`limit` 和 `cursor`：只匹配对应的显式身份或保存时间，不能用一个类型的 ID 去匹配另一个类型。
- `from_at`、`until_at` 必须同时提供，最长 90 天。时间过滤必须说明采用的事实时间字段，缺少可靠时间的记录不得伪装成命中时间窗。

#### 统一设备事实字段语义

每个结果至少包含 `fact_type`、`fact_id`、`owner_domain`、`device_code`（如果源事实保存）、`created_at` 或等价源时间、`observed_at`、`source`、`evidence_refs` 和完整性说明。`fact_id` 是带类型的公共查询身份，不能直接暴露数据库内部复合主键作为跨类型统一 ID。原始请求体、Result body、EVENT data、HTTP request/response body 和二进制 wire 不通过新接口返回，只返回允许的摘要、哈希、字节数、协议字段和显式引用；原始正文权限和审计边界保持不变。

#### EVENT 字段语义

`fact_type=EVENT` 的来源是 `callback_receipt` 中所有保留的 `operation=ecs.event` 记录。`active` 作为当前幂等状态字段单独返回，不能作为设备历史查询的排除条件：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `receipt_id`、`receipt_uuid` | callback receipt 的数值身份和 UUID 身份 | 不为空 | 不能把 receipt_id 当作 ECS event envelope 的业务事件 ID |
| `operation`、`operation_id` | 保存的 `ecs.event` 操作和事件身份摘要 | 不为空 | operation_id 是身份摘要，不是设备侧业务序号 |
| `protocol`、`status_code` | receipt 协议和向设备返回的 HTTP 结论 | 不为空 | HTTP 200/ACK 只表示接收处理结论，不表示设备动作完成 |
| `device_code` | envelope 中保存的设备代码 | 不为空 | 不能据此推导当前设备绑定、工作线或设备位置 |
| `event_type`、`event_timestamp` | 保存的 event envelope 类型和设备声明时间戳 | event envelope 缺失或不可解析时为 `UNKNOWN` | 不能用 receipt 创建时间替代设备事件发生时间而不标注时间基准 |
| `owner_domain`、`event_context` | receipt 接收时保存的归属和上下文摘要，包括 work line、device role/version、component key | 未绑定或旧记录可能为空/不完整 | 不能从 device_code、event_type 或业务文本补全归属 |
| `raw_digest`、`effective_digest`、`compare_mode` | 原始事件摘要、有效摘要和去重比较方式 | effective digest 可为空 | 摘要只能证明内容身份，不能恢复正文 |
| `created_at`、`resp_timestamp` | receipt 落库时间和响应时间戳 | 不为空 | 不能把响应时间解释成设备事件时间 |
| `active`、`diagnostic` | 当前 active receipt 标记和已保存诊断摘要 | diagnostic 可为空，原始诊断数据受限 | active 不表示事件仍在设备侧执行 |
| `reply_sha256`、`reply_attempt_id`、`application_ref` | 当前回复引用与事件业务应用引用 | 回复引用和应用引用可为空 | 回复存在不证明处理器完成业务动作；application_ref 只证明保存了明确应用关系 |

当 event envelope 或 context 不可读时，保留 receipt 身份、协议、状态码和摘要，并返回 `completeness=PARTIAL` 或 `UNKNOWN`，不能重新解析 raw body 作为查询副作用。

#### ECS Command 字段语义

`fact_type=COMMAND` 的来源是 `ecs_command`，可通过 `command_code` 关联可靠消息、发送证据、结果证据和 ECS HTTP exchange：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `command_code`、`command_uuid` | 命令公共身份和内部 UUID | 不为空 | 不能用 call_key、device_code 或时间生成替代身份 |
| `owner_domain`、`device_code`、`task_type`、`target` | 命令归属、目标设备、声明的动作类型和可靠投递目标 | 不为空 | task_type 是协议动作类型，不是业务阶段或物理结果 |
| `call_key_digest`、`request_sha256` | 幂等调用身份摘要和冻结命令 wire 摘要 | call key 原文和 request body 不返回 | 摘要不能恢复参数或证明命令已发送 |
| `route`、`delivery_snapshot` | 创建命令时冻结的路由和投递策略摘要 | 不为空 | 不能用当前设备路由覆盖历史冻结值 |
| `created_at`、`expires_at`、`dispatch_started_at` | 登记、过期边界和已保存的投递启动时间 | dispatch_started_at 可为空 | 登记或 dispatch start 不代表设备收到或执行命令 |
| `status`、`delivery_status` | Command 当前应用状态和 ReliableMessage 当前投递状态 | 可为 `QUEUED`、`DISPATCHING`、`WAITING_RESULT`、`SUCCEEDED`、`FAILED`、`RECONCILING`、`REJECTED`、`EXPIRED` 及现有投递状态 | 任何状态都不能单独解释成设备物理完成 |
| `hold_reason`、`blocked`、`needs_reconciliation` | 当前保存的暂停、阻断和需人工/系统校准标记 | 可为空或 false | null/false 不证明不存在未记录异常 |
| `source_event_receipt_id` | 触发该命令的 EVENT receipt 显式引用 | 可为空 | 不能从 event_type、device_code 或时间邻近补出触发事件 |
| `trigger_command_code`、`trigger_result_id` | 由前一条命令结果显式触发的命令和结果身份 | 必须成对为空或存在 | 不能从 command 创建顺序推导前置命令 |
| `ack_record_id`、`applied_result_id` | 已保存的 ACK 记录和已采用 Result 的语义摘要 | 可为空 | ACK 或 applied result 不证明物理动作完成 |

`EcsCommand` 没有行版本历史。查询可以返回当前 `status`、`delivery_status`、`needs_reconciliation` 和这些显式引用，但不得声称恢复每次命令状态变化。

#### ECS Send Evidence 字段语义

`fact_type=SEND_EVIDENCE` 的来源是 `ecs_send_evidence`，公共身份由 `command_code + lease_id + attempt_revision` 组成：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `command_code`、`lease_id`、`attempt_revision` | 命令、投递租约和同租约下的发送观察版本 | 不为空 | 不能把 attempt_revision 当作全局发送顺序 |
| `outcome` | 发送观察结论：`ACK`、`REJECTED`、`NOT_RECEIVED` 或 `UNKNOWN` | 不为空 | `ACK` 只表示协议投递观察，不表示业务执行完成 |
| `occurred_at` | 发送观察记录时间 | 可为空，缺失时历史项为 `UNKNOWN` 时间 | 不能使用 command.created_at 冒充发送时间 |
| `observation_id`、`http_status` | 发送观察或 HTTP exchange 引用及 HTTP 状态摘要 | 均可为空 | HTTP 状态码不能单独推出投递或执行结论 |
| `late` | 是否为迟到观察 | 可为空/false | 迟到标记不证明之前的结果状态 |
| `response_wire` 的存在性 | 发送观察中是否保存了响应 wire；查询只返回 `response_present` 等元数据，不返回正文 | 可为空 | 响应存在不等于协议 ACK、设备执行或业务成功 |

每个 SEND_EVIDENCE 必须保留其独立来源，不得把同一 command 的多个租约或 attempt 合并成一个“最终发送状态”。

#### ECS Result Evidence 字段语义

`fact_type=RESULT_EVIDENCE` 的来源是 `ecs_result_evidence`，公共身份由 `command_code + semantic_digest` 组成：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `command_code`、`semantic_digest` | Result 所属命令和规范化结果身份 | 不为空 | 不能把同一 command 的不同 digest 合并为一个 Result |
| `result_state`、`result_summary` | 从保存的 `effective_payload.result` 投影 `SUCCESS`/`FAILED` 和受控摘要 | payload 可能不完整或不可公开 | Result SUCCESS 只表示协议/应用接受了该 Result，不表示设备物理动作完成 |
| `applied` | 该 evidence 是否被 Command 采用为当前 applied result | 不为空 | applied=false 不是“Result 未到达”，可能是冲突、重复或未采用 |
| `http_status`、`response_sha256`、`attempt_id`、`receipt_id` | Result 回复的 HTTP、摘要、尝试和 callback receipt 引用 | attempt/receipt 可为空 | 这些引用不能替代 Result 的业务内容 |
| `occurred_at` | Result 被接收并保存的时间 | 可为空 | 不能用 command 状态时间补写 Result 发生时间 |

Result 的 `effective_payload` 只允许转换为协议定义的安全摘要。不得返回任意 `data`、error detail 或原始回复，除非已有权限模型明确允许该字段；本查询能力不扩大正文读取权限。

#### ECS HTTP Exchange 字段语义

`fact_type=HTTP_EXCHANGE` 的来源是 `ecs_http_exchange`，通过 `id` 识别，并且只能使用它保存的显式 `command_code`、`device_code`、`receipt_id`、`message_id` 和 `lease_id` 建立关系：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `exchange_id`、`initiator`、`traffic_source` | HTTP 交换身份、发起方和来源环境 | initiator/source 按模型取值 | 不能把 MOCK 交换当作生产设备事实 |
| `interaction_kind` | `COMMAND`、`RESULT`、`EVENT`、`STATUS` 或 `REQUEST` | 不为空 | 不能把 HTTP interaction kind 当作 Command task_type 或 EVENT event_type |
| `started_at`、`response_observed_at`、`finished_at` | 请求开始、响应观察和交换完成时间 | 后两者可为空 | 缺少 response/finish 不得补成成功或失败 |
| `http_method`、`endpoint_path`、`peer_endpoint`、`trace_id` | 网络交互摘要和追踪身份 | peer/trace 可为空 | endpoint 文本不能证明业务关联或设备完成 |
| `request_wire_state`、`response_wire_state`、hash/bytes | wire 留存状态、摘要和字节数 | wire 可为 `FULL`、`PREVIEW`、`UNAVAILABLE` 或 `PURGED` | wire 状态不等于 HTTP 或协议成功 |
| `attempt_state`、`failure_kind`、`close_reason`、`late_response_at` | 交换尝试、失败、关闭和迟到响应事实 | 可为空 | close reason 不是设备动作结果 |
| `http_status`、`protocol_code`、`protocol_verdict` | HTTP 和协议层结论 | 响应缺失时可为空 | 不能把 HTTP 200、ACK 或 protocol verdict 解释成物理完成 |
| `handling_outcome`、`reason_code`、`reported_result` | 已保存的应用处理摘要 | 可为空 | 应用处理结论不等于设备现场事实 |
| `command_code`、`device_code`、`task_type`、`event_type` | HTTP projection 保存的设备关联字段 | 按 interaction kind 可为空 | 不能以相同 device_code 或时间邻近补关联 |
| `message_id`、`lease_id`、`receipt_id`、`replayed_from_id`、`source_revision` | Reliable、receipt、重放和投影版本引用 | 按交互类型可为空 | source_revision 不是完整 HTTP 历史版本 |

#### DeviceInteraction 历史条目

历史接口返回保存的证据观察，而不是从 Command 当前状态重建状态机。每项至少包含 `evidence_id`、`event_type`、`occurred_at`、`recorded_at`、`time_basis`、`fact_type`、`source.kind`、`source.id` 和 `evidence_refs`。允许的事件类型如下：

| `event_type` | 事实来源 | 生成条件 | `occurred_at` 与 `time_basis` |
|---|---|---|---|
| `EVENT_RECEIVED` | `callback_receipt` | 保留的 `ecs.event` receipt 存在，不限 `active` | `created_at` / `RECEIPT_CREATED_AT` |
| `EVENT_DECLARED` | EVENT receipt envelope | event envelope 可解析且含 event timestamp | envelope timestamp / `EVENT_TIMESTAMP` |
| `EVENT_REPLY_RECORDED` | EVENT receipt | reply attempt 和 reply digest/wire 元数据已保存 | `created_at` / `RECEIPT_CREATED_AT`；不是设备事件时间 |
| `EVENT_APPLICATION_RECORDED` | EVENT receipt | `application_ref` 非空且身份校验通过 | `created_at` / `RECEIPT_CREATED_AT`；仅表示 receipt 中保存了应用引用，不能声称这是处理器实际完成时间 |
| `COMMAND_REGISTERED` | `ecs_command` | command 行存在 | `created_at` / `COMMAND_CREATED_AT` |
| `COMMAND_TRIGGER_LINKED` | `ecs_command` | `source_event_receipt_id` 或完整 trigger command/result 对存在 | `created_at` / `COMMAND_CREATED_AT`；仅表示关联已保存 |
| `COMMAND_DISPATCH_STARTED` | `ecs_command` | `dispatch_started_at` 非空 | `dispatch_started_at` / `DISPATCH_STARTED_AT` |
| `COMMAND_SEND_EVIDENCE_RECORDED` | `ecs_send_evidence` | send evidence 行存在 | `occurred_at` / `SEND_EVIDENCE_OCCURRED_AT`；缺失时 `UNKNOWN` |
| `COMMAND_RESULT_EVIDENCE_RECORDED` | `ecs_result_evidence` | result evidence 行存在 | `occurred_at` / `RESULT_EVIDENCE_OCCURRED_AT`；缺失时 `UNKNOWN` |
| `COMMAND_RESULT_APPLIED` | `ecs_result_evidence` + `ecs_command` | evidence.applied=true 且 command.applied_result_id 等于 semantic_digest | evidence `occurred_at` / `RESULT_EVIDENCE_OCCURRED_AT` |
| `HTTP_EXCHANGE_STARTED` | `ecs_http_exchange` | exchange 行存在 | `started_at` / `HTTP_STARTED_AT` |
| `HTTP_RESPONSE_OBSERVED` | `ecs_http_exchange` | response observed time 或 response metadata/wire 被保存 | `response_observed_at` / `HTTP_RESPONSE_OBSERVED_AT`；缺失时不得伪造时间 |
| `HTTP_EXCHANGE_FINISHED` | `ecs_http_exchange` | `finished_at` 非空 | `finished_at` / `HTTP_FINISHED_AT` |

同一来源 ID、来源 revision 和 event type 不得重复返回；不同 send attempt、Result digest、receipt 和 HTTP exchange 必须分别保留。没有独立保存时间的记录可以作为当前详情返回，但不得进入按时间排序的历史页，除非以 `UNKNOWN` 时间明确标注并遵守固定排序规则。

查询不得生成 `DEVICE_ACTION_COMPLETED`、`COMMAND_STATE_CHANGED`、`RESULT_SUCCEEDED`、`EVENT_PROCESSED` 或字段级 diff。Command 的当前 `status`、Result 的 `applied`、HTTP 的协议结论、EVENT 的 ACK、发送 evidence 的 `ACK` 都只是各自层级的事实。它们不能单独证明设备完成物理动作、命令已被设备执行或业务流程已完成。没有显式 source receipt、command、result digest、exchange 或 attempt 关系时，响应保留 `UNKNOWN`/`NOT_RECORDED` 限制；数据库异常仍返回 5xx，不能伪装成 `PARTIAL`。

### WmsInteractionQuery

WmsInteractionQuery 覆盖所有已保存的 WES 交互，并保留五类逻辑事实边界：`REQUEST`、`DELIVERY_ATTEMPT`、`HTTP_EXCHANGE`、`CALLBACK_RECEIPT` 和 `APPLICATION`。前三类来自出站消息、投递尝试和 HTTP 投影，`CALLBACK_RECEIPT` 来自入站 WMS callback receipt，`APPLICATION` 是对 receipt 的 `application_ref`、diagnostic 和 HTTP 投影处理字段的只读投影，不是新增物理表。

WMS 的 `wms-decisions`、`wms-facts` 和 `wms-transport` 是不同协议事实。`WmsHttpExchange` 保存 decisions、facts 和普通 callback，`TransportHttpExchange` 保存 transport submit 及 transport callback。查询可以把它们放在同一 WMS 交互结果中，但必须保留 `source.kind` 和协议/interaction kind，不能把 WMS transport 交换改写成普通 WMS decision/fact。

接口如下。

```text
GET /api/v1/wms-interactions
GET /api/v1/wms-interactions/{interaction_id}
GET /api/v1/wms/operations/{operation_id}/history
```

`/wms-interactions` 返回五类事实的统一摘要列表；`/{interaction_id}` 使用带类型的不透明身份读取单项；`/operations/{operation_id}/history` 只返回具有该显式 operation identity 的事实及其明确关联，不通过 operation 文本、时间邻近或业务 payload 猜测其他关系。所有接口使用统一响应外壳、UTC 时间、默认 `limit=50`、最大 `limit=200` 和不透明 cursor。

支持以下过滤器：

- `operation_id`：只匹配保存的 ReliableMessage operation_id、WMS HTTP exchange operation_id、callback receipt operation_id 或显式 callback/transport identity；不同来源的 operation_id 必须按 `source.kind` 区分。
- `message_id`、`transport_task_id`、`receipt_id`、`exchange_id`：只匹配对应来源的显式身份；不能把 message ID、receipt ID 和 exchange UUID 当成同一命名空间。
- `owner_domain`：只使用保存的 `scope_owner`、callback receipt owner 或已验证的业务归属字段；不从 operation_id、business_key 文本、endpoint 或 payload 猜测 owner。
- `interaction_kind`：按来源过滤。WMS HTTP 取 `DECISION`、`FACT`、`CALLBACK`；Transport HTTP 取 `SUBMIT`、`POSITION_CALLBACK`、`RESULT_CALLBACK`。
- `protocol`、`target`、`operation`、`scope_kind`、`scope_id`、`delivery_state`、`response_state`、`application_state`：只过滤对应记录中实际保存的字段。
- `from_at`、`until_at` 必须同时提供，最长 90 天。每个结果必须说明时间基准；没有可靠时间的事实不能伪装成命中时间窗。

#### 统一 WMS 事实字段语义

每项至少包含 `fact_type`、带类型的 `fact_id`、`source.kind`、`source.id`、`protocol`（若有）、`operation`/`operation_id`（若有）、`occurred_at`、`recorded_at`、`time_basis`、`evidence_refs` 和完整性说明。`fact_id` 只用于当前查询结果，不把不同表的数据库主键拼成一个全局身份。原始 request body、response body、callback payload 和 HTTP wire 不通过新接口返回，只返回受控摘要、哈希、字节数、状态、时间和显式引用。

#### REQUEST 字段语义

`fact_type=REQUEST` 的来源是 `reliable_message`，表示一条已经登记并冻结的 WES 出站消息：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `message_id` | ReliableMessage 的稳定消息身份 | 不为空 | 不能当作 operation_id、exchange_id 或业务任务 ID |
| `target`、`protocol` | 选定的可靠目标和协议，如 `wms-decisions`、`wms-facts` 或 `wms-transport` | 不为空 | 不能从 target 名称推导 WMS 是否已接受请求 |
| `operation`、`operation_id` | 请求合同名称和调用方保存的操作身份 | 不为空 | operation_id 只证明请求身份，不证明对应业务已完成 |
| `business_key` | 出站消息登记时保存的业务归属键 | 可为空 | 不能未经验证地从文本截取 owner_domain、task_id 或排序任务 ID |
| `scope_owner`、`scope_kind`、`scope_id` | 显式业务 scope 关系；scope_kind 取 `TASK` 或 `LINE` | 可整体为空，存在时三者必须成套 | 不能通过 operation、payload、时间或相似业务字段补 scope |
| `exchange_id`、`request_record_id` | 原始 HTTP 交换和请求记录引用 | 不为空 | 引用存在不表示网络发送已开始 |
| `delivery_snapshot` | 入队时冻结的目标、协议和投递策略摘要 | 可为空 | 不能用当前配置替换历史冻结值 |
| `frozen_request_sha256`、`request_body_state`、`request_bytes` | 冻结请求摘要和正文留存元数据 | 正文可被清理 | 摘要不能恢复请求参数，正文状态不表示 WMS 已处理请求 |
| `status` | ReliableMessage 当前投递状态：`PENDING`、`SENDING`、`STALLED`、`HELD`、`DONE`、`FAILED`、`EXPIRED` 或 `ABANDONED` | 不为空 | 当前状态不是完整状态历史，也不能单独表示业务结果 |
| `delivery_uncertain`、`pause_reason`、`fail_reason`、`replacement_blocked` | 当前不确定、暂停、失败和替代阻断事实 | 按流程可为空 | false/null 不能证明不存在未记录的网络或业务异常 |
| `attempts`、`not_received_count`、`dispatch_attempt_count`、`last_attempt_at` | 已保存的投递计数和最后尝试时间 | 部分计数可为空 | 计数不是独立 attempt 历史，不能恢复缺失的尝试记录 |
| `dispatch_started_at`、`terminal_response_at`、`last_response_record_id`、`terminal_response_record_id` | 已保存的投递启动和响应投影引用 | 可为空 | 启动或终止响应不证明 WMS 业务已应用 |
| `superseded_by_message_id` | 显式替代消息关系 | 可为空 | 不能由两个 operation_id 相似或时间相近推导替代关系 |
| `created_at`、`updated_at`、`expires_at` | 消息登记、当前行更新和过期边界时间 | `expires_at` 可为空 | `updated_at` 不是每次状态变化的历史时间，expires_at 不是 WMS 拒绝时间 |

#### DELIVERY_ATTEMPT 字段语义

`fact_type=DELIVERY_ATTEMPT` 的来源是 `reliable_delivery_attempt`。每个 `message_id + lease_id` 是独立投递尝试，必须保留不同租约和不同 attempt 的证据，不合并成一个最终状态：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `attempt_id` | 该 HTTP 投递尝试的 UUID | 不为空 | 不能把 lease_id 或 attempt 的顺序当作全局发送顺序 |
| `message_id`、`lease_id`、`exchange_id`、`request_record_id` | 尝试所属消息、租约、交换和请求记录的显式引用 | 不为空 | 不能从 endpoint 或 operation 文本关联另一条消息 |
| `protocol`、`operation`、`operation_id`、`business_key` | 尝试时保存的协议和消息身份快照 | business_key 可为空 | 不能用当前 ReliableMessage 覆盖尝试时保存的身份 |
| `started_at`、`response_observed_at`、`response_completed_at`、`finished_at` | 尝试开始、响应观察、响应完成和尝试结束时间 | 后三者可为空 | 缺少 response/finish 不能补成成功、失败或未发送 |
| `attempt_state`、`response_state`、`response_verdict`、`failure_kind`、`close_reason` | 网络尝试和投递观察结论 | 部分字段可为空 | `RESPONSE_OBSERVED`、协议成功或 HTTP 200 不能证明 WMS 应用了业务请求 |
| `response_http_status`、`response_record_id`、`response_wire_present` | 已观察响应的状态和记录引用，正文只返回存在性 | 可为空 | response 记录存在不等于 WMS 接纳或业务成功 |
| `late`、`revision` | 迟到观察标记和当前尝试记录修订 | 可为空/默认 false，revision 不为空 | revision 不能展开为 attempt 版本历史，late 不能证明之前的状态 |

#### HTTP_EXCHANGE 字段语义

`fact_type=HTTP_EXCHANGE` 的来源是 `wms_http_exchange` 或 `transport_http_exchange`。`source.kind` 必须分别为 `WMS_HTTP_EXCHANGE` 或 `TRANSPORT_HTTP_EXCHANGE`：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `exchange_id`、`initiator`、`traffic_source` | HTTP 交换身份、发起方和来源环境 | 按模型约束取值 | `MOCK` 只能标记来源环境，不能当作生产 WES 事实 |
| `interaction_kind` | WMS 的 `DECISION`/`FACT`/`CALLBACK`，或 Transport 的 `SUBMIT`/`POSITION_CALLBACK`/`RESULT_CALLBACK` | 不为空 | 不能把 interaction kind 当作 operation 类型或业务阶段 |
| `protocol`、`operation`、`operation_id` | 投影来源协议和请求/回调身份 | 按交换类型可为空 | 不完整 operation identity 不能用 endpoint 或 body 补全 |
| `started_at`、`response_observed_at`、`finished_at`、`late_response_at` | 请求开始、响应观察、完成和迟到响应时间 | 后三者可为空 | 缺少响应时间不能伪造响应事件 |
| `http_method`、`endpoint_path`、`peer_endpoint`、`trace_id` | 网络交互摘要和追踪身份 | peer/trace 可为空 | endpoint、trace 或时间邻近不能建立业务关系 |
| `request_wire_state`、`response_wire_state`、hash/bytes | wire 留存状态、摘要和字节数 | wire 可为 `FULL`、`PREVIEW`、`UNAVAILABLE` 或 `PURGED` | wire 状态不表示 WMS 已读取或应用正文 |
| `attempt_state`、`failure_kind`、`close_reason` | HTTP 尝试和关闭事实 | 可为空 | close reason 不能直接解释成 WMS 业务拒绝 |
| `http_status`、`protocol_code`、`protocol_verdict` | HTTP 和协议层结论 | 可为空 | `200 RECORDED`、`200 DECIDED`、`202 PREPARE_ACCEPTED` 或 ACK 不能单独证明业务完成 |
| `handling_outcome`、`reason_code`、`reported_result` | 已保存的应用处理、诊断原因和受控结果摘要 | 可为空 | handling outcome 只描述本系统处理，不替代业务记录的最终状态 |
| `message_id`、`lease_id`、`receipt_id`、`replayed_from_id`、`source_revision` | Reliable、callback receipt、重放和投影版本引用 | 按交互类型可为空 | source_revision 不是完整 HTTP 历史版本 |
| `transport_task_id`、`task_match_state`、`outcome_revision` | Transport HTTP 交换中保存的显式 Transport 任务关系和结果 revision | 仅 Transport HTTP 适用 | 不能由 operation、business_key 或 callback 时间补 Transport task 关系 |

#### CALLBACK_RECEIPT 字段语义

`fact_type=CALLBACK_RECEIPT` 的来源是 `callback_receipt` 中所有保留的 `protocol=wms-callback` receipt。`active` 作为当前幂等状态字段单独返回，不能作为历史查询的排除条件：

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `receipt_id`、`receipt_uuid` | 入站 callback 的数值和 UUID 身份 | 不为空 | 不能把 receipt_id 当作 WMS 业务事件序号 |
| `operation`、`operation_id`、`protocol` | 回调合同、业务 operation identity 和协议 | 不为空 | operation 名称不能证明 callback 已被业务应用 |
| `owner_domain`、`event_context` | 回调接收时保存的归属和上下文 | 可为空/不完整 | 不能从 operation_id、payload 或时间猜 owner、workline 或 task |
| `raw_digest`、`effective_digest`、`compare_mode` | 原始和规范化回调摘要及去重模式 | effective digest 可为空 | 摘要不能恢复 callback body |
| `status_code`、`resp_timestamp`、`created_at` | 本系统对 callback 的响应结论、响应时间戳和 receipt 登记时间 | 不为空 | 202/200/RECEIVED/DUPLICATE 不能单独证明业务应用完成 |
| `active`、`reply_sha256`、`reply_attempt_id` | receipt 当前有效性和回复引用 | reply 字段可为空 | active 不表示 WMS 仍在执行，reply 不表示业务成功 |
| `application_ref`、`diagnostic` | 显式业务应用关系和保存的诊断摘要 | 可为空 | 缺少 application_ref 不能通过 operation 或结果响应补出应用关系 |

#### APPLICATION 投影字段语义

`fact_type=APPLICATION` 不是物理表。它只在存在明确来源时生成：`callback_receipt.application_ref`、`callback_receipt.diagnostic`、`wms_http_exchange.handling_outcome`、`reason_code` 或 `reported_result`。它必须携带 `application_basis`，标明来源是 `CALLBACK_APPLICATION_REF`、`CALLBACK_DIAGNOSTIC` 或 `HTTP_HANDLING_OUTCOME`。

| 字段 | 来源与语义 | 可为空/特殊值 | 禁止推导 |
|---|---|---|---|
| `application_state` | 已保存的处理结论，如 `ACCEPTED`、`DEFERRED`、`DUPLICATE`、`REPLAYED`、`CONFLICT` 或 `REJECTED` | 无明确来源时为 `UNKNOWN`/`NOT_RECORDED` | 不能从 HTTP 200、WMS 成功 code 或 receipt 存在推导业务完成 |
| `application_ref` | callback 处理器保存的 subject kind、subject id、canonical identity 等显式关系 | 可为空 | 不能用 operation_id、task_id 文本或时间邻近补关系 |
| `reason_code`、`reported_result` | 保存的诊断原因和受控业务结果摘要 | 可为空 | reason/result 摘要不等于领域实体当前状态 |
| `source_receipt_id`、`source_exchange_id`、`source_revision` | 应用投影的来源引用 | 按来源可为空 | 不能把 application projection 当成独立原始事实 |
| `recorded_at` | 来源 receipt/exchange 的保存时间 | 不代表业务处理完成时间 | 不能伪造 handler 完成时间或 WMS 端完成时间 |

#### WMS 历史条目

历史接口返回已保存证据的时间线，不从 ReliableMessage 当前 status 或 HTTP 最终投影反推完整状态机。每项至少包含 `evidence_id`、`event_type`、`occurred_at`、`recorded_at`、`time_basis`、`fact_type`、`source.kind`、`source.id` 和 `evidence_refs`。

允许的历史事件类型如下：

| `event_type` | 事实来源 | 生成条件 | `occurred_at` 与 `time_basis` |
|---|---|---|---|
| `REQUEST_REGISTERED` | `reliable_message` | message 行存在 | `created_at` / `MESSAGE_CREATED_AT` |
| `REQUEST_SCOPE_RECORDED` | `reliable_message` | scope_owner、scope_kind、scope_id 成套存在 | `created_at` / `MESSAGE_CREATED_AT`；只表示 scope 随请求登记保存 |
| `DELIVERY_ATTEMPT_STARTED` | `reliable_delivery_attempt` | attempt 行存在 | `started_at` / `ATTEMPT_STARTED_AT` |
| `DELIVERY_RESPONSE_OBSERVED` | `reliable_delivery_attempt` | response_record_id 和 response_state 存在，或 response_observed_at 存在 | `response_observed_at` / `RESPONSE_OBSERVED_AT`；缺失时不伪造时间 |
| `DELIVERY_ATTEMPT_FINISHED` | `reliable_delivery_attempt` | finished_at 非空 | `finished_at` / `ATTEMPT_FINISHED_AT` |
| `WMS_HTTP_EXCHANGE_STARTED` | `wms_http_exchange` 或 `transport_http_exchange` | exchange 行存在 | `started_at` / `HTTP_STARTED_AT` |
| `WMS_HTTP_RESPONSE_OBSERVED` | WMS HTTP exchange | response_observed_at 或响应元数据被保存 | `response_observed_at` / `HTTP_RESPONSE_OBSERVED_AT`；没有可靠时间时标为 `UNKNOWN`，不得使用 created_at 冒充响应时间 |
| `WMS_HTTP_EXCHANGE_FINISHED` | WMS HTTP exchange | finished_at 非空 | `finished_at` / `HTTP_FINISHED_AT` |
| `WMS_CALLBACK_RECEIVED` | `callback_receipt` | 保留的 WMS callback receipt 存在，不限 `active` | `created_at` / `RECEIPT_CREATED_AT` |
| `WMS_CALLBACK_REPLY_RECORDED` | `callback_receipt` | reply_sha256 和 reply_attempt_id 成对存在，或保存了响应状态 | `created_at` / `RECEIPT_CREATED_AT`；不是 WMS callback 发送时间 |
| `WMS_APPLICATION_RECORDED` | callback receipt 或 HTTP exchange | application_ref、diagnostic、handling_outcome 或 reason_code 中至少一个有明确保存值 | 来源保存时间 / `RECEIPT_CREATED_AT` 或 `HTTP_FINISHED_AT`；只能表示应用投影被记录 |
| `WMS_REQUEST_SUPERSEDED` | `reliable_message` | superseded_by_message_id 非空 | `updated_at` / `MESSAGE_UPDATED_AT`；不能声称替代发生的精确时间 |

同一 source ID、source revision 和 event type 不得重复返回。不同 message、lease、attempt、exchange、receipt 和 application basis 必须分别保留。没有行版本的 ReliableMessage、CallbackReceipt 和 HTTP projection 不得生成 `REQUEST_STATUS_CHANGED`、`DELIVERY_RETRIED`、`WMS_REQUEST_ACCEPTED`、`WMS_BUSINESS_COMPLETED`、`CALLBACK_APPLIED` 或字段级 diff。`WMS_APPLICATION_RECORDED` 只表示本系统保存了应用引用/处理摘要，不表示 WMS 或本地业务实体已完成。

WMS 响应成功不能单独映射为 SortingTask 完成。没有显式 `operation_id`、message ID、receipt ID、exchange ID、scope、Transport task 或 application reference 时，保留领域结果并附带 `RELATION_NOT_RECORDED`、`BODY_NOT_RETAINED`、`RESPONSE_TIME_NOT_RECORDED` 或 `APPLICATION_NOT_RECORDED` 等限制。数据库异常返回 5xx，不能伪装成 `PARTIAL`。

## SORTING-TASK business query

SORTING-TASK 业务查询在四类通用查询完成并验证后实现。

`SortingTaskQuery` 不直接调用旧 `app/businesses/smt_manual/snapshot.py` 或 `app/businesses/smt_auto/snapshot.py` 的整页快照函数。它通过 `app/services/queries/sorting_task.py` 内定义的两个只读业务 adapter 接口消费业务事实：`SmtManualMonitoringReader.read(session, task)` 和 `SmtAutoMonitoringReader.read(session, task)`。两个 adapter 的输入、返回 DTO 和异常边界必须相同，分别只拥有各自业务表的读取与解释规则。adapter 只返回业务阶段所需的显式事实、统计值和稳定关联身份，不生成 Transport、BIN_Roller、设备或 WMS 详细事实。`SortingTaskQuery` 的 monitoring 接口只返回业务统计和异常摘要；详细事实通过用户后续并行调用四类通用查询接口或分页 history 接口获取，不能嵌入四个领域的明细数组。所有 adapter 和统计查询都接收编排器传入的同一个 `AsyncSession`，不得各自创建 session、提交事务或重新读取同一任务；controller 只建立一次 `REPEATABLE READ, READ ONLY` 事务并在事务内完成统计聚合。数据库异常必须向上抛出为 5xx，adapter 不得捕获后返回空 DTO。

接口如下。

```text
GET /api/v1/sorting-tasks/{task_id}/monitoring
GET /api/v1/sorting-tasks/{task_id}/history
GET /api/v1/work-lines/{workline_id}/sorting-task/monitoring
```

当前 `GET /work-lines/{workline_id}/sorting-task` 旧快照接口在清理阶段删除。新接口不复用旧 `SortingTaskSnapshotResponse`。

监控接口至少返回以下结构。

```json
{
  "task": {
    "task_id": "task-001",
    "task_type": "SORTING",
    "business_code": "smt_auto",
    "status": "RUNNING",
    "workline_id": 12,
    "queue_revision": 13,
    "plan_revision": 4,
    "revision": {
      "queue": 13,
      "plan": 4
    }
  },
  "business": {
    "stage": "WAIT_TRANSPORT_RESULT",
    "stage_basis": [
      "sorting_task.status",
      "bin_roller_face_work.phase",
      "transport_task.pending_outcome"
    ],
    "anomalies": []
  },
  "domain_stats": {
    "transport": {"related_count": 3, "open_count": 1, "anomaly_count": 0, "detail_available": true},
    "bin_roller": {"related_count": 4, "open_count": 1, "anomaly_count": 1, "detail_available": true},
    "device": {"related_count": 8, "open_count": 0, "anomaly_count": 0, "detail_available": true},
    "wms": {"related_count": 2, "open_count": 0, "anomaly_count": 0, "detail_available": true}
  },
  "detail": {
    "history_endpoint": "/api/v1/sorting-tasks/task-001/history",
    "domains": ["transport", "bin_roller", "device", "wms"]
  },
  "observed_at": "2026-12-22T10:00:00.000000Z",
  "completeness": {
    "state": "PARTIAL",
    "limitations": []
  }
}
```

编排规则如下。

1. 先读取 `sorting_task`，确认任务身份、工作线和当前 revision。`sorting_task` 没有独立的 `business_code` 列，业务归属必须从计算列 `owner_domain`（由 `task_type` 映射为 `smt_manual`/`smt_auto`）得到，并与 `WorkLine.business_code` 和任务 `work_line_id` 一起校验；不接受请求参数覆盖该归属。
2. 根据已校验的 `owner_domain` 调用 `smt_manual` 或 `smt_auto` 的只读业务 adapter。
3. 只使用数据库中保存的显式 task ID、operation ID、transport task ID、scope ID、message ID、receipt ID、command code 和外键关联计算业务统计，并把这些身份作为分页 history 或领域明细查询的证据引用；不得用统计结果反向猜测关联。
4. 由 `SortingTaskQuery` 解释业务阶段、异常和四类领域统计。
5. 每个阶段携带 `stage_basis`，说明判断依据。
6. 无法建立显式关联时保留领域统计的限制状态，不能强行归属于 SORTING-TASK。
7. 业务阶段只表达当前记录能够证明的状态，不能补出没有保存的历史过程。
8. monitoring 响应不嵌入领域明细数组。每个 `domain_stats` 只返回显式关联的 `related_count`、领域定义的 `open_count`、由保存事实支持的 `anomaly_count` 和 `detail_available`；统计不完整时在该领域 summary 与任务级 `completeness` 中保留限制。详细事实由客户端随后并行调用四类通用查询或 SORTING-TASK 分页 history 接口获取，所有明细仍受各自 cursor、权限和正文隔离规则约束。
9. 任务级 `completeness` 合并领域统计限制，去重相同 limitation 并保留 `domain`。任一领域为 `PARTIAL` 时任务级最多为 `PARTIAL`，任一领域为 `UNKNOWN` 或 `NOT_RECORDED` 时任务级为 `PARTIAL` 并保留对应领域限制；只有任务本身、业务 adapter 和四类统计均 `COMPLETE` 时任务级才为 `COMPLETE`。数据库异常、权限错误和参数错误继续直接返回错误响应，不能被聚合器降级为完整性限制。

## Old snapshot cleanup

四类通用查询通过集成测试后，执行旧快照清理。

清理内容包括：

- 删除旧工作线快照路由和响应模型。
- 删除仅服务于旧快照的 `smt_manual.snapshot`、`smt_auto.snapshot` 聚合逻辑。
- 删除仅服务于旧接口的 DTO、适配器和测试。
- 删除由清理造成的未使用 import、变量和辅助函数。
- 保留仍被业务写入、任务推进或其他公共能力使用的底层查询函数。
- 保留 `sorting_task` 表和现有任务业务模型。

清理前必须用全仓库搜索确认路由、响应模型和快照函数的调用方。现有 `tests/controllers/test_sorting_task_snapshot.py`、`tests/businesses/smt_manual/test_snapshot_contract.py`、`tests/businesses/smt_manual/test_snapshot_performance.py` 和 `tests/businesses/smt_auto/test_auto_runtime_snapshot.py` 直接调用旧快照模块，删除前必须逐一判定它们是旧接口回归测试还是仍保护运行时公共行为；只有确认不再需要的测试和实现才能删除。清理完成后，代码库中不应存在旧接口的内部调用。因为本次不要求向上兼容，所以不设置旧接口的过渡期、别名或双写路径。

## Data model and migration boundary

本次不新增统一历史表、不删除事实表、不迁移事实、不改变 ORM 写入模型。

只有在性能测试和 `EXPLAIN ANALYZE` 证明必要时，才允许新增查询索引。候选方向如下：

- `transport_task` 按工作线、创建时间和稳定 ID 的历史扫描。
- `sorting_task` 按工作线、状态、创建时间或关闭时间的查询。
- HTTP 事实表按 peer、operation、operation ID 和记录时间过滤。
- BIN_Roller 只在现有工作线、闭合、scope、FIFO 和 step 索引无法覆盖目标查询时增加补充索引。

没有实测收益的索引不得保留。

## Permissions and data exposure

- SORTING-TASK 监控接口和工作线接口使用管理员路由边界和 `asset:workline:read`。
- 四类通用查询复用现有全局只读历史权限 `integration:history:read`，允许持有该权限的用户读取所有保留历史，包括跨工作线和跨 owner 记录，并接入现有审计机制；不在本次范围新增行级授权模型。
- 新接口只返回摘要、状态、时间、稳定 ID 和证据引用。
- 原始 HTTP body 继续使用 `integration:payload:read`，新查询不扩大正文访问权限。
- 必须覆盖无权限、跨工作线和跨 owner domain 的访问测试。

## Failure behavior

| 场景 | 响应行为 |
|---|---|
| 记录不存在 | 404 |
| 参数非法或时间窗超过 90 天 | 400 |
| 查询者无权限 | 403 |
| 已保存事实缺失 | 200，并在 `completeness` 中返回 `PARTIAL` 或 `UNKNOWN` |
| 没有显式跨领域关联 | 返回领域自身结果，并附 `RELATION_NOT_RECORDED` |
| 数据库或查询服务失败 | 5xx，并记录错误 |
| 结果正文已被留存策略清理 | 返回摘要和 `BODY_NOT_RETAINED` |
| 关联记录重复或冲突 | 返回冲突证据和 `CONFLICT`，不能静默选择一个结果 |

## Performance requirements

在每类至少 10,000 条历史记录的测试数据集上验证以下指标。

1. 单领域当前态查询 p95 小于 300 ms。
2. 单领域历史第一页查询 p95 小于 500 ms。
3. SORTING-TASK 业务统计监控接口 p95 小于 800 ms；该指标不包含客户端随后发起的四类领域明细请求。
4. 所有历史接口使用有界 `limit` 和 cursor，禁止无界返回。
5. 关键查询提交 `EXPLAIN ANALYZE` 结果，禁止因为缺少查询边界产生无界全表扫描。
6. 第一阶段记录基线耗时和数据规模。若实际基线显示目标不合理，必须在实现前记录测量结果并单独调整验收指标。

## Implementation files

| 文件 | 变更 |
|---|---|
| `app/services/queries/common.py` | 只读查询约束、观察时间、错误边界、cursor 编解码、稳定排序和完整性合并；不再拆分为单职责基础设施文件。模块内部按 `ReadOnlyQueryContext`、`CursorCodec`、`StableOrder`、`Completeness` 四个小边界组织，禁止导入领域 ORM 或包含领域 SQL |
| `app/services/queries/transport.py` | Transport 当前态、详情、历史和显式关联查询 |
| `app/services/queries/bin_roller.py` | 四张 BIN_Roller 运行表的当前态和历史查询 |
| `app/services/queries/device_interaction.py` | ECS EVENT、Command、Send Evidence、Result Evidence 和 HTTP 查询 |
| `app/services/queries/wms_interaction.py` | WMS request、delivery、response、callback 和应用状态查询 |
| `app/services/queries/sorting_task.py` | SORTING-TASK 阶段解释、异常归纳和领域编排 |
| `app/schemas/monitoring.py` | 统一响应外壳、分页、完整性和领域 DTO |
| `app/controllers/monitoring_queries.py` | Transport、BIN_Roller、设备交互、WMS 交互和 SORTING-TASK 的监控路由；每个路由只负责权限、参数校验、只读事务和调用对应查询服务 |
| `tests/services/queries/` | 查询服务单元和数据库集成测试 |
| `tests/controllers/test_monitoring_queries.py` | 路由、权限、分页和错误响应测试 |
| `migrations/versions/<date>_monitoring_query_indexes.py` | 仅在性能证据证明必要时增加索引 |
| `app/controllers/worklines.py` | 删除旧快照路由 |
| `app/services/sorting_task_snapshot.py` | 删除旧快照分发入口 |
| `app/businesses/smt_manual/snapshot.py` | 删除仅供旧快照使用的逻辑 |
| `app/businesses/smt_auto/snapshot.py` | 删除仅供旧快照使用的逻辑 |

实际文件数量以实现前的全仓库调用方搜索为准。不得因为文件位于上述路径就删除仍被其他业务使用的代码。

## Delivery sequencing

```text
#1 查询协议、DTO、完整性和 cursor 基础
 ├──> #2 TransportQuery
 ├──> #3 BinRollerQuery
 ├──> #4 DeviceInteractionQuery
 └──> #5 WmsInteractionQuery
          ↓
#6 四类查询集成验证
          ↓
#7 清理旧 SORTING-TASK 快照
          ↓
#8 SortingTaskQuery 和前端监控接口
          ↓
#9 回归、性能和索引验证
```

四类通用查询先行，因为 SORTING-TASK 编排需要依赖它们稳定的结果协议和显式关联身份。旧快照在四类查询通过集成验证后清理，避免旧入口继续成为新业务查询的隐性依赖。SORTING-TASK 最后实现，确保业务层只负责组合和解释，不重新实现底层事实查询。

## Acceptance criteria

1. 四类通用查询分别提供当前态、详情和历史查询接口。
2. 四类查询共用统一响应外壳、UTC 时间、cursor 分页、完整性状态和限制项。
3. Transport 结果同时返回 `kind` 和 `rack_lifecycle`，明确区分协议搬运类型与货架生命周期类型，并对货架搬运输出 `ENTRY`、`ROTATION`、`DEPARTURE` 或 `UNKNOWN`。
4. TransportQuery 支持列表、当前详情和已记录证据历史接口，支持按 `rack_lifecycle_type` 和 `cycle_id` 过滤，同一货架生命周期中的入场、旋转和离场任务可以分别查询。
5. `rack_lifecycle` 只能由 `rack_dispatch_action.kind` 与 `transport_task_id` 的唯一显式关联生成，`DEPARTURE_DECIDE` 不得冒充实际离场搬运，无关联或歧义时返回 `UNKNOWN` 和限制项。
6. Transport 字段按来源表、可为空条件和禁止推导规则实现；`kind`、`rack_lifecycle`、`submission`、`outcome`、`closure` 和 `evidence_refs` 不混淆语义。
7. Transport 历史项只能使用定义的证据事件类型，保留来源类型、来源 ID、事件时间和记录时间，不生成没有事实依据的字段 diff，不生成伪造的 `TASK_CLOSED`。
8. BIN_Roller 响应明确区分 passage、face work、return 和 workline drain 四类事实。
9. 设备响应明确区分 EVENT、Command、Send Evidence、Result Evidence 和 HTTP 事实。
10. WMS 响应明确区分请求、投递、响应、回调和业务应用事实。
11. 四类通用查询只读取现有事实表和已有兼容视图，不调用任何写入或业务推进方法。
12. 四类通用查询通过集成测试后，旧工作线 SORTING-TASK 快照路由、旧响应模型和仅供其使用的聚合逻辑被删除。
13. 旧快照接口没有兼容别名、双写路径或过渡响应。
14. SORTING-TASK 监控接口能够同时处理 `smt_manual` 和 `smt_auto`。
15. SORTING-TASK 监控接口返回任务状态、业务阶段、阶段依据、异常、四类领域业务统计、详细查询入口、观察时间和完整性限制；不嵌入四类领域明细数组。
16. 无显式关联依据的领域事实不能归属于 SORTING-TASK 统计，并返回可识别限制项；详细数据必须通过后续分页 history 或四类领域接口读取。
17. HTTP 200、协议 ACK、WMS 成功响应或 Transport 结果应用不能单独被解释为物理完成或 SORTING-TASK 完成。
18. 历史查询单页最多返回 200 条，默认时间窗口最多 90 天，cursor 不暴露可修改的数据库偏移量。
19. 原始 HTTP body 不通过新接口暴露，正文权限和审计行为保持不变。
20. 缺失事实返回 `PARTIAL`、`UNKNOWN` 或 `NOT_RECORDED`，数据库异常返回 5xx。
21. 在规定数据规模上达到当前态、历史第一页和聚合监控的 p95 指标，并提交关键查询的 `EXPLAIN ANALYZE` 结果。
22. 不新增 `integration_exchange`、`integration_record` 或 `integration_reference` 物理模型，不修改业务写入链路。
23. 所有新行为和旧快照删除行为均有测试覆盖，测试与实现放在同一个变更中。
24. 现有 Transport、BIN_Roller、ECS、WMS、历史查询和任务推进回归测试全部通过。
25. BinRollerQuery 的响应保留 `BIN_PASSAGE`、`FACE_WORK`、`BIN_RETURN` 和 `WORKLINE_STATE` 四类 `fact_type`，不能把四张表折叠成单一状态对象；scope 聚合详情不能把 `scope_id` 当作单行主键。
26. BinRollerQuery 对四类事实逐字段标明来源、可为空条件和禁止推导规则；`revision` 只能表示当前修订计数，不能展开成历史版本。
27. BinRoller 历史只返回有保存来源的事件观察；对没有行版本或独立事件的 phase/state 变化返回 `PARTIAL`、`UNKNOWN` 或 `NOT_RECORDED`，不生成伪造的状态迁移、物理完成或字段 diff。
28. BinRoller 历史事件保留 `source`、`occurred_at`、`recorded_at` 和 `time_basis`，明确区分源事件时间、receipt 接收时间和当前行更新时间；`closed_at` 不被解释为物理完成时间。
29. 当前行已清空的 window、step、operation、Transport、selection 或 outcome 引用不得被查询层恢复或推测；跨表关联只能依据显式 scope、复合外键或已保存业务引用。
30. DeviceInteractionQuery 的结果保留 `EVENT`、`COMMAND`、`SEND_EVIDENCE`、`RESULT_EVIDENCE` 和 `HTTP_EXCHANGE` 五类 `fact_type`，每项使用带类型的 `fact_id`，不能把不同事实表中的同名 ID 合并。
31. DeviceInteractionQuery 逐字段区分 receipt、command、send evidence、result evidence 和 ECS HTTP exchange 的来源、可为空条件与禁止推导规则；`device_code`、时间邻近、task_type、endpoint 文本和 HTTP 状态码不能建立未保存的跨表关系。
32. DeviceInteractionQuery 不返回原始 EVENT data、Command request、Result payload 或 HTTP wire；正文摘要、哈希、字节数和引用遵守现有正文权限与审计边界。
33. DeviceInteraction 历史分别保留 EVENT receipt、Command 登记/投递、每个发送租约与 attempt、每个 Result digest 和每个 HTTP exchange；没有行版本或独立状态记录时，不生成 `COMMAND_STATE_CHANGED`、`DEVICE_ACTION_COMPLETED`、`RESULT_SUCCEEDED`、`EVENT_PROCESSED` 或字段级 diff。
34. DeviceInteractionQuery 的历史项保留 `source`、`occurred_at`、`recorded_at` 和 `time_basis`；缺少可靠源时间时返回明确的 `UNKNOWN`/`NOT_RECORDED` 限制，不用 command 创建时间冒充发送或 Result 时间。
35. WmsInteractionQuery 的结果保留 `REQUEST`、`DELIVERY_ATTEMPT`、`HTTP_EXCHANGE`、`CALLBACK_RECEIPT` 和 `APPLICATION` 五类 `fact_type`，每项使用带类型的 `fact_id`，并区分 `WMS_HTTP_EXCHANGE` 与 `TRANSPORT_HTTP_EXCHANGE` 来源。
36. WmsInteractionQuery 逐字段区分 ReliableMessage、ReliableDeliveryAttempt、WMS/Transport HTTP exchange、WMS callback receipt 和应用投影的来源、可为空条件与禁止推导规则；不能用 operation 文本、business_key、endpoint、时间邻近或 HTTP 状态建立未保存的关联。
37. WmsInteractionQuery 保留每个 message、lease、delivery attempt、HTTP exchange、callback receipt 和 application basis 的独立证据，不把多次投递合并成最终状态，也不把 `updated_at` 或 `source_revision` 展开成完整历史版本。
38. WmsInteractionQuery 的历史只使用已保存的请求登记、投递尝试、响应观察、callback receipt、应用投影和显式替代关系，不生成 `REQUEST_STATUS_CHANGED`、`DELIVERY_RETRIED`、`WMS_REQUEST_ACCEPTED`、`WMS_BUSINESS_COMPLETED`、`CALLBACK_APPLIED` 或字段级 diff。
39. WMS 的 `200 RECORDED`、`200 DECIDED`、`202 PREPARE_ACCEPTED`、callback `RECEIVED`/`DUPLICATE`、HTTP ACK 和应用投影都不能单独被解释为 WMS 或 SortingTask 业务完成；缺少显式关系或源时间时返回可识别限制，数据库异常返回 5xx。

## Testing plan

| 层级 | 数量 | 覆盖内容 | 测试卡 |
|---|---:|---|---|
| Unit | 32 | 五个查询服务的身份解析、货架生命周期类型映射、四类 BIN_Roller、五类 DeviceInteraction 和五类 WMS fact_type 的逐字段投影、历史事件与 time_basis、完整性合并、cursor、非法参数和状态映射 | `protects=领域状态、生命周期类型、设备/WMS 证据边界、字段语义和完整性语义; fails_when=把未记录事实、最终状态、revision、HTTP ACK、WMS 成功 code 或 RACK_MOVE/RACK_ROTATE kind 误当成历史/生命周期事实，或伪造历史 diff; no_claim=不证明真实数据库索引计划` |
| Database integration | 28 | 使用真实 ORM 模型写入 Transport、rack dispatch、delivery attempt、WMS ReliableMessage、WMS HTTP exchange、Transport HTTP exchange、WMS callback receipt、BIN_Roller 四张运行表、CallbackReceipt、ECS 事实和 SortingTask 事实后读取当前态、详情和历史 | `protects=跨表读取只使用显式关联，保留四类 BIN_Roller、五类 DeviceInteraction 和五类 WMS 事实边界，正确映射入场/旋转/离场、每个发送尝试、WMS response、callback receipt、application basis 和证据来源; fails_when=时间邻近、文本相同、device_code、operation 文本或 HTTP 状态导致错误归属，或缺少来源 ID、误把当前行时间当源事件时间; no_claim=不证明生产数据留存完整` |
| API integration | 18 | 五组路由的列表、详情、历史接口，分页、过滤、时间窗、404、400、403、5xx、partial/NOT_RECORDED response、正文隔离、带类型 ID 和旧快照删除 | `protects=前端获得稳定响应、查询过滤和权限边界; fails_when=错误状态被伪装为200、过滤条件失效、历史来源缺失、不可证明的状态迁移被返回、不同事实 ID 被混合或原始正文越权暴露; no_claim=不证明浏览器页面视觉呈现` |
| Regression | 6 suites | 现有 sorting task、integration history、Transport、BIN_Roller、ECS 和 WMS 测试 | `protects=既有写入和历史能力不回归; fails_when=业务推进、回调或公共历史接口改变; no_claim=不证明新增查询性能` |
| Performance | 5 scenarios | 四类单领域当前态、四类历史页和 SORTING-TASK 业务统计查询的 p95 与 `EXPLAIN ANALYZE`；领域明细请求单独测量 | `protects=查询有界且满足延迟目标; fails_when=出现无界结果、无谓全表扫描或超出 p95; no_claim=不证明真实生产负载分布或客户端并行调度` |

## Rollback plan

应用回退可以撤销四类查询和 SORTING-TASK 新接口。旧快照删除属于同一变更，回退应用代码时一并恢复旧代码即可。若增加查询索引，先回退应用，再执行对应索引 migration 的 downgrade。由于本次不改变写入链路和事实表，回退不会修改已有业务记录。

## Effort estimate

预计 9 个工程日，按当前范围拆分如下。

- 查询协议、DTO、完整性和 cursor 基础需要 1.5 天。
- TransportQuery 和 BinRollerQuery 需要 2 天。
- DeviceInteractionQuery 和 WmsInteractionQuery 需要 2 天。
- 集成验证和旧快照清理需要 1 天。
- SortingTaskQuery 和监控接口需要 2 天。
- 回归、性能验证和必要索引需要 0.5 天。

估算不包含 SSE 和前端页面实现。

## Future SSE boundary

SSE 单独立项。后续 SSE 只发送变更通知，不推送完整快照。

```json
{
  "event": "sorting_task.changed",
  "task_id": "task-001",
  "revision": {
    "queue": 13,
    "plan": 4
  },
  "changed_domains": ["transport", "device"],
  "observed_at": "2026-12-22T10:00:00.000000Z"
}
```

前端收到通知后重新请求 REST 监控接口。REST 继续作为当前态唯一读取来源。SSE 阶段另行确定事件来源、去重、断线重连、权限复核和 revision 语义。

## Rules for the implementing agent

1. 先读取当前模型、服务、路由和测试，再实现查询层。
2. 四类领域查询只能读取当前事实表和已有兼容视图。
3. 不恢复旧统一历史模型，不创建统一历史事实表。
4. 不修改任何业务写入、发送、回调、结果应用或任务推进链路。
5. 不通过时间、最终状态或相似字段猜测跨域关系。
6. 先让四类通用查询通过集成验证，再删除旧 SORTING-TASK 快照。
7. 删除旧快照前搜索全仓库调用方，删除后验证不存在内部调用。
8. 真实代码和测试必须同时提交。
9. 修改测试、权限、分页、阈值、索引或时间窗时，在实现摘要中单独说明理由。
10. 每个测试必须说明它保护的可观察结果、会拒绝的错误结果，以及绿色结果不能证明的内容。
11. 报告命令时写出实际执行的命令和观察到的结果。没有执行的命令不能写成已验证。
12. SSE 只能作为独立后续任务处理。

## Engineering Review

### Review target and scope record

- Target: this SPEC document, `docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md`.
- Feature answers: D1 — keep the complete four-domain query, SortingTask orchestration, permissions, error, test, performance and SSE-boundary commitments.
- Structure answer: B, smaller arrangement, recorded from the user response to D1.
- Accepted scope: preserve the full feature contract while consolidating shared query infrastructure into one module and the monitoring routes into one controller. The four domain query boundaries, SortingTask orchestration boundary and all required proof remain.
- Pending remedies: architecture, code quality, test and performance findings remain unresolved until their review sections.

### Decision ledger

#### R1: WMS callback receipt history scope

Finding: 1, CRITICAL, confidence 9/10, Architecture review, reviewer: Claude.

Plan baseline: WmsInteractionQuery currently defines `CALLBACK_RECEIPT` as `callback_receipt` rows with `protocol=wms-callback` and `active` receipt status, and `WMS_CALLBACK_RECEIVED` uses an active WMS callback receipt.

Runtime evidence: `app/models/integration_runtime.py:34-41` defines a unique identity index only for active receipts, so inactive rows remain persisted. `app/integrations/callback_receipts.py:147-150` makes active status part of the runtime lookup predicate. Existing callback processing therefore has a current-identity boundary that differs from the persisted historical rows.

Comparison grid:

| Choice | Current | A) All persisted receipts | B) Active only | C) Investigate |
|---|---|---|---|---|
| CALLBACK_RECEIPT result set | active rows only | all retained `protocol=wms-callback` rows, with `active` exposed as a fact field and duplicate/conflict rows preserved | active rows only, so historical inactive rows remain omitted | bound investigation of inactive-row lifecycle and retention, with no query contract change yet |
| Historical completeness | incomplete for inactive retained rows | covers retained callback evidence and preserves current-vs-historical distinction | may silently omit saved callback evidence | unresolved until investigation concludes |
| Implementation/proof | none | update fact and history predicates, add inactive/duplicate/conflict integration cases, verify permission redaction still applies | no work | read lifecycle tests and retention behavior, then return to this decision |
| Risk and maintenance | current omission persists | additive read complexity, with explicit result semantics | lowest code change, highest risk of false historical absence | delays implementation and keeps contract ambiguous |

Question D2: Project: maintenance-admin WMS interaction history.

ELI10: `active` marks which callback is currently used for duplicate detection. Older callback rows can remain stored after they stop being active. The SPEC currently reads only active rows, which can make a saved callback disappear from history.

Stakes: Omitting retained rows breaks the promise to analyze saved WMS interactions and can hide duplicate or conflict evidence during incident analysis. Reading all retained rows requires explicit filtering and tests, but does not change the write path.

Recommendation: A) All persisted receipts because the user-facing goal is historical analysis of current records, and the existing model keeps inactive rows as retained evidence.

A) All persisted receipts — query every retained `protocol=wms-callback` row, expose `active`, preserve duplicate/conflict evidence, and add integration coverage for inactive rows.
B) Active only — keep the current contract and accept that retained inactive callback evidence is outside history.
C) Investigate — inspect lifecycle and retention behavior before choosing, without changing the query contract.

State: approved
Actual answer: A) All persisted receipts (Recommended), user response to D2
Accepted scope: WmsInteractionQuery reads every retained `protocol=wms-callback` receipt, exposes `active`, preserves inactive/duplicate/conflict evidence, and adds integration coverage for those rows.
History: B) Active only was the initial SPEC proposal and was superseded by D2.

#### R2: Review structure

Finding: Scope Challenge complexity gate, not an engineering remedy.

Plan baseline: the SPEC listed separate common infrastructure files and separate controller files.

Runtime evidence: the current repository has one shared `app/controllers/integration_history.py` with a shared `_reader()` transaction boundary and one `app/services/http_exchange_history.py` query module.

Comparison grid:

| Choice | Original arrangement | Smaller arrangement |
|---|---|---|
| Production file layout | separate common modules plus one controller per domain, about 14 proposed production files | one common query infrastructure module, four domain query modules, one SortingTask module, one schema module and one monitoring controller |
| Feature contract | unchanged | unchanged |
| Decision | not selected | selected by D1 |

Question D1: resolved by user response — B) Smaller arrangement.
State: approved
Actual answer: B) Smaller arrangement (Recommended)
Accepted scope: consolidate common query infrastructure and monitoring routes while retaining domain query and SortingTask boundaries.
History: original arrangement was the initial SPEC proposal.

#### R3: Common-query authorization scope

Finding: 2, CRITICAL, confidence 8/10, Architecture review, reviewer: Claude.

Plan baseline: the SPEC assigns `integration:history:read` to the four common query capabilities and `asset:workline:read` to SortingTask/workline routes, and requires tests for unauthorized, cross-workline and cross-owner access. It does not define whether a user with the global history permission may read another workline/owner's records.

Runtime evidence: `app/controllers/integration_history.py:33-47` applies one global `integration:history:read` dependency and opens a read-only transaction; `app/core/deps.py:61-87` checks only whether the user has that permission and does not add workline/owner resource scoping. Existing code therefore has a global permission boundary, not an inferred row-level authorization rule.

Comparison grid:

| Choice | Current | A) Global history permission | B) Enforce row-level scope | C) Investigate |
|---|---|---|---|---|
| Common query authorization | global permission, no new row scope | `integration:history:read` can read all retained facts; cross-workline/owner access is allowed and audited | require explicit workline/owner authorization for every fact and define behavior for ownerless records | inspect existing authorization model and stakeholders before fixing contract |
| Cross-workline/owner tests | existing history tests cover permission code, not this new contract | assert permitted reads across worklines/owners and 403 only without global permission | assert 403 or filtered results for unauthorized scope, including ownerless/ambiguous records | tests remain unspecified |
| Risk and maintenance | current behavior is clear but new endpoints remain ambiguous | simplest and matches current integration history model; broad read exposure must be intentional | stronger isolation but requires a new scope-resolution mechanism and may exclude records without a proof of scope | delays API contract and implementation |

Question D3: Project: maintenance-admin monitoring query authorization.

ELI10: A permission can mean “may read all integration history” or “may read only history belonging to their workline/owner.” The current code uses the first meaning. The SPEC asks for cross-workline and cross-owner tests without saying which result is correct.

Stakes: Choosing global access exposes more operational history to every holder of the permission; choosing row-level access without an existing scope model can silently hide valid evidence or return inconsistent 403/filtered results. The API contract, audit behavior and tests must agree before implementation.

Recommendation: A) Global history permission, because it matches the existing `integration_history` controller and avoids inventing a row-level authorization system outside this read-only query scope. Keep SortingTask workline routes under `asset:workline:read`; explicitly test that global history access is allowed across scopes and that missing permission returns 403.

A) Global history permission — allow all retained records to users with `integration:history:read`; document and test cross-workline/owner reads as permitted, with audit coverage.
B) Enforce row-level scope — add explicit scope authorization and test unauthorized cross-workline/owner reads as 403 or filtered results.
C) Investigate — inspect authorization requirements first, without changing the current permission contract.

State: approved
Actual answer: A) Global history permission (Recommended), user response to D3
Accepted scope: all four common query capabilities use the existing global `integration:history:read` permission for retained history, including cross-workline and cross-owner records; SortingTask workline routes continue to use `asset:workline:read`. Add tests for permitted cross-scope reads, missing permission 403, audit action and body redaction.
History: none

#### R4: Device EVENT receipt history scope

Finding: 3, CRITICAL, confidence 9/10, Architecture review, reviewer: Claude.

Plan baseline: DeviceInteractionQuery defines EVENT as records from active `callback_receipt` rows with `operation=ecs.event`, and `EVENT_RECEIVED` is generated only when an active ECS event receipt exists.

Runtime evidence: `app/models/integration_runtime.py:32-43` makes the active predicate part of the unique identity index rather than the only persisted-row boundary; `app/integrations/callback_receipts.py:147-150` uses `active` for current runtime lookup. The same table can therefore retain inactive EVENT receipts that the current plan would omit from device history.

Comparison grid:

| Choice | Current | A) All persisted ECS EVENT receipts | B) Active only | C) Investigate |
|---|---|---|---|---|
| EVENT result set | active `ecs.event` rows only | all retained `operation=ecs.event` rows, with `active` exposed and duplicate/conflict receipts preserved | active rows only | inspect ECS receipt lifecycle and retention before changing contract |
| Historical completeness | incomplete for inactive retained rows | covers retained device EVENT evidence | may silently omit saved device events | remains unresolved |
| Implementation/proof | none | remove active-only predicate for device facts/history and add inactive receipt cases | no work | bounded lifecycle investigation, then revisit |
| Risk and maintenance | current omission persists | additive query/proof work, consistent with approved WMS history scope | lowest code change but contradicts all-saved history goal | delays device query contract |

Question D4: Project: maintenance-admin device interaction history.

ELI10: `active` tells runtime which event receipt is the current duplicate-detection record. Older ECS event receipts can stay stored after they are no longer active. The SPEC currently hides those rows from device history.

Stakes: Missing saved EVENT receipts makes device incident analysis incomplete and can hide duplicate or conflict evidence. Reading all retained ECS EVENT receipts keeps the same read-only boundary and requires only explicit `active` reporting plus tests.

Recommendation: A) All persisted ECS EVENT receipts because it matches the approved WMS callback rule and the stated goal of analyzing saved device interactions.

A) All persisted ECS EVENT receipts — read every retained `operation=ecs.event` receipt, expose `active`, preserve duplicate/conflict evidence and add integration coverage.
B) Active only — keep the current contract and accept inactive ECS EVENT rows are outside history.
C) Investigate — inspect lifecycle and retention before choosing.

State: approved
Actual answer: A) All persisted ECS EVENT receipts (Recommended), user response to D4
Accepted scope: DeviceInteractionQuery reads every retained `operation=ecs.event` receipt, exposes `active`, preserves inactive/duplicate/conflict event evidence, and adds integration coverage for those rows.
History: B) Active only was the initial SPEC proposal and was superseded by D4.

#### R5: Cursor consistency across pages

Finding: 4, CRITICAL, confidence 8/10, Architecture review, reviewer: Claude.

Plan baseline: all new history/list interfaces use an opaque cursor, stable descending order, and one read-only consistent transaction per request. The SPEC does not state whether a cursor carries an upper observation boundary across requests.

Runtime evidence: existing pagination uses offset-based `PageParams` with a maximum offset (`app/schemas/base.py:12-40`), while the current HTTP history implementation also applies `OFFSET` (`app/services/http_exchange_history.py:84-90`). The new cursor contract is therefore a new behavior, not an existing helper that can be assumed to provide cross-request snapshot stability.

Comparison grid:

| Choice | Current | A) Snapshot-bounded keyset cursor | B) Live keyset cursor | C) Investigate |
|---|---|---|---|---|
| Cursor contents | unspecified opaque token | signed/encoded filter fingerprint, sort version, observed upper bound, last sort key and stable ID | filter fingerprint, sort version, last sort key and stable ID; no upper bound | benchmark/inspect pagination behavior before choosing |
| Page consistency | unspecified | rows inserted after first page are excluded; immutable rows are not duplicated or skipped because of new inserts | concurrent inserts may appear on later pages or shift the visible result set | unresolved |
| Implementation/proof | none | add cursor validation, stale/filter mismatch errors, keyset predicates and concurrent-insert integration test | smaller implementation, but weaker historical read contract | delay API contract |
| Risk and maintenance | page drift is unspecified | more token logic, but deterministic incident-analysis pages | simpler, but page contents are time-dependent and harder to reproduce | keeps ambiguity |

Question D5: Project: maintenance-admin historical query pagination.

ELI10: A cursor tells page 2 where page 1 stopped. If new rows arrive between requests, page 2 can either stay within the original result snapshot or include the new rows. The SPEC currently does not choose.

Stakes: Without a defined rule, the same incident query can show duplicate or missing evidence while an operator pages through results. A bounded cursor is slightly more implementation work but makes historical analysis reproducible without holding a database transaction open across requests.

Recommendation: A) Snapshot-bounded keyset cursor because it preserves the stated stable ordering and read-only per-request transaction without retaining a long-lived database snapshot.

A) Snapshot-bounded keyset cursor — encode filter fingerprint, sort version, observed upper bound and last key; reject tampered/mismatched cursors and test concurrent inserts.
B) Live keyset cursor — encode only filter fingerprint and last key; document that later pages may include newly inserted records.
C) Investigate — benchmark and inspect pagination behavior before choosing; leave cross-request consistency unspecified.

State: approved
Actual answer: A) Snapshot-bounded keyset cursor (Recommended), user response to D5
Accepted scope: every cursor carries a filter fingerprint, sort version, observed upper bound and last sort key/stable ID. The service uses keyset predicates, rejects tampered or mismatched cursors, and tests concurrent inserts without holding a database transaction across requests.
History: none

#### R6: SortingTask public revision contract

Finding: 5, CRITICAL, confidence 9/10, Architecture review, reviewer: Claude.

Plan baseline: the SortingTask monitoring example returns `task.revision`, and the future SSE boundary uses a `revision` value to tell clients when to re-fetch. The SPEC does not define how this public revision is derived.

Runtime evidence: `app/businesses/_components/sorting_task/models.py:43-68` defines `queue_revision` and `plan_revision`, but no generic `revision` column. The two revisions represent different update domains and cannot be silently renamed to one another without changing cache and change-notification semantics.

Comparison grid:

| Choice | Current | A) Composite read-only revision | B) Queue revision only | C) Plan revision only | D) Remove revision |
|---|---|---|---|---|---|
| Public field | example shows `revision`, source unspecified | return both counters and use a canonical encoded value only where a scalar is required | expose `queue_revision` as `revision` | expose `plan_revision` as `revision` | omit `revision` from monitoring and defer SSE identity |
| Meaning | ambiguous | preserves both update domains and avoids false equivalence | misses plan-only changes | misses queue-only changes | weakens client cache/change detection |
| Implementation/proof | none | document exact serialization and test each revision changing independently | simple but semantically lossy | simple but semantically lossy | removes a contract from the example and future boundary |
| Risk and maintenance | implementer may choose incorrectly | slightly larger DTO, stable for monitoring and later SSE | clients may miss changes | clients may miss changes | later SSE needs a new identity contract |

Question D6: Project: maintenance-admin SortingTask monitoring identity.

ELI10: The database tracks queue changes and plan changes with two separate counters. The SPEC exposes one revision number without saying which counter it means, so two implementations can both pass superficial tests while clients miss updates.

Stakes: A wrong revision causes stale monitoring data or missed future SSE refreshes. Returning both counters is explicit and does not require changing the write path, while removing the field would postpone the ambiguity.

Recommendation: A) Composite read-only revision. Return both `queue_revision` and `plan_revision` in the task DTO and define a deterministic encoded cache key only if an API field needs a scalar. Do not use it to claim a complete row-version history.

A) Composite read-only revision — expose both counters, document their independent meanings, and test queue-only and plan-only changes.
B) Queue revision only — map `revision` to `queue_revision` and accept plan-only changes are not represented.
C) Plan revision only — map `revision` to `plan_revision` and accept queue-only changes are not represented.
D) Remove revision — omit it from monitoring now and defer revision identity to the separate SSE task.

State: approved
Actual answer: A) Composite revision (Recommended), user response to D6
Accepted scope: SortingTask monitoring returns independent `queue_revision` and `plan_revision` counters plus a structured `revision` object with those values. The query must not claim a single row-version history, and future SSE uses the same structured revision shape.
History: none

#### R7: SortingTask aggregate result bounds

Finding: 6, CRITICAL, confidence 8/10, Architecture review, reviewer: Claude.

Plan baseline: `GET /api/v1/sorting-tasks/{task_id}/monitoring` embeds `transport`, `bin_roller`, `device` and `wms` item arrays. The shared contract limits list/history requests to 200 items, but the monitoring aggregate does not define a per-domain or total item limit.

Runtime evidence: the current task snapshot route accepts section selection but does not establish a shared bounded result contract (`app/controllers/worklines.py:58-74`). The new response shape in this SPEC has four unbounded arrays (`docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md:750-753`). A long-lived task can have many attempts, receipts, exchanges and BIN_Roller observations.

Comparison grid:

| Choice | Current | A) Bounded summaries with drill-down (Recommended) | B) Full aggregate | C) Investigate |
|---|---|---|---|---|
| Monitoring arrays | unspecified | cap each domain at 50 items and the aggregate at 200 items, return `has_more`/limitation metadata and use domain history endpoints for the rest | return all associated items in one response | measure task cardinality before defining a cap |
| Failure behavior | unspecified | never issue unbounded child queries; `PARTIAL` with `RESULT_TRUNCATED` when capped | response size and latency grow with task history | implementation remains unbounded until investigation |
| UI/operations | unspecified | fast overview with explicit drill-down | convenient single call for small tasks, unsafe for large tasks | delayed contract |
| Implementation/proof | none | bounded child queries, truncation integration test, performance scenario with high-cardinality task | less pagination code, but no safe upper bound | delays required performance contract |

Question D7: Project: maintenance-admin SortingTask monitoring response bounds.

ELI10: A task's monitoring response combines four histories. Without a limit, one old task can return every device event, HTTP exchange and retry attempt at once.

Stakes: An unbounded aggregate can exceed response-size and latency budgets and make the monitoring endpoint unreliable during the incidents when it is most needed. A bounded overview keeps the full history available through the existing paged domain endpoints.

Recommendation: A) Bounded summaries with drill-down. Cap each embedded domain result at 50 items and total embedded items at 200, expose per-domain `has_more` and `RESULT_TRUNCATED`, and direct complete analysis to paginated domain history endpoints.

A) Bounded summaries with drill-down — cap each domain at 50 and total at 200, return explicit truncation metadata, and keep full history in paged endpoints.
B) Full aggregate — return every associated item and accept an unbounded monitoring response.
C) Investigate — measure cardinality first without fixing the response contract.

State: approved
Actual answer: A) Bounded summaries (Recommended), user response to D7
Accepted scope: superseded by R8; the bounded-summary safety objective remains, but monitoring no longer embeds domain item arrays and instead returns business statistics with separate detail requests.
History: A) Bounded summaries with drill-down was approved in D7 and reopened after the user clarified that the SortingTask interface should remain statistics-only.

#### R8: SortingTask monitoring detail boundary

Finding: 7, CRITICAL, confidence 9/10, Architecture review, reviewer: Claude.

Plan baseline: R7 approved bounded embedded domain summaries with up to 50 items per domain and 200 total. The user clarified that SortingTask need not expose a large unified detail response; it may return business statistics while clients fetch detail asynchronously.

Runtime evidence: the existing old snapshot route already accepts selected sections and performs large domain-specific reads in one request (`app/controllers/worklines.py:58-74`), while the new four domain capabilities are independently addressable by design. Keeping detail arrays in the new monitoring response would preserve the coupling the new layering is intended to remove.

Comparison grid:

| Choice | Current approved R7 | A) Statistics-only monitoring with async detail (selected) | B) Keep bounded embedded detail |
|---|---|---|---|
| Monitoring response | up to 50 items per domain, 200 total | task status, stage, anomalies, `domain_stats`, detail/history entry points and completeness only | task status plus bounded domain item arrays |
| Detail retrieval | embedded and optionally paged | client requests four domain endpoints or SortingTask history separately, with each domain's own cursor and permission boundary | one response may contain detail for all domains |
| Coupling and latency | aggregate response couples four domain projections | business orchestration remains small; detail work is parallel and on demand | aggregate remains coupled to domain detail cardinality |
| Proof | truncation and aggregate-size tests | statistics accuracy, explicit relation references, async detail and independent domain pagination tests | truncation and aggregate-size tests |

Question D8: Project: maintenance-admin SortingTask monitoring detail boundary.

ELI10: The SortingTask endpoint should answer “what stage is this task in, and how many related facts are open or abnormal?” It does not need to return every Transport, BIN_Roller, device and WMS row. The frontend can request the detailed domain data only when the operator opens that section.

Stakes: Keeping detail out of the orchestration response reduces response size, cross-domain coupling and unnecessary database work. The cost is that the frontend must perform additional requests, and the API must provide stable detail/history entry points without guessing relations.

Recommendation: A) Statistics-only monitoring with async detail, because it preserves the business-query boundary and makes detailed domain queries independently pageable.

A) Statistics-only monitoring with async detail — return business statistics and explicit detail/history entry points; never embed domain item arrays. Client-side parallel requests fetch detailed facts through the four common query capabilities or the paginated SortingTask history interface.
B) Keep bounded embedded detail — retain the R7 item caps and return domain arrays in the monitoring response.

State: approved
Actual answer: A) Statistics-only monitoring with async detail, user clarification in the current review continuation
Accepted scope: monitoring returns task/business state, `domain_stats`, detail/history entry points and completeness only. Detailed facts are fetched separately and remain subject to domain cursors, permissions, relation limitations and body redaction. The four common query boundaries remain unchanged.
History: R7 bounded embedded summaries was superseded without reducing the four-domain query scope or its required proof.

REALITY: premise-table finding one unverified premise remains because implementation and PostgreSQL measurements do not exist yet docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md:821-852
REALITY: already-done pass current route and snapshot history were checked against the branch log before tasks were written docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md:18-30
REALITY: surface-check pass existing route, CI commands and test framework are grounded in source files docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md:916-924
REALITY: binding-decisions pass approved R1-R8 values are retained in the decision ledger docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md:987-1290
REALITY: numbers pass 322 tracked test files measured by git ls-files, while performance values remain explicitly targets docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md:821-830
REALITY: deferred-asks pass SSE, frontend, unified history and write-path changes are listed as excluded docs/superpowers/specs/2026-12-22-sorting-query-capabilities-spec.md:50-60
REALITY: pr-count pass one PR is the repository ship-policy default and no split is planned .gstack/ship-policy.json:1-8

### Architecture Review

#### Design-twice comparison

**Shape A, selected.** A thin monitoring controller opens one read-only transaction. `common.py` owns the generic query context, signed cursor codec, stable ordering and completeness merge. Each domain module owns its ORM projections and explicit joins. `sorting_task.py` owns two business adapters, business statistics and stage orchestration; detailed domain reads remain independently pageable. This shape has a shallow public surface and keeps domain meaning behind each query service.

**Shape B, rejected.** One generic history engine accepts model metadata, relation names and projection callbacks for all five areas. It would reduce file count, but it would expose persistence details through a generic interface and make unsafe cross-domain joins look reusable. It also cannot encode the distinct four-table BinRoller facts, callback receipt scopes or WMS/Transport exchange distinction without option-heavy policy arguments.

The selected shape hides more policy behind fewer public boundaries. The common module must remain generic and may not import domain ORM models. The controller must call one typed query entry point per route and may not contain joins or projection rules.

#### Findings and dispositions

- **[CRITICAL] (confidence: 9/10) `SortingTaskQuery` had no stable business adapter or task-owner mapping.** The model exposes `owner_domain` as a computed value from `task_type`, while the old route selects behavior from `WorkLine.business_code` in `app/services/sorting_task_snapshot.py:17-29`. The SPEC previously called the value `business_code` without defining its source, allowing a request parameter or a mismatched work line to select the wrong business query. **Disposition: accepted and fixed in the SPEC.** The task now derives and validates `owner_domain` against the work line and calls two typed read-only adapters. Evidence is `app/businesses/_components/sorting_task/models.py:43-75` and `app/services/sorting_task_snapshot.py:17-29`.
- **[CRITICAL] (confidence: 8/10) Cursor snapshot boundary and unknown-time ordering were incomplete.** Existing `app/services/pagination.py:24-59` only encodes an ID, and `EcsSendEvidence`/`EcsResultEvidence` have nullable `occurred_at` with no immutable row creation field in `app/models/integration_runtime.py:113-137`. A future implementation could accept filter drift or use command creation time as event time. **Disposition: accepted and fixed in the SPEC.** The contract now defines signed cursor ownership, `visibility_at`, fixed `time_basis`, an unknown-time exclusion rule with `unknown_time_count`, and detail-only access for untimed evidence.
- **[CRITICAL] (confidence: 8/10) Statistics transaction and completeness propagation were underspecified.** The old route opens its transaction in `app/controllers/worklines.py:63-74`, while the new monitoring path calls business adapters and domain statistics. Without one shared session and an explicit merge rule, the response could combine different observations or downgrade a database failure to `PARTIAL`. **Disposition: accepted and fixed in the SPEC.** All adapters and statistics readers now receive one session; detailed domain requests are separate calls with their own cursors, and database, permission and parameter failures remain errors.
- **[INFORMATIONAL] (confidence: 9/10) Old snapshot cleanup has direct test callers.** `tests/controllers/test_sorting_task_snapshot.py` and the three business snapshot test files directly import old snapshot modules. **Disposition: accepted and fixed in the SPEC.** Cleanup now requires caller classification and replacement or retention before deleting those tests or helpers.

#### Architecture flow and failure modes

```text
HTTP request
  -> monitoring controller validates params and permission
  -> one REPEATABLE READ, READ ONLY AsyncSession
  -> typed domain query / SortingTask adapter
  -> explicit ORM joins and bounded keyset predicates
  -> DTO projection with source IDs, time_basis, completeness
  -> response schema

Failure paths
  invalid cursor/filter/time window -> 400
  missing permission -> 403
  missing task/detail -> 404
  retained fact or relation missing -> 200 + limitation
  database/query failure -> 5xx, no completeness downgrade
  body route -> existing payload permission + audit only
```

A realistic failure is a child query raising after another domain has returned rows. The shared transaction boundary and exception propagation leave the request failed with 5xx. No partial aggregate is returned as if it were complete. A second failure is a cursor signed for another filter set. The common codec rejects it before any domain query runs.

Distribution is a backend API change. No new runtime artifact or deployment channel is introduced. CI already runs `uv run ruff check .`, `uv run ruff format --check .`, and `uv run pytest` from `.github/workflows/ci.yml:19-23`.

### Code Quality Review

- **[INFORMATIONAL] (confidence: 8/10) `common.py` could become a policy-heavy utility module.** Its approved responsibility list includes transaction context, cursor encoding, ordering and completeness. **Disposition: accepted and fixed in the SPEC.** The module is divided into four named internal boundaries and cannot import domain ORM models or contain domain SQL.
- **[INFORMATIONAL] (confidence: 8/10) The old snapshot and new monitoring paths could duplicate business projections.** The existing manual and auto snapshot functions are substantial and directly used by tests. **Disposition: accepted and fixed in the SPEC.** `SortingTaskQuery` uses typed adapters rather than calling full-page snapshots. Shared task lookup can be retained or moved once, and cleanup is gated by a complete caller search.
- **[INFORMATIONAL] (confidence: 9/10) Error and redaction behavior needs one owning boundary.** Existing body reads in `app/controllers/integration_history.py:132-220` enforce a separate permission and integrity check. **Disposition: accepted and fixed in the SPEC.** Monitoring projections return summaries and references only. Body access remains in the existing body routes and retains its audit behavior. Domain readers must not catch database exceptions as completeness states.

Shared-code decision: reuse the existing PostgreSQL read-only transaction pattern and the shared task identity lookup where it remains useful. Do not extract a generic fact mapper from the four domains. The domains have different keys, timestamps and proof boundaries. The new common module saves reliability and cursor consistency, while a generic mapper would add policy coupling.

### Test Review

The project uses Python, pytest, pytest-asyncio with `asyncio_mode=auto`, pytest-xdist, and 322 tracked test files. The current test configuration is in `pyproject.toml:22-38`. Existing permission and body-isolation coverage is in `tests/controllers/test_http_exchange_permissions.py`, and old snapshot route coverage is in `tests/controllers/test_sorting_task_snapshot.py`.

```text
CODE PATHS                                             USER FLOWS
[+] monitoring controller                            [+] Operator opens monitoring page
  ├── validate permission and params                    ├── [GAP] [->E2E] (headless) list -> detail -> history
  ├── [GAP] signed cursor first page                    ├── [GAP] [->E2E] (headless) next page after concurrent insert
  ├── [GAP] cursor tamper/filter mismatch               ├── [GAP] 403 without history permission
  ├── [GAP] one read-only transaction                   ├── [GAP] 5xx after database failure
  └── [GAP] body redaction boundary                     └── [GAP] purged body and audit behavior
[+] TransportQuery
  ├── [GAP] ENTER/ROTATE/DEPART mapping                 [+] Operator investigates rack lifecycle
  ├── [GAP] ambiguous lifecycle -> UNKNOWN                 ├── [GAP] DEPARTURE_DECIDE is not departure
  ├── [GAP] delivery attempts and exchanges                └── [GAP] physical completion remains unclaimed
  └── [GAP] keyset history
[+] BinRollerQuery                                     [+] Operator investigates a bin scope
  ├── [GAP] four fact types remain separate                 ├── [GAP] same scope_id across tables
  ├── [GAP] composite scope identity                        └── [GAP] current row is not historical versions
  └── [GAP] missing-time limitation
[+] Device/WMS queries                                [+] Operator investigates a callback incident
  ├── [GAP] inactive and conflict receipts                  ├── [GAP] duplicate/conflict evidence retained
  ├── [GAP] each lease/attempt/exchange                    ├── [GAP] WMS vs Transport exchange source
  └── [GAP] application projection boundary                 └── [GAP] ACK does not mean business completion
[+] SortingTaskQuery
  ├── [GAP] manual and auto adapter selection            [+] Operator opens an SMT task
  ├── [GAP] queue-only and plan-only revision              ├── [GAP] business statistics and async detail
  ├── [GAP] completeness merge and detail entry points     └── [GAP] stage_basis explains only saved facts

COVERAGE: [estimated] 0/30 new behavior paths tested before implementation
QUALITY: [estimated] 0 strong paths until implementation; existing permission/body tests are regression fixtures
```

The gaps are requirements for implementation tests, not product code built during this review. The Test Plan artifact is saved under `$GSTACK_STATE_ROOT/projects/<slug>/` with the branch-specific `*-eng-review-test-plan-*.md` name. It contains value cards for every critical path and edge case. Headless API integration is appropriate for multi-route and database-bound flows. Browser E2E is not required because this SPEC excludes frontend rendering.

Test review dispositions: all approved contract behaviors carry unit, database integration and API integration requirements in the artifact. The old snapshot route tests are replacement candidates, not automatic deletions. No new framework or test seam is required.

### Performance Review

- **[CRITICAL] (confidence: 8/10) Statistics and subsequent detail requests can create N+1 queries if each related fact is loaded separately.** The SPEC requires statistics-only monitoring and independently pageable details but must still define the query shape. **Disposition: accepted and fixed in the SPEC review plan.** Statistics use set-based count/projection queries; each domain detail/history operation uses set-based joins or batched `IN` loading, with no ORM lazy loads during serialization. Monitoring never preloads domain detail merely to compute its summary.
- **[CRITICAL] (confidence: 8/10) The cursor contract needs indexes that match both filters and keyset ordering.** Existing generic time indexes exist on exchange tables, but the complete combination of owner/workline, time basis and stable ID varies by domain. **Disposition: accepted and fixed in the SPEC review plan.** Implementers must capture baseline and post-change `EXPLAIN ANALYZE` for every hot query, add only measured indexes, and verify that the predicate uses the intended index or bounded scan.
- **[INFORMATIONAL] (confidence: 9/10) The stated p95 numbers are targets, not measurements.** The SPEC already requires a 10,000-row dataset and baseline recording. **Disposition: retained as an implementation gate.** Performance claims remain unverified until PostgreSQL measurements exist. No index is approved by this review without evidence.

Performance checklist for implementation:

```text
list/detail/history request
  -> one bounded parent query
  -> batched child evidence query, if required
  -> SQL keyset predicate + observed upper bound
  -> limit + 1 to determine has_more
  -> bounded DTO serialization

must prove: query count is O(1) per endpoint, no lazy loads,
            no unbounded child collection, p95 targets on 10,000 rows,
            EXPLAIN ANALYZE plan and index selectivity
```

### NOT in scope

- SSE, WebSocket, push delivery, reconnect and notification deduplication remain a separate phase.
- Frontend page rendering and browser visual testing remain outside this backend query SPEC.
- New row-level authorization, unified history tables and write-path changes remain excluded by the approved scope.
- Production load characterization beyond the 10,000-row implementation benchmark remains unverified.

### What already exists

- `app/controllers/integration_history.py:38-47` provides the read-only transaction pattern and `integration:history:read` boundary.
- `app/controllers/integration_history.py:132-220` provides the separate payload permission, body integrity check and response redaction boundary.
- `app/services/pagination.py:24-59` is a legacy ID cursor helper. It is deliberately not reused for the new contract because it lacks filter binding and snapshot bounds.
- `app/businesses/_components/sorting_task/snapshot.py:24-114` provides shared task summary reads. It may be reused or moved once, while the full manual/auto snapshots remain cleanup candidates only after caller classification.
- `app/businesses/_components/bin_roller/models.py:22-356`, `app/models/integration_runtime.py:32-137`, and `app/models/http_exchange.py:30-218` define the current fact boundaries that the new query services must read directly.

### Failure modes

| Failure | User-visible result | Coverage | Silent? |
|---|---|---|---|
| Signed cursor is altered | 400 invalid cursor | cursor unit/API integration | No |
| Filter changes between pages | 400 cursor mismatch | cursor API integration | No |
| Child domain query fails | 5xx | database fault integration | No |
| Retained relation is missing | 200 with domain limitation | database integration | No |
| Unknown event time | detail value with `TIME_NOT_RECORDED`, excluded from time list | unit/API integration | No |
| Business statistics are incomplete | 200 with domain and task-level completeness limitations; detail requests remain independently available | statistics integration | No |
| Body is purged or unauthorized | summary remains available, body route keeps 404/403 and audit boundary | existing body tests plus new redaction test | No |
| Old snapshot caller is missed during cleanup | test or runtime import failure | pre-delete full-repository search and regression suite | No |

### Worktree parallelization strategy

Implementation has four disjoint domain modules after the common contract is stable. The controller and schema are shared modules and must be sequenced after the domain DTO contracts are agreed.

| Step | Modules touched | Depends on |
|---|---|---|
| Common contract and cursor | query common and monitoring schemas | — |
| TransportQuery | transport query module and transport tests | common contract |
| BinRollerQuery | BinRoller query module and BinRoller tests | common contract |
| DeviceInteractionQuery | device query module and ECS tests | common contract |
| WmsInteractionQuery | WMS query module and WMS tests | common contract |
| SortingTaskQuery | SortingTask query module, controller and task tests | all four domain contracts and old-caller classification |
| Cleanup and final verification | old snapshot modules, routes, tests and performance evidence | four domain integration tests and SortingTaskQuery |

Parallel lanes: Transport, BinRoller, Device and WMS can proceed in separate worktrees after the common contract is stable. SortingTaskQuery waits for all four. Cleanup and final verification are sequential. No implementation worktree was created by this review.

## Implementation Tasks

Synthesized from this review's findings. Each task derives from a specific finding above. Run with Claude Code or Codex, then checkbox as you ship.

- [ ] **T1 (P1, human: ~2h / CC: ~25min)** — common query contract — implement the signed snapshot-bounded keyset cursor and fixed time normalization rules
  - Surfaced by: Architecture Review — cursor boundary and unknown-time handling
  - Files: `app/services/queries/common.py`, `app/schemas/monitoring.py`, `tests/services/queries/`
  - Verify: cursor tamper, filter mismatch, concurrent insert, and unknown-time tests
- [ ] **T2 (P1, human: ~1h / CC: ~15min)** — SortingTask adapters — define owner-domain validation, two typed business readers, shared session use, and completeness merge
  - Surfaced by: Architecture Review — task-owner mapping and aggregate transaction
  - Files: `app/services/queries/sorting_task.py`, `app/controllers/monitoring_queries.py`, `tests/controllers/test_monitoring_queries.py`
  - Verify: SMT manual/auto, mismatched work line, queue-only/plan-only revision, database 5xx, statistics accuracy, and async detail-entry tests
- [ ] **T3 (P1, human: ~3h / CC: ~30min)** — domain query services — implement four fact-preserving query modules with batched evidence loading
  - Surfaced by: Code Quality and Performance Review — domain ownership and N+1 risk
  - Files: `app/services/queries/transport.py`, `bin_roller.py`, `device_interaction.py`, `wms_interaction.py`, `tests/services/queries/`
  - Verify: database integration matrix for explicit joins, all receipt scopes, event types, source times, and read-only side-effect sentinels
- [ ] **T4 (P1, human: ~1h / CC: ~15min)** — old snapshot cleanup — classify direct callers, replace route tests, and delete only unused snapshot code
  - Surfaced by: Architecture Review — cleanup callers
  - Files: `app/controllers/worklines.py`, `app/services/sorting_task_snapshot.py`, old snapshot modules and tests
  - Verify: full-repository search, import checks, old route 404, and regression suite
- [ ] **T5 (P1, human: ~2h / CC: ~20min)** — performance proof — run 10,000-row PostgreSQL benchmark, query count checks and `EXPLAIN ANALYZE`
  - Surfaced by: Performance Review — index and N+1 proof
  - Files: performance fixtures, query tests, optional index migration
  - Verify: p95 targets, bounded plans, no lazy-load queries, and measured index benefit

### Unresolved decisions that may bite you later

None in this review. The approved decisions are R1 through R8. Implementation-specific proof requirements above preserve those contracts.

### Completion summary

- Step 0: Scope Challenge — scope accepted as-is
- Reality rows: 7/7 applicable rows emitted (`PLAN_REALITY` line), 1 unverified premise remains because no implementation exists yet
- Architecture Review: 4 issues found, all fixed in the SPEC
- Code Quality Review: 3 issues found, all fixed in the SPEC
- Test Review: diagram produced, 30 new behavior paths identified for implementation coverage
- Performance Review: 3 issues found, two fixed as implementation requirements and one retained as an unverified target
- NOT in scope: written
- What already exists: written
- TODOS.md updates: None, existing TODOs are unrelated operational work
- Failure modes: 0 critical silent gaps flagged
- Unresolved decisions: 0 in this review
- Outside voice: unavailable — Codex model-policy rejection and no complete in-host fallback within five minutes
- Parallelization: 4 lanes, 4 parallel / 2 sequential
- Lake Score: N/A, no new completeness-choice questions were asked in this continuation

## Outside Voice

The configured outside review was attempted through the available gstack path. The Codex probe reported `custom_provider_model_not_tier`, so no Codex request was sent. The bounded in-host fallback did not produce a complete report within five minutes and was stopped; its unreviewed partial output was discarded. This is recorded as missing outside coverage, not as a clean result.

## GSTACK REVIEW REPORT

| Review | Trigger | Why | Runs | Status | Findings |
|--------|---------|-----|------|--------|----------|
| CEO Review | `/plan-ceo-review` | Scope & strategy | 0 | — | — |
| Outside Review | Codex outside review | Independent 2nd opinion | 2 | unavailable | provider model tier rejected |
| Eng Review | `/plan-eng-review` | Architecture & tests (required) | 2 | ISSUES OPEN | 10 issues, 0 critical silent gaps |
| Design Review | `/plan-design-review` | UI/UX gaps | 0 | — | backend scope |
| DX Review | `/plan-devex-review` | Developer experience gaps | 0 | — | backend scope |

**OUTSIDE COVERAGE:** Codex, plan review phase, unavailable because the configured provider returned `custom_provider_model_not_tier`; the bounded in-host fallback also produced no complete report within five minutes. No independent completion credit.

**VERDICT:** ENG REVIEW COMPLETE WITH MAPPED IMPLEMENTATION WORK — outside coverage missing, review findings are recorded and resolved as SPEC amendments. Ready to implement only after the implementation tasks and proof requirements are followed.

NO UNRESOLVED DECISIONS