# 开箱机人工工位与缓存纸箱业务流程 SPEC

**状态**　人工工位按[已确认的 ECS v1.19 说明书](../../integrations/开箱机ECS%20API接口调用说明书.md)执行。开箱成功即出库，无需人工放料确认。

**范围**　新箱供料、人工工位、余箱调度和 WES 与 ECS 的接口。

## ECS v1.19 合同

以下是当前 WES 实现和本地 ECS MOCK 的唯一主合同。现场联调必须按这些字段和业务事实返回，ACK 或 HTTP 200 不能替代 Result 或事件。

- `OPEN_CARTON` 由 `ARM02` 执行。`SUCCESS` 立即确认整箱出库，WMS 不再等待人工逐片放料确认。Result 可为空对象，失败必须携带 `error_detail`。
- 正式命令仅有 `PICK_AND_PUT`、`OPEN_CARTON`、`MOVE_BACKWARD`、`TASK_COMPLETED`。`EXCEPTION_NOTIFY` 为默认关闭的可选扩展。NG 单独按决策报文转发。
- `CARTON_ARRIVED` 工作位为 `OP-WORK01`，缓存位为 `OP-BUFFER01`，缓存编号 `buffer_no` 为 1～4。
- `TASK_COMPLETED` 由配置的 `COMPLETION` 或 `REMAINING_BUFFER` 设备接收。按现有 ECS 合同，`SUCCESS` Result 即确认收尾成功并释放工作线，Result 可为空对象。WES 不扩展 `ready_for_next_task` 更正语义，未知扩展字段不改变收尾结果。
- 上述命令和事件均保留原 `command_code`、`source_command_code` 及回调幂等身份。重复回调只能重放原结果，不能重复出库、扣减或释放工作线。

## 1. 背景与目标

现场移除 ARM03、ARM04，由人工完成开箱后的物料转移。WMS 仍按上盖、下盖分别下发工单总数量。WES 负责工单数量、纸箱身份、纸箱剩余数量、缓存位置和设备交互。人工不在 WES 中录入逐层数量、载板编号或人工完成记录。

本 SPEC 的目标是定义以下闭环：

- 按 WMS 的上盖、下盖总数量组织开箱任务。
- 新工单优先消耗已有纸箱余料。
- 业务上只管理 `OP-WORK01` 和 `OP-BUFFER01` 两个纸箱位置。
- `OP-BUFFER_BEFORE_WORK` 作为滚筒线内部过渡位置，不参与 WES 的缓存调度。
- WES 南向仅通过 ECS 交互，载板需求随开箱命令发送。
- ARM01 提供对应盖型纸箱，SCAN1 提供箱码事件，ARM02 执行开箱。
- 纸箱到达业务位置时，ECS 上报 `CARTON_ARRIVED`，WES 使用条码和箱号绑定纸箱。
- 新箱扫码复用现有已注册的 `SCAN_COMPLETED` ECS 事件合同。现场 `OP-STATION_SCAN1` 绑定独立的 `CARTON_SCAN` 角色，新供箱不接受 ARM02 代报。仅有旧版供箱请求证据的在途动作兼容同线 ARM02 的原扫码回调。
- 尾单允许保留纸箱余料。第一种盖型的余料进入 `OP-BUFFER01`，另一种盖型的余料保留在 `OP-WORK01`。

## 2. 参与方与边界

| 参与方 | 负责事项 |
| --- | --- |
| WMS | 下发工单总数量，校验箱码，按开箱成功记整箱出库，接收工单供料汇总并发送完成通知 |
| WES | 任务调度、缓存优先级、纸箱数量计算、设备命令、事件处理、箱和工单状态 |
| ECS | 执行供箱、开箱、余箱回位与收尾，接收 NG 决策，上报事件和命令结果 |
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
| `available_pcs` | 纸箱当前可用数量 |
| `max_get_layers` | `OPEN_CARTON` 载板数量，按 `ceil(planned_qty / pcs_per_board)` 计算 |

`planned_qty` 仅供 WES 结算使用，不下发给 ECS。每板片数按工作线配置。

## 4. 业务规则

### 4.1 工单数量

WMS 分别提供上盖和下盖总数量。WES 分别维护：

```text
upper_remaining_qty = upper_qty - upper_processed_qty
lower_remaining_qty = lower_qty - lower_processed_qty
```

以 WMS 下发的准确片数为目标。仅载板数向上取整。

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

1. WES 按定量数量和已处理数量计算 `available_pcs`。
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

回位成功 Result 与匹配的工作位到箱事件齐备后，WES 校验原供箱命令、箱号和条码，按本次计划扣减余箱数量。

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
3. WES 按当前路由查询 ECS Status，核对整线设备绑定和所需能力。缺失时保持 `QUEUED`，恢复后重试。通过后核查工作位和缓存位余箱。
4. WES 选择工作位纸箱，或者请求缓存纸箱通过 `MOVE_BACKWARD` 返回工作位。
5. 两个位置都没有可用纸箱时，WES 根据盖型剩余需求选择补箱对象。

