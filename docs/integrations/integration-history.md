# ECS / WMS 运行时证据与保留规则

当前运行时使用新的证据和执行表。`ReliableMessage` 负责可靠投递，`TransportTask` 负责 Transport 执行事实，ECS、WMS 和回调证据由当前 integrations runtime 表保存。旧三表不再属于运行时路径。

查询接口继续使用原业务编号。WMS 使用 `operation_id`，ECS 使用 `command_code`，Transport 使用 `transport_task_id`。正文权限独立于摘要权限，未授权角色只能读取元数据和审计结果。

数据库部署使用当前 Alembic 迁移链：

```bash
alembic upgrade head
alembic check
```

这两个命令只用于当前发布包的迁移检查，不代表可以对非本项目数据库执行迁移。历史数据库需要恢复时，只能先恢复到隔离数据库核对，不能直接接回线上运行时。

## ECS 命令链路

业务登记第一条 ECS 命令时可以传入原 WMS 或 ECS 入站的 `source_event_receipt_id`。异步处理先在业务记录保存收据 ID。业务消费已应用的 ECS Result 并登记下一条命令时，传入原命令和结果身份 `TriggerResult(command_code, applied_result_id)`，后续命令继承起始事件。WMS 起点使用已经提交且保存了所属业务的回调收据。链路引用与命令一同入库，沿用原调用键重试时关联必须一致。

拥有 `integration:history:read` 可查询以下路径。

- `GET /api/v1/integrations/ecs/commands/{command_code}` 返回起始事件、直接触发命令的结果、本命令已应用的结果和投递状态。存量记录的来源可以为空。
- `GET /api/v1/integrations/events/{receipt_id}/ecs-commands` 按 `start`、`end` 分页查看同一起点的命令。依据 `trigger_result` 识别实际分支。
- 从命令或结果详情取得 `receipt_id` 后，可用 `GET /api/v1/integrations/exchanges` 的 `reference_kind=CALLBACK_RECEIPT`、`reference_namespace=id`、`reference_value=<receipt_id>` 查看相关 HTTP 往来。读取原始正文继续使用已审计的正文入口。

滚筒线的四个扫码点各自以本站扫码为起点。SCAN2 延后放行仍引用本站原收据，SCAN4 合法重扫登记的新命令引用当次扫码。开箱机以原 WMS 下发工单为起点。业务消费首个取放 Result 并取得箱码后，下一条取放命令可查回首个结果和工单。

## 保留与清理

原始请求、响应和执行证据按各自的保留合同管理。受业务动作、未决恢复或公开引用保护的证据不会因为普通摘要到期而提前删除。清理任务只删除已经过期且没有保护引用的终态数据。已登记的命令链仍未结束或近期增加命令时，保留链上原始 EVENT 和已应用 RESULT 的 HTTP 往来。首次命令登记前，起始收据仍可用于链路关联，HTTP 正文沿用普通保留期限。

事件或消息重报仍使用原始身份做幂等判断。保留期结束后，同一外部身份可能被当作新事件处理，具体业务处理器仍需保留自己的持久幂等键。

历史证据查询使用当前公开读接口和权限边界。不要直接依赖已经退役的旧摘要表、旧视图或迁移前的表名。
