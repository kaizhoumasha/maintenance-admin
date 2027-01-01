# 新增工作线业务包

**2026-11-03 实施状态。** 手工宿主构造一个绑定原 owner 的 RackDispatch，手工流程与 BIN_Roller 共用此实例。原接收方事务落地事实，提交后唤醒同一 scan_pending，5 秒 Beat 扫描同一待办。详情查询使用 progress/jobs 保留原 cycle 与动作引用。

业务流程与消息先看[工作线业务 API 索引](workline-business-api.md)：SMT 手工入库/出库采用[当前人工线 API 设计](manual-picking-api.md)，粗分机按其独立合同与已交付阶段处理；
当前接入路线见[快速开始](business-development-quickstart.md)，原子受理、独立推进及恢复证据见[事务配方](business-transaction-recipes.md)。
当前业务仅使用模型 WMS send/ECS create、`device_roles` 和 composition 的 `COMMANDS`；
契约变化、支持模型及实测边界见[单一 API 验收](business-development-single-api-acceptance.md)。
原阶段设计与验收保留历史事实，当前接入以本指南和[快速开始](business-development-quickstart.md)为准。
这些平台能力不表示真实业务或供应商/现场已验收。
业务内多代码能力复用已完成[阶段一](../superpowers/plans/2026-10-30-business-components-phase1.md)框架实现：COMPONENTS、共享合同唯一注册和新输入分派，验收证据见该计划末尾。工作线仍只选业务，内部能力不成为运行主体。阶段二已实现 WMS 出站逐请求原业务关联、Transport 原归属与提交后通知，隔离验收通过，见[阶段二记录](../testing/business-components-phase2.md)；手工正式宿主已提交并推送 BIN_Roller 接入源码，最终软件门槛见[手工验收](../testing/smt-manual.md#current-delivery)，未部署。目标边界见[设计稿](../superpowers/specs/2026-10-30-bin-roller-capability-design.md)。

当前已实现公共声明、发现、合同校验、工作线配置和受限运行时接缝，正式业务清单包含 coarse_sorting、smt_manual 和 smt_auto。smt_manual 组合同源 sorting_task 和 BIN_Roller，软件交付边界见[手工验收](../testing/smt-manual.md)。
隔离测试中的两份示例业务不进入生产清单。正式粗分装配成功消费原 MOVE_FORWARD Result 后停在待分配，WMS 业务 NG 停在待 NG 搬运。直分入箱、NG、补换架和仅退架已完成[项目内隔离实现](../superpowers/plans/2026-11-06-coarse-sorting-staged-implementation.md)。粗分正式装配只注册原首段。

以下按 definition → 严格合同 → composition → 子包 service/model → 薄入口 → catalog →
模型加载 → 两线测试说明最小接入方式。示例中的 `<已确认…>`、`Confirmed…` 都是待替换的标记，
不是可注册、可发送的协议或完整业务。尤其不能用空 Payload、空工厂或测试合同补齐正式清单。
可运行的隔离接缝用例见 `tests/businesses/test_workline_business_flow.py`、
`tests/businesses/test_result_consumption.py`；其中业务表由夹具独立创建、最终删除，不加入生产 Base。

## 1. 纯声明 definition.py

只依赖标准库和 `app.businesses.definitions`。设备角色与实际设备码分开，位置槽与实际位置编码分开；
角色/槽 key 使用大写字母开头的大写字母、数字、下划线，最长100字符。对象不可变，汇总必须为 tuple。
不导入服务、Pydantic、ORM、网络或当前配置，不在声明时构造服务。

```python
from app.businesses.definitions import (
    BusinessDefinition,
    DeviceRole,
    InitialEntry,
    PositionSlot,
)

SCAN = DeviceRole(role_key="SCAN", display_name="扫码设备")
INLET = PositionSlot(slot_key="INLET", display_name="入口", position_type="HANDOFF_POSITION")
# 此标记不能通过声明校验；确认实际事件合同后才替换。
SCAN_EVENT = "<已确认事件名>"
DEFINITION = BusinessDefinition(
    code="my_business",
    display_name="业务名称",
    device_roles=(SCAN,),
    position_slots=(INLET,),
    initial_entries=(InitialEntry(kind="ecs_event", name=SCAN_EVENT, device_role=SCAN.role_key),),
)
```

初始 WMS 回调使用 `InitialEntry(kind="wms_callback", name=已确认operation)`，不指定设备角色。
初始入口必须是本业务正式注册；请求 operation 不等于回调入口。不要为展示效果添加未经确认的入口。

## 2. 严格合同 contracts.py / command_contracts.py

先确定入口、业务经过身份、每条请求/结果的完整字段和错误/超时边界，再定义严格模型。
ECS/WMS 入站模型复用 `CallbackPayload`，严格校验类型、默认忽略多余字段；WMS 出站模型复用
`RequestPayload`，严格校验类型、默认忽略多余字段。具体业务须按已确认合同确定是否收紧字段规则。
ECS 参数/结果/错误模型必须满足[命令模型约束](ecs-command.md#模型声明与显式编译)，
在原参数类上用 `@ecs_command(..., device_roles=(SCAN.role_key, ...))` 声明已确认的任务、附录版本和超时。
严格类型模型可保留各自 `extra` 策略，一个模型可供多个角色共享。新字节按模型 JSON 序列化；
忽略的字段不会恢复到请求中。业务不手写绑定或附录，也不调用编译器。
没有确认合同的命令和 operation 不注册。平台可信历史附录仅保留原 Result 校验，不授权新命令。

消息身份用于原收据重放和出站去重；本次业务经过身份用于业务执行/动作和消费进度。保存两者的关联，
原消息重放保持原执行；相同物料明确的新经过使用新的业务经过身份，不能仅按物料码吞掉后续作业。
也不能因等待 UNKNOWN、消息清理或进程重启换身份重发。

## 3. 可信装配 composition.py

固定入口及模型模块路径，引用同一份 `DEFINITION` 和命令模型清单。工厂只构造无作业状态的服务，
不保存活动 session、不访问网络。平台注入 `Capabilities.ecs / wms / transport / session_factory` ；平台依据声明归属处理提交后通知；不新增通用 execute。
API 与 worker 分别传入自己的 session factory；composition 不能导入全局数据库工厂跨事件循环复用：

```python
from .ecs_command import MoveTo
from .definition import DEFINITION

ENTRY_MODULES = ("app.businesses.my_business.ecs_event",)
MODEL_MODULES = ("app.businesses.my_business.models",)
COMMANDS = (MoveTo,)


def build_service(capabilities):
    from .service import MyBusinessService

    return MyBusinessService(capabilities)
```

按实际合同补充 `callback` / `request` 固定模块；不接受用户输入动态 import。目录读取不会调用工厂。
无命令时显式写 `COMMANDS = ()`。catalog 内部编译清单：每个模型至少覆盖本业务一个已声明角色，
所有模型角色必须存在于显式 catalog 的 definitions；本业务仅激活与自己角色的交集。
其他业务未列同一模型时不会获得权限。共享角色/任务冲突、冲突附录或非法来源在资源创建前失败。
升级设备合同时，composition 可在 `HISTORY_COMMANDS` 列出经相同装饰器声明的原命令模型。catalog 只保留其附录用于校验迟到 Result。
仅有文件不会注册；该 composition 必须由 `catalog.entries()` 明确列出。
业务自有来源是 `app.businesses.<business>.<module>`；显式 COMPONENTS 还可引用 `app.businesses._components.<key>.*`。平台固定清单仅加载平台自己拥有的入口。
应用先加载全部正式入口，再交叉校验全部合同，之后才加载 local 入口、构造资源和业务工厂，最后受理请求。
错误业务包使整体启动失败。API 与 worker 读取同一显式清单；非 local 不加载 dev 入口。

### 3.1 业务内部复用多个代码能力

在 composition 中增加可选 `COMPONENTS = (first.COMPONENT, second.COMPONENT)`；其中每项必须是
`app.businesses.components.ComponentDefinition`，key 在本业务内唯一，不允许嵌套组件。这里只说明组合方式，
first/second 不代表已注册业务或待创建的占位包。组件声明资源、初始入口、entry_modules/model_modules、
commands、required_methods 和 requires_progression；自身没有业务码、独立工厂或 PROGRESSION。

catalog 将同键且完整相同的资源合并，资源冲突、输入双重认领、错误模块来源或缺少必要业务推进声明使启动失败。
共享模块及同一源模型/严格合同只加载、编译一次，真正重复注册同键仍报错。合同使用关系按每个业务显式声明的
模块和角色交集编译；命名空间相同不授予未声明入口的权限。有效定义由 catalog.get_definition/effective_definition
返回，工作线保存、目录展示仍只面向业务。

工厂签名不变，由业务工厂为自身构造内部对象，在服务的 `components: Mapping[str, object]` 中按声明 key 暴露，
推荐只读映射；装配校验映射精确匹配和 required_methods 可调用。各业务分别构造实例，不共享活动 session。
业务的无参 async scan_pending 分别调用各内部能力的有界扫描；每分支固定本轮上界，等待某分支不妨碍其他分支。
平台只登记该业务一个服务和推进入口，复用现有任务及 5 秒 Beat。

共享 ECS 薄入口调用 `require_component(ctx, key)`。接收器从绑定锁内的工作线解析 business_code，
通过应用注入的 input_target 解析器核对真实来源和唯一内部目标；未声明消费者按原协议 ACK 留诊断，不执行或广播。
正式共享 WMS 回调须先用原关联记录确定业务，再调用 `bind_callback_business(ctx, business_code)`；同归属重复绑定幂等，
缺失、矛盾或非消费者使回调 REJECTED/INVALID_EVIDENCE，保存点内业务写回滚。不能直接相信 payload 中的业务码。
两类共享入口的提交后通知只携带解析后的原业务码，仍由平台 after_commit 发出；组件不显式发布通知。

新 ECS 意图在原身份查重之后，使用应用注入的 authorize_new 核对实际工作线业务与本业务命令消费者关系。
已有调用同参重入保留原身份、字节、路由、附录和期限，不重跑新动作授权；Result 继续按原命令处理。
阶段二的 WMS 出站结果与 Transport 实际应用结果已沿同一原业务通知，具体本地归属和兼容边界见下文。

本方后续业务统一采用[BIN_Roller 设计](../superpowers/specs/2026-10-30-bin-roller-capability-design.md)：当前状态保存按 [四表设计](../superpowers/specs/2026-11-03-bin-roller-four-table-design.md) 实施，公共箱流部分只声明 bin_roller.COMPONENT，任务合同另组合同源 sorting_task；四点只有组件一个输入目标，SCAN2 同原事务委托本业务生产接缝；业务决定释放、组件登记原命令。普通/drain 都由 RACK_CYCLE 待办推进同一 CTU 生命周期，DRAIN 只管理供架批次/周期引用，不再声明旧两个组件或外置架面模型；生产业务提供任务/供箱/接续上下文，原 progression 不变。物理扫码/原 Transport 结果更新当前事实，旧记录不阻挡新到位；组件不增加手工锁或占位控制。B1～B5 组件本地实现与分项验证、B6 边界核对及 B7 共享声明/隔离测试装配已完成；手工正式宿主/catalog、组件状态迁移已本地交付，供应商/现场整体验收仍未执行，前文框架/下文其他业务事务要求不因此被重写。

BIN_Roller 的 `get_supply_progress` 必须与宿主自己保存的原成员有效/撤销事实一起使用：有效需求要求 feed_complete=true 且 pending=false；未开始撤销可返回 false/false，不要求补造成功。已开始/原 pending 不因撤销跳过，缺预期关联不视为结清；DTO 不提供 withdrawn，宿主不查组件内部表。该进度不等于全局回流或全部架离场，人工完成映射见 [SMT 设计 §7.1](../superpowers/specs/2026-10-31-smt-manual-business-design.md#smt-supply-completion)。

`SupplyProgress.fed_bin_count` 和 `fed_bin_codes` 沿原供箱清单和成功消费游标确认。明确空面或已有证据的零供箱退订为 0，原清单或游标无法证明时为 None。AUTO 和 MANUAL 按箱码和数量核对原任务已受理的 SCAN2 作业。已取消来源的同一箱有经核对的下游旁路时，该旁路仍关联原供箱和扫码。两者用 `release_intent` 核对原 SCAN2 到箱与唯一原放行命令，各自核对生产终局后即可确认，尾箱 Result 独立恢复。

原供箱检查点尚存时，即使该面或任务已关闭，可靠消息清理也保留其原供箱清单，以支持宿主重查计数；检查点沿既有期限和原架责任门禁清理后解除该引用，不延长保留天数。

人工两方向统一为 [smt_manual](../superpowers/specs/2026-10-31-smt-manual-business-design.md)，自动两方向统一为 [smt_auto](../superpowers/specs/2026-10-31-smt-auto-business-design.md)。各宿主分别组合同源 sorting_task 与一份 bin_roller，共用本宿主任务表/队列/服务/工厂/scan_pending；inbound/outbound 只是冻结任务方向及内部生产分支，无独立业务码或 owner。smt_auto 共享任务注册/平台适配/迁移和最终组合由[总计划](../superpowers/plans/2026-10-31-smt-auto-implementation.md)一次交付，保留两个方向各自合同与完成条件。首次 issued 先核对可信工作线业务，后续沿原 task/arrival/动作，不按当前方向重新路由。手工与自动宿主均登记于正式 catalog。AUTO 工作线的物理参数按站点配置，实机联调与现场启用单独验收。

### 3.2 WMS / Transport 原业务归属

运行时为每个业务分别构造绑定 DEFINITION.code 的 WmsRequests 和 TransportService；同一业务的内部能力复用它们。
各业务仍共享原 Outbox、ECS 能力和 session_factory，build_service 签名和 send/get_result、Transport 四方法的调用形式不变。
新增正式业务使用注入的 capabilities，不从 payload、组件 key 或当前工作线重建旧请求的 owner。

WMS 请求的本地 business_key 保存 `business:<业务码>`，不增加 wire 字段。平台注入合同消费者查询端口；
绑定实例发送前核对本业务使用关系，默认全局实例不能发送未绑定业务的正式共享 operation。Outbox 新建、原命中、
并发命中返回原 business_key，业务实例拒绝同一 operation_id 换业务或接管旧 None，不重写原消息。旧业务专属/local
默认实例的 None 行为保留；共享历史记录缺关联时只留诊断，不广播，原 pending 继续负责恢复。

TransportTask.owner_domain 是 nullable 本地字段，四方法的新建与串行/并发重放都核对它；None 不回填。
原 business_key=transport_task_id、input_digest、冻结请求、caller/cycle 和协议保持；公开结果投影增加 owner_domain，
此字段不代替当前业务许可或物理资源门禁。新增迁移 f0b120261030 沿唯一 head；有非空原业务归属时禁止删除该列。

可靠结果端口透传原 operation/business_key；有效非快照终态（含正常完成、本地过期及过期租约维护）提交后通知原业务，
普通重试、失效旧租约完成和回滚不通知。Transport 原 submit 的有效 RECEIVED/202 或 DUPLICATE/200 接纳保存为 DONE 时，
主应用注入的事务回调以原 operation_id 与 business_key=transport_task_id 精确读取原 owner_domain，
经 after_commit 通知原业务；仅外层提交后发布 business_code，不改变原身份、冻结请求或终态回调语义。
接纳只证明提交已受理，不证明运输完成。Transport 继续原 apply_callback 规则，applied_outcome_revision 真正前进时
或新的明确异常架位置保存时也通知原 owner；结果先暂存时不通知，位置事实补齐并应用该结果时通知。
重复/冲突、失败/未知接纳及无已知归属旧任务不猜测或广播；通知失败保留原 pending，由同入口 Beat 恢复，无新增调度器。

## 4. 子包 service.py / models.py

具体业务自己的表保存执行/动作、原设备/工作线/消息/请求/任务身份、持久待办、等待原因和消费证据。
普通模型继承项目 Base，沿唯一 Alembic 链增加迁移；平台不提供通用流程表或补偿器；共享任务壳仅调用业务声明的待办入口。

受理方法只使用 `ctx.session`：解析器已按工作线→设备加锁，再锁业务行。
用 `business_configuration_issue(..., definition_lookup=...)` 校验线与声明；继续核对当前业务许可和合同身份。
默认检查全部必需资源；本点操作可由受信代码指定 `required_device_roles`/`required_position_slots` 的固定 tuple 子集，
只允许有效定义内的 key，未指定的类别仍执行原完整校验。该子集不改变业务归属、绑定快照或当前设备的一致性检查。
稳定拒绝沿原协议返回 Rejected/诊断；临时存储故障向外抛出，由接收器回滚。
原收据、受理状态和待推进依据在受理事务内一起提交。只依赖当前输入、无需前序结果的初始意图，
才可按该业务合同在受理事务登记。处理器不 commit/rollback、不升级隔离级别，也不另开推进写事务。

默认在新业务事实／原结果提交成功后唤醒所属业务，统一调用该业务的待办入口；Beat 对活跃业务每 5 秒尝试投递同一任务兜底，同业务周期租约有效时跳过。
在原 composition 加入 `PROGRESSION = "scan_pending"`，对应 build_service 返回服务的异步方法。
无需异步推进的业务可省略该声明；声明存在时，catalog 校验名称，runtime 校验并绑定可无参调用的异步方法（可含默认 limit 等可选参数）。
业务只在原受理事务保存事实和 pending，不自行提交、请求通知或编写 Celery 装配。

平台按已校验的新输入目标/原业务关联路由通知；WMS 结果使用原本地 business_key，旧专属 None 才沿原 RegistrationSource；Transport 使用原任务 owner_domain，ECS Result 使用原命令 owner_domain。正式业务命令 owner.domain 使用 DEFINITION.code 保持归属一致。
local/平台演示及未声明推进入口的业务不触发正式调度。普通通知只含 business_code，统一任务
`business.advance_pending(business_code)` 创建本次任务的会话工厂及生命周期资源，然后调用声明入口。
即时与 Beat 都调用该入口，粗分为 `scan_pending()` → `advance(scan_id)`。
调度壳不查询业务表、不消费结果、不接管业务事务；共享调度壳替代原来禁止通用 worker 的宽泛约束。

共享 after_commit 仅在最外层提交后发布；保存点释放等待外层，回滚与关闭丢弃通知。
发布异常不改变已提交事实或 ACK。即时发布使用 retry=False、ignore_result=True、独立连接/producer、
0 次连接重试及 1 秒连接/Redis socket 预算。通知丢失、重复或进程重建由原持久 pending 和幂等推进处理。
业务级通知会多检查其他等待记录；按代表性待办量和通知密度记录成本，不能把 MOCK 耗时当作现场容量保证。

Compose 为 `business.immediate`（普通、补扫和定向通知）、`business.periodic`（周期）、`business.recovery`（只读共享复查）分别提供消费者。`celery` 继续消费历史消息和其他任务。切换时，新队列的即时和周期发布租约使用独立键，旧键自然过期。暂停和防误停标记仍按业务共用。

默认情况下，`advance_pending` 在 PostgreSQL 上按 business 获取会话级 advisory lock，涵盖扫描及周期终态判断。即时唤醒、补扫和定向通知等待在先扫描结束，定向通知保留参数，其他 business 可以并行。SMT-AUTO 显式启用 `scoped_pending`，只在发现候选时持有该锁。精确通知先按原操作身份推进，需要补扫时再获取扫描锁。每页在独立短事务中用 `SKIP LOCKED` 复核，按 task_id 分组，单次扫描最多并行推进四组，每项使用独立事务。共享复查只读，不获取扫描锁。每个执行中或等待中的扫描占用一个额外直连，使用 AUTOCOMMIT，退出时关闭该连接。部署需保持数据库会话亲和性，事务池代理不适用。SQLite 仅供单进程测试，不提供跨进程互斥。

普通周期扫描遇锁时最多连续让位三次，每次仅释放本轮租约，跳过扫描和终态判断，保留下轮投递资格。第四次仍遇锁或无法读取让位计数时，Worker 排队等锁，确保持续竞争下仍有完整扫描机会。Redis 按 business 保存让位计数，最后一次让位后 300 秒过期。只有当前执行者成功完成完整周期扫描和终态判断后才在释放租约时重置计数。

共享任务声明和自动 Beat 调度均忽略结果，不订阅结果后端；Beat 使用 Celery 调度器自己的发布连接。周期任务按业务在 Redis 获取 300 秒租约，Worker 原子认领后按执行令牌续租和释放，最多续租 15 分钟。租约到期允许恢复扫描，业务仍须保证重复执行幂等。提交后的即时唤醒不受周期租约限制。

周期扫描成功后，业务的异步 `periodic_terminal()` 只读确认已无需要周期推进的工作，才暂停该业务的周期投递。推进数为零、收到 ACK 或 Result 均不能独立证明终态。没有声明检查方法的业务继续周期扫描。
每次提交后的普通即时唤醒都在 Redis 中原子撤销该业务的停止标记和旧周期执行的停发权限，再按 business 合并。旧周期执行仍可释放自己的租约。即时扫描使用独立的 `celery:immediate-wakeup:dedicated:<business>`，沿用 300 秒租期和最多 15 分钟的续租上限。

- 排队期间，后续通知共用同一次扫描。Worker 认领后，新事件只预留一次补扫。当前扫描退出时，即使发生异常，也由持有执行令牌的 Worker 原子交接并投递补扫。补扫期间的新事件按相同规则处理。
- 带 `operation` 的 SMT AUTO 定向通知需要逐条消费，保留原操作身份和通知时间。X-Ray 的普通通知按业务合并，每个触发操作在提交日志中关联实际扫描的任务 ID。没有合并令牌的历史消息仍按原入口执行。
- 合并状态只用于调度。Redis 不可用时仍尝试直接投递或执行已收到的扫描。投递失败只撤销匹配的排队令牌。进程中断、租约过期或丢通知时，原持久待办、周期扫描及共享复查负责恢复。切换版本时先更新 Worker，再更新通知发布方。

Beat 不查业务库，每 60 秒尝试投递一个共享的 `business.recheck_stopped` 任务。该任务用独立的 300 秒租约去重，消息也在 300 秒后过期。Worker 只读复查已停发的业务，单个业务的查询预算为 5 秒。发现待办、查询超时或失败时，仅当原停发令牌仍匹配才恢复常规 5 秒调度。无待办的业务保留停发标记。
X-Ray 仅剩等待人工处理或外部新事件的记录时可以暂停。此时 `pending` 保留，`next_check_at_ms` 为空，暂停不代表业务完成。新事件重新设置检查时间。存在未来重试时间或未结货架任务时仍需周期扫描。
SMT AUTO 原离场提交已过期且缺少匹配的受理证据时，RackJob 标记 `DEPART_SUBMISSION_EXPIRED`，保留 `RELEASING`、`pending`、原动作、关联消息和 HTTP 证据。此项退出常规扫描，其他可推进工作继续执行。收到匹配的原提交受理证据后，即时唤醒或共享复查可恢复推进。仅收到搬运结果不能替代离场受理。

待办发现用短会话仅定位业务 ID，不消费结果或持有整轮推进事务；粗分固定每轮扫描的 ID 上界，让新增待办由下一次唤醒处理。每条记录的独立 `advance` 创建新 session，在本次推进的任何定位/锁定 SQL 之前配置 REPEATABLE READ：

```python
async def advance(self, execution_id):
    async with self.capabilities.session_factory() as session, session.begin():
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        return await self._advance(session, execution_id)
```

**BIN_Roller 的目标隔离例外（测试宿主与正式手工宿主已本地验证）：** 仅会进入其架流/正常求架检查的原宿主单条独立 advance 首 SQL 前设 SERIALIZABLE，复用原 session_factory/业务幂等/Outbox。判定、登记和消费整笔同入口，不按内部 DRAIN 分支拆事务或另建隔离选择器；原 40001 有界重试包括外层 commit，提交未知仍由原 work 进入完整 SERIALIZABLE 推进，已见原引用就恢复；暂时查空不证明回滚，登记须经完整业务判定/唯一性/集合依赖及最终提交，不新增确认状态。receiver 保留事实/待办及 SCAN2 合法即时意图受理，不消费 drain 业务进度/收批/新求架；短扫描、已有无关纯生产及其他业务不一律升级。不改共享 factory/引擎/连接池默认，沿原连接执行选项关闭后恢复，不复制手工锁或新增任务/连接重置钩子。见[U06 范围及恢复](../superpowers/specs/2026-10-30-bin-roller-capability-design.md#roller-u06-minimal-transaction)。

普通业务沿用以下锁序。手工与 BIN_Roller 共用原推进事务，在 Devices 后按 ID 锁 RackJob，再按固定类型和主键锁宿主事实，最后按 ID 锁 RackAction。涉及共享架的手工 MANUAL_RACK、MANUAL_BIN、MANUAL_COMPLETION 同样在首条 SQL 前采用 SERIALIZABLE。

`advance` 是业务单条推进入口，`_advance` 示意其事务内实现，不是平台接口。扫描调用 `advance` 时不额外包裹整轮事务。先无锁定位原执行的配置，再按工作线（ID顺序）→
设备（ID顺序）→业务动作（固定顺序）取锁、重读和校验当前许可。不得在这些锁内改写/settle/hold
既有命令或消息，避免和先锁命令的发送门禁构成反向等待。结果接收事务先提交，之后再独立推进。
网络请求始终在事务外，下一意图复用原 Outbox 和唯一 Sender。

只通过 `WmsRequests.get_result`、`TransportService.get_result`、`get_submission_acceptance` 和
`list_unclosed_predecessors` 按原身份读取结果，不读取 ReliableMessage/TransportTask 列或 response_raw。
每次前序判断固定完整身份集合及 caller/cycle/资源范围；超过100条分批，跨轮逐个或混合读取也在同一
统一快照事务内进行（通用基线 REPEATABLE READ；上述目标业务相关独立 advance SERIALIZABLE）。快照保证事实曾同时成立，不替代当前许可或物理资源门禁。

在同一推进事务内保存业务更新、已消费的原身份/结果版本/成员范围/必要决定，再登记下一意图。
40001 序列化失败必须回滚并关闭失败 session，新 session 重读完整尚需集合及当前许可，整事务有界重试。
其他临时故障同样不提交部分消费；重试耗尽保留原待办/等待原因，供受控恢复，不能无限忙重试。
推进失败不撤销已提交受理，也不改原 ACK；Outbox 负责提交后的投递重试。

结果保留沿用原期限。消费后保存的整体确定决定可跨重启/消息清理继续使用；尚未保存的证据若已清理，
按 NOT_FOUND/UNAVAILABLE 待核对，不能默认为成功或重新下发。整批 UNKNOWN 的成员投影不能当永久整体
闭合证据，新到更高已应用版本必须重新核对。详细矩阵见[出站结果](outbound-results.md)。

## 5. 薄入口

在业务包内用既有装饰器注册异步双参数函数，处理器只把当前上下文交给具体服务：

```python
from app.businesses.runtime import require_runtime
from app.integrations.ecs_callback import ecs_event

from .contracts import ConfirmedScan
from .definition import DEFINITION, SCAN, SCAN_EVENT


@ecs_event(SCAN_EVENT, device_role=SCAN.role_key, data=ConfirmedScan)
async def scanned(ctx, payload):
    await require_runtime(ctx).services[DEFINITION.code].accept_scan(ctx, payload)
```

ECS 在受理事务提交后 ACK，诊断与受理依据同事务保存，不从 ACK 推断业务推进；WMS 回调处理器返回原 Accepted/Rejected/Conflict。

需要同步决定的 ECS 交互使用独立的 `ecs_request` 入口：

```python
from pydantic import BaseModel, ConfigDict
from app.integrations.ecs_request import CallbackPayload, EcsRequestContext, ecs_request


class Decision(BaseModel):
    model_config = ConfigDict(extra="ignore")
    result: str


@ecs_request("CARTON_VALIDATE", device_role=SCAN.role_key, data=CallbackPayload, response=Decision)
async def carton_validate(ctx: EcsRequestContext, payload):
    ctx.respond(Decision(result="ALLOW"))
```

`ecs_request` 的同步响应与 `ecs_event` 的 `ACK` 分开：需要 WMS 时先提交 Outbox、释放锁再等待，预算用尽返回 503 并保留原等待身份。WMS 出站的 `request/` 目录仍只表示 WES → WMS，不承载 ECS 同步请求。
两种上下文都由控制器可信注入同一 BusinessRuntime。入口不自行创建运行时，不从请求选择服务对象。
同名 ECS 事件可由不同角色使用各自严格 Payload。包式入口按事件小写名/operation 规范化名分文件；
完整规则见[注册指南](registration.md)。

## 6. 显式 catalog

只有完整真实业务准备好后，才在 `app/businesses/catalog.py:entries()` 显式导入其 composition 并返回 tuple。
不要登记本文的 `my_business` 标记、测试业务或空包。未知/重复 code、未声明角色、缺附录、重复命令键、
冲突附录、错误来源/角色/未注册初始入口会使启动失败；历史附录不增加新命令权限。
`GET /api/v1/businesses` 仅为管理员工作线表单提供声明，要求 `asset:workline:read`，不返回工厂或源码。

## 7. 模型加载与迁移

在同一 composition 中列出全部模型模块，`load_business_models()` 由 Alembic env 和测试建表前调用；
不按当前配置工作线决定是否加载模型，不在应用启动 create_all。新增生产模型要加正式迁移，保持单 head。
测试夹具使用独立 MetaData 与显式创建/finally 清理，不能把测试表挂进生产 Base 或迁移链。

## 8. 两线及恢复验收

至少用两条线复用同一业务，绑定不同设备、地址和位置；管理 API 可暂存不完整配置，业务不能开始执行。
再用第二份测试业务验证同名事件按角色选择正确 Payload，单据指定错误业务线应拒绝，不自动换线。

SQLite 覆盖配置 API 和注册/路由接缝；显式独立 PostgreSQL 覆盖实际隔离级别、连接生命周期、受理原子性、
独立推进原子性、合法高版本结果、完整前序/成员/revision、消费前后崩溃、丢通知、重复唤醒、清理、
40001 整事务恢复、重试耗尽，以及配置更新/发送门禁交叉并发。外部只 fake/loopback，默认不连接真实 WMS/ECS。

配置保存成功只代表配置已持久化；可执行还需要业务许可、完整合同/资源和原发送门禁；物理完成要依据
该真实业务的结果/完成合同。测试通过、工厂可构造、ACK、消息 DONE 都不能替代这三个边界。
开发验收与供应商/现场验收分别记录；真实业务注册、供应商和现场验收仍须分别完成。


### 位置类型与工作位额度

`PositionSlot.position_type` 为必填标准库 Literal：RACK_POSITION/HANDOFF_POSITION。业务与组件合并使用完整声明比较，冲突不会被同名 slot 隐藏；业务清单接口只为位置项返回此类型。架位声明允许管理配置额度，不自动提供尚未实现的业务生产能力。宿主经原 production 端口提供当前任务及 `read_supply_order` 的 SourceFaceRef 原序列，共享组件不读取宿主私有表。
