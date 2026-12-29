#!/usr/bin/env bash
#
# 把一个指定 commit 的镜像部署到生产栈（spec §99、§98.1；T0.9）。
#
# ⚠️ **逻辑放在这个脚本里、不放在 workflow 的 YAML 里**，理由只有一个：
# YAML 里的部署步骤**没有任何办法在生产之外跑一遍**，而这段逻辑恰恰是最不该
# 第一次就在生产上验的东西（迁移、健康等待、回滚）。脚本可以在本地栈上整套跑通。
#
# 用法：
#     deploy/deploy.sh <image-tag>
#
# `<image-tag>` 必须是不可变标签（commit SHA）。⚠️ 拒绝 `latest` —— §99 要求
# 「immutable image tags identify the exact commit」，而用 latest 的话「线上跑的是
# 哪个 commit」没有答案，回滚也无从谈起（回到哪一个 latest？）。
#
# 需要的环境变量（生产上由宿主机的 .env 提供，不进仓库）：
#     BILLING_IMAGE_REPO          例如 ghcr.io/<owner>/<repo>
#     BILLING_FRONTEND_IMAGE_REPO 例如 ghcr.io/<owner>/<repo>-frontend
#     BILLING_ALLOW_OUTAGE        1 表示可以中断 AI（workflow 只在手动触发时传）：MySQL、边缘 nginx、
#                                 项目网络的定义变了时才会重建它们，否则拒绝部署
#     以及 .env 里那些数据库口令等（见 .env.example）
#
# 整个顺序与每一步失败时的走向见 docs/design/ZERO-DOWNTIME-DEPLOY.md §2.4、§5。

set -euo pipefail

TAG="${1:-}"
COMPOSE="${BILLING_COMPOSE:-docker compose}"
# 健康等待的上限。⚠️ 比所有 healthcheck 的 start_period 都长：celery-beat 那个
# 就要 90 秒（它必须等过一个调度周期，见 docker-compose.yml）。
HEALTH_TIMEOUT_SECONDS="${BILLING_HEALTH_TIMEOUT_SECONDS:-180}"
SMOKE_URL="${BILLING_SMOKE_URL:-http://127.0.0.1:${BILLING_HTTP_PORT:-8080}}"
# 每个镜像仓库在本机保留几个版本。⚠️ 至少要 2：当前这个，加上回滚目标。
# 默认 3 多留一个缓冲，让「回滚之后再回滚」也还有落脚点。
IMAGE_KEEP="${BILLING_IMAGE_KEEP:-3}"
# 「上一个成功部署的是哪个 commit」落盘的地方。
#
# ⚠️ **出事那天要用它填 workflow_dispatch 的 `ref`。**在此之前，唯一的来源是
# `docker compose ps` 里正在跑的那个标签 —— 而需要回滚的时候，正在跑的恰恰就是
# 坏的那一个。`git log` 也答不了：`main` 上最新那条未必部署过。
DEPLOY_STATE="${BILLING_DEPLOY_STATE_FILE:-./.last-good-deploy}"
# 部署成功后把两个镜像钉在这里（见 pin_deployed_images）。
ENV_FILE="${BILLING_ENV_FILE:-.env}"

