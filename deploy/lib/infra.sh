# shellcheck shell=bash
#
# 部署时的数据库、缓存、边缘代理与项目网络（docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.4
# 第 3～5 步、§2.5、§2.8；AIH-TASK-288）。
#
# ⚠️ 本文件**只定义函数**，被 source 时什么都不做；不调用 exit，失败时打印原因并返回非零。
# 沿用 deploy.sh 的 `$COMPOSE` 与 `log`（调用方先定义 log）。容器状态、配置哈希标签与网络经
# `docker ps`、`docker inspect`、`docker network ls` 只读地查，按 compose 的项目与服务标签找，
# compose 文件里没有的服务（例如还没有 api-b 时）也不报错。
#
# 读的环境变量（都在调用时读）：
#     COMPOSE                     compose 命令，默认 `docker compose`
#     BILLING_ALLOW_OUTAGE        只有 `1` 算手动放行（workflow 只在 workflow_dispatch 时传），默认空
#     HEALTH_TIMEOUT_SECONDS      等健康的上限（秒），即 deploy.sh 的同名变量；没设时取
#                                 BILLING_HEALTH_TIMEOUT_SECONDS，再没有就 180
#     BILLING_INFRA_POLL_SECONDS  等健康时两次查询的间隔（秒，可带小数），默认 5
#
# 函数（按部署顺序调用）：
#
#   infra_check_outage
#       §2.4 第 3 步的中断检查。对正在运行（paused 也算）的 mysql 与 billing_nginx，比较容器标签
#       com.docker.compose.config-hash 与 `$COMPOSE config --hash <服务>`。不在运行、不存在、
#       反复重启的不算变化；取不到标签、算不出新值、查不了容器都按变了处理。只执行只读命令。
#       返回 0  都没变；或变了但 BILLING_ALLOW_OUTAGE=1（记警告）
#       返回 1  变了且没放行（写明哪个服务会被重建、请手动触发 Deploy）；或读不到项目名
#
#   infra_check_network
#       §2.5「网络定义变没变」。预演 `up -d --dry-run --no-build --no-deps redis`，只读与预演。
#       返回 0  没变：网络还不存在；或预演成功且输出没有一行含 network（不分大小写）
#       返回 1  变了（含预演失败、查不了网络），没放行，AI 也没断着：拒绝，什么都没动
#       返回 2  要换网络：变了，且放行或 AI 本来就断着（billing_nginx 没在运行，或 api 与 api-b
#               都没在运行；paused、restarting 都算没在运行）。调用方据此 `infra_start_redis 1`
#
#   infra_start_redis [replace]
#       §2.4 第 4 步前两条。replace 为 1 时先换网络：本栈默认网络（不看外部的 proxy_net）上有
#       不属于 `$COMPOSE config --services` 的容器（compose run 留下的一次性容器也算）就拒绝；
#       否则 `$COMPOSE stop`，再 `$COMPOSE rm -f`（不带 -v，不 down）。然后（不换网络时直接）
#       `up -d --no-build --no-deps redis` 并等健康；换过网络的再预演一次，必须是没变。
#       返回 0  Redis 健康（换过网络的，预演也已是没变）
#       返回 1  失败，不停别的东西。replace=1 时只有「有外来容器」与「读不到项目、网络、服务清单」
#               是什么都没动；其余失败都发生在停整栈之后，AI 断着，调用方按 §2.4 第 4 步回滚
#       返回 3  新网络建不出来：换网络时、或一开始就没有网络时，up redis 失败且网络此时不存在。
#               调用方不走回滚（回滚用的是同一份网络定义），直接失败；日志写明恢复办法
#
#   infra_ensure_mysql
#   infra_ensure_edge_nginx
#       §2.4 第 4 步第三条、第 5 步第二条，两者规则相同（下称「它」）：
#         在运行、健康、定义没变            不执行任何 up、start、restart
#         在运行、定义没变、不健康          只等健康，不重启；到上限仍不健康返回 1
#         停着（exited、created、dead）或不存在   up -d --no-build --no-deps，再等健康
#         反复重启（restarting）            定义没变：只等健康；变了：算没在跑，直接 up 成新定义
#         在运行、定义变了                  放行时 up 并等健康；没放行返回 1，什么都不做
#         暂停（paused）或其他状态          返回 1，提示人工处理
#       「定义变了」的判法同 infra_check_outage。
#       返回 0  它健康；返回 1  其他一切
#
#   infra_edge_nginx_stays
#       只读：billing_nginx 在运行且定义没变，即 infra_ensure_edge_nginx 不会 up 它。
#       返回 0  是；返回 1  其他一切（含查不了）
#
#   infra_ai_down
#       只读：AI 是不是断着（billing_nginx 没在运行，或 api 与 api-b 都没在运行）。查不了的按在运行算。
#       返回 0  断着；返回 1  没断，或读不到项目名
#
# 经全局变量交接：
#     INFRA_STACK_STOPPED  infra_start_redis 1 停整栈之前设成 1。它返回 1 而这个变量不是 1，就是
#                          「什么都没动」的那几种拒绝

