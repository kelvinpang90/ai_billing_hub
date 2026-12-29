# shellcheck shell=bash
#
# 逐个更换两个接口容器与回滚（docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.3、§2.4 第 5 步第一条与
# 第 6 步、§4、§5 接口各行；AIH-TASK-290）。
#
# ⚠️ 本文件**只定义函数**，被 source 时什么都不做；不调用 exit，失败时打印原因并返回非零。
# 沿用 deploy.sh 的 `$COMPOSE` 与 `log`（调用方先定义 log），并且要求调用方先 source 同目录的
# edge.sh：切流量、等旧工作进程、核对别名与取消固定一律调用它的 edge_set_target、
# edge_current_target、edge_wait_old_workers、edge_check_alias、edge_unpin；重建前与取消固定前要分清
# 「读不到」与「两个都接」，所以那两处经 edge.sh 的 _edge_read_target 读指向。容器状态、镜像 ID 与
# 别名经 `docker ps`、`docker inspect`、`docker image inspect` 只读地查，按 compose 的项目与服务
# 标签找（同 edge.sh、infra.sh），不算 compose run 的一次性容器。
#
# 接口的三种状态（§2.4 第 6 步的表）：
#     usable    可用：容器在运行（running），Docker 健康检查是 healthy，直接检查也通过
#     degraded  勉强：容器在运行，但上面有一项不通过；暂停（paused）的也算（卡死，nginx 仍会派请求）
#     down      没在跑：不存在、已停止（exited、created、dead），或正在反复重启（restarting）
# 直接检查：在容器内（`$COMPOSE exec -T <服务> python -c ...`）各请求一次 http://127.0.0.1:8000
# 的 /healthz 与 /healthz/ai，不经 nginx；每个请求最多 BILLING_ROLLOUT_CHECK_SECONDS 秒，超时算不通过。
# 都要 200；/healthz/ai 的正文还要含 deploy.sh 冒烟同一个判据 `"data":{"status":"ok"}`。只输出通过与否。
#
# 读的环境变量（都在调用时读）：
#     COMPOSE                         compose 命令，默认 `docker compose`
#     BILLING_IMAGE                   目标镜像（部署时是新版本，回滚时是回滚版本），经环境传给 compose；
#                                     设了就 export。rollout_apis rollback 时为空就是没有回滚版本。默认空
#     BILLING_ROLLOUT_HEALTH_SECONDS  重建后等健康的上限（秒），默认 60
#     BILLING_ROLLOUT_CHECK_SECONDS   直接检查每个请求的上限（秒），默认 10
#     BILLING_ROLLOUT_POLL_SECONDS    等健康时两次查询的间隔（秒，可带小数），默认 1
#     以及 edge.sh 读的那些（BILLING_EDGE_CONFIRM_SECONDS、BILLING_EDGE_DRAIN_SECONDS、
#     BILLING_EDGE_POLL_SECONDS）
#
# 经全局变量交接（rollout_recreate 写）：
#     ROLLOUT_PASSED   最近一次重建里等到健康且直接检查通过的服务，空格分隔，按 api、api-b 的顺序
#
# 函数：
#
#   rollout_check <api|api-b>
#       直接检查这一个（见上）。只读。
#       返回 0  /healthz 与 /healthz/ai 都通过；返回 1  其他一切（含容器没在运行、参数不对）
#
#   rollout_state <api|api-b>
#       输出这个接口的状态 usable、degraded 或 down（日志写到 stderr）。只读。
#       返回 0  已输出；返回 1  查不了容器或参数不对，什么都没输出
#
#   rollout_choose
#       §2.4 第 5 步：选谁接流量，只定一次。输出 api、api-b，或 none（两个都没在跑，没有流量可固定，
#       调用方删临时文件并以「从两个都没在跑开始」调用 rollout_apis）。日志写到 stderr。只读。
#       状态更好的接；相同时选 nginx 现在实际指向的那个（edge_current_target）；两个都接或读不到时选
#       api。选中的是勉强的那个时记警告（§2.4 第 6 步第二行）。
#       返回 0  已输出；返回 1  查不了容器，什么都没输出
#
#   rollout_recreate <api|api-b|both> [outage]
#       脚本里唯一会重建接口的函数（§4「只有一个函数能重建接口容器」）。
#       api 或 api-b：它在运行（running、paused）时，nginx 的 /nginx-target 必须回答另一个，否则拒绝；
#       读不到回答就是指向不明。没在运行的不受这条限制。然后 edge_wait_old_workers（§2.3 第 2 步：
#       等到旧工作进程都退出，或到上限记警告）；它返回非零就不重建。再
#       `up -d --no-build --no-deps --force-recreate <它>`。
#       both：两个一起 `up -d --no-build --no-deps --force-recreate api api-b`，不等旧工作进程（没有流量
#       可保护）。两个都没在运行才执行；第二个参数是 outage 时，再放开给 §4 的第一个例外：只要两个都
#       不可用（rollout_state 不是 usable）也执行，记警告。outage 只能与 both 一起用。
#       之后在 BILLING_ROLLOUT_HEALTH_SECONDS 内等每个都换成了新容器且健康，再逐个直接检查，
#       通过的记进 ROLLOUT_PASSED。
#       返回 0  都等到健康且通过直接检查
#       返回 1  执行了 up，但 up 失败或有没通过的（ROLLOUT_PASSED 写明通过的）
#       返回 2  指向不明，没有执行 up：它在运行而 nginx 的指向读不到，或 edge_wait_old_workers 返回 2；
#               调用方停手，不再动任何接口
#       返回 3  拒绝执行，没有执行 up：参数不对、查不了容器、nginx 回答的不是另一个、例外条件不成立、
#               edge_wait_old_workers 返回 2 以外的非零
#
#   rollout_apis <deploy|rollback> <from_down 0|1> [serving]
#       换两个接口（§2.4 第 6 步）与回滚（§5）共用的入口。目标镜像经 BILLING_IMAGE 传给 compose。
#       from_down：这次部署是否从两个都没在跑开始，与 rollout_choose 在第 5 步同一刻判定（none 即 1）。
#       serving：部署时是第 5 步选定、已固定指向的接口（from_down 为 1 时不用给）；回滚时不看它，
#       按回滚开始时的状态重新选一次。
#       部署，from_down=0：先换另一个；它没通过就停，流量留在 serving。通过后重新检查它仍然可用，
#         切给它，再换 serving；serving 没通过就停，流量留在先换的那个。取消固定前把先换的那个再检查
#         一次，它变坏了就切到刚通过的 serving 并返回 1；否则 edge_unpin（核对别名）。
#       部署，from_down=1：rollout_recreate both。两个都通过就核对别名（不对就固定到 api、返回 1）；
#         只有一个通过就固定指向它并返回 1；都没通过返回 1。
#       回滚：BILLING_IMAGE 为空就是没有回滚版本，什么都不动、流量留在原处，返回 1。按镜像 ID 比较
#         （`docker image inspect` 解析 BILLING_IMAGE，演练模式同样适用）：已是回滚版本、可用、带别名
#         billing_api 的不重建，缺任何一项都重建。两个都没在跑时一起起；from_down=1 且两个都不可用时
#         两个一起强制重建（§4 第一个例外），之后只有一个通过就固定指向它，都没通过就不固定，都返回 1；
#         其余先固定指向重新选出的那个（两个都不可用时由勉强的那个接，§4 第二个例外），再按部署的
#         步骤换。
#       任何时候 edge 返回指向不明（2），或重建前、取消固定前读不到 nginx 的指向（rollout_recreate
#       返回 2），都立即停手，不再动任何接口。
#       返回 0  两个接口都通过（回滚时都是回滚版本）且两个都接
#       返回 1  失败：部署时调用方进入回滚；回滚时回滚没做完或没有回滚版本。流量留在通过过检查的那个
#               （两个都没通过时不固定）
#       返回 2  指向不明：调用方停手，不动接口、不回滚
#       返回 3  参数不对，什么都没动