log() { printf '%s  %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() { log "ERROR: $*"; exit 1; }

# 会动 Redis、数据库、边缘 nginx、网络与两个接口的命令都在这几个文件里，本脚本只排顺序
# （docs/design/ZERO-DOWNTIME-DEPLOY.md §2.4、§2.8）。
LIB="$(dirname "${BASH_SOURCE[0]}")/lib"
# shellcheck source=deploy/lib/infra.sh
source "$LIB/infra.sh"
# shellcheck source=deploy/lib/edge.sh
source "$LIB/edge.sh"
# shellcheck source=deploy/lib/rollout.sh
source "$LIB/rollout.sh"
# shellcheck source=deploy/lib/migration_compat.sh
source "$LIB/migration_compat.sh"

# 回滚要看的进度。第 3～5 步会改它们。
REPLACE_NETWORK=0      # 这次要换项目网络
OLD_CONTAINERS=""      # 换网络之前就有的容器
MIGRATION_STARTED=0    # 已经开始跑迁移
FROM_DOWN=""           # 1 是换接口之前两个接口都没在跑，0 是有在跑的；还没走到那里时为空

# ⚠️ 与 backup.sh、restore_verify.sh 同一条：字面解析 `.env`，**不 source**。
env_value() {
    [ -f "$ENV_FILE" ] || return 0
    sed -n "s/^${1}=//p" "$ENV_FILE" | head -1
}

# 记下这一次成功部署。⚠️ 只在**健康检查与冒烟都过了之后**调用：
# 记早了的话，一次失败的部署会把「上一个好的」覆盖成那个坏的。
record_last_good() {
    local now tmp
    now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    tmp="${DEPLOY_STATE}.tmp"
    # ⚠️ 先写临时文件再 `mv`：直接覆写时，写到一半被打断就留下一个残缺的记录，
    # 而它恰恰是出事时唯一的依据。
    {
        printf 'tag=%s\n' "$TAG"
        printf 'api_image=%s\n' "${BILLING_IMAGE:-}"
        printf 'frontend_image=%s\n' "${BILLING_FRONTEND_IMAGE:-}"
        printf 'deployed_at=%s\n' "$now"
    # ⚠️ `2>/dev/null` 必须写在 `>` **前面**。重定向按从左到右建立，写在后面时
    # 「目录不存在」那条报错是 shell 在建立 `>` 的当场打出来的，还没轮到它 ——
    # 于是一次成功的部署日志里会平白多出一行 shell 报错。用例真踩到过。
    } 2>/dev/null > "$tmp" && mv -f "$tmp" "$DEPLOY_STATE" 2>/dev/null \
        || { log "WARNING: could not record the last good deploy at $DEPLOY_STATE"; return 0; }
    # 再追加一行历史：回滚目标本身也坏掉时，要往前再找一个。
    printf '%s %s\n' "$now" "$TAG" >> "${DEPLOY_STATE}-history" 2>/dev/null || true
    log "recorded as the last good deploy: $TAG"
    return 0
}

# 把这一次部署的两个镜像钉进 `.env`，让之后**手工**的 `docker compose up -d` 也用它们。
#
# ⚠️ 没有这一步的话，镜像名只在本脚本运行期间 export 着。部署结束后手工起栈（改了
# `.env` 之后最常见），compose 回落到 `acuven-billing-hub:local` —— VPS 上没有这个
# 镜像，于是转头**在 VPS 上现场构建**。compose 自动读的 env 文件只有 `.env`
# （在 `.env` 里写 `COMPOSE_ENV_FILES` 不生效，本地实测过），所以只能写在这里。
# 本脚本 export 的值优先于 `.env`，下一次部署与回滚都不受这两行影响。
#
# ⚠️ `.env` 装着口令：只动这两个键，其余行逐字保留；先写临时文件再 `mv`，
# 临时文件由 `cp -p` 得来，权限跟原文件一致。写坏一半比不写糟得多。
pin_deployed_images() {
    # 演练模式没有拉镜像，没有可钉的东西
    [ -n "${BILLING_IMAGE_REPO:-}" ] || return 0
    local tmp="${ENV_FILE}.deploy-tmp"
    if cp -p "$ENV_FILE" "$tmp" 2>/dev/null && {
        grep -v -e '^BILLING_IMAGE=' -e '^BILLING_FRONTEND_IMAGE=' "$ENV_FILE" || true
        printf 'BILLING_IMAGE=%s\n' "$BILLING_IMAGE"
        printf 'BILLING_FRONTEND_IMAGE=%s\n' "$BILLING_FRONTEND_IMAGE"
    } 2>/dev/null > "$tmp" && mv -f "$tmp" "$ENV_FILE" 2>/dev/null; then
        log "pinned the deployed images in $ENV_FILE"
    else
        rm -f "$tmp" 2>/dev/null || true
        # ⚠️ 和 record_last_good 一样只是警告：部署本身已经健康、冒烟也过了。
        # 但要说清后果 —— `.env` 里留着的是**上一次**的镜像，手工起栈会悄悄退回去。
        log "WARNING: could not pin the deployed images in $ENV_FILE;" \
            "a manual 'docker compose up' would run the previous images — re-run deploy/deploy.sh $TAG instead"
    fi
    return 0
}

# 把本项目两个镜像仓库里过老的版本删掉，只留最近 IMAGE_KEEP 个。
#
# ⚠️ **这件事 `docker image prune -f` 做不到。**那条命令只清悬空（无标签）镜像，
# 而每次部署拉进来的都是带 commit SHA 标签的 —— 它永远不会被清掉。2026-09-16 在
# 生产上实测这个漏洞的后果：攒了 8 个版本的 api + frontend 镜像，只有 1 个在跑，
# 占掉约 2.4 GB；根分区已到 68%（告警线 80%，见 monitor.sh）。
# 磁盘写满时 MySQL 直接停止写入，所以保留窗口必须是**有界**的。
#
# ⚠️ 清理失败绝不能让一次成功的部署变成失败 —— 出错只记日志，不改退出码。
prune_old_images() {
    local in_use repo img stale keep zeros digits
    # 演练模式（BILLING_IMAGE_REPO 未设）下不知道仓库名，什么都不动。
    [ -n "${BILLING_IMAGE_REPO:-}" ] || return 0
    case "$IMAGE_KEEP" in ''|*[!0-9]*) return 0 ;; esac

    # ⚠️ **必须 `10#` 强制十进制。**带前导零的值（人写 `08` 是想要 8）能过
    # 上面那一条「只有数字」与下面的 `-ge`（`test` 按十进制读），但 bash 的**算术
    # 展开**把它当八进制：`$(( 08 + 1 ))` 报 value too great for base。
    #
    # ⚠️ 实测的后果比「部署变红」**更难查**：碍于算术展开出错，bash 把函数
    # 惄无声息地提前结束并**返回 0**，于是 `set -e` 不会触发 —— 清理根本没做，
    # 而部署日志里除了一行 stderr 什么异常都看不出来。守卫用例因此钉的是
    # **stderr 为空**，不是退出码。
    #
    # `010` 又是另一种坏法：不报错，**静默地**变成 8。两处各自解析同一个值
    # 是问题的根，所以只解析一次，后面统一用 `keep`。（Codex 审查 PR #62 R2）
    keep=$(( 10#$IMAGE_KEEP ))

    # ⚠️ **得查回绕。**bash 的整数是 64 位且溢出不报错，而回绕的结果可以是
    # 一个**很小的正数**：`10#18446744073709551619` 就是 `3`。于是一个「想多留点」
    # 的配置反而变成只留 3 个，**真的去删镜像** —— 这是这个函数里唯一一类
    # 不可逆的后果，宁可不清也不能删错。（Codex 审查 PR #62 R3 指出；
    # 上一轮自查只抽样了两个大数，恰好都落在安全的一边，结论下错了。）
    #
    # 判法是**往返比对**，不是拍一个上限：把解析结果跟「去掉前导零的原值」
    # 比一次，只要解析丢了信息就不清。这样不用拿一个拍脑袋的数当阈值，
    # 也能连回绕成负数那一种一并拦下。
    zeros="${IMAGE_KEEP%%[!0]*}"      # 前导零（全零时就是它自己）
    digits="${IMAGE_KEEP#"$zeros"}"
    [ -n "$digits" ] || digits=0
    [ "$keep" = "$digits" ] || return 0

    # ⚠️ 少于 2 就没有回滚目标了。配歪了宁可不清，也不能把能回滚的版本删掉。
    [ "$keep" -ge 2 ] || return 0

    # ⚠️ 被**任何**容器引用的镜像都不能动，包括已退出的容器和本栈之外的容器
    # （这台机器上还跑着别的项目）。在用的镜像 docker 自己会拒绝删，但那会在部署
    # 日志里留下一串吓人的报错 —— 先排除掉，日志才有信噪比。
    # ⚠️ 必须 `tr` 成**一行**：下面用 `case " $in_use "` 做整词匹配，而多行字符串里
    # 每个镜像后面跟的是换行不是空格 —— 那个 pattern 永远匹配不上，此刻
    # 排除在用镜像这道防线形同虚设（2026-09-16 写这个函数时真踩了）。
    in_use="$(docker ps -a --format '{{.Image}}' 2>/dev/null | tr '\n' ' ' || true)"

    for repo in "$BILLING_IMAGE_REPO" "${BILLING_FRONTEND_IMAGE_REPO:-${BILLING_IMAGE_REPO}-frontend}"; do
        # ⚠️ 按 CreatedAt 显式排序，不靠 `docker images` 的默认顺序 —— 默认确实是新的
        # 在前，但那是没有文档保证的实现细节，而排错了就会删掉在跑的版本。
        # CreatedAt 的前缀是 `YYYY-MM-DD HH:MM:SS`，字典序即时间序。
        #
        # ⚠️ 用 `awk 'NR > k'` 而不是 `tail -n "+$(( keep + 1 ))"`：后者多一次加法，
        # 而 `keep` 取到 2^63-1 时那个加法溢出成负数，`tail` 报
        # invalid number of lines 到 stderr。上面的往返比对拦不住它 —— 2^63-1
        # 本身是合法十进制。**干脆把这个加法去掉**，awk 按浮点比大小，
        # 大到离谱的 k 只是一行都不输出。（awk 本脚本 wait_for_health 已在用。）
        #
        # ⚠️ **先收进变量、带 `|| true`，不能直接把管道接给 `while`。**本脚本开着
        # `set -euo pipefail`：枚举这一步任一环节出错，整条管道就是非零，于是
        # `set -e` 把一次**健康检查与冒烟都已经过了**的部署扔成失败，CD 变红。
        # （Codex 审查 PR #62 指出；已用假 docker 复现：修之前函数后面的语句
        # 根本执行不到，脚本直接 exit 1。）
        stale="$(
            docker images --filter "reference=${repo}:*" \
                          --format '{{.CreatedAt}}	{{.Repository}}:{{.Tag}}' 2>/dev/null \
                | sort -r \
                | awk -v k="$keep" 'NR > k' \
                | cut -f2 \
                || true
        )"
        [ -n "$stale" ] || continue

        while read -r img; do
            [ -n "$img" ] || continue
            # ⚠️ 这一次的标签与回滚目标额外再挡一道。正常情况下它们就落在最近
            # keep 个里，但「回滚到一个很旧的版本」会让回滚目标掉出窗口。
            case " $in_use " in *" $img "*) continue ;; esac
            if [ "$img" = "${repo}:${TAG}" ] \
                || [ "$img" = "$PREVIOUS_IMAGE" ] \
                || [ "$img" = "${PREVIOUS_FRONTEND_IMAGE:-}" ]; then
                continue
            fi
            log "removing old image $img"
            docker image rm "$img" >/dev/null 2>&1 \
                || log "could not remove $img; leaving it in place"
        done <<< "$stale"
    done

    # ⚠️ 显式 `return 0`，不让函数的退出码取决于最后一句碰巧是什么。
    # 这个函数在「部署已经成功」之后才跑，**它的成败不是部署的成败**。
    return 0
}

