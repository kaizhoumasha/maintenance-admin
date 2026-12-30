# 开箱机 ECS MOCK 联调

使用 Docker Compose 2.24.4 或更新版本。只在隔离的联调项目使用覆盖文件。
默认项目、发布编排和现场路由不需要改动。选用单 API、单 Beat、单 ECS MOCK。
仅 nginx 发布到宿主机回环端口 18080。API、worker 和 MOCK 共享 opening-net 的回环网络，
PostgreSQL、Redis 和开箱机状态卷归本项目独占。业务容器只加入内部网络。

worker 在提交开工前通过回环地址查询整线 Status，API 在发送命令前复查目标设备。单台设备缺少必要命令或事件时，任务保持排队。

在仓库根目录执行。首次为独立项目准备专用的环境文件，妥善保管并在重启时复用。
请在未导出其他站点环境变量的终端执行。

```bash
envfile="$HOME/.opening-mock.env"
if [ ! -e "$envfile" ]; then
  (umask 077 && printf 'JWT_SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\nADMIN_PASSWORD=%s\n' \
    "$(openssl rand -hex 32)" "$(openssl rand -hex 24)" "$(openssl rand -hex 18)" > "$envfile")
fi
opening_compose() {
  docker compose --env-file "$envfile" -p opening-mock \
    -f docker-compose.yml -f docker-compose.opening-mock.yml --profile app "$@"
}
opening_compose up -d --build --wait
opening_compose ps
curl --noproxy '*' -fsS http://127.0.0.1:18080/ready
ADMIN_PASSWORD="$(sed -n 's/^ADMIN_PASSWORD=//p' "$envfile")" \
opening_compose exec -T -e ADMIN_PASSWORD api python -m scripts.seed_admin operator operator@example.com
```

MOCK 启动时只准备 OPEN-MOCK-01 和八台 MOCK 设备。已有绑定冲突时拒绝覆盖。
管理员初始化会写入基线配置。联调下单只使用开发入口和独立 MOCK 工作线。
通过 nginx 登录后使用具有 dev:ecs:send_real 权限的令牌。ECS 回调经回环直达 API，
nginx 对外的回调访问限制保持原样。

## 现场 Status 只读探针

MOCK 的 API 与 ECS 模拟器共享 internal 网络，不能用 API 容器代查现场地址。
现场 Status 验证在联调主机执行，只发送 `GET /api/v1/device/status`，不发送业务命令，
也不修改数据库中的现场 ECS 路由。

```bash
curl --noproxy '*' --fail --max-time 8 \
  http://10.24.209.31:8080/api/v1/device/status
```

返回 HTTP 200 且按 v1.19 合同核对设备清单和能力声明后，才记录为现场 Status 可达。
MOCK API 入口仍使用 `http://127.0.0.1:18081`，不能把容器网络中的 502 当作现场设备不可达。

## 重启验收

以下命令假定新建联调库。先设置 ERROR，再通过 nginx 提交一张测试单。

```bash
opening_peer() {
  opening_compose exec -T api python -c '
import httpx, sys
method, path, *data = sys.argv[1:]
r = httpx.request(method, "http://127.0.0.1:18081" + path, trust_env=False,
                  content=data[0] if data else None, headers={"Content-Type":"application/json"})
print(r.raise_for_status().text)' "$@"
}
opening_peer PUT '/mock/status?status=ERROR'
curl --noproxy '*' -fsS -H "Authorization: Bearer $TOKEN" \
  --json '{"task_id":"restart-test","dispatch_sequence":1,"upper_qty":1,"lower_qty":1}' \
  http://127.0.0.1:18080/api/v1/dev/opening-machine/wms/tasks
opening_compose restart api worker beat nginx opening-ecs-mock
```

每轮等待 nginx 的 /ready 返回 200，再从 API 侧检查 MOCK，观察至少两次 Beat 扫描。
ERROR 期间命令列表应为空，可靠消息应保持 PENDING 和 DEVICE_NOT_IDLE。

```bash
opening_peer GET /api/v1/device/status
opening_peer GET /mock/commands
opening_compose logs --since 15s beat worker
opening_peer PUT '/mock/status?status=IDLE'
# 等待原命令投递，从列表取唯一 PICK_AND_PUT 的 command_code 赋给 CODE
opening_peer GET /mock/commands
opening_peer POST "/mock/commands/${CODE}/result" '{"result":"SUCCESS"}'
opening_compose restart api worker beat nginx opening-ecs-mock
# 等待就绪后重放
opening_peer POST "/mock/commands/${CODE}/result" '{"result":"SUCCESS"}'
```

重放应继续返回 200。按命令号核对 opening_machine_action 只有一个 APPLIED 动作，
ecs_result_evidence 只有一条 applied 证据，callback_receipt 中 ecs.result 的
operation_id 与证据 semantic_digest 一致。未收到后续事件时不应增加处理数量。

opening-net 维持共享网络，联动重启时不要单独重启它。如需重建整个项目，使用
`opening_compose down` 后再执行 `opening_compose up -d --wait`，保留所有卷。
ECS MOCK 持久化命令、状态和原回调，适用于小规模联调。内置 WMS MOCK 的内存会话随 API 重启清空。
