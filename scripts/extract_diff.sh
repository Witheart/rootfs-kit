#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

CLI_REPO=""
BASE_INPUT=""
BOARD_INPUT=""
FAST_FLAG=""
VERIFY_ROUNDTRIP=0
USE_DEFAULT_BASE=1

show_help() {
    cat <<'EOF'
用法:
  sudo ./scripts/extract_diff.sh [-r <rootfs_repo_dir>] [-b <base_img_or_dir>] [-f|--fast] [-v|--verify] <board_img_or_dir>

参数说明:
  <board_img_or_dir>    由板端导出的镜像 (.img/.ext4/.7z/.img.zst/.tar.zst/.tar.gz) 或已挂载目录
  -r, --repo <dir>      指定根文件系统数据仓目录 (优先级: -r > 环境变量 ROOTFS_REPO > 当前工作目录)
  -b, --base <path>     指定底座路径 (默认读取数据仓 base.conf 中的 BASE_IMAGE)
  -f, --fast            快速模式：当文件大小与 mtime_ns 一致时跳过逐字节比对
  -v, --verify          提取完成后立即做一次回环重建比对与体检，确保 100% 无损
  -h, --help            显示此帮助
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -r|--repo)
            [[ $# -lt 2 ]] && { echo "错误: -r/--repo 需要参数" >&2; exit 1; }
            CLI_REPO="$2"
            shift 2
            ;;
        -b|--base)
            [[ $# -lt 2 ]] && { echo "错误: -b 需要参数" >&2; exit 1; }
            BASE_INPUT="$2"
            USE_DEFAULT_BASE=0
            shift 2
            ;;
        -f|--fast)
            FAST_FLAG="--fast"
            shift
            ;;
        -v|--verify)
            VERIFY_ROUNDTRIP=1
            shift
            ;;
        -h|--help)
            show_help
            exit 0
            ;;
        -*)
            echo "错误: 未知参数 $1" >&2
            show_help
            exit 1
            ;;
        *)
            if [[ -n "$BOARD_INPUT" ]]; then
                echo "错误: 多余的位置参数 $1" >&2
                exit 1
            fi
            BOARD_INPUT="$1"
            shift
            ;;
    esac
done

if [[ -z "$BOARD_INPUT" ]]; then
    show_help
    exit 1
fi

if [[ $EUID -ne 0 ]]; then
    echo "错误: 请使用 sudo / root 权限运行，否则无法挂载镜像或读取受保护文件权限。" >&2
    exit 1
fi

command -v python3 >/dev/null 2>&1 || { echo "错误: 未找到 python3" >&2; exit 1; }

abs_dir() {
    local d="$1"
    (cd "$d" && pwd)
}

REPO_DIR=""
if [[ -n "$CLI_REPO" ]]; then
    [[ -d "$CLI_REPO" ]] || { echo "错误: -r/--repo 目录不存在: $CLI_REPO" >&2; exit 1; }
    REPO_DIR="$(abs_dir "$CLI_REPO")"
elif [[ -n "${ROOTFS_REPO:-}" ]]; then
    [[ -d "$ROOTFS_REPO" ]] || { echo "错误: 环境变量 ROOTFS_REPO 目录不存在: $ROOTFS_REPO" >&2; exit 1; }
    REPO_DIR="$(abs_dir "$ROOTFS_REPO")"
elif [[ -f "${PWD}/base.conf" || -d "${PWD}/meta" || -d "${PWD}/overlay" ]]; then
    REPO_DIR="$PWD"
else
    echo "错误: 未定位到根文件系统数据仓目录。" >&2
    echo "请通过 -r <rootfs_repo_dir>、环境变量 ROOTFS_REPO 指定，或切换至数据仓目录下执行。" >&2
    exit 1
fi

if [[ -f "${REPO_DIR}/base.conf" ]]; then
    # shellcheck disable=SC1091
    source "${REPO_DIR}/base.conf"
fi

