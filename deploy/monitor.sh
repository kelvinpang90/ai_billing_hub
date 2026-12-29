#!/usr/bin/env bash
#
# 生产巡检：容器健康 + `/readyz` 降级 + 磁盘水位（spec §94 的磁盘告警、§95 的告警通道；T0.9），
# 外加应用自己报的告警维度（`GET /internal/alerts`，每行一个维度；设计闸门 #183 v3）。
#
# ⚠️ **这个脚本补的是五个「不会有人发现」的故障**，五个都不会让任何请求报错：
#   1. celery-beat 停了 —— 周期任务全停，API 一切正常，日志里什么都没有
#      （探针早就有了，见 docker-compose.yml；缺的一直是**把 unhealthy 送到人手里**）
#   2. Redis 不可用 —— `/readyz` **刻意**返回 200（app/api/health.py 写了理由），
#      所以负载均衡不会发现，告警名 `billing_readiness_degraded_redis`（docs/runbook.md）
#      —— AI 就绪（`/healthz/ai`）并在同一个维度里，告警名 `billing_ai_readiness_failed`
#   3. 磁盘被日志 / binlog 撑满 —— §94 明写：必须在**威胁到 MySQL / 文档存储之前**告警
#      —— 宿主机层面另外两件同样安静的事并在同一个维度里（AIH-TASK-150）：对外域名的
#      TLS 证书快到期（证书由共享基建续期，这里只负责发现），以及主机时钟没在做 NTP 同步
#   4. celery-worker 活着但处理不过来（或卡在某个任务上）—— 容器照样 healthy，表现只是
#      投递、计费、对账慢慢滞后（AIH-TASK-208）：services 维度在逐个检查容器之后，
#      再读 Redis broker 里 Celery 默认队列的长度，超过阈值报 P2
#   5. 某个服务的日志写入过快 —— json-file 按大小轮转，刷屏时事故前的历史在每天一次的外送
#      之前就被顶掉，而磁盘水位要很久之后才会动（spec §95 的 log volume growth；AIH-TASK-252）：
#      disk 维度逐个服务读最近一小时的日志量，快到轮转容量撑不过外送周期时报 P2
#   6. 部署没做完，只剩一个接口在接流量 —— 两个接口容器都 healthy、请求全部成功，但 nginx 被
#      临时文件固定在其中一个上，那个再坏 AI 就断（设计闸门 #916 §5；AIH-TASK-293）：services 维度
#      在队列积压之后再看 deploy/nginx/runtime/api-target.inc，存在超过 30 分钟报 P2
#
# ⚠️ **TLS 与时钟为什么并进 disk、而不是各自一个检查**：Healthchecks 免费档的 20 个检查已经用满。
# disk 很少变红，并在它里面被别的问题遮住的概率最低。代价是第 1 条取舍要避免的那种：
# disk 已经红着时，证书或时钟出事**不会再单独通知** —— 收到 disk 的通知后要看
# `journalctl -t billing-monitor -p err` 里的**每一行**。
#
# ⚠️ **Celery 队列积压为什么并进 services、而不是新开一个检查**：同一个理由，免费档 20 个
# 已用满（2026-10-17 Kelvin 定：不再新增检查，新的巡检项一律并进已有维度）。它并进 services
# 是因为两者是同一件事 ——「异步链路的那几个容器在不在干活」，复核时随 check_services 一起重跑。
# 代价同上：services 已经红着时，积压不会再单独通知。
#
# ⚠️ **部署残留的临时文件为什么并进 services、而不是新开一个检查**：同一个理由，免费档 20 个已用满
# （2026-10-17 Kelvin 定）。它并进 services 是因为两者是同一件事 ——「接口容器还有没有备份」，
# 复核时随 check_services 一起重跑。代价同上：services 已经红着时，残留不会再单独通知。
#
# ⚠️ **日志写入过快为什么并进 disk、而不是新开一个检查**：同一个理由，免费档 20 个已用满
# （2026-10-17 Kelvin 定）。它并进 disk 是因为日志撑爆磁盘、日志被轮转顶掉都是宿主机层面的事，
# 复核时随 check_disk 一起重跑。代价同上：disk 已经红着时，写入过快不会再单独通知。
#
# 由 cron 每 5 分钟跑一次（deploy/cron.d/ai_billing_hub）。
#
# ⚠️ **三个维度各自一个心跳检查，不合成一个。**合成一个的话，磁盘先红了之后
# MySQL 再挂就**不会再有第二条通知** —— 外部服务只在状态翻转时通知，而那时状态
# 已经是 down。分开之后每个维度自己翻转、自己通知、自己恢复。
#
# ⚠️ 每一个维度都是 dead man's switch：全绿时也要 ping。cron 没跑、整台 VPS 挂了、
# 脚本卡死时，**没有任何日志会写出来**，只有「该到的 ping 没到」能暴露。
#
# 用法：
#     deploy/monitor.sh            # cron 跑的就是这个
#     BILLING_MONITOR_RECHECK_SECONDS=0 deploy/monitor.sh   # 手工排查时不等复核
#
# 配置从部署目录的 `.env` 读（与 backup.sh / binlog_ship.sh 同一条：字面解析，不 source）。

set -euo pipefail

