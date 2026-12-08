# 统一对接历史软件验证记录

本文记录当前分支的旧三表退役软件验证。生产停写、数据库删除和现场设备验收必须使用实际维护窗口证据，测试结果不能替代现场证据。

## 覆盖范围

- PostgreSQL 退役迁移拒绝缺失证据标记、非空旧表和外部依赖。
- PostgreSQL 退役迁移在三表为空且证据完整时使用 `RESTRICT` 删除旧表。
- 退役迁移不可逆，降级要求从备份恢复。
- 清理脚本支持预检和事务性清理，并在完成后写入退役证据标记。
- 新运行权威表继续承载 ECS、WMS、Transport、Callback 的事实和结果读取。
- SQLite 测试保持独立 schema 映射，不把 PostgreSQL 删除语义冒充为 SQLite 证据。

## 当前验证命令

```bash
uv run pytest tests/migrations/test_integration_history_retirement.py -q
uv run pytest tests/migrations tests/scripts -q
uv run ruff check .
uv run ruff format --check .
```

配置 PostgreSQL 测试库后，必须额外执行完整迁移和业务测试。未配置独立 PostgreSQL、Redis 或现场系统时，跳过项必须在报告中单独列出。

## 证据边界

测试只证明代码路径、迁移准入和失败回滚行为。它不证明生产写入者已经排空、备份可恢复、删除窗口已批准、供应商接口可用或现场设备已验收。