if [[ -z "$BASE_INPUT" ]]; then
    BASE_INPUT="${BASE_IMAGE:-}"
fi

if [[ -z "$BASE_INPUT" ]]; then
    echo "错误: 未指定底座镜像，请在 ${REPO_DIR}/base.conf 设置 BASE_IMAGE 或使用 -b 指定。" >&2
    exit 1
fi

resolve_repo_path() {
    local p="$1"
    if [[ "$p" = /* ]]; then
        echo "$p"
    else
        echo "${REPO_DIR}/${p}"
    fi
}

resolve_cli_path() {
    local p="$1"
    if [[ "$p" = /* ]]; then
        echo "$p"
    elif [[ -e "${PWD}/${p}" ]]; then
        echo "${PWD}/${p}"
    else
        echo "${REPO_DIR}/${p}"
    fi
}

if [[ $USE_DEFAULT_BASE -eq 1 ]]; then
    BASE_PATH="$(resolve_repo_path "$BASE_INPUT")"
else
    BASE_PATH="$(resolve_cli_path "$BASE_INPUT")"
fi
BOARD_PATH="$(resolve_cli_path "$BOARD_INPUT")"

[[ -e "$BASE_PATH" ]] || { echo "错误: 底座不存在: $BASE_PATH" >&2; exit 1; }
[[ -e "$BOARD_PATH" ]] || { echo "错误: 目标镜像/目录不存在: $BOARD_PATH" >&2; exit 1; }

if [[ -f "${SCRIPT_DIR}/lib_lfs.sh" ]]; then
    # shellcheck source=lib_lfs.sh
    source "${SCRIPT_DIR}/lib_lfs.sh"
    rk_ensure_lfs_file "$REPO_DIR" "$BASE_PATH" "${SDK_USER:-${SUDO_USER:-}}"
fi

if [[ $USE_DEFAULT_BASE -eq 1 && -n "${BASE_SHA256:-}" && -f "$BASE_PATH" ]]; then
    echo "正在校验底座 SHA-256..."
    ACTUAL_SHA256="$(sha256sum "$BASE_PATH" | awk '{print $1}')"
    if [[ "$ACTUAL_SHA256" != "$BASE_SHA256" ]]; then
        echo "错误: 底座 SHA-256 不匹配!" >&2
        echo "  期望: $BASE_SHA256" >&2
        echo "  实际: $ACTUAL_SHA256" >&2
        exit 1
    fi
fi

WORKDIR="$(mktemp -d /tmp/rootfs_diff.XXXXXX)"

cleanup() {
    set +e
    if [[ -n "${WORKDIR:-}" && -d "$WORKDIR" ]]; then
        while IFS= read -r mp; do
            [[ -n "$mp" ]] || continue
            umount "$mp" 2>/dev/null || umount -l "$mp" 2>/dev/null || true
        done < <(awk -v pfx="${WORKDIR}/" 'index($2, pfx) == 1 { print $2 }' /proc/mounts | tac)
        rm -rf "$WORKDIR"
    fi
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

prepare_source() {
    local input="$1"
    local slot="$2"
    local mnt="${WORKDIR}/mnt_${slot}"
    local ext_dir="${WORKDIR}/ext_${slot}"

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
            command -v 7z >/dev/null 2>&1 || { echo "错误: 解压 .7z 需要安装 p7zip-full (7z)" >&2; exit 1; }
            mkdir -p "$ext_dir" "$mnt"
            echo "正在解压 ${input} ..." >&2
            7z x -y "-o${ext_dir}" "$input" >/dev/null
            local inner_img
            inner_img="$(find "$ext_dir" -maxdepth 3 -type f \( -name '*.img' -o -name '*.ext4' \) | awk 'NR==1{print}')"
            if [[ -z "$inner_img" ]]; then
                echo "错误: 压缩包 ${input} 中未找到 .img 或 .ext4 文件" >&2
                exit 1
            fi
            mount -o loop,ro "$inner_img" "$mnt"
            echo "$mnt"
            ;;
        *.img.zst|*.ext4.zst)
            command -v zstd >/dev/null 2>&1 || { echo "错误: 解压 .zst 需要安装 zstd" >&2; exit 1; }
            mkdir -p "$ext_dir" "$mnt"
            local raw_img="${ext_dir}/${slot}.img"
            echo "正在解压 ${input} ..." >&2
            zstd -d -q -f "$input" -o "$raw_img"
            mount -o loop,ro "$raw_img" "$mnt"
            echo "$mnt"
            ;;
        *.tar.zst)
            command -v zstd >/dev/null 2>&1 || { echo "错误: 解压 .tar.zst 需要安装 zstd" >&2; exit 1; }
            mkdir -p "$ext_dir"
            echo "正在解包 ${input} ..." >&2
            tar --zstd --xattrs --acls --numeric-owner -xpf "$input" -C "$ext_dir"
            echo "$ext_dir"
            ;;
        *.tar.gz|*.tgz)
            mkdir -p "$ext_dir"
            echo "正在解包 ${input} ..." >&2
            tar --xattrs --acls --numeric-owner -xzpf "$input" -C "$ext_dir"
            echo "$ext_dir"
            ;;
        *.tar)
            mkdir -p "$ext_dir"
            echo "正在解包 ${input} ..." >&2
            tar --xattrs --acls --numeric-owner -xpf "$input" -C "$ext_dir"
            echo "$ext_dir"
            ;;
        *)
            echo "错误: 不支持的输入格式: $input" >&2
            exit 1
            ;;
    esac
}

BASE_DIR="$(prepare_source "$BASE_PATH" "base")"
BOARD_DIR="$(prepare_source "$BOARD_PATH" "board")"

EXCLUDE_ARGS=()
if [[ -f "${REPO_DIR}/exclude.list" ]]; then
    EXCLUDE_ARGS=(--exclude "${REPO_DIR}/exclude.list")
elif [[ -f "${TOOL_DIR}/templates/exclude.list" ]]; then
    EXCLUDE_ARGS=(--exclude "${TOOL_DIR}/templates/exclude.list")
fi

python3 "${SCRIPT_DIR}/rootfs_tool.py" extract \
    --base "$BASE_DIR" \
    --target "$BOARD_DIR" \
    --repo "$REPO_DIR" \
    "${EXCLUDE_ARGS[@]}" \
    ${FAST_FLAG}

if [[ $VERIFY_ROUNDTRIP -eq 1 ]]; then
    command -v rsync >/dev/null 2>&1 || { echo "错误: 回环校验需要安装 rsync" >&2; exit 1; }
    echo ""
    echo "=== 执行回环重建校验 (--verify) ==="
    REBUILT_DIR="${WORKDIR}/rebuilt"
    mkdir -p "$REBUILT_DIR"
    rsync -aHAXx "${BASE_DIR}/" "${REBUILT_DIR}/"
    python3 "${SCRIPT_DIR}/rootfs_tool.py" apply \
        --target "$REBUILT_DIR" \
        --repo "$REPO_DIR"
    python3 "${SCRIPT_DIR}/rootfs_tool.py" compare \
        --a "$REBUILT_DIR" \
        --b "$BOARD_DIR" \
        "${EXCLUDE_ARGS[@]}"
    python3 "${SCRIPT_DIR}/rootfs_tool.py" verify \
        --target "$REBUILT_DIR"
fi

echo ""
echo "数据仓 (${REPO_DIR}) 下一步建议检查并提交:"
echo "  git -C \"$REPO_DIR\" status"
echo "  git -C \"$REPO_DIR\" diff meta/apt_packages.txt"
echo "  git -C \"$REPO_DIR\" diff meta/permissions.tsv meta/deleted.list"
echo "  git -C \"$REPO_DIR\" diff overlay/etc/buildinfo"
