#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_ui.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_lock.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_ssh.sh"
# shellcheck disable=SC1091
source "${SCRIPT_DIR}/lib_ko.sh"

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run)
            DRY_RUN=1
            ;;
        -h|--help)
            cat <<'EOF'
用法:
  sudo -E ./scripts/release_wizard.sh          # 正式交互式图形向导
  ./scripts/release_wizard.sh --dry-run        # 只读演练向导（无需 root，不写入任何产物）
EOF
            exit 0
            ;;
        *)
            ui_err "未知参数: $arg"
            exit 1
            ;;
    esac
done

if [[ ! -t 0 ]]; then
    ui_err "release_wizard.sh 需要交互式终端运行；自动化/非交互调用请直接使用 scripts/release_build.sh。"
    exit 1
fi

if [[ $DRY_RUN -eq 0 && $EUID -ne 0 ]]; then
    ui_err "正式发布请使用 sudo -E ./scripts/release_wizard.sh (或加 --dry-run 做只读演练)。"
    exit 1
fi

WIZ_TMP="$(mktemp -d /tmp/rk_wiz.$$.XXXXXX)"
cleanup_wiz() {
    set +e
    rk_ssh_close
    rm -rf "$WIZ_TMP"
}
trap cleanup_wiz EXIT

ask_yn() {
    local prompt="$1"
    local default="${2:-N}"
    local hint="${C_DIM}[y/N]${C_RESET}"
    [[ "$default" == "Y" ]] && hint="${C_BGREEN}[Y/n]${C_RESET}"
    local ans=""
    while :; do
        read -r -p "${C_BCYAN}?${C_RESET} ${prompt} ${hint}: " ans
        [[ -z "$ans" ]] && ans="$default"
        case "$ans" in
            y|Y) return 0 ;;
            n|N) return 1 ;;
            *) ui_warn "请输入 y 或 n。" ;;
        esac
    done
}

inspect_profile_meta() {
    local pfile="$1"
    (
        PROFILE_NAME=""
        PROFILE_DESC=""
        PROFILE_OWNER=""
        PROFILE_VISIBILITY=""
        CHIP_FAMILY=""
        SDK_DIR=""
        ROOTFS_REPO=""
        DEFAULT_BOARD=""
        SDK_KERNEL_GIT_DIR=""
        # shellcheck disable=SC1090
        source "$pfile" >/dev/null 2>&1 || true
        PROFILE_NAME="${PROFILE_NAME:-$(basename "$pfile")}"
        if [[ -n "$PROFILE_OWNER" ]]; then
            PROFILE_NAME="${PROFILE_NAME} (${PROFILE_OWNER})"
        fi
        CHIP_FAMILY="${CHIP_FAMILY:-generic}"
        SDK_KERNEL_GIT_DIR="${SDK_KERNEL_GIT_DIR:-$([[ -n "$SDK_DIR" ]] && echo "${SDK_DIR}/kernel" || echo "")}"
        local kbranch="-"
        if [[ -n "$SDK_KERNEL_GIT_DIR" ]] && git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            kbranch="$(git -c safe.directory='*' -C "$SDK_KERNEL_GIT_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '-')"
        fi
        local rbranch="-"
        if [[ -n "$ROOTFS_REPO" ]] && git -c safe.directory='*' -C "$ROOTFS_REPO" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            rbranch="$(git -c safe.directory='*' -C "$ROOTFS_REPO" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '-')"
        fi
        printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
            "$PROFILE_NAME" "$PROFILE_DESC" "$CHIP_FAMILY" "$SDK_DIR" "$ROOTFS_REPO" "$DEFAULT_BOARD" "$kbranch" "$rbranch"
    )
}

run_git_as_sdk_user() {
    local cmd_str="$1"
    if [[ "$(id -un)" == "$SDK_USER" ]]; then
        bash -c "$cmd_str"
    elif [[ $EUID -eq 0 ]]; then
        su -s /bin/bash "$SDK_USER" -c "$cmd_str"
    else
        bash -c "$cmd_str"
    fi
}

