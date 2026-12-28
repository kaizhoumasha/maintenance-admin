# 开箱机人工工位与缓存纸箱业务流程 SPEC

**状态**：WMS 已确认开箱成功即出库，无需人工放料确认。出库通知报文及设备扩展仍需联调确认。
**范围**：ARM03、ARM04 移除后的人工取料流程、缓存纸箱调度、ARM01/ARM02 交互及载板需求传递
**依据**：现场重新规划的业务流程，以及《开箱机 ECS API 接口调用说明书》v1.19 以及现有开箱机业务设计

## P0 ECS 合同冻结（现场联调前）

以下是当前 WES 实现和本地 ECS MOCK 的唯一主合同。现场联调必须按这些字段和业务事实返回，ACK 或 HTTP 200 不能替代 Result 或事件。

- `OPEN_CARTON` 由 `ARM02` 执行。`SUCCESS` 立即确认整箱出库，WMS 不再等待人工逐片放料确认。Result 可为空对象，失败必须携带 `error_detail`。
- `CARTON_LOAD_REQUEST` 由 `ARM02` 执行，参数包含 `task_id`、`carton_id`、`product_code`、`cover_type`、`planned_qty`、`max_get_layers` 和 `source_command_code`。成功 Result 可带 `data.actual_qty`，存在时必须等于 `planned_qty`，缺失时按已冻结的兼容规则由 WES 按原命令和配置判断，不得重复开箱。
- 主到箱事件为 `CARTON_ARRIVED`，工作位使用 `location=OP-WORK01`，缓存位使用 `location=OP-BUFFER01` 且 `buffer_no=1`。`BIN` 表示仓库料箱，不是供应商纸箱事件。
- `TASK_COMPLETED` 由配置的 `COMPLETION` 或 `REMAINING_BUFFER` 设备接收。成功 Result 可带 `data.ready_for_next_task`，缺失时按旧空 Result 兼容为可接下一单，显式 `false` 时任务保持待核对并占用工作线。只有成功且可接下一单才释放工作线。
- 上述命令和事件均保留原 `command_code`、`source_command_code` 及回调幂等身份。重复回调只能重放原结果，不能重复出库、扣减或释放工作线。

## 1. 背景与目标

现场移除 ARM03、ARM04，由人工完成开箱后的物料转移。WMS 仍按上盖、下盖分别下发工单总数量。WES 负责工单数量、纸箱身份、纸箱剩余数量、缓存位置和设备交互。人工不在 WES 中录入逐层数量、载板编号或人工完成记录。

本 SPEC 的目标是定义以下闭环：

- 按 WMS 的上盖、下盖总数量组织开箱任务。
- 新工单优先消耗已有纸箱余料。
- 业务上只管理 `OP-WORK01` 和 `OP-BUFFER01` 两个纸箱位置。
- `OP-BUFFER_BEFORE_WORK` 作为滚筒线内部过渡位置，不参与 WES 的缓存调度。
- WES 只与 ECS（开箱机）交互。ECS（开箱机）负责把载板需求转交 ECS（BUFFER）。
- ARM01 提供对应盖型纸箱，SCAN1 提供箱码事件，ARM02 执行开箱。
- 纸箱到达业务位置时，ECS 上报 `CARTON_ARRIVED`，WES 使用条码和箱号绑定纸箱。
- 新箱扫码复用现有已注册的 `SCAN_COMPLETED` ECS 事件合同。现场 `OP-STATION_SCAN1` 绑定独立的 `CARTON_SCAN` 角色，新供箱不接受 ARM02 代报。仅有旧版供箱请求证据的在途动作兼容同线 ARM02 的原扫码回调。
- 尾单允许保留纸箱余料。第一种盖型的余料进入 `OP-BUFFER01`，另一种盖型的余料保留在 `OP-WORK01`。

## 2. 参与方与边界