COMPOSE="${BILLING_COMPOSE:-docker compose}"
ENV_FILE="${BILLING_ENV_FILE:-.env}"

# ⚠️ 分级只体现在**通知正文的前缀**里：通道只有一条（Telegram），它没有分级概念。
# P1 = 客户直接受影响，P2 = 异步链路受影响但请求路径仍然正常。见 docs/deployment.md §8。
SERVICES_P1="${BILLING_MONITOR_SERVICES_P1:-mysql api api-b billing_nginx frontend}"
SERVICES_P2="${BILLING_MONITOR_SERVICES_P2:-redis celery-worker celery-beat}"

# 磁盘水位。⚠️ 这两个数字的意义是「离撑满还有多远」，不是「现在用了多少」——
# 调高它们只会让告警来得更晚，而这条告警的全部价值就在于**来得早**（§94）。
DISK_WARN_PERCENT="${BILLING_MONITOR_DISK_WARN_PERCENT:-80}"
DISK_CRIT_PERCENT="${BILLING_MONITOR_DISK_CRIT_PERCENT:-90}"
# binlog 的**本地总量预算**（T0.9 2026-09-17）。
#
# ⚠️ **MySQL 8.4 没有 `binlog_space_limit`**（在生产那台 8.4.11 上实测：变量不存在），
# 所以 MySQL 自己只会按**时间**清（本地 3 天，见 docker-compose.yml）。写入量突然变大时，
# 三天之内能攒出多少完全没有上限 —— 而磁盘写满时 **MySQL 直接停止写入**。
#
# 这条是**早期信号**：它先响，磁盘百分比那条才是最后一道防线。处置见 docs/deployment.md §5.2.2。
BINLOG_BUDGET_MB="${BILLING_MONITOR_BINLOG_BUDGET_MB:-2048}"

# TLS 证书剩余整天数的两道线（证书取自 `.env` 的 BILLING_FRONTEND_BASE_URL）。
#
# ⚠️ Let's Encrypt 的证书正常在**剩 30 天**时续期。剩 21 天还没换，意味着续期已经
# 失败了约 9 天 —— 这时候人去查共享基建的 nginx / certbot，还有整整三周。
TLS_WARN_DAYS="${BILLING_MONITOR_TLS_WARN_DAYS:-21}"
# ⚠️ 剩 7 天以内（或已过期）是 P1：再拖下去，浏览器与客户的集成调用会直接拒绝连接，
# 而续期这件事不在本项目手里，要留出找人的时间。
TLS_CRIT_DAYS="${BILLING_MONITOR_TLS_CRIT_DAYS:-7}"

# Celery broker 在 Redis 里的库号。⚠️ 必须与 docker-compose.yml 里 BILLING_REDIS_URL
# （`redis://redis:6379/0`）的库号一致 —— 读错了库，LLEN 对不存在的键永远回 0，告警永远不响。
CELERY_REDIS_DB=0
# Celery 的默认队列名：app/core/celery_app.py 没有配置 task_default_queue，任务都进 `celery`。
CELERY_QUEUE=celery
# 队列积压的告警线（条）。正常时队列接近 0：worker 取得比 Beat 投得快，周期任务只在
# worker 跟不上（处理不过来或卡在某个任务上）时才会堆起来，所以几百条已经是明确的信号。
# ⚠️ Redis 设了 maxmemory 与 allkeys-lru（docker-compose.yml）：积压再涨下去，**消息本身会被
# 淘汰**，那时队列反而变短。这条告警必须在那之前响 —— 调高它只会让告警来得更晚。
CELERY_QUEUE_WARN_DEFAULT=500
CELERY_QUEUE_WARN="${BILLING_MONITOR_CELERY_QUEUE_WARN:-$CELERY_QUEUE_WARN_DEFAULT}"

# 部署固定流量用的临时文件（deploy/lib/edge.sh 写、相对部署目录）。平时没有这个文件：它存在就说明
# nginx 被固定在一个接口上，正常部署一两分钟就会删掉（设计闸门 #916 §2.2）。
API_TARGET_FILE="${BILLING_MONITOR_API_TARGET_FILE:-deploy/nginx/runtime/api-target.inc}"
# 存在多少分钟算「部署没做完」。⚠️ 部署最坏约 27 分钟（§5 时间上限，SSH 上限 21 分钟），
# 30 分钟还在就不是部署在跑。调高它只会让告警来得更晚。
API_TARGET_MAX_MINUTES_DEFAULT=30
API_TARGET_MAX_MINUTES="${BILLING_MONITOR_API_TARGET_MAX_MINUTES:-$API_TARGET_MAX_MINUTES_DEFAULT}"

