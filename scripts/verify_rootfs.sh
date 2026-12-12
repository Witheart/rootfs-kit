#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $# -lt 1 || "$1" == "-h" || "$1" == "--help" ]]; then
    cat <<'EOF'
用法:
  sudo ./scripts/verify_rootfs.sh <rootfs_dir_or_img>

说明:
  检查根文件系统关键权限与目录结构（如 /usr/bin/sudo 4755、/etc/sudoers 0440、/tmp 1777 等），
  并提示首次启动标记或敏感网络配置残留。支持目录、.img、.7z、.img.zst、.tar.zst、.tar.gz。
EOF
    [[ $# -lt 1 ]] && exit 1 || exit 0
fi

INPUT="$1"
[[ -e "$INPUT" ]] || { echo "错误: 路径不存在: $INPUT" >&2; exit 1; }

if [[ -d "$INPUT" ]]; then
    python3 "${SCRIPT_DIR}/rootfs_tool.py" verify --target "$INPUT"
    exit $?
fi

if [[ $EUID -ne 0 ]]; then
    echo "错误: 挂载镜像文件进行体检需要 sudo / root 权限。" >&2
    exit 1
fi

WORKDIR="$(mktemp -d /tmp/rootfs_verify.XXXXXX)"
MNT="${WORKDIR}/mnt"
EXT="${WORKDIR}/ext"

cleanup() {
    set +e
    if mountpoint -q "$MNT" 2>/dev/null; then
        umount "$MNT" || umount -l "$MNT" 2>/dev/null || true
    fi
    rm -rf "$WORKDIR"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

TARGET_DIR=""
case "$INPUT" in
    *.img|*.ext4)
        mkdir -p "$MNT"
        mount -o loop,ro "$INPUT" "$MNT"
        TARGET_DIR="$MNT"
        ;;
    *.7z)
        command -v 7z >/dev/null 2>&1 || { echo "错误: 需要安装 p7zip-full (7z)" >&2; exit 1; }
        mkdir -p "$EXT" "$MNT"
        7z x -y "-o${EXT}" "$INPUT" >/dev/null
        INNER_IMG="$(find "$EXT" -maxdepth 3 -type f \( -name '*.img' -o -name '*.ext4' \) | awk 'NR==1{print}')"
        [[ -n "$INNER_IMG" ]] || { echo "错误: 压缩包中未找到 .img/.ext4 文件" >&2; exit 1; }
        mount -o loop,ro "$INNER_IMG" "$MNT"
        TARGET_DIR="$MNT"
        ;;
    *.img.zst|*.ext4.zst)
        command -v zstd >/dev/null 2>&1 || { echo "错误: 需要安装 zstd" >&2; exit 1; }
        mkdir -p "$EXT" "$MNT"
        zstd -d -q -f "$INPUT" -o "${EXT}/rootfs.img"
        mount -o loop,ro "${EXT}/rootfs.img" "$MNT"
        TARGET_DIR="$MNT"
        ;;
    *.tar.zst)
        mkdir -p "$EXT"
        tar --zstd --xattrs --acls --numeric-owner -xpf "$INPUT" -C "$EXT"
        TARGET_DIR="$EXT"
        ;;
    *.tar.gz|*.tgz)
        mkdir -p "$EXT"
        tar --xattrs --acls --numeric-owner -xzpf "$INPUT" -C "$EXT"
        TARGET_DIR="$EXT"
        ;;
    *)
        echo "错误: 不支持的格式: $INPUT" >&2
        exit 1
        ;;
esac

python3 "${SCRIPT_DIR}/rootfs_tool.py" verify --target "$TARGET_DIR"
