# 数据库表结构

> spec §136 要求维护的文档之一，Phase 1 起按表逐步补。
> 本文件记**已裁决的表结构**与裁决理由；字段语义以 spec 为准（§74–§79），冲突时以 spec 为准并走勘误。
> 最后更新：2026-12-30

---

## 通用约定

沿用 `app/models/auth.py` 已有的写法，新表不另立：

- **主键 / 外键**：`BigInteger().with_variant(Integer, "sqlite")`。生产 MySQL 是 `BIGINT`；
  单元测试跑内存 SQLite，只有 `INTEGER PRIMARY KEY` 会自增
- **时间戳**：`DATETIME`，存不带时区的 UTC（spec §109），由调用方传入
- **对外标识 `public_id`**：`CHAR(36)`、唯一，值为 `uuid4` 字符串。内部自增 `id` 不出库；
  对外（URL、API、页面）只用 `public_id`，满足 spec §115「猜不到别人的 tenant ID」。
  用 `uuid4` 而不是 uuidv7：Python 3.12 标准库没有 uuid7，这两张表行数小，用不上时间有序带来的索引局部性
- **金额**：一律 `DECIMAL(20,8)`（`Money`，`app/models/base.py`；spec §80），永远不用浮点。
  金额列：`tenants.low_balance_threshold`、`wallets.balance`、`wallet_transactions` 的
  `amount` / `balance_before` / `balance_after`；`provider_price_components` 的 `rate_amount`（原币种单价）与
  `unit_quantity`（多少个计量单位）同一精度；`payments` 的 `expected_amount`、`wallet_credit_amount`、`tax_amount`、
  `confirmed_amount`、`gateway_fee` 也是，`payment_receipts.amount` 也是，`provider_cost_reconciliations` 的 `source_total`、
  `reconciled_cost_myr`、`estimated_source_cost`、`estimated_cost_myr` 也是，`usage_rebills` 的三个合计与 `usage_rebill_lines`
  的三个计费额与 `corrected_estimated_provider_cost_myr` 也是，`project_subscriptions` 的 `monthly_fee`、`allowance_amount` 与
  `subscription_periods` 的 `fee`、`allowance_granted`、`allowance_used` 也是。汇率不是金额：`fx_rate_versions.rate` 是 `DECIMAL(24,10)`（设计闸门
  #183 §2），`provider_cost_reconciliations.fx_rate_applied` 同精度，同样不用浮点
- **枚举列**：非原生 enum，`VARCHAR` 宽度写死（理由见 `app/models/auth.py` 的 `_ENUM_LENGTH`）

---

## `tenants`（spec §75）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `public_id` | CHAR(36) | 非空，唯一 |
| `company_name` | VARCHAR(255) | 非空 |
| `contact_name` | VARCHAR(255) | 可空 |
| `email` | VARCHAR(320) | 非空，**不唯一**（联系邮箱不是登录账号；同一联系人可对应多家公司） |
| `phone` | VARCHAR(32) | 可空 |
| `billing_status` | VARCHAR(64) | 非空，默认 `SUSPENDED`，`CHECK IN ('ACTIVE','SUSPENDED')`（AIH-TASK-005） |
| `billing_mode` | VARCHAR(32) | 非空，默认 `PREPAID`；仅受控初始化可改为 `INTERNAL_METERED_ONLY`（迁移 0019） |
| `account_status` | VARCHAR(32) | 非空，服务端默认 `'ENABLED'`，`ck_tenants_account_status`：`CHECK IN ('PENDING_ACTIVATION','ENABLED','DISABLED','CLOSED')`；无索引（AIH-TASK-020，迁移 `0009_tenant_account_status`） |
| `status_version` | BIGINT | 非空，默认 0，`CHECK >= 0`；只增不减，各状态维度共用；唯一入口 `bump_status_version`（AIH-TASK-005 / 020 / 048） |
| `status_changed_at` | DATETIME | 可空；最近一次状态跃迁的时刻（整秒 UTC）。迁移前的旧行为空，读取时回退到 `created_at`（AIH-TASK-047，迁移 `0020_status_sync`） |
| `low_balance_threshold` | DECIMAL(20,8) | 可空，`CHECK >= 0`；NULL 表示不发低余额事件（AIH-TASK-005） |
| `created_at` | DATETIME | 非空 |
| `updated_at` | DATETIME | 非空 |

`contact_name` / `email` / `phone` 是个人数据（`REQ-PRIV-001`）：不进日志、不进异常消息。

`status_changed_at` 由 `bump_status_version` 在每次跃迁时写入（AIH-TASK-048）；在那之前没有跃迁过的行仍为空。

**`status_version` 的唯一入口**（设计闸门 #241 v6 §2「`status_version` 递增点收拢」，AIH-TASK-048）：
`app/repositories/tenancy.py` 的 `bump_status_version(session, tenant, now, *, make_event)`。没有别的代码给
它赋值（`tests/backend/test_status_version.py` 扫描 `app/` 源码守着这一条），也没有「只加版本、不写事件」的
入口：`make_event` 必填。一次调用在调用方的事务里做完四件事：

1. `status_version` +1；
2. `status_changed_at = now`；
3. 调用 `make_event(tenant)`（此时已是新版本），把返回的领域 outbox 事件加进同一个 session；
4. 作废该租户投递行的退避：经 `ix_projects_tenant_id` 取该租户的项目 id（一致性读，不加锁；没有项目就跳过），
   再 `UPDATE project_status_deliveries SET next_attempt_at = now WHERE project_id IN (…) AND next_attempt_at > now`。
   每个项目恰好一行投递行，按主键命中已有记录：只加记录锁，不加间隙锁，不碰别的租户的行。

调用方只有五处，各写一种领域事件，状态、版本、`status_changed_at`、审计与事件同一事务提交（INV-13）：

| 调用方 | 事件类型 | 加锁顺序 |
| --- | --- | --- |
| `app/repositories/wallet.py` `_apply_billing_status`（余额跃迁） | `tenant.billing_status_changed` | 钱包 → 租户 → 投递行 |
| `app/services/account_status.py` `_record_transition`（账户状态跃迁；AIH-TASK-212 从 `_apply` 原样抽出）：管理员启停经 `_apply` 调它；关户经 `app/services/account_closure.py` `close_account` 调它 | `tenant.account_status_changed` | 启停：租户 → 投递行；关户：钱包 → 租户 → 投递行 |
| `app/services/internal_billing.py` `enable_internal_metering`（设为内部计量） | `tenant.billing_mode_changed` | 钱包 → 租户 → 投递行 |
| `app/services/project_integration.py` `_apply`（项目集成状态跃迁，AIH-TASK-049） | `project.integration_status_changed`（聚合是项目 public_id） | 租户 → 项目 → 投递行 |
| `app/services/subscriptions.py` `publish_allowance`（订阅额度的公布值「有 ↔ 无」变化，设计闸门 #952 v9 §2.4，AIH-TASK-313）：开通经 `charge_period` 调它，续期、恢复与扫描（AIH-TASK-316）同样经它；值没变时不调用 `bump_status_version` | `tenant.subscription_changed`（聚合是租户 public_id；同一事务另写一行 `subscription_allowance_changes`，`status_version` 为推进之后的值） | 开通：钱包 → 租户 → 项目（`FOR SHARE`）→ 投递行；扫描：订阅 → 钱包 → 账期 → 租户 → 项目 → 投递行 |

开通时公布「有额度」**先于**经 `post_transaction` 扣月费：月费扣到余额为 0 时，同一事务里的
`tenant.billing_status_changed` 版本一定大于 `tenant.subscription_changed` 的版本（设计 §4「并发与幂等」）。

`tenant.subscription_changed` 另有两个不经 `bump_status_version` 的写入方，两个公布值键（`allowance_available`、
`status_version`）为空：用量计费的 `ALLOWANCE_WARNING`（AIH-TASK-312），以及管理员取消欠费订阅时的
`SUBSCRIPTION_ENDED`（`cancel_subscription`，AIH-TASK-314：欠费的订阅本来就没有额度，公布值不变、版本不推进）。

⚠️ **只在已持有租户行锁（`SELECT … FOR UPDATE`）的事务里调用**：锁内读到的版本 +1 才不会重复，各维度的
跃迁交错时版本号严格递增。没有任何路径先锁投递行、再锁租户或钱包，所以不会成环。事件 payload 里的
`effective_status` 一律由 `app/models/tenancy.py` 的 `compose_effective_status` 合成（租户级事件的项目
维度按 `ENABLED`）。

⚠️ **以后新增的调用方必须在租户行锁内拒绝 `CLOSED`**（设计闸门 #707 v4 §2「关户时刻为什么可以取 `status_changed_at`」，
AIH-TASK-215）：关户时刻就取 `status_changed_at`（没有单独的 `closed_at` 列），月度对账单的出单资格依赖它在 `CLOSED` 之后不再变化。
上表四个调用方在 `CLOSED` 之后都不会再执行：账户状态（通用接口的跃迁表里 `CLOSED` 没有出口；关户对已 `CLOSED` 的租户什么都不写）、
计费状态（只在 `post_transaction` 里，对 `CLOSED` 在跃迁之前就拒绝，AIH-TASK-209）、内部计量开通（对 `CLOSED` 409，AIH-TASK-210）、
项目集成状态（对 `CLOSED` 409）、订阅额度的公布（`publish_allowance` 在租户行锁内、写任何东西之前对 `CLOSED` 抛
`ACCOUNT_CLOSED`；开通在判定可收费时已先拒绝，AIH-TASK-313）。`tests/backend/test_status_version.py` 钉住这五条在 `CLOSED`
租户上不改 `status_version` 与 `status_changed_at`（AIH-TASK-211、313）；新增调用方时同样补测试。

