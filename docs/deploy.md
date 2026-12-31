# 联调服务器部署手册

本文只描述当前联调服务器的发布、验证、源码挂载更新和回退流程。

## 部署环境参数

本文使用以下变量表示部署环境中的实际值。执行命令前，在当前部署目录或包外配置中设置它们。

| 变量 | 含义 |
| --- | --- |
| `DEPLOY_ROOT` | 发布根目录 |
| `COMPOSE_PROJECT_NAME` | Compose 项目名 |
| `DEPLOY_HOST` | 部署主机名或地址 |
| `PUBLIC_HOST` | 对外网页入口 |
| `INTERNAL_HOST` | 内网页面入口（如有） |
| `WMS_BASE_URL` | WMS/Transport 基础地址 |

站点密钥、数据库密码、Redis ACL、nginx 配置和前端制品保存在包外共享配置中。不要把它们提交到仓库，也不要复用其他系统的 Compose 项目、数据库、Redis、网络或数据卷。

## 发布前检查

1. 在构建机选择干净提交，确认目标架构为 `linux/amd64`。
2. 确认没有新增或修改依赖、Dockerfile、运行时、环境变量、Compose、nginx、前端制品或 Alembic migration。出现任一项时，使用完整固定制品流程。
3. 确认服务器上的 `shared/.env`、站点 nginx 配置和 Redis ACL 已存在。不要用发布包覆盖这些文件。
4. 确认当前版本、上一版本和可接受的数据库备份仍可回退。
5. 记录当前镜像、迁移版本、服务状态和待发送消息。发现发送中或不确定消息时，先调查再重启。

## 固定制品发布

### 1. 构建和校验制品

在构建机执行。`<提交短 SHA>` 和 `<发布标识>` 替换为实际值。

```bash
uv run python scripts/release_bundle.py prepare \
  --image 'enterprise-backend:integration-<提交短 SHA>' \
  --output 'releases/integration-<提交短 SHA>'

python3 scripts/release_bundle.py verify \
  'releases/integration-<提交短 SHA>'
```

制品必须记录源码提交、架构、镜像 ID、Alembic head 和文件摘要。不要覆盖已验收的镜像标签或发布目录。将整个发布目录复制到服务器后再次执行 `verify`。

### 2. 服务器目录和共享配置

目录结构如下。

```text
${DEPLOY_ROOT}/
├── releases/<发布标识>/
├── current -> releases/<发布标识>
├── records/
└── shared/
    ├── .env
    ├── initial-admin.env
    ├── database-access.env
    ├── compose.sh
    ├── docker-compose.integration.yml
    ├── docker-compose.source.yml
    ├── nginx/default.conf
    ├── redis/users.acl
    └── frontend-dist/
```

数据库数据目录由部署环境的共享 Compose 覆盖配置提供。基础 Compose 保留 named volume，便于本地运行和回滚。不要把某个站点的宿主机绝对路径写入发布包内的基础 YAML。

### 3. 加载发布包和 Compose 配置

以下命令在发布目录执行。`compose.sh` 应由包外共享配置提供，并加载当前项目的 Compose 文件组合和环境配置。

```bash
cd ${DEPLOY_ROOT}/releases/<发布标识>
python3 scripts/release_bundle.py load .
ln -s ${DEPLOY_ROOT}/shared/.env .env  # 已存在时先核对链接
. ${DEPLOY_ROOT}/shared/compose.sh

dc config --quiet
dc config --images
```

通过后确认镜像架构、端口、磁盘空间和待使用的共享配置。不要把含密码的完整 Compose 配置写入普通日志。

### 4. 停止应用并备份

已有站点升级必须先停止应用并完成最终备份。首次部署到确认为空的独立数据卷时，可以跳过备份，但仍需保存部署记录。

```bash
# 在原发布目录操作，包含该版本实际声明的所有 Worker。
dc stop nginx beat api
dc stop $(dc config --services | grep -E '^worker(-|$)')
scripts/backup_pg.sh
```