# Interactive branch viewer & optional safe switcher for SDK Kernel or ROOTFS Git repo.
# Args: $1=label, $2=repo_path, $3=is_lfs_repo (1=use GIT_LFS_SKIP_SMUDGE=1)
select_or_switch_branch() {
    local label="$1"
    local repo_path="$2"
    local is_lfs="${3:-0}"
    [[ -n "$repo_path" && -d "$repo_path" ]] || return 0
    git -c safe.directory='*' -C "$repo_path" rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0

    local cur_br cur_sha dirty_cnt dirty_tag
    cur_br="$(git -c safe.directory='*' -C "$repo_path" rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'unknown')"
    cur_sha="$(git -c safe.directory='*' -C "$repo_path" rev-parse --short HEAD 2>/dev/null || echo 'unknown')"
    dirty_cnt="$(git -c safe.directory='*' -C "$repo_path" status --porcelain 2>/dev/null | wc -l | tr -d ' ')"
    if [[ "$dirty_cnt" -gt 0 ]]; then
        dirty_tag="${C_BYELLOW}[工作区有 ${dirty_cnt} 项未提交改动]${C_RESET}"
    else
        dirty_tag="${C_BGREEN}[工作区干净]${C_RESET}"
    fi

    # Collect remote branches first so local branches can display whether a matching origin/* exists
    local -A remote_by_short=()
    local rb rshort
    while IFS= read -r rb; do
        [[ -n "$rb" ]] || continue
        [[ "$rb" == */HEAD || "$rb" == *"->"* ]] && continue
        rshort="${rb#*/}"
        [[ "$rshort" == "HEAD" ]] && continue
        remote_by_short["$rshort"]="$rb"
    done < <(git -c safe.directory='*' -C "$repo_path" branch -r --format='%(refname:short)' 2>/dev/null | sort)

    # Collect local branches + remote-only branches (deduplicated)
    local -a candidates=()
    local -a cand_tags=()
    local -A seen=()
    seen["$cur_br"]=1
    local b up
    while IFS= read -r b; do
        b="${b#\* }"
        b="${b#"${b%%[![:space:]]*}"}"
        [[ -n "$b" ]] || continue
        [[ -n "${seen[$b]:-}" ]] && continue
        seen["$b"]=1
        candidates+=("$b")
        up="$(git -c safe.directory='*' -C "$repo_path" rev-parse --abbrev-ref "${b}@{upstream}" 2>/dev/null || true)"
        if [[ -n "$up" ]]; then
            cand_tags+=("${C_DIM}(跟踪 ${up})${C_RESET}")
        elif [[ -n "${remote_by_short[$b]:-}" ]]; then
            cand_tags+=("${C_DIM}(远端存在 ${remote_by_short[$b]})${C_RESET}")
        else
            cand_tags+=("${C_DIM}(仅本地)${C_RESET}")
        fi
    done < <(git -c safe.directory='*' -C "$repo_path" branch --format='%(refname:short)' 2>/dev/null | sort)

    while IFS= read -r rb; do
        [[ -n "$rb" ]] || continue
        [[ "$rb" == */HEAD || "$rb" == *"->"* ]] && continue
        rshort="${rb#*/}"
        [[ "$rshort" == "HEAD" ]] && continue
        [[ -n "${seen[$rshort]:-}" ]] && continue
        seen["$rshort"]=1
        candidates+=("$rb")
        cand_tags+=("${C_MAGENTA}(远端分支，切换将新建本地跟踪分支)${C_RESET}")
    done < <(git -c safe.directory='*' -C "$repo_path" branch -r --format='%(refname:short)' 2>/dev/null | sort)

    local cur_up cur_up_tag=""
    cur_up="$(git -c safe.directory='*' -C "$repo_path" rev-parse --abbrev-ref "${cur_br}@{upstream}" 2>/dev/null || true)"
    if [[ -n "$cur_up" ]]; then
        cur_up_tag=" ${C_DIM}(跟踪 ${cur_up})${C_RESET}"
    elif [[ -n "${remote_by_short[$cur_br]:-}" ]]; then
        cur_up_tag=" ${C_DIM}(远端存在 ${remote_by_short[$cur_br]})${C_RESET}"
    fi

    ui_card_begin "${label} 分支确认"
    ui_kv "仓库路径:" "$repo_path"
    ui_kv "当前分支:" "${C_BGREEN}${cur_br}${C_RESET} @ ${C_DIM}${cur_sha}${C_RESET}${cur_up_tag} ${dirty_tag}"
    printf '%s│%s  %s[0]%s 保持当前分支 %s%s%s (回车默认)\n' "$C_CYAN" "$C_RESET" "$C_BGREEN" "$C_RESET" "$C_BOLD" "$cur_br" "$C_RESET"
    local i=1
    for ((idx_b = 0; idx_b < ${#candidates[@]}; idx_b++)); do
        b="${candidates[$idx_b]}"
        printf '%s│%s  %s[%d]%s 切换到 %s %s\n' "$C_CYAN" "$C_RESET" "$C_BCYAN" "$i" "$C_RESET" "$b" "${cand_tags[$idx_b]}"
        i=$((i + 1))
    done
    ui_card_end

    if [[ ${#candidates[@]} -eq 0 ]]; then
        ui_info "${label} 仅有当前分支 ${cur_br}。"
        return 0
    fi

    while :; do
        read -r -p "${C_BCYAN}?${C_RESET} 请选择 ${label} 分支 ${C_BOLD}[0-$((i - 1))]${C_RESET} (回车保持 ${C_BOLD}${cur_br}${C_RESET}): " bchoice
        [[ -z "$bchoice" ]] && bchoice="0"
        if [[ ! "$bchoice" =~ ^[0-9]+$ ]] || (( bchoice < 0 || bchoice >= i )); then
            ui_warn "无效编号，请输入 0 到 $((i - 1))。"
            continue
        fi
        if (( bchoice == 0 )); then
            ui_ok "${label} 保持当前分支: ${cur_br}"
            return 0
        fi
        local target="${candidates[$((bchoice - 1))]}"
        if [[ $DRY_RUN -eq 1 ]]; then
            ui_info "[DRY-RUN] 模拟选择分支 ${target}（演练模式不执行实际 git checkout）"
            return 0
        fi
        if [[ "$dirty_cnt" -gt 0 ]]; then
            ui_err "${label} 工作区有 ${dirty_cnt} 项未提交改动，为防数据丢失拒绝自动切换分支！请先手动提交或清理后再切换。"
            continue
        fi
        if [[ "$is_lfs" == "1" ]] && linfo="$(rk_probe_lock repo "$repo_path")"; then
            ui_err "数据仓当前正被并发任务占用 (${linfo})，禁止切换分支！"
            continue
        fi
        local lfs_env=""
        [[ "$is_lfs" == "1" ]] && lfs_env="GIT_LFS_SKIP_SMUDGE=1 "
        local esc_target=""
        if git -c safe.directory='*' -C "$repo_path" show-ref --verify --quiet "refs/remotes/${target}"; then
            local local_name="${target#*/}"
            printf -v esc_target '%q' "$local_name"
            local esc_remote=""
            printf -v esc_remote '%q' "$target"
            ui_info "正在以 ${SDK_USER} 切换 ${label} 到远端跟踪分支 ${local_name}..."
            if run_git_as_sdk_user "${lfs_env}git -C '$repo_path' checkout -b ${esc_target} --track ${esc_remote}"; then
                ui_ok "${label} 已切换至分支: ${local_name}"
                return 0
            fi
        else
            printf -v esc_target '%q' "$target"
            ui_info "正在以 ${SDK_USER} 切换 ${label} 到本地分支 ${target}..."
            if run_git_as_sdk_user "${lfs_env}git -C '$repo_path' checkout ${esc_target}"; then
                ui_ok "${label} 已切换至分支: ${target}"
                return 0
            fi
        fi
        ui_err "切换分支 ${target} 失败，请重新选择或按 0 保持当前分支。"
    done
}

wizard_archive_overview() {
    local profile_safe
    profile_safe="$(printf '%s' "${PROFILE_ARCHIVE_KEY:-$PROFILE_NAME}" | tr -c 'A-Za-z0-9._-' '_')"
    local rel_base="${RELEASE_OUT_DIR}/${profile_safe}"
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
    ui_info "发布归档现状 (${rel_base}): 已有 ${C_BOLD}${arch_count}${C_RESET} 份 (${total_size}) · 磁盘剩余 ${C_BOLD}${free_gb:-?} GB${C_RESET}"
    if [[ "$arch_count" =~ ^[0-9]+$ && $arch_count -gt ${ARCHIVE_WARN_COUNT:-5} ]]; then
        ui_warn "历史归档数量 (${arch_count}) 超过阈值 (${ARCHIVE_WARN_COUNT:-5})，建议适时手动清理旧包（不会自动删）。"
    fi
    if [[ "$free_gb" =~ ^[0-9]+$ && $free_gb -lt ${ARCHIVE_WARN_FREE_GB:-50} ]]; then
        ui_warn "归档盘剩余空间仅 ${free_gb} GB，低于提醒阈值 (${ARCHIVE_WARN_FREE_GB:-50} GB)！"
    fi
}

MODE_SUBTITLE="正式发布模式 · 内核 flock 三锁并发防护 · 免板端打包直连拉取"
[[ $DRY_RUN -eq 1 ]] && MODE_SUBTITLE="DRY-RUN 只读演练模式 · 无需 root · 不修改任何磁盘产物"
ui_banner "rootfs-kit 嵌入式根文件系统发布向导" "$MODE_SUBTITLE"

# ------------------------------------------------------------------
# Step 1: Select SDK Profile + Confirm/Switch SDK & ROOTFS branches
# ------------------------------------------------------------------
ui_step 1 5 "选择 SDK Profile 并确认/切换 Git 分支"

declare -a PROFILE_FILES=()
while IFS= read -r pf; do
    [[ -n "$pf" ]] && PROFILE_FILES+=("$pf")
done < <(find "${TOOL_DIR}/profiles" -maxdepth 1 -type f -name '*.local.conf' 2>/dev/null | sort)

ui_card_begin "可用 SDK 配置列表"
printf '%s│%s  %s[0]%s %s无 SDK 独立模式%s  %s仅输出 rootfs.ext4，跳过 uboot/kernel/updateimg%s\n' \
    "$C_CYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET" "$C_BOLD" "$C_RESET" "$C_DIM" "$C_RESET"

idx=1
declare -a P_BUSY=()
for pf in "${PROFILE_FILES[@]+"${PROFILE_FILES[@]}"}"; do
    IFS=$'\t' read -r pname pdesc pchip psdk prepo pboard pkbr prbr < <(inspect_profile_meta "$pf")
    busy_badge="$(ui_badge_free)"
    busy_flag=0
    if [[ -n "$psdk" ]] && linfo="$(rk_probe_lock sdk "$psdk")"; then
        busy_badge="$(ui_badge_busy "$linfo")"
        busy_flag=1
    elif [[ -n "$prepo" ]] && linfo="$(rk_probe_lock repo "$prepo")"; then
        busy_badge="$(ui_badge_warn "数据仓占用: ${linfo}")"
    fi
    P_BUSY+=("$busy_flag")
    printf '%s│%s  %s[%d]%s %s%s%s %s(%s)%s %s\n' \
        "$C_CYAN" "$C_RESET" "$C_BCYAN" "$idx" "$C_RESET" "$C_BOLD$C_WHITE" "$pname" "$C_RESET" "$C_MAGENTA" "$pchip" "$C_RESET" "$busy_badge"
    [[ -n "$pdesc" ]] && printf '%s│%s      %s%s%s\n' "$C_CYAN" "$C_RESET" "$C_DIM" "$pdesc" "$C_RESET"
    printf '%s│%s      %sSDK:%s %s  %s(kernel: %s)%s\n' \
        "$C_CYAN" "$C_RESET" "$C_DIM" "$C_RESET" "${psdk:-<无>}" "$C_DIM" "$pkbr" "$C_RESET"
    printf '%s│%s      %sRepo:%s %s  %s(branch: %s)%s\n' \
        "$C_CYAN" "$C_RESET" "$C_DIM" "$C_RESET" "${prepo:-<未配置>}" "$C_DIM" "$prbr" "$C_RESET"
    idx=$((idx + 1))
done
ui_card_end

SELECTED_PROFILE=""
while :; do
    read -r -p "${C_BCYAN}?${C_RESET} 请输入配置编号 ${C_BOLD}[0-$((idx - 1))]${C_RESET}: " choice
    if [[ ! "$choice" =~ ^[0-9]+$ ]] || (( choice < 0 || choice >= idx )); then
        ui_warn "无效编号，请输入 0 到 $((idx - 1))。"
        continue
    fi
    if (( choice == 0 )); then
        SELECTED_PROFILE=""
        break
    fi
    arr_i=$((choice - 1))
    if [[ "${P_BUSY[$arr_i]}" == "1" ]]; then
        ui_err "该 SDK 目录当前正被其他并发任务占用，禁止同时操作！请选择其他空闲副本或稍后重试。"
        continue
    fi
    SELECTED_PROFILE="${PROFILE_FILES[$arr_i]}"
    break
done

# Load chosen profile defaults into wizard scope
PROFILE_NAME="standalone"
PROFILE_DESC=""
CHIP_FAMILY="generic"
SDK_DIR=""
SDK_USER="${SUDO_USER:-$(id -un)}"
ROOTFS_REPO=""
SDK_ROOTFS_OUT=""
SDK_UPDATE_IMG_PATH=""
SDK_KERNEL_GIT_DIR=""
SDK_BUILD_UBOOT_CMD="./build.sh uboot"
SDK_BUILD_KERNEL_CMD="./build.sh kernel"
SDK_BUILD_FIRMWARE_CMD="./build.sh firmware"
SDK_BUILD_UPDATEIMG_CMD="./build.sh updateimg"
DEFAULT_BOARD=""
BOARD_SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new"
RELEASE_OUT_DIR="/tmp/rootfs_kit_releases"
ARCHIVE_UPDATE_IMG=1
ARCHIVE_ROOTFS_IMG=0
ARCHIVE_WARN_COUNT=5
ARCHIVE_WARN_FREE_GB=50
KO_SYNC_STRICT=0
declare -a KO_SYNC_MAP=()
declare -a KO_SYNC_BRANCH_MAP=()

if [[ -n "$SELECTED_PROFILE" ]]; then
    # shellcheck disable=SC1090
    source "$SELECTED_PROFILE"
    PROFILE_NAME="${PROFILE_NAME:-$(basename "$SELECTED_PROFILE")}"
    [[ -z "$SDK_KERNEL_GIT_DIR" && -n "$SDK_DIR" ]] && SDK_KERNEL_GIT_DIR="${SDK_DIR}/kernel"
fi
ui_ok "已选中配置: ${C_BOLD}${PROFILE_NAME}${C_RESET} (${SDK_DIR:-无 SDK 独立模式})"

# List and optionally switch SDK Kernel branch and ROOTFS repo branch
if [[ -n "$SDK_KERNEL_GIT_DIR" ]]; then
    select_or_switch_branch "SDK Kernel" "$SDK_KERNEL_GIT_DIR" 0
fi
if [[ -n "$ROOTFS_REPO" ]]; then
    select_or_switch_branch "ROOTFS 数据仓" "$ROOTFS_REPO" 1
fi

# ------------------------------------------------------------------
# Step 2: Select rootfs source
# ------------------------------------------------------------------
ui_step 2 5 "选择根文件系统来源"
ui_card_begin "来源模式"
printf '%s│%s  %s[1]%s %s直连开发板实时拉取%s  %s(推荐，免板端手动运行 hw_export_rootfs)%s\n' \
    "$C_CYAN" "$C_RESET" "$C_BGREEN" "$C_RESET" "$C_BOLD" "$C_RESET" "$C_DIM" "$C_RESET"
printf '%s│%s  %s[2]%s %s从本地已有镜像/目录导入%s  %s(.ext4 / .img / .7z / .zst / 目录)%s\n' \
    "$C_CYAN" "$C_RESET" "$C_BCYAN" "$C_RESET" "$C_BOLD" "$C_RESET" "$C_DIM" "$C_RESET"
printf '%s│%s  %s[3]%s %s从 Git 数据仓当前分支离线还原%s  %s(不连开发板，底座 + overlay + meta)%s\n' \
    "$C_CYAN" "$C_RESET" "$C_BCYAN" "$C_RESET" "$C_BOLD" "$C_RESET" "$C_DIM" "$C_RESET"
ui_card_end

SRC_MODE=""
BOARD_HOST=""
BOARD_IMG=""
CUSTOM_REPO=""
CUSTOM_OUT=""

while :; do
    read -r -p "${C_BCYAN}?${C_RESET} 请选择来源 ${C_BGREEN}[1/2/3]${C_RESET} (回车默认 1): " schoice
    [[ -z "$schoice" ]] && schoice="1"
    case "$schoice" in
        1)
            SRC_MODE="board"
            while :; do
                if [[ -n "$DEFAULT_BOARD" ]]; then
                    read -r -p "${C_BCYAN}?${C_RESET} 请输入开发板 SSH 地址 (如 root@192.168.x.x 或仅 IP，回车默认 ${C_BOLD}${DEFAULT_BOARD}${C_RESET}): " binput
                    [[ -z "$binput" ]] && binput="$DEFAULT_BOARD"
                else
                    read -r -p "${C_BCYAN}?${C_RESET} 请输入开发板 SSH 地址 (如 root@192.168.x.x 或仅 IP，默认账号 root): " binput
                fi
                if [[ -z "$binput" ]]; then
                    ui_warn "地址不能为空。"
                    continue
                fi
                [[ "$binput" == *"@"* ]] || binput="root@${binput}"
                if linfo="$(rk_probe_lock board "$binput")"; then
                    ui_err "开发板 ${binput} 当前正被并发任务占用 (${linfo})，禁止两路同时连同一块板子！"
                    continue
                fi
                ui_info "正在探测开发板 ${binput} 连通性（优先免密，不通时提示输入密码）..."
                if ! rk_ssh_open "$binput" "${WIZ_TMP}/ssh" "$BOARD_SSH_OPTS" 1 ""; then
                    if ask_yn "连接失败，是否重新输入开发板地址/密码？" "Y"; then
                        continue
                    else
                        exit 1
                    fi
                fi
                ui_card_begin "目标开发板实机信息 (${binput})"
                rk_ssh_exec 'printf "│  主机名:   %s\n" "$(hostname)"; printf "│  内核版本: %s\n" "$(uname -r)"; grep -E "^PRETTY_NAME=" /etc/os-release 2>/dev/null | sed "s/^PRETTY_NAME=/│  系统版本: /" || true; df -h / | awk "NR==2{printf \"│  根分区:   已用 %s / 总计 %s (%s)\n\", \$3, \$2, \$5}"' || true
                ui_card_end
                if ask_yn "确认这是本次要同步的目标开发板？" "Y"; then
                    BOARD_HOST="$binput"
                    ui_ok "开发板确认完成: ${BOARD_HOST}"
                    break
                else
                    rk_ssh_close
                fi
            done
            break
            ;;
        2)
            SRC_MODE="img"
            while :; do
                read -r -p "${C_BCYAN}?${C_RESET} 请输入本地镜像或目录路径: " img_in
                if [[ -n "$img_in" && -e "$img_in" ]]; then
                    BOARD_IMG="$img_in"
                    ui_ok "已选择本地输入: ${BOARD_IMG}"
                    break
                fi
                ui_warn "路径不存在: ${img_in}"
            done
            break
            ;;
        3)
            SRC_MODE="git"
            if [[ -z "$ROOTFS_REPO" ]]; then
                while :; do
                    read -r -p "${C_BCYAN}?${C_RESET} 请输入根文件系统 Git 数据仓路径: " r_in
                    if [[ -n "$r_in" && -d "$r_in" ]]; then
                        CUSTOM_REPO="$r_in"
                        ROOTFS_REPO="$r_in"
                        select_or_switch_branch "ROOTFS 数据仓" "$ROOTFS_REPO" 1
                        break
                    fi
                    ui_warn "目录不存在: ${r_in}"
                done
            fi
            if linfo="$(rk_probe_lock repo "$ROOTFS_REPO")"; then
                ui_err "数据仓 ${ROOTFS_REPO} 当前正被占用 (${linfo})，请稍后重试或切换其他工作树。"
                exit 1
            fi
            ui_ok "将从数据仓离线还原: ${ROOTFS_REPO}"
            break
            ;;
        *)
            ui_warn "无效选项，请输入 1、2 或 3。"
            ;;
    esac
done

# ------------------------------------------------------------------
# Step 3: Select build, KO, Git diff/author, sensitive policy, archive
# ------------------------------------------------------------------
ui_step 3 5 "选择本次构建、驱动同步、Git 提交与敏感项策略"

DO_UBOOT=0
DO_KERNEL=0
DO_SYNC_KO=0
DO_EXTRACT=0
DO_COMMIT=0
DO_PUSH=0
GIT_AUTHOR_NAME_SET=""
GIT_AUTHOR_EMAIL_SET=""
GIT_AUTHOR_DISPLAY="跳过提交"
NM_POLICY_CHOICE="ask"
TRASH_POLICY_CHOICE="ask"
DO_FULL_IMG=0
DO_BACKUP=0
DO_ARCHIVE=0
DO_ARCHIVE_ROOTFS=0

if [[ -n "$SDK_DIR" ]]; then
    if [[ -n "$SDK_BUILD_UBOOT_CMD" ]]; then
        ask_yn "是否重新编译 U-Boot (${C_DIM}${SDK_BUILD_UBOOT_CMD}${C_RESET})？" "Y" && DO_UBOOT=1
    fi
    if [[ -n "$SDK_BUILD_KERNEL_CMD" ]]; then
        ask_yn "是否重新编译 Kernel (${C_DIM}${SDK_BUILD_KERNEL_CMD}${C_RESET})？" "Y" && DO_KERNEL=1
    fi

    rk_select_ko_rules "${ROOTFS_REPO:-}" "${SDK_KERNEL_GIT_DIR:-}"
    if [[ ${#RK_ACTIVE_KO_MAP[@]} -gt 0 ]]; then
        ui_info "按当前 Git 分支匹配到 ${C_BOLD}${#RK_ACTIVE_KO_MAP[@]}${C_RESET} 条 .ko 同步规则（来源: ${RK_KO_RULE_SOURCE}）："
        for km in "${RK_ACTIVE_KO_MAP[@]}"; do
            printf '    %s•%s %s\n' "$C_CYAN" "$C_RESET" "$km"
        done
        ask_yn "是否检查并同步上述内核 .ko 模块？" "Y" && DO_SYNC_KO=1
    elif [[ "$RK_KO_RULE_SOURCE" == *"NONE"* ]]; then
        ui_info "当前分支显式配置了 NONE（${RK_KO_RULE_SOURCE}）。"
        if ! ask_yn "确认本次不需要同步任何 .ko 模块？" "Y"; then
            ui_info "已退出，请先调整 ko_sync.conf 或 Profile 配置。"
            exit 0
        fi
    else
        ui_card_begin "⚠ 未匹配到任何内核 .ko 同步规则"
        ui_card_line "${C_YELLOW}来源状态: ${RK_KO_RULE_SOURCE}${C_RESET}"
        ui_card_line "${C_DIM}若当前芯片/分支需要同步外置 WiFi 或其他 .ko，请先配置 ko_sync.conf / KO_SYNC_BRANCH_MAP / KO_SYNC_MAP。${C_RESET}"
        printf '%s│%s  %s[1]%s 显式确认：当前平台/分支没有外置 .ko，强制跳过继续\n' "$C_CYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET"
        printf '%s│%s  %s[2]%s 停止并退出，先去补配 .ko 规则 (回车默认)\n' "$C_CYAN" "$C_RESET" "$C_BRED" "$C_RESET"
        ui_card_end
        while :; do
            read -r -p "${C_BCYAN}?${C_RESET} 请显式选择 ${C_BOLD}[1/2]${C_RESET} (默认 2 停止): " noko_act
            [[ -z "$noko_act" ]] && noko_act="2"
            case "$noko_act" in
                1)
                    ui_warn "用户已显式确认：本次无外置 .ko，跳过同步。"
                    DO_SYNC_KO=0
                    break
                    ;;
                2)
                    ui_info "已停止，请补配 .ko 规则后再运行。"
                    exit 0
                    ;;
                *)
                    ui_warn "无效选项，请输入 1 或 2。"
                    ;;
            esac
        done
    fi
fi

# Default: diff extraction + Git commit (with multi-user author confirmation)
if [[ "$SRC_MODE" != "git" ]]; then
    if [[ -z "$ROOTFS_REPO" ]]; then
        ui_card_begin "⚠ 未配置根文件系统 Git 数据仓 (ROOTFS_REPO)"
        ui_card_line "${C_YELLOW}默认工作流要求【对比基础镜像提取差异 + 提交 Git 仓库管理变更】${C_RESET}"
        ui_card_line "${C_DIM}当前 Profile 未绑定 ROOTFS_REPO，请选择处理方式：${C_RESET}"
        printf '%s│%s  %s[1]%s 临时指定一个 Git 数据仓目录路径（启用差异提取 + Git 提交）\n' "$C_CYAN" "$C_RESET" "$C_BGREEN" "$C_RESET"
        printf '%s│%s  %s[2]%s 显式强制跳过差异提取与 Git 提交 (--no-extract)，仅拉取/打包/归档\n' "$C_CYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET"
        printf '%s│%s  %s[3]%s 停止并退出（先去配置 Profile 的 ROOTFS_REPO）\n' "$C_CYAN" "$C_RESET" "$C_BRED" "$C_RESET"
        ui_card_end
        while :; do
            read -r -p "${C_BCYAN}?${C_RESET} 请显式选择处理方式 ${C_BOLD}[1/2/3]${C_RESET} (默认 3 停止): " no_repo_act
            [[ -z "$no_repo_act" ]] && no_repo_act="3"
            case "$no_repo_act" in
                1)
                    while :; do
                        read -r -p "${C_BCYAN}?${C_RESET} 请输入根文件系统 Git 数据仓目录路径: " r_in
                        if [[ -n "$r_in" && -d "$r_in" ]]; then
                            CUSTOM_REPO="$r_in"
                            ROOTFS_REPO="$r_in"
                            select_or_switch_branch "ROOTFS 数据仓" "$ROOTFS_REPO" 1
                            break
                        fi
                        ui_warn "目录不存在: ${r_in}"
                    done
                    break
                    ;;
                2)
                    ui_warn "用户已显式确认：强制跳过差异提取与 Git 提交 (--no-extract)。"
                    DO_EXTRACT=0
                    DO_COMMIT=0
                    DO_PUSH=0
                    break
                    ;;
                3)
                    ui_info "已退出。请先在对应 Profile 中配置 ROOTFS_REPO 后再运行。"
                    exit 0
                    ;;
                *)
                    ui_warn "无效选项，请输入 1、2 或 3。"
                    ;;
            esac
        done
    fi

    if [[ -n "$ROOTFS_REPO" ]]; then
        local_rbranch="$(git -C "$ROOTFS_REPO" rev-parse --abbrev-ref HEAD 2>/dev/null || echo 'no-git')"
        ui_ok "默认策略已启用：【差异提取 + 自动 Git 提交】→ ${C_BOLD}${ROOTFS_REPO}${C_RESET} (分支: ${C_BOLD}${local_rbranch}${C_RESET})"
        if linfo="$(rk_probe_lock repo "$ROOTFS_REPO")"; then
            ui_warn "数据仓 ${ROOTFS_REPO} 当前正被占用 (${linfo})！"
            if ! ask_yn "数据仓正忙，是否显式强制跳过差异提取与 Git 提交 (--no-extract) 继续仅打包？" "N"; then
                exit 1
            fi
            DO_EXTRACT=0
            DO_COMMIT=0
        elif ask_yn "保持默认【对比基础镜像提取差异 + 自动 git commit】（含自动 LFS 兜底）？" "Y"; then
            DO_EXTRACT=1
            # 严格仅读取数据仓本地 .git/config，禁止回退读取 ~/.gitconfig 防多人共用机器误用
            local_gname="$(run_git_as_sdk_user "git -C '$ROOTFS_REPO' config --local user.name 2>/dev/null || true")"
            local_gemail="$(run_git_as_sdk_user "git -C '$ROOTFS_REPO' config --local user.email 2>/dev/null || true")"

            ui_card_begin "Git 提交身份核对（严格读取仓库本地 .git/config，不回退 ~/.gitconfig）"
            ui_kv "数据仓目录:" "$ROOTFS_REPO"
            ui_kv "目标分支:" "$local_rbranch"
            if [[ -n "$local_gname" && -n "$local_gemail" ]]; then
                ui_kv "当前提交人:" "${C_BGREEN}${local_gname} <${local_gemail}>${C_RESET}"
                ui_kv "配置来源:" "${ROOTFS_REPO}/.git/config (--local)"
                printf '%s│%s  %s[1]%s 确认使用以上身份提交 (回车默认)\n' "$C_CYAN" "$C_RESET" "$C_BGREEN" "$C_RESET"
                printf '%s│%s  %s[2]%s 临时指定本次提交人姓名与邮箱（仅作用于本次 commit，不改机器配置）\n' "$C_CYAN" "$C_RESET" "$C_BCYAN" "$C_RESET"
                printf '%s│%s  %s[3]%s 仅提取差异、跳过 git commit (--no-commit)\n' "$C_CYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET"
                printf '%s│%s  %s[4]%s 停止并退出\n' "$C_CYAN" "$C_RESET" "$C_BRED" "$C_RESET"
                ui_card_end
                while :; do
                    read -r -p "${C_BCYAN}?${C_RESET} 请确认 Git 提交身份 ${C_BOLD}[1/2/3/4]${C_RESET} (默认 1): " id_act
                    [[ -z "$id_act" ]] && id_act="1"
                    case "$id_act" in
                        1)
                            DO_COMMIT=1
                            GIT_AUTHOR_DISPLAY="${local_gname} <${local_gemail}>"
                            break
                            ;;
                        2)
                            read -r -p "${C_BCYAN}?${C_RESET} 请输入本次提交人姓名 (user.name): " tmp_name
                            read -r -p "${C_BCYAN}?${C_RESET} 请输入本次提交人邮箱 (user.email): " tmp_email
                            if [[ -z "$tmp_name" || -z "$tmp_email" ]]; then
                                ui_warn "姓名与邮箱均不能为空，请重新选择。"
                                continue
                            fi
                            DO_COMMIT=1
                            GIT_AUTHOR_NAME_SET="$tmp_name"
                            GIT_AUTHOR_EMAIL_SET="$tmp_email"
                            GIT_AUTHOR_DISPLAY="${tmp_name} <${tmp_email}> (本次临时指定)"
                            ui_ok "已设置本次临时提交身份: ${GIT_AUTHOR_DISPLAY}"
                            break
                            ;;
                        3)
                            DO_COMMIT=0
                            GIT_AUTHOR_DISPLAY="跳过提交 (--no-commit)"
                            ui_warn "已显式选择仅提取差异、跳过 git commit。"
                            break
                            ;;
                        4)
                            ui_info "已停止退出。"
                            exit 0
                            ;;
                        *)
                            ui_warn "无效选项，请输入 1、2、3 或 4。"
                            ;;
                    esac
                done
            else
                ui_card_line "${C_BRED}错误：数据仓本地 .git/config 未配置 user.name / user.email（已禁止回退读取 ~/.gitconfig）！${C_RESET}"
                ui_card_line "${C_DIM}可先执行: git -C '${ROOTFS_REPO}' config --local user.name '姓名' && git -C '${ROOTFS_REPO}' config --local user.email '邮箱'${C_RESET}"
                ui_card_end
                ui_err "因数据仓本地未配置 Git 提交身份，已阻断自动提交。"
                exit 1
            fi

            if [[ $DO_COMMIT -eq 1 ]]; then
                if ask_yn "提交后是否自动 git push 到远端？" "N"; then
                    if run_git_as_sdk_user "GIT_TERMINAL_PROMPT=0 git -C '$ROOTFS_REPO' ls-remote --heads origin >/dev/null 2>&1"; then
                        ui_ok "Git 远端 origin 非交互连通正常。"
                        DO_PUSH=1
                    else
                        ui_warn "预检发现远端 origin 当前无法非交互免密认证，已自动关闭 --auto-push（将仅做本地 commit）。"
                    fi
                fi
            fi
        else
            ui_card_begin "请显式选择跳过方式"
            printf '%s│%s  %s[1]%s 仅提取差异回数据仓，跳过自动 git commit (--no-commit)\n' "$C_CYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET"
            printf '%s│%s  %s[2]%s 强制跳过差异提取与 Git 提交 (--no-extract)\n' "$C_CYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET"
            printf '%s│%s  %s[3]%s 取消并退出\n' "$C_CYAN" "$C_RESET" "$C_BRED" "$C_RESET"
            ui_card_end
            while :; do
                read -r -p "${C_BCYAN}?${C_RESET} 请选择 ${C_BOLD}[1/2/3]${C_RESET} (默认 3 取消): " skip_act
                [[ -z "$skip_act" ]] && skip_act="3"
                case "$skip_act" in
                    1)
                        ui_warn "已显式选择：仅提取差异，跳过 git commit (--no-commit)。"
                        DO_EXTRACT=1
                        DO_COMMIT=0
                        GIT_AUTHOR_DISPLAY="跳过提交 (--no-commit)"
                        break
                        ;;
                    2)
                        ui_warn "已显式选择：强制跳过差异提取与 Git 提交 (--no-extract)。"
                        DO_EXTRACT=0
                        DO_COMMIT=0
                        GIT_AUTHOR_DISPLAY="跳过提取与提交 (--no-extract)"
                        break
                        ;;
                    3)
                        ui_info "已取消。"
                        exit 0
                        ;;
                    *)
                        ui_warn "无效选项，请输入 1、2 或 3。"
                        ;;
                esac
            done
        fi
    fi
