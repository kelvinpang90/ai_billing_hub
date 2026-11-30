# ADR-0004 — 凭据加密与密钥管理

| | |
| --- | --- |
| **状态** | 已接受 |
| **日期** | 2026-09-10 |
| **修订** | 2026-09-10 勘误：nonce 过期改为「请求 timestamp + 5 分钟」；主密钥文件属主按容器运行 UID；撤回「表结构不变」并列出出站 webhook schema 待定项；补 runbook 公私边界（PR #6） |
| **修订** | 2026-09-25 补完：出站 webhook 密钥 schema 选定方案 i（新建 `project_webhook_secrets`），见第 4a 节（PR #119） |
| **修订** | 2026-09-28 补完：第 4a 节「随发送 webhook 的代码一起做」拆成两步 —— 密钥表、管理端操作与签名库先做（设计闸门 #135 已批准 v1，实现登记为 AIH-TASK-019），投递随 Phase 3 的状态 webhook 投递设计闸门。决策人 2026-09-28 同意 |
| **修订** | 2026-11-30 拆分：原文捆了四个决策，第 4a 节（签名密钥轮换）拆到 [ADR-0019](ADR-0019-signing-key-rotation.md)，第 5 节与「重放保护在哪个时刻起作用」拆到 [ADR-0020](ADR-0020-replay-protection-store.md)，第 3 节与第 6 节拆到 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md)；正文原样迁走、决策未变，原节号保留为指向新 ADR 的一行，代码与文档里「ADR-0004 第 N 节」的引用照旧有效。收口条件随正文分到各 ADR |
| **决策人** | Kelvin Peng |
| **来源** | spec §36、§74.4、§96、§98.1 已定原则；本 ADR 定具体机制 |
| **影响** | `integration_credentials` / `projects` / `project_webhook_secrets` 的加密列、Phase 0 密钥方案、Phase 2/3 验签实现 |
| **相关** | `REQ-AUTH-001`、[TODO.md](../TODO.md) 的 D4；拆出的 [ADR-0019](ADR-0019-signing-key-rotation.md)、[ADR-0020](ADR-0020-replay-protection-store.md)、[ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md) |

---

## 背景

spec v1.0 的 §36 与 §37 自相矛盾：§36 说「secret 只存安全哈希」，§37 又要求 HMAC 请求签名。**HMAC 验签需要服务端持有密钥材料，只存哈希根本验不了签。** 这是 [SPEC_REVIEW_v1.0.md](../archive/SPEC_REVIEW_v1.0.md) 的 P0-2，评审判定「这条不改，实现方一定会做错」。

v1.1 已修正，§36 现在明确要求**认证式可逆加密**，并写死「口令式单向哈希对这些密钥无效」。原则定了，但没定用什么实现——本 ADR 补这一层。

## 已定的原则（来自 spec，不在本 ADR 的决策范围）

| 项 | 要求 | 出处 |
| --- | --- | --- |
| API Key | 非机密标识符，可按查找形式存储 | §36 |
| 签名 Secret | 认证式可逆加密存储 | §36、§74.4 |
| 主密钥位置 | **存在数据库之外**，通过生产密钥管理注入 | §36 |
| 主密钥备份 | 独立访问控制，单独备份，纳入恢复流程 | §36、§98.1 |
| 泄露面 | 日志、审计前后值、API 响应、异常栈**都不得**出现明文 | §36、§94 |
| 轮换 | 支持有界重叠期 + 显式 `key_version`；过期后旧版本停止验签 | §36 |
| 展示 | 创建后**永不**再次返回明文 | §36、§74.4 |
| 撤销 | 每个 API key 可独立撤销 | §36 |

`integration_credentials` 已有 `encrypted_secret` 与 `key_version`（§74.4），`projects` 有 `encrypted_webhook_secret` 与 `webhook_key_version`（§76）。

⚠️ 早期草稿在此写「表结构不因本 ADR 而变」——**这句不成立**：入站凭据的轮换重叠期现有结构支持，但出站 webhook 密钥的重叠期需要一处暂存，现有单槽结构放不下。详见第 4a 节（现在 [ADR-0019](ADR-0019-signing-key-rotation.md)）。

---

## 决策

### 1. 加密机制：应用层信封加密（选项 A）

```text
明文 secret
  → AES-256-GCM 加密（数据密钥 DEK）
  → DEK 用主密钥加密后，与密文同存
主密钥（KEK）→ 宿主机文件，经 Docker secret 注入
```