_rollout_compose() {
    printf '%s\n' "${COMPOSE:-docker compose}"
}

# 输出整数秒：第一个参数不是非负整数时取第二个。
_rollout_seconds() {
    local value="$1"
    case "$value" in ''|*[!0-9]*) value="$2" ;; esac
    printf '%s\n' "$(( 10#$value ))"
}

_rollout_interval() {
    local value="${BILLING_ROLLOUT_POLL_SECONDS:-1}"
    case "$value" in ''|*[!0-9.]*) value=1 ;; esac
    printf '%s\n' "$value"
}

_rollout_is_api() {
    case "${1:-}" in
        api|api-b) return 0 ;;
    esac
    return 1
}

_rollout_other() {
    if [ "$1" = "api" ]; then
        printf '%s\n' api-b
    else
        printf '%s\n' api
    fi
}

_rollout_has() {
    case " $2 " in *" $1 "*) return 0 ;; esac
    return 1
}

# 输出 compose 项目名。读不到时返回非零。
_rollout_project() {
    local compose config project
    compose="$(_rollout_compose)"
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

# 输出一行「编号 状态 健康 镜像ID」：没有探针时健康是 `-`；容器不存在时是 `- missing - -`。
# 查不了时返回非零。不算 compose run 的一次性容器。
_rollout_container() {
    local project="$1" service="$2" ids id info
    ids="$(docker ps -a --no-trunc \
        --filter "label=com.docker.compose.project=${project}" \
        --filter "label=com.docker.compose.service=${service}" \
        --filter "label=com.docker.compose.oneoff=False" \
        --format '{{.ID}}' 2>/dev/null)" || return 1
    id="${ids%%$'\n'*}"
    if [ -z "$id" ]; then
        printf '%s\n' "- missing - -"
        return 0
    fi
    info="$(docker inspect --format \
        '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.Image}}' \
        "$id" 2>/dev/null)" || return 1
    [ -n "$info" ] || return 1
    printf '%s %s\n' "$id" "$info"
}

# 在运行：running，或 paused（卡死，nginx 仍会把请求派给它）。
_rollout_running() {
    case "$1" in
        running|paused) return 0 ;;
    esac
    return 1
}

