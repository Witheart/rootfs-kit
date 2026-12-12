#!/bin/bash
# Kernel flock-based concurrency lock library for rootfs-kit.
# Uses a dedicated Python PR_SET_PDEATHSIG(SIGKILL) lock holder so:
#   1) Child processes (e.g. ssh ControlPersist, rsync, SDK build.sh) NEVER inherit lock FDs.
#   2) Even if the parent shell crashes or is killed with kill -9, the kernel immediately
#      kills the lock holder and releases the flock with zero stale locks.

LOCK_DIR="${LOCK_DIR:-/tmp/rootfs_kit_locks}"

declare -a RK_HELD_LOCK_PIDS=()
declare -a RK_HELD_LOCK_FILES=()

rk_ensure_lock_dir() {
    if [[ ! -d "$LOCK_DIR" ]]; then
        mkdir -p "$LOCK_DIR" 2>/dev/null || true
        chmod 1777 "$LOCK_DIR" 2>/dev/null || true
    fi
}

rk_realpath() {
    local p="$1"
    if command -v realpath >/dev/null 2>&1; then
        realpath -m "$p"
    elif command -v readlink >/dev/null 2>&1; then
        readlink -f "$p" 2>/dev/null || echo "$p"
    else
        echo "$p"
    fi
}

rk_path_hash() {
    local norm
    norm="$(rk_realpath "$1")"
    printf '%s' "$norm" | sha256sum | awk '{print substr($1, 1, 16)}'
}

rk_board_ip() {
    local host="$1"
    host="${host#*@}"
    if [[ "$host" == \[*\]* ]]; then
        host="${host#\[}"
        host="${host%%\]*}"
    else
        host="${host%%:*}"
    fi
    printf '%s' "$host" | tr -c 'A-Za-z0-9._-' '_'
}

rk_lock_path() {
    local kind="$1"
    local target="$2"
    rk_ensure_lock_dir
    case "$kind" in
        sdk)
            echo "${LOCK_DIR}/sdk_$(rk_path_hash "$target").lock"
            ;;
        repo)
            echo "${LOCK_DIR}/repo_$(rk_path_hash "$target").lock"
            ;;
        board)
            echo "${LOCK_DIR}/board_$(rk_board_ip "$target").lock"
            ;;
        *)
            echo "错误: 未知锁类型: $kind" >&2
            return 1
            ;;
    esac
}

rk_write_lock_meta() {
    local lock_file="$1"
    local stage="${2:-init}"
    local owner_user="${SDK_USER:-${SUDO_USER:-$(id -un)}}"
    local started="${RK_LOCK_STARTED_AT:-$(date --iso-8601=seconds)}"
    RK_LOCK_STARTED_AT="$started"
    {
        printf 'PID=%s\n' "$$"
        printf 'USER=%s\n' "$owner_user"
        printf 'PROFILE=%s\n' "${PROFILE_NAME:-unknown}"
        printf 'PROFILE_KEY=%s\n' "${PROFILE_ARCHIVE_KEY:-${PROFILE_NAME:-unknown}}"
        printf 'SDK_DIR=%s\n' "${SDK_DIR:-}"
        printf 'REPO_DIR=%s\n' "${REPO_DIR:-}"
        printf 'BOARD_HOST=%s\n' "${BOARD_HOST:-}"
        printf 'STARTED_AT=%s\n' "$started"
        printf 'STAGE=%s\n' "$stage"
    } > "$lock_file" 2>/dev/null || true
    chmod 0644 "$lock_file" 2>/dev/null || true
}

rk_format_lock_holder() {
    local lock_file="$1"
    if [[ ! -r "$lock_file" ]]; then
        echo "未知占用者 (无法读取 $lock_file)"
        return 0
    fi
    local pid="" user="" profile="" board="" started="" stage=""
    while IFS='=' read -r k v; do
        case "$k" in
            PID) pid="$v" ;;
            USER) user="$v" ;;
            PROFILE) profile="$v" ;;
            BOARD_HOST) board="$v" ;;
            STARTED_AT) started="$v" ;;
            STAGE) stage="$v" ;;
        esac
    done < "$lock_file"
    local summary="PID=${pid:-?}, 用户=${user:-?}, Profile=${profile:-?}"
    [[ -n "$board" ]] && summary+=", 板子=${board}"
    [[ -n "$stage" ]] && summary+=", 阶段=${stage}"
    [[ -n "$started" ]] && summary+=", 开始于=${started}"
    echo "$summary"
}