不引入外部 KMS。理由见「备选方案 B」。

### 2. 主密钥注入：Docker Compose `secrets:`（file 源），**不用环境变量**

主密钥以只读文件挂进容器（`/run/secrets/<name>`），进程启动时读一次载入内存。

**为什么不用环境变量** —— 环境变量从四个地方漏：

- `docker inspect <container>` 直接看得到
- `/proc/<pid>/environ`，任何能进容器的进程都能读
- 崩溃转储；不少 APM / 日志库会整个抓取环境变量
- 子进程自动继承

⚠️ **权限必须按容器运行用户来设，不能想当然写 `root:root 0400`**（Codex 审查发现，2026-09-10）：

Docker Compose 的 `file:` 型 secret 走 **bind mount**，`uid` / `gid` / `mode` 三个选项**只在 swarm 模式生效，普通 compose 下被忽略**。宿主机文件的属主与权限会原样带进容器。所以：

```text
宿主机文件 root:root 0400  +  容器以非 root 运行  =  进程读不到，服务起不来
```

正确做法：

- Phase 0 先确定 API / Celery 容器的**运行 UID**（非 root）
  —— **已定：`10001`**（2026-09-12，T0.6）。写在 `Dockerfile` 的 `ARG APP_UID`，
  api / celery-worker / celery-beat 三个服务共用同一个镜像，实测三者都以它运行；
  `tests/backend/test_compose.py` 钉住这个数字，也钉住 compose 不许用 `user:` 顶回去
- 宿主机主密钥文件**属主设为该 UID**，权限 `0400`
  —— 这一半要等有生产主机才做得了，归 T0.9。**改 `APP_UID` 就必须同步改宿主机文件属主**
- **不要为了读密钥把容器改回 root 运行**——那是用一个更大的问题解决一个小问题

其余要求：

- compose 文件里**只写路径不写值**
- 不进仓库、不进镜像
- ⚠️ **路径与文件名本身也不写进本仓库**（仓库是公开的，见 [ADR-0001](ADR-0001-repository-visibility.md)），只写在私有附录里（边界见第 6 节，现在 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md)）

### 3. 备份：与数据库备份分开存放，两套访问控制

2026-11-30 拆到 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md) 决策第 1 条，内容未变。

### 4. 轮换 —— 两种「版本」必须分开，不能混

⚠️ 本项目里有**两个互不相干的版本概念**，早期草稿把它们混成了一个，这里明确拆开：

| 概念 | 字段 | 客户端可见？ | 变的是什么 |
| --- | --- | --- | --- |
| **签名密钥版本** | `key_version` / `webhook_key_version`（§36、§37、§74.4） | **可见**，随 `X-Acuven-Key-Version` 请求头传 | HMAC 密钥**明文本身**换了 |
| **加密封装版本** | 加密层内部元数据，不在上表字段里 | **不可见** | 只是密文的包裹方式换了，明文没变 |

#### 4a. 签名密钥轮换 —— 入站与出站不是一回事

2026-11-30 拆到 [ADR-0019](ADR-0019-signing-key-rotation.md)，内容未变：入站由平台承担重叠期，出站由应用后端承担；出站密钥选定方案 i，新建 `project_webhook_secrets`。

#### 4b. 加密封装轮换（换 DEK 或换主密钥）

**只重新加密密文，明文密钥不变，`key_version` 不变，客户端完全无感。**

- 换 DEK：重新加密该条 secret
- 换主密钥：**只重新包裹 DEK，不碰 secret 密文本身**

第二条正是选信封加密、而不是「直接用主密钥加密所有 secret」的原因：直接加密的话，主密钥轮换要把全表解密再加密一遍。

> **绝不要因为重新加密而递增 `key_version`。** 那会让客户端以为签名密钥换了，触发一次没有必要的、且没有对应新明文密钥的轮换。

### 5. 重放保护存储：Redis，过期时刻 = 请求 timestamp + 5 分钟

2026-11-30 拆到 [ADR-0020](ADR-0020-replay-protection-store.md)，内容未变：过期时刻按请求自己的 timestamp 算；支付 Webhook 的 nonce 落库，其余四个端点走 Redis。

---

## 使用场景（实现时对着这节看）

### 主密钥在哪些时刻被用到