_infra_compose() {
    printf '%s\n' "${COMPOSE:-docker compose}"
}

_infra_allowed() {
    [ "${BILLING_ALLOW_OUTAGE:-}" = "1" ]
}

# 输出 compose 项目名。读不到时返回非零。
_infra_project() {
    local compose config project
    compose="$(_infra_compose)"
    config="$($compose config --no-interpolate 2>/dev/null)" || return 1
    # ⚠️ 不接 `| head -1`：sed 被提前关掉时管道非零，`set -eo pipefail` 下会把 deploy.sh 带走。
    project="$(sed -n '/^name:/{s/^name: *//p;q;}' <<< "$config")"
    project="${project%\"}"
    project="${project#\"}"
    project="${project%\'}"
    project="${project#\'}"
    [ -n "$project" ] || return 1
    printf '%s\n' "$project"
}

# 输出一行「状态 健康 配置哈希」：健康没有探针时是 `-`，哈希没有标签时为空；
# 容器不存在时是 `missing -`。查不了时返回非零。不算 compose run 的一次性容器。
_infra_container() {
    local project="$1" service="$2" ids id info
    ids="$(docker ps -a --no-trunc \
        --filter "label=com.docker.compose.project=${project}" \
        --filter "label=com.docker.compose.service=${service}" \
        --filter "label=com.docker.compose.oneoff=False" \
        --format '{{.ID}}' 2>/dev/null)" || return 1
    id="${ids%%$'\n'*}"
    if [ -z "$id" ]; then
        printf '%s\n' "missing -"
        return 0
    fi
    info="$(docker inspect --format \
        '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{index .Config.Labels "com.docker.compose.config-hash"}}' \
        "$id" 2>/dev/null)" || return 1
    [ -n "$info" ] || return 1
    printf '%s\n' "$info"
}

# 只输出状态；查不了时输出 unknown。
_infra_status() {
    local info status
    info="$(_infra_container "$1" "$2")" || info="unknown"
    read -r status _ <<< "$info"
    printf '%s\n' "$status"
}

# 定义没变时返回 0。取不到标签或算不出新值都按变了处理（返回 1），并写明原因。
_infra_definition_same() {
    local service="$1" current="$2" compose out name hash new=""
    compose="$(_infra_compose)"
    if [ -z "$current" ]; then
        log "$service: the container has no com.docker.compose.config-hash label; treating its definition as changed"
        return 1
    fi
    if out="$($compose config --hash "$service" 2>/dev/null)"; then
        while read -r name hash _; do
            if [ "$name" = "$service" ] && [ -n "$hash" ]; then
                new="$hash"
                break
            fi
        done <<< "$out"
    fi
    if [ -z "$new" ]; then
        log "$service: could not compute its new config hash; treating its definition as changed"
        return 1
    fi
    if [ "$new" != "$current" ]; then
        log "$service: its definition changed (config hash $current -> $new)"
        return 1
    fi
    return 0
}

