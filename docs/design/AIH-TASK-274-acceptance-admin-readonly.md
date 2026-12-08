# AIH-TASK-274..276 设计：只读管理员角色——上线前把验收管理员账号降为只读（已批准 v2）

> **来源**：设计闸门 Issue #886。本文件是 `APPROVED: design v2` 那一版正文的**逐字副本**（送审时状态行为 `READY_FOR_REVIEW`）。审查：v1、v2 都由 Claude Code 审查，两版都没有阻断项；v1 → v2 并入了 v1 审查的五条建议（并发降权改为一条语句按 id 升序加锁、回滚时旧代码的表现写准、只读 POST 预览有意关闭、降回后回读、DISABLED 账号用例）。见 §12。
> 放进仓库，是因为 OpenClaw Worker 在沙箱里不联网、读不到 GitHub Issue。
> **实现以本文件为准**；与 Issue 不一致时，以 Issue #886 上被批准的 v2 为准。设计要改，就回到 Issue 升版本、重新过闸门，不要直接改本文件。

状态：`READY_FOR_REVIEW` · 设计版本：`v2` · 目标 PR：待开（登记 PR 在本设计批准后开）
负责人：Claude
对应需求：`docs/TODO.md`「已阻塞」第一条与「测试专用验收夹具」一节的未勾项：第一个真实客户进生产之前，验收管理员账号必须降权或撤销（三选一：降到只读 / 只限本租户的角色；只在核对期间启用；撤销并把核对改回人工）。2026-09-28 Kelvin 定浏览器验收沿用这个账号，期限到第一个真实客户进生产之前。2026-12-08 Kelvin 批准的当日计划把「上线前处置验收管理员账号」列为一项；这是系统自动开出的任务，Kelvin 不在线，三选一由 Claude 按推荐项选定（理由见 §9），Kelvin 在本闸门与登记 PR 上可以改判。spec §51（一套认证、角色决定可见路由、后端独立鉴权）、§54（ADMIN 强制 2FA）

## 0. 准入判定

本任务档位：**§1–§7**。主题是平台侧认证与授权：新增一个角色，改 `require_admin` 的判定。不碰钱包、账本、定价、汇率、支付、幂等与业务状态机（账号的 role 字段不是状态机，见 §4）。§8–§10 也写，因为上线顺序和三选一的取舍要留证据。

## 1. 目标与边界

### 要解决的问题

生产上的验收管理员（`users` 第 2 行，`docs/TODO.md`「测试专用验收夹具」）是完整的 ADMIN。为了让 OpenClaw 浏览器验收能自动跑，它的密码、TOTP 密钥与恢复码放在同一个文件里（VPS 上仓库外的 0600 文件，Worker 跑验收时从标准输入交给 `scripts/acceptance/admin_customers.mjs`）。这个文件一旦泄露，拿到的就是一个完整的平台管理员会话：能调钱包调整、确认 Rebill、改客户资料、签发集成凭据与 AI 密钥、改支付设置。现在生产上除夹具外只有内部租户，所以暴露面有限；第一个真实客户进来之后，这个前提就不成立了。

浏览器验收本身是只读的：每个任务的验收标准都写着「只点导航链接与页内的只读入口，不点任何会写数据的按钮，不提交任何表单」，所有后端值都取页面自己发出的 GET 响应（被动观察）。所以它用不到写权限。

### 可观察的完成标准

1. `UserRole` 新增 `ADMIN_READONLY`。这个角色调 `/api/v1/admin/*` 下的 GET 接口与 ADMIN 结果相同；调任何非 GET 接口一律 403 `ADMIN_REQUIRED`，并且在处理函数做任何读写之前被拒，库里没有任何变化。
2. `ADMIN_READONLY` 与 ADMIN 一样强制 2FA；调 `/api/v1/customer/*` 一律 403 `CUSTOMER_REQUIRED`。
3. 新增运维命令 `python -m app.cli admin-role --user-id <id> --role ADMIN|ADMIN_READONLY --reason <文字>`，在 ADMIN 与 ADMIN_READONLY 之间切换一个账号的角色，留一条 `USER_ROLE_CHANGED` 审计；不会让库里一个 ACTIVE 的 ADMIN 都不剩。
4. 前端管理端外壳对 `ADMIN_READONLY` 放行（看到与 ADMIN 相同的页面）；验收脚本 `check_audit_entry` 接受 LOGIN 记录的 `actor_role` 为 ADMIN 或 ADMIN_READONLY。
5. 生产上验收管理员的角色是 `ADMIN_READONLY`；之后一次部署后浏览器验收照常 PASS；审计里有那一条 `USER_ROLE_CHANGED`。
6. `docs/runbook.md` 里所有「用验收专用管理员做写入核对」的步骤，改成「先用 `admin-role` 临时升为 ADMIN、做完立刻降回、再原样重跑一次降权命令回读，输出必须是 `user 2: ADMIN_READONLY (unchanged)`」，两次切换都留审计。验收脚本同时接受两种角色，所以忘了降回不会被验收发现；回读这一步就是为它设的。

