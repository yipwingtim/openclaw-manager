# Manager Control

`manager-control` is the internal metadata authority for the
`manager-user-web`, `manager-admin-web`, and `manager-executor` services.
It is attached only to `manager-net` and has no published host port.

The split user and admin Web services use this API for authentication,
sessions, instance authorization, and execution job creation. They do not
mount SQLite directly.

## Authentication

Each caller has a separate bearer token:

```text
MANAGER_CONTROL_USER_WEB_TOKEN
MANAGER_CONTROL_ADMIN_WEB_TOKEN
MANAGER_CONTROL_EXECUTOR_TOKEN
```

Protected endpoints fail closed when no tokens are configured. Tokens must be
different high-entropy secrets and must not be committed to the repository.

## API scope

```text
GET    /health
GET    /internal/v1/users/{user_public_id}/instances
GET    /internal/v1/admin/instances
GET    /internal/v1/instances/{instance_public_id}
GET    /internal/v1/executor/instances/{instance_public_id}
GET    /internal/v1/instances/{instance_public_id}/members
POST   /internal/v1/instances/{instance_public_id}/members
PUT    /internal/v1/instances/{instance_public_id}/members/{user_public_id}
DELETE /internal/v1/instances/{instance_public_id}/members/{user_public_id}
GET    /internal/v1/operations
POST   /internal/v1/execution-jobs
GET    /internal/v1/execution-jobs
POST   /internal/v1/execution-jobs/claim
GET    /internal/v1/execution-jobs/{request_id}
PATCH  /internal/v1/execution-jobs/{request_id}
GET    /internal/v1/auth/session
DELETE /internal/v1/auth/session
GET    /internal/v1/auth/identity
POST   /internal/v1/auth/local-login
POST   /internal/v1/auth/external-login
POST   /internal/v1/auth/emergency-login
```

User-facing member operations require
`X-Actor-User-Public-Id`. Control resolves that UUID to an active platform
user and enforces instance ownership or membership from SQLite. Platform
administrators do not receive implicit access to instance content.

Owners may manage all member roles. Managers may manage only operators and
viewers. Member mutations and their audit records commit in one transaction.

Only the admin service may create allowlisted execution jobs. This PR permits
`instance.start`, `instance.stop`, and `instance.restart`; each action accepts
only its documented fields. The executor atomically claims the oldest queued
job, resolves its instance runtime identifier on the control service, and may
advance job state, while full task history remains admin-only. Reusing a
`request_id` with identical semantics returns the existing job; conflicting
reuse is rejected.

`manager-executor` processes one claimed job at a time. It prechecks start and
stop state, retries failed Adapter calls up to
`MANAGER_EXECUTOR_MAX_ATTEMPTS`, and records progress, heartbeat, output, and
the terminal result through `manager-control`. It accepts no container name or
shell command from callers and has no direct metadata database mount. Control
allows only one running job and requeues it after
`MANAGER_EXECUTOR_STALE_SECONDS` without a heartbeat, so executor restarts do
not leave the queue permanently blocked. Set this timeout above the longest
single Adapter operation.

Resource usage is collected by `manager-executor-api` as part of the explicit
activity-snapshot workflow. `GET /internal/v1/admin/instances` reads the latest
stored snapshot only, so a slow instance filesystem cannot block Control.

## Deployment

Set three independent tokens in `config/openclaw-manager.env`, then build and
start the internal service:

```bash
cd services
docker compose up -d --build manager-control
docker compose ps manager-control
docker compose logs --tail=100 manager-control
```

Start the executor after control is healthy:

```bash
docker compose up -d --build manager-executor
docker compose ps manager-executor
docker compose logs --tail=100 manager-executor
```

The service requires metadata schema v8. It does not run migrations.

## 网络访问控制（草稿与单节点 P0 发布）

管理员进入 **资源管理 → 网络访问控制**（/admin/egress）。保存仅更新草稿；须单独发布并由节点执行才会改变权限。页面中的“允许”不代表网络已连通。产品范围由实例元数据决定，不按产品名过滤。详见[完整设计](agent-egress-design.md)和[技术选型](agent-egress-selection.md)。

