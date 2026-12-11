#!/usr/bin/env python3
"""Read-only inspection and guarded management helpers for rootfs-kit Web UI."""

import fcntl
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .auth import chown_to_invoker

LOCK_DIR = Path(os.environ.get("LOCK_DIR", "/tmp/rootfs_kit_locks"))


def _default_sdk_user() -> str:
    return os.environ.get("SUDO_USER") or os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name


def run_as_user(user: str, cmd: List[str], env_extra: Optional[Dict[str, str]] = None, cwd: Optional[str] = None, timeout: int = 30) -> subprocess.CompletedProcess:
    """Run a command as target non-root user when server runs as root."""
    cur_user = pwd.getpwuid(os.geteuid()).pw_name
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)

    if not user or cur_user == user or os.geteuid() != 0:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )

    parts = []
    if cwd:
        parts.append(f"cd {shlex.quote(cwd)}")
    prefix = ""
    if env_extra:
        prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env_extra.items()) + " "
    cmd_line = prefix + " ".join(shlex.quote(a) for a in cmd)
    parts.append(cmd_line)
    full_shell = " && ".join(parts)
    return subprocess.run(
        ["su", "-s", "/bin/bash", user, "-c", full_shell],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


def chown_to_user(path: Path, user: str) -> None:
    if os.geteuid() != 0 or not user or user == "root":
        return
    try:
        pw = pwd.getpwnam(user)
        os.chown(str(path), pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def safe_profile_id(filename: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", filename)


def parse_profile_file(profile_path: Path) -> Dict[str, Any]:
    """Parse a shell profile via isolated bash + python json export (read-only)."""
    helper_py = r'''
import json, os, sys
keys = [
    "PROFILE_NAME", "PROFILE_DESC", "CHIP_FAMILY",
    "SDK_DIR", "SDK_USER", "ROOTFS_REPO",
    "SDK_ROOTFS_OUT", "SDK_KERNEL_GIT_DIR", "SDK_UPDATE_IMG_PATH",
    "SDK_EXPECTED_KERNEL_BRANCH", "ROOTFS_EXPECTED_BRANCH",
    "SDK_PRE_BUILD_CMD", "SDK_BUILD_UBOOT_CMD", "SDK_BUILD_KERNEL_CMD",
    "SDK_BUILD_FIRMWARE_CMD", "SDK_BUILD_UPDATEIMG_CMD", "SDK_POST_UPDATEIMG_CMD",
    "WORK_BASE", "RELEASE_OUT_DIR",
    "ARCHIVE_UPDATE_IMG", "ARCHIVE_ROOTFS_IMG",
    "ARCHIVE_WARN_COUNT", "ARCHIVE_WARN_FREE_GB",
    "LFS_AUTO_THRESHOLD_MB", "DEFAULT_BOARD",
    "BOARD_SSH_OPTS", "BOARD_DEFAULT_ROOT", "BOARD_SANITIZE_MODE",
    "KO_SYNC_STRICT",
]
out = {k: os.environ.get("RK_P_" + k, "") for k in keys}
out["KO_SYNC_MAP"] = [x for x in os.environ.get("RK_P_KO_SYNC_MAP", "").split("\x1f") if x]
out["KO_SYNC_BRANCH_MAP"] = [x for x in os.environ.get("RK_P_KO_SYNC_BRANCH_MAP", "").split("\x1f") if x]
print(json.dumps(out, ensure_ascii=False))
'''
    bash_code = r'''
set -e
PROFILE_NAME="" PROFILE_DESC="" CHIP_FAMILY=""
SDK_DIR="" SDK_USER="" ROOTFS_REPO=""
SDK_ROOTFS_OUT="" SDK_KERNEL_GIT_DIR="" SDK_UPDATE_IMG_PATH=""
SDK_EXPECTED_KERNEL_BRANCH="" ROOTFS_EXPECTED_BRANCH=""
SDK_PRE_BUILD_CMD="" SDK_BUILD_UBOOT_CMD="" SDK_BUILD_KERNEL_CMD=""
SDK_BUILD_FIRMWARE_CMD="" SDK_BUILD_UPDATEIMG_CMD="" SDK_POST_UPDATEIMG_CMD=""
WORK_BASE="/tmp/rootfs_kit_work" RELEASE_OUT_DIR=""
ARCHIVE_UPDATE_IMG="1" ARCHIVE_ROOTFS_IMG="0"
ARCHIVE_WARN_COUNT="5" ARCHIVE_WARN_FREE_GB="50"
LFS_AUTO_THRESHOLD_MB="2" DEFAULT_BOARD=""
BOARD_SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new"
BOARD_DEFAULT_ROOT="/tmp/rootfs_kit_board_root" BOARD_SANITIZE_MODE="hw_export_rootfs"
KO_SYNC_STRICT="0"
declare -a KO_SYNC_MAP=()
declare -a KO_SYNC_BRANCH_MAP=()

# shellcheck disable=SC1090
source "$1" >/dev/null 2>&1

export RK_P_PROFILE_NAME="${PROFILE_NAME:-}"
export RK_P_PROFILE_DESC="${PROFILE_DESC:-}"
export RK_P_CHIP_FAMILY="${CHIP_FAMILY:-}"
export RK_P_SDK_DIR="${SDK_DIR:-}"
export RK_P_SDK_USER="${SDK_USER:-}"
export RK_P_ROOTFS_REPO="${ROOTFS_REPO:-}"
export RK_P_SDK_ROOTFS_OUT="${SDK_ROOTFS_OUT:-}"
export RK_P_SDK_KERNEL_GIT_DIR="${SDK_KERNEL_GIT_DIR:-}"
export RK_P_SDK_UPDATE_IMG_PATH="${SDK_UPDATE_IMG_PATH:-}"
export RK_P_SDK_EXPECTED_KERNEL_BRANCH="${SDK_EXPECTED_KERNEL_BRANCH:-}"
export RK_P_ROOTFS_EXPECTED_BRANCH="${ROOTFS_EXPECTED_BRANCH:-}"
export RK_P_SDK_PRE_BUILD_CMD="${SDK_PRE_BUILD_CMD:-}"
export RK_P_SDK_BUILD_UBOOT_CMD="${SDK_BUILD_UBOOT_CMD:-}"
export RK_P_SDK_BUILD_KERNEL_CMD="${SDK_BUILD_KERNEL_CMD:-}"
export RK_P_SDK_BUILD_FIRMWARE_CMD="${SDK_BUILD_FIRMWARE_CMD:-}"
export RK_P_SDK_BUILD_UPDATEIMG_CMD="${SDK_BUILD_UPDATEIMG_CMD:-}"
export RK_P_SDK_POST_UPDATEIMG_CMD="${SDK_POST_UPDATEIMG_CMD:-}"
export RK_P_WORK_BASE="${WORK_BASE:-/tmp/rootfs_kit_work}"
export RK_P_RELEASE_OUT_DIR="${RELEASE_OUT_DIR:-}"
export RK_P_ARCHIVE_UPDATE_IMG="${ARCHIVE_UPDATE_IMG:-1}"
export RK_P_ARCHIVE_ROOTFS_IMG="${ARCHIVE_ROOTFS_IMG:-0}"
export RK_P_ARCHIVE_WARN_COUNT="${ARCHIVE_WARN_COUNT:-5}"
export RK_P_ARCHIVE_WARN_FREE_GB="${ARCHIVE_WARN_FREE_GB:-50}"
export RK_P_LFS_AUTO_THRESHOLD_MB="${LFS_AUTO_THRESHOLD_MB:-2}"
export RK_P_DEFAULT_BOARD="${DEFAULT_BOARD:-}"
export RK_P_BOARD_SSH_OPTS="${BOARD_SSH_OPTS:-}"
export RK_P_BOARD_DEFAULT_ROOT="${BOARD_DEFAULT_ROOT:-}"
export RK_P_BOARD_SANITIZE_MODE="${BOARD_SANITIZE_MODE:-}"
export RK_P_KO_SYNC_STRICT="${KO_SYNC_STRICT:-0}"

IFS=$'\x1f'
export RK_P_KO_SYNC_MAP="${KO_SYNC_MAP[*]}"
export RK_P_KO_SYNC_BRANCH_MAP="${KO_SYNC_BRANCH_MAP[*]}"
unset IFS

python3 -c "$2"
'''
    proc = subprocess.run(
        ["bash", "-c", bash_code, "_", str(profile_path), helper_py],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"解析 Profile 失败 ({profile_path.name}): {proc.stderr.strip()}")
    data = json.loads(proc.stdout.strip() or "{}")

    file_id = profile_path.name
    profile_name = data.get("PROFILE_NAME") or profile_path.stem.replace(".local", "")
    sdk_dir = data.get("SDK_DIR", "")
    sdk_user = data.get("SDK_USER") or _default_sdk_user()
    kgit_dir = data.get("SDK_KERNEL_GIT_DIR") or (os.path.join(sdk_dir, "kernel") if sdk_dir else "")
    update_img = data.get("SDK_UPDATE_IMG_PATH") or (os.path.join(sdk_dir, "rockdev", "update.img") if sdk_dir else "")
    release_out = data.get("RELEASE_OUT_DIR") or str(profile_path.parent.parent / "out")

    data["id"] = file_id
    data["file_name"] = file_id
    data["file_path"] = str(profile_path)
    data["PROFILE_NAME"] = profile_name
    data["profile_safe"] = re.sub(r"[^A-Za-z0-9._-]", "_", profile_name)
    data["SDK_USER"] = sdk_user
    data["SDK_KERNEL_GIT_DIR"] = kgit_dir
    data["SDK_UPDATE_IMG_PATH"] = update_img
    data["RELEASE_OUT_DIR"] = release_out
    data["sdk_exists"] = bool(sdk_dir and os.path.isdir(sdk_dir))
    data["repo_exists"] = bool(data.get("ROOTFS_REPO") and os.path.isdir(data["ROOTFS_REPO"]))
    data["is_local"] = file_id.endswith(".local.conf")
    return data


def _read_lock_kv(lock_file: Path) -> Dict[str, str]:
    kv: Dict[str, str] = {}
    try:
        with open(lock_file, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip()
    except Exception:
        pass
    return kv


def is_lock_held(lock_file: Path) -> bool:
    if not lock_file.exists():
        return False
    fd = -1
    try:
        fd = os.open(str(lock_file), os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except Exception:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except Exception:
                pass


def list_active_locks() -> List[Dict[str, Any]]:
    """Probe all flock files in LOCK_DIR and return currently held ones."""
    results: List[Dict[str, Any]] = []
    if not LOCK_DIR.is_dir():
        return results
    for entry in sorted(LOCK_DIR.glob("*.lock")):
        if not is_lock_held(entry):
            continue
        name = entry.name
        kind = "unknown"
        if name.startswith("sdk_"):
            kind = "sdk"
        elif name.startswith("board_"):
            kind = "board"
        elif name.startswith("repo_"):
            kind = "repo"
        kv = _read_lock_kv(entry)
        target = ""
        if kind == "sdk":
            target = kv.get("SDK_DIR", "")
        elif kind == "board":
            target = kv.get("BOARD_HOST", "") or name[len("board_"):-len(".lock")]
        elif kind == "repo":
            target = kv.get("REPO_DIR", "")
        results.append({
            "kind": kind,
            "lock_file": str(entry),
            "target": target,
            "pid": kv.get("PID", ""),
            "user": kv.get("USER", ""),
            "profile": kv.get("PROFILE", ""),
            "sdk_dir": kv.get("SDK_DIR", ""),
            "repo_dir": kv.get("REPO_DIR", ""),
            "board_host": kv.get("BOARD_HOST", ""),
            "started_at": kv.get("STARTED_AT", ""),
            "stage": kv.get("STAGE", ""),
        })
    return results


def _path_lock_hash(path_str: str) -> str:
    import hashlib
    norm = os.path.realpath(path_str)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def probe_resource_lock(kind: str, target: str) -> Optional[Dict[str, Any]]:
    if not target:
        return None
    if kind == "sdk":
        lf = LOCK_DIR / f"sdk_{_path_lock_hash(target)}.lock"
    elif kind == "repo":
        lf = LOCK_DIR / f"repo_{_path_lock_hash(target)}.lock"
    elif kind == "board":
        host = target.split("@", 1)[-1].split(":", 1)[0]
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", host)
        lf = LOCK_DIR / f"board_{safe}.lock"
    else:
        return None
    if not is_lock_held(lf):
        return None
    kv = _read_lock_kv(lf)
    kv["lock_file"] = str(lf)
    kv["kind"] = kind
    return kv


def inspect_git_repo(repo_dir: str, user: str) -> Dict[str, Any]:
    """Return current branch, commit, dirty count, local author, remote url, and full branch list."""
    info: Dict[str, Any] = {
        "exists": False,
        "is_git": False,
        "path": repo_dir,
        "branch": "",
        "commit": "",
        "commit_subject": "",
        "dirty_count": 0,
        "dirty_preview": [],
        "local_user_name": "",
        "local_user_email": "",
        "origin_url": "",
        "local_branches": [],
        "remote_only_branches": [],
    }
    if not repo_dir or not os.path.isdir(repo_dir):
        return info
    info["exists"] = True

    p_check = run_as_user(user, ["git", "-C", repo_dir, "rev-parse", "--is-inside-work-tree"], timeout=10)
    if p_check.returncode != 0 or p_check.stdout.strip() != "true":
        return info
    info["is_git"] = True

    p_head = run_as_user(user, ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
    info["branch"] = p_head.stdout.strip() if p_head.returncode == 0 else ""

    p_sha = run_as_user(user, ["git", "-C", repo_dir, "log", "-1", "--format=%h%x1f%s"], timeout=10)
    if p_sha.returncode == 0 and "\x1f" in p_sha.stdout:
        sha, subj = p_sha.stdout.strip().split("\x1f", 1)
        info["commit"] = sha
        info["commit_subject"] = subj

    p_st = run_as_user(user, ["git", "-C", repo_dir, "status", "--porcelain"], timeout=15)
    if p_st.returncode == 0:
        lines = [ln for ln in p_st.stdout.splitlines() if ln.strip()]
        info["dirty_count"] = len(lines)
        info["dirty_preview"] = lines[:20]

    # Strictly read --local .git/config ONLY (never fallback to ~/.gitconfig)
    p_un = run_as_user(user, ["git", "-C", repo_dir, "config", "--local", "user.name"], timeout=5)
    if p_un.returncode == 0:
        info["local_user_name"] = p_un.stdout.strip()
    p_ue = run_as_user(user, ["git", "-C", repo_dir, "config", "--local", "user.email"], timeout=5)
    if p_ue.returncode == 0:
        info["local_user_email"] = p_ue.stdout.strip()

    p_url = run_as_user(user, ["git", "-C", repo_dir, "remote", "get-url", "origin"], timeout=5)
    if p_url.returncode == 0:
        info["origin_url"] = p_url.stdout.strip()

    # Collect remote refs (refs/remotes/origin/*)
    remote_map: Dict[str, Tuple[str, str]] = {}
    p_rem = run_as_user(
        user,
        ["git", "-C", repo_dir, "for-each-ref", "--format=%(refname:short)%09%(objectname:short)%09%(subject)", "refs/remotes/origin"],
        timeout=15,
    )
    if p_rem.returncode == 0:
        for ln in p_rem.stdout.splitlines():
            parts = ln.split("\t", 2)
            if not parts or not parts[0]:
                continue
            ref = parts[0]
            if ref in ("origin", "origin/HEAD"):
                continue
            remote_map[ref] = (parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else "")

    # Collect local branches
    local_set = set()
    p_loc = run_as_user(
        user,
        ["git", "-C", repo_dir, "for-each-ref", "--format=%(refname:short)%09%(upstream:short)%09%(objectname:short)%09%(subject)", "refs/heads"],
        timeout=15,
    )
    if p_loc.returncode == 0:
        for ln in p_loc.stdout.splitlines():
            parts = ln.split("\t", 3)
            if not parts or not parts[0]:
                continue
            b = parts[0]
            up = parts[1] if len(parts) > 1 else ""
            sha = parts[2] if len(parts) > 2 else ""
            subj = parts[3] if len(parts) > 3 else ""
            local_set.add(b)
            origin_ref = f"origin/{b}"
            has_origin = origin_ref in remote_map
            if up:
                tag = f"跟踪 {up}"
            elif has_origin:
                tag = f"远端存在 {origin_ref}"
            else:
                tag = "仅本地"
            info["local_branches"].append({
                "name": b,
                "is_current": (b == info["branch"]),
                "upstream": up,
                "has_origin": has_origin,
                "origin_ref": origin_ref if has_origin else "",
                "tag": tag,
                "commit": sha,
                "subject": subj,
            })

    for ref, (sha, subj) in sorted(remote_map.items()):
        short_name = ref[len("origin/"):] if ref.startswith("origin/") else ref
        if short_name in local_set:
            continue
        info["remote_only_branches"].append({
            "ref": ref,
            "local_name": short_name,
            "commit": sha,
            "subject": subj,
            "tag": "远端独占 (检出将创建本地跟踪分支)",
        })

    return info


class Inspector:
    def __init__(self, tool_dir: Path) -> None:
        self.tool_dir = tool_dir
        self.profiles_dir = tool_dir / "profiles"
        self.scripts_dir = tool_dir / "scripts"

    def list_profiles(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        if not self.profiles_dir.is_dir():
            return results
        for p in sorted(self.profiles_dir.glob("*.conf")):
            if p.name.endswith(".example") or ".bak" in p.name:
                continue
            try:
                parsed = parse_profile_file(p)
                parsed["sdk_locked"] = bool(probe_resource_lock("sdk", parsed.get("SDK_DIR", "")))
                parsed["repo_locked"] = bool(probe_resource_lock("repo", parsed.get("ROOTFS_REPO", "")))
                results.append(parsed)
            except Exception as exc:
                results.append({
                    "id": p.name,
                    "file_name": p.name,
                    "file_path": str(p),
                    "PROFILE_NAME": p.stem,
                    "PROFILE_DESC": f"解析错误: {exc}",
                    "parse_error": str(exc),
                })
        return results

    def get_profile(self, profile_id: str) -> Dict[str, Any]:
        if "/" in profile_id or "\\" in profile_id or ".." in profile_id:
            raise ValueError("非法的 Profile 标识")
        path = self.profiles_dir / profile_id
        if not path.is_file() or not path.name.endswith(".conf"):
            raise FileNotFoundError(f"Profile 不存在: {profile_id}")
        return parse_profile_file(path)

    def get_profile_detail(self, profile_id: str) -> Dict[str, Any]:
        prof = self.get_profile(profile_id)
        user = prof["SDK_USER"]
        kernel_git = inspect_git_repo(prof.get("SDK_KERNEL_GIT_DIR", ""), user)
        repo_git = inspect_git_repo(prof.get("ROOTFS_REPO", ""), user)
        ko_preview = self.preview_ko_rules(profile_id)
        sdk_lock = probe_resource_lock("sdk", prof.get("SDK_DIR", ""))
        repo_lock = probe_resource_lock("repo", prof.get("ROOTFS_REPO", ""))
        return {
            "profile": prof,
            "kernel_git": kernel_git,
            "repo_git": repo_git,
            "ko_preview": ko_preview,
            "locks": {
                "sdk": sdk_lock,
                "repo": repo_lock,
            },
        }

    def checkout_branch(self, profile_id: str, kind: str, target: str) -> Dict[str, Any]:
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        target = (target or "").strip()
        if not target or any(c in target for c in ("\n", "\r", "\x00", ";", "&", "|", "$", "`")):
            raise ValueError("分支名称非法")

        prof = self.get_profile(profile_id)
        user = prof["SDK_USER"]
        if kind == "kernel":
            repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "")
            lock_hit = probe_resource_lock("sdk", prof.get("SDK_DIR", ""))
            if lock_hit:
                raise RuntimeError(f"SDK 正在被并发任务占用 (PID={lock_hit.get('PID')}, 阶段={lock_hit.get('STAGE')})，禁止切换分支")
        else:
            repo_dir = prof.get("ROOTFS_REPO", "")
            lock_hit = probe_resource_lock("repo", repo_dir)
            if lock_hit:
                raise RuntimeError(f"数据仓正在被并发任务占用 (PID={lock_hit.get('PID')}, 阶段={lock_hit.get('STAGE')})，禁止切换分支")

        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError(f"仓库目录不存在: {repo_dir}")

        # Safety check: refuse if working tree is dirty
        p_st = run_as_user(user, ["git", "-C", repo_dir, "status", "--porcelain"], timeout=15)
        dirty_lines = [ln for ln in p_st.stdout.splitlines() if ln.strip()]
        if dirty_lines:
            raise RuntimeError(f"仓库存在 {len(dirty_lines)} 项未提交改动，已阻止切换分支，请先手动处理工作区。")

        env_extra = {"GIT_LFS_SKIP_SMUDGE": "1"} if kind == "repo" else {}

        # Distinguish remote branch ref (refs/remotes/<target>) vs local branch
        p_is_remote = run_as_user(
            user,
            ["git", "-C", repo_dir, "show-ref", "--verify", "--quiet", f"refs/remotes/{target}"],
            env_extra=env_extra,
            timeout=10,
        )
        if p_is_remote.returncode == 0:
            local_name = target.split("/", 1)[1] if "/" in target else target
            # Check if local branch already exists
            p_has_local = run_as_user(
                user,
                ["git", "-C", repo_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{local_name}"],
                env_extra=env_extra,
                timeout=10,
            )
            if p_has_local.returncode == 0:
                cmd = ["git", "-C", repo_dir, "checkout", local_name]
            else:
                cmd = ["git", "-C", repo_dir, "checkout", "-b", local_name, "--track", target]
        else:
            cmd = ["git", "-C", repo_dir, "checkout", target]

        p_co = run_as_user(user, cmd, env_extra=env_extra, timeout=60)
        if p_co.returncode != 0:
            err = (p_co.stderr or p_co.stdout or "").strip()
            raise RuntimeError(f"切换分支失败: {err}")

        updated = inspect_git_repo(repo_dir, user)
        return {
            "kind": kind,
            "target": target,
            "output": (p_co.stdout + "\n" + p_co.stderr).strip(),
            "git": updated,
        }

    def preview_ko_rules(self, profile_id: str, kver: Optional[str] = None) -> Dict[str, Any]:
        """Invoke scripts/lib_ko.sh directly so Web preview matches release_build.sh 100%."""
        prof = self.get_profile(profile_id)
        if not kver:
            kgit = prof.get("SDK_KERNEL_GIT_DIR", "")
            krel = os.path.join(kgit, "include", "config", "kernel.release") if kgit else ""
            if krel and os.path.isfile(krel):
                try:
                    kver = Path(krel).read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
                except Exception:
                    kver = ""
        if not kver:
            kver = "{KVER}"

        bash_code = r'''
set -e
source "$1"
SDK_DIR="" SDK_KERNEL_GIT_DIR="" ROOTFS_REPO="" KO_SYNC_STRICT="0"
declare -a KO_SYNC_MAP=()
declare -a KO_SYNC_BRANCH_MAP=()
source "$2" >/dev/null 2>&1
REPO_DIR="${ROOTFS_REPO:-}"
if [[ -z "${SDK_KERNEL_GIT_DIR:-}" && -n "${SDK_DIR:-}" ]]; then
    SDK_KERNEL_GIT_DIR="${SDK_DIR}/kernel"
fi
rk_select_ko_rules "$REPO_DIR" "$SDK_KERNEL_GIT_DIR"
printf 'SOURCE\t%s\n' "$RK_KO_RULE_SOURCE"
printf 'KBRANCH\t%s\n' "$RK_KO_KERNEL_BRANCH"
printf 'RBRANCH\t%s\n' "$RK_KO_REPO_BRANCH"
printf 'RULE_COUNT\t%s\n' "${#RK_ACTIVE_KO_MAP[@]}"
for r in "${RK_ACTIVE_KO_MAP[@]+"${RK_ACTIVE_KO_MAP[@]}"}"; do
    printf 'RULE\t%s\n' "$r"
done
rk_resolve_ko_entries "$3" | while IFS= read -r line; do
    printf 'ENTRY\t%s\n' "$line"
done
'''
        proc = subprocess.run(
            ["bash", "-c", bash_code, "_", str(self.scripts_dir / "lib_ko.sh"), prof["file_path"], kver],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        res: Dict[str, Any] = {
            "rule_source": "",
            "kernel_branch": "",
            "repo_branch": "",
            "kver": kver,
            "rule_count": 0,
            "rules": [],
            "entries": [],
            "ok_count": 0,
            "miss_count": 0,
            "strict": str(prof.get("KO_SYNC_STRICT", "0")) == "1",
            "explicit_none": False,
        }
        if proc.returncode != 0:
            res["error"] = proc.stderr.strip()
            return res

        for ln in proc.stdout.splitlines():
            parts = ln.split("\t")
            tag = parts[0] if parts else ""
            if tag == "SOURCE" and len(parts) >= 2:
                res["rule_source"] = parts[1]
                if "显式 NONE" in parts[1]:
                    res["explicit_none"] = True
            elif tag == "KBRANCH" and len(parts) >= 2:
                res["kernel_branch"] = parts[1]
            elif tag == "RBRANCH" and len(parts) >= 2:
                res["repo_branch"] = parts[1]
            elif tag == "RULE_COUNT" and len(parts) >= 2:
                res["rule_count"] = int(parts[1] or "0")
            elif tag == "RULE" and len(parts) >= 2:
                res["rules"].append(parts[1])
            elif tag == "ENTRY" and len(parts) >= 5:
                st, src_full, dst_abs, src_spec = parts[1], parts[2], parts[3], parts[4]
                size_bytes = 0
                if st == "OK" and os.path.isfile(src_full):
                    try:
                        size_bytes = os.path.getsize(src_full)
                    except Exception:
                        pass
                if st == "OK":
                    res["ok_count"] += 1
                else:
                    res["miss_count"] += 1
                res["entries"].append({
                    "status": st,
                    "src_full": src_full,
                    "dst_abs": dst_abs,
                    "src_spec": src_spec,
                    "size_bytes": size_bytes,
                })
        return res

    def test_board_ssh(self, board_host: str, password: str = "") -> Dict[str, Any]:
        board_host = (board_host or "").strip()
        if not board_host or any(c in board_host for c in (" ", "\n", "\r", ";", "&", "|", "$", "`")):
            raise ValueError("开发板地址格式非法，示例: root@192.168.x.x")

        probe_cmd = (
            "printf 'HOST=%s\\n' \"$(hostname 2>/dev/null || uname -n)\"; "
            "printf 'KERNEL=%s\\n' \"$(uname -r)\"; "
            "printf 'ARCH=%s\\n' \"$(uname -m)\"; "
            "printf 'OS=%s\\n' \"$(grep -m1 '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '\"')\"; "
            "printf 'ROOT_DF=%s\\n' \"$(df -h / | awk 'NR==2{print $3\"/\"$2\" (\"$5\", 可用 \"$4\")\"}')\"; "
            "printf 'RSYNC=%s\\n' \"$(rsync --version 2>/dev/null | head -n1 || echo missing)\""
        )

        ssh_base = [
            "ssh",
            "-o", "ConnectTimeout=5",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR",
        ]

        pass_file = None
        try:
            if password:
                if not shutil.which("sshpass"):
                    raise RuntimeError("构建机未安装 sshpass，无法使用密码测试 SSH，请先安装 sshpass 或配置免密公钥")
                fd, pass_file = tempfile.mkstemp(prefix="rk_probe_", dir="/tmp")
                os.chmod(pass_file, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(password + "\n")
                cmd = ["sshpass", "-f", pass_file] + ssh_base + ["-o", "BatchMode=no", board_host, probe_cmd]
            else:
                cmd = ssh_base + ["-o", "BatchMode=yes", board_host, probe_cmd]

            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=12)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"SSH 连接失败: {err or '认证失败或主机不可达'}")

            info: Dict[str, str] = {}
            for ln in proc.stdout.splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    info[k.strip()] = v.strip()
            lock_hit = probe_resource_lock("board", board_host)
            return {
                "ok": True,
                "board_host": board_host,
                "hostname": info.get("HOST", ""),
                "kernel": info.get("KERNEL", ""),
                "arch": info.get("ARCH", ""),
                "os": info.get("OS", ""),
                "root_df": info.get("ROOT_DF", ""),
                "rsync": info.get("RSYNC", ""),
                "locked": bool(lock_hit),
                "lock_info": lock_hit,
            }
        finally:
            if pass_file and os.path.exists(pass_file):
                try:
                    os.unlink(pass_file)
                except Exception:
                    pass

    def list_disk_usage(self, profiles: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        if profiles is None:
            profiles = self.list_profiles()
        candidates: List[Tuple[str, str]] = [("/", "系统根目录 /"), ("/tmp", "临时工作盘 /tmp")]
        for p in profiles:
            pname = p.get("PROFILE_NAME", p.get("id", ""))
            if p.get("SDK_DIR"):
                candidates.append((p["SDK_DIR"], f"SDK ({pname})"))
            if p.get("RELEASE_OUT_DIR"):
                candidates.append((p["RELEASE_OUT_DIR"], f"发布归档 ({pname})"))

        seen_dev: Dict[int, Dict[str, Any]] = {}
        ordered: List[Dict[str, Any]] = []
        for path_str, label in candidates:
            probe = path_str
            while probe and not os.path.exists(probe) and probe != "/":
                probe = os.path.dirname(probe)
            if not probe or not os.path.exists(probe):
                continue
            try:
                st = os.stat(probe)
                if st.st_dev in seen_dev:
                    if label not in seen_dev[st.st_dev]["labels"]:
                        seen_dev[st.st_dev]["labels"].append(label)
                    continue
                du = shutil.disk_usage(probe)
                free_gb = round(du.free / (1024 ** 3), 1)
                total_gb = round(du.total / (1024 ** 3), 1)
                used_gb = round(du.used / (1024 ** 3), 1)
                pct = round((du.used / du.total) * 100, 1) if du.total else 0.0
                rec = {
                    "path": probe,
                    "labels": [label],
                    "total_gb": total_gb,
                    "used_gb": used_gb,
                    "free_gb": free_gb,
                    "used_pct": pct,
                    "warn": free_gb < 50.0,
                }
                seen_dev[st.st_dev] = rec
                ordered.append(rec)
            except Exception:
                continue
        return ordered

    def _parse_env_file(self, path: Path) -> Dict[str, str]:
        kv: Dict[str, str] = {}
        if not path.is_file():
            return kv
        try:
            for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#") or "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
                    v = v[1:-1]
                kv[k.strip()] = v
        except Exception:
            pass
        return kv

    def list_archives(self, profile_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        profiles = self.list_profiles()
        seen_roots = set()
        items: List[Dict[str, Any]] = []

        for p in profiles:
            if p.get("parse_error"):
                continue
            psafe = p["profile_safe"]
            if profile_filter and profile_filter not in (psafe, p["id"], p["PROFILE_NAME"]):
                continue
            rel_root = Path(p["RELEASE_OUT_DIR"]) / psafe
            root_key = str(rel_root.resolve()) if rel_root.exists() else str(rel_root)
            if root_key in seen_roots:
                continue
            seen_roots.add(root_key)
            if not rel_root.is_dir():
                continue

            latest_target = ""
            latest_link = rel_root / "latest"
            if latest_link.is_symlink():
                try:
                    latest_target = os.readlink(str(latest_link))
                except Exception:
                    latest_target = ""

            for sub in sorted(rel_root.iterdir(), key=lambda x: x.name, reverse=True):
                if not sub.is_dir() or sub.is_symlink():
                    continue
                is_backup = sub.name.startswith("pre_backup_")
                meta = self._parse_env_file(sub / "release_meta.env")
                binfo = self._parse_env_file(sub / "buildinfo_entry.txt")
                sha_map: Dict[str, str] = {}
                sha_file = sub / "SHA256SUMS"
                if sha_file.is_file():
                    for ln in sha_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        parts = ln.strip().split(None, 1)
                        if len(parts) == 2:
                            sha_map[parts[1].lstrip("*")] = parts[0]

                files: List[Dict[str, Any]] = []
                total_bytes = 0
                for f in sorted(sub.iterdir(), key=lambda x: x.name):
                    if not f.is_file():
                        continue
                    try:
                        st = f.stat()
                        total_bytes += st.st_size
                        files.append({
                            "name": f.name,
                            "size_bytes": st.st_size,
                            "mtime": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
                            "sha256": sha_map.get(f.name, ""),
                        })
                    except Exception:
                        continue

                items.append({
                    "profile_id": p["id"],
                    "profile_name": p["PROFILE_NAME"],
                    "profile_safe": psafe,
                    "release": sub.name,
                    "dir_path": str(sub),
                    "is_latest": (sub.name == latest_target),
                    "is_backup": is_backup,
                    "commit_message": binfo.get("COMMIT_MESSAGE", ""),
                    "build_timestamp": binfo.get("BUILD_TIMESTAMP", ""),
                    "kernel_version": meta.get("KERNEL_VERSION") or binfo.get("KERNEL_VERSION", ""),
                    "kernel_branch": meta.get("KERNEL_BRANCH", ""),
                    "kernel_commit": meta.get("KERNEL_COMMIT", ""),
                    "repo_branch": meta.get("REPO_BRANCH", ""),
                    "repo_commit": meta.get("REPO_COMMIT", ""),
                    "board_host": meta.get("BOARD_HOST", ""),
                    "total_bytes": total_bytes,
                    "files": files,
                })

        items.sort(key=lambda x: x["release"], reverse=True)
        return items

    def resolve_archive_file(self, profile_safe: str, release: str, filename: str) -> Path:
        for seg in (profile_safe, release, filename):
            if not seg or "/" in seg or "\\" in seg or ".." in seg:
                raise ValueError("非法的归档文件路径参数")
        for p in self.list_profiles():
            if p.get("parse_error"):
                continue
            if p["profile_safe"] != profile_safe and p["id"] != profile_safe:
                continue
            base_dir = (Path(p["RELEASE_OUT_DIR"]) / p["profile_safe"]).resolve()
            candidate = (base_dir / release / filename).resolve()
            if not str(candidate).startswith(str(base_dir) + os.sep):
                raise ValueError("路径越界访问被拒绝")
            if candidate.is_file():
                return candidate
        raise FileNotFoundError("指定的归档文件不存在")

    def list_editable_configs(self) -> List[Dict[str, Any]]:
        """List whitelisted editable config files: profiles/*.local.conf and linked repo ko_sync.conf."""
        items: List[Dict[str, Any]] = []
        if self.profiles_dir.is_dir():
            for p in sorted(self.profiles_dir.glob("*.conf")):
                if p.name.endswith(".example") or ".bak" in p.name:
                    continue
                items.append({
                    "key": f"profile:{p.name}",
                    "kind": "profile",
                    "name": p.name,
                    "path": str(p),
                    "writable": p.name.endswith(".local.conf"),
                    "exists": True,
                })

        seen_repos = set()
        for prof in self.list_profiles():
            if prof.get("parse_error"):
                continue
            repo_dir = prof.get("ROOTFS_REPO", "")
            if not repo_dir or not os.path.isdir(repo_dir):
                continue
            norm = os.path.realpath(repo_dir)
            if norm in seen_repos:
                continue
            seen_repos.add(norm)
            ko_file = Path(norm) / "ko_sync.conf"
            items.append({
                "key": f"ko_sync:{prof['id']}",
                "kind": "ko_sync",
                "name": f"{prof['PROFILE_NAME']} / ko_sync.conf",
                "profile_id": prof["id"],
                "path": str(ko_file),
                "writable": True,
                "exists": ko_file.is_file(),
            })
        return items

    def _resolve_config_target(self, key: str) -> Tuple[Path, str, str]:
        """Return (path, kind, owner_user) for a whitelisted config key."""
        if key.startswith("profile:"):
            fname = key[len("profile:"):]
            if not re.match(r"^[A-Za-z0-9._-]+\.local\.conf$", fname):
                raise ValueError("仅允许编辑或新建 profiles/<名称>.local.conf 文件")
            return self.profiles_dir / fname, "profile", _default_sdk_user()
        if key.startswith("ko_sync:"):
            pid = key[len("ko_sync:"):]
            prof = self.get_profile(pid)
            repo_dir = prof.get("ROOTFS_REPO", "")
            if not repo_dir or not os.path.isdir(repo_dir):
                raise ValueError("该 Profile 未配置有效的 ROOTFS_REPO 目录")
            return Path(os.path.realpath(repo_dir)) / "ko_sync.conf", "ko_sync", prof["SDK_USER"]
        raise ValueError("未知配置键")

    def read_config_file(self, key: str) -> Dict[str, Any]:
        # Allow read-only view of non-local .conf too
        if key.startswith("profile:"):
            fname = key[len("profile:"):]
            if "/" in fname or "\\" in fname or ".." in fname or not fname.endswith(".conf"):
                raise ValueError("非法配置文件名")
            path = self.profiles_dir / fname
            writable = fname.endswith(".local.conf")
            content = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
            return {"key": key, "kind": "profile", "path": str(path), "writable": writable, "exists": path.is_file(), "content": content}
        path, kind, _ = self._resolve_config_target(key)
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="replace")
        else:
            content = (
                "# 数据仓当前分支专属 .ko 同步规则（跟随 Git 分支切换生效）\n"
                "# 每行格式: <SDK相对路径或通配符>:<目标rootfs绝对路径或目录/>\n"
                "# 填写 NONE 表示当前分支显式跳过 .ko 同步\n"
                "# 示例:\n"
                "# kernel/drivers/net/wireless/broadcom/brcm80211/brcmutil/brcmutil.ko:/root/brcmutil.ko\n"
            )
        return {"key": key, "kind": kind, "path": str(path), "writable": True, "exists": path.is_file(), "content": content}

    def write_config_file(self, key: str, content: str) -> Dict[str, Any]:
        path, kind, owner_user = self._resolve_config_target(key)
        # Normalize to pure Unix LF
        norm_content = (content or "").replace("\r\n", "\n").replace("\r", "\n")
        if norm_content and not norm_content.endswith("\n"):
            norm_content += "\n"

        # Syntax check for bash profiles or bash-array ko_sync.conf
        needs_bash_check = (kind == "profile") or bool(re.search(r"^\s*KO_SYNC_MAP\s*=", norm_content, re.M))
        if needs_bash_check:
            fd, tmp_check = tempfile.mkstemp(prefix="rk_cfg_chk_", suffix=".sh", dir="/tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(norm_content)
                proc = subprocess.run(["bash", "-n", tmp_check], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                if proc.returncode != 0:
                    raise ValueError(f"配置文件 Bash 语法检查未通过:\n{proc.stderr.strip()}")
            finally:
                try:
                    os.unlink(tmp_check)
                except Exception:
                    pass

        backup_path = ""
        if path.is_file():
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bak = Path(f"{path}.bak.{stamp}")
            shutil.copy2(str(path), str(bak))
            chown_to_user(bak, owner_user)
            backup_path = str(bak)

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = path.with_name(path.name + ".tmp")
        tmp_out.write_text(norm_content, encoding="utf-8")
        os.replace(str(tmp_out), str(path))
        os.chmod(str(path), 0o644)
        chown_to_user(path, owner_user)
        chown_to_invoker(path)

        return {
            "ok": True,
            "key": key,
            "path": str(path),
            "backup_path": backup_path,
        }
