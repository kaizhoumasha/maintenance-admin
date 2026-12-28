# 开箱机本地 HTTP 联调

仅使用隔离的本地 PostgreSQL 和 Redis。WES API、Celery worker、Beat 和 ECS MOCK 在同一台机器运行。WMS MOCK 提供独立工单 API，复用 WES 的 local 进程，操作通过 ASGI 调用正式 `/api/v1/wms/events`。WES 向 WMS 投递请求、向 ECS 下发命令以及 ECS 回调 WES 都走 HTTP。两个 MOCK 的状态都在内存中，使用单个 API worker，联调中不要热重载。进程重启后请使用干净的测试库和新的工单号。

## 现场 ECS 合同冻结清单

本地 MOCK 按人工工位合同运行，以下字段和结果是联调前的固定断言。

| 合同 | MOCK HTTP 行为 | WES 业务事实 |
| --- | --- | --- |
| `OPEN_CARTON` | 接收 ARM02 命令，校验 `task_id`、`carton_id`、`product_code`、`cover_type`、`max_get_layers`、`source_command_code` | 成功 Result 立即记整箱出库，Result `data` 可以为空 |
| `CARTON_LOAD_REQUEST` | 接收 ARM02 命令，校验 `planned_qty`、`max_get_layers` 和原 `OPEN_CARTON` 命令号 | 成功 Result 扣减 `planned_qty`。存在 `data.actual_qty` 时必须等于计划数 |
| `CARTON_ARRIVED` | 通过 `/mock/commands/{command_code}/event` 回调，工作位使用 `OP-WORK01`，缓存位使用 `OP-BUFFER01` 和 `buffer_no=1` | 按纸箱号、条码、盖型和来源命令绑定位置。重复 HTTP 回调只应用一次 |
| `MOVE_BACKWARD` | 接收 `source.location_id=OP-BUFFER01`、`source.location_type=WORK_PLATFORM` | Result 只确认移动命令，收到匹配的 `CARTON_ARRIVED(OP-WORK01)` 后才恢复工作位 |
| `TASK_COMPLETED` | 接收 `task_id`、`product_code`、`notice_operation_id`，允许空 Result | ECS 成功 Result 释放工作线。重复 Result 保持幂等 |

开箱机不使用 `BIN_ARRIVED`。`OP-BUFFER_BEFORE_WORK` 是滚筒线内部过渡位置，MOCK 只验证通用回执，不把它变成 WES 业务缓存。

### HTTP 回调和 PostgreSQL 并发验收

下列测试通过真实回环 HTTP 服务驱动 WES、WMS MOCK 和 ECS MOCK。PostgreSQL 参数会并发发送相同的 `CARTON_ARRIVED` 和 `TASK_COMPLETED` 回调，验证只保留一份业务应用结果。

```bash
TEST_DATABASE_URL=postgresql+asyncpg://... \
  uv run pytest -q -n0 \
  tests/businesses/test_opening_machine_callbacks.py \
  -k opening_http_delivery_waits_and_recovers_without_reissuing
```

验证重点包括命令字段完整性、开箱成功即出库、缓存移动方向、空收尾 Result、重复回调 HTTP 200 以及工作线只释放一次。

## 现场接入边界

MOCK 固化四项 P0 合同。`OPEN_CARTON` 成功即整箱出库，`CARTON_LOAD_REQUEST` 的 `data.actual_qty`（如返回）必须等于 `planned_qty`，纸箱到位事件只有 `CARTON_ARRIVED`。`TASK_COMPLETED` 按现有 ECS 合同处理，成功 Result 即完成收尾并释放工作线，Result 可为空对象，未知扩展字段不会改变该事实。

本地 MOCK 演练独立取料命令扩展，现场 v1.19 仅声明开箱时传载板数量。**设备方确认前不得把 MOCK 配置复制到实机。** 在途物理命令先停止新增并与设备核对，旧 outbox 的既有投递不会因下述准入检查而自动撤销。无新增数据库迁移。API、发送进程和业务 worker 使用同一部署配置，变更配置需重启对应进程。

