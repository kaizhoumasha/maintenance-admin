# 开箱机 WES 独立业务模型设计

本稿只定义业务事实的持久化边界，不替代 WMS/ECS 报文合同。WMS 业务键使用 `task_id`、`carton_id` 和 `operation_id`。ECS 的 `command_code` 只保留在集成历史及 WES 内部动作关联中，不作为 WMS 业务键。

## 聚合边界

### OpeningTask

一个 WMS 工单在一条开箱机工作线上的业务聚合。

保存工单版本、产品、原需求、执行目标、排位、工作线、阶段、上下盖累计数量、当前有效供料汇总和完成通知关联。

约束如下：

- `(workline_id, task_id)` 唯一
- 同一工作线最多一个 `RUNNING` 工单
- `task_version` 单调递增，迟到旧版本不能覆盖当前版本
- `execution_target_sets` 在开工绑定时冻结
- 工单汇总只能冻结一次，完成通知只能关联当前有效汇总

### OpeningCarton

一个已被 WMS 箱码校验确认的业务纸箱。

保存扫码确认后的 `carton_id`、工单、产品、盖型、外码、确认片数、当前余量、物理位置和可用状态。供箱动作在扫码前允许暂时没有 `carton_id`，扫码回调确认后再回填。纸箱跨工单复用时保留同一个 `carton_id`，通过耗用明细归属实际取出它的工单。

约束如下：

- `carton_id` 全局唯一
- 同一盖型的取料位和缓存位最多各占一个活动纸箱
- 纸箱离位后保留历史记录，不删除业务事实
- `available_pcs` 只能由已应用的额度最终 Result 或具名异常核实更新

### OpeningSupplyEntry

一条已结算的逐箱记账事实。它是 WES 向 WMS 发送 `opening_machine.carton.supply_report@v1` 的来源。

保存 `task_id`、`carton_id`、`cover_type`、`drawn_pcs`、`success_pcs`、`ng_pcs`、WES 内部额度关联和发送状态。

约束如下：

- `drawn_pcs = success_pcs + ng_pcs`
- 每条额度最终结算最多生成一条逐箱记账
- `(carton_id, task_id, supply_entry_sequence)` 唯一
- WMS 报文的 `operation_id` 单独作为外发身份，不替代业务事实唯一键

## 异常差异

`OpeningAction` 保存 ECS 原动作身份、盖型、来源和目标、设备、命令号及状态。`PICK_AND_PUT` 在扫码前不要求 `carton_id`，扫码回调按原命令号回填动作和工单箱号。

`OpeningQuantityDiscrepancy` 与逐箱记账分开保存。它记录 `expected_remaining_pcs`、`observed_remaining_pcs`、`carton_id`、异常证据和 WMS 外发状态。

首版可以暂不自动发送差异报告，但必须保存异常事实和待核对状态。差异调整不增加工单实耗，WMS 通过独立 operation 应用库存调整。

## 幂等和外发模式

WES 业务事实与下一条外发意图在同一事务提交。每个外发 operation 保存冻结的 `operation_id`、规范化请求摘要和发送状态。

- 同一 `operation_id` 同内容重放复用原响应
- 同一 `operation_id` 不同内容进入冲突状态
- 逐箱记账、工单汇总和差异报告分别维护发送身份
- WMS 完成通知保存原通知身份和其引用的汇总身份

## 实现顺序

先实现 `OpeningTask`、`OpeningCarton` 和 `OpeningSupplyEntry` 的独立 `MetaData` 模型及约束测试，再加入差异模型。模型不复用生产通用表的隐式业务字段，不把 WMS operation 的 JSON 直接作为业务状态列。
