#!/bin/bash
# Shared Git LFS pointer detection, on-demand materialization, and temporary
# SSH->HTTP URL rewrite helpers for rootfs-kit (Git 2.25.1 + Git LFS 2.9.2 compatible).

# Build shell-escaped Git '-c url.<to>.insteadOf=<from>' args from ROOTFS_KIT_GIT_URL_REWRITES.
# Outputs nothing when unset/empty so manual CLI runs keep using disk SSH remotes as-is.
rk_git_rewrite_args_str() {
    local spec="${ROOTFS_KIT_GIT_URL_REWRITES:-}"
    [[ -n "$spec" ]] || return 0
    local out="" entry src dst esc_kv
    local -a items=()
    spec="${spec//$'\r'/}"
    spec="${spec//$'\n'/;}"
    IFS=';' read -r -a items <<< "$spec"
    for entry in "${items[@]}"; do
        entry="${entry#"${entry%%[![:space:]]*}"}"
        entry="${entry%"${entry##*[![:space:]]}"}"
        [[ -n "$entry" && "$entry" == *"="* ]] || continue
        src="${entry%%=*}"
        dst="${entry#*=}"
        src="${src#"${src%%[![:space:]]*}"}"
        src="${src%"${src##*[![:space:]]}"}"
        dst="${dst#"${dst%%[![:space:]]*}"}"
        dst="${dst%"${dst##*[![:space:]]}"}"
        [[ -n "$src" && -n "$dst" && "$src" != "$dst" ]] || continue
        [[ "$src" == *"://"* && "$src" != */ ]] && src="${src}/"
        [[ "$dst" == *"://"* && "$dst" != */ ]] && dst="${dst}/"
        printf -v esc_kv '%q' "url.${dst}.insteadOf=${src}"
        out+="-c ${esc_kv} "
    done
    printf '%s' "$out"
}

# Build shell-escaped 'GIT_TERMINAL_PROMPT=0 [GIT_ASKPASS=... ]' prefix.
rk_git_askpass_env_str() {
    local out="GIT_TERMINAL_PROMPT=0 "
    if [[ -n "${ROOTFS_KIT_GIT_ASKPASS:-}" && -x "${ROOTFS_KIT_GIT_ASKPASS}" ]]; then
        local esc_ask=""
        printf -v esc_ask '%q' "$ROOTFS_KIT_GIT_ASKPASS"
        out+="GIT_ASKPASS=${esc_ask} "
    fi
    printf '%s' "$out"
}

rk_is_lfs_pointer() {
    local f="$1"
    [[ -f "$f" ]] || return 1
    local sz
    sz="$(stat -c%s "$f" 2>/dev/null || echo 99999)"
    [[ "$sz" -lt 1024 ]] || return 1
    local first_line=""
    IFS= read -r first_line < "$f" || true
    first_line="${first_line%$'\r'}"
    [[ "$first_line" == "version https://git-lfs.github.com/spec/v1" ]]
}

_rk_lfs_run_as() {
    local run_user="$1"
    local cmd_str="$2"
    if [[ -n "$run_user" && "$(id -un)" != "$run_user" && $EUID -eq 0 ]] && id "$run_user" >/dev/null 2>&1; then
        su -s /bin/bash "$run_user" -c "$cmd_str"
    else
        bash -c "$cmd_str"
    fi
}

# Materialize a single Git LFS pointer file on demand (without smudging unrelated files).
# Usage: rk_ensure_lfs_file <repo_dir> <abs_file_path> [sdk_user]
rk_ensure_lfs_file() {
    local repo_dir="$1"
    local file_path="$2"
    local run_user="${3:-${SDK_USER:-${SUDO_USER:-}}}"

    rk_is_lfs_pointer "$file_path" || return 0

    if [[ -z "$repo_dir" || ! -d "$repo_dir" ]]; then
        echo "错误: 文件 ${file_path} 是未拉取的 Git LFS 指针，但未定位到所属 Git 仓库。" >&2
        return 1
    fi

    local abs_repo abs_file rel_path
    abs_repo="$(cd "$repo_dir" && pwd)"
    abs_file="$(cd "$(dirname "$file_path")" && pwd)/$(basename "$file_path")"
    if [[ "$abs_file" != "${abs_repo}/"* ]]; then
        echo "错误: 文件 ${file_path} 是未拉取的 Git LFS 指针（且不在仓库 ${abs_repo} 内），请先执行 git lfs pull。" >&2
        return 1
    fi
    rel_path="${abs_file#${abs_repo}/}"

    command -v git-lfs >/dev/null 2>&1 || {
        echo "错误: ${rel_path} 是 Git LFS 指针，但系统未安装 git-lfs。" >&2
        return 1
    }

    echo "检测到底座/资源为 Git LFS 指针，正在按需还原真实文件: ${rel_path} ..."
    local esc_repo esc_rel ask_pfx rw_args cmd_checkout cmd_pull
    esc_repo="$(printf '%q' "$abs_repo")"
    esc_rel="$(printf '%q' "$rel_path")"
    ask_pfx="$(rk_git_askpass_env_str)"
    rw_args="$(rk_git_rewrite_args_str)"
    cmd_checkout="git -C ${esc_repo} lfs checkout -- ${esc_rel}"
    cmd_pull="${ask_pfx}git ${rw_args}-C ${esc_repo} lfs pull -I ${esc_rel}"

    # 1) Try local LFS cache first (instant, offline, no credentials needed)
    _rk_lfs_run_as "$run_user" "$cmd_checkout" >/dev/null 2>&1 || true

    # 2) If still a pointer, fetch & checkout from remote origin
    if rk_is_lfs_pointer "$file_path"; then
        echo "  本地 LFS 缓存未命中，正在从远端拉取: ${rel_path} ..."
        _rk_lfs_run_as "$run_user" "$cmd_pull" || {
            echo "错误: 按需拉取 Git LFS 文件失败 (${rel_path})。若远端需要认证，请在 Web 端填写 Git 凭据或先在仓库手动执行 git lfs pull -I \"${rel_path}\"。" >&2
            return 1
        }
    fi

    if rk_is_lfs_pointer "$file_path"; then
        echo "错误: 执行 git lfs pull 后 ${rel_path} 仍为 LFS 指针，请检查远端 LFS 对象是否存在或网络/凭据是否正确。" >&2
        return 1
    fi
    echo "  ✓ Git LFS 真实文件已就绪: ${rel_path} ($(stat -c%s "$file_path" 2>/dev/null || echo '?') bytes)"
    return 0
}
