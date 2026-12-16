#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_ui.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_lock.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_lfs.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_ssh.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_ko.sh"

ENV_ROOTFS_REPO="${ROOTFS_REPO:-}"
ENV_SDK_PROFILE="${SDK_PROFILE:-}"

CLI_PROFILE=""
CLI_REPO=""
CLI_OUT_IMG=""
BOARD_HOST=""
BOARD_ROOT=""
BOARD_PASS_FILE=""
BOARD_IMG=""
FROM_GIT=0
GIT_REF=""
BASE_INPUT=""
BUILD_UBOOT=0
BUILD_KERNEL=0
BUILD_KERNEL_MULTIDTB=0
SYNC_KO=0
SKIP_FIRMWARE=0
SKIP_UPDATEIMG=0
NO_EXTRACT=0
NO_COMMIT=0
FAST_EXTRACT=0
NO_BOARD_CLEAN=0
CLI_AUTO_COMMIT=""
AUTO_COMMIT=0
AUTO_PUSH=0
GIT_AUTHOR_NAME_OVERRIDE=""
GIT_AUTHOR_EMAIL_OVERRIDE=""
CLI_OPERATOR=""
COMMIT_MSG=""
MSG_FILE=""
KERNEL_VERSION_OVERRIDE=""
NM_POLICY="ask"
TRASH_POLICY="ask"
CLI_ARCHIVE_UPDATE=""
CLI_ARCHIVE_ROOTFS=""
BACKUP_EXISTING=0
COMPRESS_MODE="none"
LEGACY_EXT4=0
SKIP_VERIFY=0
SKIP_APT_CHECK=0
DRY_RUN=0

show_help() {
    cat <<'EOF'
用法:
  sudo -E ./scripts/release_build.sh [配置与来源] [选项]
  ./scripts/release_build.sh --dry-run [配置与来源] [选项]

配置与数据仓指定:
  -p, --profile <file.conf> 指定 SDK Profile (优先级: -p > SDK_PROFILE > 数据仓/sdk.conf > 无 SDK 独立模式)
  -r, --repo <dir>          指定根文件系统数据仓目录 (优先级: -r > ROOTFS_REPO > Profile 配置 > 当前目录)
  -o, --output <path>       覆盖输出 rootfs.ext4 路径 (默认 Profile SDK_ROOTFS_OUT 或 RELEASE_OUT_DIR)

来源模式 (三选一):
  --board <user@ip>         直连板端，增量同步当前运行根文件系统
  --board-img <path>        从已导出的板端镜像/目录构建 (.img/.ext4/.7z/.img.zst/.tar.zst/目录)
  --from-git                不连接板端，直接从数据仓当前 Git 分支 (base.conf + overlay/ + meta/) 打包
  --git-ref <commit/tag>    配合 --from-git 使用，从指定历史 commit / tag / 分支无损还原（不改动当前工作区）

板端与差异提取选项:
  --board-root <path>       指定板端绑定挂载点 (默认 <BOARD_DEFAULT_ROOT>.<pid>)
  --board-pass-file <path>  非交互密码登录用的 0600 密码文件 (免密失败时使用)
  -b, --base <path>         覆盖底座路径 (相对于当前目录或数据仓)
  --no-extract              显式强制跳过差异提取与 Git 提交 (默认开启差异提取 + 自动 Git 提交)
  --no-commit               仅提取差异回数据仓 overlay/ 与 meta/，显式跳过自动 git commit
  --fast-extract            差异提取启用快速模式 (跳过同大小且同 mtime 文件；注意：可能漏掉 Debian 同时间戳补丁包，默认关闭)
  --no-board-clean          保留原始目录状态，不执行对齐 hw_export_rootfs 的目录清理
  --skip-apt-check          跳过板端直拉前的 dpkg --audit 与 apt-get check 软件包健康检查
  --nm-policy <ask|keep|clean>    检测到 NetworkManager 配置时的策略 (默认: ask 提示选择)
  --trash-policy <ask|keep|clean> 检测到用户垃圾桶非空时的策略 (默认: ask 提示选择)
  --clean-nm / --keep-nm          --nm-policy clean / keep 的简写
  --clean-trash / --keep-trash    --trash-policy clean / keep 的简写

SDK 编译与模块同步:
  --build-uboot             打包前在 SDK 中执行 SDK_BUILD_UBOOT_CMD
  --build-kernel            打包前在 SDK 中执行 SDK_BUILD_KERNEL_CMD（单设备树，与 --build-kernel-multidtb 互斥）
  --build-kernel-multidtb   打包前在 SDK 中执行 SDK_BUILD_KERNEL_MULTIDTB_CMD（多设备树 HWDTB，与 --build-kernel 互斥）
  --sync-ko, --sync-wifi-ko 检查并同步 Profile KO_SYNC_MAP 中变更的内核模块到 rootfs
  --skip-firmware           跳过 SDK_BUILD_FIRMWARE_CMD
  --skip-updateimg          跳过 SDK_BUILD_UPDATEIMG_CMD

打包、发布归档与版本选项:
  -m, --msg <message>       【必选】版本说明，写入目标镜像 /etc/buildinfo (亦作 Git commit 说明)
  --msg-file <path>         从文件读取多行版本说明 (替代 -m/--msg)
  --kernel-version <ver>    覆盖写入 /etc/buildinfo 的 KERNEL_VERSION (默认自动探测)
  --archive / --no-archive  开启或关闭 update.img 发布目录归档 (默认读取 Profile ARCHIVE_UPDATE_IMG)
  --archive-rootfs          归档目录中同时独立保留 rootfs.ext4
  --backup-existing         覆盖现有 rockdev 镜像前先备份一份至发布目录
  --compress <none|7z|zst>  打包完成后额外归档根文件系统压缩包到 RELEASE_OUT_DIR (默认: none)
  --legacy-ext4             传递给 pack_rootfs.sh，使用传统 mount+rsync 写 ext4
  --skip-verify             跳过打包前权限体检
  --auto-commit             自动以 SDK_USER 身份在数据仓提交 .gitattributes / overlay / meta (差异提取模式下已默认开启)
  --auto-push               自动提交并推送数据仓当前分支到 origin (需先配置远端免密凭据)
  --git-author-name <name>  仅本次临时覆盖 Git 提交人姓名 (不修改机器或仓库的 git config)
  --git-author-email <mail> 仅本次临时覆盖 Git 提交人邮箱 (不修改机器或仓库的 git config)
  --dry-run                 只做只读检查与环境预检（无需 root，不改动任何 SDK 产物、数据仓或板端）
  -h, --help                显示此帮助
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -p|--profile)
            [[ $# -lt 2 ]] && { echo "错误: -p/--profile 需要参数" >&2; exit 1; }
            CLI_PROFILE="$2"
            shift 2
            ;;
        -r|--repo)
            [[ $# -lt 2 ]] && { echo "错误: -r/--repo 需要参数" >&2; exit 1; }
            CLI_REPO="$2"
            shift 2
            ;;
        -o|--output)
            [[ $# -lt 2 ]] && { echo "错误: -o/--output 需要参数" >&2; exit 1; }
            CLI_OUT_IMG="$2"
            shift 2
            ;;
        --board)
            [[ $# -lt 2 ]] && { echo "错误: --board 需要参数 (例如 root@192.168.x.x)" >&2; exit 1; }
            BOARD_HOST="$2"
            shift 2
            ;;
        --board-root)
            [[ $# -lt 2 ]] && { echo "错误: --board-root 需要参数" >&2; exit 1; }
            BOARD_ROOT="$2"
            shift 2
            ;;
        --board-pass-file)
            [[ $# -lt 2 ]] && { echo "错误: --board-pass-file 需要参数" >&2; exit 1; }
            BOARD_PASS_FILE="$2"
            shift 2
            ;;
        --board-img)
            [[ $# -lt 2 ]] && { echo "错误: --board-img 需要参数" >&2; exit 1; }
            BOARD_IMG="$2"
            shift 2
            ;;
        --from-git)
            FROM_GIT=1
            shift
            ;;
        --git-ref)
            [[ $# -lt 2 ]] && { echo "错误: --git-ref 需要参数 (commit/tag/分支)" >&2; exit 1; }
            GIT_REF="$2"
            shift 2
            ;;
        -b|--base)
            [[ $# -lt 2 ]] && { echo "错误: -b 需要参数" >&2; exit 1; }
            BASE_INPUT="$2"
            shift 2
            ;;
        --build-uboot)
            BUILD_UBOOT=1
            shift
            ;;
        --build-kernel)
            BUILD_KERNEL=1
            shift
            ;;
        --build-kernel-multidtb)
            BUILD_KERNEL_MULTIDTB=1
            shift
            ;;
        --sync-ko|--sync-wifi-ko)
            SYNC_KO=1
            shift
            ;;
        --skip-firmware)
            SKIP_FIRMWARE=1
            shift
            ;;
        --skip-updateimg)
            SKIP_UPDATEIMG=1
            shift
            ;;
        --no-extract)
            NO_EXTRACT=1
            shift
            ;;
        --no-commit)
            NO_COMMIT=1
            shift
            ;;
        --fast-extract)
            FAST_EXTRACT=1
            shift
            ;;
        --no-board-clean)
            NO_BOARD_CLEAN=1
            shift
            ;;
        --auto-commit)
            CLI_AUTO_COMMIT=1
            shift
            ;;
        --auto-push)
            CLI_AUTO_COMMIT=1
            AUTO_PUSH=1
            shift
            ;;
        --git-author-name)
            [[ $# -lt 2 ]] && { echo "错误: --git-author-name 需要参数" >&2; exit 1; }
            GIT_AUTHOR_NAME_OVERRIDE="$2"
            shift 2
            ;;
        --git-author-email)
            [[ $# -lt 2 ]] && { echo "错误: --git-author-email 需要参数" >&2; exit 1; }
            GIT_AUTHOR_EMAIL_OVERRIDE="$2"
            shift 2
            ;;
        --operator)
            [[ $# -lt 2 ]] && { echo "错误: --operator 需要参数" >&2; exit 1; }
            CLI_OPERATOR="$2"
            shift 2
            ;;
        -m|--msg)
            [[ $# -lt 2 ]] && { echo "错误: -m/--msg 需要参数" >&2; exit 1; }
            COMMIT_MSG="$2"
            shift 2
            ;;
        --msg-file)
            [[ $# -lt 2 ]] && { echo "错误: --msg-file 需要参数" >&2; exit 1; }
            MSG_FILE="$2"
            shift 2
            ;;
        --kernel-version)
            [[ $# -lt 2 ]] && { echo "错误: --kernel-version 需要参数" >&2; exit 1; }
            KERNEL_VERSION_OVERRIDE="$2"
            shift 2
            ;;
        --nm-policy)
            [[ $# -lt 2 ]] && { echo "错误: --nm-policy 需要参数 (ask|keep|clean)" >&2; exit 1; }
            NM_POLICY="$2"
            shift 2
            ;;
        --trash-policy)
            [[ $# -lt 2 ]] && { echo "错误: --trash-policy 需要参数 (ask|keep|clean)" >&2; exit 1; }
            TRASH_POLICY="$2"
            shift 2
            ;;
        --clean-nm)
            NM_POLICY="clean"
            shift
            ;;
        --keep-nm)
            NM_POLICY="keep"
            shift
            ;;
        --clean-trash)
            TRASH_POLICY="clean"
            shift
            ;;
        --keep-trash)
            TRASH_POLICY="keep"
            shift
            ;;
        --archive)
            CLI_ARCHIVE_UPDATE="1"
            shift
            ;;
        --no-archive)
            CLI_ARCHIVE_UPDATE="0"
            shift
            ;;
        --archive-rootfs)
            CLI_ARCHIVE_ROOTFS="1"
            shift
            ;;
        --backup-existing)
            BACKUP_EXISTING=1
            shift
            ;;
        --compress)
            [[ $# -lt 2 ]] && { echo "错误: --compress 需要参数" >&2; exit 1; }
            COMPRESS_MODE="$2"
            shift 2
            ;;
        --legacy-ext4)
            LEGACY_EXT4=1
            shift
            ;;
        --skip-verify)
            SKIP_VERIFY=1
            shift
            ;;
        --skip-apt-check)
            SKIP_APT_CHECK=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            show_help
            exit 0
            ;;
        *)
            echo "错误: 未知参数 $1" >&2
            show_help
            exit 1
            ;;
    esac
done

case "$COMPRESS_MODE" in
    none|7z|zst) ;;
    *)
        echo "错误: --compress 仅支持 none / 7z / zst" >&2
        exit 1
        ;;
esac

case "$NM_POLICY" in
    ask|keep|clean) ;;
    *)
        echo "错误: --nm-policy 仅支持 ask / keep / clean" >&2
        exit 1
        ;;
esac

case "$TRASH_POLICY" in
    ask|keep|clean) ;;
    *)
        echo "错误: --trash-policy 仅支持 ask / keep / clean" >&2
        exit 1
        ;;
esac

if [[ -n "$MSG_FILE" ]]; then
    [[ -f "$MSG_FILE" ]] || { echo "错误: --msg-file 文件不存在: $MSG_FILE" >&2; exit 1; }
    COMMIT_MSG="$(cat "$MSG_FILE")"
    COMMIT_MSG="${COMMIT_MSG%$'\n'}"
fi

SRC_MODES=0
[[ -n "$BOARD_HOST" ]] && SRC_MODES=$((SRC_MODES + 1))
[[ -n "$BOARD_IMG" ]] && SRC_MODES=$((SRC_MODES + 1))
[[ $FROM_GIT -eq 1 ]] && SRC_MODES=$((SRC_MODES + 1))
if [[ $SRC_MODES -ne 1 ]]; then
    echo "错误: 必须且只能指定一种来源模式: --board / --board-img / --from-git" >&2
    show_help
    exit 1
fi

abs_dir() {
    local d="$1"
    (cd "$d" && pwd)
}