fi

# Upfront sensitive data policies (with "先不选" deferred option)
ui_card_begin "敏感残留处理策略（可提前决定免值守，或选 3 延后探测再选）"
printf '%s│%s  %sNetworkManager 网络配置 (/etc/NetworkManager/system-connections):%s\n' "$C_CYAN" "$C_RESET" "$C_BOLD" "$C_RESET"
printf '%s│%s    %s[1]%s 保留配置   %s[2]%s 清空配置   %s[3]%s 先不选（稍后探测到具体文件再交互提示）[默认]\n' \
    "$C_CYAN" "$C_RESET" "$C_BCYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET" "$C_BGREEN" "$C_RESET"
ui_card_end
while :; do
    read -r -p "${C_BCYAN}?${C_RESET} NetworkManager 配置策略 ${C_BOLD}[1/2/3]${C_RESET} (回车默认 3 先不选): " nm_act
    [[ -z "$nm_act" ]] && nm_act="3"
    case "$nm_act" in
        1) NM_POLICY_CHOICE="keep"; break ;;
        2) NM_POLICY_CHOICE="clean"; break ;;
        3) NM_POLICY_CHOICE="ask"; break ;;
        *) ui_warn "无效选项，请输入 1、2 或 3。" ;;
    esac
done

ui_card_begin "用户垃圾桶处理策略 (/home/*/.local/share/Trash)"
printf '%s│%s    %s[1]%s 保留文件   %s[2]%s 清空垃圾桶   %s[3]%s 先不选（稍后探测到具体文件再交互提示）[默认]\n' \
    "$C_CYAN" "$C_RESET" "$C_BCYAN" "$C_RESET" "$C_BYELLOW" "$C_RESET" "$C_BGREEN" "$C_RESET"