# 输出本栈默认网络的名字；网络不存在时输出空。查不了时返回非零。
# ⚠️ 按标签找，只认 compose 的 `default` 网络，不会找到外部的 proxy_net。
_infra_network() {
    local project="$1" names
    names="$(docker network ls \
        --filter "label=com.docker.compose.project=${project}" \
        --filter "label=com.docker.compose.network=default" \
        --format '{{.Name}}' 2>/dev/null)" || return 1
    printf '%s\n' "${names%%$'\n'*}"
}

# 网络定义没变时返回 0，变了（含预演失败、查不了网络）返回 1。预演不动任何容器和网络。
_infra_network_unchanged() {
    local project="$1" compose net out
    compose="$(_infra_compose)"
    if ! net="$(_infra_network "$project")"; then
        log "network: could not list the project network; treating its definition as changed"
        return 1
    fi
    if [ -z "$net" ]; then
        log "network: the project network does not exist yet; not a change"
        return 0
    fi
    # ⚠️ 不能靠真跑一次看报不报错：5.4.0 会先停掉 redis 再失败，5.8.0 只打警告、网络不换就返回成功。
    if ! out="$($compose up -d --dry-run --no-build --no-deps redis 2>&1)"; then
        printf '%s\n' "$out"
        log "network: the compose dry run failed; treating the network definition of $net as changed"
        return 1
    fi
    if [[ "${out,,}" == *network* ]]; then
        printf '%s\n' "$out"
        log "network: the compose dry run would touch the network; the definition of $net changed"
        return 1
    fi
    return 0
}

# AI 本来就断着时返回 0：billing_nginx 没在运行，或 api 与 api-b 都没在运行。
# 只有 running 算在运行（paused、restarting 都不能接流量）；查不了的按在运行算，宁可误拦。
_infra_ai_down() {
    local project="$1" nginx api api_b
    nginx="$(_infra_status "$project" billing_nginx)"
    api="$(_infra_status "$project" api)"
    api_b="$(_infra_status "$project" api-b)"
    if [ "$nginx" != "running" ] && [ "$nginx" != "unknown" ]; then
        log "network: billing_nginx is $nginx, so AI is already down"
        return 0
    fi
    case "$api" in running|unknown) return 1 ;; esac
    case "$api_b" in running|unknown) return 1 ;; esac
    log "network: api is $api and api-b is $api_b, so AI is already down"
    return 0
}

# 等一个服务的容器 running 且 healthy。只查不动。
_infra_wait_healthy() {
    local project="$1" service="$2" timeout interval deadline info status="unknown" health="-"
    timeout="${HEALTH_TIMEOUT_SECONDS:-${BILLING_HEALTH_TIMEOUT_SECONDS:-180}}"
    case "$timeout" in ''|*[!0-9]*) timeout=180 ;; esac
    interval="${BILLING_INFRA_POLL_SECONDS:-5}"
    case "$interval" in ''|*[!0-9.]*) interval=5 ;; esac
    deadline=$(( $(date +%s) + 10#$timeout ))
    while :; do
        if info="$(_infra_container "$project" "$service")"; then
            read -r status health _ <<< "$info"
            if [ "$status" = "running" ] && [ "$health" = "healthy" ]; then
                log "$service is healthy"
                return 0
            fi
        else
            status="unknown"
            health="-"
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            log "$service did not become healthy within ${timeout}s (last seen: $status $health)"
            return 1
        fi
        log "waiting for $service to become healthy ($status $health)"
        sleep "$interval"
    done
}

_infra_up() {
    local service="$1" compose
    compose="$(_infra_compose)"
    if ! $compose up -d --no-build --no-deps "$service"; then
        log "$service: compose up failed"
        return 1
    fi
    return 0
}

# 本栈默认网络上有外来容器时返回 1 并写明是哪个：项目不是本栈、服务不在 compose 的服务清单里，
# 或是 compose run 留下的一次性容器。停着的也算（它们重新启动时会接回这张网）。
_infra_check_foreign() {
    local project="$1" net="$2" compose services listing name p s oneoff foreign=""
    compose="$(_infra_compose)"
    if ! services="$($compose config --services 2>/dev/null)" || [ -z "$services" ]; then
        log "network: could not read the compose service list; not replacing the network, nothing has been changed"
        return 1
    fi
    if ! listing="$(docker ps -a --no-trunc --filter "network=${net}" \
        --format '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.oneoff"}}' \
        2>/dev/null)"; then
        log "network: could not list the containers on $net; not replacing the network, nothing has been changed"
        return 1
    fi
    local -A ours=()
    while IFS= read -r s; do
        [ -n "$s" ] || continue
        ours["$s"]=1
    done <<< "$services"
    while IFS='|' read -r name p s oneoff; do
        [ -n "$name" ] || continue
        if [ "$p" = "$project" ] && [ "$oneoff" != "True" ] && [ -n "$s" ] && [ -n "${ours[$s]:-}" ]; then
            continue
        fi
        if [ "$oneoff" = "True" ]; then
            foreign+=" $name (one-off container of ${s:-unknown service})"
        else
            foreign+=" $name"
        fi
    done <<< "$listing"
    if [ -n "$foreign" ]; then
        log "network: refusing to replace $net; it also has containers that are not services of this compose file:${foreign}." \
            "Nothing has been changed; move them off the network by hand, then deploy again"
        return 1
    fi
    return 0
}