# 容器在任一网络上带别名 billing_api 时返回 0。
_rollout_has_alias() {
    local out
    out="$(docker inspect --format \
        '{{range $name, $net := .NetworkSettings.Networks}}{{range $net.Aliases}}{{.}} {{end}}{{end}}' \
        "$1" 2>/dev/null)" || return 1
    out="${out//$'\n'/ }"
    _rollout_has billing_api "$out"
}

# 在容器里跑的直接检查。参数：路径、每个请求的上限（秒）。⚠️ 判据与 deploy.sh 的冒烟相同。
_rollout_probe_code() {
    printf '%s\n' 'import signal, sys, urllib.request
path, limit = sys.argv[1], max(1, int(sys.argv[2]))
signal.alarm(limit)
response = urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=limit)
body = response.read().decode("utf-8", "replace")
ok = response.status == 200 and (path != "/healthz/ai" or "\"data\":{\"status\":\"ok\"}" in body)
sys.exit(0 if ok else 1)'
}

_rollout_probe() {
    local service="$1" path="$2" compose limit
    compose="$(_rollout_compose)"
    limit="$(_rollout_seconds "${BILLING_ROLLOUT_CHECK_SECONDS:-}" 10)"
    [ "$limit" -ge 1 ] || limit=1
    $compose exec -T "$service" python -c "$(_rollout_probe_code)" "$path" "$limit" >/dev/null 2>&1
}

rollout_check() {
    local service="${1:-}"
    if ! _rollout_is_api "$service"; then
        log "check: unknown api '$service' (want api or api-b)"
        return 1
    fi
    if _rollout_probe "$service" /healthz && _rollout_probe "$service" /healthz/ai; then
        log "check: $service passed the direct check of /healthz and /healthz/ai"
        return 0
    fi
    log "check: $service did not pass the direct check of /healthz and /healthz/ai"
    return 1
}