### 5.2 缓存纸箱处理

1. WES 取当前盖型缺口与纸箱可用量的较小值作为 `planned_qty`。
2. 工作位余箱直接复用，缓存余箱须先完成 第 4.4 节 的回位校验。
3. 按计划数量更新盖型累计与纸箱余额。保留原 `PICK_AND_PUT.command_code`，不重复开箱或记整箱出库。
4. 仍有缺口时按优先级选择下一箱。

### 5.3 新纸箱处理

1. WES 向 `OP-ARM01` 下发 `PICK_AND_PUT`。
2. ECS 返回命令 ACK，后续返回原命令 Result。
3. `OP-STATION_SCAN1` 上报 `SCAN_COMPLETED`。
4. WES 通过 `carton.validate` 请求箱码校验。ALLOW 只授权开箱。
5. WES 保存 WMS 核准的箱号、条码、盖型和整箱可用量 `available_pcs`。
6. 向 `OP-ARM02` 下发 `OPEN_CARTON`，携带 `max_get_layers` 与原供箱命令号。
7. 原开箱成功 Result 应用后记整箱出库，按本次计划数量结算一次。ACK、失败、未知或待核对结果不能触发出库。
8. ECS 上报工作位到箱事件。WES 核对条码、箱号、盖型和来源，不重复扣量。

#### 单箱出库与工单供料

出库依据为原开箱命令和已应用的成功 Result。WES 在开箱动作上保存原结果标识和整箱数量，
无需人工放料确认。上盖箱 Q16，本单用 5 片，开箱成功记整箱出库 16 片，本单累计 5 片，余 11 片。
后续工单复用这 11 片时不再出库。迟到冲突须核对实物。

联调采用可选的 `opening_machine.carton.opened@v1`（WES → WMS，facts），发送
`task_id`、`product_code`、`carton_id`、`cover_type`、原开箱 `command_code` 和整箱
`outbound_qty`。启用时与出库记录同事务登记发送，重试沿用同一 `operation_id`。
RECORDED 或 DUPLICATE 表示接收成功。传输延迟不改变出库时点，也不阻塞取料。
工作线参数 `report_carton_opened` 默认关闭，创建开箱命令时固定。现场启用前须与 WMS
确认接口和唯一记账渠道，避免重复记账。旧命令未声明该选项时不自动补发。

### 5.4 工单完成

上下盖数量均达到 WMS 目标，且不存在未处理的设备异常时：

1. WES 发送 `opening_machine.task.supply_report@v1`。`upper` 和 `lower` 各自只接受三个非负整数字段，满足 `drawn_pcs = success_pcs + ng_pcs`，各盖型取用量须与本单累计一致。
2. 汇总收到 `RECORDED` 或 `DUPLICATE` 后，WMS 以原汇总标识通知完成。
3. WES 标记任务完成，保留工作线，直至原 `TASK_COMPLETED` 成功 Result 已应用。

## 6. 正式接口时序