resolve_cwd_path() {
    local p="$1"
    if [[ "$p" = /* ]]; then
        echo "$p"
    else
        echo "${PWD}/${p}"
    fi
}

# Pre-resolve candidate data repo so ${REPO_DIR}/sdk.conf can still work as fallback
TENTATIVE_REPO=""
if [[ -n "$CLI_REPO" ]]; then
    [[ -d "$CLI_REPO" ]] || { echo "错误: -r/--repo 目录不存在: $CLI_REPO" >&2; exit 1; }
    TENTATIVE_REPO="$(abs_dir "$CLI_REPO")"
elif [[ -n "$ENV_ROOTFS_REPO" ]]; then
    [[ -d "$ENV_ROOTFS_REPO" ]] || { echo "错误: ROOTFS_REPO 目录不存在: $ENV_ROOTFS_REPO" >&2; exit 1; }
    TENTATIVE_REPO="$(abs_dir "$ENV_ROOTFS_REPO")"
elif [[ -f "${PWD}/base.conf" || -d "${PWD}/meta" || -d "${PWD}/overlay" ]]; then
    TENTATIVE_REPO="$PWD"
fi

# Resolve SDK Profile (optional)
PROFILE_PATH=""
if [[ -n "$CLI_PROFILE" ]]; then
    PROFILE_PATH="$(resolve_cwd_path "$CLI_PROFILE")"
    [[ -f "$PROFILE_PATH" ]] || { echo "错误: 指定的 Profile 不存在: $PROFILE_PATH" >&2; exit 1; }
elif [[ -n "$ENV_SDK_PROFILE" ]]; then
    PROFILE_PATH="$(resolve_cwd_path "$ENV_SDK_PROFILE")"
    [[ -f "$PROFILE_PATH" ]] || { echo "错误: 环境变量 SDK_PROFILE 指定的 Profile 不存在: $PROFILE_PATH" >&2; exit 1; }
elif [[ -n "$TENTATIVE_REPO" && -f "${TENTATIVE_REPO}/sdk.conf" ]]; then
    PROFILE_PATH="${TENTATIVE_REPO}/sdk.conf"
fi

if [[ -n "$PROFILE_PATH" ]]; then
    # shellcheck disable=SC1090
    source "$PROFILE_PATH"
fi

# Final REPO_DIR precedence: CLI -r > env ROOTFS_REPO > Profile ROOTFS_REPO > PWD auto-detect
REPO_DIR=""
if [[ -n "$CLI_REPO" ]]; then
    REPO_DIR="$(abs_dir "$CLI_REPO")"
elif [[ -n "$ENV_ROOTFS_REPO" ]]; then
    REPO_DIR="$(abs_dir "$ENV_ROOTFS_REPO")"
elif [[ -n "${ROOTFS_REPO:-}" ]]; then
    [[ -d "$ROOTFS_REPO" ]] || { echo "错误: Profile 中 ROOTFS_REPO 目录不存在: $ROOTFS_REPO" >&2; exit 1; }
    REPO_DIR="$(abs_dir "$ROOTFS_REPO")"
elif [[ -n "$TENTATIVE_REPO" ]]; then
    REPO_DIR="$TENTATIVE_REPO"
fi

if [[ -n "$REPO_DIR" && -f "${REPO_DIR}/base.conf" ]]; then
    # shellcheck disable=SC1091
    source "${REPO_DIR}/base.conf"
fi

PROFILE_NAME="${PROFILE_NAME:-$([[ -n "$PROFILE_PATH" ]] && basename "$PROFILE_PATH" || echo "standalone")}"
PROFILE_DESC="${PROFILE_DESC:-}"
CHIP_FAMILY="${CHIP_FAMILY:-}"
SDK_DIR="${SDK_DIR:-}"
if [[ -z "${SDK_USER:-}" ]]; then
    SDK_USER="${ROOTFS_KIT_DEFAULT_SDK_USER:-${SUDO_USER:-}}"
fi
if [[ -z "${SDK_USER:-}" ]]; then
    for _probe_dir in "$SDK_DIR" "$REPO_DIR" "$TOOL_DIR"; do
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
WORK_BASE="${WORK_BASE:-/tmp/rootfs_kit_work}"
RELEASE_OUT_DIR="${RELEASE_OUT_DIR:-${ROOTFS_KIT_DEFAULT_RELEASE_OUT_DIR:-${TOOL_DIR}/out}}"
SDK_KERNEL_GIT_DIR="${SDK_KERNEL_GIT_DIR:-$([[ -n "$SDK_DIR" ]] && echo "${SDK_DIR}/kernel" || echo "")}"
SDK_EXPECTED_KERNEL_BRANCH="${SDK_EXPECTED_KERNEL_BRANCH:-}"
ROOTFS_EXPECTED_BRANCH="${ROOTFS_EXPECTED_BRANCH:-}"
SDK_PRE_BUILD_CMD="${SDK_PRE_BUILD_CMD:-}"
SDK_BUILD_UBOOT_CMD="${SDK_BUILD_UBOOT_CMD-./build.sh uboot}"
SDK_BUILD_KERNEL_CMD="${SDK_BUILD_KERNEL_CMD-./build.sh kernel}"
SDK_BUILD_KERNEL_MULTIDTB_CMD="${SDK_BUILD_KERNEL_MULTIDTB_CMD-./build.sh kernel_multidtb}"
SDK_BUILD_FIRMWARE_CMD="${SDK_BUILD_FIRMWARE_CMD-./build.sh firmware}"
SDK_BUILD_UPDATEIMG_CMD="${SDK_BUILD_UPDATEIMG_CMD-./build.sh updateimg}"
SDK_POST_UPDATEIMG_CMD="${SDK_POST_UPDATEIMG_CMD:-}"
DEFAULT_BOARD="${DEFAULT_BOARD:-}"
ARCHIVE_UPDATE_IMG="${ARCHIVE_UPDATE_IMG:-1}"
ARCHIVE_ROOTFS_IMG="${ARCHIVE_ROOTFS_IMG:-0}"
ARCHIVE_WARN_COUNT="${ARCHIVE_WARN_COUNT:-5}"
ARCHIVE_WARN_FREE_GB="${ARCHIVE_WARN_FREE_GB:-50}"
LFS_AUTO_THRESHOLD_MB="${LFS_AUTO_THRESHOLD_MB:-2}"
KO_SYNC_STRICT="${KO_SYNC_STRICT:-0}"
[[ -n "$CLI_ARCHIVE_UPDATE" ]] && ARCHIVE_UPDATE_IMG="$CLI_ARCHIVE_UPDATE"
[[ -n "$CLI_ARCHIVE_ROOTFS" ]] && ARCHIVE_ROOTFS_IMG="$CLI_ARCHIVE_ROOTFS"
BOARD_SSH_OPTS="${BOARD_SSH_OPTS:--o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new}"
BOARD_DEFAULT_ROOT="${BOARD_DEFAULT_ROOT:-/tmp/rootfs_kit_board_root}"
if [[ -z "$BOARD_ROOT" ]]; then
    BOARD_ROOT="${BOARD_DEFAULT_ROOT}.$$"
fi
BOARD_SANITIZE_MODE="${BOARD_SANITIZE_MODE:-hw_export_rootfs}"

# Backwards compatibility: if KO_SYNC_MAP is unset/empty and WIFI_KO_MAP is populated, use WIFI_KO_MAP
if ! declare -p KO_SYNC_MAP >/dev/null 2>&1; then
    if declare -p WIFI_KO_MAP >/dev/null 2>&1 && [[ ${#WIFI_KO_MAP[@]} -gt 0 ]]; then
        KO_SYNC_MAP=("${WIFI_KO_MAP[@]}")
    else
        KO_SYNC_MAP=()
    fi
elif [[ ${#KO_SYNC_MAP[@]} -eq 0 ]] && declare -p WIFI_KO_MAP >/dev/null 2>&1 && [[ ${#WIFI_KO_MAP[@]} -gt 0 ]]; then
    KO_SYNC_MAP=("${WIFI_KO_MAP[@]}")
fi

# Resolve output rootfs.ext4 target
if [[ -n "$CLI_OUT_IMG" ]]; then
    TARGET_ROOTFS_OUT="$(resolve_cwd_path "$CLI_OUT_IMG")"
elif [[ -n "${SDK_ROOTFS_OUT:-}" ]]; then
    TARGET_ROOTFS_OUT="$SDK_ROOTFS_OUT"
elif [[ -n "$SDK_DIR" ]]; then
    TARGET_ROOTFS_OUT="${SDK_DIR}/rockdev/rootfs.ext4"
else
    TARGET_ROOTFS_OUT="${RELEASE_OUT_DIR}/rootfs_$(date '+%Y%m%d%H%M%S').ext4"
fi

# Default behavior: diff extraction + Git commit are enabled by default in board / board-img modes
if [[ $NO_COMMIT -eq 1 && $AUTO_PUSH -eq 1 ]]; then
    echo "错误: --no-commit 与 --auto-push 不能同时使用。" >&2
    exit 1
fi
if [[ $NO_EXTRACT -eq 1 && ( "$CLI_AUTO_COMMIT" == "1" || $AUTO_PUSH -eq 1 ) ]]; then
    echo "错误: 已指定 --no-extract（跳过差异提取），不能同时使用 --auto-commit / --auto-push。" >&2
    exit 1
fi
if [[ $FROM_GIT -eq 0 && $NO_EXTRACT -eq 0 ]]; then
    if [[ $NO_COMMIT -eq 0 ]]; then
        AUTO_COMMIT=1
    else
        AUTO_COMMIT=0
    fi
elif [[ "$CLI_AUTO_COMMIT" == "1" ]]; then
    AUTO_COMMIT=1
fi

# Validate mode combinations cleanly before executing
if [[ $BUILD_KERNEL -eq 1 && $BUILD_KERNEL_MULTIDTB -eq 1 ]]; then
    echo "错误: --build-kernel (单设备树) 与 --build-kernel-multidtb (多设备树) 互斥，请仅选择其一。" >&2
    exit 1
fi
if [[ -z "$SDK_DIR" && ( $BUILD_UBOOT -eq 1 || $BUILD_KERNEL -eq 1 || $BUILD_KERNEL_MULTIDTB -eq 1 ) ]]; then
    echo "错误: 未配置 SDK_DIR (当前为无 SDK 独立模式)，无法执行 --build-uboot / --build-kernel / --build-kernel-multidtb。" >&2
    exit 1
fi
if [[ $FROM_GIT -eq 1 && -z "$REPO_DIR" ]]; then
    echo "错误: --from-git 模式必须指定根文件系统数据仓 (-r/--repo 或 Profile 中的 ROOTFS_REPO)。" >&2
    exit 1
fi
if [[ $FROM_GIT -eq 0 && $NO_EXTRACT -eq 0 && -z "$REPO_DIR" ]]; then
    ui_err "默认启用【差异提取 + Git 提交】，但当前未配置根文件系统数据仓 (-r/--repo 或 Profile 中的 ROOTFS_REPO)！"
    echo "  请在 Profile 中配置 ROOTFS_REPO 或通过 -r <数据仓目录> 指定；" >&2
    echo "  如确实要强制跳过差异提取与 Git 提交，请显式传入 --no-extract。" >&2
    exit 1
fi
if [[ $AUTO_COMMIT -eq 1 && -z "$REPO_DIR" ]]; then
    echo "错误: Git 自动提交需要指定根文件系统数据仓 (-r/--repo 或 Profile 中的 ROOTFS_REPO)。" >&2
    exit 1
fi

resolve_input_path() {
    local p="$1"
    if [[ "$p" = /* ]]; then
        echo "$p"
    elif [[ -e "${PWD}/${p}" ]]; then
        echo "${PWD}/${p}"
    elif [[ -n "$REPO_DIR" ]]; then
        echo "${REPO_DIR}/${p}"
    else
        echo "${PWD}/${p}"
    fi
}

DEBUGFS_BIN="$(command -v debugfs 2>/dev/null || true)"
if [[ -z "$DEBUGFS_BIN" && -x /usr/sbin/debugfs ]]; then
    DEBUGFS_BIN="/usr/sbin/debugfs"
elif [[ -z "$DEBUGFS_BIN" && -x /sbin/debugfs ]]; then
    DEBUGFS_BIN="/sbin/debugfs"
fi

run_as_sdk_user() {
    local cmd_str="$1"
    if [[ "$(id -un)" == "$SDK_USER" ]]; then
        bash -c "$cmd_str"
    elif [[ $EUID -eq 0 ]]; then
        su -s /bin/bash "$SDK_USER" -c "$cmd_str"
    else
        echo "错误: 需要以 ${SDK_USER} 或 root 身份执行: $cmd_str" >&2
        exit 1
    fi
}

# Resolve branch-aware KO entries via lib_ko.sh
resolve_ko_entries() {
    local kver="${1:-unknown}"
    rk_select_ko_rules "$REPO_DIR" "$SDK_KERNEL_GIT_DIR"
    rk_resolve_ko_entries "$kver"
}

# Preflight Git identity & remote push reachability before doing heavy build work.
# mode: "warn" (dry-run) or "strict" (formal run)
preflight_git_repo() {
    local mode="${1:-warn}"
    [[ -n "$REPO_DIR" ]] || return 0
    if ! git -c safe.directory='*' -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        if [[ $AUTO_COMMIT -eq 1 && "$mode" == "strict" ]]; then
            ui_err "数据仓不是有效 Git 仓库，无法执行 --auto-commit: $REPO_DIR"
            exit 1
        fi
        return 0
    fi

    local failed=0
    local g_name g_email g_src
    if [[ -n "$GIT_AUTHOR_NAME_OVERRIDE" ]]; then
        g_name="$GIT_AUTHOR_NAME_OVERRIDE"
        g_src="本次临时指定"
    else
        # 严格仅读取数据仓本地 .git/config，禁止回退读取 ~/.gitconfig 防多人共用机器误用
        g_name="$(run_as_sdk_user "git -C '$REPO_DIR' config --local user.name 2>/dev/null || true")"
        g_src="仓库本地 .git/config"
    fi
    if [[ -n "$GIT_AUTHOR_EMAIL_OVERRIDE" ]]; then
        g_email="$GIT_AUTHOR_EMAIL_OVERRIDE"
    else
        g_email="$(run_as_sdk_user "git -C '$REPO_DIR' config --local user.email 2>/dev/null || true")"
    fi

    if [[ -z "$g_name" || -z "$g_email" ]]; then
        if [[ $AUTO_COMMIT -eq 1 ]]; then
            if [[ "$mode" == "strict" ]]; then
                ui_err "数据仓本地 .git/config 未配置 user.name / user.email（已禁止回退读取 ~/.gitconfig），无法自动提交！"
                echo "  请在数据仓配置: git -C '$REPO_DIR' config --local user.name 'YourName' && git -C '$REPO_DIR' config --local user.email 'you@example.com'" >&2
                echo "  或通过 --git-author-name / --git-author-email 仅本次临时指定。" >&2
                failed=1
            else
                ui_warn "数据仓本地 .git/config 未配置 user.name/email（不回退 ~/.gitconfig），正式自动提交会报错"
            fi
        elif [[ "$mode" == "warn" ]]; then
            ui_warn "数据仓本地 .git/config 尚未配置 user.name/email（不回退 ~/.gitconfig）"
        fi
    elif [[ "$mode" == "warn" ]]; then
        ui_ok "Git 提交身份: ${g_name} <${g_email}> (${g_src})"
    fi

    if [[ $AUTO_PUSH -eq 1 || "$mode" == "warn" ]]; then
        local askpass_env rw_args
        askpass_env="$(rk_git_askpass_env_str)"
        rw_args="$(rk_git_rewrite_args_str)"
        if run_as_sdk_user "git -C '$REPO_DIR' remote get-url origin >/dev/null 2>&1"; then
            if run_as_sdk_user "${askpass_env}git ${rw_args}-C '$REPO_DIR' ls-remote --heads origin >/dev/null 2>&1"; then
                [[ "$mode" == "warn" ]] && ui_ok "Git 远端 origin 非交互认证连通正常"
            else
                if [[ $AUTO_PUSH -eq 1 && "$mode" == "strict" ]]; then
                    ui_err "Git 远端 origin 非交互认证失败，无法执行 --auto-push！"
                    echo "  请先在 Web 个人设置中保存 Gitea 访问令牌（或以 ${SDK_USER} 配置免密凭据/SSH Key），或去掉 --auto-push。" >&2
                    failed=1
                elif [[ "$mode" == "warn" ]]; then
                    ui_warn "Git 远端 origin 当前无法非交互免密访问（若要使用 --auto-push 请先配置凭据或 Gitea Token）"
                fi
            fi
        elif [[ $AUTO_PUSH -eq 1 && "$mode" == "strict" ]]; then
            ui_err "数据仓未配置 origin 远端，无法执行 --auto-push。"
            failed=1
        fi
    fi

    if [[ $failed -ne 0 && "$mode" == "strict" ]]; then
        exit 1
    fi
    return "$failed"
}

check_archive_hints() {
    local sub_rel="${1:-$ARCHIVE_SUBPATH}"
    local rel_base="${RELEASE_OUT_DIR}/${sub_rel}"
    local probe_dir="$RELEASE_OUT_DIR"
    while [[ ! -d "$probe_dir" && "$probe_dir" != "/" ]]; do
        probe_dir="$(dirname "$probe_dir")"
    done

    local free_gb=""
    free_gb="$(df -BG --output=avail "$probe_dir" 2>/dev/null | awk 'NR==2{gsub(/G/,"",$1); print $1}' || true)"

    local arch_count=0 total_size="0"
    if [[ -d "$rel_base" ]]; then
        arch_count="$(find "$rel_base" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended -regex '.*/[0-9]{8}_[0-9]{6}$' 2>/dev/null | wc -l)"
        total_size="$(du -sh "$rel_base" 2>/dev/null | awk '{print $1}' || echo '0')"
    fi

    ui_info "归档空间概况 (${rel_base}): 历史发布 ${arch_count} 份 (目录占用 ${total_size})，所在磁盘剩余 ${free_gb:-?} GB"
    if [[ "$arch_count" =~ ^[0-9]+$ && "$ARCHIVE_WARN_COUNT" =~ ^[0-9]+$ && $arch_count -gt $ARCHIVE_WARN_COUNT ]]; then
        ui_warn "历史归档数量 (${arch_count}) 已超过提醒阈值 (${ARCHIVE_WARN_COUNT})，建议适时手动清理旧版本目录（工具不会自动删除历史包）。"
    fi
    if [[ "$free_gb" =~ ^[0-9]+$ && "$ARCHIVE_WARN_FREE_GB" =~ ^[0-9]+$ && $free_gb -lt $ARCHIVE_WARN_FREE_GB ]]; then
        ui_warn "归档盘剩余空间 (${free_gb} GB) 已低于提醒阈值 (${ARCHIVE_WARN_FREE_GB} GB)，请注意释放空间！"
    fi
}

ensure_overlay_lfs_rules() {
    [[ -n "$REPO_DIR" ]] || return 0
    git -c safe.directory='*' -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
    [[ -d "${REPO_DIR}/overlay" ]] || return 0

    local attr_file="${REPO_DIR}/.gitattributes"
    if [[ ! -f "$attr_file" && -f "${TOOL_DIR}/templates/rootfs-repo.gitattributes" ]]; then
        cp "${TOOL_DIR}/templates/rootfs-repo.gitattributes" "$attr_file"
        ui_info "已从模板初始化数据仓 .gitattributes"
    fi

    local thresh="${LFS_AUTO_THRESHOLD_MB:-2}"
    local added=0 rel f_attr
    local -a new_rules=()
    while IFS= read -r rel; do
        [[ -n "$rel" ]] || continue
        f_attr="$(git -c safe.directory='*' -C "$REPO_DIR" check-attr filter -- "$rel" 2>/dev/null | awk -F': ' '{print $NF}')"
        if [[ "$f_attr" != "lfs" ]]; then
            new_rules+=("$rel")
        fi
    done < <(find "${REPO_DIR}/overlay" -type f -size "+${thresh}M" -printf 'overlay/%P\n' 2>/dev/null | sort)

    if [[ ${#new_rules[@]} -gt 0 ]]; then
        {
            printf '\n# 自动补录大体积文件 (>=%sMB, Git LFS)\n' "$thresh"
            for rel in "${new_rules[@]}"; do
                printf '%s filter=lfs diff=lfs merge=lfs -text\n' "$rel"
            done
        } >> "$attr_file"
        added="${#new_rules[@]}"
        ui_ok "Git LFS 自动兜底: 新增 ${added} 个 >=${thresh}MB 大文件至 ${attr_file}"
    else
        ui_ok "Git LFS 校验通过: overlay 内所有 >=${thresh}MB 文件均已命中 LFS 规则"
    fi
    local sdk_grp_attr
    sdk_grp_attr="$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")"
    chown "${SDK_USER}:${sdk_grp_attr}" "$attr_file" 2>/dev/null || true
}

declare -a RK_TIMING_LABELS=()
declare -a RK_TIMING_SECS=()
RK_CUR_TIMER_LABEL=""
RK_CUR_TIMER_START=0
RK_BUILD_START_EPOCH=0

rk_timer_start() {
    RK_CUR_TIMER_LABEL="$1"
    RK_CUR_TIMER_START="$(date +%s)"
}

rk_timer_end() {
    if [[ -n "$RK_CUR_TIMER_LABEL" ]]; then
        local now dur
        now="$(date +%s)"
        dur=$(( now - RK_CUR_TIMER_START ))
        RK_TIMING_LABELS+=("$RK_CUR_TIMER_LABEL")
        RK_TIMING_SECS+=("$dur")
        RK_CUR_TIMER_LABEL=""
    fi
}

validate_expected_branches() {
    local mode="${1:-strict}"
    local failed=0
    if [[ -n "$SDK_EXPECTED_KERNEL_BRANCH" && -n "$SDK_KERNEL_GIT_DIR" ]] && \
       git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        local cur_kb
        cur_kb="$(git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        if [[ "$cur_kb" != "$SDK_EXPECTED_KERNEL_BRANCH" ]]; then
            echo "错误: Kernel 当前分支 (${cur_kb}) 与 Profile 期望分支 (${SDK_EXPECTED_KERNEL_BRANCH}) 不一致！" >&2
            failed=1
        fi
    fi
    if [[ -n "$ROOTFS_EXPECTED_BRANCH" && -n "$REPO_DIR" ]] && \
       git -c safe.directory='*' -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        local cur_rb
        cur_rb="$(git -c safe.directory='*' -C "$REPO_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        if [[ "$cur_rb" != "$ROOTFS_EXPECTED_BRANCH" ]]; then
            echo "错误: 数据仓当前分支 (${cur_rb}) 与 Profile 期望分支 (${ROOTFS_EXPECTED_BRANCH}) 不一致！" >&2
            failed=1
        fi
    fi
    if [[ $failed -ne 0 && "$mode" == "strict" ]]; then
        exit 1
    fi
    return "$failed"
}

inspect_environment() {
    local tool_sha data_branch update_path lock_info
    tool_sha="$(git -c safe.directory='*' -C "$TOOL_DIR" rev-parse --short HEAD 2>/dev/null || echo 'no-git')"
    echo "=== [Dry-Run / 环境检查] ==="
    echo "工具仓目录:   $TOOL_DIR (commit: $tool_sha)"
    echo "Profile:      ${PROFILE_NAME}$([[ -n "$PROFILE_DESC" ]] && echo " — ${PROFILE_DESC}") ($([[ -n "$PROFILE_PATH" ]] && echo "$PROFILE_PATH" || echo "无 SDK 独立模式"))"

    if [[ -n "$REPO_DIR" ]]; then
        data_branch="$(git -c safe.directory='*' -C "$REPO_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'no-git')"
        echo "数据仓目录:   $REPO_DIR (分支: $data_branch)"
        if lock_info="$(rk_probe_lock repo "$REPO_DIR")"; then
            echo "  [并发锁]    🔒 数据仓当前正被占用: $lock_info"
        else
            echo "  [并发锁]    空闲"
        fi
    else
        echo "数据仓目录:   未配置 (跳过 Git 差异提取)"
    fi

    if [[ -n "$SDK_DIR" ]]; then
        echo "SDK 目录:     $SDK_DIR (预期属主: $SDK_USER)"
        [[ -d "$SDK_DIR" ]] || { echo "错误: SDK 目录不存在: $SDK_DIR" >&2; exit 1; }
        if lock_info="$(rk_probe_lock sdk "$SDK_DIR")"; then
            echo "  [并发锁]    🔒 SDK 当前正被占用: $lock_info"
        else
            echo "  [并发锁]    空闲"
        fi
        if [[ -n "$SDK_KERNEL_GIT_DIR" ]] && git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            local k_branch k_sha
            k_branch="$(git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
            k_sha="$(git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
            echo "Kernel Git:   ${k_branch} @ ${k_sha}"
        fi
        update_path="${SDK_UPDATE_IMG_PATH:-${SDK_DIR}/rockdev/update.img}"
        if [[ -f "$update_path" ]]; then
            echo "现有 update:  $update_path (实际大小: $(du -h --apparent-size "$update_path" | awk '{print $1}'), mtime: $(stat -c '%y' "$update_path" | cut -d'.' -f1))"
        fi
    else
        echo "SDK 模式:     无 SDK 独立模式 (不执行 uboot/kernel/firmware/updateimg)"
    fi

    validate_expected_branches "warn" || true
    preflight_git_repo "warn" || true
    if [[ $FROM_GIT -eq 1 && -n "$GIT_REF" && -n "$REPO_DIR" ]]; then
        local ref_info
        if ref_info="$(run_as_sdk_user "git -C '$REPO_DIR' show -s --format='%h %s' '${GIT_REF}^{commit}' 2>/dev/null")"; then
            ui_ok "目标历史提交 (--git-ref): ${GIT_REF} -> ${ref_info}"
        else
            ui_err "目标历史提交 (--git-ref) 无效: ${GIT_REF}（在数据仓中不存在）"
        fi
    fi
    check_archive_hints "$(printf '%s' "${PROFILE_ARCHIVE_KEY:-$PROFILE_NAME}" | tr -c 'A-Za-z0-9._-' '_')"

    echo "输出目标:     $TARGET_ROOTFS_OUT"
    if [[ -f "$TARGET_ROOTFS_OUT" ]]; then
        echo "现有输出镜像: $TARGET_ROOTFS_OUT (实际大小: $(du -h --apparent-size "$TARGET_ROOTFS_OUT" | awk '{print $1}'), mtime: $(stat -c '%y' "$TARGET_ROOTFS_OUT" | cut -d'.' -f1))"
    else
        echo "现有输出镜像: 尚未生成 ($TARGET_ROOTFS_OUT)"
    fi

    rk_select_ko_rules "$REPO_DIR" "$SDK_KERNEL_GIT_DIR"
    if [[ ${#RK_ACTIVE_KO_MAP[@]} -gt 0 || "$RK_KO_RULE_SOURCE" == *"NONE"* ]]; then
        local dry_kver="unknown"
        if [[ -n "$SDK_KERNEL_GIT_DIR" && -f "${SDK_KERNEL_GIT_DIR}/include/config/kernel.release" ]]; then
            dry_kver="$(head -n 1 "${SDK_KERNEL_GIT_DIR}/include/config/kernel.release" | tr -d '\r\n')"
        fi
        local -a resolved_ko=()
        while IFS= read -r line; do
            [[ -n "$line" ]] && resolved_ko+=("$line")
        done < <(rk_resolve_ko_entries "$dry_kver")
        echo "--- 内核模块校验 (${#RK_ACTIVE_KO_MAP[@]} 条规则 -> 展开 ${#resolved_ko[@]} 项, KVER=${dry_kver}) ---"
        echo "  规则来源: ${RK_KO_RULE_SOURCE}"
        local tmp_ko_dir entry st src_full dst_abs src_spec src_sha dst_sha tmp_dump
        tmp_ko_dir="$(mktemp -d /tmp/ko_dryrun.XXXXXX)"
        for entry in "${resolved_ko[@]+"${resolved_ko[@]}"}"; do
            IFS=$'\t' read -r st src_full dst_abs src_spec <<< "$entry"
            if [[ "$st" != "OK" ]]; then
                echo "  [MISS] 源模块缺失或通配符无匹配: $src_full"
                continue
            fi
            src_sha="$(sha256sum "$src_full" | awk '{print $1}')"
            echo "  SRC  $(basename "$src_full") (${src_spec}) -> sha256:${src_sha:0:16}... ($(stat -c '%s' "$src_full") B)"
            if [[ -n "$DEBUGFS_BIN" && -f "$TARGET_ROOTFS_OUT" ]]; then
                tmp_dump="${tmp_ko_dir}/$(basename "$dst_abs")"
                rm -f "$tmp_dump"
                "$DEBUGFS_BIN" -R "dump ${dst_abs} ${tmp_dump}" "$TARGET_ROOTFS_OUT" >/dev/null 2>&1 || true
                if [[ -s "$tmp_dump" ]]; then
                    dst_sha="$(sha256sum "$tmp_dump" | awk '{print $1}')"
                    if [[ "$src_sha" == "$dst_sha" ]]; then
                        echo "    rootfs:${dst_abs} -> 匹配 (一致)"
                    else
                        echo "    rootfs:${dst_abs} -> 不一致! (rootfs sha256:${dst_sha:0:16}...)"
                    fi
                else
                    echo "    rootfs:${dst_abs} -> 镜像中未找到或无法读取"
                fi
            else
                echo "    rootfs:${dst_abs} -> 跳过只读镜像内比对 (debugfs=${DEBUGFS_BIN:-none})"
            fi
        done
        rm -rf "$tmp_ko_dir"
    fi

    if [[ -n "$BOARD_HOST" ]]; then
        echo "--- 板端只读连通性检查 ($BOARD_HOST) ---"
        if lock_info="$(rk_probe_lock board "$BOARD_HOST")"; then
            echo "  [并发锁] 🔒 开发板当前正被占用: $lock_info"
        else
            echo "  [并发锁] 空闲"
        fi
        local dry_ssh_dir
        dry_ssh_dir="$(mktemp -d /tmp/rk_dryssh.XXXXXX)"
        DRY_SSH_DIR="$dry_ssh_dir"
        trap 'rm -rf "${DRY_SSH_DIR:-}" 2>/dev/null || true' EXIT TERM INT
        if rk_ssh_open "$BOARD_HOST" "$dry_ssh_dir" "$BOARD_SSH_OPTS" 1 "$BOARD_PASS_FILE"; then
            rk_ssh_exec "hostname; uname -a; grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release 2>/dev/null || true" || true
            rk_ssh_close
            echo "  板端 SSH 连通正常。"
        else
            echo "  警告: 无法连接板端 $BOARD_HOST" >&2
        fi
        rm -rf "$dry_ssh_dir"
        DRY_SSH_DIR=""
    fi
}

if [[ $DRY_RUN -eq 1 ]]; then
    inspect_environment
    local_fw=0
    local_up=0
    if [[ -n "$SDK_DIR" ]]; then
        [[ $SKIP_FIRMWARE -eq 0 && -n "$SDK_BUILD_FIRMWARE_CMD" ]] && local_fw=1
        [[ $SKIP_UPDATEIMG -eq 0 && -n "$SDK_BUILD_UPDATEIMG_CMD" ]] && local_up=1
    fi
    echo "--- 计划执行动作 ---"
    echo "  1) 来源模式: $([[ -n "$BOARD_HOST" ]] && echo "board=$BOARD_HOST" || ([[ -n "$BOARD_IMG" ]] && echo "board-img=$BOARD_IMG" || echo "from-git"))"
    echo "  2) build uboot=$BUILD_UBOOT, build kernel=$BUILD_KERNEL, build kernel_multidtb=$BUILD_KERNEL_MULTIDTB, sync-ko=$SYNC_KO"
    echo "  3) /etc/buildinfo: $([[ -n "${COMMIT_MSG//[$' \t\r\n']/}" ]] && echo "已提供版本说明 (${#COMMIT_MSG} chars)" || echo "未传入 (正式执行必须通过 -m/--msg 或 --msg-file 指定，或在终端交互输入)")"
    echo "  4) 敏感残留策略: nm=${NM_POLICY}, trash=${TRASH_POLICY}"
    echo "  5) extract_diff=$(( (FROM_GIT == 0 && NO_EXTRACT == 0) ? 1 : 0 )), auto-commit=$AUTO_COMMIT, auto-push=$AUTO_PUSH"
    echo "  6) pack_rootfs (--from-dir, legacy=$LEGACY_EXT4, compress=$COMPRESS_MODE) -> $TARGET_ROOTFS_OUT"
    echo "  7) SDK firmware=${local_fw}, updateimg=${local_up}, archive_update=${ARCHIVE_UPDATE_IMG}, archive_rootfs=${ARCHIVE_ROOTFS_IMG}, backup_existing=${BACKUP_EXISTING}"
    echo "[Dry-Run 完成] 未做任何写入。"
    exit 0
fi

if [[ $EUID -ne 0 ]]; then
    echo "错误: 正式执行请使用 sudo -E ./scripts/release_build.sh ... (或加上 --dry-run 做只读预检)。" >&2
    exit 1
fi

for cmd in python3 rsync git bash mke2fs e2fsck resize2fs tune2fs flock; do
    command -v "$cmd" >/dev/null 2>&1 || { echo "错误: 缺少必要命令: $cmd" >&2; exit 1; }
done

if [[ -n "$SDK_DIR" ]]; then
    [[ -d "$SDK_DIR" ]] || { echo "错误: SDK 目录不存在: $SDK_DIR" >&2; exit 1; }
fi

validate_expected_branches "strict"
preflight_git_repo "strict"

# Mandatory version message for /etc/buildinfo (optional in --from-git restore mode)
if [[ $FROM_GIT -eq 0 ]]; then
    if [[ -z "${COMMIT_MSG//[$' \t\r\n']/}" ]]; then
        if [[ -t 0 ]]; then
            echo ""
            echo "请输入版本说明（将写入目标镜像 /etc/buildinfo，支持多行输入，在单独一行输入 . 结束）："
            COMMIT_MSG=""
            while IFS= read -r line; do
                [[ "$line" == "." ]] && break
                [[ -n "$line" ]] && COMMIT_MSG+="${line}"$'\n'
            done
            COMMIT_MSG="${COMMIT_MSG%$'\n'}"
        fi
    fi
    if [[ -z "${COMMIT_MSG//[$' \t\r\n']/}" ]]; then
        echo "错误: 必须显式传入版本信息以写入 /etc/buildinfo！" >&2
        echo "请使用 -m/--msg \"<版本说明>\" 或 --msg-file <文件> 传入，或在交互终端中输入。" >&2
        exit 1
    fi
fi

PROFILE_SAFE="$(printf '%s' "${PROFILE_ARCHIVE_KEY:-$PROFILE_NAME}" | tr -c 'A-Za-z0-9._-' '_')"
PROFILE_DIR_SAFE="$(printf '%s' "$PROFILE_NAME" | tr -c 'A-Za-z0-9._-' '_')"
BUILD_OPERATOR="${CLI_OPERATOR:-${ROOTFS_KIT_OPERATOR:-}}"
OPERATOR_SAFE="$(printf '%s' "$BUILD_OPERATOR" | tr -c 'A-Za-z0-9._-' '_' | sed 's/^_*//;s/_*$//')"
if [[ -n "$OPERATOR_SAFE" ]]; then
    ARCHIVE_SUBPATH="${OPERATOR_SAFE}/${PROFILE_DIR_SAFE}"
else
    ARCHIVE_SUBPATH="${PROFILE_SAFE}"
fi
RUN_STAMP="$(date '+%Y%m%d_%H%M%S')"
mkdir -p "$WORK_BASE" 2>/dev/null || true
WORK_RUN="$(mktemp -d "${WORK_BASE%/}/run.${PROFILE_SAFE}.$$.XXXXXX" 2>/dev/null || mktemp -d "/tmp/rk_run.$$.XXXXXX")"
BOARD_MOUNTED=0

cleanup() {
    set +e
    if [[ -n "${GIT_REF_WORKTREE:-}" && -d "${GIT_REF_WORKTREE}" && -n "${REPO_DIR:-}" ]]; then
        run_as_sdk_user "git -C '$REPO_DIR' worktree remove --force '$GIT_REF_WORKTREE' >/dev/null 2>&1 || true"
        rm -rf "${GIT_REF_WORKTREE}" 2>/dev/null || true
    fi
    if [[ $BOARD_MOUNTED -eq 1 && -n "$BOARD_HOST" ]]; then
        rk_ssh_exec "umount '$BOARD_ROOT' 2>/dev/null || umount -l '$BOARD_ROOT' 2>/dev/null || true; rmdir '$BOARD_ROOT' 2>/dev/null || true" >/dev/null 2>&1 || true
    fi
    rk_ssh_close
    if [[ -n "${WORK_RUN:-}" && -d "$WORK_RUN" ]]; then
        while IFS= read -r mp; do
            [[ -n "$mp" ]] || continue
            umount "$mp" 2>/dev/null || umount -l "$mp" 2>/dev/null || true
        done < <(awk -v pfx="${WORK_RUN}/" 'index($2, pfx) == 1 { print $2 }' /proc/mounts | tac)
        rm -rf "$WORK_RUN"
    fi
    rk_release_all_locks
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# Acquire kernel flock locks BEFORE touching SDK, board, or Git data repo
if [[ -n "$SDK_DIR" ]]; then
    rk_acquire_lock sdk "$SDK_DIR" "SDK=${SDK_DIR}" "init" || exit 1
fi
if [[ -n "$BOARD_HOST" ]]; then
    rk_acquire_lock board "$BOARD_HOST" "开发板=${BOARD_HOST}" "init" || exit 1
fi
NEED_REPO_LOCK=0
if [[ -n "$REPO_DIR" ]]; then
    if [[ $FROM_GIT -eq 1 || $NO_EXTRACT -eq 0 || $AUTO_COMMIT -eq 1 || $SYNC_KO -eq 1 ]]; then
        NEED_REPO_LOCK=1
    fi
fi
if [[ $NEED_REPO_LOCK -eq 1 ]]; then
    rk_acquire_lock repo "$REPO_DIR" "数据仓=${REPO_DIR}" "init" || exit 1
fi

# Persist full build log to disk (and copy into release archive dir on completion)
BUILD_LOG_DIR="${WORK_BASE%/}/logs"
mkdir -p "$BUILD_LOG_DIR"
BUILD_LOG_PATH="${BUILD_LOG_DIR}/build_${PROFILE_SAFE}_${RUN_STAMP}.log"
LAST_ARCH_DIR=""
RK_BUILD_START_EPOCH="$(date +%s)"
exec > >(tee -a "$BUILD_LOG_PATH") 2>&1
ui_info "构建日志文件: ${BUILD_LOG_PATH}"

prepare_source() {
    local input="$1"
    local slot="$2"
    local mnt="${WORK_RUN}/mnt_${slot}"
    local ext_dir="${WORK_RUN}/ext_${slot}"

    if [[ -d "$input" ]]; then
        echo "$input"
        return 0
    fi

    case "$input" in
        *.img|*.ext4)
            mkdir -p "$mnt"
            mount -o loop,ro "$input" "$mnt"
            echo "$mnt"
            ;;
        *.7z)
            command -v 7z >/dev/null 2>&1 || { echo "错误: 解压 .7z 需要安装 7z" >&2; exit 1; }
            mkdir -p "$ext_dir" "$mnt"
            echo "正在解压 ${input} ..." >&2
            7z x -y "-o${ext_dir}" "$input" >/dev/null
            local inner_img
            inner_img="$(find "$ext_dir" -maxdepth 3 -type f \( -name '*.img' -o -name '*.ext4' \) | awk 'NR==1{print}')"
            [[ -n "$inner_img" ]] || { echo "错误: 压缩包 ${input} 中未找到 .img/.ext4" >&2; exit 1; }
            mount -o loop,ro "$inner_img" "$mnt"
            echo "$mnt"
            ;;
        *.img.zst|*.ext4.zst)
            command -v zstd >/dev/null 2>&1 || { echo "错误: 解压 .zst 需要安装 zstd" >&2; exit 1; }
            mkdir -p "$ext_dir" "$mnt"
            local raw_img="${ext_dir}/${slot}.img"
            zstd -d -q -f "$input" -o "$raw_img"
            mount -o loop,ro "$raw_img" "$mnt"
            echo "$mnt"
            ;;
        *.tar.zst)
            command -v zstd >/dev/null 2>&1 || { echo "错误: 解压 .tar.zst 需要安装 zstd" >&2; exit 1; }
            mkdir -p "$ext_dir"
            tar --zstd --xattrs --acls --numeric-owner -xpf "$input" -C "$ext_dir"
            echo "$ext_dir"
            ;;
        *.tar.gz|*.tgz)
            mkdir -p "$ext_dir"
            tar --xattrs --acls --numeric-owner -xzpf "$input" -C "$ext_dir"
            echo "$ext_dir"
            ;;
        *)
            echo "错误: 不支持的输入格式: $input" >&2
            exit 1
            ;;
    esac
}

offline_purge_dpkg_pkg() {
    local root="$1"
    local pkg="$2"
    python3 - "$root" "$pkg" <<'PY'
import os, pathlib, sys

root = pathlib.Path(sys.argv[1]).resolve()
pkg = sys.argv[2].strip()
info_dir = root / "var" / "lib" / "dpkg" / "info"
list_file = info_dir / f"{pkg}.list"

removed_files = 0
removed_stanza = False

# 1. Delete files & symlinks recorded in dpkg .list (never escaping root, never removing shared system dirs)
pkg_private_roots = (
    "/usr/local/sunlogin",
    "/usr/local/awesunhost",
    "/usr/local/awesun",
    "/opt/apps/com.oray.sunlogin.client",
    "/opt/todesk",
)
if list_file.is_file():
    lines = [ln.strip() for ln in list_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    dirs_to_prune = []
    for rel in lines:
        if rel in ("/", "/."):
            continue
        norm = "/" + rel.lstrip("/")
        target = root / norm.lstrip("/")
        try:
            # Check parent stays inside root without following leaf symlink
            if not str(target.parent.resolve()).startswith(str(root)):
                continue
        except OSError:
            continue
        if target.is_symlink() or target.is_file():
            try:
                target.unlink()
                removed_files += 1
            except OSError:
                pass
        elif target.is_dir():
            if any(norm == pr or norm.startswith(pr + "/") for pr in pkg_private_roots):
                dirs_to_prune.append(target)
    for d in sorted(dirs_to_prune, key=lambda x: len(str(x)), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass

# 2. Remove dpkg info metadata files for pkg (e.g. .list, .md5sums, .postinst, .prerm, .postrm, .conffiles)
if info_dir.is_dir():
    for f in info_dir.iterdir():
        if f.name == pkg or f.name.startswith(f"{pkg}.") or f.name.startswith(f"{pkg}:"):
            try:
                f.unlink()
                removed_files += 1
            except OSError:
                pass

# 3. Strip pkg stanza from var/lib/dpkg/status and status-old cleanly
for st_name in ("status", "status-old"):
    st_file = root / "var" / "lib" / "dpkg" / st_name
    if not st_file.is_file():
        continue
    raw = st_file.read_text(encoding="utf-8", errors="replace")
    stanzas = raw.split("\n\n")
    kept = []
    changed = False
    for st in stanzas:
        if not st.strip():
            continue
        pkg_line = ""
        for ln in st.splitlines():
            if ln.startswith("Package:"):
                pkg_line = ln.split(":", 1)[1].strip()
                break
        if pkg_line == pkg:
            changed = True
            if st_name == "status":
                removed_stanza = True
            continue
        kept.append(st.strip("\n"))
    if changed:
        new_text = ("\n\n".join(kept) + "\n\n") if kept else ""
        st_file.write_text(new_text, encoding="utf-8")

if removed_files > 0 or removed_stanza:
    print(f"  [封板清理] 已离线卸载 {pkg}（移除 {removed_files} 项文件/元数据，dpkg status={'已清理' if removed_stanza else '无记录'}）")
PY
}

seal_firstboot_remote_tools() {
    local root="$1"
    local sealed_any=0

    # 1. Sunlogin (Enterprise awesunhost / Personal sunloginclient / awesun):
    #    only offline-purge when a Sunlogin firstboot deb is present for firstboot reinstall
    local sl_firstboot_deb=""
    local sl_cand
    for sl_cand in awesunhost.deb sunloginclient.deb awesun.deb sunloginenterprise.deb; do
        if [[ -f "${root}/opt/firstboot/${sl_cand}" ]]; then
            sl_firstboot_deb="/opt/firstboot/${sl_cand}"
            break
        fi
    done
    if [[ -n "$sl_firstboot_deb" ]]; then
        sealed_any=1
        local sl_pkg
        for sl_pkg in awesunhost sunloginclient awesun sunloginenterprise; do
            offline_purge_dpkg_pkg "$root" "$sl_pkg"
        done
        rm -rf "${root}/usr/local/sunlogin" \
               "${root}/usr/local/awesunhost" \
               "${root}/usr/local/awesun" \
               "${root}/opt/apps/com.oray.sunlogin.client" \
               "${root}/usr/bin/awesunhost" \
               "${root}/etc/orayconfig.conf" \
               "${root}/etc/orayentconfig.conf" \
               "${root}/etc/sys_ent_config.conf" \
               "${root}/etc/sys_config.conf" \
               "${root}/var/log/sunlogin" \
               "${root}/var/log/awesunhost" \
               "${root}/var/log/awesun" \
               "${root}/var/log/sunlogin_firstboot_install.log" \
               "${root}/var/log/awesunhost_firstboot_install.log" \
               "${root}/etc/systemd/system/runsunloginclient.service" \
               "${root}/etc/systemd/system/multi-user.target.wants/runsunloginclient.service" \
               "${root}/etc/init/runsunloginclient.conf" \
               "${root}/etc/systemd/system/runawesunhost.service" \
               "${root}/etc/systemd/system/multi-user.target.wants/runawesunhost.service" \
               "${root}/etc/init/runawesunhost.conf" \
               "${root}/etc/systemd/system/runawesun.service" \
               "${root}/etc/systemd/system/multi-user.target.wants/runawesun.service" \
               "${root}/etc/init/runawesun.conf" \
               "${root}/etc/xdg/autostart/sunlogin.desktop" \
               "${root}/etc/xdg/autostart/awesunhost.desktop" \
               "${root}/etc/xdg/autostart/awesun.desktop" \
               "${root}/root/.sunlogin" \
               "${root}/root/AweSun" \
               "${root}/etc/sunlogin_firstboot_done" \
               "${root}/etc/awesunhost_firstboot_done" 2>/dev/null || true
        for uh in "${root}"/home/*; do
            [[ -d "$uh" ]] || continue
            rm -rf "${uh}/.sunlogin" \
                   "${uh}/AweSun" \
                   "${uh}/.config/autostart/sunlogin.desktop" \
                   "${uh}/.config/autostart/awesunhost.desktop" \
                   "${uh}/.config/autostart/awesun.desktop" 2>/dev/null || true
        done
        echo "  [封板清理] 检测到 ${sl_firstboot_deb}：已离线清理向日葵（企业版/个人版）残留配置/日志/自启与标记（保留安装包与服务延迟补丁）"
    fi

    # 2. ToDesk: only offline-purge when /opt/firstboot/todesk.deb is present for firstboot reinstall
    if [[ -f "${root}/opt/firstboot/todesk.deb" ]]; then
        sealed_any=1
        offline_purge_dpkg_pkg "$root" "todesk"
        rm -rf "${root}/opt/todesk" \
               "${root}/etc/todesk/reg.conf" \
               "${root}/var/log/todesk" \
               "${root}/var/log/todesk_firstboot_install.log" \
               "${root}/etc/systemd/system/todeskd.service" \
               "${root}/etc/systemd/system/multi-user.target.wants/todeskd.service" \
               "${root}/etc/xdg/autostart/todesk.desktop" \
               "${root}/root/.local/share/todesk" \
               "${root}/etc/todesk_firstboot_done" 2>/dev/null || true
        for uh in "${root}"/home/*; do
            [[ -d "$uh" ]] || continue
            rm -rf "${uh}/.local/share/todesk" "${uh}/.config/autostart/todesk.desktop" 2>/dev/null || true
        done
        echo "  [封板清理] 检测到 /opt/firstboot/todesk.deb：已清理 ToDesk 残留配置/日志/自启与标记（保留安装包）"
    fi

    # 3. dummy0 random MAC patch: clear golden-board generated 10-dummy0.link so each flashed board generates its own MAC
    if [[ -f "${root}/usr/local/sbin/sunlogin-dummy0-mac.sh" || -f "${root}/etc/systemd/system/sunlogin-dummy0-mac.service" ]]; then
        if ls "${root}/etc/systemd/network/10-dummy0.link"* >/dev/null 2>&1; then
            rm -f "${root}/etc/systemd/network/10-dummy0.link" "${root}/etc/systemd/network/10-dummy0.link.bak"* 2>/dev/null || true
            echo "  [封板清理] 已清除母机 dummy0 固定 MAC (10-dummy0.link)，新烧录板卡首次开机将自动生成独立 MAC"
        fi
    fi

    # 4. Ensure desktop user autostart directory exists with original numeric UID:GID
    if [[ $sealed_any -eq 1 && -d "${root}/home/user" ]]; then
        local u_uid_gid
        u_uid_gid="$(stat -c '%u:%g' "${root}/home/user" 2>/dev/null || true)"
        mkdir -p "${root}/home/user/.config/autostart"
        if [[ -n "$u_uid_gid" ]]; then
            chown "$u_uid_gid" "${root}/home/user/.config" "${root}/home/user/.config/autostart" 2>/dev/null || true
        fi
    fi

    # 5. Dynamic CM256/NM372 WiFi firmware symlinks: clean board-specific symlinks when setup_wifi_firmware.sh is present
    if [[ -f "${root}/usr/local/bin/setup_wifi_firmware.sh" ]]; then
        rm -f "${root}/vendor/etc/firmware/cyfmac43430-sdio.bin" "${root}/vendor/etc/firmware/cyfmac43430-sdio.txt" 2>/dev/null || true
    fi
}

sanitize_board_stage() {
    local root="$1"
    echo "正在执行对齐 hw_export_rootfs 的暂存目录清理..."
    rm -f "${root}/etc/firstboot_done" "${root}/etc/.rootfs_resized" "${root}/etc/todesk/reg.conf"
    seal_firstboot_remote_tools "$root"
    rm -rf "${root}/var/lib/apt/lists/"* "${root}/var/cache/apt/archives/"*.deb
    rm -rf "${root}/var/lib/snapd/cache/"* 2>/dev/null || true
    rm -rf "${root}/tmp/"* "${root}/tmp/".[!.]* "${root}/tmp/"..?* 2>/dev/null || true
    rm -rf "${root}/var/tmp/"* "${root}/var/tmp/".[!.]* "${root}/var/tmp/"..?* 2>/dev/null || true
    rm -rf "${root}/var/log/journal/"* 2>/dev/null || true
    rm -rf "${root}/usr/share/doc/"* 2>/dev/null || true
    find "${root}/usr/share/man" -name '*.gz' -type f -delete 2>/dev/null || true
    find "${root}/var/log" -type f -name '*.gz' -delete 2>/dev/null || true
    find "${root}/var/log" -type f -exec truncate -s 0 {} + 2>/dev/null || true
    mkdir -p "${root}/dev" "${root}/proc" "${root}/sys" "${root}/run" "${root}/mnt" "${root}/media" "${root}/tmp"
    chmod 0755 "${root}/dev" "${root}/proc" "${root}/sys" "${root}/run" "${root}/mnt" "${root}/media"
    chmod 1777 "${root}/tmp"
}

rk_web_emit_prompt() {
    [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]] || return 0
    local kind="$1"
    local title="$2"
    local detail="$3"
    local opt1="$4"
    local opt2="$5"
    local opt3="$6"
    python3 -c '
import json, sys
kind, title, detail, o1, o2, o3 = sys.argv[1:7]
payload = {
    "type": "prompt",
    "kind": kind,
    "title": title,
    "detail": detail,
    "options": [
        {"value": "1", "label": o1},
        {"value": "2", "label": o2},
        {"value": "3", "label": o3},
    ],
}
print("\n@@RK_EVENT@@" + json.dumps(payload, ensure_ascii=False), flush=True)
' "$kind" "$title" "$detail" "$opt1" "$opt2" "$opt3"
}

check_sensitive_data() {
    local root="$1"
    local action=""

    # 1. NetworkManager saved connections
    local nm_dir="${root}/etc/NetworkManager/system-connections"
    if [[ -d "$nm_dir" ]]; then
        local nm_entries
        nm_entries="$(find "$nm_dir" -mindepth 1 -maxdepth 1 ! -name '.gitkeep' 2>/dev/null || true)"
        if [[ -n "$nm_entries" ]]; then
            case "$NM_POLICY" in
                keep)
                    echo "检测到 NetworkManager 网络配置，按策略保留 (--nm-policy keep)。"
                    ;;
                clean)
                    echo "检测到 NetworkManager 网络配置，按策略清空 (--nm-policy clean)..."
                    find "$nm_dir" -mindepth 1 -maxdepth 1 ! -name '.gitkeep' -exec rm -rf {} +
                    echo "已清空 NetworkManager 网络配置。"
                    ;;
                ask)
                    echo ""
                    echo "============================================"
                    echo "检测到目标镜像存在 NetworkManager 网络配置文件:"
                    echo "============================================"
                    ls -la "$nm_dir" 2>/dev/null || true
                    echo ""
                    if [[ -t 0 ]]; then
                        local nm_detail
                        nm_detail="$(ls -la "$nm_dir" 2>/dev/null || true)"
                        rk_web_emit_prompt "nm" \
                            "检测到目标镜像存在 NetworkManager 网络配置文件" \
                            "$nm_detail" \
                            "保留网络配置，继续打包" \
                            "清空网络配置文件，继续打包" \
                            "停止打包，手动处理"
                        echo "请选择处理方式:"
                        echo "  1) 保留配置，继续打包"
                        echo "  2) 清空配置文件，继续打包"
                        echo "  3) 停止打包，手动处理"
                        read -r -p "请输入选项 [1/2/3]: " action
                        case "$action" in
                            1)
                                echo "保留网络配置，继续打包..."
                                ;;
                            2)
                                echo "清空网络配置文件..."
                                find "$nm_dir" -mindepth 1 -maxdepth 1 ! -name '.gitkeep' -exec rm -rf {} +
                                echo "已清空网络配置文件。"
                                ;;
                            3)
                                echo "已停止打包，请手动处理后再重新运行脚本。"
                                if [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
                                    printf '\n@@RK_EVENT@@{"type":"cancelled","reason":"nm_prompt_stop"}\n'
                                fi
                                exit 0
                                ;;
                            *)
                                echo "错误: 无效输入，已停止打包。" >&2
                                exit 1
                                ;;
                        esac
                    else
                        echo "错误: 非交互模式下检测到上述 NetworkManager 网络配置，需要明确指定处理方式！" >&2
                        echo "请加上 --nm-policy keep（或 --keep-nm）保留，或 --nm-policy clean（或 --clean-nm）清空后重试。" >&2
                        exit 2
                    fi
                    ;;
            esac
        fi
    fi

    # 2. User Trash directories
    local trash_users=()
    local user_home username tf ti
    for user_home in "${root}"/home/*/; do
        [[ -d "$user_home" ]] || continue
        username="$(basename "$user_home")"
        tf="${root}/home/${username}/.local/share/Trash/files"
        ti="${root}/home/${username}/.local/share/Trash/info"
        if { [[ -d "$tf" ]] && [[ -n "$(ls -A "$tf" 2>/dev/null)" ]]; } || \
           { [[ -d "$ti" ]] && [[ -n "$(ls -A "$ti" 2>/dev/null)" ]]; }; then
            trash_users+=("$username")
        fi
    done

    if [[ ${#trash_users[@]} -gt 0 ]]; then
        case "$TRASH_POLICY" in
            keep)
                echo "检测到用户垃圾桶非空 (${trash_users[*]})，按策略保留 (--trash-policy keep)。"
                ;;
            clean)
                echo "检测到用户垃圾桶非空 (${trash_users[*]})，按策略清空 (--trash-policy clean)..."
                for username in "${trash_users[@]}"; do
                    rm -rf "${root}/home/${username}/.local/share/Trash/files/"* "${root}/home/${username}/.local/share/Trash/files/".[!.]* "${root}/home/${username}/.local/share/Trash/files/"..?* 2>/dev/null || true
                    rm -rf "${root}/home/${username}/.local/share/Trash/info/"* "${root}/home/${username}/.local/share/Trash/info/".[!.]* "${root}/home/${username}/.local/share/Trash/info/"..?* 2>/dev/null || true
                done
                echo "已清空所有用户垃圾桶。"
                ;;
            ask)
                echo ""
                echo "============================================"
                echo "检测到目标镜像用户垃圾桶中有文件:"
                echo "============================================"
                for username in "${trash_users[@]}"; do
                    tf="${root}/home/${username}/.local/share/Trash/files"
                    ti="${root}/home/${username}/.local/share/Trash/info"
                    if [[ -d "$tf" ]] && [[ -n "$(ls -A "$tf" 2>/dev/null)" ]]; then
                        echo "用户 ${username} 垃圾桶文件 (files):"
                        ls -la "$tf" 2>/dev/null || true
                    fi
                    if [[ -d "$ti" ]] && [[ -n "$(ls -A "$ti" 2>/dev/null)" ]]; then
                        echo "用户 ${username} 垃圾桶信息 (info):"
                        ls -la "$ti" 2>/dev/null || true
                    fi
                done
                echo ""
                if [[ -t 0 ]]; then
                    local trash_detail=""
                    for username in "${trash_users[@]}"; do
                        tf="${root}/home/${username}/.local/share/Trash/files"
                        ti="${root}/home/${username}/.local/share/Trash/info"
                        if [[ -d "$tf" ]] && [[ -n "$(ls -A "$tf" 2>/dev/null)" ]]; then
                            trash_detail+="[用户 ${username} 垃圾桶 files]"$'\n'"$(ls -la "$tf" 2>/dev/null || true)"$'\n'
                        fi
                        if [[ -d "$ti" ]] && [[ -n "$(ls -A "$ti" 2>/dev/null)" ]]; then
                            trash_detail+="[用户 ${username} 垃圾桶 info]"$'\n'"$(ls -la "$ti" 2>/dev/null || true)"$'\n'
                        fi
                    done
                    rk_web_emit_prompt "trash" \
                        "检测到目标镜像用户垃圾桶中有残留文件" \
                        "$trash_detail" \
                        "保留垃圾桶文件，继续打包" \
                        "清空用户垃圾桶，继续打包" \
                        "停止打包，手动处理"
                    echo "请选择处理方式:"
                    echo "  1) 保留文件，继续打包"
                    echo "  2) 清空垃圾桶，继续打包"
                    echo "  3) 停止打包，手动处理"
                    read -r -p "请输入选项 [1/2/3]: " action
                    case "$action" in
                        1)
                            echo "保留垃圾桶文件，继续打包..."
                            ;;
                        2)
                            echo "清空垃圾桶文件..."
                            for username in "${trash_users[@]}"; do
                                rm -rf "${root}/home/${username}/.local/share/Trash/files/"* "${root}/home/${username}/.local/share/Trash/files/".[!.]* "${root}/home/${username}/.local/share/Trash/files/"..?* 2>/dev/null || true
                                rm -rf "${root}/home/${username}/.local/share/Trash/info/"* "${root}/home/${username}/.local/share/Trash/info/".[!.]* "${root}/home/${username}/.local/share/Trash/info/"..?* 2>/dev/null || true
                            done
                            echo "已清空所有用户垃圾桶。"
                            ;;
                        3)
                            echo "已停止打包，请手动处理后再重新运行脚本。"
                            if [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
                                printf '\n@@RK_EVENT@@{"type":"cancelled","reason":"trash_prompt_stop"}\n'
                            fi
                            exit 0
                            ;;
                        *)
                            echo "错误: 无效输入，已停止打包。" >&2
                            exit 1
                            ;;
                    esac
                else
                    echo "错误: 非交互模式下检测到上述用户垃圾桶文件，需要明确指定处理方式！" >&2
                    echo "请加上 --trash-policy keep（或 --keep-trash）保留，或 --trash-policy clean（或 --clean-trash）清空后重试。" >&2
                    exit 2
                fi
                ;;
        esac
    fi
}

detect_kernel_version() {
    local root="$1"
    local kver=""
    if [[ -n "$KERNEL_VERSION_OVERRIDE" ]]; then
        echo "$KERNEL_VERSION_OVERRIDE"
        return 0
    fi
    if [[ $BUILD_KERNEL -eq 0 && $BUILD_KERNEL_MULTIDTB -eq 0 && -n "${BOARD_KERNEL_RELEASE:-}" ]]; then
        echo "$BOARD_KERNEL_RELEASE"
        return 0
    fi
    if [[ -n "$SDK_KERNEL_GIT_DIR" && -f "${SDK_KERNEL_GIT_DIR}/include/config/kernel.release" ]]; then
        kver="$(head -n 1 "${SDK_KERNEL_GIT_DIR}/include/config/kernel.release" | tr -d '\r\n')"
        if [[ -n "$kver" ]]; then
            echo "$kver"
            return 0
        fi
    fi
    if [[ -n "${BOARD_KERNEL_RELEASE:-}" ]]; then
        echo "$BOARD_KERNEL_RELEASE"
        return 0
    fi
    local mod_dir
    for mod_dir in "${root}/lib/modules" "${root}/usr/lib/modules"; do
        if [[ -d "$mod_dir" ]]; then
            kver="$(find "$mod_dir" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' 2>/dev/null | sort | tail -n 1 || true)"
            if [[ -n "$kver" ]]; then
                echo "$kver"
                return 0
            fi
        fi
    done
    if [[ -f "${root}/etc/buildinfo" ]]; then
        kver="$(grep -E '^KERNEL_VERSION=' "${root}/etc/buildinfo" | tail -n 1 | sed -E 's/^KERNEL_VERSION="(.*)"$/\1/' || true)"
        if [[ -n "$kver" ]]; then
            echo "$kver"
            return 0
        fi
    fi
    echo "unknown"
}

append_buildinfo() {
    local root="$1"
    local kver="$2"
    local build_info="${root}/etc/buildinfo"
    local build_machine
    build_machine="$(uname -n 2>/dev/null || hostname 2>/dev/null || echo 'build-host')"
    mkdir -p "$(dirname "$build_info")"
    {
        printf '# 系统构建信息 - %s\n' "$(date '+%Y-%m-%d %H:%M:%S')"
        printf 'BUILD_TIMESTAMP="%s"\n' "$(date --iso-8601=seconds)"
        printf 'COMMIT_MESSAGE="%s"\n' "$COMMIT_MSG"
        printf 'KERNEL_VERSION="%s"\n' "$kver"
        printf 'BUILD_MACHINE="%s"\n' "$build_machine"
        printf '%s\n' '----------------------------------------'
    } >> "$build_info"
    chown 0:0 "$build_info"
    chmod 0644 "$build_info"
    echo "已追加版本标识至 /etc/buildinfo (KERNEL_VERSION=${kver}, BUILD_MACHINE=${build_machine})"
}

sync_ko_modules() {
    local root="$1"
    local kver="${2:-unknown}"
    local ko_repo_dir="${EFFECTIVE_REPO:-$REPO_DIR}"
    rk_select_ko_rules "$ko_repo_dir" "$SDK_KERNEL_GIT_DIR"
    local -a resolved_ko=()
    while IFS= read -r line; do
        [[ -n "$line" ]] && resolved_ko+=("$line")
    done < <(rk_resolve_ko_entries "$kver")

    if [[ ${#resolved_ko[@]} -eq 0 ]]; then
        ui_info "内核模块同步跳过 (${RK_KO_RULE_SOURCE})。"
        return 0
    fi

    echo "正在检查并同步内核模块 (${#RK_ACTIVE_KO_MAP[@]} 条规则 -> 展开 ${#resolved_ko[@]} 项, KVER=${kver})..."
    echo "  规则来源: ${RK_KO_RULE_SOURCE}"
    local entry st src_full dst_abs src_spec dst_full src_sha dst_sha missing=0
    for entry in "${resolved_ko[@]}"; do
        IFS=$'\t' read -r st src_full dst_abs src_spec <<< "$entry"
        if [[ "$st" != "OK" ]]; then
            ui_warn "源模块缺失或通配符无匹配: $src_full"
            missing=$((missing + 1))
            continue
        fi
        dst_full="${root}${dst_abs}"
        src_sha="$(sha256sum "$src_full" | awk '{print $1}')"
        dst_sha=""
        if [[ -f "$dst_full" ]]; then
            dst_sha="$(sha256sum "$dst_full" | awk '{print $1}')"
        fi
        if [[ "$src_sha" == "$dst_sha" ]]; then
            echo "  [一致] ${dst_abs} (sha256:${src_sha:0:12}...)"
        else
            mkdir -p "$(dirname "$dst_full")"
            install -m 0644 -o 0 -g 0 "$src_full" "$dst_full"
            echo "  [已更新] $(basename "$src_full") -> ${dst_abs} (sha256:${src_sha:0:12}...)"
        fi
    done

    if [[ $missing -gt 0 && "$KO_SYNC_STRICT" == "1" ]]; then
        ui_err "KO_SYNC_STRICT=1 且存在 ${missing} 项缺失内核模块，已终止构建！"
        exit 1
    fi
}

fast_backup_file() {
    local src="$1"
    local dst="$2"
    local src_real dst_dir src_dev dst_dev
    src_real="$(readlink -f "$src" 2>/dev/null || echo "$src")"
    dst_dir="$(dirname "$dst")"
    src_dev="$(stat -c '%d' "$src_real" 2>/dev/null || true)"
    dst_dev="$(stat -c '%d' "$dst_dir" 2>/dev/null || true)"
    if [[ -n "$src_dev" && "$src_dev" == "$dst_dev" && -f "$src_real" ]]; then
        if ln -f "$src_real" "$dst" 2>/dev/null; then
            echo "  [同分区硬链接秒级备份] $(basename "$src") -> ${dst}"
            return 0
        fi
    fi
    cp --reflink=auto -f "$src" "$dst"
}

backup_existing_artifacts() {
    local profile_rel_dir="${RELEASE_OUT_DIR}/${ARCHIVE_SUBPATH}"
    local bdir="${profile_rel_dir}/pre_backup_${RUN_STAMP}"
    local copied=0
    local update_path=""
    [[ -n "$SDK_DIR" ]] && update_path="${SDK_UPDATE_IMG_PATH:-${SDK_DIR}/rockdev/update.img}"

    if [[ -f "$TARGET_ROOTFS_OUT" ]]; then
        mkdir -p "$bdir"
        echo "正在备份现网 rootfs 镜像 -> ${bdir}/$(basename "$TARGET_ROOTFS_OUT") ..."
        fast_backup_file "$TARGET_ROOTFS_OUT" "${bdir}/$(basename "$TARGET_ROOTFS_OUT")"
        copied=1
    fi
    if [[ -n "$update_path" && $SKIP_UPDATEIMG -eq 0 && -n "$SDK_BUILD_UPDATEIMG_CMD" && -f "$update_path" ]]; then
        mkdir -p "$bdir"
        echo "正在备份现网 update 镜像 -> ${bdir}/$(basename "$update_path") ..."
        fast_backup_file "$update_path" "${bdir}/$(basename "$update_path")"
        copied=1
    fi
    if [[ $copied -eq 1 ]]; then
        local sdk_grp_bak
        sdk_grp_bak="$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")"
        chown "${SDK_USER}:${sdk_grp_bak}" "$RELEASE_OUT_DIR" "$profile_rel_dir" 2>/dev/null || true
        [[ -n "$OPERATOR_SAFE" ]] && chown "${SDK_USER}:${sdk_grp_bak}" "${RELEASE_OUT_DIR}/${OPERATOR_SAFE}" 2>/dev/null || true
        chown -R "${SDK_USER}:${sdk_grp_bak}" "$bdir" 2>/dev/null || true
        echo "现网镜像已安全备份至: $bdir"
    fi
}

archive_release_artifacts() {
    local update_generated="$1"
    local update_path=""
    [[ -n "$SDK_DIR" ]] && update_path="${SDK_UPDATE_IMG_PATH:-${SDK_DIR}/rockdev/update.img}"

    local do_update=0
    local do_rootfs=0
    if [[ $update_generated -eq 1 && "$ARCHIVE_UPDATE_IMG" == "1" && -n "$update_path" && -f "$update_path" ]]; then
        do_update=1
    fi
    if [[ "$ARCHIVE_ROOTFS_IMG" == "1" && -f "$TARGET_ROOTFS_OUT" ]]; then
        do_rootfs=1
    fi
    if [[ $do_update -eq 0 && $do_rootfs -eq 0 ]]; then
        return 0
    fi

    rk_update_lock_stage "archive"
    local profile_rel_dir="${RELEASE_OUT_DIR}/${ARCHIVE_SUBPATH}"
    local arch_dir="${profile_rel_dir}/${RUN_STAMP}"
    mkdir -p "$arch_dir"

    local -a archived_files=()
    if [[ $do_update -eq 1 ]]; then
        echo "正在归档全量升级包 -> ${arch_dir}/$(basename "$update_path") ..."
        cp --reflink=auto -f "$update_path" "${arch_dir}/$(basename "$update_path")"
        archived_files+=("$(basename "$update_path")")
    fi
    if [[ $do_rootfs -eq 1 ]]; then
        echo "正在归档 rootfs 镜像 -> ${arch_dir}/$(basename "$TARGET_ROOTFS_OUT") ..."
        cp --reflink=auto -f "$TARGET_ROOTFS_OUT" "${arch_dir}/$(basename "$TARGET_ROOTFS_OUT")"
        archived_files+=("$(basename "$TARGET_ROOTFS_OUT")")
    fi

    local arch_commit_msg="$COMMIT_MSG"
    local restored_sha=""
    if [[ -z "${arch_commit_msg//[$' \t\r\n']/}" && $FROM_GIT -eq 1 ]]; then
        local _mr="${EFFECTIVE_REPO:-$REPO_DIR}"
        if [[ -n "$_mr" ]] && git -c safe.directory='*' -C "$_mr" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            # Prefer the latest commit that actually modified rootfs content (not pure ko_sync.conf chores)
            if [[ -n "${LEGACY_ARCHIVE:-}" ]]; then
                local _leg_rel="${LEGACY_ARCHIVE#${_mr}/}"
                arch_commit_msg="$(git -c safe.directory='*' -C "$_mr" log -1 --pretty=%s -- "$_leg_rel" 2>/dev/null || true)"
                restored_sha="$(git -c safe.directory='*' -C "$_mr" log -1 --pretty=%h -- "$_leg_rel" 2>/dev/null || true)"
            elif [[ -d "${_mr}/overlay" || -d "${_mr}/meta" || -f "${_mr}/base.conf" ]]; then
                arch_commit_msg="$(git -c safe.directory='*' -C "$_mr" log -1 --pretty=%s -- overlay meta base.conf 2>/dev/null || true)"
                restored_sha="$(git -c safe.directory='*' -C "$_mr" log -1 --pretty=%h -- overlay meta base.conf 2>/dev/null || true)"
            fi
            if [[ -z "$arch_commit_msg" ]]; then
                arch_commit_msg="$(git -c safe.directory='*' -C "$_mr" log -1 --pretty=%s 2>/dev/null || true)"
            fi
        fi
        [[ -z "$arch_commit_msg" ]] && arch_commit_msg="Git 离线还原${GIT_REF:+ (${GIT_REF})}"
    fi
    {
        printf '# 发布归档构建信息 - %s\n' "$(date '+%Y-%m-%d %H:%M:%S')"
        printf 'BUILD_TIMESTAMP="%s"\n' "$(date --iso-8601=seconds)"
        printf 'COMMIT_MESSAGE="%s"\n' "$arch_commit_msg"
        printf 'KERNEL_VERSION="%s"\n' "${BUILD_KVER:-unknown}"
        printf 'BUILD_MACHINE="%s"\n' "$(uname -n 2>/dev/null || echo 'build-host')"
    } > "${arch_dir}/buildinfo_entry.txt"

    local k_branch="none" k_sha="none" r_branch="none" r_sha="none"
    if [[ -n "$SDK_KERNEL_GIT_DIR" ]] && git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        k_branch="$(git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
        k_sha="$(git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    fi
    local meta_repo="${EFFECTIVE_REPO:-$REPO_DIR}"
    if [[ -n "$meta_repo" ]] && git -c safe.directory='*' -C "$meta_repo" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        local orig_br=""
        if [[ -n "$REPO_DIR" ]] && git -c safe.directory='*' -C "$REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            orig_br="$(git -c safe.directory='*' -C "$REPO_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
        fi
        if [[ -n "${GIT_REF:-}" ]]; then
            r_branch="${orig_br:-detached} (回溯)"
            r_sha="$(git -c safe.directory='*' -C "$meta_repo" rev-parse --short HEAD 2>/dev/null || echo unknown)"
        else
            r_branch="$(git -c safe.directory='*' -C "$meta_repo" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
            r_sha="${restored_sha:-$(git -c safe.directory='*' -C "$meta_repo" rev-parse --short HEAD 2>/dev/null || echo unknown)}"
        fi
    fi

    {
        printf 'PROFILE_NAME="%s"\n' "$PROFILE_NAME"
        printf 'BUILD_OPERATOR="%s"\n' "$OPERATOR_SAFE"
        printf 'CHIP_FAMILY="%s"\n' "$CHIP_FAMILY"
        printf 'RUN_STAMP="%s"\n' "$RUN_STAMP"
        printf 'SDK_DIR="%s"\n' "$SDK_DIR"
        printf 'KERNEL_BRANCH="%s"\n' "$k_branch"
        printf 'KERNEL_COMMIT="%s"\n' "$k_sha"
        printf 'KERNEL_VERSION="%s"\n' "${BUILD_KVER:-unknown}"
        printf 'KERNEL_BUILD_MODE="%s"\n' "$([[ $BUILD_KERNEL_MULTIDTB -eq 1 ]] && echo "kernel_multidtb" || ([[ $BUILD_KERNEL -eq 1 ]] && echo "kernel" || echo "skip"))"
        printf 'REPO_DIR="%s"\n' "$REPO_DIR"
        printf 'REPO_BRANCH="%s"\n' "$r_branch"
        printf 'REPO_COMMIT="%s"\n' "$r_sha"
        printf 'SOURCE_MODE="%s"\n' "$([[ $FROM_GIT -eq 1 ]] && echo "from-git" || ([[ -n "$BOARD_HOST" ]] && echo "board" || echo "board-img"))"
        printf 'BOARD_HOST="%s"\n' "$BOARD_HOST"
        printf 'BOARD_IMG="%s"\n' "$BOARD_IMG"
        printf 'TARGET_ROOTFS_OUT="%s"\n' "$TARGET_ROOTFS_OUT"
    } > "${arch_dir}/release_meta.env"

    if [[ ${#archived_files[@]} -gt 0 ]]; then
        ( cd "$arch_dir" && md5sum "${archived_files[@]}" > MD5SUMS )
    fi

    ln -sfn "$RUN_STAMP" "${profile_rel_dir}/latest"
    local sdk_grp
    sdk_grp="$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")"
    chown "${SDK_USER}:${sdk_grp}" "$RELEASE_OUT_DIR" "$profile_rel_dir" 2>/dev/null || true
    [[ -n "$OPERATOR_SAFE" ]] && chown "${SDK_USER}:${sdk_grp}" "${RELEASE_OUT_DIR}/${OPERATOR_SAFE}" 2>/dev/null || true
    chown -R "${SDK_USER}:${sdk_grp}" "$arch_dir" 2>/dev/null || true
    chown -h "${SDK_USER}:${sdk_grp}" "${profile_rel_dir}/latest" 2>/dev/null || true
    LAST_ARCH_DIR="$arch_dir"
    ui_ok "已完成发布归档: ${arch_dir} (最新指针: ${profile_rel_dir}/latest)"
    if [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
        python3 -c 'import json,sys; print("\n@@RK_EVENT@@" + json.dumps({"type":"archive","dir":sys.argv[1],"profile":sys.argv[2],"stamp":sys.argv[3],"operator":sys.argv[4]}, ensure_ascii=False), flush=True)' "$arch_dir" "$PROFILE_SAFE" "$RUN_STAMP" "$OPERATOR_SAFE"
    fi
    check_archive_hints "$ARCHIVE_SUBPATH"
}

# Step 0: Optional pre-overwrite backup and SDK pre-build hook
if [[ $BACKUP_EXISTING -eq 1 ]]; then
    rk_update_lock_stage "backup_existing"
    rk_timer_start "备份现网镜像"
    backup_existing_artifacts
    rk_timer_end
fi

SDK_WILL_BUILD=0
if [[ -n "$SDK_DIR" ]]; then
    if [[ $BUILD_UBOOT -eq 1 || $BUILD_KERNEL -eq 1 || $BUILD_KERNEL_MULTIDTB -eq 1 || ( $SKIP_FIRMWARE -eq 0 && -n "$SDK_BUILD_FIRMWARE_CMD" ) || ( $SKIP_UPDATEIMG -eq 0 && -n "$SDK_BUILD_UPDATEIMG_CMD" ) ]]; then
        SDK_WILL_BUILD=1
    fi
fi

if [[ $SDK_WILL_BUILD -eq 1 && -n "$SDK_PRE_BUILD_CMD" ]]; then
    rk_update_lock_stage "sdk_pre_build"
    rk_timer_start "SDK 预置命令"
    echo "[Step 1.0] 以 ${SDK_USER} 执行 SDK 预置命令: ${SDK_PRE_BUILD_CMD}"
    run_as_sdk_user "cd '$SDK_DIR' && ${SDK_PRE_BUILD_CMD}"
    rk_timer_end
fi

# Step 1: Optional SDK U-Boot / Kernel build
if [[ $BUILD_UBOOT -eq 1 ]]; then
    if [[ -n "$SDK_BUILD_UBOOT_CMD" ]]; then
        rk_update_lock_stage "build_uboot"
        rk_timer_start "编译 U-Boot"
        echo "[Step 1a] 以 ${SDK_USER} 执行 SDK U-Boot 编译: ${SDK_BUILD_UBOOT_CMD}"
        run_as_sdk_user "cd '$SDK_DIR' && ${SDK_BUILD_UBOOT_CMD}"
        rk_timer_end
    else
        echo "[Step 1a] Profile 未配置 SDK_BUILD_UBOOT_CMD，跳过 U-Boot 编译。"
    fi
fi

if [[ $BUILD_KERNEL -eq 1 ]]; then
    if [[ -n "$SDK_BUILD_KERNEL_CMD" ]]; then
        rk_update_lock_stage "build_kernel"
        rk_timer_start "编译 Kernel (单设备树)"
        echo "[Step 1b] 以 ${SDK_USER} 执行 SDK Kernel 单设备树编译: ${SDK_BUILD_KERNEL_CMD}"
        run_as_sdk_user "cd '$SDK_DIR' && ${SDK_BUILD_KERNEL_CMD}"
        rk_timer_end
    else
        echo "[Step 1b] Profile 未配置 SDK_BUILD_KERNEL_CMD，跳过 Kernel 编译。"
    fi
elif [[ $BUILD_KERNEL_MULTIDTB -eq 1 ]]; then
    if [[ -n "$SDK_BUILD_KERNEL_MULTIDTB_CMD" ]]; then
        rk_update_lock_stage "build_kernel_multidtb"
        rk_timer_start "编译 Kernel (多设备树)"
        echo "[Step 1b] 以 ${SDK_USER} 执行 SDK Kernel 多设备树编译: ${SDK_BUILD_KERNEL_MULTIDTB_CMD}"
        run_as_sdk_user "cd '$SDK_DIR' && ${SDK_BUILD_KERNEL_MULTIDTB_CMD}"
        rk_timer_end
    else
        echo "[Step 1b] Profile 未配置 SDK_BUILD_KERNEL_MULTIDTB_CMD，跳过 Kernel 多设备树编译。"
    fi
fi

# Step 2: Prepare STAGE_DIR
STAGE_DIR="${WORK_RUN}/stage"
mkdir -p "$STAGE_DIR"
BOARD_KERNEL_RELEASE=""

check_board_apt_health() {
    echo "  正在校验板端 APT / dpkg 软件包状态 (dpkg --audit & apt-get check)..."
    local failed=0

    if rk_ssh_exec "command -v dpkg >/dev/null 2>&1"; then
        local audit_out="" audit_rc=0
        set +e
        audit_out="$(rk_ssh_exec "LC_ALL=C dpkg --audit 2>&1")"
        audit_rc=$?
        set -e
        if [[ $audit_rc -ne 0 || -n "${audit_out//[$' \t\r\n']/}" ]]; then
            ui_err "板端 dpkg --audit 校验失败（存在半安装、未配置或损坏的软件包，exit=${audit_rc}）！"
            if [[ -n "$audit_out" ]]; then
                echo "------ dpkg --audit 输出 ------" >&2
                printf '%s\n' "$audit_out" >&2
                echo "-------------------------------" >&2
            fi
            failed=1
        fi
    fi

    if rk_ssh_exec "command -v apt-get >/dev/null 2>&1"; then
        local apt_out="" apt_rc=0
        set +e
        apt_out="$(rk_ssh_exec "LC_ALL=C DEBIAN_FRONTEND=noninteractive apt-get check 2>&1")"
        apt_rc=$?
        set -e
        if [[ $apt_rc -ne 0 ]] || printf '%s\n' "$apt_out" | grep -qE '^E:'; then
            ui_err "板端 apt-get check 校验失败（存在依赖断层、损坏包或 dpkg 锁占用，exit=${apt_rc}）！"
            if [[ -n "$apt_out" ]]; then
                echo "------ apt-get check 输出 ------" >&2
                printf '%s\n' "$apt_out" >&2
                echo "--------------------------------" >&2
            fi
            failed=1
        elif printf '%s\n' "$apt_out" | grep -qE '^W:'; then
            ui_warn "板端 apt-get check 通过但存在警告:"
            printf '%s\n' "$apt_out" | grep -E '^W:' || true
        fi
    fi

    if [[ $failed -ne 0 ]]; then
        echo "" >&2
        echo "已中止拉取与打包，避免将损坏的软件包状态打包进镜像！" >&2
        echo "请先登录板端 (${BOARD_HOST}) 修复后再重新打包，例如执行:" >&2
        echo "  sudo dpkg --configure -a && sudo apt-get -f install && sudo apt-get check && dpkg --audit" >&2
        exit 1
    fi
    ui_ok "板端 APT / dpkg 健康检查通过（dpkg --audit 无输出，apt-get check 正常）"
}

if [[ -n "$BOARD_HOST" ]]; then
    rk_update_lock_stage "rsync_board"
    rk_timer_start "板端同步与清理"
    echo "[Step 2] 直连板端 ${BOARD_HOST} 同步根文件系统..."
    rk_ssh_open "$BOARD_HOST" "${WORK_RUN}/ssh" "$BOARD_SSH_OPTS" 1 "$BOARD_PASS_FILE"
    BOARD_KERNEL_RELEASE="$(rk_ssh_exec "uname -r" 2>/dev/null | tr -d '\r\n' || true)"

    if [[ $SKIP_APT_CHECK -eq 0 ]]; then
        check_board_apt_health
    else
        ui_warn "已按 --skip-apt-check 跳过板端 APT / dpkg 健康检查"
    fi

    SDK_CACHE_TAG="standalone"
    if [[ -n "$SDK_DIR" ]]; then
        SDK_CACHE_TAG="$(rk_path_hash "$SDK_DIR" | cut -c1-8)"
    fi
    BOARD_CACHE="${WORK_BASE}/board_cache_${SDK_CACHE_TAG}_$(rk_board_ip "$BOARD_HOST")"
    mkdir -p "$BOARD_CACHE"

    echo "  正在执行板端文件系统落盘 (sync)..."
    rk_ssh_exec "sync"
    rk_ssh_exec "mkdir -p '$BOARD_ROOT' && (mountpoint -q '$BOARD_ROOT' || mount --bind / '$BOARD_ROOT')"
    BOARD_MOUNTED=1

    RSYNC_RSH_CMD="$(rk_ssh_rsync_rsh)"
    rsync -aHAXx --numeric-ids --delete \
        -e "$RSYNC_RSH_CMD" \
        --exclude='/lost+found' \
        --exclude='/tmp/*' \
        --exclude='/var/tmp/*' \
        --exclude='/var/cache/apt/archives/*.deb' \
        --exclude='/var/lib/apt/lists/*' \
        "${RK_SSH_TARGET}:${BOARD_ROOT}/" "${BOARD_CACHE}/"

    rk_ssh_exec "umount '$BOARD_ROOT' && rmdir '$BOARD_ROOT'" || true
    BOARD_MOUNTED=0
    rk_ssh_close

    rsync -aHAXx --numeric-ids --delete "${BOARD_CACHE}/" "${STAGE_DIR}/"
    if [[ $NO_BOARD_CLEAN -eq 0 && "$BOARD_SANITIZE_MODE" == "hw_export_rootfs" ]]; then
        sanitize_board_stage "$STAGE_DIR"
    fi
    rk_timer_end
elif [[ -n "$BOARD_IMG" ]]; then
    rk_update_lock_stage "import_img"
    rk_timer_start "导入本地镜像"
    IMG_PATH="$(resolve_input_path "$BOARD_IMG")"
    [[ -e "$IMG_PATH" ]] || { echo "错误: 找不到板端镜像/目录: $IMG_PATH" >&2; exit 1; }
    echo "[Step 2] 从本地镜像/目录导入: $IMG_PATH"
    SRC_DIR="$(prepare_source "$IMG_PATH" "board")"
    rsync -aHAXx "${SRC_DIR}/" "${STAGE_DIR}/"
    rk_timer_end
else
    rk_update_lock_stage "apply_git"
    rk_timer_start "从 Git 数据仓还原 rootfs"
    EFFECTIVE_REPO="$REPO_DIR"
    GIT_REF_WORKTREE=""
    if [[ -n "$GIT_REF" ]]; then
        run_as_sdk_user "git -C '$REPO_DIR' rev-parse --verify '${GIT_REF}^{commit}' >/dev/null 2>&1" || {
            echo "错误: 数据仓中找不到指定历史提交/引用: ${GIT_REF}" >&2
            exit 1
        }
        GIT_REF_WORKTREE="${WORK_RUN}/git_ref_wt"
        mkdir -p "$(dirname "$GIT_REF_WORKTREE")"
        chown "${SDK_USER}:$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")" "$WORK_RUN" 2>/dev/null || true
        echo "[Step 2] 正在创建临时只读工作树检出历史版本 ${GIT_REF} (不改动原数据仓工作区)..."
        run_as_sdk_user "GIT_LFS_SKIP_SMUDGE=1 git -C '$REPO_DIR' worktree add --detach '$GIT_REF_WORKTREE' '$GIT_REF'"
        if command -v git-lfs >/dev/null 2>&1 && [[ -d "${GIT_REF_WORKTREE}/overlay" ]]; then
            LFS_PULL_ENV="$(rk_git_askpass_env_str)"
            LFS_PULL_RW="$(rk_git_rewrite_args_str)"
            run_as_sdk_user "cd '$GIT_REF_WORKTREE' && ${LFS_PULL_ENV}git ${LFS_PULL_RW}lfs pull -I 'overlay/**' >/dev/null 2>&1 || true"
        fi
        EFFECTIVE_REPO="$GIT_REF_WORKTREE"
        # Reset inherited HEAD base.conf variables so older legacy commits are evaluated accurately
        BASE_IMAGE=""
        BASE_SHA256=""
        BASE_LABEL=""
        if [[ -f "${EFFECTIVE_REPO}/base.conf" ]]; then
            # shellcheck disable=SC1090
            source "${EFFECTIVE_REPO}/base.conf"
        fi
    fi

    BASE_ARG="${BASE_INPUT:-${BASE_IMAGE:-}}"
    if [[ -n "$BASE_ARG" ]]; then
        if [[ -n "$BASE_INPUT" ]]; then
            BASE_PATH="$(resolve_input_path "$BASE_ARG")"
        else
            if [[ "$BASE_ARG" = /* ]]; then
                BASE_PATH="$BASE_ARG"
            elif [[ -e "${EFFECTIVE_REPO}/${BASE_ARG}" ]]; then
                BASE_PATH="${EFFECTIVE_REPO}/${BASE_ARG}"
            else
                BASE_PATH="${REPO_DIR}/${BASE_ARG}"
            fi
        fi
        [[ -e "$BASE_PATH" ]] || { echo "错误: 底座不存在: $BASE_PATH" >&2; exit 1; }
        if [[ -f "${SCRIPT_DIR}/lib_lfs.sh" ]]; then
            # shellcheck source=lib_lfs.sh
            source "${SCRIPT_DIR}/lib_lfs.sh"
            rk_ensure_lfs_file "$EFFECTIVE_REPO" "$BASE_PATH" "$SDK_USER"
        fi
        echo "[Step 2] 从数据仓 (${EFFECTIVE_REPO}${GIT_REF:+ @ ${GIT_REF}}) 还原 rootfs..."
        BASE_DIR="$(prepare_source "$BASE_PATH" "base")"
        rsync -aHAXx "${BASE_DIR}/" "${STAGE_DIR}/"
        if [[ -d "${EFFECTIVE_REPO}/meta" || -d "${EFFECTIVE_REPO}/overlay" ]]; then
            python3 "${SCRIPT_DIR}/rootfs_tool.py" apply \
                --target "$STAGE_DIR" \
                --repo "$EFFECTIVE_REPO"
        else
            echo "  ℹ 当前提交仅含底座镜像（无 overlay/meta 差异目录），跳过差异应用。"
        fi
    else
        # Legacy full-archive fallback: restore historical branches/commits archived as a whole .7z/.img/.img.zst
        LEGACY_ARCHIVE=""
        for _cand in \
            "${EFFECTIVE_REPO}"/*.7z \
            "${EFFECTIVE_REPO}"/*.img.zst \
            "${EFFECTIVE_REPO}"/*.ext4.zst \
            "${EFFECTIVE_REPO}"/*.img \
            "${EFFECTIVE_REPO}"/*.ext4 \
            "${EFFECTIVE_REPO}"/base/*.7z \
            "${EFFECTIVE_REPO}"/base/*.img.zst \
            "${EFFECTIVE_REPO}"/base/*.img \
            "${EFFECTIVE_REPO}"/base/*.ext4; do
            [[ -f "$_cand" ]] || continue
            LEGACY_ARCHIVE="$_cand"
            break
        done
        if [[ -z "$LEGACY_ARCHIVE" ]]; then
            echo "错误: --from-git 模式未找到 ${EFFECTIVE_REPO}/base.conf，也未在该提交中检测到旧版整包归档 (.7z/.img/.img.zst/.ext4)，请先建立底座或通过 -b 指定底座镜像。" >&2
            exit 1
        fi
        echo "[Step 2] 未检测到 base.conf，自动兼容旧版整包归档离线还原: $(basename "$LEGACY_ARCHIVE")"
        if [[ -f "${SCRIPT_DIR}/lib_lfs.sh" ]]; then
            # shellcheck source=lib_lfs.sh
            source "${SCRIPT_DIR}/lib_lfs.sh"
            rk_ensure_lfs_file "$EFFECTIVE_REPO" "$LEGACY_ARCHIVE" "$SDK_USER"
        fi
        BASE_DIR="$(prepare_source "$LEGACY_ARCHIVE" "base")"
        rsync -aHAXx "${BASE_DIR}/" "${STAGE_DIR}/"
    fi
    rk_timer_end
fi

# Step 2.5: Sensitive data check (NetworkManager connections & user Trash)
rk_update_lock_stage "check_sensitive"
check_sensitive_data "$STAGE_DIR"

# Detect target kernel version once (used by both KO {KVER} placeholder and /etc/buildinfo)
BUILD_KVER="$(detect_kernel_version "$STAGE_DIR")"

# Step 3: Optional kernel module sync
if [[ $SYNC_KO -eq 1 ]]; then
    rk_update_lock_stage "sync_ko"
    rk_timer_start "内核 .ko 模块同步"
    sync_ko_modules "$STAGE_DIR" "$BUILD_KVER"
    rk_timer_end
fi

# Step 3.5: /etc/buildinfo append (optional in --from-git when no version note provided)
if [[ -n "${COMMIT_MSG//[$' \t\r\n']/}" ]]; then
    append_buildinfo "$STAGE_DIR" "$BUILD_KVER"
elif [[ $FROM_GIT -eq 1 ]]; then
    echo "[Step 3.5] Git 离线还原未填写新版本说明，保持目标镜像原 /etc/buildinfo 不变。"
else
    append_buildinfo "$STAGE_DIR" "$BUILD_KVER"
fi

# Step 4: Extract Git diff back to REPO_DIR if enabled
if [[ $FROM_GIT -eq 0 && $NO_EXTRACT -eq 0 ]]; then
    rk_update_lock_stage "extract_diff"
    rk_timer_start "提取 Git 差异与 LFS 校验"
    echo "[Step 4] 提取 rootfs 差异回数据仓 (${REPO_DIR})..."
    EXTRACT_ARGS=(-r "$REPO_DIR")
    if [[ $FAST_EXTRACT -eq 1 ]]; then
        EXTRACT_ARGS+=(-f)
    fi
    if [[ -n "$BASE_INPUT" ]]; then
        EXTRACT_ARGS+=(-b "$BASE_INPUT")
    fi
    SDK_USER="$SDK_USER" bash "${SCRIPT_DIR}/extract_diff.sh" "${EXTRACT_ARGS[@]}" "$STAGE_DIR"
    chown -R "${SDK_USER}:$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")" "${REPO_DIR}/overlay" "${REPO_DIR}/meta" 2>/dev/null || true
    ensure_overlay_lfs_rules
    if [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
        DIFF_ST_OUT="$(run_as_sdk_user "git -c core.quotepath=false -C '$REPO_DIR' status --porcelain -- .gitattributes overlay meta 2>/dev/null || true")"
        python3 -c '
import json, sys
lines = [ln for ln in sys.argv[1].splitlines() if ln.strip()]
added = modified = deleted = 0
samples = []
for ln in lines:
    code = ln[:2]
    p = ln[3:].strip()
    if "?" in code or "A" in code:
        added += 1
        kind = "A"
    elif "D" in code:
        deleted += 1
        kind = "D"
    else:
        modified += 1
        kind = "M"
    if len(samples) < 40:
        samples.append({"kind": kind, "path": p})
payload = {
    "type": "diff_summary",
    "total": len(lines),
    "added": added,
    "modified": modified,
    "deleted": deleted,
    "samples": samples,
}
print("\n@@RK_EVENT@@" + json.dumps(payload, ensure_ascii=False), flush=True)
' "$DIFF_ST_OUT"
    fi
    rk_timer_end
fi

# Step 5: Pack rootfs ext4 quickly
rk_update_lock_stage "pack_rootfs"
rk_timer_start "打包 rootfs.ext4"
echo "[Step 5] 打包 rootfs ext4 (mke2fs -d 直写模式)..."
PACK_TMP="${WORK_RUN}/rootfs.ext4"
PACK_ARGS=(--from-dir "$STAGE_DIR" -o "$PACK_TMP")
[[ -n "$REPO_DIR" ]] && PACK_ARGS+=(-r "$REPO_DIR")
[[ $LEGACY_EXT4 -eq 1 ]] && PACK_ARGS+=(--legacy-ext4)
[[ $SKIP_VERIFY -eq 1 ]] && PACK_ARGS+=(--skip-verify)
bash "${SCRIPT_DIR}/pack_rootfs.sh" "${PACK_ARGS[@]}"

mkdir -p "$(dirname "$TARGET_ROOTFS_OUT")"
# Unlink existing destination first so any hard-linked pre_backup copy keeps its original inode intact
rm -f "$TARGET_ROOTFS_OUT"
mv -f "$PACK_TMP" "$TARGET_ROOTFS_OUT"
chown "${SDK_USER}:$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")" "$TARGET_ROOTFS_OUT" 2>/dev/null || true
ui_ok "已输出 rootfs 镜像: $TARGET_ROOTFS_OUT (实际大小: $(du -h --apparent-size "$TARGET_ROOTFS_OUT" | awk '{print $1}'), $(stat -c '%s' "$TARGET_ROOTFS_OUT") B)"
rk_timer_end

if [[ "$COMPRESS_MODE" != "none" ]]; then
    rk_timer_start "压缩归档 (${COMPRESS_MODE})"
    mkdir -p "$RELEASE_OUT_DIR"
    BRANCH_NAME="$([[ -n "$REPO_DIR" ]] && git -C "$REPO_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "${PROFILE_NAME}")"
    BRANCH_SAFE="${BRANCH_NAME//\//_}"
    if [[ "$COMPRESS_MODE" == "7z" ]]; then
        command -v 7z >/dev/null 2>&1 || { echo "错误: 缺少 7z" >&2; exit 1; }
        ARCH_OUT="${RELEASE_OUT_DIR}/${PROFILE_SAFE}_${BRANCH_SAFE}_${RUN_STAMP}.7z"
        7z a -t7z "$ARCH_OUT" "$TARGET_ROOTFS_OUT" >/dev/null
    else
        command -v zstd >/dev/null 2>&1 || { echo "错误: 缺少 zstd" >&2; exit 1; }
        ARCH_OUT="${RELEASE_OUT_DIR}/${PROFILE_SAFE}_${BRANCH_SAFE}_${RUN_STAMP}.ext4.zst"
        zstd -T0 -19 -f "$TARGET_ROOTFS_OUT" -o "$ARCH_OUT"
    fi
    chown "${SDK_USER}:$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")" "$ARCH_OUT" 2>/dev/null || true
    ui_ok "已归档压缩包: $ARCH_OUT"
    rk_timer_end
fi

# Step 6: Optional Git local commit inside REPO_DIR (push is deferred to Step 9 after update.img & archive)
if [[ $AUTO_COMMIT -eq 1 ]]; then
    rk_update_lock_stage "git_commit"
    rk_timer_start "Git 本地提交"
    echo "[Step 6] 提交数据仓 Git 变更 (以 ${SDK_USER})..."
    ESC_COMMIT_MSG=""
    printf -v ESC_COMMIT_MSG '%q' "$COMMIT_MSG"
    GIT_COMMIT_PREFIX="git"
    if [[ -n "$GIT_AUTHOR_NAME_OVERRIDE" ]]; then
        ESC_ANAME=""
        printf -v ESC_ANAME '%q' "$GIT_AUTHOR_NAME_OVERRIDE"
        GIT_COMMIT_PREFIX+=" -c user.name=${ESC_ANAME}"
    fi
    if [[ -n "$GIT_AUTHOR_EMAIL_OVERRIDE" ]]; then
        ESC_AEMAIL=""
        printf -v ESC_AEMAIL '%q' "$GIT_AUTHOR_EMAIL_OVERRIDE"
        GIT_COMMIT_PREFIX+=" -c user.email=${ESC_AEMAIL}"
    fi
    EXTRA_STAGE_ARGS=""
    for cfg_f in base.conf ko_sync.conf exclude.list .gitignore; do
        if [[ -e "${REPO_DIR}/${cfg_f}" ]]; then
            EXTRA_STAGE_ARGS+=" ${cfg_f}"
        fi
    done
    run_as_sdk_user "cd '$REPO_DIR' && git add -A .gitattributes overlay meta${EXTRA_STAGE_ARGS} && if git diff --cached --quiet; then echo '数据仓 Git 无新变更，跳过 commit'; else ${GIT_COMMIT_PREFIX} commit -m ${ESC_COMMIT_MSG}; fi"
    rk_timer_end
fi

# Step 7: SDK firmware + updateimg (only when SDK_DIR is set)
UPDATEIMG_GENERATED=0
if [[ -n "$SDK_DIR" ]]; then
    if [[ $SKIP_FIRMWARE -eq 0 ]]; then
        if [[ -n "$SDK_BUILD_FIRMWARE_CMD" ]]; then
            rk_update_lock_stage "sdk_firmware"
            rk_timer_start "SDK firmware"
            echo "[Step 7a] 以 ${SDK_USER} 执行 SDK firmware: ${SDK_BUILD_FIRMWARE_CMD}"
            run_as_sdk_user "cd '$SDK_DIR' && ${SDK_BUILD_FIRMWARE_CMD}"
            rk_timer_end
        else
            echo "[Step 7a] Profile 未配置 SDK_BUILD_FIRMWARE_CMD，跳过 firmware。"
        fi
    fi
    if [[ $SKIP_UPDATEIMG -eq 0 ]]; then
        if [[ -n "$SDK_BUILD_UPDATEIMG_CMD" ]]; then
            rk_update_lock_stage "sdk_updateimg"
            rk_timer_start "SDK updateimg"
            # Unlink existing update.img if hard-linked (e.g. by pre_backup) so SDK tools never overwrite shared inode in-place
            _UPD_CHK="${SDK_UPDATE_IMG_PATH:-${SDK_DIR}/rockdev/update.img}"
            if [[ -f "$_UPD_CHK" ]]; then
                _UPD_REAL="$(readlink -f "$_UPD_CHK" 2>/dev/null || echo "$_UPD_CHK")"
                _UPD_NLINK="$(stat -c '%h' "$_UPD_REAL" 2>/dev/null || echo 1)"
                if [[ "${_UPD_NLINK:-1}" -gt 1 ]]; then
                    rm -f "$_UPD_CHK"
                    [[ "$_UPD_REAL" != "$_UPD_CHK" ]] && rm -f "$_UPD_REAL"
                fi
            fi
            echo "[Step 7b] 以 ${SDK_USER} 执行 SDK updateimg: ${SDK_BUILD_UPDATEIMG_CMD}"
            run_as_sdk_user "cd '$SDK_DIR' && ${SDK_BUILD_UPDATEIMG_CMD}"
            UPDATEIMG_GENERATED=1
            rk_timer_end
        else
            echo "[Step 7b] Profile 未配置 SDK_BUILD_UPDATEIMG_CMD，跳过 updateimg。"
        fi
    fi
    if [[ $UPDATEIMG_GENERATED -eq 1 && -n "$SDK_POST_UPDATEIMG_CMD" ]]; then
        rk_update_lock_stage "sdk_post_updateimg"
        rk_timer_start "SDK 后置命令"
        echo "[Step 7c] 以 ${SDK_USER} 执行 SDK 后置命令: ${SDK_POST_UPDATEIMG_CMD}"
        run_as_sdk_user "cd '$SDK_DIR' && ${SDK_POST_UPDATEIMG_CMD}"
        rk_timer_end
    fi
else
    echo "[Step 7] 无 SDK 模式，跳过 firmware / updateimg。"
fi

# Step 8: Release artifact archive (anti-overwrite history + SHA256SUMS)
rk_timer_start "发布归档与校验"
archive_release_artifacts "$UPDATEIMG_GENERATED"
if [[ -n "$LAST_ARCH_DIR" ]]; then
    rk_timer_end
else
    RK_CUR_TIMER_LABEL=""
fi

# Step 9: Optional Git push to origin (runs LAST so remote/LFS errors never abort update.img & archive)
if [[ $AUTO_COMMIT -eq 1 && $AUTO_PUSH -eq 1 ]]; then
    rk_update_lock_stage "git_push"
    rk_timer_start "推送到远端 origin"
    echo "[Step 9] 推送数据仓分支与 Git LFS 对象到 origin (以 ${SDK_USER})..."
    PUSH_ENV="$(rk_git_askpass_env_str)"
    PUSH_RW="$(rk_git_rewrite_args_str)"
    GIT_PUSH_SAFE="git ${PUSH_RW}-c lfs.activitytimeout=600 -c lfs.concurrenttransfers=1 -c http.postBuffer=524288000"
    run_as_sdk_user "cd '$REPO_DIR' && if git rev-parse --abbrev-ref --symbolic-full-name '@{u}' >/dev/null 2>&1; then ${PUSH_ENV}${GIT_PUSH_SAFE} push; else ${PUSH_ENV}${GIT_PUSH_SAFE} push -u origin HEAD; fi"
    rk_timer_end
fi

TOTAL_ELAPSED=$(( $(date +%s) - RK_BUILD_START_EPOCH ))
ui_print_timing_table "$TOTAL_ELAPSED"
ui_ok "全流程完成！完整日志: ${BUILD_LOG_PATH}"

# Sync clean (ANSI-stripped) build.log into release archive directory if archived
sleep 0.1
SDK_GROUP_FINAL="$(id -gn "$SDK_USER" 2>/dev/null || echo "$SDK_USER")"
chown "${SDK_USER}:${SDK_GROUP_FINAL}" "$BUILD_LOG_PATH" 2>/dev/null || true
if [[ -n "$LAST_ARCH_DIR" && -d "$LAST_ARCH_DIR" ]]; then
    sed 's/\x1b\[[0-9;]*m//g' "$BUILD_LOG_PATH" > "${LAST_ARCH_DIR}/build.log" 2>/dev/null || cp -f "$BUILD_LOG_PATH" "${LAST_ARCH_DIR}/build.log"
    chown "${SDK_USER}:${SDK_GROUP_FINAL}" "${LAST_ARCH_DIR}/build.log" 2>/dev/null || true
    ui_info "归档日志已保存: ${LAST_ARCH_DIR}/build.log"
fi
