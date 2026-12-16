#!/bin/bash
set -euo pipefail

# Initialize a branch base image in a rootfs Git LFS data repository.
# - Acquires the repo concurrency lock (lib_lock.sh)
# - Checks out the target branch with GIT_LFS_SKIP_SMUDGE=1
# - Fetches ONLY the selected commit/file from Git LFS (or uses local LFS cache)
# - Extracts .7z / .zst into a verified ext4 .img under base/
# - Ensures .gitattributes (Git LFS), .gitignore, exclude.list, base.conf
# - Verifies the staged base image is a real Git LFS pointer (never a raw multi-GB Git blob)
# - Creates an independent Git commit using explicit author identity, and optionally pushes (with LFS)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck source=lib_lock.sh
source "${SCRIPT_DIR}/lib_lock.sh"
# shellcheck source=lib_lfs.sh
source "${SCRIPT_DIR}/lib_lfs.sh"

PROFILE_FILE=""
REPO_DIR=""
CLI_SDK_USER=""
SDK_USER=""
TARGET_BRANCH=""
COMMIT_SHA=""
SOURCE_FILE=""
LOCAL_FILE=""
BASE_LABEL=""
FS_LABEL="rootfs"
EXTRA_SPACE_MB="256"
REMOVE_OLD_ARCHIVE=1
COMPRESS_ZST=1
COMMIT_MSG=""
GIT_AUTHOR_NAME=""
GIT_AUTHOR_EMAIL=""
AUTO_PUSH=0
DRY_RUN=0

show_help() {
    cat <<'EOF'
用法:
  sudo ./scripts/init_base.sh [选项]

必需参数:
  -r, --repo <dir>              ROOTFS 数据仓路径 (或通过 -p <profile> 读取 ROOTFS_REPO)
  --branch <name>               目标分支名
  --commit <sha>                作为底座来源的提交 SHA（与 --source-file 配套）
  --source-file <rel_path>      该提交中的源镜像/归档相对路径 (.7z / .img / .ext4 / .img.zst / .ext4.zst)
  --local-file <abs_path>       或者直接从宿主机本地镜像/归档导入建底座（与 --commit 二选一）

可选参数:
  -p, --profile <file>          读取 Profile 中的 ROOTFS_REPO / SDK_USER / PROFILE_NAME
  --sdk-user <user>             执行 Git/LFS 的宿主机普通用户 (默认 SUDO_USER)
  --base-label <text>           写入 base.conf 的 BASE_LABEL 说明
  --fs-label <label>            ext4 卷标 (默认 rootfs)
  --extra-space-mb <MB>         打包预留空间 MB (默认 256)
  --keep-old-archive            保留原分支根目录的旧归档文件（默认当源为 .7z/.zst 且位于当前分支时自动 git rm）
  --remove-old-archive          建底座后从当前分支移除旧归档文件（历史提交完整保留）
  --compress-zst                使用 zstd 压缩底座为 .img.zst（默认开启，缩小 ~65% 避免 GitBlit LFS 大文件超时）
  --no-compress-zst             不压缩，直接保存裸 .img 底座
  -m, --message <msg>           独立提交说明
  --git-author-name <name>      Git 提交作者姓名
  --git-author-email <email>    Git 提交作者邮箱
  --auto-push                   提交后自动推送到 origin（含 Git LFS 对象）
  --dry-run                     仅预演不修改仓库
  -h, --help                    显示帮助
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -p|--profile) PROFILE_FILE="$2"; shift 2 ;;
        -r|--repo) REPO_DIR="$2"; shift 2 ;;
        --sdk-user) CLI_SDK_USER="$2"; shift 2 ;;
        --branch) TARGET_BRANCH="$2"; shift 2 ;;
        --commit) COMMIT_SHA="$2"; shift 2 ;;
        --source-file) SOURCE_FILE="$2"; shift 2 ;;
        --local-file) LOCAL_FILE="$2"; shift 2 ;;
        --base-label) BASE_LABEL="$2"; shift 2 ;;
        --fs-label) FS_LABEL="$2"; shift 2 ;;
        --extra-space-mb) EXTRA_SPACE_MB="$2"; shift 2 ;;
        --keep-old-archive) REMOVE_OLD_ARCHIVE=0; shift ;;
        --remove-old-archive) REMOVE_OLD_ARCHIVE=1; shift ;;
        --compress-zst) COMPRESS_ZST=1; shift ;;
        --no-compress-zst) COMPRESS_ZST=0; shift ;;
        -m|--message) COMMIT_MSG="$2"; shift 2 ;;
        --git-author-name) GIT_AUTHOR_NAME="$2"; shift 2 ;;
        --git-author-email) GIT_AUTHOR_EMAIL="$2"; shift 2 ;;
        --auto-push) AUTO_PUSH=1; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) show_help; exit 0 ;;
        *) echo "错误: 未知参数 $1" >&2; exit 1 ;;
    esac
done