# 日志写入速度的告警线 = 每容器的轮转容量 ÷ 这个小时数（AIH-TASK-252）。
#
# ⚠️ **判据是「轮转容量撑多久」，不是「比平时多几倍」**（#829 审查）：平时的量只能从外送归档采样，
# 而归档本身就被轮转封顶 —— 刷屏那天采到的「平时」也是被截断的，突增时反而漏报。
# 危害本身就是「历史在外送之前被顶掉」，所以直接问：照这个速度，轮转容量撑得过外送周期吗？
#
# ⚠️ 60 小时的来历：外送每 24 小时一次（03:47，deploy/log_ship.sh），logs 检查宽限 2 小时，
# 合计 26 小时；再乘 2 是因为 json-file 在盘上给每一行包一层 JSON 加时间字段，
# 而 `compose logs` 读出的是纯文本，字节数明显小于盘上占用 —— 不乘的话告警线偏松一倍。
# (24 + 2) × 2 = 52，取 60 再留一点余量。调小它只会把告警线**抬高**（线 = 容量 ÷ 小时数）。
LOG_RATE_HORIZON_HOURS_DEFAULT=60
LOG_RATE_HORIZON_HOURS="${BILLING_MONITOR_LOG_RATE_HORIZON_HOURS:-$LOG_RATE_HORIZON_HOURS_DEFAULT}"
# 轮转配置的缺省值。⚠️ 必须与 docker-compose.yml 里 x-logging 的 `${BILLING_LOG_MAX_SIZE:-10m}`、
# `${BILLING_LOG_MAX_FILES:-3}` 一致 —— 不一致时算出来的容量不是盘上真实的那一份。
LOG_MAX_SIZE_DEFAULT=10m
LOG_MAX_FILES_DEFAULT=3

# 发现问题后隔多久复核一次。⚠️ 不复核的话，**一次正常部署就会误报**：deploy.sh
# 换版本时容器会有半分钟左右不是 healthy，而那段时间照样可能撞上这个 cron。
# 复核只在已经发现问题时才付出等待。
RECHECK_SECONDS="${BILLING_MONITOR_RECHECK_SECONDS:-45}"

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }

# ⚠️ 与 backup.sh / binlog_ship.sh 同一条：字面解析 `.env`，**不 source**。
# source 会执行里面的东西，而那个文件里有密码。
env_value() {
    [ -f "$ENV_FILE" ] || return 0
    sed -n "s/^${1}=//p" "$ENV_FILE" | head -1
}

# 栈的 nginx 默认只绑 127.0.0.1（docker-compose.yml 里那段注释解释了为什么），
# 而 `/readyz` 只放行回环与私有网段 —— 宿主机自己是唯一探得到它的地方。
READYZ_PORT="$(env_value BILLING_HTTP_PORT)"
READYZ_URL="${BILLING_MONITOR_READYZ_URL:-http://127.0.0.1:${READYZ_PORT:-8080}/readyz}"
# 内部告警接口与 `/readyz` 同一个入口、同一份 nginx 名单（deploy/nginx/billing.conf）。
ALERTS_URL="${BILLING_MONITOR_ALERTS_URL:-http://127.0.0.1:${READYZ_PORT:-8080}/internal/alerts}"
# AI 就绪（AIH-TASK-069 的 `/healthz/ai`）：同一个入口，nginx 同样只放行回环与私有网段。
AI_READY_URL="${BILLING_MONITOR_AI_READY_URL:-http://127.0.0.1:${READYZ_PORT:-8080}/healthz/ai}"

# ⚠️ cron 那一行把输出整个以 info 级别送进 syslog。异常必须**另外**以 err 级别写一条，
# 否则它和每 5 分钟一次的「all clear」混在一起，日志侧的告警规则无从区分。
alarm() {
    log "ALERT: $*"
    if command -v logger >/dev/null 2>&1; then
        logger -p user.err -t billing-monitor -- "$*" || true
    fi
}

# 心跳。⚠️ `-m 10`：ping 卡住会让整轮巡检拖过下一个 cron 周期。
# ping 失败只记一行、不改变巡检结论 —— 监控服务抖动不该变成「生产有问题」。
heartbeat() {
    local url_name="$1" suffix="$2" body="$3" url
    url="$(env_value "$url_name")"
    if [ -z "$url" ]; then
        [ "$suffix" = "/fail" ] && log "no ${url_name} configured: nobody will be told about this"
        return 0
    fi
    curl -fsS -m 10 --retry 2 -o /dev/null --data-raw "$body" "${url}${suffix}" \
        || log "heartbeat ping failed (${url_name}${suffix}); the monitor will treat this run as missing"
}

# --- 三个维度的检查 ----------------------------------------------------------
#
# 每个 check_* 把问题逐行写到 stdout（空 = 全绿），行首是分级。**不在里面 ping** ——
# 发现与通知分开，复核时才能把同一个检查原样再跑一遍。

check_services() {
    local svc line state health sev
    for svc in $SERVICES_P1 $SERVICES_P2; do
        case " $SERVICES_P1 " in
            *" $svc "*) sev=P1 ;;
            *) sev=P2 ;;
        esac
        line="$($COMPOSE ps --format '{{.Service}} {{.State}} {{.Health}}' "$svc" 2>/dev/null | head -1 || true)"
        if [ -z "$line" ]; then
            # ⚠️ `ps` 不带 -a 时列不出已停止的容器，所以「查不到」= 停了或根本没建，
            # 这是最严重的一种，不是「查询失败」。
            echo "$sev $svc is not running"
            continue
        fi
        state="$(echo "$line" | awk '{print $2}')"
        health="$(echo "$line" | awk '{print $3}')"
        if [ "$state" != "running" ]; then
            echo "$sev $svc state=$state"
        elif [ "$health" != "healthy" ]; then
            # ⚠️ 只认 healthy 一种通过：health 字段空了同样要报出来（compose 里八个
            # 服务**都**配了 healthcheck，空的意思是有人把它删了）。
            echo "$sev $svc health=${health:-none}"
        fi
    done
    # 队列积压并在这个维度里（免费档已用满，见文件头）；复核时随 check_services 一起重跑。
    check_celery_queue
    # 部署残留的临时文件同样并在这里（AIH-TASK-293，见文件头）。
    check_api_target
}

