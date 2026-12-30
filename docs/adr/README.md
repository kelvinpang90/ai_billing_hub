# ADR — 架构决策记录

> spec §136 要求：中心摄取语义、财务期间与 cut-off、凭据加密、生产数据库隔离、外部供应商选型
> 这几类决策**必须在对应实现阶段之前**落成 ADR。
> 最后更新：2026-12-30

---

## 什么时候写 ADR

满足任一条就写：

- 决策改变系统的财务、安全或数据边界
- 决策与 [spec](../Acuven_Central_AI_Billing_Platform_Spec.md) 的既有条款冲突（**偏离必须有 ADR**）
- 决策一旦落地，改回来的代价很高（表结构、加密方案、供应商绑定）
- 两个方案都说得通，选了其中一个，理由值得留给后来者

不写 ADR 的：实现细节、可逆的技术选型、纯风格问题。

## 格式

文件名 `ADR-<四位序号>-<英文 slug>.md`，序号只增不复用。固定六节：

```text
状态 / 背景 / 决策 / 备选方案 / 后果 / 收口条件
```

**「后果」一节必须写负面后果。** 只写好处的 ADR 没有价值——后来者需要知道当初知不知道代价、知道多少。

## 修订规则

「已生效的 ADR 不改内容」这条太粗，实际有三种情况，处理方式不同：

| 情况 | 怎么处理 |
| --- | --- |
| **勘误** —— 事实错误、论据算错、漏掉的硬约束 | **原地改**。正文里标注更正来源与日期，文件头「修订」一行追加记录 |
| **补完待定项** —— ADR 里显式写了「待定 / 选定后更新本节」的部分 | **原地补完**。同样在文件头「修订」一行追加记录 |
| **改变已生效的决策** | **写新 ADR**。旧的一字不改，只把「状态」改成 `已被 ADR-XXXX 取代` |
| **拆分** —— 一份 ADR 捆了几个互相独立的决策，决策本身不变 | **拆出的部分写成新 ADR，正文原样迁走**，日期写原决策日期并注明拆分日期。旧 ADR 原节号保留为指向新 ADR 的一行（别处对节号的引用照旧有效），文件头「修订」一行追加记录 |

分开的理由：把勘误也逼去写新 ADR，会让一份含已知错误的文档永远留在原地，读的人未必会追到替代件；而允许决策被原地改写，批准记录就失去了绑定对象。**判据是「当初的决定变了没有」**——没变就是勘误或补完，变了才写新 ADR。

每次原地修订都必须在文件头加一行：

```text
| **修订** | 2026-09-10 勘误：<改了什么>（PR #N） |
```


## 索引