rollout_state() {
    local service="${1:-}" project info status health
    if ! _rollout_is_api "$service"; then
        log "state: unknown api '$service' (want api or api-b)" >&2
        return 1
    fi
    if ! project="$(_rollout_project)"; then
        log "state: could not read the compose project name" >&2
        return 1
    fi
    if ! info="$(_rollout_container "$project" "$service")"; then
        log "state: could not inspect $service" >&2
        return 1
    fi
    read -r _ status health _ <<< "$info"
    case "$status" in
        running)
            if [ "$health" != "healthy" ]; then
                log "state: $service is running but its Docker health is $health" >&2
                printf '%s\n' degraded
            elif rollout_check "$service" >&2; then
                printf '%s\n' usable
            else
                printf '%s\n' degraded
            fi
            ;;
        paused)
            log "state: $service is paused" >&2
            printf '%s\n' degraded
            ;;
        *)
            log "state: $service is $status" >&2
            printf '%s\n' down
            ;;
    esac
    return 0
}

_rollout_rank() {
    case "$1" in
        usable) printf '%s\n' 2 ;;
        degraded) printf '%s\n' 1 ;;
        *) printf '%s\n' 0 ;;
    esac
}

# 按两个状态选接流量的接口（§2.4 第 6 步），输出 api、api-b 或 none。日志写到 stderr。
_rollout_pick() {
    local ra rb current
    ra="$(_rollout_rank "$1")"
    rb="$(_rollout_rank "$2")"
    if [ "$ra" = "0" ] && [ "$rb" = "0" ]; then
        printf '%s\n' none
        return 0
    fi
    if [ "$ra" -gt "$rb" ]; then
        printf '%s\n' api
        return 0
    fi
    if [ "$rb" -gt "$ra" ]; then
        printf '%s\n' api-b
        return 0
    fi
    current="$(edge_current_target)"
    log "rollout: api and api-b are both $1; nginx sends traffic to $current" >&2
    if [ "$current" = "api-b" ]; then
        printf '%s\n' api-b
    else
        printf '%s\n' api
    fi
}

rollout_choose() {
    local state_api state_api_b serving state
    state_api="$(rollout_state api)" || return 1
    state_api_b="$(rollout_state api-b)" || return 1
    serving="$(_rollout_pick "$state_api" "$state_api_b")"
    if [ "$serving" = "none" ]; then
        log "rollout: neither api nor api-b is running; there is no traffic to pin" >&2
    else
        if [ "$serving" = "api" ]; then state="$state_api"; else state="$state_api_b"; fi
        log "rollout: api is $state_api, api-b is $state_api_b; $serving serves" >&2
        if [ "$state" = "degraded" ]; then
            log "WARNING: rollout: neither api is usable; the degraded $serving keeps serving, because this deploy may be the fix" >&2
        fi
    fi
    printf '%s\n' "$serving"
}

# 输出 nginx 现在实际指向谁（both、api、api-b）。读不到就是指向不明：什么都不输出，返回 2。
# ⚠️ 不用 edge_current_target：它把读不到当成 both，这里要分开。
_rollout_target() {
    local answer
    if answer="$(_edge_read_target)"; then
        printf '%s\n' "$answer"
        return 0
    fi
    log "ERROR: rollout: could not read where nginx sends traffic; the traffic target of nginx is unknown" >&2
    return 2
}

