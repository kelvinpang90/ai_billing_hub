# 部署与恢复方案 — T0.9

> ⚠️ **这份文件绝大多数内容尚未落地**，其中不少**只有在生产主机上才做得了**。
> 第 10 节的七件事**已由 Kelvin 拍板**（2026-09-13），答案已并入各节。
>
> 依据：spec §94、§95、§98、§98.1、§99、§112、§123；
> [ADR-0002](adr/ADR-0002-production-datastore-isolation.md)、
> [ADR-0004](adr/ADR-0004-credential-encryption.md)。
> 容量数据来自 [perf-baseline.md](perf-baseline.md)（T0.10）。

---

## 1. 现在有什么、缺什么

| | 状态 |
| --- | --- |
| 七服务 compose 栈 | ✅ T0.6 / T0.7，本地可跑通 |
| 迁移、认证、密码重置、outbox | ✅ T0.1–T0.8 |
| CI（六项必需检查 + 受保护 `main`） | ✅ T0.2 起 |
| 容量基线 | ✅ T0.10 |
| **生产主机上的任何东西** | ❌ 一件都没有 |
| **部署流水线（CD）** | ⚠️ 骨架已写、脚本本地演练过，**但从未在真实 VPS 上跑过**（§9） |
| **备份 / 恢复 / RPO·RTO** | ⚠️ 全量（每日）+ binlog 离机（每分钟，破 RPO 以 err 级别报出）+ PITR 恢复 + cron 已落地，**本地整链演练通过**（§5.2.1、§5.2.3–§5.2.5）；**2026-09-14 在 VPS 上实测 binlog 离机 + PITR 恢复通过**（§5.2.4 末尾），主密钥真解密演练通过（2026-09-15）；每日全量的 cron 已自动跑出过一份（2026-09-14 19:17，按旧时间）；备份与演练的心跳已在生产接通（Healthchecks.io + Telegram，§5.2.6）；R2 保留期规则已配；每周自动恢复演练已上线（§5.2.7） |
| **生产日志与告警** | ❌ 第 7、8 节 |

~~⚠️ `docker-compose.yml` 目前没有任何资源限制~~ —— ✅ **已做**（见 §3.3），ADR-0002 那条收口条件关闭。原文留档：
单 VPS 上这不是洁癖：一个失控的 celery worker 能把 MySQL 挤出内存，而表现出来的是
「数据库莫名其妙重启」。

---

## 2. 生产拓扑（§98、§99）

spec §99 钉死了形态：**单 VPS + Docker Compose，七个服务，没有独立的 staging**。
现在是八个：接口拆成了代码与镜像完全相同的 `api` 与 `api-b` 两个容器，部署时一次只换一个（设计闸门 #916，§9.10）。
ADR-0002 钉死了隔离：**专用 MySQL 与 Redis 容器，不接 `vps_infra` 的共享实例**。

所以拓扑本身没有可选项，要定的是**它怎么接到那台机器已有的东西上**：

```text
Internet
  │
  ▼
infra_nginx（vps_infra，*.acuventech.com 通配符证书，已在跑）   ← **决策 ①A（已定）**
  │  least-privilege 接口，§98 允许但要求「documented」
  ▼
billing nginx（本项目，现在监听 80）
  ├── /            → frontend
  ├── /api/、/healthz → api / api-b（别名 billing_api，轮流接；部署时固定一个，§9.10）
  └── /readyz      → api / api-b（仅私有网段）
        │
        ├── mysql（专用容器 + 专用卷）
        └── redis（专用容器 + 专用卷）
```

### 2.1 接入 `proxy_net`（已落地并本地实测）

VPS 上的约定（`vps_infra` 与 `erp_os` 等项目）：`infra_nginx` 与各项目挂在共享网络
**`proxy_net`** 上，按**服务名**互相访问；TLS 在 `infra_nginx` 终止；各项目**不发布公网端口**。

本平台照这个接，三处改动：

| 改动 | 为什么 |
| --- | --- |
| 边缘服务改名 `nginx` → **`billing_nginx`** | compose 把服务名注册成所挂网络上的 DNS 别名。`vps_infra` 自己的服务就叫 `nginx`，同名会让 `proxy_net` 上一个名字解析到两个容器。`erp_os` 的 compose 里记着同一个坑 |
| **只有** `billing_nginx` 挂 `proxy_net` | 那张网上还有另外八个项目。api / mysql / redis 一挂上去，任何一个项目的容器被攻破都能直接够到我们的数据库和未经限流的 api |
| 宿主机端口**默认只绑 127.0.0.1** | ⚠️ **Docker 发布的端口会绕过 UFW**。绑所有网卡的话，上线后任何人都能用 `http://<VPS>:8080` 明文直连登录接口，完全绕开 HTTPS |

生产上的挂接放在 [`docker-compose.prod.yml`](../docker-compose.prod.yml)，本地开发不用它
（本地没有 `proxy_net`，而它是 external 的，缺了 `up` 会直接失败）。VPS 的 `.env` 加两行：

```
COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml
COMPOSE_PATH_SEPARATOR=:
```

⚠️ 第二行不是多余的：分隔符在 Windows 上默认是 `;`。本地实测不加的话整串被当成一个文件名。

⚠️ 覆盖文件里 `billing_nginx` 的 `networks:` **必须同时列出 `default`**。一个服务一旦写了
`networks:`，compose 就不再自动挂默认网络 —— 只写 `proxy_net` 的话，部署成功、健康检查
也过（它只问 nginx 自己），但每个请求都是 502。

**本地模拟实测**（建一个 `proxy_net`，用挂在上面的容器冒充 `infra_nginx`）：

| 检查 | 结果 |
| --- | --- |
| 按服务名访问 `billing_nginx/healthz` | ✅ 正常响应 |
| 直连 `api:8000` | ✅ `bad address` —— 解析都解析不到 |
| 直连 `mysql:3306` | ✅ 解析不到 |
| `proxy_net` 上的 `nginx` 这个名字 | ✅ 不存在，没有撞名 |
| 宿主机端口绑定 | ✅ `127.0.0.1:8080` |
| 带 `X-Forwarded-For: 203.0.113.77` 访问 | ✅ 访问日志记为 `203.0.113.77`，不是代理地址 |

⚠️ `infra_nginx` 那一侧的转发配置含**真实域名**，按仓库规则**不进这个公开仓库**，
由 Kelvin 放进 `vps_infra`。要点：`proxy_pass` 指向变量 `billing_nginx:80`（与其它项目
同一写法），并且在这一跳用 `$remote_addr` **覆盖**而不是追加 `X-Forwarded-For`。

### 2.2 为什么保留本项目自己的边缘 nginx（Kelvin 2026-09-14 选 A）

同一台 VPS 上的其它项目是 `infra_nginx` **直接**转发到后端容器。本平台多一层：

```text
浏览器 → Cloudflare → infra_nginx（共享：TLS、按域名分发）→ billing_nginx（本项目）→ api / frontend
```

首次部署后复议过要不要统一成「只用 `infra_nginx`」。两种做法的区别：

| | **A. 保留 billing_nginx（选定）** | B. 统一只用 infra_nginx |
| --- | --- | --- |
| 登录限流（spec §53 的主控） | 在 billing_nginx，配置进本仓库、有测试、走审查 | 挪进 infra_nginx；`limit_req_zone` 还必须写进**共享的** `nginx.conf` |
| `/readyz` 对外封锁、安全响应头、JSON 访问日志（§94）、上游超时、`real_ip` | 同上 | 同上，全部挪进 infra_nginx |
| 这些配置放在哪 | 本仓库，随 CD 部署 | `vps_infra/nginx/conf.d/` 的站点文件 —— ⚠️ **被 vps_infra 的 `.gitignore` 排除**：没有版本记录、没有测试、没有审查，只能在 VPS 上手工改 |
| 改错的影响面 | 只影响本项目；`deploy.sh` 先 `nginx -t` 再 reload，无效就回滚 | 共享的 infra_nginx；reload 失败会保留旧配置，但误用 restart 会让**同机所有站点一起挂** |
| 网络隔离 | 只有 billing_nginx 挂 `proxy_net` | api 与 frontend 都要挂 `proxy_net`：另外八个项目的容器能**绕过限流直连 API** |
| 代价 | 多一个容器（限额 64 MB）；多一跳代理（本机网络内，可忽略）；配置变更要 reload（见下） | 少一个容器；与其它项目写法一致 |

**选 A 的理由**：`infra_nginx` 只做各项目**共有**的事（TLS、按域名分发）；计费平台**特有**的安全控制
留在自己的仓库里。它们守的是钱包调整、定价发布、退款的前门，必须有版本、测试与审查 ——
放进一个不在 git 里的共享文件，下一次改错不会有任何人发现。这与 2026-09-13 的决策 ① 是同一条分工。

⚠️ **A 的一个后果，已处理**：配置文件是从部署目录挂进 billing_nginx 的，而它的镜像与 compose
定义很少变，`docker compose up -d` 不会重建它 —— **只改了 nginx 配置的部署，不 reload 就不会生效**。
首次加安全响应头时生产上就是这样：部署成功、冒烟通过，外网一个头都没有。现在 `deploy.sh`
每次部署都在动手之前用一次性容器对新配置跑 `nginx -t`（不通过就拒绝部署、什么都没动），之后 reload 并确认生效
（§9.10），冒烟额外确认 `X-Frame-Options: DENY` —— 漏掉 reload 时这是最后一道发现的地方。本地演练四种情况都验证过（见 §9.2）。

⚠️ **光 reload 还不够，第一版上线就被冒烟拦下回滚了**（run 34815465122）：`nginx -t` 与 reload
都成功，外网仍然没有安全头。原因是配置**按单个文件**挂进容器，而单文件 bind mount 绑的是
inode 不是路径 —— `git checkout` 用新文件替换旧文件后，容器里看到的永远是旧的，reload 读到的
也是旧内容。改成**挂整个 `deploy/nginx/` 目录**。Linux 上（docker-in-docker）按生产的顺序复现：
旧配置起 nginx → 按 git 的方式替换文件 → `nginx -t` + reload —— 挂文件的仍无 `X-Frame-Options`，
挂目录的出现 `DENY`。⚠️ **Windows 的 Docker Desktop 复现不出来**（挂文件也能读到新内容），
这正是本地演练没发现的原因；`tests/backend/test_compose.py` 钉着挂载方式。

### ⚠️ 这个拓扑有一个后果，不是可选的

**已定走 `infra_nginx`（①A），所以 `real_ip_header` + `set_real_ip_from`
不是「可以加」，是必须加**。否则本项目 nginx 看到的每个请求的对端都是
`infra_nginx`，于是：

- `limit_req`（`billing_auth`，10r/m）把**所有客户端算成同一个来源** —— 任何人打到
  第 21 个认证请求，**所有人**一起拿 429
- `/readyz` 的 `allow 10.0.0.0/8` 之类**形同虚设** —— 那层代理的地址本来就在私有网段里，
  于是等于对全网开放，而它的响应体逐个报出依赖状态
- 审计日志里的 `ip_address` 全是同一个值，取证时没用

应用侧已经准备好了（`app/core/clientip.py` + `BILLING_TRUSTED_PROXIES`，只在可信代理
后面才采信 `X-Forwarded-For`），**缺的就是边缘那一层**。三处一并收口。

---

## AI 模块部署前置与配置

AI 模块合并后才可签发 AI 密钥；在此之前必须先在宿主机创建 Anthropic key 文件，并让 api 容器的
运行用户只读。该文件是 compose secret 挂载源，缺失会令容器创建失败；密钥只放文件，绝不写进
`.env`、镜像或文档。部署时 api 的优雅排空窗口最长 85 秒（容器宽限 100 秒），合并人须选择能接受
新请求暂时失败的窗口，并等待 `/healthz/ai` 返回 `data.status=ok` 后再签发第一把 AI 密钥。

`/healthz/ai` 是 AI 请求路径的就绪检查：它验证 AI 专用数据库连接和 Anthropic key 文件，
不访问 Anthropic 或 Redis。`/healthz/billing` 是计费路径的就绪检查，与 `/readyz` 使用相同的
数据库与 Redis 判定；`/healthz` 仍只是存活检查。两条就绪检查只对与 `/readyz` 相同的内部
访问名单开放。部署冒烟以 `/healthz/ai` 为准，必须同时收到 200 和 `data.status=ok` 的 JSON
信封，避免未知路径被前端 SPA 兜底成 200。

配置均以 `BILLING_AI_` 开头：

| 配置 | 默认值 |
| --- | --- |
| `BILLING_AI_ANTHROPIC_KEY_FILE` | `/run/secrets/billing_anthropic_key` |
| `BILLING_AI_PROVIDER_TIMEOUT_SECONDS` / `BILLING_AI_REQUEST_DEADLINE_SECONDS` | `60` / `75` |
| `BILLING_AI_MAX_REQUEST_BYTES` / `BILLING_AI_MAX_OUTPUT_TOKENS` | `65536` / `4000` |
| `BILLING_AI_INGEST_BASE_URL` | `http://api:8000` |
| `BILLING_AI_DELIVERY_SWEEP_SECONDS` / `BILLING_AI_DELIVERY_BATCH` / `BILLING_AI_DELIVERY_LEASE_SECONDS` / `BILLING_AI_DELIVERY_RUN_BUDGET_SECONDS` | `10` / `20` / `60` / `45` |
| `BILLING_AI_DB_POOL_TIMEOUT_SECONDS` / `BILLING_AI_DB_CONNECT_TIMEOUT_SECONDS` / `BILLING_AI_DB_RW_TIMEOUT_SECONDS` | `2` / `2` / `5` |
| `BILLING_AI_DB_THREADS` / `BILLING_AI_DB_QUEUE_MAX` | `10` / `20` |
| `BILLING_AI_PENDING_ALERT_SECONDS` | `900` |
| `BILLING_AI_HELD_BUFFER_MAX` / `BILLING_AI_HELD_RETRY_SECONDS` | `1000` / `30` |
| `BILLING_AI_STANDARD_MAX_REQUEST_BYTES` | `31457280`（30 MiB，也是允许的最大值；与 `deploy/nginx/billing.conf` 里 `/anthropic/v1/messages` 的 `client_max_body_size 30m` 相同） |
| `BILLING_AI_STANDARD_MAX_OUTPUT_TOKENS` | `16000`（设计 v7 写的是 8192，Kelvin 2026-12-30 同意调高；不参与余额判断，也不改变时限） |
| `BILLING_AI_STANDARD_LARGE_REQUEST_BYTES` | `1048576`（`Content-Length` 超过它算大请求；不得大于上面的请求体上限，否则进程起不来） |
| `BILLING_AI_STANDARD_LARGE_REQUEST_SLOTS` / `BILLING_AI_STANDARD_LARGE_REQUEST_WAIT_SECONDS` | `2` / `5.0`（每个进程同时处理的大请求个数与等名额的秒数；秒数最大 5） |

后五项是标准 AI 接口（`POST /anthropic/v1/messages`，设计闸门 #911 v7 §2.5、§2.7）的配置，只有 api 读；都有默认值，现有部署不改
`.env` 也能起。compose 不读 `.env` 整份，五项都在 `docker-compose.yml` 的 `x-backend` 里逐个转发，默认值由 `tests/backend/test_compose.py`
与 `app/core/config.py` 比对。接口契约见 [api.md](api.md)「标准 AI 接口」，处置见 [runbook.md](runbook.md)「标准 AI 接口」。

边缘：`deploy/nginx/billing.conf` 的 `location = /anthropic/v1/messages` 上限 30m、读超时 90 秒，单独的限速区每来源每分钟 600 次、
突发 120；nginx 自己产生的 502、504 改成 424。这只管同机调用方。走公网的调用方还要过 `infra_nginx`（`vps_infra` 仓库），那边的这个路径
要同样设 30 MB、90 秒并把自产的 502、504 改成 424（设计 §2.7，另行登记）；改好之前，经公网超过 1 MB 的请求会被那一跳挡下，读超时按它的默认 60 秒算。

为 `ai_usage_outbox` 新建一个 Healthchecks 检查，读取应用告警维度后按现有的每维度一检查规则
推送；8 个基础检查（备份三个、logs、config、services、readyz、disk）加 12 个告警维度各一个，正好是免费档 20 个上限（2026-11-03 接通时核实，见 §8.4「生产接通状态」）。2026-11-21 起五个维度并成两个，告警维度剩 9 个、共 17 个检查（见 §8.4「2026-11-21 合并维度」）。检查名使用 `ai_billing_hub ai_usage_outbox`，
地址写入宿主机 `.env` 的 `BILLING_HEALTHCHECK_ALERT_AI_USAGE_OUTBOX_URL`，周期 5 分钟、宽限 15 分钟，
绑定既有 Telegram 通知。超过免费档上限前必须先调整监控方案，不能静默省略此检查。

---

## 支付配置与 secret 文件

依据：设计闸门 #580 v3（[AIH-TASK-172-payments-gateway.md](design/AIH-TASK-172-payments-gateway.md) §2「配置」、§6、§8）。
链路、开启步骤与排查见 [payment-flow.md](payment-flow.md)。

