# ECS / WMS 对接历史

当前分支包含旧三表破坏性退役迁移。应用代码在迁移完成前仍保留旧模型的兼容读写路径，生产切换必须先完成清理、停写和退役迁移。迁移完成后，旧三表只作为升级前清理对象，不能继续作为运行时查询、回放、归档或恢复来源。

## 当前查询与运行时

退役迁移完成后的运行时事实由专用的新权威表、`ReliableMessage` 和 `TransportTask` 保存。迁移前的应用仍按当前数据库版本使用兼容模型。查询接口继续使用原业务编号。WMS 使用 `operation_id`，ECS 使用 `command_code`，Transport 使用 `transport_task_id`。正文权限独立于摘要权限，未授权角色只能读取元数据和审计结果。

部署和验证入口如下。

- [旧三表退役验证](../testing/integration-history-retirement.md)
- [联调部署说明](../deploy.md)

## 退役维护窗口

执行前必须完成以下事项。

- API、worker、beat、sender、后台任务、一次性脚本、人工写入和数据库事务已经排空。
- 已生成异机 PostgreSQL 备份并记录 SHA-256 摘要。
- 新运行权威表中的未完成事实已经完成业务处置。
- 退役证据 JSON 包含所有写入者、清理状态、补录状态、脚本状态和独立验收编号。

先执行清理预检，再执行清理。两者都使用同一份证据文件。

```bash
python -m scripts.retire_http_exchange_legacy \
  --evidence /absolute/path/evidence.json --cleanup
python -m scripts.retire_http_exchange_legacy \
  --evidence /absolute/path/evidence.json --cleanup --apply
```

清理在一个事务中锁定三张旧表，按依赖顺序删除数据，确认计数归零，并写入退役证据标记。任一检查失败都会回滚。

清理完成后执行删除准入和实际删除。

```bash
python -m scripts.retire_http_exchange_legacy \
  --evidence /absolute/path/evidence.json
python -m scripts.retire_http_exchange_legacy \
  --evidence /absolute/path/evidence.json --apply
```

删除迁移要求 PostgreSQL、退役标记、三张旧表为空、无外部视图或外键或函数依赖，并使用 `DROP TABLE ... RESTRICT`。降级不会重建旧表，恢复只能使用删除前备份在隔离数据库中执行。

## 升级后验证

使用固定发布包执行迁移和应用启动检查。

```bash
dc run --rm --no-deps migrate alembic -x fence_legacy_writes=true upgrade head
dc run --rm --no-deps migrate alembic check
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
```

确认三张旧表不存在，新运行权威表存在，ECS、WMS、Transport、Callback 的原编号查询可用，正文权限和队列恢复符合测试记录。生产停写、数据库删除和现场验收必须分别留存实际证据。
