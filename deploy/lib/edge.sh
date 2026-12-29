# shellcheck shell=bash
#
# 部署时指定边缘 nginx 把流量派给哪个接口（docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.2 后半
# 「部署时用一个临时文件」与「reload 必须确认生效」、§2.5「nginx 配置改了但不能 reload」、§5 reload
# 各行；AIH-TASK-289）。
#
# ⚠️ 本文件**只定义函数**，被 source 时什么都不做；不调用 exit，失败时打印原因并返回非零。
# 沿用 deploy.sh 的 `$COMPOSE` 与 `log`（调用方先定义 log）。nginx 容器里的命令都经
# `$COMPOSE exec -T billing_nginx`；容器状态、编号与网络经 `docker ps`、`docker inspect` 只读地查，
# 按 compose 的项目与服务标签找（同 infra.sh）。
#
# 临时文件 deploy/nginx/runtime/api-target.inc（相对当前目录，即 deploy.sh 运行的部署目录）只有两种
# 内容，都是 _edge_content 里的常量，不拼接任何外部输入（§6）：
#     api     set $billing_api http://api:8000;    与  set $billing_target api;
#     api-b   set $billing_api http://api-b:8000;  与  set $billing_target api-b;
# 两个都接（both）就是没有这个文件。先写同目录的 api-target.inc.tmp 再改名；nginx 只 include
# runtime/*.inc，临时名与备份名 api-target.inc.orig 都不会被它读到。
#
# 流量现在指向谁，以在 nginx 容器内经回环地址读 http://127.0.0.1/nginx-target 的回答为准，不以磁盘上
# 的文件为准。回答不是 both、api、api-b 之一（exec 失败；旧配置没有它，由前端回了一页 HTML）都算
# 读不到：判当前指向时按两个都接处理，确认生效时按没生效处理。
#
# 读的环境变量（都在调用时读）：
#     COMPOSE                       compose 命令，默认 `docker compose`
#     BILLING_ALLOW_OUTAGE          只有 `1` 算手动放行（只有 edge_update_config 读），默认空
#     HEALTH_TIMEOUT_SECONDS        重建 billing_nginx 后等健康的上限（秒），即 deploy.sh 的同名变量；
#                                   没设时取 BILLING_HEALTH_TIMEOUT_SECONDS，再没有就 180
#     BILLING_EDGE_CONFIRM_SECONDS  确认 reload 生效、确认退回、确认指向各自的上限（秒），默认 10
#     BILLING_EDGE_DRAIN_SECONDS    等 reload 之前的工作进程全部退出的上限（秒），默认 85
#     BILLING_EDGE_POLL_SECONDS     各种等待里两次查询的间隔（秒，可带小数），默认 0.5
#
# 经全局变量交接（edge_set_target、edge_update_config 写，edge_wait_old_workers 读，等完清空）：
#     EDGE_DRAIN_PIDS       最近一次确认生效的 reload 之前就存在的全部工作进程 PID，空格分隔；
#                           含更早的 reload 留下、正在退出的（它们可能仍指向要换的接口，§2.3 第 2 步）
#     EDGE_DRAIN_CONTAINER  这些进程所在的 billing_nginx 容器编号
#
# 函数：
#
#   edge_set_target <api|api-b|both> [keep]
#       唯一的切流量函数，脚本里所有 reload 都经它（§2.2）。指向已经对时也照样 reload。
#       billing_nginx 没在运行（停着、不存在、暂停、反复重启）：只写文件，不跑 nginx -t 与 reload，
#       返回 0；调用方拉起 nginx 后用 edge_confirm_target 确认。
#       在运行：先读 /nginx-target 与全部工作进程，写文件，`nginx -t` 不过就恢复原内容（原样，含残留）；
#       通过就 reload，再在上限内同时看到：记下的工作进程都已退出或在 shutting down 且有新的工作进程，
#       /nginx-target 回答要的值。没看到就按 reload 之前 /nginx-target 的回答写文件（读不到按 both），
#       再 reload，上限内回答是原来的值（原来读不到的：仍读不到或 both）就算退回成功。
#       keep 是退不回去时文件留成的那个：当时选定接流量、通过过检查的接口（取消固定时是原来固定的
#       那个）。默认等于第一个参数。
#       返回 0  确认生效（nginx 没在运行时：文件已写好）；EDGE_DRAIN_PIDS 记下 reload 之前的工作进程
#       返回 1  reload 没确认生效，指向已退回 reload 之前的回答。没有容器被重建
#       返回 2  指向不明：退也退不回去。文件留成 keep，不再 reload；调用方停手、不动接口、不回滚
#       返回 3  没有 reload：nginx -t 不过（文件已恢复原内容）；或参数不对、查不了容器、列不出
#               工作进程、写不了文件，什么都没动
#
#   edge_write_target <api|api-b|both>
#       只写文件，不 reload。只在马上要拉起或重建 billing_nginx 时用，之后用 edge_confirm_target 确认。
#       清空 EDGE_DRAIN_PIDS：旧容器连同它的工作进程都会消失。
#       返回 0  已写好；返回 1  写不了或参数不对
#
#   edge_confirm_target <api|api-b|both>
#       只读：上限内 /nginx-target 回答要的值。用于拉起或重建 nginx 之后。
#       返回 0  回答是要的值；返回 1  其他一切（含读不到、参数不对）
#
#   edge_current_target
#       只读：输出 /nginx-target 的回答（both、api、api-b）；读不到时输出 both（原因写到 stderr）。
#       返回 0
#
#   edge_wait_old_workers
#       §2.3 第 2 步：等 EDGE_DRAIN_PIDS 全部退出（shutting down 的还没退出）。容器编号变了或不在
#       运行，就算都退出了。到上限仍有没退出的，记一条警告继续。只读，等完清空两个全局变量。
#       返回 0  总是（没有记下的进程时立即返回）
#
#   edge_check_alias
#       取消固定前的核对：在 nginx 容器里解析 billing_api，必须恰好是 api 与 api-b 在它们与
#       billing_nginx 共有的那一个网络上的两个地址。只读。
#       返回 0  恰好是这两个；返回 1  其他一切（三个容器有一个没在运行、共有的网络不是恰好一个、
#               解析不出、一个、三个、不对的地址），调用方保留固定指向
#
#   edge_unpin <api|api-b>
#       取消固定：edge_check_alias 通过才 `edge_set_target both <当前固定的那个>`。
#       返回 0  两个都接；返回 1  别名不对，保留固定（或 edge_set_target 已退回）；
#       返回 2、3  同 edge_set_target
#
#   edge_update_config <api|api-b|both>
#       §2.4 第 5 步 reload 新配置并确认生效，没生效时按 §2.5 处理。先 edge_set_target。
#       返回 1 或 2 且 BILLING_ALLOW_OUTAGE 不是 1：原样返回，提示手动触发 Deploy，不重建任何东西。
#       是 1（包括指向不明）：先把文件重新写成要的指向，再
#       `up -d --no-build --no-deps --force-recreate billing_nginx`，在 HEALTH_TIMEOUT_SECONDS 内等到
#       容器编号变了且健康，再确认 /nginx-target。⚠️ 不比较 PID：新容器的 PID 会和旧的重复。
#       返回 0  生效（reload 或重建后）
#       返回 1  reload 没生效、没放行，指向已退回
#       返回 2  指向不明：没放行时退不回去；或放行后重建失败、编号没变、不健康、回答不对
#       返回 3  没有 reload（同 edge_set_target 的 3），不重建