infra_check_outage() {
    local project service info status health hash changed=""
    if ! project="$(_infra_project)"; then
        log "outage check: could not read the compose project name; refusing to deploy, nothing has been changed"
        return 1
    fi
    for service in mysql billing_nginx; do
        if ! info="$(_infra_container "$project" "$service")"; then
            log "outage check: could not inspect $service; treating its definition as changed"
            changed+=" $service"
            continue
        fi
        read -r status health hash <<< "$info"
        case "$status" in
            running|paused) ;;
            *) continue ;;
        esac
        _infra_definition_same "$service" "$hash" || changed+=" $service"
    done
    if [ -z "$changed" ]; then
        log "outage check: the definitions of the running mysql and billing_nginx are unchanged"
        return 0
    fi
    if _infra_allowed; then
        log "WARNING: outage check: the running${changed} will be recreated with the new definition (BILLING_ALLOW_OUTAGE=1); AI is down until it is healthy again"
        return 0
    fi
    log "outage check: the definition of${changed} changed; deploying it recreates the running${changed} and interrupts AI." \
        "Refusing to deploy, nothing has been changed. Pick a time and trigger the Deploy workflow manually"
    return 1
}

infra_check_network() {
    local project
    if ! project="$(_infra_project)"; then
        log "network: could not read the compose project name; refusing to deploy, nothing has been changed"
        return 1
    fi
    if _infra_network_unchanged "$project"; then
        log "network: the project network definition is unchanged"
        return 0
    fi
    if _infra_allowed; then
        log "WARNING: network: the project network will be replaced (BILLING_ALLOW_OUTAGE=1);" \
            "the whole stack is stopped and its containers removed, AI is down until it is back"
        return 2
    fi
    if _infra_ai_down "$project"; then
        log "WARNING: network: there is no traffic to protect; replacing the project network without waiting for a manual deploy"
        return 2
    fi
    log "network: replacing the project network stops and recreates every container of this stack and interrupts AI." \
        "Refusing to deploy, nothing has been changed. Pick a time and trigger the Deploy workflow manually"
    return 1
}