### 明确不做

- 不做「只限本租户」的管理员：管理端的每个接口都按跨租户设计，按租户收窄要逐个改查询，代价与风险都远大于本设计（§9 第 2 行）。只读角色仍能读所有客户的资料，这是残余风险，写在 §6 与 §10。
- 不在前端按角色隐藏写按钮。只读角色只给验收机器人用，点了写按钮得到的是已有的 403 提示；藏按钮反而会让 `check_account_status` 这类「按钮存在」的验收断言失败。
- 不给只读角色开只读的 POST 接口。管理端有三个 POST 只计算不写库（定价预览 `app/api/admin_pricing_preview.py:32`、Rebill 预览 `app/api/admin_rebills.py:73`、供应商成本对账的预览 `app/api/admin_provider_cost_reconciliations.py:67`），只读角色调它们同样得 403，这是有意的：按方法判定不做例外清单，浏览器验收也不提交这几个表单。
- 不加管理端「改角色」接口。改角色只走 CLI（与 `create-admin` 同一个理由：能在 HTTP 上给自己提权的端点就是后门）。
- 不改 Kelvin 自己的账号，也不处理那个账号 TOTP 泄露过的问题（另有安排）。
- 不改验收命令 `acceptance.browser` 的登记、凭据文件的存放与交接方式（控制面的事）。
- 不加数据库迁移：`users.role` 是 `VARCHAR(64)`（迁移 0003），没有 CHECK 约束限制取值；`ck_users_admin_no_tenant`（`role = 'CUSTOMER' OR tenant_id IS NULL`）对新角色自然成立。

### 现有行为与问题证据

- `app/api/auth.py:337-353` `require_admin`：`user.role is not UserRole.ADMIN` 就 403，否则放行全部方法。角色每次读库（`require_current_user`，`app/api/auth.py:314-323`），所以降权即时生效。
- `app/services/auth.py:396`：`user.role is UserRole.ADMIN` 时强制注册 2FA。
- `app/models/auth.py:53-63`：`UserRole` 只有 ADMIN 与 CUSTOMER。
- 写服务里另有两处按 ADMIN 判 actor：`app/services/internal_billing.py:60`、`app/services/tax_policy.py:147`。只读角色到不了这两处（它们只在写路径上），即使到了也会被拒，是额外一层。
- 验收脚本 `scripts/acceptance/admin_customers.mjs:287`、`:7154` 要求 LOGIN 记录的 `actor_role` 为 ADMIN。
- 前端 `frontend/src/routes/RequireRole.tsx:26-33`、`frontend/src/api/auth.ts:107-109`：只认 ADMIN 与 CUSTOMER，未知角色画错误态。
- `frontend/src/api/adminAudit.ts:30` 的 `AUDIT_ACTIONS` 由 `frontend/src/api/adminAudit.test.ts:163` 与后端 `AuditAction` 逐项比对，新增审计动作要同一个 PR 同步。
- 写入型的人工核对现在用验收管理员：`docs/runbook.md` 第 2385–2422 行（Rebill 确认前的夹具核对）、第 2407 行（夹具补退）、第 2810 行（夹具门户账号开通）。

## 2. 设计概要

### 授权判定（`app/api/auth.py`）

```text
请求 → require_current_user（令牌、ACTIVE、pwv，原样）
     → role == ADMIN                         → 放行（任何方法）
     → role == ADMIN_READONLY 且 method ∈ {GET, HEAD} → 放行
     → 其余                                   → 403 ADMIN_REQUIRED
```