_edge_compose() {
    printf '%s\n' "${COMPOSE:-docker compose}"
}

_edge_allowed() {
    [ "${BILLING_ALLOW_OUTAGE:-}" = "1" ]
}

_edge_file() {
    printf '%s\n' "deploy/nginx/runtime/api-target.inc"
}

_edge_is_target() {
    case "${1:-}" in
        both|api|api-b) return 0 ;;
    esac
    return 1
}

# 临时文件的两种内容。⚠️ 只有这两种（§6）。
# shellcheck disable=SC2016
_edge_content() {
    case "$1" in
        api) printf '%s\n' 'set $billing_api http://api:8000;' 'set $billing_target api;' ;;
        api-b) printf '%s\n' 'set $billing_api http://api-b:8000;' 'set $billing_target api-b;' ;;
        *) return 1 ;;
    esac
}

# 输出整数秒：第一个参数不是非负整数时取第二个。
_edge_seconds() {
    local value="$1"
    case "$value" in ''|*[!0-9]*) value="$2" ;; esac
    printf '%s\n' "$(( 10#$value ))"
}

_edge_interval() {
    local value="${BILLING_EDGE_POLL_SECONDS:-0.5}"
    case "$value" in ''|*[!0-9.]*) value=0.5 ;; esac
    printf '%s\n' "$value"
}

