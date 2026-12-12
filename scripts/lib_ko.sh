#!/bin/bash
# Branch-aware kernel module (.ko) mapping & expansion library for rootfs-kit.
#
# Resolution priority (highest to lowest):
#   1) Per-branch file inside Git data repo: ${REPO_DIR}/ko_sync.conf
#      - Supports either bash array `KO_SYNC_MAP=(...)` or plain `<src>:<dst>` lines (`#` comments ignored).
#      - Putting `NONE` on a line explicitly disables KO sync for that branch.
#   2) Profile `KO_SYNC_BRANCH_MAP` entries: "<branch_pattern> => <src>:<dst | NONE>"
#      - Prefix `kernel:<glob>` matches SDK kernel Git branch.
#      - Prefix `repo:<glob>`   matches rootfs Git data repo branch.
#      - Unprefixed `<glob>`    matches SDK kernel branch (or repo branch if no kernel Git).
#   3) Profile fallback `KO_SYNC_MAP` array (default when no branch rule matched).

declare -a RK_ACTIVE_KO_MAP=()
RK_KO_RULE_SOURCE=""
RK_KO_KERNEL_BRANCH=""
RK_KO_REPO_BRANCH=""

_rk_trim() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    s="${s%"${s##*[![:space:]]}"}"
    printf '%s' "$s"
}

rk_detect_git_branch() {
    local dir="$1"
    if [[ -n "$dir" ]] && git -c safe.directory='*' -C "$dir" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        git -c safe.directory='*' -C "$dir" rev-parse --abbrev-ref HEAD 2>/dev/null || echo ""
    else
        echo ""
    fi
}