备份失败时保持应用停止，不继续升级。不要执行 `down -v`，也不要停止或清理其他系统的容器、网络和数据卷。

### PostgreSQL 数据挂载

部署环境可以通过包外共享 Compose 覆盖 PostgreSQL 的数据目录。发布包只依赖容器内的 `/var/lib/postgresql/data`，不固定宿主机路径。

首次迁移或变更挂载前，先执行全量备份并记录摘要。迁移时先停止 PostgreSQL，完成 named volume 到部署环境数据目录的最终同步和 `PG_VERSION`、`global/pg_control` 校验，再只重建 PostgreSQL 容器。API、worker、beat、Redis 和 nginx 不应随之重建。

```bash
docker exec <postgres-container> \
  pg_dump -U <db-user> -d <db-name> -Fc \
  -f /tmp/<backup-file>.dump
docker cp <postgres-container>:/tmp/<backup-file>.dump \
  <record-dir>/<migration-id>/<backup-file>.dump
sha256sum <record-dir>/<migration-id>/<backup-file>.dump
```

迁移完成后验证容器挂载、数据库连接、`/ready` 和 worker ping。宿主机目录由 PostgreSQL 容器 UID/GID 管理，普通 SSH 用户可能无法直接读取目录内容，应通过 `docker exec` 或临时只读容器执行校验。

原 named volume 必须保留作为回滚点。回滚时在共享 Compose 覆盖中引用原外部 named volume，再只重建 PostgreSQL 容器并验证数据库和应用健康状态。不要使用新的项目名创建未初始化的卷，也不要在没有恢复演练和明确批准的情况下删除原回滚卷。

### 联调验证记录

每次联调验证应在部署记录中保存使用的 Compose 文件、挂载结果、数据库健康检查、API `/ready`、worker ping、回滚配置检查和备份摘要。部署文档只描述验证步骤，不在仓库中记录站点地址、宿主机路径、数据库大小、备份哈希或其他环境专属值。

### 5. 迁移并启动

```bash
dc run --rm --no-deps migrate alembic upgrade head
dc up -d --no-build --pull never worker worker-immediate worker-periodic worker-recovery
dc exec -T worker celery -A app.tasks.celery_app inspect active_queues --timeout=5
# 核验四个消费者各自订阅的队列后启动 API 和其他通知发布方，再启动 Beat。
dc up -d --no-deps --no-build --pull never --wait api nginx
dc exec -T api python -c "import urllib.request as u; u.urlopen('http://localhost:8000/ready')"
dc up -d --no-deps --no-build --pull never beat
dc ps -a
python3 scripts/release_bundle.py check . --project "$COMPOSE_PROJECT_NAME"
```

确认 `migrate` 成功退出，API、四个 Worker、单实例 Beat 状态正常。首次切换队列需要新版 Compose。核对包外覆盖配置中的启动命令、网络、源码挂载和数据库连接预算。各 Worker 默认并发 1，禁用 Redis 预取。

| 服务 | 唯一消费队列 |
|---|---|
| worker | celery |
| worker-immediate | business.immediate |
| worker-periodic | business.periodic |
| worker-recovery | business.recovery |

旧 Worker 应先优雅退出。保留原队列和租约自然消化，勿清理、搬运或重发。验收时同时看四个队列、unacked、复查执行及同一业务扫描是否重叠。回退到单队列版本前先停 Beat 和发布方，让新消费者排空专用队列及在途任务，核实无补扫待发后再停 Worker。若无法排空，保留新版消费者和现有数据并排查。

已有历史库如果涉及 schema 重建、历史表退役或 SMT 主表切换，先按对应迁移手册执行，不要直接套用上面的通用 `upgrade head`。

### 6. 验证服务

先检查容器内部 API，再检查两个网页入口。