# 输出 compose 项目名。读不到时返回非零。
_edge_project() {
    local compose config project
    compose="$(_edge_compose)"
    config="$($compose config --no-interpolate 2>/dev/null)" || return 1
    # ⚠️ 不接 `| head -1`：sed 被提前关掉时管道非零（同 infra.sh）。
    project="$(sed -n '/^name:/{s/^name: *//p;q;}' <<< "$config")"
    project="${project%\"}"
    project="${project#\"}"
    project="${project%\'}"
    project="${project#\'}"
    [ -n "$project" ] || return 1
    printf '%s\n' "$project"
}

# 输出一行「编号 状态 健康」：没有探针时健康是 `-`；容器不存在时是 `- missing -`。
# 查不了时返回非零。不算 compose run 的一次性容器。
_edge_container() {
    local project="$1" service="$2" ids id info
    ids="$(docker ps -a --no-trunc \
        --filter "label=com.docker.compose.project=${project}" \
        --filter "label=com.docker.compose.service=${service}" \
        --filter "label=com.docker.compose.oneoff=False" \
        --format '{{.ID}}' 2>/dev/null)" || return 1
    id="${ids%%$'\n'*}"
    if [ -z "$id" ]; then
        printf '%s\n' "- missing -"
        return 0
    fi
    info="$(docker inspect --format \
        '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}}' \
        "$id" 2>/dev/null)" || return 1
    [ -n "$info" ] || return 1
    printf '%s %s\n' "$id" "$info"
}

# 输出 /nginx-target 的回答；读不到（含不是三个值之一）时返回非零。
# ⚠️ 旧配置没有这个 location，请求落进 `location /` 由前端回 200 的 HTML，所以只认三个值。
_edge_read_target() {
    local compose out
    compose="$(_edge_compose)"
    out="$($compose exec -T billing_nginx wget -q -T 2 -O - http://127.0.0.1/nginx-target 2>/dev/null)" \
        || return 1
    out="${out//[[:space:]]/}"
    case "$out" in
        both|api|api-b)
            printf '%s\n' "$out"
            return 0
            ;;
    esac
    return 1
}

# 输出 nginx 的工作进程，每行「PID active」或「PID shutting」。查不了时返回非零。
_edge_workers() {
    local compose out pid rest
    compose="$(_edge_compose)"
    out="$($compose exec -T billing_nginx ps -o pid,args 2>/dev/null)" || return 1
    while read -r pid rest; do
        case "$pid" in ''|*[!0-9]*) continue ;; esac
        case "$rest" in
            "nginx: worker process is shutting down"*) printf '%s shutting\n' "$pid" ;;
            "nginx: worker process"*) printf '%s active\n' "$pid" ;;
        esac
    done <<< "$out"
    return 0
}

