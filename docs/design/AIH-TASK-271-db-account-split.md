# AIH-TASK-271..273 设计：数据库账号拆分——运行账号只有 DML，迁移账号单独用于部署（已批准 v3）

> **来源**：设计闸门 Issue #881。本文件是 `APPROVED: design v3` 那一版正文的**逐字副本**（送审时状态行为 `READY_FOR_REVIEW`）。审查：v1、v2、v3 都由 Claude Code 审查（Kelvin 2026-11-23 定以后一律由 Claude Code 审查），三版都没有阻断项。v1 → v2 并入了 v1 审查的两条建议，以及登记预审对 AIH-TASK-273 报的两条设计缺陷；v2 → v3 并入了登记预审再报的两条（季度演练没有东西建运行账号；轮换没有逐字语句），轮换改为换名轮换。见 §12。
> 放进仓库，是因为 OpenClaw Worker 在沙箱里不联网、读不到 GitHub Issue。
> **实现以本文件为准**；与 Issue 不一致时，以 Issue #881 上被批准的 v3 为准。设计要改，就回到 Issue 升版本、重新过闸门，不要直接改本文件。

状态：`READY_FOR_REVIEW` · 设计版本：`v3` · 目标 PR：待开（登记 PR 在本设计批准后开）
负责人：Claude
对应需求：`docs/TODO.md`「后续计划」的「数据库账号权限拆分，迁移账号与运行账号分开（运维，管理员执行）」；它是以下设计与文档里一直挂着的残余风险：设计闸门 #88 v6（`docs/design/AIH-TASK-005-wallet-ledger.md` §1「明确不做」、§9 第 2、3 行、§10 残余风险）、#200（`docs/design/AIH-TASK-045-lock-tables-no-update.md` §6）、`docs/database-schema.md` 第 225、477–478、1485、1809 行、`docs/data-governance.md` 第 425 行，以及迁移 0006、0010、0013–0018、0022 等文件头。Kelvin 2026-12-06 同意登记，生产上的建号与切换由 Claude 直接在 VPS 上做

## 0. 准入判定

本任务档位：**全部**。不改任何表结构、业务规则或金额计算，但它是账本「不可变」（INV-4、INV-5）在数据库层的最后一块；还要新增一个数据库凭据，并改动部署流水线的迁移步骤。账本是第一行的主题，所以按第一行填全部章节。不适用的章节逐条写明理由。

## 1. 目标与边界

### 要解决的问题

现在只有一个应用账号：`mysql:8.4` 镜像入口按 `MYSQL_USER` 建的 `billing`，权限是 `billing`.* 上的 ALL（`docker-compose.yml:191-196`）。三个常驻服务（api、celery worker、beat）用它连库（`docker-compose.yml:62`），`deploy/deploy.sh:358` 也用它跑 `alembic upgrade head`。

账本、审计日志、两张锁表、价格、汇率、税率等表靠 18 个迁移建的 BEFORE UPDATE / BEFORE DELETE 触发器挡住改写，但 `TRUNCATE`、`DROP TABLE`、`DROP TRIGGER`、`ALTER TABLE` 是 DDL，不经过触发器。所以任何拿到运行账号的路径（应用缺陷、SQL 注入、常驻容器被攻破后读环境变量）都能清空或删掉账本，或者先删触发器再改写。设计 #88 §8 实测过这一点，并把它留成残余风险。

### 可观察的完成标准

1. 生产上 api、worker、beat 连库用的是新的运行账号（下称 `billing_app`）。`SHOW GRANTS FOR 'billing_app'@'%'` 只有两行：`GRANT USAGE ON *.*` 与 `GRANT SELECT, INSERT, UPDATE, DELETE ON <库名>.*`。
2. 运行账号执行 `TRUNCATE`、`DROP TABLE`、`ALTER TABLE`、`CREATE TABLE`、`CREATE TRIGGER`、`DROP TRIGGER`、`CREATE DATABASE` 都被 MySQL 拒绝（ERROR 1142 / 1044）。CI 的 MySQL 分片有用例证明这一点。
3. 应用的全部正常路径在运行账号下照常工作：DML、`GET_LOCK`、`SET SESSION innodb_lock_wait_timeout`、`READ COMMITTED`、`FOR UPDATE SKIP LOCKED`、账本插入触发器推进钱包、账本 UPDATE 被触发器以 45000 拒绝。CI 有用例覆盖。
4. 迁移仍由 `billing`（下称迁移账号）执行。它的口令只出现在宿主机 `.env` 与部署那一次性的迁移容器里，任何常驻容器的环境变量里都没有。
5. 每次部署在迁移之前幂等地建好、核对运行账号：授权多一项、少一项，或 `.env` 里的口令登不进去，部署都会在迁移之前停下，旧版本继续运行。

### 明确不做

- 不改任何表、触发器、迁移文件；不重建触发器、不改 DEFINER（理由见 §9 第 2 行）。
- 不按表细分运行账号的权限（例如对账本表不给 UPDATE / DELETE）。DML 路径已由触发器覆盖；表级授权的代价见 §9 第 3 行。
- 不改备份、binlog 推送、恢复、恢复演练、`restore-verify`：它们本来就用 root（`deploy/backup.sh:111`、`binlog_ship.sh:136`、`restore.sh:82`、`restore_drill.sh:74`、`app/cli.py:186`）。
- 不收紧迁移账号 `billing` 与 root：它们仍有 DDL。本设计要防的是常驻运行进程，不是拿到宿主机 `.env` 的人（§6）。
- 不做运行账号口令的自动轮换，也不用 `ALTER USER` 改口令。轮换改用「换一个新的运行账号名」（§6），步骤写进 runbook（AIH-TASK-273）。
- 不改压测脚本：它们本来就用调用者给的 `--database-url`（`docs/perf-baseline.md:199-202` 用 root）。
- CI 的整套后端测试仍以 root 连库（`.github/workflows/ci.yml:131`），不改。权限问题由本设计新增的专门用例覆盖（§7）。