ui_card_end
while :; do
    read -r -p "${C_BCYAN}?${C_RESET} 用户垃圾桶策略 ${C_BOLD}[1/2/3]${C_RESET} (回车默认 3 先不选): " tr_act
    [[ -z "$tr_act" ]] && tr_act="3"
    case "$tr_act" in
        1) TRASH_POLICY_CHOICE="keep"; break ;;
        2) TRASH_POLICY_CHOICE="clean"; break ;;
        3) TRASH_POLICY_CHOICE="ask"; break ;;
        *) ui_warn "无效选项，请输入 1、2 或 3。" ;;
    esac
done

if [[ -n "$SDK_DIR" ]]; then
    if ask_yn "是否执行 SDK firmware + updateimg 生成完整升级包？" "Y"; then
        DO_FULL_IMG=1
    fi
    local_out_rootfs="${SDK_ROOTFS_OUT:-${SDK_DIR}/rockdev/rootfs.ext4}"
    local_out_update="${SDK_UPDATE_IMG_PATH:-${SDK_DIR}/rockdev/update.img}"
    if [[ -f "$local_out_rootfs" || ( $DO_FULL_IMG -eq 1 && -f "$local_out_update" ) ]]; then
        ui_info "检测到 SDK 目录已有现网镜像："
        [[ -f "$local_out_rootfs" ]] && printf '    %s•%s %s %s(%s)%s\n' "$C_YELLOW" "$C_RESET" "$local_out_rootfs" "$C_DIM" "$(stat -c '%y' "$local_out_rootfs" | cut -d'.' -f1)" "$C_RESET"
        [[ $DO_FULL_IMG -eq 1 && -f "$local_out_update" ]] && printf '    %s•%s %s %s(%s)%s\n' "$C_YELLOW" "$C_RESET" "$local_out_update" "$C_DIM" "$(stat -c '%y' "$local_out_update" | cut -d'.' -f1)" "$C_RESET"
        ask_yn "覆盖前是否先备份现有镜像到 ${RELEASE_OUT_DIR}/${PROFILE_NAME}/pre_backup_*？" "Y" && DO_BACKUP=1
    fi
    if [[ $DO_FULL_IMG -eq 1 ]]; then
        wizard_archive_overview
        ask_yn "生成后是否自动归档 update.img + SHA256SUMS + build.log？" "Y" && DO_ARCHIVE=1
        if [[ $DO_ARCHIVE -eq 1 ]]; then
            ask_yn "归档目录中是否额外独立保留一份 rootfs.ext4？" "N" && DO_ARCHIVE_ROOTFS=1
        fi
    fi
