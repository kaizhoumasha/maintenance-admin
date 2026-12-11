# Task 4 报告

## 审计分类

按 brief 搜索了 `app/integrations` 和 `app/businesses` 中的 exact-key 检查。

- `app/integrations/wms_request/adapter.py:84` 使用 `issubset` 检查 WMS ACK 必需字段，属于协议前置校验，允许额外字段，保留。
- `app/integrations/ecs_command/roles.py:97` 对 frozen route/command 状态做完整 key 校验，属于平台自有 frozen identity，保留。
- `app/businesses/smt_auto/work_plans.py:1002` 对保存的 WMS request 与成员冻结事实做完整 key、值和 operation 校验，属于平台自有 task membership，保留。
- `app/businesses/xray/racks.py`、`app/businesses/xray/composition.py`、`app/businesses/runtime.py`、`app/businesses/smt_auto/outbound_racks.py`、`app/businesses/_components/rack_dispatch/service.py` 以及 `app/businesses/xray/mock_wms.py` 的 set 比较均针对本地配置、组件声明、路由资源或测试 mock 状态，未放宽。

外部 ECS/WMS payload 通过 Pydantic 注册模型处理，当前正式边界均使用 `extra="ignore"`，并保留必填字段、严格类型、枚举、数量、分支和身份校验。

## 代码、测试和文档

- 新增 `tests/integrations/test_extra_field_tolerance.py`。
- 覆盖 ECS event、ECS command result、WMS callback、WMS decision、WMS fact 和 WMS Transport result 六类协议边界，每类都验证 peer-added 顶层字段与嵌套字段被忽略。
- 额外验证 WMS decision 缺少必填字段仍抛出 `ValidationError`。
- 在 `docs/integrations/registration.md` 增加 `extra="ignore"`、peer-added fields 和平台 frozen identity/task membership 校验边界说明。
- 未修改 `docs/deploy.md`。该文件原有未提交改动已保留。

## 验证命令与实际输出

新增回归测试：

```text
rtk uv run pytest tests/integrations/test_extra_field_tolerance.py -q
8 passed in 2.01s
```

按仓库实际目录组合运行 brief 覆盖范围：

```text
rtk uv run pytest tests/integrations tests/businesses/smt_auto tests/businesses/test_coarse_sorting*.py tests/businesses/test_xray.py -q
2168 passed, 1036 skipped in 41.16s
```

brief 中的 `tests/businesses/coarse_sorting` 和 `tests/businesses/xray` 在当前仓库不存在，直接运行该路径命令结果为 `no tests ran`。实际测试路径使用现有的 `tests/businesses/test_coarse_sorting_*.py` 与 `tests/businesses/test_xray.py`。

Ruff：

```text
rtk uv run ruff check .
All checks passed!
```

```text
rtk uv run ruff format --check .
977 files already formatted
```

为完成全局 format gate，提交中包含前序 Task 3 文件的两处最小 Ruff 格式修正，涉及 `app/integrations/wms_request/adapter.py` 和 `tests/integrations/wms_transport/test_results.py`。新增测试文件自身通过 `ruff check` 和 `ruff format --check`。

```text
rtk git diff --check
```

通过，无空白错误。

## 迁移、部署和自审

- 未新增迁移、数据库数据重写、Compose、镜像或基础设施变更。
- 未执行联调服务器部署、api/worker/beat 重启或健康检查。当前没有明确部署目标和授权，代码与测试验证已完成，部署项保留给拥有目标信息的流程。
- 测试只放宽 peer-owned payload 的额外字段处理，没有改变平台 frozen identity、task membership、revision、quantity 或 route 校验。
- 未发现需要进一步修改的外部 exact-key payload 检查。

未发现影响 Task 4 验收的未解决项。全局格式门禁依赖上述两处最小格式修正，未改变运行逻辑。