check_api_target() {
    local limit="$API_TARGET_MAX_MINUTES" file="$API_TARGET_FILE" mtime now age content target
    # ⚠️ 只收 1 至 5 位、不以 0 开头的正整数：`030` 在 bash 算术里是八进制，位数防的是算术溢出。
    if ! [[ "$limit" =~ ^[1-9][0-9]{0,4}$ ]]; then
        log "BILLING_MONITOR_API_TARGET_MAX_MINUTES is not a positive integer of at most 5 digits; using ${API_TARGET_MAX_MINUTES_DEFAULT}" >&2
        limit="$API_TARGET_MAX_MINUTES_DEFAULT"
    fi
    # 没有文件就是两个都接，这是正常状态。
    [ -e "$file" ] || return 0
    # ⚠️ 时间读不到或在未来时**不报警**：算不出存在多久，报出来的分钟数是假的。走 stderr。
    mtime="$(date -r "$file" +%s 2>/dev/null || true)"
    now="$(date +%s)"
    case "$mtime" in
        '' | *[!0-9]*)
            log "the modification time of $file is unavailable; skipping the api target check" >&2
            return 0
            ;;
    esac
    if [ "$mtime" -gt "$now" ]; then
        log "the modification time of $file is in the future; skipping the api target check" >&2
        return 0
    fi
    # ⚠️ 按秒比较，写出来的是整分钟（向下取整）：30 分 30 秒已经超过 30 分钟，写作 30 min。
    age=$((now - mtime))
    [ "$age" -gt $((limit * 60)) ] || return 0
    # 内容只认 edge.sh 写出的两种常量（命令替换去掉了结尾换行）；认不出照样报。
    # `$(<)` 是内建的读法，读失败按认不出。
    { content="$(< "$file")"; } 2>/dev/null || content=""
    case "$content" in
        $'set $billing_api http://api:8000;\nset $billing_target api;') target=api ;;
        $'set $billing_api http://api-b:8000;\nset $billing_target api-b;') target=api-b ;;
        *) target=unrecognized ;;
    esac
    echo "P2 deploy did not finish: $file has existed for $((age / 60)) min (limit ${limit} min);" \
        "the file pins traffic to: ${target} (as written in the file; what nginx answers on /nginx-target is what counts);" \
        "see docs/runbook.md section 部署中断或只剩一个接口"
}

check_celery_queue() {
    local warn="$CELERY_QUEUE_WARN" len
    case "$warn" in
        '' | *[!0-9]*)
            log "BILLING_MONITOR_CELERY_QUEUE_WARN is not a non-negative integer; using ${CELERY_QUEUE_WARN_DEFAULT}" >&2
            warn="$CELERY_QUEUE_WARN_DEFAULT"
            ;;
    esac
    # ⚠️ `timeout 10`：redis 卡住时 redis-cli 会一直等，整轮巡检就拖过下一个 cron 周期。
    # ⚠️ `|| true` 写在命令替换里面，理由同 check_binlog（`set -e`）。
    len="$(timeout 10 $COMPOSE exec -T redis redis-cli -n "$CELERY_REDIS_DB" LLEN "$CELERY_QUEUE" 2>/dev/null || true)"
    # 去首尾空白（含 exec 带出来的 \r）；中间的空白不去，多行输出照样算「不是整数」。
    len="${len#"${len%%[![:space:]]*}"}"
    len="${len%"${len##*[![:space:]]}"}"
    case "$len" in
        '' | *[!0-9]*)
            # ⚠️ 量不到**不报警**，与 check_binlog 同一条理由：redis 停了已由上面的容器检查报出，
            # 在这里再报一次只是双响。走 stderr：本函数的 stdout 就是问题清单。
            log "celery queue length unavailable; skipping the queue check" >&2
            return 0
            ;;
    esac
    if [ "$len" -ge "$warn" ]; then
        echo "P2 celery queue backlog ${len} (warn ${warn})"
    fi
}