- 判定只看 `request.method`，不看路径：管理端的写接口一律是 POST / PUT / PATCH / DELETE（§7 的路由枚举用例逐个证明，并把「GET 接口都不写业务数据」钉成用例，见下）。新加的写接口不需要记得任何东西就自动对只读角色关闭；新加的 GET 接口自动对只读角色开放，这是「只读」的定义。
- 错误码沿用 `ADMIN_REQUIRED`（403），message 不变。前端已有的 403 提示原样可用；不新增错误码，客户端不需要改。
- 新增模块级常量 `ADMIN_ROLES = frozenset({ADMIN, ADMIN_READONLY})`（放在 `app/models/auth.py`，与 `UserRole` 同处），2FA 强制判断改为 `user.role in ADMIN_ROLES`。

GET 接口里会写库的只有审计（例如下载收据、对账单若记审计），那是记录「谁看了什么」，不是业务数据，允许。路由枚举用例对每个 GET 接口以只读角色各调一次，断言除 `audit_logs` 外所有表行数不变，以此证明。

### 改角色命令（`app/cli.py` 与新模块 `app/services/admin_roles.py`）

```text
python -m app.cli admin-role --user-id <int> --role ADMIN|ADMIN_READONLY --reason <非空文字>
```

一个事务：

1. **一条语句、按主键顺序加锁**：`SELECT id, role, status FROM users WHERE id = :id OR (role = 'ADMIN' AND status = 'ACTIVE') ORDER BY id FOR UPDATE`。目标行与全部 ACTIVE ADMIN 行在同一条语句里按 id 升序上锁，两条并发命令的加锁顺序一致，不会互相死锁（分两条语句先锁目标、再锁其余，两条降权会各持一行互等）。结果里没有目标 id：stderr 一句、退出 2，不写库。
2. 当前角色不是 ADMIN / ADMIN_READONLY（即 CUSTOMER）：拒绝，退出 2。门户账号与管理员之间不互转。
3. 当前角色已等于目标：stdout 说「unchanged」并带当前角色（`user <id>: <角色> (unchanged)`），退出 0，不写审计（重跑是核对，不是第二次变更；runbook 用它做回读）。
4. 从 ADMIN 降为 ADMIN_READONLY 时：第 1 步锁到的行里，除目标外没有 ACTIVE 的 ADMIN 就拒绝，退出 1，提示「会让平台没有可用的 ADMIN」。这些行已被锁住，并发的另一条降权要等本事务结束后才读到它们，不会各自以为还剩对方。
5. 改 `role`、`updated_at`；`record_audit(action=USER_ROLE_CHANGED, entity_type="users", entity_id=str(id), before_state={"role": 旧}, after_state={"role": 新}, reason=<--reason>, actor=None, context=RequestContext(ip_address=None, user_agent="cli"))`；提交。
6. stdout 只打印 `user <id>: <旧> -> <新>`。**不打印、不审计邮箱**（验收账号的标识不进仓库，也不该进终端记录）。

- `--reason` 必填、去首尾空白后非空、上限与审计 `reason` 列相同（255 字符，`app/models/auth.py:387`），超长拒绝（不截断）。
- 不读标准输入、不提示（`docker compose exec -T` 能跑）。
- 不吊销会话：`require_admin` 每次读库，降权在下一次请求生效；升权同理。降权后已签发的访问令牌仍能做 GET，这正是只读角色该有的权限。
- `AuditAction` 新增 `USER_ROLE_CHANGED`（18 字符，列宽 64，无需迁移）；`frontend/src/api/adminAudit.ts` 的 `AUDIT_ACTIONS` 同步加一项。

### 前端（`frontend/src/api/auth.ts`、`frontend/src/routes/RequireRole.tsx`、`frontend/src/routes/index.tsx`）

- `Role` 加 `ADMIN_READONLY`；管理端外壳对 ADMIN 与 ADMIN_READONLY 都放行，`HOME_OF[ADMIN_READONLY]` 是管理端首页；只读角色走到门户被转回管理端首页。其余页面不改。

### 验收脚本（`scripts/acceptance/admin_customers.mjs`）

- `check_audit_entry` 的 `actor_role` 断言改为「ADMIN 或 ADMIN_READONLY」，文件头步骤说明同步。其余步骤不改。