| 参与方 | 负责事项 |
| --- | --- |
| WMS | 下发工单总数量，校验箱码，按开箱成功记整箱出库，接收工单供料汇总并发送完成通知 |
| WES | 任务调度、缓存优先级、纸箱数量计算、设备命令、事件处理、箱和工单状态 |
| ECS（开箱机） | 执行 ARM01 供箱、ARM02 开箱、扫码事件转发、纸箱位置事件转发，并向 Buffer ECS 转交载板需求 |
| ECS（BUFFER） | 接收开箱机 ECS 转交的载板需求，完成 Buffer 侧载板和人工工位流程 |
| 人工 | 将定量纸箱中的物料转移到现场指定载板。人工动作不进入 WES 业务接口 |

WES 不直接调用 ECS（BUFFER），也不依赖人工逐片记录完成数量。ECS 和 PLC 的内部动作不属于本 SPEC 的业务接口范围。

## 3. 术语与位置

| 名称 | 含义 |
| --- | --- |
| `OP-WORK01` | 人工取料工作位。业务上可直接使用的纸箱位置 |
| `OP-BUFFER01` | 单位置纸箱余料缓存位。用于尾单保留的纸箱 |
| `OP-BUFFER_BEFORE_WORK` | 滚筒线内部过渡位置。WES 不把它作为缓存库存或调度位置 |
| `UPPER` | 上盖 |
| `LOWER` | 下盖 |
| `carton_id` | WMS 校验后的业务箱号 |
| `barcode` | ECS 扫码或到位事件中的纸箱条码 |
| `planned_qty` | 当前纸箱本次计划处理数量，单位按片数冻结 |
| `remaining_qty` | 当前纸箱尚未处理的数量 |
| `max_get_layers` | 说明书中 `OPEN_CARTON` 的 Buffer 载板数量字段。它与 `planned_qty` 的换算关系需要现场确认 |

当前实现将 `CARTON_LOAD_REQUEST` 作为 WES 到开箱机 ECS 的正式命令。命令字段为
`task_id`、`carton_id`、`product_code`、`cover_type`、`planned_qty`、`max_get_layers`
和 `source_command_code`。开箱机 ECS 负责把盖型、数量和载板数量转换为 Buffer ECS 的内部请求。
现场须先确认独立取料命令、每板片数和成功回执口径。仅在本地 MOCK 约定每板 2 片时使用
`ceil(planned_qty / 2)`。

## 4. 业务规则

### 4.1 工单数量

WMS 分别提供上盖和下盖总数量。WES 分别维护：

```text
upper_remaining_qty = upper_qty - upper_processed_qty
lower_remaining_qty = lower_qty - lower_processed_qty
```

人工取料方案不强制把工单目标向上取偶。系统以 WMS 的准确数量作为目标。是否按整层或固定载板数量换算，由设备合同明确 `planned_qty` 与 `max_get_layers` 的关系。

### 4.2 纸箱优先级

新工单或当前盖型继续执行时，WES 按以下顺序选择纸箱：

```text
1. OP-WORK01
2. OP-BUFFER01，通过 MOVE_BACKWARD 返回 OP-WORK01
3. OP-ARM01 提供新纸箱
```

`OP-BUFFER_BEFORE_WORK` 不参与上述优先级判断。

### 4.3 尾单缓存

当当前工单只需要纸箱的一部分时：

1. WES 按定量数量和已处理数量计算 `remaining_qty`。
2. 第一种盖型的尾料纸箱推入 `OP-BUFFER01`。
3. 另一种盖型的尾料纸箱保留在 `OP-WORK01`。
4. 两个位置最多各保存一箱。
5. 纸箱进入 `OP-BUFFER01` 或保留在 `OP-WORK01` 后，WES 保存纸箱条码、箱号、盖型、余量和来源工单。

### 4.4 缓存纸箱返回工作位

`OP-BUFFER01 → OP-WORK01` 使用 `MOVE_BACKWARD`。ECS 按以下顺序上报：

```text
MOVE_BACKWARD Result
CARTON_ARRIVED(location=OP-WORK01)
```

WES 使用 `carton_id` 和 `barcode` 校验到达的纸箱，校验通过后才恢复该箱的 `remaining_qty` 并继续下发载板需求。

### 4.5 新纸箱

没有可用缓存纸箱，或缓存纸箱不足以满足盖型缺口时，WES 让 `OP-ARM01` 从对应盖型来源位取箱。新箱必须经过：