# 上次成功部署的记录里的一项；没有记录时输出空。
state_value() {
    [ -f "$DEPLOY_STATE" ] || return 0
    sed -n "s/^${1}=//p" "$DEPLOY_STATE" | head -1
}

# 本栈全部容器的编号，停着的也算，不算 compose run 的一次性容器。查不了时返回非零。
# ⚠️ 不用 `compose ps -a`：它会把一次性容器也列出来。
stack_containers() {
    local project
    project="$(_infra_project)" || return 1
    docker ps -a --no-trunc \
        --filter "label=com.docker.compose.project=${project}" \
        --filter "label=com.docker.compose.oneoff=False" \
        --format '{{.ID}}'
}

# 某个服务的容器用的镜像名，停着的也算；没有容器时输出空，查不了时返回非零。
container_image() {
    local project images
    project="$(_infra_project)" || return 1
    images="$(docker ps -a --no-trunc \
        --filter "label=com.docker.compose.project=${project}" \
        --filter "label=com.docker.compose.service=${1}" \
        --filter "label=com.docker.compose.oneoff=False" \
        --format '{{.Image}}')" || return 1
    printf '%s\n' "${images%%$'\n'*}"
}

# 第 3 步：对这次检出的 nginx 配置跑一遍 `nginx -t`，不碰正在跑的那个容器。
#
# ⚠️ 用不接任何网络的一次性容器，不经 `compose run`：后者会去动项目网络。镜像与挂载从合并后的
# compose 配置里取，和真正要跑的 billing_nginx 是同一份，不写死。主机上有 python3。
# ⚠️ 合并后的配置里有口令，只经管道交给 python3，不进变量也不进日志。
check_edge_config() {
    local spec line image="" mounts=()
    # shellcheck disable=SC2016
    spec="$($COMPOSE config --format json 2>/dev/null | python3 -c '
import json, sys
service = json.load(sys.stdin)["services"]["billing_nginx"]
print(service["image"])
for mount in service.get("volumes", []):
    if mount["type"] in ("bind", "volume"):
        read_only = ":ro" if mount.get("read_only") else ""
        print(mount["source"] + ":" + mount["target"] + read_only)
')" || { log "could not read billing_nginx from the compose configuration"; return 1; }
    while IFS= read -r line; do
        line="${line%$'\r'}"
        [ -n "$line" ] || continue
        if [ -z "$image" ]; then image="$line"; else mounts+=(-v "$line"); fi
    done <<< "$spec"
    [ -n "$image" ] || { log "billing_nginx has no image in the compose configuration"; return 1; }
    docker run --rm --network none "${mounts[@]}" --entrypoint nginx "$image" -t
}