⚠️ **支付在生产上默认关。本批不改 docker-compose 文件、不新增 Docker secret**：compose secret 的宿主机文件不存在时容器创建失败，
提前加上会让合并即部署失败。开启支付时由管理员先在宿主机放好两个 secret 文件，**再另提加 `secrets:` 的 PR**
（步骤见 [payment-flow.md §3](payment-flow.md#3-开启支付管理员执行不在-a-的代码里)）。在那之前生产 `.env` 不需要设下面任何一项。

配置均以 `BILLING_` 开头（`app/core/config.py`）：

| 配置 | 缺省 | 约束与说明 |
| --- | --- | --- |
| `BILLING_PAYMENTS_ENABLED` | `false` | 回调路由与后台事件处理的开关；为假时回调与建单两个路由都不注册（404），事件任务每一轮直接返回 |
| `BILLING_PAYMENT_TOPUPS_OPEN` | `false` | 客户建单对所有合格租户开放。⚠️ 完成 [payment-flow.md §8](payment-flow.md#8-对客户开放充值前的检查管理员执行不在-b-的代码里) 的检查、充值界面（C）上线前保持关；打开与回滚的步骤见 [payment-flow.md §13](payment-flow.md#13-对客户开放充值管理员执行) |
| `BILLING_PAYMENT_TOPUP_TENANT_ALLOWLIST` | 空 | 逗号分隔的租户 `public_id`（UUID，启动时规范成小写）；`BILLING_PAYMENT_TOPUPS_OPEN` 为假时只有它们能建单，其他租户 403 `TOPUPS_NOT_OPEN`。只用于生产端点复验，复验后清空 |
| `BILLING_STRIPE_SECRET_KEY_FILE` | 空 | Stripe 密钥所在的**文件路径**（不是密钥本身）；只在开关打开时读取 |
| `BILLING_STRIPE_WEBHOOK_SECRET_FILE` | 空 | 回调端点签名密钥所在的文件路径；必须是**生产端点自己的**签名密钥（ADR-0015）；只在开关打开时读取 |
| `BILLING_STRIPE_API_BASE_URL` | 空 | Stripe API 的 https 根地址。⚠️ **仓库里不写默认值**（ADR-0001：公开仓库不写第三方主机名），开启时由管理员在 `.env` 设置；格式校验与 `BILLING_FX_BNM_BASE_URL` 相同；开关打开而它为空视为未配置 |
| `BILLING_STRIPE_API_TIMEOUT_SECONDS` | `10` | 1–60；Stripe 调用的超时 |
| `BILLING_PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | `300` | 60–600；回调验签的时间窗（签名头的 `t` 与服务端当前时刻之差） |
| `BILLING_PAYMENT_EVENT_POLL_SECONDS` | `15` | 5–300；事件处理任务 `payment-events-process-due` 的 Beat 间隔 |
| `BILLING_PAYMENT_RECONCILE_POLL_SECONDS` | `60` | 30–600；补对账任务 `payment-reconcile-due` 的 Beat 间隔（`expires` 为间隔减 1 秒）；开关为假时每一轮直接返回 |
| `BILLING_PAYMENT_RECONCILE_GRACE_SECONDS` | `300` | 60–3600；建单后至少过这么久才进入补对账，给回调先到的机会 |
| `BILLING_PAYMENT_RECONCILE_MAX_SECONDS` | `604800`（7 天） | 86400–2592000；建单满这么久、向 Stripe 查询后仍是 `PENDING` 的支付置 `EXPIRED`（`RECONCILE_TIMEOUT`） |

建单的最低额、最高额、待付超时与同额复用窗口原是配置项 `BILLING_PAYMENT_TOPUP_MIN`、`BILLING_PAYMENT_TOPUP_MAX`、
`BILLING_PAYMENT_PENDING_TIMEOUT_SECONDS`、`BILLING_PAYMENT_REUSE_WINDOW_SECONDS`，已改由管理端支付设置维护（设计闸门 #587 v3，
[AIH-TASK-188-payment-settings-portal.md](design/AIH-TASK-188-payment-settings-portal.md) §2「支付设置服务」），不再读取这四个环境变量；
字段与范围见 [payment-flow.md §11](payment-flow.md#11-支付设置)。

补对账的三个配置项依据设计闸门 #585 v3（[AIH-TASK-179-payments-review.md](design/AIH-TASK-179-payments-review.md) §2「补对账」「配置」）；
候选查询里的其余时长（孤儿 600 秒、各查询间隔、手续费补抓的 8 天等）是代码常量，不是配置。节奏与表现见
[payment-flow.md §5](payment-flow.md#5-补对账)。

开关打开时还要求既有的 `BILLING_FRONTEND_BASE_URL` 不为空（付款页的跳回地址由它拼出），否则建单 503 `PAYMENTS_MISCONFIGURED`、告警 P1。

**两个 secret 文件：**

| 文件 | 用途 | 内容要求 |
| --- | --- | --- |
| Stripe 密钥（`BILLING_STRIPE_SECRET_KEY_FILE` 指向） | 建单（创建 Checkout Session）与事件处理时向 Stripe 查询权威状态 | `sk_live_`（生产）或 `sk_test_` 开头；`livemode` 由这个前缀决定，与之不一致的回调事件落为 `IGNORED` |
| 回调端点签名密钥（`BILLING_STRIPE_WEBHOOK_SECRET_FILE` 指向） | 回调验签（HMAC-SHA256） | `whsec_` 开头；Stripe Dashboard 上这个生产端点自己的签名密钥，不是 Stripe CLI 的 |

读取规则：

- 只在 `BILLING_PAYMENTS_ENABLED` 为真时读取；读取时去掉首尾空白。
- 任一文件路径未设、读不到或为空，Stripe 密钥前缀不是 `sk_live_` / `sk_test_`，签名密钥前缀不是 `whsec_`，或 `BILLING_STRIPE_API_BASE_URL`
  为空：视为未配置 —— 回调与建单返回 503 `PAYMENTS_MISCONFIGURED`，事件任务不领取事件，`wallet_negative_balance` 告警 P1（`config missing`）；
  日志 `payments credential unavailable: …` 只带文件路径与原因。
- 密钥只放宿主机文件、由 Docker secret 挂进 api 与 celery-worker，给容器运行用户只读；**不进环境变量、`.env`、镜像、日志、异常消息与审计**。
- 轮换：在 Stripe 生成新密钥 → 替换宿主机文件 → 重启 api 与 celery-worker。签名密钥只配一个：先换文件、重启，再在 Stripe 让旧密钥失效。
- `tests/backend/test_compose.py` 要求每个 `*_file` 配置都接进 compose，这两项是登记过的例外（开关默认关、开启时由管理员接入），
  加 secret 的 PR 要连同这个用例一起改。

## 认证配置：下界、跨字段关系与前端基址格式（设计闸门 #751 v3，AIH-TASK-232、233）

这些都在进程启动时由 `Settings` 一次性校验（`app/core/config.py`）。**不合规时 api、worker、beat 都起不来**；
部署脚本先用新镜像与同一套环境变量跑迁移（`deploy/deploy.sh` 的 `alembic upgrade head`），迁移经 `get_settings()`
先撞上校验，**部署在迁移步骤中止，旧版本继续跑**。生产没有设下面任何一个键（取默认值），默认值全部满足。

| 环境变量 | 默认 | 约束 |
| --- | --- | --- |
| `BILLING_ACCESS_TOKEN_TTL_SECONDS` | 600 | ≥ 60 |
| `BILLING_REFRESH_TOKEN_IDLE_SECONDS` | 1800 | ≥ 访问令牌寿命 + 60 |
| `BILLING_REFRESH_TOKEN_TTL_SECONDS` | 43200 | ≥ 闲置期限（它也是会话 cookie 的 `max_age`） |
| `BILLING_LOGIN_MAX_FAILURES` | 5 | ≥ 3 |
| `BILLING_LOGIN_LOCKOUT_SECONDS` | 900 | ≥ 300 |
| `BILLING_AUTH_RATE_LIMIT_BURST` | 20 | ≥ 3（一次冷启动登录要连过三次令牌桶） |
| `BILLING_AUTH_RATE_LIMIT_PER_MINUTE` | 10 | ≥ 3 |
| `BILLING_PASSWORD_RESET_MIN_INTERVAL_SECONDS`（新） | 300 | 60–3600，且 ≤ `BILLING_PASSWORD_RESET_TTL_SECONDS`：同一账号在这个间隔内只发一封重置邮件；不超过链接寿命，保证被限频时上一封信里的链接一定还有效 |

每条下界与关系的理由见设计闸门 #751 v3 §2「配置下界」。跨字段关系不成立时，错误信息只说哪条关系不成立。

**`BILLING_FRONTEND_BASE_URL` 的格式**（重置、邀请、通知、付款邮件里的链接与付款跳回地址都由它拼出）：

- 去掉首尾空白后为空 = 未配置，仍合法（依赖它的邮件不发、支付开关打开时建单 503）。
- 不能含空白、ASCII 控制字符、反斜杠、`?`、`#`；scheme 只能是 `http` 或 `https`；必须有主机名；不能带用户名或密码；
  端口要能读出且不为 0；路径只能为空或 `/`（前端从根路由，带路径前缀拼出的每条链接都是 404）。末尾的 `/` 会被去掉。
- **生产（`BILLING_ENVIRONMENT=production`）非空时必须是 `https`**：链接带着一次性令牌，http 会让令牌明文过网。本地可用 http。

---

## 数据留存清理配置（设计闸门 #833 v7，AIH-TASK-264）

依据：[AIH-TASK-263-retention-purge.md](design/AIH-TASK-263-retention-purge.md) §2「任务与配置」、§8「上线顺序」。
Beat 条目 `retention-purge` 每天 20:17 UTC（马来西亚 04:17，排在 03:17 的全量备份与 03:47 的日志外送之后）跑一轮，
`expires` 3600 秒；MySQL 命名锁保证同一时刻只有一个实例在跑。保留期按项是代码常量（`app/services/retention_purge.py`），不是配置：
`refresh_tokens`、`password_reset_tokens`、`recovery_codes` 30 天；`domain_outbox` 90 天；`notifications` 731 天（24 个月，设计闸门 #862 v2，[AIH-TASK-266-retention-r2-r5.md](design/AIH-TASK-266-retention-r2-r5.md)）。

配置均以 `BILLING_` 开头（`app/core/config.py`），启动时由 `Settings` 校验，取值不合法时 api、worker、beat 都起不来：

| 配置 | 缺省 | 约束与说明 |
| --- | --- | --- |
| `BILLING_RETENTION_REFRESH_TOKENS_MODE` | `off` | `off` / `count` / `delete`；`refresh_tokens` 按家族清理（家族里所有行都过期满 30 天）。`off` 不碰这张表，`count` 只数不删、写一行 INFO 日志，`delete` 真删并按批写审计 |
| `BILLING_RETENTION_PASSWORD_RESET_TOKENS_MODE` | `off` | `off` / `count` / `delete`；`password_reset_tokens`（含邀请）过期满 30 天的行 |
| `BILLING_RETENTION_RECOVERY_CODES_MODE` | `off` | `off` / `count` / `delete`；用掉或吊销满 30 天的 `recovery_codes` |
| `BILLING_RETENTION_DOMAIN_OUTBOX_MODE` | `off` | `off` / `count` / `delete`；`SENT` / `FAILED` 且结算（`processed_at`）满 90 天的 `domain_outbox` 行；`PENDING` 一行都不动（含没有处理器的事件） |
| `BILLING_RETENTION_NOTIFICATIONS_MODE` | `off` | `off` / `count` / `delete`；写入（`created_at`）满 731 天的门户通知 `notifications`，已读、未读一样。客户翻页时游标那条恰好被删，下一页返回 422 `cursor`，从第一页重翻即可 |
| `BILLING_RETENTION_WALLET_RECONCILIATION_FINDINGS_MODE` | `off` | `off` / `count` / `delete`；所属核对运行结束（`finished_at`）满 731 天、状态 `COMPLETED` / `ABANDONED`、且运行的 `id` 小于最近一次 `COMPLETED` 的 `id` 的 `wallet_reconciliation_findings`；最近一次 `COMPLETED` 与比它新的运行的发现一行不动 |
| `BILLING_RETENTION_WALLET_RECONCILIATION_RUNS_MODE` | `off` | `off` / `count` / `delete`；同上条件、且没有发现指向它的 `wallet_reconciliation_runs`；`RUNNING`、最近一次 `COMPLETED` 与比它新的运行一行不动 |
| `BILLING_RETENTION_MAX_ROWS_PER_ITEM` | `50000` | 1000–1000000；每项每轮最多删这么多行（每批最多 1000 行一个短事务），余下的下一轮继续 |

每项缺省 `off`，合并即部署后什么都不发生。⚠️ **每项先设为 `count` 跑一轮、看日志里的行数合理后再改为 `delete`**（见 [runbook.md](runbook.md)）；
改 `.env` 后要重建 worker 与 beat 容器才生效。
钱包核对的发现与运行两项一起切换（同一轮里发现先删、运行后删）；只开运行一项时，有发现的运行不删。

---

## 数据库账号

依据：设计闸门 #881 v3（[AIH-TASK-271-db-account-split.md](design/AIH-TASK-271-db-account-split.md) §2「账号」「接线」、§6、§8），
实现 AIH-TASK-271（`app/services/db_runtime_account.py`、`app/cli.py:214-231`）与 AIH-TASK-272（`docker-compose.yml:64`、
`deploy/deploy.sh:363-395`）。轮换、核对失败、应急退回与恢复时的授权调整见 [runbook.md「数据库账号」](runbook.md#数据库账号)。

| 账号 | 由谁建 | 权限 | 谁用 | 口令在 `.env` 的哪个键 |
| --- | --- | --- | --- | --- |
| root | `mysql:8.4` 镜像入口 | 全部 | 健康检查、备份、binlog、恢复、`restore-verify`、`db-runtime-account` | `BILLING_MYSQL_ROOT_PASSWORD` |
| 迁移账号（`BILLING_MYSQL_USER`，缺省 `billing`） | 镜像入口（`docker-compose.yml:194-198`） | `<库名>`.* ALL；所有触发器的 DEFINER | 只在 `deploy.sh` 的迁移步骤用；人工运维查询（runbook 里 `mysql -u"$MYSQL_USER"`）照旧 | `BILLING_MYSQL_USER` / `BILLING_MYSQL_PASSWORD` |
| 运行账号（`BILLING_MYSQL_RUNTIME_USER`，缺省 `billing_app`） | `python -m app.cli db-runtime-account`，每次部署幂等执行 | `<库名>`.* 上 SELECT、INSERT、UPDATE、DELETE（`RUNTIME_PRIVILEGES`，`app/services/db_runtime_account.py:44`），没有任何 DDL | api、worker、beat，以及在这些容器里跑的 CLI（`create-admin` 等） | `BILLING_MYSQL_RUNTIME_USER` / `BILLING_MYSQL_RUNTIME_PASSWORD`（必填，只允许字母数字、至少 24 位） |

- 常驻服务的 `BILLING_DATABASE_URL` 是运行账号的连接串（`docker-compose.yml:64`），任何常驻服务的环境变量里都没有迁移账号与 root 的口令。
  `.env` 缺 `BILLING_MYSQL_RUNTIME_PASSWORD` 时 compose 插值直接报错（后果见 runbook「数据库账号」）。
- 运行账号名不得与迁移账号名相同。
- 账号语句以 `sql_log_bin = 0` 执行，不进 binlog；运行账号不在业务库的 dump 里，恢复后由第一次部署重建（设计 §8「恢复」）。

**部署顺序**（`deploy/deploy.sh`）：拉镜像 → 起 mysql、等健康 → 建号核对 → 迁移 → `compose up` → 等健康、冒烟（失败自动回滚，与以前相同）。

1. 从 `.env` 字面读出 `BILLING_MYSQL_ROOT_PASSWORD`、`BILLING_MYSQL_USER`（缺省 `billing`）、`BILLING_MYSQL_PASSWORD`、`BILLING_MYSQL_DATABASE`
   （缺省 `billing`）、`BILLING_MYSQL_RUNTIME_USER`（缺省 `billing_app`），root 或迁移账号口令缺就停（`deploy/deploy.sh:366-375`）。
2. 运行账号名等于迁移账号名就停（`deploy/deploy.sh:379-380`）。
3. **建号核对**：`docker compose run --rm --no-deps -T -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli db-runtime-account`
   （`deploy/deploy.sh:384-387`）。root 建号（已存在时不改口令）、授权、核对授权**恰好**是 USAGE 加四项 DML，再用运行账号登录一次；
   成功打印 `db runtime account <名>@% ok on <库名>`。授权多一项少一项、口令登不进去，部署都在迁移之前停下，应用容器未动、旧版本照跑。
4. **迁移改用迁移账号**：只对迁移那一条命令把 `BILLING_DATABASE_URL` 设成迁移账号的连接串，经 `-e BILLING_DATABASE_URL` 传入
   （`deploy/deploy.sh:391-395`）。连接串不 export，之后的 `compose up` 与回滚看不到它。

两处口令都只经 `-e 变量名` 从脚本进程的环境传给一次性容器，不出现在 docker 命令行上。

**本地开发**：已有的本地 mysql 卷里没有运行账号，第一次要手工跑一次（与 `.env.example` 那句一致；`-e` 只写变量名，先在 shell 里设好 root 口令，
做法见 runbook「数据库账号」的「本地第一次建号」）：

```bash
docker compose run --rm --no-deps -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli db-runtime-account
```

镜像入口只建 root 与迁移账号，所以本地不走 `deploy.sh` 时，新建的卷同样要先跑这一条，api、worker、beat 才连得上库。

---

## 3. 进程模型（T0.10 基线的直接输出）

现状：`Dockerfile` 的 CMD 是 `uvicorn app.main:app`，**没有 `--workers`**，也就是单进程。

### ⚠️ 结论：保持单进程，不加 `--workers`（决策 ②A，已定）

T0.10 在开发机上实测「每条路径都在并发 8 饱和、20 核用不上」，据此本来要考虑加
worker。**但生产 VPS 只有 1 核**（第 3.1 节），那条结论**不转移**：1 核上加 worker
几乎不提高吞吐，只会多占内存。

✅ **升配到 2 核之后在生产机上重跑过，结论复核通过**（2026-09-17，[perf-baseline.md](perf-baseline.md) §9）：
写路径仍在并发 8 之后饱和；而且**只要 api 的 CPU 配额 ≤ 1 核，加 `--workers` 就不可能提高吞吐**
—— 多个进程分的是同一份配额。⚠️ 重跑顺带发现当时的限额（api 0.5 核）才是最大瓶颈：
一次登录 ~600 ms。限额已调高，见 §3.3。重新评估的触发条件：Phase 2 用量摄取上线。

**这正是「基线必须在目标机器上重跑」的意义** —— 不重跑的话，我们会照着一台 20 核
机器的结论去配一台 1 核的机器。

下面关于兜底限流的分析仍然留着：将来机器升配、真要加 worker 时，它是前置知识。

### 3.1 ⚠️ 生产 VPS 的实测规格（2026-09-13）

| 项 | 值 |
| --- | --- |
| CPU | **1 核**（load 0.24–0.34，即已被现有负载占掉约 30%） |
| 内存 | 3.6 GB 总量，**可用 1.8 GB**；⚠️ **swap 已用 596 MB** |
| 磁盘 | 29 GB，**剩 12 GB**（Docker 镜像已占 7.8 GB，卷 1.5 GB） |
| 已有负载 | 同一台机器上还跑着 `vps_infra` 与另外七个项目 |

这个数把 ADR-0002 那条挂了很久的收口条件（「VPS 容量核算把多出来的一套算进去」）
补上了，而答案是：**按现状勉强装得下，余量很薄**。

本平台这一套的估算（调优后）：

| 容器 | 估算常驻 |
| --- | --- |
| mysql（`innodb_buffer_pool_size` 调到 128M） | ~450 MB |
| api（含 Argon2 峰值） | ~250 MB |
| celery-worker | ~180 MB |
| celery-beat | ~80 MB |
| redis | ~50 MB |
| nginx + frontend | ~40 MB |
| **合计** | **~1.05 GB** |

⚠️ 而 Argon2 每次并发哈希要 **64 MiB**（T0.10 实测）：**10 个人同时登录就是 640 MB**，
直接吃掉剩下的余量。机器本来就在 swap。

**决策 ③：升配 VPS 内存（选项 B，已定）。**在升配完成之前不要上线 ——
按现状硬上能跑，但登录高峰会打到 swap，而那时候的表现是「整台机器一起变慢」，
包括同机的另外七个项目。

✅ **已升配**（2026-09-15 核对）：**2 核 / 7.3 GB 内存**，swap 4 GB 只用 10 MB，可用内存约 4.2 GB。
上表那几行（1 核 / 3.6 GB / 已在 swap）留作升配前的记录。⚠️ 升配改变了 §3 的前提（1 核 → 2 核），
「保持单进程」的结论与容量基线都要在这台机器上重跑后再确认（§11 最后一条）。

⚠️ **磁盘只增不减，而增的那一部分是我们自己造的**（2026-09-16 实测）：根分区 19 GB / 29 GB
（**68%**，告警线 80%），Docker 镜像从 9-13 的 7.8 GB 涨到 **11.02 GB** —— 其中
`ai_billing_hub` 的 api + frontend 攒了 **8 个 commit SHA 版本**，只有 1 个在跑。

→ **两件事之后，同日复测**：`prune_old_images` 上线后本项目镜像从 **16 个降到 6 个**（3 代 × api + frontend），Docker 镜像总量 11.02 GB → **6.47 GB**；Kelvin 同时把根分区扩到 **48 GB**，于是水位从 68% 落到 **31%**。⚠️ 扩容只是把时间买回来，**单调增长的那一部分是被回收窗口挡住的**，不是被磁盘大小挡住的。

根因是 `deploy.sh` 里那句 `docker image prune -f` **清不掉它们**：prune 只清悬空（无标签）
镜像，而每次部署拉进来的都带 commit SHA 标签。也就是说，脚本里写着「不清的话它会
慢慢把磁盘吃光」的那道防护，拦的恰恰不是在长的那一类。已补 `prune_old_images`
（保留窗口 `BILLING_IMAGE_KEEP`，默认 3；当前版本、回滚目标、任何被容器引用的镜像
都额外再挡一道）。

⚠️ **这台机器上不止我们一个项目**，所以保留窗口只管本项目的两个镜像仓库。别的项目
的遗留镜像、以及一个 209 MB 的悬空卷（里面是 `ai_chatbot` 的 MySQL 数据目录，**不是
垃圾**）都不在这个脚本的职责范围内 —— 那要人来判断，绝不能交给 `docker system prune`。

### 3.2 ⚠️ 限额必须和进程自己的并发数配对钉死

加限额时实测抓到的，两处都是同一类：**限额是外面的天花板，而进程自己的并发数
决定它要多少内存 —— 两者不配对，换台机器就变成「随机重启」。**

| 进程 | 默认行为 | 后果 | 已钉成 |
| --- | --- | --- | --- |
| celery worker | 并发 = **宿主机 CPU 核数**，每个 prefork 子进程都 import 一遍应用 | 本地（20 核）加上 384m 限额后起了 20 个子进程，**崩溃重启 4 次**；而 `docker inspect` 的 `OOMKilled` 还是 **false**（被杀的是子进程，主进程自己退了 0）—— 一条完全指不回原因的现象 | `--concurrency=${BILLING_CELERY_CONCURRENCY:-3}`（见下面「celery-worker 并发与计费扫描并行数」） |
| MySQL | buffer pool 默认 128M，但换台大内存机器会自己长大 | 撞限额时表现成「数据库随机重启」 | `--innodb-buffer-pool-size=128M` |
| Redis | 不知道天花板，一直收到被 OOM kill | 进程整个消失；投递触发丢掉（INV-14 会补，但每次要等最多一分钟） | `maxmemory 64mb` + `allkeys-lru` |

⚠️ **`OOMKilled=false` 不等于「没有内存问题」** —— 它只说明**主进程**没被杀。
这一条值得记住：排障时看到 false 很容易就把内存排除掉了。

#### celery-worker 并发与计费扫描并行数

依据：设计闸门 #522 v4（[AIH-TASK-141-billing-sweep-parallelism.md](design/AIH-TASK-141-billing-sweep-parallelism.md)
§2、§5、§8）。

- celery-beat 每 10 秒派 N 个计费扫描（条目 `usage-billing-sweep-1` … `usage-billing-sweep-N`，同一个任务
  `app.tasks.usage_billing.bill_pending_events`，`expires` 9 秒）。N 是 `app/core/celery_app.py` 的常量
  `USAGE_BILLING_SWEEP_PARALLELISM`，当前为 **2**；它是代码常量，不是 `.env` 配置项。
- 每个扫描先抢一个「扫描名额」：MySQL 命名锁 `<库名>:usage-billing-sweep:<i>`（`i = 1 … N`，`GET_LOCK` 超时 0）。
  **抢不到就立即返回 0、不认领任何事件**，所以同时计费的扫描最多 N 个，与扫描各自跑了多久无关。
- celery-worker 的默认并发是 **3**（`--concurrency=${BILLING_CELERY_CONCURRENCY:-3}`）：计费最多占 2 个子进程，至少留 1 个
  给其他周期任务（状态 webhook 推送、outbox 恢复、卡住回收、AI 用量投递、余额核对、汇率拉取）。
- ⚠️ **`BILLING_CELERY_CONCURRENCY` 必须至少比 `USAGE_BILLING_SWEEP_PARALLELISM` 多 1**（现在即 ≥ 3）。调小到 ≤ 2 的后果：
  积压时两个扫描占满全部子进程，其他周期任务要排在扫描后面，超过各自 `expires` 的触发被丢弃、等下一个周期；
  **不丢数据**（这些任务都是「库里是事实、触发可丢」），只是状态推送等的延迟变大。没有专门告警，
  `tests/backend/test_compose.py` 守住默认值。改 `USAGE_BILLING_SWEEP_PARALLELISM` 时要同时改 compose 的默认并发。
- 内存：每个 prefork 子进程约 100 MiB RSS，并发 3 预计约 280 MiB，在 celery-worker 的 768 MiB 之内；CPU 配额不变。
- 生产 `.env` 没有设 `BILLING_CELERY_CONCURRENCY`，部署后直接取默认值 3，无管理员步骤。

### 3.3 实测生效的限额

| 服务 | mem_limit | cpus |
| --- | ---: | ---: |
| mysql | ~~512m~~ **1g** | ~~0.6~~ **0.8** |
| api | ~~384m~~ **768m** | ~~0.5~~ **1.0** |
| celery-worker | ~~384m~~ **768m** | ~~0.5~~ **1.0** |
| celery-beat | 128m | 0.2 |
| redis | 96m | 0.2 |
| nginx | 64m | 0.3 |
| frontend | 64m | 0.2 |
| **合计** | ~~1632m~~ **2896m** | |

⚠️ **2026-09-17 调高**（升配到 2 核 / 7.4 GB 之后第一次调）。依据是生产机上的两轮容量基线
（[perf-baseline.md](perf-baseline.md) §9）：同一台机器上，api 从 0.5 核到 1.0 核，一次登录从
**596 ms 降到 279 ms**，写路径峰值从 **~130/s 到 308/s**，`/healthz` 从 ~415/s 到 ~674/s。
合计 2.9 GB 的**上限**（不是预留）对 7.4 GB 的机器是安全的，同机其它项目实测占用约 3 GB。

⚠️ **客户导出**（设计闸门 #435 v10 §2「上限与资源边界」）：API 进程里同一时刻至多一个客户导出
（`app/core/csv_export.py` 的进程级导出租约），单个导出的内存峰值 ≤ 128 MiB，在 api 的 768m 之内；
以后改成多进程（`--workers`）时总并发 = 进程数 × 1，要按进程数重算限额。导出响应带
`X-Accel-Buffering: no`，依赖两层 nginx（本项目的 `billing_nginx` 经 `billing.conf` 的
`proxy_pass_header X-Accel-Buffering;` 照它关闭缓冲并转交外层，外层 `infra_nginx` 也照它关闭）都不缓冲、
不写代理临时文件；改外层代理（例如加 `proxy_ignore_headers`，或在两层之间插入别的代理）时要核对这一点。
Excel（xlsx）导出（设计闸门 #753 §2「tmpfs」「资源边界」）与 CSV 共用同一个进程级导出租约名额，不增加并发
（月度汇总两种格式都不占）。生成 xlsx 时 openpyxl 把工作表写进临时文件，它在 api 容器 `/tmp` 的 tmpfs 里
（`docker-compose.yml` 的 `/tmp:size=128m,mode=1777`，上限 128 MiB），不落宿主机磁盘、容器重启即清空；
tmpfs 的页计入 api 的 768m `mem_limit`，最坏多占约 60 MB、只在生成的几秒里。单个导出的 Python 堆峰值仍
≤ 128 MiB。加 tmpfs 是配置变化，部署时 `docker compose up -d` 会重建 api 容器。

⚠️ 合计 1.63 GB，而升配前可用只有 1.8 GB。**限额是上限不是预留**，正常占用远低于
这个数；但它说明升配这件事不是可选的（决策 ③）。

⚠️ 用 `mem_limit` / `cpus` 短式而**不是** `deploy.resources.limits`。两种写法在
compose v2 下**都真的生效**（实测 `docker inspect` 的 `HostConfig.Memory` 都被设上了），
选短式只是为了不和 `secrets` 那条「swarm-only 选项会被静默忽略」的教训混淆。

⚠️ 磁盘同样要留意：12 GB 要装本平台的镜像（~1.5 GB）+ MySQL 数据 + **binlog**。
binlog 是 RPO ≤ 5 分钟的前提，必须保留，所以**必须给它一个明确的上限**，
否则它会慢慢把磁盘吃光 —— 而磁盘写满时 MySQL 会直接停止写入。

### ⚠️ 但「加 `--workers`」不是一个免费的开关

进程内那层兜底限流（`app/core/ratelimit.py` 的 `TokenBucket`）的状态在**进程内存**里。
跑 N 个 worker，同一个来源就有 N 个独立的桶 —— **兜底额度直接变成 N 倍**。

主控那层在边缘 nginx（`limit_req`），不受影响，所以这不是阻断项。但它意味着：
**调进程数的同时必须知道自己把兜底削弱了多少**，而不是事后才发现。

三条路，见决策 ②：

| | 做法 | 代价 |
| --- | --- | --- |
| A | 接受兜底被稀释，只依赖 nginx 那层 | 「不经 nginx 直连 uvicorn」这条路上的保护按 N 倍放宽 |
| B | 把每 worker 的额度除以 N | 要多一个「我是几个 worker 之一」的配置项，配错就是限流过严或过松，而且**错法是静默的** |
| C | 限流状态放 Redis | **已被 `ratelimit.py` 明确否决**：Redis 丢了会 fail-open，一个丢了就失效的安全控制比没有更危险 |

另外还有**内存**这条硬约束：Argon2 每次并发哈希要 **64 MiB**（T0.10 实测）。
N 个 worker × 并发登录数 × 64 MiB 是个能把单 VPS 吃光的量，定 worker 数时要一起算。

---

## 4. 边缘代理与 TLS

三件 T0.6 / T0.7 / T0.8a 欠下的，一并收口：

| 项 | 现状 | 要做成 |
| --- | --- | --- |
| 真实客户端地址 | ~~无 `real_ip` 配置~~ | ✅ **已做**（容器内 `nginx -T` 实测生效）。⚠️ **刻意不开 `real_ip_recursive`**：默认 off 时取 X-Forwarded-For 的**最后一个**地址，那是上游代理亲自追加、客户端伪造不了的；开了 recursive 反而要依赖可信名单写得够准。⚠️ 当前填的是私有网段，**上线前按实际拓扑收窄** |
| 上游超时 | ~~`proxy_connect_timeout` 挂着默认 **60 秒**~~ | ✅ **已做**：`proxy_connect_timeout 2s` + `resolver_timeout 2s`。**实测 api 停机时从 3.96 秒降到 2.00 秒**，且稳定落在 resolver 超时上 —— 停机现在是「报错」而不是「卡住」 |
| TLS / 域名 | 只监听 80 | **①A 已定**：TLS 在 `infra_nginx` 那层终止，本层只收内网流量、不自己管证书 |
| nginx 运行用户 | 官方镜像默认（master 是 root） | **决策 ④：不换**（已定）。理由：选了 ①A 之后本层只收 `infra_nginx` 转进来的内网流量，风险面小。⚠️ 这是一次**有意识的选择**，不是忘了做 |

---

## 5. 备份与恢复（§98.1）

spec 已经给了硬指标，**不是我们来定的**：

```text
RPO <= 5 minutes      —— 最多容忍丢 5 分钟的已提交数据
RTO <= 4 hours        —— 从「发现挂了」到「重新可用」不超过 4 小时
```

### 5.1 从指标反推出来的架构

**RPO ≤ 5 分钟**只有一种满足方式（§98.1 也点名了）：**全量备份 + binlog 的
point-in-time recovery**，而 binlog 必须**至少每 5 分钟**离机一次。

**决策 ⑦（已定）：离机存储用 Cloudflare R2**（S3 兼容；**出流量免费**，这对要反复
拉全量的恢复演练是实打实的好处）。

| 层 | 频率 | 去处 |
| --- | --- | --- |
| MySQL 全量（`mysqldump --single-transaction`） | 每日一次 | 加密后传 R2 |
| MySQL binlog | **≤ 5 分钟一次**推送 | 加密后传 R2 |
| 部署配置（compose、nginx 配置） | ~~变更后~~ **每天一次**（§5.2.8 解释了为什么改） | 加密后传 R2 的 `config/`。⚠️ **不含任何密钥**，上传前自查一遍 |
| 不可变文档文件 | 变更后 | R2，独立桶。Phase 3 才有，先留位 |
| **加密主密钥** | 轮换时 | ⚠️ **不放 R2** —— 见下面 |

**决策 ⑦a（已定）：上传前自己加密**，不依赖 R2 的服务端加密。理由：服务端加密的
密钥在 Cloudflare 手里，那样备份对它是明文。

**决策 ⑦b（已定）：主密钥不进 R2，走密码管理器 + 离线副本。**

⚠️ **主密钥和数据库备份放在一起，等于两者都没有加密**（ADR-0004 第 3 节）。
而「同一个 R2 账号换个桶」只是两个桶，**不是两套访问控制** —— 一份泄漏的 R2 凭据
同时拿到两样东西。

具体做法：

1. 密码管理器（Bitwarden 等）里存一条 Secure Note
2. **密码管理器自己的主密码写在纸上**，放实体位置 —— 否则是死循环
3. 再留一份离线副本（加密 U 盘 / 打印件放保险位置）

为什么要两份以上：R2 挂了还有密码管理器，密码管理器进不去还有离线副本。
⚠️ **三处都不在 VPS 上、也不在 R2 上。**

⚠️ 主密钥**绝不**进仓库、工单、聊天或任何共享文档。轮换之后**老密钥要继续留着** ——
`app/core/crypto.py` 支持多版本钥匙串，但**目前没有重包裹任务**，老数据还靠老密钥解。

**RTO ≤ 4 小时**要求恢复步骤是**演练过的**而不是写下来的。四小时看着宽，
但它要装下：发现 → 决策 → 起新主机 → 拉备份 → 解密 → 导入 → 重放 binlog →
核对 → 切流量。没演练过的流程，光「解密的密码在哪」就能吃掉一小时。

### 5.2 §98.1 要求而现在一件都没有的

- [x] 备份成功与**新鲜度**的自动监控（§95 的 `backup age and backup failure`）—— 2026-09-15：Healthchecks.io 三个检查（binlog / 全量 / 每周演练）已建并写入 VPS 的 `.env`，三个都收到生产上的真实心跳，Telegram 收到 DOWN / UP 测试通知（§5.2.6 末尾）
- [ ] **季度恢复演练**，且要验证钱包、账本、用量事件、支付、对账单、文档的完整性
- [x] 书面的**灾难恢复顺序**与恢复后对账 —— 2026-09-16 写进 [runbook](runbook.md)「整台 VPS 没了（灾难恢复）」：11 步顺序（含「先分清整机不可用还是服务挂了」）、对账的四条 SQL 与主密钥可用性验证、要留下 RPO / RTO 实测值。⚠️ 钱包 / 账本 / 用量 / 支付那几项对账**做不了**（表要到 Phase 1 才有），已在该节写明
- [x] 保留期（与 §112 的财务保留期挂钩，见决策 ⑤）—— R2 上每日全量与 binlog 35 天、月备份 12 个月、年备份永久（Kelvin 2026-09-14），见 §5.2.1 末尾

⚠️ **「备份在跑」和「备份能恢复」是两件事。**只有第二件算数，而它只能靠演练证明。

### 5.2.1 全量备份脚本（已落地）

[`deploy/backup.sh`](../deploy/backup.sh)：导出 → 加密 → **验证** → 上传 → 本地轮转。

⚠️ **验证那一步是这个脚本存在的理由。**它把刚加密出来的文件解回来、和原始 dump
**逐字节比对**，不通过就拒绝上传。一个口令配错或写盘出错的备份，和好的备份长得
一模一样：都是一个大小合理的文件静静躺在桶里 —— 直到真出事那天才发现打不开。

三道检查各挡不同的东西，缺一不可：

| 检查 | 挡什么 | 为什么不能省 |
| --- | --- | --- |
| `-- Dump completed` 标记 | dump 被截断（进程被杀 / 磁盘满 / 连接断） | ⚠️ **往返比对抓不到这一种** —— 截断发生在加密之前，明文和解回来的一致。变异验证过：去掉它，截断的 dump 一路畅通 |
| 解密 + `cmp` 逐字节 | 加密、写盘、存储层出错 | 变异验证过：验证用错口令时脚本拒绝上传并非零退出 |
| R2 未配置 → **显式失败** | 「只在本地留备份」 | 那满足不了 §98.1 的 off-VPS 要求，而它看起来一切正常 —— 每天都「成功」，直到机器整个没了 |

⚠️ `--source-data=2` 把**导出那一刻的 binlog 位置**写进 dump 的注释里，这是 PITR
的锚点。没有它，你有一份全量和一堆 binlog，却不知道该从哪一条开始重放 ——
少放会丢数据，多放会重复。本地实测记到的是
`SOURCE_LOG_FILE='binlog.000002', SOURCE_LOG_POS=8326`。

**本地实测结果**：dump 9952 字节 → 加密 → 解回来逐字节一致 → 独立解密确认含
8 张表、目标数据行、完整结束标记；错口令被拒绝。

⚠️ **上传确认之后 `FLUSH BINARY LOGS` 一次，关掉锚点所在的 binlog。**锚点落在正在写的文件上；
之后若一直没有写入，`binlog_ship.sh` 按设计不 FLUSH，那个文件就永远到不了 R2，**恢复最新这份
全量会被拒绝**（报 anchor binlog not shipped）。夜里、周末正是这种状态。VPS 恢复演练撞到过
（2026-09-15：19:17 那份全量的锚点 `binlog.000005:158`，之后无写入）。

**端到端验证**（真 MySQL 8.4 + MinIO，脚本本体原样运行）：写一行 → 推送 → 全量 → 不写入 → 推送两轮 → 恢复最新全量：

| | 旧版 | 修复后 |
| --- | --- | --- |
| 全量之后的推送 | 两轮都 `no writes … nothing to ship`，锚点 `binlog.000003` 留在本机 | 下一轮推走 `binlog.000003`、`000004`，再下一轮才空闲 |
| 恢复最新全量 | `the anchor binlog binlog.000003 is not in R2`，拒绝 | 重放 `000003`–`000004`，1 行，与线上一致 |
| 之后写第 2 行、推送、再恢复同一份 | 2 行 | 2 行 |

代价：每份全量多推两个几百字节的 binlog。

#### R2 上的保留期（Kelvin 2026-09-14 定）

| 前缀 | 内容 | 保留 | 谁删 |
| --- | --- | --- | --- |
| `full/billing-<UTC 时间戳>.sql.enc` | 每日全量 | **35 天** | R2 lifecycle |
| `binlog/<server_uuid>/binlog.NNNNNN.enc` | binlog | **35 天** | R2 lifecycle |
| `monthly/billing-YYYYMM.sql.enc` | 当月第一份成功的全量 | **366 天**（12 个月，闰年不少一天） | R2 lifecycle |
| `yearly/billing-YYYY.sql.enc` | 当年第一份成功的全量 | **永久**；K16（ADR-0017，2026-11-23 批准）改为 **7 年**（2557 天，含两个闰日不少一天） | R2 lifecycle `yearly-7y`，**待管理员在控制台配**，配好之前仍是永久 |
| `logs/billing-logs-<UTC 时间戳>.tar.gz.enc` | 每天一份的容器日志归档（§7.1） | **35 天** | R2 lifecycle |
| `config/billing-config-<UTC 时间戳>.txt.enc` | 每天一份的部署配置快照（§5.2.8） | **366 天** | R2 lifecycle。⚠️ 留得比别的久：它只有 1 KB 量级，而「机器没了 40 天后才发现」时，它是「要填哪些键」的唯一来源 |

⚠️ **R2 的 lifecycle 只能按「前缀 + 上传后天数」删，挑不出「1 号那一份」**，所以 `backup.sh`
在每日全量上传确认之后，把它在桶内复制到 `monthly/` / `yearly/`：

- **判据是「这个月 / 这一年还没有」，不是「今天是 1 号」**：1 号那一轮失败时第二天自动补上，不会整月缺一份
- **已存在就绝不覆盖**：lifecycle 按上传时间计天数，覆盖一次等于重新计时，还会把月初快照换成更晚的
- **「查有没有 + 复制」在脚本内的 `flock` 里做**（Codex #51 R1）：两轮同时跑（cron 那轮没完、有人手工再跑）会都查到「没有」、后者覆盖前者；cron 行上的锁管不到手工运行。拿不到锁就等（最多 5 分钟），不跳过。本地验证：两轮并发，只有先拿到锁的那轮 `kept as`，另一轮等锁后报 `already exists`
- **按马来西亚日期归属**（固定 +8 小时，不依赖主机 tzdata）：03:17 那一轮 = UTC 前一天 19:17，按 UTC 算「10 月的月备份」会晚一天、多带一整天。所以 `monthly/billing-202610` 是马来西亚 10 月 1 日凌晨那份，内容是**9 月的完整月末**
- 存在与否用 `list-objects-v2` 按精确 key 过滤判断，查询出错就停，不会把「查不到」当成「不存在」去覆盖。⚠️ 第一版用 `--query KeyCount`：aws-cli 自动分页后这个字段恒为 `None`，**月备份一次都没建出来，每轮却都报 already exists** —— 本地 MinIO 演练抓到

⚠️ **35 天删 binlog 不会让 35 天内的每日全量失去 PITR**：一份全量需要的 binlog 都是在它**之后**才上传的，全量还在时它们一定也在。
月 / 年备份的 binlog 则一定早已过期，恢复它们要显式只恢复全量（§5.2.4）。

⚠️ **备份脚本不删 R2 上的任何东西**，也不配 lifecycle：一个每天自动运行的东西不该有删除备份、改桶设置的权限。
规则由人在 Cloudflare 控制台配（R2 → 桶 → Settings → Object lifecycle rules → Add rule，
条件选 **Prefix**、动作选 **Delete uploaded objects after N days**）：

| 规则名 | Prefix | 天数 |
| --- | --- | --- |
| `daily-full-35d` | `full/` | 35 |
| `binlog-35d` | `binlog/` | 35 |
| `monthly-full-366d` | `monthly/` | 366 |
| `logs-35d` | `logs/` | 35 |
| `config-366d` | `config/` | 366 |
| `yearly-7y` | `yearly/` | 2557（K16，待配） |

⚠️ **不要建一条前缀为空的规则**：那会连年备份一起按短期限删掉。`yearly/` 只能有 `yearly-7y` 这一条，天数填 2557，
不要填成 366 或 35。2026 年的年备份（`yearly/billing-2026.sql.enc`，2026-09-15 上传）按这条规则在 2033 年 9 月前后过期。

**生产上已配**（2026-09-15 三条，2026-09-16 补上 `logs-35d`，2026-09-17 补上 `config-366d`；Kelvin 在控制台配）：`full/` 35 天、`binlog/` 35 天、`monthly/` 366 天、`logs/` 35 天、`config/` 366 天，
外加 R2 自带的「未完成分片上传 7 天中止」；`yearly/` 不受任何规则影响。⚠️ 第一次配时 `monthly` 的前缀被填成了
`monthly/366 days`（天数混进了前缀框）—— 那条规则一个对象都匹配不上，月备份会永远累积。**配完要逐条看前缀一栏**。
同日生产上第一次按新脚本跑全量：建出 `monthly/billing-202609.sql.enc` 与 `yearly/billing-2026.sql.enc`，第二次报 `already exists`。

**本地验证**（MinIO 冒充 R2、替身 compose 冒充 MySQL）：首轮建出 `monthly/` 与 `yearly/` 且大小回读一致；第二轮报 `already exists`、两者 ETag 不变；
跨月边界 UTC `2026-09-30T15:59:59Z` → `202609`、`16:00:00Z` → `202610`、`2026-12-31T19:17:00Z` → `202701`。

### 5.2.2 binlog 的磁盘约束

⚠️ **升配内存并没有加磁盘** —— 还是 12 GB 可用。MySQL 8.4 默认保留 binlog
**30 天**、单文件 **1 GB**（实测确认），按默认值走它迟早把磁盘吃光，而
**磁盘写满时 MySQL 直接停止写入**。

改成本地留 **3 天**、单文件 **128 MB**：本地只需要够从最近一次全量做一次 PITR
（全量每天一次，3 天有两天余量），**长期保留是 R2 那一侧的事**。

⚠️ Phase 2 的用量摄取接上来之后 binlog 的增速会完全不同，那时要重新算这个数。

#### 总量上限：MySQL 管不了，只能在外面盯（2026-09-17）

⚠️ **MySQL 8.4 没有 `binlog_space_limit`** —— 在生产那台 8.4.11 上实测：变量根本不存在。
它自己**只会按时间清**，所以「3 天」这个设置对**总量**不构成任何约束：写入量翻十倍时，
三天之内攒出多少就是多少。而磁盘写满时 **MySQL 直接停止写入**。

所以总量口径放在巡检里（`deploy/monitor.sh`，每 5 分钟，§8.1）：

| 口径 | 值 | 越线了怎么样 |
| --- | --- | --- |
| 本地 binlog 总量预算 | **2 GB**（`BILLING_MONITOR_BINLOG_BUDGET_MB`） | 并进**磁盘那个维度**报 P2 —— 都是「磁盘要出事」这一件事，不另开一个检查、不让人收到两条指向同一个原因的通知 |
| 磁盘水位 | 80% / 90%（§8.1） | 最后一道防线。binlog 这条是**早期信号**：它先响 |

**现状**（2026-09-17 实测）：17 个文件、**3 MB**，离 2 GB 预算很远；根分区 48 GB、已用 31%。

⚠️ **量不到的时候不报警**：mysql 没起来是服务维度的事，在磁盘维度再报一次只是双响。

**这条告警响了怎么办**（按顺序）：

1. **先看离机是不是还在跑**：`journalctl -t billing-binlog -p err --since -1h`。
   ⚠️ 十有八九的真实成因是**推送坏了**，binlog 堆在本地推不走 —— 那时该修的是推送，不是删文件
2. 看增速：`docker compose exec -T mysql sh -c 'ls -l /var/lib/mysql/binlog.*'`。
   ⚠️ 如果是用量摄取上线之类的**正常增长**，那就是该重新算预算与保留期了
3. **真要腾地方**：确认那些文件**已经离机**（`backups/binlog/` 的进度记录），再
   `PURGE BINARY LOGS TO 'binlog.NNNNNN'`。
   ⚠️ **绝不能删还没推走的 binlog** —— 那是把 PITR 链直接剪断，而且删掉就没了

### 5.2.3 binlog 离机（已落地，本地演练通过）

⚠️ **RPO ≤ 5 分钟靠的是它，不是全量。**第一版只有全量脚本，而且只能手工跑 ——
Codex #42 R1 指出：机器没了就丢最多一整天的计费数据。

[`deploy/binlog_ship.sh`](../deploy/binlog_ship.sh)，每一轮：

1. `FLUSH BINARY LOGS` —— 让正在写的 binlog 关闭。⚠️ 不 FLUSH 的话 128 MB 的文件要写满才轮转，写入少时那是好几天
2. 已关闭、未推过的文件逐个：从容器取出 → **与 MySQL 记录的大小比对** → 加密 → 解回来逐字节比对 → 上传 → 回读远端大小 → 进度前进
3. 编号**断档就显式失败**（最常见成因：脚本停了超过 3 天，文件在推出去之前被 MySQL 清掉）

⚠️ 远端按 **`server_uuid` 分目录**（`binlog/<uuid>/binlog.000123.enc`）。换主机（恢复之后正是
这种情况）编号从 000001 重来，不分目录会覆盖旧链。全量 dump 里也写进这一行 uuid，
恢复时靠它找链。

### 5.2.4 按时间点恢复（已落地，本地演练通过）

[`deploy/restore.sh`](../deploy/restore.sh) `<全量对象> <新库名> ['YYYY-MM-DD HH:MM:SS' UTC]`：

1. 拉回全量、解密、读出锚点与 uuid
2. **在动任何库之前**列出 binlog 链，必须从锚点那个文件开始、编号连续 —— 缺一个就拒绝
3. 建新库、导入全量（`sql_log_bin=0`）
4. 从锚点位置重放整条链，给了停止时间就停在那一刻

**恢复月备份 / 年备份**：它们的 binlog 早已过了 35 天保留期，默认模式会拒绝（报错里带着下面这个开关的提示）。
接受「只恢复到备份那一刻」时显式加开关：

```bash
BILLING_RESTORE_FULL_ONLY=1 bash deploy/restore.sh monthly/billing-202610.sql.enc billing_incident
```

⚠️ **binlog 链不全时脚本绝不自动退化成只恢复全量。**真出事时如果 binlog 推送早就悄悄坏了，
自动退化会跳过重放、照样报「恢复完成」，静默丢掉最多一整天 —— 丢数据的决定必须是人做的。
开关与停止时间不能同时给（没有 binlog 就停不到某一刻）；只接受 `0` / `1`；开头与结尾各打一行警告写明恢复点。

本地验证：默认模式恢复月备份被拒、**目标库没被创建**；开关 + 停止时间被拒；`BILLING_RESTORE_FULL_ONLY=yes` 被拒；
开关模式恢复成功、全程没有调用 `mysqlbinlog`。

⚠️ **官方 `mysql:8.4` 镜像里没有 `mysqlbinlog`**（只装了 server-minimal，它的源里也装不上
client 包）。解码放在一次性的 `percona/percona-server:8.4.11-11` 容器里 —— 与服务端同为
8.4.11，**只读文件、不连数据库**，SQL 仍交给我们自己那台 mysql 执行。镜像约 440 MB，
只在恢复时才拉。⚠️ 升级 mysql 版本时这个标签要跟着改。

**本地整链演练**（空栈部署 → MinIO 冒充 R2）：

| 场景 | 结果 |
| --- | --- |
| 全量之前写 1 行、之后写 1 行、停止点之后再写 1 行并改掉第 1 行 | —— |
| 恢复到最新 | ✅ 3 行，含那次 UPDATE |
| 恢复到停止点 | ✅ 2 行，UPDATE **没有**生效 |
| 恢复期间生产库 | ✅ 未受影响 |
| 同名演练库再演练一次 | ✅ 仍是 3 行 |
| 删掉链中间一个 binlog | ✅ 拒绝恢复，**目标库根本没被创建** |
| 残留明文 | ✅ 没有（只剩密文与进度记录） |

演练抓到三个缺陷，全部是「每一轮都报成功」的那种：

- ⚠️ 推送循环从 stdin 读清单，而循环体里的 `docker compose exec` **吞掉了 stdin** —— 每轮只推第一个文件，积压越来越多
- ⚠️ 第一版在生产 MySQL 容器里调 `mysqlbinlog`，exit 127（见上）
- ⚠️ 导入不关 `sql_log_bin` 的话，演练本身的导入会进 binlog；变异验证过：同名演练第二次在重放时失败（`ERROR 1007`）

**VPS 实测**（2026-09-14，生产主机、真 R2，恢复进一次性库 `billing_restore_drill`）：

| 项 | 结果 |
| --- | --- |
| binlog 离机 cron | ✅ 每分钟一轮：首轮推 `000001`、`000002`；之后三轮无写入、不 FLUSH；有写入的那轮推 `000003`。`journalctl -t billing-binlog -p err` 近 10 分钟无条目 |
| 恢复链 | ✅ 锚点 `binlog.000002:14835` → 链连续 → 导入 → 重放 `000002`、`000003` |
| 耗时 | ✅ **60 秒**（RTO 预算 4 小时）。重放那一步 49 秒，大头是首次拉 `percona/percona-server` 镜像 |
| 与生产库逐表比对 | ✅ `CHECKSUM TABLE` 对 `users`、`audit_logs`、`refresh_tokens`、`recovery_codes`、`two_factor_settings` 五张有数据的表，演练库与 `billing` **逐对一致** |

⚠️ **`restore.sh` 打出来的行数本身不是证据**：它没有参照物，看不出重放有没有生效。
这次锚点之后 `000002` 只剩 44 字节，全量之后的写入基本都在 `000003` 里 ——
与生产库逐表 `CHECKSUM TABLE` 一致，才证明那部分确实被重放进来了。

⚠️ 重放时 `mysqlbinlog` 打出的 `--database … will include the GTIDs in any case` 警告**无害**：
生产 MySQL 没开 `gtid_mode`（8.4 默认关），事件的 GTID 是 ANONYMOUS，不存在「同一实例上
被当成已执行而静默跳过」的问题。**哪天开了 `gtid_mode`，在同一实例上恢复就会静默丢掉重放**，
那时这个脚本必须改。

**密钥那一半**（同日）：密码管理器里 `master.key` 与 `BILLING_BACKUP_PASSPHRASE` 的离线副本，
与 VPS 上正在用的那两份比对 SHA-256 前 16 位，**两把都一致**。据此推出离线副本可用：
`BILLING_BACKUP_PASSPHRASE` 的线上值就是这次解开 R2 全量与 binlog 的那一份；`master.key` 的线上值
正在解密管理员的 TOTP 注册（两步登录一直可用）。⚠️ 这是「副本与线上逐字节相同」推出的结论，
**没有**在一台干净的机器上只凭离线副本走一遍 ADR-0004 第 6 节「恢复到临时位置 → 解一条已知密文」。
所以当时 §11 那条**没勾**：钥匙对不等于步骤对（文件格式、属主、挂载路径、重启顺序），而 RTO 算的正是步骤。
比对前记得：输入整行（含 `1:` 版本前缀），末尾那个换行由命令补上。

**真解密演练**（2026-09-15，补上上面的缺口）：

| 步骤 | 结果 |
| --- | --- |
| 恢复 09:03 那份全量 + 重放 `000002`–`000004` 进 `billing_keydrill` | ✅ 63 秒，行数与 9-14 那次一致 |
| 取出 `two_factor_settings` 的一条已确认密文 | ✅ 168 字节 |
| 离线副本写成密钥文件，`chown 10001:10001` + `chmod 0400` | ✅ |
| 一次性容器：`--network none`、`--user 10001:10001`、**只挂离线副本**，调 `app.core.crypto` 解密 | ✅ `decrypted OK` |
| 用解出的密钥生成当前 TOTP 码，与管理员手机上的验证器 App 比对 | ✅ **一致**（首轮忘了比对、恢复库已清理；同日从生产库取**同一行**的密文、同样的容器与离线副本重跑后比对） |
| 反向对照：随机生成的错误密钥 | ✅ `DecryptionFailed`，没有输出码 |
| 从开始恢复到解密成功 | **4 分 12 秒**（含手工输入），RTO 预算 4 小时 |
| 清理：`shred` 密钥文件、`SET sql_log_bin=0` 后删演练库 | ✅ |

⚠️ 仍然**不是一台新主机**：这次在生产 VPS 上起断网容器，验证了密钥格式、属主权限、只凭离线副本解密；
「新主机装 Docker、拉镜像、配 `.env`」那段没演练，留给季度演练（§6）。

⚠️ **最新那份全量（19:17 cron 自动跑出的）这次恢复被拒**，改用了 09:03 那份：备份之后没有写入，锚点 binlog
一直没离机。已由 #53 修复（§5.2.1）。

⚠️ **清理演练库时要关 binlog**：`SET sql_log_bin=0; DROP DATABASE billing_restore_drill;`。
这次是直接 `DROP` 的，那条语句进了 binlog —— 以后若拿**这天或更早**的全量、恢复进**同名**演练库，
重放到它会把正在恢复的库删掉。真出事时目标库不同名，不受影响。

这次**没有**覆盖的：§98.1 要求的钱包 / 账本 / 用量 / 支付 / 对账单 / 文档
完整性核对（那些表还不存在）；每日全量的 cron 自动跑出的备份（这次用的全量是手工触发的）。

### 5.2.5 调度

[`deploy/cron.d/ai_billing_hub`](../deploy/cron.d/ai_billing_hub)：binlog **每分钟**、全量每天一次，
日志进 syslog（`journalctl -t billing-binlog`）。

⚠️ **调度保证不了 RPO，只能缩小它、并让它破掉时不可能不被发现**（Codex #42 R2）。
离机时刻 = 下一轮开始 + 那一轮的上传耗时；上传本身慢过 5 分钟时，没有哪种调度拉得回来。
第一版是 `*/4` + cron 行上的 `flock -n`：上一轮没跑完时本轮**静默跳过**，离机间隔变成 8 分钟。
现在：

| 机制 | 挡什么 |
| --- | --- |
| 每分钟一次，锁在**脚本里** | 被跳过的代价是一分钟而不是一个周期 |
| 每一轮（**含被跳过的**）先查心跳：binlog 上一次成功离机距今超过 300 秒 → `err` 级别写 syslog | 卡死、变慢、连续失败，一分钟内冒出来。⚠️ 锁在 cron 行上的话，卡死的那一轮会让之后每一轮在进脚本前就被挡掉，检查永远不跑 |
| **还没成功过一次**（新部署 / 心跳文件丢失）时，从第一次看守的时刻起算 | ⚠️ 第一版此时直接不查（Codex #42 R3）：首次推送卡住就永远不报 —— 而首次上线恰恰最容易出事 |
| 任何失败也以 `err` 级别写 | 与每分钟的 info 输出分开：`journalctl -t billing-binlog -p err` |
| 心跳记 **FLUSH 的时刻**，不是本轮结束的时刻 | 结束时刻会把暴露窗口少算一次上传耗时 —— 恰好在上传变慢时少算最多 |
| 空闲不 FLUSH；「空闲」要求位置没变**且**最新已关闭文件就是推过的最后一个；位置只在整轮成功后记 | 每分钟不造空文件；两道判据各自变异验证过：缺了会在一次上传失败后把积压当成空闲、留在本机 |

**验证**：Windows 本地栈 + MinIO（上表各路径，含「R2 断掉 → 恢复后无新写入 → 积压仍被推走」）；
Ubuntu 容器里用真 `flock`：锁被占且心跳 10 分钟前 → 跳过**并**发出
`logger -p user.err … RPO breached`；心跳新鲜 → 安静跳过；失败 → `err` 告警、exit 1。

⚠️ 装进 `/etc/cron.d` 而不是 `crontab <file>` —— 后者会**整个替换**该用户的 crontab，
同机其它项目的定时任务一并抹掉。安装命令在那个文件开头。

⚠️ **`err` 级别的 syslog 不是告警。**它得被送到人手里 —— 两个备份任务现在走外部心跳（§5.2.6）。
§95 其余指标的告警通道仍未做。

### 5.2.6 心跳监控（Kelvin 2026-09-15 定：Healthchecks.io + Telegram）

⚠️ **最危险的故障不写日志**：cron 没跑、整台 VPS 挂了、脚本卡死 —— 任何基于日志的告警都发不出来。
所以用 dead man's switch：脚本**成功时**向外部服务 ping 一次，**失败时**立刻 ping `/fail`；
外部服务在「该到的 ping 没到」或「收到 fail」时通知人，恢复后再通知一次。

| 任务 | `.env` 变量 | 成功 ping | 立刻 `/fail` | 不 ping |
| --- | --- | --- | --- | --- |
| `binlog_ship.sh` | `BILLING_HEALTHCHECK_BINLOG_URL` | 推送完成、空闲（无写入） | 任何失败、**破 RPO**（含被锁跳过的那轮） | 被锁跳过的那轮 —— 否则一次卡死的推送会被每分钟的「成功」盖住 |
| `backup.sh` | `BILLING_HEALTHCHECK_BACKUP_URL` | 整轮完成（带上文件名） | 任何失败 | `--dry-run`（没有上传） |
| `restore_drill.sh`（§5.2.7） | `BILLING_HEALTHCHECK_DRILL_URL` | 恢复与全部核对通过（带摘要） | 任何失败 | — |
| `log_ship.sh`（§7.1） | `BILLING_HEALTHCHECK_LOGS_URL` | 归档上传确认（带行数与归档目录大小） | 任何失败 | `--dry-run` |
| `config_snapshot.sh`（§5.2.8） | `BILLING_HEALTHCHECK_CONFIG_URL` | 快照上传确认 | 任何失败（含**自查发现密钥**） | `--dry-run` |

- **两个检查分开**：频率差 1440 倍，合成一个的话 binlog 每分钟的心跳会把「全量三天没跑」盖住
- ⚠️ **生产巡检另有三个检查**（容器健康 / `/readyz` / 磁盘），同一个账号、同一条 Telegram，见 §8.1；
  应用自己报的告警维度（`fx_fetch` / `fx_stale`，以后还有更多）也由巡检推，每个维度一个检查，见 §8.4
- ping 带 `-m 10` 超时，失败只记一行、不让本轮失败：数据已经离机，监控服务抖动不该变成「推送失败」；
  binlog 那边卡住的 ping 还会一直占着锁
- 没配地址时照常运行，但失败时多打一行 `nobody will be told about this`
- ⚠️ 心跳地址**不进仓库**：知道它的人都能伪造「成功」

**为什么是 Telegram 不是 WhatsApp**：Healthchecks.io 的 WhatsApp 通知按条计费，定价页上只有
US$20/月的 Business 档起才有额度（「50 SMS & WhatsApp credits」），免费档没有；Telegram 属于普通
聊天集成。也不走自家的 `whatsapp_gateway`：它和本平台在同一台 VPS 上，**机器挂了告警一起挂**，
而那正是最需要告警的时候。

**配置步骤**（Kelvin 做；⚠️ 先部署并按 §5.2.5 重装 cron，否则全量仍在 19:17 跑，检查会一直报迟到）：

1. 注册 healthchecks.io（免费档：20 个检查）
2. Integrations → 添加 **Telegram**，按页面提示在 Telegram 里给它的 bot 发消息完成绑定
3. 新建检查 `ai_billing_hub binlog`：Schedule 选 **Simple**，Period **1 分钟**，Grace **5 分钟**（= RPO）
4. 新建检查 `ai_billing_hub full backup`：Schedule 选 **Cron**，表达式 `17 3 * * *`，时区 **Asia/Kuala_Lumpur**，Grace **1 小时**
5. 两个检查都勾上 Telegram 通知
6. 把两个检查各自的 Ping URL 写进 VPS 的 `.env`：
   ```
   BILLING_HEALTHCHECK_BINLOG_URL=https://hc-ping.com/<binlog 检查的 uuid>
   BILLING_HEALTHCHECK_BACKUP_URL=https://hc-ping.com/<全量检查的 uuid>
   ```
7. 验证：一分钟内 binlog 检查变绿；手工跑一次 `bash deploy/backup.sh`，全量检查变绿
8. 第三个检查 `ai_billing_hub restore drill`：Cron `47 4 * * 0`，时区 **Asia/Kuala_Lumpur**，Grace **2 小时**；
   地址写进 `.env` 的 `BILLING_HEALTHCHECK_DRILL_URL`；手工跑一次 `bash deploy/restore_drill.sh` 验证变绿（§5.2.7）
9. 日志外送的检查 `ai_billing_hub logs`：Cron `47 3 * * *`，时区 **Asia/Kuala_Lumpur**，Grace **2 小时**；
   地址写进 `.env` 的 `BILLING_HEALTHCHECK_LOGS_URL`；手工跑一次 `bash deploy/log_ship.sh` 验证变绿（§7.1）
10. 配置快照的检查 `ai_billing_hub config`：Cron `57 3 * * *`，时区 **Asia/Kuala_Lumpur**，Grace **2 小时**；
    地址写进 `.env` 的 `BILLING_HEALTHCHECK_CONFIG_URL`；手工跑一次 `bash deploy/config_snapshot.sh` 验证变绿（§5.2.8）

**本地验证**（真 MySQL 8.4 + MinIO + 一个记录请求的假心跳服务）：

| 场景 | 收到的 ping |
| --- | --- |
| binlog 推送两个文件 | `POST /hc-binlog` |
| binlog 空闲 | `POST /hc-binlog` |
| 锁被占 + 上次成功在 10 分钟前 | 只有 `POST /hc-binlog/fail`，正文 `RPO breached: … 600s ago (budget 300s)` |
| 全量成功 | `POST /hc-backup`，正文是文件名 |
| 全量 `--dry-run` | 无 |
| 全量失败（R2 连不上） | `POST /hc-backup/fail`，正文 `upload failed; …`，exit 1 |
| 心跳服务连不上 | 无；记 `heartbeat ping failed`，binlog 推送仍 exit 0 |
| 没配地址 + 全量失败 | 无；多打 `nobody will be told about this` |

**生产上已接通**（2026-09-15）：三个检查经 Healthchecks.io 管理 API 建出（名字、周期、宽限与上面配置步骤一致，时区
Asia/Kuala_Lumpur，挂 Telegram 与 email），ping 地址直接写入 VPS 的 `.env`、没有经过任何文档或对话。验证：

| 检查 | 触发 | 状态 |
| --- | --- | --- |
| binlog | cron 每分钟 | up，几分钟内收到 3 次 |
| full backup | 手工 `bash deploy/backup.sh` | up |
| restore drill | 手工 `bash deploy/restore_drill.sh`（`restore drill passed … in 60s; 8 tables; users 1; TOTP secret decrypted`） | up |
| 通知 | 对 full backup 发 `/fail` → down，再发成功 → up | Telegram 收到 DOWN 与 UP |
| services / readyz / disk | 2026-09-16 巡检上线（§8.1） | 三个都 up；磁盘那条做过一次真实 DOWN / UP |
| logs | 2026-09-16 日志外送上线（§7.1） | up（手工跑第一轮，1475 行 / 30 496 字节） |
| config | 2026-09-17 配置快照上线（§5.2.8） | up（手工跑第一轮，20 431 字节，读回后泄漏检查 0） |

建检查用的 read-write API Key 事后已删除（再调用返回 401）；ping 地址不依赖它。

### 5.2.7 每周自动恢复演练（Kelvin 2026-09-15 定每周一次）

⚠️ **全量与 binlog 每天、每分钟都在报成功，但证明它们能恢复的只有真的恢复一次。**手工演练一季度一次，
中间三个月里口令被改、binlog 链断了、镜像拉不到、主密钥与密文对不上，都要等到出事那天才发现。

[`deploy/restore_drill.sh`](../deploy/restore_drill.sh)，cron **每周日马来西亚 04:47**（排在当天 03:17 的全量之后）：

1. 从 **R2** 取最新全量（验的是离机那一份，不是本机 `backups/`）；超过 26 小时就失败 —— 说明全量没到 R2
2. 用 `deploy/restore.sh` **原样**恢复（全量 + binlog 重放）进专用库 `billing_autodrill`，工作目录 `./restore/autodrill`
3. 核对：
   - 表清单与生产库一致
   - `users` 非空
   - 生产有已确认的 2FA 时：在 `--network none`、`--user 10001:10001`、主密钥只读挂入的容器里，用**生产主密钥**解开一条恢复出来的 TOTP 密文。**只打印 `decrypted`**，不打印任何码或密钥（输出进 syslog）
4. **无论成败**：`SET sql_log_bin=0` 后删演练库、删工作目录、删 mysqlbinlog 镜像（约 440 MB；每周重新拉一次，本身也验证了真出事时拉得到）
5. 成功 ping `BILLING_HEALTHCHECK_DRILL_URL`（带「哪份、多旧、多少秒、几张表、解密是否通过」的摘要），失败 ping `/fail`

刻意**不做**的：

- **不和生产逐表比行数 / 校验和**：演练期间生产照常在写，比不出稳定结论；每周误报的检查很快会被所有人无视
- **不替代季度手工演练**：离线副本（密码管理器里那份主密钥）与「新主机从零搭起」只有人能验
- **不自动恢复线上**：恢复到哪一刻、要不要切流量是人的判断，自动做可能拿旧数据盖住仍然正确的数据

已知的误报面：生产在演练前一分钟内做过 DDL（建表 / 删表）时，那条 binlog 还没离机，表清单会对不上。
只在部署迁移时出现，而部署不会排在周日凌晨。

演练库名写死、再与生产库名比一次：清理会无条件 `DROP` 它。

**本地验证**（真 MySQL 8.4 + MinIO + 本地应用镜像的真 `app.core.crypto` + 假心跳服务）：

| 场景 | 结果 | 心跳 |
| --- | --- | --- |
| 正常（带一个上一轮残留的 `billing_autodrill`） | `restore drill passed: … in 7s; 2 tables; users 1; TOTP secret decrypted` | `POST /hc-drill`，正文即摘要 |
| 主机上的主密钥与数据对不上 | `the production master key cannot open a restored TOTP secret (…DecryptionFailed…)`，exit 1 | `/fail` |
| 生产有一张没离机的新表 | `the restored table set differs from billing: live [late_table …] restored […]`，exit 1 | `/fail` |
| R2 上最新全量是 2026-01-01 的 | `the newest full backup … is 6158h old; the daily backup is not reaching R2`，exit 1 | `/fail` |

四个场景结束后：演练库 0 个、工作目录不存在、镜像已删。

### 5.3 恢复之后必须做的对账

INV-14 的设计（DB 是事实来源、Redis/Celery 只承载触发）在这里兑现：恢复之后
**不需要**重放队列，`domain_outbox` 里状态为 `PENDING` 的行会被周期恢复任务自然捡起。

⚠️ 但这意味着**恢复点之后已投递、却因回滚而重新变回 `PENDING` 的行会被重投**。
outbox 的投递语义本来就是 at-least-once，密码重置无害；**Phase 2 接上用量事件与
钱包之后，重投必须是幂等的** —— 那是 Phase 1/2 建表时的事，这里先记下依赖。

---

### 5.2.8 部署配置快照（第三层，2026-09-17 落地）

[`deploy/config_snapshot.sh`](../deploy/config_snapshot.sh)，cron 每天马来西亚 03:57
（排在日志外送之后），加密上传到 R2 的 `config/` 前缀。

⚠️ **这一层不是把 compose / nginx 的文件内容再抄一份。**那些在 git 里，每个 clone 都有 ——
往 R2 抄一遍是做样子。真正**不在 git 里、灾难恢复时又必须知道**的是这些：

| 采集的东西 | 为什么它不在 git 里 |
| --- | --- |
| `.last-good-deploy`（部署的是哪个 commit） | 它是**主机上的状态**，机器没了就没了（§9.5） |
| `.env` 的**键名清单**（值在 Bitwarden） | `.env` 从来不进仓库。⚠️ 少填一个键，栈起得来但行为不对 —— 那种故障最难查 |
| `/etc/cron.d/ai_billing_hub` 的实际内容 | 仓库里那份带 `@DEPLOY_USER@` 占位符，装成什么样只有主机知道 |
| `deploy/nginx/*` 的 sha256 | 用来确认「git 里那一版就是线上跑的那一版」 |
| `docker compose images` | 当时真正在跑的镜像与摘要 |
| `docker compose config --no-interpolate` | 两个 compose 文件合并后的**最终形状**（生产上还叠着 `docker-compose.prod.yml`） |

⚠️ **绝不含任何密钥的值**，两道保证：

1. `--no-interpolate` 让占位符保持 `${VAR}` 原样。**实测**：把 `BILLING_MYSQL_PASSWORD=supersecret`
   塞进环境变量再导出，输出里那个值出现 **0 次**
2. **上传前拿 `.env` 里的真值自查一遍**：口令、R2 凭据、心跳地址逐个 `grep`，撞上就**拒传**。
   ⚠️ 这道自查是给**未来的改动**兜底的 —— 哪天有人把 `--no-interpolate` 去掉，
   一份带口令的快照传上去就收不回来了。
   心跳地址**不是手写清单**（AIH-TASK-043 起）：`.env` 里所有匹配 `^BILLING_HEALTHCHECK_[A-Z0-9_]*_URL=`
   的键逐个自查。以后新增检查（例如 §8.4 的告警维度）只在 `.env` 加地址，不必回来改脚本 ——
   按原来的手写清单，`BILLING_HEALTHCHECK_ALERT_FX_FETCH_URL` / `…_FX_STALE_URL` 根本不会被查（设计闸门 #183 v2 预审的发现）

快照本身仍然加密之后才上传：键名与拓扑也算内部信息。

**本地演练**（真 openssl + 假 docker，四个场景）：

| 场景 | 结果 |
| --- | --- |
| 正常一轮 | 979 字节 → 加密 → 解回来逐字节一致 → 上传并回读核对 → 心跳成功。解开后只有键名，口令出现 **0 次** |
| compose 输出里带上了口令（模拟 `--no-interpolate` 被拿掉） | `ERROR: the snapshot contains the value of BILLING_MYSQL_PASSWORD` → 拒传、`/fail`、exit 1；**桶里没有多出文件** |
| 快照里混进心跳地址 | 同样拒传 |
| `--dry-run` | 生成 + 验证照做，不上传、不 ping |

**生产上已接通**（2026-09-17）：部署 `b597555`（Deploy run 35174856955）→ 重装 cron 为六行 →
建第五个检查 `ai_billing_hub config`（Cron `57 3 * * *`、时区 Asia/Kuala_Lumpur、宽限 2 小时，渠道与既有检查一致）→
Kelvin 在 Cloudflare 加上 `config-366d`（前缀 `config/`、366 天）。建检查用的临时 API Key 事后已撤销。

| 步骤 | 结果 |
| --- | --- |
| 手工跑第一轮 | 快照 **20 431 字节** → 加密 → 解回来逐字节一致 → 上传并回读核对 **20 448 字节** → exit 0 |
| **读回演练** | 从 R2 拉回最新那份 → 用生产口令解开 → 六个小节齐全 |
| 键名清单 | 快照里 **30** 个键 = `.env` 实际 **30** 个 |
| **泄漏检查** | 拿 `.env` 里**每一个**长度 ≥ 8 的真值去 `grep -F` 解开后的快照：**0 个键**的值出现在里面 |
| 心跳 | `ai_billing_hub config` 变绿；八个检查全部 up |

⚠️ **频率是每天，不是「变更后」**（§5.1 的表里写的是后者）：变更检测要么漏、要么吵，
而这份快照只有 1 KB 量级 —— 每天一份既简单又不会漏掉「有人手工改了 `.env` 却没说」。

---

## 6. 加密密钥的宿主机那一半（ADR-0004）

应用侧 T0.8b 已经做完（信封加密、多版本钥匙串、文件注入）。**缺的全在宿主机上**：

- [x] 主密钥文件 `chown 10001:10001` + `chmod 0400`
      （`10001` = `Dockerfile` 里的 `APP_UID`，T0.6 定的）—— 2026-09-15 在 VPS 上核对：`secrets/` 下三个文件（`jwt.key`、`master.key`、`smtp.password`）都是 `10001:10001 400`
- [x] ⚠️ **不得为了读密钥把容器改回 root** —— ADR-0004 明写。2026-09-15 核对：api / celery-worker / celery-beat 里 `id -u` 都是 `10001`
- [x] runbook 写入主密钥恢复**流程**（脱敏），具体值进私有附录 —— 2026-09-16 写进 [runbook](runbook.md)「主密钥（`master.key`）丢失或要在新主机上重建」：文件格式与属主、**只比对哈希前缀不打印内容**、断网容器里真解一条 TOTP 密文才算数；值只在 Bitwarden 里
- [ ] 季度恢复演练包含主密钥恢复

⚠️ **Compose 的 `file:` secret 走 bind mount，`uid`/`gid`/`mode` 三个选项只在 swarm
下生效、普通 compose 下被忽略** —— 宿主机文件的属主与权限原样带进容器。所以上面
那条 `chown` 不是建议，是唯一的生效途径。

⚠️ **文件不存在时的行为取决于 Docker 跑在哪里**：

- **生产（Linux 上的 Docker Engine）：创建容器直接失败**（`bind source path does not exist`）。
  2026-10-04 实证：AIH-TASK-042 新增 `secrets/monitor.token` 时宿主机还没有这个文件，部署在
  迁移那一步失败、旧版本原样留着；在宿主机建好文件后重跑部署才成功。
- **Docker Desktop（本机开发）：栈照样起得来** —— 它在宿主机上把缺失的路径建成一个**目录**再
  挂进去，读它抛 `OSError`，于是密钥静默变成空串。T0.8d 当年的「实测」就是这种情况。

所以**新增一个 `file:` secret 时，生产宿主机上的文件必须在合并之前建好** —— 合并到 `main`
就是部署，CI 只跑 `compose config` 和构建、不起容器，拦不住这一条。

---

## 7. 生产日志（§94）

T0.3 做的是日志的**内容与格式**（结构化、request id、脱敏）。§94 还要求下面这些，
**全是部署侧的** —— 2026-09-16 由 [`deploy/log_ship.sh`](../deploy/log_ship.sh) 一并落地：

| 要求 | 现状 | 怎么做到的 |
| --- | --- | --- |
| 轮转 | compose 的 json-file driver：`max-size 10m` / `max-file 3` | ⚠️ 它**按大小轮转，不按时间** —— 那只是「堵住把磁盘写满」，不是保留期。某个服务写快到轮转容量撑不过外送周期时，巡检在 disk 维度报 P2（§8.1「日志写入过快」） |
| 保留期 | ✅ `BILLING_LOG_RETENTION_DAYS`，默认 **30 天**（决策 ⑤） | 每天把容器日志抓出来打包加密成归档，**保留期落在归档上**：本机 30 天、R2 35 天 |
| 磁盘上限 | ✅ `BILLING_LOG_ARCHIVE_CAP_MB`，默认 **512 MB** | 先按保留期删、再按总量从最老删；撞上限**另外**以 err 级别写一条 syslog。加上容器日志那 210 MB，主机层面的日志总量口径 ≈ **0.7 GB** |
| 安全删除 | ✅ `shred -u`（§112） | ⚠️ 边界在脚本注释里写明：日志式文件系统、SSD 磨损均衡、快照 / 写时复制之下**都不保证**覆盖到原物理块。真正兜底的是**归档本身是加密的** |
| 异地留存 | ✅ R2 的 `logs/` 前缀，35 天 lifecycle | 与备份同一个桶、同一个口令、同一套「上传后回读核对大小」 |
| **磁盘告警** | ✅ 巡检每 5 分钟看水位，≥ 80% P2 / ≥ 90% P1 | §8.1。§94 明写的「必须在威胁到 MySQL / 文档存储之前告警」 |

### 7.1 日志外送（`deploy/log_ship.sh`）

每天马来西亚 03:47 由 cron 跑一次（排在 03:17 的全量之后）：
逐服务抓 → 打包 → 加密 → **解回来逐字节验证** → 传 R2 → 清理本机归档。

⚠️ **为什么必须外送，而不是「把保留期调大」**：json-file 按大小轮转，写得快的那天
可能只剩几个小时的历史；而事故调查要看的恰恰是**出事前那几天**。保留期这件事在
本机表达不了，它是**离机那一侧**的属性。
「写得快的那天」现在有告警（AIH-TASK-252）：巡检每 5 分钟逐服务看最近一小时的日志量，
快到每容器的轮转容量撑不过外送周期（缺省约 512 KiB 每小时）时在 disk 维度报 P2，
见 §8.1「日志写入过快」与 [runbook](runbook.md)「日志写入过快」 —— 收到它就该提前手工外送一次。

⚠️ **worker 不逐条记成功的任务**（2026-12-19 起）：周期任务每小时约 1 800 次、绝大多数空转，Celery 缺省给每次打
`received`、`succeeded` 两行 INFO，合计约 1.3 MB 每小时，是告警线的两倍多 —— 30 MB 的轮转容量撑不到下一次外送，
被顶掉的正是出事前的那段，disk 检查也因此长期红着。`app/worker.py` 把这两个 logger 压到 WARNING：任务失败照样是
ERROR，任务自己的日志不受影响。要确认任务在跑，看 `celery inspect stats` 的累计数（runbook「Celery 队列积压」）。

几条与「日志能不能用」直接相关的取舍：

- **`--timestamps` 不是可选的**：compose 默认不打印时间戳，而没有时间戳的日志
  在事故调查里几乎没用 —— 对不上时间线，也拼不起多个服务
- **逐服务一个文件**：混在一起的话，某个服务刷屏会把别人的淹掉
- **窗口从上一次成功那一刻起，宁可重叠不留缝**：重复的行无害，缺掉的那一段没有
  第二个地方能补。⚠️ 状态文件丢失时窗口被夹到 `BILLING_LOG_MAX_WINDOW_HOURS`（默认 7 天），
  否则一次例行外送会变成一次事故
- **状态只在上传确认之后推进**：提前推进的话，一次失败的外送会让那段窗口**再也不会
  被抓第二次** —— 而它多半正是出问题的那一段
- **成功和失败都清理本机归档**：失败的那一轮照样留下一份加密归档，R2 挂一周就攒一周。
  `die` 里也调一次保留期与上限（清理本身出错不盖住真正的失败原因），⚠️ 但**本轮那一份不删** ——
  失败时它是那段窗口目前唯一的副本
- **没配 R2 是显式失败**，不是静默跳过：只留在本机的日志不满足异地留存，而机器没了
  的那一刻正是最需要它的时候
- **全部服务零行只警告、不失败**：一台没人访问的机器就是这样；让它失败会把安静的
  周末变成每周一次的假警报

⚠️ **一条诚实的上限**：归档的完整性取决于抓取那一刻 json-file 里还剩多少 ——
某个服务一天之内写爆 30 MB 时，抓到的就是被截断的一段。频率定成每天而不是每周就是
为了压小这个风险；**要根治得上日志聚合**，那不在 T0.9 的范围里（§8.3）。

**本地演练**（假 docker 提供 `compose logs` 与 aws-cli，真 openssl / tar，八个场景）：

| 场景 | 结果 |
| --- | --- |
| 正常一轮 | 七个服务各 2 行 → 打包加密 → 验证 → 上传 → 回读大小一致 → 状态推进 → 心跳成功，exit 0 |
| `--dry-run` | 抓取 + 加密 + 验证照做，**不上传、不推进状态、不 ping** |
| 上传后大小对不上 | `size mismatch after upload: local 464, remote 463`，`/fail`，exit 1 |
| 没配 R2 | `does NOT satisfy spec §94`，`/fail`，exit 1 |
| 保留期 | 两个 40 天前的归档被安全删除 |
| 总量上限（临时设 3 MB） | 从**最老**开始删到低于上限，err 级 syslog；**本轮刚传的那份绝不删** |
| 状态文件很旧 | `clamping the window`，窗口被夹到 7 天 |
| 所有服务零行 | `WARNING: every service returned zero lines`，照常上传，exit 0 |
| **连续失败**（R2 一直不可用，连跑三轮） | 每轮都 `/fail` 并 exit 1，但**保留期与上限照跑**：过期归档被删、总量被压回上限内。⚠️ Codex #64 R1 指出的缺口：原来 `die` 直接退出，失败留下的归档会一直攒着 —— 而那正是 §94 要防的那件事 |

**归档可读性验证**：把桶里那份密文用口令解开 → `tar tzf` 列出七个 `<服务>.log` →
抽样看到带 RFC3339 时间戳的原始行。⚠️ 与备份同一条：**能传上去不算数，能解开才算**。

**生产上已接通**（2026-09-16）：部署 `308017d`（Deploy run 35109948596）→ 重装 cron 为五行 →
建第四个检查 `ai_billing_hub logs`（Cron `47 3 * * *`、时区 Asia/Kuala_Lumpur、宽限 2 小时，
渠道与另外三个一致）→ Kelvin 在 Cloudflare 加上 `logs-35d` 规则（前缀 `logs/`，35 天）。
建检查用的 read-write API Key 事后已撤销（再调用返回 401）。

| 步骤 | 结果 |
| --- | --- |
| 手工跑第一轮 | mysql 16 / redis 1048 / api 34 / celery-worker 33 / celery-beat 15 / frontend 29 / nginx 300 = **1475 行**；上传确认 **30 496 字节**；`enforcing retention` 照跑；exit 0 |
| **读回演练** | 从 R2 把那份密文拉回来 → 用生产口令解开 → `tar tzf` 列出七个 `<服务>.log` → `api.log` 34 行、首行 `api-1 | 2026-09-16T14:41:35.755734883Z …` |
| 心跳 | `ai_billing_hub logs` 变绿；七个检查（binlog / 全量 / 演练 / services / readyz / disk / logs）全部 up |

⚠️ **一个顺带的观察**：redis 一天 1048 行，占了这一轮的三分之二 —— 它是目前最吵的服务。
现在还在 512 MB 的归档上限之内，但真正要压缩日志量时，先看它。


---

## 8. 监控与告警（§95）

§95 列了 17 项指标，并要求**上线前每一项都有阈值、分级、通知对象、抑制规则和
runbook 链接**。⚠️ **17 项仍未齐** —— 那需要一套指标管道（采集 + 存储 + 规则表达式），
本阶段没有。先落地的是**三条「不落地就永远没人发现」的故障**，它们的共同点是
**不会让任何请求报错**：缺了告警就等于缺了唯一的发现途径。

### 8.1 已落地的三条（2026-09-16）

实现是一个巡检脚本 [`deploy/monitor.sh`](../deploy/monitor.sh)，由 cron **每 5 分钟**
跑一次，结果发到 §5.2.6 那套 Healthchecks.io + Telegram 上（与备份心跳同一条通道）。

| 告警 | 判据 | 阈值 / 分级 | 通知 | 抑制 | runbook |
| --- | --- | --- | --- | --- | --- |
| 容器不健康（含 **celery-beat 停止调度**） | `docker compose ps` 的 `State` / `Health`，八个服务逐个查 | 非 `running` 或非 `healthy`；`mysql` / `api` / `api-b` / `billing_nginx` / `frontend` = **P1**，`redis` / `celery-worker` / `celery-beat` = **P2** | Telegram（检查 `ai_billing_hub services`） | 状态翻转才通知，红着的期间不重复 | [celery-beat 停止调度](runbook.md) |
| **Celery 队列积压**（AIH-TASK-208，并进 services 检查） | 八个服务逐个查完之后，`timeout 10 docker compose exec -T redis redis-cli -n 0 LLEN celery`：broker 库号与 `docker-compose.yml` 的 `BILLING_REDIS_URL` 一致，`celery` 是未配置 `task_default_queue` 时的默认队列。输出不是非负整数（redis 没在跑、命令失败、超时、为空）时跳过、不报，只记 stderr —— redis 停了已由上一行报出 | 长度 ≥ **500** = **P2**，正文 `P2 celery queue backlog <N> (warn <阈值>)`（`BILLING_MONITOR_CELERY_QUEUE_WARN` 可调，不是非负整数时按 500 并记一行）。正常时队列接近 0；Redis 设了 `maxmemory` + `allkeys-lru`，积压过大时消息会被淘汰，这条要在那之前响 | Telegram（检查 `ai_billing_hub services`，不新增检查、不新增 `.env` 地址） | 同上；services 已红时积压不再单独通知 | [Celery 队列积压](runbook.md) |
| **部署没做完，只剩一个接口在接流量**（设计闸门 #916 §5；AIH-TASK-293，并进 services 检查） | 队列积压之后，看部署固定流量用的临时文件 `deploy/nginx/runtime/api-target.inc`（相对部署目录，`BILLING_MONITOR_API_TARGET_FILE` 可改）：存在多久 = 现在减去它的修改时间（`date -r`）。文件不存在（正常状态）、修改时间读不到或在未来时跳过、不报，后两种只记 stderr。内容只认 `deploy/lib/edge.sh` 写出的两种（指向 `api` 或 `api-b`），认不出写 `unrecognized`、照样报 | 存在**超过 30 分钟**（按秒比）= **P2**，正文 `P2 deploy did not finish: <路径> has existed for <整分钟> min (limit <时限> min); the file pins traffic to: <api / api-b / unrecognized> (as written in the file; what nginx answers on /nginx-target is what counts); see docs/runbook.md section 部署中断或只剩一个接口`。`BILLING_MONITOR_API_TARGET_MAX_MINUTES` 可调，只收 1 至 5 位、不以 0 开头的正整数，其他一律按 30 并记一行。部署最坏约 27 分钟，30 分钟还在就不是部署在跑 | Telegram（检查 `ai_billing_hub services`，不新增检查、不新增 `.env` 地址） | 同上；services 已红时不再单独通知 | [部署中断或只剩一个接口](runbook.md) |
| **`billing_readiness_degraded_redis`**；同一维度另有 **`billing_ai_readiness_failed`**（AIH-TASK-075） | 宿主机 `GET /readyz`，**读响应体**：`data.status != "ok"`；之后再 `GET /healthz/ai`（默认同一入口，`BILLING_MONITOR_AI_READY_URL` 可覆盖），**状态码与响应体都看**：非 2xx，或正文不含 `"status":"ok"`（前端兜底的 200 HTML 也算失败） | readyz：P2；非 2xx（数据库不通 / API 挂）= **P1**。AI 就绪失败 = **P1**，正文只带 URL 与是否 2xx，不带响应体 | Telegram（检查 `ai_billing_hub readyz`） | 同上 | [Redis / Celery broker 不可用](runbook.md)；[AI 就绪检查失败](runbook.md) |
| 磁盘水位（§94 点名的那条）**与 binlog 总量预算**；同一维度另有 **TLS 证书到期**与**主机时钟同步**（AIH-TASK-150） | `df -P` 查根文件系统与部署目录（按设备去重）；另外进 mysql 容器量一次 binlog 占用。TLS：主机名取 `.env` 的 `BILLING_FRONTEND_BASE_URL`（只认 https；为空或不是 https 时跳过），`timeout 15 openssl s_client` 取对外证书的 `notAfter`。时钟：`timedatectl show -p NTPSynchronized --value`（命令不存在或输出为空时跳过） | 磁盘 ≥ **80%** = P2、≥ **90%** = P1；binlog ≥ **2 GB** = P2。证书剩余 < **21 天** = P2、< **7 天**或已过期 = P1（`BILLING_MONITOR_TLS_WARN_DAYS` / `BILLING_MONITOR_TLS_CRIT_DAYS`），读不到证书 = P2；时钟不是 `yes` = P2（五个阈值都可调；问题行不带主机名） | Telegram（检查 `ai_billing_hub disk`） | 同上 | §7（日志）、§5.2.2 末尾（binlog）；[TLS 证书即将到期或读不到](runbook.md)；[主机时钟未同步](runbook.md) |
| **日志写入过快**（spec §95 log volume growth；AIH-TASK-252，并进 disk 检查） | 时钟之后，对八个服务逐个 `timeout 10 docker compose logs --no-color --no-log-prefix --since 1h <服务> \| head -c <告警线 + 1> \| wc -c`：读满告警线就停，刷屏时巡检自己不读几十 MB。告警线 = 每容器轮转容量（`.env` 的 `BILLING_LOG_MAX_SIZE` × `BILLING_LOG_MAX_FILES`，缺省同 `docker-compose.yml`：10m × 3）÷ **60 小时**，缺省 **524 288 B ≈ 512 KiB 每小时每服务**。60 = （外送每 24 小时一次 + logs 检查宽限 2 小时）× 2（json-file 在盘上给每行包一层 JSON 与时间字段，`compose logs` 读出的纯文本更少）再留余量。⚠️ 判据是「轮转容量撑多久」而不是「比平时多几倍」：平时的量只能从外送归档采样，而归档被轮转封顶，突增时反而漏报（#829 审查）。命令失败、超时、输出为空按 0、不报 —— 容器停了由 services 维度报 | 最近一小时 ≥ 告警线 = **P2**，每个服务一行，正文 `P2 log rate <服务> >= <告警线> B in the last hour (rotation <容量> B per container would not last <小时>h)`。`BILLING_MONITOR_LOG_RATE_HORIZON_HOURS` 可调（不是正整数时按 60 并记一行）；轮转配置不合规时按缺省值并记一行 | Telegram（检查 `ai_billing_hub disk`，不新增检查、不新增 `.env` 地址） | 同上；disk 已红时不再单独通知；disk 的 OK 摘要不变 | §7（日志）；[日志写入过快](runbook.md) |

⚠️ **AI 就绪为什么并进 readyz、而不是自己一个检查**：Healthchecks 免费档的 20 个检查按计划已经排满
（8 个基础检查加 12 个告警维度，见「AI 模块部署前置与配置」末段；实际到 2026-11-03 才全部建出，见 §8.4「生产接通状态」），不新增检查，也不新增 `.env` 键，复用 `BILLING_HEALTHCHECK_READYZ_URL`。
代价正是上面第 1 条取舍要避免的那种：**`ai_billing_hub readyz` 已经红着时（例如 Redis 降级），AI 就绪
随后坏掉不会再单独通知** —— 检查不会再翻转一次。反过来也一样。所以收到 readyz 的通知后，要看
`journalctl -t billing-monitor -p err` 里**每一行**，不能只看第一行就当作唯一原因；修好一个之后检查仍红，
就是另一行还在。复核（45 秒）同样覆盖 AI 那一行。

⚠️ **分级只体现在通知正文的前缀里**（`P1 mysql is not running`）。通道只有一条，
它没有分级概念 —— P1 与 P2 的区别是**人该多快起身**，不是消息走哪条路。

四条设计上的取舍，每一条都对应一种会让告警失效的形态：

1. **三个维度各自一个检查，不合成一个。**外部服务只在**状态翻转**时通知人：
   磁盘先红了之后 MySQL 再挂，检查早已是 down，**不会再有第二条通知**。
   宿主机层面的 TLS 证书与主机时钟（AIH-TASK-150）是例外，并进了磁盘维度：理由是免费档 20 个检查已经用满，
   而 disk 很少变红、被遮住的概率最低。代价与上面 AI 就绪那段一样：**`ai_billing_hub disk` 已经红着时，
   证书或时钟随后出事不会再单独通知**，反过来也一样 —— 收到 disk 的通知要看 `journalctl -t billing-monitor -p err`
   里**每一行**，修好一个之后检查仍红，就是另一行还在。disk 的 OK 摘要会写明两项是否真的执行了
   （`+ tls` / `+ tls skipped`、`+ clock` / `+ clock skipped`）
2. **全绿时也 ping**（dead man's switch）。cron 没跑、整台 VPS 挂了、脚本卡死 ——
   这些情况**不写任何日志**，只有「该到的 ping 没到」能暴露
3. **发现问题先隔 45 秒复核一次。**一次正常部署看起来和故障一模一样：换版本时
   容器有半分钟不是 `healthy`。不复核的话每次部署误报一条，**而被误报训练过的人
   不会再看告警**。
   **复核只重跑第一眼就红的维度，第一眼绿的这一轮就算绿**（2026-12-18 起）：此前四类检查全部重跑、
   以第二眼为准，第二眼才冒出来的问题等于没复核过。那天 `fx_stale` 长期红着，所以每一轮都会走到复核，
   22:15 那次复核落在部署换容器的几秒里，`services` 与 `readyz` 只红了一眼就发了 DOWN。
   代价是两次检查之间才开始的真故障晚一轮（5 分钟）才报
4. **cron 那一行不加 flock。**巡检是只读的，重叠无害；而 flock 会让一次卡死把之后
   每一轮都挡在脚本外面 —— 那种状态下没有任何一轮真的检查过（与 `binlog_ship.sh`
   同一条教训）

`/readyz` 只放行回环与私有网段，而栈的 nginx 默认只绑 `127.0.0.1` —— **宿主机自己
是唯一探得到它的地方**，这也是巡检必须跑在 VPS 上、而不是挂在外部监控服务里的原因。

**配置步骤**（与 §5.2.6 同一个 Healthchecks 账号）：

1. 新建三个检查，Schedule 选 **Simple**，Period **5 分钟**，Grace **15 分钟**
   （容得下一次复核加一次错过）：`ai_billing_hub services` / `ai_billing_hub readyz` /
   `ai_billing_hub disk`
2. 三个都勾上 Telegram
3. 把三个 Ping URL 写进 VPS 的 `.env`：
   ```
   BILLING_HEALTHCHECK_SERVICES_URL=https://hc-ping.com/<services 检查的 uuid>
   BILLING_HEALTHCHECK_READYZ_URL=https://hc-ping.com/<readyz 检查的 uuid>
   BILLING_HEALTHCHECK_DISK_URL=https://hc-ping.com/<disk 检查的 uuid>
   ```
4. 按 §5.2.5 重装 cron（那个文件是**复制**进 `/etc/cron.d` 的，改完不重装不生效）
5. 验证：`BILLING_MONITOR_RECHECK_SECONDS=0 bash deploy/monitor.sh` 手工跑一次，三个变绿

**本地演练**（假 docker + 一个记录请求的假心跳服务，九个场景）：

| 场景 | 收到的 ping | 退出码 |
| --- | --- | --- |
| 全绿 | 三个检查各一次成功 ping | 0 |
| celery-beat `unhealthy` | `services/fail`，正文 `P2 celery-beat health=unhealthy` | 1 |
| mysql 容器不在了 | `services/fail`，正文 `P1 mysql is not running` | 1 |
| `/readyz` 200 但 `degraded` | `readyz/fail`，正文 `P2 billing_readiness_degraded_redis: "redis":"unavailable"` | 1 |
| `/readyz` 503 | `readyz/fail`，正文 `P1 readyz is not answering 2xx` | 1 |
| 磁盘越过警戒线 | `disk/fail`，正文点名挂载点与百分比 | 1 |
| 第一轮红、复核时已恢复 | 三个都是成功 ping | 0 |
| 第一轮绿、复核时才红（另一个维度触发了复核） | 那个维度仍是成功 ping，真坏了由下一轮报 | 看其余维度 |
| 没配 ping 地址 且有问题 | 无 ping，多打一行 `nobody will be told about this` | 1 |
| 心跳服务连不上 | 无；记 `heartbeat ping failed`，巡检结论不变 | 1 |

**生产上已接通**（2026-09-16）：三个检查经 Healthchecks.io 管理 API 建出（周期 300 秒、宽限 900 秒、
通知渠道与既有三个备份检查完全一致），ping 地址直接写入 VPS 的 `.env`、**没有经过任何文档或对话**；
建检查用的 read-write API Key 事后已撤销（再调用返回 401）。

| 步骤 | 结果 |
| --- | --- |
| 部署 `7ae606e`（Deploy run 35053358264） | VPS 工作副本到位，`deploy/monitor.sh` 可执行 |
| 重装 `/etc/cron.d/ai_billing_hub` | 四行：binlog 每分钟、全量 `17 3`、**巡检 `*/5`**、演练 `47 4 * * 0` |
| 手工跑一次（`BILLING_MONITOR_RECHECK_SECONDS=0`） | `all containers healthy (7 services)` / `readyz ok (database + redis)` / `disk below 80% (68%)`，exit 0；三个检查全部变绿 |
| **真实告警演练**：把警戒线临时压到 1% 跑一次 | exit 1；`journalctl -t billing-monitor -p err` 出现 `P2 disk / at 68% (warn 1%)`；`ai_billing_hub disk` 翻成 **down**，Telegram 收到通知 |
| 恢复：按默认阈值再跑一次 | 三个检查回到 up |
| cron 自动跑 | 13:00:02 (MYT) 那一轮自动执行，三条结论与手工一致 |

⚠️ **这条告警上线当天就派上了用场**：接通后顺手查了一眼磁盘现状 —— 根分区 29 GB、已用 **68%**，
离 80% 的警戒线只剩约 3.5 GB，而占大头的是一代代攒下来的部署镜像。那个缺口已由 PR #62 堵住
（`deploy.sh` 的 `prune_old_images`，详见 §3.1 末尾）。**先有会响的告警，才会有人去查这件事** ——
在此之前磁盘涨到 80% 不会有任何信号。

### 8.2 原来钉住的两条（现状）

> ⚠️ **`billing_readiness_degraded_redis`**（T0.5 派生，PR #28 审查指出）：
> `/readyz` 在 Redis 不可用时**刻意**返回 200（理由见 `app/core/config.py`：
> Redis 挂了就把 API 摘出轮转，恰好制造出 INV-1 要防的那种中断）。
> 代价是**负载均衡永远发现不了这个故障，它只能靠日志告警发现**。
> ~~告警落地之前，Redis 静默不可用是一个**已知的、被接受的检测缺口**。~~

→ **已关闭**（2026-09-16）。⚠️ 实现方式与 runbook 原先写的条件**不一样**：没有日志聚合，
判据不是「日志里出现那条 WARNING」，而是**宿主机每 5 分钟直接读一次 `/readyz` 的响应体**。
告警名不变 —— 它是 runbook 与通知之间的稳定契约。日志那条判据等有了日志聚合仍然成立。

> ⚠️ **celery-beat 没有存活探针。**`celery inspect ping` 问的是 worker，够不着 beat。
> T0.8d 之后 beat 已经有了真实的周期任务（outbox 恢复），所以**它崩了就是静默故障**：
> outbox 不再补投、API 一切正常、没有任何报错。

→ **探针**在 T0.6 就补上了（`docker-compose.yml` 里按调度状态文件的 mtime 判活），
**缺的一直是把 `unhealthy` 送到人手里** —— 那一半由 §8.1 的服务维度关闭。

### 8.3 还没有的（诚实清单）

- §95 的 17 项**业务指标**（用量摄取速率、钱包余额异常、支付回调失败率……）：
  需要指标管道，**不在 T0.9 的范围里**，Phase 1 起随功能补。
  ⚠️ 其中 **TLS certificate expiry** 与 **host clock drift** 两项已由 AIH-TASK-150 覆盖（并进磁盘维度，见 §8.1；
  时钟一项看的是「是否在做 NTP 同步」，不量漂移的秒数）；**Celery 队列长度**已由 AIH-TASK-208 覆盖
  （并进 services 维度，见 §8.1；只看默认队列 `celery` 的长度，不量任务耗时与失败率）；
  **log volume growth** 已由 AIH-TASK-252 覆盖（并进 disk 维度，见 §8.1；逐服务看最近一小时的日志量
  够不够轮转容量撑过外送周期）。**HTTP 错误率**与**用量摄取速率**仍要指标管道
- 日志聚合，以及基于日志内容的告警规则（§94 的异地留存也卡在这一条上）
- 告警的**值班与升级路径**：现在只有一个人、一条 Telegram。`P1 30 分钟未响应升级`
  这类规则等有第二个人再谈 —— 写在 runbook 里而不是配置里

### 8.4 应用的告警维度：FX 汇率（AIH-TASK-043，设计闸门 #183 v3）

ADR-0005 第 6 条要的两条告警（连续拉取失败、已发布汇率过期）。判据在应用里算，`deploy/monitor.sh` 只负责读和推：

```text
app/services/alerts.py（维度注册表）→ GET /internal/alerts（纯文本，每行一个维度）
  → deploy/monitor.sh 每 5 分钟读一次 → 每个维度一个 Healthchecks 检查 → Telegram
```

| 维度 | 何时 P2 | Healthchecks 检查 | `.env` 键 | runbook |
| --- | --- | --- | --- | --- |
| `fx_fetch`（2026-11-21 起是 `fx_stale` 一行的成员，没有自己的检查） | 某个配置币种最近 72 小时内**没有任何**成功的拉取记录（`NEW_DRAFT` / `NO_NEW_QUOTE` / `NO_QUOTE_FOR_DATE`），且至少一条 `FAILED`（= 连续 3 天拉取失败）。周末、假期拿到上一个交易日的报价，算成功，不误报 | 随 `ai_billing_hub fx_stale` 推 | — | [FX 拉取失败](runbook.md) |
| `fx_unpublished`（2026-12-19 起是 `fx_stale` 一行的成员，没有自己的检查） | 某个配置币种有比**当前生效**版本更新的 BNM 草稿，写入满 10 分钟仍没有发布 | 随 `ai_billing_hub fx_stale` 推 | — | [新报价没有自动发布](runbook.md) |
| `fx_stale`（合并行，成员 `fx_fetch`、`fx_stale`、`fx_unpublished`；级别取其中最严重的） | 某个配置币种**当前生效**的版本，报价日距今超过 **5 个日历日**（吉隆坡日期相减；Kelvin 2026-09-29 定，见 ADR-0005 收口条件）；或根本没有生效的版本 | `ai_billing_hub fx_stale` | `BILLING_HEALTHCHECK_ALERT_FX_STALE_URL` | [FX 汇率过期或没有生效的汇率](runbook.md) |

行格式与接口细节见 [api.md](api.md)「内部告警接口」。地址规则是通用的：维度 `<名字>` 用
`BILLING_HEALTHCHECK_ALERT_<名字大写>_URL`。以后 T-E、T-H 注册的维度**只在 `.env` 加地址**，`monitor.sh` 与
`config_snapshot.sh` 都不用改（§5.2.8）。

**两层访问控制**：

1. nginx（`deploy/nginx/billing.conf`）：`location = /internal/alerts` 的 allow 名单与 `/readyz` **完全相同**
   （回环、本栈网段、proxy_net），其余 deny；`location /internal/ { deny all; }` 让以后在 `/internal/` 下新增的
   路径默认 403。`tests/backend/test_compose.py` 钉着两份名单一致
2. 应用：`Authorization: Bearer <令牌>`。需要这一层是因为 proxy_net 上还有同机其他项目的容器

**`monitor.sh` 的行为**（`check_alerts` / `publish_alerts`）：

- 令牌文件的**宿主机路径**取 `.env` 的 `BILLING_MONITOR_TOKEN_HOST_FILE`（字面解析，不 source）。令牌本身不进 `.env`
- ⚠️ **令牌不进任何命令行参数**：用 bash 内建的 `read` 读文件、内建的 `printf` 把 `header = "Authorization: Bearer …"`
  写进 curl 的标准输入，`curl --config -` 从标准输入读。写成 `-H "Authorization: Bearer $(cat …)"` 的话，同机任何用户
  `ps` 都看得到
- 每行一个维度、各推一个检查：`OK` 推成功，`P1` / `P2` 推 `/fail`（正文 `P2 fx_stale: …`），并照常以 err 级别写 syslog
- **接口不通（非 200，含令牌配错时的 401 / 404）、令牌文件没配或读不出：只记日志，不推这些维度。**API 挂了时
  readyz 维度已经报了同一个原因，再推就是双响；Healthchecks 的宽限期到了会报「未上报」，所以不会静默
- 缺某个维度的地址：只记一行 `no BILLING_HEALTHCHECK_ALERT_…_URL configured`，其余维度照推
- 复核一并覆盖：有维度不是 `OK` 也先隔 45 秒复核。第一眼 `OK` 的维度保留 `OK`，其余取第二眼（含第一眼没读到的）；
  复核时接口不通，第一眼不是 `OK` 的维度这一轮不推

#### 合并后的运维步骤（设计 §8；Kelvin 或经授权在 VPS 上执行）

⚠️ 下面的 `<部署目录>`、`<部署用户>`、`<端口>` 都是占位符：真实主机名、路径与心跳地址不进仓库。

1. **监控令牌文件** `secrets/monitor.token`：属主 `10001`、**属组为部署用户的主组**、权限 `0440`。
   ⚠️ 与其他 secrets 的 `10001:10001 0400` 不同：`monitor.sh` 由 cron 以**部署用户**（不是 root）运行，`0400` 它读不到，
   告警维度就永远推不出去。容器以 uid 10001 按属主读，部署用户按属组读，其他用户读不到。**不复制第二份令牌**
   （两份要同步轮换），也不为此让容器以 root 运行。

   AIH-TASK-042 部署时这个文件已经建过（§6：缺文件时部署直接失败）。已有且内容不少于 32 个字符就不要重新生成，
   只改属主与权限；没有或内容过短才生成：

   ```bash
   cd <部署目录>
   wc -c secrets/monitor.token            # openssl rand -hex 32 生成的是 65 字节（64 个字符 + 换行）
   # 只在文件不存在或过短时：
   (umask 077; openssl rand -hex 32 > secrets/monitor.token.new) && mv secrets/monitor.token.new secrets/monitor.token
   sudo chown 10001:"$(id -gn <部署用户>)" secrets/monitor.token
   sudo chmod 0440 secrets/monitor.token
   stat -c '%u:%G %a' secrets/monitor.token   # 期望 10001:<部署用户的主组> 440
   ```

   - 以部署用户确认读得到：`test -r secrets/monitor.token && echo readable`（`secrets/` 目录本身也要让部署用户进得去）
   - ⚠️ **不要 `cat` 它**，也不要把内容贴进任何对话或文档；它只在这台主机上
   - 应用每次请求都重新读这个文件：轮换就是重新生成，**不需要重启**
   - `.env` 只加宿主机路径（绝对路径，cron 的工作目录不一定是部署目录）：
     ```
     BILLING_MONITOR_TOKEN_HOST_FILE=<部署目录>/secrets/monitor.token
     ```
   - compose 里的容器内路径（`/run/secrets/billing_monitor_token`）已由 AIH-TASK-042 写死，不经 `.env`

2. **Healthchecks 新建两个检查**（与 §8.1 同一个账号、同样的周期）：Schedule **Simple**，Period **5 分钟**，
   Grace **15 分钟**，勾上 Telegram；名字 `ai_billing_hub fx_fetch` / `ai_billing_hub fx_stale`。Ping URL 写进 `.env`：
   ```
   BILLING_HEALTHCHECK_ALERT_FX_FETCH_URL=https://hc-ping.com/<fx_fetch 检查的 uuid>
   BILLING_HEALTHCHECK_ALERT_FX_STALE_URL=https://hc-ping.com/<fx_stale 检查的 uuid>
   ```
   用量从 8 个变成 10 个（免费档上限 20；T-E +1、T-H 计划 +5 之后是 16 个）。地址同样是凭据，
   `config_snapshot.sh` 按键名模式自查，会自动覆盖这两个新键。

3. **在 worker 容器里手工触发一次拉取**，确认生产 worker 能经 HTTPS 访问汇率来源：
   ```bash
   docker compose exec celery-worker python -c "from app.tasks.fx_fetch import fetch; print(fetch())"
   ```
   `NEW_DRAFT` / `NO_NEW_QUOTE` 是取到了；`FAILED` 没取到 —— 按 runbook「FX 拉取失败」看错误码。
   细节见 [currency-and-fx.md](currency-and-fx.md)「在 worker 容器里手工触发」。

4. **管理员发布第一个汇率版本**（管理端接口，[api.md](api.md)「管理端汇率」；前端页面归 AIH-TASK-036）：
   - 有 BNM 草稿：`GET /api/v1/admin/fx-rates?status=DRAFT&base_currency=USD` 找到它，与 BNM 网站上同一报价日的
     中午场中间价核对一遍，再 `POST /api/v1/admin/fx-rates/{fx_rate_id}/publish`，**不给 `effective_from`**
   - 还没有 BNM 草稿（周末、假期）：`POST /api/v1/admin/fx-rates` 手工录入（`source_reference` 写出处），再发布
   - 时间线为空时不给时刻的发布得到 `[null, null)`（「一直以来」）：此前非 MYR 的事件一律取不到汇率、从未扣过钱，
     补上只是把「无汇率」变成「有汇率」（设计 §2 P1）

5. **验证**：`BILLING_MONITOR_RECHECK_SECONDS=0 bash deploy/monitor.sh` 手工跑一次，日志里出现 `fx_fetch: …`、
   `fx_stale: …` 两行，两个检查变绿。nginx 那一层可以不带令牌直接看状态码（部署时 `deploy.sh` 已 reload 过 nginx）：
   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<端口>/internal/alerts   # 401：名单放行，应用要令牌
   curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:<端口>/internal/other    # 403：/internal/ 其余一律拒绝
   ```
   - 第 4 步之前 `fx_stale` 是 `P2 USD no rate in effect`：这是**预期的**，它会发一条 Telegram；发布之后下一轮恢复
   - 接口返回 404：令牌文件读不出或过短（应用每次请求记一条 ERROR），回到第 1 步；返回 401：`.env` 指向的不是
     容器挂载的那一份文件
   - cron 那一行不变（仍是 `*/5`），**不需要**重装 `/etc/cron.d/ai_billing_hub`

#### 生产接通状态（2026-11-03 核实并补上）

⚠️ **上面第 1、2 步在生产上一直没有做**，直到 2026-11-03：VPS 的 `.env` 里没有 `BILLING_MONITOR_TOKEN_HOST_FILE`，也没有任何 `BILLING_HEALTHCHECK_ALERT_*_URL`，巡检每一轮都记 `no BILLING_MONITOR_TOKEN_HOST_FILE configured: not reporting the alert dimensions`。所以 AIH-TASK-043 起注册的 12 个维度（`fx_fetch` 到 `ai_usage_outbox`）**从来没有推到 Healthchecks、没有通知过任何人**；本文件与 runbook 里「每个维度一个检查」「已用 19 个」之类的说法写的是计划，不是当时的事实。发现于登记「健康告警其余信号」之前的只读核对。

2026-11-03 的处理（Kelvin 同意后在 VPS 上执行）：

| 步骤 | 结果 |
| --- | --- |
| 令牌文件 | 已在位，属主与权限符合第 1 步（`10001:<部署用户的主组> 0440`），没有重新生成 |
| `.env` 加 `BILLING_MONITOR_TOKEN_HOST_FILE` | 改前留了备份；之后巡检读到 12 个维度，但还没有地址，不推 |
| 建 12 个检查 | 经 Healthchecks 管理 API（临时 read-write Key，用完即撤销）建出，名字 `ai_billing_hub <维度>`，周期 300 秒、宽限 900 秒，渠道与既有检查一致；地址直接写入 `.env`，**没有经过任何文档或对话**；改前留了备份 |
| 手工跑一次 | 11 个维度 up；`fx_stale` down：USD 生效汇率的报价日是 2026-10-16（18 天），BNM 每天都有新草稿但没有人发布 |
| 管理员发布 2026-11-03 的 BNM 草稿 | 旧版本在发布时刻截断、新版本接上；下一轮 `fx_stale` 回到 up，20 个检查全部 up |

2026-11-03 起这个项目**正好 20 个检查**（免费档上限）：以后的新信号只能并进已有维度，不能再新建检查（Kelvin 2026-10-17 定，不升级付费档）。2026-11-21 起是 17 个，见下一节。⚠️ 以后核实某条告警是否真的在工作，看 VPS 上 `journalctl -t billing-monitor` 的输出，不要只看本文件。

#### 2026-11-21 合并维度（腾出 3 个检查）

Kelvin 2026-11-21 定：心跳服务继续用免费档、不另开账号（多账号绕过上限算滥用）；由本项目合并维度腾出 3 个检查，
给别的项目用（Stock Core 生产实例两个、共享基建的 MySQL 备份一个，那三个检查不在本仓库建）。

| 合并行（沿用的检查与 `.env` 键） | 成员 | 不再上报、要删的检查 |
| --- | --- | --- |
| `fx_stale`（`ai_billing_hub fx_stale`，`BILLING_HEALTHCHECK_ALERT_FX_STALE_URL`） | `fx_fetch`、`fx_stale`、`fx_unpublished`（2026-12-19 加） | `ai_billing_hub fx_fetch` |
| `usage_pricing_error`（`ai_billing_hub usage_pricing_error`，`BILLING_HEALTHCHECK_ALERT_USAGE_PRICING_ERROR_URL`） | `usage_pricing_error`、`usage_fx_rate_error`、`usage_model_unknown`、`long_prompt_rules`（AIH-TASK-282 加，设计闸门 #911 v7 §2.4；不加检查） | `ai_billing_hub usage_fx_rate_error`、`ai_billing_hub usage_model_unknown` |

- 合并行的级别取成员里最严重的；通知正文按成员顺序列出每个成员的名字、级别与原摘要（`P2 fx_stale: fx_fetch OK: … | fx_stale P2: …`），
  看得出是哪一项出的问题。格式见 [api.md](api.md)「内部告警接口」
- `monitor.sh`、`config_snapshot.sh` 不用改：它们按行、按键名模式通用处理。部署后被并入的三个维度不再出现在接口里，它们的
  检查收不到 ping，宽限期（15 分钟）过后会变 DOWN、发一条「未上报」—— 这是预期的，删掉即可
- 上线顺序：部署 → 确认两个合并行的检查在收心跳 → 在 Healthchecks 控制台删上表第三列的 3 个检查（Kelvin 同意后）→
  `.env` 里那三个键（`BILLING_HEALTHCHECK_ALERT_FX_FETCH_URL`、`…_USAGE_FX_RATE_ERROR_URL`、`…_USAGE_MODEL_UNKNOWN_URL`）
  已没有维度去读，可以删掉（改前留备份）；留着也无害，`config_snapshot.sh` 只拿它们做「快照里不含地址」的自查
- 代价与 `disk`、`services` 并进别的检查相同：合并行已经红着时，另一个成员出事**不会再单独通知**，要看通知正文与
  `journalctl -t billing-monitor -p err` 的每一行

之后这个项目有 **17 个检查**：8 个基础检查（`.env` 键 `BILLING_HEALTHCHECK_<BACKUP|BINLOG|DRILL|LOGS|CONFIG|SERVICES|READYZ|DISK>_URL` 各一个）
加 9 个告警维度（`fx_stale`、`usage_event_conflicts`、`usage_pricing_error`、`usage_failed`、`usage_processing_backlog`、
`wallet_negative_balance`、`outbox_backlog`、`status_webhook`、`ai_usage_outbox`）。空出的 3 个位置给别的项目，本项目仍按
2026-10-17 的规则不新增检查，新信号并进已有维度。

**本地演练**（设计 §7 的 `monitor.sh` 一行；做法同 §8.1：假 docker + 假告警接口 + 一个记录请求的假心跳服务）：

⚠️ **本地演练未执行**：AIH-TASK-043 的实现环境无法运行命令，下表七个场景**一个都还没跑过**，「实际结果」一栏因此全部是「未执行」。
合并前（或合并后、第 5 步验证之前）要有人按 §8.1 的做法逐个手工跑一遍，把观察到的结果填进「实际结果」一栏；
与「应有的结果」不符的，先修 `deploy/monitor.sh` 再上线。

| 场景 | 应有的结果 | 实际结果 |
| --- | --- | --- |
| 接口返回两行 `OK` | `fx_fetch`、`fx_stale` 各一次成功 ping | 未执行 |
| 接口返回 `fx_stale P2 …` | `fx_stale` 推 `/fail`（正文 `P2 fx_stale: …`），err 级 syslog，`fx_fetch` 照推成功；退出码 1 | 未执行 |
| 接口不通（连接失败） | 两个维度都不推；记 `alerts endpoint is not answering 200` | 未执行 |
| 接口 404（令牌文件不可用） | 同上，都不推 | 未执行 |
| `.env` 缺 `BILLING_HEALTHCHECK_ALERT_FX_STALE_URL` | 只记 `no BILLING_HEALTHCHECK_ALERT_FX_STALE_URL configured`，`fx_fetch` 照推 | 未执行 |
| 第一轮 `P2`、复核时已 `OK` | 成功 ping | 未执行 |
| 令牌只经标准输入 | 假 curl 记下的 argv 里没有令牌 | 未执行 |

---

## 9. 部署流水线（CD）

决策 ⑥ 把它划进了 T0.9。spec §123 的 Phase 0 验收要求「CI gates merge and
**deploys an immutable commit image**」，§99 给了具体要求。

### 9.1 形状：薄 workflow + 可演练的脚本

| 文件 | 干什么 | 验证到什么程度 |
| --- | --- | --- |
| [`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml) | 构建镜像 → 推 ghcr → ssh 上去跑脚本 | ⚠️ **从未在真实 VPS 上执行过** |
| [`deploy/deploy.sh`](../deploy/deploy.sh) | 动手前的检查 → 等库 → 建号核对（运行账号）→ 迁移（迁移账号）→ 固定流量 → 逐个换两个接口 → 换其余 → 冒烟 → 失败回滚（顺序见 §9.10；账号两步见[「数据库账号」](#数据库账号)） | ✅ **本地栈上整套演练过**，成功与回滚两条路都跑通 |

⚠️ **逻辑放脚本里不放 YAML 里，只有一个理由**：YAML 里的步骤没有任何办法在生产
之外跑一遍，而迁移顺序、健康等待、回滚恰恰是最不该第一次就在生产上验的东西。

⚠️ **镜像在 GitHub Actions 上构建，不在 VPS 上。**那台机器只有 1–2 核、12 GB 可用
磁盘，上面还跑着另外八个项目 —— 在它上面构建会把同机的别人一起拖慢。

#### 9.1.1 迁移的写法（设计闸门 #916 v11 §2.6，AIH-TASK-286）

迁移仍在换容器之前执行，但新旧代码并存从几秒变成几分钟，回滚后旧代码还要继续用新结构。所以迁移
必须让线上正在跑的每个版本照常读写，且不能锁住 AI 请求路径：

- **等锁上限 3 秒**：`alembic/env.py` 在线模式下给 MySQL 迁移连接设会话级
  `lock_wait_timeout = 3`（默认是一年），在连接建立时直接走 DBAPI 设，不提前开启事务。一条
  `ALTER TABLE` 等在某个长事务后面时，3 秒后失败，部署在迁移步骤中止、旧版本继续跑；后来的查询
  （包括 AI 鉴权）不会排在它后面。3 秒低于 AI 读写库的 5 秒时限。失败了就等那个长事务结束后重新部署。
  SQLite 不受影响。
- **删除类改动拆成两次部署**：删列、删表、改名、收紧约束，先部署「不再用旧结构」的代码，再部署
  删除它的迁移。删除迁移的模块级必须有独占一行、顶格的

  ```python
  SAFE_AFTER = "<40 位小写十六进制提交 SHA>"
  ```

  SHA 是「不再用旧结构」那次改动合并到 `main` 的提交。双引号、等号两边各一个空格、行尾不带注释，
  全文件别处不再出现 `SAFE_AFTER` 这个名字：部署时的兼容检查（AIH-TASK-287）按这一行原文解析，
  要求线上每个版本与回滚版本都已包含这个提交。`tests/backend/test_migration_rules.py` 检查新迁移：
  `upgrade()` 里有删列、删表、改列名、改表名却没写，或写法不对，就失败；只在 SQLite 分支里的不要求。
  收紧约束测试查不出，靠审查（`scripts/review_checklist.md` B 第 13 条）。
- **AI 请求路径用到的表只许在线改**：`ai_client_keys`、`tenants`、`projects`、`ai_providers`、
  `ai_models`、`ai_model_aliases`、`ai_usage_outbox`、`project_subscriptions`。改它们必须用 `op.execute` 的字面 SQL，写明
  `ALGORITHM=INSTANT`，或 `ALGORITHM=INPLACE, LOCK=NONE`，做不到时 MySQL 直接报错而不是悄悄锁表；
  同一个迁移只许这一条 DDL。`DROP TABLE`、`RENAME TABLE`、建删触发器没有 `ALGORITHM` 写法，可以不写，
  但同样只许一条。不许 `TRUNCATE`；不许关 `foreign_key_checks`，所以给这些表加外键、加 CHECK 目前
  做不了，真需要时先升设计版本。按方言分支只认 `if op.get_bind().dialect.name == 'mysql':`，
  SQLite 分支可以用 op 方法。新建别的表、外键指向这些表不算改它们；只读写数据的语句不算 DDL。

静态检查只管本规则落地之后的迁移（`0043` 及以前按文件名冻结，不追溯）。

### 9.2 本地演练的结果

```
成功路径：等库 → 迁移 → 启动 → 七服务健康 → 冒烟 GET /healthz → exit 0
失败路径：冒烟指向一个不通的端口 → 回滚到上一个镜像 → exit 1
```

⚠️ **回滚成功仍然以非零退出。**回滚让服务恢复了，但「这个 commit 上不了线」这件事
不能被一个绿色的 CD 掩盖 —— 那样下一个人会以为它已经上线了。

⚠️ 演练本身抓到一个缺陷：第一版**没等数据库就跑迁移**，MySQL 还在初始化就
Connection refused，被当成「部署失败」而实际只是早了几秒。首次部署与 MySQL 重启后
各会中一次 —— 而那正是最容易手忙脚乱的两个时刻。

⚠️ 那次修的时候只加了「等」没加「拉」，而演练用的栈上 MySQL 本来就在跑，于是没暴露：
**真正的首次部署时 mysql 容器还没被创建**，脚本会一直等到超时（Codex #42 R1）。
现在先 `up -d mysql` 再等。空栈上验证过两边：带着这一行 exit 0；去掉它卡在
`containers not created yet` 直到超时、exit 1。

⚠️ 手动触发时填的 `ref` **必须是完整的 40 位 commit SHA**。workflow 的第一步就校验它，
而且只经环境变量进 shell —— 那是个触发者随手填的文本框，原样拼进脚本就是命令注入
（Codex #42 R1）。短 SHA、分支名、`latest`、带引号或换行的输入全部被拒，本地逐个试过。

⚠️ **边缘 nginx 的配置变更要 reload 才生效**（§2.2）。本地栈上按顺序演练的四种情况：

| 场景 | 结果 |
| --- | --- |
| 以不带安全头的旧配置从零起栈 | 冒烟拦下 `not sending its security headers`，首次部署无回滚目标，exit 1 |
| 磁盘上换成新配置，**去掉 reload 的变异** `deploy.sh`（= 生产上首次加安全头时的状态） | 冒烟拦下并回滚，exit 1 |
| 同一份新配置，真正的 `deploy.sh` | `nginx -t` → reload → `X-Frame-Options: DENY` 出现，exit 0 |
| 磁盘上是写错的配置 | `nginx -t` 失败、不 reload，回滚，exit 1；**线上继续以上一份配置服务，安全头仍在** |

### 9.3 GitHub secret 与 VPS 上的准备

**沿用本工作区其它八个项目的约定**（`rs-roof-pms`、`crm_os`、`erp_os` 等）：
`appleboy/ssh-action` + `VPS_*` 四个 secret + VPS 上一份 git 工作副本 + 路径写死
`/opt/<项目名>`。Kelvin 2026-09-13 已按这套配好前四个。

| Secret | 状态 |
| --- | --- |
| `VPS_HOST` / `VPS_USER` / `VPS_SSH_KEY` / `VPS_PORT` | ✅ 已配（仓库级） |
| **`VPS_FINGERPRINT`** | ⚠️ **还没有，必须补** —— 见下 |

#### 与其它项目**刻意不同**的两处

**① 主机指纹必须校验。**其它八个项目的 deploy workflow **都没有**做这一条。
`appleboy/ssh-action` 的 `fingerprint` 留空时是**静默跳过**校验，而不校验主机指纹
的 SSH 等于把部署私钥交给任何能在中间做手脚的人。所以这里补一个 `VPS_FINGERPRINT`，
并在前面单独检查它非空 —— 没配就让 job 直接红，不让它退化成「不校验」。

取值（**在 VPS 上**执行，要的是 `SHA256:` 开头的那一段）：

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub | awk '{print $2}'
```

⚠️ **必须是 ECDSA 那把，不是 ED25519。**`appleboy/ssh-action@v1.0.3` → `drone-ssh:1.7.3` →
`golang.org/x/crypto v0.17.0`，它不指定主机密钥算法，按库里的偏好顺序
`ECDSA256 → ECDSA384 → ECDSA521 → RSA → … → ED25519` 协商 —— 服务器同时有 ECDSA 与
ED25519 时出示的是 ECDSA，指纹就按那把比。第一版文档写的是 ED25519，首次部署时连续两次
`ssh: handshake failed: ssh: host key fingerprint mismatch`（2026-09-14），换成 ECDSA 后通过。
比对发生在登录认证之前，所以这类失败不会触发 fail2ban，VPS 上也没有执行任何东西。

⚠️ 升级 `appleboy/ssh-action` 版本时这条要重新确认：偏好顺序跟着 `x/crypto` 版本走，后续版本
里有调整过。换版本后第一次部署如果报 fingerprint mismatch，先查新版本协商的是哪种密钥。

**② 检出这次构建的 commit，不 `git pull`。**其它项目用 `git pull --ff-only`，那拿到的
是 main 的最新 HEAD —— 构建完成后又合进来一个 commit 的话，VPS 上跑的部署脚本与
compose 就和镜像不是同一个版本。§99 要求镜像标签对应确切 commit，那条对部署脚本
本身同样成立。

#### ⚠️ 仓库级 secret 与 environment secret 的一处真实差别

`VPS_SSH_KEY` 现在是**仓库级**的。deploy job 引用了 `environment: production`，
所以照样读得到、环境的保护规则也照样生效 —— **但那些规则只拦住了部署 job，没拦住那把私钥**：
仓库级 secret 对仓库里**任何** workflow 都可读，不经过环境的任何规则。（2026-09-18 起环境只剩
「只允许 main」一条，人工批准已撤掉，见 §9.4 末尾。）

实际风险不高：来自 fork 的 PR 拿不到 secret（GitHub 不会传给它们），能加 workflow 的
只有有写权限的人。与其它项目一致起见先保持仓库级；想收紧的话把 `VPS_SSH_KEY` 挪到
`production` 环境里即可，workflow 不用改。

#### VPS 上的一次性准备

`/opt/ai_billing_hub` 里已经有 `.env` 和 `secrets/`，所以**不能** `git clone`（它要求空目录）。
改成就地初始化 —— `.env` 与 `secrets/` 都被 `.gitignore` 挡着，不会冲突：

```bash
cd /opt/ai_billing_hub
git init
git remote add origin https://github.com/kelvinpang90/ai_billing_hub.git
git fetch origin
git checkout main
```

宿主机那一侧还要准备好（**都不在仓库里**）：

- `.env`（按 [`.env.example`](../.env.example) 填，含数据库口令、`BILLING_FRONTEND_BASE_URL`、SMTP、R2）
- `secrets/jwt.key`、`secrets/master.key`、`secrets/smtp.password`
- ⚠️ 主密钥文件 `chown 10001:10001` + `chmod 0400`（见 §6）

### 9.4 第一次跑之前

- [x] VPS 内存升配完成（决策 ③）—— 2026-09-15 核对：2 核 / 7.3 GB，swap 4 GB 只用 10 MB（§3.1）
- [x] `VPS_HOST` / `VPS_USER` / `VPS_SSH_KEY` / `VPS_PORT` 已配（2026-09-13）
- [x] ⚠️ **`VPS_FINGERPRINT` 补上**（没有它 job 会直接失败，这是刻意的）—— 已补（2026-09-14，见 §9.3 的 ECDSA 那条）；此后 Deploy 多次成功（最近 run 34952597111）
- [x] `production` environment 开了人工批准与「只允许 main」—— 2026-09-15 经 GitHub API 核对：1 条 required reviewers 规则，deployment branch policy 只有 `main`；run 34952597111 实际停在等待批准。⚠️ **2026-09-18 起撤掉人工批准**（Kelvin 拍板：合并本身就是他的决定，再批一次是同一件事确认两遍）；经 GitHub API 核对现在只剩 `branch_policy` 一条规则，run 35320661422 全程没有停下等批准。见本节末尾
- [x] VPS 上 `/opt/ai_billing_hub` 已 `git init` 并检出 main —— 是一份指向本仓库的 git 工作副本，Deploy 按 SHA 检出（当前 `6ea9dc5`）
- [x] 宿主机的 `.env` 与三个密钥文件就位 —— 2026-09-15 核对三个密钥文件存在且权限正确（§6）；`.env` 就位（部署、备份、心跳都在读它）。SMTP 四项 2026-09-15 补上（§11）
- [x] ghcr 的包可见性确认过（公开仓库默认公开；镜像里没有密钥，与 ADR-0001 一致）—— 2026-09-18：两个包都能**匿名**取到 `1a8300d` 的 manifest（HTTP 200），即公开。镜像在 CI 的干净检出上构建，`.dockerignore` 另外挡了 `.env*`、`*.key`、`secrets/`。所以灾难恢复的新主机拉镜像不需要 `docker login`
- [x] ⚠️ **先手工跑一次 `deploy/deploy.sh`**，别让第一次执行是由一次 push 触发的 —— 2026-09-18 核对：Deploy 的 **20 次** run 全部是 `workflow_dispatch`（18 次成功，最早 2026-09-14），没有一次由 push 触发
- [x] 装上 `deploy/cron.d/ai_billing_hub`（§5.2.5），并看到第一轮 binlog 推送与第一份全量在 R2 里 —— 2026-09-14 首装；2026-09-15 部署 `6ea9dc5` 后重装为三行（binlog / 全量 `17 3` / 演练 `47 4 * * 0`）
- [x] 在 VPS 上对 R2 里的真实备份跑一次 `deploy/restore.sh`（§5.2.4）—— 2026-09-14、09-15 手工，09-15 起每周自动（§5.2.7）
- [x] 上面全部关闭之后，才把 `push: branches: [main]` 触发器加回 workflow —— 2026-09-18 加回

**2026-09-18 起：合并到 `main` 即部署，不经人工批准**（spec §99；Kelvin 拍板）。

这个触发器起初刻意不挂：主机与 secret 就绪之前，一次合并就会把镜像推到 ghcr、再对着一台
没准备好的主机开火。上面的清单全部关闭后才加回，并同时撤掉 `production` 环境的人工批准。
现在的形状：

| 还在的 | 作用 |
| --- | --- |
| 分支保护（PR、五项必需检查、线性历史） | 进 `main` 之前的闸 —— 现在也就是进生产之前的闸 |
| `environment: production` 只允许 `main` | 手动触发时填别的分支会被拒 |
| `workflow_dispatch` | 手工回滚（`ref` 填 `.last-good-deploy` 里那个 SHA，§9.5）与重新部署 |
| `deploy.sh` 的健康检查 + 冒烟 + 自动回滚 | 一次坏的合并最多换来一次红色的 CD 与自动回滚 |
| `concurrency: deploy-production`（不取消进行中的） | 连着合两个 PR 时两次部署排队，不会互相踩 |

⚠️ **合并的时刻就是部署的时刻。**会中断 AI 的改动（MySQL、边缘 nginx、网络的定义变了）合并触发的部署会拒绝、什么都不动，
要挑时间手动触发 Deploy（§9.10）；重的迁移仍要在 PR 正文里写明，由合并的人挑时间合。

**只改文档的合并不部署**（Kelvin 2026-12-27）：全部改动都落在 `docs/**`、任意 `*.md` 或
`.platform/tasks.yaml` 里时，`deploy.yml` 的 `paths-ignore` 不触发；混了别的文件就照常部署。因此生产报出的
提交可能落后于 `main`，中间差的只有这些文件。OpenClaw Worker 交付的任务如果只改文档，合并后等不到部署，
run 会以 `deploy_not_started` 结束，要手工开收尾 PR。

⚠️ 用例 `test_merging_to_main_deploys_and_manual_dispatch_stays` 钉着上面三件事
（只有 `main` 触发、`workflow_dispatch` 留着、仍挂 `environment: production`）。

---

### 9.5 回滚（T0.9 2026-09-16 补上两个缺口）

自动回滚在 `deploy.sh` 的失败分支里：健康检查或冒烟没过 → 把上一版镜像换回来 →
等健康 → **仍然以非零退出**（这次部署没成功，CD 必须是红的）。

补上的两件事：

| 缺口 | 后果 | 现在怎么做 |
| --- | --- | --- |
| 回滚只换后端镜像 | 前端留在坏版本上，栈停在「后端旧、前端新」。⚠️ **这种不匹配是静默的**：两个容器都健康、日志干净，只有用户点到某个新页面才发现它在打一个不存在的接口 | 部署开始时把 `frontend` 正在跑的镜像一并记下，回滚时两个一起换回去。前端此刻没起来时（`ps` 列不出停掉的容器），按后端那一版的标签推出来 —— 两个镜像同一个 commit 构建 |
| 主机上没有「上一个成功部署是哪个 commit」 | 手工回滚要在 workflow_dispatch 里填 `ref`，而唯一的来源是 `docker compose ps` 里正在跑的标签 —— **需要回滚的时候，正在跑的恰恰是坏的那个**。`git log` 也答不了：`main` 上最新那条未必部署过 | 成功部署之后写 `.last-good-deploy`（tag、两个镜像、UTC 时间），并往 `.last-good-deploy-history` 追加一行。下一次部署开始时会把它打进日志 |

⚠️ **记录只在健康检查与冒烟都过了之后写**：记早了的话，一次失败的部署会把「上一个好的」
覆盖成那个坏的 —— 而这份记录是出事那天唯一的依据。

⚠️ **写不下去只是警告，不是一次失败的部署**：那时服务已经健康，把它扔成失败会触发回滚，
而那才是真正制造停机的那一步。

手工回滚的步骤：

```bash
# 在 VPS 上看上一个好的是哪个 commit
cat /opt/ai_billing_hub/.last-good-deploy
# 那一版本身也坏掉时，往前再找一个
tail -5 /opt/ai_billing_hub/.last-good-deploy-history
```

然后用 GitHub Actions 的 **Deploy** workflow（`workflow_dispatch`），`ref` 填那个 SHA。

⚠️ **迁移不回滚**：`deploy.sh` 只换镜像。所以破坏性的迁移必须拆成两次部署
（先加、双写、再删）—— 否则回滚之后，旧代码面对的是一个它不认识的表结构。

⚠️ **手工回滚的两条限制**（设计闸门 #916 §5，步骤见 [runbook](runbook.md)「部署中断或只剩一个接口」一节「回滚的两条限制」）：
回滚到本设计之前的版本（没有 `api-b` 的版本）会中断一次，并留下一个没人用的 `api-b` 要手动删掉；回滚到比 `.last-good-deploy`
更早的版本之前，要列出两版之间写了 `SAFE_AFTER` 的迁移，目标版本不含那个提交就不能回滚，只能往前修。

### 9.6 ⚠️ 一次真实的部署事故：改网络定义把数据库停了（2026-09-16）

**现象**：Deploy run 35121333673 在 VPS 那步 23 秒失败，退出前打的是
`cannot start the database; the application containers are untouched` ——
但**应用容器并非「未受影响」**：`/readyz` 返回 503，mysql 已经停了。

**经过**：那一次部署带着 §10 的网段收窄（本栈网络钉死成 `10.201.0.0/24`）。
`deploy.sh` 的第一步是「先只起数据库」：

```
16:24:01  starting the database
 Container ai_billing_hub-mysql-1 Stopping
 Container ai_billing_hub-mysql-1 Stopped
 Network ai_billing_hub_default Removed          ← 这行是 compose 的意图，不是结果
Error response from daemon: error while removing network:
  network ai_billing_hub_default has active endpoints (redis / nginx / worker / beat / frontend / api)
16:24:05  ERROR: cannot start the database; the application containers are untouched
```

compose 为了按新定义重建网络，**先停掉它要起的那个容器**（mysql），再去删网 ——
而另外六个容器还挂在那张网上，删除失败，于是 mysql 再也没起来。

**为什么没有自动回滚**：失败发生在健康检查**之前**。那条路径按设计是「保持现场不动」
（`die` 的措辞就是这个意思），因为通常这时确实什么都没动。这次它不成立了。

**怎么恢复的**：`docker compose down`（停六个容器 + 删旧网；`proxy_net` 是 external 不受影响、
命名卷保留）→ 重跑同一个 Deploy。恢复后七服务健康、`/readyz` 200、网段 `10.201.0.0/24`。
⚠️ `down` 的代价是 `PREVIOUS_IMAGE` 没了，那一次部署**没有回滚目标** —— 真要回退得用
`.last-good-deploy` 里记的上一版手工再部署一次。

**修在哪**：`deploy.sh` 的 `start_database()`（§9.5 那条 fix 之后的下一条）。
只对「网络要重建」这一个特征做补救：整栈 `stop`（**不是 `down`**，那会删掉容器、
连带回滚落脚点）→ 重试 `up -d mysql`。别的失败照样失败，不在真正的原因上面盖噪声。
迁移仍然排在应用容器之前，顺序没变。

**升级生产的 compose 之前先改 CI**：compose 遇到网络定义改动时怎么反应，各版本不同（设计闸门 #916 §2.5），
`tests/backend/test_deploy_network.py` 用真实 compose 验证部署脚本的判断与换法，`tests/deploy` 用它跑整份部署脚本。
CI 装的是与生产相同的版本，版本号与校验和只写在 `.github/workflows/ci.yml` 的 `backend-tests` 里
「Install the Docker Compose version production runs」一步，`deploy-tests` 用 YAML 锚点引用同一步。
生产要升级 compose 时，先把那两个值改成新版本、开 PR 让测试重跑一遍，通过后再升级生产；没通过就先别升级。

**这次真正值钱的地方**：这是新上线的巡检**第一次逮到真事故** ——
00:25 报出 `P1 mysql is not running` 与 `P1 readyz is not answering 2xx`
（都先复核 45 秒才发），Telegram 收到两条 DOWN。在这之前，这种「应用还在跑、
数据库没了」的状态只有等人去点页面才会发现。

### 9.7 部署之后手工起栈（T0.9 2026-09-18）

**原来的洞**：`deploy.sh` 只在自己运行期间 export `BILLING_IMAGE` / `BILLING_FRONTEND_IMAGE`，
没有落盘。部署结束后在 VPS 上手工 `docker compose up -d`（改完 `.env` 之后最常见），
compose 回落到 compose 文件里的默认标签 `acuven-billing-hub:local` —— VPS 上没有这个镜像，
于是**转头在 VPS 上现场构建**。之前全靠一条口头规矩兜着：「配置变更一律重跑 `deploy.sh <当前 SHA>`」。

**现在**：部署成功（健康检查与冒烟都过了）之后，`deploy.sh` 把这一次的两个镜像写进 `.env`：

```
BILLING_IMAGE=ghcr.io/<owner>/<repo>:<SHA>
BILLING_FRONTEND_IMAGE=ghcr.io/<owner>/<repo>-frontend:<SHA>
```

之后手工的 compose 命令（`exec`、`run`、按服务名的 `up`）用的就是线上那一版。

⚠️ **改 `.env` 之后不再手工 `docker compose up -d`**（设计闸门 #916 §8）：接口拆成两个之后，不带服务名的 `up -d` 会同时重建
`api` 与 `api-b`，两个都起来之前 AI 全断。改成手动触发 Deploy、`ref` 填 `.last-good-deploy` 里的 SHA（与线上容器的标签不一致时
先停下查上一次 Deploy），部署会逐个重建两个接口。也不直接在主机上跑 `deploy.sh`：少了镜像仓库的环境变量就成了演练模式；
而且 `.env` 的改动可能改到 MySQL 或边缘 nginx 的定义，手动触发的 workflow 正好会放行。步骤与例外（运行账号的应急退回、灾难恢复）
见 [runbook](runbook.md)「部署中断或只剩一个接口」。

几点：

- **为什么写 `.env`**：compose 自动读的 env 文件只有 `.env`。在 `.env` 里写 `COMPOSE_ENV_FILES`
  指向第二个文件**不生效**；另生成一个覆盖文件挂进 `COMPOSE_FILE` 倒是生效，但那个文件一旦缺失，
  **所有** compose 命令都报错 —— 包括每 5 分钟的巡检与每天的备份。两条都在本地实测过
- **不影响下一次部署与回滚**：`deploy.sh` 自己 export 的值优先于 `.env`（本地实测）
- **`.env` 装着口令**：只动这两个键，其余行逐字保留；先写临时文件再 `mv`，权限跟原文件一致
  （生产上是 `600`）。只在成功分支写，回滚分支不写 —— `.env` 里留着的恰好就是回滚回去的那一版
- **写不下去只是警告**（与 `.last-good-deploy` 同理），但警告会说清后果：`.env` 里还是**上一次**的
  镜像，手工起栈会悄悄退回去，那时要再手动触发一次 Deploy
- **灾难恢复的新主机上没有这两行**，起应用仍然只走 `deploy/deploy.sh`（[runbook](runbook.md) 第 9 步）

### 9.8 部署后运维步骤：首条税务政策（只做一次；AIH-TASK-079，设计闸门 #332 v3 §8）

合并即按提交 SHA 自动部署，但**部署不写入任何税务政策**：迁移 `0022_tax_policy` 只建表（`tax_policy_locks` 一行、
`tax_policy_versions` 空表），AIH-TASK-078 的服务没有别的入口。首条 `PUBLISHED` 政策只能由运维在部署之后执行一次
CLI 写入。部署顺序（设计 §8，每一步单独部署都安全）：

| 步骤 | 合并 / 动作 | 生产上的结果 |
| --- | --- | --- |
| 1 | AIH-TASK-077（迁移与模型） | 两张表，版本表为空；没有写入方 |
| 1b | AIH-TASK-080（MySQL 行为测试与表结构文档） | 不改运行代码 |
| 2 | AIH-TASK-078（仓储与服务） | 服务函数存在，没有入口；行为不变 |
| 3 | AIH-TASK-079（本 CLI） | `publish-initial-tax-policy` 可用；表仍为空，直到有人运行它 |
| 4 | **运维步骤（只做一次）**：Kelvin 或经 Kelvin 授权的会话在 VPS 上执行 | 一条 MY / SST `PUBLISHED` 政策 + 两条审计 |
| 5 | 文档 PR：ADR-0008 收口条件第 2、3 步标为完成 | **合并后** Phase 4 其余任务才可登记为 `ready` |

⚠️ 下面的 `<部署目录>`、`<管理员邮箱>` 都是占位符：真实主机名、目录与邮箱不进仓库。

**第 4 步**（完整的判定表、核对查询与「绝不能做」见 [runbook](runbook.md)「税务政策：首条政策的发布（只做一次）」）：

1. **核对审批人**：决策人自己的 ADMIN 账号、`ACTIVE`；⚠️ **不是**生产上的验收专用管理员（它的 `approved_by` 会永远
   留在这条政策上）。邮箱**逐字**核对 —— 填成另一个有效 ADMIN 时命令照样成功，而已发布的政策不可改
2. 执行（从不提示输入，`-T` 能跑）：
   ```bash
   cd <部署目录> && docker compose exec -T api python -m app.cli publish-initial-tax-policy --approved-by-email '<管理员邮箱>'
   ```
3. **期望**退出码 0、stdout 一行 `public_id`。退出码 1 且提示已存在 → 已经发布过，**不要再做任何事**。
   **因数据库错误非零退出时，原样再运行一次**：退出码 1 且提示已存在 = 上次其实已提交，按第 4 条核对并取 `public_id`；
   退出码 0 = 这次发布成功。审批人不合格（退出码 1，`No active ADMIN account …`）或邮箱格式不对（退出码 2）时什么都没写，
   改正后重跑
4. **核对**：`tax_policy_versions` 恰好一行（`MY`、`SST`、`rate` 为空、`PUBLISHED`、`[2026-10-16 16:00:00, NULL)`）；
   管理端审计日志按 `entity_type = tax_policy_version` 恰好两条（`TAX_POLICY_CREATE`、`TAX_POLICY_PUBLISH`）
5. ⚠️ **绝不能做**：用 SQL 直接插入 / 改写这张表；`TRUNCATE` 后重跑（政策会换一个 `public_id` 与 `approved_at`，而且
   绕过了所有触发器）；为「换审批人」重跑（会被拒绝，本来也不该）

**第 5 步**：运维步骤完成后开一个文档 PR（不走闸门）：ADR-0008「收口条件」2026-10-17 进度里把第 2、3 步标为完成，
写上日期与 `public_id`（不是秘密，可以进公开仓库）；`docs/TODO.md` D2 一行与 Phase 4 一节去掉「不得开工」的阻塞句。
**仅 079 合并部署不解除 Phase 4 闸门，这个 PR 合并之后才解除**（Phase 4 支付部分另外还要等 D6）。

### 9.9 主机级部署锁：同主机各项目的部署串行（AIH-TASK-226，2026-11-14）

**起因**：同一台主机上的几个项目都是合并即部署。另一个项目部署成功后执行 `docker image prune`，恰好落在本项目
`compose pull` 的那几秒里，containerd 报 `content digest … not found` 或 `failed to extract layer`，部署失败
（2026-10-27、11-03、11-14 三次，失败方都是本项目，重跑即成功）。workflow 的 `concurrency` 只在单个仓库内生效，
管不到别的项目。

**约定**（Kelvin 2026-11-14 批准；约定与参与名单登记在基础设施仓库 README「部署串行化」）：

| 项 | 值 |
| --- | --- |
| 锁文件 | `/run/lock/acuven-deploy.lock`，可用 `ACUVEN_DEPLOY_LOCK` 覆盖。这是发行版的标准锁目录（tmpfs，重启清空），不透露主机或项目目录；写进公开仓库是 Kelvin 批准的例外 |
| 等待上限 | 300 秒，可用 `ACUVEN_DEPLOY_LOCK_WAIT` 覆盖。平时每次持锁 17–45 秒，其余项目全排在前面也不到 3 分钟；超过 5 分钟说明持锁方在回滚、在等健康超时或卡住了，后面的部署应当失败让人看，而不是继续等 |
| 持锁范围 | `deploy.sh` 参数检查之后、第一次碰 docker 之前取锁，一直到脚本退出：拉镜像、迁移、换版本、等健康、冒烟、prune、回滚全在锁内。锁随进程退出由内核释放，任何退出路径都不会留下死锁 |
| 参与的项目 | 第一批：本项目、网店演示站、Stock Core、CRM 演示（三次事故都在这四个之间）；同主机其余用 docker 部署的项目随后在各自的内联部署脚本里加锁 |

各项目把同一段约 20 行的片段嵌在自己的部署脚本里，不依赖主机上的共享脚本：部署跑的必须是「该提交里的脚本」（§9.1），
回滚也要能回到它。只要路径相同、都用 `flock`，各项目即使写法略有不同也能互相排斥。

**排队时的日志**：

```
06:04:46  another deploy holds the host lock (acuven_shop <SHA> pid=12345 since=2026-11-14T06:04:31Z); waiting up to 300s
06:05:02  holding the host deploy lock
06:05:02  currently running: …
```

括号里是锁文件第一行，由持锁方拿到锁之后写下（项目名、标签、pid、UTC 时间），只是给人看的提示，不是判据。写不进去不影响部署，那时括号里是**上一个**写进去的持锁方，可能已经过时（例如锁文件属于另一个用户、本次只能只读打开时）；文件为空时括号里什么都没有（`()`，例如锁文件刚被创建、持锁方还没写下），文件读不到时显示 `unknown`。真正在持锁的是谁，以各项目正在跑的 Deploy 为准。
没有排队时只有 `holding the host deploy lock` 一行。

**等锁超时**：Deploy 以非零退出，日志是

```
ERROR: the host deploy lock was not free within 300s; nothing has been changed (re-run this job)
```

这时**生产没有任何改动**（超时发生在记下当前版本、拉镜像之前），与 `pull failed; nothing has been changed yet` 同一种语义：

1. 先看是谁占着锁、它在做什么：括号里的项目名与时间，对照那个项目的 Deploy 运行。通常它在回滚或在等健康超时，等它结束
2. 它结束之后，在 GitHub Actions 里重跑这次 Deploy（Re-run failed jobs）即可
3. ⚠️ **不要手工删锁文件**：锁是内核挂在打开的文件上的，删掉文件不会让持锁方放手，只会让之后的部署锁在一个新文件上，
   和它并行跑 —— 正是这把锁要防的情况。持锁方确实卡死了，就按它自己项目的处置办法结束那个部署进程，锁随之释放

⚠️ **workflow 超时**：build job 8 分钟、deploy job 22 分钟（合计不超过 30 分钟，设计闸门 #916）。deploy job 的 22 分钟含
等锁 5 分钟，其余是本项目起库、迁移、换接口、冒烟与失败后的回滚。job 超时会在部署进行到一半时切断 SSH，所以不能比这更短。

SSH 步骤（`appleboy/ssh-action`）另有自己的 `command_timeout`，默认 10 分钟，会比 job 超时先到，
所以显式设为 21 分钟，落在 job 的 22 分钟之内。两处要一起改：只放宽 job 超时没有用。

手动触发时 workflow 还会传 `BILLING_ALLOW_OUTAGE=1`，表示同意这次部署中断 AI；合并触发时是空的。
`deploy.sh` 按它决定会中断 AI 的改动放不放行（§9.10）。

### 9.10 部署时 AI 不中断：两个接口、固定流量与手动触发（设计闸门 #916 v11）

设计全文见 [ZERO-DOWNTIME-DEPLOY.md](design/ZERO-DOWNTIME-DEPLOY.md)，这里只写运维要知道的。故障处置见
[runbook](runbook.md)「部署中断或只剩一个接口」。

#### 两个接口

- 接口是两个容器：保留原来的服务名 `api`，新增 `api-b`。镜像、环境变量、密钥、tmpfs、停机宽限、健康检查、资源上限逐项相同
  （`docker-compose.yml` 与生产覆盖文件共用同一个锚点）。迁移、恢复演练与 runbook 里按 `api` 找容器的命令照旧
- 两个在本栈私有网络里共用别名 `billing_api`，边缘 nginx 平时用这个别名，两个轮流接。一个意外退出时，连接被拒或 2 秒连不上
  就换另一个；POST 一旦发出就不再转给另一个，所以已发出的 AI 请求不会被做两遍
- 内存多一个接口容器（上限 768 MB）；数据库连接从最多 25 条变成 50 条
- 停机时先等在途请求做完（最多 85 秒），再等已写出的数据都送到对方才退出：对方 20 秒一点没收就放弃，合计不超过停机宽限 100 秒
  （`app/core/shutdown.py`）。不等的话，慢速下载的最后几 MB 会随容器网络一起丢掉，文件被截断
- 平时一个崩溃：它手上的请求失败，新请求走另一个，Docker 自动重启它；一个卡死：约一半请求超时，由巡检报出、人工重启那一个

#### 部署顺序

1. 取主机锁（§9.9），定下**回滚版本**（`.last-good-deploy` 记的那一版；没有就取 `api` 容器的镜像；都没有就是首次部署），拉新镜像
2. 看上次有没有残留：`deploy/nginx/runtime/api-target.inc` 在就打一行 `WARNING … is left over`，只读不改
3. **动手前的检查**，任一不通过就停、什么都没动：一次性容器对新配置跑 `nginx -t`；中断检查（下面「会被拒绝的改动」）；
   迁移兼容检查（[§9.1.1](#911-迁移的写法设计闸门-916-v11-26aih-task-286) 的 `SAFE_AFTER`）
4. Redis、MySQL、建号核对、迁移。运行中、健康、定义没变的 MySQL **不对它执行任何命令**
5. **固定流量**：选状态更好的那个接口接流量（可用 > 勉强 > 没在跑；相同时选 nginx 现在指向的那个，两个都接时选 `api`），
   写临时文件把流量固定到它，reload 边缘 nginx 并确认生效
6. **逐个换两个接口**：先换没在接的那个 —— 等 reload 之前的 nginx 工作进程都退出（最多 85 秒）、强制重建、等健康（最多 60 秒）、
   在容器内直接检查 `/healthz` 与 `/healthz/ai`；通过就把流量切给它，再同样换另一个；最后核对别名恰好解析到两个接口，删掉临时文件
   （两个都接）。两个都没在跑时（整栈停过、新主机）没有流量可保护，两个一起起
7. 换 worker、beat、前端，等健康
8. 经边缘冒烟；成功后记录版本、清理旧镜像

任何一步都不再执行不带服务名的 `up -d`。正常部署平时从约 45 秒变成 1～2 分钟。

#### 固定流量

- 临时文件 `deploy/nginx/runtime/api-target.inc` 只有两种内容（只走 `api`、只走 `api-b`），由脚本里的常量写出；没有这个文件就是
  两个都接，所以正常状态不依赖任何残留。它在已挂载的目录里，被 `.gitignore` 挡着，`git checkout` 不动它
- 从第一次 reload 起就固定指向其中一个，到两个都换好才取消；取消之前先在 nginx 容器里解析 `billing_api`，必须恰好得到两个接口
  当前的地址，不是就保留固定、按部署失败处理
- **流量现在指向谁，以 nginx 的回答为准**：只许回环访问的 `/nginx-target` 返回 `both`、`api`、`api-b` 之一
  （`docker compose exec -T billing_nginx wget -q -T 2 -O - http://127.0.0.1/nginx-target`），磁盘上的文件可能与它不一致
- 每次 reload 都要确认生效（旧工作进程都在退出、有新的在接活、`/nginx-target` 回答要的值，10 秒内）。没确认就把指向退回 reload 之前的回答；
  退不回去就是「指向不明」：不再动任何接口，直接失败
- 固定期间只有一个接口在接，它这时崩溃，AI 会断到 Docker 把它拉起来；窗口是每次部署的一两分钟。文件留了超过 30 分钟巡检报 P2（§8.1）

#### 会被拒绝、要手动触发的改动

合并触发的部署**从不停止、重建或重启正在运行的 MySQL 与边缘 nginx**：定义没变就不对它们执行命令，定义变了就在动手前拒绝。

| 变了什么 | 合并触发 | 手动触发（`workflow_dispatch`，传 `BILLING_ALLOW_OUTAGE=1`） | 手动触发会断多久 |
| --- | --- | --- | --- |
| MySQL 或边缘 nginx 的定义（运行中容器的配置哈希与新的不同） | 拒绝，什么都没动 | 第 4 或第 5 步按新定义重建 | 断到它恢复健康（nginx 几秒；MySQL 取决于它的启动时间，鉴权要读库，AI 一起断） |
| 网络的定义（任何字段；以 compose 的 `up -d --dry-run` 预演为准） | 拒绝，什么都没动 | 停掉整栈、删掉容器（不带 `-v`，具名卷不受影响），再逐个按新定义拉起，两个接口一起起 | 断到整栈重新起来、两个接口健康（几分钟） |
| nginx 配置改了但 reload 不生效（例如给已有的 `limit_req_zone` 换了 key） | 第 5 步失败：迁移已跑完，没有接口被重建，旧接口照常用旧的 nginx 配置服务 | 强制重建 `billing_nginx` | 几秒 |

- 例外：边缘 nginx 没在运行或两个接口都没在运行（AI 本来就断着）时，合并触发也按放行的做法换网络，否则上一次放行做到一半被切断后，
  重新部署会被自己拦住。这个例外只管网络
- Redis 自己的定义变了不用手动：重建它几秒，AI 照常
- 手动触发就是选好了时间：挑低峰，提前告知用 AI 的产品

#### 被拒绝时的三种提示

| 日志（`ERROR:` 前一行是原因） | 怎么办 |
| --- | --- |
| `outage check: the definition of <mysql / billing_nginx> changed; deploying it recreates the running … and interrupts AI. Refusing to deploy, nothing has been changed. Pick a time and trigger the Deploy workflow manually`，随后 `ERROR: this change interrupts AI and was not released; nothing has been changed` | 线上没动。确认这次改动确实要改 MySQL 或边缘 nginx 的定义（不是误改）；挑低峰时间手动触发 Deploy、`ref` 填这次的 SHA，断的时长见上表 |
| `network: replacing the project network stops and recreates every container of this stack and interrupts AI. Refusing to deploy …`，随后 `ERROR: the project network cannot be replaced by this deploy; nothing has been changed` | 线上没动。同上挑时间手动触发。⚠️ 网络上还挂着不属于本栈的容器时，手动触发也会拒绝（`network: refusing to replace … containers that are not services of this compose file`），先人工把它们移走再触发 |
| `edge: … A merge deploy does not recreate billing_nginx; no api has been recreated. Pick a time and trigger the Deploy workflow manually`，随后 `ERROR: the edge proxy is not running the new configuration; no api has been recreated` | 迁移已跑完、接口没被重建，线上照常用旧的 nginx 配置。挑时间手动触发，会强制重建 `billing_nginx`、断几秒；重建后仍不生效就失败，回头查配置 |

#### 迁移兼容检查拒绝之后

日志是 `migration compatibility: <容器> runs '<版本>': …`（每个不满足的容器一行，写明缺哪个提交），随后
`ERROR: a version on this host cannot take the migrations of <SHA>; nothing has been changed`。这时结构与容器都没变，线上版本不变。

- 原因：这次要上线的删除迁移写了 `SAFE_AFTER = "<提交>"`，而线上某个接口、worker、beat 容器（停着的也算），或回滚版本，还不包含那个提交 ——
  它在迁移之后会读写已经被删掉的结构
- 处理：**先把包含那个提交、但不含这条删除迁移的版本完整部署成功**（`main` 上那次「不再用旧结构」的改动之后、删除迁移之前的提交），
  再部署这一次。完整部署成功后两个接口、worker、beat 都是那一版，`.last-good-deploy` 也指向它，回滚版本随之满足
- 标签不是完整 SHA、或 git 里找不到那个提交，同样按不满足处理：先查主机上的检出有没有完整历史

#### 时间上限与超时被切断后怎么办

最坏情况（设计 §5）：

| 段 | 最坏 |
| --- | --- |
| 等主机锁 | 300 秒 |
| 拉镜像、起库、迁移 | 约 90 秒 |
| reload 确认，正常与回滚共约 6 次 | 60 秒 |
| 换两个接口（各 85 + 60 + 直接检查 20） | 330 秒 |
| 换 worker、beat、前端（beat 自己就要等 90 秒，沿用现有上限） | 180 秒 |
| 冒烟（现有的重试全部用满） | 130 秒 |
| 回滚两个接口 | 330 秒 |
| 回滚其余 | 180 秒 |
| 合计 | 约 1600 秒 |

这超过了 SSH 的 21 分钟（1260 秒）上限（§9.9），是接受了的：要等锁等满、每一步都等满、又恰好在最后的冒烟失败才会到。不出问题的部署远低于上限。

**被切断之后**：

- 正常部署停在「一个容器在接」，AI 不断，留下临时文件。重新部署即可恢复到两个都接：重跑那次 Deploy，或手动触发、`ref` 填同一版或后面的版本
- 手动放行的部署、整栈停过的部署被切断时 AI 可能是断的：同样重新部署，第 4～7 步把服务拉起来；网络还没换完时接着换
- 超过 30 分钟还没重新部署，巡检报 P2（§8.1）

#### 迁移更严

新旧代码会同时跑几分钟，回滚后旧代码还要继续用新结构：不兼容旧代码的迁移必须拆成两次部署（[§9.1.1](#911-迁移的写法设计闸门-916-v11-26aih-task-286)），
迁移连接的等锁上限是 3 秒。

## 10. 七件事的决定（Kelvin，2026-09-13）

| # | 问题 | 决定 | 落在哪一节 |
| --- | --- | --- | --- |
| ① | nginx 接 `infra_nginx` 还是自己面对公网 | **A：走 `infra_nginx`** | §2、§4 |
| ② | 几个 uvicorn worker，兜底限流怎么办 | **A：依赖 nginx 那层**；⚠️ 因 1 核，动作是**不加 `--workers`** | §3 |
| ③ | VPS 规格与余量 | 1 核 / 3.6 GB / 剩 12 GB，已在 swap → **升配内存后再上线** | §3.1 |
| ④ | nginx 换非 root 镜像 | **不换**（①A 之后只收内网流量）。⚠️ 有意识的选择，不是遗漏 | §4 |
| ⑤ | 保留期 | 财务记录先永久保存；**运营日志做成环境变量、暂定 30 天** | §7、下方 |
| ⑥ | CD 单开编号还是算进 T0.9 | **算进 T0.9** | §9 |
| ⑦ | 备份放哪 | **R2**，上传前自己加密；**主密钥不进 R2** | §5.1 |
| ①′ | （2026-09-14 复议）要不要去掉 billing_nginx，统一只用 infra_nginx | **A：保留**。计费平台特有的安全控制留在本仓库 | §2.2 |

### ⚠️ 「先永久保存」有一处推迟、一处不适用

- **推迟**：§112 要求个人数据「不再需要时删除或不可逆匿名化」，与永久保存冲突。
  但 Phase 0 只有管理员账号，**真正的个人数据要等 Phase 4 的客户门户** ——
  所以这条推迟到那时定，不是忽略
- **不适用**：运营日志不能永久保存（磁盘），已单独定为 30 天

### ⚠️ ~~还差一个事实~~ —— **已查实**（2026-09-16），`set_real_ip_from` 已按它收窄

`infra_nginx` 与本平台 nginx 在**同一张 docker 网络 `proxy_net` 上直连容器**，
不经宿主机发布端口（`docker network inspect proxy_net`：本栈 nginx 与 infra_nginx 都在
`172.19.0.0/16` 上）。所以三处一起收窄成：

| 处 | 收窄前 | 现在 | 为什么 |
| --- | --- | --- | --- |
| nginx `set_real_ip_from` | `10.0.0.0/8` + `172.16.0.0/12` + `192.168.0.0/16` + `127.0.0.0/8` | **`172.19.0.0/16`**（proxy_net） | 能够到本栈 nginx 的只有这张网 |
| nginx `/readyz` 的 allow | 同上四段 | `127.0.0.0/8` + **本栈网段** + proxy_net | 经 infra_nginx 进来的请求在这里已经是**客户端真实 IP**，公网一律 deny |
| 应用 `BILLING_TRUSTED_PROXIES` | `172.16.0.0/12,10.0.0.0/8,192.168.0.0/16` | **本栈网段** | api 的直连对端只可能是本栈 nginx |

**本栈网段被钉死成 `10.201.0.0/24`**（`docker-compose.yml` 的 `networks.default.ipam`，**写成字面量、不给环境变量旋钮**：nginx 的 conf 读不到环境变量，`/readyz` 的 allow 名单只能抄一份 —— 留一个只对一半生效的旋钮会让宿主机的巡检被 deny 掉，而那看着像应用出了问题。要换网段就改这两处，守卫用例钉着它们一致）。⚠️ 不钉的话 docker 每次随手分一个 172.x，
「可信代理是谁」就成了每台机器、每次重建都不一样的东西 —— 那正是原来只能拿三段 RFC1918
兜着的原因。选 10.201 是因为它**在 docker 默认分配池（172.17–172.31）之外**，
而且生产 VPS 上 10.x 一个都没用（2026-09-16 实测 `ip -4 route`）。

⚠️ **还剩一层有意保留的信任**：`proxy_net` 上挂着同机另外八个项目的容器，它们仍在
`set_real_ip_from` 的范围里 —— 其中任何一个被攻陷都能伪造 `X-Forwarded-For`。
要再窄一层得让 `infra_nginx` 拿一个**固定 IP**，那是 `vps_infra` 仓库的改动，已记进
[TODO](TODO.md)。

⚠️ **`proxy_net` 的网段由 `vps_infra` 定，不是我们定的。**它变了而这里没跟着改，
后果是**静默失效**：所有请求的来源又变回 infra_nginx 自己，限流与审计 IP 一起失真。
换主机 / 重建 proxy_net 时要先 `docker network inspect proxy_net` 看一眼。

## 11. 收口条件

⚠️ 下面这些**在生产主机可用之前一条都做不了**，本文件只负责把它们说清楚。

- [x] 决策 ①–⑦ 有答案，本文件已按答案补完（2026-09-13）
- [x] ⚠️ **VPS 内存升配完成**（决策 ③）—— 在此之前不要上线。2026-09-15 核对：2 核 / 7.3 GB，swap 几乎未用
- [x] `set_real_ip_from` 按实际拓扑收窄 —— 2026-09-16 查实 infra_nginx 走 `proxy_net` 直连容器，三处一起收窄（nginx 的 `set_real_ip_from` 与 `/readyz` 名单、应用的 `BILLING_TRUSTED_PROXIES`），并把本栈网段钉死成 `10.201.0.0/24`，见 §10 末尾。⚠️ proxy_net 上还有同机另外八个项目的容器，那一层信任是**有意保留**的（要 vps_infra 给 infra_nginx 固定 IP）
- [x] binlog 的磁盘上限定下来（写满时 MySQL 直接停止写入） —— 2026-09-17：本地保留 3 天 / 单文件 128 MB 之外，**再加一条 2 GB 的总量预算**，由巡检每 5 分钟量一次、并进磁盘维度报警（§5.2.2 末尾）。⚠️ **MySQL 8.4 没有 `binlog_space_limit`**（8.4.11 实测），所以这条只能在 MySQL 外面盯；告警响了先查**离机是不是坏了**，删文件是最后一步、且绝不能删没推走的
- [x] compose 补上资源限制（ADR-0002 收口条件）—— 2026-09-13，见 §3.3
- [x] 边缘 nginx 的 `real_ip` 与上游超时 —— 2026-09-13，见 §4
- [ ] 边缘 nginx 的 TLS / 域名（①A：在 `infra_nginx` 那层，本层不做）
- [x] 进程模型定案（保持单进程，见 §3）
- [x] 备份四层全部在跑，且有新鲜度监控 —— 2026-09-17：全量 ✅、binlog ✅、**部署配置 ✅**（§5.2.8，每天一份、不含密钥、上传前自查）；第四层「不可变文档文件」**按 §5.1 的设计就是 Phase 3 才有**，现在没有那类数据。四层各自有独立的心跳检查（§5.2.6）
- [x] **做过一次恢复演练**，含主密钥恢复，并记录实际耗时 vs RTO 4 小时 —— 2026-09-14 数据库 60 秒恢复、与生产逐表校验和一致；2026-09-15 真解密演练：只凭离线 `master.key` 在断网容器里解开恢复库的 TOTP 密文，生成的码与验证器 App 一致，错误密钥被拒，从恢复到解密 4 分 12 秒（§5.2.4 末尾）。这正是 [REVIEW-LOG](REVIEW-LOG.md) 里 #52 分歧选 B 时要求补的那一步
- [x] 宿主机主密钥文件 `chown 10001:10001` + `chmod 0400` —— 2026-09-15 核对（§6）
- [ ] §95 的 17 项指标各有阈值、分级、通知对象、抑制规则、runbook 链接 —— ⚠️ 未做完：**三条被点名的已落地**（§8.1），其余 17 项业务指标要等指标管道，见 §8.3
- [x] `billing_readiness_degraded_redis` 与 celery-beat 存活探针落地 —— 2026-09-16：探针 T0.6 就有（beat 按调度状态文件 mtime 判活），本次补的是**把它送到人手里**：`deploy/monitor.sh` 每 5 分钟巡检容器健康 + `/readyz` 响应体 + 磁盘水位，三个维度各自一个 Healthchecks 检查 + Telegram（§8.1）
- [x] 日志轮转 / 保留 / 上限 / 安全删除 / 异地 / 磁盘告警 —— 2026-09-16：六项都有实现（§7 的表），生产上部署、重装 cron、第四个心跳检查、R2 的 `logs-35d` 规则四件都做完，**手工跑通一轮并从 R2 读回解开核对**（§7.1 末尾）。⚠️ 轮转仍是 json-file 的按大小窗口，保留期由归档承载；根治日志完整性要上日志聚合（§8.3）
- [x] **上线前配好 SMTP**，否则密码重置的信发不出去（outbox 会重试到死信）—— 2026-09-15：Google Workspace（`smtp.gmail.com:587` STARTTLS + 应用专用密码，发信邮箱 `developer@acuventech.com`，显示名 `Acuven Billing`）。生产端到端：`/password/forgot` → outbox 行 `SENT`（第 1 次尝试，约 3 秒）→ 管理员收到信、链接能打开重置页。SPF / DKIM / DMARC 全部 pass，**但 Outlook.com 仍判进垃圾箱**（SCL 5，`SpamFilterAuthJ`）—— 属发信信誉与内容判定，不是配置问题；Phase 4 给客户发信前要重新评估传输（ADR-0009 备选 A）
- [x] 容量基线在**升配后的**生产机上重跑一次 —— 2026-09-17 在生产 VPS 上跑了两轮（[perf-baseline.md](perf-baseline.md) §9）：维持单进程的结论复核通过；顺带发现当时的限额（api 0.5 核）才是最大瓶颈，一次登录 ~600 ms，已调到 1.0 核（登录 279 ms、写路径 308/s）
- [x] 部署流水线在真实 VPS 上跑通一次 —— 2026-09-14 起在真实 VPS 上多次成功；其间 run 34815465122 被冒烟拦下并**自动回滚**（§2.2），也算实地走过一次回滚路径。最近一次是 run 34952597111，部署 `6ea9dc5`。⚠️ §9.4 里「ghcr 包可见性」「先手工跑一次 `deploy.sh`」两条 ~~事后无法核实，仍未勾；push 触发器仍未加回~~ —— 2026-09-18 两条都核实并勾上，push 触发器已加回（合并即部署、不经人工批准，§9.4 末尾）