| ADR | 标题 | 状态 | 日期 |
| --- | --- | --- | --- |
| [0001](ADR-0001-repository-visibility.md) | 仓库可见性：公开而非私有 | 已接受 | 2026-09-10 |
| [0002](ADR-0002-production-datastore-isolation.md) | 生产数据存储隔离：专用实例而非共享基建 | 已接受 | 2026-09-10 |
| [0003](ADR-0003-financial-period-and-cutoff.md) | 财务期间与 cut-off：T+1 宽限 + 上期调整 | 已接受 | 2026-09-10 |
| [0004](ADR-0004-credential-encryption.md) | 凭据加密与密钥管理（2026-11-30 拆出 0019–0021） | 已接受 | 2026-09-10 |
| [0005](ADR-0005-fx-rate-source.md) | 汇率来源与版本化：BNM openAPI + 显式发布 | 已接受，第 1–3 节被 ADR-0022 取代 | 2026-09-10 |
| [0006](ADR-0006-payment-gateway-contract.md) | 支付网关：先定准入契约，供应商延到 Phase 4 前 | 已接受 | 2026-09-10 |
| [0007](ADR-0007-concurrent-pending-payments.md) | 并发 PENDING 支付：允许并存，都付都入账 | 已接受 | 2026-09-10 |
| [0008](ADR-0008-sst-tax-treatment.md) | SST 税务口径：对客户展示的金额一律含税 | 已接受（§45.1 六项 2026-10-17 补完：未注册、不收税） | 2026-09-11 |
| [0009](ADR-0009-notification-channels.md) | 通知通道：Outbox 投递 + Adapter；WhatsApp 由计费平台独立 App 直连 | 已接受（Email 现阶段走 SMTP，重新评估条件见 ADR-0014） | 2026-09-11 |
| [0010](ADR-0010-suspension-threshold.md) | 停机 / 复机阈值：保持 `balance <= 0`，缓冲放进最小恢复额（R1） | 已接受 | 2026-09-28 |
| [0011](ADR-0011-per-event-usage-ledger.md) | AI 用量入账粒度：每事件一行账本，不按窗口聚合（R3） | 已接受 | 2026-09-28 |
| [0012](ADR-0012-ai-module-in-billing-process.md) | AI API 并入计费平台：同一进程、同一部署、同一个库 | 已接受，部分被 ADR-0023 取代 | 2026-10-12 |
| [0013](ADR-0013-email-api-service.md) | Email 传输层：改用带退信与投诉回调的 API 服务 | 已被 ADR-0014 取代 | 2026-10-15 |
| [0014](ADR-0014-email-smtp-for-now.md) | Email 传输层：现阶段继续用 SMTP，出现送达问题再换 API 服务 | 已接受 | 2026-10-15 |
| [0015](ADR-0015-stripe-payment-gateway.md) | 支付网关选定 Stripe：沙箱实测 H1–H4 的结果 | 已接受 | 2026-11-06 |
| [0016](ADR-0016-no-provider-price-sync.md) | 供应商价格：V1 不做自动同步适配器，只用手工录入草稿 | 已接受 | 2026-11-14 |
| [0017](ADR-0017-data-retention.md) | 数据留存：按数据类别定保留期，按规则分批清理已到期的终态行 | 已接受，部分被 ADR-0018 取代 | 2026-11-16 |
| [0018](ADR-0018-no-closure-anonymization-no-ai-outbox-purge.md) | 数据留存：取消关户后的个人数据处理（R4）与 AI 模块 outbox 清理（R3） | 已接受 | 2026-11-26 |
| [0019](ADR-0019-signing-key-rotation.md) | 签名密钥轮换：入站由平台承担重叠期，出站由应用后端承担；出站密钥另建表（自 ADR-0004 拆出） | 已接受 | 2026-09-10 |
| [0020](ADR-0020-replay-protection-store.md) | 重放保护存储：过期时刻 = 请求 timestamp + 5 分钟；支付 Webhook 落库，其余走 Redis（自 ADR-0004 拆出） | 已接受 | 2026-09-10 |
| [0021](ADR-0021-master-key-backup-and-runbook-boundary.md) | 主密钥备份与恢复：与数据库备份分开、两套访问控制；runbook 公私边界（自 ADR-0004 拆出） | 已接受 | 2026-09-10 |
| [0022](ADR-0022-fx-auto-publish.md) | 汇率：改从政府开放数据平台拉取，变动 3% 以内由系统自动发布 | 已接受 | 2026-12-19 |
| [0023](ADR-0023-standard-ai-interface.md) | 所有 Acuven 产品经 AI 模块的标准接口调用 AI | 已接受 | 2026-12-27 |
| [0024](ADR-0024-subscription-billing.md) | 订阅计费：月费从钱包扣，额度按项目单独记账，放行只读已公布的状态 | 已接受 | 2026-12-29 |

## 待写（spec §136 要求）

- [ ] 中心摄取语义（同步 vs 异步的最终定稿与边界）
- [x] 财务期间与 cut-off 规则 → [ADR-0003](ADR-0003-financial-period-and-cutoff.md)
- [x] 凭据加密方案（密钥管理、轮换、恢复）→ [ADR-0004](ADR-0004-credential-encryption.md)
- [x] 生产数据库隔离 → [ADR-0002](ADR-0002-production-datastore-isolation.md)
- [x] FX 数据源 → [ADR-0005](ADR-0005-fx-rate-source.md)；来源渠道与自动发布见 [ADR-0022](ADR-0022-fx-auto-publish.md)
- [x] 支付网关选型 → [ADR-0006](ADR-0006-payment-gateway-contract.md) 定了准入契约与适配器边界；供应商 2026-10-15 选 Stripe，H1–H4 与 FPX 的沙箱实测与选型见 [ADR-0015](ADR-0015-stripe-payment-gateway.md)（2026-11-06）
- [x] SST 税务口径 → [ADR-0008](ADR-0008-sst-tax-treatment.md) 定了「对客户展示的金额一律含税」与税额反算规则；spec §45.1 其余五项 2026-10-17 由决策人补完：Acuven 未注册、不需要注册 SST，充值属服务预付，价格是最终价，收据不出现税额栏
- [x] 通知通道 → [ADR-0009](ADR-0009-notification-channels.md) 定了 Adapter 抽象与 Outbox 投递模型，WhatsApp 由计费平台独立 Meta App 直连（2026-10-15）；Email 现阶段继续走 SMTP，出现送达问题再评估 API 服务，见 [ADR-0014](ADR-0014-email-smtp-for-now.md)