else
    default_out="${RELEASE_OUT_DIR}/rootfs_$(date '+%Y%m%d_%H%M%S').ext4"
    read -r -p "${C_BCYAN}?${C_RESET} 请输入 rootfs.ext4 输出路径 (回车默认 ${C_DIM}${default_out}${C_RESET}): " o_in
    CUSTOM_OUT="${o_in:-$default_out}"
fi

# ------------------------------------------------------------------
# Step 4: Mandatory version description
# ------------------------------------------------------------------
ui_step 4 5 "输入本次版本说明（必填，将写入 /etc/buildinfo 与 Git commit）"
ui_info "支持多行粘贴或输入，在单独一行输入 ${C_BOLD}.${C_RESET} 结束："
COMMIT_MSG=""
while :; do
    COMMIT_MSG=""
    while IFS= read -r line; do
        [[ "$line" == "." ]] && break
        [[ -n "$line" ]] && COMMIT_MSG+="${line}"$'\n'
    done
    COMMIT_MSG="${COMMIT_MSG%$'\n'}"
    if [[ -n "${COMMIT_MSG//[$' \t\r\n']/}" ]]; then
        break
    fi
    ui_warn "版本说明不能为空，请重新输入（输入 . 结束）："
done

MSG_TMP="${WIZ_TMP}/commit_msg.txt"
printf '%s\n' "$COMMIT_MSG" > "$MSG_TMP"