```text
PICK_AND_PUT
→ SCAN_COMPLETED
→ WMS 箱码校验 ALLOW
→ OPEN_CARTON 原命令 SUCCESS，整箱出库
→ CARTON_ARRIVED(location=OP-WORK01)
```

## 5. 正常流程

### 5.1 工单启动

1. WMS 向 WES 提交包含上下盖总数量的开箱任务。
2. WES 创建任务并保存 `upper_qty`、`lower_qty`。
3. WES 核对退箱确认设备 `NG_BUFFER` 绑定，再查询 `OP-WORK01` 和 `OP-BUFFER01` 的纸箱状态。
4. WES 选择工作位纸箱，或者请求缓存纸箱通过 `MOVE_BACKWARD` 返回工作位。
5. 两个位置都没有可用纸箱时，WES 根据盖型剩余需求选择补箱对象。

### 5.2 缓存纸箱处理

1. WES 计算当前纸箱的 `planned_qty`。
2. WES 向 ECS（开箱机）发送载板需求，包含纸箱、盖型和数量。
3. ECS（开箱机）将载板需求转交 ECS（BUFFER）。
4. Buffer 侧完成载板准备和人工转移。
5. `CARTON_LOAD_REQUEST` 成功 Result 入账后，WES 按 `planned_qty` 更新 `processed_qty`
   和纸箱 `available_pcs`。Result 之前不得扣减数量。
6. 当前盖型仍有缺口时，继续使用当前纸箱或选择下一个缓存纸箱。

### 5.3 新纸箱处理

1. WES 向 `OP-ARM01` 下发 `PICK_AND_PUT`。
2. ECS 返回命令 ACK，后续返回原命令 Result。
3. `OP-STATION_SCAN1` 上报 `SCAN_COMPLETED`。
4. WES 通过 `carton.validate` 请求箱码校验。ALLOW 只授权开箱。
5. WES 保存 WMS 核准的箱号、条码、盖型和整箱可用量 `available_pcs`。
6. WES 向 `OP-ARM02` 下发 `OPEN_CARTON`。
7. WES 核验原 `OPEN_CARTON` 的成功 Result 后立即记整箱出库。ACK、失败、未知或待核对结果不能触发出库。
8. ECS 上报 `CARTON_ARRIVED(location=OP-WORK01)`。
9. WES 校验到达条码和盖型。
10. WES 向 ECS（开箱机）发送本纸箱载板需求。
11. ECS（开箱机）转交 ECS（BUFFER）。
12. WES 在原取料命令成功后更新当前盖型和纸箱余量，无需人工放料确认。

#### 单箱出库与工单供料

出库依据为原开箱命令和已应用的成功 Result。WES 在开箱动作上保存原结果标识和整箱数量，
不等待到箱、载板、取料、人工确认或工单汇总。例：上盖箱 22 片，本单计划取 5 片，
开箱即出库 22 片，取料成功后本单累计 5 片，工作位或缓存位余 17 片。
后续工单使用这 17 片时不再出库。取料失败或迟到冲突须核对实物，不自动撤销出库。

联调采用可选的 `opening_machine.carton.opened@v1`（WES → WMS，facts），发送
`task_id`、`product_code`、`carton_id`、`cover_type`、原开箱 `command_code` 和整箱
`outbound_qty`。启用时与出库记录同事务登记发送，重试沿用同一 `operation_id`。
RECORDED 或 DUPLICATE 表示接收成功。传输延迟不改变出库时点，也不阻塞取料。
工作线参数 `report_carton_opened` 默认关闭，创建开箱命令时固定。现场启用前须与 WMS
确认接口和唯一记账渠道，避免重复记账。旧命令未声明该选项时不自动补发。

### 5.4 工单完成

上下盖数量均达到 WMS 目标，且不存在未处理的设备异常时：

1. WES 向 WMS 发送工单供料汇总。
2. WMS 返回汇总接收结果。
3. WMS 发送工单完成通知。
4. WES 关闭任务并保留所有纸箱历史和余料记录。

## 6. 正式接口时序