check_readyz() {
    local body redis response code ai_2xx=no
    if ! body="$(curl -fsS -m 10 "$READYZ_URL" 2>/dev/null)"; then
        # `/readyz` 在数据库不通时返回 503，`curl -f` 会失败；API 整个挂了也走这里。
        echo "P1 readyz is not answering 2xx ($READYZ_URL)"
    else
        case "$body" in
            *'"status":"ok"'*) ;;
            *)
                # ⚠️ 告警名是**稳定契约**：runbook 与 Telegram 里按它认这个故障。
                redis="$(printf '%s' "$body" | grep -o '"redis"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 || true)"
                echo "P2 billing_readiness_degraded_redis: ${redis:-redis status unknown}"
                ;;
        esac
    fi

    # AI 就绪（AIH-TASK-075）：key 文件或 AI 专用库坏了，`/readyz` 照样是绿的。
    # Healthchecks 免费档已用满，所以并进 readyz 维度，不单开一个检查。
    # ⚠️ 状态码与正文**都要看**：入口的前端兜底对未知路径也回 200 的 SPA HTML。
    # 不用 `-f`，状态码由 `-w` 追加在正文后面的最后一行；连不上时 curl 写的是 000。
    response="$(curl -sS -m 10 -w '\n%{http_code}' "$AI_READY_URL" 2>/dev/null || true)"
    code="${response##*$'\n'}"
    body="${response%$'\n'*}"
    case "$code" in 2[0-9][0-9]) ai_2xx=yes ;; esac
    if [ "$ai_2xx" = yes ]; then
        case "$body" in *'"status":"ok"'*) return 0 ;; esac
    fi
    # ⚠️ 告警名是**稳定契约**：runbook 与 Telegram 里按它认这个故障。
    # ⚠️ 不回显响应正文：它可能是整页 HTML，也可能带着内部报错。
    echo "P1 billing_ai_readiness_failed: $AI_READY_URL (2xx: $ai_2xx)"
}

check_binlog() {
    local kb mb
    # ⚠️ 只能进容器量：binlog 在命名卷里，宿主机上要 root 才读得到。
    # ⚠️ `|| true` **必须写在命令替换里面**。本脚本开着 `set -e`：`kb="$(失败的命令)"`
    # 会让函数当场中止，下面那一支「量不到就跳过」根本到不了 —— 本地演练时真踩到了。
    kb="$($COMPOSE exec -T mysql sh -c 'du -ck /var/lib/mysql/binlog.* 2>/dev/null | tail -1' 2>/dev/null | head -1 | tr -cd '0-9' || true)"
    if [ -z "$kb" ]; then
        # ⚠️ 量不到**不报警**：mysql 没起来是服务维度的事，在这里再报一次只会制造双响，
        # 而两条告警指向同一个原因时，人第一反应是「又抽风了」。
        # ⚠️ 这一行走 stderr：本函数的 **stdout 就是问题清单**，往里写一行普通日志
        # 等于凭空造出一条告警。cron 那行有 2>&1，照样进 syslog。
        log "binlog size unavailable (is mysql up?); skipping the budget check" >&2
        return 0
    fi
    mb=$((kb / 1024))
    [ "$mb" -lt "$BINLOG_BUDGET_MB" ] || echo "P2 binlog at ${mb} MB (budget ${BINLOG_BUDGET_MB} MB)"
}

# 对外域名的主机名：取 BILLING_FRONTEND_BASE_URL，只认 https，去掉协议头、路径与端口。
# 不是 https 或为空时输出为空 = 证书检查跳过。⚠️ check_tls 与 disk_ok_summary 共用这一个，
# 「跳不跳过」只在这里判断一次。
tls_host() {
    local url host
    url="$(env_value BILLING_FRONTEND_BASE_URL)"
    case "$url" in
        https://*) ;;
        *) return 0 ;;
    esac
    host="${url#https://}"
    host="${host%%/*}"
    host="${host%%\?*}"
    host="${host%%#*}"
    host="${host%%:*}"
    printf '%s' "$host"
}

# 主机时钟的 NTP 同步状态（yes / no …）。命令不存在或输出为空时输出为空 = 时钟检查跳过。
# ⚠️ 与 tls_host 同理：check_clock 与 disk_ok_summary 共用这一个。
ntp_status() {
    timedatectl show -p NTPSynchronized --value 2>/dev/null | head -1 | tr -d '[:space:]' || true
}

check_tls() {
    local host not_after end now days
    host="$(tls_host)"
    if [ -z "$host" ]; then
        # ⚠️ 日志与问题行都**不带主机名**：它们进 syslog 与 Telegram。
        log "no https BILLING_FRONTEND_BASE_URL configured: skipping the certificate check" >&2
        return 0
    fi
    # ⚠️ `timeout 15`：对端不应答时 s_client 会一直挂着，整轮巡检就拖过下一个 cron 周期。
    # 标准输入接 /dev/null，否则 s_client 握手完会等着读命令。
    not_after="$(timeout 15 openssl s_client -connect "${host}:443" -servername "$host" </dev/null 2>/dev/null \
        | openssl x509 -noout -enddate 2>/dev/null | sed -n 's/^notAfter=//p' | head -1 || true)"
    # ⚠️ 空值必须先拦下：`date -d ""` 不报错，给的是今天零点。
    end=""
    [ -z "$not_after" ] || end="$(date -d "$not_after" +%s 2>/dev/null || true)"
    case "$end" in
        '' | *[!0-9]*)
            echo "P2 tls certificate could not be read"
            return 0
            ;;
    esac
    now="$(date +%s)"
    # ⚠️ 按秒比较，不按天数：整数除法向零截断，过期不到一天时天数是 0，看起来像「还剩 0 天」。
    if [ "$end" -le "$now" ]; then
        echo "P1 tls certificate has expired"
        return 0
    fi
    days=$(((end - now) / 86400))
    if [ "$days" -lt "$TLS_CRIT_DAYS" ]; then
        echo "P1 tls certificate expires in ${days} days (crit ${TLS_CRIT_DAYS})"
    elif [ "$days" -lt "$TLS_WARN_DAYS" ]; then
        echo "P2 tls certificate expires in ${days} days (warn ${TLS_WARN_DAYS})"
    fi
}