### 现有行为与问题证据

- 运行时代码没有 DDL：`app/` 下没有 CREATE / DROP / TRUNCATE / ALTER / TEMPORARY / LOCK TABLES / `create_all`、`information_schema`、`performance_schema`。命名锁在 `app/services/usage_billing.py:118-120`、`app/ai_api/delivery.py:311,318`、`app/tasks/payment_events.py:99-100`、`app/tasks/payment_reconcile.py:38-39`、`app/tasks/retention.py:35-36`；`SET SESSION innodb_lock_wait_timeout` 在 `usage_billing.py:112`；`READ COMMITTED` 在 `password_reset.py:190`、`retention_purge.py:552`、`usage_rebill.py:755`。`/readyz` 与 `/healthz/ai` 只跑 `SELECT 1`。
- 生产上的触发器由 `billing` 创建，DEFINER 是 `billing`@`%`（迁移里都没写 DEFINER / SQL SECURITY）。MySQL 在触发器执行时按 DEFINER 检查权限，要求 DEFINER 对主表有 TRIGGER 权限。
- `--log-bin-trust-function-creators=ON`（`docker-compose.yml:185`）是为了让没有 SUPER 的 `billing` 能建触发器。迁移账号不变，所以这一项保留。

## 2. 设计概要

### 端到端

```text
deploy.sh：拉镜像 → 起 mysql、等健康
  → 【新】一次性 api 容器：python -m app.cli db-runtime-account（root 建号、授权、核对，再用运行账号登录一次）
       失败 → die，应用容器未动
  → 【改】一次性 api 容器：alembic upgrade head，BILLING_DATABASE_URL 换成迁移账号的连接串
       失败 → die，旧版本继续运行（与现在相同）
  → compose up：api / worker / beat 的 BILLING_DATABASE_URL 是运行账号的连接串
  → 等健康（失败自动回滚，与现在相同）
```

### 账号

| 账号 | 由谁建 | 权限 | 谁用 | 口令在哪 |
| --- | --- | --- | --- | --- |
| root | 镜像入口 | 全部 | 健康检查、备份、binlog、恢复、`restore-verify`、`db-runtime-account` | `.env` 的 `BILLING_MYSQL_ROOT_PASSWORD`（不变） |
| `billing`（迁移账号） | 镜像入口（不变） | `<库名>`.* ALL；所有触发器的 DEFINER | 只在 `deploy.sh` 的迁移步骤用；人工运维查询（runbook 里 `mysql -u"$MYSQL_USER"`）照旧 | `.env` 的 `BILLING_MYSQL_USER` / `BILLING_MYSQL_PASSWORD`（不变） |
| `billing_app`（运行账号，新） | `db-runtime-account`，每次部署幂等执行 | `<库名>`.* 上 SELECT、INSERT、UPDATE、DELETE | api、worker、beat，以及在这些容器里跑的 CLI（`create-admin` 等） | `.env` 新增 `BILLING_MYSQL_RUNTIME_USER`（缺省 `billing_app`）、`BILLING_MYSQL_RUNTIME_PASSWORD`（必填） |

### 新命令 `python -m app.cli db-runtime-account`（AIH-TASK-271）

输入：

- 运行账号的用户名、口令、主机、端口、库名：全部从 `settings.database_url` 解析（这个容器的 `BILLING_DATABASE_URL` 在 AIH-TASK-272 之后就是运行账号的连接串）。不另设配置项，避免两处来源不一致。
- root 口令：环境变量 `BILLING_MYSQL_ROOT_PASSWORD`，不走命令行参数，照抄 `restore-verify`（`app/cli.py:166-196`）。

校验（不过就退出码 2，不连库）：

- `database_url` 必须是 `mysql+pymysql`。
- 用户名与库名必须匹配 `[A-Za-z0-9_]{1,32}`，用户名不得是 `root`。
- 口令必须匹配 `[A-Za-z0-9]{24,}`。只允许字母数字，同时满足拼进连接串（`.env.example` 已要求口令里不出现 `@ : / #`）与写进 SQL 字面量这两处，不靠转义。
- root 口令不能为空。

步骤（以 root 连同一主机，一个连接、自动提交）：

1. `SET SESSION sql_log_bin = 0`。账号语句不进 binlog：binlog 回放只针对业务库（`restore.sh:243-249`），账号由每次部署重建（§8「恢复」）。
2. `CREATE USER IF NOT EXISTS '<u>'@'%' IDENTIFIED BY %s`：口令走驱动参数绑定，标识符已按上面的正则校验。账号已存在时不改口令。
3. ``GRANT SELECT, INSERT, UPDATE, DELETE ON `<db>`.* TO '<u>'@'%'``：可重复执行，已有时不变。
4. `SHOW GRANTS FOR '<u>'@'%'`，解析成「作用域 → 权限集合」，必须**恰好**等于 `{*.*: {USAGE}, <db>.*: {SELECT, INSERT, UPDATE, DELETE}}`。多出任何权限、作用域或 `WITH GRANT OPTION`，或者少了任何一项，退出码 1，标准错误只列出多出 / 缺少的作用域与权限名（不含口令）。把运行账号误配成迁移账号（`billing` 有 ALL）时也在这一步失败。
5. 用运行账号的连接串新开一个连接，执行 `SELECT 1`。登录失败（账号已存在但 `.env` 的口令不对）时退出码 1，提示按 runbook 的轮换步骤处理。
6. 成功时打印一行 `db runtime account <u>@% ok on <db>` 并退出 0。

