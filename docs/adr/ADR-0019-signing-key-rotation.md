# ADR-0019 — 签名密钥轮换：入站由平台承担重叠期，出站由应用后端承担；出站密钥另建 `project_webhook_secrets`

| | |
| --- | --- |
| **状态** | 已接受 |
| **日期** | 2026-09-10（决策）；2026-11-30 从 [ADR-0004](ADR-0004-credential-encryption.md) 第 4a 节拆出 |
| **修订** | 2026-11-30 拆分：正文自 ADR-0004 第 4a 节原样迁来，决策未变；ADR-0004 原处留指向本 ADR 的一行。ADR-0004 文件头里与第 4a 节有关的三条修订记录（2026-09-10 勘误、2026-09-25 选定方案 i、2026-09-28 拆两步）仍以那边为准 |
| **决策人** | Kelvin Peng |
| **来源** | spec §36、§37、§74.4、§76 |
| **影响** | `integration_credentials`（入站，现有结构）、`project_webhook_secrets`（出站，AIH-TASK-019 建）、Phase 3 状态 webhook 投递 |
| **相关** | [ADR-0004](ADR-0004-credential-encryption.md) 第 4 节（两种「版本」的区分、加密封装轮换）；设计闸门 #118、#135；[TODO.md](../TODO.md) 的 D4 |

---

## 背景

spec §36 要求签名密钥支持「有界重叠期 + 显式 `key_version`；过期后旧版本停止验签」。本项目有两类签名密钥：应用后端签入站请求用的集成凭据，平台签出站状态 webhook 用的密钥。

本节所说的「版本」专指**签名密钥版本**（`key_version` / `webhook_key_version`，客户端可见）；它与加密封装版本是两回事，区分见 [ADR-0004](ADR-0004-credential-encryption.md) 第 4 节。

## 决策

### 入站与出站不是一回事

⚠️ 早期草稿用一套流程覆盖两者，但**谁在验签**不同，重叠期落在谁身上也不同（Codex 审查发现，2026-09-10）。

#### 入站：集成凭据（`integration_credentials`，平台验签）

平台是验签方，所以重叠期由**平台**承担：同时接受旧、新两个 `key_version`。

```text
1. 新增一行凭据，分配新 key_version，与旧行并存
2. 【重叠期开始】平台同时接受两个版本的签名
3. 应用后端切换到新密钥（改配置，重启）
4. 监控旧行的 last_used_at，确认不再有旧签名到达
5. 【重叠期结束】旧行置 revoked，此后一律拒绝（§36）
```

✅ **现有表结构支持**：§74.4 的 `integration_credentials` 是**一凭据一行**，且已有 `key_version` / `status` / `valid_from` / `valid_until` / `last_used_at` / `revoked_at`，多行并存天然可行。

#### 出站：Webhook 签名密钥（`projects`，平台签名、应用后端验签）

平台是**签名方**，任一时刻只用一把密钥；验签的是应用后端，**重叠期落在后端那边**。

```text
1. 生成新 webhook secret，先送达应用后端
2. 【重叠期开始】应用后端同时接受旧、新两个 webhook_key_version
3. 平台切换到新密钥签名（原子切换，不需要并存）
4. 确认新签名被接受后，通知后端停止接受旧版本
```

⚠️ **现有表结构不完全支持**：§76 的 `projects` 只有**一组** `encrypted_webhook_secret` + `webhook_key_version`，没有 `last_used_at`、没有 revoked 状态、**也没有暂存「下一把密钥」的位置**。第 1 步（先送达再切换）在当前 schema 上无处安放。

因此并非「表结构完全不变」（ADR-0004 早期草稿的说法，已在该 ADR 里更正）。Phase 1 实现凭据管理时必须在方案 i / ii 之间二选一（见「备选方案」）。

**已选定（2026-09-25，Kelvin Peng）：方案 i**，新建 `project_webhook_secrets` 表，结构对齐 `integration_credentials`（多行、签名版本与主密钥版本分列、状态、`valid_from` / `valid_until`）。入站凭据的设计闸门 #118 已按此预留（该设计 §1「明确不做」与 §10）；出站 webhook 密钥表本身的实现**另过设计闸门**，随发送 webhook 的代码一起做。

2026-09-28 补完：「随发送 webhook 的代码一起做」拆成两步 —— 密钥表、管理端操作与签名库先做（设计闸门 #135 已批准 v1，实现登记为 AIH-TASK-019），投递随 Phase 3 的状态 webhook 投递设计闸门。决策人 2026-09-28 同意。

### 两者共同的约束

- 重叠期长度必须配置化并写进 runbook，**不得硬编码**
- 重叠期结束前必须确认旧版本已无流量，否则会出现全量验签失败
- §37 已明确签名时间戳是**本次发送时刻**、每次重试重新生成，所以 outbox 积压不需要额外延长重叠期

---

## 备选方案

### 出站 webhook 密钥 schema

- **方案 i（采用）**：新建 `project_webhook_secrets` 表，结构对齐 `integration_credentials`（多行、带版本与状态）。与入站语义统一，将来支持多下游也不用再改
- **方案 ii（未采用）**：`projects` 加一组暂存列（`next_encrypted_webhook_secret` / `next_webhook_key_version`）。改动小，但只能暂存一把，且语义与入站不一致

### 入站、出站共用一套轮换流程

早期草稿的做法。**未采用**：出站时验签的是应用后端，平台侧「同时接受两个版本」无从谈起，重叠期只能由后端承担。

---

## 后果

### 正面

- 入站与出站的密钥都是「一把一行、带版本与状态」，轮换语义一致
- 入站轮换不需要改表

### 负面 —— 已知代价

- 出站轮换的重叠期落在应用后端：每个 Integrated Application Backend 都要实现「同时接受两个 `webhook_key_version`」，平台控制不了它们做没做对
- 方案 i 比方案 ii 多一张表与一套管理端操作
- 重叠期长度要配置化、要写进 runbook，多一项运维参数

## 收口条件

- [x] Phase 1 前选定出站 webhook 密钥的 schema（方案 i / ii），更新本节并走设计闸门 —— 2026-09-25 已选定方案 i（当时在 ADR-0004 第 4a 节补完）；设计闸门 #135 于 2026-09-27 批准 v1，AIH-TASK-019 实现（2026-11-16 勾选）