**先澄清一件容易混的事：主密钥只保护「密钥材料」，不保护业务数据。** 钱包余额、账本、用量事件在库里都是明文——spec 没要求加密它们。

需要加密存储的只有两样：

| 存在哪 | 是什么 | 谁用 |
| --- | --- | --- |
| `integration_credentials.encrypted_secret` | 应用后端**签请求**用的 HMAC 密钥 | `ai_chatbot_demo` 上报用量时签名 |
| `projects.encrypted_webhook_secret` | 平台**签 webhook**用的密钥 | 平台推送停机 / 复机状态时签名 |

**场景 A —— 每次验签（最热的路径）**

```text
应用后端调完 AI 供应商
  → outbox worker POST 用量事件，带 HMAC 签名
  → 计费平台收到，要验签
  → 需要该 project 的密钥【明文】
  → 取出密文 → 解密 DEK → 解密 secret
```

这是**每一条用量事件都要走一次**的路径。因此实现上：容器启动时读一次主密钥载入内存，解密结果短期缓存，**不是每个请求去读一次文件**。

**场景 B —— 每次发状态 webhook**

钱包扣成负数 → 状态转 `SUSPENDED` → 平台推签名 webhook → 需要出站签名密钥明文 → 解密。

**场景 C —— 创建 / 轮换凭据**

管理员为新 project 建凭据 → 生成 secret → 加密入库 → 只在创建那一刻返回一次明文，之后永不再返回（§36）。

> ⚠️ §98.1 要求的「加密的异地备份」用的是**另一把钥匙**，管的是备份文件本身。和主密钥是两回事，**不得共用同一把**——见 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md)。

### 重放保护在哪个时刻起作用

2026-11-30 拆到 [ADR-0020](ADR-0020-replay-protection-store.md)，内容未变。

---

## 6. runbook 的公私边界

2026-11-30 拆到 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md) 决策第 2 条，内容未变。

---

## 备选方案

### B. 外部 KMS（云厂商）

- ✅ 主密钥永不离开 KMS，审计与轮换托管
- ❌ **与 §99 的单 VPS 无云依赖冲突**，引入外网调用与账单
- ❌ KMS 不可达时验签全挂 —— 会成为验签路径上的新可用性依赖
- ❌ 为一个尚无客户的 V1 引入云绑定，不划算

**未采用。**

### C. SOPS / age 之类的文件级加密

- ✅ 适合加密**配置文件**
- ❌ 不适合**运行时逐条解密数据库里的 secret**，每次验签都要调外部进程
- ❌ 轮换粒度太粗

**未采用。**

---

## 后果

### 正面

- 无外部依赖，`REQ-AVAIL-001` 不新增故障点
- 与 §98.1 的备份 / 恢复方案能统一设计
- 主密钥轮换只需重新包裹 DEK，不必全表重加密

### 负面 —— 已知代价

- **主密钥的保管完全是自建流程**，没有托管服务兜底。流程写不清楚就是最大的单点风险
- **主密钥丢失 = 所有 secret 不可恢复**，每个 Integrated Application Backend 都要重新配置；由此而来的备份、季度演练与 runbook 两处存放的代价见 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md)

## 收口条件

- [x] 加密机制选定：应用层信封加密（A）
- [x] 主密钥注入方式选定：Docker Compose `secrets:`（file 源）
- [ ] Phase 0 的「备份、恢复、加密密钥方案设计」验收通过（备份与恢复那一半的决策在 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md)）
- [x] Phase 0 确定 API / Celery 容器的运行 UID —— `10001`，见第 2 节（T0.6，2026-09-12）
- [x] 宿主机主密钥文件属主设为 `10001`、权限 `0400`（**不得为读密钥把容器改回 root**）—— 要有生产主机才做得了，归 T0.9。2026-09-15 在生产 VPS 核对：`master.key` 为 `10001:10001 400`，api / celery-worker / celery-beat 以 uid `10001` 运行
- [ ] 密钥泄露测试（§113 的 secret-leak tests）覆盖日志、审计、API 响应、异常栈四条路径

拆出去的收口条件：备份分离、runbook 流程、季度演练见 [ADR-0021](ADR-0021-master-key-backup-and-runbook-boundary.md)；出站 webhook 密钥 schema 见 [ADR-0019](ADR-0019-signing-key-rotation.md)；重放存储与 D6 网关幂等标识见 [ADR-0020](ADR-0020-replay-protection-store.md)。