### 上线顺序与生产操作

1. AIH-TASK-274（后端）合并部署：角色存在，没有任何账号是它，行为不变。
2. AIH-TASK-275（前端与验收脚本）合并部署：前端与验收接受新角色，此时验收账号仍是 ADMIN，验收照常 PASS。
3. 生产降权（Claude 在业务主机上做，记进 AIH-TASK-276 的 PR）：在 api 容器里跑 `python -m app.cli admin-role --user-id 2 --role ADMIN_READONLY --reason 'Acceptance admin read-only before first real customer'`，回读：命令输出 `user 2: ADMIN -> ADMIN_READONLY`；之后一次部署后浏览器验收 PASS。
4. AIH-TASK-276（文档）：`docs/runbook.md` 写只读角色、临时升权的步骤与时限，把现有写入型夹具核对改成「升权 → 核对 → 降回」；`docs/TODO.md`「测试专用验收夹具」的未勾项勾上、「已阻塞」第一条删去；`docs/api.md`、`docs/database-schema.md` 补角色说明（后两者若在 274 已改则不重复）。

## 3. 不变量影响矩阵

| 不变量 | 是否触碰 | 可能怎样被破坏 | 设计控制 | 验证方式 |
| --- | --- | --- | --- | --- |
| INV-4 余额只经账本变动 | 间接 | 只读角色绕过判定调到钱包调整 | 所有钱包写接口是 POST，判定在处理函数第一条语句（`require_admin`）就拒绝 | 路由枚举用例：每个非 GET 管理端接口以只读角色调用，403 且所有表行数不变 |
| INV-7 客户不可见成本毛利 | 否 | 只读角色不是客户，走不到客户接口；管理端本来就能看成本 | `require_customer` 只认 CUSTOMER，原样 | 只读角色调 `/api/v1/customer/*` 得 403 `CUSTOMER_REQUIRED` |
| INV-8 租户不可互访 | 否（见 §6 残余风险） | 只读角色能读所有租户 —— 与 ADMIN 相同，不是新的越权 | 不收窄；残余风险写明 | — |
| INV-13 状态与事件原子提交 | 触碰（审计） | 改角色与审计分开提交 | 同一事务，先改后审计再提交；任何一步失败整体回滚 | CLI 用例：审计写入失败时角色不变 |
| 其余（INV-1、2、3、5、6、9、10、11、12、14） | 否 | 本设计不改计费、支付、账本、对账单、用量摄取、队列的任何代码路径，只改「谁能进入」管理端处理函数，且只会更严 | — | — |

## 4. 状态与并发

`users.role` 不是业务状态机；可能的切换只有两条：

| 当前 | 命令 | 前置条件 | 新 | 副作用 | 非法时 |
| --- | --- | --- | --- | --- | --- |
| ADMIN | `--role ADMIN_READONLY` | 降权后仍至少有一个 ACTIVE 的 ADMIN | ADMIN_READONLY | 一条 `USER_ROLE_CHANGED` 审计 | 退出 1，不写库 |
| ADMIN_READONLY | `--role ADMIN` | 无 | ADMIN | 一条审计 | — |
| 同目标 | 任意 | — | 不变 | 无 | 退出 0（幂等） |
| CUSTOMER | 任意 | — | — | — | 退出 2，不写库 |

- 账号 `status`（ACTIVE / DISABLED）不受影响；DISABLED 的账号也可以改角色（只影响它被启用之后的权限），但「至少剩一个 ADMIN」只数 ACTIVE 的。
- 并发：两条命令都用同一条语句按 id 升序锁目标行与所有 ACTIVE ADMIN 行（§2 第 1 步），后到的那条在第一把冲突的锁上等待，前一条提交后才拿到锁并读到提交后的状态；加锁顺序一致，所以不会死锁。万一仍出现锁等待超时或死锁回滚，按 §5「DB 提交失败」处理（退出 1、角色不变、可原样重跑）。
- 幂等：「当前已是目标」直接返回，不写审计；命令可以安全重跑。
- 请求与改角色并发：请求在 `require_current_user` 里读到的是哪一刻的角色，就按哪一刻判；判完之后被降权，正在执行的那一个 GET 照常完成（降权前它本来就有权）。非 GET 请求若在降权提交前已过判定，会以 ADMIN 身份完成 —— 与现在「停用账号」的语义相同（`require_current_user` 也只在入口判一次），可接受。

