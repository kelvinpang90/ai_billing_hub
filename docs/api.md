# API 契约

> 本文件记录**已经实现**的 HTTP 接口的请求、响应与错误契约。接口改了，同一个 PR 里改这里。
> 设计依据写在每一节开头；设计与本文件不一致时以已批准的设计为准，并修正本文件。

目前收录：

- [客户门户认证](#客户门户认证)（AIH-TASK-093）：接受邀请、当前用户、客户自己开启 2FA、客户端 `/customer/me`
- [客户钱包](#客户钱包)（AIH-TASK-099）：客户自己的余额与钱包流水，流水用序号游标分页
- [客户通知](#客户通知)（AIH-TASK-127）：客户自己的门户通知、未读数与标已读（第一批客户写接口）
- [月度对账单（客户）](#月度对账单客户)（AIH-TASK-160）：客户自己已定稿的对账单列表与详情
- [客户建单](#客户建单)与[支付回调](#支付回调)（AIH-TASK-177）：客户发起 Stripe 充值、Stripe 的回调；只在 `payments_enabled` 打开时存在
- [支付（客户）](#支付客户)（AIH-TASK-190）：客户自己的充值选项、支付列表与支付详情；总是注册，金额是两位小数的字符串
- [管理端客户管理](#管理端客户管理)（AIH-TASK-006）
- [管理端手工调账](#管理端手工调账)（AIH-TASK-011）
- [管理端钱包流水](#管理端钱包流水)（AIH-TASK-084）：序号游标分页，是下面「分页」的例外
- [管理端项目订阅](#管理端项目订阅)（AIH-TASK-322）：开通、改条款、取消、撤回与查看；开通立即从钱包扣第一期月费
- [管理端集成 API 凭据](#管理端集成-api-凭据)与[集成请求签名](#集成请求签名)（AIH-TASK-012）
- [管理端出站 webhook 签名密钥](#管理端出站-webhook-签名密钥)与[状态 webhook 签名](#状态-webhook-签名)（AIH-TASK-019）
- [管理端项目集成状态与状态 webhook 地址](#管理端项目集成状态与状态-webhook-地址)、[状态 webhook 的接收与对账契约](#状态-webhook-签名)与[集成：有效 AI 服务状态](#集成有效-ai-服务状态)的新字段（AIH-TASK-050）
- [管理端 AI 密钥](#管理端-ai-密钥)（AIH-TASK-059）
- [标准 AI 接口](#标准-ai-接口)（AIH-TASK-285）：`POST /anthropic/v1/messages`，格式与 Anthropic 官方接口相同，错误**不套信封**，用 SDK 认得的形状
- [管理端审计日志](#管理端审计日志)（AIH-TASK-022）
- [管理端供应商价格](#管理端供应商价格)（AIH-TASK-026）
- [管理端汇率](#管理端汇率)（AIH-TASK-041）
- [管理端试算预览](#管理端试算预览)（AIH-TASK-031）
- [管理端用量事件：重新入队](#管理端用量事件重新入队)（AIH-TASK-032）
- [管理端供应商成本对账](#管理端供应商成本对账)（AIH-TASK-245）：月份总览、预览、确认与详情；只追加，不改任何已计费金额
- [钱包核对](#钱包核对)（AIH-TASK-134）：管理端只读的核对运行列表与每次运行的不一致记录
- [内部告警接口](#内部告警接口)（AIH-TASK-042）：机器接口，**不套信封**，是下面通用约定的例外
- [集成：用量事件摄取](#集成用量事件摄取)（AIH-TASK-029）：集成签名认证，错误信封多一个顶层 `retryable`

认证接口（`/api/v1/auth/*`）早于本文件，契约暂时只在代码与设计闸门 #32 里，之后补进来。

---

## 通用约定

### 信封（spec §107）

每个响应都是同一个形状，成功与失败都一样：

```json
{
  "success": true,
  "data": { "...": "..." },
  "error": null,
  "request_id": "7d3c0b8e-..."
}
```

- 成功时 `error` 为 `null`；失败时 `data` 为 `null`，`error` 是 `{code, message}`。
- 客户端按 `error.code` 分支。`message` 给人看，随时可能改，从不含栈、SQL 或内部标识。
- `request_id` 同时出现在响应头 `X-Request-ID` 里，报障时带上它。

### 鉴权

- 访问令牌放在 `Authorization: Bearer <token>` 头里。令牌由 `/api/v1/auth/login`（ADMIN 还要过
  `/api/v1/auth/login/totp`）签发，前端只放在内存里。
- 浏览器不会跨站自动附带这个头，所以这些接口不另加 CSRF 令牌（spec §96）。
- 管理端接口（`/api/v1/admin/*`）只有 ADMIN 能调。**角色以数据库为准**：令牌里的 `role`
  不被信任，把账号降成 CUSTOMER 或停用都立即生效，不等令牌过期。
- 只读管理员 `ADMIN_READONLY`（设计闸门 #886 v2 §2「授权判定」）只能调管理端的 GET（与 HEAD），结果与 ADMIN
  相同；调管理端的任何 POST / PUT / PATCH / DELETE 一律 403 `ADMIN_REQUIRED`（错误码与文案不变），
  在处理函数读写任何数据之前被拒。判定只看 HTTP 方法、不看路径、没有例外清单，只计算不写库的 POST 预览
  （定价试算、Rebill 预览、供应商成本对账预览）同样 403。它与 ADMIN 一样**强制 2FA**（未注册时登录停在
  `stage=ENROL_2FA`），调 `/api/v1/customer/*` 一律 403 `CUSTOMER_REQUIRED`。角色只能用运维命令
  `python -m app.cli admin-role` 在 ADMIN 与 ADMIN_READONLY 之间切换，HTTP 上没有改角色的接口；
  切换在下一次请求生效，不吊销会话。

### 改密码使之前的全部会话失效

设计依据：设计闸门 #369 v6（`docs/design/AIH-TASK-086-session-revocation.md`）。

- 每个用户有一个密码版本号 `users.password_version`，从 0 开始，每次改密码在同一事务里加 1，只增不减。
- 签发令牌时把**验证密码时读到的那个版本号**写进去：访问令牌与 2FA 的 pending 令牌带整数 claim `pwv`，
  刷新令牌行带 `password_version`。刷新沿用旧行的版本号，二次验证沿用 pending 令牌的版本号。
- 使用令牌时拿它的版本号与库里当前值比较，不等就是无效：
  - 访问令牌调任何已登录接口：401 `TOKEN_INVALID`
  - pending 令牌调 `/api/v1/auth/login/totp`：401 `INVALID_CREDENTIALS`，不消耗 TOTP 或恢复码
  - pending 令牌调 `/api/v1/auth/2fa/enrol`、`/2fa/confirm`，访问令牌调 `/2fa/recovery-codes`：
    401 `TOKEN_INVALID`，什么都不写。这三个接口与 `/login/totp` 在自己的写事务里锁住用户行后再比较一次，
    所以鉴权之后、写入之前提交的改密码同样拦得住
  - 刷新令牌调 `/api/v1/auth/refresh`：401 `TOKEN_REUSED`
- 没有 `pwv` 的旧令牌按 0 处理：用户第一次改密码之前照常可用。
- 改密码之前已经通过鉴权的普通业务请求可以完成（与停用的语义相同）。
- ⚠️ **以后新增任何设置密码的入口，都必须在写新哈希的同一事务里、锁住用户行之后递增
  `password_version`**（设计 §10 A1）。漏掉的话那个入口改了密码却不加 1，旧会话照旧有效，
  而且不会让任何请求报错。`tests/backend/test_session_revocation.py` 的守卫用例扫描 `app/` 下
  每一处给 `.password_hash` 赋值的地方，要求同一函数里也给 `password_version` 赋值；
  用 `User(..., password_hash=...)` 建新用户的写法不受它管（新用户版本号是 0，没有会话可吊销）。

**刷新令牌被吊销与被重放是两回事**。对外都是 401 `TOKEN_REUSED`，客户端的处置相同（回到登录页），
服务端的处置不同：

| 刷新令牌行 | 判定 | 服务端副作用 |
| --- | --- | --- |
| 已用过（`used_at` 非空） | 重放或并发抢占，按被盗处理 | 吊销整条令牌链、写 `TOKEN_REUSED` 审计、记 `Refresh token reuse detected` warning（盗用告警挂在它上面） |
| 没用过、已吊销（改密码、登出、整条链被吊销） | 已失效 | 无：不写审计、不记 warning、不再吊销 |
| 没用过、没吊销、版本号与库里不等 | 已失效（改过密码） | 无，同上 |
| 没用过、没吊销、已过绝对期限或闲置期限 | 过期 | 无 |

所以正常改密码之后另一台设备的下一次刷新、登出之后同一令牌再来刷新，都不再触发盗用告警。

### 通用错误码

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌格式不对、签名或有效期不对、拿 2FA 的 pending 令牌来调、账号不存在或已停用、令牌签发于最近一次改密码之前 |
| 403 | `ADMIN_REQUIRED` | 令牌有效，但调用者在数据库里不是 ADMIN；或调用者是 `ADMIN_READONLY`、方法不是 GET / HEAD |
| 422 | `VALIDATION_ERROR` | 请求体、查询参数不合法，或请求体里有未声明的字段。`message` 只列字段名，不回显值 |
| 503 | `DATABASE_NOT_CONFIGURED` | 服务没有配置数据库 |
| 500 | `INTERNAL_ERROR` | 意外错误。固定文案，细节只进服务端日志（日志里没有 SQL 参数） |

⚠️ 请求体与查询参数在鉴权**之前**校验：没带令牌、参数又不合法的请求得到 422，不是 401。

### 标识

- 对外的 `id` 一律是 `public_id`（uuid4 的 36 字符字符串）。内部自增 id 不出现在任何请求或响应里。
- 路径里的 id 不存在时是 404；拿内部自增 id、别的实体的 id 或随手编的串来调，得到的 404 一模一样。

### 金额（INV-10）

金额是**字符串**，恰好 8 位小数，例如 `"0.00000000"`、`"12.50000000"`，从不是 JSON 数字。
客户端按十进制解析，不要转成浮点数。

### 时间

`created_at` / `updated_at`（以及 `effective_at`）是不带时区的 UTC，ISO 8601，精确到秒，例如 `"2026-09-20T08:30:00"`
（spec §109）。展示层再换成 Asia/Kuala_Lumpur。

### 分页（spec §108）

列表接口收两个查询参数：

| 参数 | 取值 | 默认 |
| --- | --- | --- |
| `page` | 1–10000 | 1 |
| `page_size` | 1–100 | 20 |

超出范围是 422，不静默截断。响应的 `data` 是：

```json
{ "items": [], "page": 1, "page_size": 20, "total": 0 }
```

`total` 是总条数。页码超过末页时 `items` 为空，`total` 照报。

例外：[管理端钱包流水](#管理端钱包流水)与[客户钱包](#客户钱包)的流水接口用序号游标（`before_sequence`），没有 `page` 与 `total`，理由见那两节；[客户用量](#客户用量)的用量接口用不透明游标（`cursor`），同样没有 `page` 与 `total`。

---

## 客户门户认证

设计依据：设计闸门 #368 `APPROVED: design v12`，全文见 [design/AIH-TASK-089-customer-portal-auth.md](design/AIH-TASK-089-customer-portal-auth.md)（§2「API」「依赖」、§6；spec §51–§54、§90）。

客户（CUSTOMER）与管理员共用 `/api/v1/auth/login`、`/login/totp`、`/refresh`、`/logout` 与忘记密码。本节是客户门户
新增的五个接口；管理端的门户账号接口见[管理端门户账号](#管理端门户账号)。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST /api/v1/auth/invitation/accept` | 匿名，凭邀请令牌 | 200 `{}` | 400 `INVALID_INVITATION_TOKEN` / `WEAK_PASSWORD`；409 `ACCOUNT_CLOSED`；422；429 |
| `POST /api/v1/auth/2fa/self/enrol` | CUSTOMER 的访问令牌 + 重验密码 | 200 `{secret, otpauth_uri}` | 401 `INVALID_CREDENTIALS` / `TOKEN_INVALID`；403 `CUSTOMER_REQUIRED`；409 `ALREADY_ENROLLED`；422；429 |
| `POST /api/v1/auth/2fa/self/confirm` | CUSTOMER 的访问令牌 | 200 `{recovery_codes}` | 401 `INVALID_TOTP` / `TOKEN_INVALID`；403 `CUSTOMER_REQUIRED`；409 `ALREADY_ENROLLED` / `NOT_ENROLLED`；422 |
| `GET /api/v1/me` | 任一已登录用户 | 200 `{role, email, two_factor_enabled}` | 401 `TOKEN_INVALID` |
| `GET /api/v1/customer/me` | CUSTOMER 的访问令牌 | 200 `{customer_id, company_name, account_status, read_only}` | 401 `TOKEN_INVALID`；403 `CUSTOMER_REQUIRED` |

本节专有的错误码：

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 400 | `INVALID_INVITATION_TOKEN` | 邀请令牌不存在、已用、已过期、用途不对，或账号不在 `INVITED`。**统一一个码、一句文案，不细分** |
| 400 | `WEAK_PASSWORD` | 密码强度不合格，与重置密码同一个错误 |
| 409 | `ACCOUNT_CLOSED` | 接受邀请时客户已关户 |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者在数据库里不是 CUSTOMER，或是一个不属于任何客户的 CUSTOMER |
| 403 | `ACCOUNT_READ_ONLY` | 客户写接口：客户的 `account_status` 是 `DISABLED` 或 `CLOSED`。本节没有写接口，以后的客户写接口沿用 |

### 客户请求的约定

- **客户请求不接受任何租户标识**（spec §90）。客户是谁、属于哪个客户，只取自访问令牌对应的、库里的 user 行；
  `/api/v1/customer/*` 的路径、查询串、请求体里都没有租户参数，带了也不读。带别的客户的 `customer_id` 来调，
  返回的仍是自己的。
- 每个 `/api/v1/customer/*` 处理函数的第一条语句是 `require_customer` 或 `require_customer_writable`。ADMIN 与
  `ADMIN_READONLY` 调 `/api/v1/customer/*` 一律 403 `CUSTOMER_REQUIRED`；CUSTOMER 调 `/api/v1/admin/*` 一律 403
  `ADMIN_REQUIRED`；`ADMIN_READONLY` 只能调管理端的 GET，写接口 403 `ADMIN_REQUIRED`（见[鉴权](#鉴权)）。
- 客户的四种 `account_status` 都能登录、都能读。`DISABLED` / `CLOSED` 时 `read_only` 为 `true`，客户写接口返回
  403 `ACCOUNT_READ_ONLY`；`PENDING_ACTIVATION` 与 `ENABLED` 一样可以完整使用。开启 2FA 在只读状态下仍然允许。
- ⚠️ **客户写操作必须在自己的写事务里、写入之前先调用 `lock_tenant_for_customer_write`**
  （`app/services/account_status.py`），由它锁客户行并重查 `account_status`。`require_customer_writable` 只是
  **提前拒绝**：它读完状态就结束了，之后管理员仍可能把客户停用。以后每个客户写接口的设计闸门都要引用这一条
  （设计 §2「依赖」）。

### `POST /api/v1/auth/invitation/accept` —— 接受邀请

邀请邮件里的链接是 `{frontend_base_url}/accept-invitation?token=…`，前端把令牌与客户设置的密码提交到这里。

```json
{ "token": "<邀请邮件里的令牌>", "password": "a-customer-perfectly-fine-passphrase" }
```

成功：

```json
{ "success": true, "data": {}, "error": null, "request_id": "00000000-0000-0000-0000-000000000000" }
```

- 账号从 `INVITED` 变为 `ACTIVE`，该账号其余未用的邀请令牌一并作废。**不自动登录**：没有访问令牌、不设刷新
  cookie，前端转登录页。
- 判定顺序：令牌与账号状态（400 `INVALID_INVITATION_TOKEN`）→ 客户是否关户（409 `ACCOUNT_CLOSED`）→ 密码强度
  （400 `WEAK_PASSWORD`）。错误码只取决于「链接还能不能用」与客户状态，不取决于密码的内容。弱密码不消耗令牌，
  换个密码可以用同一个链接重试。
- 同一个令牌提交第二次得到 400 `INVALID_INVITATION_TOKEN`，不覆盖第一次设置的密码。提交确认丢失后重试得到 400 时，
  前端提示「可能已设置，请直接登录」。
- 设置密码使之前的全部会话失效（见[上文](#改密码使之前的全部会话失效)）：接受之前为这个账号签发的令牌一律无效。
- 路径在 `/api/v1/auth/` 下：受 nginx 的认证限流与进程内令牌桶限流（429 `TOO_MANY_REQUESTS`）。

### `POST /api/v1/auth/2fa/self/enrol` 与 `/2fa/self/confirm` —— 客户自己开启 2FA

只给 CUSTOMER；ADMIN 在登录时强制注册（`/2fa/enrol`、`/2fa/confirm`，收 pending 令牌），调这两个接口 403
`CUSTOMER_REQUIRED`。两个接口都收 `Authorization: Bearer <访问令牌>`。

第一步重验密码：

```json
{ "password": "a-customer-perfectly-fine-passphrase" }
```

```json
{
  "success": true,
  "data": { "secret": "<base32 密钥>", "otpauth_uri": "otpauth://totp/..." },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

第二步提交验证器上的六位数：

```json
{ "code": "123456" }
```

```json
{
  "success": true,
  "data": { "recovery_codes": ["XXXX-XXXX-XXXX", "..."] },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

- 密钥与恢复码都**只返回这一次**，之后服务端不再回显。开启之后登录走 `TOTP_REQUIRED`。
- 密码错：401 `INVALID_CREDENTIALS`，不计入登录锁定、不写审计（调用方已持有有效的访问令牌）。验证码错：401
  `INVALID_TOTP`。已开启过：409 `ALREADY_ENROLLED`，不重发密钥。
- 两个接口都在 `/api/v1/auth/` 下，受认证限流；`/self/enrol` 第一步就过进程内令牌桶。前端对这个前缀下的 401
  不触发令牌刷新，所以密码错、验证码错的 401 直接展示给用户。
- 第一步之后账号被停用、改了密码或被重置 2FA，第二步得到 401 `TOKEN_INVALID`，什么都不写。
- 成功开启写 `TWO_FACTOR_ENABLED` 审计。

### `GET /api/v1/me` —— 当前用户

任一已登录用户（ADMIN 或 CUSTOMER），前端据 `role` 分流。

```json
{
  "success": true,
  "data": { "role": "CUSTOMER", "email": "portal@example.com", "two_factor_enabled": false },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

- 恰好这三个键：没有内部用户 id、`tenant_id`、哈希、锁定信息。`two_factor_enabled` 只算已确认的注册。
- 刻意**不**在 `/api/v1/auth/` 下：访问令牌过期时返回 401 `TOKEN_INVALID`，前端照常走刷新；也不进认证限流区，
  每次进页面调它不会撞上限流。

### `GET /api/v1/customer/me` —— 客户自己的摘要

```json
{
  "success": true,
  "data": {
    "customer_id": "00000000-0000-0000-0000-000000000000",
    "company_name": "Example Sdn Bhd",
    "account_status": "ENABLED",
    "read_only": false
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

- `customer_id` 是客户的 `public_id`。恰好这四个键：没有任何金额、成本、毛利、内部 id、`billing_mode`（INV-7）。
- `read_only` 在 `account_status` 为 `DISABLED` 或 `CLOSED` 时为 `true`。

---

## 客户钱包

设计依据：设计闸门 #393 `APPROVED: design v3`，全文见 [design/AIH-TASK-099-customer-wallet.md](design/AIH-TASK-099-customer-wallet.md)（§2、§6、§9；spec §67、§70、§90）。实现登记为 AIH-TASK-099。钱包摘要的 `low_balance_threshold` 与 `low_balance` 两个键依据设计闸门 #433 `APPROVED: design v2`（[design/AIH-TASK-109-low-balance-threshold.md](design/AIH-TASK-109-low-balance-threshold.md) §2「接口三」；spec §48、§67），实现登记为 AIH-TASK-110。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/customer/wallet` | CUSTOMER 的访问令牌 | 200，钱包摘要（8 个键） | 401 / 403 / 500 / 503 |
| `GET /api/v1/customer/wallet/transactions` | CUSTOMER 的访问令牌 | 200，一页账本行（每项 7 个键） | 401 / 403 / 422 / 500 / 503 |

- **客户请求不接受任何租户标识**（spec §90，见上文[客户请求的约定](#客户请求的约定)）：租户只取自访问令牌对应的、库里的 user 行。两个接口都不定义租户、客户、钱包标识参数；带了 `customer_id`、`tenant_id` 也只会被当作未知参数忽略，返回的仍是自己的钱包。
- **两个接口在只读状态下照常可读**：`account_status` 为 `PENDING_ACTIVATION`、`ENABLED`、`DISABLED`、`CLOSED` 时都返回 200（停用、关户后仍能看账）。它们用 `require_customer`，不用 `require_customer_writable`，所以没有 403 `ACCOUNT_READ_ONLY`。
- 只读：不写账本、不动余额、不改任何状态、不写审计，不加锁。
- ADMIN 不能调；管理员看客户的流水用[管理端钱包流水](#管理端钱包流水)。

### `GET /api/v1/customer/wallet` —— 客户自己的钱包

没有查询参数（未知参数忽略）。

```json
{
  "success": true,
  "data": {
    "currency": "MYR",
    "balance": "12.45880000",
    "billing_mode": "PREPAID",
    "billing_status": "ACTIVE",
    "ai_service": "ALLOW_AI",
    "ai_service_reason": null,
    "low_balance_threshold": "50.00000000",
    "low_balance": true
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

| 字段 | 说明 |
| --- | --- |
| `currency` | 钱包币种，V1 恒为 `MYR` |
| `balance` | 恰好 8 位小数的有符号字符串，原样来自 `wallets.balance`，可为负 |
| `billing_mode` | `PREPAID` / `INTERNAL_METERED_ONLY` |
| `billing_status` | `ACTIVE`（余额 > 0）/ `SUSPENDED`（余额 ≤ 0，恰好为 0 也是 `SUSPENDED`） |
| `ai_service` | `ALLOW_AI` / `BLOCK_AI`：AI 服务现在是否可用。与集成方的[有效 AI 服务状态](#集成有效-ai-服务状态)同一公式，在客户级算（项目维度按 `ENABLED` 代入）。余额条件与管理端客户对象的 `ai_service_enabled` 同一口径（设计闸门 #952 v9 §2.4）：钱包为正、或内部计量、或**任一启用的项目已公布有订阅额度**。所以余额为 0 但有这样的项目时是 `ALLOW_AI`；这只是客户级的显示，没有额度的项目在余额 ≤ 0 时照样停用 |
| `ai_service_reason` | `ai_service` 为 `BLOCK_AI` 时是 `ACCOUNT_CLOSED` / `ACCOUNT_DISABLED` / `ACCOUNT_PENDING_ACTIVATION` / `BALANCE_NOT_POSITIVE` 之一，`ALLOW_AI` 时为 `null`（包括因订阅额度而放行时）。管理员动作排在余额之前：被停用且余额为负时是 `ACCOUNT_DISABLED`，有订阅额度也一样。不会出现 `PROJECT_INTEGRATION_DISABLED`：单个项目被停用不在这里体现（停用的项目也不算有额度） |
| `low_balance_threshold` | 管理员给这个客户设的低余额提醒线：恰好 8 位小数的字符串，原样来自 `tenants.low_balance_threshold`；未设置（不提醒）为 `null` |
| `low_balance` | 布尔：`billing_mode` 为 `PREPAID`、阈值非空、且 `balance ≤ low_balance_threshold` 时为 `true`，否则 `false` |

- 恰好这 8 个键：没有钱包 `version`、`status_version`、任何内部 id。账户状态与只读标志见 `/customer/me`，这里不重复。
- `INTERNAL_METERED_ONLY` 的客户余额通常为 0、`billing_status` 为 `SUSPENDED`，但 `ai_service` 照常是 `ALLOW_AI`：判断 AI 能不能用看 `ai_service`，不要只看 `billing_status`。
- 余额、三个状态与阈值出自同一条查询，不会读到「余额已变、状态未变」的组合。「有没有订阅额度」是同一个只读会话里紧接着的另一条普通读，只影响 `ai_service` 与 `ai_service_reason`。
- `low_balance` 的判定在后端用十进制精确比较算出（不经浮点、不在 SQL 里算），前端只看这个布尔，不自己比较金额：
  - **只有 `PREPAID` 才算**：`INTERNAL_METERED_ONLY` 恒为 `false`（阈值照常返回），与[低余额事件](#低余额事件)只对预付客户同一口径。
  - **等号算低余额**：余额恰好等于阈值时为 `true`（spec §48「at-or-below」）；高出最小单位（`0.00000001`）就是 `false`。
  - 余额 ≤ 0（`SUSPENDED`）且设了阈值时也是 `true`。
  - 按当前余额实时判断：管理员把阈值调到当前余额之上时这里立刻是 `true`，但不会补发低余额事件。
- 阈值只能由管理员设置或清除（见[管理端低余额阈值](#管理端低余额阈值)）；客户只读，没有修改入口。

### `GET /api/v1/customer/wallet/transactions` —— 客户自己的钱包流水

| 参数 | 规则 |
| --- | --- |
| `page_size` | 1–100，默认 20；超出 422 |
| `before_sequence` | 可选，整数 1 – 9 223 372 036 854 775 807；只返回 `wallet_sequence < before_sequence` 的行。省略 = 从最新一行开始。超出 422 |

不接受 `reference_type` 或任何其他筛选；未知参数忽略。参数由框架在鉴权**之前**校验，所以没带令牌、参数又不合法的请求拿到 422；文案只列字段名、不回显值。

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": "00000000-0000-4000-8000-000000000001",
        "wallet_sequence": 42,
        "transaction_type": "AI_USAGE",
        "amount": "-0.04120000",
        "balance_after": "12.45880000",
        "event_id": "00000000-0000-7000-8000-000000000002",
        "created_at": "2026-10-18T08:30:00"
      }
    ],
    "page_size": 20,
    "next_before_sequence": 23
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

（示例只列了一页 20 行里的第一行；这一页最后一行的序号是 23。）

| 字段 | 说明 |
| --- | --- |
| `items` | 最新在前，按 `wallet_sequence` 倒序 |
| `id` | 账本行的 `public_id` |
| `wallet_sequence` | 这一笔在钱包账本里的序号，从 1 起、连续递增，也是翻页游标 |
| `transaction_type` | 九种类型之一（`TOPUP`、`AI_USAGE`、`ADJUSTMENT_CREDIT`、`ADJUSTMENT_DEBIT`、`REBILL_CREDIT`、`REBILL_DEBIT`、`REFUND_ADJUSTMENT`、`BONUS`、`SYSTEM_CORRECTION`），原值。前端按它显示固定文案 |
| `amount` / `balance_after` | 恰好 8 位小数的有符号字符串，原样来自 `DECIMAL(20,8)` 列，不经浮点、不舍入 |
| `event_id` | 只有 AI 用量扣费行有：接入方上报的 `event_id`（或 AI 模块代为生成的 ULID），用于和自己的系统对账。其余行一律 `null` |
| `created_at` | 记账时刻，UTC，不带时区 |
| `page_size` | 本次请求的 `page_size` |
| `next_before_sequence` | 还有更早的行时 = 本页**最后一行**的 `wallet_sequence`，原样作为下一页的 `before_sequence`；没有更多时 `null` |

- 每项恰好上面 7 个键。与[管理端钱包流水](#管理端钱包流水)相比**刻意不返回**：`description`（管理员写的调账原因，可能含内部备注）、`reference_type`、调账的 `reference_id`（管理端幂等键）、`created_by_email`、`balance_before`、`usage_event_id`、`metadata_json`、任何成本 / 汇率 / 参考价 / 毛利与内部 id（INV-7）。
- 翻页规则与管理端钱包流水相同：第一页不带 `before_sequence`；下一页把 `next_before_sequence` 原样传回；为 `null` 就是最后一页；「回到最新」= 不带 `before_sequence` 重取。翻页之间新记的账只出现在最新那一端，往旧翻不重复、不遗漏。拿别的客户的序号当游标，也只会翻到自己的行。
- 余额卡与流水是两次请求，中间可能有新记账：页面上的余额可能比流水第一行的 `balance_after` 更新，这是预期行为。

**为什么没有 `total`**（设计 §2、§9，与管理端钱包流水同一理由）：每个 AI 请求一行账本，大客户的账本是 spec §108 说的大表。`total` 每次要数全部行，`OFFSET` 要先扫过前面所有行，新行插入时按页码翻还会重复上一页的末尾几行；序号游标在任意深度都是索引上的范围扫描。客户不需要总行数，所以本接口不返回它。

### 错误（两个接口相同）

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期（前端照常走刷新）；门户账号已停用或不是 `ACTIVE`（停用后的旧令牌下一个请求即失效） |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 422 | `VALIDATION_ERROR` | 仅流水接口：查询参数超出上面的规则 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id`；包括客户缺钱包这种数据不一致（流水接口也是 500，不返回空页） |
| 503 | `DATABASE_UNAVAILABLE` 等 | 数据库不可用，沿用通用处理 |

没有 404（客户来自会话，不存在「找不到客户」），也没有 403 `ACCOUNT_READ_ONLY`（两个接口都是读）。

---

## 客户用量

设计依据：设计闸门 #398 `APPROVED: design v4`，全文见 [design/AIH-TASK-103-customer-usage.md](design/AIH-TASK-103-customer-usage.md)（§2、§6；spec §68、§69、§90、§108、§109）。实现登记为 AIH-TASK-104。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/customer/projects` | CUSTOMER 的访问令牌 | 200，自己的全部项目（每项 2 个键） | 401 / 403 / 500 / 503 |
| `GET /api/v1/customer/usage-events` | CUSTOMER 的访问令牌 | 200，一页已计费的用量事件（每项 18 个键） | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/customer/usage-summary` | CUSTOMER 的访问令牌 | 200，一个马来西亚日历月的计费额、请求数、对话数与按日用量（每天各一项，见下文） | 401 / 403 / 422 / 500 / 503 |

- **客户请求不接受任何租户标识**（spec §90，见上文[客户请求的约定](#客户请求的约定)）：租户只取自访问令牌对应的、库里的 user 行。这些接口都不定义租户、客户标识参数；带了 `customer_id`、`tenant_id` 也只会被当作未知参数忽略。
- **这些接口在只读状态下照常可读**：四种 `account_status` 都返回 200。它们用 `require_customer`，没有 403 `ACCOUNT_READ_ONLY`。
- 只读：不写任何表、不加锁、不写审计。ADMIN 不能调；管理员看用量用[管理端用量事件：查询](#管理端用量事件查询)。

### `GET /api/v1/customer/projects` —— 客户自己的项目

没有查询参数（未知参数忽略）。返回该客户的**全部**项目，按创建先后，不分页（项目只由管理员创建，数量很少）。

```json
{
  "success": true,
  "data": {
    "items": [
      { "id": "00000000-0000-4000-8000-000000000001", "name": "Customer service bot" }
    ]
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

- 每项恰好 `id`（项目 `public_id`，可作用量接口的 `project_id` 筛选）与 `name` 两个键。**不返回** `description`、`integration_status`、`status_webhook_url`（可能带集成方令牌）、凭据与任何内部 id。

### `GET /api/v1/customer/usage-events` —— 客户自己的已计费用量

只列**已计费**（`PROCESSED`）的事件：还在排队、计费中或停在错误状态的事件没有计费额，由管理端处理，这里看不到。每一行都有确定的计费额，与钱包流水对得上。

| 参数 | 规则 |
| --- | --- |
| `from_date` / `to_date` | `YYYY-MM-DD`，**马来西亚日历日**，含两端；每个都必须在 `2020-01-01` 到 `2099-12-31` 之间。没有 `event_id` 时**两个都必填**；`to_date` 不得早于 `from_date`；区间最多 92 天（`to_date − from_date ≤ 91`）。换算见下文「营业时区」 |
| `project_id` | 可选，项目 `public_id`（来自上面的项目列表）。不是自己的项目（不存在或属于别的客户）时得到空页，不报错 |
| `provider` / `model` | 可选，与上报的原始字符串逐字节比较；格式同[用量事件摄取](#集成用量事件摄取)的 `provider`、`model` |
| `conversation_id` | 可选，逐字节比较；格式 `^[A-Za-z0-9._:-]{1,128}$` |
| `event_id` | 可选，逐字节比较；格式同用量摄取的 `event_id`（UUIDv7 或 ULID 规范写法）。给出时日期可省略（给了仍照常生效、照常校验）：用于从钱包流水的 `event_id` 跳过来查那一条 |
| `page_size` | 1–100，默认 20 |
| `cursor` | 可选，上一页响应的 `next_cursor` **原样**传回；省略 = 从最新开始 |

- 各筛选之间是 AND。未知参数忽略。
- 校验分两步，所有 422 都是 `VALIDATION_ERROR`，文案只列字段名（如 `Invalid request fields: query.from_date, query.to_date`），不回显收到的值：
  - 类型、范围与格式（`page_size`、日期的 `YYYY-MM-DD` 形状、`provider`、`model`、`conversation_id`、`event_id`）由框架在鉴权**之前**判；
  - 日期是否真实存在、是否在 2020-01-01 到 2099-12-31 之间、必填、先后、92 天与游标在鉴权**之后**判。日期范围在任何日期运算之前判，所以 `0001-01-01`、`9999-12-31` 这类极值得到 422。

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": "00000000-0000-4000-8000-000000000002",
        "event_id": "00000000-0000-7000-8000-000000000003",
        "request_id": "req_0001",
        "conversation_id": "conv_0001",
        "feature": "crm.contact_summary",
        "project_id": "00000000-0000-4000-8000-000000000001",
        "project_name": "Customer service bot",
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "usage_type": "LLM_TOKEN",
        "input_tokens": 1200,
        "output_tokens": 340,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "quantity": null,
        "unit": "TOKEN",
        "charged_amount": "0.04120000",
        "occurred_at": "2026-10-18T08:30:00.123456"
      }
    ],
    "page_size": 20,
    "next_cursor": "MjAyNi0xMC0xOFQwODozMDowMC4xMjM0NTZ8MDAwMDAwMDAtMDAwMC00MDAwLTgwMDAtMDAwMDAwMDAwMDAy"
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

（示例只列了一页里的第一行。）

| 字段 | 说明 |
| --- | --- |
| `items` | 最新在前，按 `occurred_at` 倒序；同一时刻的按 `id` 倒序 |
| `id` | 用量事件的 `public_id` |
| `event_id` / `request_id` / `conversation_id` / `feature` | 集成方上报的原值。AI 模块代为上报的事件 `conversation_id` 为 `null`、`feature` 为功能标签 |
| `project_id` / `project_name` | 该事件所属项目的 `public_id` 与名称 |
| `provider` / `model` | 上报的原始字符串（筛选用的也是它） |
| `usage_type` | 计量类型的 `code` |
| `input_tokens` / `output_tokens` / `cache_creation_input_tokens` / `cache_read_input_tokens` / `quantity` / `unit` | 上报的用量原值。token 形态的四个 token 字段非空、`quantity` 为 `null`；数量形态相反。`quantity` 是恰好 8 位小数的字符串 |
| `charged_amount` | 本次请求向客户收的金额（`billable_cost`），恰好 8 位小数的字符串，**含税**，不经浮点、不舍入。预付费客户的它等于钱包流水里同一 `event_id` 那一行 `amount` 的绝对值；为 0 的事件不记账，钱包流水里没有它；内部计量客户恒为 `"0.00000000"` |
| `occurred_at` | 调用发生时刻，不带时区的 UTC，**保留微秒**（[时间](#时间)约定的例外，与管理端用量事件一致） |
| `page_size` | 本次请求的 `page_size` |
| `next_cursor` | 还有更旧的行时是一个不透明字符串，否则 `null` |

- 每项恰好上面 18 个键。与[管理端用量事件](#管理端用量事件查询)相比**刻意不返回**：`status`（恒为 `PROCESSED`）、`error_code`、`error_message`、`received_at`、`processed_at`、`schema_version`、`payload_fingerprint`、`provider_id` / `model_id`、`estimated_provider_cost_myr`、`provider_source_currency`、`provider_source_cost`、`fx_rate_applied`、`reference_customer_price`、`billing_mode_snapshot`、价格版本 / 定价规则 / 汇率版本引用、账本行、凭据、认领字段、冲突记录（含 `api_key`）、毛利与任何内部 id（INV-7）。
- 拿别的客户的项目 id、`event_id`、`conversation_id` 或游标来调，只会得到自己的行或空页（INV-8）。

**营业时区**：客户侧的日期一律按马来西亚时间（`Asia/Kuala_Lumpur`，固定 UTC+8，没有夏令时）理解。`from_date`..`to_date` 换成 UTC 的 `[from_date 00:00 − 8 小时, (to_date + 1 天) 00:00 − 8 小时)`，按 `occurred_at` 取。例：`from_date = to_date = 2026-10-01` → `[2026-09-30 16:00:00, 2026-10-01 16:00:00)` UTC。响应里的时间仍是 UTC，前端显示时 +8 小时。晚到或晚计费的事件出现在它**发生**的那一天，所以同一个查询隔一段时间再看可能多出旧日期的行。

**翻页**：第一页不带 `cursor`；下一页把 `next_cursor` 原样传回；为 `null` 就是最后一页；「回到最新」= 不带 `cursor` 重取。⚠️ **游标是不透明的**：客户端不得解析、拼接或修改它，后端以后可以改它的编码；被改过或解不开的游标得到 422 `VALIDATION_ERROR`（`query.cursor`）。翻页之间新计费的事件不会让已返回的行重复出现：比游标新的只出现在最新那一端，比游标旧的（晚计费）出现在后面的页里。

**`QUERY_TOO_BROAD`**：每次查询在数据库里最多执行 2 秒。按很少出现（甚至不存在）的供应商、模型筛一个很长的区间时，数据库要扫过区间内的全部事件才知道凑不满一页，超过预算就中止并返回 422 `QUERY_TOO_BROAD`，没有部分结果。这不是故障：缩小日期区间，或换（加）一个更具体的条件（项目、`conversation_id`、`event_id`）后重试。服务端为每次超时记一条 `customer_usage_query_timeout` 日志（只带 `request_id` 与客户 id，不带查询参数的值）。

### 错误（两个接口相同，项目列表没有 422）

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期（前端照常走刷新）；门户账号已停用或不是 `ACTIVE`（停用后的旧令牌下一个请求即失效） |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 422 | `VALIDATION_ERROR` | 仅用量接口：查询参数违反上面的规则 |
| 422 | `QUERY_TOO_BROAD` | 仅用量接口：查询超过 2 秒执行预算；缩小日期区间或换筛选条件后重试 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id` |
| 503 | `DATABASE_UNAVAILABLE` 等 | 数据库不可用，沿用通用处理 |

没有 404（客户来自会话；项目与事件筛不到就是空页），也没有 403 `ACCOUNT_READ_ONLY`（两个接口都是读）。

### `GET /api/v1/customer/usage-summary` —— 客户自己某月的用量汇总

设计依据：设计闸门 #403 `APPROVED: design v1`，全文见 [design/AIH-TASK-107-customer-usage-summary.md](design/AIH-TASK-107-customer-usage-summary.md)（§2、§6；spec §67、§87、§90、§109、§111）。实现登记为 AIH-TASK-107。

口径与上面的用量接口相同：只算**已计费**（`PROCESSED`）的事件，按 `occurred_at` 的马来西亚日历日归属。读时在用量事件上实时汇总，不建聚合表、不缓存。

| 参数 | 规则 |
| --- | --- |
| `month` | 可选，`YYYY-MM`，**马来西亚日历月**；省略 = 请求时刻所在的马来西亚日历月（服务端时刻 UTC 加 8 小时后的年月，同一请求只取一次）。必须在 `2020-01` 到 `2099-12` 之间（含两端）。未来的月份照常 200，全为 0 |

- 未知参数忽略；不接受任何租户、客户标识。
- 校验分两步，所有 422 都是 `VALIDATION_ERROR`，文案只列字段名（`Invalid request fields: query.month`），不回显收到的值：`YYYY-MM` 的形状（如 `2026-1`、`abc`）由框架在鉴权**之前**判；月份是否在 01–12、是否在 `2020-01` 到 `2099-12` 之间（如 `2026-13`、`2019-12`、`2100-01`）在鉴权**之后**、任何日期运算之前判。

```json
{
  "success": true,
  "data": {
    "month": "2026-10",
    "charged_amount": "12.34567800",
    "request_count": 1234,
    "conversation_count": 56,
    "days": [
      { "date": "2026-10-01", "request_count": 10, "charged_amount": "0.41200000" },
      { "date": "2026-10-02", "request_count": 0, "charged_amount": "0.00000000" }
    ]
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

（示例只列了 `days` 的前两项；实际是该月的每一天。）

| 字段 | 说明 |
| --- | --- |
| `month` | 实际统计的月份（省略参数时就是当月），`YYYY-MM` |
| `charged_amount` | 该月已计费事件的 `billable_cost` 之和，恰好 8 位小数的字符串，**含税**，不经浮点、不舍入；等于 `days` 里各日 `charged_amount` 之和。内部计量客户恒为 `"0.00000000"` |
| `request_count` | 该月已计费事件的条数（一次供应商调用一条）；等于各日 `request_count` 之和 |
| `conversation_count` | 该月已计费事件中**不同的非空** `conversation_id` 的个数。同一个对话跨月时，在它有事件的每个月各计一次；没有 `conversation_id` 的事件（例如 AI 模块代为上报的调用）不计入。不是各日去重数之和 |
| `days` | 该月的**每一天**各一项（28–31 项），按日期升序；每项恰好 `date`（马来西亚日历日，`YYYY-MM-DD`）、`request_count`、`charged_amount` 三个键。没有事件的日子 `request_count = 0`、`charged_amount = "0.00000000"` |

- `data` 恰好上面 5 个键。**刻意不返回**：成本、原币成本、汇率、参考价、毛利、token 合计、按项目 / 供应商 / 模型的拆分与任何内部 id（INV-7）。`conversation_id` 只参与计数，不返回。
- **月份区间**：`[当月 1 日 00:00 − 8 小时, 次月 1 日 00:00 − 8 小时)` UTC，按 `occurred_at` 取。例：`month = 2026-10` → `[2026-09-30 16:00:00, 2026-10-31 16:00:00)` UTC。与用量接口按同一个月的首末日查到的条数与计费额之和一致。
- **按发生时间归月，不按记账时间**：月末发生、次月才计费的事件计入它发生的月；钱包流水按记账时间。所以本月 `charged_amount` 与本月钱包流水里 `AI_USAGE` 的合计可能差在跨月的几笔，两者不要并列比较。
- **数字会变**：晚到或晚计费的事件计入它**发生**的那一天，同一个月的数字会随时间变大；这不是对账单。
- 两条汇总查询在同一个只读事务里执行，合计、按日与对话数来自同一组行。

**`QUERY_TOO_BROAD`**：每条汇总查询在数据库里最多执行 2 秒（与用量接口同一预算）。该月事件太多、超过预算时中止并返回 422 `QUERY_TOO_BROAD`，没有部分结果；可以在用量接口按较短区间查看。服务端记一条 `customer_usage_query_timeout` 日志（只带 `request_id` 与客户 id，不带参数值）。

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 422 | `VALIDATION_ERROR` | `month` 格式错或越界 |
| 422 | `QUERY_TOO_BROAD` | 任一条汇总查询超过 2 秒执行预算 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id` |
| 503 | `DATABASE_UNAVAILABLE` 等 | 数据库不可用，沿用通用处理 |

没有 404，也没有 403 `ACCOUNT_READ_ONLY`（读接口，只读状态下照常可读）。

---

## 客户会话

设计依据：设计闸门 #460 `APPROVED: design v2`，全文见 [design/AIH-TASK-121-customer-conversations.md](design/AIH-TASK-121-customer-conversations.md)（§2、§4、§6；spec §10、§68、§90、§108、§109、§111）。会话列表接口登记为 AIH-TASK-121。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/customer/conversations` | CUSTOMER 的访问令牌 | 200，一页会话（每项 9 个键） | 401 / 403 / 422 / 500 / 503 |

- 与其他客户接口一样：租户只取自访问令牌对应的、库里的 user 行，不接受任何租户、客户标识（带了 `customer_id`、`tenant_id` 也只会被当作未知参数忽略）；四种 `account_status` 都返回 200（用 `require_customer`，没有 403 `ACCOUNT_READ_ONLY`）；ADMIN 不能调。
- 只读：不写任何表、不加锁、不写审计。读时在用量事件上实时聚合，不建聚合表、不缓存。

### `GET /api/v1/customer/conversations` —— 客户自己的会话

**会话的键是（项目, `conversation_id`）**：`conversation_id` 由集成方在自己的项目里生成，平台不保证跨项目唯一，所以同一个 `conversation_id` 出现在两个项目里是两行；按字节比较，`conv_A` 与 `conv_a` 是两个会话。

**口径**：只算所选日期区间内**已计费**（`PROCESSED`）、`conversation_id` 非空的请求。

- **只算区间内**：跨区间边界的会话只计区间内的那部分；`first_occurred_at` 是「区间内的第一条请求」，不是会话真正的开始。
- **没有 `conversation_id` 的请求不计入**（例如 AI 模块代为上报的调用）：它们不出现在任何一行里，在[用量接口](#get-apiv1customerusage-events--客户自己的已计费用量)看。
- **数量形态（`QUANTITY`，例如按秒计的转写）的请求**计入请求数与计费额，不计 token。

| 参数 | 规则 |
| --- | --- |
| `from_date` / `to_date` | **必填**，规则与[用量接口](#get-apiv1customerusage-events--客户自己的已计费用量)没有 `event_id` 时完全相同：`YYYY-MM-DD` 马来西亚日历日，含两端；每个都在 `2020-01-01` 到 `2099-12-31` 之间；`to_date` 不得早于 `from_date`；区间最多 92 天。换算同用量接口的「营业时区」 |
| `project_id` | 可选，项目 `public_id`（来自[项目列表](#get-apiv1customerprojects--客户自己的项目)）。不是自己的项目（不存在或属于别的客户）时得到空页，不报错 |
| `page_size` | 1–100，默认 20 |
| `cursor` | 可选，上一页响应的 `next_cursor` **原样**传回；省略 = 从最新开始 |

- 未知参数忽略；不按供应商、模型或 `conversation_id` 筛选，没有排序选项，没有 `total`。
- 校验分两步，所有 422 都是 `VALIDATION_ERROR`，文案只列字段名，不回显收到的值：`page_size` 的类型与范围、日期的 `YYYY-MM-DD` 形状由框架在鉴权**之前**判；日期是否真实存在、范围、必填、先后、92 天与游标在鉴权**之后**判。

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "conversation_id": "conv_0001",
        "project_id": "00000000-0000-4000-8000-000000000001",
        "project_name": "Customer service bot",
        "first_occurred_at": "2026-10-18T08:30:00.123456",
        "last_occurred_at": "2026-10-18T08:41:12.000001",
        "request_count": 7,
        "input_tokens": 8400,
        "output_tokens": 2380,
        "charged_amount": "0.28840000"
      }
    ],
    "page_size": 20,
    "next_cursor": null
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

| 字段 | 说明 |
| --- | --- |
| `items` | 按 `last_occurred_at` 倒序；相同时按项目 `public_id` 倒序，再按 `conversation_id` 倒序（按字节） |
| `conversation_id` | 集成方上报的原值（标识，不是内容） |
| `project_id` / `project_name` | 该会话所属项目的 `public_id` 与名称 |
| `first_occurred_at` / `last_occurred_at` | 区间内该会话已计费请求 `occurred_at` 的最小 / 最大值；不带时区的 UTC，**保留微秒**，与用量接口的 `occurred_at` 同一格式 |
| `request_count` | 区间内该会话已计费的请求数 |
| `input_tokens` / `output_tokens` | 这些请求 `input_tokens` / `output_tokens` 之和，整数；数量形态的请求不计入，全是数量形态时为 0 |
| `charged_amount` | 这些请求的计费额（`billable_cost`）之和，恰好 8 位小数的字符串，**含税**，不经浮点、不舍入；内部计量客户恒为 `"0.00000000"` |
| `page_size` | 本次请求的 `page_size` |
| `next_cursor` | 还有更旧的会话时是一个不透明字符串，否则 `null` |

- 每项恰好上面 9 个键。**刻意不返回**：成本（估算与对账）、原币成本、汇率、参考价、毛利、计费模式、状态、版本与规则引用、按供应商 / 模型的拆分、缓存 token 与 `quantity` 合计、任何内部 id、总行数（INV-7）。项目只出 `public_id` 与名称。
- 拿别的客户的项目 id 或游标来调，只会得到自己的行或空页；两个客户用同一个 `conversation_id` 值也不会被并成一行（INV-8）。

**点进会话看请求**：用[用量接口](#get-apiv1customerusage-events--客户自己的已计费用量)带 `conversation_id`（该行的会话）、`project_id`（该行的项目）与**同一个** `from_date` / `to_date`。同一时刻，那里返回的全部行的条数、token 之和、`charged_amount` 之和与这一行逐字相等，`occurred_at` 的最小 / 最大值就是这一行的 `first_occurred_at` / `last_occurred_at`。没有单独的 `GET /conversations/{id}`：单凭 `conversation_id` 定位不到一次会话。

**合计会变大**：晚到或晚计费的请求计入它**发生**的时刻，同一区间隔一段时间再看，会话的合计可能变大，甚至多出会话；这不是对账单。

**翻页**：第一页不带 `cursor`；下一页把 `next_cursor` 原样传回；为 `null` 就是最后一页；「回到最新」= 不带 `cursor` 重取。⚠️ **游标是不透明的**：客户端不得解析、拼接或修改它，后端以后可以改它的编码；被改过或解不开的游标得到 422 `VALIDATION_ERROR`（`query.cursor`）。会话游标与用量接口的游标是两种格式，互相拿来用也是 422。每一页都重新聚合一次：

- 已经返回过的会话不会在后面的页里再出现——**不重复**。
- 还没返回的会话在翻页途中有了新活动（`last_occurred_at` 变新、越过了游标）时，**不会出现在后面的页里，而是回到最新的一端**：「回到最新」重取就能看到它，合计已含新请求。这是读时聚合加游标分页的已知行为，不会出现重复或错数。
- 还没返回的会话收到发生时刻更早的晚到请求时，排序位置不变，出现它的那一页的合计已包含该请求（若那时已计费）。

**`QUERY_TOO_BROAD`**：每次查询在数据库里最多执行 2 秒（与用量接口同一预算）。聚合要扫完整个区间才能排序，区间内请求太多、超过预算时中止并返回 422 `QUERY_TOO_BROAD`，没有部分结果。缩小日期区间或选一个项目后重试。服务端记一条 `customer_usage_query_timeout` 日志（只带 `request_id` 与客户 id，不带参数值）。

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 422 | `VALIDATION_ERROR` | 查询参数违反上面的规则（含游标不合规） |
| 422 | `QUERY_TOO_BROAD` | 查询超过 2 秒执行预算；缩小日期区间或选项目后重试 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id` |
| 503 | `DATABASE_NOT_CONFIGURED` 等 | 数据库未配置或不可用，沿用通用处理 |

没有 404（项目不属于本客户就是空页），也没有 403 `ACCOUNT_READ_ONLY`（读接口）。

---

## 客户通知

设计依据：设计闸门 #471 `APPROVED: design v7`，全文见 [design/AIH-TASK-125-portal-notifications.md](design/AIH-TASK-125-portal-notifications.md)（§2「客户接口」「时间」「金额」、§4、§6；spec §25、§27、§47–§50、§74）。接口登记为 AIH-TASK-127。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/customer/notifications` | CUSTOMER 的访问令牌 | 200，一页通知（每条 6 个键）与未读数 | 401 / 403 / 422 / 500 / 503 |
| `POST /api/v1/customer/notifications/{notification_id}/read` | 同上 | 200，这一条（6 个键） | 401 / 403 / 404 / 500 / 503 |
| `POST /api/v1/customer/notifications/read-all` | 同上 | 200，`{"marked": N}` | 401 / 403 / 500 / 503 |

- 与其他客户接口一样：租户只取自访问令牌对应的、库里的 user 行，路径、查询串、请求体里都没有租户参数（带了 `customer_id`、`tenant_id` 也只会被忽略）；ADMIN 不能调。
- 列表是读接口，四种 `account_status` 都返回 200。两个标已读接口是**写接口**：账户 `DISABLED` / `CLOSED` 时 403 `ACCOUNT_READ_ONLY`；服务端在写事务里锁住客户行后再查一次状态，所以与管理员停用同时发生时，要么在停用之前写完，要么被拒。
- 不写审计：已读状态只影响客户自己的界面显示，不改变余额、权限或任何业务状态。

### 通知是什么

钱包记账时，余额跨过低余额阈值、或计费状态在 `ACTIVE` / `SUSPENDED` 之间切换，系统为该客户生成一条通知。通知是后台异步生成的：事件发生后**最多晚约一个恢复周期（约 60 秒）**才出现在列表里。每个事件最多一条通知，重试不会产生第二条。

| `notification_type` | 何时产生 | `threshold` |
| --- | --- | --- |
| `LOW_BALANCE` | 预付客户的余额从阈值之上跌到阈值及以下（等于阈值也算） | 当时的阈值 |
| `SUSPENDED` | 预付客户的计费状态 `ACTIVE → SUSPENDED`（余额 ≤ 0） | `null` |
| `REACTIVATED` | 预付客户的计费状态 `SUSPENDED → ACTIVE`（余额回到 > 0） | `null` |
| `SUSPENDED_PARTIAL` | 同 `SUSPENDED`，但事件那一刻客户的启用项目里**有的**有订阅额度：没有额度的项目已停用 | `null` |
| `REACTIVATED_PARTIAL` | 同 `REACTIVATED`，但事件那一刻客户的启用项目里**有的**有订阅额度：没有额度的项目已恢复 | `null` |
| `ALLOWANCE_WARNING` | 某个项目本期的订阅额度用到 80%（同一笔用量直接用完时不发，只发下一行） | `null` |
| `ALLOWANCE_EXHAUSTED` | 某个项目的订阅额度用完 | `null` |
| `ALLOWANCE_RESTORED` | 某个项目因为有了订阅额度，AI 从停用恢复 | `null` |
| `SUBSCRIPTION_PAYMENT_DUE` | 某个项目的订阅到续期时刻钱包不够付下一期月费 | `null` |
| `SUBSCRIPTION_PAST_DUE` | 某个项目的订阅到期没续成 | `null` |
| `SUBSCRIPTION_ENDED` | 某个项目的订阅已结束 | `null` |

- **内部计量客户（`INTERNAL_METERED_ONLY`）不收 `SUSPENDED` / `REACTIVATED` 通知**；低余额事件只对预付客户产生，所以内部计量客户也不收 `LOW_BALANCE`。
- **订阅额度与停机、复机**（设计闸门 #952 v9 §2.6，AIH-TASK-319）：按事件那一刻每个**启用的**项目有没有已公布的订阅额度判定。全部有额度：不发 `SUSPENDED` / `REACTIVATED`（AI 照常可用）；部分有：发 `_PARTIAL` 那两种；都没有、或没有启用的项目：与上表相同。没有订阅的客户行为不变。
- 订阅相关的六种（`ALLOWANCE_*`、`SUBSCRIPTION_*`）说的是某一个项目；`ALLOWANCE_EXHAUSTED`、`SUBSCRIPTION_PAST_DUE`、`SUBSCRIPTION_ENDED` 看 `balance` 是否 > 0 区分「之后的用量从钱包扣」与「AI 已停，请充值」，不另设类型。本接口仍是每条 6 个键，不返回项目。
- 同一笔流水可以同时产生 `LOW_BALANCE` 与 `SUSPENDED` 两条。
- 通知说的是**事件当时**发生了什么：`balance`、`threshold` 是事件那一刻的值，不随之后的余额或阈值变化；要看当前余额用[钱包接口](#get-apiv1customerwallet--客户自己的钱包)。
- 不发 WhatsApp；不能删除、归档或按类型筛选。类型的显示文案在前端，后端只给类型代码。每条通知另发一封邮件，见下面「通知邮件」。

### 通知邮件

每条通知恰好一封邮件，发到客户的联系邮箱（设计闸门 #559 v2；订阅相关的八种由设计闸门 #952 v9 §2.6、AIH-TASK-320 加上）。邮件行与通知在同一事务里写入，由周期恢复投递，最多再晚约一个恢复周期。只有英文。每种类型一个模板，标题固定、不含任何客户数据；链接都是门户钱包页 `{frontend_base_url}/portal/wallet`。

| `notification_type` | 标题 | 正文要点 |
| --- | --- | --- |
| `LOW_BALANCE` | Your Acuven Billing balance is low | 余额、阈值、发生时刻；余额到 0 停用 AI。客户有**启用的**项目已公布有订阅额度时多一句「有订阅额度的项目可继续使用，直到额度用完」（Projects with a subscription allowance can continue to be used until their allowance is used up.），其他客户的信与原来逐字相同 |
| `SUSPENDED` | Your Acuven Billing account is suspended | 余额、发生时刻；余额回到 0 以上自动解除 |
| `REACTIVATED` | Your Acuven Billing balance suspension has been lifted | 余额、发生时刻；只说计费状态，不说服务已恢复 |
| `ALLOWANCE_WARNING` | Your Acuven Billing subscription allowance is 80% used | 项目名称、余额；用完后从钱包扣 |
| `ALLOWANCE_EXHAUSTED` | Your Acuven Billing subscription allowance is used up | 项目名称、余额；按余额分两种说法（见下） |
| `ALLOWANCE_RESTORED` | Your Acuven Billing subscription allowance is available | 项目名称、余额；这个项目的 AI 不再停用 |
| `SUBSCRIPTION_PAYMENT_DUE` | Your Acuven Billing subscription cannot be renewed yet | 项目名称、余额；本期结束前充值 |
| `SUBSCRIPTION_PAST_DUE` | Your Acuven Billing subscription is past due | 项目名称、余额；这个项目已没有订阅额度，按余额分两种说法 |
| `SUBSCRIPTION_ENDED` | Your Acuven Billing subscription has ended | 项目名称、余额；同上 |
| `SUSPENDED_PARTIAL` | Some of your Acuven Billing projects are suspended | 余额；「没有订阅额度的项目」已停用，有额度的可继续用到额度用完 |
| `REACTIVATED_PARTIAL` | The balance suspension of your Acuven Billing projects has been lifted | 余额；「没有订阅额度的项目」已解除停用，只说计费状态 |

- **两种说法**（`ALLOWANCE_EXHAUSTED`、`SUBSCRIPTION_PAST_DUE`、`SUBSCRIPTION_ENDED`）：看这条通知的 `balance` 是否大于 0（原始值，不是显示值）。大于 0：「账户与项目启用期间，之后这个项目的用量从钱包扣」；不大于 0：「这个项目的 AI 已停，请充值」。标题相同。
- **项目名称**只在正文、不在标题，取写邮件行那一刻的名称，连续空白与换行压成一个空格。两个 `_PARTIAL` 不写项目名称。
- 订阅相关的八种除余额外不写金额与日期；所有通知邮件都不写成本、毛利、管理员原因与内部编号（INV-7）。金额两位小数、`ROUND_HALF_UP`、千分位；三种旧类型的时刻按马来西亚时间（UTC+8）并附 UTC。

### `GET /api/v1/customer/notifications` —— 客户自己的通知

| 参数 | 规则 |
| --- | --- |
| `page_size` | 1–100，默认 20；类型或范围不对由框架在鉴权**之前**判 422 |
| `cursor` | 可选，上一页响应的 `next_cursor` 原样传回；省略 = 从最新开始。在鉴权**之后**判 |

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "notification_id": "00000000-0000-0000-0000-000000000000",
        "notification_type": "LOW_BALANCE",
        "occurred_at": "2026-10-27T05:12:09",
        "balance": "12.50000000",
        "threshold": "50.00000000",
        "read_at": null
      }
    ],
    "next_cursor": null,
    "unread_count": 3
  },
  "error": null,
  "request_id": "00000000-0000-0000-0000-000000000000"
}
```

| 字段 | 说明 |
| --- | --- |
| `items` | 按**记账顺序**倒序（后记账的事件在前），见下面「排序」 |
| `notification_id` | 通知的标识（小写 uuid）；标已读与游标都用它 |
| `notification_type` | 上表的类型代码之一 |
| `occurred_at` | **事件发生时刻**（触发它的那笔流水的记账时间），不是通知出现的时刻；不带时区的 UTC，精确到秒、不带 `Z`，与[钱包流水](#get-apiv1customerwallettransactions--客户自己的钱包流水)的 `created_at` 同一格式 |
| `balance` | 事件当时、那笔流水之后的余额，恰好 8 位小数的字符串，可以为负；不经浮点、不舍入 |
| `threshold` | 只有 `LOW_BALANCE` 有：事件当时的阈值，同样是 8 位小数字符串；其他类型为 `null` |
| `read_at` | 首次标为已读的时刻（格式同 `occurred_at`）；`null` = 未读 |
| `next_cursor` | 还有更早的通知时是本页最后一条的 `notification_id`，否则 `null` |
| `unread_count` | 本客户全部未读通知的条数，不受分页影响；与列表在同一次读取里得到 |

- 每条恰好上面 6 个键，页恰好 3 个键。**刻意不返回**：内部 id、客户标识、来源事件的标识、通知写入时刻、状态版本号、原因、有效服务状态、流水标识；没有任何成本、加价或毛利字段（INV-7）。没有 `total`。

**排序**：只按记账顺序倒序，**不按时间**。极少数并发调账下，相邻两条显示的 `occurred_at` 可能不单调（较新的一条时间略早）：例如一笔充值先取了时间、等前一笔扣款记完才入账，列表里「已复机」排在「已停机」前面（与当前状态一致），但它的时间早几秒。

**翻页**：第一页不带 `cursor`；下一页把 `next_cursor` 原样传回；为 `null` 就是最后一页。顺序是全序，翻页不重复、不遗漏。`cursor` 不是小写规范 uuid 形状（36 字符、8-4-4-4-12；大写也不行），或在本客户的通知里查不到（包括别的客户的通知 id）→ 422 `VALIDATION_ERROR`（`query.cursor`），两种情况不区分。

### `POST /api/v1/customer/notifications/{notification_id}/read` —— 标一条为已读

- 无请求体。`notification_id` 来自列表。
- 已读只能从未读变为已读，没有「标为未读」。**重复标记不改时刻**：已读的再标一次，`read_at` 保留首次的时刻，照样 200。
- 响应是这一条，与列表条目同样的 6 个键（`read_at` 已有值）。
- `notification_id` 不是小写规范 uuid 形状、不存在或属于别的客户 → 404 `NOTIFICATION_NOT_FOUND`，三种情况不区分（形状在鉴权之后判，不另设 422）。

### `POST /api/v1/customer/notifications/read-all` —— 全部标为已读

- 无请求体。把本客户此刻所有未读通知标为已读；已读的不动（`read_at` 不变）。
- 响应恰好一个键：`{"marked": N}`，`N` 是本次标记的条数；没有未读时为 0，照样 200。
- **之后新到的通知仍是未读**：只标记调用那一刻已经生成的通知。

### 错误（三个接口）

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 403 | `ACCOUNT_READ_ONLY` | 只有两个标已读接口：账户 `DISABLED` / `CLOSED` |
| 404 | `NOTIFICATION_NOT_FOUND` | 只有单条标已读：见上 |
| 422 | `VALIDATION_ERROR` | 只有列表：`page_size` 不合规，或 `cursor` 不合规 / 查不到 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id` |
| 503 | `DATABASE_NOT_CONFIGURED` 等 | 数据库未配置或不可用，沿用通用处理 |

---

## 客户导出

设计依据：设计闸门 #435 `APPROVED: design v10`，全文见 [design/AIH-TASK-113-customer-export.md](design/AIH-TASK-113-customer-export.md)（§2、§5、§6；spec §73、§80、§109、§112）。CSV 模块与导出租约登记为 AIH-TASK-114，用量导出接口登记为 AIH-TASK-115，钱包流水导出接口登记为 AIH-TASK-116。月度用量汇总导出依据设计闸门 #457 `APPROVED: design v1`（[design/AIH-TASK-119-customer-usage-summary-export.md](design/AIH-TASK-119-customer-usage-summary-export.md)），接口登记为 AIH-TASK-119。会话摘要导出依据设计闸门 #460 `APPROVED: design v2`（[design/AIH-TASK-121-customer-conversations.md](design/AIH-TASK-121-customer-conversations.md) §2「接口二」），接口登记为 AIH-TASK-122。四个接口的 Excel（`.xlsx`）版本依据设计闸门 #753 `APPROVED: design v1`（[design/AIH-TASK-234-excel-exports.md](design/AIH-TASK-234-excel-exports.md) §2），接口登记为 AIH-TASK-236。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/customer/usage-events/export` | CUSTOMER 的访问令牌 | 200，一个 CSV 或 xlsx 附件（`format`）：区间内全部已计费用量事件，每行一条、18 列 | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/customer/wallet/transactions/export` | CUSTOMER 的访问令牌 | 200，一个 CSV 或 xlsx 附件（`format`）：区间内记账的全部钱包流水，每行一条、7 列 | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/customer/usage-summary/export` | CUSTOMER 的访问令牌 | 200，一个 CSV 或 xlsx 附件（`format`）：一个马来西亚日历月每天一行，末尾一行合计，4 列 | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/customer/conversations/export` | CUSTOMER 的访问令牌 | 200，一个 CSV 或 xlsx 附件（`format`）：区间内的全部会话，每行一个会话、9 列 | 401 / 403 / 422 / 500 / 503 |

- 与其他客户接口一样：租户只取自访问令牌对应的、库里的 user 行，不接受任何租户、客户标识；四种 `account_status` 都能导出（导出是读）；ADMIN 不能调。
- 同步生成、不落盘：请求时查询一次，在内存里拼好整份文件后再开始发送。服务器不保存任何导出文件，没有导出任务、没有异步。只读：不写任何表、不加锁、不写审计。
- **`format`**（四个接口都有）：可选，缺省 `csv`，只认小写的 `csv` 与 `xlsx`；其他值（包括 `XLSX`、`xls`、空串）422 `VALIDATION_ERROR`，字段名 `query.format`。它与日期等其他「形状」参数一样由框架在鉴权之前判，所以没有令牌时带非法的 `format` 也是 422。不带或 `format=csv` 时返回的 CSV 与加这个参数之前逐字节相同；`format=xlsx` 时返回同一组行的 xlsx（见下文「xlsx 格式」），文件名主干相同、扩展名换成 `.xlsx`。查询、筛选、行数上限、导出名额与错误码不分格式。

### CSV 格式

- **编码**：UTF-8，文件开头带 BOM（`EF BB BF`），Excel 才能正确识别非 ASCII 的项目名。
- **行**：RFC 4180。第一行是表头，之后每行一条记录；行尾 `\r\n`；含逗号、双引号或换行的字段加双引号，值里的双引号写成两个双引号。
- **空值**：JSON 接口里为 `null` 的值写成空字段。
- **整数**原样（十进制）。**金额与 `quantity`** 是恰好 8 位小数的字符串，与 JSON 接口逐字相同，**不按页面的 2 / 6 位舍入**、不经浮点、不加千分位、不带币种（币种恒为 MYR）：导出是对账用的数据，舍入后加总会与账本差几分。
- **时间**一律是不带时区的 UTC，与 JSON 接口的同名时间逐字相同（库里有微秒就保留微秒），列名带 `_utc`，免得在表格软件里被当成本地时间。
- **公式注入防护**：文本列的值若以 `=`、`+`、`-`、`@`、制表符或回车开头，前面加一个单引号 `'`（例：`=1+1` 写成 `'=1+1`）。这些值有的来自集成方上报或管理员，用 Excel 打开时以这些字符开头的单元格会被当成公式执行。数值列（token、`quantity`、`charged_amount`、`wallet_sequence`、`amount`、`balance_after`）与时间列不加：负金额必须保持是数。哪些是文本列见下文各接口的列表。
- **响应头**：`Content-Type: text/csv; charset=utf-8`、`Content-Disposition: attachment; filename="<文件名>"`、`Cache-Control: no-store`（文件不留在浏览器缓存里）、`X-Accel-Buffering: no`（见下文「同一时刻只有一个导出」）。文件名只由校验过的日期拼出，只含 ASCII 字母、数字、`-`、`_`、`.`。
- **错误响应不是 CSV**：仍是 JSON 信封（`{success:false, error, request_id}`），HTTP 状态码照常。整份文件拼好才开始发送，所以不会出现「已经收到 200 和半个文件、之后才失败」。下载前端用 `responseType: "blob"` 时，失败的 blob 按 JSON 信封解析。

### xlsx 格式

`format=xlsx` 时返回的文件。与同一组参数的 CSV 是同一次查询、同一组列、同一组行，只换编码。

- **一个工作表**：工作表名是固定的常量（用量 `usage-events`、钱包流水 `wallet-transactions`、月度汇总 `usage-summary`、会话 `conversations`），不含任何输入。第一行是表头，列名与顺序与 CSV 表头相同；之后的行数、行序与每个单元格的值都与 CSV 相同（CSV 的空字段在 xlsx 里是空单元格）。没有样式、列宽、冻结首行、筛选按钮、合计公式、说明行或其他工作表。
- **单元格类型**：
  - **金额、`quantity`、比率是文本单元格**，字符与 CSV、JSON 接口逐字相同（恰好 8 位小数）。理由：Excel 的数字是双精度，只保 15 位有效数字，而金额列最多 20 位（例：`999999999999.99999999` 会被读成 `1000000000000`），余额到千万级就开始丢最后一位；导出是对账用的数据，写成数字后在 Excel 里看到和加总的值会与账本、对账单、门户页面对不上。代价是 Excel 把这些格标为「以文本形式存储的数字」，直接 `SUM` 得 0；需要求和时自己转换，例如 `=SUMPRODUCT(VALUE(range))`（这一步由使用者选择转成双精度）。月度汇总本来就有 `TOTAL` 行。
  - **整数列**（token、`wallet_sequence`、`request_count`、`conversation_count`）的值不超过 15 位时是**数字单元格**（整数显示，可以直接求和），读回后的十进制写法与 CSV 字段逐字相同；超过 15 位（双精度装不下）时退回**文本单元格**，与 CSV 字段逐字相同、不丢一位。
  - **时间与日期是文本单元格**（`*_utc` 列、`date_myt`），与 CSV 逐字相同：Excel 的日期时间没有时区、只到毫秒，写成日期会丢微秒，并让人误以为是本地时间。
  - 其余文本（id、名称、类型等）是文本单元格。所有字符串单元格都显式标为字符串类型，文件里没有公式单元格，也没有错误值单元格：项目名就叫 `#N/A` 时读回的仍是字符串 `#N/A`。
- **公式前缀与 CSV 相同**：同一批文本列、同一组开头字符（`=`、`+`、`-`、`@`、制表符、回车）、同一个单引号（例：`=1+1` 写成 `'=1+1`）。单元格本身不会被求值，但在 Excel 里编辑这一格、回车后，Excel 会把 `=…` 重新当公式解析，单引号让它在那时仍是文本。这个单引号是值的一部分，**在 Excel 里会显示出来**。
- **控制字符**：XML 不允许的字符（`U+0000`–`U+0008`、`U+000B`、`U+000C`、`U+000E`–`U+001F`、`U+FFFE`、`U+FFFF` 与代理码点）在 xlsx 里各换成一个 `U+FFFD`（`�`），CSV 保留原字符；只可能出现在管理员录入的项目名、公司名里。制表符与换行保留；值里的回车读回时可能变成换行。
- **与 CSV 共用**导出名额、20 000 行上限与全部错误码（见上文「行数上限」「同一时刻只有一个导出」与各接口的错误表）：xlsx 不另占名额，月度汇总两种格式都不占名额。错误响应同样是 JSON 信封，不是 xlsx。
- **响应头**：`Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`（不带 `charset`）；`Content-Disposition`、`Cache-Control: no-store`、`X-Accel-Buffering: no` 与 CSV 相同。文件按同样的方式分段发送。
- 文件内容（工作表）对同一份数据可重现，但整个文件的字节每次不同：文档属性与 ZIP 条目里有生成时刻（只是生成时间，不含业务数据）。

### 行数上限与 `EXPORT_TOO_LARGE`

一个文件最多 **20 000 行**。查询多取一行判断是否超出；超出时 422 `EXPORT_TOO_LARGE`，**不返回任何行**（没有部分文件），文案固定（超过 20 000 行，请缩短日期区间或加筛选条件），不回显参数值、不报实际行数。超过上限也不转异步：缩短区间或加筛选条件后重试。

### 同一时刻只有一个导出与 `EXPORT_BUSY`

每个 API 进程同一时刻**最多一个导出在生成或在下载**（用量导出、钱包流水导出与会话摘要导出共用这一个名额，所有客户之间也共用）。**月度汇总导出不占这个名额**：它的文件恒为一个月、约 2 KB，内存与数据库代价与 `GET /usage-summary` 相同，所以别人在下载大文件时它照常 200，也不会挡住别人的导出。从发查询之前起，到整个响应交给服务器之后才释放；第二个导出立刻得到 503 `EXPORT_BUSY`，带 `Retry-After: 5`，不排队、不等待、也不发任何查询；几秒后重试即可。

导出响应带 `X-Accel-Buffering: no`，反向代理对它不缓冲（不把文件写进代理的临时文件），边读边转发给客户端。所以名额**一直占到客户端把文件读完**：下载很慢的客户端会让其他导出在这段时间里得到 `EXPORT_BUSY`。客户端停住不读时，代理的发送超时到点关闭连接，名额随之释放。下载中途断开或请求被取消同样释放，不留下任何状态。非导出请求不受影响。

### `GET /api/v1/customer/usage-events/export` —— 导出客户自己的已计费用量

与[用量页](#get-apiv1customerusage-events--客户自己的已计费用量)相同的口径：只含已计费（`PROCESSED`）的事件，按 `occurred_at` 的马来西亚日历日取，最新在前（`occurred_at` 倒序，同一时刻按 `id` 倒序）。一条 SELECT 取出整份文件，文件里的行来自同一个快照。

| 参数 | 规则 |
| --- | --- |
| `from_date` / `to_date` | **恒为必填**（带 `event_id` 也要）。`YYYY-MM-DD`，马来西亚日历日，含两端；其余规则与用量页相同：`2020-01-01` 到 `2099-12-31` 之间、`to_date` 不早于 `from_date`、最多 92 天 |
| `project_id` / `provider` / `model` / `conversation_id` / `event_id` | 可选，规则与用量页相同。不是自己的项目时得到只有表头的文件，不报错 |
| `format` | 可选，缺省 `csv`，只认 `csv` / `xlsx`；其他值 422 `query.format`（鉴权之前判） |

- **与用量页的差别**：日期恒必填（用量页带 `event_id` 时可省略）；没有 `page_size` 与 `cursor`（给了按未知参数忽略），一次返回整个区间。其余的校验、文案与时序完全相同：形状由框架在鉴权之前判，日期是否存在、必填、先后与 92 天在鉴权之后判，所有 422 只列字段名、不回显值。
- **文件名**：`usage-events_<from_date>_<to_date>.csv`，例 `usage-events_2026-10-01_2026-10-31.csv`；`format=xlsx` 时 `usage-events_<from_date>_<to_date>.xlsx`，工作表名 `usage-events`，四个 token 列是整数列（见「xlsx 格式」）。
- **列**：表头恰好这 18 列，按这个顺序。每列的值与[用量页](#get-apiv1customerusage-events--客户自己的已计费用量)每项的同名键逐字相同；唯一改名的是时间列。

| 列 | 文本列（防公式注入） | 说明 |
| --- | --- | --- |
| `id` | 是 | 用量事件的 `public_id` |
| `event_id` / `request_id` / `conversation_id` / `feature` | 是 | 集成方上报的原值；`conversation_id`、`feature` 可能为空 |
| `project_id` / `project_name` | 是 | 项目的 `public_id` 与名称 |
| `provider` / `model` | 是 | 上报的原始字符串 |
| `usage_type` | 是 | 计量类型的 `code` |
| `input_tokens` / `output_tokens` / `cache_creation_input_tokens` / `cache_read_input_tokens` | 否 | 整数；数量形态的事件为空 |
| `quantity` | 否 | 恰好 8 位小数；token 形态的事件为空 |
| `unit` | 是 | 计量单位 |
| `charged_amount` | 否 | 本次请求向客户收的金额（`billable_cost`），恰好 8 位小数，含税 |
| `occurred_at_utc` | 否 | 值与 JSON 的 `occurred_at` 相同：不带时区的 UTC，保留微秒 |

- 文件里**没有**成本、原币成本、汇率、参考价、毛利、计费模式快照、状态、错误信息、`received_at` / `processed_at`、指纹、价格版本与规则引用与任何内部 id（INV-7），与用量页刻意不返回的那些相同。
- 拿别的客户的项目 id、`event_id`、`conversation_id` 来导出，只得到只有表头的文件（INV-8）。
- **与钱包流水的口径**：用量按 `occurred_at`（调用发生时间）的马来西亚日归属，钱包流水按记账时间；同一个日期区间两边可能差在跨日的几笔（例如月末发生、次月计费）。
- **`QUERY_TOO_BROAD`**：查询沿用用量页的 2 秒执行预算，超过时 422 `QUERY_TOO_BROAD`，没有部分结果；缩短区间或换更具体的筛选条件后重试。服务端记一条 `customer_usage_query_timeout` 日志（只带 `request_id` 与客户 id，不带查询参数的值）。

### `GET /api/v1/customer/wallet/transactions/export` —— 导出客户自己的钱包流水

与[钱包流水](#get-apiv1customerwallettransactions--客户自己的钱包流水)相同的白名单：每行就是流水接口的一项。一条 SELECT 取出整份文件，文件里的行来自同一个快照。

| 参数 | 规则 |
| --- | --- |
| `from_date` / `to_date` | **必填**。`YYYY-MM-DD`，马来西亚日历日，含两端；规则与用量导出相同：`2020-01-01` 到 `2099-12-31` 之间、`to_date` 不早于 `from_date`、最多 92 天 |
| `format` | 可选，缺省 `csv`，只认 `csv` / `xlsx`；其他值 422 `query.format`（鉴权之前判） |

- **按记账时间取**：一笔流水归哪一天，看它的 `created_at`（记账时间）落在哪个马来西亚日历日（`[from_date 00:00, to_date + 1 天 00:00)`，UTC+8）。**与用量导出不同**：用量导出按 `occurred_at`（调用发生时间）取，一次调用的扣费流水在计费时才记账，所以同一个日期区间两边可能差在跨日的几笔（例如月末发生、次月计费）。
- **排序按序号**：`wallet_sequence` 倒序（最新的一笔在前），这是账本的真实顺序，相邻两行的 `balance_after` 逐行接得上。不按 `created_at` 排：记账时间不保证与序号同序。
- 没有其他参数：没有分页、`before_sequence`、来源筛选（给了按未知参数忽略），一次返回整个区间；校验、文案与时序与用量导出相同，所有 422 只列字段名、不回显值。
- **文件名**：`wallet-transactions_<from_date>_<to_date>.csv`，例 `wallet-transactions_2026-10-01_2026-10-31.csv`；`format=xlsx` 时 `wallet-transactions_<from_date>_<to_date>.xlsx`，工作表名 `wallet-transactions`，`wallet_sequence` 是整数列，`amount`、`balance_after` 是文本（见「xlsx 格式」）。
- **列**：表头恰好这 7 列，按这个顺序。每列的值与[钱包流水](#get-apiv1customerwallettransactions--客户自己的钱包流水)每项的同名键逐字相同；唯一改名的是时间列。

| 列 | 文本列（防公式注入） | 说明 |
| --- | --- | --- |
| `id` | 是 | 流水的 `public_id` |
| `wallet_sequence` | 否 | 本钱包内从 1 连续递增的序号 |
| `transaction_type` | 是 | 流水类型，如 `AI_USAGE`、`ADJUSTMENT_CREDIT` |
| `amount` | 否 | 本笔金额，恰好 8 位小数，扣费为负 |
| `balance_after` | 否 | 本笔之后的余额，恰好 8 位小数，可以为负 |
| `event_id` | 是 | 只有 AI 用量扣费的行有：集成方上报（或 AI 模块代为生成）的 `event_id`；其余来源为空 |
| `created_at_utc` | 否 | 值与 JSON 的 `created_at` 相同：记账时间，不带时区的 UTC |

- 文件里**没有**调账原因（`description`）、来源类型、调账 / 系统更正 / rebill 的幂等键、操作者邮箱、`balance_before`、`metadata_json` 与任何内部 id（INV-7），与流水接口刻意不返回的那些相同。查询本身就不读这些列，也不关联用户表。
- 租户只取自访问令牌；带别的客户的标识来导出，只得到自己的行（INV-8）。
- **钱包缺失**（数据不一致，不应发生）：500 `INTERNAL_ERROR`，与流水接口相同；在占用导出名额之前就判出。
- **`QUERY_TOO_BROAD`**：查询同样有 2 秒执行预算；区间内流水很多、排序超过预算时 422 `QUERY_TOO_BROAD`，没有部分结果，缩短区间后重试。服务端记同一条 `customer_usage_query_timeout` 日志（只带 `request_id` 与客户 id）。

### `GET /api/v1/customer/usage-summary/export` —— 导出客户自己某月的用量汇总

与[本月用量](#get-apiv1customerusage-summary--客户自己某月的用量汇总)同一个查询、同一份白名单：只含已计费（`PROCESSED`）的事件，按 `occurred_at` 的马来西亚日历日归属，两条汇总查询在同一个只读事务里执行。

| 参数 | 规则 |
| --- | --- |
| `month` | **必填**。`YYYY-MM`，马来西亚日历月，`2020-01` 到 `2099-12`（含两端）。形状由框架在鉴权之前判；缺失、月份数不在 1..12、越界在鉴权之后判，422 `VALIDATION_ERROR` 只列字段名 `month`、不回显值。未来的月份照常 200，全为 0 |
| `format` | 可选，缺省 `csv`，只认 `csv` / `xlsx`；其他值 422 `query.format`（鉴权之前判） |

- **与 `GET /usage-summary` 的唯一差别**：`month` 必填，不默认当月（另有导出才有的 `format`）。文件用于对账，月份由客户明确选择，文件名与内容恒为请求里的那个月。未知参数忽略；不接受任何租户、客户标识。
- **文件名**：`usage-summary_<YYYY-MM>.csv`，例 `usage-summary_2026-10.csv`；`format=xlsx` 时 `usage-summary_<YYYY-MM>.xlsx`，工作表名 `usage-summary`，`request_count`、`conversation_count` 是整数列（见「xlsx 格式」）。两种格式都不占导出名额。
- **行**：表头一行；该月**每一天**一行（28–31 行），按日期升序，没有事件的日子也有；最后一行是合计，`date_myt` 列写 `TOTAL`。共 30–33 行。
- **列**：表头恰好这 4 列，按这个顺序。

| 列 | 文本列（防公式注入） | 每天的行 | `TOTAL` 行 |
| --- | --- | --- | --- |
| `date_myt` | 是 | 马来西亚日历日 `YYYY-MM-DD` | `TOTAL` |
| `request_count` | 否 | 当天已计费的请求数（整数） | 当月请求数，等于各日之和 |
| `charged_amount` | 否 | 当天计费额（`billable_cost` 之和，含税），恰好 8 位小数；没有事件的日子 `0.00000000` | 当月计费额，等于各日之和 |
| `conversation_count` | 否 | 空 | 当月**不同的非空** `conversation_id` 个数 |

- **对话数只在 `TOTAL` 行**，而且**不是各日之和**：同一个对话在几天里都有事件时只计一次，各日去重数相加会大于它，所以每天的行留空；没有 `conversation_id` 的请求不计入。
- **`date_myt` 是马来西亚日**（UTC+8），不是 UTC 日期：与用量导出的 `occurred_at_utc` 对照时先加 8 小时。JSON 接口里同一个值的键名仍是 `date`。
- **与 `GET /usage-summary` 逐字一致**：每天的 `date_myt` / `request_count` / `charged_amount` 与同一时刻、同一个月 JSON 接口 `days` 的同序同名值逐字相同；`TOTAL` 行的三个数与 JSON 的 `request_count` / `charged_amount` / `conversation_count` 逐字相同。金额原样 8 位小数，不舍入、不加千分位、不带币种（恒为 MYR）。
- **不是对账单**：晚到或晚计费的事件计入它**发生**的那一天，同一个月过几天再导出，数字可能变大。文件是导出那一刻「已计费的」。
- 文件里**没有**成本、原币成本、汇率、参考价、毛利、token 合计、按项目 / 供应商 / 模型的拆分、`conversation_id` 值与任何内部 id（INV-7）；内部计量客户的计费额恒为 `0.00000000`，请求数照常。
- **`QUERY_TOO_BROAD`**：两条汇总查询各有 2 秒执行预算（与 `GET /usage-summary` 相同），超过时 422 `QUERY_TOO_BROAD`，没有部分文件；稍后重试，或按较短区间导出请求明细。服务端记一条 `customer_usage_query_timeout` 日志（只带 `request_id` 与客户 id，不带 `month` 的值）。

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 422 | `VALIDATION_ERROR` | `month` 缺失、格式错、月份数不在 1..12 或越界；`format` 不是 `csv` / `xlsx` |
| 422 | `QUERY_TOO_BROAD` | 任一条汇总查询超过 2 秒执行预算 |
| 500 | `INTERNAL_ERROR` | 意外错误，包括查询时数据库连接失败或中断，带 `request_id`；与 `GET /usage-summary` 同一形状 |
| 503 | `DATABASE_NOT_CONFIGURED` | 服务端根本没有配置数据库 |

**没有** `EXPORT_TOO_LARGE`（行数恒有界）与 `EXPORT_BUSY`（不占导出名额）；没有 404，也没有 403 `ACCOUNT_READ_ONLY`。错误都是 JSON 信封，不是 CSV 或 xlsx。

### `GET /api/v1/customer/conversations/export` —— 导出客户自己的会话摘要

与[会话列表](#get-apiv1customerconversations--客户自己的会话)同一个查询、同一份白名单与同一口径：每个（项目, `conversation_id`）一行，只算区间内已计费（`PROCESSED`）、`conversation_id` 非空的请求，跨区间边界的会话只计区间内的部分。一条 SELECT 取出整份文件，文件里的行来自同一个快照。

| 参数 | 规则 |
| --- | --- |
| `from_date` / `to_date` | **必填**，规则与会话列表相同：`YYYY-MM-DD` 马来西亚日历日，含两端；`2020-01-01` 到 `2099-12-31` 之间、`to_date` 不早于 `from_date`、最多 92 天 |
| `project_id` | 可选，项目 `public_id`。不是自己的项目（不存在或属于别的客户）时得到只有表头的文件，不报错 |
| `format` | 可选，缺省 `csv`，只认 `csv` / `xlsx`；其他值 422 `query.format`（鉴权之前判） |

- **与会话列表的差别**：没有 `page_size` 与 `cursor`（给了按未知参数忽略），一次返回整个区间。其余的校验、文案与时序完全相同：形状由框架在鉴权之前判，日期是否存在、必填、先后与 92 天在鉴权之后判，所有 422 只列字段名、不回显值。
- **排序**：与会话列表相同，按 `last_occurred_at` 倒序；相同时按项目 `public_id` 倒序，再按 `conversation_id` 倒序（按字节）。
- **行数上限**：最多 20 000 个**会话**（不是请求）；超过时 422 `EXPORT_TOO_LARGE`，见上文「行数上限」。
- **占导出名额**：与用量导出、钱包流水导出共用，见上文「同一时刻只有一个导出」；名额被占时 503 `EXPORT_BUSY`，不发查询。
- **文件名**：`conversations_<from_date>_<to_date>.csv`，例 `conversations_2026-10-01_2026-10-31.csv`；`format=xlsx` 时 `conversations_<from_date>_<to_date>.xlsx`，工作表名 `conversations`，`request_count`、`input_tokens`、`output_tokens` 是整数列（见「xlsx 格式」）。
- **列**：表头恰好这 9 列，按这个顺序。每列的值与会话列表每项的同名键逐字相同；唯一改名的是两个时间列。

| 列 | 文本列（防公式注入） | 说明 |
| --- | --- | --- |
| `conversation_id` | 是 | 集成方上报的原值 |
| `project_id` / `project_name` | 是 | 该会话所属项目的 `public_id` 与名称 |
| `first_occurred_at_utc` | 否 | 值与 JSON 的 `first_occurred_at` 相同：区间内该会话第一条已计费请求的 `occurred_at`，不带时区的 UTC，保留微秒 |
| `last_occurred_at_utc` | 否 | 值与 JSON 的 `last_occurred_at` 相同：区间内最后一条已计费请求的 `occurred_at` |
| `request_count` | 否 | 区间内该会话已计费的请求数（整数） |
| `input_tokens` / `output_tokens` | 否 | 这些请求的 token 之和（整数）；数量形态的请求不计入，全是数量形态时为 `0` |
| `charged_amount` | 否 | 这些请求的计费额（`billable_cost`）之和，恰好 8 位小数，含税，不舍入；内部计量客户恒为 `0.00000000` |

- 文件里**没有**成本、原币成本、汇率、参考价、毛利、计费模式、状态、版本与规则引用、按供应商 / 模型的拆分、缓存 token 与 `quantity` 合计与任何内部 id（INV-7），与会话列表刻意不返回的那些相同。项目只出 `public_id` 与名称。
- 拿别的客户的项目 id 来导出，只得到只有表头的文件；两个客户用同一个 `conversation_id` 值也不会被并成一行（INV-8）。
- **合计会变大**：与会话列表相同，晚到或晚计费的请求计入它**发生**的时刻；这不是对账单。逐条核对时，用[用量导出](#get-apiv1customerusage-eventsexport--导出客户自己的已计费用量)带同一个日期区间与该行的 `project_id`、`conversation_id`。
- **`QUERY_TOO_BROAD`**：查询沿用会话列表的 2 秒执行预算，超过时 422 `QUERY_TOO_BROAD`，没有部分文件；缩短区间或选一个项目后重试。服务端记一条 `customer_usage_query_timeout` 日志（只带 `request_id` 与客户 id，不带参数值）。
- 错误码与用量导出相同，见下表；没有 404，也没有 403 `ACCOUNT_READ_ONLY`。

### 错误（用量导出、钱包流水导出与会话摘要导出相同）

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 422 | `VALIDATION_ERROR` | 查询参数违反上面的规则（包括缺 `from_date` 或 `to_date`，以及 `format` 不是 `csv` / `xlsx`） |
| 422 | `EXPORT_TOO_LARGE` | 超过 20 000 行 |
| 422 | `QUERY_TOO_BROAD` | 查询超过 2 秒执行预算 |
| 500 | `INTERNAL_ERROR` | 意外错误，**包括查询时数据库连接失败或中断**（与其他客户接口一致：查询时的连接错误不是 503），带 `request_id`；信封与通用 500 相同。钱包流水导出另有一种：客户的钱包缺失 |
| 503 | `EXPORT_BUSY` | 已有一个导出在生成或下载；响应头 `Retry-After: 5`，几秒后重试 |
| 503 | `DATABASE_NOT_CONFIGURED` | 服务端根本没有配置数据库 |

所有错误都是 JSON 信封，不是 CSV 或 xlsx；两种格式的错误码与时机完全相同。没有 404，也没有 403 `ACCOUNT_READ_ONLY`。

---

## 管理端客户管理

设计依据：设计闸门 #96 `APPROVED: design v3`，全文见 [design/AIH-TASK-006-admin-customers.md](design/AIH-TASK-006-admin-customers.md)（spec §56、§57、§124）。

下表的接口都在 `/api/v1/admin` 下，都要 ADMIN。编辑客户是 AIH-TASK-009 加的，改账户状态是
AIH-TASK-020 加的（见[管理端账户状态](#管理端账户状态)），关户检查与关户是 AIH-TASK-213 加的（见
[管理端关户](#管理端关户)），其余五个来自设计闸门 #96。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `POST /api/v1/admin/customers` | 201，客户详情 | 401 / 403 / 422 / 503 |
| `GET /api/v1/admin/customers` | 200，客户分页 | 401 / 403 / 422 / 503 |
| `GET /api/v1/admin/customers/{customer_id}` | 200，客户详情 | 401 / 403 / 404 / 503 |
| `PATCH /api/v1/admin/customers/{customer_id}` | 200，客户详情 | 401 / 403 / 404 / 422 / 503 |
| `POST /api/v1/admin/customers/{customer_id}/account-status` | 200，客户详情 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/customers/{customer_id}/closure-check` | 200，关户检查 | 401 / 403 / 404 / 500 / 503 |
| `POST /api/v1/admin/customers/{customer_id}/close` | 200，客户详情 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/customers/{customer_id}/internal-metering` | 200，客户详情 | 401 / 403 / 404 / 409 / 422 / 503 |
| `POST /api/v1/admin/customers/{customer_id}/projects` | 201，项目 | 401 / 403 / 404 / 409 / 422 / 503 |
| `GET /api/v1/admin/customers/{customer_id}/projects` | 200，项目分页 | 401 / 403 / 404 / 422 / 503 |

`{customer_id}` 是客户的 `id`（`public_id`）。本任务专有的错误码：

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | 路径里的客户不存在 |
| 409 | `ACCOUNT_CLOSED` | 客户已关户（`CLOSED`）时建项目、初始化内部计量（AIH-TASK-210，设计闸门 #707）。在锁住客户行之后判定，什么都不写（含审计）。编辑客户、查看照常 |

### 客户对象

**客户详情**（建客户与查单个客户的响应）：

```json
{
  "id": "3f0e6c1a-8d4b-4c6e-9a51-2b7f0d9c4e11",
  "company_name": "Acme Sdn Bhd",
  "contact_name": "Contact Person",
  "email": "ops@example.com",
  "phone": "+60 3-0000 0000",
  "billing_status": "SUSPENDED",
  "billing_mode": "PREPAID",
  "account_status": "ENABLED",
  "ai_service_enabled": false,
  "status_version": 0,
  "created_at": "2026-09-20T08:30:00",
  "updated_at": "2026-09-20T08:30:00",
  "wallet": { "currency": "MYR", "balance": "0.00000000", "version": 0 },
  "allowance_projects": []
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 客户的 `public_id` |
| `company_name` | 公司名 |
| `contact_name` / `phone` | 可为 `null` |
| `email` | 联系邮箱，不是登录账号，不要求唯一 |
| `billing_status` | 由余额驱动：`ACTIVE`（余额 > 0）或 `SUSPENDED`（余额 ≤ 0）。新客户余额为 0，所以是 `SUSPENDED` |
| `billing_mode` | 默认为 `PREPAID`；Acuven 自用租户可在首次使用前受控设为 `INTERNAL_METERED_ONLY` |
| `ai_service_enabled` | 按模式、余额、订阅额度和管理员账户状态计算的有效 AI 权限，客户级（项目维度按 `ENABLED` 代入）；内部模式免余额停用，但不免管理员禁用。**余额条件**是钱包为正、或内部计量、或**任一启用的项目已公布有订阅额度**（设计闸门 #952 v9 §2.4）：余额为 0 但有一个这样的项目时为 `true`。有额度也不免管理员停用：账户 `DISABLED`、`CLOSED`、`PENDING_ACTIVATION` 时仍为 `false`。只是显示口径：每个项目实际能不能调用按项目单独判定，没有额度的项目在余额 ≤ 0 时照样停用 |
| `allowance_projects` | **仅客户详情**。启用（`integration_status = ENABLED`）且未结束的订阅已公布「有额度」的项目，每项恰好 `project_id`（项目的 `public_id`）与 `name` 两个键，最早建的在前；没有就是 `[]`。没有订阅的客户恒为 `[]`，其余字段与以前相同。停用的项目、欠费或已结束的订阅、额度已用完并经扫描公布为无的都不在里面；公布最多晚约 60 秒（设计 §2.4）。只用于显示，不进任何出站事件，也不决定通知 |
| `account_status` | 管理员控制的账户生命周期，与 `billing_status` 互相独立：`PENDING_ACTIVATION`、`ENABLED`、`DISABLED`、`CLOSED` 之一。新客户与迁移前已有的客户都是 `ENABLED`；`ENABLED` / `DISABLED` 由账户状态接口产生（AIH-TASK-020），`CLOSED` 只由关户接口产生（AIH-TASK-213，见[管理端关户](#管理端关户)），`PENDING_ACTIVATION` 现在没有产生路径 |
| `status_version` | 计费状态、账户状态、计费模式或该客户任一项目的集成状态每真实跃迁一次 +1，各维共用、只增不减。新客户是 0 |
| `wallet.currency` | V1 只有 `MYR` |
| `wallet.balance` | 8 位小数的字符串 |
| `wallet.version` | 钱包的账本序号，新钱包是 0 |

**客户列表项**：客户详情去掉 `wallet` 与 `allowance_projects`。`ai_service_enabled` 同一口径，整页的额度一次查完，不逐个客户查。

响应里只有上面这些字段：不含内部自增 id、低余额阈值，也不含任何成本或毛利。

### 项目对象

```json
{
  "id": "9b1d7e0c-5a2f-4d8e-b6c3-0e4f1a2b3c4d",
  "name": "Chatbot",
  "description": null,
  "integration_status": "ENABLED",
  "status_webhook_configured": false,
  "created_at": "2026-09-20T08:31:00",
  "updated_at": "2026-09-20T08:31:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `description` | 可为 `null` |
| `integration_status` | `ENABLED` / `DISABLED`（AIH-TASK-050）。新项目与迁移前已有的项目都是 `ENABLED`；改它见[项目集成状态与状态 webhook 地址](#管理端项目集成状态与状态-webhook-地址) |
| `status_webhook_configured` | 布尔：项目是否设了状态 webhook 地址。⚠️ 项目对象里**没有地址本身**（路径里可能带集成方的令牌），完整地址只出现在 `…/status-webhook` 的 PUT 与 GET 响应里 |

### `POST /api/v1/admin/customers` —— 建客户

请求体：

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `company_name` | 是 | 去掉首尾空白后长度 1–255 |
| `email` | 是 | 合法邮箱，长度不超过 320 |
| `contact_name` | 否 | 不超过 255 |
| `phone` | 否 | 不超过 32 |

- 可选字段去掉首尾空白后是空串的，存成 `null`。
- 其他字段一律 422：请求体不能指定 `id`、`public_id`、`billing_status`、余额或任何内部 id。

成功：**201**，`data` 是客户详情。同一个事务里建好三样东西，要么全在、要么全不在：

- 客户：`billing_status = SUSPENDED`、`account_status = ENABLED`、`status_version = 0`；
- 一个 MYR 钱包：余额 `"0.00000000"`、版本 0；
- 一条 `CUSTOMER_CREATE` 审计。审计的 `after_state` 只有 `public_id`、`company_name`、
  `billing_status`、`wallet_currency`，不含 email、联系人、电话。

⚠️ **不幂等**：同一请求体提交两次得到两个客户，各有各的钱包（设计 §4 明确接受：没有财务效果，
管理员在列表里看得见）。

### `GET /api/v1/admin/customers` —— 客户列表

查询参数见[分页](#分页spec-108)。`data.items` 是客户列表项，**最新在前**。只读，不写审计。

### `GET /api/v1/admin/customers/{customer_id}` —— 客户详情

成功：**200**，`data` 是客户详情。客户不存在：404 `CUSTOMER_NOT_FOUND`。只读，不写审计。

### `POST /api/v1/admin/customers/{customer_id}/internal-metering` —— 初始化内部计量租户

仅 ADMIN 可调用；请求体为 `{"reason":"非空审计原因"}`。必须明确提供目标客户的 public ID，
不会根据邮箱或公司名自动判定。只有尚无集成凭据、用量事件及钱包流水且余额为零、**也从没有过订阅**
（任何项目、任何状态都算，含已 `ENDED` 的与月费为 0 的；设计闸门 #952 v9 §2.6）的租户可启用；
否则 409 `INTERNAL_METERING_NOT_ELIGIBLE`。订阅在锁住钱包与客户行之后查，所以与开通订阅同时提交时
只有一个成功：先开通的，本接口 409；先启用内部计量的，开通 409 `SUBSCRIPTION_NOT_ELIGIBLE`。成功后返回客户详情，模式为
`INTERNAL_METERED_ONLY`，`status_version` 加一并写审计。重复调用幂等；本接口不支持切回预付。
客户已关户（`CLOSED`）：409 `ACCOUNT_CLOSED`，什么都不写（AIH-TASK-210，设计闸门 #707）。在锁住钱包与
客户行之后判定，先于 `INTERNAL_METERING_NOT_ELIGIBLE`，也先于「已是内部计量」的幂等返回：已是
`INTERNAL_METERED_ONLY` 的已关户客户同样 409。判定顺序：404 → 409 `ACCOUNT_CLOSED` → 其他 409。
该模式的参考售价不计入收入、应收或钱包，详见
[内部计量模式设计](design/INTERNAL-METERED-ONLY-2026-10-08.md)。

### `PATCH /api/v1/admin/customers/{customer_id}` —— 编辑客户

部分更新：只改请求体里出现的字段，至少带一个。

| 字段 | 规则 |
| --- | --- |
| `company_name` | 去掉首尾空白后长度 1–255；不能是 `null` |
| `email` | 合法邮箱，长度不超过 320；不能是 `null` |
| `contact_name` | 不超过 255；`null` 或空白表示清空 |
| `phone` | 不超过 32；`null` 或空白表示清空 |

- 空请求体 `{}` 返回 422。
- 其他字段一律 422，包括 `billing_status`、`account_status`、`status_version`、`public_id`、`id`、
  `low_balance_threshold` 和余额。计费状态只随余额变化；账户状态只走
  [`POST …/account-status`](#管理端账户状态)；低余额阈值走
  [`PUT …/low-balance-threshold`](#管理端低余额阈值)；调账不走这个接口。
- 客户不存在：404 `CUSTOMER_NOT_FOUND`，什么都不写。

成功：**200**，`data` 是改后的客户详情。钱包只读不写。客户行与一条 `CUSTOMER_UPDATE`
审计同一事务提交，要么都在，要么都不在：

- 审计的 `before_state` 是 `public_id`、`company_name`（改前）；
- `after_state` 是 `public_id`、`company_name`（改后）和 `changed_fields`（实际改动的字段名，按
  `company_name`、`contact_name`、`email`、`phone` 排序）；
- email、联系人、电话的**值**不进审计，改前改后都不进，只在 `changed_fields` 里留字段名（REQ-PRIV-001）。

所有字段都与现有值相同时，返回 200 和当前详情，不写库：不写审计，`updated_at` 也不变。
并发编辑按最后写入为准；客户行在事务内加锁，每条审计的前后状态对应它自己那一次改动。

### `POST /api/v1/admin/customers/{customer_id}/projects` —— 建项目

请求体：

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `name` | 是 | 去掉首尾空白后长度 1–255 |
| `description` | 否 | 不超过 1000；空白存成 `null` |

- 其他字段一律 422。项目归属只来自路径里的客户，请求体里的 `tenant_id` / `customer_id` 之类被拒。
- 客户不存在：404 `CUSTOMER_NOT_FOUND`，什么都不写。
- 客户已关户（`CLOSED`）：409 `ACCOUNT_CLOSED`，项目、投递行与审计都不写（AIH-TASK-210，设计闸门 #707）。
  客户行在事务内加锁（`FOR UPDATE`）之后判定：与关户串行，关户先提交时这里等锁后读到 `CLOSED` 而拒绝。
  判定顺序：422（请求校验）→ 404 → 409。

成功：**201**，`data` 是项目。项目与一条 `PROJECT_CREATE` 审计同一事务提交；审计的
`after_state` 是 `public_id`、`name` 与所属客户的 `tenant_public_id`。同样不幂等。

### `GET /api/v1/admin/customers/{customer_id}/projects` —— 项目列表

查询参数见[分页](#分页spec-108)。`data.items` 是这个客户的项目，**最早在前**；别的客户的项目不会出现。
客户不存在：404 `CUSTOMER_NOT_FOUND`。只读，不写审计。

### 不在本批接口里

删除客户与项目（财务记录永久保留）。关户（`→ CLOSED`）见[管理端关户](#管理端关户)。
低余额阈值见[下一节](#管理端低余额阈值)；账户状态、管理员调账、API 凭据、项目集成状态与状态 webhook
地址见后面几节。

---

## 管理端低余额阈值

设计依据：设计闸门 #433 `APPROVED: design v2`，全文见 [design/AIH-TASK-109-low-balance-threshold.md](design/AIH-TASK-109-low-balance-threshold.md)（spec §48、§56、§7 第 11 条）。实现登记为 AIH-TASK-109。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/customers/{customer_id}/low-balance-threshold` | 200，阈值对象 | 401 / 403 / 404 / 503 |
| `PUT /api/v1/admin/customers/{customer_id}/low-balance-threshold` | 200，阈值对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |

两个接口都只有 ADMIN 能调；客户只来自路径里的 `{customer_id}`（`public_id`）。客户不存在：404
`CUSTOMER_NOT_FOUND`，什么都不写。计费模式（含 `INTERNAL_METERED_ONLY`）与账户状态 `DISABLED` 都不拦；
客户已关户（`CLOSED`）时 PUT 是 409 `ACCOUNT_CLOSED`（见下），GET 照常。客户自己只读，门户没有修改入口。

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 409 | `ACCOUNT_CLOSED` | 客户已关户时 PUT（设置或清除，含与现值相同）。AIH-TASK-210，设计闸门 #707 |

### 阈值对象

`data` 恰好一个键：

```json
{ "low_balance_threshold": "50.00000000" }
```

| 字段 | 说明 |
| --- | --- |
| `low_balance_threshold` | 恰好 8 位小数的字符串；未设置（不提醒）为 `null`。新客户与现有客户默认都是 `null` |

### `GET …/low-balance-threshold` —— 读取

成功：**200**，`data` 是阈值对象。只读，不加锁，不写审计。

### `PUT …/low-balance-threshold` —— 设置或清除

请求体 `{"low_balance_threshold": "50.00"}`，或 `{"low_balance_threshold": null}` 表示清除。

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `low_balance_threshold` | 是（可为 `null`） | JSON 字符串，匹配 `[0-9]{1,12}(\.[0-9]{1,2})?`（整数最多 12 位、小数最多 2 位），且大于 0；或显式 `null` |

- 键缺失、JSON 数字、负数、`"0"` / `"0.00"`、超过 2 位小数、超过 12 位整数、空串、前后带空白、`"5."`、
  `".5"`、全角数字：一律 422 `VALIDATION_ERROR`，文案只列字段名、不回显值。不舍入，超出直接 422。
- 不收 0：余额 ≤ 0 已经是 `SUSPENDED`；不想提醒用 `null`。
- 其他字段一律 422：请求体不能带 `tenant_id`、`customer_id` 之类。
- 不要求 `reason`：前后值都进审计。
- 客户已关户（`CLOSED`）：409 `ACCOUNT_CLOSED`，不写库、不写审计。在锁住客户行之后、与现值比较之前判定，
  所以**与现值相同（含两边都是 `null`）也是 409**，不是下面的「同值不写」200。判定顺序：422 → 404 → 409。

成功：**200**，`data` 是改后的阈值对象。客户行在事务内加锁（只锁客户行，不锁钱包），与现值比较：

- **真实改动**：阈值与 `updated_at` 的 UPDATE 和一条 `TENANT_LOW_BALANCE_THRESHOLD_SET` 审计同一事务提交，
  要么都在、要么都不在（审计写入失败时 500 带 `request_id`，阈值不变）。审计 `entity_type = tenant`、
  `entity_id` 为客户 `public_id`，带 IP 与 UA；`before_state` / `after_state` 都恰好是
  `{"public_id": …, "low_balance_threshold": "50.00000000" 或 null}`。
- **同值不写**：与现值相同（含 `"50"` 与 `"50.00"`、两边都是 `null`）时返回 200 与当前值，不写库、不写审计，
  `updated_at` 不变。PUT 是设置语义，重放天然幂等，没有幂等键。

不改余额、不写账本、不写 `domain_outbox`、不动 `status_version`（阈值不在状态快照里，不发状态 webhook）。

### 低余额事件

- **不补发**：把阈值调到当前余额之上（例如余额 30、阈值改成 50）**不**写 `tenant.low_balance`。这个事件只由
  记账跨越触发：某一笔记账把余额从阈值之上（`>`）压到阈值及以下（`≤`）时写恰好一条；余额回到阈值之上后，
  下一次跌破再写一条（重新武装）。
- **只对 `PREPAID` 客户**：`INTERNAL_METERED_ONLY` 客户无论阈值如何都不写这个事件（管理员调账照样记账，但不触发）。
- 事件由通知投递处理（设计闸门 #471 v7，AIH-TASK-126）：周期恢复扫到后转成一条门户通知 `LOW_BALANCE`
  并把这一行结算为 `SENT`（payload 保留）；超过 10 分钟仍 `PENDING` 计入告警的 `outbox_backlog`。

### 与记账的先后关系

记账（`post_transaction`）按钱包 → 客户行的顺序加锁，在客户行锁内读阈值与计费模式；设置只锁客户行，二者串行、
不成环。设置先拿到锁：记账等它提交，按新值判定；记账先拿到锁：设置等记账提交，那一笔按旧值判定。提交即生效，
没有生效时间，已提交的记账不回溯。同一客户的两次设置按锁顺序串行，最后提交的为准，每条审计的前后值对应它
自己那一次改动。锁等待超时或死锁：500 `INTERNAL_ERROR` 带 `request_id`，整体回滚，管理员重新提交即可。

---

## 管理端账户状态

设计依据：设计闸门 #136 `APPROVED: design v2`，全文见 [design/AIH-TASK-020-tenant-account-status.md](design/AIH-TASK-020-tenant-account-status.md)（spec §24、§25、§56、§66、§112.1）。实现登记为 AIH-TASK-020。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `POST /api/v1/admin/customers/{customer_id}/account-status` | 200，客户详情 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |

只有 ADMIN 能调。`{customer_id}` 是客户的 `id`（`public_id`）。账户状态是管理员控制的那一维，
独立于由余额驱动的计费状态：改账户状态不改计费状态，记账也不改账户状态。本接口专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | 路径里的客户不存在 | 否 |
| 409 | `ACCOUNT_STATUS_TRANSITION_INVALID` | 跃迁表里没有这一格：从 `CLOSED` 出去（终态） | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误（含与记账争租户行锁超时）；整个事务回滚 | 否 |

### 请求体

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `account_status` | 是 | `ENABLED` 或 `DISABLED`，大小写敏感。`PENDING_ACTIVATION` 与 `CLOSED` 不能作为目标（422）；`CLOSED` 只由[关户接口](#管理端关户)产生 |
| `reason` | 是 | 去掉首尾空白后长度 1–255。存的是去掉首尾空白后的值 |

- 其他字段一律 422，包括 `status_version`、`billing_status`、余额、`tenant_id`、`customer_id` 与
  任何 id：客户只来自路径。
- ⚠️ **原因只写业务说明，不写客户的联系人、电话、邮箱等个人数据。**原因只进审计（永久保留），
  不进出站事件、不进应用日志。

### 跃迁表

| 当前状态 | 目标 | 结果 |
| --- | --- | --- |
| `PENDING_ACTIVATION` | `ENABLED` / `DISABLED` | 跃迁 |
| `ENABLED` | `DISABLED` | 跃迁 |
| `DISABLED` | `ENABLED` | 跃迁 |
| `CLOSED` | 任何目标 | 409 `ACCOUNT_STATUS_TRANSITION_INVALID` |
| 任何状态 | 与当前相同 | 200，不写 |

现在没有任何路径会产生 `PENDING_ACTIVATION`（V1 没有自助注册）；`CLOSED` 只由
[`POST …/close`](#管理端关户) 从 `DISABLED` 产生，本接口产生不了它。表按全部取值写全，保证本接口不会把已关的户重开。

### 语义

- **跃迁**：200，`data` 是改后的客户详情。同一个事务里：客户行锁内改 `account_status`、
  `status_version` +1、`updated_at`；一条 `TENANT_ACCOUNT_STATUS_CHANGED` 审计；一条
  `tenant.account_status_changed` 出站事件。任何一步失败（包括提交失败）整体回滚，状态与版本不变。
- **目标等于当前状态**：200，返回当前详情，什么都不写（不写审计、不加版本、不写事件，
  `updated_at` 也不变）。所以超时重发是安全的；原因不同的重发按同一目标处理，保留第一次的审计。
- 只锁客户（租户）行，不读也不改钱包。与记账并发时两者在租户行锁上串行，`status_version`
  严格递增、不重复。
- 审计：操作者是调用的管理员（带 ip 与 user agent），`entity_type = tenant`、`entity_id` 是客户的
  `public_id`；`before_state` / `after_state` 只有 `account_status` 与 `status_version`；`reason`
  是请求里的原因。
- 出站事件：`aggregate_type = tenant`、`aggregate_id` 是客户的 `public_id`，状态 `PENDING`
  （现在没有处理器，持久等待；以后由状态 webhook 投递合成有效状态）。payload 只有下面五项，
  **没有原因**：

```json
{
  "account_status": "DISABLED",
  "previous_account_status": "ENABLED",
  "billing_status": "SUSPENDED",
  "status_version": 1,
  "changed_at": "2026-09-28T08:30:00"
}
```

`billing_status` 是跃迁那一刻的计费状态；`changed_at` 与客户的 `updated_at` 相同（UTC，截到整秒）。

不在本接口里：关户（`→ CLOSED`，只由关户接口产生，见[管理端关户](#管理端关户)）、有效状态（`ALLOW_AI` /
`BLOCK_AI`）与 `reason_code`、项目的 `integration_status`。各状态下摄取、充值、客户登录的行为
是对以后功能的契约，记在 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-020 一节。

---

## 管理端关户

设计依据：设计闸门 #707 `APPROVED: design v4`，全文见 [design/AIH-TASK-209-account-closure.md](design/AIH-TASK-209-account-closure.md) §2「接口」（spec §112.1）。实现登记为 AIH-TASK-213。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/customers/{customer_id}/closure-check` | 200，关户检查 | 401 / 403 / 404 / 500 / 503 |
| `POST /api/v1/admin/customers/{customer_id}/close` | 200，客户详情 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |

两个接口都只有 ADMIN 能调（登录必过 2FA）；客户只来自路径里的 `{customer_id}`（`public_id`）。关户把账户从
`DISABLED` 置为终态 `CLOSED`；`CLOSED` **只由本节的 `POST …/close` 产生**，[账户状态接口](#管理端账户状态)不变
（`CLOSED` 作目标 422，从 `CLOSED` 出发 409），没有任何接口能离开 `CLOSED`（不能重开）。操作顺序（停用 →
等用量与支付到终态 → 吊销凭据 → 余额清零 → 关户）见 runbook「关户」一节。

### `GET …/closure-check` —— 关户检查

成功：**200**，`data` 是关户检查对象。只读：不加锁、不写库、不写审计。

```json
{
  "account_status": "DISABLED",
  "balance": "0.00000000",
  "unresolved_usage_events": 0,
  "unresolved_ai_usage": 0,
  "unresolved_payments": 1,
  "unresolved_payment_events": 0,
  "payment_events_truncated": false,
  "open_subscriptions": 0,
  "blockers": ["ACCOUNT_CLOSURE_PAYMENTS_PENDING"]
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `account_status` | string | 当前账户状态 |
| `balance` | string | 钱包余额，恰好 8 位小数的定点字符串（与客户详情的 `wallet.balance` 同一写法） |
| `unresolved_usage_events` | int | 状态不是 `PROCESSED` / `FAILED_FINAL` 的用量事件数 |
| `unresolved_ai_usage` | int | AI 模块用量 outbox 里该客户 `PENDING` / `SENDING` / `HELD` 的行数 |
| `unresolved_payments` | int | `PENDING`、`REVIEW_REQUIRED`，或创建不满 7 天的 `EXPIRED` 支付数 |
| `unresolved_payment_events` | int | 归属该客户支付的 `RECEIVED` / `PROCESSING` / `RETRY` 网关事件数 |
| `payment_events_truncated` | bool | 网关事件的扫描到了上限（可能还有更多）；此时该类别按未结处理 |
| `open_subscriptions` | int | 该客户各项目未结束（`ACTIVE`、`PAST_DUE`）的订阅数；`ENDED` 的不算（设计闸门 #952 v9 §2.6） |
| `blockers` | string[] | 此刻关户会被拒绝的全部原因码，顺序同 `POST …/close` 的判定顺序：账户不是 `DISABLED` 时首项 `ACCOUNT_STATUS_TRANSITION_INVALID`；余额不为 0 时 `ACCOUNT_CLOSURE_BALANCE_NOT_ZERO`；之后按用量事件、AI 用量、支付、网关事件、订阅的顺序给出非零类别的码（网关事件截断时即使计数为 0 也给出）。`CLOSED` 时为空数组 |

响应里只有上面这些字段：没有成本、毛利或个人数据。⚠️ **`blockers` 为空不保证随后的 `POST …/close`
成功**：两次请求之间可能有新的用量或支付事件落库，关户在锁内重新判定。

错误：404 `CUSTOMER_NOT_FOUND`（客户不存在）；500 `INTERNAL_ERROR`（客户没有钱包，属于数据缺陷）。

### `POST …/close` —— 关户

请求体 `{"reason": "Closure ticket CL-0001"}`：

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `reason` | 是 | 去掉首尾空白后长度 1–255。存的是去掉首尾空白后的值 |

- 其他字段一律 422，包括 `account_status`、`status_version`、余额与任何 id：客户只来自路径，目标永远是 `CLOSED`。
- ⚠️ **原因只写业务说明（例如关户工单号），不写个人数据。**原因只进审计，不进出站事件、不进应用日志。
- 管理端前端另要求输入客户名才能确认；服务端不校验客户名。

成功：**200**，`data` 是关户后的客户详情。同一个事务里（锁钱包 → 锁客户行之后判定）：`account_status = CLOSED`、
`status_version` +1、`updated_at`；一条 `TENANT_ACCOUNT_STATUS_CHANGED` 审计（`before_state` / `after_state` 只有
`account_status` 与 `status_version`，`reason` 是请求里的原因）；一条 `tenant.account_status_changed` 出站事件
（payload 同[管理端账户状态](#管理端账户状态)，`account_status` 为 `CLOSED`）；该客户各项目的状态投递被重排，
集成方随后收到 `BLOCK_AI` / `ACCOUNT_CLOSED`。不写钱包。任何一步失败整体回滚，账户仍是 `DISABLED`。

**已是 `CLOSED`：200，返回当前详情，什么都不写**（不写审计、不加版本、不写事件）。所以超时重发是安全的；
原因不同的重发不写，审计只有第一次的。没有幂等键。

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 422 | `VALIDATION_ERROR` | 原因缺失、为空白或超长；多余字段 | 否 |
| 404 | `CUSTOMER_NOT_FOUND` | 客户不存在 | 否 |
| 409 | `ACCOUNT_STATUS_TRANSITION_INVALID` | 账户不是 `DISABLED`（也不是 `CLOSED`）：先停用 | 否 |
| 409 | `ACCOUNT_CLOSURE_BALANCE_NOT_ZERO` | 余额不恰好为 0 | 否 |
| 409 | `ACCOUNT_CLOSURE_USAGE_PENDING` | 有未结用量事件 | 否 |
| 409 | `ACCOUNT_CLOSURE_AI_USAGE_PENDING` | AI 模块 outbox 有该客户的 `PENDING` / `SENDING` / `HELD` 行 | 否 |
| 409 | `ACCOUNT_CLOSURE_PAYMENTS_PENDING` | 有 `PENDING`、`REVIEW_REQUIRED` 或 7 天内创建的 `EXPIRED` 支付 | 否 |
| 409 | `ACCOUNT_CLOSURE_PAYMENT_EVENTS_PENDING` | 有归属该客户的 `RECEIVED` / `PROCESSING` / `RETRY` 网关事件，或扫描到了上限 | 否 |
| 409 | `ACCOUNT_CLOSURE_SUBSCRIPTION_OPEN` | 还有未结束（`ACTIVE`、`PAST_DUE`）的订阅：先取消并等它 `ENDED` | 否 |
| 500 | `INTERNAL_ERROR` | 客户没有钱包（数据缺陷）或数据库错误（含锁等待超时、死锁）；整个事务回滚 | 否 |

**判定顺序**：422（请求校验）→ 404 → 已是 `CLOSED` 直接 200 → `ACCOUNT_STATUS_TRANSITION_INVALID` → 余额 →
四类未结 → 未结束的订阅（按上表顺序）。同时不满足多条时只报第一条；要一次看全部，用 `closure-check`。409 的消息是固定英文句子，
不带计数与金额。

### 关户之后

账户 `CLOSED` 后，下列写接口返回 **409 `ACCOUNT_CLOSED`**、什么都不写（含审计）：

| 接口 | 见 |
| --- | --- |
| 建项目 `POST …/customers/{customer_id}/projects` | [管理端客户管理](#管理端客户管理) |
| 初始化内部计量 `POST …/internal-metering` | [管理端客户管理](#管理端客户管理) |
| 设置或清除低余额阈值 `PUT …/low-balance-threshold`（含与现值相同） | [管理端低余额阈值](#管理端低余额阈值) |
| 手工调账 `POST …/wallet/adjustments`（关户前已记过的同一幂等键重发仍 200 `replayed`） | [管理端手工调账](#管理端手工调账) |
| 建集成凭据、轮换集成凭据 | [管理端集成 API 凭据](#管理端集成-api-凭据) |
| 签发与启用出站 webhook 签名密钥（含已 `ACTIVE` 的启用） | [管理端出站 webhook 签名密钥](#管理端出站-webhook-签名密钥) |
| 签发 AI 客户端密钥 `POST …/ai-access/client-keys` | [管理端 AI 密钥](#管理端-ai-密钥) |
| 改项目集成状态、设置状态 webhook 地址（清除不受限） | [管理端项目集成状态与状态 webhook 地址](#管理端项目集成状态与状态-webhook-地址) |
| 门户账号的开通、重发邀请与启用；客户接受邀请 | [管理端门户账号](#管理端门户账号)、[客户门户认证](#客户门户认证) |

照常允许：查看、编辑客户资料、吊销集成凭据、吊销 AI 客户端密钥、退役签名密钥、清除状态 webhook 地址、
停用门户账号。客户门户只读（写接口 403 `ACCOUNT_READ_ONLY`）。关户后到达的用量计费为 `FAILED_FINAL` /
`ACCOUNT_CLOSED`、迟到到账进复核 `TENANT_CLOSED`，都不入账；关户当月照常出最后一份对账单，之后不再生成。

---

## 管理端门户账号

设计依据：设计闸门 #368 `APPROVED: design v12`，全文见 [design/AIH-TASK-089-customer-portal-auth.md](design/AIH-TASK-089-customer-portal-auth.md)（§2「API」管理端、「管理员重置客户 2FA」、「邀请邮件与重置的隔离」，§4、§6；spec §52、§53）。实现登记为 AIH-TASK-094。

一个客户至多一个门户账号（spec §52）。六个接口都在 `/api/v1/admin/customers/{customer_id}/portal-account` 下，
都要 ADMIN（每个处理函数的第一条语句是 `require_admin`）；`{customer_id}` 是客户的 `id`（`public_id`）。
运维做法（开通、重发、重置 2FA 前的身份核实）见 [runbook.md「客户门户账号」](runbook.md#客户门户账号)。

| 方法与路径后缀 | 请求体 | 成功 | 专有错误 |
| --- | --- | --- | --- |
| `GET` | — | 200，门户账号 | 404 `CUSTOMER_NOT_FOUND` / `PORTAL_ACCOUNT_NOT_FOUND` |
| `POST` | `{email}` | 201，门户账号 | 409 `PORTAL_ACCOUNT_EXISTS` / `EMAIL_IN_USE` / `ACCOUNT_CLOSED`；422 邮箱格式 |
| `POST /resend-invitation` | `{email?}`，可省略 | 200，门户账号 | 409 `PORTAL_ACCOUNT_NOT_INVITED` / `EMAIL_IN_USE` / `ACCOUNT_CLOSED` |
| `POST /disable` | — | 200，门户账号 | 409 `PORTAL_ACCOUNT_ALREADY_DISABLED` |
| `POST /enable` | — | 200，门户账号 | 409 `PORTAL_ACCOUNT_NOT_DISABLED` / `ACCOUNT_CLOSED` |
| `POST /reset-2fa` | `{reason}` | 200，门户账号（`two_factor_enabled` 为 `false`） | 409 `PORTAL_2FA_NOT_ENABLED`；422 原因为空或过长 |

六个接口另外都可能返回 401 / 403（不是 ADMIN）、404 `CUSTOMER_NOT_FOUND`（客户不存在），除开通外都可能返回
404 `PORTAL_ACCOUNT_NOT_FOUND`（还没开通），以及 500 / 503。

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `PORTAL_ACCOUNT_NOT_FOUND` | 客户存在，但还没有门户账号 | 否 |
| 409 | `PORTAL_ACCOUNT_EXISTS` | 开通时该客户已有门户账号。响应里不带邮箱，前端据此刷新 GET | 否 |
| 409 | `EMAIL_IN_USE` | 开通或重发改邮箱时，这个地址已被任何用户（包括 ADMIN）占用；按归一后的地址比较 | 否 |
| 409 | `ACCOUNT_CLOSED` | 客户已关户时开通、重发、启用 | 否 |
| 409 | `PORTAL_ACCOUNT_NOT_INVITED` | 重发时账号不在 `INVITED` | 否 |
| 409 | `PORTAL_ACCOUNT_ALREADY_DISABLED` | 停用一个已停用的账号 | 否 |
| 409 | `PORTAL_ACCOUNT_NOT_DISABLED` | 启用一个不在 `DISABLED` 的账号 | 否 |
| 409 | `PORTAL_2FA_NOT_ENABLED` | 重置 2FA 时，账号既没有已确认的 2FA，也没有待确认的注册 | 否 |

### 门户账号对象

六个接口成功时的 `data` 都是这个对象，恰好七个键：

```json
{
  "email": "portal@example.com",
  "status": "INVITED",
  "invited_at": "2026-10-23T08:00:00",
  "invitation_expires_at": "2026-10-26T08:00:00",
  "activated_at": null,
  "last_login_at": null,
  "two_factor_enabled": false
}
```

| 字段 | 说明 |
| --- | --- |
| `email` | 登录邮箱，已归一（去首尾空白、转小写）。与客户对象的联系邮箱是两回事，可以不同 |
| `status` | `INVITED`（已开通、尚未接受邀请）、`ACTIVE`、`DISABLED` 之一 |
| `invited_at` | 最近一次邀请的签发时刻；从未发过邀请时为 `null` |
| `invitation_expires_at` | 账号是 `INVITED` 且最近一次邀请未用、未过期时，为它的到期时刻；否则为 `null`（已接受、已停用、重新启用后旧邀请已作废、已过期，都是 `null`，表示需要重发） |
| `activated_at` | 客户第一次接受邀请的时刻；从未接受时为 `null` |
| `last_login_at` | 最近一次登录的时刻；可为 `null` |
| `two_factor_enabled` | 是否有已确认的 2FA；只有待确认的注册时为 `false` |

没有内部用户 id、`tenant_id`、哈希、锁定信息。时间都是不带时区的 UTC。

### 开通与重发

开通：

```json
{ "email": "portal@example.com" }
```

- 同一事务里建出 `INVITED` 的 CUSTOMER 用户（不可用的随机密码，凭密码登录不了）、一张邀请令牌（有效期由
  `BILLING_CUSTOMER_INVITATION_TTL_SECONDS` 决定，默认 72 小时）、一行 `PORTAL_INVITATION_REQUESTED` 出站事件与
  `PORTAL_ACCOUNT_CREATED` 审计。提交之后立即触发投递；触发失败不影响响应，周期恢复会补投。
- 邮箱先去首尾空白再校验格式（422），存之前转小写。不接受其他字段（422），客户只来自路径。
- 开通不是幂等的：第二次得到 409 `PORTAL_ACCOUNT_EXISTS`。

重发（只在 `INVITED` 时）：

```json
{ "email": "corrected@example.com" }
```

- 请求体可以省略，也可以是 `{}` 或 `{"email": null}`：都表示不改邮箱。给了邮箱、归一后与当前相同，同样不算改。
- 作废该账号全部未用的邀请令牌（旧链接立即失效），签发新令牌、写出站事件与 `PORTAL_INVITATION_RESENT` 审计，
  立即触发投递。
- 改邮箱时新地址被任何用户占用得到 409 `EMAIL_IN_USE`，什么都不写。

### 邀请邮件

- 链接是 `{BILLING_FRONTEND_BASE_URL}/accept-invitation?token=…`，前端的接受页匿名可达（不在登录守卫之内），
  提交到 [`POST /api/v1/auth/invitation/accept`](#post-apiv1authinvitationaccept--接受邀请)。路径与参数名由前端
  `routes/paths.ts` 登记，`tests/backend/test_invitation_link.py` 机械比对。
- 正文写明到期时刻：马来西亚时间（UTC+8）精确到分钟，括号附 UTC。只用出站事件 payload 里的 `expires_at`（与令牌行
  同一个值），不读当前配置、不写相对时长，所以重试或改了有效期配置之后，信里的时刻仍与令牌一致。正文另提示查垃圾箱。
- `BILLING_FRONTEND_BASE_URL` 为空时与重置邮件同样处理：不发一封带半截链接的信，按普通失败重试。
- 出站事件 payload 是 `{to, token, expires_at}`，含令牌原文；投递成功或进死信时置空。
- 邀请令牌与重置令牌互相用不了；`INVITED` 的客户点「忘记密码」得到同一个 200、不发信，没收到邀请由管理员重发。

### 停用与启用

- 停用（`INVITED` / `ACTIVE` → `DISABLED`）：吊销全部刷新令牌，作废全部未用的邀请与重置令牌，使之前签发的全部
  访问令牌与 pending 令牌永久失效（重新启用也不会复活），写 `PORTAL_ACCOUNT_DISABLED` 审计。客户已关户时也允许停用。
- 启用（`DISABLED` →）：从未接受过邀请的回到 `INVITED`，接受过的回到 `ACTIVE`；写 `PORTAL_ACCOUNT_ENABLED` 审计。
  **不自动重发邀请**：停用时旧邀请已作废，需要时再调重发。客户已关户时 409 `ACCOUNT_CLOSED`。
- 停用与客户的忘记密码按同一用户行排队：停用一旦提交，该账号不会再有可用的重置令牌。

### 重置 2FA

```json
{ "reason": "Lost phone; identity confirmed by a call-back to the registered number." }
```

- ⚠️ **调用前必须在线下核实对方确实是该客户**（runbook「客户门户账号」）。原因必填，去掉首尾空白后 1–255 个
  字符（与改账户状态同一条规则），存的是去掉首尾空白后的值；为空或超过 255 个字符 422，什么都不写。
- 删除该账号的 2FA（已确认或待确认）与全部恢复码，使该账号全部会话失效，写 `PORTAL_2FA_RESET` 审计（带原因）。
  账号状态不变，不发通知邮件。客户之后用密码登录，可以重新开启 2FA。

### 审计

`entity_type = users`、`entity_id` 是门户用户的内部 id（审计查询接口按既有规则把它显示为邮箱，只对 ADMIN 可见）。
`after_state` 只放 `tenant_public_id` 与 `status`，重发另加 `email_changed`，重置 2FA 只放 `tenant_public_id`；
**不放邮箱值**（REQ-PRIV-001）。⚠️ 原因只写业务说明，不写客户的联系人、电话、邮箱等个人数据。

---

## 管理端手工调账

设计依据：设计闸门 #111 `APPROVED: design v1`，全文见 [design/AIH-TASK-010-admin-wallet-adjustment.md](design/AIH-TASK-010-admin-wallet-adjustment.md)（spec §8、§60、§124）。实现登记为 AIH-TASK-011。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `POST /api/v1/admin/customers/{customer_id}/wallet/adjustments` | 201 首次 / 200 重放，调账对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |

只有 ADMIN 能调。`{customer_id}` 是客户的 `id`（`public_id`）。本接口专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | 路径里的客户不存在 | 否 |
| 409 | `ADJUSTMENT_CONFLICT` | 这个幂等键已经记过，但客户、类型或金额不同 | 否 |
| 409 | `ACCOUNT_CLOSED` | 客户已关户（AIH-TASK-209，设计闸门 #707）。在记账的租户行锁内判定，什么都不写；关户前已记过的同一幂等键重发仍返回原结果（200、`replayed: true`） | 否 |
| 422 | `BALANCE_OUT_OF_RANGE` | 这一笔之后余额超出 `DECIMAL(20,8)`（整数部分超过 12 位） | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误，包括客户没有钱包（数据不一致）；整个事务回滚 | 否 |

### 请求体

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `transaction_type` | 是 | `ADJUSTMENT_CREDIT`、`BONUS`（贷方），`ADJUSTMENT_DEBIT`、`REFUND_ADJUSTMENT`（借方）之一。`TOPUP`、`AI_USAGE`、`SYSTEM_CORRECTION`、rebill 等其他类型 422 |
| `amount` | 是 | **JSON 字符串**，带符号，就是记进账本的那个数。格式：可选的 `-`，1–12 位整数，可选的 `.` 加 1–8 位小数。不能是 0（`"-0.00000000"` 也算 0）。贷方类型必须为正、借方类型必须为负 |
| `reason` | 是 | 去掉首尾空白后长度 1–255。存的是去掉首尾空白后的值 |
| `idempotency_key` | 是 | 小写 uuid（36 字符，带连字符）。前端每次打开调账表单时生成一个，超时重发时带同一个 |

- `amount` 是 JSON 数字、带指数（`"1e2"`）、带 `+`、超过 8 位小数时一律 422，**不舍入**。
- 请求体不能带 `customer_id`、`tenant_id`、`created_by`、`balance`、`metadata` 或任何 id：
  客户只来自路径，操作者只来自令牌。
- ⚠️ **原因只写业务说明，不写客户的联系人、电话、邮箱等个人数据。**原因进账本与审计，两者都
  永久保留、不能删除或改写；它不进应用日志。
- 撤销调账就是再记一笔反向调账，用新的幂等键。账本只追加，旧行不能改。

### 调账对象

```json
{
  "id": "5e2a9d4c-1b3f-4a6e-8c7d-9f0e1a2b3c4d",
  "customer_id": "3f0e6c1a-8d4b-4c6e-9a51-2b7f0d9c4e11",
  "transaction_type": "ADJUSTMENT_CREDIT",
  "amount": "20.00000000",
  "balance_before": "-5.00000000",
  "balance_after": "15.00000000",
  "wallet_sequence": 4,
  "reason": "Goodwill credit for outage 2026-09-20",
  "idempotency_key": "00000000-0000-4000-8000-000000000000",
  "created_at": "2026-09-23T08:30:00",
  "replayed": false,
  "billing_status": "ACTIVE",
  "status_version": 3
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 账本行的 `public_id` |
| `customer_id` | 客户的 `public_id` |
| `amount` / `balance_before` / `balance_after` | 8 位小数的字符串 |
| `wallet_sequence` | 这一笔在钱包账本里的序号，从 1 起 |
| `reason` | 库里存的原因 |
| `idempotency_key` | 库里存的幂等键 |
| `replayed` | `true` 表示这次是重放：没有新的入账，返回的是第一次那一行 |
| `billing_status` / `status_version` | **提交时**客户的计费状态与版本 |

`id` 到 `created_at` 取自账本行，重放时与第一次逐字相同；`billing_status` / `status_version`
是当时的值，中间有别的记账时可能与第一次不同。响应里没有内部自增 id、`created_by`、
`metadata`、低余额阈值，也没有任何成本或毛利。

### 语义

- **首次**：201。同一个事务里写一行账本（来源 `ADMIN_ADJUSTMENT`，`created_by` 为调用的管理员）
  和一条 `WALLET_ADJUSTMENT_POSTED` 审计（操作者、前后余额、原因、ip、user agent）。
- **跨零**：这一笔让余额从 ≤ 0 变成 > 0，或反过来时，同一事务里还有：计费状态跃迁、
  `status_version` +1、一条 `TENANT_BILLING_STATUS_CHANGED` 审计（操作者是系统，不带 ip 与
  user agent）、一条 `tenant.billing_status_changed` 出站事件。余额正好为 0 也是 `SUSPENDED`。
- **重放**：同一个幂等键、同一个客户、同一个类型与金额：200、`replayed: true`，什么都不写。
  原因不同也按重放处理，返回的 `reason` 是第一次存下的那一份。
- **冲突**：同一个幂等键配了别的客户、类型或金额：409 `ADJUSTMENT_CONFLICT`，什么都不写，
  响应里没有第一次那一笔的任何字段。
- 任何一步失败（包括提交失败）整个事务回滚，账本、审计、计费状态、出站事件都不留下。
  带同一个幂等键重发即可：若其实已经提交，重发走重放。

---

## 管理端钱包流水

设计依据：设计闸门 #351 `APPROVED: design v2`，全文见 [design/AIH-TASK-083-wallet-ledger-view.md](design/AIH-TASK-083-wallet-ledger-view.md)（spec §60、§78、§108）。实现登记为 AIH-TASK-084。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/customers/{customer_id}/wallet/transactions` | 200，一页账本行 | 401 / 403 / 404 / 422 / 500 / 503 |

只有 ADMIN 能调。`{customer_id}` 是客户的 `id`（`public_id`），租户只来自路径。只读：不写账本、不动余额、不写审计。

### 查询参数

| 参数 | 规则 |
| --- | --- |
| `page_size` | 1–100，默认 20；超出 422（与「分页」同一范围） |
| `before_sequence` | 可选，整数 1 – 9 223 372 036 854 775 807；只返回 `wallet_sequence < before_sequence` 的行。省略 = 从最新一行开始。超出 422 |
| `reference_type` | 可选，`USAGE_EVENT` / `PAYMENT` / `ADMIN_ADJUSTMENT` / `REBILL` / `SYSTEM` 之一，大小写敏感；其余 422 |

未知查询参数不报错（与其他列表接口一致）。参数由框架在鉴权**之前**校验，所以没带令牌、参数又不合法的请求拿到 422；文案只列字段名、不回显值。

`reference_type` 是来源，对应 spec §60 的分类：`PAYMENT` = 充值，`USAGE_EVENT` = 用量扣费，`ADMIN_ADJUSTMENT` = 调账（`ADJUSTMENT_CREDIT`、`ADJUSTMENT_DEBIT`、`BONUS`、`REFUND_ADJUSTMENT` 四种类型），`REBILL` = rebill 更正，`SYSTEM` = 系统更正。

### 响应

```json
{
  "items": [
    {
      "id": "00000000-0000-4000-8000-000000000001",
      "wallet_sequence": 42,
      "transaction_type": "AI_USAGE",
      "amount": "-0.04120000",
      "balance_before": "12.50000000",
      "balance_after": "12.45880000",
      "reference_type": "USAGE_EVENT",
      "reference_id": "00000000-0000-7000-8000-000000000002",
      "usage_event_id": "00000000-0000-4000-8000-000000000003",
      "description": null,
      "created_by_email": null,
      "created_at": "2026-10-18T08:30:00"
    }
  ],
  "page_size": 20,
  "next_before_sequence": 23
}
```

（示例只列了一页 20 行里的第一行；这一页最后一行的序号是 23。）

| 字段 | 说明 |
| --- | --- |
| `items` | 最新在前，按 `wallet_sequence` 倒序 |
| `id` | 账本行的 `public_id`（与调账响应的 `id` 同一个值） |
| `wallet_sequence` | 这一笔在钱包账本里的序号，从 1 起、连续递增 |
| `transaction_type` | 九种类型之一（`TOPUP`、`AI_USAGE`、`ADJUSTMENT_CREDIT`、`ADJUSTMENT_DEBIT`、`REBILL_CREDIT`、`REBILL_DEBIT`、`REFUND_ADJUSTMENT`、`BONUS`、`SYSTEM_CORRECTION`） |
| `amount` / `balance_before` / `balance_after` | 恰好 8 位小数的字符串，带符号，原样来自 `DECIMAL(20,8)` 列，不经浮点 |
| `reference_type` | 来源，见上 |
| `reference_id` | 库里的原值：用量扣费是上报的 `event_id`，调账是幂等键 |
| `usage_event_id` | 对应用量事件的 `public_id`，可直接用于 `GET /api/v1/admin/usage-events/{usage_event_id}`。只有 `USAGE_EVENT` 来源有；查不到对应事件（数据缺陷）时为 `null`，该行其余字段照常返回 |
| `description` | 库里的原因（调账、系统更正必有，AI 用量为空） |
| `created_by_email` | 操作者的邮箱；系统写入的行为 `null` |
| `created_at` | 记账时刻，UTC，不带时区 |
| `page_size` | 本次请求的 `page_size` |
| `next_before_sequence` | 还有更早的行时 = 本页**最后一行**的 `wallet_sequence`，原样作为下一页的 `before_sequence`；没有更多时 `null` |

每项恰好上面 12 个键。响应里没有内部自增 id、`tenant_id`、`wallet_id`、`created_by`（内部用户 id）、`metadata_json`，也没有任何成本或毛利。

### 翻页

1. 第一页不带 `before_sequence`。
2. 下一页把上一页的 `next_before_sequence` 原样作为 `before_sequence`；`next_before_sequence` 为 `null` 就是最后一页。
3. 带 `reference_type` 时序号不连续，游标照样只取本页最后一行的序号，不要用「最后一行 − 1」之类自己推算。
4. 「回到最新」= 不带 `before_sequence` 重新取第一页。

翻页之间新记的账序号都更大，只会出现在最新那一端；往旧翻的页不重复、不遗漏。

**为什么不用「分页」的 `page` / `total`**（设计 §9）：每个 AI 请求一行账本，大客户的账本是 spec §108 说的大表。`OFFSET` 要先扫过前面所有行，`total` 每次要数全部匹配行；新行插入时按页码翻还会重复上一页的末尾几行。序号游标在任意深度、带不带筛选都是索引上的范围扫描。不带筛选时总行数等于钱包的 `version`（客户详情已返回），需要时从那里取。

### 错误

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌或令牌无效 |
| 403 | `ADMIN_REQUIRED` | 不是管理员 |
| 404 | `CUSTOMER_NOT_FOUND` | 路径里的客户不存在 |
| 422 | `VALIDATION_ERROR` | 查询参数超出上面的规则 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id` |
| 503 | `DATABASE_UNAVAILABLE` 等 | 数据库不可用，沿用通用处理 |

---

## 管理端项目订阅

设计依据：设计闸门 #952 `APPROVED: design v9`，全文见 [design/SUBSCRIPTION-BILLING.md](design/SUBSCRIPTION-BILLING.md)（§2.5、§4、§6）。实现登记为 AIH-TASK-322（S10b）。规则在 `app/services/subscriptions.py`，接口在 `app/api/admin_subscriptions.py`。

一份订阅属于某个客户的某个项目：每月从钱包扣固定月费，该项目得到一个月的 AI 额度；额度不是钱，不进余额，只给这一个项目用，到期作废。额度用完后的用量照旧从钱包扣。续期、转欠费、结束由每 60 秒一次的订阅扫描完成（不经这些接口），见 [runbook.md「订阅扫描停止」](runbook.md#订阅扫描停止)。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `POST /api/v1/admin/customers/{customer_id}/projects/{project_id}/subscription` | 201 首次 / 200 重放，订阅对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `PATCH …/subscription` | 200，订阅对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST …/subscription/cancel` | 200，订阅对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST …/subscription/resume` | 200，订阅对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET …/subscription` | 200，订阅与一页账期 | 401 / 403 / 404 / 422 / 500 / 503 |

- 四个写接口只有 ADMIN 能调；`ADMIN_READONLY` 与客户会话 403 `ADMIN_REQUIRED`。GET 的角色范围与客户详情相同（ADMIN 与 ADMIN_READONLY）。
- `{customer_id}`、`{project_id}` 是客户与项目的 `public_id`。客户与项目只来自路径，操作者只来自令牌：请求体不能带客户、项目、状态或任何 id（多余字段 422）。
- 动作作用于该项目**未结束**（`ACTIVE` 或 `PAST_DUE`）的那一份订阅；一个项目同时至多一份。
- 请求体与查询参数由框架在鉴权**之前**校验：没带令牌、参数又不合法的请求拿到 422。422 只列字段名、不回显值。
- 原因进审计（`reason` 列），不进应用日志。⚠️ 只写业务说明，不写客户的联系人、电话、邮箱等个人数据。

### 请求体

**开通**（`POST …/subscription`）：

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `monthly_fee` | 是 | **JSON 字符串**，十进制、≥ 0：1–12 位整数，可选的 `.` 加 1–8 位小数，不带符号与指数。含税。`"0"` 表示月费在平台外收，平台只发额度（不看余额，钱包为负也照发） |
| `allowance_amount` | 是 | 同上格式，**> 0**（`"0"`、`"0.00000000"` 都是 422）。每期的额度，含税 |
| `reason` | 是 | 去掉首尾空白后长度 1–255，存去掉首尾空白后的值 |
| `idempotency_key` | 是 | 小写 uuid（36 字符，带连字符）。前端每次打开开通表单时生成一个，超时重发时带同一个。键全局唯一 |

金额是 JSON 数字、带 `+` 或 `-`、带指数（`"1e2"`）、超过 12 位整数或 8 位小数、用全角数字时一律 422，**不舍入**。

**改条款**（`PATCH …/subscription`）：

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `monthly_fee` | 与下一项至少给一个 | 格式同开通，≥ 0 |
| `allowance_amount` | 与上一项至少给一个 | 格式同开通，> 0 |
| `reason` | 是 | 同开通 |

两个都没给 422 `VALIDATION_ERROR`；只给一个时另一个不变。「不改」就是不带这个字段，显式的 `null` 是 422。

**取消、撤回**（`POST …/cancel`、`POST …/resume`）：只有 `reason`，规则同开通。

### 订阅对象

写接口的 `data`，以及 GET 的 `data.subscription`：

```json
{
  "subscription_id": "5e2a9d4c-1b3f-4a6e-8c7d-9f0e1a2b3c4d",
  "project_id": "00000000-0000-4000-8000-000000000001",
  "status": "ACTIVE",
  "monthly_fee": "300.00000000",
  "allowance_amount": "100.00000000",
  "allowance_available": true,
  "cancel_at_period_end": false,
  "next_charge_at": "2027-01-30T08:30:00",
  "current_ends_at": "2027-01-31T08:30:00",
  "shortfall_at": null,
  "past_due_at": null,
  "ended_at": null,
  "created_at": "2026-12-31T08:30:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `subscription_id` | 订阅的 `public_id`（审计的 `entity_id`） |
| `project_id` | 项目的 `public_id` |
| `status` | `ACTIVE` / `PAST_DUE`（到期没续成）/ `ENDED` |
| `monthly_fee` / `allowance_amount` | **下一次续期**按它们收与发，恰好 8 位小数的字符串。已收费的账期不受改条款影响，看账期的 `fee` / `allowance_granted` |
| `allowance_available` | 已公布的「本项目有没有额度」，AI 放行只看它。欠费、已结束时一定为 `false` |
| `cancel_at_period_end` | 已申请到期取消 |
| `next_charge_at` | 下次收费时刻（账期结束前 24 小时）；`ENDED` 时为 `null` |
| `current_ends_at` | 最近一个账期的结束时刻。下一期已提前收费时是下一期的结束时刻，取消在这一刻生效 |
| `shortfall_at` | 因余额不足没续成的那一期首次发生的时刻；续上后清空 |
| `past_due_at` | 转 `PAST_DUE` 的时刻，欠费满 30 天从它算起；恢复时清空 |
| `ended_at` | 结束时刻 |
| `created_at` | 开通时刻 |

时刻都是 UTC、不带时区、整秒。每个对象恰好上面 13 个键：不返回幂等键、请求指纹、内部自增 id、`created_by`，也没有任何成本或毛利。

### 账期对象

GET 的 `data.periods.items[]`：

| 字段 | 说明 |
| --- | --- |
| `sequence` | 第几期，从 1 起 |
| `starts_at` / `ends_at` | 账期区间，左闭右开，UTC |
| `usable_from` | 从何时起可以动用：收费时刻与 `starts_at` 中较早的一个（下一期提前 24 小时收费后即可动用） |
| `fee` / `allowance_granted` | 收费当时的月费与额度快照，8 位小数的字符串 |
| `allowance_used` | 已用额度 |
| `warned_at` / `exhausted_at` | 用到 80%、用完的时刻；没到为 `null` |

每项恰好上面 9 个键。

### `POST …/subscription` —— 开通

在一个事务里：锁钱包、租户、项目 → 先判幂等键 → 再判该项目有没有未结束的订阅 → 判「可收费」→ 建订阅与第 1 期、公布「有额度」、最后扣第一期月费（账本类型 `SUBSCRIPTION_FEE`，来源 `SUBSCRIPTION_PERIOD`，`reference_id` 是账期的 `public_id`；月费为 0 不写账本行）。审计 `SUBSCRIPTION_OPENED` 与 `SUBSCRIPTION_ALLOWANCE_CHANGED` 各一条。

- **首次**：201，订阅对象。账期从开通那一刻起按马来西亚时间按月算，不折算首月。
- **重放**：同一个幂等键、同样的客户、项目、月费、额度与原因：200，返回那份订阅**现在**的状态（哪怕它已改过条款、已结束），什么都不写。
- **扣完月费余额为 0**：客户的计费状态转 `SUSPENDED`，但这个项目已公布有额度，AI 照常可用；停机事件消费时按项目判定，所有启用的项目都有额度时不发「服务已暂停」。同一客户没有额度的项目照旧停用，通知写明是哪种情况。

### `PATCH …/subscription` —— 改条款

`ACTIVE`、`PAST_DUE` 都能改。只改订阅行的月费与额度：从下一次收费起生效；下一期已提前收费时从再下一期起；`PAST_DUE` 恢复时从恢复的那一期起。本期不退不补。给的值与现在相同（`"30"` 与 `"30.00000000"` 算相同）：200，不写库、不写审计。有变化时审计 `SUBSCRIPTION_TERMS_CHANGED` 一条，改前改后只含变了的字段。

### `POST …/subscription/cancel` —— 到期取消

- `ACTIVE`：只把 `cancel_at_period_end` 设为 `true`，到 `current_ends_at` 由扫描结束（不再收下一期）。下一期已提前收费时，在下一期结束时生效。已经是 `true`：200，不写库。审计 `SUBSCRIPTION_CANCEL_REQUESTED`。
- `PAST_DUE`：当场 `ENDED`，写 `ended_at`、清空 `next_charge_at`，`cancel_at_period_end` 不变；审计只写一条 `SUBSCRIPTION_STATUS_CHANGED`，客户收到「订阅已结束」通知。

### `POST …/subscription/resume` —— 撤回取消

只在 `ACTIVE`、取消生效之前可以撤回：把 `cancel_at_period_end` 设回 `false`，照常续期。没申请过取消：200，不写库。审计 `SUBSCRIPTION_CANCEL_WITHDRAWN`。`PAST_DUE` 时 409 `SUBSCRIPTION_STATE_CONFLICT`。

### `GET …/subscription` —— 查看

只读：不加锁、不写库、不写审计。

```json
{
  "subscription": { "subscription_id": "…", "status": "ACTIVE", "…": "…" },
  "periods": { "items": [ { "sequence": 2, "…": "…" }, { "sequence": 1, "…": "…" } ], "page": 1, "page_size": 20, "total": 2 }
}
```

- `subscription`：该项目未结束的那份；没有就是最近一份（按开通先后，最新的那份，可能是 `ENDED`）；从没有过订阅时为 `null`。
- `periods`：只含这一份订阅的账期，按 `sequence` 从大到小（新到旧），用通用的「分页」结构。查询参数 `page`（1–10000，默认 1）、`page_size`（1–100，默认 20），超出 422。
- 从没有过订阅时也是 200：`subscription` 为 `null`、`periods` 为空页（`total` 为 0），不是 404。

### 错误

| HTTP | `error.code` | 哪些接口 | 什么时候 | 写库 |
| --- | --- | --- | --- | --- |
| 401 | `TOKEN_INVALID` | 全部 | 没有令牌或令牌无效 | 否 |
| 403 | `ADMIN_REQUIRED` | 全部 | 不是管理员；写接口另含只读管理员 | 否 |
| 404 | `CUSTOMER_NOT_FOUND` | 全部 | 路径里的客户不存在 | 否 |
| 404 | `PROJECT_NOT_FOUND` | 全部 | 项目不存在，或不属于路径里的客户（两种分不出来） | 否 |
| 404 | `SUBSCRIPTION_NOT_FOUND` | 改条款、取消、撤回 | 这个项目从没有过订阅 | 否 |
| 409 | `IDEMPOTENCY_CONFLICT` | 开通 | 这个幂等键已经用过，但客户、项目、月费、额度或原因不同（含别的客户用过同一个键）。先于下面几条判定 | 否 |
| 409 | `SUBSCRIPTION_ALREADY_OPEN` | 开通 | 该项目已有未结束的订阅 | 否 |
| 409 | `ACCOUNT_CLOSED` | 开通 | 客户已关户。先于 `SUBSCRIPTION_NOT_ELIGIBLE` | 否 |
| 409 | `SUBSCRIPTION_NOT_ELIGIBLE` | 开通 | 客户是内部计量，或账户、项目未启用 | 否 |
| 409 | `SUBSCRIPTION_INSUFFICIENT_BALANCE` | 开通 | 月费 > 0 且余额小于月费。订阅、账期、账本、审计都不写 | 否 |
| 409 | `SUBSCRIPTION_ENDED` | 改条款、取消、撤回 | 该项目有过订阅，但都已结束（含等锁期间刚被扫描结束） | 否 |
| 409 | `SUBSCRIPTION_STATE_CONFLICT` | 撤回 | 当前状态不允许，例如欠费时撤回取消 | 否 |
| 422 | `VALIDATION_ERROR` | 全部 | 请求体或查询参数不合上面的规则 | 否 |
| 500 | `INTERNAL_ERROR` | 全部 | 意外错误，带 `request_id`；整个事务回滚 | 否 |
| 503 | `DATABASE_UNAVAILABLE` 等 | 全部 | 数据库不可用，沿用通用处理 | 否 |

开通的判定次序：幂等键 → 已有未结束的订阅 → `ACCOUNT_CLOSED` → `SUBSCRIPTION_NOT_ELIGIBLE` → `SUBSCRIPTION_INSUFFICIENT_BALANCE`，全部在写入任何行之前。任何一步失败（包括提交失败）整个事务回滚；带同一个幂等键重发即可，若其实已经提交，重发走重放。

---

## 管理端集成 API 凭据

设计依据：设计闸门 #118 `APPROVED: design v1`，全文见 [design/AIH-TASK-012-integration-access.md](design/AIH-TASK-012-integration-access.md)（spec §36、§37、§66、§74.4）。实现登记为 AIH-TASK-012。

集成应用后端（以后的摄取端点、Billing Client）用 `api_key` + `secret` 签名请求。这里是管理员为
客户的项目建、列、轮换、吊销凭据的五个接口；签名怎么算见下一节。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST /api/v1/admin/customers/{customer_id}/projects/{project_id}/credentials` | `{}` | 201，签发的凭据版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/customers/{customer_id}/projects/{project_id}/credentials` | — | 200，凭据版本分页 | 401 / 403 / 404 / 422 / 503 |
| `POST …/credentials/{api_key}/rotate` | `{"current_key_version": int}` | 201，签发的凭据版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST …/credentials/{api_key}/versions/{key_version}/revoke` | `{"reason": str}` | 200，该版本 | 401 / 403 / 404 / 422 / 500 / 503 |
| `POST …/credentials/{api_key}/revoke` | `{"reason": str}` | 200，该 key 的全部版本（数组，版本从小到大） | 401 / 403 / 404 / 422 / 500 / 503 |

`…` 是 `/api/v1/admin/customers/{customer_id}/projects/{project_id}`。只有 ADMIN 能调。
`{customer_id}`、`{project_id}` 是 `public_id`；`{api_key}` 是凭据的 `api_key`（非机密的查找标识）；
`{key_version}` 是整数。

⚠️ **`secret` 只出现一次**：只在建凭据与轮换的那一次 201 响应里，之后任何接口都不再返回它
（spec §36）。调用方当场保存。五个接口的成功响应都带 `Cache-Control: no-store`。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | 路径里的客户不存在 | 否 |
| 404 | `PROJECT_NOT_FOUND` | 项目不存在，或不属于路径里的客户（两者一模一样） | 否 |
| 404 | `CREDENTIAL_NOT_FOUND` | `api_key` / `key_version` 不存在，或属于别的项目（一模一样） | 否 |
| 409 | `CREDENTIAL_VERSION_CONFLICT` | 轮换时 `current_key_version` 不是当前最大版本 | 否 |
| 409 | `CREDENTIAL_REVOKED` | 轮换一个所有版本都已吊销的 `api_key` | 否 |
| 409 | `ACCOUNT_CLOSED` | 客户已关户（`CLOSED`）时建凭据或轮换（AIH-TASK-210，设计闸门 #707）。对客户行加共享锁之后、生成 `secret` 与锁版本行之前判定，`secret` 不会生成。吊销版本与吊销整个 key 不受影响 | 否 |
| 503 | `ENCRYPTION_NOT_CONFIGURED` | 主密钥未配置（只影响建凭据与轮换；列表与吊销照常） | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误；整个事务回滚，这次生成的 `secret` 随之作废、从未返回 | 否 |

建凭据与轮换的判定顺序：503 `ENCRYPTION_NOT_CONFIGURED`（事务外最先）→ 404 `CUSTOMER_NOT_FOUND` /
`PROJECT_NOT_FOUND` → 409 `ACCOUNT_CLOSED` → 其他 404 / 409。因为关户判定在锁版本行之前，已关户客户上轮换一个
不存在的 `api_key` 得到 409 `ACCOUNT_CLOSED`，而不是 404 `CREDENTIAL_NOT_FOUND`。

### 格式

- `api_key` = `ak_` + 32 个小写十六进制字符，例如 `ak_00000000000000000000000000000000`。
- `secret` = `sk_` + 64 个小写十六进制字符（256 位），例如
  `sk_0000000000000000000000000000000000000000000000000000000000000000`。HMAC 的密钥就是这**整个字符串**
  （含 `sk_` 前缀）的 UTF-8 字节。
- 本文件与测试里的示例一律是全零占位值，不是真实凭据。

### 凭据版本对象

```json
{
  "api_key": "ak_00000000000000000000000000000000",
  "key_version": 2,
  "status": "ACTIVE",
  "valid_from": "2026-09-25T08:30:00",
  "valid_until": null,
  "last_used_at": null,
  "created_at": "2026-09-25T08:30:00",
  "revoked_at": null,
  "verifiable": true
}
```

| 字段 | 说明 |
| --- | --- |
| `api_key` | 查找标识。轮换时不变 |
| `key_version` | 签名密钥版本，从 1 起；请求头 `X-Acuven-Key-Version` 里带的就是它 |
| `status` | 只有 `ACTIVE` 与 `REVOKED`。`REVOKED` 是终态 |
| `valid_from` / `valid_until` | 有效期；`valid_until` 为 `null` 表示没有截止。轮换时旧版本得到截止时间 |
| `last_used_at` | 预留，目前总是 `null`（写入随摄取端点做） |
| `revoked_at` | 吊销时刻；未吊销为 `null` |
| `verifiable` | 按响应那一刻算：`ACTIVE`、已到 `valid_from`、且 `valid_until` 为空或还没到。「已过期」不另存状态 |

**签发的凭据版本**（建凭据与轮换的响应）= 凭据版本对象 + `secret`。

响应里没有内部自增 id、`tenant_id`、内部 `project_id`、密文与主密钥版本。

### `POST …/credentials` —— 建凭据

请求体是 `{}`。其他字段一律 422：不能指定 `api_key`、`secret`、`key_version`、`tenant_id`、
`project_id`、`valid_until` 或任何 id —— 客户与项目只来自路径，操作者只来自令牌。

成功：**201**。新的 `api_key`，`key_version = 1`，`ACTIVE`，没有截止时间。同一个事务里写一行凭据
（`secret` 只以 AES-256-GCM 信封加密的密文存储）和一条 `API_KEY_CREATE` 审计（`after_state` 是
`api_key`、`key_version`、`project_public_id`、`tenant_public_id`、`valid_from`）。不幂等：再调一次得到
另一个 `api_key`。

### `GET …/credentials` —— 凭据列表

查询参数见[分页](#分页spec-108)。`data.items` 是这个项目下每个 `api_key` 的每个版本：先按 `api_key`
的创建先后，再按 `key_version` 从小到大。只读，不写审计。没有 `secret`，没有密文。

### `POST …/credentials/{api_key}/rotate` —— 轮换

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `current_key_version` | 是 | 正整数（JSON 数字，不收字符串、小数或布尔）。填调用方看到的**最新**版本号 |

成功：**201**，`api_key` 不变，新版本 `key_version = N+1`、没有截止时间，响应里带它的 `secret`（只这一次）。
同一事务里：此前未吊销的旧版本中，`valid_until` 为空或晚于「现在 + 重叠期」的，改为「现在 + 重叠期」；
旧版本的密文不动。写一条 `API_KEY_ROTATE` 审计（`before_state` 是各未吊销版本的 `key_version` 与
`valid_until`，`after_state` 是新 `key_version` 与各旧版本改后的 `valid_until`）。

- **重叠期**默认 7 天（604800 秒），由配置项 `BILLING_CREDENTIAL_ROTATION_OVERLAP_SECONDS` 调整（`0` 表示
  轮换即让旧版本立刻失效）。重叠期里新旧版本都能用于签名，集成方在这段时间里换上新 `secret`。
- `current_key_version` 不是当前最大版本（双击、两个管理员同时轮换）：409 `CREDENTIAL_VERSION_CONFLICT`，
  什么都不写。刷新列表后再决定。
- 这个 `api_key` 的所有版本都已吊销：409 `CREDENTIAL_REVOKED`。
- 失败重试：带同一个 `current_key_version` 重发。若提交成功而响应丢了，新版本已入库但拿不到 `secret`：
  再轮换一次（或吊销那个版本），`secret` 不能事后找回。

### `POST …/credentials/{api_key}/versions/{key_version}/revoke` —— 吊销一个版本

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `reason` | 是 | 去掉首尾空白后长度 1–255。进审计的 `reason`；只写业务说明，不写个人数据 |

成功：**200**，`data` 是该版本。`ACTIVE` → `REVOKED`，`revoked_at` 为现在，立即不可用于校验；同一事务写一条
`API_KEY_REVOKE` 审计（前后状态是该版本的 `key_version` 与 `status`）。**幂等**：已经 `REVOKED` 时返回 200 与
当前状态，什么都不写。吊销最新版本、而旧版本还在重叠期内也允许：此后只剩旧版本可用，直到它过期。

### `POST …/credentials/{api_key}/revoke` —— 吊销整个 key

请求体同上。成功：**200**，`data` 是这个 `api_key` 的全部版本（数组，版本从小到大），所有 `ACTIVE` 版本
都变成 `REVOKED`；一条 `API_KEY_REVOKE` 审计列出受影响的版本。全部已吊销时返回 200 与当前状态，什么都不写。

吊销只改状态，不删行、不清密文；凭据没有删除接口（以后的用量事件要引用它）。

---

## 集成请求签名

设计依据同上（设计 §2「校验库」；spec §37）。校验库在 `app/services/integration_auth.py`；第一个按它校验的
端点是 [用量事件摄取](#集成用量事件摄取)（AIH-TASK-029），防重放与请求头格式的补充规则写在那一节。下面两条是
spec §37 没写死、由设计补的定义，**本节是它们的唯一出处**，Billing Client 与服务端都照这里实现。

### 请求头

| 请求头 | 内容 |
| --- | --- |
| `X-Acuven-Api-Key` | `api_key` |
| `X-Acuven-Key-Version` | `key_version`（十进制整数） |
| `X-Acuven-Timestamp` | **Unix 纪元秒的十进制整数字符串**：不带小数、不带正负号、不补零，例如 `1790325000` |
| `X-Acuven-Request-Id` | 请求 id，原样参与签名 |
| `X-Acuven-Signature` | HMAC-SHA256 输出的**小写**十六进制（64 个字符） |

### 规范化请求串

五行，用 `\n`（LF）连接，末尾没有换行：

```text
METHOD
NORMALIZED_PATH_AND_QUERY
X-Acuven-Timestamp
X-Acuven-Request-Id
SHA256(RAW_REQUEST_BODY)
```

1. `METHOD`：大写，例如 `POST`。
2. `NORMALIZED_PATH_AND_QUERY`：
   - 路径**原样**：不解码百分号编码、不折叠 `.` / `..`、不去掉尾部斜杠；
   - 查询串按 `&` 拆成若干段，每段在第一个 `=` 处分成键与值（没有 `=` 的段，值为空串）；
   - 按键、再按值做**字节序**（UTF-8 字节逐个比较，大写字母排在小写之前）排序，键值都相同时按整段排序；
     排好后用 `&` 原样连接。各段的百分号编码原样保留，空值不丢；
   - 没有查询串（包括只有一个 `?`）时不带 `?`。
   - 例：`/api/v1/usage-events?source=chatbot&batch=7` → `/api/v1/usage-events?batch=7&source=chatbot`
3. 时间戳：请求头 `X-Acuven-Timestamp` 的原值。
4. 请求 id：请求头 `X-Acuven-Request-Id` 的原值。
5. 请求体原始字节的 SHA-256，小写十六进制。空请求体也照算
   （`e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`）。

签名 = `HMAC-SHA256(key = secret 的 UTF-8 字节, message = 规范化请求串的 UTF-8 字节)`，小写十六进制。

### 服务端怎么判

1. 时间戳不是上面的格式：拒绝（`MALFORMED_TIMESTAMP`）。
2. `|服务端当前时刻 − 时间戳| > 300` 秒：拒绝（`TIMESTAMP_OUT_OF_WINDOW`）。正好 300 秒仍接受。
3. 签名不是 64 个小写十六进制字符，或与服务端算出的不同（常量时间比较）：拒绝（`BAD_SIGNATURE`）。
4. `api_key` + `key_version` 必须对应一个此刻可用的版本：`ACTIVE`、已到 `valid_from`、`valid_until`
   为空或还没到。不存在、已吊销、已过期、版本号不是正整数，一律同样对待。

端点对以上所有拒绝给**同一个** 401，不让调用方区分原因；上面的码只在服务端内部使用。
防重放（记住用过的请求 id）由摄取端点实现，见[用量事件摄取](#集成用量事件摄取)的「防重放」。

---

## 管理端出站 webhook 签名密钥

设计依据：设计闸门 #135 `APPROVED: design v1`，全文见 [design/AIH-TASK-019-webhook-signing.md](design/AIH-TASK-019-webhook-signing.md)（spec §28、§36、§37、§66；ADR-0004 §4a）。实现登记为 AIH-TASK-019。

平台向集成应用后端推送的状态 webhook 用**每个项目一把**的出站签名密钥签名（spec §28）。这里是管理员为
客户的项目签发、列出、启用、退役这把密钥的四个接口；签名怎么算见下一节。**本任务不发送 webhook**：
`status_webhook_url`、投递、重试与 payload 形状归 Phase 3 的投递设计闸门。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST /api/v1/admin/customers/{customer_id}/projects/{project_id}/webhook-secrets` | `{}` | 201，签发的版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/customers/{customer_id}/projects/{project_id}/webhook-secrets` | — | 200，版本分页 | 401 / 403 / 404 / 422 / 503 |
| `POST …/webhook-secrets/{key_version}/activate` | `{}` | 200，启用后的全部版本（数组，版本从小到大） | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST …/webhook-secrets/{key_version}/retire` | `{"reason": str}` | 200，该版本 | 401 / 403 / 404 / 422 / 500 / 503 |

`…` 是 `/api/v1/admin/customers/{customer_id}/projects/{project_id}`。只有 ADMIN 能调。
`{customer_id}`、`{project_id}` 是 `public_id`；`{key_version}` 是正整数（`0`、负数、非整数、超出 INT 上界都是 422）。

⚠️ **`secret` 只出现一次**：只在签发的那一次 201 响应里，之后任何接口都不再返回它（spec §36）。调用方
当场保存并交给集成方。四个接口的成功响应都带 `Cache-Control: no-store`。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | 路径里的客户不存在 | 否 |
| 404 | `PROJECT_NOT_FOUND` | 项目不存在，或不属于路径里的客户（两者一模一样） | 否 |
| 404 | `WEBHOOK_SECRET_NOT_FOUND` | 该项目没有这个 `key_version`（属于别的项目的与不存在的一模一样） | 否 |
| 409 | `WEBHOOK_SECRET_PENDING_EXISTS` | 签发时已有一个 `PENDING` 版本（先启用或退役它） | 否 |
| 409 | `WEBHOOK_SECRET_NOT_PENDING` | 启用一个 `RETIRED` 版本 | 否 |
| 409 | `WEBHOOK_SECRET_CONFLICT` | 数据库唯一约束兜底触发（并发下理论上被行锁挡住） | 否 |
| 409 | `ACCOUNT_CLOSED` | 客户已关户（`CLOSED`）时签发或启用（AIH-TASK-210，设计闸门 #707）。对客户行加共享锁之后、锁项目行之前判定，`secret` 不会生成；**已是 `ACTIVE` 的启用（平时的幂等 200）也是 409**。退役不受影响 | 否 |
| 503 | `ENCRYPTION_NOT_CONFIGURED` | 主密钥未配置（只影响签发；列表、启用、退役照常） | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误；整个事务回滚，这次生成的 `secret` 随之作废、从未返回 | 否 |

签发与启用的判定顺序：503 `ENCRYPTION_NOT_CONFIGURED`（只有签发，事务外最先）→ 404 `CUSTOMER_NOT_FOUND` /
`PROJECT_NOT_FOUND` → 409 `ACCOUNT_CLOSED` → 其他 404 / 409（`WEBHOOK_SECRET_PENDING_EXISTS` 等）。因为关户判定在锁
项目行与读版本之前，已关户客户上启用一个不存在的 `key_version` 得到 409 `ACCOUNT_CLOSED`，而不是 404。

### 格式

- `secret` = `whs_` + 64 个小写十六进制字符（256 位），例如
  `whs_0000000000000000000000000000000000000000000000000000000000000000`。HMAC 的密钥就是这**整个字符串**
  （含 `whs_` 前缀）的 UTF-8 字节，与入站的 `sk_…` 规则一致。
- 本文件与测试里的示例一律是全零占位值，不是真实密钥。

### 版本对象

```json
{
  "key_version": 2,
  "status": "ACTIVE",
  "created_at": "2026-09-28T08:30:00",
  "activated_at": "2026-09-28T09:00:00",
  "retired_at": null
}
```

| 字段 | 说明 |
| --- | --- |
| `key_version` | 签名版本，从 1 起，只增不减，退役的不复用；出站请求头 `X-Acuven-Key-Version` 里带的就是它 |
| `status` | `PENDING`（已签发、平台还没用它签名）/ `ACTIVE`（平台此刻用它签名）/ `RETIRED`（终态） |
| `created_at` / `activated_at` / `retired_at` | 服务端时刻，整秒、UTC；后两者没发生时为 `null`（从 `PENDING` 直接退役的没有 `activated_at`） |

**签发的版本**（签发的响应）= 版本对象 + `secret`。

响应里没有内部自增 id、`tenant_id`、内部 `project_id`、密文与主密钥版本。

每个项目任何时刻**至多一个 `ACTIVE`、至多一个 `PENDING`**，由数据库唯一索引保证。

### `POST …/webhook-secrets` —— 签发

请求体是 `{}`。其他字段一律 422：不能指定 `secret`、`key_version`、`status` 或任何 id —— 客户与项目只来自
路径，操作者只来自令牌。

成功：**201**，新版本 `key_version` = 该项目最大版本 + 1（没有则 1），`PENDING`，响应里带它的 `secret`
（只这一次）。同一事务里写一行密文（AES-256-GCM 信封加密）和一条 `WEBHOOK_SECRET_ISSUE` 审计（`after_state`
是 `key_version` 与 `status`）。

- 已有 `PENDING`：409 `WEBHOOK_SECRET_PENDING_EXISTS`，什么都不写。
- 客户已关户（`CLOSED`）：409 `ACCOUNT_CLOSED`，什么都不写，`secret` 不生成；先于 `WEBHOOK_SECRET_PENDING_EXISTS`。
- 不幂等。若提交成功而响应丢了，新版本已是 `PENDING` 但拿不到 `secret`：退役它再签发一次，`secret` 不能事后找回。

### `GET …/webhook-secrets` —— 版本列表

查询参数见[分页](#分页spec-108)。`data.items` 是这个项目的全部版本，`key_version` 从小到大。只读，不写审计。
没有 `secret`，没有密文。

### `POST …/webhook-secrets/{key_version}/activate` —— 启用

请求体是 `{}`。成功：**200**，`data` 是这个项目启用后的全部版本（数组，版本从小到大）。

- `PENDING` → `ACTIVE`，`activated_at` 为现在；原来的 `ACTIVE`（若有）**同一事务**变成 `RETIRED`，`retired_at`
  为现在。平台从此用新版本签名，不会出现两把 `ACTIVE` 或一把都没有的中间态。写一条 `WEBHOOK_SECRET_ACTIVATE`
  审计（前后状态是新旧两个版本的 `key_version` 与 `status`）。
- 已是 `ACTIVE`：200 与当前各版本，什么都不写（幂等）。客户已关户时例外：409 `ACCOUNT_CLOSED`。
- `RETIRED`：409 `WEBHOOK_SECRET_NOT_PENDING`。
- 客户已关户（`CLOSED`）：409 `ACCOUNT_CLOSED`，什么都不写，先于以上各条。

**正常轮换**（ADR-0004 §4a）：签发新版本 → 把 `secret` 交给集成方，集成方配置成「新旧两个版本都接受」→ 启用
新版本（平台原子切换）→ 集成方确认新签名能通过后自己停止接受旧版本。旧版本在启用那一步已是 `RETIRED`，
平台不会再用它签名。

### `POST …/webhook-secrets/{key_version}/retire` —— 退役

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `reason` | 是 | 去掉首尾空白后长度 1–255。进审计的 `reason`；只写业务说明，不写个人数据 |

成功：**200**，`data` 是该版本。`PENDING` 或 `ACTIVE` → `RETIRED`，`retired_at` 为现在；同一事务写一条
`WEBHOOK_SECRET_RETIRE` 审计（前后状态是该版本的 `key_version` 与 `status`）。**幂等**：已经 `RETIRED` 时返回
200 与当前状态，什么都不写。

⚠️ 退役 `ACTIVE`（例如泄露时）之后**项目没有签名密钥**：平台不会不签名就发送，以后的投递要等到有新的
`ACTIVE` 为止。退役只改状态，不删行、不清密文；没有删除接口。

---

## 管理端项目集成状态与状态 webhook 地址

设计依据：设计闸门 #241 `APPROVED: design v6`，全文见 [design/PHASE-3-status-sync.md](design/PHASE-3-status-sync.md) §2「接口」、§4（spec §24、§25、§28）。
规则在 AIH-TASK-049 的服务函数里，接口登记为 AIH-TASK-050。投递（真正发出 webhook）归 AIH-TASK-051，还没有上线。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST …/integration-status` | `{"integration_status": str, "reason": str}` | 200，项目对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `PUT …/status-webhook` | `{"url": str 或 null}` | 200，地址对象 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET …/status-webhook` | — | 200，地址对象 | 401 / 403 / 404 / 503 |

`…` 是 `/api/v1/admin/customers/{customer_id}/projects/{project_id}`。只有 ADMIN 能调。`{customer_id}`、`{project_id}` 是
`public_id`；项目不属于路径里的客户时与不存在一样 404。本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | 路径里的客户不存在 | 否 |
| 404 | `PROJECT_NOT_FOUND` | 项目不存在，或不属于路径里的客户（两者一模一样） | 否 |
| 409 | `ACCOUNT_CLOSED` | 客户已关户（`CLOSED`）时改集成状态（任何目标，含与当前相同），或设为一个地址（清除不受限） | 否 |
| 422 | `VALIDATION_ERROR` | 请求体不合法、有未声明的字段，或地址不合规。`message` 不回显地址的任何部分 | 否 |

### `POST …/integration-status` —— 改项目集成状态

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `integration_status` | 是 | `ENABLED` 或 `DISABLED`，大小写敏感 |
| `reason` | 是 | 去掉首尾空白后长度 1–255。只进审计的 `reason`；只写业务说明，不写个人数据 |

其他字段一律 422。判定顺序：请求体（422）→ 客户与项目（404）→ 客户 `CLOSED`（409，**即使目标与当前相同**）→
目标与当前相同（200，不写）→ 跃迁。

- **跃迁**：200，`data` 是改后的[项目对象](#项目对象)。同一事务里：项目的 `integration_status` 与 `updated_at`；客户的
  `status_version` +1 与状态跃迁时刻；一条 `project.integration_status_changed` 领域事件（payload 不带原因）；一条
  `PROJECT_INTEGRATION_STATUS_CHANGED` 审计（`entity_type = project`、`entity_id` 是项目的 `public_id`，`before_state` /
  `after_state` 只有 `integration_status` 与 `status_version`）。任何一步失败整体回滚。
- **目标与当前相同**：200，返回当前项目对象，什么都不写（不加版本、不写事件与审计）。超时重发是安全的。
- 停用项目**不吊销凭据、不拒绝摄取**：在途用量照常入账；`effective-status` 对它返回 `BLOCK_AI` /
  `PROJECT_INTEGRATION_DISABLED`。停用的项目**不推送**状态 webhook（spec §25），使它停用的那一次也不推，集成方经
  [周期对账](#对账)得知；重新启用时版本 +1，之后照常推送当前状态。

### `PUT …/status-webhook` —— 设置或清除状态 webhook 地址

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `url` | 是（缺失 422） | 字符串：按下面的规则规范化并校验，不合规 422；显式 `null`：清除 |

其他字段一律 422。地址规范化与校验（设计 §2「URL 规范化与校验」）：

- 原始输入里有空格或控制字符（0x00–0x20、0x7F）、`@`、`#`（含空的用户信息与空的 fragment），或主机名后面跟着冒号却没有端口：422。
- scheme 必须是 `https`（不分大小写）；端口省略或 443。
- 主机名去掉末尾一个点、转小写、IDNA 编码成 ASCII；每个点分段是 LDH 形式（小写字母、数字、连字符，不以连字符开头或结尾，
  长 1–63），整个主机名 ≤ 253。
- **IP 字面量一律拒绝**：带方括号的 IPv6、能解析成 IP 的、每段都是十进制数字或 `0x` 十六进制的（`127.1`、`2130706433`、`0x7f.1`）。
- 路径为空取 `/`；查询串为空（含只有一个 `?`）时去掉；路径与查询串只允许 0x21–0x7E，按原样保留、不做百分号编码的规范化。
- 保存的是重新拼出的 `https://<规范化主机名><path>[?query]`（端口 443 省略），总长 ≤ 2048。

判定顺序：请求体与地址规范化（422）→ 客户与项目（404）→ 设为地址而客户 `CLOSED`（409；清除不受限，关户的客户也能停止推送）→
规范化后与当前值逐字节相同（200，不写）→ 写入。

- **规范化后与当前值相同**（例如只差大小写，或两次都是 `null`、包括清除一个从未设过的地址）：200，什么都不写，不写审计。
- **真实变化**：200。同一事务里改地址，并把该项目的投递游标清零（新地址会收到一次当前状态；发往旧地址的在途请求的结果作废）；
  写一条 `PROJECT_STATUS_WEBHOOK_SET` 审计，`before_state` / `after_state` 只有 `status_webhook_host`（规范化主机名或 `null`），
  **不记完整地址**。
- 地址只能由 ADMIN 设置。平台不做 DNS 解析后的内网地址拦截（设计 §10）。

### `GET …/status-webhook` —— 读取地址

只读，不写审计。`data` 与 PUT 的响应相同。

### 地址对象

```json
{
  "status_webhook_url": "https://hooks.example.com/acuven/receive",
  "status_webhook_configured": true
}
```

| 字段 | 说明 |
| --- | --- |
| `status_webhook_url` | 规范化后的地址；没设时为 `null` |
| `status_webhook_configured` | `status_webhook_url` 不为 `null` |

⚠️ 完整地址**只出现在这两个接口的响应里**；项目对象只有 `status_webhook_configured`，审计只有主机名。

---

## 状态 webhook 签名

设计依据同上（设计 §2「签名库」；spec §28、§37）。签名库是 AIH-TASK-019 的（`app/services/webhook_signing.py`
的 `signing_material` 与 `sign_status_webhook`）；请求体、接收规则与对账契约来自设计闸门 #241 v6
（[design/PHASE-3-status-sync.md](design/PHASE-3-status-sync.md) §2「Webhook 请求」「时间」，AIH-TASK-050 写进这里）。
发送方（投递）归 AIH-TASK-051，还没有上线。规范串与
[集成请求签名](#集成请求签名)是**同一套规则、同一份实现**，只有第四行不同。**本节是那条差别的唯一出处**，
集成方验签照这里实现。

`POST <status_webhook_url>`：地址由管理员按项目设置（见[上一节](#管理端项目集成状态与状态-webhook-地址)）。只有
`integration_status = ENABLED` 且设了地址的项目才收到推送，内容永远是该项目**当前**的有效状态。

### 请求头

| 请求头 | 内容 |
| --- | --- |
| `X-Acuven-Timestamp` | **Unix 纪元秒的十进制整数字符串**（同入站：不带小数、不带正负号、不补零）。每次发送重新生成 |
| `X-Acuven-Signature` | HMAC-SHA256 输出的**小写**十六进制（64 个字符） |
| `X-Acuven-Event-ID` | 事件 id，原样参与签名 |
| `X-Acuven-Key-Version` | 签名用的 `key_version`（十进制整数） |

### 规范化请求串

五行，用 `\n`（LF）连接，末尾没有换行：

```text
POST
NORMALIZED_PATH_AND_QUERY
X-Acuven-Timestamp
X-Acuven-Event-ID
SHA256(RAW_REQUEST_BODY)
```

⚠️ **第四行填 `X-Acuven-Event-ID`**。spec §37 的第四行是请求 id，而 spec §28 的出站请求头里没有请求 id；
在出站 webhook 上，事件 id 就是那一行的角色（设计 §2）。其余四行与[集成请求签名](#规范化请求串)完全相同：
方法是 `POST`；路径与查询串是 webhook URL 的路径与查询串，按同样的规则规范化；时间戳是请求头原值；
最后一行是请求体原始字节的 SHA-256 小写十六进制。

签名 = `HMAC-SHA256(key = secret 的 UTF-8 字节, message = 规范化请求串的 UTF-8 字节)`，小写十六进制。

### 集成方怎么验

按 `X-Acuven-Key-Version` 选密钥，照上面的规则算出签名，与 `X-Acuven-Signature` 做常量时间比较。轮换期间
同时接受新旧两个版本，确认新版本能通过后再停用旧版本（ADR-0004 §4a）。

**时间窗**：`X-Acuven-Timestamp` 与集成方本机时间相差**不超过 300 秒**（含正负两个方向，恰好 300 秒算通过），与入站签名的
`MAX_SKEW_SECONDS` 相同。超出就回非 2xx；平台按失败重试，每次重发都重新生成时间戳与签名。

### 请求体

`Content-Type: application/json`，按键排序、无多余空白；签名覆盖的就是这些原始字节。例：

```json
{"account_status":"ENABLED","billing_mode":"PREPAID","billing_status":"SUSPENDED","effective_at":"2026-10-09T10:10:00","effective_status":"BLOCK_AI","event_id":"sevt_9b1d7e0c-5a2f-4d8e-b6c3-0e4f1a2b3c4d_42","project_id":"9b1d7e0c-5a2f-4d8e-b6c3-0e4f1a2b3c4d","project_integration_status":"ENABLED","reason_code":"BALANCE_NOT_POSITIVE","status_version":42,"tenant_id":"3f0e6c1a-8d4b-4c6e-9a51-2b7f0d9c4e11"}
```

恰好这 11 个字段：

| 字段 | 说明 |
| --- | --- |
| `event_id` | `sevt_<项目 public_id>_<status_version>`，见下 |
| `tenant_id` | 租户（客户）的 `public_id` |
| `project_id` | 项目的 `public_id` |
| `account_status` | `PENDING_ACTIVATION` / `ENABLED` / `DISABLED` / `CLOSED` |
| `billing_status` | `ACTIVE` / `SUSPENDED` |
| `billing_mode` | `PREPAID` / `INTERNAL_METERED_ONLY` |
| `project_integration_status` | `ENABLED` / `DISABLED` |
| `effective_status` | `ALLOW_AI` / `BLOCK_AI` |
| `reason_code` | `BLOCK_AI` 的原因，取值见[集成：有效 AI 服务状态](#集成有效-ai-服务状态)；`ALLOW_AI` 时为 `null` |
| `status_version` | 租户的状态版本，整数，只增不减 |
| `effective_at` | 最近一次状态跃迁的时刻，格式见[时间](#时间) |

- 字段名与 [`effective-status`](#集成有效-ai-服务状态) 的响应**完全一致**，集成方只写一份解析。
- `effective_status` 按该项目合成，计入项目的订阅额度：有额度时 `billing_status` 可能是 `SUSPENDED` 而
  `effective_status` 仍是 `ALLOW_AI`，规则见[集成：有效 AI 服务状态](#集成有效-ai-服务状态)。
- 不带余额、阈值、成本、管理员原因，也不带 spec §92 的事件类型名：payload 是完整的状态快照，集成方按
  `effective_status` 与 `reason_code` 处理。
- ⚠️ **`reason_code` 只给集成方后端，不得展示给终端用户**（spec §26）。

**`event_id` 规则**：由（项目, 版本）确定。同一版本重发时 `event_id` 不变；同一版本的状态快照也唯一（任何状态变化都会让
版本 +1）。前缀 `sevt_` 与用量事件 id 区分，它没有任何财务效果。

### 集成方怎么应用

集成方本地按项目保存**最后一次接受的状态与 `status_version`**，按本地状态放行或拦截（spec §26）。收到验签与时间窗都通过的推送后：

| 收到的 `status_version` 与本地相比 | 处理 | 回给平台 |
| --- | --- | --- |
| 更大（或本地还没有状态） | 应用：覆盖本地状态与版本 | 2xx |
| 相同 | 幂等：不改本地状态（即使载荷不同也不覆盖已应用的状态） | 2xx |
| 更小（旧版本） | 忽略 | **2xx**（确认收到，不让平台重试旧版本） |

- 平台只把 2xx 视为送达；3xx（不跟随重定向）、4xx、5xx、超时、连接错误都会按指数退避重试，**不设放弃上限**，最终一定送达
  最新版本。中间版本可以合并：投递停顿期间状态变了几次，恢复后只送最新的那一个。
- 验签失败、时间窗外：回非 2xx，不应用。
- 推送失败或 Billing Hub 不可用时，集成方**保留最后一次接受的状态**；从未拿到过状态就放行（不变量 1：中心计费故障不得
  中断客户 AI 服务）。

### 对账

推送之外，集成方必须周期对账（spec §30），兜底推送的丢失与停用项目（停用项目不推送）。对账调
[`GET /api/v1/integration/effective-status`](#集成有效-ai-服务状态)，用与推送**相同的版本规则**：版本更大才应用，
同版本幂等，旧版本忽略。

- **周期**：后台每 **4 分钟**调一次，不在 AI 调用路径上。
- **单次超时**：**10 秒**。
- **失败重试**：失败（超时、非 200、应答校验不过）后 **30 秒**重试一次，之后回到 4 分钟节奏。
- **最坏滞后**（Billing Hub 可用时）：4 分钟 + 10 秒超时 + 30 秒重试 + 10 秒 = **4 分 50 秒 < 5 分钟**（spec §119；等于上限
  不算满足），可以容忍一次偶发失败。
- **连续失败**（Billing Hub 不可用）：任何设计都给不出 5 分钟上限。此时**保留最后一次接受的状态**，从未拿到过状态就放行；
  最后一次成功对账早于 5 分钟时，集成方发出自己的健康告警。

这些行为由外部接入方实现与测试；本仓库只交付契约与 `effective-status` 本身。

---

## 管理端审计日志

依据：spec §89 的 `GET /api/v1/admin/audit-logs`、§66 的审计字段。实现登记为 AIH-TASK-022；只读接口，不改钱的行为、
状态机与认证逻辑，没有走设计闸门（见 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的「审计日志差异清单」第 1 条）。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/audit-logs` | 200，审计分页 | 401 / 403 / 422 / 503 |

只有 ADMIN 能调。**只读**：查看审计本身不写审计，也不写任何行。

### 查询参数

全部可省略，给了几个就按几个同时筛（AND）。未知的查询参数不报错，与其他列表接口一致。

| 参数 | 规则 |
| --- | --- |
| `page` / `page_size` | 见[分页](#分页spec-108) |
| `action` | `AuditAction` 的一个值，大小写敏感（如 `CUSTOMER_CREATE`、`LOGIN_FAILED`）；别的值 422 |
| `entity_type` | 精确匹配，如 `tenant`、`project`、`users` |
| `entity_id` | 精确匹配。**只对非用户类型生效**（见下面的替换规则）：`entity_type` 是用户类型时同时带 `entity_id` 是 422；不带 `entity_type` 时只在非用户类型里找 |
| `actor_email` | 去掉首尾空白、转小写后与操作者的登录邮箱精确匹配；没有这个用户就是空列表 |
| `created_from` | 含。格式见[时间](#时间)：不带时区的 UTC，精确到秒，例如 `2026-09-20T08:30:00` |
| `created_to` | 不含。格式同上 |

- 时间只收 `YYYY-MM-DDTHH:MM:SS` 这一种写法：只有日期、带 `Z` 或 `+08:00`、带小数秒、用空格分隔、不补零、
  日历上不存在的日期（`2026-02-30T00:00:00`）都是 422。
- `created_from` 晚于或等于 `created_to` 时 422。
- 422 都是 `VALIDATION_ERROR`，`message` 只列字段名（如 `query.created_from`），不回显值。
- ⚠️ 分页与 `action` 在鉴权**之前**校验（与[通用约定](#鉴权)一致）；时间格式、时间区间与「用户类型带
  `entity_id`」在鉴权**之后**判 —— 没带令牌时这几种先得到 401。

### 审计对象

`data` 是[分页](#分页spec-108)对象，`items` 里每一项：

```json
{
  "created_at": "2026-09-20T08:30:00",
  "action": "CUSTOMER_CREATE",
  "actor_role": "ADMIN",
  "actor_email": "admin@example.com",
  "entity_type": "tenant",
  "entity_id": "3f0e6c1a-8d4b-4c6e-9a51-2b7f0d9c4e11",
  "entity_user_email": null,
  "ip_address": "203.0.113.7",
  "user_agent": "Mozilla/5.0 ...",
  "reason": null,
  "before_state": null,
  "after_state": { "public_id": "3f0e6c1a-8d4b-4c6e-9a51-2b7f0d9c4e11", "company_name": "Acme Sdn Bhd" }
}
```

| 字段 | 说明 |
| --- | --- |
| `created_at` | 写入时刻，不带时区的 UTC，精确到秒 |
| `action` | `AuditAction` 的值 |
| `actor_role` | 写入时操作者的角色；系统动作（计费状态跃迁）是 `SYSTEM`；不知道是谁时 `null` |
| `actor_email` | 操作者的登录邮箱。没有操作者（如 `UNKNOWN_EMAIL` 的登录失败、系统动作）或用户已不存在时 `null` |
| `entity_type` | 审计对象的类型；登录失败等没有对象的审计为 `null` |
| `entity_id` | 对外 id，见下面的替换规则 |
| `entity_user_email` | 只在用户类型上有值：那个用户的登录邮箱；用户已不存在时 `null` |
| `ip_address` / `user_agent` / `reason` | 库里存的原值，可为 `null` |
| `before_state` / `after_state` | 解析好的 JSON **对象**（不是字符串）；没有时 `null`。内容是写入方挑好的字段白名单，不含密码、令牌、密钥与客户的个人数据 |

响应里只有上面这些字段：**没有**审计行的 `id`，也没有 `actor_user_id`。

### 内部 id 的替换规则

响应里不出现任何内部自增 id：

- 操作者：`actor_user_id` 不返回，关联 `users` 换成 `actor_email`。
- **用户类型**：`entity_type` 为 `users`、`two_factor_settings`、`recovery_codes` 的审计，库里的 `entity_id` 存的是
  内部用户 id —— 响应里 `entity_id` 一律为 `null`，改填 `entity_user_email`。按 `entity_id` 筛选也不对它们生效，
  内部用户 id 不能被探测出来。
- 其他类型的 `entity_id` 本来就是对外 id，原样返回、`entity_user_email` 为 `null`：

| `entity_type` | `entity_id` 是 |
| --- | --- |
| `tenant` | 客户的 `id`（`public_id`） |
| `project` | 项目的 `id`（`public_id`） |
| `project_webhook_secret` | 所属项目的 `id`（`public_id`） |
| `integration_credential` | `api_key` |
| `wallet_transaction` | 调账对象的 `id`（账本行的 `public_id`） |
| `refresh_tokens` | 登录会话的令牌家族 id（随机 uuid 的 32 位十六进制，不是自增 id） |
| `usage_meter_type` | 计量类型的 `id`（`public_id`） |
| `ai_provider` | 供应商的 `id`（`public_id`） |
| `ai_model` | 模型的 `id`（`public_id`） |
| `ai_model_alias` | 别名段的 `id`（`public_id`）：映射是新段的，撤销是被截断那一段的 |
| `monthly_statement` | 对账单的 `statement_id`（`public_id`），见[月度对账单（管理端）](#月度对账单管理端) |

两类的清单在 `app/services/audit_query.py`；新增一种写审计的 `entity_type` 而没有归类，
`tests/backend/test_admin_audit_api.py` 的扫描用例会红。

### 排序

**最新在前，按审计行的自增 id 倒序**，不按 `created_at`。`created_at` 的时刻在插入之前取：并发的两个请求，
先取时刻的那个可能后插入，`created_at` 与 id 的顺序本来就可能不一致。自增 id 才是真实的写入顺序。

`created_at` 在写入时统一向下截到整秒（AIH-TASK-163）。在那之前写入的历史审计行在 MySQL 上被四舍五入
（见 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-006 记录段），最多比真实时刻晚 1 秒；
按 `created_from` / `created_to` 筛选这些历史行时，在整秒边界上可能差一秒。

---

## AI 目录：计量类型、供应商、模型与别名

设计依据：设计闸门 #163 `APPROVED: design v4`，全文见 [design/AIH-TASK-025-ai-catalog.md](design/AIH-TASK-025-ai-catalog.md)
（spec §11、§12、§15.1、§58、§74、§84）。实现登记为 AIH-TASK-025。表结构见
[database-schema.md](database-schema.md) 的「AI 目录」。

本节是 Phase 2 价格、定价规则与计费挂靠的目录。**不含**价格、定价规则、FX、用量事件、未知模型的重新入队与前端。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/admin/usage-meter-types` | — | 200，计量类型分页 | 401 / 403 / 422 / 503 |
| `POST /api/v1/admin/usage-meter-types` | 见下 | 201，计量类型 | 401 / 403 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/usage-meter-types/{meter_type_id}` | — | 200，计量类型 | 401 / 403 / 404 / 503 |
| `PATCH /api/v1/admin/usage-meter-types/{meter_type_id}` | 见下 | 200，计量类型 | 401 / 403 / 404 / 422 / 500 / 503 |
| `GET /api/v1/admin/ai-providers` | — | 200，供应商分页 | 401 / 403 / 422 / 503 |
| `POST /api/v1/admin/ai-providers` | 见下 | 201，供应商 | 401 / 403 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/ai-providers/{provider_id}` | — | 200，供应商 | 401 / 403 / 404 / 503 |
| `PATCH /api/v1/admin/ai-providers/{provider_id}` | 见下 | 200，供应商 | 401 / 403 / 404 / 422 / 500 / 503 |
| `GET …/{provider_id}/models` | — | 200，模型分页 | 401 / 403 / 404 / 422 / 503 |
| `POST …/{provider_id}/models` | 见下 | 201，模型 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET …/{provider_id}/models/{model_id}` | — | 200，模型详情 | 401 / 403 / 404 / 503 |
| `PATCH …/{provider_id}/models/{model_id}` | 见下 | 200，模型 | 401 / 403 / 404 / 422 / 500 / 503 |
| `GET …/{provider_id}/model-aliases` | — | 200，别名段分页 | 401 / 403 / 404 / 422 / 503 |
| `POST …/{provider_id}/model-aliases` | 见下 | 201 或 200，当前未截断的那一段 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST …/{provider_id}/model-aliases/{alias_id}/retire` | `{}` | 200，被截断的那一段 | 401 / 403 / 404 / 422 / 500 / 503 |

`…` 是 `/api/v1/admin/ai-providers`。只有 ADMIN 能调（处理函数第一条语句就是鉴权）。路径里的 id 一律是
`public_id`；响应里没有内部自增 id。别名段**没有 PATCH**：段一旦写下就不改指向，改映射只能再 POST 一次。
没有删除接口：目录行只停用、不删除（价格版本与用量事件会永久引用它们）。

列表按[分页](#分页spec-108)，按 `code` 升序；计量类型、供应商、模型的列表可加 `status=ACTIVE|RETIRED` 筛选
（别的值 422），不带时列出全部。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `USAGE_METER_TYPE_NOT_FOUND` | 计量类型不存在 | 否 |
| 404 | `AI_PROVIDER_NOT_FOUND` | 路径里的供应商不存在 | 否 |
| 404 | `AI_MODEL_NOT_FOUND` | 路径或请求体里的模型不存在，或不属于路径里的供应商（两者一模一样，不泄露别家的模型是否存在） | 否 |
| 404 | `AI_MODEL_ALIAS_NOT_FOUND` | 撤销的不是该供应商下当前未截断的那一段（已截断、别家的、不存在的都一样） | 否 |
| 409 | `USAGE_METER_TYPE_CODE_TAKEN` | 计量类型 `code` 已存在（含与种子重复） | 否 |
| 409 | `USAGE_METER_COMPONENT_CODE_TAKEN` | `component_code` 已存在（任何类型下，含种子） | 否 |
| 409 | `AI_PROVIDER_CODE_TAKEN` | 供应商 `code` 已存在 | 否 |
| 409 | `AI_MODEL_CODE_TAKEN` | 同供应商下已有同名模型，**或该字符串在别名表里出现过**（不论哪一段、是否已截断） | 否 |
| 409 | `AI_MODEL_ALIAS_TAKEN` | 映射的字符串与同供应商下某个模型的 `code` 相同 | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误（含别名段首尾相接的复查不通过、锁等待超时）；整个事务回滚 | 否 |

### 字段规则

| 字段 | 规则 |
| --- | --- |
| 计量类型 `code`、`component_code` | `^[A-Z][A-Z0-9_]{1,31}$` |
| `unit` | `^[A-Z][A-Z0-9_]{0,15}$` |
| `quantity_kind` | `INTEGER` / `DECIMAL` |
| 供应商 `code` | `^[a-z0-9][a-z0-9_-]{0,63}$` |
| 模型 `code`、`alias` | `^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$`（不含空白；覆盖 `claude-sonnet-4-5-20250929`、`gpt-4o-mini-transcribe`、`models/gemini-x`） |
| `display_name` | 去首尾空白后 1–255 |
| `status` | `ACTIVE` / `RETIRED` |

代码**不去空白、不改大小写**：带空白就是 422；`GPT-4o` 与 `gpt-4o` 是两个不同的代码（库里按字节比较）。
所有请求体都拒绝多余字段（422）。

### 计量类型对象

```json
{
  "id": "00000000-0000-4000-8000-000000000000",
  "code": "VIDEO_SECOND",
  "display_name": "Video seconds",
  "payload_shape": "QUANTITY",
  "unit": "SECOND",
  "quantity_kind": "DECIMAL",
  "status": "ACTIVE",
  "components": [
    { "component_code": "VIDEO_SECOND", "quantity_field": "quantity", "created_at": "2026-09-29T08:30:00" }
  ],
  "created_at": "2026-09-29T08:30:00",
  "updated_at": "2026-09-29T08:30:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `code` | 即上报事件的 `usage_type`。建后不可改 |
| `payload_shape` | 上报形态：`LLM_TOKEN_FIELDS`（四个 token 字段，每个分量对应一个；只有种子 `LLM_TOKEN`）/ `QUANTITY`（`quantity` + `unit`，唯一一个分量取 `quantity`）。建后不可改 |
| `unit` | 上报的 `unit` 必须与它相等（摄取按它校验）。建后不可改 |
| `quantity_kind` | 数量是整数还是小数。建后不可改 |
| `status` | 停用只影响「以后选不选它」：**不影响**摄取与计价 |
| `components` | 计价分量，`component_code` 升序；`quantity_field` 是这个分量从上报事件的哪个字段取数量 |

迁移预置 9 个类型、12 个分量（spec §12、§15.1，清单见 [database-schema.md](database-schema.md)）。

#### `POST /api/v1/admin/usage-meter-types` —— 新建计量类型

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `code` | 是 | 见字段规则 |
| `display_name` | 是 | 见字段规则 |
| `unit` | 是 | 见字段规则 |
| `quantity_kind` | 是 | `INTEGER` / `DECIMAL` |
| `component_code` | 是 | 见字段规则；与已有任何分量（任何类型下）都不能重复 |

新建的类型**固定为 `QUANTITY`**，同一事务建出它唯一的分量（`quantity_field` = `quantity`）与一条
`USAGE_METER_TYPE_CREATE` 审计。请求体带 `payload_shape` 或 `quantity_field`（或任何多余字段）是 422。
新建之后，应用按非 token 的写法上报 `usage_type = <code>`、`quantity`、`unit` 即可被接收与计价，不需要改代码；
要新的多字段形态（例如分开上报两档缓存写入）才需要改载荷与代码。

- `code` 或 `component_code` 已存在：409，类型行与分量行都不写。

#### `PATCH /api/v1/admin/usage-meter-types/{meter_type_id}` —— 改名或改状态

只收 `display_name`、`status`，至少一个；两者都不许是 `null`。带 `code`、`unit`、`quantity_kind`、
`payload_shape`、`component_code`、`quantity_field` 或任何多余字段是 422。**没有实际变化**：200，什么都不写
（`updated_at` 不变、不写审计）；有变化时写一条 `USAGE_METER_TYPE_UPDATE`。`ACTIVE ↔ RETIRED` 双向都允许。

### 供应商对象

```json
{
  "id": "00000000-0000-4000-8000-000000000000",
  "code": "anthropic",
  "display_name": "Anthropic",
  "status": "ACTIVE",
  "created_at": "2026-09-29T08:30:00",
  "updated_at": "2026-09-29T08:30:00"
}
```

`code` 与上报事件的 `provider` 精确比较，建后不可改。

- `POST /api/v1/admin/ai-providers`：请求体 `code`、`display_name`。201；同一事务写一条 `AI_PROVIDER_CREATE`。
  `code` 已存在：409 `AI_PROVIDER_CODE_TAKEN`。
- `PATCH /api/v1/admin/ai-providers/{provider_id}`：规则同计量类型的 PATCH（只收 `display_name`、`status`；带
  `code` 等是 422；无变化 200 不写）。审计动作 `AI_PROVIDER_UPDATE`。

### 模型对象

```json
{
  "id": "00000000-0000-4000-8000-000000000000",
  "provider_id": "00000000-0000-4000-8000-000000000000",
  "provider_code": "anthropic",
  "code": "claude-sonnet-4-5",
  "display_name": "Claude Sonnet 4.5",
  "status": "ACTIVE",
  "created_at": "2026-09-29T08:30:00",
  "updated_at": "2026-09-29T08:30:00"
}
```

`provider_id` 是供应商的 `public_id`。`code` 与上报事件的 `model` 精确比较，建后不可改。**模型详情**
（`GET …/models/{model_id}`）多一项 `aliases`：当前（未截断的段）指向它的别名段，`alias` 升序。

- `POST …/{provider_id}/models`：请求体 `code`、`display_name`；供应商只来自路径（带 `provider_id` 是 422）。
  201；同一事务写一条 `AI_MODEL_CREATE`。在供应商行排他锁内检查：同供应商下已有同名模型，**或该字符串在
  别名表里出现过**：409 `AI_MODEL_CODE_TAKEN`。
- `PATCH …/{provider_id}/models/{model_id}`：规则同上。审计动作 `AI_MODEL_UPDATE`。

**停用（`RETIRED`）不影响解析与计费**：用量已经发生，钱照样要算；停用只表示以后建新价格、新规则时不许选它。

### 别名段对象

一段 = 「某个字符串在 `[effective_from, effective_to)` 内指向某个模型」。一个字符串的所有段首尾相接、
不重叠，至多一段未截断。

```json
{
  "id": "00000000-0000-4000-8000-000000000000",
  "alias": "claude-sonnet-4-5-20250929",
  "model_id": "00000000-0000-4000-8000-000000000000",
  "model_code": "claude-sonnet-4-5",
  "effective_from": null,
  "effective_to": null,
  "created_at": "2026-09-29T08:30:00",
  "closed_at": null
}
```

| 字段 | 说明 |
| --- | --- |
| `alias` | 上报事件里出现、但不是模型代码的那个字符串 |
| `model_id` / `model_code` | 这一段指向的模型（`public_id` 与代码）。段写下之后指向不变 |
| `effective_from` | `null` = 「一直以来」；只有一个字符串的第一段是 `null` |
| `effective_to` | `null` = 仍未截断；截断后不再改 |
| `closed_at` | 截断的那一刻（服务端时间，整秒） |

#### `GET …/{provider_id}/model-aliases` —— 别名段列表

全部历史，按 `alias`、`effective_from`（`null` 在前）排序。查询参数：`alias`（精确匹配，最长 128，
不做大小写折叠）、`current=true`（只列未截断的段），以及分页。

#### `POST …/{provider_id}/model-aliases` —— 映射

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `alias` | 是 | 见字段规则 |
| `model_id` | 是 | **同一供应商下**模型的 `public_id`；别家的与不存在的一样是 404 `AI_MODEL_NOT_FOUND` |

在供应商行排他锁内完成；边界时刻 `t` 在**拿到锁之后**取：服务端当前时间**向上**取整到下一个整秒（恰好是
整秒时取下一秒），所以 `t` 严格晚于此刻。按该字符串的现状：

| 现状 | 做什么 | 响应 |
| --- | --- | --- |
| 从没有过段 | 插入第一段 `[null, null) → M`：对过去全部生效（过去这个字符串一律是「未知」、从未扣过钱） | 201 |
| 有未截断的段，且指向 M | 什么都不写 | 200 |
| 有未截断的段，指向别的模型 N | 截断当前段于 `t`，插入 `[t, null) → M`。`t` 之前发生的事件永远按 N | 201 |
| 所有段都已截断（撤销过），最后一段止于 `t0` | 插入 `[t0, null) → M`，补上撤销以来的空档 | 201 |

- 字符串与同供应商下某个模型的 `code` 相同：409 `AI_MODEL_ALIAS_TAKEN`，不写。
- 写了新段时同一事务写一条 `AI_MODEL_ALIAS_MAP`，并在提交前复查该字符串的全部段首尾相接、只有第一段
  `effective_from` 为空；不满足就整体回滚（500）。
- 同一秒内对同一字符串连续两次改映射（或改映射后立刻撤销）时，当前段的起点可能已经 ≥ 这一次的 `t`；这时
  截断点取「当前段起点 + 1 秒」，仍是整秒、仍严格晚于此刻，段不会变成空区间。

**已经解析到某个模型的 `(字符串, 时刻)` 永远不会改成另一个模型**：映射的每一次变动只可能把某些时刻从「未知」
变成某个模型，或只影响 `t` 及以后发生的事件。

#### `POST …/{provider_id}/model-aliases/{alias_id}/retire` —— 撤销

请求体是 `{}`。`alias_id` 必须是这个供应商下**当前未截断**的那一段，否则 404 `AI_MODEL_ALIAS_NOT_FOUND`、
不写。成功：200，截断于 `t`（取法同映射），同一事务写一条 `AI_MODEL_ALIAS_RETIRE`。`t` 起发生的事件
解析为「未知」（计费侧进 `MODEL_UNKNOWN`，不扣费、可见）。

### 审计

八个动作都与目录写入同一事务，不写 outbox；操作者带 ip 与 user agent。前后状态里指向一律用模型 `code`，
不用内部 id。

| `action` | `entity_type` / `entity_id` | `before_state` | `after_state` |
| --- | --- | --- | --- |
| `USAGE_METER_TYPE_CREATE` | `usage_meter_type` / 类型的 `id` | — | `code`、`display_name`、`payload_shape`、`unit`、`quantity_kind`、`status`、`component_code` |
| `USAGE_METER_TYPE_UPDATE` | 同上 | 变化的字段的旧值 | 变化的字段的新值 |
| `AI_PROVIDER_CREATE` | `ai_provider` / 供应商的 `id` | — | `code`、`display_name`、`status` |
| `AI_PROVIDER_UPDATE` | 同上 | 变化的字段的旧值 | 变化的字段的新值 |
| `AI_MODEL_CREATE` | `ai_model` / 模型的 `id` | — | `provider_code`、`code`、`display_name`、`status` |
| `AI_MODEL_UPDATE` | 同上 | 变化的字段的旧值 | 变化的字段的新值 |
| `AI_MODEL_ALIAS_MAP` | `ai_model_alias` / 新段的 `id` | 被截断那一段的 `model_code` 与 `effective_to`（截断前为 `null`）；没有被截断的段时为空 | `provider_code`、`alias`、`model_code`（新段的目标）、`effective_from` |
| `AI_MODEL_ALIAS_RETIRE` | `ai_model_alias` / 被截断那一段的 `id` | `effective_to`（`null`） | `effective_to` |

「指向相同」的映射与无变化的 PATCH 不写审计。

### 解析（计费侧调用，本任务不接线）

`app/repositories/ai_catalog.py` 的 `resolve_model(session, provider_code, model_code, occurred_at)`：按「模型代码
精确匹配 → 在 `occurred_at` 那一刻生效的别名段」返回模型，都不中返回 `None`。不做大小写或任何规范化；不看
供应商与模型的状态。它对供应商行加共享锁（`FOR SHARE`），模型与别名也用加锁读，锁持有到**调用方**的事务
提交。计费侧（T-H）必须在写事件快照、扣费的同一事务里调用它，并只处理 `is_due(occurred_at, now)` 为真的
事件（`now` 在它拿到锁之后取）；更晚的留到下一轮。契约全文见设计 §2「对下游任务的契约」与
[TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-025 记录段。

---

## 管理端供应商价格

设计依据：设计闸门 #177 `APPROVED: design v4`，全文见
[design/AIH-TASK-026-provider-prices.md](design/AIH-TASK-026-provider-prices.md)（spec §14、§15.1、§17、§66、§74.1、
§80）。实现登记为 AIH-TASK-026。表结构见 [database-schema.md](database-schema.md) 的「供应商成本价」。

一个**价格版本**是某个（供应商, 模型）的一版**成本价**：原币种（通常 USD）、来源说明、若干价格分量。状态
`DRAFT → PUBLISHED → RETIRED`，草稿也可以 `DISCARDED`。已发布的版本在 `[effective_from, effective_to)` 内生效，
同一（供应商, 模型）的区间首尾相接、不重叠，只在末尾追加。**成本价，原币种，客户不可见**：只有这一组管理端
接口。**不含** FX 换算、成本计算、试算、价格同步与前端。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/admin/provider-prices` | — | 200，版本分页 | 401 / 403 / 404 / 422 / 503 |
| `POST /api/v1/admin/provider-prices` | 见下 | 201，版本（草稿） | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/provider-prices/{price_version_id}` | — | 200，版本 | 401 / 403 / 404 / 503 |
| `PATCH /api/v1/admin/provider-prices/{price_version_id}` | 见下 | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/provider-prices/{price_version_id}/publish` | 见下 | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/provider-prices/{price_version_id}/retire` | `{"reason": …}` | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/provider-prices/{price_version_id}/discard` | `{}` | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |

只有 ADMIN 能调（处理函数第一条语句就是鉴权）。路径里的 `price_version_id` 是版本的 `public_id`；响应里没有内部
自增 id，人一律用登录邮箱表示。所有请求体都拒绝多余字段（422）。**没有删除接口**：草稿只能丢弃，版本行永不删除。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `PRICE_VERSION_NOT_FOUND` | 路径里的版本不存在 | 否 |
| 404 | `AI_PROVIDER_NOT_FOUND` | 请求体或筛选里的供应商不存在 | 否 |
| 404 | `AI_MODEL_NOT_FOUND` | 模型不存在，或不属于那个供应商（两者一模一样） | 否 |
| 404 | `USAGE_METER_COMPONENT_NOT_FOUND` | `component_code` 不是目录里的计价分量（大小写精确比较） | 否 |
| 409 | `PRICE_VERSION_NOT_DRAFT` | 编辑或丢弃一个已发布的版本 | 否 |
| 409 | `PRICE_VERSION_INCOMPLETE` | 发布时完整性不满足；`message` 列出缺的分量代码 | 否 |
| 409 | `CATALOG_ITEM_RETIRED` | 供应商、模型或某个分量所属的计量类型已停用（建草稿、改草稿、发布时检查） | 否 |
| 409 | `PRICE_VERSION_NOT_RETIRABLE` | 退役一个已被后继截断的历史版本，或退役草稿 | 否 |
| 409 | `PRICE_VERSION_FINAL` | 对已退役 / 已丢弃的版本做任何写操作 | 否 |
| 409 | `EFFECTIVE_FROM_CONFLICT` | 生效时刻不晚于末尾版本的起点，或早于它的尽头；不指定时刻而末尾版本尚未开始（见「发布」） | 否 |
| 422 | `EFFECTIVE_FROM_IN_PAST` | 请求的生效时刻早于 `t`（不许回溯） | 否 |
| 422 | `VALIDATION_ERROR` | 格式、精度、正数、分量个数、多余字段 | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误（含发布 / 退役后区间复查不通过、锁等待超时）；整个事务回滚 | 否 |

### 字段规则

| 字段 | 规则 |
| --- | --- |
| `provider_id` / `model_id` | 供应商与模型的 `public_id`；模型必须属于该供应商 |
| `source_currency` | ISO 4217 大写三字母，`^[A-Z]{3}$`（`usd` 是 422）。可以是 `MYR` |
| `source_reference` | 去首尾空白后 1–255：价格出处（例如「供应商价格页，查看于 2026-09-29」）。不要写合同价 |
| `components` | 1–64 个（超出是 422），同一版本里 `component_code` 不重复（重复是 422） |
| `components[].component_code` | 目录里的计价分量代码，例如 `LLM_INPUT_TOKEN`、`EMBEDDING_TOKEN` |
| `components[].unit_quantity` | 多少个计量单位对应一个 `rate_amount`，例如 `"1000000"` |
| `components[].rate_amount` | 原币种单价 |
| `components[].metadata` | 可选，JSON 对象；只作备注（例如档位名），**计价不读它** |

`unit_quantity` 与 `rate_amount` **只收 JSON 字符串**，正数，`^[0-9]{1,12}(\.[0-9]{1,8})?$`：JSON 数字、`0`、负号、
正号、指数写法、逗号、空白一律 422；**超过 8 位小数是 422，不舍入**。响应里两者都是恰好 8 位小数的字符串。

### 版本对象

```json
{
  "id": "00000000-0000-4000-8000-000000000000",
  "provider_id": "00000000-0000-4000-8000-000000000000",
  "provider_code": "anthropic",
  "model_id": "00000000-0000-4000-8000-000000000000",
  "model_code": "claude-x",
  "source_currency": "USD",
  "source_type": "MANUAL",
  "source_reference": "Fictional price sheet, viewed 2026-09-29",
  "status": "PUBLISHED",
  "effective_from": null,
  "effective_to": null,
  "components": [
    {
      "component_code": "LLM_INPUT_TOKEN",
      "meter_type_code": "LLM_TOKEN",
      "unit": "TOKEN",
      "unit_quantity": "1000000.00000000",
      "rate_amount": "1.11111111",
      "metadata": null,
      "created_at": "2026-09-29T08:30:00"
    }
  ],
  "created_by_email": "admin@example.com",
  "approved_by_email": "admin@example.com",
  "created_at": "2026-09-29T08:30:00",
  "updated_at": "2026-09-29T08:30:00",
  "approved_at": "2026-09-29T08:30:00"
}
```

（示例里的价格是虚构值。）

| 字段 | 说明 |
| --- | --- |
| `source_type` | 目前只有 `MANUAL`；`SYNC` 保留不用：V1 不做供应商价格同步（[ADR-0016](adr/ADR-0016-no-provider-price-sync.md)） |
| `status` | `DRAFT` / `PUBLISHED` / `RETIRED` / `DISCARDED` |
| `effective_from` | 草稿为 `null`；已发布时 `null` 只有一种含义：发布时该（供应商, 模型）没有区间非空的已发布版本、且未指定生效时刻 =「一直以来」 |
| `effective_to` | `null` = 仍生效（或尚未发布）。`effective_from == effective_to` 是空区间（被撤销的预约，或同一秒里发布又退役），永不生效，只出现在 `RETIRED` 上 |
| `components` | `component_code` 升序；`meter_type_code` / `unit` 是分量所属计量类型与它的单位 |
| `created_by_email` / `approved_by_email` | 建草稿人与发布人的登录邮箱；未发布时 `approved_by_email`、`approved_at` 为 `null` |

时间都是不带时区的 UTC，精确到秒。

#### `GET /api/v1/admin/provider-prices` —— 版本列表

按供应商 `code`、模型 `code`、`effective_from`（`null` 在前，含草稿）排序，每项带分量。查询参数：`provider_id`、
`model_id`（`public_id`，最长 64）、`status=DRAFT|PUBLISHED|RETIRED|DISCARDED`，以及[分页](#分页spec-108)。
筛选里的供应商不存在是 404 `AI_PROVIDER_NOT_FOUND`；模型不存在（或同时给了供应商而模型不属于它）是 404
`AI_MODEL_NOT_FOUND`。

#### `POST /api/v1/admin/provider-prices` —— 建草稿

请求体：`provider_id`、`model_id`、`source_currency`、`source_reference`、`components`（都必填）。201；同一事务写
版本、分量与一条 `PROVIDER_PRICE_CREATE`。草稿**可以不完整**：完整性在发布时校验。供应商、模型或分量所属计量类型
已停用：409 `CATALOG_ITEM_RETIRED`。不锁供应商行；重发会建出两个草稿（草稿不影响计费，丢弃多余的即可）。

#### `PATCH /api/v1/admin/provider-prices/{price_version_id}` —— 改草稿

只收 `source_currency`、`source_reference`、`components`，至少一个，都不许是 `null`；`components` 是**整体替换**。
带 `provider_id`、`model_id`、`status`、`effective_from` 或任何多余字段是 422。只对草稿：已发布 409
`PRICE_VERSION_NOT_DRAFT`，已退役 / 已丢弃 409 `PRICE_VERSION_FINAL`。目录检查同建草稿。**没有实际变化**（分量
按代码、数值与备注比较，`1000000` 与 `1000000.0` 相同）：200，什么都不写；有变化时写一条 `PROVIDER_PRICE_UPDATE`。

#### `POST /api/v1/admin/provider-prices/{price_version_id}/publish` —— 发布

请求体：可选 `effective_from`，RFC 3339 且**必须带时区**（`2026-10-01T00:00:00Z`、`2026-10-01T08:00:00+08:00`）；
换算成 UTC 后必须是整秒（`.000` 可以，`.5` 是 422）。不带或 `null` = 不指定。

在供应商行排他锁内完成：拿到锁之后取 `t` = 服务端当前时间**向上**取整到下一个整秒（恰好整秒时取下一秒），所以
`t` 严格晚于此刻。设该（供应商, 模型）**区间非空**的已发布（`PUBLISHED` / `RETIRED`）版本中 `effective_from`
最晚的一个为末尾版本 L（空区间不参与时间线）：

| 情形 | 本版本的 `effective_from` | 对 L 做什么 |
| --- | --- | --- |
| 没有 L，不指定 | `null`（一直以来：此前该模型的事件一律无价、从未扣过钱；撤销了唯一的预约之后也是这样） | — |
| 没有 L，指定 F | F | — |
| L 未截断且已开始（起点为 `null` 或早于 `t`），不指定 | `t` | L 截断于 `t` |
| L 未截断且尚未开始（起点不早于 `t`：预约的，或同一秒里刚发布的），不指定 | 409 `EFFECTIVE_FROM_CONFLICT`，什么都不写：先撤销预约、指定晚于它起点的时刻，或下一秒再发 | — |
| L 未截断，指定 F | F（必须晚于 L 的起点，否则 409 `EFFECTIVE_FROM_CONFLICT`） | L 截断于 F |
| L 已截断或已退役，尽头 E | `max(E, F 或 t)`；F 早于 E 是 409 | —（退役留下的空档不回填） |

- 指定的 F 早于 `t`：422 `EFFECTIVE_FROM_IN_PAST`。F 等于 `t` 可以。
- 完整性：至少一个分量；**出现的计量类型，它的全部分量都必须出现**（例如出现 `LLM_TOKEN` 就必须有输入、输出、
  缓存写入、缓存读取四个价）。不满足：409 `PRICE_VERSION_INCOMPLETE`，`message` 列出缺的分量。
- 目录已停用：409 `CATALOG_ITEM_RETIRED`。已退役 / 已丢弃：409 `PRICE_VERSION_FINAL`。
- **已发布再发布**：200，返回当前版本，什么都不写（幂等；请求体里的 `effective_from` 被忽略）。
- 成功时同一事务写：（需要时）截断 L、本版本改为已发布（`approved_by` / `approved_at` 为发布人与发布时刻）、复查
  区间首尾相接、一条 `PROVIDER_PRICE_PUBLISH`；复查不通过整体回滚（500）。

**一个时刻一旦取到某个版本，以后永远取到同一个版本**：发布只影响 `t` 及以后（或第一个版本把「无价」变成「有价」）。

#### `POST /api/v1/admin/provider-prices/{price_version_id}/retire` —— 退役

请求体：`reason`，去首尾空白后 1–255（记在审计的 `reason` 上）。在供应商行排他锁内完成，`t` 取法同发布：

| 被退役的版本 | 做什么 |
| --- | --- |
| 未截断、已开始生效（起点为 `null` 或 ≤ `t`） | `effective_to = t`、`RETIRED`：`t` 起发生的事件无价（计费侧 `PRICING_ERROR`），`t` 之前照旧。起点恰好是 `t`（同一秒里发布又退役）时得到空区间 `[t, t)`，前一个版本不恢复 |
| 未截断、尚未开始（预约的，起点 > `t`） | `effective_to = effective_from`（空区间，永不生效）、`RETIRED`；前一个版本若仍是 `PUBLISHED` 且正是被它截断的（终点等于它的起点），恢复为未截断（撤销预约）；以退役结束于那一刻的不恢复（退役不回填） |
| 已被后继截断的历史版本、草稿 | 409 `PRICE_VERSION_NOT_RETIRABLE` |
| 已退役 / 已丢弃 | 409 `PRICE_VERSION_FINAL` |

同一事务写版本、（需要时）被恢复的前一个版本、复查与一条 `PROVIDER_PRICE_RETIRE`。退役的版本在它自己的区间里照样
取得到（已经发生的用量照样算钱）。要纠正历史价格走 Phase 8 的 reprocess，不在这里。

#### `POST /api/v1/admin/provider-prices/{price_version_id}/discard` —— 丢弃草稿

请求体是 `{}`。草稿 → `DISCARDED`，行留着（不删除），写一条 `PROVIDER_PRICE_DISCARD`。已发布 409
`PRICE_VERSION_NOT_DRAFT`；已退役 / 已丢弃 409 `PRICE_VERSION_FINAL`。不看目录状态。

### 审计

五个动作都与写入同一事务，不写 outbox；操作者带 ip 与 user agent。`entity_type` = `provider_price_version`，
`entity_id` = 版本的 `id`。供应商、模型、分量一律用 `code`，被截断 / 被恢复的版本用 `public_id`，发布人用邮箱。
审计里有价格：管理员可见的业务数据，不是秘密；应用日志不打印分量明细。

| `action` | `before_state` | `after_state` |
| --- | --- | --- |
| `PROVIDER_PRICE_CREATE` | — | `provider_code`、`model_code`、`source_currency`、`source_type`、`source_reference`、`status`、`components`（每项 `component_code`、`unit_quantity`、`rate_amount`） |
| `PROVIDER_PRICE_UPDATE` | 变化的字段的旧值；分量变了时是整组旧分量 | 变化的字段的新值；分量变了时是整组新分量 |
| `PROVIDER_PRICE_DISCARD` | `status`（`DRAFT`） | `status`（`DISCARDED`） |
| `PROVIDER_PRICE_PUBLISH` | `status`（`DRAFT`）；截断了前一个版本时 `truncated_version`：它的 `id` 与原 `effective_to`（`null`） | `status`、`effective_from`、`effective_to`、`approved_by_email`、`approved_at`；截断了前一个版本时 `truncated_version`：它的 `id` 与新的 `effective_to` |
| `PROVIDER_PRICE_RETIRE` | `status`、`effective_from`、`effective_to`；恢复了前一个版本时 `restored_version`：它的 `id` 与原 `effective_to` | `status`、`effective_from`、`effective_to`；恢复了前一个版本时 `restored_version`：它的 `id` 与 `effective_to`（`null`）。`reason` 记在审计行的 `reason` 上 |

「已发布再发布」与无变化的 PATCH 不写审计。只有 `PROVIDER_PRICE_PUBLISH` 在 spec §66 的清单里，其余四个按先例补上
（见 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-026 记录段）。

### 取价（计费侧调用，本任务不接线）

`app/repositories/provider_prices.py` 的 `resolve_provider_price(session, provider_id, model_id, occurred_at)`：
参数是 `resolve_model` 返回的模型的内部 `provider_id` / `id` 与不带时区的 UTC `occurred_at`；返回状态为
`PUBLISHED` 或 `RETIRED`、且 `effective_from ≤ occurred_at < effective_to`（`null` 端不比）的版本及其分量
（`component_code`、`quantity_field`、`unit_quantity`、`rate_amount`，`component_code` 升序），没有就是 `None`
（计费侧 `PRICING_ERROR`，缺价不按 0 算）。版本与分量都是加锁读（`FOR SHARE`），锁持有到**调用方**的事务提交；
计费侧必须在同一个计费事务里**先** `resolve_model`（它对供应商行加共享锁）**再**调用它，并把返回的版本 id 写进事件
快照。契约全文见设计 §2「对下游任务的契约」与 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-026 记录段。

---

## 管理端定价规则

设计依据：设计闸门 #178 `APPROVED: design v4`，全文见
[design/AIH-TASK-027-pricing-rules.md](design/AIH-TASK-027-pricing-rules.md)（spec §14、§15、§15.1、§16、§59、§66、
§74.3、§80、§89、§113；ADR-0008）。实现登记为 AIH-TASK-027。表结构见 [database-schema.md](database-schema.md) 的
「客户定价规则」；八级顺序与下落语义见 [pricing-engine.md](pricing-engine.md) 的「规则」。项目作用域（三个项目级、
请求与筛选的 `project_id`、视图的 `project_id` / `project_name`）依据设计闸门 #507 `APPROVED: design v4`，全文见
[design/AIH-TASK-136-pricing-project-scope.md](design/AIH-TASK-136-pricing-project-scope.md)；接口实现登记为 AIH-TASK-139。

一条**定价规则**决定客户被扣多少钱：一个**范围**（spec §16 的八级之一）加一种**策略**（spec §15）——

- `MARKUP`：MYR 估算成本 × `markup_multiplier`；
- `FIXED_RATE`：Acuven 自定的 MYR 分量价（`components`），与供应商成本无关。

**价格一律是 MYR 含税价（tax-inclusive，ADR-0008）**：FIXED_RATE 的 `rate_amount` 是含税单价；倍数乘出来的就是含税
计费额（倍数本身没有「含税」与否之分）。本任务不存税额，录错不会报错（ADR-0008 已接受的代价）。

状态 `DRAFT → PUBLISHED → RETIRED`，草稿也可以 `DISCARDED`。已发布的规则在 `[effective_from, effective_to)` 内生效；
同一范围的区间首尾相接、不重叠，只在末尾追加；**只有 `GLOBAL` 范围的第一条可以对过去生效**。倍数（即 markup）只在
管理端可见（INV-7）。**不含**计费额计算、舍入、试算、税额与前端。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/admin/pricing-rules` | — | 200，规则分页 | 401 / 403 / 404 / 422 / 503 |
| `POST /api/v1/admin/pricing-rules` | 见下 | 201，规则（草稿） | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/pricing-rules/{rule_id}` | — | 200，规则 | 401 / 403 / 404 / 503 |
| `PATCH /api/v1/admin/pricing-rules/{rule_id}` | 见下 | 200，规则 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/pricing-rules/{rule_id}/publish` | 见下 | 200，规则 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/pricing-rules/{rule_id}/retire` | `{"reason": …}` | 200，规则 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/pricing-rules/{rule_id}/discard` | `{}` | 200，规则 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |

只有 ADMIN 能调（处理函数第一条语句就是鉴权）。路径里的 `rule_id` 是规则的 `public_id`；客户用 `customer_id`（租户
的 `public_id`），项目用 `project_id`（项目的 `public_id`）；响应里没有内部自增 id，人一律用登录邮箱表示。所有请求体都拒绝多余字段（422）。**没有删除接口**：
草稿只能丢弃，规则行永不删除。spec §89 没有列发布接口（§66 有 `PRICING_PUBLISH`），这里按 §89「允许调整命名」补上。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `PRICING_RULE_NOT_FOUND` | 路径里的规则不存在 | 否 |
| 404 | `CUSTOMER_NOT_FOUND` | 请求体或筛选里的客户不存在 | 否 |
| 404 | `PROJECT_NOT_FOUND` | 请求体或筛选里的 `project_id` 不存在，或不属于同时给的 `customer_id`（两者一模一样）；客户本身不存在时先报 `CUSTOMER_NOT_FOUND` | 否 |
| 404 | `AI_PROVIDER_NOT_FOUND` | 请求体或筛选里的供应商不存在 | 否 |
| 404 | `AI_MODEL_NOT_FOUND` | 模型不存在，或不属于那个供应商（两者一模一样） | 否 |
| 404 | `USAGE_METER_COMPONENT_NOT_FOUND` | `component_code` 不是目录里的计价分量 | 否 |
| 409 | `PRICING_RULE_NOT_DRAFT` | 编辑或丢弃一条已发布的规则 | 否 |
| 409 | `PRICING_RULE_INCOMPLETE` | 发布 FIXED_RATE 规则时完整性不满足；`message` 列出缺的分量代码 | 否 |
| 409 | `CATALOG_ITEM_RETIRED` | 规则引用的供应商、模型或某个分量所属的计量类型已停用（建草稿、改草稿、发布时检查） | 否 |
| 409 | `PRICING_RULE_NOT_RETIRABLE` | 停用一条已被后继截断的历史规则，或停用草稿 | 否 |
| 409 | `PRICING_RULE_FINAL` | 对已停用 / 已丢弃的规则做任何写操作 | 否 |
| 409 | `EFFECTIVE_FROM_CONFLICT` | 生效时刻不晚于该范围末尾规则的起点，或早于它的尽头；不指定时刻而末尾规则尚未开始 | 否 |
| 422 | `EFFECTIVE_FROM_IN_PAST` | 请求的生效时刻早于 `t`（不许回溯） | 否 |
| 422 | `VALIDATION_ERROR` | 范围字段与 `priority_scope` 不匹配、策略与字段混合、格式、精度、正数、多余字段；列表筛选只给 `project_id` 不给 `customer_id` | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误（含发布 / 停用后区间复查不通过、锁等待超时）；整个事务回滚 | 否 |

### 范围（spec §16，从高到低）

| `priority_scope` | `customer_id` | `project_id` | `provider_id` | `model_id` |
| --- | --- | --- | --- | --- |
| `PROJECT_PROVIDER_MODEL` | 必填 | 必填 | 必填 | 必填 |
| `PROJECT_PROVIDER` | 必填 | 必填 | 必填 | 不许给 |
| `PROJECT` | 必填 | 必填 | 不许给 | 不许给 |
| `CUSTOMER_PROVIDER_MODEL` | 必填 | 不许给 | 必填 | 必填 |
| `CUSTOMER_PROVIDER` | 必填 | 不许给 | 必填 | 不许给 |
| `CUSTOMER` | 必填 | 不许给 | 不许给 | 不许给 |
| `GLOBAL_PROVIDER_MODEL` | 不许给 | 不许给 | 必填 | 必填 |
| `GLOBAL` | 不许给 | 不许给 | 不许给 | 不许给 |

多给或少给都是 422 `VALIDATION_ERROR`（`null` 等同不给）；§16 之外的组合（例如全局 + 供应商不带模型）写不进去，数据库
的 CHECK 也拒绝。项目必须属于给出的客户（不存在或属于另一个客户：404 `PROJECT_NOT_FOUND`，数据库的复合外键也保证）；
模型必须属于给出的供应商。客户的账户状态不限：停用的客户也可以预先配置价格。三个项目级排在客户级之前：一条项目级规则只给
**这个项目**的事件计费；项目没有项目级规则时，它的事件从客户级开始选，与不分项目时相同。

### 字段规则

| 字段 | 规则 |
| --- | --- |
| `strategy` | `MARKUP` 或 `FIXED_RATE` |
| `markup_multiplier` | 只有 MARKUP 有，且必填；**乘 MYR 估算成本，得到含税计费额** |
| `components` | 只有 FIXED_RATE 有，且必填（草稿可以是空列表：完整性在发布时校验）；0–64 个，`component_code` 不重复 |
| `components[].component_code` | 目录里的计价分量代码，例如 `LLM_INPUT_TOKEN`、`AUDIO_SECOND` |
| `components[].unit_quantity` | 多少个计量单位对应一个 `rate_amount`，例如 `"1000000"` |
| `components[].rate_amount` | **MYR 含税单价**（tax-inclusive）；币种固定为 MYR，请求里不收 `currency` |

MARKUP 带 `components`、FIXED_RATE 带 `markup_multiplier`、MARKUP 不带倍数、FIXED_RATE 不带 `components`：一律 422
（混合的规则数据库也拒绝：CHECK 与复合外键）。`markup_multiplier`、`unit_quantity`、`rate_amount` **只收 JSON 字符串**，
正数，`^[0-9]{1,12}(\.[0-9]{1,8})?$`：JSON 数字、`0`、负号、正号、指数写法、空白一律 422；**超过 8 位小数是 422，
不舍入**。响应里都是恰好 8 位小数的字符串。

### 规则对象

```json
{
  "id": "00000000-0000-4000-8000-000000000000",
  "priority_scope": "CUSTOMER_PROVIDER_MODEL",
  "customer_id": "00000000-0000-4000-8000-000000000000",
  "project_id": null,
  "project_name": null,
  "provider_id": "00000000-0000-4000-8000-000000000000",
  "provider_code": "anthropic",
  "model_id": "00000000-0000-4000-8000-000000000000",
  "model_code": "claude-x",
  "strategy": "FIXED_RATE",
  "markup_multiplier": null,
  "status": "PUBLISHED",
  "effective_from": "2026-09-29T08:30:01",
  "effective_to": null,
  "components": [
    {
      "component_code": "LLM_INPUT_TOKEN",
      "meter_type_code": "LLM_TOKEN",
      "unit": "TOKEN",
      "unit_quantity": "1000000.00000000",
      "rate_amount": "1.11111111",
      "currency": "MYR",
      "created_at": "2026-09-29T08:30:00"
    }
  ],
  "created_by_email": "admin@example.com",
  "approved_by_email": "admin@example.com",
  "created_at": "2026-09-29T08:30:00",
  "updated_at": "2026-09-29T08:30:00",
  "approved_at": "2026-09-29T08:30:00"
}
```

（示例里的价格是虚构值，MYR 含税。）

| 字段 | 说明 |
| --- | --- |
| `customer_id` / `project_id` / `provider_id` / `model_id` | 按 `priority_scope` 有值，其余为 `null`；`provider_code` / `model_code` 同理 |
| `project_name` | 项目名；与 `project_id` 一样只在三个项目级有值，其余五级为 `null` |
| `markup_multiplier` | MARKUP 的倍数；FIXED_RATE 为 `null` |
| `status` | `DRAFT` / `PUBLISHED` / `RETIRED` / `DISCARDED` |
| `effective_from` | 草稿为 `null`；已发布时 `null` 只有一种含义：`GLOBAL` 范围的第一条、未指定生效时刻 =「一直以来」 |
| `effective_to` | `null` = 仍生效（或尚未发布）。`effective_from == effective_to` 是空区间（被撤销的预约，或同一秒里发布又停用），永不命中，只出现在 `RETIRED` 上 |
| `components` | FIXED_RATE 的分量，`component_code` 升序；MARKUP 为空列表 |

时间都是不带时区的 UTC，精确到秒。

#### `GET /api/v1/admin/pricing-rules` —— 规则列表（spec §59「查看价格历史」）

按范围（§16 的顺序，三个项目级在最前；同一级里同一范围的聚在一起）、`effective_from`（`null` 在前，含草稿）排序，每项
带分量。查询参数：`priority_scope`、`customer_id`、`project_id`、`provider_id`、`model_id`（`public_id`，最长 64）、
`status=DRAFT|PUBLISHED|RETIRED|DISCARDED`，以及[分页](#分页spec-108)。`project_id` **只能与 `customer_id` 一起给**
（单独给 422 `VALIDATION_ERROR`），只返回该项目的规则。筛选里的客户不存在 404 `CUSTOMER_NOT_FOUND`；项目不存在或不属于
该客户 404 `PROJECT_NOT_FOUND`；供应商不存在 404 `AI_PROVIDER_NOT_FOUND`；模型不存在（或同时给了供应商而模型不属于它）
404 `AI_MODEL_NOT_FOUND`。几个都不对时按这个顺序报第一个。

#### `POST /api/v1/admin/pricing-rules` —— 建草稿

请求体：`priority_scope`、按范围给的 `customer_id` / `project_id` / `provider_id` / `model_id`（见上面的范围表）、
`strategy`、`markup_multiplier`（MARKUP）或 `components`（FIXED_RATE）。范围字段不匹配 422；客户不存在 404
`CUSTOMER_NOT_FOUND`，项目不存在或不属于该客户 404 `PROJECT_NOT_FOUND`，之后才查供应商与模型。201；同一事务写规则、
分量与一条 `PRICING_CREATE`。草稿**可以不完整**。
供应商、模型或分量所属计量类型已停用：409 `CATALOG_ITEM_RETIRED`。不拿规则锁；重发会建出两个草稿（草稿不影响计费，
丢弃多余的即可）。

#### `PATCH /api/v1/admin/pricing-rules/{rule_id}` —— 改草稿（spec §89）

只收 `strategy`、`markup_multiplier`、`components`，至少一个，都不许是 `null`；`components` 是**整体替换**。**范围
字段不可改**（带 `priority_scope`、`customer_id`、`project_id`、`provider_id`、`model_id` 是 422；改范围请新建）。与规则现状合起来：

- 改成（或仍是）MARKUP：倍数取请求里的，没给就沿用原来的（原本是 FIXED_RATE 而没给倍数：422）；带 `components` 422；
  原有分量全部删掉；
- 改成（或仍是）FIXED_RATE：带 `markup_multiplier` 422；倍数清空；分量取请求里的，没给就沿用原来的（原本是 MARKUP
  则为空）。

只对草稿：已发布 409 `PRICING_RULE_NOT_DRAFT`，已停用 / 已丢弃 409 `PRICING_RULE_FINAL`。目录检查同建草稿。**没有
实际变化**（分量按代码与数值比较，`1.5` 与 `1.50000000` 相同）：200，什么都不写；有变化时写一条 `PRICING_UPDATE`。

#### `POST /api/v1/admin/pricing-rules/{rule_id}/publish` —— 发布

请求体：可选 `effective_from`，RFC 3339 且**必须带时区**；换算成 UTC 后必须是整秒。不带或 `null` = 不指定。

在 `pricing_rule_locks` 那一行的排他锁（`SELECT … FOR UPDATE`）内完成：拿到锁之后取 `t` = 服务端当前时间**向上**取整
到下一个整秒。每个范围（`scope_key`）是一条只在末尾追加的时间线；设该范围**区间非空**的已发布规则中 `effective_from`
最晚的一条为末尾规则 L：

| 情形 | 本规则的 `effective_from` | 对 L 做什么 |
| --- | --- | --- |
| `GLOBAL` 范围、该范围从没有已发布规则，不指定 | `null`（一直以来：此前未被更高级覆盖的时刻都没有规则、从未扣过钱） | — |
| 其他范围（或 `GLOBAL` 已有过已发布规则）、没有 L，不指定 | `t`（**不回溯**：回溯会让已按更低一级计过费的时刻改选这一级） | — |
| 没有 L，指定 F | F | — |
| L 未截断且已开始，不指定 | `t` | L 截断于 `t` |
| L 未截断且尚未开始，不指定 | 409 `EFFECTIVE_FROM_CONFLICT`，什么都不写 | — |
| L 未截断，指定 F | F（必须晚于 L 的起点，否则 409） | L 截断于 F |
| L 已截断或已停用，尽头 E | `max(E, F 或 t)`；F 早于 E 是 409 | —（停用留下的空档不回填） |

- 指定的 F 早于 `t`：422 `EFFECTIVE_FROM_IN_PAST`。F 等于 `t` 可以。
- FIXED_RATE 的完整性：至少一个分量；**出现的计量类型，它的全部分量都必须出现**（出现 `LLM_TOKEN` 就必须有输入、输出、
  缓存写入、缓存读取四个价）。不满足：409 `PRICING_RULE_INCOMPLETE`。MARKUP 只需倍数（数据库已保证 > 0）。
- 目录已停用：409 `CATALOG_ITEM_RETIRED`。已停用 / 已丢弃：409 `PRICING_RULE_FINAL`。
- **已发布再发布**：200，返回当前规则，什么都不写（幂等）。
- 成功时同一事务写：（需要时）截断 L、本规则改为已发布、复查该范围的区间、一条 `PRICING_PUBLISH`；复查不通过整体
  回滚（500）。

**一个（租户, 供应商, 模型, 时刻）一旦选到某条规则，以后永远选到同一条**（原本无规则的时刻除外）：发布只影响 `t` 及
以后，只有全局默认的第一条把「无规则」变成「有规则」。

#### `POST /api/v1/admin/pricing-rules/{rule_id}/retire` —— 停用（spec §59「disable rule」）

请求体：`reason`，去首尾空白后 1–255（记在审计的 `reason` 上）。在规则锁内完成，`t` 取法同发布：

| 被停用的规则 | 做什么 |
| --- | --- |
| 当前末尾、已开始生效（起点为 `null` 或 ≤ `t`） | `effective_to = t`、`RETIRED`：`t` 起该范围不再命中，事件**下落到更低一级**（或无规则 → 计费侧 `PRICING_ERROR`） |
| 当前末尾、尚未开始（预约的，起点 > `t`） | `effective_to = effective_from`（空区间，永不命中）、`RETIRED`；前一条若仍是 `PUBLISHED` 且正是被它截断的，恢复为未截断（撤销预约） |
| 已被后继截断的历史规则、草稿 | 409 `PRICING_RULE_NOT_RETIRABLE` |
| 已停用 / 已丢弃 | 409 `PRICING_RULE_FINAL` |

停用后的空档不回填：停用的意思就是「此后这一级不再适用」。停用的规则在它自己的区间里照样命中。

#### `POST /api/v1/admin/pricing-rules/{rule_id}/discard` —— 丢弃草稿

请求体是 `{}`。草稿 → `DISCARDED`，行留着（不删除），写一条 `PRICING_DISCARD`。已发布 409 `PRICING_RULE_NOT_DRAFT`；
已停用 / 已丢弃 409 `PRICING_RULE_FINAL`。

### 审计

五个动作都与写入同一事务，不写 outbox；操作者带 ip 与 user agent。`entity_type` = `pricing_rule`，`entity_id` = 规则
的 `id`。范围里客户用租户 `public_id`（`customer_id`），项目用项目 `public_id`（`project_id`，非项目级为 `null`），
供应商、模型、分量一律用 `code`，被截断 / 被恢复的规则用 `public_id`，发布人用邮箱；不含内部 id。审计里有倍数与单价：
管理员可见的业务数据；应用日志不打印分量明细。下表的「范围五项」是 `priority_scope`、`customer_id`、`project_id`、
`provider_code`、`model_code`。

| `action` | `before_state` | `after_state` |
| --- | --- | --- |
| `PRICING_CREATE` | — | 范围五项、`strategy`、`markup_multiplier`、`components`（每项 `component_code`、`unit_quantity`、`rate_amount`）、`status` |
| `PRICING_UPDATE` | 变化的字段（`strategy` / `markup_multiplier` / `components`）的旧值 | 变化的字段的新值（草稿的范围不可改，不带项目） |
| `PRICING_DISCARD` | `status`（`DRAFT`） | `status`（`DISCARDED`） |
| `PRICING_PUBLISH` | `status`（`DRAFT`）；截断了前一条时 `truncated_rule`：它的 `id` 与原 `effective_to`（`null`） | 范围五项、`strategy`、`markup_multiplier`、`components`、`status`、`effective_from`、`effective_to`、`approved_by_email`、`approved_at`；截断了前一条时 `truncated_rule`：它的 `id` 与新的 `effective_to` |
| `PRICING_RETIRE` | `status`、`effective_from`、`effective_to`；恢复了前一条时 `restored_rule`：它的 `id` 与原 `effective_to` | 范围五项、`status`、`effective_from`、`effective_to`；恢复了前一条时 `restored_rule`：它的 `id` 与 `effective_to`（`null`）。`reason` 记在审计行的 `reason` 上 |

「已发布再发布」与无变化的 PATCH 不写审计。`PRICING_CREATE` / `PRICING_UPDATE` / `PRICING_PUBLISH` 在 spec §66 的
清单里；`PRICING_RETIRE`、`PRICING_DISCARD` 按先例补上（见 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-027 记录段）。

### 解析（计费侧调用，本任务不接线）

`app/repositories/pricing_rules.py`：

- `lock_pricing_rules_shared(session)`：对 `pricing_rule_locks` 那一行取 `FOR SHARE`，持有到调用方的事务提交；
- `resolve_pricing_rule(session, tenant_id, project_id, provider_id, model_id, occurred_at)`：参数是事件的内部
  `tenant_id` 与 `project_id`（试算没给项目时为 `None`：前三级不查）、`resolve_model` 返回的模型的内部 `provider_id` /
  `id`，以及不带时区的 UTC `occurred_at`。按 `PROJECT_PROVIDER_MODEL → PROJECT_PROVIDER → PROJECT →
  CUSTOMER_PROVIDER_MODEL → CUSTOMER_PROVIDER → CUSTOMER → GLOBAL_PROVIDER_MODEL → GLOBAL` 逐级加锁读（`FOR SHARE`）
  该级范围内状态为 `PUBLISHED` 或 `RETIRED`、`effective_from ≤ occurred_at < effective_to` 的规则，**第一级命中即返回**
  （规则 + 分量；命中的 FIXED_RATE 规则缺事件所需分量也**不下落**），八级都没有返回 `None`（计费侧 `PRICING_ERROR`）。

计费事务里的顺序：`resolve_model`（供应商 S）→ `lock_pricing_rules_shared` → 价格与规则的加锁读 → 钱包 → 租户；返回
的规则内部 id 写进事件快照（`pricing_rule_id`）。契约全文见设计 §2「对下游任务的契约」与 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的
AIH-TASK-027 记录段。

---

## 管理端试算预览

设计依据：设计闸门 #179 `APPROVED: design v1`，全文见
[design/AIH-TASK-031-pricing-engine.md](design/AIH-TASK-031-pricing-engine.md)（spec §14、§15、§15.1、§16、§17.1、§59、
§80；ADR-0005、ADR-0008）。实现登记为 AIH-TASK-031。算法、舍入与错误顺序见 [pricing-engine.md](pricing-engine.md) 的
「计算」。

按显式的 `occurred_at` 试算一个用量：列出解析到的模型、价格版本、汇率版本、定价规则，每个分量的数量与未舍入的成本 /
客户分量价，以及未舍入与舍入后的三个金额（spec §59「preview calculation」）。**与计费同一套解析与计算代码**，只是不取
两张单行锁表的共享锁。**只读**：不写库、不写审计。只用已发布（`PUBLISHED` / `RETIRED`）的版本与规则，不能用草稿试算。
响应里有供应商成本、汇率与倍数，只在管理端（INV-7）。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST /api/v1/admin/pricing-preview` | 见下 | 200，试算结果（含错误状态） | 401 / 403 / 404 / 422 / 500 / 503 |

只有 ADMIN 能调（处理函数第一条语句就是鉴权）。

### 请求体

| 字段 | 规则 |
| --- | --- |
| `customer_id` | 客户（租户）的 `public_id`；不存在 404 `CUSTOMER_NOT_FOUND` |
| `project_id` | 可选，项目的 `public_id`；不存在或不属于该客户 404 `PROJECT_NOT_FOUND`。给了：按事件属于该项目解析（八级，与该项目的真实计费选到同一条规则）；不给：三个项目级不查，等价于「该客户一个没有项目级规则的项目」，结果与不分项目时相同 |
| `provider` | 供应商代码，`^[a-z0-9][a-z0-9_-]{0,63}$` |
| `model` | 模型代码或别名，`^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$`；按 `occurred_at` 解析（含别名段） |
| `usage_type` | 计量类型 `code`；不存在 404 `USAGE_METER_TYPE_NOT_FOUND` |
| `input_tokens` / `output_tokens` / `cache_creation_input_tokens` / `cache_read_input_tokens` | `LLM_TOKEN_FIELDS` 形态的类型（`LLM_TOKEN`）：四个都必填，JSON 整数，0–10¹²；其余类型不许出现 |
| `quantity` / `unit` | `QUANTITY` 形态的类型：`quantity` 必填，**JSON 字符串** `^[0-9]{1,12}(\.[0-9]{1,8})?$`（整数类型不许有小数部分，`"3.0"` 也拒绝）；`unit` 必须等于该类型的单位；`LLM_TOKEN` 不许出现 |
| `occurred_at` | 必填，RFC 3339 且**必须带时区**，最多 6 位小数秒；**可以是将来**（预约生效的价格与规则也能预览） |

与摄取同一套字段写法（[集成：用量事件摄取](#集成用量事件摄取)）：严格类型（`true` 不是整数，数字不是字符串），多余
字段 422。

### 响应

```json
{
  "status": "PRICED",
  "error_code": null,
  "model": {"provider": "anthropic", "model": "claude-x", "matched_via": "code"},
  "provider_price_version": {
    "id": "00000000-0000-4000-8000-000000000000",
    "source_currency": "USD",
    "effective_from": null,
    "effective_to": null
  },
  "fx_rate_version": {
    "id": "00000000-0000-4000-8000-000000000000",
    "rate": "4.4444444444",
    "observed_at": "2026-09-29T08:30:00"
  },
  "pricing_rule": {
    "id": "00000000-0000-4000-8000-000000000000",
    "priority_scope": "GLOBAL",
    "strategy": "MARKUP",
    "markup_multiplier": "2.00000000"
  },
  "components": [
    {
      "component_code": "LLM_CACHE_READ_TOKEN",
      "quantity": "3000",
      "provider_cost_unrounded": "0.00045",
      "customer_price_unrounded": null
    }
  ],
  "provider_source_cost_unrounded": "0.0177",
  "provider_source_cost": "0.01770000",
  "estimated_provider_cost_myr_unrounded": "0.07866666666588",
  "estimated_provider_cost_myr": "0.07866667",
  "billable_cost_unrounded": "0.15733333333176",
  "billable_cost": "0.15733333",
  "tax_inclusive": true
}
```

（示例里的价格、汇率与倍数是虚构值；`components` 只列了一项。）

| 字段 | 说明 |
| --- | --- |
| `status` | `PRICED` / `MODEL_UNKNOWN` / `PRICING_ERROR` / `FX_RATE_ERROR` |
| `error_code` | `PRICING_ERROR` 的细分码：`NO_PROVIDER_PRICE` / `MISSING_PROVIDER_COMPONENT` / `NO_PRICING_RULE` / `MISSING_RULE_COMPONENT`；其余状态为 `null` |
| `model` | 解析到的模型：`model` 是模型自己的代码（用别名试算时也是），`matched_via` 是 `code` 或 `alias` |
| `provider_price_version` | 生效的价格版本；`effective_from` / `effective_to` 为 `null` 表示「一直以来」/「仍生效」 |
| `fx_rate_version` | 原币不是 MYR 时生效的汇率版本，`rate` 是原值（1 单位原币 = 多少 MYR，不舍入）；原币是 MYR 时为 `null`（不查汇率） |
| `pricing_rule` | 命中的规则与它的 `priority_scope`（只有请求给了 `project_id` 才可能是三个项目级之一）；`markup_multiplier` 只有 MARKUP 有 |
| `components` | 该计量类型的全部分量，`component_code` 升序：数量、未舍入的供应商原币成本、未舍入的客户分量价（MYR 含税，只有 FIXED_RATE 有） |
| `*_unrounded` | 未舍入的中间值，十进制字符串（最多 50 位有效数字），从不是 JSON 数字 |
| `provider_source_cost` / `estimated_provider_cost_myr` / `billable_cost` | 存储值：恰好 8 位小数，各自由未舍入值 `ROUND_HALF_UP` 舍入一次。「`estimated_provider_cost_myr` × 倍数」与 `billable_cost` 可以差最后一位（见 [pricing-engine.md](pricing-engine.md)） |
| `tax_inclusive` | 恒为 `true`：`billable_cost` 是含税金额（ADR-0008），不拆税 |

**错误状态也是 200**，给出已解析到的部分，未解析到的为 `null`、`components` 为空、六个金额为 `null`。错误按「模型 →
价格 → 汇率 → 规则」的顺序判定，先遇到哪个报哪个：例如同时缺价格与汇率时报 `PRICING_ERROR` / `NO_PROVIDER_PRICE`；
模型与价格都有、缺汇率时 `model`、`provider_price_version` 有值，`fx_rate_version`、`pricing_rule` 为 `null`。命中的
FIXED_RATE 规则缺该计量类型的分量时是 `MISSING_RULE_COMPONENT`，不下落到更低一级的规则。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | `customer_id` 不存在（给了 `project_id` 时也先报这个） | 否 |
| 404 | `PROJECT_NOT_FOUND` | 给了 `project_id`，而项目不存在或不属于该客户（两者一模一样） | 否 |
| 404 | `USAGE_METER_TYPE_NOT_FOUND` | `usage_type` 不是计量类型 | 否 |
| 422 | `VALIDATION_ERROR` | 格式、类型、多余字段；用量字段与计量类型的形态不符；`occurred_at` 不是日历上存在的时刻 | 否 |
| 422 | `AMOUNT_OUT_OF_RANGE` | 某个存储值超出 DECIMAL(20,8)（计费侧会把这样的事件标 `FAILED_FINAL`） | 否 |

---

## 管理端汇率

设计依据：设计闸门 #183 `APPROVED: design v3`，全文见
[design/AIH-TASK-028-fx-rates.md](design/AIH-TASK-028-fx-rates.md)（spec §17.1、§58、§74.2；ADR-0005）。规则层是
AIH-TASK-039，接口层是 AIH-TASK-041（本节）。规则全文（时间线、P1–P4、R1–R5、锁顺序）见
[currency-and-fx.md](currency-and-fx.md)。

一个**汇率版本**是某个外币（`base_currency`）对 MYR 的一版汇率：`rate` = **1 单位 `base_currency` 等于多少 MYR**。
来源是 BNM 中间价的自动拉取（每天一次，先写草稿）或管理员手工录入。状态 `DRAFT → PUBLISHED → RETIRED`，草稿也可以
`DISCARDED`。已发布的版本在 `[effective_from, effective_to)` 内生效，同一币种的区间互不重叠、只在末尾追加；
**汇率从发布时刻起生效，不从报价日起算**。自动拉取的报价与现行汇率相差不超过 3% 时由系统
发布（规则见 currency-and-fx.md 第 9 节，没有 HTTP 入口），其余由管理员在这里发布。**不含**用汇率算钱、
内部告警接口与前端。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/admin/fx-rates` | — | 200，版本分页 | 401 / 403 / 422 / 503 |
| `POST /api/v1/admin/fx-rates` | 见下 | 201，版本（草稿） | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/admin/fx-rates/fetch-attempts` | — | 200，拉取记录分页 | 401 / 403 / 422 / 503 |
| `GET /api/v1/admin/fx-rates/{fx_rate_id}` | — | 200，版本 | 401 / 403 / 404 / 503 |
| `PATCH /api/v1/admin/fx-rates/{fx_rate_id}` | 见下 | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/fx-rates/{fx_rate_id}/publish` | 见下 | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/fx-rates/{fx_rate_id}/retire` | `{"reason": …}` | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/fx-rates/{fx_rate_id}/discard` | `{}` | 200，版本 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |

只有 ADMIN 能调（处理函数第一条语句就是鉴权）。路径里的 `fx_rate_id` 是版本的 `public_id`；响应里没有内部自增 id，
人一律用登录邮箱表示。所有请求体都拒绝多余字段（422）。**没有删除接口**：草稿只能丢弃，版本行永不删除。
`fetch-attempts` 先于 `{fx_rate_id}` 注册，不会被当成版本 id。

**请求校验先于状态判断**：请求体与查询参数在看版本状态之前校验，格式不对一律 422，与版本是草稿、已发布还是不存在
无关。**读接口（列表、详情、拉取记录）是普通读，不拿发布用的全局锁**：它们只展示，不参与区间计算，发布不必等它们。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `FX_RATE_NOT_FOUND` | 路径里的版本不存在 | 否 |
| 409 | `FX_RATE_NOT_DRAFT` | 编辑或丢弃一个已发布的版本 | 否 |
| 409 | `FX_RATE_NOT_EDITABLE` | 编辑 BNM 草稿（出处不同：要改就丢弃后手工录入） | 否 |
| 409 | `FX_RATE_NOT_RETIRABLE` | 退役草稿（草稿用丢弃），或退役一个已被截断的已发布版本 | 否 |
| 409 | `FX_RATE_FINAL` | 对已退役 / 已丢弃的版本做任何写操作 | 否 |
| 409 | `EFFECTIVE_FROM_CONFLICT` | 末尾版本尚未开始时不指定时刻发布，或指定的时刻不晚于它的起点（见「发布」） | 否 |
| 422 | `EFFECTIVE_FROM_IN_PAST` | 请求的生效时刻早于 `t`（不许回溯） | 否 |
| 422 | `VALIDATION_ERROR` | 格式、精度、正数、时区、整秒、币种、多余字段；列表的 `status` / `source` / `outcome` 不是合法取值 | 否 |
| 500 | `INTERNAL_ERROR` | 意外错误（含发布 / 退役后区间复查不通过、锁等待超时）；整个事务回滚 | 否 |

### 字段规则

| 字段 | 规则 |
| --- | --- |
| `base_currency` | 大写三字母 `^[A-Z]{3}$`（`usd` 是 422），不能是 `MYR`。**不限于** `BILLING_FX_CURRENCIES`：那是 BNM 自动拉取的范围，手工录入正是为 BNM 不覆盖的币种与日期准备的。建后不可改 |
| `rate` | **只收 JSON 字符串**，正数，`^[0-9]{1,14}(\.[0-9]{1,10})?$`：JSON 数字、`0`、负号、正号、指数写法、逗号、空白一律 422；**超过 10 位小数是 422，不舍入**；精确解析，不经过浮点数 |
| `observed_at` | 录入者给出的观测时刻。RFC 3339 且**必须带时区**（`2026-09-29T04:00:00Z`、`2026-09-29T12:00:00+08:00`）；换算成 UTC 后必须是整秒（`.000` 可以，`.5` 是 422）；存 UTC |
| `source_reference` | 去首尾空白后 1–255：汇率出处（例如「某银行公告，查看于 2026-09-29」） |

### 版本对象

```json
{
  "id": "00000000-0000-4000-8000-000000000000",
  "base_currency": "USD",
  "quote_currency": "MYR",
  "rate": "1.2345678901",
  "source": "MANUAL",
  "source_reference": "Fictional bank notice, viewed 2026-09-29",
  "source_quote_date": null,
  "observed_at": "2026-09-29T04:00:00",
  "status": "PUBLISHED",
  "effective_from": "2026-09-29T08:30:01",
  "effective_to": null,
  "created_by_email": "admin@example.com",
  "approved_by_email": "admin@example.com",
  "approved_at": "2026-09-29T08:30:00",
  "created_at": "2026-09-29T08:30:00",
  "updated_at": "2026-09-29T08:30:00"
}
```

（示例里的汇率是虚构值。）

| 字段 | 说明 |
| --- | --- |
| `rate` | 精确的十进制字符串，去掉末尾的 0（`"4.083"`，不是 `"4.0830000000"`），从不是 JSON 数字 |
| `quote_currency` | 永远是 `MYR` |
| `source` | `BNM`（自动拉取）或 `MANUAL`（手工录入） |
| `source_reference` | BNM：`data.gov.my:exchangerates_daily_1200:<币种>:<报价日>:middle`，直连 BNM 时是 `bnm:exchange-rate:<币种>:<报价日>:session=1200:middle_rate:unit=<n>`；手工：录入者写的出处 |
| `source_quote_date` | BNM 的报价日（吉隆坡日期）；手工录入为 `null` |
| `observed_at` | BNM：报价日 12:00 吉隆坡（= 04:00 UTC）；手工：录入者给出的时刻 |
| `status` | `DRAFT` / `PUBLISHED` / `RETIRED` / `DISCARDED` |
| `effective_from` | 草稿为 `null`；已发布时 `null` 只有一种含义：发布时该币种没有区间非空的已发布版本、且未指定生效时刻 =「一直以来」 |
| `effective_to` | `null` = 仍生效（或尚未发布）。`effective_from == effective_to` 是空区间（被撤销的预约，或同一秒里发布又退役），永不生效，只出现在 `RETIRED` 上 |
| `created_by_email` | 手工草稿的录入人；BNM 草稿为 `null`（系统写入） |
| `approved_by_email` / `approved_at` | 发布人与发布时刻；未发布时为 `null`。系统自动发布的版本有发布时刻、没有发布人 |

时间都是不带时区的 UTC，精确到秒。

#### `GET /api/v1/admin/fx-rates` —— 版本列表（spec §58 的草稿、审批与版本历史）

按 `id` 倒序（最新建的在前）。查询参数：`base_currency`（`^[A-Z]{3}$`）、`status=DRAFT|PUBLISHED|RETIRED|DISCARDED`、
`source=BNM|MANUAL`，以及[分页](#分页spec-108)。取值不合法（含小写）是 422。

#### `POST /api/v1/admin/fx-rates` —— 手工建草稿

请求体：`base_currency`、`rate`、`observed_at`、`source_reference`（都必填，都不许 `null`）。201；同一事务写版本
（`source = MANUAL`、`source_quote_date = null`）与一条 `FX_RATE_CREATE`。不拿全局锁（草稿不参与计费）；重发会建出
两个草稿，丢弃多余的即可。

#### `PATCH /api/v1/admin/fx-rates/{fx_rate_id}` —— 改手工草稿

只收 `rate`、`observed_at`、`source_reference`，至少一个，都不许是 `null`。带 `base_currency`、`status`、`source`、
`effective_from` 或任何多余字段是 422。只对**手工来源的草稿**：BNM 草稿 409 `FX_RATE_NOT_EDITABLE`；已发布 409
`FX_RATE_NOT_DRAFT`；已退役 / 已丢弃 409 `FX_RATE_FINAL`。**没有实际变化**（`rate` 按数值比较，`2.5` 与
`2.5000000000` 相同；时刻换算成 UTC 后比较）：200，什么都不写；有变化时写一条 `FX_RATE_UPDATE`。

#### `POST /api/v1/admin/fx-rates/{fx_rate_id}/publish` —— 发布

请求体：可选 `effective_from`（预约时刻 F），格式规则同 `observed_at`。不带或 `null` = 不指定。

在 `fx_rate_locks` 那一行的排他锁内完成：拿到锁之后取 `t` = 服务端当前时间**向上**取整到下一个整秒（恰好整秒时取
下一秒），所以 `t` 严格晚于此刻。设该币种**区间非空**的已发布（`PUBLISHED` / `RETIRED`）版本中 `effective_from`
最晚的一个为末尾版本 L（空区间不在时间线上）：

| 情形 | 不指定时刻 | 指定 F |
| --- | --- | --- |
| P1 没有 L | `[null, null)`（一直以来：此前该币种一律取不到汇率、从未扣过钱） | `[F, null)` |
| P2 L 未截断、已开始（起点为 `null` 或早于 `t`） | `[t, null)`；L 截断于 `t` | `[F, null)`；L 截断于 F |
| P3 L 未截断、尚未开始（预约的，或同一秒里刚发布的） | 409 `EFFECTIVE_FROM_CONFLICT`，什么都不写：先撤销预约、指定晚于它起点的时刻，或下一秒再发 | F 晚于 L 起点：`[F, null)`，L 截断于 F；否则 409 `EFFECTIVE_FROM_CONFLICT` |
| P4 L 有尽头 E（已退役，或它的后继被撤销） | `[E, null)`：补上退役留下的空档（那段时间此前一律取不到汇率） | `[F, null)`，`[E, F)` 保持无汇率 |

- 指定的 F 早于 `t`：422 `EFFECTIVE_FROM_IN_PAST`，先于上表的任何判断。F 等于 `t` 可以。
- 已退役 / 已丢弃：409 `FX_RATE_FINAL`。
- **已发布再发布**：200，返回当前版本，什么都不写；请求体里的 `effective_from` 被忽略（只要格式合法，早于 `t` 也不
  报 422）。格式不合法仍是 422（请求校验先于状态判断）。
- 成功时同一事务写：（需要时）截断 L、本版本改为已发布（发布人与发布时刻）、复查该币种的区间、一条
  `FX_RATE_PUBLISH`；复查不通过整体回滚（500）。

**一个（币种, 时刻）一旦取到某个版本，以后永远取到同一个版本**：发布只影响 `t` 及以后，例外只有 P1 与 P4（不指定
时刻）把「无汇率」变成「有汇率」。

#### `POST /api/v1/admin/fx-rates/{fx_rate_id}/retire` —— 退役

请求体：`reason`，去首尾空白后 1–255（记在审计的 `reason` 上）。在同一把锁内完成，`t` 取法同发布：

| 被退役的版本 | 做什么 |
| --- | --- |
| R1 未截断、已开始生效（起点为 `null` 或 ≤ `t`） | `effective_to = t`、`RETIRED`：`t` 起该币种取不到汇率（计费侧 `FX_RATE_ERROR`），直到下一次发布按 P4 从 `t` 起补上。起点恰好是 `t` 时得到空区间 `[t, t)`，前一个版本不恢复 |
| R2 未截断、尚未开始（预约的，起点 > `t`）：**撤销预约** | `effective_to = effective_from`（空区间，永不生效）、`RETIRED`；前一个版本若仍是 `PUBLISHED` 且正是被它截断的（尽头等于它的起点），恢复为未截断；以退役结束的不恢复 |
| R3 已被截断的已发布版本、R4 草稿 | 409 `FX_RATE_NOT_RETIRABLE` |
| R5 已退役 / 已丢弃 | 409 `FX_RATE_FINAL` |

退役的版本在它自己的区间里照样取得到（已经发生的用量照样按它算）。要纠正已计费事件用的汇率走 Phase 8 的
reprocess，不在这里。

#### `POST /api/v1/admin/fx-rates/{fx_rate_id}/discard` —— 丢弃草稿

请求体是 `{}`。草稿（手工与 BNM 都可以）→ `DISCARDED`，行留着（不删除），写一条 `FX_RATE_DISCARD`。已发布 409
`FX_RATE_NOT_DRAFT`；已退役 / 已丢弃 409 `FX_RATE_FINAL`。

#### `GET /api/v1/admin/fx-rates/fetch-attempts` —— BNM 拉取记录（spec §58「同步状态」）

按 `attempted_at` 倒序，同一时刻按内部顺序倒序。查询参数：`base_currency`（`^[A-Z]{3}$`）、
`outcome=NEW_DRAFT|NO_NEW_QUOTE|NO_QUOTE_FOR_DATE|FAILED`，以及[分页](#分页spec-108)。取值不合法是 422。每行：

```json
{
  "base_currency": "USD",
  "source": "BNM",
  "requested_date": "2026-09-29",
  "outcome": "NEW_DRAFT",
  "quote_date": "2026-09-29",
  "error_code": null,
  "fx_rate_id": "00000000-0000-4000-8000-000000000000",
  "attempted_at": "2026-09-29T04:30:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `requested_date` | 向 BNM 要的报价日（吉隆坡当天） |
| `outcome` | `NEW_DRAFT`：写了新草稿；`NO_NEW_QUOTE`：取到报价，但该报价日已有 BNM 版本；`NO_QUOTE_FOR_DATE`：BNM 答「该日无记录」（周末、公众假期、中午场尚未公布）；`FAILED`：失败。前三种都是成功 |
| `quote_date` | 取到报价时的报价日；否则 `null` |
| `error_code` | `FAILED` 时：`TIMEOUT` / `HTTP_<status>` / `BAD_PAYLOAD` / `UNIT_NOT_EXACT` / `NETWORK`；`NO_NEW_QUOTE` 时可为 `QUOTE_CHANGED`（BNM 更正了同日价格，已有版本不变）；否则 `null` |
| `fx_rate_id` | `NEW_DRAFT` 时是那条草稿的 `id`（`public_id`），否则 `null` |

拉取记录只读、不可单条引用，所以没有 `id`，也不返回内部 id。

### 审计

五个动作都与写入同一事务，不写 outbox；操作者带 ip 与 user agent。`entity_type` = `fx_rate_version`，
`entity_id` = 版本的 `id`。被截断 / 被恢复的版本用 `public_id`，人用邮箱，时刻是 ISO 8601 UTC，`rate` 是字符串；
不含内部 id。BNM 草稿不写审计：拉取记录就是它的来源证明。

| `action` | `before_state` | `after_state` |
| --- | --- | --- |
| `FX_RATE_CREATE` | — | `base_currency`、`rate`、`observed_at`、`source_reference`、`status` |
| `FX_RATE_UPDATE` | 变化的字段的旧值 | 同一组字段的新值 |
| `FX_RATE_DISCARD` | `status`（`DRAFT`） | `status`（`DISCARDED`） |
| `FX_RATE_PUBLISH` | `status`（`DRAFT`）；截断了前一个版本时 `truncated_version`：它的 `id` 与原 `effective_to`（`null`） | `status`、`effective_from`、`effective_to`、`approved_by_email`、`approved_at`；截断了前一个版本时 `truncated_version`：它的 `id` 与新的 `effective_to`。系统自动发布：`actor_role = SYSTEM`、没有操作者，`approved_by_email` 为 `null`，另有 `automatic`、`baseline_rate`、`rate`，`reason` 写明规则 |
| `FX_RATE_RETIRE` | `status`、`effective_from`、`effective_to` | `status`、`effective_from`、`effective_to`、`reason`；恢复了前一个版本时 `restored_version`：它的 `id`。`reason` 也记在审计行的 `reason` 上 |

「已发布再发布」与无变化的 PATCH 不写审计。

---

## 管理端用量事件：查询

spec §61「Usage Management」与 §89 的管理端用量查询（AIH-TASK-034）。不走设计闸门：只读，不碰钱、状态机、摄取、认证与
webhook。实现在 `app/api/admin_usage_events.py`、`app/repositories/usage_events.py` 与 `app/schemas/usage_events.py`。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/usage-events` | 200，`Page[事件列表项]` | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/admin/usage-events/{usage_event_id}` | 200，事件详情 | 401 / 403 / 404 / 500 / 503 |

- 只有 ADMIN 能调（处理函数第一条语句就是鉴权）。路径里的 `usage_event_id` 是事件的 `public_id`。
- 只读：不写任何行，也不写审计（与审计日志查询一样）。
- **成本、计费额与毛利只出现在这两个管理端接口里**（INV-7）。响应不含内部自增 id、对话内容、签名或凭据 secret；
  对外的引用一律是 `public_id`。

### 列表的查询参数

全部可选，省略即不筛，多个条件取 AND。分页照「分页（spec §108）」；按事件的内部 id **倒序**（≈ 最新接收的在前）。

| 参数 | 规则 |
| --- | --- |
| `customer_id` | 客户的 `public_id`。不存在时是空页（`total` 为 0），不报 404 |
| `project_id` | 项目的 `public_id`。不存在、或与 `customer_id` 不属同一客户时是空页 |
| `conversation_id` / `request_id` | 与上报值逐字节比较。`request_id` 只在客户内有意义：不同客户可以上报同一个值，单独按它筛会把它们都列出来 |
| `provider` / `model` | 与上报的**原始字符串**（`provider_code_raw` / `model_code_raw`）逐字节比较，模型未知的事件也筛得到 |
| `feature` | 精确匹配调用方上报的功能标签；格式与用量摄取的 `feature` 相同 |
| `occurred_from` / `occurred_to` | RFC 3339、**必须带时区**、整秒；换成 UTC 后按 `occurred_at` 取 `[occurred_from, occurred_to)`（含起点、不含终点）；`occurred_from` 必须早于 `occurred_to` |
| `status` | spec §83 的九个取值之一，其余取值 422 |
| `error_code` | 与事件的 `error_code` 逐字比较 |
| `page` / `page_size` | 见「分页」 |

`status` 与分页在鉴权**之前**校验（不合法就 422，与其他列表接口一致）；`feature`、时间格式与区间在鉴权**之后**判，同样是 422
`VALIDATION_ERROR`，文案只列字段名、不回显值。未知的查询参数不报错。

用到的索引（迁移 0017 / 0018，本任务不加迁移）：客户 → `ix_usage_events_tenant_id`，项目 → `ix_usage_events_project_id`，
会话 → `ix_usage_events_conversation_id`，请求 → `ix_usage_events_request_id`，状态（可带时间段）→
`ix_usage_events_status_occurred`，只有时间段 → `ix_usage_events_occurred_at`。`provider` / `model` / `feature` / `error_code` 没有
专门的索引：与上面任一条件同用时是残余过滤；单独使用时按主键倒序扫描取一页，`total` 的 `COUNT` 要扫全表。

### 列表项

```json
{
  "id": "00000000-0000-4000-8000-000000000001",
  "event_id": "00000000-0000-7000-8000-000000000001",
  "customer_id": "00000000-0000-4000-8000-000000000002",
  "customer_company_name": "Fictional Sdn Bhd",
  "project_id": "00000000-0000-4000-8000-000000000003",
  "request_id": "call-1",
  "conversation_id": null,
  "provider": "openai",
  "model": "whisper-x",
  "feature": null,
  "usage_type": "AUDIO_SECOND",
  "input_tokens": null,
  "output_tokens": null,
  "cache_creation_input_tokens": null,
  "cache_read_input_tokens": null,
  "quantity": "2.00000000",
  "unit": "SECOND",
  "status": "PROCESSED",
  "error_code": null,
  "occurred_at": "2026-09-29T09:30:00",
  "received_at": "2026-09-29T08:30:00",
  "processed_at": "2026-09-29T10:30:00",
  "billable_cost": "0.12500000",
  "estimated_provider_cost_myr": "0.06250000",
  "billing_mode_snapshot": "PREPAID",
  "reference_customer_price": null
}
```

- `id` 是事件的 `public_id`；`event_id` 是集成方上报的幂等键；`customer_id` / `project_id` 是 `public_id`。
- `provider` / `model` 是上报的原始字符串；`usage_type` 是计量类型代码。
- `feature` 是调用方的可选功能标签；带值时为 2–4 个小写字母开头、以点分隔的段，每段可含小写字母、数字与下划线，最多 64 个字符。
- `LLM_TOKEN_FIELDS` 形态四个 token 数是整数、`quantity` 为 null；`QUANTITY` 形态相反。`quantity` 与金额一样是 8 位小数的字符串。
- `occurred_at` 保留上报的小数秒（存在时）；其余时间整秒。全部是不带时区的 UTC。
- `billable_cost`（含税、从钱包扣的额）与 `estimated_provider_cost_myr` 是 8 位小数的字符串；未计费的事件为 null。
- `billing_mode_snapshot` 是处理时的计费模式；`reference_customer_price` 仅内部计量事件有值。该参考价是模拟客户售价，不属于应收或收入。内部事件的 `billable_cost` 为零且不生成账本行。

### 详情

列表项的全部字段，再加：

| 字段 | 含义 |
| --- | --- |
| `schema_version` / `payload_shape` / `quantity_kind` / `payload_fingerprint` | 摄取时记下的载荷版本、形态、数量类型与指纹 |
| `error_message` | 计费失败时 worker 记下的异常类型名（只是类型名，不含载荷）；否则 null |
| `created_at` | 行的写入时刻 |
| `provider_ref_id` / `model_ref_id` | 计费 worker 解析出的供应商、模型的 `public_id`（§79 的目录引用）；模型未知或未处理时 null |
| `provider_price_version_id` / `pricing_rule_id` / `fx_rate_version_id` | 计费所用价格版本、定价规则、汇率版本的 `public_id`；MYR 原币时 `fx_rate_version_id` 为 null |
| `fx_rate_applied` | 所用汇率原值（去掉尾零的精确十进制字符串，与汇率版本对象一致）；MYR 原币时 null |
| `provider_source_currency` / `provider_source_cost` | 原币币种与原币成本（8 位小数） |
| `gross_margin` / `gross_margin_basis` | 预付事件毛利 = `billable_cost − estimated_provider_cost_myr`（可为负），`basis` 为 `"estimated"`。内部计量及未计费事件两者都为 null；参考价不得作为正式毛利计算依据 |
| `wallet_transaction` | 那一行 `AI_USAGE` 账本：`{"id": public_id, "amount": "-0.12500000"}`（金额 = −计费额）；0 元事件与未计费事件为 null |
| `attempt_count` / `next_attempt_at` | 认领次数与最早再认领时刻 |
| `claim_token` / `claimed_at` / `lease_expires_at` | 当前认领的防护令牌与租约；只有 `PROCESSING` 时非空 |
| `conflicts` | 撞了这个 `event_id` 的冲突请求，按写入顺序：`[{"api_key", "mismatch", "received_at"}]`（`api_key` 是请求方的公开 key，`mismatch` 是 `OWNERSHIP` / `FINGERPRINT` / `BOTH`）；没有时 `[]` |
| `effective_charge` | 当前有效计费 `eff(e)`（8 位小数的字符串，见[管理端 Rebill](#管理端-rebill)「口径」）：最近一条更正明细的 `corrected_charge`，没有更正时等于 `billable_cost`。只有已计费（`PROCESSED`）的预付事件有值；内部计量事件、未计费与错误状态的事件为 null |
| `rebills` | 这一事件的更正历史，按明细 id 升序：`[{"rebill_id", "created_at", "previous_charge", "corrected_charge", "difference"}]`（`rebill_id` 是 Rebill 的 `public_id`，可用于 `GET /api/v1/admin/rebills/{rebill_id}`；`created_at` 是 Rebill 的确认时刻；三个金额是 8 位小数的字符串，`difference = corrected_charge − previous_charge`）；没有时 `[]`。恒有 `effective_charge = billable_cost + Σ difference` |

`billable_cost`、`wallet_transaction` 与快照字段是事件处理时的原值，Rebill 不改它们（事件行只读）；更正只体现在
`effective_charge`、`rebills` 与钱包流水的 `REBILL_*` 行里。列表项没有这两个字段。

错误状态的事件没有快照：价格、规则、汇率、成本、计费额、毛利与账本行全为 null（已解析到的 `provider_ref_id` /
`model_ref_id` 照样给出，方便管理员看缺什么）。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 404 | `USAGE_EVENT_NOT_FOUND` | 详情：路径里的事件不存在 |
| 422 | `VALIDATION_ERROR` | 列表：`status` 不是九个取值之一、`feature` 格式不合法、分页越界、时间不带时区 / 带小数秒 / 不是合法时间、`occurred_from` 不早于 `occurred_to` |

---

## 管理端用量分析

设计依据：AIH-TASK-073；毛利扩展见设计闸门 #709 `APPROVED: design v2`，全文见
[design/AIH-TASK-221-margin-analytics.md](design/AIH-TASK-221-margin-analytics.md) §2「接口一」「V1 口径」。
实现登记为 AIH-TASK-222。

`GET /api/v1/admin/usage-analytics` 是仅 ADMIN 可用的只读报表（未登录 401、非 ADMIN 403，都先于参数校验）。
`group_by` 必填，可为 `provider`、`model`、`customer`、`project`、`feature`、`day` 或 `month`；`occurred_from`
与 `occurred_to` 必填，按 `occurred_at` 取左闭右开的 RFC 3339 区间，最大跨度 366 天。它支持与管理端用量事件列表
相同语义的 `customer_id`、`project_id`、`provider`、`model`、`feature` 筛选及 `page` / `page_size` 分页。

- 只统计 `PROCESSED` 事件。`provider` / `model` / `customer` / `project` / `feature` 按事件数倒序、分组键升序；
  供应商和模型使用已解析目录代码，未解析值单列为 `null` 组，客户和项目返回 public id 与名称。
- `day` / `month` 按马来西亚日历（UTC + 8 小时，ADR-0003）归属 `occurred_at`：`group_key` 是 `YYYY-MM-DD` 或
  `YYYY-MM`，`group_name` 为 `null`，按分组键升序（时间顺序）。只返回有事件的日 / 月，不补零行；区间两端不在
  马来西亚零点时，**首尾两个日 / 月桶可能不完整**（只含区间内的事件）。
- 金额是 8 位小数的十进制字符串；平均 token 与比率也是十进制字符串，全程 `Decimal`、不经 float。
- `PREPAID` 块包含计费额、估算成本、用量毛利（`gross_margin`）和毛利率；`INTERNAL_METERED_ONLY` 只包含事件数、
  估算成本和参考售价。内部计量租户的参考售价不是收入，因此不进入任何毛利。
- **收入含 Rebill 差额，按原事件的维度与 `occurred_at` 归属；估算成本仍是事件处理时的快照**（AIH-TASK-258，设计闸门
  #830 `APPROVED: design v12`，全文见 [design/AIH-TASK-253-usage-rebill.md](design/AIH-TASK-253-usage-rebill.md)
  §2「用量分析」）：`prepaid.billable_cost` 是每个预付事件的 `billable_cost` 加该事件全部 Rebill 明细的 `difference`
  之和（没有明细为 0），即该事件的当前有效计费。差额归属到原事件的客户、项目、供应商、模型、功能与 `occurred_at`
  所在的日 / 月，不按 Rebill 的入账时刻归期；同一事件做过多次 Rebill 时差额累加，事件只计一次（事件数与 token 不变）。
  `estimated_provider_cost_myr`、对账后成本的分摊与内部计量块不受 Rebill 影响；`gross_margin`、
  `gross_margin_on_provider_cost` 与 `totals.gross_profit*` 随收入一起变。没有任何 Rebill 时数字与计入差额之前相同。

`data` 在 `items`、`page`、`page_size`、`total` 之外的键（`cost_basis` 沿用 AIH-TASK-073，新增的是 `usage_period_basis` 与 `totals`；
AIH-TASK-248 新增 `provider_cost_allocation` 与 `reconciliation_period_basis`，见下文「对账后成本」）：

| 键 | 含义 |
| --- | --- |
| `cost_basis` | 固定 `estimated`：指原有的 `estimated_provider_cost_myr`，是处理时保存的估算供应商成本，不是对账后成本；含义不变 |
| `usage_period_basis` | 固定 `occurred_at`：用量收入、估算成本与用量毛利按事件发生时刻归期 |
| `provider_cost_allocation` | 固定 `pro_rata_estimated_cost`：`provider_cost_myr` 的口径（按估算成本比例分摊对账后成本） |
| `reconciliation_period_basis` | 固定 `utc_calendar_month`：对账记录的期间是 UTC 自然月 |
| `totals` | 覆盖全部分组的合计，**不随分页变化** |

`totals` 的键：

| 键 | 含义 |
| --- | --- |
| `event_count`、`token_event_count`、`input_tokens`、`output_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens` | 与分组项同口径，等于全部分组（含 `null` 组）之和 |
| `average_input_tokens`、`average_output_tokens` | 按合计重新算（不是各组平均值的平均）；没有 token 事件时 `null` |
| `prepaid`、`internal_metered_only` | 与分组项同形同算法的两块 |
| `payments` | 手续费块，见下；可为 `null` |
| `subscription_fee_income` | 订阅费收入（AIH-TASK-308），见下文「额度抵扣额与订阅费收入」；`payments` 为 `null` 时 `null` |
| `gross_profit` | 毛利（扣手续费后）= `prepaid.billable_cost` + `subscription_fee_income` − `prepaid.estimated_provider_cost_myr` − `payments.gateway_fee`；`payments` 为 `null` 时 `null` |
| `gross_profit_rate` | `gross_profit` ÷ (`prepaid.billable_cost` + `subscription_fee_income`)；分母为 0 或 `payments` 为 `null` 时 `null` |
| `gross_profit_on_provider_cost`、`gross_profit_on_provider_cost_rate` | 基于供应商成本的毛利（扣手续费后）与比率，见下文「对账后成本」 |
| `reconciliation_coverage`、`unallocated_reconciled_months`、`unallocated_reconciled_cost_myr` | 覆盖的对账记录与不可分摊的已对账成本，见下文「对账后成本」 |

`totals.payments`（**现金期间**）：

| 键 | 含义 |
| --- | --- |
| `period_basis` | 固定 `paid_at`：按本系统确认付款的时刻归期，与查询用同一对时刻 `[occurred_from, occurred_to)` |
| `paid_count` | 区间内 `PAID`、确认币种为 MYR 的支付笔数 |
| `topup_amount` | 这些支付的 `confirmed_amount` 之和，即充值到账额。**充值是现金，不是收入** |
| `gateway_fee` | 这些支付里已知（非空）的网关手续费之和（MYR） |
| `gateway_fee_unknown_count` | 手续费为空的笔数 |

- 两个期间口径：用量收入、成本与用量毛利按 `occurred_at`（`usage_period_basis`），手续费与充值到账额按
  `paid_at`（`payments.period_basis`）。毛利（扣手续费后）把这两个期间的数相减：手续费单独成一个数，**不分摊**
  到任何分组行（按日 / 按月分组时也不放进当天 / 当月那一行）。
- 手续费块为 `null` 的条件：带了 `project_id`、`provider`、`model`、`feature` 中任一参数（参数出现即算，含空串）。
  手续费不能归属到项目、供应商、模型或功能，此时 `subscription_fee_income`、`gross_profit` 与 `gross_profit_rate`
  也为 `null`，用量合计（含 `prepaid.allowance_covered_amount`）照常。
- `customer_id`：不带时算全部租户的支付；带了只算该客户的支付；客户查不到时为全零（`paid_count = 0`、两个金额
  `"0.00000000"`、`gateway_fee_unknown_count = 0`），与分组为空一致。
- `gateway_fee_unknown_count > 0` 时，那几笔的手续费**没有被扣**，`gross_profit` 偏高。
- V1 **不计**：账本调整（`ADJUSTMENT_CREDIT` / `ADJUSTMENT_DEBIT`、`REFUND_ADJUSTMENT`、`BONUS`、
  `SYSTEM_CORRECTION`）不增减收入，用赠送或调账额度的消费仍按 `billable_cost` 计入用量收入（`REBILL_*` 不按账本行
  计入，它的差额按原事件计入，见上文）；Stripe
  侧的外部退款与争议不减充值到账额、不改手续费，争议费不计；非 `PAID` 的支付（`REVIEW_REQUIRED`、人工结案后的
  `FAILED`）即使 Stripe 收了钱、扣了手续费也不计。
- **报表不是定稿数字**：事件后来才处理、手续费后来才补抓到，再查一次数字会变（同一次请求内的几条查询在一个
  只读事务里，看同一个快照）。
- **与对账单口径不同**：对账单按账本入账期间（含上期调整），本报表按 `occurred_at`；同一个月的两个数可能不同，
  这是口径差异，不是错误。

查询使用已有的 `ix_usage_events_status_occurred`（状态与时间段）、`ix_usage_events_tenant_id`、
`ix_usage_events_project_id` 与 `ix_usage_events_tenant_feature_occurred`；手续费块走 `payments` 上已有的索引
（`payments` 没有 `paid_at` 索引）。没有新增迁移或索引。

### 额度抵扣额与订阅费收入

设计依据：设计闸门 #952 `APPROVED: design v9`，全文见
[design/SUBSCRIPTION-BILLING.md](design/SUBSCRIPTION-BILLING.md) §2.6「毛利报表」。实现登记为 AIH-TASK-307（仓储）与
AIH-TASK-308（接口与导出）。

- **`prepaid.allowance_covered_amount`**（每个分组项与 `totals` 都有）：本块预付事件的 `allowance_covered_amount` 之和，
  即由项目订阅额度抵掉、没有从钱包扣的金额；8 位小数字符串，没有订阅时 `"0.00000000"`。与用量同一口径（按
  `occurred_at`、同一组筛选）。**只供参考，不在 `billable_cost` 里，也不进任何毛利**：额度抵掉的用量收入已经以订阅费
  收入计入，再算一次就重复了。`prepaid` 块里的 `gross_margin`、`gross_margin_rate`、`gross_margin_on_provider_cost`、
  `gross_margin_on_provider_cost_rate` 都不变、不含订阅费；内部计量块没有这个键。
- **`totals.subscription_fee_income`**（**只在合计层**，分组项没有）：`created_at` 落在 `[occurred_from, occurred_to)`
  的 `SUBSCRIPTION_FEE` 账本行金额取反之和（月费是扣款，取反后 ≥ 0），按账本入账时刻归期，与手续费按 `paid_at`
  一样不按 `occurred_at`。与手续费同一规则：带 `customer_id` 时只算该客户（查不到时 `"0.00000000"`）；带了
  `project_id`、`provider`、`model`、`feature` 中任一参数时为 `null`。用手工调账更正的月费**不冲减**它，与手工调账
  不进毛利一致。
- **合计层毛利**：
  - `gross_profit` = `prepaid.billable_cost` + `subscription_fee_income` − `prepaid.estimated_provider_cost_myr` − `payments.gateway_fee`；
  - `gross_profit_on_provider_cost` = `prepaid.billable_cost` + `subscription_fee_income` − `prepaid.provider_cost_myr` − `payments.gateway_fee`；
  - 两个比率的分母都是「钱包用量收入 + 订阅费收入」= `prepaid.billable_cost` + `subscription_fee_income`，分母为 0 时
    `null`。字段名不变。
  - **没有订阅时**（抵扣额与订阅费收入都为 0）全部数字与加这两个字段之前相同。
- 例：钱包用量收入 7.5、订阅费 42.5、估算成本 6.75、手续费 0 → `gross_profit` = `"43.25000000"`，
  `gross_profit_rate` = 43.25 ÷ 50 = `"0.865"`；`prepaid.gross_margin` 仍是 `"0.75000000"`。
- 订阅费收入与上面的毛利只在本管理端报表里，不出现在任何客户接口（INV-7 守卫）；客户在对账单上看到的是自己的订阅费
  与抵扣额，不是这里的报表字段。
- 订阅费收入是同一个只读会话里多一条 `wallet_transactions` 聚合（同一快照；手续费可归属时才查）；本任务没有新增迁移。

### 对账后成本（`pro_rata_estimated_cost`）

设计依据：设计闸门 #756 `APPROVED: design v2`，全文见
[design/AIH-TASK-247-provider-cost-allocation.md](design/AIH-TASK-247-provider-cost-allocation.md) §2「规则」「推论」
「接口与导出」。实现登记为 AIH-TASK-248；对账记录本身见下文「管理端供应商成本对账」。

- **口径**：对一条与区间重叠的当前对账记录 r（供应商 p、UTC 自然月 `[s, e)`、实际 MYR 成本 R），令 E 为该记录范围
  （经 AI 模块、该供应商、该 UTC 月）内**全部**已处理事件的估算之和。E 是**查询时的实时值**、取整个月、不受报表筛选
  影响，所以同一对账月的分摊之和恒等于 R（确认之后才处理完的事件也分到成本）。范围内的事件 x 的分摊后成本是
  `est(x) × R ÷ E`；不在任何当前记录范围内的事件（集成方上报的、未对账月份的、首月之前的）仍用估算。
- **这是按估算成本比例的分摊，不是逐请求的实际成本**：供应商只按月给出合计，分组行上的数是按估算的比例摊下来的。
  分摊只在查询时算，不写任何表、不改 `usage_events`、不写审计。
- 每个分组项与 `totals` 的 `prepaid` 块新增 6 个键，`internal_metered_only` 块新增前 4 个：

| 键 | 含义 |
| --- | --- |
| `covered_estimated_cost_myr` | 本块估算里落在某条当前对账记录范围内（且在区间内）的部分 |
| `reconciled_provider_cost_myr` | 这部分按 `covered × R ÷ E` 分摊后的成本，各记录相加后只舍入一次（8 位） |
| `provider_cost_myr` | 供应商成本（对账后，未覆盖部分用估算）= `reconciled_provider_cost_myr` + (`estimated_provider_cost_myr` − `covered_estimated_cost_myr`) |
| `provider_cost_basis` | `estimated`：`covered = 0`（含本块没有事件）；`reconciled`：`covered = estimated_provider_cost_myr` 且大于 0；其余 `mixed`（部分对账、部分估算） |
| `gross_margin_on_provider_cost` | 只在 `prepaid`：`billable_cost` − `provider_cost_myr` |
| `gross_margin_on_provider_cost_rate` | 只在 `prepaid`：上一项 ÷ `billable_cost`；计费额为 0 时 `null` |

- `totals` 的两块用合计层的覆盖额**按同一公式单独计算**（每块只舍入一次），**不由分组行相加**。因为每个分组各舍入一次，
  同一对账月完整落在区间内时，各分组的 `reconciled_provider_cost_myr` 之和与 R（及合计）至多差**组数 × 0.5×10⁻⁸**，
  组数越多误差越大。例：R = 1.00、三个分组估算相同，每组 `0.33333333`，合计 `1.00000000`。
- `totals.gross_profit_on_provider_cost` = `prepaid.gross_margin_on_provider_cost` + `subscription_fee_income` −
  `payments.gateway_fee`，`gross_profit_on_provider_cost_rate` 为它 ÷ (`prepaid.billable_cost` + `subscription_fee_income`)；
  `payments` 为 `null` 时两者都 `null`、分母为 0 时比率 `null`（与 `gross_profit` 同一规则，见上文「额度抵扣额与订阅费收入」）。
- **UTC 月覆盖与马来西亚日 / 月分组**：对账期间按 UTC 自然月划分，分组按马来西亚日历（UTC+8）。分摊**逐事件按它所属的
  UTC 月**取系数，所以按马来西亚日 / 月分组时，一个马来西亚月可能同时含有已对账的 UTC 月与未对账的 UTC 月的事件
  （如马来西亚 1 月 1 日 00:00–08:00 属于 UTC 12 月），这样的组口径是 `mixed`；不会因为口径差把成本算错月。
  报表区间与对账期间按 `[max(occurred_from, s), min(occurred_to, e))` 求交。
- `totals.reconciliation_coverage`：与区间重叠的当前对账记录，按供应商、期间起点升序，每项恰好这些键：
  `reconciliation_id`、`provider_code`、`billing_month`（`YYYY-MM`）、`period_start`、`period_end`（不带时区、不带 `Z`
  的 ISO 8601 UTC，同对账记录对象）、`fully_in_range`（`occurred_from ≤ period_start` 且 `period_end ≤ occurred_to`；
  为 `false` 时只有区间内那部分事件参与分摊，E 仍是整月）、`allocatable`。没有记录时为 `[]`，此时全部块
  `covered = 0`、口径 `estimated`、`provider_cost_myr` 等于估算。
- **`allocatable`** = `E > 0` 或 `R = 0`。`allocatable = false`（E = 0 而 R > 0：该月有供应商账单、但没有经 AI 模块的
  已处理事件）的记录**无法分摊**：它的 R 不进任何分组、合计、成本与毛利，只在下面两个字段里单独披露；应检查该月是否真的
  没有经 AI 模块的用量。E = 0 且 R = 0 的记录没有东西要分，算 `allocatable = true`。
- `totals.unallocated_reconciled_months`：`allocatable = false` 的记录，每条 `provider_code:YYYY-MM`（如
  `anthropic:2027-02`），顺序同 `reconciliation_coverage`，没有时 `[]`；`totals.unallocated_reconciled_cost_myr`：这些
  记录的 R 之和（按记录全额，不按区间切分；8 位小数字符串），没有时 `null`。两者都**不并进**任何成本与毛利。
- 分摊用到的查询与上面的查询在同一个只读会话里（同一快照）：每条重叠的记录多两条范围聚合。请求进行中才确认的对账记录
  这次不计，下次计入。

### `GET /api/v1/admin/usage-analytics/export` —— 导出用量分析（CSV）

设计依据：设计闸门 #709 `APPROVED: design v2` §2「接口二」，全文见
[design/AIH-TASK-221-margin-analytics.md](design/AIH-TASK-221-margin-analytics.md)。实现登记为 AIH-TASK-223。

> ⚠️ **文件含 Acuven 内部成本、毛利与网关手续费，不得转发给客户。**服务器不保存导出文件；`group_by=customer`
> 时文件里还有客户公司名。文件离开系统后由管理员负责保管。

- **鉴权**：仅 ADMIN（未登录 401 `TOKEN_INVALID`、非 ADMIN 403 `ADMIN_REQUIRED`，都先于参数校验）。
- **参数**：`group_by`、`occurred_from`、`occurred_to`、`customer_id`、`project_id`、`provider`、`model`、`feature`，
  语义、校验与 422 `VALIDATION_ERROR` 与上面的 `GET /api/v1/admin/usage-analytics` 完全相同（含手续费块为 `null`
  的条件）。**没有分页**：`page` / `page_size` 传了按未知参数忽略，一次导出全部分组。
- **`format`**（AIH-TASK-237，设计闸门 #753 `APPROVED: design v1`，全文见
  [design/AIH-TASK-234-excel-exports.md](design/AIH-TASK-234-excel-exports.md)）：可选，缺省 `csv`，只认小写的 `csv`
  与 `xlsx`；其他值（包括 `XLSX`、`xls`、空串）422 `VALIDATION_ERROR`，字段名 `query.format`。与本接口其他参数一样
  **在鉴权与其他参数校验之后**判：未登录 401、非 ADMIN 403 先于它，其他参数也非法时只报那些参数；非法的 `format`
  不占导出名额、不发查询。不带或 `format=csv` 时返回的 CSV 与加这个参数之前逐字节相同；`format=xlsx` 时返回同一组行的
  xlsx（见下文「xlsx」）。查询、筛选、行数上限、导出名额、错误码与日志不分格式。
- **行**：每个分组一行 `GROUP`，顺序与 JSON 接口相同；最后恒有一行 `TOTAL`（没有任何分组时文件 = 表头 + `TOTAL`
  行，仍报手续费）。单元格取 JSON 接口的值转成文本：整数原样、金额与比率与 JSON 逐字相同（金额 8 位小数）、`null`
  写成空字段。格式（UTF-8 带 BOM、RFC 4180、行尾 `\r\n`、响应头 `Cache-Control: no-store` 等）同「客户导出」一节的「CSV 格式」。
- **列**：表头恰好这 43 列，按这个顺序（第 1–31 列是 AIH-TASK-223 的原有列，逐字不变；第 32–41 列由 AIH-TASK-248
  追加，见上文「对账后成本」；第 42–43 列由 AIH-TASK-308 追加，见上文「额度抵扣额与订阅费收入」。已有列的次序不变）：

| # | 列 | `GROUP` 行 | `TOTAL` 行 |
| --- | --- | --- | --- |
| 1 | `row_type` | `GROUP` | `TOTAL` |
| 2 | `group_by` | 请求的 `group_by` | 同左 |
| 3 | `group_key` | 分组键（`null` 组为空） | 空 |
| 4 | `group_name` | 名称或空 | 空 |
| 5–12 | `event_count`、`token_event_count`、`input_tokens`、`output_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens`、`average_input_tokens`、`average_output_tokens` | 分组项的值 | `totals` 的值 |
| 13–17 | `prepaid_event_count`、`prepaid_billable_cost`、`prepaid_estimated_provider_cost_myr`、`prepaid_gross_margin`、`prepaid_gross_margin_rate` | 分组项的 `prepaid` | `totals.prepaid` |
| 18–20 | `internal_event_count`、`internal_estimated_provider_cost_myr`、`internal_reference_customer_price` | 分组项的 `internal_metered_only` | `totals.internal_metered_only` |
| 21–24 | `paid_payment_count`、`topup_amount`、`gateway_fee`、`gateway_fee_unknown_count` | 空 | `totals.payments` 的 `paid_count`、`topup_amount`、`gateway_fee`、`gateway_fee_unknown_count`；`payments` 为 `null` 时空 |
| 25–26 | `gross_profit`、`gross_profit_rate` | 空 | `totals` 的值；`null` 时空 |
| 27 | `cost_basis` | `estimated` | `estimated` |
| 28 | `usage_period_basis` | `occurred_at` | `occurred_at` |
| 29 | `fee_period_basis` | 空 | `paid_at`；`payments` 为 `null` 时空 |
| 30–31 | `occurred_from`、`occurred_to` | 解析后的区间，UTC RFC 3339：整秒写 `YYYY-MM-DDTHH:MM:SSZ`，有微秒时写恰好 6 位小数 `YYYY-MM-DDTHH:MM:SS.ffffffZ` | 同左 |
| 32–34 | `prepaid_provider_cost_myr`、`prepaid_provider_cost_basis`、`prepaid_gross_margin_on_provider_cost` | 分组项 `prepaid` 的 `provider_cost_myr`、`provider_cost_basis`、`gross_margin_on_provider_cost` | `totals.prepaid` 的同名值 |
| 35–36 | `internal_provider_cost_myr`、`internal_provider_cost_basis` | 分组项 `internal_metered_only` 的 `provider_cost_myr`、`provider_cost_basis` | `totals.internal_metered_only` 的同名值 |
| 37 | `gross_profit_on_provider_cost` | 空 | `totals.gross_profit_on_provider_cost`；`null` 时空 |
| 38 | `provider_cost_allocation` | `pro_rata_estimated_cost` | `pro_rata_estimated_cost` |
| 39 | `reconciled_months` | 空 | `allocatable = true` 的覆盖记录，每条 `provider_code:YYYY-MM`，以 `;` 连接，顺序同 `totals.reconciliation_coverage`（如 `anthropic:2026-12;anthropic:2027-03`）；没有时空 |
| 40 | `unallocated_reconciled_months` | 空 | `totals.unallocated_reconciled_months` 以 `;` 连接（如 `anthropic:2027-02`）；没有时空 |
| 41 | `unallocated_reconciled_cost_myr` | 空 | `totals.unallocated_reconciled_cost_myr`（8 位小数）；`null` 时空 |
| 42 | `prepaid_allowance_covered_amount` | 分组项 `prepaid.allowance_covered_amount` | `totals.prepaid.allowance_covered_amount` |
| 43 | `subscription_fee_income` | 空 | `totals.subscription_fee_income`；`null`（带项目、供应商、模型或功能筛选）时空 |

- 手续费、订阅费收入与扣手续费后的毛利**只在 `TOTAL` 行**，不分摊到任何 `GROUP` 行；两个期间口径由第 28、29 列写明。
  `TOTAL` 行第 25、26、37 列的毛利含第 43 列的订阅费收入（公式见上文「额度抵扣额与订阅费收入」）；第 42 列抵扣额只供
  参考，不进第 16、17、25、26、34、37 列的任何毛利。第 42、43 列是金额（8 位小数），xlsx 里是文本单元格。
- 第 14 列 `prepaid_billable_cost` 与 JSON 的 `prepaid.billable_cost` 同一口径：**收入含 Rebill 差额，按原事件的维度与
  `occurred_at` 归属；估算成本仍是事件处理时的快照**（见上文）。第 16、17、34 列与 `TOTAL` 行第 25、26、37 列随之变化；
  第 15、19、32、35 列不受 Rebill 影响。列与表头不变。
- 第 27 列 `cost_basis` 仍是 `estimated`，指第 15、19 列的估算成本；第 32–36 列是按估算成本比例分摊的对账后成本
  （第 38 列写明口径），**不是逐请求的实际成本**。`reconciliation_coverage` 的 `period_start` / `period_end` 与
  `fully_in_range` 不进文件。
- **不可分摊的已对账成本**（`allocatable = false`，E = 0 而 R > 0）不进第 32–37 列的任何成本与毛利，也不进第 39 列；
  它们的月份与 R 之和只由 `TOTAL` 行第 40、41 列披露，与 JSON 的 `totals.unallocated_reconciled_months` /
  `unallocated_reconciled_cost_myr` 一致。
- **公式注入防护只作用于 `group_key`、`group_name`、`reconciled_months` 与 `unallocated_reconciled_months`**（功能标签、
  公司名、模型代码来自输入，两个月份列含供应商代码）：以 `=`、`+`、`-`、`@`、制表符或回车开头时前加单引号。数值列不加：
  负毛利 `-0.40000000` 保持是数。
- **文件名**：`usage-analytics_<group_by>_<from>_<to>.csv`，`<from>` / `<to>` 是解析后的 UTC 时刻加 8 小时、按
  `%Y%m%dT%H%M%S` 格式化再接字面 `MYT`，例 `usage-analytics_month_20260101T000000MYT_20270101T000000MYT.csv`；
  不拼任何请求里的原始字符串。
- **xlsx**（`format=xlsx`）：文件名主干与 CSV 相同、扩展名换成 `.xlsx`，即
  `usage-analytics_<group_by>_<from>_<to>.xlsx`，例 `usage-analytics_month_20260101T000000MYT_20270101T000000MYT.xlsx`；
  一个工作表，名为 `usage-analytics`；表头（同样是上表的 43 列，与 CSV 共用同一个列常量）、行数、行序（`GROUP` 行在前、
  `TOTAL` 行恒在末尾）与每个单元格的值都与同参数的 CSV 相同。单元格类型、公式前缀、控制字符、响应头与求和写法同「客户导出」一节的 [xlsx 格式](#xlsx-格式)：金额、比率
  与平均值是文本单元格（与 CSV 逐字相同），整数列是这 10 列：`event_count`、`token_event_count`、`input_tokens`、
  `output_tokens`、`cache_creation_input_tokens`、`cache_read_input_tokens`、`prepaid_event_count`、
  `internal_event_count`、`paid_payment_count`、`gateway_fee_unknown_count`（值不超过 15 位时是数字单元格，否则退回文本）；
  其余列都是文本单元格。**xlsx 与 CSV 含同样的内部成本、毛利与手续费，同样不得转发给客户。**
- **行数上限**：最多 **20 000 个分组**（`TOTAL` 行不计入）；超过时 422 `EXPORT_TOO_LARGE`，不返回部分文件，缩短区间
  或加筛选条件后重试。
- **导出名额**：与「客户导出」一节的导出名额**共用**同一个进程级名额（同一进程同一时刻至多一个
  导出在生成或下载，管理端与客户端之间也共用）；被占用时 503 `EXPORT_BUSY`，带 `Retry-After: 5`，不发任何查询。
- **数据库未配置**：503，早于获取导出名额。
- **意外错误**（如查询时数据库断连）：500 `INTERNAL_ERROR`，信封与通用 500 相同；服务端记一条带栈的
  `admin_usage_analytics_export_failed`（只带路径）。名额在请求结束时释放。
- 只读：分组、合计与手续费块在一个只读会话里查（同一快照），不写任何表、**不写审计**、不落盘。成功时服务端记一条
  INFO `admin_usage_analytics_exported`，只带管理员内部 id、`group_by` 与 `GROUP` 行数，不带筛选值、公司名与金额。

---

## 管理端供应商成本对账

设计依据：设计闸门 #755 `APPROVED: design v1`，全文见
[design/AIH-TASK-242-provider-cost-reconciliation.md](design/AIH-TASK-242-provider-cost-reconciliation.md)
§2「口径」「管理端接口」。实现登记为 AIH-TASK-245。

管理员每月按供应商账单或成本页**手工录入**某个供应商在一个 UTC 自然月里的实际成本（来源币种原值、不含税），先预览、
再确认；确认写一行**不可变**的对账记录与一条审计。四个接口都只对 ADMIN（未登录 401 `TOKEN_INVALID`、非 ADMIN 403
`ADMIN_REQUIRED`；查询参数与请求体由框架在鉴权之前校验，非法输入可能先得 422）。路径里的 id 是记录的 `public_id`。

> ⚠️ 响应含 Acuven 内部的供应商成本，只在 `/api/v1/admin` 下；客户侧任何接口都没有这些字段（INV-7）。

### 口径

| 量 | 定义 |
| --- | --- |
| 期间 | 供应商 × **UTC 自然月**：`period_start = YYYY-MM-01T00:00:00`，`period_end` = 下月 1 日 0 点，左闭右开（`period_basis` 恒为 `utc_calendar_month`）。**不是**对账单的马来西亚月 |
| 范围 | 只含**经 AI 模块发出的调用**（事件的 `event_id` 出现在 AI 模块的 outbox 里，`scope` 恒为 `AI_MODULE`）；集成方用自己的供应商密钥上报的同供应商用量不在范围内 |
| `estimated_event_count` | 范围内、`occurred_at` 在期间内、已处理的事件数 |
| `estimated_source_cost` | 这些事件里来源币种等于录入币种的来源成本之和 |
| `estimated_cost_myr` | 这些事件的估算 MYR 成本之和 |
| `source_total` | 录入的实际成本（来源币种，≥ 0，至多 8 位小数） |
| `reconciled_cost_myr` | 录入币种为 MYR 时等于 `source_total`；否则 `source_total × fx_rate_applied` 舍入到 8 位（只舍入一次）。汇率取**期间最后一刻**（`period_end` 减 1 微秒，`fx_rate_moment`）生效的**已发布**汇率版本 |
| `source_variance` / `source_variance_rate` | `source_total − estimated_source_cost`；除以 `estimated_source_cost`，分母为 0 时 `null` |
| `myr_variance` / `myr_variance_rate` | `reconciled_cost_myr − estimated_cost_myr`；同上 |
| `exceeds_threshold` | 来源币种差额率的绝对值 ≥ `variance_threshold`（`"0.05"`，即 5%）；或估算为 0 而实际大于 0。阈值**按来源币种**判，不混入月内汇率波动；只用于页面高亮、不告警 |
| `unprocessed_event_count` | 期间内属于 AI 模块、尚未处理的事件数（不限供应商） |
| `outbox_unsettled_count` | AI 模块 outbox 里 `created_at` 在期间内、还没投递完（待发、发送中、暂存、死信）的行数 |
| `outbox_discarded_count` | 同一区间已丢弃的行数 |

- **MYR 录入**：`fx_rate_version_id`、`fx_rate_applied`、`fx_rate_moment` 三个都为 `null`。非 MYR 时 `fx_rate_version_id`
  是汇率版本的 `public_id`，`fx_rate_applied` 是去掉末尾 0 的精确十进制串（如 `"4.4"`）。
- **诊断计数的含义**：未处理与未投递的调用已被供应商计费、估算里还没有，会让差额偏正；已丢弃的永远没有估算；outbox
  按 `created_at` 归期是近似，月界附近可能差一两笔。计数在确认时快照进记录。
- 金额是恰好 8 位小数的十进制字符串；差额率与阈值是去掉末尾 0 的十进制字符串；全程 `Decimal`、不经 float。时间字段是
  不带时区的 UTC，写法同「管理端汇率」：没有 `Z`，例 `2026-12-01T00:00:00`、`2026-12-31T23:59:59.999999`。
- **只追加**：记录行不可改、不可删。更正 = 追加一行取代行（带 `supersedes_id` 与必填理由），新行为当前版本、旧行为
  「已被取代」，都保留。同一供应商、范围、月份至多一个根记录，每行至多被取代一次。
- **不改任何已计费金额**：对账不改用量事件（含估算快照）、钱包、账本与对账单，不发补偿交易。

### 对账记录对象

| 键 | 含义 |
| --- | --- |
| `reconciliation_id` | 记录的 `public_id`；预览为 `null` |
| `provider_code`、`scope`、`billing_month`、`period_basis`、`period_start`、`period_end` | 期间与范围 |
| `source_document_reference` | 来源说明（去首尾空白后 1–255 字符） |
| `source_currency`、`source_total` | 录入的币种与实际成本 |
| `fx_rate_version_id`、`fx_rate_applied`、`fx_rate_moment` | 换算用的汇率（MYR 时都为 `null`） |
| `reconciled_cost_myr` | 换算后的实际 MYR 成本 |
| `estimated_event_count`、`estimated_source_cost`、`estimated_cost_myr` | 估算（确认时的快照） |
| `source_variance`、`source_variance_rate`、`myr_variance`、`myr_variance_rate` | 两种差额与差额率 |
| `exceeds_threshold`、`variance_threshold` | 是否超阈值；阈值 `"0.05"` |
| `unprocessed_event_count`、`outbox_unsettled_count`、`outbox_discarded_count` | 诊断计数 |
| `coverage_method` | 恒为 `PERIOD_AGGREGATE`（供应商 × 期间一个合计数，不分模型） |
| `supersedes_id`、`reason` | 被取代行的 `public_id` 与更正理由；根记录都为 `null` |
| `is_current` | 是否当前版本；预览为 `null` |
| `created_at`、`created_by_email` | 确认时刻（整秒 UTC）与确认人；预览为 `null` |

示例（虚构金额）：

```json
{
  "reconciliation_id": "00000000-0000-0000-0000-000000000000",
  "provider_code": "anthropic", "scope": "AI_MODULE", "billing_month": "2026-12",
  "period_basis": "utc_calendar_month",
  "period_start": "2026-12-01T00:00:00", "period_end": "2027-01-01T00:00:00",
  "source_document_reference": "Cost page, platform workspace, 2026-12",
  "source_currency": "USD", "source_total": "11.70000000",
  "fx_rate_version_id": "00000000-0000-0000-0000-000000000000",
  "fx_rate_applied": "4.4", "fx_rate_moment": "2026-12-31T23:59:59.999999",
  "reconciled_cost_myr": "51.48000000",
  "estimated_event_count": 2, "estimated_source_cost": "10.50000000", "estimated_cost_myr": "46.80000000",
  "source_variance": "1.20000000", "source_variance_rate": "0.1142857142857142857142857143",
  "myr_variance": "4.68000000", "myr_variance_rate": "0.1",
  "exceeds_threshold": true, "variance_threshold": "0.05",
  "unprocessed_event_count": 1, "outbox_unsettled_count": 1, "outbox_discarded_count": 1,
  "coverage_method": "PERIOD_AGGREGATE",
  "supersedes_id": null, "reason": null, "is_current": true,
  "created_at": "2027-01-05T02:00:00", "created_by_email": "…"
}
```

### `GET /api/v1/admin/provider-cost-reconciliations/months` —— 月份总览

- `provider_code` 必填，`^[a-z0-9_.-]{1,64}$`，格式不符 422 `VALIDATION_ERROR`；格式对但目录里没有这个供应商 → 404
  `AI_PROVIDER_NOT_FOUND`（不返回一串未对账的月份）。
- 200，`data.items`：从首个对账月（`2026-12`）到最近一个已结束的 UTC 月，**最近的在前**，至多 24 个；不分页。首个对账月
  还没结束时为空列表。每项恰好 `{billing_month, period_start, period_end, status, current}`：`status` 为 `RECONCILED`
  （`current` 是当前版本的记录对象）或 `NOT_RECONCILED`（`current` 为 `null`）。

### `POST /api/v1/admin/provider-cost-reconciliations/preview` —— 预览

请求体恰好七个字段（多带任何字段，含 `expected_*`，都是 422）：

| 字段 | 规则 |
| --- | --- |
| `provider_code` | 必填，1–64 字符；查不到 → 404 `AI_PROVIDER_NOT_FOUND` |
| `billing_month` | 必填，1–7 字符；不是 `YYYY-MM`、早于首个对账月或还没结束 → 422 `RECONCILIATION_MONTH_INVALID` |
| `source_currency` | 必填，`^[A-Z]{3}$` |
| `source_total` | 必填，**JSON 字符串** `[0-9]{1,9}(\.[0-9]{1,8})?`（整数至多 9 位、允许 0）；数字、符号、指数写法都是 422 |
| `source_document_reference` | 必填，去首尾空白后 1–255 字符；写工作区或账单与月份，不写合同价 |
| `supersedes_id` | 可选，被更正记录的 `public_id`（1–64 字符，不校验 UUID 格式）；查不到（含不是 UUID 的值）→ 404 `PROVIDER_COST_RECONCILIATION_NOT_FOUND` |
| `reason` | 更正理由，去首尾空白后 1–255 字符；带 `supersedes_id` 时必填，不带时必须为 `null`，否则 422 `VALIDATION_ERROR` |

200，记录对象（`reconciliation_id`、`is_current`、`created_at`、`created_by_email` 为 `null`）。**不写库**。

### `POST /api/v1/admin/provider-cost-reconciliations` —— 确认

请求体恰好九个字段：预览的七个，加两个必填的期望值（取自预览的响应）：

| 字段 | 规则 |
| --- | --- |
| `expected_event_count` | JSON 整数，≥ 0；布尔值与字符串都是 422 |
| `expected_estimated_source_cost` | **JSON 字符串** `[0-9]{1,12}(\.[0-9]{1,8})?`（允许 0） |

201，记录对象（`is_current` 为 `true`）。同一事务写记录与一条审计 `PROVIDER_COST_RECONCILIATION_CREATE`（审计不含来源说明）。
期望值与当前估算不等 → 409 `RECONCILIATION_ESTIMATE_CHANGED`（预览之后有事件被处理），重新预览后再确认。

### `GET /api/v1/admin/provider-cost-reconciliations/{reconciliation_id}` —— 详情

路径参数不做格式校验，查不到（含不是 UUID 的值）一律 404 `PROVIDER_COST_RECONCILIATION_NOT_FOUND`。200，恰好四个键：

| 键 | 含义 |
| --- | --- |
| `reconciliation` | 这条记录 |
| `chain` | 同一供应商、范围、月份的整条更正链（最早的在前），每项带 `is_current` |
| `live_estimate` | 按这条记录的供应商、期间与币种**现在**重算：`estimated_event_count`、`estimated_source_cost`、`estimated_cost_myr`、`currency_mismatch_count`（范围内来源币种不是录入币种的事件数）、`unprocessed_event_count` |
| `estimate_changed_since_confirmation` | 实时的事件数、来源成本、MYR 估算任一与记录上的快照不等，**或** `currency_mismatch_count > 0` 时为 `true`；未处理数不参与判定 |

详情只读：不取汇率、不重算差额（差额来自记录上的快照）。

### 错误

信封照「通用约定」；业务错误只有 `code` 与 `message`，不带 `details`。422 `VALIDATION_ERROR` 只列字段名、不回显值。
检查顺序（预览与确认相同，第一个不过的就返回）：请求体 → 理由 → 月份 → 供应商 → 被取代记录 / 已有根 → 汇率 →
换算后金额 → 估算与币种 →（仅确认）期望值。

| HTTP | `code` | 何时 |
| --- | --- | --- |
| 422 | `VALIDATION_ERROR` | 请求体或查询参数不合规 |
| 422 | `RECONCILIATION_REASON_INVALID` | 理由与 `supersedes_id` 不配对，或去首尾空白后为空、长于 255（服务层再挡一次） |
| 422 | `RECONCILIATION_MONTH_INVALID` | 月份不是 `YYYY-MM`、早于首个对账月或还没结束 |
| 404 | `AI_PROVIDER_NOT_FOUND` | 供应商代码查不到 |
| 404 | `PROVIDER_COST_RECONCILIATION_NOT_FOUND` | 详情的 id 或 `supersedes_id` 查不到（含不是 UUID 的值） |
| 422 | `RECONCILIATION_SUPERSEDES_MISMATCH` | 被取代记录的供应商、范围或月份与请求不同 |
| 409 | `RECONCILIATION_NOT_CURRENT` | 被取代记录已有后继（含并发更正的后提交者） |
| 409 | `RECONCILIATION_EXISTS` | 不带 `supersedes_id` 而该月已有记录（含并发确认的后提交者）；前端收到后**重新拉月份总览**，对当前版本更正 |
| 422 | `FX_RATE_UNAVAILABLE` | 非 MYR 录入而期间最后一刻没有生效的已发布汇率 |
| 422 | `RECONCILIATION_AMOUNT_OUT_OF_RANGE` | 换算后的 MYR 成本放不进 `DECIMAL(20,8)` |
| 422 | `SOURCE_CURRENCY_MISMATCH` | 范围内有事件的来源币种与录入币种不同 |
| 409 | `RECONCILIATION_ESTIMATE_CHANGED` | 仅确认：期望值与当前估算不等 |

`RECONCILIATION_EXISTS` 与 `RECONCILIATION_NOT_CURRENT` 在预览时也可能返回。

---

## 管理端 Rebill

设计依据：设计闸门 #830 `APPROVED: design v12`，全文见
[design/AIH-TASK-253-usage-rebill.md](design/AIH-TASK-253-usage-rebill.md) §2「口径」「选事件」「预览指纹」「管理端接口」与 §6。
实现登记为 AIH-TASK-256：`app/api/admin_rebills.py`、`app/schemas/usage_rebills.py`，业务规则在
`app/services/usage_rebill.py` 与 `app/services/rebill_pricing.py`。

已计费（`PROCESSED`）的预付用量事件发现算错了钱时，管理员对**一个客户**的一组事件按更正版本重算：先预览（旧计费、新计费、
差额），再确认（必填原因、带幂等键）。确认在客户钱包写**恰好一行** `REBILL_CREDIT`（多扣了，退回）或 `REBILL_DEBIT`（少扣了，
补扣），逐事件的明细另存。事件行、原 `AI_USAGE` 账本行与已定稿的对账单一个字节都不改。不许手填金额（那是[手工调账](#管理端手工调账)）；
未计费的错误事件走[重新入队](#管理端用量事件重新入队)，不走这里。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `POST /api/v1/admin/rebills/preview` | 200，预览 | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/rebills` | 201 首次 / 200 重放，Rebill 详情加 `replayed` | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `GET /api/v1/admin/rebills` | 200，一页 Rebill（游标分页） | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/admin/rebills/{rebill_id}` | 200，Rebill 详情 | 401 / 403 / 404 / 500 / 503 |

- 只有 ADMIN 能调（每个处理函数第一条语句就是鉴权）：未登录 401 `TOKEN_INVALID`，门户（CUSTOMER）会话 403 `ADMIN_REQUIRED`。
  请求体与 `limit` 由框架在鉴权**之前**校验，非法输入可能先得 422；列表的 `cursor` 在鉴权之后判。客户门户没有任何 Rebill 接口。
- 路径名是 `rebills`，不是 spec §89 的 `reprocess`。路径里的 `rebill_id` 是 Rebill 的 `public_id`。
- **成本只在管理端**（INV-7）：明细的 `corrected_estimated_provider_cost_myr` 是 Acuven 内部的估算成本。客户只在钱包流水里看到
  `REBILL_*` 行（类型、金额、余额、`description` 为 `Rebill correction (<N> usage events)`、时间）；账本行的 `metadata` 只有
  Rebill id 与事件数，没有任何成本字段。客户侧不发邮件，门户用量页仍显示事件处理时的计费额。
- 金额一律是恰好 8 位小数的十进制字符串（`money_text`），全程 `Decimal`。时间字段是不带时区的 UTC。
- 所有引用都是 `public_id`（客户、事件、项目、规则、价格版本、对账单、账本行）；`provider` / `model` 是目录的 `code`。
  响应不含内部自增 id。

### 口径

| 量 | 定义 |
| --- | --- |
| 当前有效计费 `eff(e)` | 事件 `e` 最近一条更正明细（明细 id 最大）的 `corrected_charge`；没有明细时是事件的 `billable_cost`。恒有 `eff(e) = billable_cost + Σ 该事件明细的 difference` |
| 当前有效版本 `refs(e)` | 最近一条明细的更正规则与更正价格版本；没有明细时是事件快照的 `pricing_rule_id` 与 `provider_price_version_id`。汇率版本始终是事件快照的那一版 |
| 更正版本 | 请求里的 `corrective_pricing_rule_id`、`corrective_provider_price_version_id`，各自可省略；省略的那一项取 `refs(e)` 的对应项。两项都省略 = **按当前有效版本重算**（修了计价 bug 之后用） |
| 新计费 `new(e)` | 用事件的数量、更正价格版本的单价、事件快照的汇率与更正规则，经计价引擎算出并舍入一次（8 位小数，`ROUND_HALF_UP`），与计费同一套代码 |
| 差额 `d(e)` | `new(e) − eff(e)`。`d(e) = 0` 的事件不进明细，只计入 `unchanged_count` |
| 合计 | `previous_total = Σ eff(e)`、`corrected_total = Σ new(e)`、`difference = corrected_total − previous_total`，**只按差额不为 0 的事件**（即明细里的那些）；`event_count` 是明细行数 |
| 账本行 | 金额 `= −difference`：`difference < 0` 写 `REBILL_CREDIT`（金额为正，余额增加），`difference > 0` 写 `REBILL_DEBIT`（金额为负，余额减少） |
| `original_period` | 原 `AI_USAGE` 账本行按对账单「账本归属规则」的归属月（`occurred_at` 所在马来西亚月，晚于该月 cut-off 才入账的取入账所在马来西亚月）；计费额为 0、没有原账本行的事件取 `occurred_at` 所在马来西亚月。`YYYY-MM` |
| `original_statement_id` | 这个客户、这个原账期已存在的月度对账单（存在即已定稿）的 `public_id`；没有为 `null`。原对账单只被引用、不被改写 |

- **更正版本必须已审批发布过**（`PUBLISHED` 或 `RETIRED`），**不看它的生效区间**：更正版本的意义就是「过去那一刻本该用它」。
  `DRAFT` 与 `DISCARDED` 不可用。
- **更正价格版本**须与事件的供应商、模型相同，来源币种与事件快照的 `provider_source_currency` 相同（汇率沿用快照），分量覆盖事件
  计量类型需要的全部分量；否则 422 `REBILL_PRICE_NOT_APPLICABLE`。
- **更正规则**的客户、项目、供应商、模型各自为空或等于事件的对应值（别的客户、别的项目、别的模型的规则不适用），FIXED_RATE 的
  分量覆盖需要的分量；否则 422 `REBILL_RULE_NOT_APPLICABLE`。
- 任一事件不适用，整个请求失败（不部分执行），消息里带**第一个**不适用事件的 `public_id`。
- 同一事件可以更正多次，每次以 `eff(e)` 为基准。撤销一次 Rebill = 再做一次 Rebill，把版本改回去。
- 补扣可以让余额变负：余额 ≤ 0（正好为 0 也算）时客户照常停机（`SUSPENDED`）；补退让余额 > 0 时照常复机（`ACTIVE`），与账本行同一事务。
- Rebill 行按它的 `created_at`（确认时刻，整秒 UTC）的马来西亚月计入当月对账单的 `prior_period.rebill`；用量分析的收入按原事件的
  维度与 `occurred_at` 计入差额。

### 请求体

预览与确认共用下面四个字段；`extra` 一律拒绝（不能带金额、`tenant_id`、`created_by` 或任何内部 id），多带任何字段都是 422。

| 字段 | 规则 |
| --- | --- |
| `customer_id` | 必填，客户的 `public_id`（1–64 字符）。一次 Rebill 只属于一个客户 |
| `selection` | 必填，两种形状**二选一**，见下 |
| `corrective_pricing_rule_id` | 可选，更正规则的 `public_id`（1–64 字符）；省略或 `null` = 取 `refs(e)` |
| `corrective_provider_price_version_id` | 可选，更正价格版本的 `public_id`（1–64 字符）；省略或 `null` = 取 `refs(e)` |

`selection` 的两种形状：

- **显式事件** `{"usage_event_ids": [...]}`：1 到 1000 个**不重复**的事件 `public_id`。任一不存在 404 `USAGE_EVENT_NOT_FOUND`；任一不属于
  该客户、不是 `PROCESSED`、或处理时不是预付，409 `USAGE_EVENT_NOT_REBILLABLE`（消息带它的 `public_id`）。其余都可重算时，只要有一个
  **用过订阅额度**（`allowance_covered_amount > 0`），整个请求 409 `REBILL_EVENT_ALLOWANCE_COVERED`（消息带它的 `public_id`），什么都不写。
- **条件** `{"occurred_from", "occurred_to", "project_id"?, "provider"?, "model"?}`：按 `occurred_at` 取 `[occurred_from, occurred_to)`（含起点、
  不含终点，UTC 比较）。两个时间都必填，RFC 3339、**必须带时区**，小数秒至多 6 位（到微秒），换成 UTC；`occurred_from` 必须早于
  `occurred_to`。`project_id` 是该客户的项目 `public_id`（不属于该客户 404 `PROJECT_NOT_FOUND`）；`provider` / `model` 与**目录的
  `code`** 比较（不是上报的原始字符串）。只选该客户的、`PROCESSED` 的、处理时是预付的事件，按事件 id 升序；**用过订阅额度的事件
  排除在外**，条数在预览的 `allowance_covered_excluded` 里。匹配数（排除之后）超过 1000 → 422 `REBILL_SELECTION_TOO_LARGE`（消息
  `Selection matches <N> usage events; at most 1000.`，不截断）；为 0（含全部被排除）→ 409 `NOTHING_TO_REBILL`。

**用过订阅额度的事件不能重算**（设计闸门 #952 `APPROVED: design v9`，[design/SUBSCRIPTION-BILLING.md](design/SUBSCRIPTION-BILLING.md)
§2.6「Rebill 重算」）：这类事件的 `billable_cost` 只是钱包实际扣的部分，完整客户价是 `billable_cost + allowance_covered_amount`；重算拿
新的完整价格与 `billable_cost` 比，会把额度抵掉的部分重新收一遍。显式指定时 409，按条件选时排除。需要更正这类事件时用
[手工调账](#管理端手工调账)。

两种都给、都不给、混用（显式事件加任何一个条件字段）、时间不带时区 / 超过 6 位小数 / 不是合法时间、`occurred_from` 不早于
`occurred_to`、列表为空 / 超过 1000 个 / 有重复：422 `VALIDATION_ERROR`（只列字段名，不回显值）。

服务端把 `selection` **规范化**后参与预览指纹与审计：显式事件的 id 按字符串升序；条件形状五个键都在，时间写成 UTC 的
`YYYY-MM-DDTHH:MM:SS.ffffffZ`（6 位微秒），没给的可选项为 `null`。所以 `2026-11-10T08:00:00+08:00` 与 `2026-11-10T00:00:00.000000Z`
是同一个请求。

确认另加三个必填字段：

| 字段 | 规则 |
| --- | --- |
| `preview_token` | 预览响应里的 `preview_token`：恰好 64 位**小写**十六进制 |
| `reason` | 去首尾空白（含不换行空格等全部 Unicode 空白）后 1–255 字符；存的是去首尾空白后的值 |
| `idempotency_key` | **小写** UUID（`xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`，大写字母 422）。页面在进入确认步骤时生成一次，重试沿用 |

### `POST /api/v1/admin/rebills/preview` —— 预览

一个只读事务，不加锁、**不写任何行、不写审计**。200：

| 键 | 含义 |
| --- | --- |
| `lines` | 差额不为 0 的事件，按事件 id 升序；每项见下表「明细」 |
| `unchanged_count` | 选中但差额为 0 的事件数 |
| `allowance_covered_excluded` | 条件选择时因用过订阅额度而排除的事件数（不在 `lines`、`unchanged_count` 与合计里）；没有、或显式事件时为 `0`。这些事件用[手工调账](#管理端手工调账)更正 |
| `event_count` / `previous_total` / `corrected_total` / `difference` | 只按 `lines` 里的事件（见「口径」） |
| `ledger_type` / `ledger_amount` | 确认后将写的账本类型与金额（`= −difference`）；**没有可入账的差额**（`lines` 为空或 `difference` 为 0）时两者都为 `null`，页面据此禁用确认 |
| `balance` / `balance_after` | 当前余额与 `balance − difference`（只作提示，确认时以锁内的余额为准） |
| `preview_token` | 预览指纹，确认时原样带回 |

**明细**（预览的每一行；详情的每一行另加 `rebill_id`）：

| 键 | 含义 |
| --- | --- |
| `usage_event_id` / `occurred_at` | 事件的 `public_id` 与发生时刻 |
| `project` | 事件所属项目的 `public_id`（事件没有项目时为 `null`） |
| `provider` / `model` | 目录的 `code`，与条件选择用的一致 |
| `previous_charge` / `corrected_charge` / `difference` | `eff(e)`、`new(e)` 与 `d(e)` |
| `previous_pricing_rule` / `previous_provider_price_version` | `refs(e)` 的 `public_id` |
| `corrected_pricing_rule` / `corrected_provider_price_version` | 重算所用规则与价格版本的 `public_id` |
| `corrected_estimated_provider_cost_myr` | 按更正价格版本算出的估算成本（**只给管理端看**；用量分析的成本仍以事件原快照为准） |
| `original_period` / `original_statement_id` | 原账期与原对账单的 `public_id`（见「口径」） |

没有可入账的差额时预览仍是 200；只有确认才返回 409 `NOTHING_TO_REBILL` / `REBILL_NET_ZERO`。条件选择匹配为 0 时预览也是 409
`NOTHING_TO_REBILL`（没有可展示的事件）。

**预览指纹** `preview_token` 是下列内容的规范 JSON 的 sha256（64 位十六进制）：客户、两个更正版本、规范化的 `selection`，以及按事件
id 升序的每个选中事件（包括差额为 0 的，不含因用过订阅额度被排除的）的 `[事件 public_id, eff(e), new(e), 最近明细 id]`。它不是秘密，只用来比较：确认时服务端在
钱包锁内用同样的输入重算，不一致就 409 `REBILL_PREVIEW_STALE`。

### `POST /api/v1/admin/rebills` —— 确认

请求体是预览的全部字段，加 `preview_token`、`reason`、`idempotency_key`。一个事务包住锁钱包、幂等查重、锁内重新选事件与重算、
指纹比对、账本行（含停复机与低余额事件）、Rebill 行与明细、一条审计 `REBILL`（`entity_type` 为 `usage_rebill`；含客户计费额、差额、
更正版本、规范化的 `selection` 与原因，不含估算成本）；任何一步失败整体回滚，什么都不留。

- **201**：Rebill 详情（见下）加 `"replayed": false`。
- **同一幂等键、同一请求重发**：**200**，返回第一次的结果，`"replayed": true`，什么都不写。「同一请求」比较的是客户、两个更正版本、
  规范化的 `selection`、`preview_token` 与去首尾空白后的原因。幂等判定**先于**指纹比对：第一次已提交时，即使之后状态又变了，
  同键重发仍得到原结果，而不是 409 `REBILL_PREVIEW_STALE`。
- **同一幂等键、不同请求**：409 `REBILL_CONFLICT`。
- **一次 Rebill 的对象 = 预览展示的那组事件**。条件选择只是帮管理员**找出**这组事件，不是「确认时刻该范围内的全部事件」的承诺：
  确认时锁内重新选出的集合、每个事件的基准、新计费与最近明细都必须与预览逐个相同，否则 409 `REBILL_PREVIEW_STALE`（预览之后有别的
  Rebill 改了同一事件、匹配集合变了、或请求参数与预览时不同），重新预览后再确认。**预览之后才计费的事件不在本次范围**：它们由下一次
  预览发现，再做一次 Rebill；本次只改明细里列出的事件，没列出的保持原计费，预览展示的就是将要入账的全部内容。
- **建议**：`occurred_to` 取已过 T+1 cut-off 的时刻，避免与仍在计费的用量交错（只是建议，不强制）。
- **响应丢失或超时**（500、连接中断）：调用方无法区分「已完整提交」与「已完整回滚」，不会有一半。必须用**同一幂等键**重发：已提交
  → 200 `replayed: true`；已回滚 → 照常执行。**不得换新幂等键直接确认：要换键，必须先重新预览**（新预览已反映第一次是否提交）。
- 锁等待超时与死锁是 500，不自动重试；同键重发即可。

### `GET /api/v1/admin/rebills` —— 列表

只读。按 Rebill 的内部 id **倒序**（最新确认的在前），**游标分页**、不给总数：

| 参数 | 规则 |
| --- | --- |
| `customer_id` | 可选，客户的 `public_id`。不存在时是空页（`items` 为 `[]`、`next_cursor` 为 `null`），不报 404（与[用量事件列表](#管理端用量事件查询)的同名筛选一样） |
| `cursor` | 可选，上一页的 `next_cursor`（即上一页最后一条 Rebill 的 `public_id`）。不存在 → 422 `VALIDATION_ERROR` |
| `limit` | 1–100，默认 50；越界 422 |

200：`{"items": [...], "next_cursor": …}`。`next_cursor` 在还有下一页时是本页最后一条的 `public_id`，否则 `null`。游标按 id 取
「比它更早」的行，所以翻页期间新增的 Rebill 只会出现在第一页之前，不会让已翻过的页重复或漏看。每项恰好：

| 键 | 含义 |
| --- | --- |
| `id` / `customer_id` | Rebill 与客户的 `public_id` |
| `event_count` / `difference` | 明细行数与合计差额 |
| `ledger_type` / `ledger_amount` | 那一行账本的类型（`REBILL_CREDIT` / `REBILL_DEBIT`）与金额（`= −difference`） |
| `reason` / `created_by_email` / `created_at` | 原因、确认人与确认时刻（整秒 UTC） |

### `GET /api/v1/admin/rebills/{rebill_id}` —— 详情

只读。列表项的全部字段，再加：

| 键 | 含义 |
| --- | --- |
| `previous_total` / `corrected_total` | 两个合计（`difference = corrected_total − previous_total`） |
| `corrective_pricing_rule_id` / `corrective_provider_price_version_id` | 请求里的更正规则与价格版本的 `public_id`；没给为 `null` |
| `wallet_transaction_id` | 那一行 `REBILL_*` 账本的 `public_id` |
| `lines` | 全部明细，按明细 id 升序；字段同预览的「明细」，另加 `rebill_id`（明细所属 Rebill 的 `public_id`） |

查不到（含不是 UUID 的值）404 `REBILL_NOT_FOUND`。确认的响应与详情相同，另加 `replayed`。

### 错误

信封照「通用约定」；业务错误只有 `code` 与 `message`，不带 `details`。消息不带金额：超限的匹配数与不适用事件的 `public_id` 只在消息里，
不加响应字段。

| HTTP | `code` | 何时 |
| --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | `customer_id` 查不到 |
| 404 | `USAGE_EVENT_NOT_FOUND` | 显式事件里有不存在的 `public_id` |
| 404 | `PROJECT_NOT_FOUND` | 条件里的 `project_id` 不存在或不属于该客户 |
| 404 | `PRICING_RULE_NOT_FOUND` | 更正规则查不到 |
| 404 | `PRICE_VERSION_NOT_FOUND` | 更正价格版本查不到（与价格版本接口同名） |
| 404 | `REBILL_NOT_FOUND` | 详情的 `rebill_id` 查不到 |
| 409 | `REBILL_NOT_PREPAID` | 客户是内部计量（`INTERNAL_METERED_ONLY`） |
| 409 | `USAGE_EVENT_NOT_REBILLABLE` | 显式事件属于别的客户、不是 `PROCESSED`、或处理时不是预付 |
| 409 | `REBILL_EVENT_ALLOWANCE_COVERED` | 显式事件里有用过订阅额度的（`allowance_covered_amount > 0`，预览与确认），什么都不写；用[手工调账](#管理端手工调账)更正 |
| 409 | `NOTHING_TO_REBILL` | 条件匹配为 0（含全部因用过额度被排除；预览与确认）；仅确认：没有差额不为 0 的事件 |
| 409 | `REBILL_NET_ZERO` | 仅确认：补退与补扣相抵为 0（需要时分两次做） |
| 409 | `REBILL_PREVIEW_STALE` | 仅确认：预览之后数据或参数变了，重新预览 |
| 409 | `REBILL_CONFLICT` | 仅确认：同一幂等键已用于不同的请求 |
| 409 | `ACCOUNT_CLOSED` | 仅确认：客户已关户，什么都不写 |
| 422 | `VALIDATION_ERROR` | 请求体或查询参数不合规（见「请求体」与列表参数） |
| 422 | `REBILL_SELECTION_TOO_LARGE` | 条件匹配超过 1000 条 |
| 422 | `REBILL_PRICE_NOT_APPLICABLE` | 更正价格版本不适用于某个事件 |
| 422 | `REBILL_RULE_NOT_APPLICABLE` | 更正规则不适用于某个事件 |
| 422 | `AMOUNT_OUT_OF_RANGE` | 重算结果、合计或确认后的余额放不进 `DECIMAL(20,8)` |

---

## 钱包核对

设计依据：设计闸门 #474 `APPROVED: design v13`，全文见
[design/AIH-TASK-129-wallet-reconciliation.md](design/AIH-TASK-129-wallet-reconciliation.md) §2「管理端接口」。
实现登记为 AIH-TASK-134。

后台每天对全部租户的钱包做一次只读核对：逐个钱包按序读账本，判定余额、版本、序号、余额链与计费状态是否与账本一致
（判定规则同 `verify_wallet`）。核对本身不改钱包、不改账本；发现不一致按数据事故处理（见 `docs/runbook.md`），
同时[内部告警接口](#内部告警接口)的 `wallet_negative_balance` 维度变 P1。这两个接口让管理员看到核对跑了哪些、
哪些客户的钱包不一致、问题码是什么。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/wallet-reconciliation/runs` | 200，运行分页 | 401 / 403 / 422 / 503 |
| `GET /api/v1/admin/wallet-reconciliation/runs/{run_id}/findings` | 200，不一致分页 | 401 / 403 / 404 / 422 / 503 |

只有 ADMIN 能调。**只读**：不写审计、不写日志、不写任何行。

### 查询参数（两个接口相同）

| 参数 | 规则 |
| --- | --- |
| `page` / `page_size` | 见[分页](#分页spec-108)：1–10000 与 1–100，默认 1 与 20；超出范围 422，在鉴权**之前**校验 |

没有筛选参数。未知的查询参数不报错，与其他列表接口一致。

### 核对运行

一次核对运行是一行记录。运行分段推进（每 5 分钟推进一小段），所以一次运行通常要跨好几个周期才完成。

- **同一时刻至多一条 `RUNNING`**，由数据库的唯一约束保证。
- **一天通常一次完成的运行**：在马来西亚时间 03:00 之后的第一个周期开始（表里一条运行都没有时立即开始）；当天已有
  `COMPLETED` 的运行就不再开始。
- **但同一个 `run_date` 可能有多条运行**：
  - 当天没跑完的运行在马来西亚 00:00 之后的第一个周期被收尾为 `ABANDONED`；被收尾的 `ABANDONED` 行不挡住
    那一天再开始一条新的运行，所以同一个 `run_date` 可能有一条 `ABANDONED` 与之后的一条运行；
  - 极少数并发下（一个 worker 判断「今天还没有完成的运行」之后、开始之前，恰有另一条运行完成），同一天会多开始并
    完成一次，结果同样正确，只多一次全量核对。

`data` 是[分页](#分页spec-108)对象，`items` 里每一项恰好这 7 个键：

```json
{
  "run_id": "00000000-0000-0000-0000-000000000000",
  "run_date": "2026-10-29",
  "status": "COMPLETED",
  "started_at": "2026-10-28T19:05:00",
  "finished_at": "2026-10-28T19:12:00",
  "wallets_checked": 3,
  "wallets_inconsistent": 1
}
```

| 字段 | 说明 |
| --- | --- |
| `run_id` | 运行的对外 id（uuid4）；`…/runs/{run_id}/findings` 用它 |
| `run_date` | 运行所属的马来西亚日历日，`YYYY-MM-DD`（按 `started_at` 换算到 UTC+8） |
| `status` | `RUNNING`（进行中）、`COMPLETED`（已核对完开始前已有的全部租户）、`ABANDONED`（当天没跑完、被收尾；已记下的不一致保留） |
| `started_at` | 开始时刻 |
| `finished_at` | 完成或被收尾的时刻；`RUNNING` 时为 `null` |
| `wallets_checked` | 到目前为止核对过的租户数（每个租户一个钱包，所以也是钱包数）；`RUNNING` / `ABANDONED` 时是已核对的部分 |
| `wallets_inconsistent` | 其中不一致的钱包数，等于这次运行的不一致记录条数 |

时间与[管理端审计日志](#审计对象)的时间字段相同：不带时区的 UTC，精确到秒（见[时间](#时间)）。

**排序**：按 `started_at` 倒序（最新开始的在前）；同一时刻开始的按内部行 id 倒序（后插入的在前）。

响应里没有内部自增 id、核对游标与租约字段。

### 不一致记录

`GET …/runs/{run_id}/findings` 列出一次运行里**不一致**的钱包，一个钱包一条；**一致的钱包不记录**，所以
全部一致的运行这里是空列表（`total` 为 0）。运行仍在 `RUNNING` 时只列出已核对部分里发现的不一致。

`data` 是[分页](#分页spec-108)对象，`items` 里每一项恰好这 7 个键：

```json
{
  "customer_id": "00000000-0000-0000-0000-000000000000",
  "company_name": "Acme Sdn Bhd",
  "problem_codes": ["LEDGER_MISSING", "BALANCE_NOT_LEDGER_SUM", "VERSION_NOT_LAST_SEQUENCE"],
  "balance": "12.50000000",
  "wallet_version": 4,
  "ledger_rows": 0,
  "checked_at": "2026-10-28T19:06:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `customer_id` | 客户的 `id`（`public_id`），可直接用于[管理端客户管理](#管理端客户管理)的客户详情 |
| `company_name` | 客户的公司名（读取时的当前值） |
| `problem_codes` | 问题码的字符串数组，至少一个，按判定顺序（即下表顺序）排列 |
| `balance` | 核对那一刻钱包的余额，恰好 8 位小数的字符串（见[金额](#金额inv-10)）；钱包不存在（`WALLET_MISSING`）时为 `null` |
| `wallet_version` | 核对那一刻钱包的版本号（整数）；钱包不存在时为 `null` |
| `ledger_rows` | 核对时读到的账本行数；钱包不存在时为 0 |
| `checked_at` | 核对这个钱包的时刻，格式同上 |

`balance`、`wallet_version` 与 `ledger_rows` 都取自核对那一刻的一致性快照，不是现在的值。

问题码：

| 问题码 | 含义 |
| --- | --- |
| `WALLET_MISSING` | 租户没有钱包行。单独出现，不与其他码同时出现 |
| `LEDGER_MISSING` | 钱包版本大于 0，账本却一行都没有（例如账本被清空） |
| `BALANCE_NOT_LEDGER_SUM` | 钱包余额不等于账本全部金额之和 |
| `BALANCE_NOT_LAST_BALANCE_AFTER` | 钱包余额不等于最后一行账本的变动后余额 |
| `VERSION_NOT_LAST_SEQUENCE` | 钱包版本不等于最后一行账本的序号（没有账本行时应为 0） |
| `SEQUENCE_GAP` | 账本序号不是从 1 起连续的 1..n（有缺号或重号） |
| `CHAIN_BROKEN` | 某一行的变动前余额不等于上一行的变动后余额（第一行应为 0） |
| `ROW_ARITHMETIC_BROKEN` | 某一行的变动后余额不等于变动前余额加金额 |
| `BILLING_STATUS_MISMATCH` | 客户的计费状态与钱包余额对应的状态不一致 |

**排序**：按客户的内部行 id 升序（即客户的创建顺序）。

### 错误

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 404 | `RECONCILIATION_RUN_NOT_FOUND` | 不一致记录：`run_id` 不是小写规范 UUID（8-4-4-4-12，含大写字母也算），或没有这次运行。两种情形的响应相同 |
| 422 | `VALIDATION_ERROR` | `page` / `page_size` 越界 |

⚠️ `run_id` 的形状在鉴权**之后**判：没带令牌时，任何 `run_id`（包括不合法的）都先得到 401，CUSTOMER 先得到 403。
分页越界则与其他列表接口一样先于鉴权得到 422。

## 月度对账单（管理端）

设计依据：设计闸门 #565 `APPROVED: design v6`，全文见
[design/AIH-TASK-154-monthly-statements.md](design/AIH-TASK-154-monthly-statements.md) §2「管理端接口」「快照」、§6。
实现登记为 AIH-TASK-159。

每个预付客户（`billing_mode = PREPAID`）每个账期（马来西亚日历月，`YYYY-MM`）一份对账单，由每小时的后台任务在
新月第 2 日 01:00（马来西亚时间）之后生成，生成即定稿（`FINALIZED`），之后不可修改。首个账期是 `2026-12`，
之前的月份不生成。这三个接口让管理员按客户与账期查看对账单，并对某个客户立即补生成缺失的对账单。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/statements` | 200，对账单分页 | 401 / 403 / 422 / 503 |
| `GET /api/v1/admin/statements/{statement_id}` | 200，对账单详情 | 401 / 403 / 404 / 503 |
| `POST /api/v1/admin/customers/{customer_id}/statements/generate` | 200，本次新生成的对账单 | 401 / 403 / 404 / 409 / 500 / 503 |
| `GET /api/v1/admin/statements/{statement_id}/download` | 200，一份已定稿对账单的 PDF 附件 | 401 / 403 / 404 / 500 / 503 |

只有 ADMIN 能调。列表与详情**只读**：不写审计、不写任何行。管理端也看不到成本、汇率、加价与毛利：快照里本来就
没有这些字段。

### `GET /api/v1/admin/statements` —— 对账单列表

| 参数 | 规则 |
| --- | --- |
| `customer_id` | 可选；客户的 `id`（`public_id`）。没有这个客户时返回空页（`total` 为 0），与「有这个客户但没有对账单」不区分 |
| `period` | 可选；账期 `YYYY-MM`。不是这个形状、月份不在 01–12、年份不在 2000–2999（如 `2026-13`、`2026-1`）都是 422 |
| `page` / `page_size` | 见[分页](#分页spec-108)：1–10000 与 1–100，默认 1 与 20；超出范围 422，在鉴权**之前**校验 |

两个筛选可以同时给，按 AND 组合。`period` 在鉴权**之后**判：没带令牌时先得到 401。

`data` 是[分页](#分页spec-108)对象，`items` 里每一项恰好这 8 个键：

```json
{
  "statement_id": "00000000-0000-0000-0000-000000000000",
  "statement_number": "ST-202612-0A1B2C3D",
  "customer_id": "00000000-0000-0000-0000-000000000000",
  "company_name": "Acme Sdn Bhd",
  "period": "2026-12",
  "status": "FINALIZED",
  "closing_balance": "87.50000000",
  "finalized_at": "2027-01-01T17:00:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `statement_id` | 对账单的对外 id（uuid4）；详情接口用它 |
| `statement_number` | 对账单编号：`ST-<账期 YYYYMM>-` 加 8 个 Crockford base32 字符，全局唯一 |
| `customer_id` | 客户的 `id`（`public_id`） |
| `company_name` | **快照里的**公司名（生成时冻结），之后改公司名不影响已生成的对账单 |
| `period` | 账期 `YYYY-MM` |
| `status` | `FINALIZED`（V1 只产生这一种；`DRAFT` / `VOID` 只是保留的状态值） |
| `closing_balance` | 快照里的期末余额，见下面「快照」 |
| `finalized_at` | 定稿时刻（不带时区的 UTC，精确到秒，见[时间](#时间)） |

**排序**：按账期倒序（最新的账期在前）；同一账期的按内部行 id 倒序（后生成的在前）。

### `GET /api/v1/admin/statements/{statement_id}` —— 对账单详情

`data` 是列表项的 8 个键，再加下面 4 个：

| 字段 | 说明 |
| --- | --- |
| `cutoff_at` | 这一期的 T+1 cut-off 时刻：次月 2 日 00:00（马来西亚时间），以不带时区的 UTC 表示 |
| `ledger_high_sequence` | 生成时读到的钱包版本号（账本高水位，整数）：序号不大于它的账本行按归属规则进了这一期或之前各期，之后入账的进下一期。便于排查 |
| `generated_by_email` | 手动补生成的管理员的邮箱；后台任务生成的为 `null` |
| `snapshot` | 完整快照，嵌套对象，键见下面「快照」；不展开到顶层 |

`statement_id` 不是小写规范 UUID（8-4-4-4-12），或没有这份对账单：同一个 404 `STATEMENT_NOT_FOUND`。形状在鉴权
**之后**判。

### `GET /api/v1/admin/statements/{statement_id}/download` —— 下载一份对账单的 PDF

设计依据：设计闸门 #708 `APPROVED: design v3`，全文见
[design/AIH-TASK-216-statement-pdf.md](design/AIH-TASK-216-statement-pdf.md) §2「下载」「管理端接口」、§6。实现登记为
AIH-TASK-217。

只有 ADMIN 能调；任何客户的对账单都能下载（不按客户过滤），但**只认已定稿（`FINALIZED`）的**。没有查询参数。**只读**：
不写审计、不写任何行。成功时**不是**[信封](#信封spec-107)，而是文件本身：

- 200，`Content-Type: application/pdf`；
- `Content-Disposition: attachment; filename="<statement_number>.pdf"`，例如 `filename="ST-202612-0A1B2C3D.pdf"`。文件名只由
  对账单号组成（ASCII），不含任何客户输入；
- `Cache-Control: no-store`。

管理员下载到的与客户自己下载的是**同一份 PDF**（字节相同，不额外印任何内部字段）。PDF 每次下载由服务端从定稿时冻结的
快照现生成，不存文件；同一份对账单任何时候下载字节都相同，之后改公司名、改项目名、发布新的税务政策都不改变它。
两个[快照版本](#快照)都能下载：版本 2 的 `total_subscription_fee` 不为 0 时，余额摘要在 AI 用量之后、调整之前多一行
`Subscription fee`；`allowance_covered_amount` 不为 0 时，用量摘要在收费合计之后多一行
`Covered by subscription allowance`（按快照里的原始值判断是否为 0）。版本 1 的 PDF 与以前逐字节相同。

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 404 | `STATEMENT_NOT_FOUND` | `statement_id` 不是小写规范 UUID、没有这份对账单、或尚未定稿（非 `FINALIZED`），几种情况不区分。形状在鉴权**之后**判 |
| 500 | `INTERNAL_ERROR` | 生成不了 PDF：存下的快照不合规、需要的中文字体不可用、或渲染失败。错误信封与通用 500 相同（固定文案 `An internal error occurred.`，带 `request_id`）；服务端记一条只带对账单 id 的 ERROR 日志 |

失败的响应都是 JSON 信封，没有 `Content-Disposition`。401 / 403 与本节其他接口相同。

### `POST /api/v1/admin/customers/{customer_id}/statements/generate` —— 按客户补生成

没有请求体。对这个客户从首个账期起、按账期升序补生成每一期**已到期而缺失**的对账单（与后台任务是同一个函数，
同步执行），已有的不重算、不改。

`data` 是本次**新生成**的对账单数组，按账期升序，每项恰好 2 个键；什么都没缺时是空数组：

```json
[
  { "statement_id": "00000000-0000-0000-0000-000000000000", "period": "2026-12" }
]
```

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 404 | `CUSTOMER_NOT_FOUND` | 没有这个客户 |
| 409 | `STATEMENT_NOT_ELIGIBLE` | 客户不是预付（内部计量客户），或没有钱包 |
| 500 | `INTERNAL_ERROR` | 某一期生成失败（账本自检不等、cut-off 时刻没有生效的税务政策、提交失败等）。固定文案，不带金额与公司名 |

- 预付但还没有到期的账期（首个账期 `2026-12` 在 2027-01-02 01:00 马来西亚时间才到期）：200 空数组。
- 钱包在某一期结束之后才建：那一期不生成（不是错误）。
- **某一期失败时**：失败之前已生成的各期照常保留（各自的审计也在），失败的那一期与之后各期都没有生成；响应是 500，
  不返回已生成的部分。刷新列表即可看到已生成的各期。数据缺陷导致的失败重试结果相同，处置见 `docs/runbook.md`。

### 审计

手动补生成的每份新对账单写一条审计，与对账单行**同一事务**提交（审计写不进去，对账单也不写）；已有的对账单不写。
后台任务生成的对账单不写审计。

| 字段 | 值 |
| --- | --- |
| `action` | `STATEMENT_GENERATE` |
| `entity_type` | `monthly_statement` |
| `entity_id` | 对账单的 `statement_id` |
| `after_state` | `{"period": "YYYY-MM"}`，只有账期，不带金额与公司名 |
| `before_state` | `null` |
| 操作者、`ip_address`、`user_agent` | 调用的管理员与这次请求的 |

### 快照

`snapshot` 的键集合按 `schema_version` 固定：版本 1 恰好下面这些键（标「仅版本 2」的两行除外），版本 2 恰好再多那两个
键；都不含任何成本、汇率、加价、毛利、价格版本、规则或内部 id。**金额都是带符号、恰好 8 位小数的字符串**
（见[金额](#金额inv-10)），扣款为负；计数与 token 数是整数。

**快照版本**（设计闸门 #952 v9 §2.6「对账单」）：当期订阅费或额度抵扣额不为 0 时写版本 2，否则仍写版本 1。没有订阅
的客户得到的对账单与以前完全相同；已生成的版本 1 对账单一字不改，接口原样返回、PDF 照常下载。调用方按
`schema_version` 读：版本 1 没有这两个键，就不显示这两项。

| 字段 | 说明 |
| --- | --- |
| `schema_version` | 整数 `1` 或 `2`，见上 |
| `period` | 账期 `YYYY-MM` |
| `currency` | `"MYR"` |
| `company_name` | 生成时的公司名 |
| `tax_notice` | `{"zh": …, "en": …}`：cut-off 时刻生效的税务政策版本的说明原文，逐字照抄；以后改措辞不影响已生成的对账单 |
| `opening_balance` | 期初余额：等于上一期对账单的 `closing_balance`；客户的第一份对账单为截至本期之前归属的账本之和 |
| `total_topup` | 本期充值之和（≥ 0） |
| `total_ai_usage` | 本期发生的 AI 用量扣费之和（≤ 0）：钱包实际扣款，不含额度抵扣的部分 |
| `total_subscription_fee` | **仅版本 2**。本期订阅月费的账本金额之和（≤ 0，符号同 `total_ai_usage`）；按账本行的入账时刻归月，与充值相同（没有宽限日） |
| `total_adjustments` | 本期调账、赠送、退款调整与系统更正之和 |
| `prior_period` | 上期调整：`usage`（数组，每项 `usage_period` 原用量月份 `YYYY-MM`、`request_count` 行数、`amount` 金额，按 `usage_period` 升序）、`rebill`（重新计费之和）、`total`（两者之和）。在 cut-off 之后才入账的往期用量记在这里，原月份的对账单不变 |
| `closing_balance` | 期末余额 = `opening_balance` + `total_topup` + `total_ai_usage` + `total_subscription_fee`（版本 1 按 0）+ `total_adjustments` + `prior_period.total` |
| `request_count` | 本期用量请求数（含零收费请求） |
| `conversation_count` | 本期去重的会话数（没有会话 id 的请求不计） |
| `input_tokens` / `output_tokens` | 本期输入 / 输出 token 数（没有 token 的请求按 0） |
| `total_customer_charges` | 本期用量的客户收费之和（≥ 0，等于 `−total_ai_usage`） |
| `allowance_covered_amount` | **仅版本 2**。本期用量统计所含请求由订阅额度抵扣的金额之和（≥ 0）；不从钱包扣，**不进期末余额的等式**。完全由额度抵扣的请求与零收费请求同一规则：发生在本月、且在 cut-off 前处理完才计入。下面三个明细不带抵扣额 |
| `by_provider` | 数组，每项 `provider_code`、`request_count`、`input_tokens`、`output_tokens`、`charges`，按 `provider_code` 升序 |
| `by_model` | 数组，每项 `provider_code`、`model_code` 与上面四个计数字段，按 `(provider_code, model_code)` 升序 |
| `by_project` | 数组，每项 `project_public_id`、`project_name`（生成时的项目名）与上面四个计数字段，按项目名升序（同名按 `project_public_id`） |

⚠️ **期末余额不是某一时刻的钱包余额**，而是按 T+1 归属之后的余额：本月发生、在次月 1 日（宽限日）内入账的用量
算在本月；在 cut-off 之后才入账的往期用量算在入账时的那一期（作为上期调整）。所以期末余额与月末那一刻、或生成那一刻
钱包页上的余额都可能不同。

---

## 月度对账单（客户）

设计依据：设计闸门 #565 `APPROVED: design v6`，全文见
[design/AIH-TASK-154-monthly-statements.md](design/AIH-TASK-154-monthly-statements.md) §2「客户接口」「快照」、§6。
实现登记为 AIH-TASK-160。对账单是什么、怎么生成，见[月度对账单（管理端）](#月度对账单管理端)开头。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/customer/statements` | CUSTOMER 的访问令牌 | 200，自己的对账单分页 | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/customer/statements/{statement_id}` | 同上 | 200，一份对账单与完整快照 | 401 / 403 / 404 / 500 / 503 |
| `GET /api/v1/customer/statements/{statement_id}/download` | 同上 | 200，一份对账单的 PDF 附件 | 401 / 403 / 404 / 500 / 503 |

- 与其他客户接口一样：租户只取自访问令牌对应的、库里的 user 行，路径、查询串里都没有租户参数（带了 `customer_id`、`tenant_id` 也只会被忽略）；ADMIN 不能调（403 `CUSTOMER_REQUIRED`）。
- **只读**：不写审计、不写任何行；四种 `account_status` 都返回 200（`DISABLED` / `CLOSED` 照常可读）。
- 只返回本客户**已定稿**（`FINALIZED`）的对账单。**不按客户当前的计费方式过滤**：没有对账单的客户（包括一直是内部计量的客户）得到空页；从预付改为内部计量的客户仍能看到改之前的对账单。

### `GET /api/v1/customer/statements` —— 客户自己的对账单列表

| 参数 | 规则 |
| --- | --- |
| `page` / `page_size` | 见[分页](#分页spec-108)：1–10000 与 1–100，默认 1 与 20；超出范围 422，在鉴权**之前**校验 |

`data` 是[分页](#分页spec-108)对象，`items` 里每一项恰好这 5 个键：

```json
{
  "statement_id": "00000000-0000-0000-0000-000000000000",
  "statement_number": "ST-202612-0A1B2C3D",
  "period": "2026-12",
  "closing_balance": "87.50000000",
  "finalized_at": "2027-01-01T17:00:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `statement_id` | 对账单的对外 id（uuid4）；详情接口用它 |
| `statement_number` | 对账单编号：`ST-<账期 YYYYMM>-` 加 8 个 Crockford base32 字符 |
| `period` | 账期 `YYYY-MM`（马来西亚日历月） |
| `closing_balance` | 快照里的期末余额（带符号、恰好 8 位小数的字符串），见[快照](#快照)末尾的说明：不是某一时刻的钱包余额 |
| `finalized_at` | 定稿时刻（不带时区的 UTC，精确到秒，见[时间](#时间)） |

**排序**：按账期倒序（最新的账期在前）。一个客户每个账期至多一份对账单。

### `GET /api/v1/customer/statements/{statement_id}` —— 客户自己的一份对账单

`data` 是列表项的 5 个键，再加一个 `snapshot`：这份对账单的完整快照，嵌套对象，不展开到顶层。快照的键与每个字段的
含义与管理端相同，见[月度对账单（管理端）的快照](#快照)（`company_name`、`tax_notice` 等都在快照里）。

**客户看不到的字段**（管理端详情有、这里没有）：`customer_id`、顶层的 `company_name` 与 `status`、`cutoff_at`、
`ledger_high_sequence`、生成者（`generated_by_email`）。快照里本来就没有成本、汇率、加价、毛利、价格版本、规则或
内部 id（INV-7）；客户与管理端看到的是同一份快照。

`statement_id` 不是小写规范 UUID（8-4-4-4-12）、没有这份对账单、属于别的客户、或尚未定稿（非 `FINALIZED`）：同一个
404 `STATEMENT_NOT_FOUND`，错误体相同，几种情况不区分。形状在鉴权**之后**判：没带令牌时先得到 401。

### `GET /api/v1/customer/statements/{statement_id}/download` —— 下载自己的一份对账单的 PDF

设计依据：设计闸门 #708 `APPROVED: design v3`，全文见
[design/AIH-TASK-216-statement-pdf.md](design/AIH-TASK-216-statement-pdf.md) §2「下载」「客户接口」、§6。实现登记为
AIH-TASK-217。

没有查询参数。**只读**：不写审计、不写任何行；与上面两个接口一样，四种 `account_status` 都能下载（`DISABLED` /
`CLOSED` 照常可下载）。只认本客户**已定稿（`FINALIZED`）**的对账单。成功时**不是**[信封](#信封spec-107)，而是文件本身：

- 200，`Content-Type: application/pdf`；
- `Content-Disposition: attachment; filename="<statement_number>.pdf"`，例如 `filename="ST-202612-0A1B2C3D.pdf"`。文件名只由
  对账单号组成（ASCII），不含任何客户输入；
- `Cache-Control: no-store`。

PDF 是 A4、英文标签，可多页，每次下载由服务端从定稿时冻结的快照现生成，不存文件；同一份对账单任何时候下载字节都相同，
之后改公司名、改项目名、发布新的税务政策都不改变它。快照里的公司名与项目名含中文时用嵌入的 Noto Sans SC 字体印出。
不印成本、汇率、加价、毛利、税额栏或 SST 注册号。

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 404 | `STATEMENT_NOT_FOUND` | 与详情相同：`statement_id` 不是小写规范 UUID、没有这份对账单、属于别的客户、或尚未定稿（非 `FINALIZED`），错误体相同，几种情况不区分。形状在鉴权**之后**判 |
| 500 | `INTERNAL_ERROR` | 生成不了 PDF：存下的快照不合规、需要的中文字体不可用、或渲染失败。错误信封与通用 500 相同（固定文案 `An internal error occurred.`，带 `request_id`）；服务端记一条只带对账单 id 的 ERROR 日志，按 `request_id` 排查 |

失败的响应都是 JSON 信封，没有 `Content-Disposition`。401 / 403 / 503 与下面「错误（两个接口）」相同。

### 错误（两个接口）

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 404 | `STATEMENT_NOT_FOUND` | 只有详情：见上 |
| 422 | `VALIDATION_ERROR` | 只有列表：`page` 或 `page_size` 不合规 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id` |
| 503 | `DATABASE_NOT_CONFIGURED` 等 | 数据库未配置或不可用，沿用通用处理 |

---

## 客户建单

设计依据：设计闸门 #580 `APPROVED: design v3`，全文见
[design/AIH-TASK-172-payments-gateway.md](design/AIH-TASK-172-payments-gateway.md) §2「建单」、§6。实现登记为
AIH-TASK-176（服务）与 AIH-TASK-177（接口）。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST /api/v1/customer/topups` | CUSTOMER 的访问令牌 | 201 `{payment_id, redirect_url, expires_at}` | 见下表 |

- **开关**：只在 `BILLING_PAYMENTS_ENABLED` 为真时注册；关闭时这个路径不存在，404（框架的 `HTTP_ERROR`）。
  `payment_topups_open` 为假时只有 `payment_topup_tenant_allowlist` 里的客户能建单，其他客户 403 `TOPUPS_NOT_OPEN`。
- **鉴权**：与其他客户写接口一样，第一步是 `require_customer_writable`；租户只取自访问令牌对应的、库里的 user 行。
  `DISABLED` / `CLOSED` 403 `ACCOUNT_READ_ONLY`。
- **请求体**只有一个字段：

  ```json
  { "amount": "100.00" }
  ```

  `amount` 是**字符串**：1–6 位整数、可带 1–2 位小数（`^[0-9]{1,6}(\.[0-9]{1,2})?$`），不小于最低额（配置，缺省
  `10.00`）、不大于最高额（配置，缺省不设）。缺字段、`null`、JSON 数字或布尔都是 422 `TOPUP_AMOUNT_INVALID`，不是
  `VALIDATION_ERROR`。请求体里有任何别的字段（`tenant_id`、`customer_id` 等）是 422 `VALIDATION_ERROR`；请求体不是
  JSON 对象同样是 422 `VALIDATION_ERROR`。
- ⚠️ **校验顺序**，与[通用约定](#通用错误码)「请求体在鉴权之前校验」不同：先鉴权与 `require_customer_writable`
  （401 / 403），再校验请求体的形状（多余字段 422 `VALIDATION_ERROR`），然后按设计的顺序：开放
  （`TOPUPS_NOT_OPEN`）→ 计费方式（`TOPUP_NOT_ALLOWED`）→ 金额（`TOPUP_AMOUNT_INVALID`）→ 税务政策
  （`TAX_POLICY_UNAVAILABLE` / `TAX_POLICY_UNSUPPORTED`）。任何一项不过都不建单。写事务里锁客户行后再查一次账户状态、
  开放与计费方式。
- **响应** `data` 恰好这 3 个键：

  ```json
  {
    "payment_id": "00000000-0000-0000-0000-000000000000",
    "redirect_url": "<Stripe 托管付款页的地址>",
    "expires_at": "2026-11-10T09:00:00"
  }
  ```

  | 字段 | 说明 |
  | --- | --- |
  | `payment_id` | 这笔充值的对外 id（uuid4） |
  | `redirect_url` | Stripe 托管付款页的地址，前端把客户跳过去。地址里自带 Stripe 的会话 id，这是付款所必需的 |
  | `expires_at` | 付款页的过期时刻（不带时区的 UTC，精确到秒）：建单时刻加待付超时，缺省 3600 秒 |

  手续费、状态原因、税务版本与 Stripe 对象 id 都不作为字段返回（INV-7）。
- **幂等与 60 秒复用**（ADR-0007）：同一客户、同一金额，60 秒内（`payment_reuse_window_seconds`）建过一笔还在待付、
  剩余有效期不少于 31 分钟的单，就复用它：返回同一个 `payment_id` 与仍然开着的付款页，不新建、Stripe 那边也不多一个会话。
  Stripe 不可用时返回 503 `PAYMENT_GATEWAY_UNAVAILABLE`，那一笔留在待付；60 秒内重试会复用它，并用同一个
  `Idempotency-Key`（`topup-<payment_id>`）再调一次 Stripe。同一客户可以同时有多笔待付的单，付了的都入账。
- **跳回门户不改状态**：付款页的成功与取消地址是 `{frontend_base_url}/portal/payments/{payment_id}?result=success`
  （或 `cancelled`）。客户跳回来只是一个前端页面，**不改任何状态**；支付只由[支付回调](#支付回调)触发、后台任务向 Stripe
  查询权威状态后才确认入账（spec §43）。伪造一个成功跳转什么也不会入账。

### 错误

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 403 | `ACCOUNT_READ_ONLY` | 客户的 `account_status` 是 `DISABLED` 或 `CLOSED` |
| 422 | `VALIDATION_ERROR` | 请求体不是 JSON 对象，或有 `amount` 以外的字段。`message` 只列字段名，不回显值 |
| 403 | `TOPUPS_NOT_OPEN` | 建单尚未开放（`payment_topups_open` 为假），且客户不在允许名单里 |
| 403 | `TOPUP_NOT_ALLOWED` | 客户不是预付（`PREPAID`），例如内部计量客户 |
| 422 | `TOPUP_AMOUNT_INVALID` | `amount` 缺失、不是字符串、格式不对，或不在最低额与最高额之间 |
| 503 | `TAX_POLICY_UNAVAILABLE` | 建单时刻没有生效的税务政策版本，或生效版本读出时校验失败 |
| 503 | `TAX_POLICY_UNSUPPORTED` | 生效的税务政策要求收税（本批只支持未注册、不收税） |
| 503 | `PAYMENT_GATEWAY_UNAVAILABLE` | Stripe 不可用或拒绝建单，或查询可复用的单时 Stripe 不可用。可重试，60 秒内重试复用同一笔 |
| 503 | `PAYMENTS_MISCONFIGURED` | 开关打开，但 Stripe 凭据读不到或不合规、`stripe_api_base_url` 为空，或 `frontend_base_url` 为空 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id` |

表里 401 到 422 `VALIDATION_ERROR` 四行按出现的先后排列；之后几行按上面「校验顺序」判。

---

## 支付回调

设计依据：设计闸门 #580 `APPROVED: design v3`，全文见
[design/AIH-TASK-172-payments-gateway.md](design/AIH-TASK-172-payments-gateway.md) §2「支付 Webhook」、§6。实现登记为
AIH-TASK-175（落库与处理）与 AIH-TASK-177（接口）。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST /api/v1/webhooks/payments/{gateway}` | 不要求登录，凭 Stripe 签名 | 200 `{received: true}` | 见下表 |

- **开关**：只在 `BILLING_PAYMENTS_ENABLED` 为真时注册；关闭时这个路径不存在，404（框架的 `HTTP_ERROR`）。
- `{gateway}` 目前只有 `stripe`（小写），其他取值 404 `NOT_FOUND`。Stripe Dashboard 的回调端点只订阅六种事件：
  `checkout.session.completed`、`checkout.session.async_payment_succeeded`、`checkout.session.async_payment_failed`、
  `checkout.session.expired`，以及争议与退款的 `charge.dispute.created`、`charge.refunded`（AIH-TASK-181，设计闸门 #585 v3
  §2「争议与退款」）。后两种只按 PaymentIntent 关联到支付并告警（`wallet_negative_balance` 的 `disputes or refunds 24h`），
  **不查 Stripe、不改支付、不入账也不扣款**；白名单字段是事件类型、`livemode`、创建时刻，加上对象 id（`ch_…` / `dp_…`）、
  PaymentIntent id、金额、已退金额（Charge）、币种、争议状态与 charge id（Dispute），对象里没有的键不写，不取付款人的个人数据。
  其余类型落库为不处理，200。
- **鉴权**：请求头 `Stripe-Signature: t=<unix 秒>,v1=<hex>[,v1=<hex>…]`。服务端用这个端点自己的签名密钥计算
  `HMAC-SHA256(secret, t + "." + 原始请求体)`，与任一 `v1` 相同、且 `t` 与服务端当前时刻相差不超过
  `payment_webhook_tolerance_seconds`（缺省 300 秒）才通过。签名覆盖的是**原始字节**：服务端自己读请求体，不先解析 JSON。
- **请求体**是 Stripe 的事件对象，上限 64 KiB（超过 413，不落库）。只保存白名单字段（事件类型、`livemode`、创建时刻、
  会话 id、`client_reference_id`、付款状态、会话状态、金额、币种、PaymentIntent id）与原始请求体的 SHA-256 指纹，
  **不保存原始请求体**（里面有付款人的邮箱与姓名）。
- **响应**：验签与解析通过、事件落库提交之后立即返回 200，`data` 是 `{"received": true}`。**请求里不做确认、不入账**：
  后台任务（每 15 秒）领取事件，向 Stripe 查询这笔支付的权威状态，六条可信确认全部满足才入账。
- **幂等**：
  - 同一事件 id 重复投递、请求体相同：200，不落第二行；
  - 同一事件 id、请求体不同：200，不覆盖原来那一行，记下冲突时刻、记 ERROR 日志并告警；
  - 同一笔支付的多个不同事件、并发处理：钱包只加一次（账本 `(PAYMENT, payment_id)` 唯一）。
- 事件的 `livemode` 与配置的密钥模式（Stripe 密钥前缀 `sk_live_` / `sk_test_`）不一致：落库但不处理，200。
- **日志**：验签失败与解析失败各记一条 WARNING，只带网关名与错误码，不带请求体、签名头原文与密钥。

### 错误

| HTTP | `error.code` | 什么时候 | 落库 |
| --- | --- | --- | --- |
| 404 | `NOT_FOUND` | `{gateway}` 不是 `stripe` | 否 |
| 413 | `PAYLOAD_TOO_LARGE` | 请求体超过 64 KiB（声明的长度或实际读到的字节） | 否 |
| 503 | `PAYMENTS_MISCONFIGURED` | 开关打开，但 Stripe 凭据读不到或不合规、或 `stripe_api_base_url` 为空。Stripe 会重试 | 否 |
| 400 | `WEBHOOK_SIGNATURE_INVALID` | 没有 `Stripe-Signature`、格式不对、签名都不对，或 `t` 在时间窗外 | 否 |
| 400 | `WEBHOOK_PAYLOAD_INVALID` | 签名正确，但请求体不是 JSON 对象，或缺 `id` / `type` / `livemode` | 否 |
| 503 | `SERVICE_UNAVAILABLE` | 数据库未配置或不可用。Stripe 会重试 | 否 |

错误响应都是[信封](#信封spec-107)。先验签、后解析：签名不对的请求体不会被解析。非 2xx 之后 Stripe 会按自己的策略
重试；修好配置的签名密钥后重试成功，事件 id 不变（ADR-0015）。

---

## 支付（管理端）

设计依据：设计闸门 #585 `APPROVED: design v3`，全文见
[design/AIH-TASK-179-payments-review.md](design/AIH-TASK-179-payments-review.md) §2「管理端接口」「人工复核出口」、§6；
建立在设计闸门 #580（[design/AIH-TASK-172-payments-gateway.md](design/AIH-TASK-172-payments-gateway.md)）之上。
实现登记为 AIH-TASK-182（复核服务）与 AIH-TASK-183（接口）。
收据（收据下载与支付的收据字段）的设计依据：设计闸门 #589 `APPROVED: design v2`，全文见
[design/AIH-TASK-196-payment-receipts.md](design/AIH-TASK-196-payment-receipts.md) §2「管理端接口」、§6；实现登记为 AIH-TASK-203。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/payments` | 200，支付分页 | 401 / 403 / 422 / 503 |
| `GET /api/v1/admin/payments/{payment_id}` | 200，支付详情 | 401 / 403 / 404 / 503 |
| `POST /api/v1/admin/payments/{payment_id}/resolve` | 200，结案后的支付详情 | 见下面「错误」 |
| `GET /api/v1/admin/receipts/{receipt_id}/download` | 200，一张收据的 PDF 附件 | 401 / 403 / 404 / 500 / 503 |

- **鉴权**：只有 ADMIN 能调（ADMIN 登录必过 2FA）；匿名 401 `TOKEN_INVALID`，CUSTOMER 403 `ADMIN_REQUIRED`。管理端跨客户
  可见。手续费、状态原因与人工结案信息只在这几个接口里，客户接口看不到（INV-7）。
- **开关**：这四个接口**总是注册**，与 `BILLING_PAYMENTS_ENABLED` 无关。开关关闭时列表通常为空，读接口照常可用；
  「不入账结案」照常可用，「按实付入账」是 503 `PAYMENTS_MISCONFIGURED`。
- 列表与详情**只读**：不写审计、不写任何行。
- `{payment_id}` 是支付的 `id`（`public_id`，即客户建单时得到的 `payment_id`）。

### `GET /api/v1/admin/payments` —— 支付列表

| 参数 | 规则 |
| --- | --- |
| `status` | 可选；`PENDING` / `PAID` / `FAILED` / `EXPIRED` / `CANCELLED` / `REVIEW_REQUIRED` 之一（大小写敏感），否则 422，在鉴权**之前**校验 |
| `customer_id` | 可选；客户的 `id`（`public_id`）。没有这个客户时返回空页（`total` 为 0），与「有这个客户但没有支付」不区分 |
| `created_from` / `created_to` | 可选；创建日期 `YYYY-MM-DD`，按**马来西亚时间（UTC+8）的日历日**理解、含两端：从 `created_from` 当天 00:00（马来西亚时间）起，到 `created_to` 次日 00:00（马来西亚时间）止（不含），服务端换算成 UTC 与 `created_at` 比较。可以只给一个 |
| `page` / `page_size` | 见[分页](#分页spec-108)：1–10000 与 1–100，默认 1 与 20；超出范围 422，在鉴权**之前**校验 |

- 日期**严格解析**：必须恰好是四位年、两位月、两位日（`^[0-9]{4}-[0-9]{2}-[0-9]{2}$`，只认 ASCII 数字）且是真实存在的
  日期，年份在 2000–2099 之间；`2026-1-08`、`2026-02-30`、`1999-12-31`、`2100-01-01`、带时刻的值都是 422
  `VALIDATION_ERROR`。`created_from` 晚于 `created_to` 也是 422（同一天可以）。日期在鉴权**之后**判：没带令牌时先得到 401。
- 未知的查询参数忽略，与其他列表接口一致。几个筛选按 AND 组合。
- **排序**：按 `created_at` 倒序（最新的在前）；同一时刻的按内部行 id 倒序（后建的在前）。

`data` 是[分页](#分页spec-108)对象，`items` 里每一项恰好这 15 个键，按这个顺序：

```json
{
  "id": "00000000-0000-0000-0000-000000000000",
  "customer_id": "00000000-0000-0000-0000-000000000000",
  "customer_name": "Acme Sdn Bhd",
  "amount": "100.00000000",
  "currency": "MYR",
  "gateway": "STRIPE",
  "gateway_reference": "cs_test_…",
  "gateway_fee": "2.90000000",
  "status": "PAID",
  "status_reason": null,
  "resolution": null,
  "created_at": "2026-11-08T08:00:00",
  "paid_at": "2026-11-08T08:01:00",
  "review_required_at": null,
  "receipt_number": "ACV-AIR-2026-000001"
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 支付的对外 id（uuid4）；详情与结案接口用它 |
| `customer_id` / `customer_name` | 客户的 `id`（`public_id`）与当前公司名 |
| `amount` / `currency` | 建单时客户要付的含税毛额（`expected_amount`）与币种（恒为 `MYR`） |
| `gateway` | `STRIPE` |
| `gateway_reference` | Stripe Checkout Session id（`cs_…`）；建单时 Stripe 调用失败留下的单为 `null` |
| `gateway_fee` | Stripe 的实际手续费（MYR）；拿不到时为 `null` |
| `status` | 六种状态之一，见上 |
| `status_reason` | 状态原因码（例如 `AMOUNT_MISMATCH`、`NO_GATEWAY_SESSION`），没有为 `null`。人工结案后保留进入复核时的原因 |
| `resolution` | 人工结案的方式：`CREDITED`（按实付入账，状态 `PAID`）或 `CLOSED`（不入账结案，状态 `FAILED`）；未结案为 `null` |
| `created_at` / `paid_at` / `review_required_at` | 建单时刻、本系统确认已付的时刻（人工入账时为管理员提交的时刻）、进入复核的时刻；不带时区的 UTC，精确到秒，见[时间](#时间) |
| `receipt_number` | 这笔支付的收据号 `ACV-AIR-<马来西亚年份>-<6 位序号>`；没有收据为 `null`（只有 `PAID` 的支付有收据；已付而暂时没有收据时由补发扫描补开） |

金额都是恰好 8 位小数的字符串（见[金额](#金额inv-10)）。不返回事件的原始字段（`metadata_json`）、Stripe 的密钥或任何内部 id。

### `GET /api/v1/admin/payments/{payment_id}` —— 支付详情

`data` 是列表项除 `receipt_number` 之外的 14 个键（顺序同列表），后面再按这个顺序加 13 个（共 27 个）：

| 字段 | 说明 |
| --- | --- |
| `confirmed_amount` / `confirmed_currency` | Stripe 报的金额与币种（进入复核时也记下）；没有为 `null` |
| `credited_amount` | **实际入账额**：这笔支付的 `TOPUP` 账本行金额；没有入账为 `null`。自动入账时等于 `amount`，人工「按实付入账」时等于 Stripe 实收（可能不等于 `amount`） |
| `gateway_payment_intent_id` | Stripe PaymentIntent id（`pi_…`）；没有为 `null` |
| `expires_at` | 付款页的过期时刻 |
| `last_reconciled_at` | 最近一次向 Stripe 查询的时刻；没有为 `null` |
| `resolved_at` | 人工结案的时刻；未结案为 `null` |
| `resolved_by` | 结案管理员的邮箱；未结案为 `null` |
| `resolution_reason` | 管理员结案时填的原因；未结案为 `null` |
| `receipt_id` | 这笔支付的收据的对外 id（uuid4），[下载收据](#get-apiv1adminreceiptsreceipt_iddownload--下载一张收据)用它；没有收据为 `null` |
| `receipt_number` | 收据号，同列表；没有收据为 `null` |
| `receipt_issued_at` | 收据的开具时刻（不带时区的 UTC，精确到秒）；没有收据为 `null` |
| `events` | 这笔支付关联的回调事件，按 `received_at` 升序、同一时刻按内部 id 升序，最多 100 条 |

`events` 每项恰好这 7 个键：

| 字段 | 说明 |
| --- | --- |
| `gateway_event_id` | Stripe 事件 id（`evt_…`） |
| `event_type` | 事件类型，例如 `checkout.session.completed`、`charge.refunded` |
| `processing_status` | `RECEIVED` / `PROCESSING` / `RETRY` / `PROCESSED` / `IGNORED` / `UNMATCHED` / `REJECTED` |
| `last_error_code` | 最近一次处理的错误码；没有为 `null` |
| `received_at` / `processed_at` | 收到与处理完的时刻；未处理完为 `null` |
| `fingerprint_conflict_at` | 同一事件 id 后来收到内容不同的请求体的时刻；没有为 `null` |

没有这笔支付：404 `PAYMENT_NOT_FOUND`。

### `POST /api/v1/admin/payments/{payment_id}/resolve` —— 复核结案

只对 `REVIEW_REQUIRED`、且还没有人工结案的支付。请求体恰好两个字段，有别的字段是 422 `VALIDATION_ERROR`：

```json
{ "action": "CREDIT", "reason": "Confirmed with the customer by phone" }
```

| 字段 | 规则 |
| --- | --- |
| `action` | `CREDIT`（按实付入账）或 `CLOSE`（不入账结案），大小写敏感；其他值 422 |
| `reason` | 字符串，去掉首尾空白后 1–255 字（与人工调账的原因相同），否则 422。存进支付行与审计（`CREDIT` 时也是账本行的 `description`），**不进日志** |

请求体在鉴权**之前**校验（与其他管理端写接口一致）。

- **`CREDIT`（按实付入账）**：服务端向 Stripe 重新查询这笔支付，核对引用、已付、币种为 MYR、有 PaymentIntent、拿得到
  charge 的退款与争议信息且没有退过款、没有争议，再锁住支付、钱包与客户重查（仍在复核、PI 没有被别的支付占用、客户不是
  `CLOSED`、客户是预付）。全部通过才写入：支付转 `PAID`、`resolution = CREDITED`，写一条 `TOPUP` 账本行。
  ⚠️ **入账金额以提交时 Stripe 的实收金额为准**，可能不等于 `amount`（金额不符正是进入复核的常见原因）；实际入账额见
  返回的 `credited_amount`。`DISABLED` 的客户照常入账。
- **`CLOSE`（不入账结案）**：支付转 `FAILED`、`resolution = CLOSED`，不写账本、不查 Stripe。需要退款时由管理员在 Stripe
  后台手工做。
- 两种动作都写一条 `PAYMENT_REVIEW_RESOLVED` 审计（`entity_type` 为 `payments`，`entity_id` 为支付的 `id`），与状态
  改变、账本行同一事务提交；任何一项不过都什么也不写，可以重试。
- **结案后是终态**：之后无论 Stripe 再报什么（迟到的付款成功事件、补对账），支付状态都不再改变；再次结案 409
  `PAYMENT_NOT_IN_REVIEW`。
- 成功 200，`data` 是结案后的支付详情（与 `GET …/payments/{payment_id}` 同一个查询、同样的字段，含三个收据字段）。
  `CREDIT` 成功时收据在入账的同一事务里开具，响应里就是刚开具的收据；开具前的检查不过时入账照常、三个收据字段为
  `null`，收据稍后由补发扫描补开。`CLOSE` 不开具收据。

### `GET /api/v1/admin/receipts/{receipt_id}/download` —— 下载一张收据

没有查询参数；`{receipt_id}` 是支付详情里的 `receipt_id`。响应与错误同客户的
[下载接口](#get-apiv1customerreceiptsreceipt_iddownload--下载一张收据)，只是**不按客户过滤**：任一客户的收据都下载得到。
成功时**不是**[信封](#信封spec-107)，而是文件本身：

- 200，`Content-Type: application/pdf`；
- `Content-Disposition: attachment; filename="<receipt_number>.pdf"`，例如 `filename="ACV-AIR-2026-000001.pdf"`。文件名只由收据号
  组成（ASCII）；
- `Cache-Control: no-store`。

PDF 每次下载由服务端从开具时冻结的收据快照现生成，与客户下载到的字节相同。只读：不写审计、不写任何行。

`receipt_id` 不存在、或格式根本不像 uuid（例如内部自增 id、收据号、支付 id）：404 `RECEIPT_NOT_FOUND`（不做格式校验）。
鉴权在前：没带令牌 401，CUSTOMER 的令牌（即使是收据所属的客户）403 `ADMIN_REQUIRED`。生成不了 PDF（存下的快照不合规、
需要的中文字体不可用、或渲染失败；正常不会发生）：500 `INTERNAL_ERROR`，错误信封与通用 500 相同，服务端记一条只带收据 id
的 ERROR 日志。失败的响应都是 JSON
信封，没有 `Content-Disposition`。

### 错误

| HTTP | `error.code` | 什么时候 | 管理员该怎么做 |
| --- | --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期 | 重新登录 |
| 403 | `ADMIN_REQUIRED` | 调用者不是 ADMIN | — |
| 422 | `VALIDATION_ERROR` | 列表：`status`、`page`、`page_size` 或日期不合规，`created_from` 晚于 `created_to`；结案：请求体不合规。`message` 只列字段名，不回显值 | 改正参数 |
| 404 | `PAYMENT_NOT_FOUND` | 详情与结案：没有这笔支付 | — |
| 404 | `RECEIPT_NOT_FOUND` | 只有收据下载：没有这张收据（见上） | 刷新支付详情取当前的 `receipt_id` |
| 409 | `PAYMENT_NOT_IN_REVIEW` | 支付不是 `REVIEW_REQUIRED`，或已被别人结案 | 刷新页面看当前状态 |
| 409 | `RESOLUTION_CONFLICT` | 入账时与并发的处理冲突 | 刷新页面看当前状态 |
| 503 | `PAYMENTS_MISCONFIGURED` | 只有 `CREDIT`：开关关闭，或 Stripe 凭据读不到 | 稍后重试；不要因为它改用不入账结案 |
| 503 | `PAYMENT_GATEWAY_UNAVAILABLE` | 只有 `CREDIT`：Stripe 暂时不可用 | 稍后重试；不要因为它改用不入账结案 |
| 409 | `GATEWAY_QUERY_REJECTED` | Stripe 拒绝查询（例如会话不存在） | 在 Stripe Dashboard 核对；确认没有收到钱 → 不入账结案 |
| 409 | `GATEWAY_REFERENCE_MISSING` / `GATEWAY_REFERENCE_MISMATCH` | 网关引用缺失或对不上 | 在 Stripe Dashboard 核对这笔钱属于谁；不能确认 → 不入账结案并在 Stripe 退款 |
| 409 | `GATEWAY_NOT_PAID` | Stripe 现在不报已付，或拿不到 charge 的退款与争议信息 | 异步付款可能还在处理，稍后再试；确认不会到账 → 不入账结案 |
| 409 | `CURRENCY_NOT_MYR` / `INTERNAL_TENANT` / `TENANT_CLOSED` | 不是 MYR、客户不是预付、客户已关户：不能入账 | 不入账结案，并在 Stripe 退款 |
| 409 | `GATEWAY_PAYMENT_REUSED` | 这笔钱已给另一笔支付入过账 | 不入账结案，**不退款** |
| 409 | `GATEWAY_REFUNDED_OR_DISPUTED` | 这笔钱在 Stripe 已退过款（全部或部分）或有争议 | 不入账结案，**不再退款** |
| 422 | `BALANCE_OUT_OF_RANGE` | 入账后余额越界 | 不入账结案并退款，或先联系 Kelvin |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id`；什么也没写。收据下载时生成不了 PDF（存下的快照不合规、需要的中文字体不可用、或渲染失败）也是它（见上） | 重试；仍失败时按 `request_id` 查日志 |
| 503 | `DATABASE_NOT_CONFIGURED` 等 | 数据库未配置或不可用，沿用通用处理 | 稍后重试 |

检查顺序：先请求体（422），再鉴权（401 / 403），再「这笔支付存在且在复核」（404 / 409 `PAYMENT_NOT_IN_REVIEW`），
`CREDIT` 之后才看网关（503 `PAYMENTS_MISCONFIGURED`）与 Stripe 的核对。错误响应都是[信封](#信封spec-107)，文案固定，
不带金额、原因或 Stripe 的数据。

---

## 支付（客户）

设计依据：设计闸门 #587 `APPROVED: design v3`，全文见
[design/AIH-TASK-188-payment-settings-portal.md](design/AIH-TASK-188-payment-settings-portal.md) §2「客户接口」「最小恢复额」、§6；
建立在设计闸门 #580（[design/AIH-TASK-172-payments-gateway.md](design/AIH-TASK-172-payments-gateway.md)）与 #585
（[design/AIH-TASK-179-payments-review.md](design/AIH-TASK-179-payments-review.md)）之上。实现登记为 AIH-TASK-190。
收据（两个收据接口与支付的收据字段）的设计依据：设计闸门 #589 `APPROVED: design v2`，全文见
[design/AIH-TASK-196-payment-receipts.md](design/AIH-TASK-196-payment-receipts.md) §2「客户接口」「PDF」、§6；实现登记为 AIH-TASK-202。

| 方法与路径 | 主体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/customer/topup-options` | CUSTOMER 的访问令牌 | 200，能否充值与金额规则 | 401 / 403 / 500 / 503 |
| `GET /api/v1/customer/payments` | 同上 | 200，自己的支付分页 | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/customer/payments/{payment_id}` | 同上 | 200，自己的一笔支付 | 401 / 403 / 404 / 500 / 503 |
| `GET /api/v1/customer/receipts` | 同上 | 200，自己的收据分页 | 401 / 403 / 422 / 500 / 503 |
| `GET /api/v1/customer/receipts/{receipt_id}/download` | 同上 | 200，一张收据的 PDF 附件 | 401 / 403 / 404 / 500 / 503 |

- **鉴权**：与其他客户读接口一样用 `require_customer`；租户只取自访问令牌对应的、库里的 user 行，路径、查询串里都没有
  租户参数（带了 `customer_id`、`tenant_id` 也只会被忽略）；ADMIN 不能调（403 `CUSTOMER_REQUIRED`）。
- **只读**：不写审计、不写任何行；四种 `account_status` 都返回 200（`DISABLED` / `CLOSED` 照常可读，充值选项给出
  `ACCOUNT_READ_ONLY`）。
- **开关**：五个接口**总是注册**，与 `BILLING_PAYMENTS_ENABLED` 无关（建单 `POST /api/v1/customer/topups` 仍只在开关打开时
  存在，见[客户建单](#客户建单)）。开关关闭时充值选项给出 `PAYMENTS_DISABLED`，列表与详情照常可读。
- **只有充值选项读支付设置**（管理端「支付设置」那一行）；读不到时 503 `PAYMENTS_MISCONFIGURED`。支付列表与详情、两个收据
  接口不读设置，设置行缺失时照常返回。五个接口都不查 Stripe、不读密钥文件。
- ⚠️ **金额是恰好两位小数的字符串**（例如 `"50.00"`），不是[金额](#金额inv-10)的 8 位小数通用写法：这几个接口的金额本身就是
  整分（设计 §2）。客户端照样按十进制解析，不要转成浮点数。时刻是不带时区的 UTC，精确到秒，见[时间](#时间)。

### `GET /api/v1/customer/topup-options` —— 充值选项

没有查询参数。`data` 恰好这 8 个键，按这个顺序：

```json
{
  "currency": "MYR",
  "available": true,
  "unavailable_reason": null,
  "min_amount": "10.00",
  "max_amount": null,
  "preset_amounts": ["50.00", "100.00", "300.00", "500.00", "1000.00"],
  "recovery_minimum": null,
  "effective_minimum": "10.00"
}
```

| 字段 | 说明 |
| --- | --- |
| `currency` | 恒为 `MYR` |
| `available` | 现在能不能建单；为假时门户只显示原因，不显示充值表单 |
| `unavailable_reason` | `available` 为真时为 `null`；否则是下表的一个原因 |
| `min_amount` | 支付设置里的最低充值额 |
| `max_amount` | 支付设置里的最高充值额；没设为 `null`（此时单笔上限是 `999999.99`） |
| `preset_amounts` | 推荐金额（1–8 个，升序），来自支付设置 |
| `recovery_minimum` | **最小恢复额**：只对余额 ≤ 0 的预付（`PREPAID`）客户有值，等于「欠款 + 余额缓冲」向上取到分；其他情况为 `null` |
| `effective_minimum` | **生效的最低额**：`max(min_amount, recovery_minimum)`；`recovery_minimum` 为 `null` 时等于 `min_amount`。建单的金额不能低于它 |

不可充值时金额字段照样返回。`available` 为假时，`unavailable_reason` 按下表的顺序取**第一个成立的**（与建单的校验顺序一致，
开关放最前）：

| 顺序 | `unavailable_reason` | 什么时候 | 对应的建单错误 |
| --- | --- | --- | --- |
| 1 | `PAYMENTS_DISABLED` | 支付总开关（`BILLING_PAYMENTS_ENABLED`）关闭 | 建单路径不存在（404） |
| 2 | `ACCOUNT_READ_ONLY` | 客户的 `account_status` 是 `DISABLED` 或 `CLOSED` | 403 `ACCOUNT_READ_ONLY` |
| 3 | `TOPUPS_NOT_OPEN` | 建单尚未开放（`payment_topups_open` 为假），且客户不在允许名单里 | 403 `TOPUPS_NOT_OPEN` |
| 4 | `TOPUP_NOT_ALLOWED` | 客户不是预付（`PREPAID`），例如内部计量客户 | 403 `TOPUP_NOT_ALLOWED` |
| 5 | `RECOVERY_EXCEEDS_MAXIMUM` | `effective_minimum` 大于单笔上限（`max_amount`，没设时 `999999.99`）：欠款太大，任何金额都建不了单。门户提示联系客服；管理员可调高最高额或人工调账 | 422 `TOPUP_BELOW_RECOVERY_MINIMUM` 或 `TOPUP_AMOUNT_INVALID` |

**最小恢复额**（设计 §2「最小恢复额」）：余额 ≤ 0 的预付客户处于停机状态；按 `effective_minimum` 充值后余额至少等于余额缓冲
（不小于 RM0.01），严格大于 0，服务恢复。例如缓冲 `10.00`、余额 `-12.345`：`recovery_minimum` 与 `effective_minimum` 都是
`"22.35"`。⚠️ **最小恢复额只在建单时校验**：建单低于它是 422 `TOPUP_BELOW_RECOVERY_MINIMUM`；从建单到付款之间余额可能继续
变化（在途用量），缓冲就是为这段留的余地；付款确认入账时不再校验，确认通过就按建单金额入账。这里的余额是读取那一刻已提交的
余额，不保证建单时仍是同一个值：建单收到 `TOPUP_BELOW_RECOVERY_MINIMUM` 时重新读一次本接口。

### `GET /api/v1/customer/payments` —— 支付列表

| 参数 | 规则 |
| --- | --- |
| `page` / `page_size` | 见[分页](#分页spec-108)：1–10000 与 1–100，默认 1 与 20；超出范围 422，在鉴权**之前**校验 |

`data` 是[分页](#分页spec-108)对象（`items`、`page`、`page_size`、`total`，与管理端支付列表相同）。门户其他列表用游标，这里用
页码，因为支付量小、需要显示总数。只有本客户的支付；**排序**：按 `created_at` 倒序（最新的在前），同一时刻的按内部行 id 倒序
（后建的在前）。

`items` 里每一项恰好这 10 个键，按这个顺序：

```json
{
  "id": "00000000-0000-0000-0000-000000000000",
  "amount": "100.00",
  "currency": "MYR",
  "status": "PAID",
  "credited_amount": "100.00",
  "created_at": "2026-11-08T08:00:00",
  "paid_at": "2026-11-08T08:01:00",
  "expires_at": "2026-11-08T09:00:00",
  "receipt_id": "11111111-1111-1111-1111-111111111111",
  "receipt_number": "ACV-AIR-2026-000001"
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 支付的对外 id（uuid4），即建单时得到的 `payment_id`；详情接口用它 |
| `amount` | 建单时要付的金额（两位小数） |
| `currency` | 恒为 `MYR` |
| `status` | 客户侧状态，见下表；不是支付的原始状态 |
| `credited_amount` | **实际入账额**：这笔支付的 `TOPUP` 账本行金额；没有入账为 `null`。人工「按实付入账」时等于 Stripe 实收，可能不等于 `amount` |
| `created_at` / `paid_at` / `expires_at` | 建单时刻、本系统确认已付的时刻（没付为 `null`）、付款页的过期时刻 |
| `receipt_id` | 这笔支付的收据的对外 id（uuid4），[下载收据](#get-apiv1customerreceiptsreceipt_iddownload--下载一张收据)用它；没有收据为 `null` |
| `receipt_number` | 收据号 `ACV-AIR-<马来西亚年份>-<6 位序号>`；没有收据为 `null` |

只有 `PAID` 的支付才有收据，每笔至多一张。`PAID` 而收据为 `null` 是暂时状态：收据通常与入账同时出现，个别情况下由后台
补发（每 5 分钟一轮），稍后再读即可。两个收据字段不改变 `status` 与其他字段。

**客户侧状态**（由支付状态与人工结案的方式映射）：

| 支付 | `status` | 含义 |
| --- | --- | --- |
| `PENDING` | `PENDING` | 等待付款 |
| `PAID`（含人工按实付入账） | `PAID` | 已入账 |
| `REVIEW_REQUIRED` | `IN_REVIEW` | 核对中，如有疑问请联系客服 |
| `FAILED` 且人工结案为不入账 | `NOT_CREDITED` | 未入账，如有疑问请联系客服 |
| `FAILED`（其他） | `FAILED` | 付款失败 |
| `EXPIRED` | `EXPIRED` | 已过期 |
| `CANCELLED` | `CANCELLED` | 已取消 |

**客户看不到的字段**（管理端有、这里没有，INV-7）：手续费、状态原因、原始状态、人工结案的方式与原因与结案人、Stripe 的会话与
PaymentIntent 编号、Stripe 报的金额与币种（`confirmed_*`）、回调事件、客户 id 与公司名。

### `GET /api/v1/customer/payments/{payment_id}` —— 一笔支付

`data` 是列表项的同一组 10 个键、同样的值。

`payment_id` 不存在、属于别的客户、或格式根本不像 uuid（例如内部自增 id）：同一个 404 `PAYMENT_NOT_FOUND`，错误体相同，几种
情况不区分（不做格式校验）。没带令牌时先得到 401。

### `GET /api/v1/customer/receipts` —— 收据列表

| 参数 | 规则 |
| --- | --- |
| `page` / `page_size` | 见[分页](#分页spec-108)：1–10000 与 1–100，默认 1 与 20；超出范围 422，在鉴权**之前**校验 |

`data` 是[分页](#分页spec-108)对象（`items`、`page`、`page_size`、`total`，与支付列表相同）。只有本客户的收据；**排序**：按
`issued_at` 倒序（最新开具的在前），同一时刻的按内部行 id 倒序（后开具的在前）。门户页面不调用它（收据号与下载入口在支付
历史与付款结果页），供需要单独列出收据的调用方使用。

`items` 里每一项恰好这 7 个键，按这个顺序：

```json
{
  "id": "11111111-1111-1111-1111-111111111111",
  "receipt_number": "ACV-AIR-2026-000001",
  "payment_id": "00000000-0000-0000-0000-000000000000",
  "amount": "100.00",
  "currency": "MYR",
  "paid_at": "2026-11-08T08:01:00",
  "issued_at": "2026-11-08T08:01:00"
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 收据的对外 id（uuid4），即支付里的 `receipt_id`；下载接口用它 |
| `receipt_number` | 收据号 `ACV-AIR-<马来西亚年份>-<6 位序号>`：每个马来西亚日历年从 `000001` 起连续编号，不重复、不复用 |
| `payment_id` | 这张收据对应的支付的对外 id（即支付列表里的 `id`） |
| `amount` | 收据金额（两位小数）：这笔支付的实际入账额，等于支付的 `credited_amount`，不一定等于建单的 `amount` |
| `currency` | 恒为 `MYR` |
| `paid_at` | 支付确认已付的时刻 |
| `issued_at` | 收据开具时刻；本批上线前已付、由后台补发的收据晚于 `paid_at` |

收据开具后不可改、不可删；之后改公司名或税务政策都不改变已开具的收据。列表不带收据的快照内容（公司名、税务说明等只印在
PDF 上），也不带手续费、税务政策版本与内部 id（INV-7）。

### `GET /api/v1/customer/receipts/{receipt_id}/download` —— 下载一张收据

没有查询参数。成功时**不是**[信封](#信封spec-107)，而是文件本身：

- 200，`Content-Type: application/pdf`；
- `Content-Disposition: attachment; filename="<receipt_number>.pdf"`，例如 `filename="ACV-AIR-2026-000001.pdf"`。文件名只由收据号
  组成（ASCII），不含任何客户输入；
- `Cache-Control: no-store`。

PDF 是 A4 一页、英文，每次下载由服务端从开具时冻结的收据快照现生成，不存文件；同一张收据任何时候下载内容都相同（同一代码
与依赖版本下字节相同）。上面印收据号、开具时刻与付款时刻（马来西亚时间 `MYT`）、公司名、金额（`RM 1,000.00`）、币种、付款
方式（Stripe 没给出时印 `Stripe`）、Stripe 的付款编号、支付 id、状态 `PAID` 与开具时的税务说明（英文）。快照里的公司名等
含中文时用嵌入的 Noto Sans SC 字体（子集）印出，字体里没有的字符印成 `?`。

`receipt_id` 不存在、属于别的客户、或格式根本不像 uuid（例如内部自增 id、收据号、支付 id）：同一个 404 `RECEIPT_NOT_FOUND`，
错误体相同，几种情况不区分（不做格式校验）。没带令牌时先得到 401。

生成不了 PDF（存下的快照不合规、需要的中文字体不可用、或渲染失败；正常不会发生）：500 `INTERNAL_ERROR`，错误信封与通用
500 相同（固定文案，带 `request_id`）；服务端记一条只带收据 id 的 ERROR 日志，按 `request_id` 排查。失败的响应都是 JSON
信封，没有 `Content-Disposition`。

### 错误

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期；门户账号已停用或不是 `ACTIVE` |
| 403 | `CUSTOMER_REQUIRED` | 令牌有效，但调用者是 ADMIN，或是一个不属于任何客户的 CUSTOMER |
| 404 | `PAYMENT_NOT_FOUND` | 只有支付详情：见上 |
| 404 | `RECEIPT_NOT_FOUND` | 只有收据下载：见上 |
| 422 | `VALIDATION_ERROR` | 只有两个列表：`page` 或 `page_size` 不合规。`message` 只列字段名，不回显值 |
| 503 | `PAYMENTS_MISCONFIGURED` | 只有充值选项：支付设置那一行读不到（迁移没跑）。列表、详情与收据接口不受影响 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id`；收据下载时生成不了 PDF（存下的快照不合规、需要的中文字体不可用、或渲染失败）也是它（见上） |
| 503 | `DATABASE_NOT_CONFIGURED` 等 | 数据库未配置或不可用，沿用通用处理 |

错误响应都是[信封](#信封spec-107)。不可充值**不是错误**：充值选项照常 200，原因在 `unavailable_reason` 里。

---

## 支付设置（管理端）

设计依据：设计闸门 #587 `APPROVED: design v3`，全文见
[design/AIH-TASK-188-payment-settings-portal.md](design/AIH-TASK-188-payment-settings-portal.md) §2「管理端接口」「支付设置服务」、
§4「设置的并发」、§6；建立在设计闸门 #580（[design/AIH-TASK-172-payments-gateway.md](design/AIH-TASK-172-payments-gateway.md)）与 #585
（[design/AIH-TASK-179-payments-review.md](design/AIH-TASK-179-payments-review.md)）之上。实现登记为 AIH-TASK-189（支付设置服务）与
AIH-TASK-191（接口）。

支付设置是**恰好一行**的全局设置：建单的最低额与最高额、最小恢复额的余额缓冲、充值页的推荐金额、60 秒同额复用窗口与待付超时。
客户建单（[客户建单](#客户建单)）与充值选项（[支付（客户）](#支付客户)）都从这一行读。

| 方法与路径 | 成功 | 错误 |
| --- | --- | --- |
| `GET /api/v1/admin/payment-settings` | 200，当前设置 | 401 / 403 / 500 / 503 |
| `PUT /api/v1/admin/payment-settings` | 200，替换后的设置（与 `GET` 同样的字段） | 见下面「错误」 |

- **鉴权**：只有 ADMIN 能调（ADMIN 登录必过 2FA）；匿名 401 `TOKEN_INVALID`，CUSTOMER 403 `ADMIN_REQUIRED`。
- **开关**：两个接口**总是注册**，与 `BILLING_PAYMENTS_ENABLED` 无关。建单的开关（`BILLING_PAYMENTS_ENABLED`、
  `BILLING_PAYMENT_TOPUPS_OPEN`、允许名单）是部署配置，不在这里改。
- `GET` **只读**：不写审计、不写任何行。
- ⚠️ **金额是恰好两位小数的字符串**（例如 `"50.00"`），与[支付（客户）](#支付客户)相同，不是 8 位小数的通用写法；客户端按十进制
  解析，不要转成浮点数。时刻是不带时区的 UTC，精确到秒、不带 `Z`，见[时间](#时间)。

### 设置对象

`data` 恰好这 9 个键，按这个顺序：

```json
{
  "min_amount": "10.00",
  "max_amount": null,
  "recovery_buffer": "10.00",
  "preset_amounts": ["50.00", "100.00", "300.00", "500.00", "1000.00"],
  "reuse_window_seconds": 60,
  "pending_timeout_seconds": 3600,
  "version": 1,
  "updated_at": "2026-11-08T00:00:00",
  "updated_by": null
}
```

| 字段 | 类型 | 规则（`PUT` 时校验） |
| --- | --- | --- |
| `min_amount` | 字符串 | 最低充值额。金额格式（见下）且 ≥ `2.00` |
| `max_amount` | 字符串或 `null` | 最高充值额；`null` 表示不设（单笔上限仍是 `999999.99`）。不为 `null` 时金额格式且 ≥ `min_amount` |
| `recovery_buffer` | 字符串 | 最小恢复额的余额缓冲：挂起客户至少要充「欠款 + 缓冲」。金额格式且 ≥ `0.01`（不能为 0：否则欠整分的客户按最小恢复额充值后余额正好为 0、仍然停机） |
| `preset_amounts` | 字符串数组 | 充值页的推荐金额。1–8 个，每个都是金额格式、互不相同、严格升序、≥ `min_amount`，且（`max_amount` 不为 `null` 时）≤ `max_amount` |
| `reuse_window_seconds` | 整数 | 同一客户、同一金额在这么多秒内重复建单时复用同一笔待付支付；0–300（0 表示不复用） |
| `pending_timeout_seconds` | 整数 | 新建支付的付款页有效期（`expires_at = 建单时刻 + 这么多秒`）；2400–86400 |
| `version` | 整数 | 乐观锁版本，迁移写入的种子行为 1，每次修改 +1 |
| `updated_at` | 时刻 | 最后一次修改的时刻；种子行为迁移时刻 |
| `updated_by` | 字符串或 `null` | 最后一次修改的管理员邮箱；种子行（从未改过）为 `null` |

**金额格式**：`^[0-9]{1,6}(\.[0-9]{1,2})?$`，即至多 6 位整数、至多 2 位小数，只认 ASCII 数字（`"10"`、`"10.5"`、`"10.50"`
都可以，返回时一律写成两位小数）。最大 `999999.99`。

### `GET /api/v1/admin/payment-settings` —— 读取

没有查询参数，返回上面的设置对象。设置行不存在（迁移 0038 没跑）：503 `PAYMENTS_MISCONFIGURED`。

### `PUT /api/v1/admin/payment-settings` —— 整体替换

请求体恰好是设置对象的**前 7 个键**：全部 6 个业务字段加上读到的 `version`。**整体替换**：每个字段都必须给（`max_amount`
不设时显式给 `null`），没有部分更新。

```json
{
  "min_amount": "10.00",
  "max_amount": null,
  "recovery_buffer": "10.00",
  "preset_amounts": ["50.00", "100.00", "300.00", "500.00", "1000.00"],
  "reuse_window_seconds": 60,
  "pending_timeout_seconds": 3600,
  "version": 1
}
```

**严格类型**（请求层，在鉴权**之前**校验，不合规为 422 `VALIDATION_ERROR`）：

- 三个金额字段必须是 JSON 字符串（`max_amount` 也可以是 `null`）；JSON 数字（例如 `10` 或 `10.5`）不收；
- `preset_amounts` 必须是字符串数组；
- `reuse_window_seconds`、`pending_timeout_seconds` 与 `version` 必须是 JSON 整数；`true` / `false`、`"60"` 这样的字符串、
  `60.0` 都不收；
- 缺任何一个字段、或有多余的字段，都是 422 `VALIDATION_ERROR`。`message` 只列字段名，不回显值。

**规则**（类型过了之后由服务校验）：按 `min_amount`、`max_amount`、`recovery_buffer`、`preset_amounts`、`reuse_window_seconds`、
`pending_timeout_seconds` 的顺序逐条判上表的规则，第一个不合规的字段给出 422 `PAYMENT_SETTINGS_INVALID`，`message` 点名这个
字段（例如 `Invalid payment settings: recovery_buffer.`）。规则不过时不连库、什么也不写。

**乐观锁**：

1. 先 `GET`，记下返回的 `version`；
2. `PUT` 时把这个 `version` 原样带上；
3. 服务端只在当前版本仍等于它时写入，同时 `version + 1`、`updated_at` 为提交时刻、`updated_by` 为当前管理员；
4. 期间别人已经改过（版本对不上）：409 `PAYMENT_SETTINGS_VERSION_CONFLICT`，什么也不写，别人的修改原样保留。重新 `GET`，
   在最新的值上再改、再提交。两个管理员同时提交同一个版本时，只有一个成功，另一个得到 409。

- **新值与旧值完全相同也照常 +1 版本并写审计**：管理员的确认动作本身要留痕。
- 每次成功的修改写一条 `PAYMENT_SETTINGS_UPDATE` 审计（`entity_type` 为 `payment_settings`，`entity_id` 为 `1`；`before` /
  `after` 是全部业务字段与 `version`），与修改同一事务提交。日志只记管理员的用户 id 与新版本号，不记请求体。
- 成功 200，`data` 是替换后的设置对象（与 `GET` 同样的 9 个键）。
- **生效**：之后的建单立刻按新值校验金额、按新的复用窗口查找候选、按新的待付超时写 `expires_at`；已经建好的支付不受影响。
  正在进行的那一次建单可能仍按旧值完成。

### 错误

| HTTP | `error.code` | 什么时候 | 管理员该怎么做 |
| --- | --- | --- | --- |
| 401 | `TOKEN_INVALID` | 没有令牌、令牌无效或过期 | 重新登录 |
| 403 | `ADMIN_REQUIRED` | 调用者不是 ADMIN | — |
| 422 | `VALIDATION_ERROR` | 只有 `PUT`：缺字段、多余字段或字段类型不对（见上「严格类型」） | 改正请求体 |
| 422 | `PAYMENT_SETTINGS_INVALID` | 只有 `PUT`：某个字段不合规则；`message` 点名第一个不合规的字段 | 改正这个字段 |
| 409 | `PAYMENT_SETTINGS_VERSION_CONFLICT` | 只有 `PUT`：`version` 不是当前版本，设置已被别人修改 | 刷新后在最新的值上再改 |
| 503 | `PAYMENTS_MISCONFIGURED` | 设置行不存在（迁移没跑）；`PUT` 时先判规则、再判这一条，不当作版本冲突 | 跑迁移 |
| 500 | `INTERNAL_ERROR` | 意外错误，带 `request_id`；什么也没写 | 重试；仍失败时按 `request_id` 查日志 |
| 503 | `DATABASE_NOT_CONFIGURED` 等 | 数据库未配置或不可用，沿用通用处理 | 稍后重试 |

检查顺序：先请求体（422 `VALIDATION_ERROR`），再鉴权（401 / 403），再规则（422 `PAYMENT_SETTINGS_INVALID`），再设置行存在
（503），最后版本（409）。错误响应都是[信封](#信封spec-107)。

---

## AI 调用接口

设计依据：设计闸门 #281 `APPROVED: design v23`，全文见 [design/AI-MODULE.md](design/AI-MODULE.md) §2「调用接口 `POST /v1/messages`」。此接口供业务后端调用模型；提示词、输入输出格式、输出解析与质量评测都由调用方负责。AI 密钥须等 AIH-TASK-068 合并后才签发。

### 入口与鉴权

- 同机业务后端经同机的 `billing_nginx` 入口调用 `POST /v1/messages`，不绕行公网。
- 公网业务后端经公网 HTTPS 的 nginx 入口调用同一路径；nginx 按来源限速。
- 每个请求带 `X-Acuven-Client-Id: aic_…` 与 `Authorization: Bearer ait_…`。这是项目级 AI 密钥，不可与管理员会话或集成 HMAC 凭据互用。

### 请求

请求体是严格 JSON 对象：`strict=True`、`extra="forbid"`；未知字段一律 422，JSON 的 `true`、`4000.0` 与 `"4000"` 都不是可接受的 `max_tokens`。应用按原始 UTF-8 字节限制请求体 ≤ `BILLING_AI_MAX_REQUEST_BYTES`（默认 65536）；nginx 的外层上限是 80 KiB。

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `feature` | 是 | 功能标签，`^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$`，最多 64 字符，例如 `crm.contact_summary`。调用方自行命名，只用于统计，不影响调用或计价 |
| `model` | 是 | 最多 128 字符；必须是供应商 `anthropic` 下 `ACTIVE` 模型的 `code`，或当前生效且指向 `ACTIVE` 模型的别名 |
| `system` | 否 | 字符串 |
| `messages` | 是 | 1–50 条；每条为 `{"role":"user" \| "assistant","content":非空字符串}`，第一条必须为 `user` |
| `max_tokens` | 是 | 整数，范围为 1 至 `BILLING_AI_MAX_OUTPUT_TOKENS`（默认 4000） |
| `output_config` | 否 | 严格对象；可含 `format`（`{"type":"json_schema","schema":对象}`）与 `effort`（`low` / `medium` / `high`），原样转给供应商 |

模型目录中供应商也必须为 `ACTIVE`。直接给模型 `code` 时转发该 `code`；给生效别名时先解析为目标模型 `code` 再转发；同一个字符串同时为模型 `code` 与别名时按模型 `code` 处理。目录外、已停用或别名已失效的模型均为 422 `MODEL_NOT_ALLOWED`。请求路径不读取供应商价格。

### 成功响应

成功为 200，响应不套通用错误信封：

```json
{
  "request_id": "01J…",
  "model": "供应商返回的实际模型名",
  "text": "按顺序用换行拼接的 text 块",
  "stop_reason": "end_turn",
  "usage": {
    "input_tokens": 0,
    "output_tokens": 0,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0
  }
}
```

`request_id` 是 AI 模块生成的 26 位 ULID，也是对应使用量事件的 `request_id`，供调用方对账。它不同于 HTTP 关联 ID：中间件仍会在 `X-Request-ID` 响应头和错误信封中提供关联 ID，两者无关。`usage` 仅含 token 数，不含金额。供应商拒答、截断或输出不符合调用方预期时仍可为 200；调用方应按 `stop_reason` 与自身 schema 处理。

### 错误

除 nginx 在请求到达应用前返回的错误外，错误均使用 §107 信封，且 `/v1/messages` 的信封不含 `retryable`：

| HTTP | 错误码 | 情形 |
| --- | --- | --- |
| 401 | `AI_AUTH_FAILED` | 缺头、未知 client、token 错误或密钥已吊销 |
| 403 | `AI_SERVICE_BLOCKED` | 租户或项目有效状态为 `BLOCK_AI`；不透露原因 |
| 413 | `PAYLOAD_TOO_LARGE` | nginx 拒绝超过 80 KiB 的请求；信封的 `request_id` 为 `null` |
| 422 | `VALIDATION_ERROR` / `REQUEST_TOO_LARGE` / `MODEL_NOT_ALLOWED` / `PROVIDER_REJECTED_REQUEST` | 请求不合规、应用侧原始字节超限、模型不允许，或供应商以 400 / 404 / 413 / 422 拒绝；最后一种只返回供应商错误 `type`，不回显 `message` |
| 429 | `RATE_LIMITED` | nginx 按来源限速；请求未到应用，信封 `request_id` 为 `null` |
| 502 | `AI_PROVIDER_UNAVAILABLE` | 供应商超时、网络错误、429、5xx、401 / 403，或响应没有可读的 `usage` |
| 503 | `AI_STORE_UNAVAILABLE` / `AI_PROVIDER_NOT_CONFIGURED` / `AI_USAGE_NOT_PERSISTED` | 鉴权读库失败或超时、AI 库访问已满、未配置模型 key，或用量无法确认落库 |

每次成功推理会先写本地 `ai_usage_outbox` 的 `PENDING` 行再返回 200；摄取、计费 worker 或 broker 不可用不阻断调用，恢复后由投递扫描补送。

---

## 标准 AI 接口

产品怎么接（配置、示例、出错处理、上线检查表）见 [ai-integration.md](ai-integration.md)；本节是完整契约。

设计依据：设计闸门 #911 `APPROVED: design v7`，全文见 [design/AI-STANDARD-INTERFACE.md](design/AI-STANDARD-INTERFACE.md) §2.0–§2.7。
这是 Acuven 所有产品调用 AI 的标准接口：`POST /anthropic/v1/messages`，请求与成功应答的格式与 Anthropic 官方的 Messages 接口
相同，产品直接用官方 SDK，把 `base_url` 设为 `https://<Hub>/anthropic`（SDK 自己拼上 `/v1/messages`）、`api_key` 设为项目的 AI 密钥。
只用 SDK 1.x：它默认发 `anthropic-version: 2023-06-01`；2.x 默认发更新的版本，本接口不接受。
处理代码在 `app/ai_api/anthropic_routes.py`，允许清单在 `app/ai_api/anthropic_request.py`，边缘在 `deploy/nginx/billing.conf`
的 `location = /anthropic/v1/messages`。

### 地址与查询参数

- 只有 `POST /anthropic/v1/messages`。`/anthropic/` 下其他路径由 nginx 直接返回 404，不到应用。
- 查询参数只能没有，或恰好是 `beta=true`（SDK 的工具循环会带它）；其他一律 400 `VALIDATION_ERROR`，路径为 `query`。
- 同机的调用方经本栈的 `billing_nginx` 访问，不绕行公网。走公网的调用方还要经过外层的 `infra_nginx`（`vps_infra` 仓库）：那一跳在这个
  路径上也要是 30 MB 上限、90 秒读超时，并同样把自己产生的 502、504 改成 424。那边改好之前，经公网超过 1 MB 的请求会被那一跳挡下，读超时按它的默认 60 秒算。

### 请求头

| 头 | 规则 |
| --- | --- |
| `X-Api-Key` | 必填，恰好一个。项目的 AI 密钥（`ait_…`，与[旧接口](#ai-调用接口)同一种，后台签发、吊销）；SDK 的 `api_key` 就发这个头 |
| `X-Acuven-Client-Id` | 必填，恰好一个（`aic_…`）。缺失、重复或与密钥不配都是 401 |
| `X-Acuven-Feature` | 必填。规则与旧接口的 `feature` 相同，例如 `customer_service.reply` |
| `X-Acuven-Conversation-Id` | 可选。规则与摄取端的 `conversation_id` 相同，随用量保留 |
| `anthropic-version` | 必填，只接受 `2023-06-01`。转发给 Anthropic 时由 Hub 自己写 |
| `anthropic-beta` | 可选，只接受 `structured-outputs-2025-12-15`（可用逗号重复），**不转发** |
| `Content-Length` | 必填，不超过 `BILLING_AI_STANDARD_MAX_REQUEST_BYTES`（默认 31457280，即 30 MiB，与 nginx 的上限相同） |
| `x-stainless-retry-count` | SDK 自动带。Hub 只记进日志（INFO `AI standard request retried by SDK`），用来发现违反「等待与重试」的项目，不参与计费 |
| 其他 | 忽略，**一律不转发**给 Anthropic |

上面受管的头（`anthropic-*`、`X-Acuven-Feature`、`X-Acuven-Conversation-Id`）出现两次是 400。归属只由密钥决定：请求头与正文里的任何租户、
项目标识都不起作用。

### 请求体（允许清单）

没列出的字段一律 400 `VALIDATION_ERROR`，错误里只写字段路径（如 `Invalid request field: messages.0.content.1.source.type.`），不回显内容。
校验后由 Hub **重新序列化**再转发，不转发原始字节。

| 位置 | 允许 |
| --- | --- |
| 顶层 | `model`、`max_tokens`、`system`、`messages`、`tools`、`tool_choice`、`thinking`、`output_config`、`stop_sequences`、`stream`（只能是 `false`） |
| `model` | 模型目录里 `anthropic` 下的 `ACTIVE` 模型或生效别名，与旧接口相同；计价专用的代码（如 `claude-haiku-5-5:over-100k`）不能直接请求 |
| `max_tokens` | 整数，1 至 `BILLING_AI_STANDARD_MAX_OUTPUT_TOKENS`（默认 16000；只是上限，按实际用量计费） |
| `messages` | 1–200 条；`role` 为 `user` / `assistant`；`content` 是字符串或内容块列表 |
| `system` | 字符串，或 `text` 块列表 |
| 内容块 | `text`（`citations` 可为 `null`）、`image`、`document`（`title`、`context`、`citations.enabled`）、`tool_use`（`caller` 只能是 `direct`）、`tool_result`（`is_error`）、`thinking`（`signature`）、`redacted_thinking` |
| `image` / `document` 的来源 | 只许 `base64`；不许网址，不许文件编号。图片为 jpeg / png / gif / webp，文档为 pdf |
| `tools` | 只许自定义工具：没有 `type`，或 `type` 为 `custom`；`input_schema` 是任意 JSON |
| `tool_choice` | `auto` / `any` / `tool` / `none` |
| `thinking` | `adaptive` / `enabled`（带 `budget_tokens`）/ `disabled` |
| `cache_control` | 只许 `{"type": "ephemeral"}`，可带 `"ttl": "5m"`；1 小时缓存不接受 |
| `output_config` | `effort`、`format`（`json_schema`） |

不接受 `temperature`、服务器端工具、MCP、`stream: true`。

### 成功响应

200，正文是 Anthropic 应答 JSON 的原始字节，字段不增不减。响应头 `X-Acuven-Request-Id` 是 Hub 生成的 26 位 ULID，与这次调用的用量事件
`request_id` 相同，供对账。每次成功调用恰好一条用量，提交进 `ai_usage_outbox` 之后才返回 200；摄取、计费 worker、Redis 不可用不影响调用。

### 错误与重试

错误正文是 SDK 认得的形状，带我们自己的 `code`：

```json
{"type": "error", "error": {"type": "permission_error", "code": "AI_SERVICE_BLOCKED", "message": "AI service is blocked."}, "request_id": "01J…"}
```

**应用返回的每个错误**都带 `x-should-retry`（`true` / `false`）与 `X-Acuven-Request-Id`，SDK 照 `x-should-retry` 决定是否重试。
**nginx 自己产生的错误**（下表「谁返回」为 nginx 的三行）请求没到应用：`request_id` 为 `null`，没有 `X-Acuven-Request-Id`，也没有
`x-should-retry`，SDK 按状态码决定：429 重试，413 与 424 不重试。

| HTTP | `code` | `error.type` | 谁返回 | 什么时候 | 重试 |
| --- | --- | --- | --- | --- | --- |
| 401 | `AI_AUTH_FAILED` | `authentication_error` | 应用 | 密钥或客户端编号缺失、重复、错误或已吊销 | 否 |
| 403 | `AI_SERVICE_BLOCKED` | `permission_error` | 应用 | 余额不足、账户或项目停用；恢复后自动可用 | 否 |
| 400 | `MODEL_NOT_ALLOWED` | `invalid_request_error` | 应用 | 模型不在目录里、已停用，或是计价专用代码 | 否 |
| 400 | `VALIDATION_ERROR` | `invalid_request_error` | 应用 | 不符合上面的请求头、查询参数或允许清单 | 否 |
| 411 | `LENGTH_REQUIRED` | `invalid_request_error` | 应用 | 缺 `Content-Length` | 否 |
| 413 | `PAYLOAD_TOO_LARGE` | `request_too_large` | nginx 或应用 | 超过 30 MiB 由 nginx 拒；超过 `BILLING_AI_STANDARD_MAX_REQUEST_BYTES` 由应用拒。两边 `message` 相同 | 否 |
| 429 | `RATE_LIMITED` | `rate_limit_error` | nginx | 同一来源超过每分钟 600 次（突发 120） | 是（SDK 对 429 默认重试） |
| 503 | `AI_BUSY` | `overloaded_error` | 应用 | 大请求（`Content-Length` 超过 1 MiB）名额已满、等了 5 秒还没有；或剩余时限不够再调模型 | 是 |
| 429 | `AI_PROVIDER_RATE_LIMITED` | `rate_limit_error` | 应用 | Anthropic 限流，带回 `retry-after` | 是 |
| 502 | `AI_PROVIDER_UNAVAILABLE` | `api_error` | 应用 | Anthropic 过载、明确的 5xx，或连接根本没建立；没有产生费用 | 是 |
| 502 | `AI_PROVIDER_RESULT_UNKNOWN` | `api_error` | 应用 | 请求已发出后断线，或 2xx 但正文、用量读不出来；对方可能已计费 | **否** |
| 504 | `AI_PROVIDER_TIMEOUT` | `timeout_error` | 应用 | 等 Anthropic 应答超时；对方可能已计费 | 否 |
| 400 | `PROVIDER_REJECTED_REQUEST` | `invalid_request_error` | 应用 | Anthropic 拒绝请求内容；只带对方的错误类型，不带对方的正文 | 否 |
| 503 | `AI_PROVIDER_NOT_CONFIGURED` | `api_error` | 应用 | Hub 的 Anthropic 密钥缺失或失效 | 否 |
| 503 | `AI_STORE_UNAVAILABLE` | `api_error` | 应用 | 鉴权或查模型读库失败；还没调模型 | 是 |
| 503 | `AI_USAGE_NOT_PERSISTED` | `api_error` | 应用 | 模型已应答，用量没存下来 | **否** |
| 500 | `INTERNAL_ERROR` | `api_error` | 应用 | 意外错误，日志只记异常类型 | 否 |
| 424 | `AI_GATEWAY_UNAVAILABLE` | `api_error` | nginx | 接口进程没启动、处理中被杀、正在重启，或超过 90 秒没回：nginx 自己产生的 502、504 改成 424 | 否 |

⚠️ 424 不重试是有意的：这一层带不上 `x-should-retry`，原样给出 502 / 504 时 SDK 会把同一个大请求再发两次，而前一次可能已经在
Anthropic 那边计费。应用自己返回的 502、503、504 不受影响，原样到调用方。代价是部署期间第一次就失败。

判定顺序：鉴权（401 / 403）→ 查询参数与请求头（400）→ `Content-Length`（411 / 413）→ 大请求名额（503 `AI_BUSY`）→ 读正文与允许清单
（400）→ 模型（400）→ 调 Anthropic → 存用量。鉴权失败、411、413、名额已满时应用都没有读请求体。

### 响应头

| 头 | 什么时候有 |
| --- | --- |
| `X-Acuven-Request-Id` | 成功与应用返回的每个错误；nginx 自己的 413 / 429 / 424 没有 |
| `x-should-retry` | 应用返回的每个错误；成功与 nginx 自己的错误没有 |
| `retry-after` | 只在 `AI_PROVIDER_RATE_LIMITED` 且 Anthropic 给了合法值时 |
| `X-Frame-Options`、`Content-Security-Policy`、`X-Content-Type-Options`、`Referrer-Policy`、`Strict-Transport-Security` | 边缘对所有响应都加，包括 413、429、424 |

### 等待与重试（每个调用方必须遵守）

二选一：

1. **读超时 ≥ 100 秒**，可以用 SDK 默认的重试。100 秒要大于 nginx 的 90 秒读超时；走公网时还要大于外层 nginx 的读超时。
2. **读超时更短**，必须关掉 SDK 的自动重试（`max_retries=0`），自己的代码也不许在超时后重发。在外层限时、到点取消整个调用的，按这一种办。

原因：调用方超时放弃时拿不到任何响应头，`x-should-retry` 与 424 都不起作用；SDK 默认再发两次，Hub 会把每一次都做完，于是 Anthropic 收三次费、
产生三条用量、客户被扣三次。遵守之后一次调用最多一条用量；调用方提前放弃的那一次仍会做完、计量并由该项目承担。违反规则造成的多扣按现有的
调账流程退回。

接口不做请求级幂等：SDK 因网络断开而重试时，前一次可能已在 Hub 完成并计费，这时会有两条用量。

### 与旧接口的关系

- [`POST /v1/messages`](#ai-调用接口) 与本接口共用同一种 AI 密钥、模型目录、`ai_usage_outbox` 与计费链路；同一次调用只走一个接口，不会记两遍。
- 旧接口的契约不变（请求是纯文本、应答是扁平的 `{text, usage, …}`、错误是 §107 信封、边缘上限 80 KiB、每分钟 120 次），但**不再增加功能、
  不接新的调用方**。CRM 与网店迁到本接口、生产日志连续 30 天没有旧接口调用之后另开任务下线，之后它返回 404。
- 本接口不接受旧接口的正文：`feature` 改成 `X-Acuven-Feature` 请求头，密钥从 `Authorization: Bearer` 改成 `X-Api-Key`，错误码 `REQUEST_TOO_LARGE`
  对应本接口的 `PAYLOAD_TOO_LARGE`，校验失败是 400 而不是 422。

---

## 管理端 AI 密钥

设计依据：设计闸门 #281 `APPROVED: design v23`，全文见 [design/AI-MODULE.md](design/AI-MODULE.md) §2「管理」。实现登记为 AIH-TASK-059。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `GET /api/v1/admin/customers/{customer_id}/projects/{project_id}/ai-access` | — | 200，项目的全部 AI 密钥 | 401 / 403 / 404 / 503 |
| `POST …/ai-access/client-keys` | 无 | 201，刚签发的密钥 | 401 / 403 / 404 / 409 / 500 / 503 |
| `POST …/ai-access/client-keys/{client_id}/revoke` | 无 | 200，已吊销的密钥 | 401 / 403 / 404 / 409 / 500 / 503 |

只有 ADMIN 能调。`customer_id`、`project_id` 是公开 ID；客户不存在为 `CUSTOMER_NOT_FOUND`，项目不存在或不属于客户为 `PROJECT_NOT_FOUND`，不存在或不属于项目的 `client_id` 为 `AI_CLIENT_KEY_NOT_FOUND`。所有成功响应走 §107 信封。

列表按 `created_at` 倒序，同一秒按内部创建顺序倒序；每项仅含 `client_id`、`status`（`ACTIVE` 或 `REVOKED`）、`created_at`、`revoked_at`。签发响应仅这一次额外含 256 位随机 `token`；响应带 `Cache-Control: no-store`，列表和吊销响应绝不返回 token。每项目最多两把 `ACTIVE` 密钥，达到上限为 409 `AI_CLIENT_KEY_LIMIT`；吊销已吊销密钥为 409 `AI_CLIENT_KEY_REVOKED`。

| HTTP | `error.code` | 什么时候 |
| --- | --- | --- |
| 409 | `ACCOUNT_CLOSED` | 客户已关户（`CLOSED`）时签发（AIH-TASK-227，设计闸门 #707）。对客户行加共享锁之后、锁项目行之前判定，token 不会生成，什么都不写（含审计）。吊销与列表不受影响 |

签发的判定顺序：404 `CUSTOMER_NOT_FOUND` / `PROJECT_NOT_FOUND` → 409 `ACCOUNT_CLOSED` → 409 `AI_CLIENT_KEY_LIMIT`。

AI 密钥须等 AIH-TASK-068 合并后才签发，见设计 §8「部署顺序」。

---

## 管理端用量事件：重新入队

设计依据：设计闸门 #181 `APPROVED: design v2`，全文见
[design/AIH-TASK-032-usage-billing.md](design/AIH-TASK-032-usage-billing.md) 第 2 节「重新入队」（spec §83、§84）。
实现在 `app/api/admin_usage_events.py` 与 `app/services/usage_requeue.py`。

计费 worker 把无法计价的事件停在 `MODEL_UNKNOWN` / `PRICING_ERROR` / `FX_RATE_ERROR`（带细分码），把计算溢出、关户、
账本冲突、重试用尽的停在 `FAILED_FINAL`。管理员修好目录、价格、规则或汇率之后，用这两个接口把**从未产生财务效果**
的错误事件改回 `RECEIVED`，下一轮扫描（每 10 秒）照常计费。运维流程见 [runbook.md](runbook.md)「用量计费」。

| 方法与路径 | 请求体 | 成功 | 错误 |
| --- | --- | --- | --- |
| `POST /api/v1/admin/usage-events/{usage_event_id}/requeue` | `{"reason": …}` | 200，`{"id", "status"}` | 401 / 403 / 404 / 409 / 422 / 500 / 503 |
| `POST /api/v1/admin/usage-events/requeue` | 见下 | 200，`{"requeued", "skipped", "ids"}` | 401 / 403 / 404 / 422 / 500 / 503 |

- 只有 ADMIN 能调（处理函数第一条语句就是鉴权）。路径里的 `usage_event_id` 是事件的 `public_id`。
- 路径名是 `requeue`，**不是** spec §89 的 `reprocess`：Phase 8 的 reprocess 专指「对已计费的事件重算并生成调整行」，
  会改变已计费的金额；这里从不碰已计费的事件。
- 可重新入队：状态是上面四个错误状态之一，**且账本里没有这个事件的行**（`LEDGER_CONFLICT` 的 `FAILED_FINAL` 有，
  所以不行）。MySQL 上迁移 0018 的触发器同样拒绝把有账本行的事件改回 `RECEIVED`。
- 每个事件一个事务：锁事件行 → 改回 `RECEIVED`，清空 `error_code`、`error_message`、`attempt_count`、`next_attempt_at`
  → 写一条审计 `USAGE_EVENT_REQUEUE`（`entity_type` = `usage_event`，`entity_id` = 事件的 `public_id`，`reason`，
  `before_state` 是原状态、原错误码与尝试次数，`after_state` 是 `{"status": "RECEIVED"}`）→ 提交。
- **响应只含数量与事件的 `public_id`**，不含成本、金额或内部 id。没有自动重新入队：原因多样，自动放回可能反复失败。

### 单个

请求体 `{"reason": "…"}`：`reason` 必填，去首尾空白后 1–255；多余字段 422。成功：

```json
{ "id": "00000000-0000-4000-8000-000000000000", "status": "RECEIVED" }
```

### 批量

| 字段 | 规则 |
| --- | --- |
| `status` | **必填**，`MODEL_UNKNOWN` / `PRICING_ERROR` / `FX_RATE_ERROR` / `FAILED_FINAL` 之一，其余取值 422 |
| `error_code` | 可选，1–64；与事件的 `error_code` 逐字比较（`MODEL_UNKNOWN` / `FX_RATE_ERROR` 没有细分码） |
| `customer_id` | 可选，客户的 `public_id`；不存在 404 `CUSTOMER_NOT_FOUND` |
| `provider` / `model` | 可选，1–64 / 1–128；与上报的**原始字符串**逐字节比较（模型未知的事件没有目录引用） |
| `occurred_from` / `occurred_to` | 可选；RFC 3339、必须带时区、整秒；按 `occurred_at` 取 `[occurred_from, occurred_to)`，`occurred_from` 必须早于 `occurred_to`（否则 422） |
| `reason` | **必填**，去首尾空白后 1–255；写进每一条审计 |

按事件的内部 id 升序（≈ 接收顺序）**至多取 1000 条**，逐条一个事务。选出之后状态变了（已被别人放回、已被处理）或
账本里有它的行的事件跳过并计数，不写审计。超过 1000 条时再调一次即可（已放回的不会再被选中）。成功：

```json
{ "requeued": 2, "skipped": 1, "ids": ["00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"] }
```

`ids` 是放回了的事件的 `public_id`，按内部 id 升序。

本节专有的错误码：

| HTTP | `error.code` | 什么时候 | 写库 |
| --- | --- | --- | --- |
| 404 | `USAGE_EVENT_NOT_FOUND` | 单个：路径里的事件不存在 | 否 |
| 404 | `CUSTOMER_NOT_FOUND` | 批量：`customer_id` 不存在 | 否 |
| 409 | `USAGE_EVENT_NOT_REQUEUABLE` | 单个：事件不在四个错误状态之一（`RECEIVED`、`PROCESSING`、`PROCESSED`、`FAILED_RETRYABLE` 等），或账本里已有它的行 | 否 |
| 422 | `VALIDATION_ERROR` | 缺 `reason`、`reason` 为空白或超长、批量的 `status` 不是四个错误状态之一、时间格式或区间不对、多余字段 | 否 |

---

## 内部告警接口

设计依据：设计闸门 #183（[AIH-TASK-028-fx-rates.md](design/AIH-TASK-028-fx-rates.md) v3 第 2 节
「内部告警接口」「两个告警维度」、第 5 节令牌一行、第 6 节）。实现在 `app/api/internal_alerts.py` 与
`app/services/alerts.py`。

`GET /internal/alerts` 是给宿主机上 `deploy/monitor.sh` 读的**机器接口**，不给浏览器、也不给集成方：

- **不在 `/api/` 下，不套 §107 信封。**`monitor.sh` 是 bash，宿主机未必有 `jq`。所有响应（200、401、404、503）
  都是 `text/plain; charset=utf-8`；响应头照常带 `X-Request-ID`。
- 不在 OpenAPI 文档里。

### 两层访问控制

1. **nginx**：`location = /internal/alerts` 与 `/readyz` 同一份 allow 名单（回环、本栈网段、proxy_net），其余
   deny；另有 `location /internal/ { deny all; }`。⚠️ 这一层归 AIH-TASK-043，**在它合并之前这个路径经 nginx
   落到前端、外面不可达**。
2. **应用**：`Authorization: Bearer <令牌>`，令牌从 `BILLING_MONITOR_TOKEN_FILE` 所指的文件读（compose 里固定为
   `/run/secrets/billing_monitor_token`，宿主机文件 `secrets/monitor.token`），常量时间比较。需要第二层是因为
   proxy_net 上还有同机其他项目的容器。令牌只能读告警行，不是管理员凭据。

令牌文件的每种状态：

| `BILLING_MONITOR_TOKEN_FILE` | 文件 | 响应 |
| --- | --- | --- |
| 空（未配置） | — | 404 `not found`，不记日志（等于未启用） |
| 已配置 | 读不出：不存在、是目录（Docker Desktop 下 compose 缺 `file:` secret 时挂成目录；生产上缺文件则部署直接失败）、无权限 | 404 `not found`，每次请求一条 ERROR 日志 |
| 已配置 | 去首尾空白后少于 32 个字符（含空文件） | 404 `not found`，每次请求一条 ERROR 日志 |
| 已配置 | 可用 | 缺 `Authorization`、不是 `Bearer`、令牌不对 → 401 `unauthorized`（带 `WWW-Authenticate: Bearer`，不说明原因）；对 → 200 |

- 401 / 404 的正文只有 `unauthorized` / `not found` 一行。
- ERROR 日志不含文件路径与内容。
- **每次请求重新读文件**：轮换令牌（改文件内容）不需要重启。生成：`openssl rand -hex 32`（64 个字符）。
- **令牌判定先于任何数据库查询**：401 / 404 不碰数据库。
- 令牌通过、但服务没有配置数据库或查询出错 → 503，正文一行（`database not configured` / `unavailable`）。
  `monitor.sh` 把非 200 当成「接口不通」，不推告警维度，Healthchecks 宽限期后报「未上报」。

### 行格式

200 的正文每个维度一行，以换行结束，顺序固定（维度注册表 `app/services/alerts.py` 的 `DIMENSIONS`）：

```text
<维度> <OK|P1|P2> <一句摘要>
```

例如：

```text
fx_stale P2 fx_fetch OK: USD last success 2026-09-29 | fx_stale P2: USD quoted 2026-09-24 (6 calendar days); EUR no rate in effect | fx_unpublished P2: USD quote 2026-09-29 not published
usage_event_conflicts OK no conflicts in 24 hours
```

- 一个维度一行。多个币种汇总进这一行：级别取各配置币种（`BILLING_FX_CURRENCIES`，按它的顺序）里最严重的；
  有不 OK 的币种时摘要只列它们，各一小段、以 `; ` 分隔；都 OK 时列每个币种。
- 摘要只有计数、日期与币种，**不含租户、金额（汇率本身也不写）或任何个人数据**。
- 维度查询是普通读、不拿 `fx_rate_locks`：告警只是提示，不让汇率发布等它。
- 用量计费的七个维度（AIH-TASK-032，设计闸门 #181 v2 §2「告警维度」）追加在注册表末尾，行格式不变；它们的摘要只有
  计数、最早时刻（UTC，`YYYY-MM-DDTHH:MM:SSZ`）与至多 3 个细分码（字母序），不含租户与金额。
- 状态 webhook 的维度 `status_webhook`（AIH-TASK-052，设计闸门 #241 v6 §2「健康告警维度」）接在它们之后，三类问题合在
  一行、级别取最严重的那类；摘要只有三个十进制计数，不含租户与项目 id。
- AI 用量 outbox 维度 `ai_usage_outbox`（AIH-TASK-066，设计闸门 #281 v23 §2「告警维度」）接在其后；摘要只有计数与秒数，
  不含租户、项目或事件 id。
- **合并维度**（2026-11-21，Kelvin 定：Healthchecks 免费档 20 个检查已满，给别的项目腾 3 个位置）：五个维度并成两行，
  `fx_stale` 一行的成员是 `fx_fetch`、`fx_stale`（2026-12-19 起加 `fx_unpublished`），`usage_pricing_error` 一行的成员是 `usage_pricing_error`、
  `usage_fx_rate_error`、`usage_model_unknown`（AIH-TASK-282 起加第四个成员 `long_prompt_rules`，设计闸门 #911 v7 §2.4，
  不加 Healthchecks 检查）。合并维度沿用一个成员的名字，于是沿用它的 Healthchecks 检查与
  `.env` 键名。下表按**成员**逐个写判定与摘要，成员的判定、阈值与摘要都没变；被并入的三个成员不再有自己的一行。
  合并行的级别取成员里最严重的，摘要按成员顺序列出**每一个**成员（OK 的也列），格式
  `<成员> <OK|P1|P2>: <成员摘要>`，成员之间以 ` | ` 分隔。空库例：
  `usage_pricing_error OK usage_pricing_error OK: no PRICING_ERROR events | usage_fx_rate_error OK: no FX_RATE_ERROR events | usage_model_unknown OK: no MODEL_UNKNOWN events | long_prompt_rules OK: claude-haiku-5-5 not in catalog; claude-haiku-5-5:over-100k not in catalog; 0 projects with a long-prompt rule mismatch`。
  代价：合并行已经红着时，另一个成员出事不会再单独通知，要看通知正文。

| 维度 | 何时告警 | 摘要 |
| --- | --- | --- |
| `fx_fetch`（成员，并入 `fx_stale` 一行） | 某个配置币种在最近 72 小时内**没有任何**成功的拉取记录（`NEW_DRAFT`、`NO_NEW_QUOTE`、`NO_QUOTE_FOR_DATE` 都算成功），且至少有一条 `FAILED` —— 即连续 3 天拉取失败。72 小时内一条记录都没有是 OK（从未运行或 Beat 停了，由 `fx_stale` 报） | `P2`：`USD no successful fetch in 72 hours (3 failed)`；OK：`USD last success <吉隆坡日期>` 或 `USD no fetch in 72 hours` |
| `fx_stale`（合并行的名字，也是它的成员） | 某个配置币种**此刻生效**的版本（与 `resolve_fx_rate` 同一条件）的报价日距今**超过 5 个日历日**（吉隆坡日期相减；BNM 版本用报价日，手工录入用 `observed_at` 的吉隆坡日期）；或此刻没有生效的版本（包括只有未来的预约） | `P2`：`USD quoted 2026-09-24 (6 calendar days)` 或 `USD no rate in effect`；OK：`USD quoted 2026-09-29 (1 calendar day)` |
| `fx_unpublished`（成员，并入 `fx_stale` 一行；设计闸门 #908） | 某个配置币种有一条 BNM 草稿，报价日晚于**此刻生效**版本的报价日，写入已满 10 分钟。没有生效的版本时是 OK（由 `fx_stale` 报） | `P2`：`USD quote 2026-09-30 not published`（报价日最新的一条）；OK：`USD none waiting` 或 `USD no rate in effect` |
| `usage_event_conflicts`（AIH-TASK-029） | 最近 24 小时（含恰好 24 小时前）记下了任何一条用量事件幂等冲突（`usage_event_conflicts` 的行；同一冲突请求重发不加行） | `P2`：`2 conflicts in 24 hours, earliest 2026-09-30T04:30:00Z`（条数与其中最早一条的 UTC 时刻）；OK：`no conflicts in 24 hours` |
| `usage_pricing_error`（AIH-TASK-032；合并行的名字，也是它的成员） | 存在 `PRICING_ERROR` 的事件：`P2` | `P2`：`3 events PRICING_ERROR, earliest received 2026-10-01T04:00:00Z, codes NO_PRICING_RULE, NO_PROVIDER_PRICE`；OK：`no PRICING_ERROR events` |
| `usage_fx_rate_error`（AIH-TASK-032；成员，并入 `usage_pricing_error` 一行） | 存在 `FX_RATE_ERROR` 的事件：`P2` | `P2`：`1 event FX_RATE_ERROR, earliest received …`；OK：`no FX_RATE_ERROR events` |
| `usage_model_unknown`（AIH-TASK-032；成员，并入 `usage_pricing_error` 一行） | 存在 `MODEL_UNKNOWN` 的事件：`P2` | `P2`：`2 events MODEL_UNKNOWN, earliest received …`；OK：`no MODEL_UNKNOWN events` |
| `long_prompt_rules`（AIH-TASK-282，设计闸门 #911 v7 §2.4；成员，并入 `usage_pricing_error` 一行） | 对每个有 `ACTIVE` AI 密钥的项目，在当前时刻、以及每条已发布但未生效的规则的生效时刻，分别解析 `claude-haiku-5-5` 与长提示代码 `claude-haiku-5-5:over-100k`（`anthropic` 目录，普通读，不拿规则锁）命中的规则。只有两种正常：两者命中同一条 `MARKUP` 规则；或长提示代码命中为它单独定的模型级规则、级别不比普通代码那条更宽。其他（含任一方没有命中、同一条 `FIXED_RATE`）：`P1`。目录里没有其中一个代码的模型行（`RETIRED` 也算有；只有别名不算）：OK。长提示代码没有模型行、却是此刻有效的别名：每个受检项目都算异常，`P1` | `P1`：`2 projects with a long-prompt rule mismatch`，或 `claude-haiku-5-5:over-100k is an alias; 1 project with a long-prompt rule mismatch`；OK：`0 projects with a long-prompt rule mismatch`，没建的代码在前面写 `<代码> not in catalog; `。只有项目个数，不含租户、项目标识与金额；具体项目用 `python -m app.cli ai-long-prompt-rules` 列出（[runbook](runbook.md)「长提示规则漏配」） |
| `usage_failed`（AIH-TASK-032） | 存在 `FAILED_FINAL` 的事件，或有 `FAILED_RETRYABLE` 的事件已尝试 ≥ 3 次：`P2`；其中有 `FAILED_FINAL` 带 `LEDGER_CONFLICT` 或 `AMOUNT_OUT_OF_RANGE`：`P1` | `1 FAILED_FINAL, 2 FAILED_RETRYABLE with 3+ attempts, earliest received …, codes LEDGER_CONFLICT, LOCK_WAIT_TIMEOUT`；OK：`no failed events` |
| `usage_processing_backlog`（AIH-TASK-032） | 最早的可处理事件（`RECEIVED`，或到期的 `FAILED_RETRYABLE`，且 `occurred_at ≤ now`）等待超过 5 分钟（§119 p99），或存在租约已过期仍未回收的 `PROCESSING`（回收任务本身停了）：`P2`；等待超过 30 分钟，或有 `PROCESSING` 过期超过 10 分钟：`P1`。等待的起点是事件变得可处理的时刻：`RECEIVED` 取接收与发生时刻中较晚的那个，`FAILED_RETRYABLE` 取 `next_attempt_at`。另两段（AIH-TASK-158，设计闸门 #565 v6 §2「告警」）：**缺失对账单**——首个账期（`2026-12`）起、`cutoff(M) + 6 小时 ≤ now < cutoff(M) + 30 小时` 的每个账期，与此刻合格（`PREPAID`、有钱包且钱包早于账期结束）的每个租户，没有对账单的项数大于 0：`P2`；只报这 24 小时，窗口过后回到 OK（永久停出若一直报，这个维度的 Healthchecks 检查会一直 down，遮住之后的 `P1`）。**晚到用量**——`[now − 24 小时, now)` 内入账的预付租户 `AI_USAGE` 账本行（内连接得上事件的），按马来西亚月边界拆成至多两段，每段按该月 `K` 判定：`occurred_at < start(K)` 且不是「`occurred_at ≥ start(K-1)` 且 `created_at < cutoff(K-1)`」的为晚到（宽限日内入账的上月用量不算）；晚到条数占比或金额占比 ≥ 1%：`P2`（用精确比值判定，摘要里舍入后的百分比只用于显示）。第六段（AIH-TASK-250，设计闸门 #755 v1 §2「告警」）：**供应商成本未对账**——判定月 `m` 为 `now` 所在 UTC 月的上一个月，且不早于首个对账月（`FIRST_RECONCILIATION_MONTH`）；只在 `period_end(m) + 9 天 ≤ now < period_end(m) + 12 天`（上月结束后第 9 至 12 天）里判定：`m` 里有范围内（经 AI 模块）已处理事件的供应商没有当前对账记录：`P2`；窗口外恒 OK，只报这 72 小时（持续红会遮住同一检查后来的故障）。处置：到管理端供应商成本页录入上月的 Console 消耗额。级别取六部分中最严重的 | 恰好 `<积压>; <PROCESSING>; <过期租约>; <缺失对账单>; <晚到用量>; <供应商成本>`，只有计数、时刻、账期、百分比，以及第六段的供应商代码与月份，不含租户、金额与公司名。例：`3 due, oldest since 2026-10-01T04:20:00Z; 1 PROCESSING, earliest claimed 2026-10-01T04:29:50Z; 0 lease expired; 0 statements missing; late usage 24h 0/120 rows (0.00%), 0.00% of amount; provider cost reconciled or not due`。供应商成本部分：`provider cost reconciled or not due`，或 `provider cost <code>,<code> not reconciled for <YYYY-MM>`（供应商代码按字母升序，逗号分隔、无空格）。缺失对账单部分：`0 statements missing`，或 `<n> statements missing, earliest period <YYYY-MM>`。晚到用量部分：`late usage 24h <晚到条数>/<总条数> rows (<条数占比>%), <金额占比>% of amount`，百分比 `ROUND_HALF_UP` 到两位小数，分母为 0 时写 `0.00`（`0.995%` 显示为 `1.00%`，级别仍 OK）。空库：`0 due; 0 PROCESSING; 0 lease expired; 0 statements missing; late usage 24h 0/0 rows (0.00%), 0.00% of amount; provider cost reconciled or not due` |
| `wallet_negative_balance`（AIH-TASK-032；并入钱包核对 AIH-TASK-133，设计闸门 #474 v13 §2「告警」；并入支付判据 AIH-TASK-175，设计闸门 #580 v3 §2「告警」；支付判据更新 AIH-TASK-181，设计闸门 #585 v3 §2「告警」；缺收据判据 AIH-TASK-201，设计闸门 #589 v2 §2「告警」；并入订阅判据与核对 AIH-TASK-318，设计闸门 #952 v9 §5「告警」「核对」） | 级别取下列最严重的一条：「待判运行集」里任何一条核对运行的 `wallets_inconsistent > 0`：`P1`；存在余额 < 0 的钱包（§120）：`P2`；没有 `COMPLETED` 的核对运行，或最近一次的 `finished_at` 早于 `now - 30 小时`：`P2`；存在 `run_date` 晚于马来西亚今天、或 `finished_at` 晚于 `now + 10 分钟` 的运行（时钟异常）：`P2`；都不成立：`OK`。**正常行**是 `run_date` 不晚于今天且 `finished_at` 为空或不晚于 `now + 10 分钟` 的运行，其余是时钟异常的行。**最近一次 `COMPLETED`** 是正常行的 `COMPLETED` 里 `id`（插入顺序）最大的一条，不按 `finished_at` 或 `run_date`；只有时钟异常的 `COMPLETED` 行时视为没有。**待判运行集**是它加上 `id` 比它大的全部运行（不论状态、不论正常行还是异常行），没有它时为全部运行：运行中或已放弃的运行记下的不一致同样 P1，P1 持续到出现一次没有不一致的完成运行。`K` 是待判集里除最近一次 `COMPLETED` 以外的运行的 `wallets_inconsistent` 最大值。**支付判据**（窗口一律是 `now − 24 小时 < 时刻 ≤ now`，晚于 now 的不计）：`status = REVIEW_REQUIRED` 的支付（不论进入多久，一直报到结案）：`P1`；`event_type` 为 `charge.dispute.created` 或 `charge.refunded`、`processing_status` 不是 `IGNORED`、`received_at` 在窗口内的支付事件，不含「`charge.refunded` 且关联的支付 `resolution = CLOSED`」（不入账结案后在 Stripe 退款的预期结果）：`P1`；`status = PENDING` 且 `expires_at ≤ now − 3600 秒` 的支付：`P2`；`fingerprint_conflict_at` 在窗口内的支付事件（同一事件 id 收到内容不同的请求体）：`P1`；`BILLING_PAYMENTS_ENABLED` 打开但两个 Stripe 密钥文件有一个读不到或为空、Stripe 密钥前缀不是 `sk_live_` / `sk_test_`、签名密钥前缀不是 `whsec_`、`BILLING_STRIPE_API_BASE_URL` 为空、或 `BILLING_FRONTEND_BASE_URL` 为空：`P1`；`RECEIVED` / `RETRY` / `PROCESSING` 的事件里最早的 `received_at` 距今超过 900 秒（年龄取 `max(0, ⌊now − received_at⌋)` 秒，严格大于）：`P2`；`processed_at` 在窗口内、状态为 `UNMATCHED` 或 `REJECTED` 的事件：`P2`；`status = PAID`、`paid_at ≤ now − 3600 秒` 且没有收据（`payment_receipts` 里没有它的行）的支付：`P2`（正常路径下收据与入账同时提交，这一条只在开具检查持续不过或补发扫描 `receipts-issue-missing` 停摆时触发；处置：看补发扫描的日志 `Receipt back-fill finished` 的计数与 `Receipt not issued; a pre-issue check failed` 的原因码，按 [docs/payment-flow.md](payment-flow.md) 的收据一节与 [runbook](runbook.md) 支付一节第 5 步处理）。争议与退款事件只告警，支付与钱包都不变。**订阅判据**（全部从现有列算出，普通读，不另存「上一轮扫描」的时刻；「超过」都是严格大于）：**核对**只看 `ends_at > now − 35 天` 的账期（结束在最近 35 天内或尚未结束），一条汇总查询算完两条：账期的 `allowance_used` 不等于挂在它上面的用量事件 `allowance_covered_amount` 之和（没有事件时为 0；差 0.00000001 也算），或 `fee > 0` 的账期没有恰好一行 `(SUBSCRIPTION_PERIOD, 账期 public_id)` 的账本、那一行不是 `SUBSCRIPTION_FEE`、金额不是 `−fee` 或租户不同：`P1`（月费为 0 的账期不写账本，不核对）；`ACTIVE`、未取消（`cancel_at_period_end` 为假）、启用（`PREPAID`、账户 `ENABLED`、项目 `ENABLED`）的订阅 `next_charge_at` 早于 `now − 2 小时`，且 `shortfall_sequence` 不是下一期（`last_sequence + 1`；余额不足而没续的已由「钱不够续期」通知客户，不报）：`P2`；`ACTIVE` 的订阅 `current_ends_at` 早于 `now − 10 分钟`（扫描停了，本该续期、转欠费或结束）：`P2`；已公布有额度（`allowance_available` 为真），却没有 `usable_from ≤ now < ends_at` 且已用 < 额度的账期，且最近一期（`sequence = last_sequence`）的 `exhausted_at` 或 `ends_at` 早于 `now − 10 分钟`（扫描停了，没公布「无额度」）：`P2`；`past_due_at` 在 `now − 24 小时 < 时刻 ≤ now` 内（恢复过的已清空，不会误报）：`P2`；`ENDED`、`ended_at` 在同一窗口内且 `ended_at − past_due_at ≥ 30 天`（欠费满 30 天结束；欠费期间被管理员取消的不足 30 天，到期取消的 `past_due_at` 为空，都不计）：`P2` | 恰好 `<负余额部分>; <核对部分>`，只有计数与日期。负余额部分：`no wallet below zero` / `1 wallet below zero` / `<n> wallets below zero`。核对部分：`reconciliation never completed`，或 `reconciliation <run_date> checked <N> inconsistent <M>`（最近一次 `COMPLETED`），过期时末尾加 ` stale`；`K > 0` 时再接 `; later inconsistent <K>`；有时钟异常的行时最后接 `; clock anomaly <行数>`。例：`no wallet below zero; reconciliation 2026-10-28 checked 3 inconsistent 0`；`2 wallets below zero; reconciliation 2026-10-26 checked 3 inconsistent 1 stale`；`no wallet below zero; reconciliation never completed`；`no wallet below zero; reconciliation 2026-10-25 checked 3 inconsistent 0 stale; later inconsistent 1`；`no wallet below zero; reconciliation 2026-10-27 checked 3 inconsistent 0 stale; later inconsistent 1; clock anomaly 1`。支付部分只在 `<a>`、`<b>`、`<d>`、`<e>`、`<f>`、`<g>` 任一大于 0、最老未处理事件超过 900 秒（严格大于）或配置判据触发时追加在最后，逐字为 `; payments: review open <a>, event conflicts 24h <b>, oldest open event <c>s, unmatched or rejected 24h <d>, stale pending <e>, disputes or refunds 24h <f>, receipts missing 1h <g>, config <ok\|missing>`（`<a>` 是未结案的复核数；`<c>` 没有未处理事件时为 0；`<e>` 是过期一小时仍 `PENDING` 的支付数；`<f>` 按上面争议与退款的 `P1` 判据计数，已排除 `IGNORED` 与结案后的退款；`<g>` 是入账一小时后仍没有收据的 `PAID` 支付数）；都不成立时摘要与上面逐字相同。例：`no wallet below zero; reconciliation 2026-10-28 checked 3 inconsistent 0; payments: review open 1, event conflicts 24h 0, oldest open event 0s, unmatched or rejected 24h 0, stale pending 0, disputes or refunds 24h 0, receipts missing 1h 0, config ok`。订阅部分只在任一订阅计数大于 0 时追加在最后（支付部分之后），逐字为 `; subscriptions: allowance mismatch <a>, fee ledger mismatch <b>, renewal overdue 2h <c>, period ended 10m <d>, allowance without period 10m <e>, past due 24h <f>, ended unpaid 24h <g>`（`<a>`、`<b>` 是核对不符的账期数，其余是订阅数），只有数量，不含客户、项目与金额；没有订阅或都不成立时摘要与上面逐字相同。处置见 [runbook](runbook.md)「订阅：续期没跑、扫描停了、额度或月费对不上」。例：`no wallet below zero; reconciliation 2026-10-28 checked 3 inconsistent 0; subscriptions: allowance mismatch 0, fee ledger mismatch 0, renewal overdue 2h 1, period ended 10m 0, allowance without period 10m 0, past due 24h 0, ended unpaid 24h 0` |
| `outbox_backlog`（AIH-TASK-032；并入死信 AIH-TASK-149） | 只看 `domain_outbox` 里**有处理器**的事件类型（`app/tasks/outbox.py` 的 `handled_event_types()`，与周期恢复同一份：邮件类的密码重置、门户邀请、`NOTIFICATION_EMAIL_REQUESTED`（通知邮件，AIH-TASK-152）、`PAYMENT_RECEIPT_EMAIL_REQUESTED`（付款邮件，AIH-TASK-198）与 `PASSWORD_CHANGED_EMAIL_REQUESTED`（改密通知，设计闸门 #751 v3），通知类的 `tenant.billing_status_changed` 与 `tenant.low_balance`）；仍没有处理器的类型（例如 `tenant.account_status_changed`、`tenant.billing_mode_changed`）按设计持久等待，两部分都不计入。两部分：**积压**——存在创建超过 10 分钟（`created_at < now - 10 分钟`）仍 `PENDING` 的行（§120）；**死信**——存在 `FAILED` 且 `processed_at` 晚于 `now - 7 天`（严格大于；`processed_at` 为空的行不计）的行。任一部分成立即 `P2`，都不成立为 OK，不出现 `P1`。7 天窗口与 `usage_event_conflicts` 的窗口做法一致：不需要确认机制，死信过了窗口自动恢复；7 天覆盖周末没人看告警的情况 | 恰好 `<积压部分>; <死信部分>`，只有计数与时刻（UTC），不含租户、`outbox_id`、`aggregate_id`、邮箱或 `event_type`。积压部分：`no handled outbox row pending over 10 minutes` / `1 row pending over 10 minutes, oldest created <时刻>` / `<n> rows pending over 10 minutes, oldest created <时刻>`。死信部分：`no dead letter in 7 days` / `1 dead letter in 7 days, latest <时刻>` / `<n> dead letters in 7 days, latest <时刻>`（`latest` 是其中最晚的 `processed_at`）。例：OK `no handled outbox row pending over 10 minutes; no dead letter in 7 days`；`P2` `no handled outbox row pending over 10 minutes; 2 dead letters in 7 days, latest 2026-10-01T04:00:00Z` |
| `status_webhook`（AIH-TASK-052） | 只统计 `integration_status = ENABLED` 且设了[状态 webhook 地址](#管理端项目集成状态与状态-webhook-地址)的项目（停用或没有地址的项目不推送，一律不计）。三个计数：**`failing`** = 投递落后（`delivered_version` 为空或小于客户的 `status_version`）且连续失败 ≥ 6 次（按默认退避约 15 分钟）的项目数；**`missing secret`** = 没有 `ACTIVE` [签名密钥](#管理端出站-webhook-签名密钥)的项目数（由数据推导，不看错误码）；**`signing error`** = 投递落后且最近一次因 `SECRET_DECRYPT_FAILED`（密钥解不开）或 `ENCRYPTION_NOT_CONFIGURED`（主密钥未配置）未发送的项目数。级别：`signing error > 0` 为 `P1`（加密配置坏了）；否则 `failing > 0` 或 `missing secret > 0` 为 `P2`；否则 OK | `P1` / `P2`：`failing 1, missing secret 0, signing error 2`（三个都是十进制整数，不做单复数变化）；OK：`no status webhook problem` |
| `ai_usage_outbox`（AIH-TASK-066） | 未处理的 `DEAD`（`dead_acked_at` 为空）、`HELD`，或待复核（`review_required_at` 非空且 `reviewed_at` 为空）任一计数 > 0：`P1`；否则最老 `PENDING` / `SENDING` 行的 `created_at` 超过 `BILLING_AI_PENDING_ALERT_SECONDS`（默认 900 秒）：`P2`；否则 OK | `P1` / `P2` / OK：`dead 1, held 0, review required 0, oldest pending 901 seconds` |

---

## 集成：有效 AI 服务状态

`GET /api/v1/integration/effective-status` 使用与用量摄取相同的五个 `X-Acuven-*`
HMAC 请求头；签名覆盖 `GET`、完整路径、时间戳、唯一请求 ID 和空请求体的 SHA-256。
请求体必须为空。成功返回 `data`：

```json
{
  "tenant_id": "租户 public_id",
  "project_id": "项目 public_id",
  "billing_mode": "INTERNAL_METERED_ONLY",
  "billing_status": "SUSPENDED",
  "account_status": "ENABLED",
  "effective_status": "ALLOW_AI",
  "status_version": 1,
  "project_integration_status": "ENABLED",
  "reason_code": null,
  "effective_at": "2026-10-09T10:10:00"
}
```

前七个字段的名字与取值不变（不改成 spec §30 示例里的 `tenant_account_status` 等写法）；后三个是 AIH-TASK-050 加的
（设计闸门 #241 v6 §2「接口」），只增加字段，现有解析不受影响：

| 字段 | 说明 |
| --- | --- |
| `project_integration_status` | 凭据所属项目的集成状态：`ENABLED` / `DISABLED` |
| `reason_code` | `BLOCK_AI` 的原因（见下表）；`ALLOW_AI` 时为 `null`。⚠️ 只给集成方后端，**不得展示给终端用户**（spec §26） |
| `effective_at` | 最近一次状态跃迁的时刻；旧数据没有记录时取客户的创建时刻。格式见[时间](#时间) |

`effective_status` 与 `reason_code` 由同一个函数合成，判定顺序固定，第一条命中即 `BLOCK_AI`：

| 顺序 | 条件 | `reason_code` |
| --- | --- | --- |
| 1 | `account_status = CLOSED` | `ACCOUNT_CLOSED` |
| 2 | `account_status = DISABLED` | `ACCOUNT_DISABLED` |
| 3 | `account_status = PENDING_ACTIVATION` | `ACCOUNT_PENDING_ACTIVATION` |
| 4 | `project_integration_status = DISABLED` | `PROJECT_INTEGRATION_DISABLED` |
| 5 | `billing_mode = PREPAID` 且 `billing_status ≠ ACTIVE`，且本项目没有已公布的订阅额度 | `BALANCE_NOT_POSITIVE` |
| — | 以上都不命中 | `ALLOW_AI`，`reason_code = null` |

管理员动作（1–4）排在余额（5）前面：充值后集成方看到的仍是管理员停用的原因，不会误以为充值能解封。

**订阅额度**（设计闸门 #952 v9 §2.4）：凭据所属项目有未结束的订阅、且已公布为「有额度」时，第 5 条不命中。
所以**有额度时 `billing_status` 可能是 `SUSPENDED`，而 `effective_status` 仍是 `ALLOW_AI`**（`reason_code = null`）：
例如扣完月费钱包归零，额度还没用完。判断 AI 能不能用看 `effective_status`，不要只看 `billing_status`。额度只作用于
第 5 条：账户或项目被停用（1–4）时有额度也是 `BLOCK_AI`。额度的每次「有 ↔ 无」变化都让 `status_version` +1，
状态 webhook 照常推送新版本。响应不增加字段。

身份由签名凭据决定，请求方不可代填租户或项目。内部模式仅豁免余额导致的暂停；管理员禁用
（账户或项目）仍返回 `BLOCK_AI`。本接口也是集成方[周期对账](#对账)用的接口，版本规则与状态 webhook 相同。集成方须验证返回的租户、项目和版本；只有经校验的 `BLOCK_AI` 才拦截新的模型调用，查询失败或应答无法校验时照常放行（不变量 1：中心计费故障不得中断客户 AI 服务），用量仍写入集成方本地 outbox，恢复后补送（[设计](design/INTERNAL-METERED-ONLY-2026-10-08.md)）。

## 集成：用量事件摄取

设计依据：设计闸门 #176（[AIH-TASK-029-usage-ingest.md](design/AIH-TASK-029-usage-ingest.md) v8 第 2 节）；
可选 `feature` 依据设计闸门 #281 `APPROVED: design v23`。
实现在 `app/api/integration_usage.py`、`app/services/usage_ingest.py`（单条处理是 `ingest_one`，批量端点复用它）
与 `app/core/nonce.py`。spec §20、§23、§37。

`POST /api/v1/integration/usage-events` 收一个用量事件。**只接受集成签名认证**（[集成请求签名](#集成请求签名)）：不读
`Authorization`，管理员会话在这里等于没带签名。`202` 的意思是事件已经**持久**落库（状态 `RECEIVED`），不是已经计费：
定价与扣费异步进行（REQ-INGEST-001）。本端点不计费、不入队；一次发多条用[批量端点](#批量摄取)。

### 请求头

[集成请求签名](#集成请求签名)的五个头，另加两条格式规则（不符一律 401）：

| 请求头 | 规则 |
| --- | --- |
| `X-Acuven-Request-Id` | `^[A-Za-z0-9._:-]{1,128}$`。⚠️ **每一次 HTTP 尝试都必须换一个新值，重试也要换**（时间戳本来就每次重新生成）：同一个值第二次出现就是重放，401 |
| `X-Acuven-Key-Version` | 十进制正整数，不补零 |
| `X-Acuven-Api-Key` | 1–64 个 `[A-Za-z0-9_]` 字符（签发的 key 是 `ak_` 加 32 个十六进制字符） |

签名覆盖**原始请求体字节**的 SHA-256：服务端先按原始字节验签、再解析 JSON。请求体发出去之后不要再改写
（重新序列化、加空格都会让签名失效）。

### 防重放

验签**通过之后**，服务端在 Redis 里写 `SET nonce:{api_key}:{X-Acuven-Request-Id} 1 NX PXAT (时间戳 + 300) × 1000`：
键已存在 → 401。时间戳出窗的请求在验签时就被拒，不查 Redis。Redis 不可用（连不上、200 ms 超时、没配置）时
**放行**并在服务端记一条 `WARNING`（`nonce_store_unavailable`）：财务上的安全网是 `event_id` 的全局唯一约束，
被重放的请求最多得到一次「合法重复」。

### 请求体

JSON 对象，**不接受未声明的字段**（422）。类型是严格的：JSON 的 `true` 不是整数，`1.0` 不是整数，数字不是字符串。
客户计算的费用、成本以及任何 prompt / 回复内容都不是字段，出现即 422（spec §11）。

| 字段 | 必填 | 规则 |
| --- | --- | --- |
| `schema_version` | 是 | 只接受 `"1.0"`；别的字符串 422 `UNSUPPORTED_SCHEMA_VERSION`，不是字符串 422 `VALIDATION_ERROR` |
| `event_id` | 是 | **UUIDv7 或 ULID 的规范写法**：UUIDv7 = 小写带连字符的 36 字符，`^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`；ULID = 26 个大写 Crockford base32 字符，`^[0-7][0-9A-HJKMNP-TV-Z]{25}$`。大写的 UUID、小写的 ULID、别的版本的 UUID 都是 422。全局唯一，按字节比较 |
| `request_id` | 是 | AI 调用的 id，`^[A-Za-z0-9._:-]{1,128}$` |
| `conversation_id` | 否 | 同上；可为 `null`。⚠️ **不得放电话号码、邮箱等可识别个人的值**，用 `conv_` 加 uuid 一类的假名 id（例如 `conv_<uuid>`；[data-governance.md](data-governance.md) §10 K23）：这一列 `PROCESSED` 之后不可改，误放的个人数据无法清除或匿名化。格式校验不变，服务端不检查内容 |
| `tenant_id` / `project_id` | 否 | 只作诊断：给出时必须等于凭据所属客户 / 项目的 `public_id`，否则 403。最长 64 个字符（更长 422） |
| `provider` | 是 | `^[a-z0-9][a-z0-9_-]{0,63}$` |
| `model` | 是 | `^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$`。目录里没有的模型照收，由计费侧标 `MODEL_UNKNOWN` |
| `feature` | 否 | 可选功能标签；`null` 等同不带。`^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$` 且最长 64 字符，例如 `crm.contact_summary`。只用于统计，不参与计价 |
| `usage_type` | 是 | 必须是某个计量类型的 `code`（[AI 目录](#ai-目录计量类型供应商模型与别名)，停用的照收）。不在目录里：409 `UNKNOWN_USAGE_TYPE`，`retryable = true` |
| `input_tokens` / `output_tokens` / `cache_creation_input_tokens` / `cache_read_input_tokens` | 按形态 | `LLM_TOKEN_FIELDS` 类型：四个都必填，JSON 整数，0 ≤ n ≤ 10^12；`QUANTITY` 类型：一个都不许出现（`null` 也不行） |
| `quantity` | 按形态 | `QUANTITY` 类型：必填，JSON **字符串**，`^[0-9]{1,12}(\.[0-9]{1,8})?$`；类型的数量是整数（`INTEGER`）时不许有小数部分（`"3.0"` 也拒绝）。`LLM_TOKEN_FIELDS` 类型：不许出现 |
| `unit` | 按形态 | `QUANTITY` 类型：必填，必须**逐字等于**该类型的 `unit`（区分大小写）。`LLM_TOKEN_FIELDS` 类型：不许出现 |
| `occurred_at` | 是 | RFC 3339，必须带时区（`Z` 或 `±hh:mm`），最多 6 位小数秒，换算成 UTC。晚于服务端当前时刻**超过** 300 秒：422 `OCCURRED_AT_IN_FUTURE`；没有过去的下限 |

**校验顺序**（决定一个请求报哪个码）：① 请求体大小 → ② 请求头、凭据与签名 → ③ nonce → ④ JSON 语法、顶层结构、
字段名与各字段的类型和格式 → ⑤ `schema_version` → ⑥ 查 `usage_type`（不在目录里即 409，不再往下）→ ⑦ 按该类型的
形态校验字段组、`unit`、整数数量 → ⑧ `occurred_at` 的未来上界 → ⑨ `tenant_id` / `project_id` 比对。未知的
`usage_type` 因此永远报 `UNKNOWN_USAGE_TYPE`，不会先因为字段组被判成 `VALIDATION_ERROR`。

### 响应

| 情形 | HTTP | `data` |
| --- | --- | --- |
| 新事件，已持久接收 | 202 | `{"event_id", "status": "accepted", "processing_status": "RECEIVED"}` |
| 同一事件再发，尚未处理完 | 200 | `{"event_id", "status": "already_received", "processing_status": <当前状态>}` |
| 同一事件再发，已处理 | 200 | `{"event_id", "status": "already_processed", "processing_status": "PROCESSED"}` |

「同一事件」= 同一个 `event_id`，归属（客户、项目、`api_key`）相同，指纹也相同。指纹按规范化之后的内容算：
`"37.42"` 与 `"37.420"`、`…Z` 与等价的 `+08:00` 写法是同一个事件；`tenant_id` / `project_id` 不参与。同一个
`api_key` 的新 `key_version`（轮换重叠期内）重发同一事件是合法重复，不是冲突。成功响应不带 `retryable`。规范对象只在事件带非空
`feature` 时加入该键，因此不带或 `feature: null` 的历史指纹保持不变；同一 `event_id` 的 `feature` 有无或值不同会造成
`IDEMPOTENCY_CONFLICT`。

### 错误与 `retryable`

集成端点的**每一个**错误响应都在信封顶层多带一个布尔 `retryable`（包括框架自己的 404 / 405 / 422 与意外的 500）。
**集成方只看 `retryable` 决定是否重试，不按 HTTP 状态码推断**：同一个 409 里既有该重试的、也有不该重试的。
唯一的例外是 401 `INTEGRATION_AUTH_FAILED`：`retryable` 仍为 `false`，表示同一份签名请求原样重发不会成功，但重新签名后可能成功，
客户端按下表固定每 60 秒重签重发、不进死信。
这是对[信封](#信封spec-107)的只增扩展，只用在 `/api/v1/integration/` 下，别的接口不变。

```json
{
  "success": false,
  "data": null,
  "error": { "code": "UNKNOWN_USAGE_TYPE", "message": "usage_type is not a known meter type." },
  "retryable": true,
  "request_id": "7d3c0b8e-..."
}
```

| HTTP | `error.code` | 什么时候 | `retryable` | 客户端该做什么 |
| --- | --- | --- | --- | --- |
| 401 | `INTEGRATION_AUTH_FAILED` | 请求头缺失或格式不对、凭据不存在 / 已吊销 / 已过期、签名错、时间戳出窗、Request-Id 重放 —— **一律同一个码**，原因只进服务端日志 | `false` | 不进死信，保持待发，固定每 60 秒按当前配置重新签名重发并告警（P1）；修好凭据、主机时钟或 Request-Id 生成后积压自动送达，不需要人工重投（同 [Billing Client 第 7 节「401 的固定 60 秒重试」](../integration-client/README.md#7-健康检查与告警)） |
| 403 | `CREDENTIAL_SCOPE_MISMATCH` | 载荷里的 `tenant_id` / `project_id` 不是凭据所属的（服务端另写一条审计） | `false` | 死信并告警 |
| 409 | `IDEMPOTENCY_CONFLICT` | 同一 `event_id`、归属或指纹不同。原事件不变；响应不透露原事件的任何信息 | `false` | 死信并告警 |
| 409 | `UNKNOWN_USAGE_TYPE` | `usage_type` 不在目录里 | `true` | 保留事件，退避重试；管理员建好类型后自然成功 |
| 413 | `PAYLOAD_TOO_LARGE` | 请求体超过 16 KiB（应用）或 1 MiB（nginx，见下）；批量端点见[批量摄取](#批量摄取) | `false` | 死信并告警 |
| 422 | `VALIDATION_ERROR` / `UNSUPPORTED_SCHEMA_VERSION` / `OCCURRED_AT_IN_FUTURE` | 见上表。`message` 只列字段名，不回显值 | `false` | 死信并告警 |
| 500 | `INTERNAL_ERROR` | 意外错误（含提交失败）；事件没有落库 | `true` | 退避重试 |
| 503 | `SERVICE_UNAVAILABLE` | 数据库不可用或未配置（主密钥未配置同样） | `true` | 退避重试 |

框架自己的 404 / 405（`HTTP_ERROR`）同样带 `retryable`：4xx 为 `false`。

**超大请求在 nginx 就被拒**：`/api/v1/integration/` 前缀的上限是 1 MiB，超过时 nginx 直接返回 413，正文是同一个
信封（`PAYLOAD_TOO_LARGE`、`retryable: false`），其中 **`request_id` 为 `null`** —— 请求没有到达应用，没有应用侧的
请求 id。1 MiB 以内、超过 16 KiB 的由应用返回同一个码，`request_id` 照常有值。

### 写了什么

- 新事件：一行 `usage_events`（`RECEIVED`），归属（客户、项目、凭据行）**只来自凭据**，载荷里的诊断 id 从不写入。
- 冲突：一行 `usage_event_conflicts`（同一 `event_id` + 请求方 `api_key` + 指纹只记一次）与一条审计
  `USAGE_EVENT_IDEMPOTENCY_CONFLICT`（`entity_type = usage_event`，`entity_id` = 原事件的 `public_id`；
  `after_state` 只有 `event_id`、请求方的 `api_key` 与 `key_version`、不符类型）。原事件一个字节都不改。
- 归属不符：只写一条审计 `USAGE_EVENT_SCOPE_MISMATCH`（`entity_type = integration_credential`，`entity_id` =
  `api_key`；`after_state` 只有 `key_version`、`event_id`、载荷给的两个 id 与凭据实际的两个 `public_id`），
  在独立事务里提交。
- 成功（202 / 200）之后，凭据的 `last_used_at` 在独立短事务里节流更新：每个凭据版本每 60 秒至多写一次。

### 批量摄取

设计依据：设计闸门 #180（[AIH-TASK-030-usage-ingest-batch.md](design/AIH-TASK-030-usage-ingest-batch.md) v3 第 2 节）。
spec §38、§39。

`POST /api/v1/integration/usage-events/batch` 一次收多条用量事件。请求层与单条端点相同、**整批只做一次**：
同样的五个签名头，签名覆盖**整个批的原始请求体字节**，整批一个 `X-Acuven-Request-Id`（同一个值再发一次是重放，401）。
之后按数组顺序逐条处理，每一条走的就是单条端点的那一套处理（校验顺序 ④–⑨、指纹、合法重复与冲突），
**结果与把它单独发给单条端点完全相同**（状态、`error_code`、`retryable`、写库效果）。

请求体：

```json
{"events": [ {…单条端点的事件对象…}, {…} ]}
```

- 顶层只有 `events` 一个字段（多了 422），`events` 是**非空**数组。
- 每个元素就是单条端点的请求体（字段规则见本节上面单条端点的「请求体」）。一个元素不合法只让**那一条** `rejected`，
  不让整批 422。
- 批内同一个 `event_id` 出现两次**不会预先去重**：按顺序处理，内容相同的第二条得 `already_received`，内容不同的
  得 `IDEMPOTENCY_CONFLICT`（与先后单独发两次相同）。
- 整批共用一个服务端时刻：签名时间窗、`occurred_at` 的 300 秒未来上界与每条的 `received_at` 口径一致。

上限：

| 上限 | 默认值 | 配置项 | 超出时 |
| --- | --- | --- | --- |
| 条数 | 100（spec §39） | `BILLING_INGEST_BATCH_MAX` | 整批 422 `BATCH_TOO_LARGE`，`retryable = false`，不写任何事件；拆小后重发 |
| 请求体 | 1 MiB（1048576 字节） | `BILLING_INGEST_BATCH_MAX_BYTES` | 整批 413 `PAYLOAD_TOO_LARGE`，`retryable = false`；拆小后重发 |
| 单个元素 | 16 KiB | 不可配（与单条端点相同） | 该条 `rejected` / `PAYLOAD_TOO_LARGE` / `retryable = false`，按元素**紧凑重新序列化**（无空白、UTF-8）后的长度判，其他条照常 |

请求体上限与 nginx 集成前缀块的 `client_max_body_size 1m` 相同，两层给的是同一个信封：nginx 拒的 `request_id` 为
`null`，应用拒的照常有值。两个配置项都必须是正数（请求体上限不小于 16 KiB），否则进程起不来。

**批层面的失败整体拒绝、不写任何事件**，是带 `retryable` 的错误信封（同[错误与 `retryable`](#错误与-retryable)）：

| HTTP | `error.code` | 什么时候 | `retryable` |
| --- | --- | --- | --- |
| 401 | `INTEGRATION_AUTH_FAILED` | 与单条端点相同（含整批的 Request-Id 重放） | `false` |
| 413 | `PAYLOAD_TOO_LARGE` | 请求体超过 `BILLING_INGEST_BATCH_MAX_BYTES` | `false` |
| 422 | `VALIDATION_ERROR` | 不是 JSON 对象、缺 `events`、多了顶层字段、`events` 不是数组或为空 | `false` |
| 422 | `BATCH_TOO_LARGE` | 条数超过 `BILLING_INGEST_BATCH_MAX` | `false` |
| 500 | `INTERNAL_ERROR` | 不属于单条错误表的意外错误；之前已提交的条保留，重发整批是安全的 | `true` |
| 503 | `SERVICE_UNAVAILABLE` | 认证时数据库不可用或未配置 | `true` |

否则一律 **200**，`data` 是汇总与按请求顺序排列的逐条结果：

```json
{
  "success": true,
  "data": {
    "accepted": 1,
    "duplicates": 1,
    "rejected": 1,
    "results": [
      {"index": 0, "event_id": "00000000-0000-7000-8000-000000000001", "status": "accepted", "processing_status": "RECEIVED", "error_code": null, "retryable": false},
      {"index": 1, "event_id": "00000000-0000-7000-8000-000000000002", "status": "already_received", "processing_status": "RECEIVED", "error_code": null, "retryable": false},
      {"index": 2, "event_id": "00000000-0000-7000-8000-000000000003", "status": "rejected", "processing_status": null, "error_code": "IDEMPOTENCY_CONFLICT", "retryable": false}
    ]
  },
  "error": null,
  "request_id": "7d3c0b8e-..."
}
```

| 字段 | 含义 |
| --- | --- |
| `accepted` / `duplicates` / `rejected` | 三者之和等于条数；`duplicates` 数 `already_received` 与 `already_processed` 两种 |
| `results[].index` | 该条在 `events` 里的位置（从 0 起） |
| `results[].event_id` | 该元素里的 `event_id` 字符串，原样返回（格式不合法的也照样返回）；元素不是对象、缺这个字段或它不是字符串时为 `null`，按 `index` 对应 |
| `results[].status` | `accepted`（新接收，行已提交）/ `already_received` / `already_processed`（合法重复，同单条端点）/ `rejected`（其余一切，包括可重试的） |
| `results[].processing_status` | 成功的条是事件的当前状态（同单条端点）；`rejected` 为 `null` |
| `results[].error_code` | `rejected` 的条是单条端点[错误表](#错误与-retryable)里的码（`VALIDATION_ERROR`、`UNSUPPORTED_SCHEMA_VERSION`、`OCCURRED_AT_IN_FUTURE`、`UNKNOWN_USAGE_TYPE`、`CREDENTIAL_SCOPE_MISMATCH`、`IDEMPOTENCY_CONFLICT`、`PAYLOAD_TOO_LARGE`、`SERVICE_UNAVAILABLE`）；成功为 `null` |
| `results[].retryable` | 取该码在单条端点错误表里的固定值（例如 `UNKNOWN_USAGE_TYPE` 与 `SERVICE_UNAVAILABLE` 为 `true`，`IDEMPOTENCY_CONFLICT` 为 `false`）；成功的条为 `false`（不需要重试） |

⚠️ **200 不代表每条都成功**：集成方只按每条的 `retryable` 决定该条是否重投（与单条端点同一规则），只重投需要的条。
冲突条不回显原事件的任何信息。

处理与写库：

- 每条**各自一个事务**，批本身没有外层事务：一条失败不回滚其他条，每条的「已接收」只在它自己的行提交之后成立。
- 处理某条时数据库不可用：该条 `SERVICE_UNAVAILABLE` / `retryable = true`，**后面的条照常尝试**（各自重连）；
  已提交的条不受影响。
- 写的东西与单条端点逐条相同（事件行、冲突行与审计、归属不符的审计）。
- 响应之后，凭据的 `last_used_at` 按单条端点的节流规则更新一次（批被处理即算一次使用，哪怕每条都 `rejected`）。
- 服务端日志只记条数与汇总（`Usage event batch processed`），不记请求体。
- 重发整批（新签名、新 Request-Id）是安全的：已接收的条得到 `already_received`。