权限清单只写在一处：模块级常量 `RUNTIME_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE")`，第 3、4 步与测试都从它取。

模块放在 `app/services/db_runtime_account.py`，`app/cli.py` 只做参数与退出码，照现有 `restore-verify` 的分工。

### 接线（AIH-TASK-272）

- `docker-compose.yml` 的 `x-backend.environment.BILLING_DATABASE_URL` 改成 `mysql+pymysql://${BILLING_MYSQL_RUNTIME_USER:-billing_app}:${BILLING_MYSQL_RUNTIME_PASSWORD:?set BILLING_MYSQL_RUNTIME_PASSWORD in .env (copy .env.example)}@mysql:3306/${BILLING_MYSQL_DATABASE:-billing}?charset=utf8mb4`。任何常驻服务的 `environment` 都不得出现 `BILLING_MYSQL_PASSWORD` 或 `BILLING_MYSQL_ROOT_PASSWORD`（`mysql` 服务自己的 `MYSQL_PASSWORD` / `MYSQL_ROOT_PASSWORD` 除外）。`--log-bin-trust-function-creators` 那段注释改成「迁移账号」。
- `deploy/deploy.sh`：在 `wait_for_health mysql` 之后、迁移之前：
  1. 从 `$ENV_FILE` 读 `BILLING_MYSQL_ROOT_PASSWORD`、`BILLING_MYSQL_USER`（缺省 `billing`）、`BILLING_MYSQL_PASSWORD`、`BILLING_MYSQL_DATABASE`（缺省 `billing`），缺就 die。
  2. 若 `BILLING_MYSQL_RUNTIME_USER`（缺省 `billing_app`）等于 `BILLING_MYSQL_USER`，die。这是第 4 步之外的第二道，提示更早、更清楚。
  3. `export BILLING_MYSQL_ROOT_PASSWORD`，然后 `$COMPOSE run --rm --no-deps -T -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli db-runtime-account || die "..."`。`-e` 后面只写变量名，值不出现在命令行上，照抄 `deploy/restore_verify.sh:44-51`。
  4. 迁移改成：只对这一条命令设置 `BILLING_DATABASE_URL=<迁移账号连接串>`，`$COMPOSE run --rm --no-deps -e BILLING_DATABASE_URL api alembic upgrade head`。连接串由第 1 步读到的值拼出，同样只经环境传。
- `.env.example`：新增 `BILLING_MYSQL_RUNTIME_USER=billing_app`、`BILLING_MYSQL_RUNTIME_PASSWORD=`（故意留空、只允许字母数字且至少 24 位），并改写现有 `BILLING_MYSQL_USER` 那行注释：它现在是迁移账号，常驻服务不用。
- `deploy/config_snapshot.sh`：已有的「两个数据库口令不得出现在快照里」检查加上 `BILLING_MYSQL_RUNTIME_PASSWORD`。
- `.github/workflows/ci.yml` 的 compose 校验 job：环境里加 `BILLING_MYSQL_RUNTIME_PASSWORD: ci-validation-only`，否则 `${...:?}` 必填让 `docker compose config` 失败。
- 本地开发：已有的本地 mysql 卷里没有运行账号，第一次要手工跑一次 `docker compose run --rm --no-deps -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli db-runtime-account`。这句写进 `.env.example` 的注释与 AIH-TASK-273 的文档。

### 不涉及的项（逐条说明）

- 新增或修改的 API：无。
- 数据库表、字段、索引、唯一约束：无。账号存在 `mysql` 系统库，不经 alembic。
- 事务边界：业务事务不变。`db-runtime-account` 每条语句自动提交；它没有需要原子的组合，因为每一步都可重复执行，第 4、5 步只读。
- 外部系统与异步任务边界：不变。
- 时间语义、金额精度、币种转换：不涉及。

## 3. 不变量影响矩阵