```mermaid
sequenceDiagram
    autonumber

    participant WMS as WMS
    participant WES as WES
    participant ECSM as ECS-开箱机
    participant ECSB as ECS-BUFFER

    WMS->>WES: task.submit<br/>task_id、upper_qty、lower_qty、task_version
    WES-->>WMS: task.submit ACK<br/>accepted、task_id
    WES->>WES: 创建任务并保存上下盖剩余数量
    WES->>WES: 查询 OP-WORK01、OP-BUFFER01

    alt OP-WORK01 有可用纸箱
        WES->>WES: 选择工作位纸箱<br/>location=OP-WORK01
    else OP-WORK01 为空且 OP-BUFFER01 有纸箱
        WES->>ECSM: POST /api/v1/device/command<br/>MOVE_BACKWARD<br/>source=OP-BUFFER01
        ECSM-->>WES: HTTP 200 ACK
        ECSM-->>WES: POST /api/v1/callback/result<br/>result=SUCCESS
        ECSM-->>WES: POST /api/v1/callback/event<br/>CARTON_ARRIVED<br/>location=OP-WORK01、carton_id、barcode
        WES-->>ECSM: 事件 ACK 200
        WES->>WES: 校验条码并更新纸箱位置
    else 没有缓存纸箱
        WES->>WES: 选择需要补充的盖型
    end

    loop 上盖或下盖仍有剩余需求
        alt 当前纸箱可继续处理
            WES->>WES: 计算 planned_qty 和 max_get_layers
            WES->>ECSM: CARTON_LOAD_REQUEST<br/>task_id、carton_id、product_code、cover_type、planned_qty、max_get_layers、source_command_code
            ECSM-->>WES: CARTON_LOAD_REQUEST ACK
            ECSM->>ECSB: 转交载板需求<br/>cover_type、planned_qty、max_get_layers
            ECSB-->>ECSM: 载板需求 ACK
            ECSM-->>WES: CARTON_LOAD_REQUEST Result<br/>command_code、result
            WES->>WES: 成功后扣减 available_pcs 并更新 processed_qty
        else 需要新纸箱
            WES->>ECSM: PICK_AND_PUT<br/>device_code=OP-ARM01<br/>source.bin_type、source.cover_type、target=STATION_INPUT01
            ECSM-->>WES: HTTP 200 ACK
            ECSM-->>WES: PICK_AND_PUT Result<br/>result、error_detail（沿现有空结果合同）
            ECSM-->>WES: SCAN_COMPLETED<br/>device_code=OP-STATION_SCAN1<br/>barcode、source_command_code
            WES-->>ECSM: 事件 ACK 200

            WES->>WMS: carton.validate<br/>task_id、barcode、carton_id（候选）、expected_cover_type

            alt WMS 允许开箱
                WMS-->>WES: carton.validate Result<br/>decision=ALLOW、carton_id、available_pcs、product_code、cover_type
                WES->>ECSM: OPEN_CARTON<br/>device_code=OP-ARM02<br/>carton_id、cover_type、max_get_layers、source_command_code
                ECSM-->>WES: HTTP 200 ACK
                ECSM-->>WES: OPEN_CARTON Result<br/>result、finish_time、error_detail
                alt 原开箱命令成功且无冲突
                    WES->>WES: 记录整箱出库，不等待人工放料
                    opt 已启用开箱出库通知
                        WES-)WMS: carton.opened 原开箱命令号、箱号、整箱数量
                    end
                    ECSM-->>WES: CARTON_ARRIVED<br/>location=OP-WORK01、carton_id、barcode、cover_type
                    WES-->>ECSM: 事件 ACK 200
                    WES->>WES: 校验到达纸箱并更新状态
                else 失败、未知或冲突
                    WES->>WES: 等待原结果或核对，不记出库
                end
            else WMS 拒绝开箱
                WMS-->>WES: carton.validate Result<br/>decision=REJECT、reason_code
                Note over WES,ECSM: NG 转发接口待确认，当前保留拒绝记录
                ECSM-->>WES: REJECTED_CARTON_REMOVED（原 ARM01 命令号）
                Note over WES: 移除事件可先到。原校验明确拒绝且移除已确认后才允许重新供箱和校验。
                Note over WES: 若原箱已登记开箱或取料，迟到移除触发人工核对，保留原命令并暂停后续调度。
                WES->>WES: 保留任务缺口并进入异常处理
            end
        end

        opt 当前纸箱余量大于当前工单需求
            WES->>WES: 计算 remaining_qty
            alt 第一种盖型进入 OP-BUFFER01
                ECSM-->>WES: CARTON_ARRIVED<br/>location=OP-BUFFER01<br/>carton_id、barcode、cover_type、buffer_no
                WES-->>ECSM: 事件 ACK 200
                WES->>WES: 保存 CACHED 状态和缓存位置
            else 另一种盖型保留 OP-WORK01
                WES->>WES: 保存 AVAILABLE_REMAINING 状态和工作位
            end
        end

        WES->>WES: 重新计算上下盖剩余数量
    end

    WES->>WMS: task.supply_report<br/>execution_target_sets、upper、lower
    WMS-->>WES: task.supply_report Result<br/>RECORDED 或 DUPLICATE
    WMS->>WES: task.completed<br/>task_id、product_code、supply_report_operation_id
    WES-->>WMS: task.completed 首次接收 202
    WES->>WES: 任务状态=COMPLETED，保留工作线
    WES->>ECSM: TASK_COMPLETED
    ECSM-->>WES: 原命令成功 Result
    WES->>WES: 释放工作线
```