rollout_recreate() {
    local which="${1:-}" outage="${2:-}" compose project services service info id status health
    local old="" running="" other current state timeout interval deadline pending left fresh
    local passed="" failed="" rc=0
    ROLLOUT_PASSED=""
    case "$which" in
        api|api-b) services="$which" ;;
        both) services="api api-b" ;;
        *)
            log "recreate: unknown api '$which' (want api, api-b or both); nothing has been recreated"
            return 3
            ;;
    esac
    if [ -n "$outage" ] && { [ "$which" != "both" ] || [ "$outage" != "outage" ]; }; then
        log "recreate: '$outage' is only allowed as 'outage' together with both; nothing has been recreated"
        return 3
    fi
    if ! project="$(_rollout_project)"; then
        log "recreate: could not read the compose project name; nothing has been recreated"
        return 3
    fi
    for service in $services; do
        if ! info="$(_rollout_container "$project" "$service")"; then
            log "recreate: could not inspect $service; nothing has been recreated"
            return 3
        fi
        read -r id status _ <<< "$info"
        old+=" $service=$id"
        if _rollout_running "$status"; then
            running+="${running:+ }$service"
        fi
    done

    # ⚠️ §4：正在接流量的容器不许重建。以 nginx 的回答为准，不以磁盘上的文件为准。
    if [ "$which" != "both" ]; then
        other="$(_rollout_other "$which")"
        if [ -n "$running" ]; then
            current="$(_rollout_target)" || rc=$?
            if [ "$rc" != "0" ]; then
                log "ERROR: recreate: not recreating $which: it is running and the traffic target of nginx is unknown"
                return 2
            fi
            if [ "$current" != "$other" ]; then
                log "ERROR: recreate: refusing to recreate $which: it is running and nginx sends traffic to $current, not only to $other"
                return 3
            fi
            log "recreate: nginx sends traffic only to $other, so $which can be recreated"
        fi
        edge_wait_old_workers || rc=$?
        if [ "$rc" != "0" ]; then
            log "ERROR: recreate: waiting for the old nginx workers failed ($rc); not recreating $which"
            if [ "$rc" = "2" ]; then
                return 2
            fi
            return 3
        fi
    elif [ -n "$running" ]; then
        if [ "$outage" != "outage" ]; then
            log "ERROR: recreate: refusing to recreate api and api-b together: $running is running"
            return 3
        fi
        for service in api api-b; do
            if ! state="$(rollout_state "$service")"; then
                log "ERROR: recreate: could not tell whether $service is usable; nothing has been recreated"
                return 3
            fi
            if [ "$state" = "usable" ]; then
                log "ERROR: recreate: refusing to recreate api and api-b together: $service is usable"
                return 3
            fi
        done
        log "WARNING: recreate: recreating api and api-b together although $running is running:" \
            "this deploy started with neither running and neither new api passed, so no good api serves (§4 exception)"
    fi

    if [ -n "${BILLING_IMAGE:-}" ]; then
        export BILLING_IMAGE
    fi
    compose="$(_rollout_compose)"
    log "recreate: recreating $services with ${BILLING_IMAGE:-the default image}"
    # shellcheck disable=SC2086
    if ! $compose up -d --no-build --no-deps --force-recreate $services; then
        log "recreate: compose up failed for $services"
        return 1
    fi

    timeout="$(_rollout_seconds "${BILLING_ROLLOUT_HEALTH_SECONDS:-}" 60)"
    interval="$(_rollout_interval)"
    deadline=$(( $(date +%s) + timeout ))
    pending="$services"
    log "recreate: waiting up to ${timeout}s for $services to become healthy"
    while :; do
        left=""
        for service in $pending; do
            id="-"
            status="unknown"
            health="-"
            if info="$(_rollout_container "$project" "$service")"; then
                read -r id status health _ <<< "$info"
            fi
            fresh=yes
            if [ "$id" = "-" ] || _rollout_has "$service=$id" "$old"; then
                fresh=no
            fi
            if [ "$fresh" = "yes" ] && [ "$status" = "running" ] && [ "$health" = "healthy" ]; then
                log "recreate: $service is healthy"
            else
                left+="${left:+ }$service"
            fi
        done
        pending="$left"
        [ -n "$pending" ] || break
        if [ "$(date +%s)" -ge "$deadline" ]; then
            log "recreate: $pending did not become healthy within ${timeout}s"
            break
        fi
        sleep "$interval"
    done

    for service in $services; do
        if ! _rollout_has "$service" "$pending" && rollout_check "$service"; then
            passed+="${passed:+ }$service"
        else
            failed+="${failed:+ }$service"
        fi
    done
    ROLLOUT_PASSED="$passed"
    if [ -z "$failed" ]; then
        return 0
    fi
    log "recreate: $failed did not pass${passed:+; $passed did}"
    return 1
}