# Populate RK_ACTIVE_KO_MAP and RK_KO_RULE_SOURCE based on current Git branches.
rk_select_ko_rules() {
    local repo_dir="${1:-${REPO_DIR:-${ROOTFS_REPO:-}}}"
    local kgit_dir="${2:-${SDK_KERNEL_GIT_DIR:-}}"
    if [[ -z "$kgit_dir" && -n "${SDK_DIR:-}" ]]; then
        kgit_dir="${SDK_DIR}/kernel"
    fi

    RK_ACTIVE_KO_MAP=()
    RK_KO_RULE_SOURCE="未配置"
    RK_KO_KERNEL_BRANCH="$(rk_detect_git_branch "$kgit_dir")"
    RK_KO_REPO_BRANCH="$(rk_detect_git_branch "$repo_dir")"

    # Priority 1: Per-branch ${repo_dir}/ko_sync.conf (travels with Git data repo branches)
    if [[ -n "$repo_dir" && -f "${repo_dir}/ko_sync.conf" ]]; then
        local conf_file="${repo_dir}/ko_sync.conf"
        if grep -qE '^[[:space:]]*KO_SYNC_MAP[[:space:]]*=' "$conf_file" 2>/dev/null; then
            local -a loaded_map=()
            while IFS= read -r item; do
                [[ -n "$item" ]] && loaded_map+=("$item")
            done < <(
                bash -c '
                    KO_SYNC_MAP=()
                    source "$1" >/dev/null 2>&1
                    for x in "${KO_SYNC_MAP[@]+"${KO_SYNC_MAP[@]}"}"; do
                        printf "%s\n" "$x"
                    done
                ' _ "$conf_file"
            )
            RK_ACTIVE_KO_MAP=("${loaded_map[@]+"${loaded_map[@]}"}")
        else
            local raw_line line has_none=0
            while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
                raw_line="${raw_line%$'\r'}"
                line="$(_rk_trim "${raw_line%%#*}")"
                [[ -n "$line" ]] || continue
                if [[ "${line^^}" == "NONE" ]]; then
                    has_none=1
                    RK_ACTIVE_KO_MAP=()
                    break
                fi
                RK_ACTIVE_KO_MAP+=("$line")
            done < "$conf_file"
            if [[ $has_none -eq 1 ]]; then
                RK_KO_RULE_SOURCE="数据仓分支配置 ${conf_file} (repo=${RK_KO_REPO_BRANCH:-unknown}, 显式 NONE 跳过)"
                return 0
            fi
        fi
        RK_KO_RULE_SOURCE="数据仓分支配置 ${conf_file} (repo=${RK_KO_REPO_BRANCH:-unknown})"
        return 0
    fi

    # Priority 2: Profile KO_SYNC_BRANCH_MAP ("<pattern> => <mapping|NONE>")
    if declare -p KO_SYNC_BRANCH_MAP >/dev/null 2>&1 && [[ ${#KO_SYNC_BRANCH_MAP[@]} -gt 0 ]]; then
        local entry lhs rhs scope pat target_branch matched_any=0 explicit_none=0
        local -a matched_rules=()
        local -a matched_tags=()
        for entry in "${KO_SYNC_BRANCH_MAP[@]}"; do
            [[ "$entry" == *"=>"* ]] || continue
            lhs="$(_rk_trim "${entry%%=>*}")"
            rhs="$(_rk_trim "${entry#*=>}")"
            [[ -n "$lhs" && -n "$rhs" ]] || continue

            scope="auto"
            pat="$lhs"
            if [[ "$lhs" == kernel:* ]]; then
                scope="kernel"
                pat="${lhs#kernel:}"
            elif [[ "$lhs" == repo:* ]]; then
                scope="repo"
                pat="${lhs#repo:}"
            fi

            target_branch=""
            case "$scope" in
                kernel) target_branch="$RK_KO_KERNEL_BRANCH" ;;
                repo)   target_branch="$RK_KO_REPO_BRANCH" ;;
                auto)
                    if [[ -n "$RK_KO_KERNEL_BRANCH" ]]; then
                        target_branch="$RK_KO_KERNEL_BRANCH"
                        scope="kernel"
                    else
                        target_branch="$RK_KO_REPO_BRANCH"
                        scope="repo"
                    fi
                    ;;
            esac

            [[ -n "$target_branch" ]] || continue
            # shellcheck disable=SC2053
            if [[ "$target_branch" == $pat ]]; then
                matched_any=1
                matched_tags+=("${scope}:${target_branch}")
                if [[ "${rhs^^}" == "NONE" ]]; then
                    explicit_none=1
                else
                    matched_rules+=("$rhs")
                fi
            fi
        done

        if [[ $matched_any -eq 1 ]]; then
            local tag_label="${matched_tags[0]}"
            if [[ $explicit_none -eq 1 && ${#matched_rules[@]} -eq 0 ]]; then
                RK_ACTIVE_KO_MAP=()
                RK_KO_RULE_SOURCE="Profile KO_SYNC_BRANCH_MAP (命中 ${tag_label}, 显式 NONE 跳过)"
            else
                RK_ACTIVE_KO_MAP=("${matched_rules[@]+"${matched_rules[@]}"}")
                RK_KO_RULE_SOURCE="Profile KO_SYNC_BRANCH_MAP (命中 ${tag_label})"
            fi
            return 0
        fi
    fi

    # Priority 3: Profile default KO_SYNC_MAP fallback
    if declare -p KO_SYNC_MAP >/dev/null 2>&1 && [[ ${#KO_SYNC_MAP[@]} -gt 0 ]]; then
        RK_ACTIVE_KO_MAP=("${KO_SYNC_MAP[@]}")
        RK_KO_RULE_SOURCE="Profile 默认 KO_SYNC_MAP (未命中特定分支规则，使用默认回退)"
    else
        RK_ACTIVE_KO_MAP=()
        RK_KO_RULE_SOURCE="未配置 (0 条规则)"
    fi
}

# Expand active KO rules (single file, dir source, glob/**, dir dest /, {KVER}).
# Outputs TSV lines: "<OK|MISS>\t<src_full>\t<dst_abs>\t<orig_spec>"
rk_resolve_ko_entries() {
    local kver="${1:-unknown}"
    local mapping src_spec dst_tpl src_full dst_abs f
    local old_globstar old_nullglob
    old_globstar="$(shopt -p globstar 2>/dev/null || true)"
    old_nullglob="$(shopt -p nullglob 2>/dev/null || true)"
    shopt -s globstar nullglob

    for mapping in "${RK_ACTIVE_KO_MAP[@]+"${RK_ACTIVE_KO_MAP[@]}"}"; do
        [[ -n "$mapping" ]] || continue
        src_spec="${mapping%%:*}"
        dst_tpl="${mapping#*:}"
        dst_tpl="${dst_tpl//\{KVER\}/$kver}"

        if [[ "$src_spec" = /* ]]; then
            src_full="$src_spec"
        elif [[ -n "${SDK_DIR:-}" ]]; then
            src_full="${SDK_DIR}/${src_spec}"
        else
            src_full="${PWD}/${src_spec}"
        fi

        local -a matched=()
        if [[ "$src_full" == *[\*\?\[]* ]]; then
            local -a raw_matches=()
            # shellcheck disable=SC2206
            raw_matches=( $src_full )
            for f in "${raw_matches[@]+"${raw_matches[@]}"}"; do
                [[ -f "$f" ]] && matched+=("$f")
            done
        elif [[ -d "$src_full" ]]; then
            while IFS= read -r f; do
                [[ -f "$f" ]] && matched+=("$f")
            done < <(find "$src_full" -type f -name '*.ko' 2>/dev/null | sort)
        elif [[ -f "$src_full" ]]; then
            matched+=("$src_full")
        fi

        if [[ ${#matched[@]} -eq 0 ]]; then
            printf 'MISS\t%s\t%s\t%s\n' "$src_full" "$dst_tpl" "$src_spec"
            continue
        fi

        for f in "${matched[@]}"; do
            if [[ "$dst_tpl" == */ || ${#matched[@]} -gt 1 ]]; then
                dst_abs="${dst_tpl%/}/$(basename "$f")"
            else
                dst_abs="$dst_tpl"
            fi
            printf 'OK\t%s\t%s\t%s\n' "$f" "$dst_abs" "$src_spec"
        done
    done

    eval "$old_globstar" 2>/dev/null || true
    eval "$old_nullglob" 2>/dev/null || true
}