# 把 _edge_workers 的输出变成空格分隔的 PID。
_edge_pids() {
    local pid state list=""
    while read -r pid state; do
        if [ -n "$pid" ]; then
            list+="${list:+ }$pid"
        fi
    done <<< "$1"
    printf '%s\n' "$list"
}

_edge_has() {
    case " $2 " in *" $1 "*) return 0 ;; esac
    return 1
}

# §2.2 确认的第一项：记下的都已退出或在 shutting down，且有新的工作进程。
_edge_rotated() {
    local old="$1" now="$2" pid state fresh=no
    while read -r pid state; do
        [ -n "$pid" ] || continue
        if _edge_has "$pid" "$old"; then
            [ "$state" = "shutting" ] || return 1
        elif [ "$state" = "active" ]; then
            fresh=yes
        fi
    done <<< "$now"
    [ "$fresh" = "yes" ]
}

# 把临时文件写成要的指向：both 删掉，另外两个先写同目录临时文件再改名。
_edge_write() {
    local target="$1" file dir tmp
    file="$(_edge_file)"
    dir="${file%/*}"
    if [ "$target" = "both" ]; then
        rm -f "$file" 2>/dev/null || true
        if [ -e "$file" ]; then
            log "edge: could not remove $file"
            return 1
        fi
        return 0
    fi
    tmp="$dir/api-target.inc.tmp"
    # ⚠️ `2>/dev/null` 用花括号包住：写在 `>` 后面时，目录不存在的报错是 shell 当场打的（同 deploy.sh）。
    if { mkdir -p "$dir" && _edge_content "$target" > "$tmp" && mv -f "$tmp" "$file"; } 2>/dev/null; then
        return 0
    fi
    rm -f "$tmp" 2>/dev/null || true
    log "edge: could not write $file"
    return 1
}

# 原文件原样备份到 api-target.inc.orig；没有原文件时也不留备份。
_edge_backup() {
    local file backup
    file="$(_edge_file)"
    backup="${file}.orig"
    rm -f "$backup" 2>/dev/null || true
    if [ -e "$backup" ]; then
        log "edge: could not remove the stale $backup; nothing has been changed"
        return 1
    fi
    [ -e "$file" ] || return 0
    if ! cp -p "$file" "$backup" 2>/dev/null; then
        rm -f "$backup" 2>/dev/null || true
        log "edge: could not back up $file; nothing has been changed"
        return 1
    fi
    return 0
}

_edge_restore() {
    local file backup
    file="$(_edge_file)"
    backup="${file}.orig"
    if [ -e "$backup" ]; then
        mv -f "$backup" "$file" 2>/dev/null && return 0
    else
        rm -f "$file" 2>/dev/null || true
        [ -e "$file" ] || return 0
    fi
    log "edge: could not restore $file"
    return 1
}

_edge_drop_backup() {
    local file
    file="$(_edge_file)"
    rm -f "${file}.orig" 2>/dev/null || true
}

_edge_test() {
    local compose out
    compose="$(_edge_compose)"
    if ! out="$($compose exec -T billing_nginx nginx -t 2>&1)"; then
        printf '%s\n' "$out"
        return 1
    fi
    return 0
}

# ⚠️ 脚本里唯一的 reload。返回 0 只说明信号发出去了，不代表新配置生效（§2.2）。
_edge_reload() {
    local compose
    compose="$(_edge_compose)"
    if ! $compose exec -T billing_nginx nginx -s reload; then
        log "edge: sending the reload signal to nginx failed"
        return 1
    fi
    return 0
}