check_clock() {
    local synced
    synced="$(ntp_status)"
    if [ -z "$synced" ]; then
        # ⚠️ 量不到**不报警**，与 check_binlog 同一条理由：报一条「不知道」只会训练人忽略告警。
        log "clock sync status unavailable; skipping the clock check" >&2
        return 0
    fi
    [ "$synced" = yes ] || echo "P2 host clock is not NTP-synchronized"
}

# 每个容器的 json-file 轮转容量（字节）= 单文件大小 × 文件数，取自 `.env` 的 BILLING_LOG_MAX_SIZE /
# BILLING_LOG_MAX_FILES（缺省同 docker-compose.yml）。大小是十进制整数加可选的 k / m / g
# （不分大小写，按 1024 进位，无后缀即字节），文件数是正整数。任一个不合规时 stderr 记一行、
# 那一个按缺省值算 —— 宁可按 compose 的缺省值估，也不让这一项停掉。
log_rotation_bytes() {
    local size files per_file
    size="$(env_value BILLING_LOG_MAX_SIZE)"
    files="$(env_value BILLING_LOG_MAX_FILES)"
    # 第一轮试配置值，不合规时记一行、第二轮用缺省值。⚠️ 位数与单文件 1 TiB 的上限
    # 防的是算术溢出：溢出之后的容量可能是负数，告警线跟着乱掉。
    for size in "${size:-$LOG_MAX_SIZE_DEFAULT}" "$LOG_MAX_SIZE_DEFAULT"; do
        per_file=0
        if [[ "$size" =~ ^([0-9]{1,9})([kKmMgG]?)$ ]]; then
            per_file=$((10#${BASH_REMATCH[1]}))
            case "${BASH_REMATCH[2]}" in
                [kK]) per_file=$((per_file * 1024)) ;;
                [mM]) per_file=$((per_file * 1048576)) ;;
                [gG]) per_file=$((per_file * 1073741824)) ;;
            esac
        fi
        if [ "$per_file" -gt 0 ] && [ "$per_file" -le 1099511627776 ]; then
            break
        fi
        log "BILLING_LOG_MAX_SIZE is not a size (digits with an optional k/m/g); using ${LOG_MAX_SIZE_DEFAULT}" >&2
    done
    files="${files:-$LOG_MAX_FILES_DEFAULT}"
    if ! [[ "$files" =~ ^[0-9]{1,4}$ ]] || [ "$((10#$files))" -eq 0 ]; then
        log "BILLING_LOG_MAX_FILES is not a positive integer; using ${LOG_MAX_FILES_DEFAULT}" >&2
        files="$LOG_MAX_FILES_DEFAULT"
    fi
    printf '%s\n' "$((per_file * 10#$files))"
}

check_log_rate() {
    local hours="$LOG_RATE_HORIZON_HOURS" capacity warn svc result bytes status
    if ! [[ "$hours" =~ ^[0-9]{1,6}$ ]] || [ "$((10#$hours))" -eq 0 ]; then
        log "BILLING_MONITOR_LOG_RATE_HORIZON_HOURS is not a positive integer; using ${LOG_RATE_HORIZON_HOURS_DEFAULT}" >&2
        hours="$LOG_RATE_HORIZON_HOURS_DEFAULT"
    fi
    hours=$((10#$hours))
    capacity="$(log_rotation_bytes)"
    warn=$((capacity / hours))
    # 容量小于小时数时整除得 0，那样每个服务都「超线」。
    [ "$warn" -ge 1 ] || warn=1
    for svc in $SERVICES_P1 $SERVICES_P2; do
        # ⚠️ `head -c <告警线 + 1>`：只要知道「到没到线」，读满就停。刷屏的服务一小时能写几十 MB，
        # 不截断的话巡检自己要把它整个读一遍，每 5 分钟一次、八个服务。
        # ⚠️ `timeout 10`：docker 卡住时 compose logs 会一直等，整轮巡检就拖过下一个 cron 周期。
        # 命令替换输出两行：读到的字节数、compose（经 timeout）的退出码。
        result="$({
            timeout 10 $COMPOSE logs --no-color --no-log-prefix --since 1h "$svc" 2>/dev/null | head -c "$((warn + 1))" | wc -c
            echo "${PIPESTATUS[0]}"
        } || true)"
        bytes="${result%%$'\n'*}"
        bytes="${bytes//[![:digit:]]/}"
        status="${result##*$'\n'}"
        status="${status//[![:digit:]]/}"
        # ⚠️ 失败、超时、输出为空都按 0、不报：容器停了由 services 维度报，与 check_clock 同一条理由
        # （量不到不报警）。例外是读满了 warn + 1：那时是 head 先退出，compose 的非零退出码来自
        # 断掉的管道（SIGPIPE），不是失败 —— 把它也当成失败，刷屏得最凶的时候反而不报。
        if [ -z "$bytes" ] || { [ "$status" != 0 ] && [ "$bytes" -le "$warn" ]; }; then
            bytes=0
        fi
        if [ "$bytes" -ge "$warn" ]; then
            echo "P2 log rate ${svc} >= ${warn} B in the last hour (rotation ${capacity} B per container would not last ${hours}h)"
        fi
    done
}