## 7. 数据状态

以下为业务阶段示意。实际工单状态为 QUEUED、STARTING、STARTED、COMPLETED、CANCELLED。等待和在途阶段由 wait_reason、pending 和原动作表示。纸箱实际状态为 RESERVED、AT_WORK、CACHED、CONSUMED 及历史 AVAILABLE。当前协议配置、验签及剩余设备确认项见[联调说明](../../testing/opening-machine-mock.md)。

### 7.1 任务状态

```text
QUEUED
→ STARTED
→ PROCESSING_CACHE
→ WAITING_CARTON
→ SCANNED
→ OUTBOUND_CONFIRMED
→ OPENING
→ AT_WORK
→ PROCESSING
→ REPORTING
→ COMPLETED
```

异常时进入 `WAITING_EXCEPTION`，原任务数量和纸箱身份保留。

### 7.2 纸箱状态

```text
PLANNED
→ SUPPLIED
→ SCANNED
→ OUTBOUND_CONFIRMED
→ OPENING
→ OPENED
→ AT_WORK
```

缓存纸箱：

```text
AT_WORK
→ CACHED
location=OP-BUFFER01
```

缓存纸箱恢复：

```text
CACHED
→ CACHE_MOVE_PENDING
→ CACHE_MOVE_SUCCEEDED
→ AT_WORK
location=OP-WORK01
```

纸箱处理完成：

```text
AT_WORK
→ DEPLETED
```

### 7.3 数量字段

| 字段 | 来源 | 含义 |
| --- | --- | --- |
| `upper_qty` | WMS | 上盖工单总数量 |
| `lower_qty` | WMS | 下盖工单总数量 |
| `planned_qty` | WES | 当前纸箱本次计划处理数量，Result 成功后一次性结算 |
| `processed_qty` | WES | 当前纸箱已纳入结算的数量 |
| `remaining_qty` | WES | 当前盖型工单尚未完成的数量 |
| `max_get_layers` | WES → ECS | Buffer 需要准备的载板数量 |
| `actual_qty` | — | 不作为计划扣量依据。若回传，取箱须为 1，取料须与 planned_qty 一致，否则等待核对 |

数量关系：

```text
remaining_qty = cover_target_qty - cover_processed_qty
```

纸箱库存扣减规则如下。

```text
carton.available_pcs_after = carton.available_pcs_before - request.planned_qty
cover.processed_qty_after = cover.processed_qty_before + request.planned_qty
```