# 上限内同时看到 §2.2 的两项。
_edge_confirm_reload() {
    local want="$1" old="$2" timeout interval deadline now answer rotated
    timeout="$(_edge_seconds "${BILLING_EDGE_CONFIRM_SECONDS:-}" 10)"
    interval="$(_edge_interval)"
    deadline=$(( $(date +%s) + timeout ))
    while :; do
        rotated=no
        if now="$(_edge_workers)" && _edge_rotated "$old" "$now"; then
            rotated=yes
        fi
        answer="$(_edge_read_target)" || answer="unreadable"
        if [ "$rotated" = "yes" ] && [ "$answer" = "$want" ]; then
            log "edge: the reload took effect: the old workers are gone or shutting down, new ones serve, /nginx-target answers $want"
            return 0
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            log "edge: the reload did not take effect within ${timeout}s (workers replaced: $rotated; /nginx-target: $answer, wanted $want)"
            return 1
        fi
        sleep "$interval"
    done
}

# 上限内 /nginx-target 回答要的值；unreadable_ok 为 1 时一直读不到也算。
_edge_wait_answer() {
    local want="$1" unreadable_ok="$2" timeout interval deadline answer
    timeout="$(_edge_seconds "${BILLING_EDGE_CONFIRM_SECONDS:-}" 10)"
    interval="$(_edge_interval)"
    deadline=$(( $(date +%s) + timeout ))
    while :; do
        answer="$(_edge_read_target)" || answer="unreadable"
        if [ "$answer" = "$want" ]; then
            log "edge: /nginx-target answers $want"
            return 0
        fi
        if [ "$answer" = "unreadable" ] && [ "$unreadable_ok" = "1" ]; then
            log "edge: /nginx-target is still unreadable, so the old configuration is still in use"
            return 0
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            log "edge: /nginx-target answered $answer within ${timeout}s, wanted $want"
            return 1
        fi
        sleep "$interval"
    done
}

# §2.2「把指向退回去」：按 reload 之前的回答写，不照搬磁盘上原来的内容。返回 1 或 2。
_edge_roll_back() {
    local before="$1" keep="$2" restore="$1" unreadable_ok=0
    if [ "$before" = "unknown" ]; then
        restore="both"
        unreadable_ok=1
    fi
    log "edge: rolling the traffic target back to what /nginx-target answered before the reload ($before), not to the old file on disk"
    if _edge_write "$restore"; then
        if _edge_test; then
            _edge_reload || true
            if _edge_wait_answer "$restore" "$unreadable_ok"; then
                log "edge: traffic target restored to $before; the reload failed and no api has been recreated"
                return 1
            fi
        else
            log "edge: nginx -t failed while rolling back"
        fi
    fi
    if ! _edge_write "$keep"; then
        log "edge: could not leave the traffic target file on $keep either"
    fi
    log "ERROR: edge: the traffic target of nginx is unknown. The file now says $keep (the api chosen to serve), so a restarted nginx sends traffic there." \
        "Do not touch either api and do not roll back; trigger the Deploy workflow manually with the outage allowed, which recreates billing_nginx"
    return 2
}

edge_set_target() {
    local want="${1:-}" keep="${2:-}" project info id status before workers old rc=0
    if ! _edge_is_target "$want"; then
        log "edge: unknown traffic target '$want' (want api, api-b or both); nothing has been changed"
        return 3
    fi
    [ -n "$keep" ] || keep="$want"
    if ! _edge_is_target "$keep"; then
        log "edge: unknown fallback target '$keep' (want api, api-b or both); nothing has been changed"
        return 3
    fi
    if ! project="$(_edge_project)"; then
        log "edge: could not read the compose project name; nothing has been changed"
        return 3
    fi
    if ! info="$(_edge_container "$project" billing_nginx)"; then
        log "edge: could not inspect billing_nginx; nothing has been changed"
        return 3
    fi
    read -r id status _ <<< "$info"

    if [ "$status" != "running" ]; then
        _edge_write "$want" || return 3
        EDGE_DRAIN_PIDS=""
        EDGE_DRAIN_CONTAINER=""
        log "edge: billing_nginx is $status; wrote the traffic target $want without nginx -t or reload." \
            "nginx reads it when it starts; confirm it then with edge_confirm_target $want"
        return 0
    fi

    if before="$(_edge_read_target)"; then
        log "edge: nginx currently sends traffic to $before"
    else
        before="unknown"
        log "edge: could not read /nginx-target (an older configuration does not have it); treating the current target as both"
    fi
    if ! workers="$(_edge_workers)"; then
        log "edge: could not list the nginx worker processes; not reloading, nothing has been changed"
        return 3
    fi
    old="$(_edge_pids "$workers")"

    _edge_backup || return 3
    if ! _edge_write "$want"; then
        _edge_restore || true
        return 3
    fi
    if ! _edge_test; then
        if _edge_restore; then
            log "edge: nginx -t failed with the traffic target $want; restored the previous file and did not reload"
        else
            log "edge: nginx -t failed with the traffic target $want and the previous file could not be restored; did not reload"
        fi
        return 3
    fi
    _edge_drop_backup

    log "edge: reloading nginx to send traffic to $want"
    if _edge_reload && _edge_confirm_reload "$want" "$old"; then
        EDGE_DRAIN_PIDS="$old"
        EDGE_DRAIN_CONTAINER="$id"
        return 0
    fi
    _edge_roll_back "$before" "$keep" || rc=$?
    return "$rc"
}