| 不变量 | 是否触碰 | 可能怎样被破坏 | 设计控制 | 验证方式 |
| --- | --- | --- | --- | --- |
| INV-1 中心故障不中断 AI | 触碰 | 运行账号配错（口令不对、权限不全），api 与 AI 模块同一进程，一起连不上库 | 部署在迁移之前跑第 4、5 步核对，不过就停，旧版本照跑；新版本不健康时 `deploy.sh` 现有的自动回滚生效 | `test_deploy.py` 钉顺序；§7 第 1、5 行 |
| INV-2 事件不重复扣费 | 不触碰 | 幂等靠唯一约束与 `FOR UPDATE`，换账号不改语句 | 运行账号有 UPDATE，`SELECT ... FOR UPDATE` 照常加锁 | §7 第 3 行的计费扫描用例 |
| INV-3 支付不重复入账 | 不触碰 | 同上，靠唯一约束 | 同上 | 同上 |
| INV-4 余额只经账本变动 | 触碰（加强） | 现在运行账号可以 `DROP TRIGGER` 后直接改钱包 | 运行账号没有 TRIGGER、DROP、ALTER 权限；触发器 DEFINER 仍是有权限的 `billing`，执行不受影响 | §7 第 2 行（拒绝 DROP TRIGGER）、第 3 行（插入账本仍推进钱包） |
| INV-5 历史账本不可变 | 触碰（加强） | 现在运行账号可以 `TRUNCATE` / `DROP` 账本 | 运行账号没有 DROP 权限（MySQL 的 TRUNCATE 要求 DROP） | §7 第 2 行 |
| INV-6 事件保留版本引用 | 不触碰 | 不改表与写入代码 | — | — |
| INV-7 客户不可见成本毛利 | 不触碰 | 不改接口与查询 | — | — |
| INV-8 租户不可互访 | 不触碰 | 租户过滤在应用层，运行账号权限仍是整库，与现在相同 | — | — |
| INV-9 对话内容不入库 | 不触碰 | 不改写入内容 | — | — |
| INV-10 金额用 Decimal | 不触碰 | 不涉及金额 | — | — |
| INV-11 event_id 至多一次财务效果 | 不触碰 | 同 INV-2 | — | — |
| INV-12 定稿对账单不可变 | 触碰（加强） | 对账单表的不可变也靠触发器（迁移 0035），DDL 可绕过 | 同 INV-5 | §7 第 2 行覆盖 DROP 与 DROP TRIGGER，与具体是哪张表无关 |
| INV-13 状态与事件原子提交 | 不触碰 | 事务边界不变 | — | — |
| INV-14 队列丢失不毁持久工作 | 不触碰 | outbox 与扫描机制不变；运行账号有它们需要的 DML 与 `GET_LOCK` | — | §7 第 3 行 |

## 4. 状态与并发

不适用状态跃迁表：本设计不新增、不修改任何业务状态。账号本身只有「不存在 → 存在且授权恰好」一步，由 `CREATE USER IF NOT EXISTS` + `GRANT` 完成，两条都可以重复执行。

- 并发：`deploy.sh` 持主机级部署锁（`deploy.sh:278-284` 的 flock，AIH-TASK-226），同一时间只有一个部署在跑。即使两个 `db-runtime-account` 同时跑，`IF NOT EXISTS` 与可重复的 `GRANT` 也不会产生不同结果。
- 数据库负责的唯一性：`mysql.user` 的 (user, host) 主键。
- 幂等键：(用户名, `%`)。
- 相同 ID、不同载荷：账号已存在但口令不同 → 不改口令，第 5 步登录失败、部署停下（§5）。不自动 `ALTER USER`，理由：改口令的瞬间，正在跑的旧版本容器的新连接会全部失败。处理方式是 §6 的「换名轮换」：`.env` 里的口令留着，把运行账号名换成一个新名字再部署，不需要知道、也不去改旧账号的口令。
- 重试：不在命令内重试。部署失败后由人重跑 `deploy.sh`，与现在一致。

## 5. 失败与恢复矩阵

| 失败点 | 对外结果 | 数据最终状态 | 是否可重试 | 恢复来源 | 告警 |
| --- | --- | --- | --- | --- | --- |
| `.env` 缺 `BILLING_MYSQL_RUNTIME_PASSWORD` | compose 插值报必填错误：`deploy.sh:302` 的 `ps` 吞掉错误，接着 `deploy.sh:324` 的 `pull` 失败，脚本以 "pull failed; nothing has been changed yet" 退出 | 应用容器与数据库都没动，旧版本照跑；但部署工作流已把宿主机检出切到新提交，磁盘上是新 compose，`backup.sh`、`binlog_ship.sh`、`monitor.sh` 用同一份 compose（`deploy/backup.sh:33`、`binlog_ship.sh:28`、`monitor.sh:53`），也会在插值处失败：夜间全量与 binlog 离机推送暂停，RPO 窗口随时间变大 | 补上后重跑部署；cron 下一轮自动恢复 | `.env` | 部署工作流失败（GitHub 通知 + Telegram）；备份与 binlog 由已有的心跳维度告警。§8 第 2 步的前置检查让这一行在正常上线中不会发生 |
| 口令或名字不合规（校验失败） | `db-runtime-account` 退出码 2，部署 die | 没连库，旧版本照跑 | 改 `.env` 后重跑 | `.env` | 同上 |
| root 登录失败 / mysql 不可达 | 退出码 1，部署 die | 旧版本照跑 | 查明原因后重跑（按 CLAUDE.md 高风险操作规则，只试一次） | — | 同上 |
| 授权不恰好（多或少） | 退出码 1，列出差异，部署 die | 账号保持原状，旧版本照跑 | 人工 `REVOKE` 多出的权限后重跑；少的那项下次运行会由 `GRANT` 补上 | runbook | 同上 |
| 运行账号口令与 `.env` 不一致 | 退出码 1，部署 die | 旧版本照跑 | 按 §6 换名轮换：`.env` 的 `BILLING_MYSQL_RUNTIME_USER` 换成新名字（口令沿用 `.env` 里的）后重跑部署，旧账号按 §6 第 3 步删除。不去对齐旧账号的口令 | runbook | 同上 |
| 迁移失败 | 与现在相同：die，旧版本照跑 | 迁移不回滚（`deploy.sh:341`） | 修复后重跑 | — | 同上 |
| 新版本因权限缺失而不健康（例如某条路径要用一个没授权的语句） | `deploy.sh` 现有的自动回滚：旧镜像 + 新 compose（运行账号）；若旧镜像也不健康就停在「需要人工」 | 账本不变；失败的请求返回 5xx，用量事件留在 outbox / 待计费，靠现有扫描恢复 | 回退 AIH-TASK-272 的 PR 再部署（旧 compose 用 `billing`） | git revert | 服务维度告警、`/readyz` |
| 上线后某条低频路径（例如月度对账单生成、留存清理）才撞到缺权限 | 该任务报错（ERROR 1142），本轮无副作用（事务回滚） | 不变 | 修复后下一轮自动重跑 | 现有任务的重试与扫描 | 现有任务失败日志与告警维度 |
| DB 提交失败、Redis/Celery 丢失、重复请求 | 本设计不改这些路径 | 与现在相同 | — | — | — |
| 外部服务超时 | 不涉及外部服务 | — | — | — | — |