```mermaid
sequenceDiagram
    autonumber

    participant WMS as WMS
    participant WES as WES
    participant ECSM as ECS-开箱机


    WMS->>WES: task.submit<br/>task_id、upper_qty、lower_qty、task_version
    WES-->>WMS: task.submit ACK<br/>accepted、task_id
    WES->>WES: 创建任务并保存上下盖剩余数量
    WES->>ECSM: GET /api/v1/device/status
    ECSM-->>WES: 绑定设备、命令和事件能力
    WES->>WES: 能力齐备后检查工作位和缓存位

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
            WES->>WES: 按本单缺口与工作位余量结算，不重复开箱
        else 需要新纸箱
            WES->>ECSM: PICK_AND_PUT<br/>device_code=OP-ARM01<br/>source.bin_type、source.cover_type、target=STATION_INPUT01
            ECSM-->>WES: HTTP 200 ACK
            ECSM-->>WES: PICK_AND_PUT Result<br/>result、error_detail（沿现有空结果合同）
            ECSM-->>WES: SCAN_COMPLETED<br/>device_code=OP-STATION_SCAN1<br/>barcode、source_command_code
            WES-->>ECSM: 事件 ACK 200

            WES->>WMS: carton.validate<br/>task_id、barcode、carton_id（候选）、expected_cover_type

            alt WMS 允许开箱
                WMS-->>WES: carton.validate Result<br/>decision=ALLOW、carton_id、available_pcs、product_code、cover_type
                WES->>ECSM: OPEN_CARTON<br/>device_code=OP-ARM02<br/>task_id、carton_id、product_code、cover_type、max_get_layers、source_command_code
                ECSM-->>WES: HTTP 200 ACK
                ECSM-->>WES: OPEN_CARTON Result<br/>result、finish_time、error_detail
                alt 原开箱命令成功且无冲突
                    WES->>WES: 记录整箱出库，按计划片数结算一次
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
                WES->>ECSM: source_command_code、decision=NG
                ECSM-->>WES: NG ACK
                ECSM-->>WES: REJECTED_CARTON_REMOVED（原 ARM01 命令号）
                Note over WES: 移除可先到。拒绝、NG ACK 和移除齐备后重新供箱。已开箱后迟到的移除需人工核对。
            end
        end

        opt 当前纸箱余量大于当前工单需求
            WES->>WES: 核对 available_pcs
            alt 第一种盖型进入 OP-BUFFER01
                ECSM-->>WES: CARTON_ARRIVED<br/>location=OP-BUFFER01<br/>carton_id、barcode、cover_type、buffer_no
                WES-->>ECSM: 事件 ACK 200
                WES->>WES: 保存 CACHED 状态和缓存位置
            else 另一种盖型保留 OP-WORK01
                WES->>WES: 保存 AT_WORK 状态和工作位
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

### 7.1 任务状态

`QUEUED → STARTING → STARTED → COMPLETED`。取消状态为 `CANCELLED`。等待原因和待处理工作分别记录在 `wait_reason` 和 `pending`。

### 7.2 纸箱状态

新箱预留为 `RESERVED`，工作位为 `AT_WORK`，缓存位为 `CACHED`，耗尽为 `CONSUMED`。回位期间须保留原箱身份，回位条件齐备后才可复用。

### 7.3 数量字段

| 字段 | 来源 | 含义 |
| --- | --- | --- |
| `upper_qty` | WMS | 上盖工单总数量 |
| `lower_qty` | WMS | 下盖工单总数量 |
| `planned_qty` | WES | 本次计划片数，仅用于内部结算 |
| `processed_qty` | WES | 当前盖型累计结算量 |
| `remaining_qty` | WES | 当前盖型工单尚未完成的数量 |
| `max_get_layers` | WES → ECS | 载板需求数量 |

数量关系：

```text
remaining_qty = cover_target_qty - cover_processed_qty
```

纸箱库存扣减规则如下。

```text
carton.available_pcs_after = carton.available_pcs_before - planned_qty
cover.processed_qty_after = cover.processed_qty_before + planned_qty
```

当上盖已经完成且纸箱仍有余量时，任务等待人工将该纸箱从 `OP-WORK01` 推入
`OP-BUFFER01`。收到 `CARTON_ARRIVED(location=OP-BUFFER01)` 后，纸箱状态变为
`CACHED`，下一工单可通过 `MOVE_BACKWARD` 恢复。下盖作为第二种盖型的尾料时保留在
`OP-WORK01`。缺少开箱成功依据时不得结算新箱。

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

`MOVE_BACKWARD` 只发送 `params.source`，其中 `location_id=OP-BUFFER01`、`location_type=WORK_PLATFORM`，省略 `target`。WES 内部保存命令号和纸箱关联。

收到 Result 后，WES 仍需等待对应的 `CARTON_ARRIVED(location=OP-WORK01)`，才能把纸箱状态改为 `AT_WORK`。

### 8.3 重复和迟到消息

- 重复 `SCAN_COMPLETED` 不得重复请求箱码校验。重复开箱成功回执不得重复记出库。
- 重复 `OPEN_CARTON Result` 不得重复创建人工纸箱任务。
- 重复 `CARTON_ARRIVED` 不得重复改变 `available_pcs`。
- 迟到的缓存到位事件必须按 `carton_id` 和 `barcode` 匹配原缓存记录。
- 未匹配到纸箱的到位事件进入异常记录，不得按位置直接占用工单。

## 9. 现场启用检查

1. 核对 [ECS Status](http://10.24.209.31:8080/api/v1/device/status) 返回的绑定设备、命令和事件。配置的收尾设备必须声明 `TASK_COMPLETED`，不能根据名称推断能力。
2. 按设备配置签名身份。拒绝错误签名、过期时间戳和重复签名头。
3. 按[联调说明](../../testing/opening-machine-mock.md)核对每板片数和扩展开关。发送前仍须确认目标设备在线、空闲且支持当前命令。

## 10. 非目标

- 不恢复 ARM03、ARM04 或其旧命令。
- 不建立 WES 到 ECS（BUFFER）的直接业务接口。
- 不在 WES 中增加人工逐层录入、人工数量录入或人工载板选择页面。
- 不把 `OP-BUFFER_BEFORE_WORK` 作为 WES 业务缓存位置。
- 不通过伪造 ECS Result 代替现场人工事实。
- 不在本 SPEC 中描述 PLC 寄存器内部时序和设备内部动作。