当上盖已经完成且纸箱仍有余量时，任务等待人工将该纸箱从 `OP-WORK01` 推入
`OP-BUFFER01`。收到 `CARTON_ARRIVED(location=OP-BUFFER01)` 后，纸箱状态变为
`CACHED`，下一工单可通过 `MOVE_BACKWARD` 恢复。下盖作为第二种盖型的尾料时保留在
`OP-WORK01`。`CARTON_LOAD_REQUEST` 失败或没有 Result 时不扣减数量。

## 8. 事件和幂等要求

### 8.1 `CARTON_ARRIVED`

WES 必须按以下字段处理到位事件：

```text
device_code
 event_type
 timestamp
location
carton_id
barcode
cover_type
source_command_code
buffer_no（location=OP-BUFFER01 时提供）
```

`CARTON_ARRIVED` 的业务身份由事件原始身份和纸箱业务键共同保护。重复事件只能确认原状态，不得重复创建纸箱或重复扣减数量。

### 8.2 `MOVE_BACKWARD`

WES 下发时保存：

```text
command_code
carton_id
source_location=OP-BUFFER01
target_location=OP-WORK01
```

收到 Result 后，WES 仍需等待对应的 `CARTON_ARRIVED(location=OP-WORK01)`，才能把纸箱状态改为 `AT_WORK`。

### 8.3 重复和迟到消息

- 重复 `SCAN_COMPLETED` 不得重复请求箱码校验。重复开箱成功回执不得重复记出库。
- 重复 `OPEN_CARTON Result` 不得重复创建人工纸箱任务。
- 重复 `CARTON_ARRIVED` 不得重复改变 `remaining_qty`。
- 迟到的缓存到位事件必须按 `carton_id` 和 `barcode` 匹配原缓存记录。
- 未匹配到纸箱的到位事件进入异常记录，不得按位置直接占用工单。

## 9. 需要设备方和 WMS 最终确认的项目

1. WMS 工单接口的正式 operation 名称和字段。
2. `planned_qty` 的单位是否固定为片数。
3. `max_get_layers` 的单位是否为载板数量，以及 `planned_qty` 到 `max_get_layers` 的换算规则。
4. `CARTON_LOAD_REQUEST` 当前已在 WES 侧声明为正式命令，设备方仍需确认是否直接复用
   `OPEN_CARTON.max_get_layers` 的寄存器握手。
5. 旧 ECS 不支持独立取料命令时暂停自动调度，禁止再次发送 OPEN_CARTON。设备方仍需确认独立业务 Result。
6. 人工不记录数量时，当前实现采用 `CARTON_LOAD_REQUEST Result=SUCCESS` 作为计划结算依据。历史取料、余箱及汇总恢复同样核对原命令类型和回传数量。旧版回退的开箱成功不能证明取料完成。跨单复用工作位或缓存位余箱时，按箱号逐笔核验构成余额的取料结算。即使工作位来源为空或仍指向原输入也须核验。任何一笔出现冲突均暂停复用。无取料历史的初始箱可按原流程使用。
   若现场要求以 Buffer ECS 的独立完成事实结算，需要增加对应 Result 或事件。
7. `OP-WORK01` 和 `OP-BUFFER01` 同时有余箱时，哪一种盖型进入 `OP-BUFFER01`。当前规则采用“第一种盖型进入缓存，另一种盖型留在工作位”。
8. `OP-BUFFER01` 已占用时，尾单是否暂停缓存动作并等待下一工单消费。
9. `CARTON_ARRIVED(location=OP-BUFFER_BEFORE_WORK)` 是否仅由 ECS 内部消费，WES 是否仍需接收并返回通用 ACK。
10. 工单完成后是否必须通过 `TASK_COMPLETED` 触发 Buffer 补板，及该指令的正式执行设备编码。

## 10. 非目标

- 不恢复 ARM03、ARM04 或其旧命令。
- 不建立 WES 到 ECS（BUFFER）的直接业务接口。
- 不在 WES 中增加人工逐层录入、人工数量录入或人工载板选择页面。
- 不把 `OP-BUFFER_BEFORE_WORK` 作为 WES 业务缓存位置。
- 不通过伪造 ECS Result 代替现场人工事实。
- 不在本 SPEC 中描述 PLC 寄存器内部时序和设备内部动作。
