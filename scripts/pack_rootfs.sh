#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

CLI_REPO=""
BASE_INPUT=""
FROM_DIR=""
OUT_IMG=""
COMPRESS_MODE="none"
VERIFY_AGAINST=""
SKIP_VERIFY=0
USE_DEFAULT_BASE=1
LEGACY_EXT4=0

show_help() {
    cat <<'EOF'
用法:
  sudo ./scripts/pack_rootfs.sh [-r <rootfs_repo_dir>] [选项]

选项:
  -r, --repo <dir>           指定根文件系统数据仓目录 (优先级: -r > ROOTFS_REPO > 当前目录)
  -b, --base <img_or_dir>    指定底座路径 (默认读取数据仓 base.conf 中的 BASE_IMAGE)
  --from-dir <rootfs_dir>    直接从已就绪的 rootfs 目录打包 (不依赖数据仓，跳过底座解压与 overlay 合并)
  -o, --output <output.img>  指定输出 .img 路径 (默认 <数据仓>/out/<分支>_<时间>.img 或 ./out/rootfs_<时间>.img)
  --compress <7z|zst|none>   打包后额外生成压缩包 (默认: none)
  --verify-against <orig>    打包前与原始镜像/目录做全量比对校验
  --skip-verify              跳过打包前权限体检
  --legacy-ext4              使用传统的 mkfs.ext4 + mount + rsync 方式写入镜像 (默认使用 mke2fs -d 直写)
  -h, --help                 显示此帮助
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
        --from-dir)
            [[ $# -lt 2 ]] && { echo "错误: --from-dir 需要参数" >&2; exit 1; }
            FROM_DIR="$2"
            shift 2
            ;;
        -o|--output)
            [[ $# -lt 2 ]] && { echo "错误: -o 需要参数" >&2; exit 1; }
            OUT_IMG="$2"
            shift 2
            ;;
        --compress)
            [[ $# -lt 2 ]] && { echo "错误: --compress 需要参数" >&2; exit 1; }
            COMPRESS_MODE="$2"
            shift 2
            ;;
        --verify-against)
            [[ $# -lt 2 ]] && { echo "错误: --verify-against 需要参数" >&2; exit 1; }
            VERIFY_AGAINST="$2"
            shift 2
            ;;
        --skip-verify)
            SKIP_VERIFY=1
            shift
            ;;
        --legacy-ext4)
            LEGACY_EXT4=1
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

if [[ $EUID -ne 0 ]]; then
    echo "错误: 请使用 sudo / root 权限运行以保留完整 Linux 文件属主、权限及设备节点。" >&2
    exit 1
fi

for cmd in python3 rsync mkfs.ext4 mke2fs e2fsck resize2fs tune2fs; do
    command -v "$cmd" >/dev/null 2>&1 || { echo "错误: 缺少必要命令: $cmd" >&2; exit 1; }
done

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
fi

if [[ -n "$REPO_DIR" && -f "${REPO_DIR}/base.conf" ]]; then
    # shellcheck disable=SC1091
    source "${REPO_DIR}/base.conf"
fi

FS_LABEL="${FS_LABEL:-rootfs}"
EXTRA_SPACE_MB="${EXTRA_SPACE_MB:-256}"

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
    elif [[ -n "$REPO_DIR" ]]; then
        echo "${REPO_DIR}/${p}"
    else
        echo "${PWD}/${p}"
    fi
}

resolve_out_path() {
    local p="$1"
    if [[ "$p" = /* ]]; then
        echo "$p"
    else
        echo "${PWD}/${p}"
    fi
}

if [[ -n "$FROM_DIR" ]]; then
    FROM_DIR="$(resolve_cli_path "$FROM_DIR")"
    [[ -d "$FROM_DIR" ]] || { echo "错误: --from-dir 目录不存在: $FROM_DIR" >&2; exit 1; }
else
    if [[ -z "$REPO_DIR" ]]; then
        echo "错误: 非 --from-dir 模式必须指定根文件系统数据仓目录 (-r/--repo、ROOTFS_REPO 或在数据仓下运行)。" >&2
        exit 1
    fi
    if [[ -z "$BASE_INPUT" ]]; then
        BASE_INPUT="${BASE_IMAGE:-}"
    fi
    if [[ -z "$BASE_INPUT" ]]; then
        echo "错误: 未指定底座镜像，请在 ${REPO_DIR}/base.conf 设置 BASE_IMAGE 或使用 -b 指定。" >&2
        exit 1
    fi

    if [[ $USE_DEFAULT_BASE -eq 1 ]]; then
        BASE_PATH="$(resolve_repo_path "$BASE_INPUT")"
    else
        BASE_PATH="$(resolve_cli_path "$BASE_INPUT")"
    fi
    [[ -e "$BASE_PATH" ]] || { echo "错误: 底座不存在: $BASE_PATH" >&2; exit 1; }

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
fi

if [[ -z "$OUT_IMG" ]]; then
    TIMESTAMP="$(date '+%Y%m%d%H%M%S')"
    if [[ -n "$REPO_DIR" ]]; then
        BRANCH_NAME="$(git -c safe.directory='*' -C "$REPO_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "rootfs")"
        BRANCH_SAFE="${BRANCH_NAME//\//_}"
        OUT_IMG="${REPO_DIR}/out/${BRANCH_SAFE}_${TIMESTAMP}.img"
    else
        OUT_IMG="${PWD}/out/rootfs_${TIMESTAMP}.img"
    fi
else
    OUT_IMG="$(resolve_out_path "$OUT_IMG")"
fi

mkdir -p "$(dirname "$OUT_IMG")"

WORKDIR="$(mktemp -d /tmp/rootfs_pack.XXXXXX)"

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

if [[ -n "$FROM_DIR" ]]; then
    echo "[1/5] 使用已就绪 rootfs 目录: $FROM_DIR"
    echo "[2/5] 跳过 Git overlay/ 合并 (已在外部完成)"
    STAGE_DIR="$FROM_DIR"
else
    echo "[1/5] 准备底座 rootfs..."
    BASE_DIR="$(prepare_source "$BASE_PATH" "base")"
    STAGE_DIR="${WORKDIR}/rootfs"
    mkdir -p "$STAGE_DIR"
    rsync -aHAXx "${BASE_DIR}/" "${STAGE_DIR}/"

    echo "[2/5] 应用 Git overlay/ 与 meta/ 差异层..."
    python3 "${SCRIPT_DIR}/rootfs_tool.py" apply \
        --target "$STAGE_DIR" \
        --repo "$REPO_DIR"
fi

if [[ $SKIP_VERIFY -eq 0 ]]; then
    echo "[3/5] 执行根文件系统体检..."
    python3 "${SCRIPT_DIR}/rootfs_tool.py" verify --target "$STAGE_DIR"
else
    echo "[3/5] 已跳过体检 (--skip-verify)"
fi

if [[ -n "$VERIFY_AGAINST" ]]; then
    ORIG_PATH="$(resolve_cli_path "$VERIFY_AGAINST")"
    [[ -e "$ORIG_PATH" ]] || { echo "错误: --verify-against 路径不存在: $ORIG_PATH" >&2; exit 1; }
    echo "正在与参考镜像/目录对比: $ORIG_PATH"
    ORIG_DIR="$(prepare_source "$ORIG_PATH" "orig")"
    EXCLUDE_ARGS=()
    if [[ -n "$REPO_DIR" && -f "${REPO_DIR}/exclude.list" ]]; then
        EXCLUDE_ARGS=(--exclude "${REPO_DIR}/exclude.list")
    elif [[ -f "${TOOL_DIR}/templates/exclude.list" ]]; then
        EXCLUDE_ARGS=(--exclude "${TOOL_DIR}/templates/exclude.list")
    fi
    python3 "${SCRIPT_DIR}/rootfs_tool.py" compare \
        --a "$STAGE_DIR" \
        --b "$ORIG_DIR" \
        "${EXCLUDE_ARGS[@]}"
fi

echo "[4/5] 生成 ext4 镜像..."
ROOTFS_SIZE_KB="$(du -s -k "$STAGE_DIR" | awk '{print $1}')"
USED_INODES="$(find "$STAGE_DIR" 2>/dev/null | wc -l)"
INODE_COUNT=$((USED_INODES + 4096))
AVG_BYTES=$(( ROOTFS_SIZE_KB * 1024 / (USED_INODES + 1) ))
BYTES_PER_INODE=16384
if [[ $AVG_BYTES -lt 16384 ]]; then
    BYTES_PER_INODE=4096
elif [[ $AVG_BYTES -lt 32768 ]]; then
    BYTES_PER_INODE=8192
fi

TMP_IMG="${WORKDIR}/out.img"
if [[ $LEGACY_EXT4 -eq 1 ]]; then
    BLOCK_COUNT=$(( (ROOTFS_SIZE_KB + INODE_COUNT / 4) * 14 / 10 + EXTRA_SPACE_MB * 1024 ))
    MIN_BLOCKS_1K=$(( (INODE_COUNT * BYTES_PER_INODE + 1023) / 1024 ))
    [[ $BLOCK_COUNT -lt $MIN_BLOCKS_1K ]] && BLOCK_COUNT=$MIN_BLOCKS_1K
    IMG_MNT="${WORKDIR}/mnt_out"
    mkdir -p "$IMG_MNT"
    mkfs.ext4 -Fq -L "$FS_LABEL" -b 1024 -I 128 -i "$BYTES_PER_INODE" "$TMP_IMG" "$BLOCK_COUNT"
    mount "$TMP_IMG" "$IMG_MNT"
    rsync -aHAXx "${STAGE_DIR}/" "${IMG_MNT}/"
    sync
    umount "$IMG_MNT"
else
    TOTAL_BLOCKS_4K=$(( ((ROOTFS_SIZE_KB + 3) / 4 + INODE_COUNT / 16) * 14 / 10 + EXTRA_SPACE_MB * 256 ))
    MIN_BLOCKS_4K=$(( (INODE_COUNT * BYTES_PER_INODE + 4095) / 4096 ))
    [[ $TOTAL_BLOCKS_4K -lt $MIN_BLOCKS_4K ]] && TOTAL_BLOCKS_4K=$MIN_BLOCKS_4K
    mke2fs -t ext4 -F -q -d "$STAGE_DIR" -L "$FS_LABEL" -b 4096 -i "$BYTES_PER_INODE" "$TMP_IMG" "$TOTAL_BLOCKS_4K"
fi

echo "[5/5] 校验并压缩镜像体积..."
set +e
e2fsck -fy "$TMP_IMG" >/dev/null 2>&1
EC_RC=$?
set -e
if [[ $EC_RC -gt 1 ]]; then
    echo "错误: e2fsck 失败 (exit=${EC_RC})" >&2
    exit "$EC_RC"
fi

resize2fs -M "$TMP_IMG" >/dev/null
tune2fs -C 1 -c 0 -i 0 -e "remount-ro" "$TMP_IMG" >/dev/null

mv "$TMP_IMG" "$OUT_IMG"
echo "已生成镜像: $OUT_IMG (实际大小: $(du -h --apparent-size "$OUT_IMG" | awk '{print $1}'), $(stat -c '%s' "$OUT_IMG") B)"

if [[ "$COMPRESS_MODE" == "7z" ]]; then
    command -v 7z >/dev/null 2>&1 || { echo "错误: 压缩为 7z 需要安装 p7zip-full (7z)" >&2; exit 1; }
    OUT_7Z="${OUT_IMG%.img}.7z"
    rm -f "$OUT_7Z"
    7z a -t7z "$OUT_7Z" "$OUT_IMG" >/dev/null
    echo "已生成压缩包: $OUT_7Z ($(du -h "$OUT_7Z" | awk '{print $1}'))"
elif [[ "$COMPRESS_MODE" == "zst" ]]; then
    command -v zstd >/dev/null 2>&1 || { echo "错误: 压缩为 zst 需要安装 zstd" >&2; exit 1; }
    OUT_ZST="${OUT_IMG}.zst"
    zstd -T0 -19 -f "$OUT_IMG" -o "$OUT_ZST"
    echo "已生成压缩包: $OUT_ZST ($(du -h "$OUT_ZST" | awk '{print $1}'))"
fi