# ------------------------------------------------------------------
# Step 5: Assemble command, show summary card, and confirm
# ------------------------------------------------------------------
declare -a CMD_ARGS=()
[[ $DRY_RUN -eq 1 ]] && CMD_ARGS+=(--dry-run)
[[ -n "$SELECTED_PROFILE" ]] && CMD_ARGS+=(-p "$SELECTED_PROFILE")
[[ -n "$CUSTOM_REPO" ]] && CMD_ARGS+=(-r "$CUSTOM_REPO")
[[ -n "$CUSTOM_OUT" ]] && CMD_ARGS+=(-o "$CUSTOM_OUT")

case "$SRC_MODE" in
    board) CMD_ARGS+=(--board "$BOARD_HOST") ;;
    img)   CMD_ARGS+=(--board-img "$BOARD_IMG") ;;
    git)   CMD_ARGS+=(--from-git) ;;
esac

[[ $DO_UBOOT -eq 1 ]] && CMD_ARGS+=(--build-uboot)
[[ $DO_KERNEL -eq 1 ]] && CMD_ARGS+=(--build-kernel)
[[ $DO_SYNC_KO -eq 1 ]] && CMD_ARGS+=(--sync-ko)

if [[ "$SRC_MODE" != "git" ]]; then
    if [[ $DO_EXTRACT -eq 0 ]]; then
        CMD_ARGS+=(--no-extract)
    elif [[ $DO_COMMIT -eq 0 ]]; then
        CMD_ARGS+=(--no-commit)
    elif [[ $DO_PUSH -eq 1 ]]; then
        CMD_ARGS+=(--auto-push)
    fi