# 已是回滚版本（镜像 ID 相同）、带别名 billing_api、可用时返回 0。
_rollout_current() {
    local service="$1" want="$2" project info id image state
    project="$(_rollout_project)" || return 1
    info="$(_rollout_container "$project" "$service")" || return 1
    read -r id _ _ image <<< "$info"
    if [ "$image" != "$want" ]; then
        log "rollback: $service runs image $image, not the rollback version $want"
        return 1
    fi
    if ! _rollout_has_alias "$id"; then
        log "rollback: $service is the rollback version but does not have the alias billing_api"
        return 1
    fi
    state="$(rollout_state "$service")" || state="unknown"
    if [ "$state" != "usable" ]; then
        log "rollback: $service is the rollback version but is $state"
        return 1
    fi
    log "rollback: $service is already the rollback version, usable and has the alias billing_api; not recreating it"
    return 0
}

# 两个都通过之后：核对别名，让两个都接。
_rollout_both_serve() {
    local current rc=0
    current="$(_rollout_target)" || rc=$?
    if [ "$rc" != "0" ]; then
        log "rollout: the traffic target of nginx is unknown; stopping"
        return 2
    fi
    if [ "$current" = "both" ]; then
        if edge_check_alias; then
            log "rollout: api and api-b both passed and both serve"
            return 0
        fi
        log "rollout: the alias billing_api is wrong; pinning traffic to api, which passed its checks"
        edge_set_target api || rc=$?
        if [ "$rc" = "2" ]; then
            return 2
        fi
        return 1
    fi
    edge_unpin "$current" || rc=$?
    case "$rc" in
        0)
            log "rollout: api and api-b both passed and both serve"
            return 0
            ;;
        2) return 2 ;;
    esac
    log "rollout: not unpinning; traffic stays on $current only"
    return 1
}

# 两个一起起（两个都没在跑；或 §4 的第一个例外）。
_rollout_together() {
    local mode="$1" outage="$2" rc=0 passed
    rollout_recreate both "$outage" || rc=$?
    case "$rc" in
        2) return 2 ;;
        3)
            log "$mode: api and api-b were not recreated"
            return 1
            ;;
    esac
    passed="$ROLLOUT_PASSED"
    case "$passed" in
        "api api-b")
            rc=0
            _rollout_both_serve || rc=$?
            return "$rc"
            ;;
        api|api-b)
            rc=0
            edge_set_target "$passed" || rc=$?
            if [ "$rc" = "2" ]; then
                return 2
            fi
            if [ "$rc" = "0" ]; then
                log "$mode: only $passed passed; traffic is pinned to it"
            else
                log "$mode: only $passed passed, and pinning traffic to it failed"
            fi
            return 1
            ;;
    esac
    log "$mode: neither api passed; traffic is not pinned"
    return 1
}

# 逐个换：先换另一个，验好后切过去，再换 serving，最后核对别名、取消固定。
_rollout_swap() {
    local mode="$1" serving="$2" want="$3" other rc=0 state replace_serving=yes pinned
    other="$(_rollout_other "$serving")"

    if [ "$mode" = "rollback" ] && _rollout_current "$other" "$want"; then
        :
    else
        rollout_recreate "$other" || rc=$?
        case "$rc" in
            0) ;;
            2) return 2 ;;
            *)
                log "$mode: $other failed or was not recreated; traffic stays on $serving"
                return 1
                ;;
        esac
    fi

    if [ "$mode" = "rollback" ] && _rollout_current "$serving" "$want"; then
        replace_serving=no
    fi

    if [ "$replace_serving" = "yes" ]; then
        # §2.4：切之前重新检查一次，它必须仍然可用。
        state="$(rollout_state "$other")" || state="unknown"
        if [ "$state" != "usable" ]; then
            log "$mode: $other is no longer usable ($state); not switching traffic to it, traffic stays on $serving"
            return 1
        fi
        rc=0
        edge_set_target "$other" || rc=$?
        case "$rc" in
            0) ;;
            2) return 2 ;;
            *)
                log "$mode: switching traffic to $other failed; traffic stays on $serving and $serving has not been recreated"
                return 1
                ;;
        esac
        rc=0
        rollout_recreate "$serving" || rc=$?
        case "$rc" in
            0) ;;
            2) return 2 ;;
            *)
                log "$mode: $serving failed or was not recreated; traffic stays on $other"
                return 1
                ;;
        esac
        pinned="$other"
    else
        pinned="$serving"
    fi

    # 取消固定前把先换好的那个再检查一次（§4 最后一条）。
    state="$(rollout_state "$other")" || state="unknown"
    if [ "$state" != "usable" ]; then
        if [ "$pinned" = "$other" ]; then
            log "$mode: $other went bad ($state) while $serving was being recreated; switching traffic to $serving, which just passed"
            rc=0
            edge_set_target "$serving" || rc=$?
            if [ "$rc" = "2" ]; then
                return 2
            fi
            return 1
        fi
        log "$mode: $other is not usable ($state); traffic stays on $serving only"
        return 1
    fi

    rc=0
    edge_unpin "$pinned" || rc=$?
    case "$rc" in
        0)
            log "$mode: api and api-b both passed and both serve"
            return 0
            ;;
        2) return 2 ;;
    esac
    log "$mode: not unpinning; traffic stays on $pinned only"
    return 1
}