1. 在“网络区域”逐项添加，或导入 UTF-8 CSV（可带 BOM，每批最多 200 条，请求体上限 64 KiB）。CIDR 必须对齐；domain 仅精确匹配，suffix 包含根域与下级域。同名区域可逐条添加同级 CIDR；同类型规范目标须唯一。导入追加，错误整批不保存。
2. 在“资源目录”登记精确服务域名、80 或 443 和限定 IP/CIDR。目录内域名需显式授权，即使目标在公网也不回退到默认放行。展开条目可编辑或移除；已绑定的资源须先在相关实例取消勾选并保存。每个目录最多 1000 条。
3. 选择有效或停止的实例，点击“查看草稿”，选择模式与授权服务并保存。无绑定默认拒绝业务访问；重点保护允许未分类公网 Web，严格模式仅允许已授权端点。P0、环回、链路本地等保留地址始终拒绝。已不可用实例可在“已配置实例”解除旧绑定。
4. 输入目标域名、端口和全部解析 IP（英文逗号分隔，最多 16 个），模拟已保存版本。不会执行 DNS 或网络请求。示例中给 A 授权 library.example.edu:443，限定 10.20.0.8；该地址可匹配，10.20.0.9 或混入 P0 地址则拒绝。模拟不验证真实 DNS、别名链、隧道或入口身份。

```csv
name,level,kind,value
管理区,P0,cidr,10.20.1.0/24
数据中心,P1,cidr,10.20.0.0/16
校内域名,P2,suffix,example.edu
```

内部 GET/POST /internal/v1/admin/egress 仅接受 manager-admin-web 及有效管理员身份。POST 带当前 revision 字符串，action 为 zone、resource、remove_zone、remove_resource、import、bind、unbind 或 preview；并发冲突返回 409，刷新后重试。草稿按实例 public_id 关联，复用 auth_settings 的 egress.preview.v1 键（JSON），无需迁移；与操作摘要同事务保存。preview 仅读取。变更审批、实际访问审计和多节点状态尚未接入。

### 单节点 P0 执行（默认关闭）

风险：规则影响所有以专用租户池地址为源、经过宿主机 IPv4 prerouting 的原方向流量，包括共享服务从该地址发起的连接。不是进程身份隔离。宿主机自身出站、代理代访、其他网卡、IPv6、绕过常规内核转发的流量不在保证范围内。先在隔离节点确认各产品只有受管出口，Nginx 和模型代理通过独立管理网络访问上游。禁止共用租户地址池或复用本脚本的专属表 ip ocm_egress_p0。

1. 控制面和节点使用相同 OPENCLAW_TENANT_SUBNET_POOL（专用 RFC1918 IPv4 池）及 OPENCLAW_EGRESS_REQUIRED_CIDRS（逗号分隔的必要依赖 IP/CIDR，含 DNS、模型和认证等，需人工核实完整性）。未配置、重叠、空列表、默认路由、IPv6 或 P0 域名均不能发布。已有草稿无需迁移。
2. 页面核对全量禁止列表，勾选确认发布。publish 携带 revision 和 confirm=yes，保存 egress.p0.v1 快照并记录操作者。新版本替换旧列表，移除即放宽；回退需重新编辑并发布，不支持清空全部。P1/P2、授权与严格模式仍仅模拟。未运行执行脚本时，发布不会改变网络。
3. 在同一 Linux 节点使用可信、仅管理员可写的代码与环境，Python 3.10+、本机 Docker、支持 -y 的 nft 和同一元数据库（Postgres 需 psycopg）。仅传入上述两个变量及必要数据库配置；SQLite 必须指向同一宿主机文件，注意写权限及日志文件属主。先以有 Docker 和防火墙管理权限的账号运行 python3 scripts/enforce_egress.py，只读核对并对差异执行 nft -c；退出 1 表示未核验，首次缺表也如此。
4. 确认隔离测试范围后，以同一受信环境运行 python3 scripts/enforce_egress.py --apply。可在节点已有调度器每分钟执行一次该命令，使用绝对路径。脚本检查租户网络标签、驱动及地址池，校验后按事务替换专属表，连接跟踪区分回包，在 Docker 地址转换前后匹配。回读一致才回报 egress.p0.report.v1；超过 120 秒未刷新显示未知。失败先检查节点日志和专属表，不要清空全机规则。停止调度不会移除现存规则。
5. 用隔离测试服务核对禁止目标、普通公网、入口回包和模型访问，再重启及重建实例复测。规则不绑定容器 ID，池内换址仍匹配。节点重启或防火墙被清空后，恢复规则前须暂停实例启动；周期检查无法消除这段窗口。页面仅核验规则，不证明实际数据路径或全校覆盖。