fi
[[ -n "$GIT_AUTHOR_NAME_SET" ]] && CMD_ARGS+=(--git-author-name "$GIT_AUTHOR_NAME_SET")
[[ -n "$GIT_AUTHOR_EMAIL_SET" ]] && CMD_ARGS+=(--git-author-email "$GIT_AUTHOR_EMAIL_SET")

CMD_ARGS+=(--nm-policy "$NM_POLICY_CHOICE" --trash-policy "$TRASH_POLICY_CHOICE")

if [[ -n "$SDK_DIR" && $DO_FULL_IMG -eq 0 ]]; then
    CMD_ARGS+=(--skip-firmware --skip-updateimg)
fi
[[ $DO_BACKUP -eq 1 ]] && CMD_ARGS+=(--backup-existing)
if [[ $DO_FULL_IMG -eq 1 ]]; then
    if [[ $DO_ARCHIVE -eq 1 ]]; then
        CMD_ARGS+=(--archive)
        [[ $DO_ARCHIVE_ROOTFS -eq 1 ]] && CMD_ARGS+=(--archive-rootfs)
    else
        CMD_ARGS+=(--no-archive)
    fi
fi
CMD_ARGS+=(--msg-file "$MSG_TMP")

FINAL_KBR="$(rk_detect_git_branch "${SDK_KERNEL_GIT_DIR:-}")"
FINAL_RBR="$(rk_detect_git_branch "${ROOTFS_REPO:-}")"