# 等待指定的服务全部变成 healthy。
# ⚠️ 逐个核对名字：没起来的容器不会出现在 `ps` 里，只看列出来的那些会把「少了一个」当成就绪。
wait_for_health() {
    local deadline listing service bad
    deadline=$(( $(date +%s) + HEALTH_TIMEOUT_SECONDS ))
    while :; do
        listing="$($COMPOSE ps --format '{{.Service}} {{.Health}}' "$@" 2>/dev/null || true)"
        listing=$'\n'"${listing//$'\r'/}"$'\n'
        bad=""
        for service in "$@"; do
            [[ "$listing" == *$'\n'"$service healthy"$'\n'* ]] || bad+=" $service"
        done
        [ -n "$bad" ] || return 0
        [ "$(date +%s)" -lt "$deadline" ] || break
        log "waiting on:$bad"
        sleep "${BILLING_INFRA_POLL_SECONDS:-5}"
    done
    log "not healthy within ${HEALTH_TIMEOUT_SECONDS}s:$bad"
    return 1
}

# 第 7 步：接口以外、用我们自己镜像的服务。
# ⚠️ 必须写明服务名并带 --no-deps：不带服务名的 `up -d` 会同时重建两个接口，AI 就断了。
replace_others() {
    log "replacing the worker, beat and the frontend"
    $COMPOSE up -d --no-build --no-deps celery-worker celery-beat frontend \
        || { log "compose up failed for the worker, beat or the frontend"; return 1; }
    wait_for_health celery-worker celery-beat frontend
}

# 第 5 步的动作部分：让边缘 nginx 跑新配置，并把流量固定在 $1（none 就是两个都接）。
# 返回 0 做到了；1 没做到，指向没变；2 指向不明。
prepare_edge() {
    local target="$1" rc=0
    [ "$target" != "none" ] || target=both
    if infra_edge_nginx_stays; then
        edge_update_config "$target" || rc=$?
        case "$rc" in
            0) ;;
            2) return 2 ;;
            *) return 1 ;;
        esac
        infra_ensure_edge_nginx || return 1
        return 0
    fi
    # 它没在跑，或定义变了、要重建：先写好文件，让它一启动就读到固定指向。
    edge_write_target "$target" || return 1
    infra_ensure_edge_nginx || return 1
    edge_confirm_target "$target" || return 2
}

# 第 4 步的失败（§2.4）。AI 没断就停在这里，旧版本照跑；断着就不能这样退出。不返回。
step4_failed() {
    if ! infra_ai_down; then
        die "$1; the application containers are untouched"
    fi
    if [ -z "$PREVIOUS_IMAGE" ]; then
        die "$1; AI is down and there is no rollback version; leaving the stack up for inspection"
    fi
    log "$1; AI is down, so starting everything on the rollback version"
    roll_back
}