rollout_apis() {
    local mode="${1:-}" from_down="${2:-}" serving="${3:-}" want state_api state_api_b state rc=0
    case "$mode" in
        deploy|rollback) ;;
        *)
            log "rollout: unknown mode '$mode' (want deploy or rollback); nothing has been changed"
            return 3
            ;;
    esac
    case "$from_down" in
        0|1) ;;
        *)
            log "rollout: from_down must be 0 or 1, got '$from_down'; nothing has been changed"
            return 3
            ;;
    esac

    if [ "$mode" = "deploy" ]; then
        if [ "$from_down" = "1" ]; then
            log "deploy: neither api was running; starting api and api-b together"
            _rollout_together deploy "" || rc=$?
            return "$rc"
        fi
        if ! _rollout_is_api "$serving"; then
            log "deploy: the api that serves must be api or api-b, got '$serving'; nothing has been changed"
            return 3
        fi
        log "deploy: $serving serves; recreating $(_rollout_other "$serving") first"
        _rollout_swap deploy "$serving" "" || rc=$?
        return "$rc"
    fi

    if [ -z "${BILLING_IMAGE:-}" ]; then
        log "rollback: there is no rollback version; not rolling back, traffic stays where it is"
        return 1
    fi
    if ! want="$(docker image inspect --format '{{.Id}}' "$BILLING_IMAGE" 2>/dev/null)" || [ -z "$want" ]; then
        log "rollback: the rollback version $BILLING_IMAGE is not on this host; not rolling back, traffic stays where it is"
        return 1
    fi
    want="${want%%$'\n'*}"
    log "rollback: rolling api and api-b back to $BILLING_IMAGE ($want)"
    if ! state_api="$(rollout_state api)" || ! state_api_b="$(rollout_state api-b)"; then
        log "rollback: could not inspect api and api-b; not touching either"
        return 1
    fi
    log "rollback: api is $state_api, api-b is $state_api_b"

    if [ "$state_api" = "down" ] && [ "$state_api_b" = "down" ]; then
        log "rollback: neither api is running; starting api and api-b together"
        _rollout_together rollback "" || rc=$?
        return "$rc"
    fi
    if [ "$from_down" = "1" ] && [ "$state_api" != "usable" ] && [ "$state_api_b" != "usable" ]; then
        log "rollback: this deploy started with neither api running and neither new api is usable; recreating both together"
        _rollout_together rollback outage || rc=$?
        return "$rc"
    fi
    if _rollout_current api "$want" && _rollout_current api-b "$want"; then
        _rollout_both_serve || rc=$?
        return "$rc"
    fi

    serving="$(_rollout_pick "$state_api" "$state_api_b")"
    if [ "$serving" = "api" ]; then state="$state_api"; else state="$state_api_b"; fi
    log "rollback: $serving serves; recreating $(_rollout_other "$serving") first"
    if [ "$state" = "degraded" ]; then
        log "WARNING: rollback: neither api is usable; the degraded $serving keeps serving (§4 exception)"
    fi
    edge_set_target "$serving" || rc=$?
    case "$rc" in
        0) ;;
        2) return 2 ;;
        *)
            log "rollback: pinning traffic to $serving failed; not touching either api"
            return 1
            ;;
    esac
    rc=0
    _rollout_swap rollback "$serving" "$want" || rc=$?
    return "$rc"
}