ui_step 5 5 "执行前总览确认"
ui_card_begin "本次构建执行清单"
ui_kv "执行模式:" "$([[ $DRY_RUN -eq 1 ]] && echo "${C_BYELLOW}DRY-RUN 演练（零写入）${C_RESET}" || echo "${C_BGREEN}正式构建${C_RESET}")"
ui_kv "SDK Profile:" "${C_BOLD}${PROFILE_NAME}${C_RESET} (${SDK_DIR:-无 SDK 独立模式})"
[[ -n "$FINAL_KBR" ]] && ui_kv "Kernel 分支:" "${C_BOLD}${FINAL_KBR}${C_RESET}"
ui_kv "Git 数据仓:" "${ROOTFS_REPO:-未配置}$([[ -n "$FINAL_RBR" ]] && echo " (分支: ${FINAL_RBR})")"
ui_kv "Git 提交人:" "${GIT_AUTHOR_DISPLAY}"
case "$SRC_MODE" in
    board) ui_kv "输入来源:" "直连开发板 ${C_BOLD}${BOARD_HOST}${C_RESET}" ;;
    img)   ui_kv "输入来源:" "本地镜像 ${BOARD_IMG}" ;;
    git)   ui_kv "输入来源:" "Git 数据仓当前分支" ;;
esac
ui_kv "编译与同步:" "uboot=${DO_UBOOT}, kernel=${DO_KERNEL}, sync-ko=${DO_SYNC_KO}"
ui_kv "Git 差异:" "extract=${DO_EXTRACT}, commit=${DO_COMMIT}, push=${DO_PUSH}"
ui_kv "敏感残留:" "NetworkManager=${NM_POLICY_CHOICE}, Trash=${TRASH_POLICY_CHOICE}"
ui_kv "全量包归档:" "full_img=${DO_FULL_IMG}, backup=${DO_BACKUP}, archive_update=${DO_ARCHIVE}, archive_rootfs=${DO_ARCHIVE_ROOTFS}"
ui_kv "版本说明:" ""
while IFS= read -r mline; do
    printf '%s│%s    %s▸%s %s\n' "$C_CYAN" "$C_RESET" "$C_GREEN" "$C_RESET" "$mline"
done <<< "$COMMIT_MSG"
ui_card_end

if ! ask_yn "确认开始执行以上构建任务？" "N"; then
    ui_warn "已取消，未做任何改动。"
    exit 0
fi

export RK_SSH_EXTERNAL_CTL="${RK_SSH_CTL_PATH:-}"
bash "${SCRIPT_DIR}/release_build.sh" "${CMD_ARGS[@]}"