应急（不等回退 PR）：把 `.env` 的 `BILLING_MYSQL_RUNTIME_USER` / `_PASSWORD` 临时改成迁移账号的值，再 `docker compose up -d`，常驻服务立刻退回旧的单账号行为。之后的部署会在 `deploy.sh` 的「运行账号名等于迁移账号名」检查（§2「接线」第 2 步）处故意失败，早于建号核对与迁移，直到回退或修复。runbook 写明这是临时手段。

## 6. 数据与安全边界

- 租户过滤：不变，在应用层。
- 鉴权主体：数据库层面，常驻服务的主体从 `billing`（ALL）收窄到 `billing_app`（DML）。DDL 只剩迁移账号与 root，口令都只在宿主机 `.env`。
- 威胁模型：防常驻进程层面的失守，包括应用缺陷、SQL 注入，以及常驻容器被攻破后读取进程环境。不防拿到宿主机 `.env` 或 docker 权限的人，那个层面已经能读 root 口令，在本设计之外。
- 口令传递：
  - 运行账号口令：经 compose 插值进入常驻容器的 `BILLING_DATABASE_URL`，与现在的 `billing` 口令方式相同（数据库口令本来就不是 compose secret）。
  - 迁移账号口令与 root 口令：只在一次性容器里，经 `-e 变量名` 从 `deploy.sh` 的进程环境传入，不出现在 docker 命令行（`ps`）上，容器以 `--rm` 运行后即删除。
- 日志：`db-runtime-account` 不打印口令、连接串，也不打印 `SHOW GRANTS` 的原文（原文不含口令，但只打印解析后的作用域与权限名就够了）。SQLAlchemy 不开 echo。
- 密钥存储与轮换（对照 ADR-0004）：ADR-0004 管应用层加密的凭据；数据库口令不在它的范围内，沿用现有做法（`.env`，权限 600，由 `config_snapshot.sh` 防止进快照）。轮换写进 runbook（AIH-TASK-273），采用「换名轮换」，不用 `ALTER USER`：
  1. 在 `.env` 里把 `BILLING_MYSQL_RUNTIME_USER` 换成一个新名字（例如带年月后缀），`BILLING_MYSQL_RUNTIME_PASSWORD` 换成新口令（先备份 `.env`）。
  2. 照 runbook 手工部署当前生产 SHA 的做法重跑 `deploy.sh`：`db-runtime-account` 建出新账号并核对，常驻服务换成新账号。切换前旧容器继续用旧账号，旧账号一直有效，所以没有断连窗口。
  3. 部署健康后，用 `SELECT user, COUNT(*) FROM information_schema.processlist GROUP BY user` 确认旧账号已没有连接，再由 root 执行 `DROP USER IF EXISTS '<旧名>'@'%'`。root 语句一律经 `docker compose exec -T mysql sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot'`，SQL 从标准输入给、第一句是 `SET SESSION sql_log_bin = 0;`（root 口令只在 mysql 容器自己的环境变量里，不出现在任何命令行上）。
- prompt / response 与客户数据：不处理。
- 数据保留与删除：不涉及。留存清理用运行账号做 DELETE，与 `docs/data-governance.md:246` 的「用运行账号执行」一致，从此由权限而不是约定保证它不能 TRUNCATE。

## 7. 测试证据计划

全部在 `tests/backend/test_db_runtime_account.py`，只在 MySQL 分片跑（SQLite 没有账号）。用例以 root（`BILLING_TEST_DATABASE_URL`）创建运行账号。MySQL 账号是全局的，xdist 各 worker 共享同一台 MySQL，所以用户名带 worker 后缀，例如 `rt_<worker>`，fixture 结束时 `DROP USER IF EXISTS`。库名用该 worker 自己的测试库。

