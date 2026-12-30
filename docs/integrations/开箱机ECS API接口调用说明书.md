# 开箱机 ECS API 接口调用说明书

> **文档版本**: v1.19
> **最后更新**: 2026-12-22
> **适用系统**: P9.ECS.BreakBox（开箱机 ECS）
> **接口依据**: `opening-machine-api.md`、PLC 寄存器规划《开箱机 PLC寄存器规划 D区域 -20261015 V0.4.csv》及 2026-12-22 变更要求。
> **设备编码**: 统一带 `OP-` 前缀；料箱工位位置编码（`location`）也按新协议使用 `OP-` 前缀。

## 目录

- [1. 概述](#1-概述)
- [2. 设备状态查询](#2-设备状态查询)
- [3. 指令下发（WES → ECS）](#3-指令下发wes--ecs)
- [4. 事件推送（ECS → WES）](#4-事件推送ecs--wes)
- [5. 任务结果回传（ECS → WES）](#5-任务结果回传ecs--wes)
- [6. 任务取消](#6-任务取消)
- [7. AGV 门禁与库位货架状态](#7-agv-门禁与库位货架状态)
- [8. 幂等、恢复与 ACK](#8-幂等恢复与-ack)
- [9. PLC 寄存器映射（附录）](#9-plc-寄存器映射附录)
- [10. 枚举值](#10-枚举值)
- [11. 版本历史](#11-版本历史)

---

## 1. 概述

开箱机 ECS 接收 WES 指令并下发给 PLC 执行，向 WES 回传事件与 Result：

- `POST /api/v1/device/command`：WES 下发指令。
- `POST /api/v1/callback/event`：ECS 上报事件。
- `POST /api/v1/callback/result`：ECS 回传原指令 Result。
- `POST /api/v1/command/cancel`：取消指令。
- `POST /door/accessReq`、`/door/accessFinish`：AGV 门禁。
- `POST /ecs/binStatus`：库位货架状态推送。

**v1.18 变更要点**：

1. 取消 ARM03、ARM04 及相关事件（`GET_COMPLETED` / `GET_FAILED` / `PUT_COMPLETED`、`PICK_LAYER_QUOTA`）。
2. 取消扫码枪 2、扫码枪 3 及相关 `SCAN_COMPLETED` 事件（D6002/D6004、D7002/D7004 已保留）。
3. `OPEN_CARTON` 的 `params` 增加 `max_get_layers`（Buffer 机需要送的载板数量）；PLC 通过 D6022 请求，ECS 回写 D7018 产品类型、D7020 数量、D7022 应答。
4. 料箱工位改为 `OP-BUFFER_BEFORE_WORK` / `OP-WORK01` / `OP-BUFFER01`；新增 `CARTON_ARRIVED` 事件及 D6092/D6094/D6096/D6098 ↔ D7092/D7094/D7096/D7098 握手。

### 基础约定

| 项目 | 内容 |
| --- | --- |
| 协议 | HTTP/1.1 + JSON，UTF-8 |
| 时间戳 | UTC Unix 毫秒，JSON number |
| 幂等 | 指令按 `command_code`，事件按 `device_code+event_type+timestamp+data` |
| 认证 | ECS→WES 使用 app_id/app_secret HMAC-SHA256 |

---

## 2. 设备状态查询

`GET /api/v1/device/status`，可选 `?device_code=OP-ARM01`。

返回 `{ devices: [ { device, state } ] }`，状态值 0~6：`0 UNKNOWN / 1 IDLE / 2 RUNNING / 3 ERROR / 4 OFFLINE / 5 PAUSED / 6 STOPPED`。

主要设备编码：

`OP-ARM01`、`OP-ARM02`、`OP-STATION_INPUT01`、`OP-STATION_NGBUFFER1`、`OP-STATION_SCAN1`、`OP-BUFFER_BEFORE_WORK`、`OP-WORK01`、`OP-BUFFER01`、`OP-STATION_A~F`。

> ARM03、ARM04、CONVEYOR1~4、STATION_SCAN2/3、STATION_CCD、STATION_OUTPUT01、STATION_REMAININGBUFFER1 已取消。

完整响应示例（无 `device_code` 参数返回全部设备）：

```json
{
  "devices": [
    {
      "device": {
        "device_code": "OP-ARM01",
        "device_name": "上料箱机械臂",
        "device_type": "ROBOTIC_ARM",
        "role": "INPUT_ARM",
        "supported_commands": ["PICK_AND_PUT"],
        "supported_events": []
      },
      "state": {
        "device_code": "OP-ARM01",
        "mode": "AUTO",
        "status": "RUNNING",
        "is_online": true,
        "current_command_code": "CMD-20261105-0001",
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-ARM02",
        "device_name": "切割机械臂",
        "device_type": "ROBOTIC_ARM",
        "role": "CUT_ARM",
        "supported_commands": ["OPEN_CARTON"],
        "supported_events": []
      },
      "state": {
        "device_code": "OP-ARM02",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_INPUT01",
        "device_name": "上料站",
        "device_type": "STATION",
        "role": "INPUT_STATION",
        "supported_commands": [],
        "supported_events": []
      },
      "state": {
        "device_code": "OP-STATION_INPUT01",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_NGBUFFER1",
        "device_name": "NG下料缓存区",
        "device_type": "STATION",
        "role": "NG_BUFFER",
        "supported_commands": [],
        "supported_events": ["REJECTED_CARTON_REMOVED"]
      },
      "state": {
        "device_code": "OP-STATION_NGBUFFER1",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_SCAN1",
        "device_name": "料箱扫码站",
        "device_type": "STATION",
        "role": "SCAN_STATION",
        "supported_commands": [],
        "supported_events": ["SCAN_COMPLETED"]
      },
      "state": {
        "device_code": "OP-STATION_SCAN1",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-BUFFER_BEFORE_WORK",
        "device_name": "工作位前缓存位",
        "device_type": "STATION",
        "role": "BUFFER_BEFORE_WORK",
        "supported_commands": [],
        "supported_events": ["CARTON_ARRIVED"]
      },
      "state": {
        "device_code": "OP-BUFFER_BEFORE_WORK",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-WORK01",
        "device_name": "工作位",
        "device_type": "STATION",
        "role": "WORK",
        "supported_commands": [],
        "supported_events": ["CARTON_ARRIVED"]
      },
      "state": {
        "device_code": "OP-WORK01",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-BUFFER01",
        "device_name": "余料缓存位",
        "device_type": "STATION",
        "role": "REMAINING_BUFFER",
        "supported_commands": ["MOVE_BACKWARD"],
        "supported_events": ["CARTON_ARRIVED"]
      },
      "state": {
        "device_code": "OP-BUFFER01",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_A",
        "device_name": "A区AGV放料架",
        "device_type": "STATION",
        "role": "AGV_IN",
        "supported_commands": [],
        "supported_events": ["PALLETS_EMPTY"]
      },
      "state": {
        "device_code": "OP-STATION_A",
        "mode": "AUTO",
        "status": "RUNNING",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_B",
        "device_name": "B区AGV放料架",
        "device_type": "STATION",
        "role": "AGV_IN",
        "supported_commands": [],
        "supported_events": ["PALLETS_EMPTY"]
      },
      "state": {
        "device_code": "OP-STATION_B",
        "mode": "AUTO",
        "status": "RUNNING",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_C",
        "device_name": "C区AGV取料架",
        "device_type": "STATION",
        "role": "AGV_OUT",
        "supported_commands": [],
        "supported_events": ["PALLETS_FULL"]
      },
      "state": {
        "device_code": "OP-STATION_C",
        "mode": "AUTO",
        "status": "RUNNING",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_D",
        "device_name": "D区AGV取料架",
        "device_type": "STATION",
        "role": "AGV_OUT",
        "supported_commands": [],
        "supported_events": ["PALLETS_FULL"]
      },
      "state": {
        "device_code": "OP-STATION_D",
        "mode": "AUTO",
        "status": "RUNNING",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_E",
        "device_name": "E区废料架",
        "device_type": "STATION",
        "role": "AGV_OUT",
        "supported_commands": [],
        "supported_events": ["WASTE_FULL"]
      },
      "state": {
        "device_code": "OP-STATION_E",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    },
    {
      "device": {
        "device_code": "OP-STATION_F",
        "device_name": "F区废料架",
        "device_type": "STATION",
        "role": "AGV_OUT",
        "supported_commands": [],
        "supported_events": ["WASTE_FULL"]
      },
      "state": {
        "device_code": "OP-STATION_F",
        "mode": "AUTO",
        "status": "IDLE",
        "is_online": true,
        "current_command_code": null,
        "scenario": "success",
        "updated_at": 1793836800000
      }
    }
  ]
}
```

---

## 3. 指令下发（WES → ECS）

### 3.1 公共信封与 ACK

```json
{
  "device_code": "OP-ARM01",
  "command_code": "CMD-20261105-0001",
  "task_type": "PICK_AND_PUT",
  "priority": 1,
  "timeout": 30000,
  "timestamp": 1793836801000,
  "params": {}
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `device_code` | string | 是 | 执行设备编码 |
| `command_code` | string | 是 | 原命令号，全局唯一 |
| `task_type` | string | 是 | 动作类型 |
| `priority` | integer | 是 | 1~10 |
| `timeout` | integer | 是 | 期望时间（毫秒），发送时冻结 |
| `timestamp` | integer | 是 | UTC Unix 毫秒 |
| `params` | object | 是 | 业务参数 |

成功 ACK：

```json
{ "code": 200, "message": "ACK" }
```

### 3.2 ARM01 取箱（PICK_AND_PUT）

```json
{
  "device_code": "OP-ARM01",
  "command_code": "CMD-20261105-0001",
  "task_type": "PICK_AND_PUT",
  "priority": 1,
  "timeout": 30000,
  "timestamp": 1793836801000,
  "params": {
    "start_operation_id": "01a1ac65-aef7-7b60-8c7b-87df787d9b05",
    "source": {
      "location_id": "STATION_A",
      "location_type": "BIN",
      "bin_type": "548",
      "cover_type": "UPPER"
    },
    "target": {
      "location_id": "STATION_INPUT01",
      "location_type": "BIN"
    }
  }
}
```

下盖取箱：

```json
{
  "location_id": "STATION_B",
  "location_type": "BIN",
  "bin_type": "548",
  "cover_type": "LOWER"
}
```

| `params` 字段 | 说明 |
| --- | --- |
| `start_operation_id` | 原开工通知身份；ECS 随原取箱关联取空事件 |
| `source.location_id` | `STATION_A`（UPPER）/ `STATION_B`（LOWER） |
| `source.location_type` | `BIN` |
| `source.bin_type` | 箱型，如 `548` |
| `source.cover_type` | `UPPER` / `LOWER` |
| `source.bin_id` | 可选物理箱号 |
| `target.location_id` | `STATION_INPUT01` |

### 3.3 ARM02 开箱（OPEN_CARTON）

```json
{
  "device_code": "OP-ARM02",
  "command_code": "CMD-20261105-0002",
  "task_type": "OPEN_CARTON",
  "priority": 1,
  "timeout": 30000,
  "timestamp": 1793836805400,
  "params": {
    "task_id": "OPEN-001",
    "carton_id": "U001",
    "product_code": "548",
    "cover_type": "UPPER",
    "max_get_layers": 3,
    "source_command_code": "CMD-20261105-0001"
  }
}
```

| `params` 字段 | 说明 |
| --- | --- |
| `task_id` | 当前工单号 |
| `carton_id` | SCAN1 校验确认的箱号 |
| `product_code` / `cover_type` | 校验通过的产品及盖型 |
| `max_get_layers` | Buffer 机需要送的载板数量（如 `3`）；PLC 请求载板信息时 ECS 写入 D7020 |
| `source_command_code` | 原 ARM01 取箱指令的顶层 `command_code`；ECS 随箱保留并在 `CARTON_ARRIVED` 原样回传 |

**Buffer 机载板信息请求（寄存器握手）**：

1. PLC 置 `D6022 BufferMachine_Fixtures_Request=1`。
2. ECS 取最近一条 `OPEN_CARTON` 指令参数，写：
   - `D7018 BufferMachine_Fixtures_Type`：`1=548上盖`，`2=548下盖`（由 `cover_type` 决定，无法识别为 `0`）；
   - `D7020 BufferMachine_Fixtures_Qty`：`= max_get_layers`；
   - `D7022 BufferMachine_Fixtures_Request_ACK=1`。
3. PLC 读取完成后复位 `D6022=0`，ECS 复位 `D7022=0`。

### 3.4 料箱移位（MOVE_BACKWARD）

顶层设备 `OP-BUFFER01`，`params.source` 为料箱当前位置 `OP-BUFFER01`，`location_type=WORK_PLATFORM`，移动命令省略 `target`。开箱机仅支持 `MOVE_BACKWARD`。

```json
{
  "device_code": "OP-BUFFER01",
  "command_code": "CMD-20261105-0005",
  "task_type": "MOVE_BACKWARD",
  "priority": 1,
  "timeout": 30000,
  "timestamp": 1793836830000,
  "params": {
    "source": {
      "location_id": "OP-BUFFER01",
      "location_type": "WORK_PLATFORM"
    }
  }
}
```

| 动作 | 用途 | 完成依据 | ECS Result / 事件 |
| --- | --- | --- | --- |
| `MOVE_BACKWARD` | `OP-BUFFER01` 余料缓存位 → `OP-WORK01` 工作位（WMS 下发） | PLC 置位 `D6094 Carton_Arrived_Operator=1` | 先回传原指令 Result，再上报 `CARTON_ARRIVED`（location=`OP-WORK01`） |

> 料箱每次移位，`barcode`、`carton_id`、`cover_type`、`source_command_code` 随料箱一起移位并原样上报。

### 3.5 箱码 NG 转发

```json
{
  "source_command_code": "CMD-20261105-0001",
  "decision": "NG"
}
```

ECS/PLC 保持 ARM02 切割未放行，自动退回纸箱到入料口；人工取走后上报 `REJECTED_CARTON_REMOVED`。

### 3.6 整单完成通知（TASK_COMPLETED）

```json
{
  "device_code": "{{ECS_COMPLETION_DEVICE_CODE}}",
  "command_code": "CMD-20261105-0009",
  "task_type": "TASK_COMPLETED",
  "priority": 1,
  "timeout": 30000,
  "timestamp": 1793836921100,
  "params": {
    "task_id": "OPEN-001",
    "product_code": "548",
    "notice_operation_id": "01a1ac65-aef7-7b60-8c7b-87df787d9b04"
  }
}
```

**PLC 寄存器握手（工单完成时补空载板到弹匣）**：

| 方向 | 寄存器 | 名称 | 说明 |
| --- | --- | --- | --- |
| ECS→PLC | D7106 | `TASK_COMPLETED` | 整单完成通知 `0,1` |
| PLC→ECS | D6106 | `TASK_COMPLETED_ACK` | PLC 收到整单完成 ACK `0,1` |

流程：WMS 下发 `TASK_COMPLETED` → ECS 写 `D7106=1` → PLC 补空载板到弹匣并置 `D6106=1` → ECS 复位 `D7106=0` → PLC 复位 `D6106=0` → PLC 应用回传指令 Result。

---

## 4. 事件推送（ECS → WES）

入口：`POST /api/v1/callback/event`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `device_code` | string | 上报设备/工位编码（`OP-` 前缀） |
| `event_type` | string | 事件类型 |
| `timestamp` | integer | 首次生成时间，重发不变 |
| `data` | object | 业务字段 |

### 4.1 SCAN1 箱码扫码

```json
{
  "device_code": "OP-STATION_SCAN1",
  "event_type": "SCAN_COMPLETED",
  "timestamp": 1793836805000,
  "data": {
    "location": "OP-STATION_SCAN1",
    "barcode": "EXAMPLE-U001-RAW",
    "source_command_code": "CMD-20261105-0001"
  }
}
```

| `data` 字段 | 说明 |
| --- | --- |
| `location` | 箱码扫描工站 |
| `barcode` | 外箱条码原文 |
| `source_command_code` | 原 ARM01 供箱指令号 |

> 扫码枪 2、扫码枪 3 已取消，不再产生物料扫码事件。`D7000` 结果：`1=扫码+WMS上传OK`、`2=扫码NG`、`3=扫码OK但WMS上传NG`。

### 4.2 料箱到位（CARTON_ARRIVED）

料箱工位：

| device_code / location | 说明 | PLC 到位寄存器 | ECS 反馈寄存器 |
| --- | --- | --- | --- |
| `OP-BUFFER_BEFORE_WORK` | 工作位前缓存位（滚筒位置） | D6092 `Carton_Arrived_Before_Operator` | D7092 |
| `OP-WORK01` | 工作位（人工作业位置） | D6094 `Carton_Arrived_Operator` | D7094 |
| `OP-BUFFER01` | 余料缓存位 | D6096 `Carton_Arrived_Buffer` + D6098 编号 1~4 | D7096 / D7098 |

新箱到位示例：

```json
{
  "device_code": "OP-BUFFER_BEFORE_WORK",
  "event_type": "CARTON_ARRIVED",
  "timestamp": 1793836810000,
  "data": {
    "location": "OP-BUFFER_BEFORE_WORK",
    "carton_id": "U001",
    "cover_type": "UPPER",
    "barcode": "EXAMPLE-U001-RAW",
    "source_command_code": "CMD-20261105-0001"
  }
}
```

| `data` 字段 | 说明 |
| --- | --- |
| `location` | `OP-BUFFER_BEFORE_WORK` / `OP-WORK01` / `OP-BUFFER01` |
| `carton_id` | 校验放行的箱号 |
| `cover_type` | `UPPER` / `LOWER` |
| `barcode` | 前一位置移位过来的条码 |
| `source_command_code` | 原 ARM01 取箱指令号 |
| `buffer_no` | 仅 `OP-BUFFER01`：余料缓存位编号 1~4 |

流程：`OP-BUFFER_BEFORE_WORK` → `OP-WORK01`（之后可按 WMS 信息 `OP-WORK01` ↔ `OP-BUFFER01` 移位，每次移位 `barcode` 随料箱移位）。每次到达统一触发 `CARTON_ARRIVED`，WES 返回成功后 ECS 写对应 `D7092/D7094/D7096/D7098`，PLC 清输入后反馈位归 0。开箱机没有 `BIN_ARRIVED` 事件。

### 4.3 余料缓存位到位与 MOVE_BACKWARD 到位

`OP-WORK01 → OP-BUFFER01` 为人工推入：PLC 置 `D6096=1`、`D6098=缓存位编号(1~4)`，上报 `CARTON_ARRIVED`：

```json
{
  "device_code": "OP-BUFFER01",
  "event_type": "CARTON_ARRIVED",
  "timestamp": 1793836814000,
  "data": {
    "location": "OP-BUFFER01",
    "carton_id": "U001",
    "cover_type": "UPPER",
    "barcode": "EXAMPLE-U001-RAW",
    "source_command_code": "CMD-20261105-0001",
    "buffer_no": 1
  }
}
```

`OP-BUFFER01 → OP-WORK01` 为 WMS 向 `OP-BUFFER01` 下发 `MOVE_BACKWARD` 指令控制：

1. 料箱到位（PLC 置 D6094=1）；
2. **ECS 先向 WMS 回调原指令 Result**；
3. **ECS 再向 WMS 上报 `CARTON_ARRIVED`**（location=`OP-WORK01`，barcode 随料箱移位）；
4. WES 成功后 ECS 写 D7094=1，PLC 清输入后反馈位归 0。

`CARTON_ARRIVED` 各工位 `data` 字段相同，缓存位事件额外带 `buffer_no`（1~4）；`device_code`/`location` 为当前工位（`OP-WORK01` 或 `OP-BUFFER01`）。

### 4.4 退箱恢复（REJECTED_CARTON_REMOVED）

```json
{
  "device_code": "OP-STATION_NGBUFFER1",
  "event_type": "REJECTED_CARTON_REMOVED",
  "timestamp": 1793836808000,
  "data": {
    "location": "STATION_INPUT01",
    "source_command_code": "CMD-20261105-0001"
  }
}
```

- 首次扫码 NG 允许重试；重试仍 NG 才自动退回人工取料位置。
- 人工工位单按钮多步确认：切割废料清理 → 袋子打开 → 流转放行；本事件在人工确认取走步上报。
- **PLC 握手**：人工取走退箱按钮置 `D6108=1`；PLC 上报 `REJECTED_CARTON_REMOVED`，ECS 转发 WES 成功后写 `D7108=1`；PLC 应用将 `D7108` 回 0，等待 PLC 复位 `D6108`，再进入下一次按钮检测。

### 4.5 工位事件

```json
{
  "device_code": "OP-STATION_A",
  "event_type": "PALLETS_EMPTY",
  "timestamp": 1793836803500,
  "data": {
    "location": "STATION_A",
    "start_operation_id": "01a1ac65-aef7-7b60-8c7b-87df787d9b05"
  }
}
```

| 事件 | device_code | location |
| --- | --- | --- |
| `PALLETS_EMPTY` | `OP-STATION_A/B` | `STATION_A/B` |
| `PALLETS_FULL` | `OP-STATION_C/D` | `STATION_C/D` |
| `WASTE_FULL` | `OP-STATION_E/F` | `STATION_E/F` |

---

## 5. 任务结果回传（ECS → WES）

入口：`POST /api/v1/callback/result`

### 5.1 ARM01 取箱 Result

```json
{
  "command_code": "CMD-20261105-0001",
  "device_code": "OP-ARM01",
  "result": "SUCCESS",
  "finish_time": 1793836804000,
  "data": {
    "actual_qty": 1,
    "pick_and_put_result": "PUT_FINISHED"
  },
  "error_detail": null
}
```

缺箱且未搬箱：

```json
{
  "command_code": "CMD-20261105-0101",
  "device_code": "OP-ARM01",
  "result": "FAILED",
  "finish_time": 1793836803000,
  "data": { "actual_qty": 0 },
  "error_detail": {
    "code": "NO_AVAILABLE_CARTON",
    "msg": "所选工位无可用纸箱，未搬箱"
  }
}
```

### 5.2 ARM02 开箱 Result

- 顶层 `command_code` 关联本次开箱 Result，`device_code=OP-ARM02`，`result=SUCCESS/FAILED`；具体附加字段待联调。

### 5.3 料箱移位 Result

| 动作 | 确认的事实 |
| --- | --- |
| `MOVE_BACKWARD` | 原料箱从 `OP-BUFFER01` 恢复到 `OP-WORK01`，缓存释放 |

- 料箱到位后 **ECS 先回传原指令 Result，再上报 `CARTON_ARRIVED` 事件**。
- 对应的到位寄存器：`MOVE_BACKWARD` 等待 D6094。

### 5.4 整单完成 Result

```json
{
  "command_code": "CMD-20261105-0009",
  "device_code": "{{ECS_COMPLETION_DEVICE_CODE}}",
  "result": "SUCCESS",
  "finish_time": 1793836929000,
  "data": {},
  "error_detail": null
}
```

---

## 6. 任务取消

`POST /api/v1/command/cancel`

```json
{ "command_code": "CMD-20261105-0001" }
```

```json
{ "code": 200, "message": "Cancelled" }
```

取消后 ECS 标记指令 `FAILED`，不再重新下发。

---

## 7. AGV 门禁与库位货架状态

### 7.1 门禁接口

每个工站均支持 `IN` / `OUT`，寄存器按《开箱机 PLC寄存器规划 D区域》：

| device_code | direction | 请求位（ECS 写） | 响应位（PLC 写） |
| --- | --- | --- | --- |
| `OP-STATION_A` | IN | D7040 | D6040 |
| `OP-STATION_A` | OUT | D7042 | D6042 |
| `OP-STATION_B` | IN | D7044 | D6044 |
| `OP-STATION_B` | OUT | D7046 | D6046 |
| `OP-STATION_C` | IN | D7048 | D6048 |
| `OP-STATION_C` | OUT | D7050 | D6050 |
| `OP-STATION_D` | IN | D7052 | D6052 |
| `OP-STATION_D` | OUT | D7054 | D6054 |
| `OP-STATION_E` | IN | D7080 | D6080 |
| `OP-STATION_E` | OUT | D7082 | D6082 |
| `OP-STATION_F` | IN | D7084 | D6084 |
| `OP-STATION_F` | OUT | D7086 | D6086 |

```json
{
  "callId": "1703126056902",
  "device_code": "OP-STATION_A",
  "direction": "IN"
}
```

```json
{
  "callId": "1703126056902",
  "code": 0,
  "msg": "allow access"
}
```

```json
{
  "callId": "1703126056902",
  "code": 0,
  "msg": "finish received"
}
```

异常码：4001 参数/4002 direction/4003 设备/4004 PLC 未响应/4005 门禁占用/4006 权限/4007 无请求/5000 内部错误。

### 7.2 库位货架状态推送

`POST /ecs/binStatus`

```json
{
  "callId": "1703126056902",
  "device_code": "OP-STATION_A",
  "container_code": "SHELF05"
}
```

```json
{
  "callId": "1703126056902",
  "code": 0,
  "msg": "bin status get success"
}
```

`device_code` 使用 `OP-STATION_A`~`OP-STATION_F`，决定区域和完成信号；不校验 `bin_code`，`container_code` 非空=放下、空=取走。A/B 放栈板→D7120/D7122，C/D 取空栈板→D7124/D7126，E/F 放空废料架→D7128/D7130、取废料架→D7132/D7134；PLC 响应位 D6120~D6134。详见《开箱机AGV进出API接口说明书.md》第 6 节。

异常码：4101 参数/4102 device_code/4104 PLC 未响应/4105 超长/4106 动作不支持/5000 内部错误。同一 `callId` 5 分钟幂等。

---

## 8. 幂等、恢复与 ACK

- 指令按 `command_code` 幂等；重复下发返回 ACK。
- 事件按 `device_code+event_type+timestamp+data` 识别重复；重发保留原内容。
- ECS 重启后按原 `command_code` 重发已保存的最终 Result。
- 事件 ACK 仅表示接收持久化，业务推进依赖原关联。
- PLC 指令超时仅提示，不自动删除/取消。

---

## 9. PLC 寄存器映射（附录）

### 9.1 主流程与寄存器

```mermaid
flowchart TD
    WES["WES 下发指令"] --> ECS["ECS /api/v1/device/command"]
    ECS --> T{"task_type"}

    T -->|PICK_AND_PUT| A1["D7006 机械臂1<br/>1/2=548上/下盖<br/>7/8=558上/下盖<br/>3~6=取栈板到C/D"]
    T -->|OPEN_CARTON| A2["D7008=3 切割<br/>params.max_get_layers → Buffer载板数量"]
    T -->|MOVE_BACKWARD| MV["OP-BUFFER01 料箱移位<br/>等待到位 D6094"]

    A1 --> C1["D6006 机械臂1完成"]
    A2 --> C2["D6008 机械臂2完成"]

    S1["D6000 扫码1触发"] --> SR["D7000 扫码结果<br/>1=扫码+上传OK / 2=扫码NG / 3=扫码OK但WMS NG"]
    S1 --> SE["SCAN_COMPLETED"]

    BUFQ["D6022 Buffer载板请求"] --> BUF["ECS 写 D7018 产品类型<br/>D7020 载板数量<br/>D7022 ACK=1"]
    BUF --> BUFC["D6022=0 → D7022=0"]

    B1["D6092 料箱到滚筒位置"] --> E1["CARTON_ARRIVED @OP-BUFFER_BEFORE_WORK<br/>反馈 D7092"]
    B2["D6094 料箱到工作位"] --> E2["CARTON_ARRIVED @OP-WORK01<br/>反馈 D7094"]
    B3["D6096 + D6098(1~4) 到余料缓存位"] --> E3["CARTON_ARRIVED @OP-BUFFER01<br/>反馈 D7096/D7098"]

    MV -->|MOVE_BACKWARD / D6094| MR["Result 回调 → CARTON_ARRIVED @OP-WORK01"]

    R1["D6108 人工取走退箱按钮"] --> RE["REJECTED_CARTON_REMOVED<br/>WES确认后 D7108=1"]

    TC["TASK_COMPLETED 整单完成通知"] --> TCD["ECS 写 D7106=1<br/>补空载板到弹匣"]
    TCD --> TCA["PLC 置 D6106=1 ACK<br/>ECS 清 D7106=0 → PLC 清 D6106=0"]

    D["M4 /door/accessReq /accessFinish"] --> DR["D7040~D7054 A~D<br/>D7080~D7086 E/F<br/>IN/OUT 请求"]
    DR --> DRR["D6040~D6054 / D6080~D6086<br/>PLC 响应"]

    BS["M4 /ecs/binStatus"] --> BR["D7120~D7134<br/>栈板/废料架放取完成"]
    BR --> BRR["D6120~D6134<br/>PLC 响应"]

    AR["D6060~D6066 / D6088~D6090<br/>栈板空满/废料架满请求"] --> AE["PALLETS_EMPTY / PALLETS_FULL<br/>WASTE_FULL"]
    AE --> ARR["D7060~D7066 / D7088~D7090<br/>ECS 应答"]
```

### 9.2 主要指令寄存器

依据《开箱机 PLC寄存器规划 D区域 -20261015 V0.4.csv》：

| 寄存器 | 含义 |
| --- | --- |
| D7006 | 机械臂1：1/2=548 上/下盖到 INPUT，7/8=558 上/下盖到 INPUT，3~6=取栈板到 C/D 区 |
| D7008 | 机械臂2：3=切割（`OPEN_CARTON`） |
| D6022 | `BufferMachine_Fixtures_Request`：PLC 请求 Buffer 载板信息 |
| D7018 | `BufferMachine_Fixtures_Type`：Buffer 机出载板产品类型，`1=548上盖，2=548下盖` |
| D7020 | `BufferMachine_Fixtures_Qty`：Buffer 机出载板数量（`OPEN_CARTON.params.max_get_layers`） |
| D7022 | `BufferMachine_Fixtures_Request_ACK`：载板信息请求应答 |
| D6092 / D7092 | `Carton_Arrived_Before_Operator` 料箱到达滚筒位置 / 反馈 |
| D6094 / D7094 | `Carton_Arrived_Operator` 料箱到达人工作业位置 / 反馈 |
| D6096 / D7096 | `Carton_Arrived_Buffer` 料箱到达余料缓存位置事件 / 反馈 |
| D6098 / D7098 | `Carton_Arrived_Buffer_NO` 余料缓存位置编号 1~4 / 反馈 |
| D6108 / D7108 | 人工在 NG 取料位取走退箱按钮 / ECS 收到 WES 确认 |
| D6106 / D7106 | `TASK_COMPLETED_ACK` PLC 收到整单完成 ACK / `TASK_COMPLETED` 整单完成通知（工单完成补空载板到弹匣） |
| D7040~D7054 | A~D 区门禁 IN/OUT 请求位 |
| D7080~D7086 | E/F 区门禁 IN/OUT 请求位 |
| D7120~D7134 | AGV 栈板/废料架放取完成应答 |
| D6014~D6016 | 机械臂1/2状态（D6018~D6020 已保留） |
| D6006 / D6008 | 机械臂1/2 指令完成反馈 |

> 已取消并保留的寄存器：ARM03/ARM04 相关（D6010/D6012/D6018/D6020、D7010/D7012、D6100/D6102/D6104/D6106、D7100/D7102/D7104/D7106、D7016）、扫码枪 2/3（D6002/D6004、D7002/D7004）、传送带（D6024~D6038、D7024~D7038）及旧工位 D6092 之前/之后历史定义。
>
> 模拟 WMS 模式：SCAN1 扫码 OK 并命中条码规则后缓存料箱类型；Buffer 请求 D6022 时本地写 D7018/D7020/D7022；不依赖 ECS/WMS。非模拟模式由 ECS `BufferFixtureService` 按 `OPEN_CARTON.params` 应答 D6022。

---

## 10. 枚举值

**task_type**：`PICK_AND_PUT` / `OPEN_CARTON` / `MOVE_BACKWARD` / `TASK_COMPLETED`

**event_type**：`SCAN_COMPLETED` / `CARTON_ARRIVED` / `REJECTED_CARTON_REMOVED` / `PALLETS_EMPTY` / `PALLETS_FULL` / `WASTE_FULL`

**result**：`SUCCESS` / `FAILED`

**pick_and_put_result**：`PUT_FINISHED` / `PUT_FAILED` / `GET_FINISHED` / `GET_FAILED`

---

## 11. 版本历史

| 版本 | 日期 | 说明 |
| --- | --- | --- |
| 1.19 | 2026-12-22 | 新增 `TASK_COMPLETED` 寄存器握手：D7106（ECS→PLC 整单完成通知，工单完成补空载板到弹匣）/ D6106（PLC→ECS ACK）；更新流程图与寄存器映射 |
| 1.18 | 2026-12-22 | 取消 ARM03/ARM04 及 GET/PUT/PICK_LAYER_QUOTA；取消扫码枪2/3及 SCAN2/3；`OPEN_CARTON` 增加 `max_get_layers` 与 Buffer 载板请求 D6022/D7018/D7020/D7022；新增料箱工位 OP-BUFFER_BEFORE_WORK/OP-WORK01/OP-BUFFER01；开箱机仅使用 `CARTON_ARRIVED` 与 `MOVE_BACKWARD`（无 `BIN_ARRIVED`/`MOVE_FORWARD`），及 D6092/94/96/98 ↔ D7092/94/96/98；更新流程图与寄存器映射 |
| 1.17 | 2026-12-06 | 新增退箱人工取走握手：`D6108` 按钮、ECS 上报 `REJECTED_CARTON_REMOVED`、WES 确认后写 `D7108=1`，PLC 清 `D6108/D7108` |
| 1.16 | 2026-12-04 | `/ecs/binStatus` 不校验 `bin_code`，改为按 `device_code` 的 A~F 区域和 `container_code` 判断放/取，映射 D7120~D7134 |
| 1.15 | 2026-11-22 | 同步 PLC 寄存器规划 V0.5：A~F 门禁 IN/OUT 双向、D6102 取料 OK/NG、D6106 逐产品反馈、新增 D7100/D7102/D7106 与 D7120~D7134；新增 `/ecs/binStatus` 库位货架状态推送；移除 D7012/D7028/D6104 相关说明 |
| 1.14 | 2026-11-22 | 按 2026-11-21 会议记录补充：新增 `GET_FAILED`（掉料/报警）、PUT 增加 `cover_type`/`result`(OK/NG)、扫码重试规则、换箱互锁与 `command_code` 队列、空箱人工工位丢弃、单按钮多步确认 |
| 1.13 | 2026-11-22 | 按 `opening-machine-api.md` 与《开箱机ECS相关接口摘录》重构：新增 `OPEN_CARTON`、`PICK_LAYER_QUOTA`、`BIN_ARRIVED`、GET/PUT、取料额度 Result、`MOVE_BACKWARD/FORWARD`；门禁支持 A~F 双向并同步 V0.4 寄存器 |
| 1.12 | 2026-11-01 | E/F 废料架与门禁握手 |
| 1.10 | 2026-10-31 | 新增 E/F 工位与 `WASTE_FULL` |
| 1.2 | 2026-09-23 | 新增 AGV 门禁接口 |
