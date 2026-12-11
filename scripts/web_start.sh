#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

show_help() {
    cat <<'EOF'
rootfs-kit 局域网 Web 可视化管理端启动入口

用法:
  1) 首次初始化管理员账号 (无需 root):
     ./scripts/web_start.sh --init-admin

  2) 新增/更新团队成员账号:
     ./scripts/web_start.sh --add-user [--username <name> --role operator|admin --git-name <n> --git-email <e>]

  3) 查看已配置账号:
     ./scripts/web_start.sh --list-users

  4) 启动局域网 Web 服务 (正式打包推荐 sudo -E):
     sudo -E ./scripts/web_start.sh [--host 0.0.0.0] [--port 8088]

  5) 非 root 启动 (仅支持查看状态、切换分支、配置编辑、下载归档与 --dry-run 预检):
     ./scripts/web_start.sh [--host 0.0.0.0] [--port 8088]

选项:
  --host <addr>      监听地址 (默认: 0.0.0.0)
  --port <num>       监听端口 (默认: 8088)
  --init-admin       创建/重置管理员账号
  --add-user         创建/更新普通成员或管理员账号
  --list-users       列出当前账号
  -h, --help         显示帮助
EOF
}

for arg in "$@"; do
    case "$arg" in
        -h|--help)
            show_help
            exit 0
            ;;
    esac
done

exec python3 "${TOOL_DIR}/web/server.py" "$@"
