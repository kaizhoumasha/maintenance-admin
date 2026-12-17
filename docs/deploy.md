# 联调服务器部署手册

本文只描述当前联调服务器的发布、验证、源码挂载更新和回退流程。

## 当前服务器

| 项目 | 固定值 |
| --- | --- |
| WARP 访问地址 | `100.96.0.2` |
| 内网访问地址 | `10.24.199.219` |
| SSH | `ssh CANTAISYS@100.96.0.2` |
| 部署根目录 | `/srv/enterprise-backend` |
| Compose 项目 | `enterprise-backend-int` |
| 环境 | `ENVIRONMENT=local` |
| WMS/Transport | `http://10.24.199.217:8285` |

网页和 Swagger 使用以下地址，端口以包外 `.env` 的 `NGINX_PORT` 为准。

- `http://100.96.0.2/`
- `http://100.96.0.2/docs`
- `http://10.24.199.219/`
- `http://10.24.199.219/docs`

PostgreSQL 和 Redis 的宿主机端口只绑定 `100.96.0.2`。内网地址只提供网页入口。不要复用现有 WES 的 Compose 项目、数据库、Redis、网络或数据卷。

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
/srv/enterprise-backend/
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

联调服务器的 PostgreSQL 数据目录由包外共享 Compose 覆盖配置挂载到宿主机，当前路径为 `/srv/enterprise-backend/shared/postgres/data`。基础发布 Compose 仍保留 `pgdata` named volume，便于本地运行和联调回滚。不要把站点宿主机绝对路径写入发布包内的基础 YAML。

`shared/.env` 至少确认以下设置。密钥和密码使用本站点独立值，不复用 WES。

```dotenv
ENVIRONMENT=local
COMPOSE_PROJECT_NAME=enterprise-backend-int
JWT_SECRET_KEY=<联调站点密钥>
ACCESS_TOKEN_EXPIRE_MINUTES=4320
REFRESH_TOKEN_EXPIRE_DAYS=7
POSTGRES_PASSWORD=<联调站点数据库密码>
REDIS_PASSWORD=<联调站点 Redis 密码>
CORS_ORIGINS=
NGINX_PORT=80
FRONTEND_DIST=/srv/enterprise-backend/shared/frontend-dist
SITE_NGINX_CONFIG=/srv/enterprise-backend/shared/nginx/default.conf
```

应用容器通过 `postgres:5432` 和 `redis:6379` 访问依赖。不要把 `100.96.0.2:25432` 或 `100.96.0.2:26379` 写回应用连接 URL。WMS/Transport 目标地址使用 `http://10.24.199.217:8285`，不把接口路径拼进 `base_url`。

### 3. 加载发布包和 Compose 配置

以下命令在发布目录执行。`compose.sh` 会加载当前项目的 Compose 文件组合和共享配置。

```bash
cd /srv/enterprise-backend/releases/<发布标识>
python3 scripts/release_bundle.py load .
ln -s /srv/enterprise-backend/shared/.env .env  # 已存在时先核对链接
. /srv/enterprise-backend/shared/compose.sh

dc config --quiet
dc config --images
```

`config --quiet` 和 `config --images` 通过后，确认镜像为 `linux/amd64`，端口没有冲突，磁盘空间足够。不要把含密码的完整 Compose 配置写入普通日志。

### 4. 停止应用并备份

首次部署到确认为空的独立数据卷时，可以跳过备份。已有站点升级必须先停止应用并完成最终备份。

```bash
dc stop nginx api worker beat
scripts/backup_pg.sh
```

备份失败时保持应用停止，不继续升级。不要执行 `down -v`，也不要停止或清理 WES 的容器、网络和数据卷。

### PostgreSQL 宿主机数据挂载

当前联调服务器的 PostgreSQL 使用宿主机数据目录：

```text
/srv/enterprise-backend/shared/postgres/data
  -> /var/lib/postgresql/data
```

该挂载定义位于服务器包外的 `/srv/enterprise-backend/shared/docker-compose.integration.yml`。本地基础 `docker-compose.yml` 继续使用 `pgdata:/var/lib/postgresql/data`，发布包不绑定联调服务器路径。

首次迁移或变更挂载前，先执行全量备份并记录摘要。迁移时先停止 PostgreSQL，完成 named volume 到宿主机目录的最终同步和 `PG_VERSION`、`global/pg_control` 校验，再只重建 PostgreSQL 容器。API、worker、beat、Redis 和 nginx 不应随之重建。

```bash
docker exec enterprise-backend-int-postgres-1 \
  pg_dump -U admin -d enterprise_backend -Fc \
  -f /tmp/enterprise_backend.before-mount.dump
docker cp enterprise-backend-int-postgres-1:/tmp/enterprise_backend.before-mount.dump \
  /srv/enterprise-backend/records/<迁移记录>/enterprise_backend.before-mount.dump
sha256sum /srv/enterprise-backend/records/<迁移记录>/enterprise_backend.before-mount.dump
```