# 把全部服务换回回滚版本（§2.4、§5）。只换镜像，不恢复旧的服务定义，也不跑迁移。
# 每个服务都要试着拉起，前一个失败不挡后一个。不返回：回滚成功也以**非零**退出，因为这次部署
# 没有成功，「这个 commit 上不了线」这件事不能被绿色掩盖。
roll_back() {
    local failed="" id now old_left=0 serving rc=0
    log "rolling back to $PREVIOUS_IMAGE"
    export BILLING_IMAGE="$PREVIOUS_IMAGE"
    if [ -n "$PREVIOUS_FRONTEND_IMAGE" ]; then
        export BILLING_FRONTEND_IMAGE="$PREVIOUS_FRONTEND_IMAGE"
        log "rolling the frontend back to $PREVIOUS_FRONTEND_IMAGE"
    else
        # 演练模式下没有仓库名，推不出来。**说出来**，不要让人以为整栈都回去了。
        log "WARNING: no previous frontend image is known; the frontend stays on $TAG"
    fi

    # 换网络换到一半：留着的旧容器会丢掉服务名，彼此解析不到，所以先再删一次。
    if [ "$REPLACE_NETWORK" = "1" ]; then
        now="$(stack_containers)" || now="$OLD_CONTAINERS"
        for id in $OLD_CONTAINERS; do
            case " ${now//$'\n'/ } " in *" $id "*) old_left=1 ;; esac
        done
        if [ "$old_left" = "1" ]; then
            log "containers from before the network change are still there; stopping and removing them again"
            { $COMPOSE stop && $COMPOSE rm -f; } || failed+=" old-containers"
        fi
    fi

    infra_start_redis || failed+=" redis"
    infra_ensure_mysql || failed+=" mysql"
    if serving="$(rollout_choose)"; then
        if [ -z "$FROM_DOWN" ]; then
            FROM_DOWN=0
            [ "$serving" != "none" ] || FROM_DOWN=1
        fi
        prepare_edge "$serving" || { rc=$?; failed+=" billing_nginx"; }
    else
        rc=2
        failed+=" billing_nginx"
    fi
    if [ "$rc" = "2" ]; then
        log "it is unknown where the edge proxy sends traffic; not touching the apis"
        failed+=" apis"
    else
        rollout_apis rollback "$FROM_DOWN" || failed+=" apis"
    fi
    replace_others || failed+=" worker/beat/frontend"

    if [ -z "$failed" ]; then
        die "rolled back to $PREVIOUS_IMAGE; the deploy of $TAG failed"
    fi
    if [ "$MIGRATION_STARTED" = "1" ]; then
        log "migrations of $TAG have been started, so an older version may not know the current schema version: fix forward and deploy again"
    else
        log "no migration has run: trigger the Deploy workflow manually for the previous version"
    fi
    die "the rollback did not finish (failed:$failed) — manual intervention required"
}

# --------------------------------------------------------------------------
# 0. 参数检查
# --------------------------------------------------------------------------

[ -n "$TAG" ] || die "usage: deploy/deploy.sh <image-tag>"

case "$TAG" in
    latest|main|master|"")
        # ⚠️ 不是洁癖：可变标签会让「线上是哪个 commit」变成一个没有答案的问题。
        die "refusing a mutable tag '$TAG'; pass the commit SHA (spec §99)"
        ;;
esac

# --------------------------------------------------------------------------
# 0.5 主机级部署锁：同一台主机上的各项目部署一个接一个跑
# --------------------------------------------------------------------------
#
# 约定登记在基础设施仓库 README「部署串行化」，见 docs/deployment.md §9.9。
# 起因：另一个项目部署成功后的 image prune 恰好落在本项目拉镜像的几秒里，containerd 报
# content digest not found / failed to extract layer（2026-10-27、11-03、11-14 三次）。
# 锁覆盖整个脚本：prune 与回滚也在锁内。进程退出（含 die）时由内核释放。
# ⚠️ 必须排在第 1 步之前：等锁超时要落在「任何改动之前」，和拉取失败是同一种语义。
DEPLOY_LOCK="${ACUVEN_DEPLOY_LOCK:-/run/lock/acuven-deploy.lock}"
DEPLOY_LOCK_WAIT="${ACUVEN_DEPLOY_LOCK_WAIT:-300}"
command -v flock >/dev/null || die "flock is not installed; nothing has been changed"
# 先试追加写；文件属于别的用户时（protected_regular）退回只读打开，flock 对只读描述符同样有效。
# ⚠️ `2>/dev/null` 必须用花括号包住：`exec` 不带命令时，写在它后面的重定向作用于整个 shell，
# 之后 compose pull、迁移的报错就全从部署日志里消失了（本地实测）。
{ exec 9>>"$DEPLOY_LOCK"; } 2>/dev/null || { exec 9<"$DEPLOY_LOCK"; } 2>/dev/null \
    || die "cannot open the host deploy lock $DEPLOY_LOCK; nothing has been changed"
if ! flock -n 9; then
    log "another deploy holds the host lock ($(head -1 "$DEPLOY_LOCK" 2>/dev/null || echo unknown)); waiting up to ${DEPLOY_LOCK_WAIT}s"
    flock -w "$DEPLOY_LOCK_WAIT" 9 \
        || die "the host deploy lock was not free within ${DEPLOY_LOCK_WAIT}s; nothing has been changed (re-run this job)"
fi
# 尽力写下持锁方，给排队的人看；写不进去不影响部署。
printf '%s %s pid=%s since=%s\n' "ai_billing_hub" "$TAG" "$$" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" 2>/dev/null >"$DEPLOY_LOCK" || true
log "holding the host deploy lock"

