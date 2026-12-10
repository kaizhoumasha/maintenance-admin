# 旧三表退役验证

## 退役边界

升级前清理 `integration_reference`、`integration_record`、`integration_exchange` 的全部历史数据。退役迁移完成后不再支持旧历史查询、回放、归档读取或降级恢复。

## 清理前检查

- API、worker、beat、sender、后台任务、一次性脚本、人工写入和数据库事务均已排空。
- cleanup、backfill、scripts 均已停止使用。
- 已生成异机备份并记录 SHA-256 摘要。
- 新运行权威表中的未完成事实已经完成业务处置。

## 清理验证

清理命令必须在一个事务中删除三张旧表中的数据，并验证三张表计数均为零。删除表本身由后续 Alembic 退役迁移完成。任一检查失败都必须回滚全部清理。

```sql
SELECT count(*) FROM enterprise_backend.integration_reference;
SELECT count(*) FROM enterprise_backend.integration_record;
SELECT count(*) FROM enterprise_backend.integration_exchange;
```

先执行清理预检，再在已确认的维护窗口执行清理：

```bash
python -m scripts.retire_http_exchange_legacy --evidence /absolute/path/evidence.json --cleanup
python -m scripts.retire_http_exchange_legacy --evidence /absolute/path/evidence.json --cleanup --apply
```

## 删除验证

只有三张旧表为空、没有外部依赖、没有活动事务、写入围栏已生效且验收证据完整时，才能执行：

```bash
python -m scripts.retire_http_exchange_legacy --evidence /absolute/path/evidence.json
python -m scripts.retire_http_exchange_legacy --evidence /absolute/path/evidence.json --apply
```

删除使用 `RESTRICT`，不会级联删除其他对象。删除后确认三张表不存在，并验证 ECS、WMS、Transport、Callback 的新运行路径仍可用。

## 不可恢复声明

旧三表数据清理并删除后，线上数据库不再保留旧历史。需要恢复时只能从升级前的异机备份恢复到隔离数据库，不得将旧表重新接回线上运行时。