| 风险/需求 | 测试层级 | 场景 | 预期结果 |
| --- | --- | --- | --- |
| 正常路径（建号） | integration（MySQL） | 账号不存在，跑 `db-runtime-account` 的服务函数 | 退出 0；`SHOW GRANTS` 恰好是 USAGE + 四项 DML；能用该口令登录 |
| 幂等 | integration | 连跑两次 | 两次都退出 0，授权不变 |
| DDL 被拒（INV-4、INV-5、INV-12） | integration | 以运行账号对测试库执行 `TRUNCATE TABLE wallet_transactions`（账本表）、`DROP TABLE`、`ALTER TABLE ... ADD COLUMN`、`CREATE TABLE`、`CREATE TRIGGER`、`DROP TRIGGER <账本触发器名>`、`CREATE DATABASE` | 每一条都抛 MySQL 权限错误（1142 / 1044 / 1227 之一），表与触发器仍在、行数不变 |
| 正常路径（应用语句） | integration | 以运行账号：普通表 INSERT / SELECT / UPDATE / DELETE；`GET_LOCK('x', 0)` 与 `RELEASE_LOCK`；`SET SESSION innodb_lock_wait_timeout = 5`；`READ COMMITTED` 事务；`SELECT ... FOR UPDATE SKIP LOCKED` | 全部成功 |
| 触发器在运行账号下照常工作 | integration | 以运行账号插入一条账本行；再对它 UPDATE | 插入成功且钱包余额与 version 按触发器推进；UPDATE 以 SQLSTATE 45000 被拒 |
| 端到端代表路径 | integration | 用运行账号建 engine，跑一次现有的用量计费扫描（复用已有的 MySQL 计费测试世界） | 结果与 root 下相同：事件计费、账本一行、钱包扣减 |
| 授权多出 | integration | 预先以 root 额外 `GRANT DROP ON <db>.*` 给该账号再跑命令 | 退出 1，标准错误列出 `DROP`，不含口令 |
| 授权作用域多出 | integration | 预先额外 `GRANT SELECT ON mysql.*` | 退出 1，列出该作用域 |
| 误配成全权限账号 | integration | 让运行账号拥有 `<db>`.* ALL 后再跑 | 退出 1 |
| 口令不一致 | integration | 账号已用另一个口令建好，再以新口令跑 | 退出 1；账号口令未被改动（旧口令仍能登录） |
| 输入校验 | unit | 用户名 `root`、含 `-` 或引号的用户名、含 `@` 或长度 23 的口令、非 mysql 的 URL、root 口令为空 | 退出 2，没有连库（用不会被调用的引擎替身断言） |
| 日志不泄密 | unit / integration | 各失败场景捕获标准输出与标准错误 | 不含运行口令与 root 口令 |
| 接线（AIH-TASK-272） | unit（静态） | `test_compose.py`：`x-backend` 的连接串用 `BILLING_MYSQL_RUNTIME_*` 且口令必填；任何常驻服务的 environment 都不含 `BILLING_MYSQL_PASSWORD` / `BILLING_MYSQL_ROOT_PASSWORD` | 断言成立；改回旧写法则变红 |
| 部署顺序（AIH-TASK-272） | unit（静态） | `test_deploy.py`：`db-runtime-account` 在 `wait_for_health mysql` 之后、`alembic upgrade head` 之前，失败即 die；迁移那条 `compose run` 带 `-e BILLING_DATABASE_URL`（只有名字，不带 `=`）；root 口令同样只以 `-e BILLING_MYSQL_ROOT_PASSWORD` 传；运行账号名等于迁移账号名时 die | 断言成立；用 `uncommented()` 剥注释，防止注释掉也算过 |
| 快照防泄漏（AIH-TASK-272） | unit | `config_snapshot.sh` 的口令检查包含 `BILLING_MYSQL_RUNTIME_PASSWORD` | 断言成立 |
| 并发、幂等重放、事务中途失败、Redis/Celery 丢失、租户越权、金额精度 | — | 不新增业务写入路径，现有用例照旧；「幂等」见第 2 行 | — |

## 8. 迁移与上线

- 数据迁移：无。不新增 alembic 迁移。
- 锁表与性能：`CREATE USER` / `GRANT` 只碰 `mysql` 系统库，毫秒级，不锁业务表。运行账号与原账号连接池大小相同，性能无差别。
- 兼容窗口与部署顺序：
  1. **AIH-TASK-271** 合并、部署：只加命令，没人调用，生产无变化。
  2. **合并 AIH-TASK-272 之前（管理员前置条件，Claude 在 VPS 上做）**：
     - 备份 `.env`。
     - 生成 32 位字母数字口令，写进 `.env` 的 `BILLING_MYSQL_RUNTIME_PASSWORD`，用户名用缺省 `billing_app`。
     - 用 271 已部署的镜像预跑一次：`docker compose run --rm --no-deps -T -e BILLING_DATABASE_URL -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli db-runtime-account`。两个变量都从当前 shell 环境传入，`BILLING_DATABASE_URL` 临时设为运行账号的连接串。
     - 确认退出 0，并用 `SHOW GRANTS` 回读。
     - 用 272 PR 头部的 `docker-compose.yml` 和生产 `.env` 跑一次 `docker compose config --quiet`，确认新的必填插值能通过（防止 §5 第 1 行）。
  3. **AIH-TASK-272** 合并、部署：`db-runtime-account` 是空操作 → 以迁移账号迁移（没有新迁移，也是空操作）→ 常驻服务改用运行账号 → 健康检查。
  4. **上线后核对（Claude）**：
     - `SELECT user, COUNT(*) FROM information_schema.processlist GROUP BY user`：应用连接都来自 `billing_app`，不再有来自 `billing` 的连接。
     - `/readyz` 正常。
     - 观察 24 小时：worker 与 api 日志里没有 ERROR 1142 / 1044，至少一次真实用量计费、一次留存清理、一次余额核对成功。
     - 结果写进 272 的 PR 评论。
  5. **AIH-TASK-273**（文档）合并。