1. 配置工作线的 ARM01、ARM02、CARTON_SCAN、WORK、REMAINING_BUFFER，分别绑定供箱臂、开箱臂、独立扫码站、工作位、余箱位。按合同分别使用设备编码 OP-STATION_SCAN1 和位置编码 STATION_INPUT01。A/B 来源位置为 STATION_A/B。当前 bin_type 取 product_code，待现场核对。
2. 过渡位绑定 BEFORE_WORK，退箱位必须绑定 NG_BUFFER。漏绑时禁止新单启动和新增供箱，历史动作仍可接收原回执。STATION_A 至 STATION_F 按实际事件源绑定。A/B 缺箱、C/D 满架、E/F 废料满通过 station.event_report 通知 WMS，不据此推断补料已完成。缺箱事件需原 start_operation_id。
3. OPENING_ECS_LINES 以工作线编码为键。仅在供应商保证 OPEN_CARTON 不送板、CARTON_LOAD_REQUEST 只送一次板且其成功 Result 代表本次转移完成后，才可按下例声明 load_contract。pcs_per_board 为确认后的每板片数，计划数保持原值，载板数向上取整。completion_device 必须是该线绑定的 COMPLETION 或 REMAINING_BUFFER 设备，须核实支持 TASK_COMPLETED。EXCEPTION_NOTIFY 为可选扩展，默认不发送。
4. OP-BUFFER01 只允许 buffer_no=1。MOVE_BACKWARD 线上只传 source，箱号保存在本地动作。到位原始命令由原 OPEN_CARTON 保存的 source_command_code 核实，当前动作另行核验。ECS 与 WES 须同步 UTC 毫秒时钟。早于当前动作或不能唯一定位的来源进入核对，不因收到 HTTP 200 直接认定到位。
5. 升级时，只有保留旧版供箱请求结构（顶层盖型、BIN 来源不含盖型和箱型）的在途动作才允许原工作线 ARM02 报扫码。新供箱动作必须由独立扫码站上报。准入暂停期间保留原回执，不派发新的物理动作。
6. 新增的扫码、过渡位和退箱设备会改变本地 MOCK 绑定。已有旧测试线需使用新的隔离库重建，准备脚本不会覆盖旧配置。

### 回调接入

v1.19 未定义签名串。以下是本项目提供的可选对接约定，设备方或可信网关需先验证样本。生产网络仍通过网关限制来源并使用 TLS。仓库 nginx 示例默认拒绝回调，请在独立站点配置中只放行可信来源，禁止直接暴露后端。

- ECS_CALLBACK_SIGNERS 为设备编码到 app_id 和 app_secret 的 JSON 映射。密钥至少 32 个字符，由密钥管理服务注入，不放入文档或仓库。非 local 工作线准入检查所有绑定设备是否均已配置。非 local 环境中，开箱机新事件按锁定的设备绑定确认所属业务，Result 按原命令归属和设备确认，缺少签名配置时返回 403。设备换绑后仍需保留在途命令的原设备密钥。其他业务未配置签名的设备保持原有接入规则。
- 事件和 Result 请求头分别携带 X-App-Id、X-Timestamp（本次请求 UTC 毫秒，允许正负 300 秒）和 X-Signature。每个请求头只能出现一次。签名使用 app_secret 的 UTF-8 字节作为 HMAC-SHA256 密钥，输出小写十六进制。签名输入按 app_id、时间戳、完整请求路径、原始 JSON 字节顺序拼接，各段之间放单个 LF，不另加末尾换行。路径示例为 /api/v1/callback/event。
- 重试时可刷新请求头时间与签名，保持原始事件与 Result 正文不变。签名错误返回 403，不创建业务回执。HTTP 成功后仍需核验事件是否匹配、命令结果及任务状态。

## 启动