## 5. 失败与恢复矩阵

| 失败点 | 对外结果 | 数据最终状态 | 是否可重试 | 恢复来源 | 告警 |
| --- | --- | --- | --- | --- | --- |
| 只读角色调写接口 | 403 `ADMIN_REQUIRED` | 不变 | 不适用 | — | 无（预期行为） |
| CLI 参数错（id 不存在、CUSTOMER、reason 为空或超长、角色不合法） | 退出 2 + 一句 stderr | 不变 | 改参数重跑 | — | 无 |
| CLI 会让 ADMIN 清零 | 退出 1 | 不变 | 先建或升一个 ADMIN | — | 无 |
| DB 连接失败或提交失败 | 退出 1 | 回滚，角色不变；提交确认丢失时可能已改 | 原样重跑：已改则输出 unchanged、退出 0 | 重跑即核对 | 无 |
| 降权后验收 FAIL（例如漏改了某处只认 ADMIN 的前端判断） | 部署后验收报 FAIL，Telegram 通知 | 账号是只读 | 是 | `admin-role --role ADMIN` 升回，修了再降 | OpenClaw 验收通知 |
| 274 部署了、275 还没部署时误降权 | 管理端外壳对只读角色画「未知角色」错误态，验收 FAIL | 只读 | 是 | 升回 ADMIN，等 275 部署 | 同上 |
| Redis / Celery 丢失、外部服务超时 | 不适用：本设计不涉及队列与外部调用 | — | — | — | — |

## 6. 数据与安全边界

- **鉴权主体**：`require_admin` 的结果仍以库里的角色为准，令牌里的 `role` claim 不被信任（原样）。只读角色只放行 GET / HEAD；其它方法在处理函数的第一条语句被拒，先于参数解析之后的任何库操作。框架在鉴权之前做的请求体 / 查询串校验不读库（原样）。
- **提权路径**：只有 CLI 能改角色，CLI 只能在业务主机上、以 api 容器内的身份跑（与 `create-admin` 相同）。HTTP 上没有任何改角色的入口。
- **2FA**：只读角色强制 2FA，与 ADMIN 相同。验收账号的 TOTP 已注册，降权不影响登录。
- **残余风险（明说）**：只读角色仍能读全部客户的资料（公司名、联系人、邮箱、电话、钱包、用量、对账单、审计）。凭据文件泄露后，攻击者拿不到写权限，但能读走全部客户数据，这是 PDPA 意义上的数据泄露。本设计把「泄露 = 能动钱、能改配置、能发凭据」降到「泄露 = 能读」，没有消除读的暴露。进一步收窄有两条路，都不在本设计里：① 按租户限定的只读角色（§9 第 2 行）；② 只在验收期间启用账号（§9 第 3 行，要控制面配合）。真实客户数量增长后是否要走其中一条，记在 `docs/TODO.md`「后续计划」，由 Kelvin 定。
- **日志与审计**：CLI 的 stdout / stderr 与审计都不含邮箱；审计 `before_state` / `after_state` 恰好一个键 `role`。只读角色自己的登录等审计照原样记录，`actor_role` 为 `ADMIN_READONLY`。
- **客户侧字段**：不变。只读角色调客户接口一律 403。
- **密钥**：不新增密钥；凭据文件的存放不变（控制面的事）。
- **prompt / response**：不涉及。
- **数据保留**：不新增数据，审计随 `audit_logs` 永久保留（原样）。

## 7. 测试证据计划

