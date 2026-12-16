# EXCEPTION_NOTIFY 交互

## WES → ECS

`EXCEPTION_NOTIFY` 是通用 ECS 命令，直接发送到 `device_code`。授权只校验设备是否绑定在当前产线，不读取或判断 `device_role`。

```json
{
  "device_code": "xxxxxxx",
  "command_code": "01a2...异常命令号",
  "task_type": "EXCEPTION_NOTIFY",
  "priority": 1,
  "timeout": 0,
  "timestamp": 1796462000000,
  "params": {
    "exception_code": "BARCODE_INVALID",
    "action_required": "RESCAN_OR_MANUAL_CHECK",
    "source_command_code": "01a24364-7e53-7f72-8ea3-930a6e6667ee",
    "wms_decision": {
      "operation": "putaway.material.decide@v1",
      "operation_id": "01a24569-59ff-75ed-a24d-5a141f8ed61e",
      "response_timestamp": 1796460871888,
      "result": "REJECT",
      "business_exception_code": "BARCODE_INVALID",
      "detail_message": "Job bar code error The homework barcode does not exist or is invalid"
    }
  }
}
```

`action_required` 使用 `RESCAN_OR_MANUAL_CHECK` 或 `MANUAL_CHECK`。没有 WMS 决策时省略 `wms_decision`。

## ECS → WES

人工处理完成后，ECS 使用原结果回调接口，沿用通知命令的 `command_code` 和 `device_code`。

```json
{
  "command_code": "01a2...异常命令号",
  "device_code": "xxxxxxx",
  "result": "SUCCESS",
  "finish_time": 1796463000000,
  "data": {
    "resolution": "CLEARED",
    "operator_note": "现场已处理，设备及交接位置已释放"
  },
  "error_detail": null
}
```

`resolution` 当前只接受 `CLEARED`。WES 收到后记录结果证据并释放业务占用，不修改原失败结果，也不重发原失败命令。

## 触发场景

通知直接发给发生异常的 `device_code`。通知发送失败不回滚已经确定的主流程。收到 `CLEARED` 后，不修改原失败结果，也不重发原失败命令。

### 粗分

- `CONVEYOR` 的 `MOVE_FORWARD` 返回 `FAILED`：通知发给输送线，`exception_code` 为 `MOVE_FAILED`。输送线没有 NG。未收到 `CLEARED` 前停在 `MOVE_RECONCILIATION_REQUIRED`；收到后当前任务结束为 `MANUAL_CLEARED`，不再生成 `MOVE_TO_NG`。
- `OUTPUT_ARM` 的 `PUT_TO_BIN` 返回 `FAILED`：通知发给放料机械臂，`exception_code` 为 `PUT_TO_BIN_FAILED`。该机械臂没有 NG。WES 不等待 `CLEARED`，保留原失败结果并继续原失败完成报告。
- WMS 返回 `DECIDED` 且 `result` 为 `NG`：通知发给扫码设备。`BARCODE_INVALID` 的 `action_required` 为 `RESCAN_OR_MANUAL_CHECK`，其他原因使用 `MANUAL_CHECK`，并携带 `wms_decision`。NG 位置已配置时，同时由 `INPUT_ARM` 执行 `MOVE_TO_NG`。协议拒绝，例如 `INVALID_DATA`，不发送通知，继续停在 `VALIDATION_RECONCILIATION_REQUIRED`。

### 开箱机

`PICK_AND_PUT`、`OPEN_CARTON` 或 `PICK_LAYER_QUOTA` 的原命令返回 `FAILED` 时，通知发给执行该动作的设备。`exception_code` 为对应动作名加 `_FAILED`，例如 `PICK_AND_PUT_FAILED`。任务保持待处理；开箱机当前不消费 `CLEARED` 来结束任务。

### SMT AUTO

入库或出库的 `RACK_ARM` 执行 `PICK_AND_PUT` 返回 `FAILED` 时，通知发给该机械臂，`exception_code` 为 `PICK_AND_PUT_FAILED`。未收到 `CLEARED` 前，当前盘保持待处理并占用机械臂或交接位置。收到后只解除当前盘占用，后续任务可以继续调度。

### X-Ray

`XRAY_OUTPUT_ARM` 的 `PUT_TO_BIN` 或 `PUT_TO_RACK` 返回 `FAILED` 时，通知发给该出库机械臂，`exception_code` 为 `PUT_FAILED`。未收到 `CLEARED` 前，当前盘停在 `PUT_UNRESOLVED` 并占用机械臂，后续盘为 `ARM_BUSY`。收到后释放机械臂占用，当前盘结束为 `MANUAL_CLEARED`，后续盘继续调度。X-Ray 原有的 `OUTLET_NG` 现场排出确认仍走原 NG 报告，不额外依赖这条通知。