# Probe lock state without modifying it.
# Returns 0 if BUSY (and prints holder summary); returns 1 if FREE.
rk_probe_lock() {
    local kind="$1"
    local target="$2"
    [[ -n "$target" ]] || return 1
    local lock_file
    lock_file="$(rk_lock_path "$kind" "$target")" || return 1
    [[ -e "$lock_file" ]] || return 1

    local pfd
    if ! exec {pfd}<"$lock_file" 2>/dev/null; then
        echo "锁文件不可读: $lock_file"
        return 0
    fi
    if flock -n "$pfd" 2>/dev/null; then
        flock -u "$pfd" 2>/dev/null || true
        exec {pfd}>&- 2>/dev/null || true
        return 1
    else
        exec {pfd}>&- 2>/dev/null || true
        rk_format_lock_holder "$lock_file"
        return 0
    fi
}

# Acquire a non-blocking exclusive kernel flock held by an isolated PR_SET_PDEATHSIG child.
# Fails immediately with holder details if already locked.
rk_acquire_lock() {
    local kind="$1"
    local target="$2"
    local label="${3:-$target}"
    local stage="${4:-starting}"
    [[ -n "$target" ]] || return 0

    local lock_file
    lock_file="$(rk_lock_path "$kind" "$target")" || return 1

    local status_file
    status_file="$(mktemp "${LOCK_DIR}/.status.XXXXXX")"

    local parent_pid="${BASHPID:-$$}"
    local py_code='
import ctypes, fcntl, os, signal, sys, time
lock_file, status_file, expected_ppid_s = sys.argv[1], sys.argv[2], sys.argv[3]
expected_ppid = int(expected_ppid_s)
try:
    libc = ctypes.CDLL("libc.so.6")
    libc.prctl(1, signal.SIGKILL, 0, 0, 0)
except Exception:
    pass
if os.getppid() != expected_ppid:
    sys.exit(1)
os.umask(0o022)
fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o644)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    with open(status_file, "w", encoding="utf-8") as sf:
        sf.write("BUSY\n")
    os.close(fd)
    sys.exit(2)
except Exception as exc:
    with open(status_file, "w", encoding="utf-8") as sf:
        sf.write(f"ERR:{exc}\n")
    os.close(fd)
    sys.exit(3)
try:
    os.chmod(lock_file, 0o644)
except Exception:
    pass
with open(status_file, "w", encoding="utf-8") as sf:
    sf.write("OK\n")
def _handle_term(signum, frame):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    except Exception:
        pass
    sys.exit(0)
signal.signal(signal.SIGTERM, _handle_term)
signal.signal(signal.SIGINT, _handle_term)
while True:
    if os.getppid() != expected_ppid:
        sys.exit(0)
    time.sleep(1)
'
    python3 -c "$py_code" "$lock_file" "$status_file" "$parent_pid" </dev/null >/dev/null 2>&1 &
    local holder_pid=$!

    local st=""
    local i
    for i in $(seq 1 100); do
        if [[ -s "$status_file" ]]; then
            st="$(head -n 1 "$status_file" 2>/dev/null || true)"
            break
        fi
        if ! kill -0 "$holder_pid" 2>/dev/null; then
            break
        fi
        sleep 0.02
    done
    rm -f "$status_file"

    if [[ "$st" != "OK" ]]; then
        wait "$holder_pid" 2>/dev/null || true
        if [[ "$st" == "BUSY" ]]; then
            local holder
            holder="$(rk_format_lock_holder "$lock_file")"
            echo "错误: [${kind}] 资源已被并发任务占用，禁止同时执行！" >&2
            echo "  冲突目标: ${label}" >&2
            echo "  占用详情: ${holder}" >&2
            echo "  锁文件:   ${lock_file}" >&2
        else
            echo "错误: [${kind}] 获取锁失败 (${st:-unknown}): ${lock_file}" >&2
        fi
        return 1
    fi

    RK_HELD_LOCK_PIDS+=("$holder_pid")
    RK_HELD_LOCK_FILES+=("$lock_file")
    rk_write_lock_meta "$lock_file" "$stage"
    return 0
}

rk_update_lock_stage() {
    local stage="$1"
    local lf
    for lf in "${RK_HELD_LOCK_FILES[@]+"${RK_HELD_LOCK_FILES[@]}"}"; do
        [[ -n "$lf" ]] && rk_write_lock_meta "$lf" "$stage"
    done
    if [[ "${ROOTFS_KIT_WEB_EVENTS:-0}" == "1" ]]; then
        printf '\n@@RK_EVENT@@{"type":"stage","stage":"%s"}\n' "$stage"
    fi
}

rk_release_all_locks() {
    local pid
    for pid in "${RK_HELD_LOCK_PIDS[@]+"${RK_HELD_LOCK_PIDS[@]}"}"; do
        [[ -n "$pid" ]] || continue
        kill -TERM "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    done
    RK_HELD_LOCK_PIDS=()
    RK_HELD_LOCK_FILES=()
}