- 回滚或前滚：回退 AIH-TASK-272 的 PR 再部署，常驻服务回到 `billing`。`billing_app` 账号留着无害。应急手段见 §5 末尾。
- 部分部署时的行为：`deploy.sh` 的自动回滚用旧镜像 + 新 compose。代码不关心账号名，旧镜像在运行账号下同样工作，因为这次没有任何代码依赖新权限。
- 恢复（灾难恢复或换主机）：
  - 业务库的 dump 不含 `mysql` 系统库；账号语句以 `sql_log_bin=0` 执行，也不进 binlog。
  - 新主机上镜像入口照旧建出 `billing`，所以 dump 里 DEFINER 为 `billing` 的触发器照常可用。
  - `billing_app` 由恢复后的第一次部署重建。
  - 生产库名变了的情况（runbook 恢复步骤 9 改 `BILLING_MYSQL_DATABASE`，或在原主机恢复到新库后切过去）：
    - 迁移账号：镜像入口只在 mysql 卷第一次初始化时给 `BILLING_MYSQL_DATABASE` 那个库授权，所以 `billing` 在新库上没有权限，部署的迁移步骤会失败。这个缺口今天的单账号就存在（今天连常驻服务都连不上新库），不是拆分引入的。下次部署前由 root 补上与镜像入口相同的授权：``GRANT ALL PRIVILEGES ON `<新库>`.* TO '<迁移账号>'@'%'``。
    - 运行账号：`db-runtime-account` 会给新库授权，但 MySQL 删库或换库都不会收回旧库上的库级授权，第 4 步会判为作用域多出而停下。所以如果运行账号已存在，下次部署前由 root 收回它在旧库上的授权：``REVOKE SELECT, INSERT, UPDATE, DELETE ON `<旧库>`.* FROM '<运行账号>'@'%'``。在新主机上恢复时运行账号不存在，不需要这一步。
    - 这两条都以 root 执行，执行方式同 §6 的 root 语句（`docker compose exec -T mysql sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot'`，SQL 从标准输入给、第一句是 `SET SESSION sql_log_bin = 0;`（root 口令只在 mysql 容器自己的环境变量里，不出现在任何命令行上）），由 AIH-TASK-273 写进 runbook 的恢复章节；部署流水线不自动做，因为「库名变了」只在恢复这一人工流程里发生。
  - 季度演练（runbook「季度演练」）不跑 `deploy.sh`，只 `docker compose up -d --no-deps redis api`，所以没有任何东西会建运行账号，api 会连不上库。演练在起 api 之前先跑一次 `docker compose run --rm --no-deps -T -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli db-runtime-account`（与 `up` 同样在命令行给出 `BILLING_IMAGE`，root 口令先 export 到 shell 环境）。演练恢复库若改了 `BILLING_MYSQL_DATABASE`，这条命令按新库名授权；演练不跑迁移，所以迁移账号那一步不需要。每周日的自动演练（`deploy/restore_drill.sh`）只用 root、不起应用，不受影响。
- 监控与告警负责人：不新增维度（Healthchecks 已用满，Kelvin 2026-10-17 定不新增检查）。运行账号失效表现为 `/readyz` 失败，落在现有的服务维度；部署失败走现有部署通知。负责人 Kelvin。

## 9. 方案取舍

| 方案 | 优点 | 风险 | 未采用原因 |
| --- | --- | --- | --- |
| 采用：保留 `billing` 为迁移账号兼触发器 DEFINER，新建只有 DML 的运行账号，部署时幂等建号与核对 | 不动任何触发器与迁移；生产切换只是换常驻服务的连接串；恢复、换主机后自动重建 | 新增一个口令要放进 `.env`，合并前必须先放好（§8 第 2 步） | — |
| 反过来：新建迁移账号，收回 `billing` 的 DDL，让 `billing` 当运行账号 | 运行账号名不变 | 18 个迁移建的触发器 DEFINER 都是 `billing`，触发器执行时要求 DEFINER 对主表有 TRIGGER 权限；保留 TRIGGER 就保留了 `DROP TRIGGER`，等于没封住。要封住就得在一次迁移里按新 DEFINER 重建全部触发器，重建期间账本表没有保护，而且迁移账号要能代表别的账号设 DEFINER（需要 SET_USER_ID / SUPER 一类权限） | 封不住或者代价远大于采用方案 |
| 表级授权（对账本、审计等表不给 UPDATE / DELETE） | 再多一层 | 库级授权在 MySQL 里不能按表收回，只能改成逐表授权；之后每个建表迁移都要同时授权，漏一张就是运行时 1142，CI 以 root 跑测试看不出来；DML 路径已由触发器挡住 | 增量收益小，引入一类新的漏配风险 |
| 迁移账号口令改成 compose secret 文件 | 口令不在环境变量里 | 迁移是一次性容器，只有 `deploy.sh` 用；做成 x-backend 的 secret 会挂给常驻容器，反而让它们能读到；新增 secret 文件还要宿主机先有文件，否则部署失败（2026-10-04 #215 的教训） | 方向相反 |
| 在镜像的 initdb 脚本里建运行账号 | 全新卷自动有 | 只对空卷生效，现有生产卷不会执行；口令还要另想办法传进 mysql 容器 | 覆盖不了现有生产，部署时幂等建号已经覆盖全新卷 |
| 一次性人工建号，不进部署流水线 | 代码最少 | 恢复或换主机后会漏建，栈起不来；授权漂移（有人顺手多 GRANT）没人发现 | 失去自检 |
| 部署时 `ALTER USER` 同步口令 | 改 `.env` 就能轮换 | 每次部署都改口令，旧版本容器在切换前的新连接全部失败；口令写错会让当前生产立刻断库 | 轮换应是人工安排的操作 |
| 人工 `ALTER USER` 轮换（v2 的写法） | 账号名不变 | 改口令到容器重建之间，旧容器的新连接全部失败；新口令要手写进 SQL；口令不一致时还得决定对齐哪一边 | 换名轮换没有断连窗口、口令不进手写 SQL、不一致时处理方式相同 |

