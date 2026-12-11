# ECS / WMS 对接历史

当前运行时事实由专用的新权威表、`ReliableMessage` 和 `TransportTask` 保存。旧三表退役迁移已经移除旧表保护和清理准入流程。

查询接口继续使用原业务编号。WMS 使用 `operation_id`，ECS 使用 `command_code`，Transport 使用 `transport_task_id`。正文权限独立于摘要权限，未授权角色只能读取元数据和审计结果。

部署使用当前 Alembic 迁移链：

```bash
alembic upgrade head
alembic check
```

历史数据库恢复只能从备份恢复到隔离数据库，不重新接入线上运行时。