check_disk() {
    local target line device used mount seen=""
    # ⚠️ 用 `df -P` 而不是 `df`：长设备名会让默认输出换行，字段就错位了。
    # 两个路径：根文件系统（容器日志、镜像、MySQL 数据都在这），以及部署目录
    # （binlog 与备份的落地处）。生产上这两个是同一个文件系统 —— 按**设备**去重，
    # 而不是按百分比：两块盘恰好同一个水位时，按百分比去重会漏掉一整块。
    for target in / "$PWD"; do
        line="$(df -P "$target" 2>/dev/null | awk 'NR==2 {gsub(/%/, "", $5); print $1, $5, $6}')"
        [ -n "$line" ] || continue
        device="$(echo "$line" | awk '{print $1}')"
        used="$(echo "$line" | awk '{print $2}')"
        mount="$(echo "$line" | awk '{print $3}')"
        case " $seen " in *" $device "*) continue ;; esac
        seen="$seen $device"
        if [ "$used" -ge "$DISK_CRIT_PERCENT" ]; then
            echo "P1 disk ${mount} at ${used}% (crit ${DISK_CRIT_PERCENT}%)"
        elif [ "$used" -ge "$DISK_WARN_PERCENT" ]; then
            echo "P2 disk ${mount} at ${used}% (warn ${DISK_WARN_PERCENT}%)"
        fi
    done
    # binlog 的预算并进**同一个维度**：都是「磁盘要出事」这一件事，
    # 合在一起才不会让人收到两条指向同一个原因的通知。
    check_binlog
    # TLS 证书与主机时钟也并在这里：都是宿主机层面的事，而免费档 20 个检查已经用满。
    # disk 很少变红，被遮住的概率最低；代价是 disk 已红时这两项出事不再单独通知（见文件头）。
    check_tls
    check_clock
    # 日志写入过快同样并在这里（AIH-TASK-252）：撑爆磁盘、被轮转顶掉都是宿主机层面的事，
    # 免费档已用满（2026-10-17 Kelvin 定，见文件头）。
    check_log_rate
}

# disk 维度的 OK 摘要：按这一轮实际执行了什么拼接。⚠️ 不能让 check_disk 设变量来告诉这里 ——
# 它跑在命令替换的子 shell 里。跳没跳过用 check_tls / check_clock 同一组辅助函数判断。
disk_ok_summary() {
    local summary
    summary="disk below ${DISK_WARN_PERCENT}% ($(df -P / 2>/dev/null | awk 'NR==2 {print $5}' || true))"
    if [ -n "$(tls_host)" ]; then
        summary="$summary + tls"
    else
        summary="$summary + tls skipped"
    fi
    if [ -n "$(ntp_status)" ]; then
        summary="$summary + clock"
    else
        summary="$summary + clock skipped"
    fi
    printf '%s' "$summary"
}

