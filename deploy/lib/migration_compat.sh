# shellcheck shell=bash
#
# 部署前的迁移兼容检查（docs/design/ZERO-DOWNTIME-DEPLOY.md v11 §2.6；AIH-TASK-287）。
#
# ⚠️ 本文件**只定义函数**，被 source 时什么都不做；不调用 exit。沿用 deploy.sh 的
# `$COMPOSE` 与 `log`。只执行只读的 git 与 docker 命令。
#
# 用法（在部署目录、即 git 检出的根目录下）：
#     check_migration_compat <要部署的提交> [回滚版本]
#
# 回滚版本可以为空，可以是提交 SHA，也可以是完整镜像名（取最后一个冒号之后）。
# 不满足时每个组合打一行并返回 1；满足时返回 0。
#
# ⚠️ 为什么不只看「上一个提交」：上一次部署被切断时两个接口可能是两个版本；失败回滚后
# 代码退回去了，表结构没有退。停着、反复重启的容器也算 —— 它可能在迁移之后自己恢复，
# 并经别名接到流量。所以取 api、api-b、worker、beat **所有已有容器**的标签，加上回滚版本。

_migration_compat_is_sha() {
    [[ "$1" =~ ^[0-9a-f]{40}$ ]]
}

_migration_compat_commit_exists() {
    git cat-file -e "${1}^{commit}" 2>/dev/null
}