rk_emit_stage() {
    local st="$1"
    if [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
        printf '@@RK_EVENT@@{"type":"stage","stage":"%s"}\n' "$st"
    fi
}

json_escape_inline() {
    python3 -c 'import json,sys; print(json.dumps(sys.argv[1], ensure_ascii=False))' "$1"
}

rk_emit_base_result() {
    local branch="$1" base_img="$2" sha256="$3" commit_sha="$4" pushed="$5"
    if [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
        printf '@@RK_EVENT@@{"type":"base_init_result","branch":%s,"base_image":%s,"base_sha256":%s,"commit":%s,"pushed":%s}\n' \
            "$(json_escape_inline "$branch")" \
            "$(json_escape_inline "$base_img")" \
            "$(json_escape_inline "$sha256")" \
            "$(json_escape_inline "$commit_sha")" \
            "$pushed"
    fi
}

PROFILE_NAME_VAL="cli"
PROFILE_KEY_VAL="cli"
if [[ -n "$PROFILE_FILE" ]]; then
    [[ -f "$PROFILE_FILE" ]] || { echo "错误: Profile 文件不存在: $PROFILE_FILE" >&2; exit 1; }
    # shellcheck disable=SC1090
    source "$PROFILE_FILE"
    [[ -z "$REPO_DIR" && -n "${ROOTFS_REPO:-}" ]] && REPO_DIR="$ROOTFS_REPO"
    PROFILE_NAME_VAL="${PROFILE_NAME:-$(basename "$PROFILE_FILE" .local.conf)}"
    PROFILE_KEY_VAL="${PROFILE_ARCHIVE_KEY:-$PROFILE_NAME_VAL}"
fi

if [[ -n "$CLI_SDK_USER" ]]; then
    SDK_USER="$CLI_SDK_USER"
fi
if [[ -z "${SDK_USER:-}" ]]; then
    SDK_USER="${ROOTFS_KIT_DEFAULT_SDK_USER:-${SUDO_USER:-}}"
fi
if [[ -z "${SDK_USER:-}" ]]; then
    for _probe_dir in "$REPO_DIR" "$TOOL_DIR"; do
        if [[ -n "$_probe_dir" && -e "$_probe_dir" ]]; then
            _owner="$(stat -c '%U' "$_probe_dir" 2>/dev/null || true)"
            if [[ -n "$_owner" && "$_owner" != "root" && "$_owner" != "UNKNOWN" ]] && id "$_owner" >/dev/null 2>&1; then
                SDK_USER="$_owner"
                break
            fi
        fi
    done
fi
SDK_USER="${SDK_USER:-$(id -un)}"

[[ -n "$REPO_DIR" && -d "$REPO_DIR" ]] || { echo "错误: ROOTFS 数据仓目录不存在: ${REPO_DIR:-<空>}" >&2; exit 1; }
REPO_DIR="$(cd "$REPO_DIR" && pwd)"
[[ -n "$TARGET_BRANCH" ]] || { echo "错误: 必须指定 --branch" >&2; exit 1; }

if [[ ! "$TARGET_BRANCH" =~ ^[A-Za-z0-9._/-]+$ ]] || [[ "$TARGET_BRANCH" == *".."* ]] || [[ "$TARGET_BRANCH" == /* ]] || [[ "$TARGET_BRANCH" == */ ]] || [[ "$TARGET_BRANCH" == -* ]]; then
    echo "错误: 非法的分支名: $TARGET_BRANCH" >&2
    exit 1
fi

SOURCE_MODE="commit"
if [[ -n "$LOCAL_FILE" ]]; then
    SOURCE_MODE="local"
    [[ -f "$LOCAL_FILE" ]] || { echo "错误: 本地底座文件不存在: $LOCAL_FILE" >&2; exit 1; }
    LOCAL_FILE="$(cd "$(dirname "$LOCAL_FILE")" && pwd)/$(basename "$LOCAL_FILE")"
    REMOVE_OLD_ARCHIVE=0
else
    [[ -n "$COMMIT_SHA" ]] || { echo "错误: 必须指定 --commit 或 --local-file" >&2; exit 1; }
    [[ -n "$SOURCE_FILE" ]] || { echo "错误: --commit 模式下必须指定 --source-file" >&2; exit 1; }
    if [[ ! "$COMMIT_SHA" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
        echo "错误: 非法的提交 SHA: $COMMIT_SHA" >&2
        exit 1
    fi
    if [[ "$SOURCE_FILE" == /* ]] || [[ "$SOURCE_FILE" == *".."* ]] || [[ "$SOURCE_FILE" == *$'\n'* ]] || [[ "$SOURCE_FILE" == *$'\r'* ]]; then
        echo "错误: 非法的源文件路径: $SOURCE_FILE" >&2
        exit 1
    fi
fi
if [[ ! "$EXTRA_SPACE_MB" =~ ^[0-9]+$ ]]; then
    echo "错误: EXTRA_SPACE_MB 必须为非负整数" >&2
    exit 1
fi

run_as_sdk_user() {
    local cmd_str="$1"
    if [[ "$(id -un)" == "$SDK_USER" ]]; then
        bash -c "$cmd_str"
    elif [[ $EUID -eq 0 ]]; then
        su -s /bin/bash "$SDK_USER" -c "$cmd_str"
    else
        bash -c "$cmd_str"
    fi
}

chown_to_sdk_user() {
    local target="$1"
    if [[ $EUID -eq 0 ]] && id "$SDK_USER" >/dev/null 2>&1; then
        chown -R "${SDK_USER}:$(id -gn "$SDK_USER")" "$target"
    fi
}

esc_q() {
    printf '%q' "$1"
}

git_askpass_prefix() {
    rk_git_askpass_env_str
}

WORK_TMP=""
cleanup() {
    local rc=$?
    set +e
    if [[ -n "$WORK_TMP" && -d "$WORK_TMP" ]]; then
        rm -rf "$WORK_TMP"
    fi
    rk_release_all_locks
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

rk_emit_stage "base_init_check"
echo "============================================================"
echo "[1/6] 初始化检查与获取数据仓并发锁"
echo "============================================================"
echo "  数据仓路径: $REPO_DIR"
echo "  执行用户  : $SDK_USER"
echo "  目标分支  : $TARGET_BRANCH"
if [[ "$SOURCE_MODE" == "local" ]]; then
    echo "  来源模式  : 本地文件导入"
    echo "  本地文件  : $LOCAL_FILE"
else
    echo "  来源模式  : Git 历史提交"
    echo "  来源提交  : $COMMIT_SHA"
    echo "  来源文件  : $SOURCE_FILE"
fi

command -v git >/dev/null 2>&1 || { echo "错误: 未安装 git" >&2; exit 1; }
command -v git-lfs >/dev/null 2>&1 || { echo "错误: 未安装 git-lfs，无法正确处理底座 LFS" >&2; exit 1; }

if ! run_as_sdk_user "git -C $(esc_q "$REPO_DIR") rev-parse --is-inside-work-tree >/dev/null 2>&1"; then
    echo "错误: 目录不是有效的 Git 仓库: $REPO_DIR" >&2
    exit 1
fi

FULL_SHA=""
SHORT_SHA=""
if [[ "$SOURCE_MODE" == "commit" ]]; then
    FULL_SHA="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") rev-parse --verify $(esc_q "${COMMIT_SHA}^{commit}")" 2>/dev/null || true)"
    [[ -n "$FULL_SHA" ]] || { echo "错误: 提交不存在: $COMMIT_SHA" >&2; exit 1; }
    SHORT_SHA="${FULL_SHA:0:7}"

    if ! run_as_sdk_user "git -C $(esc_q "$REPO_DIR") cat-file -e $(esc_q "${FULL_SHA}:${SOURCE_FILE}") 2>/dev/null"; then
        echo "错误: 提交 ${SHORT_SHA} 中不存在文件: ${SOURCE_FILE}" >&2
        exit 1
    fi
else
    SHORT_SHA="$(date +%Y%m%d)"
    SOURCE_FILE="$(basename "$LOCAL_FILE")"
fi

if [[ -z "$GIT_AUTHOR_NAME" ]]; then
    GIT_AUTHOR_NAME="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") config --local --get user.name 2>/dev/null || true")"
fi
if [[ -z "$GIT_AUTHOR_EMAIL" ]]; then
    GIT_AUTHOR_EMAIL="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") config --local --get user.email 2>/dev/null || true")"
fi
if [[ -z "$GIT_AUTHOR_NAME" || -z "$GIT_AUTHOR_EMAIL" ]]; then
    echo "错误: 缺少 Git 提交人身份（user.name / user.email），请先在 Web 个人偏好设置或 --git-author-name/email 中指定。" >&2
    exit 1
fi
echo "  Git 身份  : ${GIT_AUTHOR_NAME} <${GIT_AUTHOR_EMAIL}>"

if [[ -z "$BASE_LABEL" ]]; then
    if [[ "$SOURCE_MODE" == "local" ]]; then
        BASE_LABEL="${TARGET_BRANCH} @ local ($(basename "$LOCAL_FILE"))"
    else
        BASE_LABEL="${TARGET_BRANCH} @ ${SHORT_SHA} ($(basename "$SOURCE_FILE"))"
    fi
fi
if [[ -z "$COMMIT_MSG" ]]; then
    if [[ "$SOURCE_MODE" == "local" ]]; then
        COMMIT_MSG="chore(base): 导入本地镜像 $(basename "$LOCAL_FILE") 建立分支底座"
    else
        COMMIT_MSG="chore(base): 基于 ${SHORT_SHA} ($(basename "$SOURCE_FILE")) 建立分支底座"
    fi
fi

# Check free disk space on REPO_DIR filesystem (need at least 8GB for .7z extraction + LFS copy)
AVAIL_MB="$(df -Pm "$REPO_DIR" | awk 'NR==2 {print $4}')"
echo "  磁盘剩余  : ${AVAIL_MB} MB"
if [[ -n "$AVAIL_MB" && "$AVAIL_MB" -lt 8192 ]]; then
    echo "错误: 数据仓所在磁盘剩余空间不足 (${AVAIL_MB} MB < 8192 MB)，请先释放空间再建立底座。" >&2
    exit 1
fi

if [[ $DRY_RUN -eq 1 ]]; then
    echo "[DRY-RUN] 参数与提交校验通过，预演结束（未改动仓库）。"
    rk_emit_stage "done"
    exit 0
fi

# Acquire repo lock
rk_acquire_lock "repo" "$REPO_DIR" "$PROFILE_NAME_VAL" "" "$REPO_DIR" "init_base" "$PROFILE_KEY_VAL"

# Ensure working tree is clean before switching branch
DIRTY_LINES="$(run_as_sdk_user "git -c core.quotepath=false -C $(esc_q "$REPO_DIR") status --porcelain")"
if [[ -n "$DIRTY_LINES" ]]; then
    echo "错误: 数据仓工作区存在未提交改动，已中止建立底座（请先清理或提交工作区）：" >&2
    printf '%s\n' "$DIRTY_LINES" | awk 'NR<=20' >&2
    exit 1
fi

# Switch to target branch with GIT_LFS_SKIP_SMUDGE=1
CUR_BRANCH="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") rev-parse --abbrev-ref HEAD")"
if [[ "$CUR_BRANCH" != "$TARGET_BRANCH" ]]; then
    echo "正在切换到目标分支: ${TARGET_BRANCH} (GIT_LFS_SKIP_SMUDGE=1)..."
    if run_as_sdk_user "git -C $(esc_q "$REPO_DIR") show-ref --verify --quiet $(esc_q "refs/heads/${TARGET_BRANCH}")"; then
        run_as_sdk_user "GIT_LFS_SKIP_SMUDGE=1 git -C $(esc_q "$REPO_DIR") checkout $(esc_q "$TARGET_BRANCH")"
    elif run_as_sdk_user "git -C $(esc_q "$REPO_DIR") show-ref --verify --quiet $(esc_q "refs/remotes/origin/${TARGET_BRANCH}")"; then
        run_as_sdk_user "GIT_LFS_SKIP_SMUDGE=1 git -C $(esc_q "$REPO_DIR") checkout -b $(esc_q "$TARGET_BRANCH") --track $(esc_q "origin/${TARGET_BRANCH}")"
    else
        echo "错误: 本地及远端均不存在分支: ${TARGET_BRANCH}" >&2
        exit 1
    fi
else
    echo "已在目标分支: ${TARGET_BRANCH}"
fi

# Guard against multi-user base divergence: if origin/<branch> ALREADY has base.conf while local lacks it, stop and instruct pull!
if [[ ! -f "${REPO_DIR}/base.conf" ]] && run_as_sdk_user "git -C $(esc_q "$REPO_DIR") show-ref --verify --quiet $(esc_q "refs/remotes/origin/${TARGET_BRANCH}")"; then
    REMOTE_BC="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") show $(esc_q "origin/${TARGET_BRANCH}:base.conf") 2>/dev/null || true")"
    if [[ -n "$REMOTE_BC" ]] && printf '%s\n' "$REMOTE_BC" | grep -q '^BASE_IMAGE='; then
        REMOTE_BI="$(printf '%s\n' "$REMOTE_BC" | awk -F= '/^BASE_IMAGE=/{sub(/^BASE_IMAGE=/,""); gsub(/^"|"$/,""); print; exit}')"
        REMOTE_AUTHOR="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") log -1 --format='%an (%ad)' --date=short $(esc_q "origin/${TARGET_BRANCH}") -- base.conf 2>/dev/null || echo '未知'")"
        echo "错误: 检测到远端分支 origin/${TARGET_BRANCH} 已由 ${REMOTE_AUTHOR} 建立了底座 (${REMOTE_BI})！" >&2
        echo "为防止多人建立不同底座导致差异分叉，请先执行「拉取」同步远端分支并直接复用现有底座。" >&2
        exit 1
    fi
fi

# Ensure git-lfs filters are installed locally in this repo
run_as_sdk_user "git -C $(esc_q "$REPO_DIR") lfs install --local >/dev/null"

# Prepare temp working directory on the SAME filesystem as REPO_DIR (already gitignored via /.work/)
WORK_TMP="${REPO_DIR}/.work/init_base_$(date +%Y%m%d_%H%M%S)_$$"
mkdir -p "$WORK_TMP"
chown_to_sdk_user "${REPO_DIR}/.work"

rk_emit_stage "base_fetch_lfs"
echo ""
echo "============================================================"
echo "[2/6] 获取来源镜像/归档文件"
echo "============================================================"

SRC_MATERIALIZED=""
if [[ "$SOURCE_MODE" == "local" ]]; then
    SRC_MATERIALIZED="$LOCAL_FILE"
    echo "  ✓ 使用宿主机本地文件: ${LOCAL_FILE} ($(stat -c%s "$LOCAL_FILE" 2>/dev/null || echo '?') bytes)"
else
    BLOB_SIZE="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") cat-file -s $(esc_q "${FULL_SHA}:${SOURCE_FILE}")")"
    IS_LFS=0
    LFS_OID=""
    LFS_SIZE=""
    if [[ "$BLOB_SIZE" -lt 1024 ]]; then
        POINTER_TEXT="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") cat-file -p $(esc_q "${FULL_SHA}:${SOURCE_FILE}")")"
        if printf '%s\n' "$POINTER_TEXT" | grep -q '^version https://git-lfs.github.com/spec/v1'; then
            IS_LFS=1
            LFS_OID="$(printf '%s\n' "$POINTER_TEXT" | awk '/^oid sha256:/ {sub(/^oid sha256:/,""); print $1}')"
            LFS_SIZE="$(printf '%s\n' "$POINTER_TEXT" | awk '/^size / {print $2}')"
        fi
    fi

    if [[ $IS_LFS -eq 1 ]]; then
        [[ -n "$LFS_OID" ]] || { echo "错误: 无法解析 LFS 指针 OID" >&2; exit 1; }
        LFS_OBJ_PATH="${REPO_DIR}/.git/lfs/objects/${LFS_OID:0:2}/${LFS_OID:2:2}/${LFS_OID}"
        echo "  检测到 Git LFS 对象: oid=${LFS_OID:0:12}... size=${LFS_SIZE} bytes"

        NEED_FETCH=1
        if [[ -f "$LFS_OBJ_PATH" ]]; then
            ACTUAL_SZ="$(stat -c%s "$LFS_OBJ_PATH" 2>/dev/null || echo 0)"
            if [[ -z "$LFS_SIZE" || "$ACTUAL_SZ" == "$LFS_SIZE" ]]; then
                echo "  ✓ 命中本地 Git LFS 缓存对象，无需重复下载"
                NEED_FETCH=0
            else
                echo "  ! 本地 LFS 缓存大小不匹配 (${ACTUAL_SZ} != ${LFS_SIZE})，将重新拉取"
            fi
        fi

        if [[ $NEED_FETCH -eq 1 ]]; then
            echo "  正在从 origin 仅拉取该提交的指定 LFS 文件: ${SOURCE_FILE} ..."
            ASK_PFX="$(git_askpass_prefix)"
            RW_ARGS="$(rk_git_rewrite_args_str)"
            if ! run_as_sdk_user "${ASK_PFX}git ${RW_ARGS}-C $(esc_q "$REPO_DIR") lfs fetch origin $(esc_q "$FULL_SHA") -I $(esc_q "$SOURCE_FILE")"; then
                echo ""
                echo "错误: git lfs fetch 拉取失败！若远端需要 HTTP/Gitea Token 认证，请在界面中填写 Git 用户名与访问令牌（或密码）后重试。" >&2
                exit 1
            fi
            echo ""
            if [[ ! -f "$LFS_OBJ_PATH" ]]; then
                echo "  尝试按提交引用补充拉取 LFS 对象..."
                run_as_sdk_user "${ASK_PFX}git ${RW_ARGS}-C $(esc_q "$REPO_DIR") lfs fetch origin $(esc_q "$FULL_SHA")"
            fi
            [[ -f "$LFS_OBJ_PATH" ]] || { echo "错误: LFS 拉取后仍未找到对象文件: $LFS_OBJ_PATH" >&2; exit 1; }
        fi

        echo "  正在校验 LFS 源文件完整性 (SHA-256)..."
        GOT_OID="$(sha256sum "$LFS_OBJ_PATH" | awk '{print $1}')"
        if [[ "$GOT_OID" != "$LFS_OID" ]]; then
            echo "错误: LFS 对象 SHA-256 校验失败 (期望 ${LFS_OID}, 实际 ${GOT_OID})" >&2
            exit 1
        fi
        SRC_MATERIALIZED="$LFS_OBJ_PATH"
        echo "  ✓ LFS 源文件校验通过"
    else
        echo "  检测到普通 Git 对象 (非 LFS, ${BLOB_SIZE} bytes)，正在导出到临时目录..."
        SRC_MATERIALIZED="${WORK_TMP}/$(basename "$SOURCE_FILE")"
        run_as_sdk_user "git -C $(esc_q "$REPO_DIR") cat-file -p $(esc_q "${FULL_SHA}:${SOURCE_FILE}") > $(esc_q "$SRC_MATERIALIZED")"
    fi
fi

rk_emit_stage "base_extract"
echo ""
echo "============================================================"
echo "[3/6] 自动解压与 ext4 底座校验"
echo "============================================================"

SRC_BASE="$(basename "$SOURCE_FILE")"
EXT_DIR="${WORK_TMP}/extracted"
mkdir -p "$EXT_DIR"
EXTRACTED_IMG=""
TARGET_FILENAME=""

case "$SRC_BASE" in
    *.7z)
        command -v 7z >/dev/null 2>&1 || { echo "错误: 未安装 7z (p7zip-full)" >&2; exit 1; }
        echo "  正在解压 7z 归档: ${SRC_BASE} ..."
        7z x -y "-o${EXT_DIR}" "$SRC_MATERIALIZED"
        # Pick the largest .img or .ext4 file inside the archive
        EXTRACTED_IMG="$(find "$EXT_DIR" -maxdepth 4 -type f \( -iname '*.img' -o -iname '*.ext4' \) -printf '%s\t%p\n' | sort -nr | awk -F'\t' 'NR==1{print $2}')"
        [[ -n "$EXTRACTED_IMG" ]] || { echo "错误: 压缩包 ${SRC_BASE} 中未找到 .img / .ext4 根文件系统镜像" >&2; exit 1; }
        INNER_NAME="$(basename "$EXTRACTED_IMG")"
        # Normalize generic names like rootfs.img -> <branch>_<short_sha>_rootfs.img
        if [[ "${INNER_NAME,,}" == "rootfs.img" || "${INNER_NAME,,}" == "rootfs.ext4" ]]; then
            BRANCH_SAFE="$(printf '%s' "$TARGET_BRANCH" | sed -E 's/[^A-Za-z0-9._-]+/_/g')"
            TARGET_FILENAME="${BRANCH_SAFE}_${SHORT_SHA}_${INNER_NAME}"
        else
            TARGET_FILENAME="$INNER_NAME"
        fi
        ;;
    *.img.zst|*.ext4.zst)
        command -v zstd >/dev/null 2>&1 || { echo "错误: 未安装 zstd" >&2; exit 1; }
        STEM="${SRC_BASE%.zst}"
        EXTRACTED_IMG="${EXT_DIR}/${STEM}"
        echo "  正在解压 zst 镜像: ${SRC_BASE} -> ${STEM} ..."
        zstd -d -f "$SRC_MATERIALIZED" -o "$EXTRACTED_IMG"
        TARGET_FILENAME="$STEM"
        ;;
    *.img|*.ext4)
        echo "  来源已是裸镜像文件: ${SRC_BASE}，复制到暂存校验..."
        EXTRACTED_IMG="${EXT_DIR}/${SRC_BASE}"
        cp --reflink=auto "$SRC_MATERIALIZED" "$EXTRACTED_IMG"
        TARGET_FILENAME="$SRC_BASE"
        ;;
    *)
        echo "错误: 暂不支持该格式的底座源文件的自动建底座: ${SRC_BASE}（支持 .7z / .img / .ext4 / .img.zst / .ext4.zst）" >&2
        exit 1
        ;;
esac

# Sanitize filename to keep it clean and always ending in .img or .ext4
TARGET_FILENAME="$(printf '%s' "$TARGET_FILENAME" | sed -E 's/[[:space:]]+/_/g')"
if [[ "${TARGET_FILENAME,,}" != *.img && "${TARGET_FILENAME,,}" != *.ext4 ]]; then
    TARGET_FILENAME="${TARGET_FILENAME}.img"
fi

IMG_SIZE_BYTES="$(stat -c%s "$EXTRACTED_IMG")"
echo "  产出镜像  : ${TARGET_FILENAME} (${IMG_SIZE_BYTES} bytes)"

# Verify ext4 superblock so we never commit resource.img or a corrupt file as rootfs base
if command -v dumpe2fs >/dev/null 2>&1; then
    if ! dumpe2fs -h "$EXTRACTED_IMG" >/dev/null 2>&1; then
        echo "错误: 文件 ${TARGET_FILENAME} 不是有效的 ext2/ext3/ext4 根文件系统镜像（dumpe2fs 校验失败）！" >&2
        exit 1
    fi
    echo "  ✓ ext4 文件系统超级块校验通过"
else
    FILE_DESC="$(file -b "$EXTRACTED_IMG" 2>/dev/null || true)"
    if [[ "$FILE_DESC" != *ext4* && "$FILE_DESC" != *ext3* && "$FILE_DESC" != *ext2* ]]; then
        echo "错误: 文件 ${TARGET_FILENAME} 不是有效的 ext4 镜像 (${FILE_DESC})" >&2
        exit 1
    fi
    echo "  ✓ 镜像类型校验通过: ${FILE_DESC}"
fi

FINAL_BASE_FILE="$EXTRACTED_IMG"
if [[ $COMPRESS_ZST -eq 1 ]]; then
    if command -v zstd >/dev/null 2>&1; then
        if [[ "${SRC_BASE,,}" == *.img.zst || "${SRC_BASE,,}" == *.ext4.zst ]]; then
            # Source is already a valid zstd-compressed ext4 image; reuse it directly after superblock verification!
            TARGET_FILENAME="${TARGET_FILENAME}.zst"
            FINAL_BASE_FILE="${EXT_DIR}/${TARGET_FILENAME}"
            cp --reflink=auto "$SRC_MATERIALIZED" "$FINAL_BASE_FILE"
            rm -f "$EXTRACTED_IMG"
            echo "  ✓ 源文件已是有效 zst 镜像，直接复用: ${TARGET_FILENAME}"
        else
            TARGET_FILENAME="${TARGET_FILENAME}.zst"
            FINAL_BASE_FILE="${EXT_DIR}/${TARGET_FILENAME}"
            echo "  正在使用 zstd 压缩底座镜像 (-T0 -3) -> ${TARGET_FILENAME} ..."
            zstd -T0 -3 -f "$EXTRACTED_IMG" -o "$FINAL_BASE_FILE"
            rm -f "$EXTRACTED_IMG"
            ZST_SIZE_BYTES="$(stat -c%s "$FINAL_BASE_FILE")"
            echo "  ✓ zstd 压缩完成: ${TARGET_FILENAME} (${ZST_SIZE_BYTES} bytes, 原 ${IMG_SIZE_BYTES} bytes)"
        fi
    else
        echo "  ! 未安装 zstd，自动回退为未压缩裸镜像: ${TARGET_FILENAME}"
    fi
fi

echo "  正在计算底座 SHA-256 校验值..."
FINAL_SHA256="$(sha256sum "$FINAL_BASE_FILE" | awk '{print $1}')"
echo "  BASE_SHA256=${FINAL_SHA256}"

rk_emit_stage "base_write_config"
echo ""
echo "============================================================"
echo "[4/6] 写入底座镜像、base.conf 与 Git LFS 规范配置"
echo "============================================================"

BASE_REL_PATH="base/${TARGET_FILENAME}"
BASE_ABS_PATH="${REPO_DIR}/${BASE_REL_PATH}"
mkdir -p "${REPO_DIR}/base"
mv -f "$FINAL_BASE_FILE" "$BASE_ABS_PATH"
chmod 0644 "$BASE_ABS_PATH"
chown_to_sdk_user "${REPO_DIR}/base"
echo "  ✓ 已放置底座镜像: ${BASE_REL_PATH}"

# Merge .gitattributes rules (preserve existing lines, append any missing rules from template)
ATTR_FILE="${REPO_DIR}/.gitattributes"
ATTR_TPL="${TOOL_DIR}/templates/rootfs-repo.gitattributes"
if [[ -f "$ATTR_TPL" ]]; then
    touch "$ATTR_FILE"
    ADDED_ATTR=0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        if ! grep -Fqx "$line" "$ATTR_FILE" 2>/dev/null; then
            if [[ $ADDED_ATTR -eq 0 && -s "$ATTR_FILE" ]]; then
                printf '\n# rootfs-kit 自动补充的 Git LFS 与文本换行规则\n' >> "$ATTR_FILE"
            fi
            printf '%s\n' "$line" >> "$ATTR_FILE"
            ADDED_ATTR=$((ADDED_ATTR + 1))
        fi
    done < "$ATTR_TPL"
    chown_to_sdk_user "$ATTR_FILE"
    echo "  ✓ .gitattributes 已就绪（补充 ${ADDED_ATTR} 条规则）"
fi

# Merge .gitignore rules (preserve existing lines, ensure /.work/, /out/, !overlay/**)
IGN_FILE="${REPO_DIR}/.gitignore"
touch "$IGN_FILE"
ADDED_IGN=0
for ign_rule in "/out/" "/.work/" "/*.tmp" "/*.log" "/scripts/__pycache__/" "/scripts/*.pyc" ".DS_Store" "Thumbs.db" "!overlay/**"; do
    if ! grep -Fqx "$ign_rule" "$IGN_FILE" 2>/dev/null; then
        printf '%s\n' "$ign_rule" >> "$IGN_FILE"
        ADDED_IGN=$((ADDED_IGN + 1))
    fi
done
chown_to_sdk_user "$IGN_FILE"
echo "  ✓ .gitignore 已就绪（补充 ${ADDED_IGN} 条规则）"

# Ensure exclude.list exists (never overwrite existing customized exclude.list)
EXCL_FILE="${REPO_DIR}/exclude.list"
if [[ ! -f "$EXCL_FILE" && -f "${TOOL_DIR}/templates/exclude.list" ]]; then
    cp "${TOOL_DIR}/templates/exclude.list" "$EXCL_FILE"
    chmod 0644 "$EXCL_FILE"
    chown_to_sdk_user "$EXCL_FILE"
    echo "  ✓ 已生成默认 exclude.list"
else
    echo "  ✓ 保留已有 exclude.list"
fi

# Write base.conf
esc_double() {
    local v="$1"
    v="${v//\\/\\\\}"
    v="${v//\"/\\\"}"
    printf '%s' "$v"
}
cat > "${REPO_DIR}/base.conf" <<EOF
# 当前分支底座配置（由 rootfs-kit 自动建立）
BASE_IMAGE="$(esc_double "$BASE_REL_PATH")"
BASE_SHA256="$(esc_double "$FINAL_SHA256")"
BASE_LABEL="$(esc_double "$BASE_LABEL")"
BASE_SOURCE_COMMIT="$(esc_double "$FULL_SHA")"
BASE_SOURCE_FILE="$(esc_double "$SOURCE_FILE")"
FS_LABEL="$(esc_double "$FS_LABEL")"
EXTRA_SPACE_MB="${EXTRA_SPACE_MB}"
EOF
chmod 0644 "${REPO_DIR}/base.conf"
chown_to_sdk_user "${REPO_DIR}/base.conf"
echo "  ✓ 已写入 base.conf"

# Verify git check-attr confirms BASE_REL_PATH is tracked by Git LFS BEFORE staging!
LFS_ATTR="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") check-attr filter -- $(esc_q "$BASE_REL_PATH")")"
echo "  Git LFS 属性检查: ${LFS_ATTR}"
if [[ "$LFS_ATTR" != *": lfs" ]]; then
    echo "错误: ${BASE_REL_PATH} 未命中 Git LFS filter 规则！已中止提交以防误将大文件写入普通 Git 对象库。" >&2
    exit 1
fi

rk_emit_stage "base_git_commit"
echo ""
echo "============================================================"
echo "[5/6] Git LFS 校验与独立提交"
echo "============================================================"

# Stage metadata first, then stage the large base image through LFS clean filter
STAGE_FILES=(".gitattributes" ".gitignore" "base.conf")
[[ -f "$EXCL_FILE" ]] && STAGE_FILES+=("exclude.list")

STAGE_CMD="git -C $(esc_q "$REPO_DIR") add --"
for sf in "${STAGE_FILES[@]}"; do
    STAGE_CMD+=" $(esc_q "$sf")"
done
run_as_sdk_user "$STAGE_CMD"

echo "  正在通过 Git LFS 暂存底座镜像 ${BASE_REL_PATH}（大文件哈希需数秒至数十秒）..."
run_as_sdk_user "git -C $(esc_q "$REPO_DIR") add -- $(esc_q "$BASE_REL_PATH")"

# CRITICAL SAFETY CHECK: verify the index blob is an LFS pointer (<1KB), NOT a raw multi-GB blob!
STAGED_SIZE="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") cat-file -s $(esc_q ":${BASE_REL_PATH}")")"
STAGED_HEAD="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") cat-file -p $(esc_q ":${BASE_REL_PATH}") | awk 'NR==1{print}'")"
if [[ "$STAGED_SIZE" -gt 1024 || "$STAGED_HEAD" != "version https://git-lfs.github.com/spec/v1" ]]; then
    echo "错误: 暂存区中的 ${BASE_REL_PATH} 不是有效的 Git LFS 指针 (size=${STAGED_SIZE})！正在回滚暂存区以保护仓库！" >&2
    run_as_sdk_user "git -C $(esc_q "$REPO_DIR") reset --mixed HEAD >/dev/null 2>&1 || true"
    exit 1
fi
echo "  ✓ 暂存区 LFS 指针验证通过 (${STAGED_SIZE} bytes -> oid sha256:${FINAL_SHA256:0:12}...)"

# Optionally remove the old archive from current branch HEAD (history keeps it intact)
if [[ "$SOURCE_MODE" == "commit" && $REMOVE_OLD_ARCHIVE -eq 1 && "$SOURCE_FILE" != "$BASE_REL_PATH" ]]; then
    if run_as_sdk_user "git -C $(esc_q "$REPO_DIR") ls-files --error-unmatch $(esc_q "$SOURCE_FILE") >/dev/null 2>&1"; then
        echo "  正在从当前分支移除旧归档 ${SOURCE_FILE}（历史提交仍完整保留）..."
        run_as_sdk_user "git -C $(esc_q "$REPO_DIR") rm -f -- $(esc_q "$SOURCE_FILE")"
    fi
fi

# Check if anything is actually staged to commit
if run_as_sdk_user "git -C $(esc_q "$REPO_DIR") diff --cached --quiet"; then
    echo "提示: 暂存区无实质变化（底座与配置可能已与当前分支完全一致），跳过提交。"
    NEW_COMMIT="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") rev-parse --short HEAD")"
else
    run_as_sdk_user "git -C $(esc_q "$REPO_DIR") -c user.name=$(esc_q "$GIT_AUTHOR_NAME") -c user.email=$(esc_q "$GIT_AUTHOR_EMAIL") commit -m $(esc_q "$COMMIT_MSG")"
    NEW_COMMIT="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") rev-parse --short HEAD")"
    echo "  ✓ 已生成独立提交: ${NEW_COMMIT} (${TARGET_BRANCH})"
    run_as_sdk_user "git --no-pager -c core.quotepath=false -C $(esc_q "$REPO_DIR") show --stat --oneline -n 1"
fi

PUSHED_JSON="false"
if [[ $AUTO_PUSH -eq 1 ]]; then
    rk_emit_stage "base_git_push"
    echo ""
    echo "============================================================"
    echo "[6/6] 推送分支与 Git LFS 底座对象到远端 origin"
    echo "============================================================"
    ASK_PFX="$(git_askpass_prefix)"
    RW_ARGS="$(rk_git_rewrite_args_str)"
    UPSTREAM_REF="$(run_as_sdk_user "git -C $(esc_q "$REPO_DIR") rev-parse --abbrev-ref --symbolic-full-name @{u} 2>/dev/null || true")"
    GIT_PUSH_SAFE="git ${RW_ARGS}-c lfs.activitytimeout=600 -c lfs.concurrenttransfers=1 -c http.postBuffer=524288000"
    if [[ -n "$UPSTREAM_REF" ]]; then
        run_as_sdk_user "${ASK_PFX}${GIT_PUSH_SAFE} -C $(esc_q "$REPO_DIR") push"
    else
        run_as_sdk_user "${ASK_PFX}${GIT_PUSH_SAFE} -C $(esc_q "$REPO_DIR") push -u origin HEAD"
    fi
    PUSHED_JSON="true"
    echo "  ✓ 已成功推送到远端 origin（含 Git LFS 对象）"
else
    echo ""
    echo "[6/6] 未开启自动推送；当前底座提交保留在本地分支 ${TARGET_BRANCH} @ ${NEW_COMMIT}。"
fi

rk_emit_base_result "$TARGET_BRANCH" "$BASE_REL_PATH" "$FINAL_SHA256" "$NEW_COMMIT" "$PUSHED_JSON"
rk_emit_stage "done"
echo ""
echo "============================================================"
echo "✓ 分支 ${TARGET_BRANCH} 底座建立完成!"
echo "  BASE_IMAGE  : ${BASE_REL_PATH}"
echo "  BASE_SHA256 : ${FINAL_SHA256}"
echo "  独立提交    : ${NEW_COMMIT}"
echo "============================================================"