# --------------------------------------------------------------------------
# 1. 定下回滚版本，取镜像
# --------------------------------------------------------------------------
#
# ⚠️ 这一步必须在**任何改动之前**做。在别处记（比如部署成功后再记）的话，
# 第一次失败的部署就没有可回滚的目标了。
#
# 回滚版本只有一个，后端各服务与前端都用它：上次成功部署的记录。没有记录、或记录里没有镜像名
# （演练模式写的）时，取 api 容器的镜像，停着的也算。⚠️ 不能直接取「正在跑的那个」：上次部署
# 中途断开的话，正在跑的可能就是没验完的那一版。

PREVIOUS_IMAGE="$(state_value api_image)"
PREVIOUS_FRONTEND_IMAGE="$(state_value frontend_image)"
if [ -n "$PREVIOUS_IMAGE" ]; then
    log "rollback version, from the last good deploy: $PREVIOUS_IMAGE"
else
    PREVIOUS_IMAGE="$(container_image api)" || die "could not inspect the api container; nothing has been changed"
    PREVIOUS_FRONTEND_IMAGE=""
    if [ -n "$PREVIOUS_IMAGE" ]; then
        log "no last good deploy on record; rollback version, from the api container: $PREVIOUS_IMAGE"
    else
        log "no last good deploy on record and no api container (first deploy) — there is no rollback version"
    fi
fi
# ⚠️ **前端必须跟着一起回滚。**前端是独立的镜像，只换回后端的话，栈会停在「后端旧、前端新」——
# 两个容器都健康、没有任何报错，只有用户点到某个新页面才发现它在打一个不存在的接口。
# 两个镜像同一个 commit 构建，所以记录里没有前端时按后端那一版的标签推。
if [ -n "$PREVIOUS_IMAGE" ] && [ -z "$PREVIOUS_FRONTEND_IMAGE" ]; then
    if [ -n "${BILLING_IMAGE_REPO:-}" ]; then
        PREVIOUS_FRONTEND_IMAGE="${BILLING_FRONTEND_IMAGE_REPO:-${BILLING_IMAGE_REPO}-frontend}:${PREVIOUS_IMAGE##*:}"
    else
        PREVIOUS_FRONTEND_IMAGE="$(container_image frontend)" \
            || die "could not inspect the frontend container; nothing has been changed"
    fi
fi

if [ -n "${BILLING_IMAGE_REPO:-}" ]; then
    export BILLING_IMAGE="${BILLING_IMAGE_REPO}:${TAG}"
    export BILLING_FRONTEND_IMAGE="${BILLING_FRONTEND_IMAGE_REPO:-${BILLING_IMAGE_REPO}-frontend}:${TAG}"
    log "pulling $BILLING_IMAGE"
    $COMPOSE pull --quiet api frontend || die "pull failed; nothing has been changed yet"
else
    # 本地演练：用已经构建好的镜像，跳过 registry。
    # ⚠️ 这条路**只用于在本地验证这个脚本自己的逻辑**，生产上 BILLING_IMAGE_REPO
    # 一定是设着的（CD 传进来）。
    log "BILLING_IMAGE_REPO is unset — using locally built images (rehearsal mode)"
fi
# ⚠️ 回滚的镜像现在就要在本机：等到要回滚时才发现拉不下来，AI 可能已经断着了。
for image in $PREVIOUS_IMAGE $PREVIOUS_FRONTEND_IMAGE; do
    docker image inspect "$image" >/dev/null 2>&1 && continue
    log "pulling the rollback version $image"
    docker pull --quiet "$image" \
        || die "could not pull the rollback version $image; nothing has been changed yet"
done

# --------------------------------------------------------------------------
# 2. 看上次有没有残留（只读；文件留到第 5 步按统一的规则处理）
# --------------------------------------------------------------------------

if [ -e deploy/nginx/runtime/api-target.inc ]; then
    log "WARNING: deploy/nginx/runtime/api-target.inc is left over: the previous deploy did not finish and only one api may be serving"
fi

# --------------------------------------------------------------------------
# 3. 动手前的检查：任一不通过就停，什么都没动
# --------------------------------------------------------------------------

# 数据库账号拆分（设计闸门 #881 v3 §2「接线」）：常驻服务用只有 DML 的运行账号，
# 迁移账号（`BILLING_MYSQL_USER`）只在第 4 步那一次性的迁移容器里用。
# ⚠️ 口令只从 `.env` 读进本进程的环境，经 `-e 变量名` 传给容器，不出现在 docker 命令行与日志里。
# ⚠️ 在这里读而不是用到时才读：换网络时第 4 步一开头就停整栈，缺一个值不该等到那之后才发现。
ROOT_PASSWORD="$(env_value BILLING_MYSQL_ROOT_PASSWORD)"
[ -n "$ROOT_PASSWORD" ] || die "BILLING_MYSQL_ROOT_PASSWORD is not set in $ENV_FILE; nothing has been changed"
MIGRATION_USER="$(env_value BILLING_MYSQL_USER)"
MIGRATION_USER="${MIGRATION_USER:-billing}"
MIGRATION_PASSWORD="$(env_value BILLING_MYSQL_PASSWORD)"
[ -n "$MIGRATION_PASSWORD" ] || die "BILLING_MYSQL_PASSWORD is not set in $ENV_FILE; nothing has been changed"
DATABASE="$(env_value BILLING_MYSQL_DATABASE)"
DATABASE="${DATABASE:-billing}"
RUNTIME_USER="$(env_value BILLING_MYSQL_RUNTIME_USER)"
RUNTIME_USER="${RUNTIME_USER:-billing_app}"