```bash
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5

curl --noproxy '*' --fail "${PUBLIC_URL:-http://${PUBLIC_HOST}}:${NGINX_PORT:-80}/docs" -o /dev/null
curl --noproxy '*' --fail "${PUBLIC_URL:-http://${PUBLIC_HOST}}:${NGINX_PORT:-80}/openapi.json" -o /dev/null
curl --noproxy '*' --fail "${INTERNAL_URL:-http://${INTERNAL_HOST}}:${NGINX_PORT:-80}/docs" -o /dev/null
curl --noproxy '*' --fail "${INTERNAL_URL:-http://${INTERNAL_HOST}}:${NGINX_PORT:-80}/openapi.json" -o /dev/null
```

`ENVIRONMENT=local` 时，Swagger 和本地调试入口按当前配置开放。真实 ECS 命令、WMS 请求和现场设备动作需要单独的权限、合同和验收，不因 `/ready` 或 Swagger 可用而视为完成。

登录、刷新、退出、权限、审计和 Celery 队列至少各做一次只读或低风险验收。不要用业务请求验证真实 WMS 目标的连通性，也不要向现场设备发送测试命令。

### 7. 切换当前版本

所有检查通过后，在同一服务器上切换指针并保存发布记录。

```bash
ln -sfn "releases/$(basename "$PWD")" ${DEPLOY_ROOT}/current
date -u +%Y-%m-%dT%H:%M:%SZ > ${DEPLOY_ROOT}/records/<发布标识>.completed-at
```

保留当前版本、上一版本、站点配置副本和最终数据库备份。部署成功只表示本次服务检查通过，不表示完整业务闭环或现场物理验收完成。

## 联调源码挂载快速更新

该流程只用于当前联调服务器的 Python 代码或测试脚本更新。它不替换固定制品，也不适用于依赖、Dockerfile、运行时、环境变量、Compose、nginx、前端制品或 migration 变更。

### 1. 创建包外挂载配置

`${DEPLOY_ROOT}/shared/docker-compose.source.yml`：

```yaml
services:
  api:
    volumes:
      - ${DEPLOY_ROOT}/shared/source/app:/app/app:ro
      - ${DEPLOY_ROOT}/shared/source/migrations:/app/migrations:ro
      - ${DEPLOY_ROOT}/shared/source/scripts:/app/scripts:ro
  worker: &worker-source
    volumes:
      - ${DEPLOY_ROOT}/shared/source/app:/app/app:ro
      - ${DEPLOY_ROOT}/shared/source/migrations:/app/migrations:ro
      - ${DEPLOY_ROOT}/shared/source/scripts:/app/scripts:ro
  worker-immediate: *worker-source
  worker-periodic: *worker-source
  worker-recovery: *worker-source
  beat:
    volumes:
      - ${DEPLOY_ROOT}/shared/source/app:/app/app:ro
      - ${DEPLOY_ROOT}/shared/source/migrations:/app/migrations:ro
      - ${DEPLOY_ROOT}/shared/source/scripts:/app/scripts:ro
  migrate:
    volumes:
      - ${DEPLOY_ROOT}/shared/source/app:/app/app:ro
      - ${DEPLOY_ROOT}/shared/source/migrations:/app/migrations:ro
      - ${DEPLOY_ROOT}/shared/source/scripts:/app/scripts:ro
```

首次启用时创建目录并确认容器用户可读。

```bash
mkdir -p ${DEPLOY_ROOT}/shared/source/{app,migrations,scripts}
chown -R <deploy-user>:<deploy-group> ${DEPLOY_ROOT}/shared/source
```

### 2. 同步变更文件

只同步实际变更目录，不覆盖 `.env`、站点配置、ACL 或发布目录。

```bash
rsync -a --delete app/ <deploy-user>@${DEPLOY_HOST}:${DEPLOY_ROOT}/shared/source/app/
rsync -a --delete migrations/ <deploy-user>@${DEPLOY_HOST}:${DEPLOY_ROOT}/shared/source/migrations/
rsync -a --delete scripts/ <deploy-user>@${DEPLOY_HOST}:${DEPLOY_ROOT}/shared/source/scripts/
```

### 3. 重建或重启应用进程

首次启用挂载或修改挂载定义时，按顺序重建所有 Worker、API、Beat，每个服务正常后再处理下一个。挂载已经生效后，只同步源码并重启受影响的服务。