| 风险 / 需求 | 层级 | 场景 | 预期 |
| --- | --- | --- | --- |
| 写接口对只读角色关闭 | API（SQLite，复用 `test_admin_customers_api.py` 的路由枚举与 `VALID_BODIES`） | 以只读角色对每个非 GET 管理端路由各调一次，带合法请求体 | 全部 403 `ADMIN_REQUIRED`；调用前后所有表行数不变 |
| 读接口对只读角色开放、且不写业务数据 | API（SQLite） | 以只读角色对每个 GET 管理端路由各调一次 | 没有一个得 403 `ADMIN_REQUIRED`；除 `audit_logs` 外所有表行数不变 |
| ADMIN 不受影响 | API | 现有路由枚举用例原样 | 原样通过 |
| 客户接口拒绝只读角色 | API | 只读角色调每个 `/api/v1/customer` 路由 | 403 `CUSTOMER_REQUIRED` |
| 2FA 强制 | 服务 | 只读角色首次登录（未注册 2FA） | `stage=ENROL_2FA`，不发访问令牌 |
| 停用的只读账号 | API | `status=DISABLED` 的只读角色带有效令牌调 GET | 401 `TOKEN_INVALID` |
| 降权即时生效 | API | ADMIN 拿令牌 → CLI 降权 → 同一令牌调一个 POST 与一个 GET | POST 403、GET 200 |
| CLI 正常路径与审计 | CLI（SQLite） | 降、升各一次 | 角色变了；各一条 `USER_ROLE_CHANGED`，`before_state` / `after_state` 恰好 `{"role"}`，`reason` 为传入值，输出不含邮箱 |
| CLI 幂等 | CLI | 对已是目标角色的账号再跑 | 退出 0、输出 unchanged、审计行数不变 |
| DISABLED 账号改角色 | CLI | 对 `status=DISABLED` 的 ADMIN 降权（另有一个 ACTIVE ADMIN） | 成功，状态仍是 DISABLED，一条审计 |
| CLI 拒绝 | CLI | id 不存在；CUSTOMER；`--reason` 空白；`--reason` 超长；角色写 CUSTOMER | 退出 2，库不变 |
| 不让 ADMIN 清零 | CLI | 只有一个 ACTIVE ADMIN 时降它；另有一个 DISABLED 的 ADMIN 时也降它 | 退出 1，库不变 |
| 并发降权 | CLI（MySQL 分片） | 两个 ACTIVE ADMIN，两个线程同时各降一个 | 恰好一个成功、一个退出 1，库里仍有一个 ACTIVE ADMIN |
| 原子性 | CLI | 让审计写入抛错 | 退出 1，角色不变 |
| 写服务的二道防线 | 服务 | 以只读角色作为 tax_policy 审批人 | 被拒（原有判定） |
| 前端外壳 | 前端（vitest） | `/me` 返回 ADMIN_READONLY 访问管理端页面 / 门户页面 | 画管理端外壳 / 转回管理端首页 |
| 审计动作同步 | 前端（vitest） | `adminAudit.test.ts` 的逐项比对 | 通过 |
| 验收脚本 | 部署后验收 | 降权前后各跑一次 login、open_audit、check_audit_entry | 都 PASS |

## 8. 迁移与上线

- 数据迁移：无（§1「明确不做」最后一条）。
- 锁表与性能：无迁移；`require_admin` 多一次内存里的方法判断。
- 兼容窗口与部署顺序：见 §2「上线顺序与生产操作」；274 → 275 → 生产降权 → 276。274 单独部署时行为与现在完全相同（没有任何账号是新角色）。
- 回滚：代码回滚前，先把所有只读账号升回 ADMIN。不升回的话，旧代码的 `Enum(UserRole, native_enum=False)`（`app/models/auth.py:84-86`）读到 `ADMIN_READONLY` 会抛 `LookupError`，这个账号的每个请求都是 500 —— 拿不到任何数据、也不能登录，验收 FAIL，但不越权；升回 ADMIN 即恢复。
- 部分部署：api 新、前端旧时，只读角色在前端看到「未知角色」错误态 —— 所以生产降权排在 275 部署之后。
- 监控与告警负责人：部署后浏览器验收（OpenClaw）即监控；负责人 Kelvin。

## 9. 方案取舍

