#!/bin/bash
# Colorful Unicode box-drawing CLI/TUI helper library for rootfs-kit.
# Automatically degrades to clean plain text when stdout is not a TTY or NO_COLOR is set.

UI_USE_COLOR=0
if [[ "${UI_FORCE_COLOR:-0}" == "1" ]]; then
    UI_USE_COLOR=1
elif [[ -t 1 && -z "${NO_COLOR:-}" && "${TERM:-dumb}" != "dumb" ]]; then
    UI_USE_COLOR=1
fi

if [[ $UI_USE_COLOR -eq 1 ]]; then
    C_RESET=$'\033[0m'
    C_BOLD=$'\033[1m'
    C_DIM=$'\033[2m'
    C_RED=$'\033[31m'
    C_GREEN=$'\033[32m'
    C_YELLOW=$'\033[33m'
    C_BLUE=$'\033[34m'
    C_MAGENTA=$'\033[35m'
    C_CYAN=$'\033[36m'
    C_WHITE=$'\033[97m'
    C_BRED=$'\033[1;31m'
    C_BGREEN=$'\033[1;32m'
    C_BYELLOW=$'\033[1;33m'
    C_BBLUE=$'\033[1;34m'
    C_BCYAN=$'\033[1;36m'
else
    C_RESET=""
    C_BOLD=""
    C_DIM=""
    C_RED=""
    C_GREEN=""
    C_YELLOW=""
    C_BLUE=""
    C_MAGENTA=""
    C_CYAN=""
    C_WHITE=""
    C_BRED=""
    C_BGREEN=""
    C_BYELLOW=""
    C_BBLUE=""
    C_BCYAN=""
fi

ui_hr() {
    printf '%s────────────────────────────────────────────────────────────────────%s\n' "$C_DIM" "$C_RESET"
}

ui_banner() {
    local title="$1"
    local subtitle="${2:-}"
    printf '\n%s╭──────────────────────────────────────────────────────────────────╮%s\n' "$C_BCYAN" "$C_RESET"
    printf '%s│%s  %s%s%s\n' "$C_BCYAN" "$C_RESET" "$C_BOLD$C_WHITE" "$title" "$C_RESET"
    if [[ -n "$subtitle" ]]; then
        printf '%s│%s  %s%s%s\n' "$C_BCYAN" "$C_RESET" "$C_DIM" "$subtitle" "$C_RESET"
    fi
    printf '%s╰──────────────────────────────────────────────────────────────────╯%s\n' "$C_BCYAN" "$C_RESET"
}

ui_step() {
    local cur="$1"
    local total="$2"
    local title="$3"
    local bar="" i
    for ((i = 1; i <= total; i++)); do
        if (( i <= cur )); then
            bar+="■ "
        else
            bar+="□ "
        fi
    done
    bar="${bar% }"
    printf '\n%s┌─ [%s] Step %d/%d · %s%s\n' "$C_BCYAN" "$bar" "$cur" "$total" "$C_BOLD$C_WHITE$title$C_RESET" "$C_RESET"
}

ui_card_begin() {
    local title="$1"
    printf '\n%s╭── %s%s %s──────────────────────────────────────────%s\n' "$C_CYAN" "$C_BOLD$C_WHITE" "$title" "$C_CYAN" "$C_RESET"
}

ui_card_line() {
    printf '%s│%s %s\n' "$C_CYAN" "$C_RESET" "$1"
}

ui_kv() {
    local key="$1"
    local val="$2"
    printf '%s│%s  %s%-12s%s %s\n' "$C_CYAN" "$C_RESET" "$C_DIM" "$key" "$C_RESET" "$val"
}

ui_card_end() {
    printf '%s╰──────────────────────────────────────────────────────────────────%s\n' "$C_CYAN" "$C_RESET"
}

ui_ok() {
    printf '%s[✓]%s %s\n' "$C_BGREEN" "$C_RESET" "$1"
}

ui_info() {
    printf '%s[i]%s %s\n' "$C_BCYAN" "$C_RESET" "$1"
}

ui_warn() {
    printf '%s[!]%s %s%s%s\n' "$C_BYELLOW" "$C_RESET" "$C_YELLOW" "$1" "$C_RESET"
}

ui_err() {
    printf '%s[✗]%s %s%s%s\n' "$C_BRED" "$C_RESET" "$C_RED" "$1" "$C_RESET" >&2
}

ui_badge_free() {
    printf '%s[● 空闲]%s' "$C_BGREEN" "$C_RESET"
}

ui_badge_busy() {
    printf '%s[🔒 占用中: %s]%s' "$C_BRED" "$1" "$C_RESET"
}

ui_badge_warn() {
    printf '%s[⚠ %s]%s' "$C_BYELLOW" "$1" "$C_RESET"
}

ui_fmt_duration() {
    local secs="$1"
    if (( secs >= 3600 )); then
        printf '%dh%02dm%02ds' $((secs / 3600)) $(((secs % 3600) / 60)) $((secs % 60))
    elif (( secs >= 60 )); then
        printf '%dm%02ds' $((secs / 60)) $((secs % 60))
    else
        printf '%ds' "$secs"
    fi
}

# Print aligned per-stage timing summary table.
# Expects parallel arrays: RK_TIMING_LABELS and RK_TIMING_SECS, plus total seconds as $1.
ui_print_timing_table() {
    local total_secs="${1:-0}"
    local count="${#RK_TIMING_LABELS[@]}"
    ui_card_begin "阶段耗时统计"
    local i lbl sec
    for ((i = 0; i < count; i++)); do
        lbl="${RK_TIMING_LABELS[$i]}"
        sec="${RK_TIMING_SECS[$i]}"
        printf '%s│%s  %-28s %s%10s%s\n' "$C_CYAN" "$C_RESET" "$lbl" "$C_BOLD" "$(ui_fmt_duration "$sec")" "$C_RESET"
    done
    printf '%s│%s  %s────────────────────────────────────────%s\n' "$C_CYAN" "$C_RESET" "$C_DIM" "$C_RESET"
    printf '%s│%s  %s%-28s%s %s%10s%s\n' "$C_CYAN" "$C_RESET" "$C_BGREEN" "总计耗时" "$C_RESET" "$C_BGREEN" "$(ui_fmt_duration "$total_secs")" "$C_RESET"
    ui_card_end
}
