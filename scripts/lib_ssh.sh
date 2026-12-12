#!/bin/bash
# SSH authentication (key-first + interactive/file sshpass fallback) and
# ControlMaster single-connection reuse helper for rootfs-kit.

RK_SSH_TARGET=""
RK_SSH_PORT=""
RK_SSH_CTL_PATH=""
RK_SSH_PASS_TMP=""
RK_SSH_OWNS_CTL=0
declare -a RK_SSH_COMMON_OPTS=()

# Parse board host spec: [user@]host[:port]
# Defaults user to "root" when omitted.
rk_ssh_parse_host() {
    local raw="$1"
    local user="" host_port="" host="" port=""

    if [[ "$raw" == *"@"* ]]; then
        user="${raw%%@*}"
        host_port="${raw#*@}"
    else
        user="root"
        host_port="$raw"
    fi

    if [[ "$host_port" == \[*\]* ]]; then
        host="${host_port#\[}"
        host="${host%%\]*}"
        local rest="${host_port#*\]}"
        if [[ "$rest" == :* ]]; then
            port="${rest#:}"
        fi
    elif [[ "$host_port" == *":"* ]]; then
        host="${host_port%%:*}"
        port="${host_port##*:}"
    else
        host="$host_port"
    fi

    RK_SSH_TARGET="${user}@${host}"
    RK_SSH_PORT="$port"
}

rk_ssh_build_common_opts() {
    local extra_opts_str="${1:-}"
    RK_SSH_COMMON_OPTS=(
        -o ConnectTimeout=5
        -o StrictHostKeyChecking=accept-new
        -o ServerAliveInterval=15
        -o ServerAliveCountMax=3
    )
    if [[ -n "$RK_SSH_PORT" ]]; then
        RK_SSH_COMMON_OPTS+=(-p "$RK_SSH_PORT")
    fi
    # When running as root under systemd (HOME=/root), inherit build user's ~/.ssh keys & known_hosts
    local has_identity=0 has_known=0
    if [[ "$extra_opts_str" == *"-i "* || "$extra_opts_str" == *"IdentityFile="* ]]; then
        has_identity=1
    fi
    if [[ "$extra_opts_str" == *"UserKnownHostsFile="* ]]; then
        has_known=1
    fi
    if [[ $EUID -eq 0 ]]; then
        local key_user="${SDK_USER:-${SUDO_USER:-}}"
        if [[ -n "$key_user" && "$key_user" != "root" ]]; then
            local key_home
            key_home="$(getent passwd "$key_user" 2>/dev/null | cut -d: -f6 || true)"
            if [[ -n "$key_home" && -d "${key_home}/.ssh" ]]; then
                if [[ $has_identity -eq 0 ]]; then
                    local kf
                    for kf in "${key_home}/.ssh/id_ed25519" "${key_home}/.ssh/id_rsa" "${key_home}/.ssh/id_ecdsa"; do
                        [[ -f "$kf" ]] && RK_SSH_COMMON_OPTS+=(-i "$kf")
                    done
                fi
                if [[ $has_known -eq 0 && -f "${key_home}/.ssh/known_hosts" ]]; then
                    RK_SSH_COMMON_OPTS+=(-o "UserKnownHostsFile=${key_home}/.ssh/known_hosts")
                fi
            fi
        fi
    fi
    if [[ -n "$extra_opts_str" ]]; then
        local tok
        # shellcheck disable=SC2206
        local extra_arr=( $extra_opts_str )
        for tok in "${extra_arr[@]+"${extra_arr[@]}"}"; do
            # Skip BatchMode here so password auth fallback can work cleanly
            [[ "$tok" == "BatchMode=yes" || "$tok" == "BatchMode=no" ]] && continue
            [[ "$tok" == "-o" ]] && continue
            if [[ "$tok" == *=* ]]; then
                RK_SSH_COMMON_OPTS+=(-o "$tok")
            else
                RK_SSH_COMMON_OPTS+=("$tok")
            fi
        done
    fi
}