```bash
cd ${DEPLOY_ROOT}/current
. ${DEPLOY_ROOT}/shared/compose.sh
dc config --quiet
dc up -d --no-deps --no-build --pull never --force-recreate worker worker-immediate worker-periodic worker-recovery
dc ps worker worker-immediate worker-periodic worker-recovery
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5
dc up -d --no-deps --no-build --pull never --force-recreate api
dc ps api
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc up -d --no-deps --no-build --pull never --force-recreate beat
dc ps beat
```

挂载已经生效后，后续源码更新只需重启应用进程：

```bash
cd ${DEPLOY_ROOT}/current
. ${DEPLOY_ROOT}/shared/compose.sh
dc config --quiet
dc restart worker worker-immediate worker-periodic worker-recovery
dc restart api
dc restart beat
dc ps api worker worker-immediate worker-periodic worker-recovery beat
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5
```

出现以下任一情况时，停止源码挂载流程并回到固定制品发布：新增依赖、Dockerfile、Python 运行时、环境变量、Compose、nginx、前端制品、Alembic migration，或需要可审计回退。

### 4. 开发过程的最小文件更新

源码挂载已经生效后，开发联调只同步实际变更文件。以下示例从仓库根目录生成文件清单，再同步到服务器，不删除服务器上的其他源码文件：

```bash
git diff --name-only <基线提交>..HEAD -- app scripts migrations > /tmp/changed-files.txt
rsync -a --files-from=/tmp/changed-files.txt ./ \
  <deploy-user>@${DEPLOY_HOST}:${DEPLOY_ROOT}/shared/source/
```

如果当前工作区有未提交改动，用 `git diff --name-only` 生成清单；如果同时包含已提交和未提交改动，分别生成清单后合并去重。不要直接同步整个 `app/`、`migrations/` 或 `scripts/` 目录，也不要使用 `--delete`。

同步范围必须包括变更文件的运行时依赖。共享 helper、导入链、配置、模板或多个服务共同使用的模块发生变化时，扩大文件清单并重启所有受影响服务。涉及 migration、依赖、环境变量或 Compose 时，停止快速更新，改用固定制品发布。

同步完成后按顺序重启所有 Worker、API、Beat，每个服务完成后再处理下一个：

```bash
cd ${DEPLOY_ROOT}/current
. ${DEPLOY_ROOT}/shared/compose.sh
dc config --quiet
dc restart worker worker-immediate worker-periodic worker-recovery
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5
dc restart api
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc restart beat
dc ps api worker worker-immediate worker-periodic worker-recovery beat
```

这条流程不重建镜像，但会重启应用进程。数据库、Redis、nginx、WES 容器不应随之重启。

## 回退

回退使用已经保存的旧发布目录和旧镜像。禁止在服务器重新构建旧代码。

1. 先停当前版本的 nginx、Beat 和 API，再按第 5 节排空专用队列并停止所有 Worker。
2. 确认回退点以及回退点之后的数据损失可以接受。
3. 如果恢复数据库，使用已验收的备份恢复工具，并轮换 `JWT_SECRET_KEY`。恢复会丢失恢复点之后的写入。
4. 进入旧发布目录，加载同一组 `shared` 配置和 Compose 覆盖文件。
5. 使用旧包执行迁移检查和 `release_bundle.py check`，再执行 `dc up -d --no-build --pull never --force-recreate`。
6. 验证 `/ready`、worker ping、登录、权限、审计和队列后，再切换 `current`。

不能仅切换 `current` 指针来回退数据库结构。非空数据库禁止自动 downgrade。涉及 schema、历史表或 SMT 主表切换时，先执行对应迁移手册的回退判断。

## 相关手册

- [运行时证据与保留规则](integrations/integration-history.md)
- [SMT AUTO 测试与验收](testing/smt-auto.md)
- [ECS 命令接入](integrations/ecs-command.md)
- [WMS Transport 回调](superpowers/specs/2026-10-22-transport-callback-design.md)