edge_write_target() {
    local want="${1:-}"
    if ! _edge_is_target "$want"; then
        log "edge: unknown traffic target '$want' (want api, api-b or both); nothing has been changed"
        return 1
    fi
    _edge_write "$want" || return 1
    EDGE_DRAIN_PIDS=""
    EDGE_DRAIN_CONTAINER=""
    log "edge: wrote the traffic target $want; billing_nginx reads it when it starts"
}

edge_confirm_target() {
    local want="${1:-}"
    if ! _edge_is_target "$want"; then
        log "edge: unknown traffic target '$want' (want api, api-b or both)"
        return 1
    fi
    _edge_wait_answer "$want" 0
}

edge_current_target() {
    local answer
    if answer="$(_edge_read_target)"; then
        printf '%s\n' "$answer"
        return 0
    fi
    log "edge: could not read /nginx-target; treating the current target as both" >&2
    printf '%s\n' both
    return 0
}

edge_wait_old_workers() {
    local pids="${EDGE_DRAIN_PIDS:-}" container="${EDGE_DRAIN_CONTAINER:-}"
    local timeout interval deadline project="" info id status now pid left
    if [ -z "$pids" ]; then
        log "edge: no nginx workers from before the last reload to wait for"
        return 0
    fi
    timeout="$(_edge_seconds "${BILLING_EDGE_DRAIN_SECONDS:-}" 85)"
    interval="$(_edge_interval)"
    deadline=$(( $(date +%s) + timeout ))
    log "edge: waiting up to ${timeout}s for the nginx workers from before the reload to finish (pids $pids)"
    while :; do
        left="$pids"
        [ -n "$project" ] || project="$(_edge_project)" || project=""
        if [ -n "$project" ] && info="$(_edge_container "$project" billing_nginx)"; then
            read -r id status _ <<< "$info"
            if [ "$id" != "$container" ] || [ "$status" != "running" ]; then
                log "edge: billing_nginx was replaced or is not running, so its old workers are gone"
                EDGE_DRAIN_PIDS=""
                EDGE_DRAIN_CONTAINER=""
                return 0
            fi
            if now="$(_edge_workers)"; then
                left=""
                for pid in $pids; do
                    if _edge_has "$pid" "$(_edge_pids "$now")"; then
                        left+="${left:+ }$pid"
                    fi
                done
                if [ -z "$left" ]; then
                    log "edge: all nginx workers from before the reload have exited"
                    EDGE_DRAIN_PIDS=""
                    EDGE_DRAIN_CONTAINER=""
                    return 0
                fi
            fi
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            # §2.3：已经发到 uvicorn 的由它的优雅停机做完；不为更慢的客户端无限期等下去。
            log "WARNING: edge: after ${timeout}s nginx workers from before the reload are still running (pids $left); continuing"
            EDGE_DRAIN_PIDS=""
            EDGE_DRAIN_CONTAINER=""
            return 0
        fi
        sleep "$interval"
    done
}