# Open (or adopt external) ControlMaster SSH connection.
# Args:
#   $1: board_spec ([user@]ip[:port])
#   $2: work_dir (short directory path to hold ssh.ctl and transient 0600 ssh.pass)
#   $3: extra_ssh_opts (optional string from BOARD_SSH_OPTS)
#   $4: allow_prompt (1=prompt hidden password when TTY, 0=non-interactive)
#   $5: external_pass_file (optional path to 0600 password file)
rk_ssh_open() {
    local board_spec="$1"
    local work_dir="$2"
    local extra_opts="${3:-}"
    local allow_prompt="${4:-1}"
    local ext_pass_file="${5:-}"

    rk_ssh_parse_host "$board_spec"
    rk_ssh_build_common_opts "$extra_opts"

    # Reuse an already-open external ControlMaster socket (e.g. opened by release_wizard.sh)
    if [[ -n "${RK_SSH_EXTERNAL_CTL:-}" && -S "${RK_SSH_EXTERNAL_CTL}" ]]; then
        if ssh -n -O check -o ControlPath="${RK_SSH_EXTERNAL_CTL}" "$RK_SSH_TARGET" >/dev/null 2>&1; then
            RK_SSH_CTL_PATH="${RK_SSH_EXTERNAL_CTL}"
            RK_SSH_OWNS_CTL=0
            return 0
        fi
    fi

    mkdir -p "$work_dir"
    RK_SSH_CTL_PATH="${work_dir}/ssh.ctl"
    rm -f "$RK_SSH_CTL_PATH"
    RK_SSH_OWNS_CTL=1

    local -a master_opts=(
        "${RK_SSH_COMMON_OPTS[@]}"
        -o ControlMaster=yes
        -o ControlPersist=10m
        -o ControlPath="$RK_SSH_CTL_PATH"
    )

    # 1) Try passwordless key authentication first
    if ssh -n -o BatchMode=yes "${master_opts[@]}" "$RK_SSH_TARGET" "true" >/dev/null 2>&1; then
        return 0
    fi

    # 2) Fallback to password authentication via sshpass -f (never exposes password in ps)
    local pass_file=""
    local cleanup_pass=0
    if [[ -n "$ext_pass_file" ]]; then
        [[ -r "$ext_pass_file" ]] || { echo "错误: 密码文件不可读: $ext_pass_file" >&2; return 1; }
        pass_file="$ext_pass_file"
    elif [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
        echo "错误: 无法免密连接开发板 ${RK_SSH_TARGET}，且 Web 端未提供 SSH 密码（已禁用阻塞式终端密码输入）。" >&2
        echo "  请在网页向导中填写“SSH 密码”，或先将构建机公钥配置到开发板 ~/.ssh/authorized_keys 后重试。" >&2
        return 1
    elif [[ "$allow_prompt" == "1" && -t 0 ]]; then
        local pw=""
        read -r -s -p "免密登录未生效，请输入开发板 ${RK_SSH_TARGET} 的 SSH 密码: " pw
        echo ""
        if [[ -z "$pw" ]]; then
            echo "错误: 未输入密码，已取消连接。" >&2
            return 1
        fi
        pass_file="${work_dir}/ssh.pass"
        RK_SSH_PASS_TMP="$pass_file"
        ( umask 077; printf '%s\n' "$pw" > "$pass_file" )
        pw=""
        cleanup_pass=1
    else
        echo "错误: 无法免密连接开发板 ${RK_SSH_TARGET}，且当前为非交互模式未提供密码。" >&2
        echo "请在交互终端运行，或先配置 ssh-copy-id，或通过 --board-pass-file 指定 0600 密码文件。" >&2
        return 1
    fi

    if ! command -v sshpass >/dev/null 2>&1; then
        [[ $cleanup_pass -eq 1 ]] && rm -f "$pass_file"
        echo "错误: 密码登录需要安装 sshpass (sudo apt install sshpass)。" >&2
        return 1
    fi

    local rc=0
    sshpass -f "$pass_file" ssh -n \
        -o PubkeyAuthentication=no \
        -o PreferredAuthentications=password,keyboard-interactive \
        "${master_opts[@]}" \
        "$RK_SSH_TARGET" "true" || rc=$?

    # Destroy transient password file immediately once ControlMaster socket is established
    if [[ $cleanup_pass -eq 1 ]]; then
        rm -f "$pass_file"
        RK_SSH_PASS_TMP=""
    fi

    if [[ $rc -ne 0 ]]; then
        rm -f "$RK_SSH_CTL_PATH"
        echo "错误: 密码认证连接开发板 ${RK_SSH_TARGET} 失败 (exit=${rc})。" >&2
        return "$rc"
    fi
    return 0
}

rk_ssh_exec() {
    local remote_cmd="$1"
    ssh -n \
        "${RK_SSH_COMMON_OPTS[@]}" \
        -o BatchMode=yes \
        -o ControlMaster=no \
        -o ControlPath="$RK_SSH_CTL_PATH" \
        "$RK_SSH_TARGET" "$remote_cmd"
}

rk_ssh_rsync_rsh() {
    local rsh="ssh"
    local opt
    for opt in "${RK_SSH_COMMON_OPTS[@]}"; do
        rsh+=" $(printf '%q' "$opt")"
    done
    rsh+=" -o BatchMode=yes -o ControlMaster=no -o ControlPath=$(printf '%q' "$RK_SSH_CTL_PATH")"
    printf '%s' "$rsh"
}

rk_ssh_close() {
    if [[ -n "${RK_SSH_PASS_TMP:-}" && -f "$RK_SSH_PASS_TMP" ]]; then
        rm -f "$RK_SSH_PASS_TMP"
        RK_SSH_PASS_TMP=""
    fi
    if [[ ${RK_SSH_OWNS_CTL:-0} -eq 1 && -n "${RK_SSH_CTL_PATH:-}" ]]; then
        ssh -O exit -o ControlPath="$RK_SSH_CTL_PATH" "$RK_SSH_TARGET" >/dev/null 2>&1 || true
        rm -f "$RK_SSH_CTL_PATH"
        RK_SSH_OWNS_CTL=0
    fi
}
