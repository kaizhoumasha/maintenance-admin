# Task 2 report

## 改动摘要

- SMT AUTO inbound ACCEPT 决策移除完整 raw key-set 拒绝，保留 result、round 状态、source_rack_exhausted 值校验，并继续通过 Target 模型校验目标字段。
- SMT AUTO rack `_ready` 改为检查必填字段子集，保留 legacy size_inch 推导、类型、范围、有限数值和 rack face 校验。
- SMT AUTO work-plan/source-empty 结果移除完整 raw key-set 拒绝，保留结果分支、source_rack_exhausted、模型校验和原始 response snapshot 一致性。
- 回归 payload 增加 `trace_id`、`diagnostic` 等 peer-added 字段，覆盖 inbound source-empty、source-exhausted ACCEPT、rack/bin READY 和 work-plan READY。

## 测试命令和实际输出

- `uv run pytest tests/businesses/smt_auto/test_inbound.py tests/businesses/smt_auto/test_rack_ports.py -q --maxfail=1`
  - 最终通过。`42 passed`。
  - 中途曾在把额外字段加入完整 inbound 物理报告链 fixture 时失败，原因是该 fixture 的后续历史快照断言依赖原始链路形状。已将回归字段保留在不改变既有快照语义的决策路径上。
- `uv run pytest tests/businesses/smt_auto -q`
  - `347 passed, 12 skipped in 13.81s`
- `uv run ruff check app/businesses/smt_auto tests/businesses/smt_auto`
  - `All checks passed!`

## 自审

- 没有修改 `docs/deploy.md`。该文件保留工作区原有未提交修改。
- 改动只针对 brief 指定的完整键集合检查，未放宽必填字段、类型、业务值、状态推进或 response snapshot 一致性校验。
- 使用现有 Pydantic contracts 继续忽略已声明模型之外的字段，并保留 branch-specific checks。

## 关注点

- peer-added 字段会随 response snapshot 保留，后续读取仍要求同一 response snapshot 原样一致。模型校验会忽略这些字段，但不会把不同 response 当成同一响应。