# ⚠️ 运行账号配成迁移账号，常驻服务就又拿回了 DDL。db-runtime-account 的授权核对也会拦下，
# 这里更早、更清楚（#881 §5 末尾的应急退回也停在这一步）。
[ "$RUNTIME_USER" != "$MIGRATION_USER" ] \
    || die "BILLING_MYSQL_RUNTIME_USER equals BILLING_MYSQL_USER ($MIGRATION_USER); the runtime account must be a separate DML-only account; nothing has been changed"

log "checking the new edge proxy configuration"
check_edge_config || die "the new edge proxy configuration is not valid; nothing has been changed"
infra_check_outage || die "this change interrupts AI and was not released; nothing has been changed"
REPLACE_NETWORK=0
infra_check_network || REPLACE_NETWORK=$?
case "$REPLACE_NETWORK" in
    0) ;;
    2)
        REPLACE_NETWORK=1
        OLD_CONTAINERS="$(stack_containers)" || die "could not list the containers of this stack; nothing has been changed"
        ;;
    *) die "the project network cannot be replaced by this deploy; nothing has been changed" ;;
esac
check_migration_compat "$TAG" "$PREVIOUS_IMAGE" \
    || die "a version on this host cannot take the migrations of $TAG; nothing has been changed"

# --------------------------------------------------------------------------
# 4. Redis、数据库、迁移 —— 在新接口起来**之前**
# --------------------------------------------------------------------------
#
# ⚠️ 顺序是有讲究的（spec §98.1 要求 migration ordering 是书面的）：
# 先迁移、再换应用。迁移跑完时旧版本还在接流量，所以迁移必须是旧代码能承受的；删列、改名要拆成
# 两次部署，由第 3 步的迁移兼容检查把关。
#
# ⚠️ 迁移**不回滚**。这一步失败时看 AI 断没断（step4_failed）：没断就停在这里，让旧版本继续跑着；
# 断着就用回滚版本把服务拉起来。

RC=0
infra_start_redis "$REPLACE_NETWORK" || RC=$?
if [ "$RC" = "3" ]; then
    # ⚠️ 回滚用的是同一份网络定义，必然再失败一次。恢复办法 infra_start_redis 已经打印。
    die "the project network could not be created; not rolling back — trigger the Deploy workflow manually for the previous version"
elif [ "$RC" != "0" ]; then
    if [ "$REPLACE_NETWORK" = "1" ] && [ "${INFRA_STACK_STOPPED:-0}" != "1" ]; then
        die "the project network was not replaced; nothing has been changed"
    fi
    step4_failed "redis did not start"
fi

log "making sure the database is running"
if ! infra_ensure_mysql; then
    if [ "${BILLING_ALLOW_OUTAGE:-}" = "1" ]; then
        # §5：旧定义不在这次检出里，回滚只换镜像，救不回它。
        log "if this deploy changed the definition of mysql: no migration has run and the data volume is intact;" \
            "trigger the Deploy workflow manually for the previous version, which recreates mysql with its old definition" \
            "(not after a major version upgrade of its data files: handle that by hand)"
    fi
    step4_failed "the database did not become healthy"
fi

# 幂等地建好并核对运行账号：授权多一项少一项、`.env` 的口令登不进去，都在迁移之前停下。
# 这个容器的 BILLING_DATABASE_URL 就是 compose 里运行账号的连接串。
log "ensuring the runtime database account $RUNTIME_USER"
export BILLING_MYSQL_ROOT_PASSWORD="$ROOT_PASSWORD"
$COMPOSE run --rm --no-deps -T -e BILLING_MYSQL_ROOT_PASSWORD api python -m app.cli db-runtime-account \
    || step4_failed "the runtime database account check failed"

# ⚠️ 迁移连接串只对迁移那一条命令设置、不 export：之后的 `compose up` 与回滚都不该看到它。
# 格式与 docker-compose.yml 的 BILLING_DATABASE_URL 相同，只是账号换成迁移账号。
MIGRATION_DATABASE_URL="mysql+pymysql://${MIGRATION_USER}:${MIGRATION_PASSWORD}@mysql:3306/${DATABASE}?charset=utf8mb4"

log "running migrations as $MIGRATION_USER"
MIGRATION_STARTED=1
BILLING_DATABASE_URL="$MIGRATION_DATABASE_URL" $COMPOSE run --rm --no-deps -e BILLING_DATABASE_URL api alembic upgrade head \
    || step4_failed "migration failed"

# --------------------------------------------------------------------------
# 5. 固定流量、更新边缘 nginx
# --------------------------------------------------------------------------
#
# ⚠️ **只改了 nginx 配置的部署，不 reload 就永远不会生效。**配置文件是从部署目录挂进容器的：
# 部署前的 `git checkout` 已经换掉了磁盘上的文件，但 nginx 只在启动或 reload 时读它。
# reload 返回 0 也不代表生效，所以由 edge.sh 逐次确认。
#
# 这一步失败时没有接口被重建，也不回滚：回滚只换镜像，救不了 nginx 的配置。