各终端使用同一套本地配置，确认 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET_KEY` 已配置。不要使用现场库。以下目标配置仅用于独立联调环境。

```sh
export ENVIRONMENT=local
export OPENING_ECS_LINES='{"OPEN-MOCK-01":{"completion_device":"MOCK-CLOSE","pcs_per_board":2,"load_contract":"OPEN_ONLY_THEN_LOAD_RESULT_AFTER_TRANSFER","exception_notify":true,"report_carton_opened":true}}'
export RELIABLE_TARGETS='{"targets":{"wms-transport":{"base_url":"http://127.0.0.1:8000","protocol":"wms-transport"},"wms-facts":{"base_url":"http://127.0.0.1:8000","protocol":"wms-facts"},"wms-decisions":{"base_url":"http://127.0.0.1:8000","protocol":"wms-decisions"}}}'
uv run alembic upgrade head
# 下列四条命令分别在独立终端运行
uv run python -m scripts.opening_ecs_mock --prepare-line --port 18081 --wes-port 8000
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
uv run celery -A app.tasks.celery_app worker -l info
uv run celery -A app.tasks.celery_app beat -l info
```

`--prepare-line` 在 local 库中创建 OPEN-MOCK-01 和八台回环设备。配置相同可重复运行，已有绑定冲突时拒绝覆盖。WMS MOCK 使用产品 548，上盖整箱 22 片，下盖整箱 16 片。

## 工单操作

用拥有 `dev:ecs:send_real` 权限的本地账号登录，将访问令牌放入环境变量 TOKEN。可在 WES 的 /docs 操作，或执行下列命令。

```sh
tasks=http://127.0.0.1:8000/api/v1/dev/opening-machine/wms/tasks
ecs=http://127.0.0.1:18081/mock
curl -H "Authorization: Bearer $TOKEN" --json '{"task_id":"HTTP-001","upper_qty":5,"lower_qty":3,"dispatch_sequence":1}' "$tasks"
curl -H "Authorization: Bearer $TOKEN" "$tasks/HTTP-001"
curl "$ecs/commands"
```

启动前可用 `PUT /{task_id}/quantities` 提交 `{"task_version":2,"upper_qty":8,"lower_qty":4}`，版本每次递增 1。也可用 `POST /{task_id}/cancel` 取消。若要测试这两个操作，可先暂停 worker。相同请求重试复用操作号，出现暂时故障后应先重试原请求。

## 核对整箱出库

示例开启 `report_carton_opened`，通过可靠 facts 链路发送 `opening_machine.carton.opened@v1`。
这是联调报文，现场默认关闭。确认 WMS 接口及唯一出库渠道后再启用。开箱命令沿用登记时的配置。
扫码允许后查询工单，`outbound_cartons` 中应无该箱。回传原开箱 SUCCESS，先不发送到箱事件，
轮询工单直至该箱出现，核对 `command_code`、`operation_id` 和 `outbound_qty`。
首单上盖 5 片、下盖 3 片，对应整箱出库 22 片和 16 片。重复成功不增加出库记录。
第二单取用余箱时 `outbound_cartons` 应为空。供料汇总仅用于工单结算，不需要后续放料确认。

## 手动驱动 ECS

从命令列表读取当前 command_code，替换下例 CODE。每条命令收到 ACK 后仍需单独回传 Result。需要事件时再发送 event，URL 中的 CODE 使用当前动作命令号。扫码和各次到位事件中的 `source_command_code` 都填这只纸箱最初的 ARM01 取箱命令号，跨工单保留。

```sh
curl --json '{"result":"SUCCESS"}' "$ecs/commands/$CODE/result"
curl --json "{\"device_code\":\"MOCK-SCAN1\",\"data\":{\"source_command_code\":\"$CODE\",\"location\":\"OP-STATION_SCAN1\",\"barcode\":\"BOX-UPPER\"}}" "$ecs/commands/$CODE/event"
```

| 命令 | 成功后需要的事件 |
| --- | --- |
| PICK_AND_PUT | 发送上述扫码事件，下盖换用新条码 BOX-LOWER |
| OPEN_CARTON | 可先由 MOCK-ROLL 上报 OP-BUFFER_BEFORE_WORK，确认没有新的取料命令。随后由 MOCK-WORK 上报到达 OP-WORK01 |
| CARTON_LOAD_REQUEST | 第一种盖型有余箱且需要让位时，由 MOCK-BUFFER 上报到达 OP-BUFFER01。最后一箱留在工作位 |
| MOVE_BACKWARD | MOCK-WORK 上报缓存箱已到达 OP-WORK01 |
| TASK_COMPLETED | 无，等待 WES 消费成功 Result 释放工作线 |

工作位到达的 event 请求示例，按实际命令替换来源、条码和盖型。缓存位到达需同步更换设备、位置，并在 data 中加 `"buffer_no":1`。

```json
{"device_code":"MOCK-WORK","data":{"source_command_code":"原ARM01命令号","location":"OP-WORK01","carton_id":"BOX-UPPER","barcode":"BOX-UPPER","cover_type":"UPPER"}}
```

工单查询出现 supply_report_operation_id 后执行 `curl -X POST -H "Authorization: Bearer $TOKEN" "$tasks/HTTP-001/complete"`，再回传 TASK_COMPLETED 成功。第二单改用 HTTP-002、序号 2、上盖 17、下盖 13，应先取工作位下盖，再回推上盖并取完，无须新开箱。

## 异常与恢复

升级到 `om_wait_reason_20261227` 后，工单查询的 `wes_wait_reason` 返回 WES 当前记录的等待原因。普通的设备回执等待也可能返回空值，不能据此判定任务完成。

| 等待原因 | 处理方式 |
| --- | --- |
| `ECS_CONTRACT_UNCONFIRMED`、`ECS_BINDING_INCOMPLETE`、`ECS_AUTH_UNCONFIGURED` | 分别核对工作线扩展合同、设备绑定及验签配置 |
| `LOAD_COMMAND_UNSUPPORTED` | 未能创建取料命令，恢复后重新核对原开箱成功回执及冲突，再登记取料。禁止重复开箱 |
| `PICK_RESULT_UNCONFIRMED`、`LOAD_QUANTITY_DISCREPANCY` | 成功回执内的取箱或取料数据矛盾，暂停出库或结算 |
| `LOAD_TRANSFER_UNCONFIRMED` | 实际命令并非独立取料，或历史动作记录了开箱回退。禁止凭开箱成功结算，核对原取料证据 |
| `BOTH_POSITIONS_OCCUPIED` | 两处均有余箱，工作位取料后仍有余料且还需另一盖型。未启动的工单保持排队，可按 WMS 实际需求改量或取消。历史已启动工单保留原启动记录，暂停新增取料。核对两处实际余量与位置，解除阻塞后自动复查 |
| `CARTON_PRODUCT_MISMATCH` | 余箱产品与新工单不同，启动前核对换型及清场 |
| `OUTBOUND_REJECTED` | WMS 明确拒绝开箱，保留原扫码、校验引用和拒绝原因。只在 NG_BUFFER 上报原供箱命令的 REJECTED_CARTON_REMOVED 后重算缺口。NG 指令转发路径尚待确认 |
| `REMOVAL_UNCONFIRMED`、`REMOVAL_OUTBOUND_CONFLICT` | 已收到移除，原箱码校验申请缺失或 WMS 已允许开箱。保留原动作，核对实物和出库记录，禁止自动补箱 |
| `INVALID_OUTBOUND_DECISION`、`CARTON_ALREADY_REGISTERED`、`OUTBOUND_DELIVERY_FAILED` | 分别核对校验结果、重复纸箱或已终止的投递。暂时性 503 沿原请求重试 |
| `CARTON_VALIDATION_CONFLICT` | 另一供箱动作已为同箱码发起校验。核对两线扫码记录和 WMS 原请求，禁止重复校验。若升级前已有多个在途请求，暂停自动开箱 |
| `ACTION_RESULT_CONFLICT` | 供箱、开箱、取料或回推命令的回执待核对。保留原命令，不重复扣量。末次取料结算后、创建汇总前出现冲突时保留已结算数量，暂停发送供料汇总 |
| `LEGACY_SUPPLY_UNCONFIRMED` | 历史工单汇总或工作位余箱复用缺少结算证据。按箱号核对每次取料、各原工单累计扣量和 ECS Result。末两次取料同毫秒且无法判定先后时暂停复用 |
| `MULTIPLE_ACTIVE_TASKS` | 同线存在多张已启动或待收尾工单。核对原启动、在途动作和收尾记录。系统继续结算原回执，恢复唯一执行工单前不新增供箱或取料 |
| `LEGACY_CACHE_UNCONFIRMED` | 即使已标记为 `CACHED`，若历史余箱的原取料命令、成功回执、数量或动作顺序无法核实，也暂停准入和回推。核对缓存位条码、原工单和最后一次移动，禁止用新箱替代或重复扣量 |
| `AMBIGUOUS_OPENING_ACTION` | 同一工单有多个未结动作。保留原命令，核对在途纸箱和设备执行记录，禁止自动补箱 |
| `LOAD_QUANTITY_EXCEEDED` | 单箱计划取料超过 2000 片。余箱在启动前拦截，可改量或取消。已启动工单保留原箱及关联请求，等待核对，不自动拆单 |
| `SUPPLY_REPORT_UNCONFIRMED` | 已收完成通知，但原汇总尚未发出、明确被拒绝或缺少投递依据。保留明细及工作线，核对原请求 |
| `CLOSE_RESULT_CONFLICT` | 消费收尾结果时发现原命令待核对，保持工作线占用，禁止启动下一单 |

历史漏绑时收到的未注册移除事件可能已经 ACK。补绑和验签配置恢复后，原事件重放仍返回历史 ACK。
须由现场重新核实实物移除，再由已绑定的 NG_BUFFER 上报本次核实事件，沿用原供箱命令号。
禁止改写旧回执或仅修改旧时间戳。未取得新的可信确认时继续等待。

WMS 拒绝和原纸箱移除两项事实可乱序到达。两者齐备后解除该次条码占用，允许重新供箱并以新请求校验，保留原校验和移除记录。历史供箱动作已扫码且 pending 已清除时，仍按原供箱命令保留首次移除凭据。若开箱或取料已登记，迟到移除会触发 REMOVAL_OUTBOUND_CONFLICT，暂停后续调度和工作线释放。已登记命令仍可能执行，须核对 ECS 实物动作及原回执。WES 不主动发送未确认的 NG 退箱指令。当前没有通过 MOCK 强制解除拒绝或收尾冲突的入口。

- 用 `PUT /mock/available?value=false` 令 ECS 拒收新投递，再设为 true，观察原命令重投。WMS 可用带令牌的 `PUT /api/v1/dev/mock-wms/mode` 切换 `{"mode":"unavailable"}` 和 `{"mode":"accept"}`，该开关影响同一进程全部 WMS MOCK 请求。
- 延迟扫码或到位时，确认后续命令未下发。补发匹配的事件后继续；重复提交同一成功 Result 不应重复扣量。
- 取料失败时发送 `{"result":"FAILED","error_detail":{"code":"BUFFER_BUSY","msg":"occupied"}}`。对 EXCEPTION_NOTIFY 可回传 `{"result":"SUCCESS","clearance":{"resolution":"CLEARED","operator_note":"checked"}}`。清除报警后仍需核对原任务，原命令再报 SUCCESS 返回 409。请在独立用例中验证此分支。

设置独立的 TEST_DATABASE_URL 后运行 `uv run pytest -n0 -q tests/businesses/test_opening_machine_callbacks.py -k http`。测试在两个回环 HTTP 服务间传输，显式驱动可靠投递和待办推进，不依赖 Celery 定时调度。

## 跨版本余箱与分页验证

在独立 PostgreSQL 测试库运行以下用例。测试会在临时库中切换迁移版本，不要对现场库执行降级。

```sh
uv run pytest -n0 -q tests/businesses/test_opening_machine_callbacks.py -k 'upgrade or consecutive_orders or waiting_orders'
```

- 旧版先记录缓存到位再完成扣量时，纸箱可能保留 `OP-BUFFER01` 和 `AT_WORK`。WES 在调度前核验原取料动作、成功回执及结算数量，只恢复缓存状态。首单上盖 22 片取走 10 片，下单取完工作位下盖后应回推剩余 12 片上盖，不再向 ARM01 请求新上盖。
- 旧纸箱缺少来源命令时，缓存事件仍须引用真实取料命令。只有原请求使用该工单号作为旧版来源且其他证据一致时才自动恢复。不要把工单号填入 ECS 到位事件代替命令号。
- 每轮扫描按工单 ID 分页，每页默认 100 条，独立提交。前 100 条持续等待时，后续页仍应处理已有收尾和其他工作线的任务。重复唤醒不应新增第二条收尾命令。

## 持续运行的 worker 与 Beat 整机回归

给 `TEST_DATABASE_URL` 配置可创建临时数据库的独立 PostgreSQL 测试账号，给 `TEST_REDIS_URL` 配置独立 Redis 测试实例或当前测试道专用的 Redis 库。两者缺一会跳过测试。不要指向业务库。无需预先启动 API、worker、Beat 或 ECS MOCK。

```sh
uv run pytest -n0 -q -rs tests/tasks/test_opening_machine_worker.py
```

测试在临时 PostgreSQL 库上执行真实迁移，启动独立的 WES API、ECS MOCK、Celery solo worker 和一个 Beat 进程。WMS MOCK 仍由 WES API 单进程托管。测试只启用开箱机的原 5 秒计划，使用独立队列和随机回环端口。测试通过 HTTP 下单、控制故障和发送回调，由 API 内置 Sender 投递，worker 推进业务。测试端不调用业务推进或投递方法。

- 首单让 ECS 接收命令和 WMS 纸箱校验分别返回 503，恢复后核对原请求。扫码延迟时，等 worker 成功执行一次 Beat 任务，再确认没有提前开箱。
- 首单取上盖 5 片、下盖 3 片，核对重复回执和两处余量。第二单先提交上盖 17 片、下盖 5 片，确认两个位置占用时工单保持排队。将下盖目标改为 13 片并递增版本后，先用工作位下盖 13 片，再回推上盖 17 片。回位成功后跨一次定时推进仍须等待到位事件。核对两单完成、两箱耗尽和工作线释放。
- 最后用新工单模拟供箱失败。清除报警后，同命令再报成功应返回 409，任务仍待核对，不扣数量、不提交汇总。

每次运行的 pytest 临时目录中保留 api.log、ecs.log、worker.log 和 beat.log。测试结束后自动停止子进程，清理专用队列和临时业务库。Redis 中 API 的限流键按原 TTL 到期。