infra_start_redis() {
    local replace="${1:-0}" compose project net had_network=1
    compose="$(_infra_compose)"
    if ! project="$(_infra_project)"; then
        log "redis: could not read the compose project name; nothing has been changed"
        return 1
    fi
    if ! net="$(_infra_network "$project")"; then
        log "redis: could not list the project network; nothing has been changed"
        return 1
    fi
    [ -n "$net" ] || had_network=0

    if [ "$replace" = "1" ]; then
        if [ -n "$net" ]; then
            _infra_check_foreign "$project" "$net" || return 1
        fi
        log "network: stopping the whole stack to replace the project network (an intended outage)"
        # shellcheck disable=SC2034
        INFRA_STACK_STOPPED=1
        if ! $compose stop; then
            log "network: compose stop failed"
            return 1
        fi
        # ⚠️ 只停不删的话 5.8.0 逐个 up 时仍用旧网络；删掉后逐个新建，名字与别名才都正常。
        # 不带 -v、不用 down：数据都在具名卷里。
        log "network: removing the stopped containers (named volumes are kept)"
        if ! $compose rm -f; then
            log "network: compose rm failed"
            return 1
        fi
    fi

    log "starting redis"
    if ! $compose up -d --no-build --no-deps redis; then
        # compose 先删旧网络再建新网络，所以建不出来时旧网络也没有了。
        if [ "$replace" = "1" ] || [ "$had_network" = "0" ]; then
            if net="$(_infra_network "$project")" && [ -z "$net" ]; then
                log "network: the project network could not be created (for example its subnet overlaps another network on this host)." \
                    "There are no containers and no network; the named volumes are intact and no migration has run." \
                    "Rolling back would reuse this same network definition, so do not: trigger the Deploy workflow manually" \
                    "for the previous version, which recreates the network with its old definition and starts every service"
                return 3
            fi
        fi
        log "redis: compose up failed"
        return 1
    fi
    _infra_wait_healthy "$project" redis || return 1

    if [ "$replace" = "1" ]; then
        if ! _infra_network_unchanged "$project"; then
            log "network: after replacing it, the compose dry run still says the project network would change"
            return 1
        fi
        log "network: the project network has been replaced"
    fi
    return 0
}

_infra_ensure() {
    local service="$1" project info status health hash
    if ! project="$(_infra_project)"; then
        log "$service: could not read the compose project name; not touching it"
        return 1
    fi
    if ! info="$(_infra_container "$project" "$service")"; then
        log "$service: could not inspect its container; not touching it"
        return 1
    fi
    read -r status health hash <<< "$info"
    case "$status" in
        missing|created|exited|dead)
            log "$service is $status; starting it"
            _infra_up "$service" || return 1
            ;;
        restarting)
            if _infra_definition_same "$service" "$hash"; then
                log "$service is restarting with an unchanged definition; waiting for it without touching it"
            else
                log "$service is restarting, so it is not serving; recreating it with its new definition"
                _infra_up "$service" || return 1
            fi
            ;;
        running)
            if ! _infra_definition_same "$service" "$hash"; then
                if ! _infra_allowed; then
                    log "$service: its definition changed; recreating the running $service interrupts AI." \
                        "Not touching it. Pick a time and trigger the Deploy workflow manually"
                    return 1
                fi
                log "WARNING: recreating the running $service with its new definition (BILLING_ALLOW_OUTAGE=1); AI is down until it is healthy"
                _infra_up "$service" || return 1
            elif [ "$health" = "healthy" ]; then
                log "$service is running, healthy and unchanged; not touching it"
                return 0
            else
                log "$service is running but $health; waiting for it without restarting it"
            fi
            ;;
        paused)
            log "$service is paused; not touching it. Find out why and unpause it by hand, then deploy again"
            return 1
            ;;
        *)
            log "$service is $status; not touching it. Handle it by hand, then deploy again"
            return 1
            ;;
    esac
    _infra_wait_healthy "$project" "$service"
}

infra_ensure_mysql() {
    _infra_ensure mysql
}

infra_ensure_edge_nginx() {
    _infra_ensure billing_nginx
}

infra_edge_nginx_stays() {
    local project info status hash
    project="$(_infra_project)" || return 1
    info="$(_infra_container "$project" billing_nginx)" || return 1
    read -r status _ hash <<< "$info"
    [ "$status" = "running" ] || return 1
    _infra_definition_same billing_nginx "$hash"
}

infra_ai_down() {
    local project
    project="$(_infra_project)" || return 1
    _infra_ai_down "$project"
}