SERVING="$(rollout_choose)" || die "could not inspect the apis; no api has been recreated"
FROM_DOWN=0
[ "$SERVING" != "none" ] || FROM_DOWN=1
RC=0
prepare_edge "$SERVING" || RC=$?
if [ "$RC" != "0" ]; then
    if [ "$FROM_DOWN" = "1" ]; then
        log "neither api is running, so AI is down." \
            "Trigger the Deploy workflow manually: that recreates billing_nginx and starts everything"
    elif [ "${BILLING_ALLOW_OUTAGE:-}" = "1" ]; then
        # §5：手动放行后新的边缘 nginx 起不来。旧定义不在这次检出里。
        log "the apis are untouched. If this deploy recreated billing_nginx, trigger the Deploy workflow manually" \
            "for the previous version, which recreates it with its old definition"
    fi
    die "the edge proxy is not running the new configuration; no api has been recreated"
fi

# --------------------------------------------------------------------------
# 6. 换两个接口：一个一个换，流量始终只派给通过了检查的那个
# --------------------------------------------------------------------------

HEALTHY=1
RC=0
if [ "$FROM_DOWN" = "1" ]; then
    rollout_apis deploy 1 || RC=$?
else
    rollout_apis deploy 0 "$SERVING" || RC=$?
fi
case "$RC" in
    0) ;;
    1) HEALTHY=0 ;;
    *)
        # ⚠️ 指向不明时动任何一个接口都可能正好是在接流量的那个。
        die "it is unknown where the edge proxy sends traffic; not touching the apis and not rolling back —" \
            "trigger the Deploy workflow manually, which recreates billing_nginx"
        ;;
esac

# --------------------------------------------------------------------------
# 7. 换 worker、beat、前端
# --------------------------------------------------------------------------
#
# 前端放在接口之后，这样新页面不会打到没有新接口的旧版本。

if [ "$HEALTHY" = "1" ]; then
    replace_others || HEALTHY=0
fi

# --------------------------------------------------------------------------
# 8. 冒烟
# --------------------------------------------------------------------------
#
# ⚠️ 健康检查通过**不等于**这次部署是好的：每个容器只问自己活着没有，没有人
# 端到端走一遍。这里至少确认边缘能把请求送到 api 并拿回 200。

SMOKE=0
if [ "$HEALTHY" = "1" ]; then
    log "smoke: GET ${SMOKE_URL}/healthz"
    if curl -fsS --max-time 10 "${SMOKE_URL}/healthz" >/dev/null; then
        # ⚠️ 顺带确认边缘 nginx 跑的是**带安全响应头的配置**。只看 200 的话，一个
        # 没 reload 上的边缘照样返回 200 —— 第 5 步漏掉时，这里是唯一能发现的地方。
        # reload 是异步的（master 收到信号后才换 worker），所以给几秒重试。
        for _ in 1 2 3 4 5; do
            if curl -fsS --max-time 10 -o /dev/null -D - "${SMOKE_URL}/healthz" \
                | tr -d '\r' | grep -qi '^x-frame-options: *DENY$'; then
                SMOKE=1
                break
            fi
            sleep 2
        done
        [ "$SMOKE" = "1" ] || log "smoke test failed: the edge proxy is not sending its security headers"

        if [ "$SMOKE" = "1" ]; then
            log "smoke: GET ${SMOKE_URL}/healthz/ai"
            # ⚠️ 上面的安全头旧配置里也有，那个循环等不到**新**配置生效。这次 reload 才加上
            # `/healthz/ai` 的 location 时，旧 worker 会把它交给 `location /` 的前端（200 的
            # SPA HTML），单发一次就会误判失败并回滚（AIH-TASK-069 的首次部署）。同样给几秒重试。
            SMOKE=0
            for _ in 1 2 3 4 5; do
                AI_HEALTH_BODY="$(curl -fsS --max-time 10 "${SMOKE_URL}/healthz/ai")" || AI_HEALTH_BODY=""
                if [[ "$AI_HEALTH_BODY" == *'"data":{"status":"ok"}'* ]]; then
                    SMOKE=1
                    break
                fi
                sleep 2
            done
            [ "$SMOKE" = "1" ] || log "smoke test failed: AI readiness did not return its ok envelope"
        fi
    else
        log "smoke test failed"
    fi
fi

# --------------------------------------------------------------------------
# 9. 成或者回滚
# --------------------------------------------------------------------------

if [ "$HEALTHY" = "1" ] && [ "$SMOKE" = "1" ]; then
    log "deployed $TAG"
    # 生产 VPS 磁盘很紧（见 docs/deployment.md §3.1），而磁盘写满时 MySQL 直接
    # 停止写入，所以每次成功部署都要把自己造出来的垃圾收干净。两步缺一不可：
    #
    # ⚠️ `image prune` **只清悬空（无标签）镜像**。它拦不住我们真正的增长源：
    # 每次部署拉进来的那个带 commit SHA 标签的镜像。旧版本的回收在
    # prune_old_images 里，按保留窗口做（它头上那段注释记着这个洞在生产上的后果）。
    docker image prune -f >/dev/null 2>&1 || true
    prune_old_images
    record_last_good
    pin_deployed_images
    exit 0
fi

log "deployment is not healthy"

if [ -z "$PREVIOUS_IMAGE" ]; then
    # ⚠️ 第一次部署没有可回滚的目标。**不要把栈停掉** —— 留着现场给人看，
    # 停掉只会让排障的人失去日志与容器状态。
    die "first deploy failed and there is nothing to roll back to; leaving the stack up for inspection"
fi

roll_back