**计费状态由余额驱动**（spec §7 第 8–10 条、§24；设计闸门 #88）：余额 > 0 为 `ACTIVE`，≤ 0 为
`SUSPENDED`，**正好为 0 也是暂停**。新租户余额为 0，所以默认 `SUSPENDED`。`billing_status` 只经
`app/repositories/wallet.py` 的 `post_transaction` 改变，与账本行同一事务提交；只有真正跃迁时才经
`bump_status_version` 给 `status_version` +1。设置 `low_balance_threshold` 的管理入口（spec §56）是
`PUT /api/v1/admin/customers/{customer_id}/low-balance-threshold`（AIH-TASK-109，设计闸门 #433 v2），见
[api.md「管理端低余额阈值」](api.md#管理端低余额阈值)；它只写这一列与 `updated_at`，不动余额与 `status_version`。
「大于 0、最多 2 位小数」只在接口层校验，库约束仍是 `NULL` 或 `>= 0`。

**账户状态由管理员控制**（spec §24、§56；设计闸门 #136 v2，AIH-TASK-020）：与计费状态互相独立，共用
`status_version`。只经 `app/services/account_status.py` 的 `_record_transition` 写入（启停经 `_apply`，关户见下）：启停在租户行锁
（`SELECT … FOR UPDATE`，不锁钱包）内改状态、经 `bump_status_version` 给版本 +1 并写 `tenant.account_status_changed` outbox 事件、改 `updated_at`，
与一条 `TENANT_ACCOUNT_STATUS_CHANGED` 审计同一事务提交。计费跃迁同样在租户行锁内 +1，所以两维交错时版本号
严格递增、不重复。新租户与迁移前已有的租户都是 `ENABLED`（服务端默认值回填）。账户状态接口只产生
`ENABLED` / `DISABLED`；`PENDING_ACTIVATION` 没有产生路径（V1 没有自助注册）。跃迁表见 [api.md](api.md) 的「管理端账户状态」。

**`CLOSED` 已实现**（设计闸门 #707 v4，AIH-TASK-209..214）：只由关户接口 `POST /api/v1/admin/customers/{customer_id}/close`
（`app/services/account_closure.py` `close_account`）从 `DISABLED` 产生，是终态，没有任何路径离开它。前置条件是钱包余额恰好为 0，且没有
未结的用量事件、AI 模块 outbox 行、支付与网关事件；在「钱包 → 租户」两把行锁内判定并写入（与 `post_transaction` 同序），状态、版本、
`status_changed_at`、outbox 与审计同一事务提交。关户时刻即 `status_changed_at`，没有加列（迁移 0009 起列与 CHECK 已允许 `CLOSED`）。
操作步骤见 [runbook.md「关户」](runbook.md#关户)。

各账户状态下功能的行为（AIH-TASK-020 设计 §2 末尾「对以后功能的契约」，Kelvin 2026-09-28 确认，同一份记在
[TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-020 一节；`CLOSED` 列按 AIH-TASK-209..213 已实现的规则）：

| 功能 | `PENDING_ACTIVATION` | `ENABLED` | `DISABLED` | `CLOSED`（AIH-TASK-209..213 已实现） |
| --- | --- | --- | --- | --- |
| 新的 AI 调用（有效状态） | 阻断 | 看计费与集成状态 | 阻断 | 阻断（`BLOCK_AI` / `ACCOUNT_CLOSED`） |
| 用量事件摄取与扣费（Phase 2） | 照常 | 照常 | **照常**（§112.1：在途的合法事件要处理完） | 照常落库；计费不入账，事件 `FAILED_FINAL` / `ACCOUNT_CLOSED`，进人工复核 |
| 新入账（任何类型） | 照常 | 照常 | 照常 | `post_transaction` 在租户行锁内拒绝（`TenantClosed`，不写任何行） |
| 新充值（Phase 4） | 允许 | 允许 | **拒绝**（§112.1 第 1 步） | 拒绝；迟到到账进 `REVIEW_REQUIRED` / `TENANT_CLOSED`，不入账 |
| 管理员调账 | 允许 | 允许 | 允许（关户前清偿 / 退款要用） | 409 `ACCOUNT_CLOSED` |
| 建项目、建凭据、轮换凭据 | 允许 | 允许 | 允许 | 409 `ACCOUNT_CLOSED`（吊销凭据、查看、编辑客户仍允许） |
| 签发 AI 客户端密钥、签发与启用 webhook 签名密钥、开通内部计量、设置或清除低余额阈值 | 允许 | 允许 | 允许 | 409 `ACCOUNT_CLOSED`（吊销 AI 客户端密钥、退役签名密钥仍允许） |
| 月度对账单 | 照常 | 照常 | 照常 | 只出到关户当月（含无发生额的一份），之后的账期不生成、不算缺失 |
| 客户门户登录（Phase 4） | 由 Phase 4 定 | 允许 | 只读（看账单与收据） | 只读 |

## `projects`（spec §76，UI 字段见 §57）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `public_id` | CHAR(36) | 非空，唯一 |
| `tenant_id` | BIGINT | 非空，外键 → `tenants.id`，`ON DELETE RESTRICT`，有索引 |
| `name` | VARCHAR(255) | 非空 |
| `description` | VARCHAR(1000) | 可空 |
| `integration_status` | VARCHAR(16) | 非空，服务端默认 `'ENABLED'`，`ck_projects_integration_status`：`CHECK IN ('ENABLED','DISABLED')`；已有项目回填 `ENABLED`（AIH-TASK-047，迁移 `0020_status_sync`） |
| `status_webhook_url` | VARCHAR(2048) | 可空；出站状态 webhook 的地址，已有项目为空（AIH-TASK-047，迁移 0020） |
| `created_at` | DATETIME | 非空 |
| `updated_at` | DATETIME | 非空 |

`integration_status` 与 `status_webhook_url` 依据设计闸门 #241 v6（[PHASE-3-status-sync.md](design/PHASE-3-status-sync.md)）
§2「数据库」。项目集成状态的跃迁、地址的规范化与设置归 AIH-TASK-049；有效状态由 `app/models/tenancy.py` 的
`compose_effective_status` 合成（AIH-TASK-048），`integration_status` 是它的第四个维度。
⚠️ `status_webhook_url` 的路径里可能带集成方的令牌：不进日志、异常消息与审计（审计只记主机名，设计 §6）。

按项目的读取**一律带 `tenant_id`**：给定 `(tenant_id, public_id)` 查不到就是查不到，
不区分「不存在」与「属于别的租户」（spec §97、§115）。

另有 `UNIQUE (id, tenant_id)`（`uq_projects_id_tenant`，迁移 0007，AIH-TASK-012）：`id` 本来就唯一，这个约束
只为让 `integration_credentials` 的复合外键 `(project_id, tenant_id)` 成立。

### 裁决：§57 与 §76 的不一致（Kelvin，2026-09-19）

spec §57 的项目字段写 `project_id` 与 `description`，§76 的表写 `id` + `public_id`、没有 `description`。

- **§57 的 `project_id` 就是 §76 的 `public_id`**：界面上标作 Project ID 显示的是 `public_id`，内部 `id` 不出库
- **加 `description`，可空**：§57 的管理端要用它。§74 写明表定义是「最低要求」，多一列不与 spec 冲突，**不需要勘误**

---

## `wallets`（spec §77；AIH-TASK-005，迁移 `0006_wallets_ledger`）

设计依据：[design/AIH-TASK-005-wallet-ledger.md](design/AIH-TASK-005-wallet-ledger.md)（设计闸门 #88 v6）。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `tenant_id` | BIGINT | 非空，外键 → `tenants.id` `ON DELETE RESTRICT`，**唯一**（一租户一钱包） |
| `currency` | CHAR(3) | 非空，`CHECK (currency = 'MYR')`（spec §5） |
| `balance` | DECIMAL(20,8) | 非空，默认 0，**允许为负**（spec §7 第 7–8 条） |
| `version` | BIGINT | 非空，默认 0；等于最后一行账本的 `wallet_sequence` |
| `created_at` / `updated_at` | DATETIME | 非空 |

另有 `UNIQUE (id, tenant_id)`，供账本的复合外键引用。`tenants.currency` 不建：币种由这里承载。

## `wallet_transactions`（spec §78；AIH-TASK-005）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `public_id` | CHAR(36) | 非空，唯一，uuid4 |
| `wallet_id` / `tenant_id` | BIGINT | 非空；`(wallet_id, tenant_id)` 复合外键 → `wallets(id, tenant_id)` `ON DELETE RESTRICT` |
| `wallet_sequence` | BIGINT | 非空，`UNIQUE (wallet_id, wallet_sequence)`，从 1 连续递增（spec 之外新增的一列，理由见设计 §9） |
| `transaction_type` | VARCHAR(64) | 非空，spec §8 的 9 种之一 |
| `amount` | DECIMAL(20,8) | 非空，有符号：贷方为正、借方为负 |
| `balance_before` / `balance_after` | DECIMAL(20,8) | 非空，`CHECK (balance_after = balance_before + amount)` |
| `reference_type` | VARCHAR(32) | 非空，`USAGE_EVENT` / `PAYMENT` / `ADMIN_ADJUSTMENT` / `REBILL` / `SYSTEM` |
| `reference_id` | VARCHAR(64) `utf8mb4_0900_bin` | 非空，`UNIQUE (reference_type, reference_id)`：每个财务来源至多一次效果。按字节比较：只差大小写或尾部空格的两个来源不是同一个 |
| `description` | VARCHAR(255) | 可空；调账与系统更正时就是 spec §60 的原因 |
| `metadata_json` | JSON | 可空；成本、毛利与对话内容类的键由 repository 拒绝 |
| `created_by` | BIGINT | 可空，外键 → `users.id` `ON DELETE RESTRICT`；NULL 表示系统 |
| `created_at` | DATETIME | 非空 |

索引（都非唯一）：

- `ix_wallet_transactions_tenant_sequence (tenant_id, wallet_sequence)`：按租户倒序分页查流水。
- `ix_wallet_transactions_tenant_reference_sequence (tenant_id, reference_type, wallet_sequence)`：
  按来源（`reference_type`）筛选时的键集分页，等值前缀加有序的序号，倒序取一页即停；稀有来源
  （调账、系统更正）不必倒着扫过全部用量行。迁移 0023 加（AIH-TASK-083，设计闸门 #351 v1 §2）。
- `ix_wallet_transactions_tenant_created (tenant_id, created_at, wallet_sequence)`：客户按记账日期
  （`created_at` 的马来西亚日历日换成的 UTC 区间）导出钱包流水，租户等值加 `created_at` 范围扫描，
  不必扫这个租户的全部流水；导出仍按 `wallet_sequence` 倒序排（`created_at` 不保证与序号同序）。
  迁移 `0027_wallet_tx_created_index` 加（AIH-TASK-113，设计闸门 #435 v10 §2「数据库」）。写法同 0026：
  先检查同名索引，形状正确（非唯一、列恰好按序、没有前缀长度）的跳过，形状不对的报错且不发 DDL，所以
  upgrade 可以安全重跑；MySQL 上缺时发一条 `ALTER TABLE … ADD INDEX`，downgrade 只在存在时删。建索引
  不改行，账本的触发器不受影响。

其余 `CHECK`（与模型上的定义逐条一致；`tests/backend/test_migrations.py` 比对两边，类型与符号、类型与来源两条由
`test_subscription_ledger_migration.py` 比对）：

- 类型与符号：`TOPUP`、`ADJUSTMENT_CREDIT`、`REBILL_CREDIT`、`BONUS` 为正；`AI_USAGE`、
  `ADJUSTMENT_DEBIT`、`REBILL_DEBIT`、`REFUND_ADJUSTMENT`、`SUBSCRIPTION_FEE` 为负；`SYSTEM_CORRECTION` 非零
- 类型与来源：`AI_USAGE` ↔ `USAGE_EVENT`；`TOPUP` ↔ `PAYMENT`；调账类、`BONUS`、`REFUND_ADJUSTMENT`
  ↔ `ADMIN_ADJUSTMENT`；`REBILL_*` ↔ `REBILL`；`SYSTEM_CORRECTION` ↔ `SYSTEM`；`SUBSCRIPTION_FEE` ↔
  `SUBSCRIPTION_PERIOD`
- 来源是 `ADMIN_ADJUSTMENT` 或 `SYSTEM` 时 `description` 去掉首尾空格后非空；来源是
  `ADMIN_ADJUSTMENT` 时 `created_by` 非空

`SUBSCRIPTION_FEE`（订阅月费，扣款）与来源 `SUBSCRIPTION_PERIOD` 由迁移 `0046_subscription_ledger` 加（AIH-TASK-304，设计闸门
#952 v9 §2.1）：`reference_id` 是账期的 `public_id`，所以一个账期只收一次；月费为 0 时不写账本行。**现在没有写入方**，由后续
任务交付。0046 只换掉类型与符号、类型与来源两条 CHECK，列、触发器与已有行都不变；写过 `SUBSCRIPTION_FEE` 之后不能降级，也
不能回滚到不认识它的旧代码（对账单会生成失败），只能前滚。月对账单从 AIH-TASK-305 起把它归为「订阅费」一类，按
`created_at` 归月，见下文 `monthly_statements` 的 `snapshot_json`。

### 触发器（迁移 0006 建，只在 MySQL 上）

| 触发器 | 作用 |
| --- | --- |
| `wallet_transactions` BEFORE INSERT | 锁住钱包，要求租户一致、`balance_before` = 当前余额、`wallet_sequence` = `version + 1`，否则 45000 |
| `wallet_transactions` AFTER INSERT | 同一条语句里把钱包推进到这一行的 `balance_after` / `wallet_sequence` |
| `wallet_transactions` BEFORE UPDATE / BEFORE DELETE | 一律 45000：账本只能插入（Invariant 5） |
| `wallets` BEFORE INSERT | 新钱包必须余额 0、版本 0 |
| `wallets` BEFORE UPDATE | 拒绝改 `tenant_id` / `currency` / `created_at`；余额或版本的变动必须对应一行刚插入的账本（Invariant 4） |

⚠️ 前置条件：MySQL `log_bin_trust_function_creators = ON`，否则应用账号建不了触发器；迁移 0006 的
第 0 步在任何 DDL 之前检查它。⚠️ `TRUNCATE` / `DROP` 是 DDL，不经触发器：常驻服务用的运行账号已没有 DDL 权限
（设计闸门 #881、AIH-TASK-272，见 [deployment.md「数据库账号」](deployment.md#数据库账号)），迁移账号与 root 仍有，口令只在宿主机 `.env`。
仍由 `verify_wallet` 发现账本与钱包不一致。

---

## `integration_credentials`（spec §74.4；AIH-TASK-012，迁移 `0007_integration_access`）

设计依据：[design/AIH-TASK-012-integration-access.md](design/AIH-TASK-012-integration-access.md)（设计闸门 #118 v1）。
一行是**一个 `api_key` 的一个签名版本**：轮换时 `api_key` 不变、新增一行。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `tenant_id` / `project_id` | BIGINT | 非空；`(project_id, tenant_id)` 复合外键 → `projects(id, tenant_id)` `ON DELETE RESTRICT` |
| `public_api_key` | VARCHAR(64) `utf8mb4_0900_bin` | 非空；`ak_` + 32 个小写十六进制字符。按字节比较：只差大小写或尾部空格的两个 key 不是同一个 |
| `key_version` | INT | 非空，`CHECK (key_version >= 1)`；**签名密钥版本**，客户在 `X-Acuven-Key-Version` 里看到的就是它 |
| `encrypted_secret` | TEXT | 非空；`encrypt_secret` 的输出（AES-256-GCM 信封加密），带行 AAD。库里没有明文 |
| `encryption_key_version` | INT | 非空；**主密钥**版本。与 `key_version` 分开（ADR-0004 §4）：重新包裹只改它 |
| `status` | VARCHAR(16) | 非空，`CHECK IN ('ACTIVE','REVOKED')`。「已过期」不存，由 `valid_until` 推出 |
| `valid_from` | DATETIME | 非空，建立时刻 |
| `valid_until` | DATETIME | 可空；NULL 表示没有截止，轮换时写入「现在 + 重叠期」 |
| `last_used_at` | DATETIME | 可空；列已建，写入随摄取端点做 |
| `created_at` | DATETIME | 非空 |
| `revoked_at` | DATETIME | 可空；`CHECK ((status = 'REVOKED') = (revoked_at IS NOT NULL))` |

- **唯一约束 `(public_api_key, key_version)`**（`uq_integration_credentials_key_version`），而不是 spec §74.4
  字面的「`public_api_key` 唯一」：同一个 `api_key` 的多个版本各占一行（Kelvin 2026-09-25 选定「轮换时 key 不变、
  新增版本」）。`api_key` 加版本号唯一定位一行；同一个 `api_key` 的所有行属于同一个项目（唯一插入新版本的路径是
  轮换，新行的归属取自锁住的旧行）。
- **复合外键**保证凭据行的 `tenant_id` 就是项目所属的租户（INV-8），由数据库而不是代码自觉保证。
- 索引 `ix_integration_credentials_project_id (project_id)`；按 `api_key` 的查找走唯一约束。
- **AAD**：`encrypted_secret` 加密时的关联数据是 `integration_credentials|<api_key>|<key_version>`。把一行的
  密文拷到另一行就解不开。
- **行永不删除**：以后的用量事件要引用它（INV-6）。外键 `RESTRICT`，代码里没有删除路径；吊销只改状态，
  不清密文。

---

## `project_webhook_secrets`（spec §28；AIH-TASK-019，迁移 `0008_webhook_signing`）

设计依据：[design/AIH-TASK-019-webhook-signing.md](design/AIH-TASK-019-webhook-signing.md)（设计闸门 #135 v1），
[ADR-0004](adr/ADR-0004-credential-encryption.md) 第 4a 节方案 i。一行是**一个项目的出站状态 webhook 签名密钥的
一个版本**。平台同一时刻只用 `ACTIVE` 那一把签名。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `project_id` / `tenant_id` | BIGINT | 非空；`(project_id, tenant_id)` 复合外键 → `projects(id, tenant_id)`（`uq_projects_id_tenant`，0007 建）`ON DELETE RESTRICT` |
| `key_version` | INT | 非空，`CHECK (key_version >= 1)`；**签名版本**，客户在 `X-Acuven-Key-Version` 里看到的就是它。按项目从 1 递增，不复用 |
| `status` | VARCHAR(16) | 非空，`CHECK IN ('PENDING','ACTIVE','RETIRED')`。`RETIRED` 是终态 |
| `encrypted_secret` | TEXT | 非空；`encrypt_secret` 的输出（AES-256-GCM 信封加密），带 AAD。库里没有明文 |
| `encryption_key_version` | INT | 非空；**主密钥**版本。与 `key_version` 分开（ADR-0004 §4） |
| `active_slot` | BIGINT，STORED 生成列 | `CASE WHEN status = 'ACTIVE' THEN project_id END`；唯一索引 `ux_project_webhook_secrets_active_slot` |
| `pending_slot` | BIGINT，STORED 生成列 | `CASE WHEN status = 'PENDING' THEN project_id END`；唯一索引 `ux_project_webhook_secrets_pending_slot` |
| `created_at` | DATETIME | 非空 |
| `activated_at` | DATETIME | 可空；启用时刻 |
| `retired_at` | DATETIME | 可空；退役时刻 |

- **唯一约束 `(project_id, key_version)`**（`uq_project_webhook_secrets_key_version`）。
- **每个项目至多一个 `ACTIVE`、至多一个 `PENDING`**：由两个生成列上的唯一索引保证。非该状态的行在列上是
  NULL，唯一索引允许多个 NULL（MySQL 与 SQLite 都是这个语义，测试实际插入违反约束的行验证）。绕过服务层
  的写入也造不出两把 `ACTIVE`。
- **时间与状态一致**（`ck_project_webhook_secrets_times`）：`PENDING` ⇒ `activated_at`、`retired_at` 都为空；
  `ACTIVE` ⇒ `activated_at` 非空、`retired_at` 为空；`RETIRED` ⇒ `retired_at` 非空（从 `PENDING` 直接退役的
  没有 `activated_at`）。
- **复合外键**保证行的 `tenant_id` 就是项目所属的租户（INV-8）。
- **AAD**：`encrypted_secret` 加密时的关联数据是 `project_webhook_secrets|<项目 public_id>|<key_version>`（ASCII）。
  把一行的密文拷到别的项目或别的版本上就解不开。
- **行不删除**：外键 `RESTRICT`，代码里没有删除路径；退役只改状态，不清密文（以后的投递记录要引用版本）。
- 写路径先 `SELECT … FOR UPDATE` 锁项目行，同一项目的签发、启用、退役串行执行；启用在同一事务里把原 `ACTIVE`
  改为 `RETIRED`（先退旧、再启新）。

---

## `project_status_deliveries`（spec §29；AIH-TASK-047，迁移 `0020_status_sync`）

设计依据：[design/PHASE-3-status-sync.md](design/PHASE-3-status-sync.md)（设计闸门 #241 v6）§2「数据库」。一行是
**一个项目的出站状态 webhook 投递游标**：要推送什么由「`delivered_version` 落后于租户的 `status_version`」推导，
不逐次记录跃迁。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `project_id` | BIGINT | 主键；`(project_id, tenant_id)` 复合外键 → `projects(id, tenant_id)`（`fk_project_status_deliveries_project`，引用 0007 的 `uq_projects_id_tenant`）`ON DELETE RESTRICT` |
| `tenant_id` | BIGINT | 非空；领取时直接 JOIN `tenants` |
| `delivered_version` | BIGINT | 可空，`CHECK (delivered_version IS NULL OR delivered_version >= 0)`；已确认送达的最大版本，空 = 从未送达 |
| `attempted_version` | BIGINT | 可空；当前租约正在发送的版本 |
| `attempt_count` | INT | 非空，默认 0，`CHECK (attempt_count >= 0)`；自上次成功以来的连续失败次数 |
| `next_attempt_at` | DATETIME | 非空；索引 `ix_project_status_deliveries_next_attempt_at` |
| `lease_token` | CHAR(36) | 可空；领取时写入的 uuid4，结算时作围栏 |
| `lease_expires_at` | DATETIME | 可空 |
| `last_attempt_at` / `delivered_at` | DATETIME | 可空 |
| `last_http_status` | SMALLINT | 可空 |
| `last_error_code` | VARCHAR(64) | 可空；只存错误码（`TIMEOUT`、`CONNECTION_ERROR`、`HTTP_STATUS`、`NO_ACTIVE_SECRET`、`SECRET_DECRYPT_FAILED`、`ENCRYPTION_NOT_CONFIGURED`），不存地址、响应体与异常文本 |

- **每个项目恰好一行投递行**：迁移 0020 给已有项目各插一行（`delivered_version` 为空、`attempt_count` 0、
  `next_attempt_at` = 迁移时刻）；以后建项目（`app/services/customers.py` 的 `create_project`）在同一事务里插入
  该项目的一行（`next_attempt_at` = 建项目的 now），建项目失败回滚时这一行也不在。之后的所有路径只 UPDATE、不再
  插入，所以没有「先查后插」的间隙锁死锁。主键保证至多一行。
- **行从不删除**：外键 `RESTRICT`，项目本身也不能删；代码里没有删除路径。
- **复合外键**保证行的 `tenant_id` 就是项目所属的租户（INV-8）。
- **投递状态不另存列**，由数据推导（spec §29 的四个状态）：`delivered_version` = 租户 `status_version` 为
  `DELIVERED`；落后且 `attempt_count = 0` 为 `PENDING`；落后且 `1 ≤ attempt_count <` 告警阈值为 `RETRYING`；
  落后且 `attempt_count ≥` 告警阈值为 `FAILED`（仍按退避上限继续重试）。
- 每次 `status_version` 跃迁时，`bump_status_version` 在租户行锁内按主键把该租户投递行晚于 now 的
  `next_attempt_at` 提前到 now（AIH-TASK-048，见上面 `tenants` 一节）。领取、发送与结算归 AIH-TASK-051
  （设计 §8 拆分）。时间列一律服务端 now，不带时区的 UTC，整秒。
- **改地址**（`app/services/project_integration.py` 的 `set_status_webhook`，AIH-TASK-049）：地址真的变了（含清除）
  时，同一事务按主键 UPDATE 该项目的投递行：`delivered_version`、`attempted_version`、`lease_token`、
  `lease_expires_at` 置空，`attempt_count = 0`，`next_attempt_at = now`。清空令牌作废发往旧地址的在途租约，
  它之后的结算什么都不写。规范化后与当前值相同时不碰这一行。
- **启用 webhook 签名密钥**（`app/services/webhook_signing.py` 的 `activate_secret`，AIH-TASK-049）：真正切换
  时同一事务按主键把该项目投递行的 `next_attempt_at` 置为 now，`lease_token`、`lease_expires_at`、
  `attempted_version` 置空；`delivered_version`、`attempt_count` 与错误列不动。
- 迁移部署窗口里旧代码建的项目会缺一行，补行语句见迁移 0020 文件头「失败处理」。

### 加锁顺序（设计闸门 #241 v6 §4「加锁顺序」）

| 路径 | 顺序 |
| --- | --- |
| 余额跃迁、设为内部计量（`bump_status_version`） | 钱包 → 租户 → 投递行 |
| 账户状态跃迁（`bump_status_version`） | 租户 → 投递行 |
| 项目集成状态跃迁（`change_integration_status`） | 租户（`FOR UPDATE`）→ 项目（`FOR UPDATE`）→ 投递行 |
| 设置 / 清除状态 webhook 地址（`set_status_webhook`） | 租户（`FOR SHARE`）→ 项目（`FOR UPDATE`）→ 投递行 |
| 启用 webhook 签名密钥（`activate_secret`） | 项目（`FOR UPDATE`）→ 投递行 |
| 建项目（`create_project`） | 插入项目行与它的投递行 |
| 开通订阅（`open_subscription`，设计闸门 #952 v9 §4，AIH-TASK-313） | 钱包 → 租户（`FOR UPDATE`）→ 项目（`FOR SHARE`）→ 插入订阅与账期 → 投递行 |
| 改条款、取消、撤回取消（`change_terms`、`cancel_subscription`、`withdraw_cancel`，同上，AIH-TASK-314） | 订阅（`FOR UPDATE`）→ 钱包 → 未到期的账期（`FOR UPDATE`）→ 租户（`FOR UPDATE`）→ 项目（`FOR SHARE`）；不推进版本，不碰投递行 |

没有任何路径先锁投递行、再锁租户或项目，也没有任何路径先锁项目、再锁租户，所以不成环。改地址只对租户行加
共享锁：它与 `bump_status_version` 持有的排他锁互斥，两者严格串行；同一租户下改不同项目的地址互不阻塞。
读取地址（`get_status_webhook`）不加锁。

---

## `users`（spec §53；T0.8a 迁移 `0002_auth_tables` 建表，AIH-TASK-086 迁移 `0024_password_version` 加 `password_version`，AIH-TASK-089 迁移 `0025_customer_portal_accounts` 加 `tenant_id`、`activated_at` 与门户账号的约束）

这里只写这几个任务涉及的列与约束，其余列见模型 `app/models/auth.py` 的 `User`。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `status` | VARCHAR(64) | 非空，`UserStatus` 之一（非原生 enum）；0025 起 `CHECK (status IN ('ACTIVE', 'INVITED', 'DISABLED'))`（`ck_users_status`） |
| `password_version` | INT | 非空，服务器端默认 0（迁移时已有行取 0），`CHECK (password_version >= 0)`（`ck_users_password_version`）；不建索引 |
| `tenant_id` | BIGINT | 可空；外键 `fk_users_tenant` → `tenants.id`，`ON DELETE RESTRICT`；`UNIQUE (tenant_id)`（`uq_users_tenant`，外键用的就是这个索引）。迁移时已有行为 NULL |
| `activated_at` | DATETIME | 可空；客户第一次接受邀请的时刻。迁移时已有行为 NULL |

### ADMIN 与 CUSTOMER（设计闸门 #368 v10 §2「数据库」、§4）

| | ADMIN | CUSTOMER（门户账号） |
| --- | --- | --- |
| `tenant_id` | 一定为 NULL（`ck_users_admin_no_tenant`：`role = 'CUSTOMER' OR tenant_id IS NULL`） | 开通时写入所属租户，之后没有任何接口能改；一个租户最多一个（`uq_users_tenant`，spec §52） |
| `status` | `ACTIVE` / `DISABLED` | `INVITED` → `ACTIVE` ⇄ `DISABLED`；`INVITED` 只属于 CUSTOMER（`ck_users_invited_customer`：`status <> 'INVITED' OR role = 'CUSTOMER'`） |
| `activated_at` | 不用，NULL | 第一次接受邀请时写入；重新启用时为空回到 `INVITED`，否则回到 `ACTIVE` |
| 创建入口 | `create-admin` CLI | 管理员开通门户账号（AIH-TASK-091 / 094） |

`role` 的取值（`UserRole`，VARCHAR(64)，非原生 enum，**没有 CHECK 约束**）：`ADMIN`、`ADMIN_READONLY`、`CUSTOMER`。
`ADMIN_READONLY` 是只读管理员（AIH-TASK-274，设计闸门 #886 v2 §2）：在上表里与 ADMIN 同一列 —— `tenant_id` 一定为
NULL（`ck_users_admin_no_tenant` 对它自然成立）、状态只有 `ACTIVE` / `DISABLED`；管理端只放行 GET / HEAD，强制 2FA。
没有创建入口：只能由 `python -m app.cli admin-role` 把已有的 ADMIN 改过来（也能改回），每次改动一条
`USER_ROLE_CHANGED` 审计；CUSTOMER 与两种管理员角色之间不互转。加这个取值不需要迁移。

状态取值：

- `ACTIVE`：可以登录。
- `INVITED`：已开通、还没接受邀请。密码哈希是一个丢弃了原文的随机秘密，不可能凭密码登录。
- `DISABLED`：已停用，不能登录。

- ⚠️ 「CUSTOMER 一定属于某个租户」**刻意不是**数据库约束（设计 §9 备选 F）：唯一的创建入口总是写
  `tenant_id`，`require_customer` 拒绝没有租户的 CUSTOMER。现有测试造的不挂租户的 CUSTOMER 因此照常可插入。
- MySQL 与 SQLite 的唯一索引都允许多个 NULL，所以任意多个 ADMIN 不受 `uq_users_tenant` 限制。
- 租户只停用、不删除；`RESTRICT` 让挂着门户账号的租户删不掉。

用途（设计闸门 #369 v6 §2「核心规则」）：密码版本号。签发任何令牌时把验证密码时读到的这一行上的值写进令牌
（访问令牌与 pending 令牌的 claim `pwv`、`refresh_tokens.password_version`），使用时与这里的当前值比较，
不等即无效，所以改密码让之前的全部会话失效。⚠️ **只在由本人设置新密码时 +1**：在已经 `SELECT … FOR UPDATE`
锁住本行的事务里 `password_version = password_version + 1`，与写新哈希同一事务；只增不减，`create-admin`
建出的新用户为 0。比较都发生在按主键读到的行上，所以不需要索引。

## `refresh_tokens`（spec §53；T0.8a 迁移 `0002_auth_tables` 建表，AIH-TASK-086 迁移 `0024_password_version` 加 `password_version`）

这里只写本任务涉及的列与约束，其余列见模型 `app/models/auth.py` 的 `RefreshToken`。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `password_version` | INT | 非空，服务器端默认 0（迁移时已有行取 0），`CHECK (password_version >= 0)`（`ck_refresh_tokens_password_version`）；不建索引 |

用途：签发这一行时用户的 `password_version`，取自验证密码时读到的用户行或被轮换的上一行，不在签发时重新读用户。
与 `users.password_version` 不等即视为无效。旧代码插入的行不写这一列，取默认值 0，与旧代码签发、没有 `pwv`
的 JWT 按 0 处理同一口径（设计 §8「兼容窗口」）。

0024 只加列与 CHECK：递增（P3，`reset_password`）与签发、比较（P2，AIH-TASK-087）不在本迁移里。
迁移的锁表、失败处理与回滚分析见迁移文件头。

## `password_reset_tokens`（spec §53；T0.8d 迁移 `0004_password_reset_outbox` 建表，AIH-TASK-089 迁移 `0025_customer_portal_accounts` 加 `purpose`，AIH-TASK-231 迁移 `0040_reset_request_index` 加索引）

这里只写本任务涉及的列与约束，其余列见模型 `app/models/auth.py` 的 `PasswordResetToken`。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `purpose` | VARCHAR(32) | 非空，服务器端默认 `PASSWORD_RESET`（迁移时已有行取它），`CHECK (purpose IN ('PASSWORD_RESET', 'INVITATION'))`（`ck_password_reset_tokens_purpose`）；不单独建索引；是复合索引 `(user_id, purpose, created_at)` 的第二列（迁移 0040） |

用途（设计闸门 #368 v10 §2）：一张表装两种一次性令牌，`PASSWORD_RESET` 是重置密码，`INVITATION` 是门户账号
邀请。⚠️ **两种令牌必须按用途隔离**（设计 §2「邀请邮件与重置的隔离」）：重置只认 `PASSWORD_RESET`，接受邀请只认
`INVITATION`，按令牌查找或消费的查询都带上用途条件。旧代码插入时不写这一列，取默认值，所以「新迁移 + 旧代码」
窗口里重置照常。

索引：按令牌查找走 `token_hash` 的唯一索引，按用户作废走 `ix_password_reset_tokens_user (user_id, used_at)`，
它同时是 `user_id` 外键在 MySQL 上依赖的索引；这两个 0040 不动。

迁移 `0040_reset_request_index`（设计闸门 #751 v3 §2「数据库（迁移 0040，I1）」）加非唯一索引
`ix_password_reset_tokens_user_purpose_created (user_id, purpose, created_at)`。用途：忘记密码按账号限频的窗口查询
（设计 §2「限频规则」：READ COMMITTED 下的普通读，不是锁读；查询本身属于设计 #751 的 I4），按等值前缀 `(user_id, purpose)` 加 `created_at` 的范围扫描只覆盖
窗口内的行，不受该账号历史令牌与邀请令牌数量影响。0040 只加这一个索引，不改列、约束与数据；在线 DDL，`downgrade`
只删它；锁表、失败处理与回滚分析见迁移文件头。

0025 只改表结构：开通、接受邀请与重置的用途过滤属于 AIH-TASK-090 / 091 与管理员的重置 PR。`downgrade` 在存在
CUSTOMER 用户或 `INVITATION` 令牌时拒绝执行；锁表、失败处理与回滚分析见迁移文件头。

---

## `audit_logs`（spec §66；T0.8a 迁移 `0002_auth_tables` 建表，AIH-TASK-021 迁移 `0010_audit_logs_append_only` 加触发器，AIH-TASK-022 迁移 `0011_audit_logs_query_indexes` 加查询索引）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `actor_user_id` | BIGINT | 可空（登录失败时不一定知道是谁）；**刻意没有外键**：审计要比它记录的用户活得更久，删用户不连带、也不被审计挡住 |
| `actor_role` | VARCHAR(32) | 可空 |
| `action` | VARCHAR(64) | 非空，`AuditAction` 之一（非原生 enum） |
| `entity_type` / `entity_id` | VARCHAR(64) | 可空 |
| `before_state` / `after_state` | TEXT | 可空；写入走服务层的字段白名单，密码、令牌、密钥不进 |
| `ip_address` | VARCHAR(45) | 可空 |
| `user_agent` | VARCHAR(512) | 可空 |
| `reason` | VARCHAR(255) | 可空 |
| `created_at` | DATETIME | 非空 |

索引：

| 索引 | 列 | 来源与用途 |
| --- | --- | --- |
| `ix_audit_logs_actor_created` | `(actor_user_id, created_at)` | 0002；按操作者筛选 |
| `ix_audit_logs_entity` | `(entity_type, entity_id, id)` | 0011；管理端审计查询按实体筛选，末尾的 `id` 让按 id 倒序的分页沿索引读 |
| `ix_audit_logs_action` | `(action, id)` | 0011；按动作筛选，同上 |
| `ix_audit_logs_created_at` | `(created_at)` | 0011；按时间段筛选 |

都不唯一。0011 的三个由 `GET /api/v1/admin/audit-logs`（spec §89，契约见 [api.md](api.md) 的「管理端审计日志」）使用，
模型 `AuditLog.__table_args__` 同步声明；InnoDB 在线建二级索引，不锁表、不停机（分析见迁移文件头）。
`users`、`two_factor_settings`、`recovery_codes` 三类审计的 `entity_id` 存的是内部用户 id，查询接口不把它返回、
也不让它参与筛选，换成用户邮箱。

### 只追加：由触发器强制（迁移 0010 建，只在 MySQL 上）

| 触发器 | 作用 |
| --- | --- |
| `trg_audit_logs_before_update` | BEFORE UPDATE，一律 `SIGNAL SQLSTATE '45000'`，消息 `audit_logs is append-only` |
| `trg_audit_logs_before_delete` | BEFORE DELETE，同上 |

写法照搬账本的 `trg_wallet_transactions_before_update` / `before_delete`。应用本来就只有插入路径
（`record_audit`）；触发器把「审计只能插入」从代码约定变成数据库保证：绕过应用、直接连库的 UPDATE /
DELETE 也会被拒。迁移前已有的审计行不受影响（触发器不读不改任何行）。

- ⚠️ 前置条件与账本相同：`log_bin_trust_function_creators = ON`；迁移 0010 的第 0 步在任何 DDL 之前检查它。
- ⚠️ `TRUNCATE` / `DROP` 是 DDL，不经触发器；有 `TRIGGER` / `DROP` 权限的账号也能先删触发器再改数据。
  常驻服务用的运行账号已没有 DDL 权限（设计闸门 #881、AIH-TASK-272，见 [deployment.md「数据库账号」](deployment.md#数据库账号)），
  这两条对它已封住；迁移账号与 root 仍有，口令只在宿主机 `.env`。测试库正是靠 `TRUNCATE TABLE audit_logs` 清场的
  —— 这本身就说明了为什么生产上运行账号不该有 DDL 权限。
- SQLite 上的单元测试用 `create_all` 建表，没有这两个触发器；只追加的行为只在真 MySQL 上验
  （`tests/backend/test_migrations.py` 的 `test_0010_*`）。
- `scripts/perf_baseline.py` 收尾不再删除审计行：压测账号那一轮的审计留在库里。

---

## AI 目录（spec §74、§12、§15.1、§84；AIH-TASK-025，迁移 `0012_ai_catalog`）

设计依据：[design/AIH-TASK-025-ai-catalog.md](design/AIH-TASK-025-ai-catalog.md)（设计闸门 #163 v4）§2「数据库」。
五张表：`usage_meter_types`、`usage_meter_components`、`ai_providers`、`ai_models`、`ai_model_aliases`。
接口见 [api.md](api.md) 的「AI 目录」。

共同的约定：

- **代码列一律 `utf8mb4_0900_bin`**（区分大小写、不忽略尾部空格；只在 MySQL 上指定）：`usage_meter_types.code`
  与 `unit`、`usage_meter_components.component_code`、`ai_providers.code`、`ai_models.code`、`ai_model_aliases.alias`。
  理由同 `integration_credentials.public_api_key`：库默认的 `utf8mb4_0900_ai_ci` 会把 `GPT-4o` 与 `gpt-4o`
  当成同一个值。
- **行永不删除**：价格版本（T-B）、定价规则（T-D）与用量事件会永久引用它们（INV-6）。外键都是 `RESTRICT`，
  代码里没有删除路径；停用只改状态，别名段只会被截断。
- **代码建后不可改**：`code`、`alias`、`component_code`、`unit`、`quantity_kind`、`payload_shape` 没有任何
  修改路径（PATCH 带它们是 422）。
- **状态**（三张表的 `status`）：`VARCHAR(16)`，`CHECK IN ('ACTIVE','RETIRED')`，默认 `ACTIVE`。停用只影响
  「以后选不选它」，不影响摄取、计价与解析；双向都允许，没有终态。

### `usage_meter_types`（计量类型：迁移种子 + 管理员新建）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_usage_meter_types_public_id`） |
| `code` | VARCHAR(32) bin | 非空，唯一（`uq_usage_meter_types_code`）；即上报事件的 `usage_type` |
| `display_name` | VARCHAR(255) | 非空；可改 |
| `payload_shape` | VARCHAR(32) | 非空，`CHECK IN ('LLM_TOKEN_FIELDS','QUANTITY')`：上报形态 |
| `unit` | VARCHAR(16) bin | 非空；上报的 `unit` 必须与它相等 |
| `quantity_kind` | VARCHAR(16) | 非空，`CHECK IN ('INTEGER','DECIMAL')` |
| `status` | VARCHAR(16) | 见上 |
| `created_at` / `updated_at` | DATETIME | 非空 |

- 唯一约束 `(id, payload_shape)`（`uq_usage_meter_types_id_shape`）：只为分量表的复合外键。
- `ck_usage_meter_types_token_shape`：`payload_shape <> 'LLM_TOKEN_FIELDS' OR (unit = 'TOKEN' AND quantity_kind = 'INTEGER')`。
- 管理员新建的类型一律是 `QUANTITY`；`LLM_TOKEN_FIELDS` 只有种子 `LLM_TOKEN`。

### `usage_meter_components`（计价分量）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库，没有 `public_id`（对外用 `component_code`） |
| `meter_type_id` / `payload_shape` | BIGINT / VARCHAR(32) | 非空；复合外键 `(meter_type_id, payload_shape)` → `usage_meter_types(id, payload_shape)` `ON DELETE RESTRICT`（`fk_usage_meter_components_type`）：分量的形态**由数据库保证**与所属类型一致。子表索引 `ix_usage_meter_components_type_shape` |
| `component_code` | VARCHAR(64) bin | 非空，唯一（`uq_usage_meter_components_code`）。T-B 的价格分量、T-D 的 FIXED_RATE 分量按它挂 |
| `quantity_field` | VARCHAR(64) | 非空；这个分量从上报事件的哪个字段取数量（T-G 按它取数，不按类型写分支） |
| `created_at` | DATETIME | 非空 |

- `ck_usage_meter_components_quantity_field`：`(payload_shape = 'QUANTITY' AND quantity_field = 'quantity') OR
  (payload_shape = 'LLM_TOKEN_FIELDS' AND quantity_field IN ('input_tokens','output_tokens','cache_creation_input_tokens','cache_read_input_tokens'))`。
- 唯一约束 `(meter_type_id, quantity_field)`（`uq_usage_meter_components_type_field`）：同一类型下一个字段只对应
  一个分量，同一批数量不会被算两次；加上上一条 CHECK，`QUANTITY` 类型至多一个分量。
- 「每个类型至少一个分量」数据库表达不了：由「建类型与建分量同一事务」保证（没有单独建类型或单独建分量的
  路径）。万一出现没有分量的类型，T-G 按 `PRICING_ERROR` 处理，不按 0 计。

### 种子（迁移 0012 写入，常量写死在迁移里）

| 计量类型 | 形态 | 单位 | 数量 | 分量 → 取数字段 |
| --- | --- | --- | --- | --- |
| `LLM_TOKEN` | `LLM_TOKEN_FIELDS` | `TOKEN` | `INTEGER` | `LLM_INPUT_TOKEN` → `input_tokens`；`LLM_OUTPUT_TOKEN` → `output_tokens`；`LLM_CACHE_WRITE_TOKEN` → `cache_creation_input_tokens`；`LLM_CACHE_READ_TOKEN` → `cache_read_input_tokens` |
| `EMBEDDING_TOKEN` | `QUANTITY` | `TOKEN` | `INTEGER` | `EMBEDDING_TOKEN` → `quantity` |
| `AUDIO_SECOND` | `QUANTITY` | `SECOND` | `DECIMAL` | `AUDIO_SECOND` → `quantity` |
| `AUDIO_MINUTE` | `QUANTITY` | `MINUTE` | `DECIMAL` | `AUDIO_MINUTE` → `quantity` |
| `TTS_CHARACTER` | `QUANTITY` | `CHARACTER` | `INTEGER` | `TTS_CHARACTER` → `quantity` |
| `IMAGE_GENERATION` | `QUANTITY` | `IMAGE` | `INTEGER` | `IMAGE_GENERATION` → `quantity` |
| `OCR_PAGE` | `QUANTITY` | `PAGE` | `INTEGER` | `OCR_PAGE` → `quantity` |
| `DOCUMENT_PAGE` | `QUANTITY` | `PAGE` | `INTEGER` | `DOCUMENT_PAGE` → `quantity` |
| `CUSTOM` | `QUANTITY` | `UNIT` | `DECIMAL` | `CUSTOM` → `quantity` |

9 个类型、12 个分量，全部 `ACTIVE`；显示名见 `app/models/ai_catalog.py` 的 `SEED_METER_TYPES`（代码里的同一份
清单，`tests/backend/test_migrations.py` 逐行比对迁移、代码常量与库里三方）。⚠️ 缓存写入只有一个分量
`LLM_CACHE_WRITE_TOKEN`（已知限制，见 [TODO 历史记录](archive/TODO_RECORDS_2026-09-30.md) 的 AIH-TASK-025 记录段）。本任务**不**预置任何供应商与模型。

### `ai_providers`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_ai_providers_public_id`） |
| `code` | VARCHAR(64) bin | 非空，唯一（`uq_ai_providers_code`）；与上报事件的 `provider` 精确比较 |
| `display_name` | VARCHAR(255) | 非空；可改 |
| `status` | VARCHAR(16) | 见上 |
| `created_at` / `updated_at` | DATETIME | 非空 |

⚠️ 这一行也是**解析与改映射的串行点**：建模型、映射别名、撤销别名 `SELECT … FOR UPDATE` 它；计费解析
（`resolve_model`）在计费事务里 `FOR SHARE` 它并持有到提交（设计 §2「时间」）。

### `ai_models`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_ai_models_public_id`） |
| `provider_id` | BIGINT | 非空；外键 → `ai_providers(id)` `ON DELETE RESTRICT`（`fk_ai_models_provider`） |
| `code` | VARCHAR(128) bin | 非空；与上报事件的 `model` 精确比较 |
| `display_name` | VARCHAR(255) | 非空；可改 |
| `status` | VARCHAR(16) | 见上 |
| `created_at` / `updated_at` | DATETIME | 非空 |

- 唯一约束 `(provider_id, code)`（`uq_ai_models_provider_code`），也是按供应商查模型的索引。
- 唯一约束 `(id, provider_id)`（`uq_ai_models_id_provider`）：只为别名表的复合外键（先例 `uq_projects_id_tenant`）。
- 同一供应商下，模型代码不能是别名表里**出现过**的任何字符串（不论哪一段、是否已截断），反之亦然。跨两张表，
  数据库表达不了：服务层在供应商行锁内检查。

### `ai_model_aliases`（§84 的「映射」，按 `occurred_at` 分段）

一行是「某个字符串在 `[effective_from, effective_to)` 内指向某个模型」。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_ai_model_aliases_public_id`） |
| `provider_id` / `model_id` | BIGINT | 非空；复合外键 `(model_id, provider_id)` → `ai_models(id, provider_id)` `ON DELETE RESTRICT`（`fk_ai_model_aliases_model`）：别名只能指向**同一供应商**的模型，由数据库保证。子表索引 `ix_ai_model_aliases_model` |
| `alias` | VARCHAR(128) bin | 非空；上报事件里出现、但不是模型代码的那个字符串 |
| `effective_from` | DATETIME | 可空；`NULL` = 「一直以来」，只有一个字符串的第一段是 `NULL` |
| `effective_to` | DATETIME | 可空；`NULL` = 仍生效。只能从 `NULL` 改成一个时刻（截断），截断后不再改 |
| `open_slot` | INT，STORED 生成列 | `CASE WHEN effective_to IS NULL THEN 1 END`；只读 |
| `created_at` | DATETIME | 非空 |
| `closed_at` | DATETIME | 可空；与 `effective_to` 同时写 |

- **唯一索引 `(provider_id, alias, open_slot)`**（`ux_ai_model_aliases_open_slot`）：一个字符串至多一段未截断。
  已截断的段在 `open_slot` 上是 NULL，唯一索引允许多个 NULL（写法同 `project_webhook_secrets.active_slot`）。
  它也是按 (供应商, 字符串) 查段的索引。
- `ck_ai_model_aliases_period`：`effective_from IS NULL OR effective_to IS NULL OR effective_from < effective_to`。
- **各段首尾相接、不重叠**跨行，数据库表达不了：服务层在供应商行锁内保证（新段的起点永远取当前段被截断的
  那个时刻，或撤销后最后一段的终点），并在每次写入后于同一事务里复查该字符串的全部段（排序后相邻段
  `effective_to == 下一段 effective_from`、只有第一段 `effective_from` 为空），不满足就回滚。
- 段从不修改指向、从不往过去延伸；改指向与撤销只截断当前段、从边界时刻 `t`（拿到供应商行锁之后的当前时间
  向上取整到下一个整秒）起开新段。

---

## 供应商成本价（spec §14、§15.1、§17、§74.1；AIH-TASK-026，迁移 `0013_provider_prices`）

设计依据：[design/AIH-TASK-026-provider-prices.md](design/AIH-TASK-026-provider-prices.md)（设计闸门 #177 v4）
§2「数据库」。两张表：`provider_price_versions`、`provider_price_components`。接口见 [api.md](api.md) 的
「管理端供应商价格」。

共同的约定：

- **价格只存原币种**（通常 USD，也可以是 MYR），不换算、不存 MYR（ADR-0005 §5）；FX 归 T-C。成本价只在管理端
  出现，客户不可见（INV-7）。
- **行永不删除**：版本由触发器拒绝 DELETE（丢弃的草稿也留痕）；外键都是 `RESTRICT`。
- **发布后不可变**：由下面的触发器保证，只在 MySQL 上。SQLite（单元测试）上没有触发器，服务层按同样的规则写。

### `provider_price_versions`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库（T-H 把它写进事件快照，但不对外） |
| `public_id` | CHAR(36) | 非空，唯一（`uq_provider_price_versions_public_id`） |
| `provider_id` / `model_id` | BIGINT | 非空；复合外键 `(model_id, provider_id)` → `ai_models(id, provider_id)` `ON DELETE RESTRICT`（`fk_provider_price_versions_model`）：版本只能挂在**同一供应商**的模型上。子表索引 `ix_provider_price_versions_model` |
| `source_currency` | CHAR(3) | 非空；ISO 4217 大写三字母（格式在接口层校验） |
| `source_type` | VARCHAR(16) | 非空，`CHECK IN ('MANUAL','SYNC')`；本任务只写 `MANUAL`，`SYNC` 留给 Phase 8 |
| `source_reference` | VARCHAR(255) | 非空；价格出处（例如供应商价格页与查看日期），去首尾空白后 1–255。不写合同价 |
| `status` | VARCHAR(16) | 非空，`CHECK IN ('DRAFT','PUBLISHED','RETIRED','DISCARDED')`；`DISCARDED` 是 §74.1 之外补的 |
| `effective_from` | DATETIME | 可空；草稿为空。`NULL` 另一种含义只有一处：该（供应商, 模型）第一个已发布版本未指定生效时刻 = 「一直以来」 |
| `effective_to` | DATETIME | 可空；`NULL` = 仍生效（或尚未发布） |
| `open_slot` | INT，STORED 生成列 | `CASE WHEN status = 'PUBLISHED' AND effective_to IS NULL THEN 1 END`；只读 |
| `created_by` | BIGINT | 非空；外键 → `users(id)` `RESTRICT`（`fk_provider_price_versions_created_by`） |
| `approved_by` | BIGINT | 可空；发布人；外键 → `users(id)` `RESTRICT`（`fk_provider_price_versions_approved_by`） |
| `created_at` / `updated_at` | DATETIME | 非空 |
| `approved_at` | DATETIME | 可空；发布时刻 |

- **唯一索引 `(provider_id, model_id, open_slot)`**（`ux_provider_price_versions_open_slot`）：一个（供应商, 模型）
  至多一个未截断的已发布版本。其余行在 `open_slot` 上是 NULL，唯一索引允许多个 NULL。
- `ck_provider_price_versions_unpublished`：`DRAFT` / `DISCARDED` 的 `effective_from`、`effective_to`、`approved_by`、
  `approved_at` 全为空。
- `ck_provider_price_versions_approved`：`PUBLISHED` / `RETIRED` 的 `approved_by`、`approved_at` 非空。
- `ck_provider_price_versions_period`：`effective_from IS NULL OR effective_to IS NULL OR effective_from < effective_to
  OR (status = 'RETIRED' AND effective_from = effective_to)`。最后一项是「撤销尚未生效的预约」留下的空区间
  `[F, F)`，它永不匹配任何时刻。
- `ck_provider_price_versions_retired_end`（迁移 `0031_provider_price_backstop`，AIH-TASK-145，设计闸门 #535 v5）：
  `status <> 'RETIRED' OR effective_to IS NOT NULL`——退役必有尽头（与汇率、定价规则、税率三张表的同名 CHECK 同一写法）。
  SQLite 用 `create_all` 建表时也有这一条。

### `provider_price_components`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `provider_price_version_id` | BIGINT | 非空；外键 → `provider_price_versions(id)` `RESTRICT`（`fk_provider_price_components_version`） |
| `usage_meter_component_id` | BIGINT | 非空；外键 → `usage_meter_components(id)` `RESTRICT`（`fk_provider_price_components_meter_component`）。§74.1 的 `meter_type_id`、`component_code`、`unit` 由它唯一确定，不在本表重复存；子表索引 `ix_provider_price_components_meter_component` |
| `unit_quantity` | DECIMAL(20,8) | 非空，`CHECK > 0`；多少个计量单位对应一个 `rate_amount`（例如每 1 000 000 个 token） |
| `rate_amount` | DECIMAL(20,8) | 非空，`CHECK > 0`；原币种单价 |
| `metadata_json` | JSON | 可空；只作备注（例如供应商的档位名），**计价不读它**。区分价格的维度必须是不同的分量（§15.1） |
| `created_at` | DATETIME | 非空 |

- 唯一约束 `(provider_price_version_id, usage_meter_component_id)`（`uq_provider_price_components_version_component`）。
- **完整性**：凡是版本里出现的计量类型，它在 `usage_meter_components` 里的全部分量都必须出现（出现 `LLM_TOKEN`
  就要四个价）；整体没出现的计量类型不要求（那一类用量计价时 `PRICING_ERROR`，不按 0 算）。发布时服务层校验并
  列出缺的分量，发布跃迁上的触发器兜底。

### 触发器（迁移 0013 建，BEFORE UPDATE 由迁移 0031 替换；只在 MySQL 上）

写法与权限预检照迁移 0006（binlog 开着而 `log_bin_trust_function_creators` 关着时，迁移在任何 DDL 之前拒绝运行）。
拒绝一律 `SIGNAL SQLSTATE '45000'`（MySQL 错误号 1644）。

| 触发器 | 做什么 |
| --- | --- |
| `trg_provider_price_versions_before_insert` | `status` 不是 `DRAFT` 就拒绝：版本只能以草稿进入，发布跃迁上的检查因此绕不过去 |
| `trg_provider_price_versions_before_update_v2`（迁移 0031；替换 0013 的 `trg_provider_price_versions_before_update`） | ① `RETIRED` 与 `DISCARDED` 是终态，任何改动都拒绝；草稿只能改成 `DRAFT` / `PUBLISHED` / `DISCARDED`（不许直接 `DRAFT → RETIRED` 绕过 ③ 的完整性检查）；`DRAFT → PUBLISHED` 时 `effective_to` 必须为空（发布不带尽头）；② `PUBLISHED` 的行除 `effective_to`、`status`（只许 `PUBLISHED → RETIRED`）与 `updated_at` 外任何列变化都拒绝；`effective_to` 只许按三种方式变：空 → 有值（截断，或退役时写尽头）、有值 → 空且状态不变（恢复为未截断），`PUBLISHED → RETIRED` 只许未截断的；③ `DRAFT → PUBLISHED` 时：至少一个分量，且出现的计量类型的全部分量都在；④ 新状态是 `PUBLISHED` / `RETIRED` 且区间或状态有变化时：先 `SELECT … FROM ai_providers WHERE id = NEW.provider_id FOR UPDATE`（与服务层发布同一把锁），再查同一（供应商, 模型）里是否有另一个**非空区间**的已发布版本与本行相交，有就拒绝。相交按空值逐项判断（空端为无穷的半开区间 `[from, to)`），不用哨兵日期，对 `DATETIME` 的任何取值都成立。空区间不参与判定 |
| `trg_provider_price_versions_before_delete` | 一律拒绝 |
| `trg_provider_price_components_before_insert` / `_before_update` / `_before_delete` | 所属版本（更新时新旧两个）不是 `DRAFT` 就拒绝：分量只在草稿阶段可增删改 |

`DRAFT` 的行在 ② 之外，可以任意改（服务层只改 `source_currency`、`source_reference`、`updated_at` 与发布、丢弃时的列）。

**起点为空的发布只在时间线为空时通过**（迁移 0031）：发布的区间都是 `[F, NULL)`，起点为空的发布因此一定是
`[NULL, NULL)`，与任何非空区间都相交、被 ④ 拒绝。于是只有该（供应商, 模型）没有任何区间非空的已发布 / 已退役版本
（没有版本，或只有撤销预约留下的空区间）时，起点为空的发布才通过——与服务层的条件一致，不能在已有版本之前回溯补价。
同理，新发布的版本只能排在所有非空区间之后，插不进中间或退役留下的空档。

迁移 0031 先建 `…_v2`、再删 0013 的 `trg_provider_price_versions_before_update`：新的每一处都不弱于旧的，两个并存时
效果等于新的，所以迁移中途任何一步中断，保护都不弱于 0013。降级按 0013 的原文重建旧触发器、再删 `…_v2` 与 CHECK。
**残余风险**：`TRUNCATE` / `DROP` 是 DDL，不经触发器（与 0006 相同）。

### 锁与写入顺序

- **发布、退役**：`SELECT … FROM ai_providers WHERE id = ? FOR UPDATE`（与 025 改映射同一把锁），拿到锁之后才取
  边界时刻 `t`（服务端当前时间向上取整到下一个整秒）；再 `FOR UPDATE` 读版本行与该（供应商, 模型）的全部已发布
  版本。写完在同一事务里复查区间，再写审计、提交。
  ⚠️ 这把锁是事务的**第一条语句**：版本属于哪个供应商在另一个短事务里查；锁之后对模型、分量、计量类型分量、
  响应里的供应商 / 模型 / 用户的读一律 `FOR SHARE`。MySQL 的 REPEATABLE READ 在事务第一次普通读时建立快照，
  锁前做过普通读的话，锁后的普通读（以及触发器里的完整性子查询）仍读那个快照，看不见等锁期间提交的模型停用
  或分量替换。改草稿同样先 `FOR UPDATE` 版本行，所以与发布串行。
- **计费取价**（T-G / T-H，本任务不接线）：先 `resolve_model`（对供应商行 `FOR SHARE`），再
  `resolve_provider_price`（对版本与分量 `FOR SHARE`），锁持有到计费事务提交。锁顺序：供应商（共享）→ 钱包 →
  租户，价格表不引入新的锁顺序。
- **建草稿、改草稿、丢弃**：不锁供应商行（草稿不参与计费），只 `FOR UPDATE` 版本行。
- **写入顺序**（每一步立刻 flush，数据库的区间触发器与 `open_slot` 唯一索引按行检查）：发布时先截断前一个
  （写 `effective_to`），再把本行从草稿改为已发布；撤销预约时先把被撤销的一行改成空区间，再把前一个恢复为未截断。
  改草稿的分量是整体替换：先删旧分量（flush），再插新分量。

---

## 客户定价规则（spec §15、§16、§74.3；ADR-0008；AIH-TASK-027，迁移 `0014_pricing_rules`）

设计依据：[design/AIH-TASK-027-pricing-rules.md](design/AIH-TASK-027-pricing-rules.md)（设计闸门 #178 v4）
§2「数据库」。三张表：`pricing_rule_locks`、`pricing_rules`、`pricing_rule_components`。接口见 [api.md](api.md) 的
「管理端定价规则」；五级顺序与下落语义见 [pricing-engine.md](pricing-engine.md)。

迁移 `0030_pricing_rule_project_scope`（AIH-TASK-136，设计闸门 #507 v4，
[design/AIH-TASK-136-pricing-project-scope.md](design/AIH-TASK-136-pricing-project-scope.md) §2「数据库」）给
`pricing_rules` 加项目作用域：`project_id` 列与复合外键、八级的两条 CHECK、带项目一段的 `scope_key`，并重建
`trg_pricing_rules_before_update`。⚠️ 本任务只改库：应用的 `PricingScope` 仍是五级（八级的枚举值由 AIH-TASK-137
加入），应用层还建不出、也读不出项目级规则；解析、接口与前端属于 AIH-TASK-138–140。

共同的约定：

- **价格是 MYR 含税价**（ADR-0008）：`rate_amount` 是含税单价，倍数乘出来的是含税计费额。不存税额、不引用税务政策
  版本。倍数与单价只在管理端出现（INV-7）。
- **行永不删除**：规则由触发器拒绝 DELETE（丢弃的草稿也留痕）；外键都是 `RESTRICT`。
- **发布后不可变**：由下面的触发器保证，只在 MySQL 上。SQLite（单元测试）上没有触发器，服务层按同样的规则写。

### `pricing_rule_locks`（单行锁表）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | INT | 主键，不自增；迁移写入唯一一行 `id = 1` |

没有业务字段。发布 / 停用对这一行 `SELECT … FOR UPDATE`，计费对它 `FOR SHARE`（见下「锁顺序」）。之所以不锁供应商
行：「客户默认」「全局默认」两级规则没有供应商；锁租户行又会与计费既有的「钱包 → 租户」顺序相反。触发器保证它恰好
一行。单元测试的 `Base.metadata.create_all` 同样写入这一行（`after_create` 事件，见 `app/models/pricing_rules.py`）。

### `pricing_rules`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库（T-H 把它写进事件快照 `pricing_rule_id`，但不对外） |
| `public_id` | CHAR(36) | 非空，唯一（`uq_pricing_rules_public_id`） |
| `priority_scope` | VARCHAR(32) | 非空，`CHECK IN ('PROJECT_PROVIDER_MODEL','PROJECT_PROVIDER','PROJECT','CUSTOMER_PROVIDER_MODEL','CUSTOMER_PROVIDER','CUSTOMER','GLOBAL_PROVIDER_MODEL','GLOBAL')`（八级，从高到低；三个项目级由 0030 加入，排在 §16 的五级之前） |
| `tenant_id` | BIGINT | 可空；外键 → `tenants(id)` `RESTRICT`（`fk_pricing_rules_tenant`） |
| `project_id` | BIGINT | 可空（0030，列序紧接 `tenant_id`）；只有三个项目级非空。复合外键 `(project_id, tenant_id)` → `projects(id, tenant_id)` `RESTRICT`（`fk_pricing_rules_project`，子表索引 `ix_pricing_rules_project`）：项目级规则的项目一定属于同一租户（INV-8）；`project_id` 为 NULL 时 MySQL 不检查这条外键，非项目级规则不受影响；有规则的项目删不掉 |
| `provider_id` | BIGINT | 可空；外键 → `ai_providers(id)` `RESTRICT`（`fk_pricing_rules_provider`） |
| `model_id` | BIGINT | 可空；复合外键 `(model_id, provider_id)` → `ai_models(id, provider_id)` `RESTRICT`（`fk_pricing_rules_model`）：规则只能挂在同一供应商的模型上。子表索引 `ix_pricing_rules_model` |
| `strategy` | VARCHAR(16) | 非空，`CHECK IN ('MARKUP','FIXED_RATE')` |
| `markup_multiplier` | DECIMAL(20,8) | 可空；只有 MARKUP 有且 > 0 |
| `status` | VARCHAR(16) | 非空，`CHECK IN ('DRAFT','PUBLISHED','RETIRED','DISCARDED')`；`DISCARDED` 是 §74.3 之外补的 |
| `effective_from` | DATETIME | 可空；草稿为空。`NULL` 另一种含义只有一处：`GLOBAL` 范围第一条、未指定生效时刻 = 「一直以来」 |
| `effective_to` | DATETIME | 可空；`NULL` = 仍生效（或尚未发布） |
| `scope_key` | VARCHAR(128)，STORED 生成列 | `CONCAT(priority_scope, ':', COALESCE(tenant_id, 0), ':', COALESCE(project_id, 0), ':', COALESCE(provider_id, 0), ':', COALESCE(model_id, 0))`（0030 加了项目一段；最长 106 个字符）：把「同一范围」变成一个非空值，绕开 MySQL 唯一约束不管 NULL 的问题；同一客户两个项目的规则是两个范围，各有自己的时间线。0030 之前的行只多出一段 `:0`。只读。SQLite 上用 `\|\|` 写同一个值（`CONCAT` 要 SQLite 3.44） |
| `open_slot` | INT，STORED 生成列 | `CASE WHEN status = 'PUBLISHED' AND effective_to IS NULL THEN 1 END`；只读 |
| `created_by` | BIGINT | 非空；外键 → `users(id)` `RESTRICT`（`fk_pricing_rules_created_by`） |
| `approved_by` | BIGINT | 可空；发布人；外键 → `users(id)` `RESTRICT`（`fk_pricing_rules_approved_by`） |
| `created_at` / `updated_at` | DATETIME | 非空 |
| `approved_at` | DATETIME | 可空；发布时刻 |

- `ck_pricing_rules_scope_columns`：**范围与四列的 NULL 组合一一对应**（§74.3「不能有含糊的 NULL 组合」；0030 起
  八级），八级之外的组合写不进去：

  | 级 | `tenant_id` | `project_id` | `provider_id` | `model_id` |
  | --- | --- | --- | --- | --- |
  | `PROJECT_PROVIDER_MODEL` | 非空 | 非空 | 非空 | 非空 |
  | `PROJECT_PROVIDER` | 非空 | 非空 | 非空 | NULL |
  | `PROJECT` | 非空 | 非空 | NULL | NULL |
  | `CUSTOMER_PROVIDER_MODEL` | 非空 | NULL | 非空 | 非空 |
  | `CUSTOMER_PROVIDER` | 非空 | NULL | 非空 | NULL |
  | `CUSTOMER` | 非空 | NULL | NULL | NULL |
  | `GLOBAL_PROVIDER_MODEL` | NULL | NULL | 非空 | 非空 |
  | `GLOBAL` | NULL | NULL | NULL | NULL |
- `ck_pricing_rules_markup`：`(strategy = 'MARKUP' AND markup_multiplier IS NOT NULL AND markup_multiplier > 0)
  OR (strategy = 'FIXED_RATE' AND markup_multiplier IS NULL)`。
- `ck_pricing_rules_unpublished` / `_approved` / `_period`：与 `provider_price_versions` 同一写法（草稿与丢弃的草稿没有
  区间与发布人；发布过的有发布人；区间不倒置，唯一的空区间 `[F, F)` 在 `RETIRED` 上）。
- `ck_pricing_rules_retired_end`（v4）：`status <> 'RETIRED' OR effective_to IS NOT NULL`，停用必有尽头。没有尽头的
  `RETIRED` 行会一直被解析命中，并让该范围之后的发布都撞上区间不重叠触发器。
- **唯一索引 `(scope_key, open_slot)`**（`ux_pricing_rules_open_slot`）：同一范围至多一条未截断的已发布规则（全局
  范围也是：`scope_key` 非空；0030 随新的 `scope_key` 重建）。
- 唯一约束 `(id, strategy)`（`uq_pricing_rules_id_strategy`）：只为分量表的复合外键。
- 索引 `ix_pricing_rules_resolve (priority_scope, tenant_id, provider_id, model_id, effective_from)`：解析时逐级查
  （0030 不改：项目级的查询按这个前缀落到该客户的项目级规则，再按 `project_id` 过滤）。
- **迁移 0030 的升级与降级**：都分步、可重跑，先判断是否已完成（完成就不发任何 DDL）；其间用两个只 SIGNAL 的隔离
  触发器 `trg_pricing_rules_migration_guard_insert` / `_update`（`PRECEDES` 排在主触发器之前，消息
  `pricing_rules is being migrated`）拒绝对本表的一切 INSERT 与 UPDATE，全部 DDL 完成后才删掉。库里还留着隔离触发器，
  就说明迁移没有完成，重跑即可补完。⚠️ **表里有项目级规则（`project_id` 非空或 `priority_scope` 为三个项目级之一）
  时降级被拒**：这些规则可能已被用量事件的 `pricing_rule_id` 引用（INV-6），只能前滚修复；`--sql` 离线降级一律被拒。

### `pricing_rule_components`（只属于 FIXED_RATE 规则）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `pricing_rule_id` | BIGINT | 非空 |
| `strategy` | VARCHAR(16) | 非空，`CHECK = 'FIXED_RATE'`；复合外键 `(pricing_rule_id, strategy)` → `pricing_rules(id, strategy)` `ON DELETE RESTRICT ON UPDATE RESTRICT`（`fk_pricing_rule_components_rule`，子表索引 `ix_pricing_rule_components_rule`）：**MARKUP 规则在数据库层挂不上分量**；有分量的草稿改不成 MARKUP（服务层先删分量） |
| `usage_meter_component_id` | BIGINT | 非空；外键 → `usage_meter_components(id)` `RESTRICT`（`fk_pricing_rule_components_meter_component`）。§74.3 的 `meter_type_id`、`component_code`、`unit` 由它唯一确定 |
| `unit_quantity` | DECIMAL(20,8) | 非空，`CHECK > 0` |
| `rate_amount` | DECIMAL(20,8) | 非空，`CHECK > 0`；**MYR 含税单价** |
| `currency` | CHAR(3) | 非空，`CHECK = 'MYR'` |
| `created_at` | DATETIME | 非空 |

- 唯一约束 `(pricing_rule_id, usage_meter_component_id)`（`uq_pricing_rule_components_rule_component`）。
- **完整性**（FIXED_RATE 发布时）：至少一个分量；凡是出现的计量类型，它在 `usage_meter_components` 里的全部分量
  都必须出现。服务层校验并列出缺的分量，发布跃迁上的触发器兜底。

### 触发器（迁移 0014 建，只在 MySQL 上）

写法与权限预检照迁移 0006。拒绝一律 `SIGNAL SQLSTATE '45000'`（MySQL 错误号 1644）。

| 触发器 | 做什么 |
| --- | --- |
| `trg_pricing_rule_locks_before_insert` | 表里已有一行时拒绝 |
| `trg_pricing_rule_locks_before_delete` | 一律拒绝 |
| `trg_pricing_rule_locks_before_update` | BEFORE UPDATE（迁移 0016，一律拒绝）：不许把锁行改走（改 `id`、`SET id = 1` 这种不改值的写法都拒绝），否则 ④ 的 `WHERE id = 1 FOR UPDATE` 会静默锁不到行（AIH-TASK-045，设计闸门 #200 v1）；错误文本与上两个相同。锁定读不是 UPDATE，不触发 |
| `trg_pricing_rules_before_insert` | `status` 不是 `DRAFT` 就拒绝：规则只能以草稿进入，发布跃迁上的检查因此绕不过去 |
| `trg_pricing_rules_before_update_v2`（迁移 0032，AIH-TASK-146，设计闸门 #539 v1；替换 0030 同名重建的 `trg_pricing_rules_before_update`，正文由它改 P1–P5 得到） | ① `RETIRED` 与 `DISCARDED` 是终态，任何改动都拒绝（P1；0030 只拒绝 `DISCARDED`）；草稿只能改成 `DRAFT` / `PUBLISHED` / `DISCARDED`（设计 §4 的状态表；不许直接 `DRAFT → RETIRED` 绕过 ③）；`DRAFT → PUBLISHED` 时 `effective_to` 必须为空（P2，发布不带尽头）；② `PUBLISHED` 的行（P3：不再覆盖 `RETIRED`，它已由 ① 整体拒绝）除 `effective_to`、`status`（只许 `PUBLISHED → RETIRED`）与 `updated_at` 外任何列变化都拒绝（含 `project_id`）；`effective_to` 只许按三种方式变（P5）：空 → 有值（截断，或停用时写尽头）、有值 → 空且状态不变（恢复为未截断），`PUBLISHED → RETIRED` 只许未截断的；③ `DRAFT → PUBLISHED` 且 `FIXED_RATE` 时：至少一个分量，且出现的计量类型的全部分量都在；④ 新状态是 `PUBLISHED` / `RETIRED` 且区间或状态有变化时：先 `SELECT … FROM pricing_rule_locks WHERE id = 1 FOR UPDATE`（与服务层发布同一把锁），再查同一 `scope_key` 里是否有另一个**非空区间**的已发布规则与本行相交，有就拒绝；相交按空值逐项判断（空端为无穷的半开区间 `[from, to)`），不用哨兵日期，对 `DATETIME` 的任何取值都成立（P4）；空区间不参与判定；⑤ 同一把锁内，`DRAFT → PUBLISHED` 且 `effective_from` 为空时：只许 `GLOBAL` 范围、且该范围没有任何 `PUBLISHED` / `RETIRED` 行（含撤销的预约留下的空区间），否则拒绝（v4：「一直以来」只给全局默认的第一条）。合起来：发布的区间都是 `[S, NULL)` 或 `[NULL, NULL)`，只能排在该范围所有非空区间之后，插不进中间、停用留下的空档或最早一条之前。迁移 0032 先建 `…_v2`、再删旧的（两个并存时效果等于新的，中途中断保护不弱于迁移之前），不改任何行；降级按 0030 的原文重建旧触发器、再删 `…_v2` |
| `trg_pricing_rules_before_delete` | 一律拒绝 |
| `trg_pricing_rule_components_before_insert` / `_before_update` / `_before_delete` | 所属规则（更新时新旧两个）不是 `DRAFT` 就拒绝 |

⚠️ MySQL 的触发器不能用 `NEW` / `OLD` 引用生成列，所以 ④ 按 `scope_key` 的定义现算出本行的键，与另一行存下的
`scope_key` 比较；② 也不比两个生成列（它们只由被比较的列算出）。**残余风险**：`TRUNCATE` / `DROP` 是 DDL，不经
触发器（与 0006 相同）。

### 锁顺序与写入顺序

- **发布、停用**：事务的第一条语句是 `SELECT … FROM pricing_rule_locks WHERE id = 1 FOR UPDATE`，拿到锁之后才取
  边界时刻 `t`（服务端当前时间向上取整到下一个整秒）；再 `FOR UPDATE` 读规则行与该范围的全部已发布规则；对租户、
  供应商、模型、分量、计量类型分量与用户的读一律 `FOR SHARE`（不读 REPEATABLE READ 在锁前建立的快照）。写完在同一
  事务里复查区间，再写审计、提交。发布路径只拿这一把锁，不形成环。
- **计费**（T-G / T-H，本任务不接线）：**供应商（S）→ 定价规则锁（S）→ 钱包 → 租户**。`resolve_model` 对供应商行
  `FOR SHARE`；之后 `lock_pricing_rules_shared` 对 `pricing_rule_locks` 取 `FOR SHARE`，持有到计费事务提交；价格与
  规则的解析都是 `FOR SHARE`。共享锁之间不冲突，计费事务彼此不阻塞；只有低频的发布 / 停用会让计费等一下。
- **建草稿、改草稿、丢弃**：不拿规则锁（草稿不参与计费），只 `FOR UPDATE` 规则行；与发布同一条规则串行。
- **写入顺序**（每一步立刻 flush，区间触发器与 `open_slot` 唯一索引按行检查）：发布时先截断前一条（写
  `effective_to`），再把本行从草稿改为已发布；撤销预约时先把被撤销的一行改成空区间，再把前一条恢复为未截断。改草稿：
  先删旧分量（改成 MARKUP 时复合外键要求分量先没了），再改策略与倍数（同一条 UPDATE，CHECK 要求两者一致），最后插入
  新分量。

---

## FX 汇率（spec §17.1、§74.2；ADR-0005；AIH-TASK-028，迁移 `0015_fx_rates`）

设计依据：[design/AIH-TASK-028-fx-rates.md](design/AIH-TASK-028-fx-rates.md)（设计闸门 #183 v3）§2「数据库」与 §8。
三张表：`fx_rate_locks`、`fx_rate_versions`、`fx_fetch_attempts`。AIH-TASK-028 是设计 §11 的 F1，只建表、约束与触发器；
发布 / 退役规则与 `resolve_fx_rate`（AIH-TASK-039）、BNM 拉取（AIH-TASK-040）、管理端接口（AIH-TASK-041）、告警接口
（AIH-TASK-042）都在后续任务里。

共同的约定：

- **`rate` 是 1 单位 `base_currency` 等于多少 MYR**，DECIMAL(24,10)，精确、不舍入（BNM 按 `unit` 报价，入库前除以
  `unit`，要求 10 位小数内精确）。
- **行永不删除**：版本由触发器拒绝 DELETE（丢弃的草稿也留痕），拉取记录只增；外键都是 `RESTRICT`。
- **发布后不可变**：由下面的触发器保证，只在 MySQL 上。SQLite（单元测试）上没有触发器，服务层按同样的规则写。
- **币种格式**（`^[A-Z]{3}$`）只在应用层校验，数据库不做正则 CHECK（设计 v3：MySQL 的 `REGEXP` 在默认排序规则下不分
  大小写，SQLite 没有 `REGEXP`；与 `provider_price_versions.source_currency` 相同）。

### `fx_rate_locks`（单行锁表）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | INT | 主键，不自增；迁移写入唯一一行 `id = 1` |

没有业务字段。发布 / 退役对这一行 `SELECT … FOR UPDATE`（主事务的第一条语句），计费对它 `FOR SHARE`（见下「锁顺序」）；
区间不重叠触发器同样先对它 `FOR UPDATE`，把绕过服务的直接写入也串行起来。触发器保证它恰好一行。单元测试的
`Base.metadata.create_all` 同样写入这一行（`after_create` 事件，见 `app/models/fx_rates.py`）。

### `fx_rate_versions`（§74.2）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库（T-H 把它写进事件快照 `fx_rate_version_id`，但不对外） |
| `public_id` | CHAR(36) | 非空，唯一（`uq_fx_rate_versions_public_id`） |
| `base_currency` | CHAR(3) | 非空，`CHECK <> 'MYR'` |
| `quote_currency` | CHAR(3) | 非空，`CHECK = 'MYR'`（§17.1） |
| `rate` | DECIMAL(24,10) | 非空，`CHECK > 0` |
| `source` | VARCHAR(16) | 非空，`CHECK IN ('BNM','MANUAL')`（ADR-0005 §1、§2） |
| `source_reference` | VARCHAR(255) | 非空。BNM：`data.gov.my:exchangerates_daily_1200:<ccy>:<报价日>:middle`，直连 BNM 时是 `bnm:exchange-rate:<ccy>:<报价日>:session=1200:middle_rate:unit=<n>`；手工：录入者写出处 |
| `source_quote_date` | DATE | 可空；BNM 的报价日（吉隆坡日期），手工录入可空 |
| `observed_at` | DATETIME | 非空。BNM：报价日 12:00 吉隆坡 = 当日 04:00 UTC；手工：录入者给出的观测时刻 |
| `status` | VARCHAR(16) | 非空，`CHECK IN ('DRAFT','PUBLISHED','RETIRED','DISCARDED')`；`DISCARDED` 是 §74.2 之外补的 |
| `effective_from` | DATETIME | 可空；草稿为空。`NULL` 另一种含义：「一直以来」，只可能出现在该币种对时间线为空时的发布 |
| `effective_to` | DATETIME | 可空；`NULL` = 仍生效（或尚未发布） |
| `open_slot` | INT，STORED 生成列 | `CASE WHEN status = 'PUBLISHED' AND effective_to IS NULL THEN 1 END`：未截断的已发布版本为 1，**其余一律为 `NULL`**（不是 0，否则第二条非开放行就撞唯一索引）；只读 |
| `created_by` | BIGINT | 可空（BNM 拉取为空，系统）；外键 → `users(id)` `RESTRICT`（`fk_fx_rate_versions_created_by`） |
| `approved_by` | BIGINT | 可空；发布人，系统自动发布的为空；外键 → `users(id)` `RESTRICT`（`fk_fx_rate_versions_approved_by`） |
| `approved_at` | DATETIME | 可空；发布时刻 |
| `created_at` / `updated_at` | DATETIME | 非空 |

- **唯一索引 `(base_currency, quote_currency, open_slot)`**（`ux_fx_rate_versions_open_slot`）：一个币种对至多一个未截断
  的已发布版本。
- **唯一约束 `(base_currency, quote_currency, source, source_quote_date)`**（`uq_fx_rate_versions_quote_date`）：同一报价日
  的 BNM 版本只有一条，并发拉取由它决出一条草稿（输家记 `NO_NEW_QUOTE`）；丢弃的 BNM 草稿也占着这个报价日。约束含
  `source`，所以同日的手工版本不与 BNM 版本冲突；但带报价日的手工版本同样按（币种对、来源、报价日）唯一，两条同日的
  手工版本会冲突。只有报价日为 `NULL` 的行不受限（MySQL 唯一约束不管 `NULL`；设计 §2 的手工录入接口不收报价日，写入的
  就是 `NULL`）。
- 设计 §2 的 CHECK 1–5：
  1. `ck_fx_rate_versions_unpublished`：`DRAFT` / `DISCARDED` 没有区间、没有发布人与发布时刻
  2. `ck_fx_rate_versions_approved`：`PUBLISHED` / `RETIRED` 必有发布时刻；必有发布人，只有
     `source = 'BNM'` 的可以没有（系统自动发布，迁移 `0043_fx_auto_publish`）
  3. `ck_fx_rate_versions_period`：区间不倒置；空区间 `[F, F)` 只能出现在 `RETIRED` 行上（撤销的预约、同一秒里发布又退役）
  4. `ck_fx_rate_versions_retired_end`：`status <> 'RETIRED' OR effective_to IS NOT NULL`，停用必有尽头
  5. `ck_fx_rate_versions_bnm_quote_date`：`source <> 'BNM' OR source_quote_date IS NOT NULL`

### `fx_fetch_attempts`（只增）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `base_currency` | CHAR(3) | 非空 |
| `source` | VARCHAR(16) | 非空，`CHECK = 'BNM'` |
| `requested_date` | DATE | 非空；向 BNM 要的报价日（吉隆坡当天） |
| `outcome` | VARCHAR(32) | 非空，`CHECK IN ('NEW_DRAFT','NO_NEW_QUOTE','NO_QUOTE_FOR_DATE','FAILED')`。`NO_QUOTE_FOR_DATE` 有 17 个字符，所以不是 16（设计 v3）。前三个都是成功 |
| `quote_date` | DATE | 可空；取到报价时的报价日 |
| `error_code` | VARCHAR(64) | 可空；`FAILED` 时 `TIMEOUT` / `HTTP_<status>` / `BAD_PAYLOAD` / `UNIT_NOT_EXACT` / `NETWORK`；`NO_NEW_QUOTE` 时可为 `QUOTE_CHANGED`。不存响应体 |
| `fx_rate_version_id` | BIGINT | 可空；`NEW_DRAFT` 时指向新草稿；外键 → `fx_rate_versions(id)` `RESTRICT`（`fk_fx_fetch_attempts_version`） |
| `attempted_at` | DATETIME | 非空 |

- `ck_fx_fetch_attempts_outcome_columns`（设计 v3，按 `outcome` 的列组合）：`NEW_DRAFT` 有报价日与版本、无错误码；
  `NO_NEW_QUOTE` 有报价日、无版本、错误码为空或 `QUOTE_CHANGED`；`NO_QUOTE_FOR_DATE` 三列都空；`FAILED` 有错误码、无
  报价日与版本。
- 索引 `ix_fx_fetch_attempts_currency_time (base_currency, attempted_at)`：`fx_fetch` 告警维度按币种查最近 72 小时。

### 触发器（迁移 0015 建，只在 MySQL 上）

写法与权限预检照迁移 0006。拒绝一律 `SIGNAL SQLSTATE '45000'`（MySQL 错误号 1644）。

| 触发器 | 做什么 |
| --- | --- |
| `trg_fx_rate_locks_before_insert` | 表里已有一行时拒绝 |
| `trg_fx_rate_locks_before_delete` | 一律拒绝 |
| `trg_fx_rate_locks_before_update` | BEFORE UPDATE（迁移 0016，一律拒绝）：不许把锁行改走（改 `id`、`SET id = 1` 这种不改值的写法都拒绝），否则 ⑤ 的 `WHERE id = 1 FOR UPDATE` 会静默锁不到行（AIH-TASK-045，设计闸门 #200 v1）；错误文本与上两个相同。锁定读不是 UPDATE，不触发 |
| `trg_fx_rate_versions_before_insert` | `status` 不是 `DRAFT` 就拒绝：版本只能经「草稿 → 发布」进入已发布，发布跃迁上的检查因此绕不过去 |
| `trg_fx_rate_versions_before_update_v2`（迁移 0033，AIH-TASK-147，设计闸门 #539 v1；替换 0015 的 `trg_fx_rate_versions_before_update`，正文由它改 P4、P5 得到） | ① `RETIRED`、`DISCARDED` 的行拒绝任何改动（v2 收紧：`RETIRED` 的尽头也不许改，否则能把已退役版本的尽头清空或改短）；② 草稿只能改成 `DRAFT` / `PUBLISHED` / `DISCARDED`（不许直接 `DRAFT → RETIRED`）；③ `DRAFT → PUBLISHED` 时 `effective_to` 必须为空（新发布的版本永远是时间线末尾、未截断）；④ `PUBLISHED` 的行除 `effective_to`、`status`（只许 `PUBLISHED → RETIRED`）与 `updated_at` 外任何列变化都拒绝；`effective_to` 只许按三种方式变（P5）：空 → 有值（截断，或停用时写尽头）、有值 → 空且状态不变（恢复为未截断），`PUBLISHED → RETIRED` 只许未截断的；⑤ 新状态是 `PUBLISHED` / `RETIRED` 且区间或状态有变化时：先 `SELECT … FROM fx_rate_locks WHERE id = 1 FOR UPDATE`，本行为空区间时到此为止，否则查同一币种对里是否有另一个**非空区间**的 `PUBLISHED` / `RETIRED` 版本与本行相交，有就拒绝；相交按空值逐项判断（空端为无穷的半开区间 `[from, to)`），不用哨兵日期，对 `DATETIME` 的任何取值都成立（P4；0015 的 `'1000-01-01'` / `'9999-12-31'` 在已有区间起于 `9999-12-31 00:00:00` 时漏判）。迁移 0033 先建 `…_v2`、再删旧的（两个并存时效果等于新的，中途中断保护不弱于迁移之前），不改任何行；降级按 0015 的原文重建旧触发器、再删 `…_v2` |
| `trg_fx_rate_versions_before_delete` | 一律拒绝 |
| `trg_fx_fetch_attempts_before_update` / `_before_delete` | 一律拒绝（只增） |

③ 加 ⑤ 使**起点为空的版本只可能在该币种对的时间线为空时产生**（起点、尽头都为空的区间与任何非空区间都相交）：直接写库
无法在已有版本之后发布一个「一直以来」的版本，也无法把版本插进时间线中间或退役留下的空档。⚠️ MySQL 的触发器不能用
`NEW` / `OLD` 引用生成列，所以 ④ 不比 `open_slot`（它只由被比较的列算出）。锁的结果用局部变量接（设计写的是 `@lock_id`
会话变量），语义相同、不污染会话。**数据库不拦的**（设计 §2）：直接写库写入一个过去的**具体**起点 —— 拦它要比较应用
时钟与数据库时钟，两者不同源，`t` 只由服务层在锁后取。**残余风险**：`TRUNCATE` / `DROP` 是 DDL，不经触发器（与 0006
相同）。

### 锁顺序与写入顺序

- **发布、退役**（AIH-TASK-039）：事务的第一条语句是 `SELECT … FROM fx_rate_locks WHERE id = 1 FOR UPDATE`，拿到锁之后
  才取 `t`，之后全是加锁读。发布路径只拿这一把锁，不形成环。
- **计费**（T-G / T-H 在计费事务里调用）：**供应商（S）→ FX（S）→ 定价规则（S）→ 钱包 → 租户**。`resolve_model` 对供应商
  行 `FOR SHARE`；之后对 `fx_rate_locks` 取 `FOR SHARE`、`resolve_fx_rate` 加锁读，再对 `pricing_rule_locks` 取
  `FOR SHARE`；都持有到计费事务提交。共享锁之间不冲突，计费事务彼此不阻塞；只有低频的发布 / 退役会让计费等一下。
- **建草稿、改草稿、丢弃**：不拿全局锁（草稿不参与计费），只 `FOR UPDATE` 版本行。
- **写入顺序**（区间触发器与 `open_slot` 唯一索引按行检查，服务层每一步立刻 flush）：发布时先截断前一个（写
  `effective_to`），再把本行从草稿改为已发布；撤销预约时先把被撤销的一行改成空区间的 `RETIRED`，再把前一个恢复为
  未截断（只有它仍是 `PUBLISHED`、尽头等于被撤销行的起点时）。

---

## 税务政策（spec §45、§45.1、§74.9；ADR-0008；AIH-TASK-077，迁移 `0022_tax_policy`）

设计依据：[design/AIH-TASK-077-tax-policy.md](design/AIH-TASK-077-tax-policy.md)（设计闸门 #332 v3）§2「数据库」与 §8。
两张表：`tax_policy_locks`、`tax_policy_versions`，写法照 FX 汇率的表。AIH-TASK-077 只建表、约束与触发器，迁移**不写任何
政策**；首条政策的发布服务与 `resolve_tax_policy`（AIH-TASK-078）、一次性发布的运维命令（AIH-TASK-079）都在后续任务里。
MySQL 上的行为由 `tests/backend/test_tax_policy_db.py`（AIH-TASK-080）逐条验证。

共同的约定：

- **`rate` 是小数**（0.08 = 8%），DECIMAL(9,6)，可空：未注册 SST、不收税时为 `NULL`（首条政策就是 `NULL`，ADR-0008 第 5
  节）。整数部分留 3 位，是为了让「把 8% 录成 `8`」落在有名字的 CHECK 上（MySQL 3819），而不是列宽错误。
- **行永不删除**：版本由触发器拒绝 DELETE；外键都是 `RESTRICT`，被引用的审批人账号只能停用、不能删除。
- **发布后不可变**：由下面的触发器保证，只在 MySQL 上。SQLite（单元测试）上没有触发器，服务层按同样的规则写。
- **`treatment_json` 的形状**（四个键、`document_notice` 两句话）只在应用层校验（设计 §2、§9）：MySQL 与 SQLite 写不出同一条
  JSON CHECK。数据库只保证是合法 JSON，外加发布跃迁上触发器 ③b 的税务一致性。

### `tax_policy_locks`（单行锁表）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | INT | 主键，不自增；迁移写入唯一一行 `id = 1` |

没有业务字段。服务层发布对这一行 `SELECT … FOR UPDATE`（主事务的第一条语句）；版本表的区间不重叠触发器同样先对它
`FOR UPDATE`，把绕过服务的直接写入也串行起来。三个触发器保证它恰好一行、不被改写。单元测试的
`Base.metadata.create_all` 同样写入这一行（`after_create` 事件，见 `app/models/tax_policy.py`）。

### `tax_policy_versions`（§74.9）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库（Phase 4 的 `payments.tax_policy_version_id` 引用它，但不对外） |
| `public_id` | CHAR(36) | 非空，唯一（`uq_tax_policy_versions_public_id`） |
| `jurisdiction` | VARCHAR(16) | 非空，`CHECK IN ('MY')`（`ck_tax_policy_versions_jurisdiction`）；没有写入方的取值不预先加 |
| `policy_type` | VARCHAR(16) | 非空，`CHECK IN ('SST')`（`ck_tax_policy_versions_policy_type`） |
| `rate` | DECIMAL(9,6) | 可空，`CHECK rate IS NULL OR (rate >= 0 AND rate < 1)`（`ck_tax_policy_versions_rate`） |
| `treatment_json` | JSON | 非空；`schema_version`、`sst_registered`、`tax_charged`、`document_notice`（`zh` / `en`），形状在应用层校验 |
| `status` | VARCHAR(16) | 非空，`CHECK IN ('DRAFT','PUBLISHED','RETIRED')`（`ck_tax_policy_versions_status`）；spec §74.9 的三个值，**没有 `DISCARDED`**（设计 §9） |
| `effective_from` | DATETIME | 可空；草稿为空。与汇率不同，**发布过的必有具体起点**，没有「一直以来」 |
| `effective_to` | DATETIME | 可空；`NULL` = 仍生效（或尚未发布）。区间半开 `[from, to)`，不带时区的 UTC |
| `open_slot` | INT，STORED 生成列 | `CASE WHEN status = 'PUBLISHED' AND effective_to IS NULL THEN 1 END`（与 `fx_rate_versions` 逐字相同）：未截断的已发布版本为 1，**其余一律为 `NULL`**；只读 |
| `source_reference` | VARCHAR(255) | 非空；政策出处，纯文本，不写链接 |
| `created_by` | BIGINT | **非空**（政策只能由人建，没有系统写入方）；外键 → `users(id)` `RESTRICT`（`fk_tax_policy_versions_created_by`） |
| `approved_by` | BIGINT | 可空；发布人；外键 → `users(id)` `RESTRICT`（`fk_tax_policy_versions_approved_by`） |
| `approved_at` | DATETIME | 可空；发布时刻 |
| `created_at` / `updated_at` | DATETIME | 非空 |

- **唯一索引 `(jurisdiction, policy_type, open_slot)`**（`ux_tax_policy_versions_open_slot`）：一个（辖区, 政策类型）至多一个
  未截断的已发布版本。前缀也服务按时刻解析的查询，不另建索引（表永远只有个位数的行）。
- 九条 CHECK（条件文本是 `app/models/tax_policy.py` 的常量，迁移里逐字冻结一份，`test_migrations.py` 比对两边）：前四条见上表，
  另外五条：
  1. `ck_tax_policy_versions_unpublished`：`DRAFT` 没有区间、没有发布人与发布时刻
  2. `ck_tax_policy_versions_approved`：`PUBLISHED` / `RETIRED` 必有发布人与发布时刻
  3. `ck_tax_policy_versions_published_start`：`PUBLISHED` / `RETIRED` 必有起点
  4. `ck_tax_policy_versions_period`：区间不倒置；空区间 `[F, F)` 只能出现在 `RETIRED` 行上（与汇率逐字相同）
  5. `ck_tax_policy_versions_retired_end`：`status <> 'RETIRED' OR effective_to IS NOT NULL`，停用必有尽头
- ⚠️ `ck_tax_policy_versions_status` 在 MySQL 上**经 DML 不可达**：写入 `DISCARDED` 之类的状态时，BEFORE INSERT 触发器与
  BEFORE UPDATE 的 ② 先拒绝（1644）。它在 SQLite 上是唯一的拦截。

### 触发器（迁移 0022 建，只在 MySQL 上）

写法与权限预检照迁移 0015（预检在任何 DDL 之前）。拒绝一律 `SIGNAL SQLSTATE '45000'`（MySQL 错误号 1644）。

| 触发器 | 做什么 |
| --- | --- |
| `trg_tax_policy_locks_before_insert` | 表里已有一行时拒绝 |
| `trg_tax_policy_locks_before_update` | 一律拒绝（照 0016：不许把锁行改走，否则 ⑤ 的 `WHERE id = 1 FOR UPDATE` 会静默锁不到行）；锁定读不是 UPDATE，不触发 |
| `trg_tax_policy_locks_before_delete` | 一律拒绝 |
| `trg_tax_policy_versions_before_insert` | `status` 不是 `DRAFT` 就拒绝：版本只能经「草稿 → 发布」进入已发布，发布跃迁上的检查因此绕不过去 |
| `trg_tax_policy_versions_before_update_v2`（迁移 0034，AIH-TASK-148，设计闸门 #539 v1；替换 0022 的 `trg_tax_policy_versions_before_update`，正文由它改 P4、P5 得到） | 按顺序：① `RETIRED` 的行拒绝任何改动（终态，尽头也不许改）；② 草稿只能改成 `DRAFT` / `PUBLISHED`（不许 `DRAFT → RETIRED`）；③ `DRAFT → PUBLISHED` 时 `effective_to` 必须为空（新发布的版本永远是时间线末尾、未截断）；③b **发布跃迁上的税务一致性**（设计 v2）：`treatment_json` 的 `sst_registered`、`tax_charged` 必须都是 JSON 布尔，未注册（`sst_registered = false`）不得收税（`tax_charged = true`），不收税 ⇔ `rate IS NULL`，任一不满足就拒绝；④ `PUBLISHED` 的行除 `effective_to`、`status`（只许 `PUBLISHED → RETIRED`）与 `updated_at` 外任何列变化都拒绝（`treatment_json` 按 JSON 值比较，键顺序不同而值相同不算改动）；`effective_to` 只许按三种方式变（P5）：空 → 有值（截断，或停用时写尽头）、有值 → 空且状态不变（恢复为未截断），`PUBLISHED → RETIRED` 只许未截断的；⑤ 新状态是 `PUBLISHED` / `RETIRED` 且起点、尽头或状态有变化时：先 `SELECT … FROM tax_policy_locks WHERE id = 1 FOR UPDATE`，本行为空区间时到此为止，否则查同一（辖区, 政策类型）里是否有另一个**非空区间**的 `PUBLISHED` / `RETIRED` 版本与本行相交，有就拒绝；相交按空值逐项判断（空端为无穷的半开区间 `[from, to)`），不用哨兵日期，对 `DATETIME` 的任何取值都成立（P4；0022 的 `'1000-01-01'` / `'9999-12-31'` 在已有区间起于 `9999-12-31 00:00:00` 时漏判）。迁移 0034 先建 `…_v2`、再删旧的（两个并存时效果等于新的，中途中断保护不弱于迁移之前），不改任何行；降级按 0022 的原文重建旧触发器、再删 `…_v2` |
| `trg_tax_policy_versions_before_delete` | 一律拒绝：版本会被支付、收据、对账单的快照永久引用（INV-6） |

③b 只查两个标志与 `rate` 的关系，不查 `document_notice` 等其余形状（那些在应用层）；已发布行之后不能再改这三处（④），所以只在
发布跃迁上查一次就覆盖了全部已发布行。⚠️ MySQL 的触发器不能用 `NEW` / `OLD` 引用生成列，所以 ④ 不比 `open_slot`（它只由被
比较的列算出）。锁的结果用局部变量接。截断、退役与空区间今天没有写入方（服务层只走「插入草稿 → 发布」），与汇率表同构地
写进触发器，留给以后的管理端路径。**数据库不拦的**（设计 §2）：直接写库把政策发布成一个任意的过去起点。**残余风险**：
`TRUNCATE` / `DROP` 是 DDL，不经触发器（与 0006 / 0015 / 0016 相同）。

### 锁与写入顺序

- **发布首条政策**（AIH-TASK-078）：一个事务，第一条语句是 `SELECT … FROM tax_policy_locks WHERE id = 1 FOR UPDATE`，之后全是
  加锁读；表里已有任何一行就拒绝。插入草稿、写审计、草稿改为 `PUBLISHED [2026-10-16T16:00:00, NULL)`、事务内复查、再写审计，
  同一事务提交。发布路径只拿这一把锁。
- **读取**（Phase 4 的消费方）：在调用方的事务里对版本行加锁读（`FOR SHARE`）；消费方与发布之间是否另取共享锁，由第一个消费方的
  设计闸门决定（设计 §2「对下游任务的契约」）。
- **降级**：版本表有任何一行时，迁移 0022 的 `downgrade` 在任何 DDL 之前拒绝；生产只前滚。

---

## AI 模块（AIH-TASK-056，迁移 `0021_ai_module`）

### `ai_client_keys`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `tenant_id` / `project_id` | BIGINT | 非空；复合外键 → `projects(id, tenant_id)`，`RESTRICT` |
| `client_id` | VARCHAR(40) `utf8mb4_0900_bin` | 非空，唯一；非机密调用方标识 |
| `token_sha256` | CHAR(64) `ascii_bin` | 非空；Bearer token 的 SHA-256 摘要，不存明文 |
| `status` | VARCHAR(16) | 非空；`ACTIVE` / `REVOKED`，CHECK |
| `created_at` / `revoked_at` | DATETIME | 前者非空，后者可空；CHECK 保证仅 `REVOKED` 有吊销时刻 |

索引：`ix_ai_client_keys_project_id (project_id)`。行不删除，吊销只改状态。每个项目至多两把
`ACTIVE` 密钥由服务函数在项目行锁内保证，数据库不强制。

### `ai_usage_outbox`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `event_id` | CHAR(26) `ascii_bin` | 非空，唯一 |
| `request_id` / `claim_id` | CHAR(26) `ascii_bin` | 前者非空；后者可空 |
| `tenant_id` / `project_id` | BIGINT | 非空；复合外键 → `projects(id, tenant_id)`，`RESTRICT` |
| `feature` | VARCHAR(64) `utf8mb4_0900_bin` | 非空 |
| `payload_json` | TEXT | 非空；只存用量元数据 |
| `status` | VARCHAR(16) | 非空；`PENDING` / `SENDING` / `DELIVERED` / `DEAD` / `HELD` / `DISCARDED`，CHECK |
| `attempts` | INT | 非空，CHECK `>= 0` |
| `next_attempt_at` / `first_attempted_at` / `created_at` / `delivered_at` / `resolved_at` / `review_required_at` / `reviewed_at` / `dead_acked_at` | DATETIME(6) | 除 `next_attempt_at`、`created_at` 外可空 |
| `last_error` | VARCHAR(64) | 可空 |

索引：`ix_ai_usage_outbox_status_next_attempt_at (status, next_attempt_at)`。行不删除；AI 请求路径只写
`ai_usage_outbox`。

## 用量事件（spec §23、§79、§83；AIH-TASK-029，迁移 `0017_usage_events`）

设计依据：[design/AIH-TASK-029-usage-ingest.md](design/AIH-TASK-029-usage-ingest.md)（设计闸门 #176 v8）§2「数据库」与
§8。两张表：`usage_events`、`usage_event_conflicts`；另给两张已有表各加一个唯一约束（只新增索引，不改列）：

- `integration_credentials`：`uq_integration_credentials_id_scope (id, project_id, tenant_id)`；
- `usage_meter_types`：`uq_usage_meter_types_id_shape_unit_kind (id, payload_shape, unit, quantity_kind)`。

`id` 本来就唯一，这两个约束只为让下面的复合外键成立（先例：`uq_projects_id_tenant`）。

共同的约定：

- **摄取只写 `RECEIVED`**，不计费、不入队；计价快照列（价格版本、规则、FX、成本、计费额）与认领列由计费任务
  （AIH-TASK-032）的迁移 0018 加，见下「计费快照与认领（迁移 0018）」。
- **行永不删除**：外键都是 `RESTRICT`；冲突表由触发器拒绝 UPDATE / DELETE（只在 MySQL 上）。
- **必需列逐列 `NOT NULL`**（设计 v6）：MySQL 对任一组成列为 `NULL` 的外键不做检查、对结果为 UNKNOWN 的 CHECK 放行，
  所以复合外键与形态 CHECK 只有在组成列非空时才真正生效。

### `usage_events`（§79）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_usage_events_public_id`）；管理端以后用，冲突审计的 `entity_id` |
| `event_id` | VARCHAR(64) `utf8mb4_0900_bin` | 非空，**全局唯一**（`uq_usage_events_event_id`，§23 的最终仲裁）。UUIDv7 或 ULID 的规范写法（应用层校验） |
| `schema_version` | VARCHAR(8) | 非空 |
| `tenant_id` / `project_id` | BIGINT | 非空；复合外键 `(project_id, tenant_id)` → `projects(id, tenant_id)` `RESTRICT`（`fk_usage_events_project`） |
| `integration_credential_id` | BIGINT | 非空；接收时用的凭据行（含版本）。复合外键 `(integration_credential_id, project_id, tenant_id)` → `integration_credentials(id, project_id, tenant_id)` `RESTRICT`（`fk_usage_events_credential`）：**事件的租户与项目由数据库保证就是凭据所属的租户与项目**（INV-8） |
| `request_id` | VARCHAR(128) `utf8mb4_0900_bin` | 非空；AI 调用的 id |
| `conversation_id` | VARCHAR(128) `utf8mb4_0900_bin` | 可空 |
| `provider_code_raw` | VARCHAR(64) `utf8mb4_0900_bin` | 非空；上报的原始字符串 |
| `model_code_raw` | VARCHAR(128) `utf8mb4_0900_bin` | 非空；同上 |
| `provider_id` / `model_id` | BIGINT | 可空；§79 的目录引用，摄取时为空，计费事务按 `occurred_at` 解析后写入（未知模型保持为空）。复合外键 `(model_id, provider_id)` → `ai_models(id, provider_id)`（`fk_usage_events_model`）与单列 `provider_id` → `ai_providers(id)`（`fk_usage_events_provider`），都是 `RESTRICT` |
| `usage_meter_type_id` | BIGINT | 非空；接收时按 `usage_type` 查到的计量类型 |
| `payload_shape` | VARCHAR(32) | 非空；与下面两列一起组成复合外键 `(usage_meter_type_id, payload_shape, unit, quantity_kind)` → `usage_meter_types(id, payload_shape, unit, quantity_kind)` `RESTRICT`（`fk_usage_events_meter_type`）：形态、单位、数量类型**由数据库保证**与所属计量类型一致 |
| `quantity_kind` | VARCHAR(16) | 非空；复合外键的一部分 |
| `input_tokens` / `output_tokens` / `cache_creation_input_tokens` / `cache_read_input_tokens` | BIGINT | 可空；各自 `CHECK IS NULL OR >= 0`。列名与载荷字段、与 `usage_meter_components.quantity_field` 一致（见下「取名」） |
| `quantity` | DECIMAL(20,8) | 可空；`CHECK IS NULL OR >= 0`。用量不是金额，但同一精度、不经过浮点 |
| `unit` | VARCHAR(16) `utf8mb4_0900_bin` | 非空；复合外键的一部分。`QUANTITY` 形态即上报的 `unit`，`LLM_TOKEN_FIELDS` 形态是类型的单位 `TOKEN` |
| `payload_fingerprint` | CHAR(64) | 非空；规范化载荷的 SHA-256 |
| `status` | VARCHAR(32) | 非空，默认 `RECEIVED`；`CHECK` §83 的九个取值。`IDEMPOTENCY_CONFLICT` 留在取值里但不写：冲突是请求的结果，不是原事件的状态 |
| `error_code` / `error_message` | VARCHAR(64) / VARCHAR(255) | 可空；计费侧写 |
| `feature` | VARCHAR(64) `utf8mb4_0900_bin` | 可空；AI 调用的功能标签（迁移 0021） |
| `occurred_at` | DATETIME(6) | 非空；保留微秒（别名与版本边界按 `[from, to)` 比较） |
| `received_at` / `created_at` | DATETIME | 非空；整秒 |
| `processed_at` | DATETIME | 可空；计费侧写 |

- **形态 CHECK**（`ck_usage_events_shape_fields`，设计 v2，显式写出两组条件、不用链式比较）：`LLM_TOKEN_FIELDS` 四个
  token 列都非空且 `quantity` 为空；`QUANTITY` 四个 token 列都为空且 `quantity` 非空。交错的空值（`1, NULL, 1, NULL`
  之类）因此进不来。
- `ck_usage_events_integer_quantity`：`quantity_kind <> 'INTEGER' OR quantity IS NULL OR quantity = FLOOR(quantity)`。
  ⚠️ 只在 MySQL 上建（模型用 `ddl_if`）：单元测试的 SQLite 不一定编译了 `FLOOR`，服务层同样校验。
- `ck_usage_events_catalog_reference`：`model_id IS NULL OR provider_id IS NOT NULL`。
- 索引：`ix_usage_events_status_occurred (status, occurred_at)`（计费侧扫描 `RECEIVED`）、`tenant_id`、
  `ix_usage_events_project_id (project_id, tenant_id)`、`ix_usage_events_model_id (model_id, provider_id)`、
  `provider_id`、`conversation_id`、`request_id`、`occurred_at`，以及两个复合外键在子表上的索引
  `ix_usage_events_credential`、`ix_usage_events_meter_type`。`project_id` 与 `model_id` 的索引取复合外键需要的形式
  （首列就是该列），一个索引同时服务查询与外键，不让 MySQL 再自动建一个。
- `ix_usage_events_tenant_feature_occurred (tenant_id, feature, occurred_at)` 供按功能查询。
- 客户用量明细按日期与按项目取页（AIH-TASK-103，设计闸门 #398 v4 §2「数据库」，迁移
  `0026_usage_customer_indexes` 加，都非唯一）。两个都与 `ORDER BY occurred_at DESC, public_id DESC` 一致，
  键集分页倒序取 `page_size + 1` 行即停：
  - `ix_usage_events_tenant_occurred (tenant_id, occurred_at, public_id)`：只带日期区间（以及只带供应商 / 模型）时用；
  - `ix_usage_events_project_occurred (project_id, occurred_at, public_id)`：带项目时用（项目先在本租户内查出
    内部 id）。
  - 迁移在 MySQL 上用**一条**原子 `ALTER TABLE` 加缺的那几个，之前先检查同名索引：形状正确的跳过、形状不对
    （列、唯一性或前缀长度不同）的报错且不发 DDL，所以 upgrade 可以安全重跑；downgrade 只删存在的。
- **取名**：spec §79 写的是 `cache_creation_tokens` / `cache_read_tokens`；§74 允许按仓库约定命名，这里取与上报载荷、
  与 AIH-TASK-025 的 `quantity_field` 一致的 `cache_creation_input_tokens` / `cache_read_input_tokens`，免得三处各叫
  一个名。

### `usage_event_conflicts`（只增）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `usage_event_id` | BIGINT | 非空；被撞的原事件，外键 → `usage_events(id)` `RESTRICT`（`fk_usage_event_conflicts_event`） |
| `event_id` | VARCHAR(64) `utf8mb4_0900_bin` | 非空 |
| `integration_credential_id` | BIGINT | 非空；冲突请求用的凭据行，外键 → `integration_credentials(id)` `RESTRICT`（`fk_usage_event_conflicts_credential`） |
| `api_key` | VARCHAR(64) `utf8mb4_0900_bin` | 非空；冲突请求的 `public_api_key` |
| `payload_fingerprint` | CHAR(64) | 非空；冲突请求的指纹 |
| `mismatch` | VARCHAR(32) | 非空，`CHECK IN ('OWNERSHIP','FINGERPRINT','BOTH')` |
| `received_at` | DATETIME | 非空 |

- **所有列 `NOT NULL`**：去重唯一约束遇到 `NULL` 会失效。
- 唯一约束 `uq_usage_event_conflicts_dedupe (event_id, api_key, payload_fingerprint)`：同一冲突只记一次，客户端反复
  重试同一个冲突请求不会刷爆这张表；撞了它的那次不写审计。
- 告警维度 `usage_event_conflicts` 按 `received_at` 数最近 24 小时的行（[api.md](api.md#内部告警接口)）。

### 触发器（迁移 0017 建，只在 MySQL 上）

写法与权限预检照迁移 0010（`audit_logs`）。拒绝一律 `SIGNAL SQLSTATE '45000'`（MySQL 错误号 1644）。

| 触发器 | 做什么 |
| --- | --- |
| `trg_usage_event_conflicts_before_update` | 一律拒绝（只增） |
| `trg_usage_event_conflicts_before_delete` | 一律拒绝（只增） |

**残余风险**：`TRUNCATE` / `DROP` 是 DDL，不经触发器（与 0006 / 0010 相同）。

### 写入顺序与事务

- 新事件：一个事务 `INSERT usage_events` → commit，之后才回 202。插入优先，不先查；撞 `uq_usage_events_event_id` 时
  回滚，新事务读已有行比对归属（租户、项目、`api_key`）与指纹。MySQL 上撞唯一约束的 INSERT 会等先到的事务提交或回滚，
  所以读到的一定是已提交的行。
- 冲突：冲突行与审计同一事务；撞去重约束（并发的同一冲突）时整个事务回滚、不写第二条审计。
- 不加任何行锁。

### 计费快照与认领（AIH-TASK-032，迁移 `0018_usage_billing`）

设计依据：[design/AIH-TASK-032-usage-billing.md](design/AIH-TASK-032-usage-billing.md)（设计闸门 #181 v2）§2「数据库」
「认领、租约与防护令牌」「锁顺序」与 §8。`usage_events` 加 14 列，全部是纯新增列；上线时表里只有未计费的 `RECEIVED`
事件，新列取默认值（快照与认领列为空、`attempt_count = 0`）。写入方只有计费 worker（app/services/usage_billing.py）
与重新入队（app/services/usage_requeue.py）。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `provider_price_version_id` | BIGINT | 可空；外键 → `provider_price_versions(id)` `RESTRICT`（`fk_usage_events_price_version`） |
| `pricing_rule_id` | BIGINT | 可空；外键 → `pricing_rules(id)` `RESTRICT`（`fk_usage_events_pricing_rule`） |
| `fx_rate_version_id` | BIGINT | 可空，**MYR 原币时为空**；外键 → `fx_rate_versions(id)` `RESTRICT`（`fk_usage_events_fx_rate_version`） |
| `provider_source_currency` | CHAR(3) | 可空；价格版本的原币 |
| `provider_source_cost` | DECIMAL(20,8) | 可空；`CHECK IS NULL OR >= 0` |
| `fx_rate_applied` | DECIMAL(24,10) | 可空，MYR 原币时为空；汇率原值（与 `fx_rate_versions.rate` 同精度，不舍入） |
| `estimated_provider_cost_myr` | DECIMAL(20,8) | 可空；`CHECK IS NULL OR >= 0` |
| `billable_cost` | DECIMAL(20,8) | 可空；含税（ADR-0008）；`CHECK IS NULL OR >= 0` |
| `billing_mode_snapshot` | VARCHAR(32) | 可空；处理成功时记录实际模式。迁移 0019 将既有事件标为 `PREPAID` |
| `reference_customer_price` | DECIMAL(20,8) | 可空；仅内部计量模式成功处理时写未来客户参考售价，不计入钱包或收入 |
| `wallet_transaction_id` | BIGINT | 可空，**计费额为 0 时为空**；外键 → `wallet_transactions(id)` `RESTRICT`（`fk_usage_events_wallet_transaction`）；唯一（`uq_usage_events_wallet_transaction_id`：一行账本至多对应一个事件） |
| `attempt_count` | INT | 非空，默认 0；认领时 +1，重新入队清零 |
| `next_attempt_at` | DATETIME | 可空；失败退避后最早何时再认领（整秒） |
| `claim_token` | CHAR(36) | 可空；当前认领的防护令牌（每次认领一个新 uuid4） |
| `claimed_at` / `lease_expires_at` | DATETIME | 可空；认领时刻与租约到期（整秒；租约默认 120 秒，`BILLING_USAGE_LEASE_SECONDS`） |

七条 CHECK（条件逐列写 `IS NOT NULL` / `IS NULL`，不用行构造器、不用布尔等式 —— `(a) = (b)` 遇到 `NULL` 得
UNKNOWN，CHECK 会放行）：

- `ck_usage_events_processed_snapshot`：`status <> 'PROCESSED'`，或目录引用、价格版本、规则、原币、原币成本、MYR 估算
  成本、计费额、`processed_at` 全部非空，并且「原币是 MYR 时两个汇率列都为空」或「不是 MYR 时两个都非空」；
- `ck_usage_events_processed_ledger`：`status <> 'PROCESSED' OR billable_cost = 0 OR wallet_transaction_id IS NOT NULL`
  （0 元事件不写账本：账本 CHECK 要求 `AI_USAGE` 金额 < 0）；
- `ck_usage_events_unprocessed_ledger`：`status = 'PROCESSED' OR wallet_transaction_id IS NULL`（未处理 ⇒ 没有财务链接）；
- `ck_usage_events_billable_cost` / `_provider_source_cost` / `_estimated_cost`：三个成本列为空或非负；
- `ck_usage_events_claim_fields`：`PROCESSING` 时 `claim_token`、`claimed_at`、`lease_expires_at` 都非空且
  `claimed_at < lease_expires_at`；其余状态三列都为空。所有离开 `PROCESSING` 的跃迁都同时清空这三列。

索引：`ix_usage_events_claim (status, next_attempt_at, id)`（认领扫描）、`ix_usage_events_lease (status,
lease_expires_at)`（卡住回收），以及三个快照外键在子表上的索引 `ix_usage_events_price_version_id`、
`ix_usage_events_pricing_rule_id`、`ix_usage_events_fx_rate_version_id`（显式建出来，不让 MySQL 自动起名）；
`wallet_transaction_id` 的唯一约束同时服务它的外键。

### 订阅额度（设计闸门 #952 v9 §2.1；AIH-TASK-303，迁移 `0045_usage_allowance`）

**完整客户价 = `billable_cost + allowance_covered_amount`**：前者是钱包实际扣款（含义不变），后者是订阅额度抵掉的部分。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `subscription_period_id` | BIGINT | 可空；这个事件用了哪个账期的额度，没用额度时为空，一个事件只用一个账期。复合外键 `(subscription_period_id, tenant_id, project_id)` → `subscription_periods(id, tenant_id, project_id)` `RESTRICT`（`fk_usage_events_subscription_period`）：**数据库拒绝把一个项目的用量挂到另一个项目或另一个客户的账期上**（INV-8） |
| `allowance_covered_amount` | DECIMAL(20,8) | 非空，默认 0；额度抵掉的金额，含税 MYR，不从钱包扣 |

- `ck_usage_events_allowance_covered`：`allowance_covered_amount >= 0`；
- `ck_usage_events_allowance_period`：抵扣额大于 0 当且仅当账期非空；
- `ck_usage_events_unprocessed_allowance`：`status = 'PROCESSED' OR subscription_period_id IS NULL`（未处理 ⇒ 没有用过额度）；
- 索引 `ix_usage_events_subscription_period (subscription_period_id, tenant_id, project_id)`：外键的索引，也供按账期汇总抵扣额。

**写入方只有用量计费**（`app/services/usage_billing.py` 的第 ⑧、⑨ 步，设计闸门 #952 v9 §2.3，AIH-TASK-312）：与事件快照、
`PROCESSED` 同一个事务写，只对 `PREPAID` 且计价额 C > 0、用了额度的事件；此时 `billable_cost` 是钱包实际扣款 C − 抵扣额。
内部计量、零计价与没用额度的事件不写这两列（保持空与默认 0）。下面三个触发器都没有改：`trg_usage_events_processed_immutable`
自然覆盖这两列，已处理事件的账期与抵扣额不可改（INV-6）。读取方是对账单、毛利、Rebill 与额度核对。

迁移与回滚：0045 用一条原子的 `ALTER TABLE` 加上全部东西，不回填，已有行取默认值；期间 `usage_events` 可读不可写（MySQL 重建表），
只让用量入账变慢，上线前按生产行数实测耗时（设计 §8）。中断后可直接重跑；表被手工改成别的样子时报错点名、不发 DDL。回滚只回滚代码；
降级只由人手工、在线执行，任何一行用过额度就拒绝，`--sql` 离线模式直接拒绝。

### 触发器（迁移 0018 建，只在 MySQL 上）

写法与权限预检照迁移 0006。三个都是 `usage_events` 的 BEFORE UPDATE（MySQL 8 允许同一时机多个触发器，按创建顺序
执行），拒绝一律 `SIGNAL SQLSTATE '45000'`（错误号 1644）。

| 触发器 | 做什么 |
| --- | --- |
| `trg_usage_events_processed_immutable` | `OLD.status = 'PROCESSED'` 时任何 UPDATE 都拒绝（INV-6 / INV-11：已计费事件的快照与状态永不改变；Phase 8 的 rebill 另写调整行，不改原事件）。也挡住「把已处理的事件改回 `RECEIVED`」 |
| `trg_usage_events_ledger_link` | `NEW.status = 'PROCESSED' AND NEW.billable_cost > 0` 时，`wallet_transaction_id` 指向的账本行必须 `reference_type = 'USAGE_EVENT'`、`reference_id = NEW.event_id`、`amount = -NEW.billable_cost`，否则拒绝（链接为空同样拒绝）：事件与账本的对应由数据库保证 |
| `trg_usage_events_requeue_unbilled` | `OLD.status` 是 `MODEL_UNKNOWN` / `PRICING_ERROR` / `FX_RATE_ERROR` / `FAILED_FINAL` 且 `NEW.status = 'RECEIVED'`（重新入队）时，账本里若已有 `(USAGE_EVENT, NEW.event_id)` 的行就拒绝：重新入队只对从未产生财务效果的事件 |

触发器里读 `wallet_transactions` 不额外加锁：校验的账本行要么由同一事务插入，要么由账本的唯一约束保证不存在（设计
§10 第 2 条）。**残余风险**：`TRUNCATE` / `DROP` 是 DDL，不经触发器；直接 INSERT 一行 `PROCESSED` 的事件不经 BEFORE
UPDATE 触发器（设计只要求 UPDATE 路径；快照齐全与有账本行仍由 CHECK 挡住）—— 摄取只插入 `RECEIVED`，计费只经
UPDATE 写 `PROCESSED`。

### 全局锁顺序（计费；设计闸门 #181 v2 §2「锁顺序」）

**事件行（X）→ 供应商行（S）→ `fx_rate_locks`（S）→ `pricing_rule_locks`（S）→ 钱包（X）→ 账期（X）→ 租户（X）**

- **账期**（设计闸门 #952 v9 §2.3，AIH-TASK-312）：只对 `PREPAID` 且计价额 > 0 的事件。先锁钱包
  （`wallet.lock_wallet`，提前到读账期之前；之后 `post_transaction` 再锁是同一把锁），再由
  `subscriptions.lock_usable_periods` 按 `ends_at` 升序 `FOR UPDATE` 该项目 `usable_from ≤ occurred_at < ends_at` 的账期
  （走 `ix_subscription_periods_project_ends`，最多两期），取第一个还有剩余的；一个事件只用一个账期。有钱包扣款时经
  `post_transaction` 锁租户，先入账、后改额度；完全由额度抵扣时自己锁租户行（`wallet.lock_tenant`）核对 `CLOSED`，已关户判
  `FAILED_FINAL`（`ACCOUNT_CLOSED`），额度不动。**不读、不锁、不改 `project_subscriptions`**，所以不与续期争订阅行。
  订阅相关的事务共用同一方向：订阅 → 钱包 → 账期 → 租户 → 项目。持有账期索引间隙锁的用量事务已经有自己客户的钱包锁，
  之后只等自己客户的租户锁，不会反过来等别的客户。
- 事件行只有计费（认领、处理、失败记录、卡住回收）与重新入队会锁，都只锁事件行本身、且都先于其他锁，不会反向。
- 三把共享锁的发布方（AIH-TASK-025 改映射 / AIH-TASK-026 价格发布锁供应商行；AIH-TASK-028 / 027 的汇率、规则发布锁各自
  的单行表）各自只拿一把排他锁，不持有其他锁，不形成环。
- 钱包 → 租户是 `post_transaction` 既有的顺序；账户状态变更（AIH-TASK-020）只锁租户、不锁钱包，不形成环。
- 处理事务里读租户的 `account_status` 是普通读（只用于 `CLOSED` 判断，终态）。
- **三把共享锁都拿到之后**才取当前时间 `now_r`，只计价 `occurred_at ≤ now_r` 的事件（认领时已过滤
  `occurred_at ≤ now_c`，持锁后再核一次）：发布方在锁后取的边界永远晚于被计价事件的 `occurred_at`，同一个
  `occurred_at` 的解析结果永不改变。
- 计费事务把 `innodb_lock_wait_timeout` 设为会话级 10 秒（默认 50 秒）：发布方持排他锁超过 10 秒时计费回滚、按可重试
  记一次（`LOCK_WAIT_TIMEOUT`，退避 2^n 秒、封顶 300），不长时间占着 worker。

### 计费的事务边界（设计 §2「事务边界」）

| 路径 | 事务 |
| --- | --- |
| 认领（每 10 秒的扫描） | 短事务：`SELECT id … FOR UPDATE SKIP LOCKED LIMIT 20`（`RECEIVED`，或到期的 `FAILED_RETRYABLE`，且 `occurred_at ≤ now`）→ 改为 `PROCESSING`、新令牌、租约、`attempt_count + 1` → 提交 |
| 处理一个事件 | 一个事务：锁事件行并核对「仍是 `PROCESSING` 且令牌是自己的」（否则放弃）→ 按上面的锁顺序解析与计价 → `PREPAID` 且计价额 > 0 时锁钱包、锁可用账期、拆成抵扣额与钱包扣款 → 钱包扣款 > 0 时 `post_transaction`（`AI_USAGE`、金额 = −钱包扣款、`USAGE_EVENT / event_id`；钱包、账本、计费状态跃迁、审计、outbox 都在里面）→ 抵扣额 > 0 时改账期的 `allowance_used`、`warned_at`、`exhausted_at`，首次到 80% 且账期未结束、这一笔没有直接用完时写一行 `tenant.subscription_changed`（`ALLOWANCE_WARNING`）→ 写快照、`PROCESSED`、`processed_at`、清认领 → 提交 |
| 记一次失败 | 主事务回滚后另开短事务：锁事件行 → 仍是 `PROCESSING` 且令牌匹配才写 `FAILED_RETRYABLE` + 退避；`attempt_count` 达到 `BILLING_USAGE_MAX_ATTEMPTS`（默认 10）写 `FAILED_FINAL` |
| 卡住回收（每 60 秒） | 短事务：`SELECT … WHERE status = 'PROCESSING' AND lease_expires_at < now FOR UPDATE SKIP LOCKED LIMIT 500` → 未达上限 `FAILED_RETRYABLE`（`STALE_PROCESSING`，立即可再认领），达到上限 `FAILED_FINAL`（`STALE_PROCESSING_EXHAUSTED`）→ 清认领 → 提交。仍被处理事务持有行锁的事件被 `SKIP LOCKED` 跳过，不会被回收 |
| 重新入队 | 每个事件一个事务：锁事件行 → 四个错误状态之一、账本里没有它 → 改回 `RECEIVED`，清错误码、尝试次数与退避时刻 → 审计 `USAGE_EVENT_REQUEUE` → 提交 |

---

## `notifications`（spec §25、§27 第 4 步、§47–§50、§74；AIH-TASK-125，迁移 `0028_notifications`）

设计依据：[design/AIH-TASK-125-portal-notifications.md](design/AIH-TASK-125-portal-notifications.md)（设计闸门 #471 v7）
§2「数据库」与 §8。门户内的逻辑通知：一行 = 一条通知，由一条 `domain_outbox` 行（`tenant.low_balance` 或
`tenant.billing_status_changed`）派生。以后的 Email / WhatsApp 通道挂在它下面另立任务。

**行由谁写**：只有 AIH-TASK-126 的 outbox 投递（`app/tasks/outbox.py` 的通知分支）写入，结算 outbox 行（`SENT`）与
插入通知在同一事务里（INV-13）；客户接口（AIH-TASK-127）只读，以及写 `read_at`。AIH-TASK-125 只建表，部署后表是空的、
没有写入方。行不删除。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_notifications_public_id`）；uuid4，客户侧唯一可见的标识（接口里的 `notification_id`） |
| `tenant_id` | BIGINT | 非空；外键 → `tenants(id)` `ON DELETE RESTRICT`（`fk_notifications_tenant`）。由 outbox 行的 `aggregate_id`（租户 `public_id`）决定 |
| `notification_type` | VARCHAR(32) | 非空，只许下面「类型」表里的十一种（`ck_notifications_type`）；文案在前端，后端不存 |
| `source_outbox_id` | BIGINT | 非空，**唯一**（`uq_notifications_source_outbox`）；产生它的 `domain_outbox.id`，幂等键。**不建外键**（见下） |
| `balance` | DECIMAL(20,8) | 非空；事件 payload 的 `balance`：触发事件那笔流水之后的余额，可以为负 |
| `threshold` | DECIMAL(20,8) | 可空；只有 `LOW_BALANCE` 非空，是事件 payload 的 `threshold`（`ck_notifications_threshold`，见下） |
| `occurred_at` | DATETIME | 非空；事件发生时刻 = outbox 行的 `created_at`（= 账本行的 `created_at`），不是处理时刻：重试晚几分钟不改变它 |
| `created_at` | DATETIME | 非空；通知行写入时刻，取整到秒 |
| `read_at` | DATETIME | 可空；首次标已读的时刻，之后不变；`NULL` = 未读。没有「已读 → 未读」 |
| `project_id` | BIGINT | 可空；这条通知说的是哪个项目，哪些类型必填见下表（`ck_notifications_project`）。复合外键 `(project_id, tenant_id)` → `projects(id, tenant_id)` `RESTRICT`（`fk_notifications_project`）：项目必须属于这个客户（INV-8）。迁移 0046 加 |

类型（后八种由迁移 `0046_subscription_ledger` 加，AIH-TASK-304，设计闸门 #952 v9 §2.6；**现在没有写入方**，由后续任务交付）：

| 类型 | `project_id` | 含义 |
| --- | --- | --- |
| `LOW_BALANCE`、`SUSPENDED`、`REACTIVATED` | 空 | 余额低、已停用、已恢复 |
| `ALLOWANCE_WARNING` | 必填 | 订阅额度用到 80% |
| `ALLOWANCE_EXHAUSTED` | 必填 | 订阅额度用完 |
| `ALLOWANCE_RESTORED` | 必填 | 有了额度，AI 已恢复 |
| `SUBSCRIPTION_PAYMENT_DUE` | 必填 | 钱不够续期 |
| `SUBSCRIPTION_PAST_DUE` | 必填 | 到期没续成 |
| `SUBSCRIPTION_ENDED` | 必填 | 订阅已结束 |
| `SUSPENDED_PARTIAL`、`REACTIVATED_PARTIAL` | 空 | 没有额度的项目已停用、已恢复；没有单一项目 |

时间一律不带时区的 UTC。金额只存与回显，不做任何运算（INV-10：payload 的定点字符串 → `Decimal` → DECIMAL(20,8)）。

约束与索引：

- `uq_notifications_source_outbox (source_outbox_id)`：「一条 outbox 行最多一条通知」的数据库兜底（spec §48：重试不产生第二条
  逻辑通知）。
- `uq_notifications_public_id (public_id)`：客户按它标已读、当游标。
- `ix_notifications_tenant_occurred (tenant_id, source_outbox_id)`，非唯一：列表按租户、`source_outbox_id` 倒序翻页
  （`source_outbox_id` 与记账顺序一致，`occurred_at` 与通知 `id` 都不是，见设计 §2「客户接口」）；未读数
  `WHERE tenant_id = ? AND read_at IS NULL` 走它的前缀。名字沿用设计 v7，**不含 `occurred_at`**。它同时是租户外键在 MySQL
  上用的索引，MySQL 不另建。
- `ck_notifications_threshold`：`threshold` 非空当且仅当类型为 `LOW_BALANCE`，写成两条分支的 OR
  （`(notification_type = 'LOW_BALANCE' AND threshold IS NOT NULL) OR (notification_type <> 'LOW_BALANCE' AND threshold IS NULL)`），
  两库同义。
- `ix_notifications_project (project_id, tenant_id)`：上面项目外键的索引，迁移 0046 加。
- 三条 CHECK 的条件文本是 `app/models/notifications.py` 的常量，迁移里冻结一份，`tests/backend/test_notifications_migration.py`
  与 `test_subscription_ledger_migration.py` 比对两边；三种非法插入（`LOW_BALANCE` 不带阈值、`SUSPENDED` 带阈值、
  未知类型）在 SQLite 与 MySQL 上都被拒绝。

**`source_outbox_id` 为什么不建外键**（设计 §9 方案取舍 B）：`domain_outbox` 是投递机制表，日后按时间清理时会被通知表挡住，
只能级联删除或先删通知——而通知是要长期给客户看的。幂等由上面的唯一约束保证，引用来源只用于排查。日后清理 outbox 的方案
必须保留「已结算」语义（已 `SENT` 的行不被重新领取）。

**迁移与回滚**（设计 §8）：

- 0028 只建这一张表，不改任何已有表、不回填。MySQL 上是**一条**原子的 `CREATE TABLE`（索引、外键与 CHECK 都在里面）；之前用
  inspector 判一次：表不存在 → 建；存在且形状与设计一致（恰好 10 列的名称、类型与宽度、可空性，三个索引，外键 `RESTRICT`，
  两条 CHECK 的名称）→ 跳过、不发 DDL（建表成功后写 `alembic_version` 失败时的重跑）；形状不对 → 报错点名这张表、不发 DDL。
- **表非空时降级被拒**：`downgrade` 先查 `SELECT 1 FROM notifications LIMIT 1`，有任何一行就抛错，不发 DDL、不删行，
  `alembic_version` 仍是 0028 —— 已交付的通知（含已读状态）的来源 outbox 行已是 `SENT`，删了无法重建。只在表为空时删表；
  表不存在时什么都不做；`--sql` 离线模式判断不了是否为空，直接拒绝、不输出 `DROP TABLE`。
- **生产只回滚应用镜像，不降级 0028**：旧 worker 不认这两类事件，已写的通知原样留在表里，新产生的 outbox 行以 `PENDING`
  等再次前滚，不会重复通知。需要修复时一律前滚。
- 0046 用一条原子的 `ALTER TABLE` 换类型 CHECK，并加 `project_id` 与它的索引、外键、CHECK；不回填，已有行的 `project_id` 为空。
  期间表可读不可写（MySQL 重建表），出站事件的投递排队，上线前按生产行数实测耗时（设计 #952 §8）。中断后可直接重跑；表被手工
  改成别的样子时报错点名、不发 DDL。降级只由人手工、在线执行，写过任何一种新类型就拒绝，`--sql` 离线模式直接拒绝。

---

## 钱包余额核对（spec §78；AIH-TASK-129，迁移 `0029_wallet_reconciliation`）

设计依据：[design/AIH-TASK-129-wallet-reconciliation.md](design/AIH-TASK-129-wallet-reconciliation.md)（设计闸门 #474 v13）
§2「数据库」与 §8。每天一次的核对运行逐个租户按序读钱包与账本，判定与 `ledger_problems` 相同；这两张表记下每次运行的
进度与发现的不一致。核对只读 `wallets` 与 `wallet_transactions`，不写、不修复（INV-4、INV-5），这两张表是它唯一写的地方。

**行由谁写**：只有核对运行——AIH-TASK-131 的步骤函数（收尾、开始、领租约）与 AIH-TASK-132 的扫描与进度提交
（`app/services/wallet_reconciliation.py`、Celery 任务 `app.tasks.wallet_reconciliation.step`）。告警（AIH-TASK-133）与
管理端接口（AIH-TASK-134）只读。AIH-TASK-129 只建表，部署后两张表是空的、没有写入方。行不删除。

### `wallet_reconciliation_runs`（一次核对运行一行）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；插入顺序，告警按它取「最近一次完成」（不按墙上时钟） |
| `public_id` | CHAR(36) | 非空，唯一（`uq_wallet_reconciliation_runs_public_id`）；uuid4，管理端接口里的 `run_id` |
| `run_date` | DATE | 非空；运行所属的马来西亚日历日（`kuala_lumpur_date(started_at)`）。**不唯一**（见下） |
| `status` | VARCHAR(16) | 非空，`RUNNING` / `COMPLETED` / `ABANDONED`（`ck_wallet_reconciliation_runs_status`）；模型 `Enum(native_enum=False, length=16)` |
| `started_at` | DATETIME | 非空；开始时刻 |
| `finished_at` | DATETIME | 可空；`COMPLETED` / `ABANDONED` 的时刻；`RUNNING` 时为 NULL（`ck_wallet_reconciliation_runs_finished`） |
| `cursor_tenant_id` | BIGINT | 非空，库级缺省 0；已核对到的最大 `tenants.id`，新运行为 0。是游标，不建外键 |
| `wallets_checked` | INT | 非空，库级缺省 0；已核对的租户数（每个租户一个钱包） |
| `wallets_inconsistent` | INT | 非空，库级缺省 0；其中有问题码的租户数；`0 <= wallets_inconsistent <= wallets_checked`（`ck_wallet_reconciliation_runs_counts`） |
| `lease_owner` | CHAR(36) | 可空；当前持有推进权的 worker 令牌（每次 step 新生成的 uuid4），没有持有者时为 NULL |
| `lease_until` | DATETIME | 可空；租约到期时刻；与 `lease_owner` 同为 NULL 或同非 NULL（`ck_wallet_reconciliation_runs_lease`） |
| `running_slot` | SMALLINT | 可空；`RUNNING` 时恒为 1，其余状态恒为 NULL（`ck_wallet_reconciliation_runs_running_slot`），唯一（见下） |

三列计数的库级缺省只是兜底：写入方插入新运行时显式给出这三个值；模型同时写 `default=0` 与 `server_default='0'`。

约束与索引：

- `uq_wallet_reconciliation_runs_running_slot (running_slot)`：**同一时刻至多一条 `RUNNING`，由数据库保证**，不论
  `run_date` 是哪天。NULL 可有多行（结束的运行都是 NULL），1 只能有一行；两个 worker 同时开始时，后插入的一方唯一冲突。
- `ck_wallet_reconciliation_runs_running_slot`：`(status = 'RUNNING' AND running_slot IS NOT NULL AND running_slot = 1)
  OR (status <> 'RUNNING' AND running_slot IS NULL)`。⚠️ `running_slot IS NOT NULL` 不能省：SQL 是三值逻辑，少了它
  「`RUNNING` 且 NULL」整条得 UNKNOWN，而 CHECK 只拒绝 FALSE，会把这种行放进来，唯一约束也就保证不了单一 `RUNNING`。
- `ix_wallet_reconciliation_runs_run_date (run_date)`：**普通索引，不唯一**。一天可能有多行：被收尾的 `ABANDONED` 行
  不挡住当天再开始；「一天通常只有一次完成的运行」由开始规则保证，不由数据库保证。
- `ix_wallet_reconciliation_runs_status_finished (status, finished_at)`：告警取最近一次 `COMPLETED`。
- `uq_wallet_reconciliation_runs_public_id (public_id)`：管理端按它找运行。
- `ck_wallet_reconciliation_runs_finished`（`finished_at` 为 NULL 当且仅当 `RUNNING`）与 `ck_wallet_reconciliation_runs_lease`
  （两列租约同空同非空）都写成两条分支的 OR，两库同义。

### `wallet_reconciliation_findings`（一次运行里一个不一致的钱包一行）

**只记不一致的钱包**：一致的钱包不写行，`wallets_checked - wallets_inconsistent` 就是一致的个数。值都取自这个钱包自己的
只读快照事务。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `run_id` | BIGINT | 非空；外键 → `wallet_reconciliation_runs(id)` `ON DELETE RESTRICT`（`fk_wallet_reconciliation_findings_run`） |
| `tenant_id` | BIGINT | 非空；外键 → `tenants(id)` `ON DELETE RESTRICT`（`fk_wallet_reconciliation_findings_tenant`） |
| `problem_codes` | VARCHAR(255) | 非空、不为空串（`ck_wallet_reconciliation_findings_codes`）；问题码按 `ledger_problems` 的输出顺序以英文逗号连接（`WALLET_MISSING` 单独一个） |
| `balance` | DECIMAL(20,8) | 可空；快照里的 `wallets.balance`；钱包不存在时为 NULL |
| `wallet_version` | BIGINT | 可空；快照里的 `wallets.version`；钱包不存在时为 NULL |
| `ledger_rows` | BIGINT | 非空；快照里读到的账本行数 |
| `checked_at` | DATETIME | 非空；这个钱包的快照事务开始前取的时刻 |

约束与索引：

- `uq_wallet_reconciliation_findings_run_tenant (run_id, tenant_id)`：一次运行一个租户至多一行（进度 CAS 之外的数据库兜底）；
  也是管理端按运行列出的索引，同时满足 `run_id` 外键对索引的要求。
- `ix_wallet_reconciliation_findings_tenant (tenant_id)`，非唯一：**显式声明**（模型与迁移都写），供 `tenant_id` 外键使用。
  MySQL 已有以外键列开头的索引时不再自动建索引，所以表上恰好是这两个索引加主键，迁移重跑时的形状比对不会遇到隐式索引。
- 两个外键都是 `RESTRICT`：删运行或删租户不许连带删掉记录。

时间一律不带时区的 UTC、取整到秒。六条 CHECK 的条件文本是 `app/models/wallet_reconciliation.py` 的常量，迁移里冻结一份，
`tests/backend/test_wallet_reconciliation_migration.py` 比对两边；设计 §7「CHECK」列出的非法插入在 SQLite 与 MySQL 上都被拒绝。

**迁移与回滚**（设计 §2「迁移写法」、§8）：

- 0029 只建这两张表，不改任何已有表、不回填、不读钱包与账本。MySQL 上每张表是**一条**原子的 `CREATE TABLE`（索引、外键与
  CHECK 都在里面），先 runs 后 findings；之前用 inspector 判两张表：都不存在 → 建两张；都存在且形状逐项一致（列名、类型与
  宽度、可空性，唯一与普通索引的名称与列序，外键的引用与 `RESTRICT`——删除规则读 `information_schema`——，CHECK 名称；不比
  缺省值）→ 跳过、不发 DDL；只存在 runs 且形状正确、为空 → 只建 findings（补完两条 `CREATE TABLE` 之间中断的升级）；其余
  （只存在 findings、只存在的 runs 有行或形状不对、任一项缺失多出不同）→ 报错点名表、不发 DDL。处理方法：先确认表没有任何
  行，为空则手工删掉（先 findings 后 runs）再重跑升级；有行则停下，按数据事故处理。
- **表非空时降级被拒**：`downgrade` 先对存在的每张表查 `SELECT 1 … LIMIT 1`，任一张有行就抛错，不发 DDL、不删行，
  `alembic_version` 仍是 0029——运行与 findings 是过去核对的记录，删了无法重建。都为空时先删 findings 再删 runs；只存在
  其中一张且为空时删掉它（补完两条 `DROP TABLE` 之间中断的降级）；都不存在时什么都不做；`--sql` 离线模式判断不了是否
  为空，直接拒绝、不输出 `DROP TABLE`。
- **生产只回滚应用镜像，不降级 0029**：旧镜像不核对，运行与 findings 原样留在表里。需要修复时一律前滚。

---

## `monthly_statements`（spec §46、§74.8；ADR-0003；AIH-TASK-154，迁移 `0035_monthly_statements`）

设计依据：[design/AIH-TASK-154-monthly-statements.md](design/AIH-TASK-154-monthly-statements.md)（设计闸门 #565 v6）
§2「数据库」、§3 INV-12、§4 与 §8。一行 = 一个预付租户一个账期（马来西亚日历月）的对账单：期初、期末余额与各类发生额、
用量统计都冻结在快照里，生成即定稿。

**行由谁写**：只有 AIH-TASK-156 的生成函数 `generate_statement`（经 AIH-TASK-157 的每小时 catch-up 任务，或管理端的手动
补生成）INSERT，状态是 `FINALIZED`；管理端与客户接口（AIH-TASK-159、160）只读。没有更新与删除路径。AIH-TASK-154 只建表与
触发器，部署后表是空的、没有写入方。行不删除。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_monthly_statements_public_id`）；uuid4，接口里的 `statement_id` |
| `tenant_id` | BIGINT | 非空；外键 → `tenants(id)` `ON DELETE RESTRICT`（`fk_monthly_statements_tenant_id`） |
| `statement_number` | VARCHAR(32) | 非空，唯一（`uq_monthly_statements_statement_number`）；`ST-<YYYYMM>-` 加 8 个 Crockford base32 随机字符，撞了下一轮重来 |
| `period_start` | DATETIME | 非空；账期起点 `start(M)`（马来西亚 1 日 00:00 换成 UTC） |
| `period_end` | DATETIME | 非空；账期终点 `end(M) = start(M+1)`，不含 |
| `cutoff_at` | DATETIME | 非空；T+1 cut-off `cutoff(M)`（新月 2 日 00:00 马来西亚时间换成 UTC，ADR-0003）；`period_start < period_end AND period_end < cutoff_at`（`ck_monthly_statements_period`） |
| `status` | VARCHAR(16) | 非空，`DRAFT` / `FINALIZED` / `VOID`（`ck_monthly_statements_status`）；模型 `Enum(native_enum=False, length=16)`。V1 只写 `FINALIZED`，另外两个值没有写入方 |
| `ledger_high_sequence` | BIGINT | 非空，`>= 0`（`ck_monthly_statements_high_sequence`）；生成时读到的钱包 `version`（见下） |
| `snapshot_json` | JSON | 非空；快照，每个 `schema_version` 的键集合固定，金额是 8 位小数的字符串（设计 §2「快照」）；不含成本、汇率、加价、毛利（INV-7）。`schema_version = 1`；当期订阅费或额度抵扣额不为 0 时为 `2`，多 `total_subscription_fee`（`SUBSCRIPTION_FEE` 账本行之和，≤ 0）与 `allowance_covered_amount`（本期用量统计所含事件的 `usage_events.allowance_covered_amount` 之和，≥ 0，不进期末等式）两个键（设计闸门 #952 v9 §2.6「对账单」，AIH-TASK-305）。已有的版本 1 行不改；没有订阅时仍写版本 1 |
| `generated_by` | BIGINT | 可空；外键 → `users(id)` `ON DELETE RESTRICT`（`fk_monthly_statements_generated_by`）；管理员手动补生成时为其 id，系统生成为 NULL |
| `tax_policy_version_id` | BIGINT | 非空；外键 → `tax_policy_versions(id)` `ON DELETE RESTRICT`（`fk_monthly_statements_tax_policy_version_id`）；`cutoff_at` 时刻生效的税务政策版本，它的 `document_notice` 原文冻结进快照（spec §45.1 `REQ-TAX-001`、ADR-0008 §5） |
| `finalized_at` | DATETIME | 可空；定稿时刻；`FINALIZED` 时必须非空（`ck_monthly_statements_finalized_at`：`status <> 'FINALIZED' OR finalized_at IS NOT NULL`） |
| `created_at` | DATETIME | 非空；写入时刻 |

时间一律不带时区的 UTC。表里没有金额列，也就没有任何 DECIMAL 列；金额只在快照里，是 8 位小数的字符串（INV-10）。

**`ledger_high_sequence` 的含义**（设计 §2「高水位」）：生成账期 `M` 时读一次钱包，`wallets.version`（= 最后一行账本的
`wallet_sequence`）就是高水位 `hw(M)`，钱包余额就是这一行的 `balance_after`。序号不大于它的账本行此刻都已提交、以后不会
再有，所以这份对账单的账本行集合一经生成就冻结；下一期以它为下界取本期的行（`S(M) = A(M; hw(M)) \ A(M-1; hw_prev)`），
每行账本恰好进一份对账单，生成之后才提交的旧行落进下一期、归为上期调整。

约束与索引：

- `uq_monthly_statements_tenant_period (tenant_id, period_start)`：**每个租户每个账期至多一份**（V1 没有更正版本，spec §74.8
  末句）。它是生成的幂等键：已有这一行就返回它、不重算；两个生成者并发时后提交的一方唯一冲突。同时满足 `tenant_id` 外键
  对索引的要求。
- `ix_monthly_statements_period (period_start, tenant_id)`，非唯一：管理端按账期列、告警按账期查缺失的对账单。
- `ix_monthly_statements_generated_by (generated_by)` 与 `ix_monthly_statements_tax_policy_version_id (tax_policy_version_id)`，
  非唯一：**显式声明**（模型与迁移都写），供两个外键使用。不声明的话 MySQL 会为外键自动建一个与外键同名的索引，迁移重跑时的
  形状比对就对不上。
- `uq_monthly_statements_public_id (public_id)`、`uq_monthly_statements_statement_number (statement_number)`：接口按它们找。
- 三个外键都是 `RESTRICT`：删租户、用户或税务政策版本不许连带删掉对账单。
- 四条 CHECK 的条件文本是 `app/models/statements.py` 的常量，迁移里冻结一份，`tests/backend/test_monthly_statements_migration.py`
  比对两边；非法插入（未知状态、账期倒置或空、cut-off 不在账期之后、负的高水位、`FINALIZED` 缺 `finalized_at`）在 SQLite
  与 MySQL 上都被拒绝。

### 触发器（迁移 0035 建，只在 MySQL 上）

| 触发器 | 时机 | 作用 |
| --- | --- | --- |
| `trg_monthly_statements_before_update` | BEFORE UPDATE | `OLD.status <> 'DRAFT'` 时 `SIGNAL SQLSTATE '45000'`（`monthly_statements: a finalized or void statement is immutable`） |
| `trg_monthly_statements_before_delete` | BEFORE DELETE | 同上 |

**定稿的对账单不可变**（INV-12）：`FINALIZED` 与 `VOID` 行的任何 UPDATE（改哪一列都一样）与 DELETE 都被拒绝；只有 `DRAFT`
行可改可删（V1 不产生 `DRAFT` 行）。SQLite 上没有这两个触发器（与 0006 等迁移同一惯例），服务层本来就没有更新与删除路径。
`TRUNCATE` / `DROP` 是 DDL，不经触发器（与 0006 / 0022 相同）；运行账号已没有 DDL 权限（设计闸门 #881、AIH-TASK-272），
迁移账号与 root 仍有，口令只在宿主机 `.env`。测试清理用关外键检查加 `TRUNCATE`，不删触发器。

**迁移与回滚**（设计 §2「数据库」、§8）：

- 0035 只建这一张表与两个触发器，不改任何已有表、不回填。MySQL 上表是**一条**原子的 `CREATE TABLE`（索引、外键与 CHECK
  都在里面），之后各一条 `CREATE TRIGGER`。之前用 inspector 判表：不存在 → 建表再建两个触发器；存在且形状逐项一致（14 列的
  名称、类型与宽度、可空性，三个唯一与三个普通索引的名称与列序，三个外键的引用与 `RESTRICT`——删除规则读
  `information_schema`——，四条 CHECK 名称）→ 再读 `information_schema.TRIGGERS` 逐个比两个触发器的所在表、时机、事件与
  主体（去掉首尾空白后逐字比）：都在且一致不发 DDL，缺了的只补缺的那个（补完中断的升级）；存在但任一项不一致 → 报错点名
  触发器、不发 DDL。表形状不对 → 报错点名表、不发 DDL；处理方法：先确认表没有任何行，为空则手工删表再重跑升级，有行则停下
  按数据事故处理。任何 DDL 之前先查 `@@log_bin` 与 `@@log_bin_trust_function_creators`（与 0022、0030 同一个预检）。
- **表非空时降级被拒**：`downgrade` 先查 `SELECT 1 FROM monthly_statements LIMIT 1`，有任何一行就抛错，不发 DDL、不删行，
  `alembic_version` 仍是 0035——已定稿的对账单是不可变的财务快照，删了无法重建。表为空时先删两个触发器（只删存在的）再删
  表；表不存在时什么都不做；`--sql` 离线模式判断不了是否为空，直接拒绝、不输出 `DROP`。
- **生产只回滚应用镜像，不降级 0035**：154 之后任何一步都可以只回滚镜像，表与已定稿的对账单原样留着。需要修复时一律前滚。

---

## 支付（spec §43、§63、§74.7、§118；ADR-0004、ADR-0006、ADR-0007、ADR-0008、ADR-0015；AIH-TASK-172，迁移 `0036_payments`）

设计依据：[design/AIH-TASK-172-payments-gateway.md](design/AIH-TASK-172-payments-gateway.md)（设计闸门 #580 v3）
§2「数据库」「幂等的三层」、§3 INV-3、INV-6、INV-13 与 §8。两张表：`payments` 一笔充值（Stripe Checkout Session）一行，
`payment_gateway_events` 一个验签通过的 Stripe 事件一行。模型在 `app/models/payments.py`。AIH-TASK-172 只建表，部署后两张
表都是空的、没有写入方；写入方由 AIH-TASK-174..177 陆续加上，支付开关默认关。行不删除（财务记录，长期保留）。

### 幂等的三层（设计 §2，INV-3：同一笔支付永不重复入账）

1. **`uq_payment_gateway_events_event (gateway, gateway_event_id)`**（本节的事件表）：同一事件重复投递只落一行（ADR-0004、
   ADR-0006）。它**只去重投递，不足以挡重复入账**：Stripe 同一笔支付会发出多个不同 id 的事件（ADR-0015），B 的补对账也
   没有事件 id。
2. **`uq_payments_gateway_payment_id`、`uq_payments_gateway_payment_intent_id`**（本节的 `payments`）：一个 Stripe 付款对象
   （会话 `cs_…`、PaymentIntent `pi_…`）只能对应一笔内部支付（spec §118「同一网关支付号不能给两笔内部支付入账」）。
3. 账本 `uq_wallet_transactions_reference (reference_type, reference_id)`，即 `(PAYMENT, payments.public_id)`：一笔内部支付
   至多一条 `TOPUP`（见 `wallet_transactions`，本迁移不碰）。`confirm_payment` 锁住 `payments` 行后再判状态，已是 `PAID`
   就什么也不做；即使绕过也会被这条唯一约束挡住。

### `payments`

**行由谁写**：AIH-TASK-176 的建单 `create_topup` 插入 `PENDING` 行，并在调 Stripe 成功后用条件更新
（`gateway_payment_id IS NULL`）写入会话 id，失败时写 `status_reason = GATEWAY_CREATE_FAILED`；AIH-TASK-174 的
`confirm_payment` 锁住本行后改状态（`PAID` 时与 `TOPUP` 账本行、`PAYMENT_STATUS_CHANGE` 审计同一事务，INV-13）、写确认金额、
PI id、手续费与 `last_reconciled_at`；AIH-TASK-175 的事件处理在 `gateway_payment_id` 为空时从事件**认回会话**（条件更新写
`gateway_payment_id`）。没有删除路径。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_payments_public_id`）；uuid4，对外 id，也是账本引用（`reference_id`）与 Stripe `client_reference_id` |
| `tenant_id` | BIGINT | 非空；外键 → `tenants(id)` `ON DELETE RESTRICT`（`fk_payments_tenant_id`）；入账以它为准（INV-8） |
| `gateway` | VARCHAR(16) | 非空，`STRIPE`（`ck_payments_gateway`）；模型 `Enum(PaymentGateway, native_enum=False, length=16)` |
| `expected_amount` | DECIMAL(20,8) | 非空；客户要付的含税毛额，`> 0` 且只有两位小数（`ck_payments_expected_amount`：`expected_amount > 0 AND expected_amount = ROUND(expected_amount, 2)`） |
| `expected_currency` | CHAR(3) | 非空，`MYR`（`ck_payments_expected_currency`） |
| `wallet_credit_amount` | DECIMAL(20,8) | 非空；入账额，等于 `expected_amount`（`ck_payments_wallet_credit_amount`，ADR-0008）；手续费不影响入账额 |
| `tax_policy_version_id` | BIGINT | 非空；外键 → `tax_policy_versions(id)` `ON DELETE RESTRICT`（`fk_payments_tax_policy_version_id`）；建单时生效的税务政策版本（INV-6） |
| `tax_amount` | DECIMAL(20,8) | 可空，且必须为空（`ck_payments_tax_amount`：`tax_amount IS NULL`）；ADR-0008：未注册 SST |
| `confirmed_amount` | DECIMAL(20,8) | 可空；可信确认时 Stripe 报的金额（进入 `REVIEW_REQUIRED` 时也照样记下，供人工复核） |
| `confirmed_currency` | CHAR(3) | 可空；同上，Stripe 报的币种 |
| `gateway_payment_id` | VARCHAR(255) | 可空，唯一（`uq_payments_gateway_payment_id`）；Checkout Session id（`cs_…`），建单成功或认回会话后写入，之后不变 |
| `gateway_payment_intent_id` | VARCHAR(255) | 可空，唯一（`uq_payments_gateway_payment_intent_id`）；付款后才产生的 PaymentIntent id（`pi_…`），只在没被另一笔占用时写入 |
| `gateway_fee` | DECIMAL(20,8) | 可空；Stripe 余额流水里的逐笔实际手续费（MYR，spec §44）；拿不到或币种不是 MYR 时为空 |
| `status` | VARCHAR(20) | 非空，`PENDING` / `PAID` / `FAILED` / `EXPIRED` / `CANCELLED` / `REVIEW_REQUIRED`（`ck_payments_status`）；模型 `Enum(PaymentStatus, native_enum=False, length=20)` |
| `status_reason` | VARCHAR(64) | 可空；设计 §2「状态原因」的取值（`AMOUNT_MISMATCH`、`GATEWAY_EXPIRED`、`GATEWAY_CREATE_FAILED` 等）；进入 `PAID` 时清空 |
| `review_required_at` | DATETIME | 可空；进入 `REVIEW_REQUIRED` 的时刻，那时必须非空（`ck_payments_review_at`：`status <> 'REVIEW_REQUIRED' OR review_required_at IS NOT NULL`）；告警的 24 小时窗口用它 |
| `expires_at` | DATETIME | 非空；建单时刻 + 待付超时 |
| `paid_at` | DATETIME | 可空；本系统做出可信确认的时刻（不是 Stripe 的付款时刻） |
| `last_reconciled_at` | DATETIME | 可空；每次向 Stripe 查询后更新 |
| `created_at` / `updated_at` | DATETIME | 非空 |
| `resolution` | VARCHAR(16) | 可空；人工结案的方式：`CREDITED`（按实付入账，支付转 `PAID`）/ `CLOSED`（不入账结案，支付转 `FAILED`）（`ck_payments_resolution`：`resolution IS NULL OR resolution IN ('CREDITED', 'CLOSED')`）；模型 `Enum(PaymentResolution, native_enum=False, length=16)`；迁移 0037 加 |
| `resolved_at` | DATETIME | 可空；管理员提交结案的时刻；迁移 0037 加 |
| `resolved_by_user_id` | BIGINT | 可空；外键 → `users(id)` `ON DELETE RESTRICT`（`fk_payments_resolved_by_user_id`）；操作的管理员；迁移 0037 加 |
| `resolution_reason` | VARCHAR(255) | 可空；管理员填的原因（去掉首尾空白后 1–255 字），只进库与审计、不进日志；迁移 0037 加 |

`PAID` 时三个字段必须非空：`ck_payments_paid_fields`：`status <> 'PAID' OR (paid_at IS NOT NULL AND confirmed_amount IS NOT
NULL AND confirmed_currency IS NOT NULL)`。时间一律不带时区的 UTC；金额一律 DECIMAL(20,8)（INV-10），与 Stripe 比较时换算成
整数分。

状态：`PENDING` 建单；`PAID` 与 `REVIEW_REQUIRED` 是「终结」，`confirm_payment` 不再改变它们（`REVIEW_REQUIRED` 永不自动入账，
由支付第二批的人工出口处理）；`EXPIRED` / `FAILED` 不是终态，之后到账照样入账（ADR-0007）；`CANCELLED` 本批没有产生路径。

**人工结案**（AIH-TASK-179，迁移 `0037_payment_review`；设计依据
[design/AIH-TASK-179-payments-review.md](design/AIH-TASK-179-payments-review.md)（设计闸门 #585 v3）§2「数据库」、§4、§8）：
`resolution`、`resolved_at`、`resolved_by_user_id`、`resolution_reason` 四列**只由 AIH-TASK-182 的 `resolve_review` 写**：
管理员对 `REVIEW_REQUIRED` 的支付选「按实付入账」（`CREDITED`，支付转 `PAID`，同一事务写 `TOPUP` 账本行）或「不入账结案」
（`CLOSED`，支付转 `FAILED`），与 `PAYMENT_REVIEW_RESOLVED` 审计同一事务（INV-13）。已有行与其他写入方写的行四列全为空。
`ck_payments_resolution_fields` 让**结案即终态**（INV-3）：

```text
(resolution IS NULL AND resolved_at IS NULL AND resolved_by_user_id IS NULL AND resolution_reason IS NULL)
OR (resolution IS NOT NULL AND resolved_at IS NOT NULL AND resolved_by_user_id IS NOT NULL
    AND resolution_reason IS NOT NULL AND review_required_at IS NOT NULL
    AND ((resolution = 'CREDITED' AND status = 'PAID') OR (resolution = 'CLOSED' AND status = 'FAILED')))
```

四列要么全空、要么全不空；结案的行必须进过复核（`review_required_at` 非空），且 `CREDITED` 只配 `PAID`、`CLOSED` 只配
`FAILED`。任何路径把已结案的行改成别的状态（例如 `CLOSED` 的 `FAILED` 被自动确认改成 `PAID`）、或只清掉部分结案字段，都被
数据库拒绝；`confirm_payment` 也把 `resolution` 不为空的行当作终态（AIH-TASK-180）。

约束与索引：

- 三个唯一约束见上表；后两个是幂等的第二层。三个都允许多行为 NULL（未建会话、未付款的单子）。
- `ix_payments_tenant_created (tenant_id, created_at)`：按租户列支付；同时满足 `tenant_id` 外键对索引的要求。
- `ix_payments_status_created (status, created_at)`：按状态扫（补对账、过期处理）。
- `ix_payments_reuse (tenant_id, status, expected_amount, created_at)`：60 秒同额复用的查找（ADR-0007）。
- `ix_payments_tax_policy_version_id (tax_policy_version_id)`：**显式声明**（模型与迁移都写），供外键使用；不声明的话 MySQL
  会为外键自动建一个模型里没有的索引（与 0035 同一理由）。
- `ix_payments_review_required_at (review_required_at)`：告警查最近 24 小时进入复核的支付。
- `ix_payments_resolved_by_user_id (resolved_by_user_id)`（迁移 0037）：外键列的**显式**索引，与
  `ix_payments_tax_policy_version_id` 同一理由。
- 三个外键都是 `RESTRICT`：删租户、税务政策版本或做过结案的管理员账号，都不许连带删掉支付记录
  （`fk_payments_resolved_by_user_id` 由迁移 0037 加）。
- 0036 的八条 CHECK 与 0037 的两条（`ck_payments_resolution`、`ck_payments_resolution_fields`）的条件文本是
  `app/models/payments.py` 的常量，迁移里各冻结一份，`tests/backend/test_payments_migration.py` 与
  `tests/backend/test_payment_review_migration.py` 比对两边；非法插入在 SQLite 与 MySQL 上都被拒绝。

### `payment_gateway_events`

**行由谁写**：只有 AIH-TASK-175：回调验签通过后插入（`RECEIVED`，或不处理的事件类型、`livemode` 不一致时 `IGNORED`）；同一
事件 id 内容不同的重复投递只写 `fingerprint_conflict_at`、不覆盖原行；事件处理任务领取（`PROCESSING`、租约、`attempts + 1`）、
写 `payment_id` 与处理结果。验签失败、解析失败的请求不落库。没有删除路径。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `gateway` | VARCHAR(16) | 非空，`STRIPE`（`ck_payment_gateway_events_gateway`）；模型 `Enum(PaymentGateway, native_enum=False, length=16)` |
| `gateway_event_id` | VARCHAR(255) | 非空；Stripe 事件 id（`evt_…`）；与 `gateway` 一起唯一（`uq_payment_gateway_events_event`） |
| `event_type` | VARCHAR(64) | 非空；例如 `checkout.session.completed` |
| `payment_id` | BIGINT | 可空；外键 → `payments(id)` `ON DELETE RESTRICT`（`fk_payment_gateway_events_payment_id`）；匹配到支付后写入 |
| `payload_fingerprint` | CHAR(64) | 非空；原始请求体的 SHA-256，小写十六进制（原始请求体本身不存） |
| `verification_status` | VARCHAR(16) | 非空，`VERIFIED`（`ck_payment_gateway_events_verification_status`）：只保存验签通过的事件；模型 `Enum(PaymentEventVerificationStatus, native_enum=False, length=16)` |
| `processing_status` | VARCHAR(16) | 非空，`RECEIVED` / `PROCESSING` / `RETRY` / `PROCESSED` / `IGNORED` / `UNMATCHED` / `REJECTED`（`ck_payment_gateway_events_processing_status`）；模型 `Enum(PaymentEventProcessingStatus, native_enum=False, length=16)` |
| `attempts` | INT | 非空，缺省 0；每次领取加一 |
| `next_attempt_at` | DATETIME | 非空；落库时等于 `received_at`（`IGNORED` 也一样），`RETRY` 时按退避推后 |
| `lease_until` | DATETIME | 可空；`PROCESSING` 的租约，过期可被重领（INV-14） |
| `last_error_code` | VARCHAR(64) | 可空；`LIVEMODE_MISMATCH`、`GATEWAY_REFERENCE_TAKEN`、`NO_GATEWAY_REFERENCE`、Stripe 的错误码等；进入 `PROCESSED` 时清空 |
| `fingerprint_conflict_at` | DATETIME | 可空；同一事件 id 后来收到内容不同的请求体时记下（告警 P1） |
| `received_at` | DATETIME | 非空；落库时刻 |
| `processed_at` | DATETIME | 可空；进入 `PROCESSED`、`IGNORED`、`UNMATCHED`、`REJECTED` 时写入 |
| `metadata_json` | JSON | 非空；只存设计 §6 的白名单字段（`type`、`livemode`、`created`、`object_id`、`client_reference_id`、`payment_status`、`status`、`amount_total`、`currency`、`payment_intent`），**不存原始请求体**（其中有客户邮箱、姓名等个人数据） |

约束与索引：

- `uq_payment_gateway_events_event (gateway, gateway_event_id)`：幂等的第一层，同一事件重复投递只落一行。
- `ix_payment_gateway_events_due (processing_status, next_attempt_at)`：事件任务领取到期的 `RECEIVED` / `RETRY`
  （`FOR UPDATE SKIP LOCKED`）。
- `ix_payment_gateway_events_payment_id (payment_id)`：**显式声明**，供外键使用，也用来按支付查它的事件。
- `ix_payment_gateway_events_received (received_at)`：告警查最早的未处理事件。
- 外键 `RESTRICT`：有事件指向的支付不许删除。
- 三条 CHECK 同 `payments`，条件文本是模型的常量、迁移冻结一份，测试比对两边；非法插入在 SQLite 与 MySQL 上都被拒绝。

### 迁移与回滚（设计 §8）

- 0036 只建这两张新表，不改任何已有表、不回填。MySQL 上每张表是**一条**原子的 `CREATE TABLE`（索引、外键与 CHECK 都在里面），
  先 `payments`、再 `payment_gateway_events`。之前用 inspector 判两张表：都不存在 → 建表；任一已存在 → 报错点名那张表、
  不发任何 DDL（不做逐项形状比较，生产上只会执行一次）；处理方法：先确认表没有任何行，为空则手工删表（先事件表、后
  `payments`）再重跑升级，有行则停下按数据事故处理。`--sql` 离线模式输出两条 `CREATE TABLE`。
- **表非空时降级被拒**：`downgrade` 先对存在的每张表查 `SELECT 1 … LIMIT 1`，任何一张有行就抛错（点名那张表），不发 DDL、
  不删行，`alembic_version` 仍是 0036——支付与网关事件是财务记录，删了无法重建。都为空时先删 `payment_gateway_events`、
  再删 `payments`；不存在的表跳过；`--sql` 离线模式判断不了是否为空，直接拒绝、不输出 `DROP`。
- **生产的回滚是关支付开关，不降级 0036**：已有支付与账本行保留。需要修复时一律前滚。
- 0037 只给 `payments` 加四列、索引、外键与两条 CHECK，**不回填**（已有行四列全为空，满足 CHECK）。升级前用 inspector
  读列：四列任一已存在 → 报错点名那几列、不发任何 DDL；否则 MySQL 上发**一条**原子的 `ALTER TABLE payments`（四列、索引、
  外键、两条 CHECK 都在里面），失败时表不变、可以直接重跑。`--sql` 离线模式输出这一条 `ALTER TABLE`。只在 MySQL 上跑。
- **有结案行时降级被拒**：`downgrade` 先查 `SELECT 1 FROM payments WHERE resolution IS NOT NULL LIMIT 1`，有行就抛错，不发
  DDL、不删行，`alembic_version` 仍是 0037——结案是人工的财务结论，删了无法重建。没有结案行时按「两条 CHECK → 外键 → 索引 →
  四列」的顺序删（先删外键再删它依赖的索引，MySQL 错误 1553），每一项只在仍存在时删，中途失败可以直接重跑；`--sql` 离线模式
  判断不了有没有结案行，直接拒绝、不输出 DDL。生产的回滚同样是关支付开关，不降级 0037。

## `payment_settings`（spec §42、§71；ADR-0007、ADR-0010；AIH-TASK-188，迁移 `0038_payment_settings`）

设计依据：[design/AIH-TASK-188-payment-settings-portal.md](design/AIH-TASK-188-payment-settings-portal.md)（设计闸门 #587 v3）
§2「数据库」、§3 INV-6、INV-10、§4 与 §8。支付的金额规则、同额复用窗口与待付超时，**恰好一行**（`id = 1`），管理端可改
（spec §42「通过管理端设置配置」，前端不写死）。模型在 `app/models/payment_settings.py`。取代 A 的四个配置项
`payment_topup_min`、`payment_topup_max`、`payment_pending_timeout_seconds`、`payment_reuse_window_seconds`（由 AIH-TASK-189
删除）；`payments_enabled`、`payment_topups_open`、建单允许名单仍是配置项（运维开关）。

**行由谁写**：迁移 0038 插入种子行；之后只有 AIH-TASK-189 的 `update_payment_settings`（`app/services/payment_settings.py`）改
它：全部字段整体替换，条件更新 `WHERE id = 1 AND version = <读到的版本>`，`version + 1`、`updated_at`、`updated_by_user_id`
一起写，与 `PAYMENT_SETTINGS_UPDATE` 审计（`entity_type = payment_settings`、`entity_id = 1`，`before` / `after` 为全部业务字段
与 `version`）同一事务（INV-6、INV-13）；影响 0 行就是版本冲突（409）。新值与旧值相同也 +1 版本、写审计。没有插入与删除路径。

**谁读**：建单（A 的 `create_topup`，在快速校验开始时读一次，整次建单用这一份：金额规则、最小恢复额的缓冲、复用窗口、
`expires_at = now + pending_timeout_seconds`）；客户的充值选项（`GET /api/v1/customer/topup-options`，AIH-TASK-190：最低额、
最高额、推荐金额、最小恢复额与生效的最低额）；管理端支付设置（`GET` / `PUT /api/v1/admin/payment-settings`，AIH-TASK-191）。
读不到这一行（迁移没跑）时这几处一律 503 `PAYMENTS_MISCONFIGURED`。

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | INT | 主键，不自增；恒为 1（`ck_payment_settings_singleton`：`id = 1`） |
| `min_amount` | DECIMAL(20,8) | 非空；最低充值额，2.00–999999.99、两位小数（`ck_payment_settings_min_amount`：`min_amount >= 2 AND min_amount <= 999999.99 AND min_amount = ROUND(min_amount, 2)`） |
| `max_amount` | DECIMAL(20,8) | 可空；最高充值额，为空时单笔上限是 999999.99（A 的金额正则）；不为空时不小于 `min_amount`、不大于 999999.99、两位小数（`ck_payment_settings_max_amount`：`max_amount IS NULL OR (max_amount >= min_amount AND max_amount <= 999999.99 AND max_amount = ROUND(max_amount, 2))`） |
| `recovery_buffer` | DECIMAL(20,8) | 非空；最小恢复额的余额缓冲（ADR-0010），0.01–999999.99、两位小数（`ck_payment_settings_recovery_buffer`：`recovery_buffer >= 0.01 AND recovery_buffer <= 999999.99 AND recovery_buffer = ROUND(recovery_buffer, 2)`）；**不能为 0**，见下 |
| `preset_amounts` | JSON | 非空；推荐金额，**定点字符串**的数组（例如 `["50.00","100.00"]`，不用 JSON 数字，免得浮点解析，INV-10）；形状（1–8 个、互不相同、严格升序、都在最低额与最高额之间）由 189 的服务校验，数据库不管 |
| `reuse_window_seconds` | INT | 非空；60 秒同额复用的窗口（ADR-0007），0–300（`ck_payment_settings_reuse_window_seconds`） |
| `pending_timeout_seconds` | INT | 非空；待付超时，2400–86400（`ck_payment_settings_pending_timeout_seconds`） |
| `version` | INT | 非空；乐观锁，`>= 1`（`ck_payment_settings_version`），每次修改 +1；两个管理员同时改，后提交者 409 |
| `updated_at` | DATETIME | 非空；最后修改的时刻（种子行为迁移执行的时刻），不带时区的 UTC |
| `updated_by_user_id` | BIGINT | 可空；外键 → `users(id)` `ON DELETE RESTRICT`（`fk_payment_settings_updated_by_user_id`）；最后修改的管理员，种子行为空 |

**最小恢复额**（设计 §2，189 实现，不落库）：`billing_mode = PREPAID` 且余额 `≤ 0` 的租户建单时，最低额是
`max(min_amount, ceil(−balance + recovery_buffer))`（向上取到分）。缓冲至少 0.01，所以按这个金额充值后余额至少 RM0.01、严格
大于 0（spec §42）；缓冲若能为 0，欠整分的租户（例如欠 RM50、充 RM50）充值后余额正好为 0、仍然停机。

约束与索引：

- **恰好一行**：主键 `id` 加 `ck_payment_settings_singleton`；第二行（`id = 2`）被 CHECK 拒绝，再插 `id = 1` 被主键拒绝。
- 六条字段 CHECK 管范围与精度（两位小数用 `= ROUND(…, 2)`），越界、三位小数、缓冲为 0、`max_amount < min_amount` 都被数据库
  拒绝。七条 CHECK 的条件文本是 `app/models/payment_settings.py` 的常量，迁移里冻结一份，
  `tests/backend/test_payment_settings_migration.py` 比对两边；非法插入在 SQLite 与 MySQL 上都被拒绝。
- `ix_payment_settings_updated_by_user_id (updated_by_user_id)`：外键列的**显式**索引（与 `payments` 的外键索引同一理由：不声明
  的话 MySQL 会自动建一个模型里没有的索引）。
- 外键 `RESTRICT`：改过设置的管理员账号不许连带删掉这一行。

**种子值**（迁移 0038 写入；与 A 的配置项缺省一致，部署前后建单行为不变）：

| 列 | 值 |
| --- | --- |
| `id` | 1 |
| `min_amount` | 10.00 |
| `max_amount` | NULL |
| `recovery_buffer` | 10.00 |
| `preset_amounts` | `["50.00","100.00","300.00","500.00","1000.00"]` |
| `reuse_window_seconds` | 60 |
| `pending_timeout_seconds` | 3600 |
| `version` | 1 |
| `updated_at` | 迁移执行的时刻（MySQL 的 `UTC_TIMESTAMP()`） |
| `updated_by_user_id` | NULL |

单元测试的 SQLite 由模型 `create_all` 建表，**不带种子行**：需要它的测试自己写入。

### 迁移与回滚（设计 §8）

- 0038 只建这一张新表并插入种子行，不改任何已有表、不读写任何已有行。只在 MySQL 上跑。升级前用 inspector 判表：已存在 →
  报错、不发任何 DDL、不写行（不做形状比较）；否则发**一条**原子的 `CREATE TABLE`（列、主键、索引、外键、七条 CHECK 都在里面），
  再发一条 `INSERT` 写种子行（与写 `alembic_version` 同一事务提交）。建表之后、提交之前中断时表在而没有行，重跑在第一步报错：
  确认表为空后手工 `DROP TABLE payment_settings` 再重跑。`--sql` 离线模式输出这两条语句。
- `downgrade`：`--sql` 离线模式直接拒绝、不输出 DDL；表不存在 → 跳过；否则删表，不检查行——设置的每次修改都在
  `PAYMENT_SETTINGS_UPDATE` 审计里（含前后值与版本），删表不丢财务数据。再升级时重新写入种子行，之前改过的值要由管理员照审计
  重新设置。
- **生产的回滚是关充值开关**（`BILLING_PAYMENT_TOPUPS_OPEN=false`、清空建单允许名单后重启），不降级 0038。

---

## 支付收据（spec §43、§45、§45.1、§106；ADR-0008 §5；AIH-TASK-196，迁移 `0039_payment_receipts`）

设计依据：[design/AIH-TASK-196-payment-receipts.md](design/AIH-TASK-196-payment-receipts.md)（设计闸门 #589 v2）
§2「数据库」「编号」、§3 INV-3、INV-6、INV-10、§6「数据保留」与 §8。两张表：`receipt_number_series` 是收据编号的计数器，
每个马来西亚日历年一行；`payment_receipts` 是每笔 `PAID` 支付至多一张的收据，开具时把收据数据冻结进快照，之后不可改、不可删。
模型在 `app/models/receipts.py`。AIH-TASK-196 只建表、系列行与触发器，部署后收据表是空的、系列表 74 行都是 0，没有写入方。

**行由谁写**：只有 AIH-TASK-197 的 `issue_receipt`（`app/services/receipts.py`）。它在调用方的入账事务里（A 的
`confirm_payment`、B 的人工按实付入账，AIH-TASK-200；补发扫描每笔一个事务，AIH-TASK-201）先做只读检查，再
`SELECT … FOR UPDATE` 锁住 `issued_at` 的马来西亚年份那一行系列、`last_sequence + 1`，然后 INSERT 收据（同一事务里写付款
邮件 outbox 行）。回滚时系列行一起回滚，不留空号。没有任何更新收据、删除收据、插入或删除系列行的路径。

**谁读**：收据下载（客户 `GET /api/v1/customer/receipts/{receipt_id}/download`，AIH-TASK-202；管理员
`GET /api/v1/admin/receipts/{receipt_id}/download`，AIH-TASK-203：都从 `snapshot_json` 即时生成 PDF，AIH-TASK-199）；客户的
收据列表 `GET /api/v1/customer/receipts`，以及 C 的支付列表与详情、B 的管理端支付列表与详情里的收据字段（AIH-TASK-202、
203）；补发扫描找没有收据的 `PAID` 支付、告警数 `paid_at` 1 小时后仍没有收据的支付（`wallet_negative_balance` 维度，
AIH-TASK-201）。

### `receipt_number_series`（编号计数器，迁移预建 74 行）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `series_year` | SMALLINT | 主键，**不自增**（模型 `autoincrement=False`，MySQL 上没有 `AUTO_INCREMENT`，迁移的形状检查核对）；马来西亚日历年，2026–2099（`ck_receipt_number_series_year`：`series_year BETWEEN 2026 AND 2099`） |
| `last_sequence` | INT | 非空，缺省 0；这一年已分配的最大序号，0–999999（`ck_receipt_number_series_sequence`：`last_sequence BETWEEN 0 AND 999999`） |

- **系列行预建**：迁移 0039 插入 2026 至 2099 每年一行（74 行，`last_sequence = 0`），应用不插入、不删除系列行（按需插入会
  让并发开具撞主键、把入账事务一起带失败，设计 §9）。2099 年之后要用新的迁移同时放宽两张表上的年份 CHECK 并插入新的系列行
  （过设计闸门）。年份没有系列行或 `last_sequence` 已是 999999 时开具检查不过（`RECEIPT_SERIES_UNAVAILABLE`）：入账照常、
  收据由补发扫描再试，1 小时后告警 P2。
- **编号按年连续**：并发的开具在当年的系列行锁上排队，后到者读到先到者提交后的 `last_sequence`，所以同一年份内编号按分配
  顺序连续、唯一、不复用（spec §45）；年份交界的两笔各锁各的行。
- **不要手工把 `last_sequence` 改小或清空系列表**：下一次开具会分配已用过的序号（被 `uq_payment_receipts_series_sequence`
  拒绝、开具失败），迁移重跑也会拒绝（见下）。
- 单元测试的 SQLite 由模型 `create_all` 建表，**不带系列行**：需要它的测试自己写入。

### `payment_receipts`

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_payment_receipts_public_id`）；uuid4，对外 id（接口里的 `receipt_id`） |
| `payment_id` | BIGINT | 非空，唯一（`uq_payment_receipts_payment_id`）；外键 → `payments(id)` `ON DELETE RESTRICT`（`fk_payment_receipts_payment_id`）；**每笔支付至多一张** |
| `tenant_id` | BIGINT | 非空；外键 → `tenants(id)` `ON DELETE RESTRICT`（`fk_payment_receipts_tenant_id`）；等于支付的 `tenant_id`（客户接口按它过滤，INV-8） |
| `receipt_number` | VARCHAR(32) | 非空，唯一（`uq_payment_receipts_receipt_number`）；`ACV-AIR-<series_year:04d>-<sequence:06d>`，例如 `ACV-AIR-2026-000001`；模型常量 `RECEIPT_NUMBER_LENGTH = 32` |
| `series_year` | SMALLINT | 非空，2026–2099（`ck_payment_receipts_series_year`：`series_year BETWEEN 2026 AND 2099`）；`issued_at` 换算成马来西亚时间（UTC+8）后的年份 |
| `sequence` | INT | 非空，1–999999（`ck_payment_receipts_sequence`：`sequence BETWEEN 1 AND 999999`）；与 `series_year` 一起唯一（`uq_payment_receipts_series_sequence`） |
| `amount` | DECIMAL(20,8) | 非空；这笔支付的 `TOPUP` 账本行金额，`> 0` 且只有两位小数（`ck_payment_receipts_amount`：`amount > 0 AND amount = ROUND(amount, 2)`，INV-10） |
| `currency` | CHAR(3) | 非空，`MYR`（`ck_payment_receipts_currency`：`currency = 'MYR'`） |
| `tax_policy_version_id` | BIGINT | 非空；外键 → `tax_policy_versions(id)` `ON DELETE RESTRICT`（`fk_payment_receipts_tax_policy_version_id`）；等于支付建单时的税务政策版本，它的 `document_notice` 原文冻结进快照（INV-6、ADR-0008 §5） |
| `snapshot_json` | JSON | 非空；快照，`schema_version = 1`，键集合固定（收据号、开具时刻、开具方、客户公司名、支付的 id / 付款时刻 / 金额 / 币种 / 状态 / 网关 / 网关参考号 / 付款方式、税务说明，设计 §2「快照」）；金额是两位小数的定点字符串；不含手续费、`expected_amount`、状态原因、内部 id 与任何成本类字段（INV-7） |
| `issued_at` | DATETIME | 非空；开具时刻，不带时区的 UTC、精确到秒（与快照里的 `issued_at` 相同） |

`amount` 与 `currency` 另存成列，供列表与 CHECK 使用，与快照里的值相同。PDF 每次下载都从快照即时生成，不存文件；改公司名、
改税务政策都不改变已开具的收据（spec §106）。

约束与索引：

- `uq_payment_receipts_payment_id (payment_id)`：每笔支付至多一张（INV-3：开具幂等，已有就返回它）；也是 `payment_id` 外键
  用的索引。
- `uq_payment_receipts_series_sequence (series_year, sequence)` 与 `uq_payment_receipts_receipt_number (receipt_number)`：
  编号唯一（编号由系列行锁分配，这两条是数据库兜底）。
- `ix_payment_receipts_tenant_issued (tenant_id, issued_at, id)`，非唯一：客户的收据列表（按 `issued_at`、`id` 降序）；同时满足
  `tenant_id` 外键对索引的要求。
- `ix_payment_receipts_tax_policy_version_id (tax_policy_version_id)`，非唯一：外键列的**显式**索引（与 `monthly_statements`、
  `payments` 同一理由：不声明的话 MySQL 会为外键自动建一个模型里没有的索引，迁移重跑时的形状比对就对不上）。
- 三个外键都是 `RESTRICT`：删支付、租户或税务政策版本不许连带删掉收据。
- 两张表六条 CHECK 的条件文本是 `app/models/receipts.py` 的常量，迁移里冻结一份，
  `tests/backend/test_payment_receipts_migration.py` 比对两边；非法插入（序号 0 与 1000000、年份 2025 与 2100、金额 0、负数与
  三位小数、币种 USD、系列计数 -1 与 1000000）与唯一冲突（同一支付两张、同一年份同一序号、同一收据号）在 SQLite 与 MySQL 上
  都被拒绝。

### 触发器（迁移 0039 建，只在 MySQL 上）

| 触发器 | 时机 | 作用 |
| --- | --- | --- |
| `trg_payment_receipts_before_update` | BEFORE UPDATE | 无条件 `SIGNAL SQLSTATE '45000'`（`payment_receipts rows are immutable`） |
| `trg_payment_receipts_before_delete` | BEFORE DELETE | 同上 |

**收据行不可改、不可删**（§6「数据保留」：收据行永久保留）：任何 UPDATE（改哪一列都一样）与 DELETE 都被拒绝；没有作废与更正
（设计 §1）。因为行不可删，编号永不复用。系列表上没有触发器（`issue_receipt` 要改 `last_sequence`）。SQLite 上没有这两个触发器
（与 0035 同一惯例），服务层本来就没有更新与删除路径。`TRUNCATE` / `DROP` 是 DDL，不经触发器（与 0006 / 0035 相同）；运行账号已没有
DDL 权限（设计闸门 #881、AIH-TASK-272），迁移账号与 root 仍有，口令只在宿主机 `.env`。测试清理用关外键检查加 `TRUNCATE`，不删触发器。

### 迁移与回滚（设计 §2「数据库」、§8）

- 0039 只建这两张新表、插入系列行、建两个触发器，不改任何已有表、不读写任何已有行。MySQL 上每张表是**一条**原子的
  `CREATE TABLE`（主键、索引、外键与 CHECK 都在里面），顺序：`receipt_number_series` → 插入 74 行的**一条** `INSERT` →
  `payment_receipts` → 两条 `CREATE TRIGGER`。缺什么建什么（补完在任一步之间中断的升级）。
- 之前先检查、不对就报错且不发 DDL、不写行：存在的表逐项比形状（列的名称、类型与宽度、可空性，**不比服务端默认值**；主键、索引、
  外键与 `RESTRICT`、CHECK 名称；另核对 `series_year` 没有 `AUTO_INCREMENT`）；MySQL 上读 `information_schema.TRIGGERS` 逐个比
  两个触发器的所在表、时机、事件与主体；再看系列行：`payment_receipts` 不存在或为空时，系列表 0 行 → 插入 74 行，恰好 74 行、
  年份恰好 2026–2099、计数都在 0–999999 → 不动，其他 → 报错；`payment_receipts` 有行时，系列表不存在或 0 行也报错（补插会从 0
  起编号，与已开具的序号相撞），恰好 74 行时每个年份的 `last_sequence` 还要不小于收据里该年份的 `MAX(sequence)`。
- 预检 `@@log_bin` 与 `@@log_bin_trust_function_creators`（与 0035 同一个）只在要发 DDL 时跑，排在第一条写入之前；只缺系列行、
  不需要任何 DDL 时只发那一条 `INSERT`、不跑预检。`--sql` 离线模式按「什么都没做过」输出全部语句。
- **收据表非空时降级被拒**：`downgrade` 先查 `SELECT 1 FROM payment_receipts LIMIT 1`，有任何一行就抛错，不发 DDL、不删行，
  `alembic_version` 仍是 0039——收据是不可变的财务快照，删了编号就会复用。为空时先删两个触发器（只删存在的），再删
  `payment_receipts`、再删 `receipt_number_series`；每张表只在存在时删：`payment_receipts` 已不存在时照样删系列表（补完在两次
  `DROP` 之间中断的降级），两张都不在时不发 DDL。`--sql` 离线模式判断不了是否为空，直接拒绝、不输出 `DROP`。
- **生产只回滚应用镜像，不降级 0039**：回滚到 AIH-TASK-200 之前的镜像后新入账不再开具收据，重新部署后补发扫描补开（不发
  邮件）。需要修复时一律前滚。

---

## `provider_cost_reconciliations`（spec §14、§17.1、§19、§74.5；ADR-0016；AIH-TASK-242，迁移 `0041_provider_cost_recon`）

设计依据：[design/AIH-TASK-242-provider-cost-reconciliation.md](design/AIH-TASK-242-provider-cost-reconciliation.md)（设计闸门
#755 v1，建立在毛利分析设计闸门 #709 v2 之上）§2「数据库（迁移 0041，AIH-TASK-242）」、§3 INV-6、INV-10、§4、§6 与 §8。
一行是一个供应商 × 范围 × UTC 自然月的**实际成本记录**：管理员按供应商账单或 Console 成本页手工录入的来源币种原值（不含税），
按期间最后一刻生效的已发布汇率版本换算成的 MYR，以及确认那一刻范围内的估算与诊断计数快照。行**只插入**，不改、不删。模型在
`app/models/provider_cost_reconciliations.py`。AIH-TASK-242 只建表与触发器，部署后表是空的，没有写入方。

**口径**：

- **期间 = UTC 自然月**：`billing_month` 是 `YYYY-MM`，`period_start` 是该月 1 日 00:00 UTC，`period_end` 是下月 1 日 00:00 UTC，
  左闭右开；**不是** ADR-0003 的马来西亚月（与 Console 成本页的日边界一致）。
- **范围 `AI_MODULE`**：经 AI 模块发出的调用，判据是用量事件的 `event_id` 出现在 `ai_usage_outbox` 里；集成方用自己的密钥上报的
  同供应商用量不在范围内。`scope` 只许这一个值（CHECK），覆盖方式 `coverage_method` 只许 `PERIOD_AGGREGATE`（供应商 × 期间一个
  合计数，不分模型、不落到逐请求）。
- **只插入**：更正 = 追加一行取代行（`supersedes_id` 指向被取代的那一行，必填 `reason`），旧行保留、不改。
- **取代链与当前版本**：同一供应商、范围、月份至多一个根（`supersedes_id` 为空的行），每行至多被取代一次，取代者与被取代者必是同一
  供应商、范围、月份，所以每月的记录是一条单链。**当前版本 = 没有任何行的 `supersedes_id` 指向它**；已被取代 = 有。没有状态列，
  派生状态不需要改行。

| 列 | 类型 | 约束 / 含义 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_provider_cost_reconciliations_public_id`）；uuid4，对外 id（接口里的 `reconciliation_id`） |
| `provider_id` | BIGINT | 非空；外键 → `ai_providers(id)` `ON DELETE RESTRICT`（`fk_provider_cost_reconciliations_provider_id`） |
| `scope` | VARCHAR(16) | 非空；只许 `AI_MODULE`（`ck_provider_cost_reconciliations_scope`：`scope IN ('AI_MODULE')`） |
| `billing_month` | CHAR(7) | 非空；`YYYY-MM`，UTC 自然月；格式由应用层校验（同 `base_currency` 不做正则 CHECK 的惯例） |
| `period_start`、`period_end` | DATETIME | 非空；不带时区的 UTC，月首与下月首（`ck_provider_cost_reconciliations_period`：`period_start < period_end`），把口径写死在行上 |
| `source_document_reference` | VARCHAR(255) | 非空；来源说明（例：工作区名称 + 月份 + 页面或账单号）；不写合同价 |
| `source_currency` | CHAR(3) | 非空；录入币种 |
| `source_total` | DECIMAL(20,8) | 非空；录入的实际成本（来源币种原值，不含税），`>= 0`（`ck_provider_cost_reconciliations_source_total`） |
| `fx_rate_version_id` | BIGINT | 可空；期间最后一刻（`period_end − 1µs`）生效的已发布汇率版本；外键 → `fx_rate_versions(id)` `ON DELETE RESTRICT`（`fk_provider_cost_reconciliations_fx_rate_version_id`）；MYR 录入时为空 |
| `fx_rate_applied` | DECIMAL(24,10) | 可空；该版本的汇率值（与 `fx_rate_versions.rate` 同精度）；MYR 录入时为空 |
| `reconciled_cost_myr` | DECIMAL(20,8) | 非空；换算后的实际 MYR 成本，`>= 0`（`ck_provider_cost_reconciliations_reconciled_cost`）；MYR 录入时等于 `source_total`，否则 `quantize_money(source_total × fx_rate_applied)` |
| `coverage_method` | VARCHAR(32) | 非空；只许 `PERIOD_AGGREGATE`（`ck_provider_cost_reconciliations_coverage_method`） |
| `estimated_event_count` | BIGINT | 非空，`>= 0`；确认时范围内已处理事件数 |
| `unprocessed_event_count` | BIGINT | 非空，`>= 0`；确认时期间内属于 AI 模块、尚未 `PROCESSED` 的事件数（不限供应商） |
| `outbox_unsettled_count` | BIGINT | 非空，`>= 0`；确认时 `created_at` 在期间内、状态 `PENDING / SENDING / HELD / DEAD` 的 outbox 行数 |
| `outbox_discarded_count` | BIGINT | 非空，`>= 0`；同一区间状态 `DISCARDED` 的 outbox 行数 |
| `estimated_source_cost` | DECIMAL(20,8) | 非空，`>= 0`；确认时范围内已处理事件里来源币种等于录入币种的 `provider_source_cost` 之和 |
| `estimated_cost_myr` | DECIMAL(20,8) | 非空，`>= 0`；确认时范围内已处理事件的 `estimated_provider_cost_myr` 之和 |
| `supersedes_id` | BIGINT | 可空；被本行取代的那一行，根为空 |
| `reason` | VARCHAR(255) | 可空；更正理由，根为空、取代行必填 |
| `created_by` | BIGINT | 非空；确认的管理员；外键 → `users(id)` `ON DELETE RESTRICT`（`fk_provider_cost_reconciliations_created_by`） |
| `created_at` | DATETIME | 非空；整秒 UTC |
| `root_slot` | INT | STORED 生成列 `CASE WHEN supersedes_id IS NULL THEN 1 END`：根为 1，取代行为 NULL（写法同 `fx_rate_versions.open_slot`）；只读，ORM 从不写它 |

八个计数与估算列各有一条 `>= 0` 的 CHECK（`ck_provider_cost_reconciliations_` 加 `estimated_event_count`、
`unprocessed_event_count`、`outbox_unsettled_count`、`outbox_discarded_count`、`estimated_source_cost`、`estimated_cost_myr`；
连同上表点名的共 13 条）。另两条：

- `ck_provider_cost_reconciliations_fx`：`(source_currency = 'MYR' AND fx_rate_version_id IS NULL AND fx_rate_applied IS NULL
  AND reconciled_cost_myr = source_total) OR (source_currency <> 'MYR' AND fx_rate_version_id IS NOT NULL AND fx_rate_applied IS NOT
  NULL AND fx_rate_applied > 0)`。逐列写 `IS NOT NULL`，不用行构造器（同 `usage_events` 的 `PROCESSED_SNAPSHOT_CHECK`）。
- `ck_provider_cost_reconciliations_reason`：`(supersedes_id IS NULL AND reason IS NULL) OR (supersedes_id IS NOT NULL AND reason
  IS NOT NULL)`。

约束与索引（除主键外**恰好六个**索引；每个外键在子表上都有前导列一致的索引，MySQL 不自建隐藏索引）：

- 唯一 `ux_provider_cost_reconciliations_root (provider_id, scope, billing_month, root_slot)`：同一供应商、范围、月份至多一个根
  （唯一索引不管 NULL，取代行不受约束）；也是 `provider_id` 外键用的索引。
- 唯一 `uq_provider_cost_reconciliations_public_id (public_id)`。
- 唯一 `uq_provider_cost_reconciliations_supersedes (supersedes_id, provider_id, scope, billing_month)`：复合自引用外键在子表上的
  索引（前导列与外键列同名同序，不另建只有 `supersedes_id` 的索引）；因外键保证后三列等于被取代行的，四列唯一等价于
  `supersedes_id` 唯一，即**每行至多被取代一次**。
- 唯一 `uq_provider_cost_reconciliations_chain_key (id, provider_id, scope, billing_month)`：复合自引用外键在父表一侧引用的键。
- `ix_provider_cost_reconciliations_fx_rate_version_id`、`ix_provider_cost_reconciliations_created_by`，非唯一：外键列的**显式**索引
  （与 `payment_receipts` 同一理由）。
- 复合自引用外键 `fk_provider_cost_reconciliations_supersedes (supersedes_id, provider_id, scope, billing_month)` →
  `(id, provider_id, scope, billing_month)`：取代者与被取代者必是同一供应商、范围、月份；`supersedes_id` 为空时 MATCH SIMPLE 不检查。
- 四个外键都是 `RESTRICT`：删供应商、汇率版本、用户或被取代的行都不许连带删掉记录。
- 后端测试的 SQLite 由模型 `create_all` 建表，不开 `PRAGMA foreign_keys`：复合外键只在 MySQL 上测；CHECK 与唯一索引两种库都测
  （`tests/backend/test_provider_cost_reconciliations_migration.py`）。

**与 spec §74.5 字段的对应**：`billing_period` 落为 `billing_month` 加 `period_start` / `period_end`（把 UTC 自然月的口径写死在
行上）；`metadata_json` **不建**：所有字段都是结构化列，没有要放进去的东西（设计 §10「我定的」第 5 条）；也不建状态列（当前版本
是派生的，见上文「口径」）。

**行由谁写**：只有 AIH-TASK-244 的 `confirm`（`app/services/provider_cost_reconciliation.py`），在同一事务里 INSERT 记录与审计；
根撞 `ux_…_root`、更正撞 `uq_…_supersedes` 时 409。没有任何更新与删除路径。

**谁读**：管理端供应商成本对账页（月份总览、详情与更正链，AIH-TASK-245、246）、毛利分析的对账后成本分摊
（AIH-TASK-247..249，`docs/design/AIH-TASK-247-provider-cost-allocation.md`）、`usage_processing_backlog` 告警的「上月满 9 天未对账」
（AIH-TASK-250，只读供应商代码与月份）。客户永远看不到（INV-7）。

### 触发器（迁移 0041 建，只在 MySQL 上）

| 触发器 | 时机 | 作用 |
| --- | --- | --- |
| `trg_provider_cost_reconciliations_before_update` | BEFORE UPDATE | 无条件 `SIGNAL SQLSTATE '45000'`（`provider_cost_reconciliations rows are immutable`） |
| `trg_provider_cost_reconciliations_before_delete` | BEFORE DELETE | 同上 |

**记录行不可改、不可删**（设计 §4 跃迁表最后一行、§6「公开仓库与保留」：对账记录与审计永久保留）：任何 UPDATE（改哪一列都一样）与
DELETE 都被拒绝，记录写错只能追加取代行。SQLite 上没有这两个触发器（与 0039 同一惯例），服务层本来就没有更新与删除路径。
`TRUNCATE` / `DROP` 是 DDL，不经触发器；测试清理用关外键检查加 `TRUNCATE`（表引用自己），不删触发器。

### 迁移与回滚（设计 §2「数据库」、§8）

- 0041 只建这一张新表与两个触发器，不改任何已有表、不回填。MySQL 上表是**一条**原子的 `CREATE TABLE`（生成列、索引、外键与 CHECK
  都在里面），之后两条 `CREATE TRIGGER`。缺什么建什么（补完在建表与建触发器之间中断的升级：只补缺的触发器）。
- 之前先检查、不对就报错且不发 DDL：表存在时逐项比形状（列的名称、类型与宽度、可空性，**不比服务端默认值**；`root_slot` 是 STORED
  生成列且表达式是设计的；主键、索引、外键与 `RESTRICT`、CHECK 名称）；MySQL 上读 `information_schema.TRIGGERS` 逐个比两个
  触发器的所在表、时机、事件与主体。
- 预检 `@@log_bin` 与 `@@log_bin_trust_function_creators`（与 0039 同一个）只在要发 DDL 时跑，紧接在第一条 DDL 之前；什么都不缺时
  不跑。`--sql` 离线模式按「什么都没做过」输出全部语句。
- **有行时降级被拒**：`downgrade` 先查 `SELECT 1 FROM provider_cost_reconciliations LIMIT 1`，有任何一行就抛错，不发 DDL、不删行，
  `alembic_version` 仍是 0041。为空时先删两个触发器（只删存在的），再删表；表已不在时不发 DDL。`--sql` 离线模式判断不了是否为空，
  直接拒绝、不输出 `DROP`。
- **生产只回滚应用镜像，不降级 0041**；记录写错用更正（追加取代行），不删行。

---

## Rebill：`usage_rebills` 与 `usage_rebill_lines`（spec §16、§19、§66、§131；AIH-TASK-253，迁移 `0042_usage_rebills`）

设计依据：[design/AIH-TASK-253-usage-rebill.md](design/AIH-TASK-253-usage-rebill.md)（设计闸门 #830 v12）§2「数据库（迁移 0042，
AIH-TASK-253）」「口径」、§3 INV-5、INV-6、INV-10、§8。已计费（`PROCESSED`）的预付用量事件算错了钱时，管理员按更正版本重算，
差额以一行 `REBILL_CREDIT` / `REBILL_DEBIT` 账本入账；这两张表记下每次 Rebill 与逐事件明细，是 spec §19 要求的审计链。
事件行与原 `AI_USAGE` 账本行一个字节不变（INV-5、INV-6）。两张表的行**只插入**，不改、不删。模型在 `app/models/usage_rebills.py`。
AIH-TASK-253 只建表与触发器，部署后两张表是空的，没有写入方。

**口径**（设计 §2「口径」）：

- **当前有效计费** `eff(e)`：事件 `e` 最近一条明细（按明细 `id` 最大）的 `corrected_charge`；没有明细时是 `usage_events.billable_cost`。
  恒有 `eff(e) = billable_cost + Σ 该事件明细的 difference`。
- **当前有效版本** `refs(e)`：最近一条明细的 `corrected_pricing_rule_id`、`corrected_provider_price_version_id`；没有明细时是事件快照的
  `pricing_rule_id`、`provider_price_version_id`。汇率版本始终是事件快照的 `fx_rate_version_id`（汇率不更正）。
- **新计费** `new(e)`：按更正版本（请求没指定的那一项取 `refs(e)` 的对应项）与快照汇率重算的 `billable_cost`；**差额**
  `d(e) = new(e) − eff(e)`，为 0 的事件不写明细。合计差额 `D = Σ d(e)`，账本金额 `= −D`（`D < 0` 写 `REBILL_CREDIT`，`D > 0` 写
  `REBILL_DEBIT`）。
- **只追加**：更正写错 → 再做一次 Rebill（把版本改回去），不改、不删任何行。同一事件可以被更正多次，每次以 `eff(e)` 为基准。
- **原账期** `original_period`（`YYYY-MM`）：原 `AI_USAGE` 行按对账单「账本归属规则」的归属月 `t(r)`（`occurred_at` 所在马来西亚月，
  晚于该月 cut-off 才入账的取 `created_at` 所在马来西亚月）；计费额为 0、没有原账本行的事件取 `occurred_at` 所在马来西亚月。格式由
  服务层保证，数据库不校验（与 `provider_cost_reconciliations.billing_month` 同一做法）。
- **原对账单** `original_statement_id`：确认时这个客户、这个原账期已存在的 `monthly_statements` 行（生成即定稿）；没有为空。原对账单只被
  引用，不被改（INV-12）；Rebill 行按它自己的 `created_at` 进开放期的 `prior_period.rebill`。

### `usage_rebills`（一次 Rebill 一行）

| 列 | 类型 | 约束 / 含义 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；不出库 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_usage_rebills_public_id`）；uuid4，对外 id，也是账本行的 `reference_id`（`reference_type = REBILL`） |
| `tenant_id` | BIGINT | 非空；客户；外键 → `tenants(id)`（`fk_usage_rebills_tenant_id`） |
| `idempotency_key` | CHAR(36) | 非空，唯一（`uq_usage_rebills_idempotency_key`）；客户端生成的小写 UUID |
| `request_fingerprint` | CHAR(64) | 非空；规范请求（客户、更正版本、selection、`preview_token`、去首尾空白后的原因）的 sha256 十六进制，幂等重放时比对 |
| `corrective_pricing_rule_id` | BIGINT | 可空；请求指定的更正规则；外键 → `pricing_rules(id)`（`fk_usage_rebills_corrective_pricing_rule_id`） |
| `corrective_provider_price_version_id` | BIGINT | 可空；请求指定的更正价格版本；外键 → `provider_price_versions(id)`（`fk_usage_rebills_corrective_provider_price_version_id`） |
| `event_count` | INT | 非空；明细行数，`BETWEEN 1 AND 1000`（`ck_usage_rebills_event_count`） |
| `previous_total` | DECIMAL(20,8) | 非空；Σ eff(e)，`>= 0`（`ck_usage_rebills_previous_total`） |
| `corrected_total` | DECIMAL(20,8) | 非空；Σ new(e)，`>= 0`（`ck_usage_rebills_corrected_total`） |
| `difference` | DECIMAL(20,8) | 非空；`corrected_total − previous_total`，`<> 0`（`ck_usage_rebills_difference_nonzero`）；账本金额 = −difference |
| `wallet_transaction_id` | BIGINT | 非空，唯一（`uq_usage_rebills_wallet_transaction_id`）；这次写的那一行 `REBILL_*` 账本；外键 → `wallet_transactions(id)`（`fk_usage_rebills_wallet_transaction_id`） |
| `reason` | VARCHAR(255) | 非空；去首尾空白后的原因（`ck_usage_rebills_reason`，见下） |
| `created_by` | BIGINT | 非空；确认的管理员；外键 → `users(id)`（`fk_usage_rebills_created_by`） |
| `created_at` | DATETIME | 非空；整秒 UTC，钱包锁之后取值；对账单按它的马来西亚月归属 |

`ck_usage_rebills_reason`：`TRIM(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(reason, CHAR(9), ' '), CHAR(10), ' '), CHAR(11), ' '),
CHAR(12), ' '), CHAR(13), ' ')) <> ''`：把制表、换行、垂直制表、换页、回车依次替换为空格后 `TRIM`，结果不为空串，即只由 ASCII 空白
组成的原因由数据库拒绝。不换行空格等非 ASCII 空白**不在数据库兜底范围内**（只有不换行空格的原因数据库接受，已知边界），由唯一的写入方
——确认接口的请求校验（Python `str.strip()` 后非空）与服务——拒绝。

### `usage_rebill_lines`（一次 Rebill 的逐事件明细）

| 列 | 类型 | 约束 / 含义 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增；「最近明细」按它取最大 |
| `rebill_id` | BIGINT | 非空；外键 → `usage_rebills(id)`（`fk_usage_rebill_lines_rebill_id`） |
| `usage_event_id` | BIGINT | 非空；外键 → `usage_events(id)`（`fk_usage_rebill_lines_usage_event_id`） |
| `original_wallet_transaction_id` | BIGINT | 可空；事件原来的 `AI_USAGE` 账本行，计费额为 0 的事件没有；外键 → `wallet_transactions(id)` |
| `previous_charge` | DECIMAL(20,8) | 非空；eff(e)，`>= 0`（`ck_usage_rebill_lines_previous_charge`） |
| `corrected_charge` | DECIMAL(20,8) | 非空；new(e)，`>= 0`（`ck_usage_rebill_lines_corrected_charge`） |
| `difference` | DECIMAL(20,8) | 非空；`corrected_charge − previous_charge`，`<> 0`（`ck_usage_rebill_lines_difference_nonzero`） |
| `previous_pricing_rule_id`、`previous_provider_price_version_id` | BIGINT | 非空；refs(e)：重算之前的当前有效规则与价格版本；外键 → `pricing_rules(id)`、`provider_price_versions(id)` |
| `corrected_pricing_rule_id`、`corrected_provider_price_version_id` | BIGINT | 非空；这次重算用的规则与价格版本（之后这个事件的 refs(e)）；外键同上 |
| `corrected_estimated_provider_cost_myr` | DECIMAL(20,8) | 非空，`>= 0`（`ck_usage_rebill_lines_estimated_cost`）；按更正价格版本算出的估算成本，只给管理端看；用量分析的成本仍以事件快照为准 |
| `original_period` | CHAR(7) | 非空；`YYYY-MM`，原账期（见「口径」） |
| `original_statement_id` | BIGINT | 可空；原对账单；外键 → `monthly_statements(id)` |
| `created_at` | DATETIME | 非空；与所属 Rebill 相同 |

明细的外键都按 `fk_usage_rebill_lines_<列>` 命名。

**不建「差额 = 新 − 旧」的等式 CHECK**（设计 v9）：后端测试的 SQLite 把 `DECIMAL` 当浮点比较，`1.20 - 1.50` 不等于 `-0.30`，合法行
会被拒。等式由 AIH-TASK-255 的服务在同一处计算并写入，服务测试对每条写入路径断言 `difference = corrected_total − previous_total`、
`difference = corrected_charge − previous_charge`、账本金额 = −Σ 明细差额。

约束与索引（每个外键在子表上都有前导列一致的索引，MySQL 不自建隐藏索引；唯一约束或设计点名的索引能充当的不另建）：

- `usage_rebills`：唯一 `uq_usage_rebills_public_id`、`uq_usage_rebills_idempotency_key`、`uq_usage_rebills_wallet_transaction_id`
  （一次 Rebill 恰有一行账本；也是该外键的索引）；`ix_usage_rebills_tenant (tenant_id, id)`（按客户列 Rebill；也是 `tenant_id` 外键的
  索引）；`ix_usage_rebills_corrective_pricing_rule_id`、`ix_usage_rebills_corrective_provider_price_version_id`、
  `ix_usage_rebills_created_by`。除主键外恰好七个。
- `usage_rebill_lines`：唯一 `uq_usage_rebill_lines_rebill_event (rebill_id, usage_event_id)`（一次 Rebill 里一个事件至多一行；也是
  `rebill_id` 外键的索引）；`ix_usage_rebill_lines_usage_event (usage_event_id, id)`（取一个事件的最近明细；也是 `usage_event_id`
  外键的索引）；其余六个外键列各一个 `ix_usage_rebill_lines_<列>`。除主键外恰好八个。
- 所有外键都是 `RESTRICT`：删客户、账本行、事件、规则、价格版本、对账单、用户或 Rebill 都不许连带删掉记录。
- 后端测试的 SQLite 由模型 `create_all` 建表，不开 `PRAGMA foreign_keys`；CHECK 与唯一约束两种库都测
  （`tests/backend/test_usage_rebills_migration.py`）。

**行由谁写**：只有 AIH-TASK-255 的确认（`app/services/usage_rebill.py` 的 `confirm_rebill`）：在锁住客户钱包的同一事务里写账本行、
`usage_rebills` 一行与 N 行 `usage_rebill_lines`、审计 `REBILL`（只 INSERT）。没有任何更新与删除路径。

**谁读**：管理端 Rebill 接口（列表、详情、预览与确认时的 `eff(e)` / `refs(e)`，AIH-TASK-254、256）、管理端用量事件详情的
`effective_charge` 与更正历史（AIH-TASK-256）、用量分析的收入（`prepaid_billable_cost` 加上该事件全部明细的 `difference`，
AIH-TASK-258）。客户侧只看到 `REBILL_*` 账本行，看不到这两张表（INV-7）。

### 触发器（迁移 0042 建，只在 MySQL 上）

| 触发器 | 时机 | 作用 |
| --- | --- | --- |
| `trg_usage_rebills_before_update` | BEFORE UPDATE | 无条件 `SIGNAL SQLSTATE '45000'`（`usage_rebills rows are immutable`） |
| `trg_usage_rebills_before_delete` | BEFORE DELETE | 同上 |
| `trg_usage_rebill_lines_before_update` | BEFORE UPDATE | 无条件 `SIGNAL SQLSTATE '45000'`（`usage_rebill_lines rows are immutable`） |
| `trg_usage_rebill_lines_before_delete` | BEFORE DELETE | 同上 |

**两张表的行不可改、不可删**（INV-5）：任何 UPDATE（改哪一列都一样）与 DELETE 都被拒绝。SQLite 上没有这四个触发器（与 0039、0041
同一惯例），服务层本来就没有更新与删除路径。`TRUNCATE` / `DROP` 是 DDL，不经触发器；测试清理用关外键检查加 `TRUNCATE`（明细引用
Rebill），不删触发器。

### 迁移与回滚（设计 §2「数据库」、§8）

- 0042 只建这两张新表与四个触发器，不改任何已有表、不回填。MySQL 上每张表是**一条**原子的 `CREATE TABLE`（索引、外键与 CHECK 都在
  里面），先 `usage_rebills` 后 `usage_rebill_lines`，之后四条 `CREATE TRIGGER`。缺什么建什么（补完在两条 `CREATE TABLE` 之间、或建表
  与建触发器之间中断的升级）。
- 之前先检查、不对就报错且不发 DDL：表存在时逐项比形状（列的名称、类型与宽度、可空性，**不比服务端默认值**；主键、索引、外键与
  `RESTRICT`、CHECK 名称）；MySQL 上读 `information_schema.TRIGGERS` 逐个比四个触发器的所在表、时机、事件与主体。
- 预检 `@@log_bin` 与 `@@log_bin_trust_function_creators`（与 0041 同一个）只在要发 DDL 时跑，紧接在第一条 DDL 之前；什么都不缺时
  不跑。`--sql` 离线模式按「什么都没做过」输出全部语句。
- **降级规则**：降级不是部署流水线的一部分，只由人手工执行，**先停掉 `api` 容器**（Rebill 唯一的写入方是管理端确认接口），确认没有
  进行中的请求，再 `alembic downgrade 0041_provider_cost_recon`。这是操作前提，不由数据库强制（在数据库里挡并发写入要对带外键的
  子表改名或加表锁，MySQL 8 会为此拿全部父表的排他元数据锁，可能挡住全站读写；设计 v9 撤回了改名协议）。
- **有行时降级被拒**：`downgrade` 对在的每张表先查 `SELECT 1 FROM <表> LIMIT 1`，任一有行就抛 `RuntimeError`（`usage_rebills is not
  empty: downgrading would delete rebill records (spec §19); restore from backup or keep this revision`），不发 DDL、不删行，
  `alembic_version` 仍是 0042。都为空时 MySQL 上**一条** `DROP TABLE usage_rebill_lines, usage_rebills`（原子；触发器随表删除），
  SQLite 上逐个删；只剩一张（升级在两条 `CREATE TABLE` 之间中断）时只删它；两张都不在时不发 DDL。`--sql` 离线模式判断不了是否为空，
  直接拒绝、不输出 `DROP`。
- **有了 Rebill 之后 0042 不可降级**：逐事件的金额、新旧版本与原交易引用是 spec §19 要求的审计链，账本里的 `REBILL_*` 行离开它们就
  无法解释。生产只回滚应用镜像（新表对旧代码无害：旧代码不读它们），不得手工删除这两张表的行，也不得为了降级而清表。

---

## 订阅：`project_subscriptions`、`subscription_periods`、`subscription_allowance_changes`（设计闸门 #952 v9 §2.1；AIH-TASK-302，迁移 `0044_subscriptions`）

每月收固定费用、内含 AI 额度，超出部分从钱包扣。**额度不是钱**：单独记在账期上，不进钱包余额，到期作废不需要扣款。模型在
`app/models/subscriptions.py`。三张表都只放编号、时间与金额，没有个人数据。

### `project_subscriptions`（一份订阅一行）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_project_subscriptions_public_id`）；uuid4，对外 id |
| `tenant_id`、`project_id` | BIGINT | 非空；复合外键 `(project_id, tenant_id)` → `projects(id, tenant_id)`（`fk_project_subscriptions_project`，INV-8） |
| `status` | VARCHAR(16) | 非空，`CHECK IN ('ACTIVE','PAST_DUE','ENDED')`（`ck_project_subscriptions_status`）；`ENDED` 是终态 |
| `monthly_fee` | DECIMAL(20,8) | 非空，`>= 0`（`ck_project_subscriptions_monthly_fee`）；含税 MYR，下一次续期按它收 |
| `allowance_amount` | DECIMAL(20,8) | 非空，`> 0`（`ck_project_subscriptions_allowance_amount`）；同上 |
| `anchor_at`、`anchor_index` | DATETIME、INT | 非空；计费起点，以及当前账期是起点之后的第几个月 |
| `last_sequence`、`current_ends_at` | INT、DATETIME | 非空；最近一个账期的序号与结束时刻 |
| `next_charge_at` | DATETIME | 可空；下次收费时刻。`ENDED` 时必须为空（`ck_project_subscriptions_ended_not_charged`） |
| `cancel_at_period_end` | TINYINT(1) | 非空；已申请取消 |
| `idempotency_key` | VARCHAR(128)，`utf8mb4_0900_bin` | 非空，全局唯一（`uq_project_subscriptions_idempotency_key`）；区分大小写。自助接口的键带项目编号前缀，所以比别处宽 |
| `request_fingerprint` | CHAR(64) | 非空；租户、项目、月费、额度与原因的 SHA-256 |
| `allowance_available` | TINYINT(1) | 非空；已公布的「本项目有没有额度」。`status = 'ACTIVE' OR allowance_available = 0`（`ck_project_subscriptions_allowance_available`）：欠费或已结束的订阅不可能是「有额度」 |
| `shortfall_sequence`、`shortfall_at` | INT、DATETIME | 可空；因余额不足没续成的是第几期、首次发生的时刻 |
| `past_due_at`、`ended_at` | DATETIME | 可空；转 `PAST_DUE` 的时刻（恢复时清空）、结束的时刻 |
| `created_by` | BIGINT | 可空；外键 → `users(id)`（`fk_project_subscriptions_created_by`） |
| `created_at`、`updated_at` | DATETIME | 非空 |
| `open_slot` | BIGINT | 生成列（STORED）：未结束时等于 `project_id`，结束后为空；唯一（`ux_project_subscriptions_open_slot`），一个项目至多一份未结束的订阅 |

其余索引：唯一 `uq_project_subscriptions_id_scope (id, tenant_id, project_id)`（供下面两张表的复合外键引用）、
`ix_project_subscriptions_project (project_id, tenant_id)`、`ix_project_subscriptions_created_by`（两个外键各自的索引）。

⚠️ **这张表在 AI 请求路径上**（放行要读 `allowance_available`）：以后改它只许在线改，见
[deployment.md](deployment.md)「AI 请求路径用到的表只许在线改」。

### `subscription_periods`（一个账期一行）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `public_id` | CHAR(36) | 非空，唯一（`uq_subscription_periods_public_id`）；也是月费那一行账本的 `reference_id`，所以这里不存账本行的 id |
| `subscription_id`、`tenant_id`、`project_id` | BIGINT | 非空；复合外键 → `project_subscriptions(id, tenant_id, project_id)`（`fk_subscription_periods_subscription`） |
| `sequence` | INT | 非空；`(subscription_id, sequence)` 唯一（`uq_subscription_periods_sequence`），同一期只收一次 |
| `starts_at`、`ends_at` | DATETIME | 非空；左闭右开，UTC |
| `usable_from` | DATETIME | 非空；从何时起可以动用 |
| `fee`、`allowance_granted` | DECIMAL(20,8) | 非空；收费当时的快照 |
| `allowance_used` | DECIMAL(20,8) | 非空，`0 <= 已用 <= allowance_granted`（`ck_subscription_periods_allowance_used`） |
| `warned_at`、`exhausted_at` | DATETIME | 可空；用到 80%、用完的时刻，各只写一次 |

其余索引：唯一 `uq_subscription_periods_id_scope (id, tenant_id, project_id)`（供 `usage_events` 的复合外键引用）、
`ix_subscription_periods_project_ends (project_id, ends_at)`（按项目查可用的账期）、
`ix_subscription_periods_subscription (subscription_id, tenant_id, project_id)`（外键的索引）。

### `subscription_allowance_changes`（「有 ↔ 无额度」每变一次一行，只追加）

| 列 | 类型 | 约束 |
| --- | --- | --- |
| `id` | BIGINT | 主键，自增 |
| `subscription_id`、`tenant_id`、`project_id` | BIGINT | 非空；复合外键 → `project_subscriptions(id, tenant_id, project_id)`（`fk_subscription_allowance_changes_subscription`，索引 `ix_subscription_allowance_changes_subscription`） |
| `status_version` | BIGINT | 非空；这次变化推进之后的 `tenants.status_version`；`(subscription_id, status_version)` 唯一（`uq_subscription_allowance_changes_version`） |
| `available` | TINYINT(1) | 非空；变化之后有没有额度 |
| `created_at` | DATETIME | 非空 |

三张表的外键都是 `RESTRICT`，都没有服务端默认值：每一列由写入方给出。

### 谁写、谁读

AIH-TASK-302 只交付数据库层。照设计 §2.2–§2.6，由后续任务交付；已交付的是用量计费对 `subscription_periods` 的加锁读与
三列更新（AIH-TASK-312，见上「全局锁顺序（计费）」），开通与两个共用写入函数（AIH-TASK-313，`app/services/subscriptions.py`），
以及同一模块的改条款、取消与撤回（AIH-TASK-314）：

- **开通** `open_subscription`：一个事务，MySQL 上第一句设 `READ COMMITTED`；锁钱包、租户（`FOR UPDATE`）、项目（`FOR SHARE`），
  锁后普通读先查幂等键、再查该项目未结束的订阅（`app/repositories/subscriptions.py`），判定可收费之后才插入。
- **收费与建账期** `charge_period`（开通、续期与 `PAST_DUE` 恢复共用）：插入账期 → 订阅行跟上这一期 → `publish_allowance`
  公布「有额度」→ 月费大于 0 时经 `post_transaction` 写一行 `SUBSCRIPTION_FEE`（`reference_type = SUBSCRIPTION_PERIOD`，
  `reference_id` 是账期的 `public_id`）。月费为 0 不写账本行。
- **公布额度** `publish_allowance`：值没变什么都不写；变了就改 `allowance_available`、经 `bump_status_version` 推进版本并写
  `tenant.subscription_changed`、写一行 `subscription_allowance_changes`、写 `SUBSCRIPTION_ALLOWANCE_CHANGED` 审计，同一事务。
- **改条款、取消、撤回** `change_terms`、`cancel_subscription`、`withdraw_cancel`：一个事务，隔离级别同开通；按「订阅 → 钱包 →
  账期 → 租户 → 项目」加锁，作用于该项目未结束的那份（没有：有过订阅 409 `SUBSCRIPTION_ENDED`，从没有过 404
  `SUBSCRIPTION_NOT_FOUND`）。与现状相同不写库。改条款只改订阅行的 `monthly_fee`、`allowance_amount`，已有账期不动，审计
  `SUBSCRIPTION_TERMS_CHANGED`；`ACTIVE` 时取消、撤回只改 `cancel_at_period_end`，审计 `SUBSCRIPTION_CANCEL_REQUESTED`、
  `SUBSCRIPTION_CANCEL_WITHDRAWN`；`PAST_DUE` 时取消改为 `ENDED`、写 `ended_at`、清空 `next_charge_at`，只写
  `SUBSCRIPTION_STATUS_CHANGED` 审计与一行 `tenant.subscription_changed`（`SUBSCRIPTION_ENDED`，公布值键为空）；`PAST_DUE` 时撤回
  409 `SUBSCRIPTION_STATE_CONFLICT`。审计都记操作者、原因与这次变化的字段。

| 表 | 谁写 | 谁读 |
| --- | --- | --- |
| `project_subscriptions` | 已交付：开通插入，`charge_period` 改起点、序号、结束时刻、下次收费时刻并清空两个 shortfall 列，`publish_allowance` 改 `allowance_available`（AIH-TASK-313）；`change_terms` 改 `monthly_fee`、`allowance_amount`，`cancel_subscription` / `withdraw_cancel` 改 `cancel_at_period_end`，取消欠费的订阅改 `status`、`ended_at`、`next_charge_at`（AIH-TASK-314）。将来：到期扫描 | AI 放行与有效状态、开通的幂等与「已有未结束的订阅」判定（普通读）；改条款、取消、撤回的加锁读与「有没有过订阅」（普通读）；将来：管理端与自助接口、扫描 |
| `subscription_periods` | 已交付：`charge_period` 插入（开通的第 1 期，AIH-TASK-313；续期与恢复由 AIH-TASK-316 接上）；用量计费（`app/services/usage_billing.py`）在钱包锁之后 `FOR UPDATE` 读可用的账期，只改 `allowance_used`（加上抵扣额）、`warned_at`（首次到 80%）、`exhausted_at`（用完），与事件快照同一事务 | 用量计费；改条款、取消、撤回（`FOR UPDATE` 未到期的账期，只为加锁次序，不改，AIH-TASK-314）；将来：扫描、接口 |
| `subscription_allowance_changes` | 已交付：`publish_allowance`，与改变 `allowance_available`、`status_version` +1 同一事务，`status_version` 是推进之后的值（AIH-TASK-313） | 将来：通知判定「状态版本 v 那一刻有没有额度」 |

### 触发器（迁移 0044 建，只在 MySQL 上）

| 触发器 | 时机 | 作用 |
| --- | --- | --- |
| `trg_subscription_periods_before_update` | BEFORE UPDATE | 只许改 `allowance_used`（只增不减）、`warned_at`、`exhausted_at`（只许由空变为非空）；改别的列就 `SIGNAL SQLSTATE '45000'` |
| `trg_subscription_periods_before_delete` | BEFORE DELETE | 无条件拒绝 |
| `trg_subscription_allowance_changes_before_update` | BEFORE UPDATE | 无条件拒绝 |
| `trg_subscription_allowance_changes_before_delete` | BEFORE DELETE | 无条件拒绝 |

`project_subscriptions` 没有触发器：它的状态与条款本来就要改。SQLite（单元测试）没有这些触发器。

### 迁移与回滚（设计 §8）

- 0044 只建这三张新表与四个触发器，不改任何已有表、不回填；只支持 MySQL。先建父表，再建两张子表，最后四条 `CREATE TRIGGER`，
  缺什么建什么，所以中断在任何一步都可以直接重跑。
- 发 DDL 之前先检查：已在的表逐项比形状（列的顺序、类型、可空性与生成列表达式，幂等键的排序规则，主键、索引、外键与删除规则，
  生效中的 CHECK 及其条件），已在的触发器比所在表、时机、事件与主体。任何一项不同就报错、点名不同之处、不发 DDL。
- 触发器的前置条件（`log_bin_trust_function_creators`）与 0042 相同，只在有东西要建时检查。
- **回滚只回滚代码**：旧代码不读这三张表。降级只由人手工、在线执行，先停掉写入方；任一张表有行就拒绝、不发 DDL，都为空时一条
  `DROP TABLE` 删掉三张。`--sql` 离线模式判断不了有没有行，直接拒绝。

---

## 尚未建的列

AIH-TASK-004 建了两张表的身份与归属字段，AIH-TASK-005 在 `tenants` 上加了 `billing_status`、
`status_version`、`low_balance_threshold`，AIH-TASK-020 加了 `account_status`（迁移 0009）。AIH-TASK-012 建了
spec §74.4 的 `integration_credentials`（入站 API 凭据），没有给 `projects` 加列，只加了一个唯一约束。
AIH-TASK-019 建了 `project_webhook_secrets`（出站签名密钥），也没有给 `projects` 加列：spec §76 的
`encrypted_webhook_secret` / `webhook_key_version` 由这张表取代，**不再建**。AIH-TASK-047（设计闸门 #241 v6，
迁移 0020）给 `projects` 加了 `integration_status`、`status_webhook_url`，给 `tenants` 加了 `status_changed_at`；
spec §29 的逐事件 `webhook_deliveries` 由每项目一行的 `project_status_deliveries` 游标取代（设计 §9）。下面这些
spec 列不建：

| 表 | 列 | 留给谁 | 为什么现在不建 |
| --- | --- | --- | --- |
| `tenants` | `currency` | **不建** | 币种由 `wallets.currency` 承载，不在租户上重复（设计闸门 #88） |
| `projects` | `encrypted_webhook_secret`、`webhook_key_version` | **不建** | 由 `project_webhook_secrets` 表取代（[ADR-0004](adr/ADR-0004-credential-encryption.md) 第 4a 节方案 i，AIH-TASK-019）：多版本、签名版本与主密钥版本分列 |
| `projects` | `backend_base_url` | **不建** | 投递只需要 `status_webhook_url`，没有任何功能读它（设计闸门 #241 §1「明确不做什么」） |