# 列出某个提交里 alembic/versions 下的迁移文件，一行一个。git 出错时返回非零。
_migration_compat_migrations() {
    local listing
    listing="$(git -c core.quotepath=off ls-tree -r --name-only "$1" -- alembic/versions/ 2>/dev/null)" || return 1
    local file
    while IFS= read -r file; do
        case "$file" in
            alembic/versions/*.py) printf '%s\n' "$file" ;;
        esac
    done <<< "$listing"
    return 0
}

# 读目标提交里一个迁移文件的 SAFE_AFTER（git show，不读工作区）。
# 输出：空（没写）、40 位 SHA（合法的一行），返回 0；写法不合法返回 2；git 出错返回 1。
# 只认 AIH-TASK-286 规定的那一行原文（tests/backend/test_migration_rules.py 的 SAFE_AFTER_LINE）。
_migration_compat_safe_after() {
    local target="$1" path="$2" content rest occurrences line found="" lines=0
    local declaration='^SAFE_AFTER = "([0-9a-f]{40})"$'
    content="$(git show "${target}:${path}" 2>/dev/null)" || return 1
    content="${content//$'\r'/}"
    rest="${content//SAFE_AFTER/}"
    occurrences=$(( (${#content} - ${#rest}) / 10 ))
    [ "$occurrences" -gt 0 ] || return 0
    while IFS= read -r line; do
        if [[ "$line" =~ $declaration ]]; then
            found="${BASH_REMATCH[1]}"
            lines=$(( lines + 1 ))
        fi
    done <<< "$content"
    # ⚠️ 合法的一行之外，注释或说明里再提到一次也拒绝：部署脚本只按原文解析，
    # 多出来的那一处可能才是作者想写的值。
    [ "$occurrences" -eq 1 ] && [ "$lines" -eq 1 ] || return 2
    printf '%s\n' "$found"
    return 0
}

# 检查一个版本能不能承受目标提交的迁移。每个不满足的原因打一行到 stdout（不带「哪个容器」）。
# 第三个参数是目标提交的迁移清单。有原因时返回 1。
_migration_compat_version_problems() {
    local target="$1" version="$2" wanted="$3" own file safe_after rc problems=0
    if ! _migration_compat_is_sha "$version"; then
        printf '%s\n' "the tag is not a full commit SHA; it cannot be checked"
        return 1
    fi
    if ! _migration_compat_commit_exists "$version"; then
        printf '%s\n' "the commit is not in git; it cannot be checked"
        return 1
    fi
    if ! own="$(_migration_compat_migrations "$version")"; then
        printf '%s\n' "git could not list its migrations"
        return 1
    fi
    local -A present=()
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        present["$file"]=1
    done <<< "$own"

    while IFS= read -r file; do
        [ -n "$file" ] || continue
        [ -z "${present[$file]:-}" ] || continue
        rc=0
        safe_after="$(_migration_compat_safe_after "$target" "$file")" || rc=$?
        if [ "$rc" -eq 1 ]; then
            printf '%s\n' "migration $file: git could not read it from $target"
            problems=$(( problems + 1 ))
            continue
        fi
        if [ "$rc" -ne 0 ]; then
            printf '%s\n' "migration $file mentions SAFE_AFTER but not as exactly one line SAFE_AFTER = \"<40 lowercase hex sha>\"; the commit it needs is unknown"
            problems=$(( problems + 1 ))
            continue
        fi
        [ -n "$safe_after" ] || continue
        rc=0
        git merge-base --is-ancestor "$safe_after" "$version" >/dev/null 2>&1 || rc=$?
        if [ "$rc" -eq 1 ]; then
            printf '%s\n' "migration $file needs commit $safe_after (SAFE_AFTER), which this version does not contain"
            problems=$(( problems + 1 ))
        elif [ "$rc" -ne 0 ]; then
            printf '%s\n' "migration $file needs commit $safe_after (SAFE_AFTER); git could not tell whether this version contains it"
            problems=$(( problems + 1 ))
        fi
    done <<< "$wanted"

    [ "$problems" -eq 0 ]
}

# 对外唯一的函数。
check_migration_compat() {
    local target="${1:-}" rollback="${2:-}"
    local compose="${COMPOSE:-docker compose}"

    # 本地演练模式：镜像没有提交标签，跳过（生产的 workflow 一定设了 BILLING_IMAGE_REPO）。
    if [ -z "${BILLING_IMAGE_REPO:-}" ]; then
        log "WARNING: BILLING_IMAGE_REPO is unset (rehearsal mode); skipping the migration compatibility check"
        return 0
    fi

    if ! _migration_compat_is_sha "$target"; then
        log "migration compatibility: the target '$target' is not a full commit SHA; refusing to deploy, nothing has been changed"
        return 1
    fi
    if ! _migration_compat_commit_exists "$target"; then
        log "migration compatibility: the target $target is not in git; refusing to deploy, nothing has been changed"
        return 1
    fi
    rollback="${rollback##*:}"

    # 按项目与服务标签查，不经 `compose ps`：不在 compose 文件里的遗留 api-b 也要算进来，
    # compose 里还没有 api-b 这个服务时也不报错。
    local config project
    if ! config="$($compose config --no-interpolate 2>/dev/null)"; then
        log "migration compatibility: could not read the compose project name; refusing to deploy, nothing has been changed"
        return 1
    fi
    # ⚠️ 不接 `| head -1`：sed 被提前关掉时管道非零，`set -eo pipefail` 下会把 deploy.sh 带走。
    project="$(sed -n '/^name:/{s/^name: *//p;q;}' <<< "$config")"
    project="${project%\"}"
    project="${project#\"}"
    project="${project%\'}"
    project="${project#\'}"
    if [ -z "$project" ]; then
        log "migration compatibility: could not read the compose project name; refusing to deploy, nothing has been changed"
        return 1
    fi

    # 每一项：「谁」<TAB>版本
    local entries="" service listing name image
    for service in api api-b celery-worker celery-beat; do
        if ! listing="$(docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=${project}" \
            --filter "label=com.docker.compose.service=${service}" \
            --format '{{.Names}} {{.Image}}' 2>/dev/null)"; then
            log "migration compatibility: could not list the $service containers; refusing to deploy, nothing has been changed"
            return 1
        fi
        while read -r name image; do
            [ -n "$name" ] || continue
            image="${image##*:}"
            entries+="container $name ($service)"$'\t'"${image:-(no tag)}"$'\n'
        done <<< "$listing"
    done
    if [ -n "$rollback" ]; then
        entries+="the rollback version"$'\t'"$rollback"$'\n'
    fi
    if [ -z "$entries" ]; then
        log "migration compatibility: no backend containers and no rollback version; nothing to check"
        return 0
    fi

    local wanted
    if ! wanted="$(_migration_compat_migrations "$target")"; then
        log "migration compatibility: git could not list the migrations of $target; refusing to deploy, nothing has been changed"
        return 1
    fi

    # 同一版本只检查一次，但每个容器各打一行。
    local -A checked=() problems_of=()
    local who version problems
    while IFS=$'\t' read -r who version; do
        [ -n "$who" ] || continue
        [ -z "${checked[$version]:-}" ] || continue
        checked["$version"]=1
        problems="$(_migration_compat_version_problems "$target" "$version" "$wanted")" || true
        problems_of["$version"]="$problems"
    done <<< "$entries"

    local failures=0 problem
    while IFS=$'\t' read -r who version; do
        [ -n "$who" ] || continue
        while IFS= read -r problem; do
            [ -n "$problem" ] || continue
            log "migration compatibility: $who runs '$version': $problem"
            failures=$(( failures + 1 ))
        done <<< "${problems_of[$version]}"
    done <<< "$entries"

    if [ "$failures" -gt 0 ]; then
        log "migration compatibility: refusing to deploy $target, nothing has been changed." \
            "First fully deploy a version that contains the missing commit (but not the migration that needs it), then deploy $target again"
        return 1
    fi
    log "migration compatibility: every running, stopped and rollback version can take the migrations of $target"
    return 0
}