## 10. 未决问题与假设

- 未决问题：无。
- 尚未验证的假设：
  1. MySQL 8.4 下 `SHOW GRANTS` 对这个账号的输出恰好是两行（USAGE 与四项 DML，权限名以 `, ` 分隔、库名带反引号）。如果假设错了，第 4 步解析不出期望集合，命令在 CI 用例里就会失败。所以这是实现阶段的验证项，不会到生产才暴露。解析按「作用域 + 权限集合」比较，不比原文顺序。
  2. 运行时没有 DML 以外的权限需求。依据是 §1 对 `app/` 的全量检索，以及 §7 的端到端用例。如果假设错了，表现是某条路径报 ERROR 1142、事务回滚、没有副作用（§5 倒数第三行），按 §8 回滚。上线后 24 小时的日志核对专门看这一点。
  3. 生产 `.env` 的 `BILLING_MYSQL_USER` 是 `billing`，且生产库名是 `billing`。§8 第 2 步预跑时会以实际值核对。
- 需要谁拍板：Kelvin 已同意登记并让 Claude 做生产操作（2026-12-06）。其余由 Claude Code 审查者审查。
- 如果假设错误，具体后果：见上面每条。

## 11. 审查与版本绑定

审查方要回答的五个问题常驻在 [scripts/review_checklist.md](../../scripts/review_checklist.md) 的「设计审查」一节，此处不重复。

**版本绑定规则**（规则的出处是 [WORKFLOW §3](../../docs/WORKFLOW.md)；这里保留一份是因为审查材料里只有本 Issue 正文，两处改一起改）：

- 批准必须写成 `APPROVED: design v<N>`，`<N>` 取本 Issue 顶部的「设计版本」
- **设计版本一变，之前的 APPROVE 自动作废**，必须重新过闸门
- 什么算「实质修改」：改了契约、表结构、事务边界、状态机、失败语义、不变量控制。改错别字不算
- 实质修改时：把顶部版本 +1，在下方追加一条变更说明，状态退回 `READY_FOR_REVIEW`

### 任务拆分（登记时照此写 `.platform/tasks.yaml`）

| 任务 | 层 | 内容 | 依赖 |
| --- | --- | --- | --- |
| AIH-TASK-271 | 服务与命令 | `app/services/db_runtime_account.py`、`app/cli.py` 的 `db-runtime-account`、`tests/backend/test_db_runtime_account.py`（§7 前 12 行） | — |
| AIH-TASK-272 | 部署接线 | `docker-compose.yml`、`deploy/deploy.sh`、`deploy/config_snapshot.sh`、`.env.example`、`.github/workflows/ci.yml`、`tests/backend/test_compose.py`、`tests/backend/test_deploy.py`（`config_snapshot.sh` 的守卫也在这个文件）；管理员前置条件见 §8 第 2 步 | 271 |
| AIH-TASK-273 | 文档 | `docs/deployment.md`（账号一节）、`docs/runbook.md`（换名轮换、核对失败的处理、恢复步骤里库名变了时两个账号的授权调整、季度演练起 api 之前建号、§5 第 1 行的 cron 影响、应急、人工查询用哪个账号、本地开发第一次建号）、`docs/database-schema.md` 与 `docs/data-governance.md` 里残余风险的措辞改为「已由账号拆分封住，迁移账号仍有 DDL」 | 272 |

### 设计闸门判定

同时满足才算通过：

- [ ] 需求、非目标和验收标准明确
- [ ] 关键契约与事务边界明确
- [ ] 触碰的不变量都有控制措施
- [ ] 失败路径都有确定的最终状态
- [ ] 高风险控制都有测试场景
- [ ] 没有未解决的阻断假设
- [ ] 审批绑定到明确的设计版本

## 12. 版本变更记录

| 版本 | 日期 | 改了什么 | 触发原因 |
| --- | --- | --- | --- |
| v1 | 2026-12-06 | 初稿 | — |
| v2 | 2026-12-06 | §5 第 1 行补上缺键时备份与 binlog cron 一起失败、由心跳告警；§5 应急退回的失败点改为 deploy.sh 的账号名检查；§8 第 2 步加 `docker compose config` 前置检查；§8「恢复」拆出库名变了时迁移账号要补授权、运行账号要收回旧库授权两步；§11 的 273 一行随之补全 | v1 审查的两条建议项；登记预审（`worker.design_precheck`）对 AIH-TASK-273 报的两条 DESIGN_DEFECT：迁移账号在新库上无授权、应急失败点与 §2 不一致 |
| v3 | 2026-12-06 | 轮换改为换名轮换（§1、§4、§5「口令不一致」一行、§6），不用 `ALTER USER`；root 语句的执行方式写成逐字命令（§6、§8）；§8「恢复」加季度演练起 api 之前建号；§9 加一行取舍；§11 的 273 一行随之补全 | 登记预审对 AIH-TASK-273 再报的两条：季度演练不跑 deploy.sh、没有东西建运行账号；轮换没有逐字语句、口令不一致时对齐哪一边没定 |