迁移完成后验证容器挂载、数据库连接、`/ready` 和 worker ping。宿主机目录由 PostgreSQL 容器 UID/GID 管理，普通 SSH 用户可能无法直接读取目录内容，应通过 `docker exec` 或临时只读容器执行校验。

原 named volume 必须保留作为回滚点：

```text
enterprise-backend-int_pgdata
/var/lib/docker/volumes/enterprise-backend-int_pgdata/_data
```

回滚时先停止 PostgreSQL，在共享 Compose 覆盖中使用外部 named volume `enterprise-backend-int_pgdata`：

```yaml
services:
  postgres:
    volumes: !override
      - pgdata:/var/lib/postgresql/data

volumes:
  pgdata:
    external: true
    name: enterprise-backend-int_pgdata
```

再只重建 PostgreSQL 容器并验证数据库和应用健康状态。确认宿主机挂载稳定后也不要自动删除 named volume，除非另行完成恢复演练并明确批准。不要使用新的项目名创建未初始化的 `pgdata` 卷，否则会挂载到空卷而不是原回滚数据。

### 最近一次联调服务器验证

2026 年 12 月 17 日已在 `100.96.0.2` 完成以下验证，结果记录在 `/srv/enterprise-backend/records/postgres-data-migration-20261217135156/`。

- 实际 Compose 文件为当前发布目录的 `docker-compose.yml`、`docker-compose.release.yml`、`docker-compose.site.yml`，以及包外的 `shared/docker-compose.integration.yml`。`dc config --quiet` 通过。
- 渲染后的 PostgreSQL 挂载为 `/srv/enterprise-backend/shared/postgres/data` 到 `/var/lib/postgresql/data`，容器状态为 `healthy`。
- PostgreSQL 容器单独重启后，数据库仍为 `31 MB`，`pg_isready` 通过，API `/ready` 返回 `{"status":"ok"}`，worker ping 返回 `pong`，其他应用容器未重建。
- 使用外部 named volume `enterprise-backend-int_pgdata` 做了回滚配置 dry-run。临时容器解析为 `/var/lib/docker/volumes/enterprise-backend-int_pgdata/_data` 到 `/var/lib/postgresql/data`，验证后已删除临时容器和网络，生产挂载未切换。
- 原 named volume、迁移前数据库备份和校验摘要均保留。迁移前备份的 SHA-256 为 `ef6ce68327fda23af77dcc718003318ab6c3eac18de06266e4419caffa423ab9`。

### 5. 迁移并启动

```bash
dc run --rm --no-deps migrate alembic upgrade head
dc up -d --no-build --pull never
dc ps -a
python3 scripts/release_bundle.py check . --project "$COMPOSE_PROJECT_NAME"
```

确认 `migrate` 成功退出，`api`、`worker`、`beat` 状态正常。已有历史库如果涉及 schema 重建、历史表退役或 SMT 主表切换，先按对应迁移手册执行，不要直接套用上面的通用 `upgrade head`。

### 6. 验证服务

先检查容器内部 API，再检查两个网页入口。

```bash
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5

curl --noproxy '*' --fail "http://100.96.0.2:${NGINX_PORT:-80}/docs" -o /dev/null
curl --noproxy '*' --fail "http://100.96.0.2:${NGINX_PORT:-80}/openapi.json" -o /dev/null
curl --noproxy '*' --fail "http://10.24.199.219:${NGINX_PORT:-80}/docs" -o /dev/null
curl --noproxy '*' --fail "http://10.24.199.219:${NGINX_PORT:-80}/openapi.json" -o /dev/null
```

`ENVIRONMENT=local` 时，Swagger 和本地调试入口按当前配置开放。真实 ECS 命令、WMS 请求和现场设备动作需要单独的权限、合同和验收，不因 `/ready` 或 Swagger 可用而视为完成。

登录、刷新、退出、权限、审计和 Celery 队列至少各做一次只读或低风险验收。不要用业务请求验证真实 WMS 目标的连通性，也不要向现场设备发送测试命令。

### 7. 切换当前版本

所有检查通过后，在同一服务器上切换指针并保存发布记录。

```bash
ln -sfn "releases/$(basename "$PWD")" /srv/enterprise-backend/current
date -u +%Y-%m-%dT%H:%M:%SZ > /srv/enterprise-backend/records/<发布标识>.completed-at
```

保留当前版本、上一版本、站点配置副本和最终数据库备份。部署成功只表示本次服务检查通过，不表示完整业务闭环或现场物理验收完成。

## 联调源码挂载快速更新

该流程只用于当前联调服务器的 Python 代码或测试脚本更新。它不替换固定制品，也不适用于依赖、Dockerfile、运行时、环境变量、Compose、nginx、前端制品或 migration 变更。

### 1. 创建包外挂载配置