| 方案 | 优点 | 风险 | 未采用原因 |
| --- | --- | --- | --- |
| 采用：新增只读管理员角色，按 HTTP 方法放行，验收账号降为只读 | 后端改动集中在一个函数；新写接口默认关闭；验收照常自动跑；可随时用 CLI 升回 | 仍能读全部客户数据（§6 残余风险） | — |
| 按租户限定的只读角色（只看夹具租户） | 泄露也读不到真实客户 | 管理端约 50 个 GET 接口多数是跨租户的列表（客户列表、审计、用量分析、支付、对账单、FX、目录），每个都要加租户条件；验收里的审计、用量分析、目录页本来就跨租户，限定后验收要大改；改漏一个就是越权 | 代价与出错面远大于收益，且三选一里的期限是「第一个真实客户之前」，本方案能按时落地 |
| 只在核对期间启用、用完停用 | 泄露窗口缩到每次验收的几分钟 | 启用 / 停用要由控制面在验收前后连业务主机执行命令，跨仓库改 Worker；停用失败会让账号一直开着，要额外监控；本仓库单独做不完 | 依赖控制面改动，不在本仓库范围；可在本设计之上叠加（启用的是只读账号） |
| 撤销账号、核对改回人工 | 暴露面为零 | 上百个任务的部署后浏览器验收全部失效，每次部署要 Kelvin 手工核对 | 与 2026-09-28 Kelvin 选「自动验收」的方向相反 |
| 只读判定按路由逐个标注（每个处理函数选 `require_admin` 或 `require_admin_read`） | 粒度更细 | 新加写接口时选错函数就是越权；60+ 处改动 | 按方法判定让「写」默认关闭，不依赖人记得 |

## 10. 未决问题与假设

- 未决问题：无阻断项。是否在真实客户增长后叠加「按租户限定」或「只在验收期间启用」，交给 Kelvin（写进 `docs/TODO.md`「后续计划」）。
- 尚未验证的假设：
  1. 管理端所有写操作都不是 GET —— 路由枚举用例证明（§7 第 2 行：GET 接口除审计外不改任何表）。若有 GET 写业务数据，用例失败，设计停下。
  2. 浏览器验收的现有步骤全是 GET —— 每个步骤的验收标准都写明被动观察、不提交表单；降权后第一次验收即是实测。若某一步实际触发了写请求，那一步 FAIL，按 §5 升回再查。
  3. `users` 第 2 行就是验收管理员 —— 出处是 `docs/TODO.md`「测试专用验收夹具」第一项。降错了（降成了 Kelvin 的账号）后果是 Kelvin 的账号暂时只读，可用 CLI 升回；「不让 ADMIN 清零」保证不会把平台锁死。
- 需要谁拍板：三选一由 Claude 在自动任务里按推荐项选了第一项，Kelvin 可在本闸门或登记 PR 上改判。

## 11. 任务拆分

| 任务 | 层 | 内容 | 依赖 |
| --- | --- | --- | --- |
| AIH-TASK-274 | 后端 | `UserRole.ADMIN_READONLY`、`ADMIN_ROLES`、`require_admin` 的方法判定、2FA 判定、`AuditAction.USER_ROLE_CHANGED`（同步前端 `AUDIT_ACTIONS`）、`admin-role` CLI 与 `app/services/admin_roles.py`、§7 的后端用例、`docs/api.md` 的鉴权说明 | — |
| AIH-TASK-275 | 前端与验收脚本 | `Role` 与 `RequireRole` 接受只读角色、vitest；验收脚本 `check_audit_entry` 接受两种 `actor_role` | 274 |
| AIH-TASK-276 | 文档 | `docs/runbook.md` 只读角色与临时升权、写入型夹具核对改为升权 → 核对 → 降回 → 重跑降权命令回读（§1 完成标准 6）；spec 不改（spec §51 只列 ADMIN 与 CUSTOMER，是否补一句由 Kelvin 定，写进 PR 的「留给后续」）；`docs/TODO.md` 夹具一节勾项与「已阻塞」删条、「后续计划」加一条收窄读暴露的待定项；`docs/database-schema.md` 角色取值 | 275；生产降权在 275 部署后、本任务合并前由 Claude 完成 |

## 12. 版本变更记录

| 版本 | 日期 | 改了什么 | 触发原因 |
| --- | --- | --- | --- |
| v1 | 2026-12-08 | 初稿 | — |
| v2 | 2026-12-08 | §2 CLI 第 1、4 步改为一条语句按 id 升序加锁（原写法两条降权会死锁），第 3 步 unchanged 输出带当前角色；§4 并发描述随之改准；§8 回滚写准旧代码读到新角色是 500 而不是 403；§1 写明三个只读 POST 预览对只读角色有意关闭、完成标准 6 加降回后的回读；§7 加 DISABLED 账号改角色用例；§11 的 276 写明 spec 不改 | v1 审查（#886，APPROVED: design v1）的五条非阻断建议 |