# 输出一个容器挂的网络，每行「网络名 地址」。查不了时返回非零。
_edge_networks() {
    docker inspect --format \
        '{{range $name, $net := .NetworkSettings.Networks}}{{$name}} {{$net.IPAddress}}{{println}}{{end}}' \
        "$1" 2>/dev/null
}

# 输出某个网络上的地址；没有挂这个网络（或没有地址）时返回非零。
_edge_ip_on() {
    local want="$1" net ip
    while read -r net ip; do
        if [ "$net" = "$want" ] && [ -n "$ip" ]; then
            printf '%s\n' "$ip"
            return 0
        fi
    done <<< "$2"
    return 1
}

edge_check_alias() {
    local compose project service info id status nginx_id="" api_id="" api_b_id=""
    local nets_nginx nets_api nets_api_b net ip_api ip_api_b shared="" count=0 want_api="" want_api_b=""
    local out line seen=0 addrs="" got want
    local address='^Address[^:]*:[[:space:]]*([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)[[:space:]]*$'
    compose="$(_edge_compose)"
    if ! project="$(_edge_project)"; then
        log "alias: could not read the compose project name; keeping the pinned target"
        return 1
    fi
    for service in billing_nginx api api-b; do
        if ! info="$(_edge_container "$project" "$service")"; then
            log "alias: could not inspect $service; keeping the pinned target"
            return 1
        fi
        read -r id status _ <<< "$info"
        if [ "$status" != "running" ]; then
            log "alias: $service is $status; keeping the pinned target"
            return 1
        fi
        case "$service" in
            billing_nginx) nginx_id="$id" ;;
            api) api_id="$id" ;;
            api-b) api_b_id="$id" ;;
        esac
    done
    if ! nets_nginx="$(_edge_networks "$nginx_id")" || ! nets_api="$(_edge_networks "$api_id")" \
        || ! nets_api_b="$(_edge_networks "$api_b_id")"; then
        log "alias: could not inspect the networks of billing_nginx, api and api-b; keeping the pinned target"
        return 1
    fi
    while read -r net _; do
        [ -n "$net" ] || continue
        ip_api="$(_edge_ip_on "$net" "$nets_api")" || continue
        ip_api_b="$(_edge_ip_on "$net" "$nets_api_b")" || continue
        shared+=" $net"
        count=$(( count + 1 ))
        want_api="$ip_api"
        want_api_b="$ip_api_b"
    done <<< "$nets_nginx"
    if [ "$count" -ne 1 ]; then
        log "alias: billing_nginx, api and api-b share $count networks (${shared# }), expected exactly one; keeping the pinned target"
        return 1
    fi
    if [ "$want_api" = "$want_api_b" ]; then
        log "alias: api and api-b report the same address $want_api on ${shared# }; keeping the pinned target"
        return 1
    fi
    if ! out="$($compose exec -T billing_nginx nslookup -type=a billing_api 127.0.0.11 2>&1)"; then
        printf '%s\n' "$out"
        log "alias: billing_api does not resolve inside billing_nginx; keeping the pinned target"
        return 1
    fi
    # 只收 Name: 之后的地址；前面那行 Address 是 DNS 服务器自己。
    while IFS= read -r line; do
        line="${line//$'\r'/}"
        case "$line" in
            Name:*)
                seen=1
                continue
                ;;
        esac
        if [ "$seen" = "1" ] && [[ "$line" =~ $address ]]; then
            addrs+="${BASH_REMATCH[1]}"$'\n'
        fi
    done <<< "$out"
    got="$(printf '%s' "$addrs" | sort)"
    want="$(printf '%s\n' "$want_api" "$want_api_b" | sort)"
    if [ "$got" != "$want" ]; then
        log "alias: billing_api resolves to [${got//$'\n'/ }] inside billing_nginx, expected exactly api $want_api and api-b $want_api_b on ${shared# }; keeping the pinned target"
        return 1
    fi
    log "alias: billing_api resolves to exactly api $want_api and api-b $want_api_b on ${shared# }"
    return 0
}