# 应用报的告警维度（设计闸门 #183 v3 §2「两个告警维度」）。与上面三个不同，这里的
# stdout 是接口的**原始行**（`<维度> <OK|P1|P2> <摘要>`，全绿时也有），由 publish_alerts
# 逐行各推一个检查；接口不通时 stdout 为空 = **不推**这些维度。日志一律走 stderr。
check_alerts() {
    local token_file token="" body line
    local pattern='^[a-z0-9_]+ (OK|P1|P2)( |$)'
    # ⚠️ `.env` 里只有令牌文件的**宿主机路径**，令牌本身不进 `.env`（设计 §6）。
    token_file="$(env_value BILLING_MONITOR_TOKEN_HOST_FILE)"
    if [ -z "$token_file" ]; then
        log "no BILLING_MONITOR_TOKEN_HOST_FILE configured: not reporting the alert dimensions" >&2
        return 0
    fi
    # ⚠️ 用内建的 `read` 读，不用 `cat`：令牌从头到尾不进任何外部命令的参数。
    { IFS= read -r token < "$token_file"; } 2>/dev/null || true
    # 去首尾空白（与应用侧的 strip() 一致）。
    token="${token#"${token%%[![:space:]]*}"}"
    token="${token%"${token##*[![:space:]]}"}"
    if [ -z "$token" ]; then
        log "the monitor token file is unreadable or empty: not reporting the alert dimensions" >&2
        return 0
    fi
    # ⚠️ **令牌不进 curl 的 argv**：`-H "Authorization: Bearer $(cat …)"` 会把它展开进命令行，
    # 同机任何用户 `ps` 都看得到（设计 v3 修的就是这一条）。`printf` 是 bash 内建，
    # 把 header 那一行写进 curl 的标准输入，`--config -` 从标准输入读。
    # `-f`：401 / 404 / 503 都算接口不通。
    if ! body="$(printf 'header = "Authorization: Bearer %s"\n' "$token" | curl -fsS -m 10 --config - "$ALERTS_URL" 2>/dev/null)"; then
        # ⚠️ 不推：readyz 维度已经报了同一个原因（API 挂了），这里再推 /fail 就是双响；
        # 令牌配错导致的 404 / 401 也走这里 —— Healthchecks 宽限期到了会报「未上报」，不会静默。
        log "alerts endpoint is not answering 200 ($ALERTS_URL): not reporting the alert dimensions" >&2
        return 0
    fi
    printf '%s\n' "$body" | while IFS= read -r line; do
        [ -n "$line" ] || continue
        # 只认 `<小写维度> <OK|P1|P2> …`：维度名要拼进 `.env` 的键名，不能带别的字符。
        if [[ "$line" =~ $pattern ]]; then
            printf '%s\n' "$line"
        else
            log "ignoring a malformed alert line" >&2
        fi
    done
}

# 只挑出不是 OK 的行 —— 用来决定要不要复核。
alerts_problems() {
    printf '%s\n' "$1" | awk '$2 != "OK" && NF > 0'
}

# 告警维度的复核结论：第一眼 OK 的维度保留第一眼，其余的取第二眼（$1 第一眼，$2 第二眼）。
# 第一眼没读到的维度（接口不通）也取第二眼，不白白错过一轮。
merge_alerts() {
    printf '%s\n--\n%s\n' "$1" "$2" | awk '
        $0 == "--" { second = 1; next }
        NF == 0 { next }
        !second { if ($2 == "OK") { ok[$1] = 1; print } next }
        !($1 in ok)'
}

# --- 巡检一轮 ----------------------------------------------------------------

SERVICES_OUT="$(check_services || true)"
READYZ_OUT="$(check_readyz || true)"
DISK_OUT="$(check_disk || true)"
ALERTS_OUT="$(check_alerts || true)"

# ⚠️ 复核一并覆盖告警维度：不是 OK 的维度同样先复核再叫人，用第二眼的结论去 ping。
#
# ⚠️ **只重跑第一眼就红的维度，第一眼绿的保留绿。**四个检查全部重跑、拿第二眼当结论的话，
# 第二眼才冒出来的问题没有人复核过：2026-12-18 fx_stale 长期红着，每一轮都会走到这里，
# 那一次第二眼落在部署换容器的几秒里，services 与 readyz 只红了一眼就发了 DOWN。
# 代价：两眼之间才开始的真故障，晚一轮（5 分钟）才报。
if [ -n "${SERVICES_OUT}${READYZ_OUT}${DISK_OUT}$(alerts_problems "$ALERTS_OUT")" ] && [ "$RECHECK_SECONDS" -gt 0 ]; then
    log "problems found; re-checking in ${RECHECK_SECONDS}s (a deploy in flight looks exactly like this)"
    sleep "$RECHECK_SECONDS"
    [ -z "$SERVICES_OUT" ] || SERVICES_OUT="$(check_services || true)"
    [ -z "$READYZ_OUT" ] || READYZ_OUT="$(check_readyz || true)"
    [ -z "$DISK_OUT" ] || DISK_OUT="$(check_disk || true)"
    ALERTS_OUT="$(merge_alerts "$ALERTS_OUT" "$(check_alerts || true)")"
fi

FAILED=0
publish() {
    local url_name="$1" dimension="$2" problems="$3" ok_summary="$4"
    if [ -n "$problems" ]; then
        FAILED=1
        alarm "$(printf '%s' "$problems" | tr '\n' ';')"
        heartbeat "$url_name" /fail "$problems"
    else
        log "$dimension: $ok_summary"
        heartbeat "$url_name" "" "$ok_summary"
    fi
}

publish BILLING_HEALTHCHECK_SERVICES_URL services "$SERVICES_OUT" \
    "all containers healthy ($(echo "$SERVICES_P1 $SERVICES_P2" | wc -w) services)"
publish BILLING_HEALTHCHECK_READYZ_URL readyz "$READYZ_OUT" "readyz ok (database + redis + ai)"
publish BILLING_HEALTHCHECK_DISK_URL disk "$DISK_OUT" "$(disk_ok_summary)"

# 告警维度：**每行一个维度、每个维度一个检查**，地址是 `BILLING_HEALTHCHECK_ALERT_<维度大写>_URL`
# （fx_fetch → BILLING_HEALTHCHECK_ALERT_FX_FETCH_URL）。⚠️ 按行通用处理，不写死维度名：
# 以后的维度只要应用注册、`.env` 加地址，这个脚本不用改（设计 §2「对下游任务的契约」）。
publish_alerts() {
    local line dimension rest level summary url_name
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        dimension="${line%% *}"
        rest="${line#* }"
        level="${rest%% *}"
        summary="${rest#"$level"}"
        summary="${summary# }"
        url_name="BILLING_HEALTHCHECK_ALERT_$(printf '%s' "$dimension" | tr '[:lower:]' '[:upper:]')_URL"
        if [ -z "$(env_value "$url_name")" ]; then
            # 沿用 heartbeat 的做法：缺地址只记日志，结论照常进 syslog。
            log "no ${url_name} configured: the ${dimension} dimension is not reported"
        fi
        if [ "$level" = "OK" ]; then
            publish "$url_name" "$dimension" "" "${summary:-ok}"
        else
            publish "$url_name" "$dimension" "${level} ${dimension}: ${summary}" ""
        fi
    done <<EOF
$ALERTS_OUT
EOF
}
publish_alerts

exit "$FAILED"