`/srv/enterprise-backend/shared/docker-compose.source.yml`：

```yaml
services:
  api:
    volumes:
      - /srv/enterprise-backend/shared/source/app:/app/app:ro
      - /srv/enterprise-backend/shared/source/migrations:/app/migrations:ro
      - /srv/enterprise-backend/shared/source/scripts:/app/scripts:ro
  worker:
    volumes:
      - /srv/enterprise-backend/shared/source/app:/app/app:ro
      - /srv/enterprise-backend/shared/source/migrations:/app/migrations:ro
      - /srv/enterprise-backend/shared/source/scripts:/app/scripts:ro
  beat:
    volumes:
      - /srv/enterprise-backend/shared/source/app:/app/app:ro
      - /srv/enterprise-backend/shared/source/migrations:/app/migrations:ro
      - /srv/enterprise-backend/shared/source/scripts:/app/scripts:ro
  migrate:
    volumes:
      - /srv/enterprise-backend/shared/source/app:/app/app:ro
      - /srv/enterprise-backend/shared/source/migrations:/app/migrations:ro
      - /srv/enterprise-backend/shared/source/scripts:/app/scripts:ro
```

首次启用时创建目录并确认容器用户可读。

```bash
mkdir -p /srv/enterprise-backend/shared/source/{app,migrations,scripts}
chown -R CANTAISYS:CANTAISYS /srv/enterprise-backend/shared/source
```

### 2. 同步变更文件

只同步实际变更目录，不覆盖 `.env`、站点配置、ACL 或发布目录。

```bash
rsync -a --delete app/ CANTAISYS@100.96.0.2:/srv/enterprise-backend/shared/source/app/
rsync -a --delete migrations/ CANTAISYS@100.96.0.2:/srv/enterprise-backend/shared/source/migrations/
rsync -a --delete scripts/ CANTAISYS@100.96.0.2:/srv/enterprise-backend/shared/source/scripts/
```

### 3. 重建或重启应用进程

首次启用挂载或修改挂载定义时，按顺序重建 `api`、`worker`、`beat`，每个服务正常后再处理下一个。挂载已经生效后，只同步源码并重启这三个服务。

```bash
cd /srv/enterprise-backend/current
. /srv/enterprise-backend/shared/compose.sh
dc config --quiet
dc up -d --no-deps --no-build --pull never --force-recreate api
dc ps api
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc up -d --no-deps --no-build --pull never --force-recreate worker
dc ps worker
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5
dc up -d --no-deps --no-build --pull never --force-recreate beat
dc ps beat
```

挂载已经生效后，后续源码更新只需重启应用进程：

```bash
cd /srv/enterprise-backend/current
. /srv/enterprise-backend/shared/compose.sh
dc config --quiet
dc restart api
dc restart worker
dc restart beat
dc ps api worker beat
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5
```

出现以下任一情况时，停止源码挂载流程并回到固定制品发布：新增依赖、Dockerfile、Python 运行时、环境变量、Compose、nginx、前端制品、Alembic migration，或需要可审计回退。

### 4. 开发过程的最小文件更新

源码挂载已经生效后，开发联调只同步实际变更文件。以下示例从仓库根目录生成文件清单，再同步到服务器，不删除服务器上的其他源码文件：

```bash
git diff --name-only <基线提交>..HEAD -- app scripts migrations > /tmp/changed-files.txt
rsync -a --files-from=/tmp/changed-files.txt ./ \
  CANTAISYS@100.96.0.2:/srv/enterprise-backend/shared/source/
```

如果当前工作区有未提交改动，用 `git diff --name-only` 生成清单；如果同时包含已提交和未提交改动，分别生成清单后合并去重。不要直接同步整个 `app/`、`migrations/` 或 `scripts/` 目录，也不要使用 `--delete`。

同步范围必须包括变更文件的运行时依赖。共享 helper、导入链、配置、模板或多个服务共同使用的模块发生变化时，扩大文件清单并重启所有受影响服务。涉及 migration、依赖、环境变量或 Compose 时，停止快速更新，改用固定制品发布。

同步完成后按顺序重启 `api`、`worker`、`beat`，每个服务完成后再处理下一个：

```bash
cd /srv/enterprise-backend/current
. /srv/enterprise-backend/shared/compose.sh
dc config --quiet
dc restart api
dc exec -T api python -c "import urllib.request as u; print(u.urlopen('http://localhost:8000/ready').read().decode())"
dc restart worker
dc exec -T worker celery -A app.tasks.celery_app inspect ping --timeout=5
dc restart beat
dc ps api worker beat
```

这条流程不重建镜像，但会重启应用进程。数据库、Redis、nginx、WES 容器不应随之重启。

## 回退

回退使用已经保存的旧发布目录和旧镜像。禁止在服务器重新构建旧代码。

1. 停止当前版本的 `nginx`、`api`、`worker`、`beat`。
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