edge_unpin() {
    local pinned="${1:-}" rc=0
    case "$pinned" in
        api|api-b) ;;
        *)
            log "edge: unpinning needs the api that is pinned now (api or api-b), got '$pinned'; nothing has been changed"
            return 3
            ;;
    esac
    if ! edge_check_alias; then
        log "edge: not unpinning; traffic stays on $pinned only"
        return 1
    fi
    edge_set_target both "$pinned" || rc=$?
    return "$rc"
}

edge_update_config() {
    local want="${1:-}" rc=0 compose project info old_id="" id status health timeout interval deadline
    if ! _edge_is_target "$want"; then
        log "edge: unknown traffic target '$want' (want api, api-b or both); nothing has been changed"
        return 3
    fi
    edge_set_target "$want" || rc=$?
    case "$rc" in
        0) return 0 ;;
        1|2) ;;
        *) return "$rc" ;;
    esac
    if ! _edge_allowed; then
        log "edge: the nginx configuration did not take effect with a reload (for example a limit_req_zone whose key changed)." \
            "A merge deploy does not recreate billing_nginx; no api has been recreated. Pick a time and trigger the Deploy workflow manually"
        return "$rc"
    fi

    log "WARNING: edge: recreating billing_nginx because the reload did not take effect (BILLING_ALLOW_OUTAGE=1); AI is down for a few seconds"
    if ! _edge_write "$want"; then
        log "edge: not recreating billing_nginx; the traffic target is unknown"
        return 2
    fi
    compose="$(_edge_compose)"
    if ! project="$(_edge_project)"; then
        log "edge: could not read the compose project name; not recreating billing_nginx, the traffic target is unknown"
        return 2
    fi
    if info="$(_edge_container "$project" billing_nginx)"; then
        read -r old_id _ <<< "$info"
    fi
    if ! $compose up -d --no-build --no-deps --force-recreate billing_nginx; then
        log "edge: recreating billing_nginx failed; the traffic target is unknown"
        return 2
    fi
    EDGE_DRAIN_PIDS=""
    EDGE_DRAIN_CONTAINER=""

    # ⚠️ 不比较 PID：新容器的 PID 会和旧的重复。看编号变了、健康、/nginx-target（§2.2）。
    timeout="$(_edge_seconds "${HEALTH_TIMEOUT_SECONDS:-${BILLING_HEALTH_TIMEOUT_SECONDS:-}}" 180)"
    interval="$(_edge_interval)"
    deadline=$(( $(date +%s) + timeout ))
    while :; do
        id="-"
        status="unknown"
        health="-"
        if info="$(_edge_container "$project" billing_nginx)"; then
            read -r id status health <<< "$info"
        fi
        if [ "$id" != "-" ] && [ "$id" != "$old_id" ] && [ "$status" = "running" ] && [ "$health" = "healthy" ]; then
            break
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            if [ "$id" = "$old_id" ]; then
                log "edge: billing_nginx is still the old container after ${timeout}s; the traffic target is unknown"
            else
                log "edge: the recreated billing_nginx did not become healthy within ${timeout}s (last seen: $status $health); the traffic target is unknown"
            fi
            return 2
        fi
        log "edge: waiting for the recreated billing_nginx to become healthy ($status $health)"
        sleep "$interval"
    done
    if ! _edge_wait_answer "$want" 0; then
        log "edge: the recreated billing_nginx does not send traffic to $want; the traffic target is unknown"
        return 2
    fi
    log "edge: billing_nginx was recreated and sends traffic to $want"
    return 0
}
