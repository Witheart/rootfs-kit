#!/usr/bin/env python3
"""Read-only inspection and guarded management helpers for rootfs-kit Web UI."""

import fcntl
import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .auth import chown_to_invoker

LOCK_DIR = Path(os.environ.get("LOCK_DIR", "/tmp/rootfs_kit_locks"))


def _default_sdk_user() -> str:
    return os.environ.get("SUDO_USER") or os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name


GIT_URL_REWRITES_ENV = "ROOTFS_KIT_GIT_URL_REWRITES"


def _normalize_url_prefix(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    if "://" in s and not s.endswith("/"):
        s += "/"
    return s


def parse_git_url_rewrites_spec(spec: str) -> List[Tuple[str, str]]:
    """Parse temporary 'from_prefix=to_prefix' rules separated by ';' or newlines."""
    rules: List[Tuple[str, str]] = []
    if not spec:
        return rules
    for chunk in re.split(r"[;\r\n]+", str(spec)):
        item = chunk.strip()
        if not item or item.startswith("#") or "=" not in item:
            continue
        src, dst = item.split("=", 1)
        src_n = _normalize_url_prefix(src)
        dst_n = _normalize_url_prefix(dst)
        if src_n and dst_n and src_n != dst_n:
            rules.append((src_n, dst_n))
    return rules


def load_git_url_rewrites(config_file: Optional[Path] = None) -> List[Tuple[str, str]]:
    """Load temporary SSH->HTTP Git URL rewrite rules (env first, then local untracked JSON)."""
    env_spec = (os.environ.get(GIT_URL_REWRITES_ENV) or "").strip()
    if env_spec:
        return parse_git_url_rewrites_spec(env_spec)

    if config_file is None:
        config_file = Path(__file__).resolve().parent / "data.local" / "git_rewrite.local.json"
    if not config_file.is_file():
        return []
    try:
        raw = json.loads(config_file.read_text(encoding="utf-8"))
    except Exception:
        return []
    entries = raw.get("rules") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    rules: List[Tuple[str, str]] = []
    if isinstance(entries, list):
        for ent in entries:
            if isinstance(ent, dict):
                src_n = _normalize_url_prefix(ent.get("from") or ent.get("ssh") or "")
                dst_n = _normalize_url_prefix(ent.get("to") or ent.get("http") or "")
            elif isinstance(ent, str) and "=" in ent:
                s0, d0 = ent.split("=", 1)
                src_n, dst_n = _normalize_url_prefix(s0), _normalize_url_prefix(d0)
            else:
                continue
            if src_n and dst_n and src_n != dst_n:
                rules.append((src_n, dst_n))
    return rules


def format_git_url_rewrites_env(rules: Optional[List[Tuple[str, str]]] = None) -> str:
    eff = load_git_url_rewrites() if rules is None else rules
    return ";".join(f"{src}={dst}" for src, dst in eff if src and dst)


def rewrite_git_url(url: str, rules: Optional[List[Tuple[str, str]]] = None) -> Tuple[str, bool]:
    """Apply configured temporary URL prefix rewrites without touching disk .git/config."""
    u = str(url or "").strip()
    if not u:
        return "", False
    eff = load_git_url_rewrites() if rules is None else rules
    for src, dst in eff:
        if u.startswith(src):
            return dst + u[len(src):], True
    return u, False


def git_rewrite_cli_args(rules: Optional[List[Tuple[str, str]]] = None) -> List[str]:
    """Build Git 2.25.1 + Git LFS 2.9.2 compatible '-c url.<to>.insteadOf=<from>' CLI args."""
    eff = load_git_url_rewrites() if rules is None else rules
    args: List[str] = []
    for src, dst in eff:
        args.extend(["-c", f"url.{dst}.insteadOf={src}"])
    return args


def write_git_askpass_script(secret_dir: Path, sdk_user: str, git_user: str, git_password: str) -> Path:
    """Create a GIT_ASKPASS script with burst-rate 401 loop protection.

    A legitimate multi-object git-lfs push calls GIT_ASKPASS once per object (spread over time),
    whereas git-lfs 2.x on HTTP 401 spins >25 calls within 2 seconds.
    """
    os.chmod(str(secret_dir), 0o711)
    log_path = secret_dir / "askpass.ts"
    log_path.write_text("", encoding="utf-8")
    os.chmod(str(log_path), 0o600)
    chown_to_user(log_path, sdk_user)

    askpass_path = secret_dir / "git_askpass.sh"
    u_q = shlex.quote(git_user)
    p_q = shlex.quote(git_password)
    l_q = shlex.quote(str(log_path))
    script = (
        "#!/bin/bash\n"
        f"TS_FILE={l_q}\n"
        "now=$(date +%s)\n"
        "printf '%s\\n' \"$now\" >> \"$TS_FILE\" 2>/dev/null || true\n"
        "recent=$(awk -v cut=$((now - 2)) '$1 >= cut {c++} END {print c+0}' \"$TS_FILE\" 2>/dev/null || echo 0)\n"
        "if [[ \"$recent\" -gt 25 ]]; then\n"
        "  echo '错误: Git HTTP 认证在短时间内连续被远端拒绝（密码或 Gitea Access Token 错误 / 缺少 repository 权限），已中止重试。' >&2\n"
        "  exit 1\n"
        "fi\n"
        "case \"$1\" in\n"
        f"  *Username*|*username*) printf '%s\\n' {u_q} ;;\n"
        f"  *) printf '%s\\n' {p_q} ;;\n"
        "esac\n"
    )
    askpass_path.write_text(script, encoding="utf-8")
    os.chmod(str(askpass_path), 0o700)
    chown_to_user(askpass_path, sdk_user)
    return askpass_path


def run_as_user(user: str, cmd: List[str], env_extra: Optional[Dict[str, str]] = None, cwd: Optional[str] = None, timeout: int = 30) -> subprocess.CompletedProcess:
    """Run a command as target non-root user via direct setuid/setgid execve (zero su/PAM spam)."""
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

    pw = pwd.getpwnam(user)
    env["HOME"] = pw.pw_dir
    env["USER"] = pw.pw_name
    env["LOGNAME"] = pw.pw_name
    if pw.pw_shell:
        env["SHELL"] = pw.pw_shell

    def _drop_privs() -> None:
        os.initgroups(pw.pw_name, pw.pw_gid)
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)

    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        preexec_fn=_drop_privs,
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
    "PROFILE_VISIBILITY", "PROFILE_OWNER", "PROFILE_ARCHIVE_KEY",
    "SDK_DIR", "SDK_USER", "ROOTFS_REPO",
    "SDK_ROOTFS_OUT", "SDK_KERNEL_GIT_DIR", "SDK_UPDATE_IMG_PATH",
    "SDK_EXPECTED_KERNEL_BRANCH", "ROOTFS_EXPECTED_BRANCH",
    "SDK_PRE_BUILD_CMD", "SDK_BUILD_UBOOT_CMD", "SDK_BUILD_KERNEL_CMD",
    "SDK_BUILD_KERNEL_MULTIDTB_CMD",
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
PROFILE_VISIBILITY="public" PROFILE_OWNER="" PROFILE_ARCHIVE_KEY=""
SDK_DIR="" SDK_USER="" ROOTFS_REPO=""
SDK_ROOTFS_OUT="" SDK_KERNEL_GIT_DIR="" SDK_UPDATE_IMG_PATH=""
SDK_EXPECTED_KERNEL_BRANCH="" ROOTFS_EXPECTED_BRANCH=""
SDK_PRE_BUILD_CMD="" SDK_BUILD_UBOOT_CMD="" SDK_BUILD_KERNEL_CMD="" SDK_BUILD_KERNEL_MULTIDTB_CMD="./build.sh kernel_multidtb"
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
export RK_P_PROFILE_VISIBILITY="${PROFILE_VISIBILITY:-public}"
export RK_P_PROFILE_OWNER="${PROFILE_OWNER:-}"
export RK_P_PROFILE_ARCHIVE_KEY="${PROFILE_ARCHIVE_KEY:-}"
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
export RK_P_SDK_BUILD_KERNEL_MULTIDTB_CMD="${SDK_BUILD_KERNEL_MULTIDTB_CMD:-./build.sh kernel_multidtb}"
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
    proc = run_as_user(
        _default_sdk_user(),
        ["bash", "-c", bash_code, "_", str(profile_path), helper_py],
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
    raw_release_out = (data.get("RELEASE_OUT_DIR") or "").strip()
    release_out = raw_release_out or str(profile_path.parent.parent / "out")

    vis = (data.get("PROFILE_VISIBILITY") or "public").strip().lower()
    if vis not in ("public", "private"):
        vis = "public"
    owner = (data.get("PROFILE_OWNER") or "").strip()
    archive_key = (data.get("PROFILE_ARCHIVE_KEY") or "").strip()

    data["id"] = file_id
    data["file_name"] = file_id
    data["file_path"] = str(profile_path)
    data["PROFILE_NAME"] = profile_name
    data["PROFILE_VISIBILITY"] = vis
    data["PROFILE_OWNER"] = owner
    data["PROFILE_ARCHIVE_KEY"] = archive_key
    data["visibility"] = vis
    data["owner"] = owner
    data["profile_safe"] = re.sub(r"[^A-Za-z0-9._-]", "_", archive_key or profile_name)
    data["SDK_USER"] = sdk_user
    data["SDK_KERNEL_GIT_DIR"] = kgit_dir
    data["SDK_UPDATE_IMG_PATH"] = update_img
    data["RELEASE_OUT_DIR"] = release_out
    data["RELEASE_OUT_DIR_RAW"] = raw_release_out
    data["sdk_exists"] = bool(sdk_dir and os.path.isdir(sdk_dir))
    data["repo_exists"] = bool(data.get("ROOTFS_REPO") and os.path.isdir(data["ROOTFS_REPO"]))
    data["is_local"] = file_id.endswith(".local.conf")
    return data


def can_view_profile(prof: Dict[str, Any], username: Optional[str]) -> bool:
    """Private profiles are strictly invisible to all accounts other than their owner."""
    if not username:
        return prof.get("visibility", "public") == "public"
    if prof.get("visibility", "public") == "private":
        owner = prof.get("owner", "")
        if owner and owner != username:
            return False
    return True


def can_edit_profile(prof: Dict[str, Any], user: Optional[Dict[str, Any]]) -> bool:
    if not user or not prof.get("is_local", False):
        return False
    uname = user.get("username", "")
    role = user.get("role", "operator")
    owner = prof.get("owner", "")
    vis = prof.get("visibility", "public")
    if vis == "private":
        return bool(owner and owner == uname)
    return role == "admin" or (bool(owner) and owner == uname)


def can_operate_repo(prof: Dict[str, Any], user: Optional[Dict[str, Any]]) -> bool:
    """Any authenticated user who can view a Profile (own private or team public) may operate its linked ROOTFS_REPO branch."""
    if not user:
        return False
    return can_view_profile(prof, user.get("username"))


def _acquire_brief_lock(kind: str, target: str, meta: Dict[str, str]) -> Tuple[int, Path]:
    """Acquire an exclusive non-blocking flock matching lib_lock.sh naming for short git ops."""
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(str(LOCK_DIR), 0o1777)
    except Exception:
        pass
    if kind == "sdk":
        lf = LOCK_DIR / f"sdk_{_path_lock_hash(target)}.lock"
    elif kind == "repo":
        lf = LOCK_DIR / f"repo_{_path_lock_hash(target)}.lock"
    else:
        raise ValueError(f"Unsupported lock kind: {kind}")

    fd = os.open(str(lf), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        kv = _read_lock_kv(lf)
        raise RuntimeError(
            f"{'SDK' if kind == 'sdk' else '根文件系统仓库'} 正在被并发任务占用 "
            f"(PID={kv.get('PID', '?')}, 用户={kv.get('USER', '?')}, Profile={kv.get('PROFILE', '?')}, 阶段={kv.get('STAGE', '?')})，禁止并发操作！"
        )
    try:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        content = "".join(f"{k}={v}\n" for k, v in meta.items())
        os.write(fd, content.encode("utf-8"))
        os.chmod(str(lf), 0o644)
    except Exception:
        pass
    return fd, lf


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
            "profile_key": kv.get("PROFILE_KEY", "") or kv.get("PROFILE", ""),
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
        "upstream": "",
        "ahead": 0,
        "behind": 0,
        "local_user_name": "",
        "local_user_email": "",
        "origin_url": "",
        "remote_is_http": False,
        "remote_rewritten_http": False,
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

    p_st = run_as_user(user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "status", "--porcelain"], timeout=15)
    if p_st.returncode == 0:
        lines = [ln for ln in p_st.stdout.splitlines() if ln.strip()]
        info["dirty_count"] = len(lines)
        info["dirty_preview"] = lines[:60]

    p_up = run_as_user(user, ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=5)
    if p_up.returncode == 0 and p_up.stdout.strip():
        info["upstream"] = p_up.stdout.strip()
        p_ab = run_as_user(user, ["git", "-C", repo_dir, "rev-list", "--left-right", "--count", "HEAD...@{u}"], timeout=10)
        if p_ab.returncode == 0:
            cols = p_ab.stdout.strip().split()
            if len(cols) == 2 and cols[0].isdigit() and cols[1].isdigit():
                info["ahead"] = int(cols[0])
                info["behind"] = int(cols[1])
    elif info["branch"] and info["branch"] != "HEAD":
        info["ahead"] = -1  # Local branch has no upstream tracking yet

    # Strictly read --local .git/config ONLY (never fallback to ~/.gitconfig)
    p_un = run_as_user(user, ["git", "-C", repo_dir, "config", "--local", "user.name"], timeout=5)
    if p_un.returncode == 0:
        info["local_user_name"] = p_un.stdout.strip()
    p_ue = run_as_user(user, ["git", "-C", repo_dir, "config", "--local", "user.email"], timeout=5)
    if p_ue.returncode == 0:
        info["local_user_email"] = p_ue.stdout.strip()

    p_url = run_as_user(user, ["git", "-C", repo_dir, "remote", "get-url", "origin"], timeout=5)
    if p_url.returncode == 0:
        origin_url = p_url.stdout.strip()
        info["origin_url"] = origin_url
        eff_url, was_rewritten = rewrite_git_url(origin_url)
        info["remote_is_http"] = eff_url.startswith(("http://", "https://"))
        info["remote_rewritten_http"] = bool(was_rewritten and info["remote_is_http"])

    # Collect remote refs (refs/remotes/origin/*) sorted by latest committerdate desc
    remote_map: Dict[str, Tuple[str, str, str, int]] = {}
    p_rem = run_as_user(
        user,
        [
            "git", "-C", repo_dir, "for-each-ref", "--sort=-committerdate",
            "--format=%(refname:short)%09%(objectname:short)%09%(committerdate:short)%09%(committerdate:unix)%09%(subject)",
            "refs/remotes/origin",
        ],
        timeout=15,
    )
    if p_rem.returncode == 0:
        for ln in p_rem.stdout.splitlines():
            parts = ln.split("\t", 4)
            if not parts or not parts[0]:
                continue
            ref = parts[0]
            if ref in ("origin", "origin/HEAD"):
                continue
            sha = parts[1] if len(parts) > 1 else ""
            dt = parts[2] if len(parts) > 2 else ""
            ts = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            subj = parts[4] if len(parts) > 4 else ""
            remote_map[ref] = (sha, dt, subj, ts)

    # Collect local branches sorted by latest committerdate desc (current branch pinned first)
    local_set = set()
    p_loc = run_as_user(
        user,
        [
            "git", "-C", repo_dir, "for-each-ref", "--sort=-committerdate",
            "--format=%(refname:short)%09%(upstream:short)%09%(objectname:short)%09%(committerdate:short)%09%(committerdate:unix)%09%(subject)",
            "refs/heads",
        ],
        timeout=15,
    )
    if p_loc.returncode == 0:
        for ln in p_loc.stdout.splitlines():
            parts = ln.split("\t", 5)
            if not parts or not parts[0]:
                continue
            b = parts[0]
            up = parts[1] if len(parts) > 1 else ""
            sha = parts[2] if len(parts) > 2 else ""
            dt = parts[3] if len(parts) > 3 else ""
            ts = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
            subj = parts[5] if len(parts) > 5 else ""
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
                "date": dt,
                "committer_ts": ts,
                "subject": subj,
            })

    info["local_branches"].sort(key=lambda x: (0 if x["is_current"] else 1, -x["committer_ts"]))

    remote_only_list: List[Dict[str, Any]] = []
    for ref, (sha, dt, subj, ts) in remote_map.items():
        short_name = ref[len("origin/"):] if ref.startswith("origin/") else ref
        if short_name in local_set:
            continue
        remote_only_list.append({
            "ref": ref,
            "local_name": short_name,
            "commit": sha,
            "date": dt,
            "committer_ts": ts,
            "subject": subj,
            "tag": "远端独占 (检出将创建本地跟踪分支)",
        })
    remote_only_list.sort(key=lambda x: -x["committer_ts"])
    info["remote_only_branches"] = remote_only_list

    return info


class Inspector:
    def __init__(self, tool_dir: Path) -> None:
        self.tool_dir = tool_dir
        self.profiles_dir = tool_dir / "profiles"
        self.scripts_dir = tool_dir / "scripts"
        self.board_presets_file = tool_dir / "web" / "data.local" / "board_presets.local.json"
        self.git_rewrite_file = tool_dir / "web" / "data.local" / "git_rewrite.local.json"

    def get_git_url_rewrites(self) -> List[Tuple[str, str]]:
        return load_git_url_rewrites(self.git_rewrite_file)

    def _load_board_presets_raw(self) -> Dict[str, Any]:
        default_data: Dict[str, Any] = {"subnet_prefix": "", "cred_presets": []}
        if not self.board_presets_file.is_file():
            return default_data
        try:
            raw = json.loads(self.board_presets_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return default_data
            prefix = str(raw.get("subnet_prefix") or "").strip()
            items = []
            for idx, it in enumerate(raw.get("cred_presets") or []):
                if not isinstance(it, dict):
                    continue
                pid = str(it.get("id") or f"preset_{idx + 1}").strip()
                user = str(it.get("user") or "root").strip()
                pw = str(it.get("password") or "")
                label = str(it.get("label") or f"{user} / {'****' if pw else '(免密)'}").strip()
                items.append({"id": pid, "label": label, "user": user, "password": pw})
            return {"subnet_prefix": prefix, "cred_presets": items}
        except Exception:
            return default_data

    def get_board_presets(self) -> Dict[str, Any]:
        raw = self._load_board_presets_raw()
        safe_items = [
            {
                "id": it["id"],
                "label": it["label"],
                "user": it["user"],
                "has_password": bool(it["password"]),
            }
            for it in raw["cred_presets"]
        ]
        return {"subnet_prefix": raw["subnet_prefix"], "cred_presets": safe_items}

    def resolve_board_credentials(
        self,
        board_host: str,
        board_password: str = "",
        preset_id: str = "",
    ) -> Tuple[str, str]:
        """Resolve board user@host and password from an optional global preset ID."""
        host = (board_host or "").strip()
        pw = board_password or ""
        pid = (preset_id or "").strip()
        if pid and pid not in ("custom", "sshkey"):
            raw = self._load_board_presets_raw()
            preset = next((it for it in raw["cred_presets"] if it["id"] == pid), None)
            if not preset:
                raise ValueError(f"未找到指定的开发板凭据预设: {pid}")
            if host and "@" not in host:
                host = f"{preset['user']}@{host}"
            if not pw:
                pw = preset["password"]
        elif pid == "sshkey":
            pw = ""
        return host, pw

    def save_board_presets(self, subnet_prefix: str, cred_presets: List[Dict[str, Any]]) -> Dict[str, Any]:
        prefix = (subnet_prefix or "").strip()
        if prefix and not re.match(r"^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.?$", prefix):
            raise ValueError("预置网段前缀格式应类似 192.168.x. （前三段 IPv4）")
        if prefix and not prefix.endswith("."):
            prefix += "."

        existing_map = {it["id"]: it for it in self._load_board_presets_raw()["cred_presets"]}
        cleaned: List[Dict[str, Any]] = []
        for idx, it in enumerate(cred_presets or []):
            if not isinstance(it, dict):
                continue
            pid = re.sub(r"[^A-Za-z0-9_-]", "_", str(it.get("id") or f"preset_{idx + 1}").strip()) or f"preset_{idx + 1}"
            user = str(it.get("user") or "").strip()
            if not user or not re.match(r"^[A-Za-z0-9._-]+$", user):
                raise ValueError(f"第 {idx + 1} 项账户名不合法")
            pw_in = it.get("password")
            if pw_in is None or pw_in == "":
                # Preserve existing password if keep_password flag is set
                if it.get("keep_password") and pid in existing_map:
                    pw = existing_map[pid]["password"]
                else:
                    pw = ""
            else:
                pw = str(pw_in)
            label = str(it.get("label") or f"{user} / {'***' if pw else '免密'}").strip()
            cleaned.append({"id": pid, "label": label, "user": user, "password": pw})

        self.board_presets_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.board_presets_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"subnet_prefix": prefix, "cred_presets": cleaned}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(self.board_presets_file))
        chown_to_invoker(self.board_presets_file)
        return self.get_board_presets()

    def _list_all_profiles_raw(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        if not self.profiles_dir.is_dir():
            return results
        for p in sorted(self.profiles_dir.glob("*.conf")):
            if p.name.endswith(".example") or ".bak" in p.name:
                continue
            try:
                parsed = parse_profile_file(p)
                if not parsed.get("RELEASE_OUT_DIR_RAW"):
                    parsed["RELEASE_OUT_DIR"] = self.get_default_release_out_dir()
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
                    "visibility": "public",
                    "owner": "",
                    "is_local": p.name.endswith(".local.conf"),
                    "parse_error": str(exc),
                })
        return results

    def check_repo_references(
        self,
        repo_path: str,
        viewer_username: Optional[str] = None,
        exclude_profile_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Find other profiles referencing the same canonical ROOTFS_REPO path."""
        repo_path = (repo_path or "").strip()
        if not repo_path:
            return []
        target_norm = os.path.realpath(repo_path)
        refs: List[Dict[str, Any]] = []
        for p in self._list_all_profiles_raw():
            if p.get("parse_error"):
                continue
            if exclude_profile_id and p["id"] == exclude_profile_id:
                continue
            other_repo = (p.get("ROOTFS_REPO") or "").strip()
            if not other_repo:
                continue
            if os.path.realpath(other_repo) != target_norm:
                continue
            owner = p.get("owner", "")
            vis = p.get("visibility", "public")
            is_other_private = (vis == "private" and bool(owner) and owner != (viewer_username or ""))
            refs.append({
                "owner": owner or "公共共享",
                "same_owner": bool(viewer_username and owner == viewer_username),
                "visibility": vis,
                "profile_id": "" if is_other_private else p["id"],
                "profile_name": "私有 Profile" if is_other_private else p["PROFILE_NAME"],
            })
        return refs

    def list_profiles(self, user: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        uname = user.get("username") if user else None
        all_profs = self._list_all_profiles_raw()
        visible: List[Dict[str, Any]] = []
        for p in all_profs:
            if uname is not None and not can_view_profile(p, uname):
                continue
            item = dict(p)
            item["can_edit"] = can_edit_profile(p, user) if user else False
            item["can_operate_repo"] = can_operate_repo(p, user) if user else False
            if item.get("ROOTFS_REPO") and not item.get("parse_error"):
                refs = self.check_repo_references(item["ROOTFS_REPO"], viewer_username=uname, exclude_profile_id=item["id"])
                item["repo_shared_others"] = [r for r in refs if not r["same_owner"]]
                item["repo_shared_count"] = len(refs)
            else:
                item["repo_shared_others"] = []
                item["repo_shared_count"] = 0
            visible.append(item)
        return visible

    def get_profile(self, profile_id: str, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if "/" in profile_id or "\\" in profile_id or ".." in profile_id:
            raise ValueError("非法的 Profile 标识")
        path = self.profiles_dir / profile_id
        if not path.is_file() or not path.name.endswith(".conf"):
            raise FileNotFoundError(f"Profile 不存在: {profile_id}")
        prof = parse_profile_file(path)
        if not prof.get("RELEASE_OUT_DIR_RAW"):
            prof["RELEASE_OUT_DIR"] = self.get_default_release_out_dir()
        if user is not None and not can_view_profile(prof, user.get("username")):
            raise PermissionError("无权访问该私有 Profile")
        prof["can_edit"] = can_edit_profile(prof, user) if user else False
        prof["can_operate_repo"] = can_operate_repo(prof, user) if user else False
        return prof

    def _render_profile_content(
        self,
        params: Dict[str, Any],
        profile_name: str,
        owner: str,
        existing: Optional[Dict[str, Any]] = None,
        is_admin: bool = True,
    ) -> Tuple[str, str]:
        """Render a complete, bash-safe Profile .local.conf and return (content, rootfs_repo)."""
        ex = existing or {}

        def _check_single_line(val: str, label: str) -> str:
            if any(c in val for c in ("\n", "\r", "\x00")):
                raise ValueError(f"字段 {label} 不允许包含换行或空字节")
            return val

        def _s(key: str, ex_key: str, default: str = "") -> str:
            if key in params and params[key] is not None:
                return _check_single_line(str(params[key]).strip(), key)
            return _check_single_line(str(ex.get(ex_key, default) or default).strip(), ex_key)

        def _check_safe_build_cmd(cmd: str, label: str) -> str:
            if not cmd:
                return ""
            if is_admin:
                return cmd
            if any(tok in cmd for tok in (";", "&", "|", "`", "$(", "${", ">", "<", "(", ")")):
                raise PermissionError(f"非管理员账号不允许在 {label} 中使用 shell 组合/注入元字符（仅允许简单编译命令如 ./build.sh kernel）")
            return cmd

        def _b_int(key: str, ex_key: str, default: int = 0) -> int:
            if key in params and params[key] is not None:
                val = params[key]
                if isinstance(val, bool):
                    return 1 if val else 0
                return 1 if str(val).strip() in ("1", "true", "True") else 0
            return 1 if str(ex.get(ex_key, default)).strip() == "1" else 0

        def _num(key: str, ex_key: str, default: int) -> int:
            raw = params.get(key) if (key in params and params[key] is not None and str(params[key]).strip() != "") else ex.get(ex_key, default)
            try:
                v = int(str(raw).strip())
                return v if v >= 0 else default
            except Exception:
                return default

        def _lines(key: str, ex_key: str) -> List[str]:
            if key in params and params[key] is not None:
                val = params[key]
                if isinstance(val, list):
                    raw_lines = [str(x) for x in val]
                else:
                    raw_lines = str(val).splitlines()
                cleaned = []
                for ln in raw_lines:
                    ln = ln.strip()
                    if not ln or ln.startswith("#"):
                        continue
                    if any(tok in ln for tok in ("\x00", "$(", "`")):
                        raise ValueError(f"{key} 规则中不允许包含命令替换字符")
                    cleaned.append(ln)
                return cleaned
            return list(ex.get(ex_key, []) or [])

        def _q(val: str) -> str:
            _check_single_line(val, "value")
            escaped = val.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
            return f'"{escaped}"'

        visibility = _s("visibility", "visibility", "public").lower()
        if visibility not in ("public", "private"):
            raise ValueError("可见性必须为 public 或 private")

        desc = _s("desc", "PROFILE_DESC", f"{profile_name} SDK 配置")
        chip = _s("chip_family", "CHIP_FAMILY", "rk3588")
        sdk_dir = _s("sdk_dir", "SDK_DIR", "")
        sdk_user = _s("sdk_user", "SDK_USER", "") if is_admin else str(ex.get("SDK_USER", "") or "").strip()
        rootfs_repo = _s("rootfs_repo", "ROOTFS_REPO", "")
        sdk_rootfs_out = _s("sdk_rootfs_out", "SDK_ROOTFS_OUT", "")
        sdk_kgit = _s("sdk_kernel_git_dir", "SDK_KERNEL_GIT_DIR", "")
        sdk_update_img = _s("sdk_update_img_path", "SDK_UPDATE_IMG_PATH", "")
        exp_kbranch = _s("expected_kernel_branch", "SDK_EXPECTED_KERNEL_BRANCH", "")
        exp_rbranch = _s("expected_repo_branch", "ROOTFS_EXPECTED_BRANCH", "")

        cmd_pre = _s("cmd_pre_build", "SDK_PRE_BUILD_CMD", "") if is_admin else str(ex.get("SDK_PRE_BUILD_CMD", "") or "").strip()
        cmd_uboot = _check_safe_build_cmd(_s("cmd_uboot", "SDK_BUILD_UBOOT_CMD", "./build.sh uboot"), "SDK_BUILD_UBOOT_CMD")
        cmd_kernel = _check_safe_build_cmd(_s("cmd_kernel", "SDK_BUILD_KERNEL_CMD", "./build.sh kernel"), "SDK_BUILD_KERNEL_CMD")
        cmd_kernel_multidtb = _check_safe_build_cmd(_s("cmd_kernel_multidtb", "SDK_BUILD_KERNEL_MULTIDTB_CMD", "./build.sh kernel_multidtb"), "SDK_BUILD_KERNEL_MULTIDTB_CMD")
        cmd_firmware = _check_safe_build_cmd(_s("cmd_firmware", "SDK_BUILD_FIRMWARE_CMD", "./build.sh firmware"), "SDK_BUILD_FIRMWARE_CMD")
        cmd_updateimg = _check_safe_build_cmd(_s("cmd_updateimg", "SDK_BUILD_UPDATEIMG_CMD", "./build.sh updateimg"), "SDK_BUILD_UPDATEIMG_CMD")
        cmd_post = _s("cmd_post_updateimg", "SDK_POST_UPDATEIMG_CMD", "") if is_admin else str(ex.get("SDK_POST_UPDATEIMG_CMD", "") or "").strip()

        ko_branch_map = _lines("ko_sync_branch_map", "KO_SYNC_BRANCH_MAP")
        ko_map = _lines("ko_sync_map", "KO_SYNC_MAP")
        ko_strict = _b_int("ko_sync_strict", "KO_SYNC_STRICT", 0)

        work_base = _s("work_base", "WORK_BASE", "/tmp/rootfs_kit_work") or "/tmp/rootfs_kit_work"
        release_out = _s("release_out_dir", "RELEASE_OUT_DIR", "")
        if not release_out and existing is None:
            release_out = self.get_default_release_out_dir()
        arch_upd = _b_int("archive_update_img", "ARCHIVE_UPDATE_IMG", 1)
        arch_rfs = _b_int("archive_rootfs_img", "ARCHIVE_ROOTFS_IMG", 0)
        warn_cnt = _num("archive_warn_count", "ARCHIVE_WARN_COUNT", 5)
        warn_gb = _num("archive_warn_free_gb", "ARCHIVE_WARN_FREE_GB", 50)
        lfs_mb = _num("lfs_auto_threshold_mb", "LFS_AUTO_THRESHOLD_MB", 2)

        default_board = _s("default_board", "DEFAULT_BOARD", "")
        board_ssh_opts = str(ex.get("BOARD_SSH_OPTS", "") or "").strip()
        board_def_root = str(ex.get("BOARD_DEFAULT_ROOT", "") or "").strip()
        board_san_mode = str(ex.get("BOARD_SANITIZE_MODE", "") or "").strip()

        if sdk_dir and not sdk_rootfs_out:
            sdk_rootfs_out = os.path.join(sdk_dir, "rockdev", "rootfs.ext4")
        if sdk_dir and not sdk_update_img:
            sdk_update_img = os.path.join(sdk_dir, "rockdev", "update.img")

        def _fmt_array(var_name: str, items: List[str]) -> str:
            if not items:
                return f"{var_name}=(\n)\n"
            inner = "".join(f"    {_q(x)}\n" for x in items)
            return f"{var_name}=(\n{inner})\n"

        extra_board_lines = ""
        if default_board:
            extra_board_lines += f"DEFAULT_BOARD={_q(default_board)}\n"
        if board_ssh_opts:
            extra_board_lines += f"BOARD_SSH_OPTS={_q(board_ssh_opts)}\n"
        if board_def_root:
            extra_board_lines += f"BOARD_DEFAULT_ROOT={_q(board_def_root)}\n"
        if board_san_mode:
            extra_board_lines += f"BOARD_SANITIZE_MODE={_q(board_san_mode)}\n"

        archive_key = str(ex.get("PROFILE_ARCHIVE_KEY", "") or "").strip()
        if not archive_key and owner and existing is None:
            owner_safe = re.sub(r"[^A-Za-z0-9._-]", "_", owner)
            name_safe = re.sub(r"[^A-Za-z0-9._-]", "_", profile_name)
            archive_key = f"{owner_safe}__{name_safe}"

        archive_key_line = f"PROFILE_ARCHIVE_KEY={_q(archive_key)}\n" if archive_key else ""

        content = (
            f"# 由 Web 控制台维护 (归属: {owner or '公共共享'}, 可见性: {visibility})\n\n"
            f"PROFILE_NAME={_q(profile_name)}\n"
            f"PROFILE_DESC={_q(desc)}\n"
            f"CHIP_FAMILY={_q(chip)}\n"
            f"PROFILE_VISIBILITY={_q(visibility)}\n"
            f"PROFILE_OWNER={_q(owner)}\n"
            f"{archive_key_line}\n"
            f"SDK_DIR={_q(sdk_dir)}\n"
            f"SDK_USER={_q(sdk_user)}\n"
            f"ROOTFS_REPO={_q(rootfs_repo)}\n"
            f"SDK_ROOTFS_OUT={_q(sdk_rootfs_out)}\n"
            f"SDK_KERNEL_GIT_DIR={_q(sdk_kgit)}\n"
            f"SDK_UPDATE_IMG_PATH={_q(sdk_update_img)}\n\n"
            f"SDK_EXPECTED_KERNEL_BRANCH={_q(exp_kbranch)}\n"
            f"ROOTFS_EXPECTED_BRANCH={_q(exp_rbranch)}\n\n"
            f"SDK_PRE_BUILD_CMD={_q(cmd_pre)}\n"
            f"SDK_BUILD_UBOOT_CMD={_q(cmd_uboot)}\n"
            f"SDK_BUILD_KERNEL_CMD={_q(cmd_kernel)}\n"
            f"SDK_BUILD_KERNEL_MULTIDTB_CMD={_q(cmd_kernel_multidtb)}\n"
            f"SDK_BUILD_FIRMWARE_CMD={_q(cmd_firmware)}\n"
            f"SDK_BUILD_UPDATEIMG_CMD={_q(cmd_updateimg)}\n"
            f"SDK_POST_UPDATEIMG_CMD={_q(cmd_post)}\n\n"
            + _fmt_array("KO_SYNC_BRANCH_MAP", ko_branch_map)
            + _fmt_array("KO_SYNC_MAP", ko_map)
            + f"KO_SYNC_STRICT={ko_strict}\n\n"
            + f"WORK_BASE={_q(work_base)}\n"
            + f"RELEASE_OUT_DIR={_q(release_out)}\n"
            + f"ARCHIVE_UPDATE_IMG={arch_upd}\n"
            + f"ARCHIVE_ROOTFS_IMG={arch_rfs}\n"
            + f"ARCHIVE_WARN_COUNT={warn_cnt}\n"
            + f"ARCHIVE_WARN_FREE_GB={warn_gb}\n"
            + f"LFS_AUTO_THRESHOLD_MB={lfs_mb}\n"
            + extra_board_lines
        )
        return content, rootfs_repo

    def create_profile(self, params: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
        raw_name = str(params.get("name") or "").strip()
        clean = re.sub(r"\.local\.conf$", "", raw_name, flags=re.I)
        clean = re.sub(r"\.conf$", "", clean, flags=re.I).strip()
        if not clean or not re.match(r"^[A-Za-z0-9._-]+$", clean):
            raise ValueError("Profile 名称仅允许字母、数字、点、下划线和连字符")

        owner = user["username"]
        owner_safe = re.sub(r"[^A-Za-z0-9._-]", "_", owner)
        # Namespace filename by creator so different accounts can freely use identical Profile names without collision or privacy leaks
        fname = f"u_{owner_safe}__{clean}.local.conf"
        target_path = self.profiles_dir / fname
        if target_path.exists():
            raise ValueError(f"您已创建过同名 Profile ({clean})，请更换名称或直接编辑已有配置")

        # Also block duplicate display name within the same user's own profiles
        for existing in self._list_all_profiles_raw():
            if existing.get("owner") == owner and existing.get("PROFILE_NAME") == clean:
                raise ValueError(f"您已创建过同名 Profile ({clean})，请更换名称或直接编辑已有配置")

        content, rootfs_repo = self._render_profile_content(
            params,
            profile_name=clean,
            owner=owner,
            existing=None,
            is_admin=(user.get("role") == "admin"),
        )
        self.write_config_file(f"profile:{fname}", content, user=user, allow_create=True, raw_text_edit=False)
        prof = self.get_profile(fname, user=user)
        refs = self.check_repo_references(rootfs_repo, viewer_username=owner, exclude_profile_id=fname) if rootfs_repo else []
        return {"profile": prof, "repo_references": refs}

    def update_profile(self, profile_id: str, params: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
        existing = self.get_profile(profile_id, user=user)
        if not can_edit_profile(existing, user):
            raise PermissionError("无权编辑该 Profile（仅创建者或管理员可编辑公开 Profile，私有 Profile 仅创建者可编辑）")

        new_vis = str(params.get("visibility") or existing.get("visibility", "public")).strip().lower()
        owner = existing.get("owner", "")
        if new_vis == "private" and not owner:
            # Converting a shared ownerless profile to private assigns ownership to the current editor
            owner = user["username"]

        profile_name = str(params.get("name") or existing.get("PROFILE_NAME") or "").strip()
        if not profile_name or any(c in profile_name for c in ("\n", "\r", "/", "\\", "`", "$")):
            raise ValueError("Profile 显示名称非法")

        # Prevent duplicate display name within the same owner's profiles
        if owner:
            for other in self._list_all_profiles_raw():
                if other.get("id") == profile_id:
                    continue
                if other.get("owner") == owner and other.get("PROFILE_NAME") == profile_name:
                    raise ValueError(f"您已存在另一个同名 Profile ({profile_name})，请换一个显示名称")

        content, rootfs_repo = self._render_profile_content(
            params,
            profile_name=profile_name,
            owner=owner,
            existing=existing,
            is_admin=(user.get("role") == "admin"),
        )
        wres = self.write_config_file(f"profile:{profile_id}", content, user=user, allow_create=False, raw_text_edit=False)
        prof = self.get_profile(profile_id, user=user)
        refs = self.check_repo_references(rootfs_repo, viewer_username=user["username"], exclude_profile_id=profile_id) if rootfs_repo else []
        return {"profile": prof, "repo_references": refs, "backup_path": wres.get("backup_path", "")}

    def delete_profile(self, profile_id: str, user: Dict[str, Any]) -> Dict[str, Any]:
        prof = self.get_profile(profile_id, user=user)
        if not can_edit_profile(prof, user):
            raise PermissionError("无权删除该 Profile（仅创建者或管理员可删除公开 Profile，私有 Profile 仅创建者可删除）")
        my_keys = {prof.get("profile_safe", ""), prof.get("PROFILE_NAME", "")}
        if prof.get("SDK_DIR"):
            lk = probe_resource_lock("sdk", prof["SDK_DIR"])
            if lk and (lk.get("PROFILE_KEY") or lk.get("PROFILE")) in my_keys:
                raise RuntimeError("该 Profile 正在执行构建任务，请等待任务结束或中止后再删除")
        if prof.get("ROOTFS_REPO"):
            lk = probe_resource_lock("repo", prof["ROOTFS_REPO"])
            if lk and (lk.get("PROFILE_KEY") or lk.get("PROFILE")) in my_keys:
                raise RuntimeError("该 Profile 正在占用数据仓执行任务，请等待任务结束或中止后再删除")
        path = Path(prof["file_path"])
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak = Path(f"{path}.bak.deleted_{stamp}")
        shutil.move(str(path), str(bak))
        chown_to_invoker(bak)
        return {"ok": True, "deleted": profile_id, "backup_path": str(bak)}

    def inspect_base_conf(self, repo_dir: str, sdk_user: str = "") -> Dict[str, Any]:
        info: Dict[str, Any] = {
            "exists": False,
            "path": "",
            "base_image": "",
            "resolved_path": "",
            "file_exists": False,
            "file_size_bytes": 0,
            "is_lfs_pointer": False,
            "base_sha256": "",
            "base_label": "",
            "raw_content": "",
            "remote_has_base": False,
            "remote_branch": "",
            "remote_base_image": "",
            "remote_base_author": "",
            "remote_base_date": "",
        }
        if not repo_dir or not os.path.isdir(repo_dir):
            return info
        conf_path = Path(repo_dir) / "base.conf"
        info["path"] = str(conf_path)
        if not conf_path.is_file():
            # Check if origin/<current_branch> already has base.conf created by another teammate
            eff_user = sdk_user or _default_sdk_user()
            try:
                p_br = run_as_user(eff_user, ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"], timeout=8)
                cur_br = p_br.stdout.strip() if p_br.returncode == 0 else ""
                if cur_br and cur_br != "HEAD":
                    rem_ref = f"origin/{cur_br}"
                    p_bc = run_as_user(eff_user, ["git", "-C", repo_dir, "show", f"{rem_ref}:base.conf"], timeout=8)
                    if p_bc.returncode == 0:
                        kv_r = self._parse_env_text(p_bc.stdout)
                        r_img = kv_r.get("BASE_IMAGE", "").strip()
                        if r_img:
                            info["remote_has_base"] = True
                            info["remote_branch"] = rem_ref
                            info["remote_base_image"] = r_img
                            p_meta = run_as_user(
                                eff_user,
                                ["git", "-C", repo_dir, "log", "-1", "--format=%an\t%ad", "--date=short", rem_ref, "--", "base.conf"],
                                timeout=8,
                            )
                            if p_meta.returncode == 0 and "\t" in p_meta.stdout:
                                au, dt = p_meta.stdout.strip().split("\t", 1)
                                info["remote_base_author"] = au.strip()
                                info["remote_base_date"] = dt.strip()
            except Exception:
                pass
            return info
        info["exists"] = True
        kv = self._parse_env_file(conf_path)
        try:
            info["raw_content"] = conf_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        base_img = kv.get("BASE_IMAGE", "").strip()
        info["base_image"] = base_img
        info["base_sha256"] = kv.get("BASE_SHA256", "").strip()
        info["base_label"] = kv.get("BASE_LABEL", "").strip()
        if base_img:
            resolved = base_img if os.path.isabs(base_img) else os.path.normpath(os.path.join(repo_dir, base_img))
            info["resolved_path"] = resolved
            if os.path.exists(resolved):
                info["file_exists"] = True
                try:
                    st = os.stat(resolved)
                    info["file_size_bytes"] = st.st_size
                    if os.path.isfile(resolved) and st.st_size < 1024:
                        head = Path(resolved).read_bytes()[:80]
                        if b"version https://git-lfs.github.com/spec/v1" in head:
                            info["is_lfs_pointer"] = True
                except Exception:
                    pass
        return info

    def update_base_conf(
        self,
        profile_id: str,
        base_image: str,
        base_label: str = "",
        base_sha256: str = "",
        auto_commit: bool = False,
        commit_msg: str = "",
        user: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        prof = self.get_profile(profile_id, user=user)
        if user is not None and not can_operate_repo(prof, user):
            raise PermissionError("无权修改该 Profile 关联数据仓的 base.conf")
        repo_dir = prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("该 Profile 未配置有效的 ROOTFS_REPO 目录")
        base_image = (base_image or "").strip()
        if not base_image or any(c in base_image for c in ("\n", "\r", "`", "$")):
            raise ValueError("底座路径 (BASE_IMAGE) 不能为空或包含非法字符")
        if auto_commit and user is not None:
            g_name = str(user.get("git_name") or "").strip()
            g_email = str(user.get("git_email") or "").strip()
            if not g_name or not g_email:
                raise ValueError("当前登录账号未设置 Git 姓名与邮箱，无法自动提交 base.conf，请先完善个人偏好设置。")

        lock_fd, _ = _acquire_brief_lock(
            "repo",
            repo_dir,
            {
                "PID": str(os.getpid()),
                "USER": (user.get("username") if user else prof["SDK_USER"]),
                "PROFILE": prof["PROFILE_NAME"],
                "PROFILE_KEY": prof["profile_safe"],
                "REPO_DIR": repo_dir,
                "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                "STAGE": "edit_base_conf",
            },
        )
        try:
            conf_path = Path(repo_dir) / "base.conf"
            backup_path = ""
            if conf_path.is_file() and not auto_commit:
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                bak = Path(f"{conf_path}.bak.{stamp}")
                shutil.copy2(str(conf_path), str(bak))
                chown_to_user(bak, prof["SDK_USER"])
                backup_path = str(bak)

            def _q(val: str) -> str:
                esc = val.replace("\\", "\\\\").replace('"', '\\"')
                return f'"{esc}"'

            lines = [
                "# 根文件系统底座配置（由 Web 控制台更新）",
                f"BASE_IMAGE={_q(base_image)}",
            ]
            if base_label.strip():
                lines.append(f"BASE_LABEL={_q(base_label.strip())}")
            if base_sha256.strip():
                lines.append(f"BASE_SHA256={_q(base_sha256.strip())}")
            content = "\n".join(lines) + "\n"

            tmp_out = conf_path.with_name("base.conf.tmp")
            tmp_out.write_text(content, encoding="utf-8")
            os.replace(str(tmp_out), str(conf_path))
            os.chmod(str(conf_path), 0o644)
            chown_to_user(conf_path, prof["SDK_USER"])

            committed = False
            commit_sha = ""
            if auto_commit:
                sdk_user = prof["SDK_USER"]
                g_name = str((user or {}).get("git_name") or sdk_user).strip()
                g_email = str((user or {}).get("git_email") or f"{sdk_user}@localhost").strip()
                msg = (commit_msg or "").strip() or f"chore(base): 更新底座配置 ({os.path.basename(base_image)})"
                run_as_user(sdk_user, ["git", "-C", repo_dir, "add", "--", "base.conf"], timeout=15)
                p_diff = run_as_user(sdk_user, ["git", "-C", repo_dir, "diff", "--cached", "--quiet", "--", "base.conf"], timeout=10)
                if p_diff.returncode != 0:
                    p_ci = run_as_user(
                        sdk_user,
                        ["git", "-C", repo_dir, "-c", f"user.name={g_name}", "-c", f"user.email={g_email}", "commit", "-m", msg, "--", "base.conf"],
                        timeout=30,
                    )
                    if p_ci.returncode != 0:
                        raise RuntimeError(f"base.conf 已保存，但自动 Git 提交失败: {(p_ci.stderr or p_ci.stdout).strip()}")
                    committed = True
                    p_sha = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--short", "HEAD"], timeout=10)
                    commit_sha = p_sha.stdout.strip()
            return {
                "ok": True,
                "base_info": self.inspect_base_conf(repo_dir),
                "backup_path": backup_path,
                "committed": committed,
                "commit_sha": commit_sha,
            }
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except Exception:
                pass

    def detect_kernel_multidtb_info(self, prof: Dict[str, Any]) -> Dict[str, Any]:
        """Detect whether the current SDK branch supports ./build.sh kernel_multidtb (HWDTB)."""
        sdk_dir = str(prof.get("SDK_DIR") or "").strip()
        cmd = str(prof.get("SDK_BUILD_KERNEL_MULTIDTB_CMD") or "./build.sh kernel_multidtb").strip()
        if not sdk_dir or not os.path.isdir(sdk_dir):
            return {"sdk_present": False, "supported": False, "board_multidtb": "", "cmd": cmd, "reason": "无 SDK 目录"}

        sdk_p = Path(sdk_dir)
        supported = False
        for cand in (sdk_p / "build.sh", sdk_p / "device" / "rockchip" / "common" / "build.sh"):
            try:
                if cand.is_file():
                    txt = cand.read_text(encoding="utf-8", errors="replace")
                    if re.search(r"\bkernel_multidtb\s*\)", txt):
                        supported = True
                        break
            except Exception:
                continue

        board_multidtb = ""
        bc = sdk_p / "device" / "rockchip" / ".BoardConfig.mk"
        try:
            if bc.is_file():
                btxt = bc.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"^\s*(?:export\s+)?RK_KERNEL_MULTIDTB\s*=\s*([^\s#]+)", btxt, re.M)
                if m:
                    board_multidtb = m.group(1).strip().strip('"').strip("'")
        except Exception:
            pass

        if supported:
            reason = f"当前 SDK 支持 {cmd}" + (f" (BoardConfig: {board_multidtb})" if board_multidtb else "")
        else:
            reason = "当前 SDK/分支的 build.sh 未检测到 kernel_multidtb 目标"

        return {
            "sdk_present": True,
            "supported": supported,
            "board_multidtb": board_multidtb,
            "cmd": cmd,
            "reason": reason,
        }

    def get_profile_detail(self, profile_id: str, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        kernel_git = inspect_git_repo(prof.get("SDK_KERNEL_GIT_DIR", ""), sdk_user)
        repo_git = inspect_git_repo(prof.get("ROOTFS_REPO", ""), sdk_user)
        base_info = self.inspect_base_conf(prof.get("ROOTFS_REPO", ""), sdk_user=sdk_user)
        ko_preview = self.preview_ko_rules(profile_id, user=user)
        ko_detected = self.detect_active_wifi_ko(prof, base_info=base_info)
        firmware_info = self.detect_firmware_logo_info(prof)
        kernel_multidtb_info = self.detect_kernel_multidtb_info(prof)
        sdk_lock = probe_resource_lock("sdk", prof.get("SDK_DIR", ""))
        repo_lock = probe_resource_lock("repo", prof.get("ROOTFS_REPO", ""))
        viewer = user.get("username") if user else None
        repo_refs = self.check_repo_references(prof.get("ROOTFS_REPO", ""), viewer_username=viewer, exclude_profile_id=profile_id)
        return {
            "profile": prof,
            "kernel_git": kernel_git,
            "repo_git": repo_git,
            "base_info": base_info,
            "ko_preview": ko_preview,
            "ko_detected": ko_detected,
            "firmware_info": firmware_info,
            "kernel_multidtb_info": kernel_multidtb_info,
            "repo_references": repo_refs,
            "locks": {
                "sdk": sdk_lock,
                "repo": repo_lock,
            },
        }

    def git_fetch(
        self,
        profile_id: str,
        kind: str,
        user: Optional[Dict[str, Any]] = None,
        git_user: str = "",
        git_password: str = "",
    ) -> Dict[str, Any]:
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user
        if kind == "kernel":
            repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "")
            lock_kind, lock_target = "sdk", prof.get("SDK_DIR", "")
        else:
            repo_dir = prof.get("ROOTFS_REPO", "")
            lock_kind, lock_target = "repo", repo_dir
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError(f"仓库目录不存在: {repo_dir}")

        lock_fd = -1
        secret_dir = None
        if lock_target:
            lock_fd, _ = _acquire_brief_lock(
                lock_kind,
                lock_target,
                {
                    "PID": str(os.getpid()),
                    "USER": actor,
                    "PROFILE": prof["PROFILE_NAME"],
                    "PROFILE_KEY": prof["profile_safe"],
                    "SDK_DIR": prof.get("SDK_DIR", ""),
                    "REPO_DIR": prof.get("ROOTFS_REPO", ""),
                    "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "STAGE": f"git_fetch_{kind}",
                },
            )
        try:
            env_extra: Dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
            if kind == "repo":
                env_extra["GIT_LFS_SKIP_SMUDGE"] = "1"
            if git_password:
                secret_dir = Path(tempfile.mkdtemp(prefix="rk_fetch_sec_", dir="/tmp"))
                askpass = write_git_askpass_script(secret_dir, sdk_user, git_user, git_password)
                env_extra["GIT_ASKPASS"] = str(askpass)

            rewrite_args = git_rewrite_cli_args(self.get_git_url_rewrites())
            p = run_as_user(sdk_user, ["git", *rewrite_args, "-C", repo_dir, "fetch", "--prune", "origin"], env_extra=env_extra, timeout=90)
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "").strip()
                raise RuntimeError(f"git fetch origin 失败: {err or '认证失败或远端不可达'}")
            return {
                "ok": True,
                "kind": kind,
                "output": (p.stdout + "\n" + p.stderr).strip(),
                "git": inspect_git_repo(repo_dir, sdk_user),
            }
        finally:
            if secret_dir:
                shutil.rmtree(str(secret_dir), ignore_errors=True)
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except Exception:
                    pass

    def git_pull(
        self,
        profile_id: str,
        kind: str,
        user: Optional[Dict[str, Any]] = None,
        git_user: str = "",
        git_password: str = "",
    ) -> Dict[str, Any]:
        """Safe fast-forward pull (`git pull --ff-only`) so dirty/diverged trees are never mangled."""
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user
        if kind == "kernel":
            repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "")
            lock_kind, lock_target = "sdk", prof.get("SDK_DIR", "")
        else:
            repo_dir = prof.get("ROOTFS_REPO", "")
            lock_kind, lock_target = "repo", repo_dir
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError(f"仓库目录不存在: {repo_dir}")

        lock_fd = -1
        secret_dir = None
        if lock_target:
            lock_fd, _ = _acquire_brief_lock(
                lock_kind,
                lock_target,
                {
                    "PID": str(os.getpid()),
                    "USER": actor,
                    "PROFILE": prof["PROFILE_NAME"],
                    "PROFILE_KEY": prof["profile_safe"],
                    "SDK_DIR": prof.get("SDK_DIR", ""),
                    "REPO_DIR": prof.get("ROOTFS_REPO", ""),
                    "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "STAGE": f"git_pull_{kind}",
                },
            )
        try:
            p_br = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
            cur_branch = (p_br.stdout or "").strip()
            if p_br.returncode != 0 or not cur_branch or cur_branch == "HEAD":
                raise RuntimeError("当前处于分离头指针（detached HEAD）状态，请先切换到具体分支后再拉取。")

            p_before = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--short", "HEAD"], timeout=10)
            before_sha = (p_before.stdout or "").strip()

            p_up = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=10)
            has_upstream = (p_up.returncode == 0 and bool((p_up.stdout or "").strip()))

            env_extra: Dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
            if kind == "repo":
                env_extra["GIT_LFS_SKIP_SMUDGE"] = "1"
            if git_password:
                secret_dir = Path(tempfile.mkdtemp(prefix="rk_pull_sec_", dir="/tmp"))
                askpass = write_git_askpass_script(secret_dir, sdk_user, git_user, git_password)
                env_extra["GIT_ASKPASS"] = str(askpass)

            rewrite_args = git_rewrite_cli_args(self.get_git_url_rewrites())
            pull_cmd = ["git", *rewrite_args, "-C", repo_dir, "pull", "--ff-only"]
            if not has_upstream:
                pull_cmd.extend(["origin", cur_branch])

            p = run_as_user(sdk_user, pull_cmd, env_extra=env_extra, timeout=120)
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "").strip()
                if any(k in err.lower() for k in ("not possible to fast-forward", "divergent branches", "would be overwritten", "local changes")):
                    raise RuntimeError(f"无法安全快进合并（存在本地改动冲突或分支分叉，已中止，请到终端处理）：{err}")
                raise RuntimeError(f"git pull --ff-only 失败: {err or '认证失败或远端不可达'}")

            p_after = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--short", "HEAD"], timeout=10)
            after_sha = (p_after.stdout or "").strip()
            return {
                "ok": True,
                "kind": kind,
                "branch": cur_branch,
                "before_sha": before_sha,
                "after_sha": after_sha,
                "updated": bool(before_sha and after_sha and before_sha != after_sha),
                "output": (p.stdout + "\n" + p.stderr).strip(),
                "git": inspect_git_repo(repo_dir, sdk_user),
            }
        finally:
            if secret_dir:
                shutil.rmtree(str(secret_dir), ignore_errors=True)
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except Exception:
                    pass

    def git_push(
        self,
        profile_id: str,
        kind: str = "repo",
        user: Optional[Dict[str, Any]] = None,
        git_user: str = "",
        git_password: str = "",
    ) -> Dict[str, Any]:
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        prof = self.get_profile(profile_id, user=user)
        if user is not None and not can_operate_repo(prof, user):
            raise PermissionError("无权推送该 Profile 关联的仓库")
        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user
        if kind == "kernel":
            repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "")
            lock_kind, lock_target = "sdk", prof.get("SDK_DIR", "")
        else:
            repo_dir = prof.get("ROOTFS_REPO", "")
            lock_kind, lock_target = "repo", repo_dir
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError(f"仓库目录不存在: {repo_dir}")

        lock_fd = -1
        secret_dir = None
        if lock_target:
            lock_fd, _ = _acquire_brief_lock(
                lock_kind,
                lock_target,
                {
                    "PID": str(os.getpid()),
                    "USER": actor,
                    "PROFILE": prof["PROFILE_NAME"],
                    "PROFILE_KEY": prof["profile_safe"],
                    "SDK_DIR": prof.get("SDK_DIR", ""),
                    "REPO_DIR": prof.get("ROOTFS_REPO", ""),
                    "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "STAGE": f"git_push_{kind}",
                },
            )
        try:
            env_extra: Dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
            if git_password:
                secret_dir = Path(tempfile.mkdtemp(prefix="rk_push_sec_", dir="/tmp"))
                askpass = write_git_askpass_script(secret_dir, sdk_user, git_user, git_password)
                env_extra["GIT_ASKPASS"] = str(askpass)

            rewrite_args = git_rewrite_cli_args(self.get_git_url_rewrites())
            p_up = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=10)
            git_safe = ["git", *rewrite_args, "-c", "lfs.activitytimeout=600", "-c", "lfs.concurrenttransfers=1", "-c", "http.postBuffer=524288000", "-C", repo_dir]
            cmd = (git_safe + ["push"]) if (p_up.returncode == 0 and p_up.stdout.strip()) else (git_safe + ["push", "-u", "origin", "HEAD"])
            p = run_as_user(sdk_user, cmd, env_extra=env_extra, timeout=900)
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "").strip()
                raise RuntimeError(f"git push 失败: {err or '认证失败或远端不可达'}")
            return {
                "ok": True,
                "kind": kind,
                "output": (p.stdout + "\n" + p.stderr).strip(),
                "git": inspect_git_repo(repo_dir, sdk_user),
            }
        finally:
            if secret_dir:
                shutil.rmtree(str(secret_dir), ignore_errors=True)
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except Exception:
                    pass

    def git_create_branch(
        self,
        profile_id: str,
        kind: str,
        new_branch: str,
        base_ref: str = "",
        user: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        new_branch = (new_branch or "").strip()
        base_ref = (base_ref or "").strip()
        if not new_branch or not re.match(r"^[A-Za-z0-9._/-]+$", new_branch) or ".." in new_branch or new_branch.startswith("/") or new_branch.endswith("/"):
            raise ValueError("新分支名不合法（仅允许字母、数字、点、下划线、连字符与斜杠，且不能含 ..）")
        if base_ref and any(c in base_ref for c in (" ", "\n", "\r", ";", "&", "|", "$", "`")):
            raise ValueError("起点引用格式非法")

        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user
        if kind == "kernel":
            repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "")
            lock_kind, lock_target = "sdk", prof.get("SDK_DIR", "")
        else:
            repo_dir = prof.get("ROOTFS_REPO", "")
            lock_kind, lock_target = "repo", repo_dir
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError(f"仓库目录不存在: {repo_dir}")

        lock_fd = -1
        if lock_target:
            lock_fd, _ = _acquire_brief_lock(
                lock_kind,
                lock_target,
                {
                    "PID": str(os.getpid()),
                    "USER": actor,
                    "PROFILE": prof["PROFILE_NAME"],
                    "PROFILE_KEY": prof["profile_safe"],
                    "SDK_DIR": prof.get("SDK_DIR", ""),
                    "REPO_DIR": prof.get("ROOTFS_REPO", ""),
                    "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "STAGE": f"git_create_branch_{kind}",
                },
            )
        try:
            p_st = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "status", "--porcelain"], timeout=15)
            dirty = [ln for ln in p_st.stdout.splitlines() if ln.strip()]
            if dirty:
                raise RuntimeError(f"仓库存在 {len(dirty)} 项未提交改动，已阻止新建并切换分支，请先处理工作区。")

            env_extra = {"GIT_LFS_SKIP_SMUDGE": "1"} if kind == "repo" else {}
            cmd = ["git", "-C", repo_dir, "checkout", "-b", new_branch]
            if base_ref:
                cmd.append(base_ref)
            p = run_as_user(sdk_user, cmd, env_extra=env_extra, timeout=60)
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "").strip()
                raise RuntimeError(f"创建新分支失败: {err}")
            return {
                "ok": True,
                "kind": kind,
                "branch": new_branch,
                "base_ref": base_ref or "HEAD",
                "git": inspect_git_repo(repo_dir, sdk_user),
            }
        finally:
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except Exception:
                    pass

    def get_git_log(
        self,
        profile_id: str,
        kind: str = "repo",
        limit: int = 30,
        user: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        limit = max(1, min(int(limit or 30), 100))
        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "") if kind == "kernel" else prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            return {"kind": kind, "commits": []}

        fmt = "%H%x1f%h%x1f%ci%x1f%an%x1f%ae%x1f%D%x1f%s%x1f%B%x1e"
        p = run_as_user(sdk_user, ["git", "-C", repo_dir, "log", f"-n{limit}", f"--format={fmt}"], timeout=15)
        if p.returncode != 0:
            return {"kind": kind, "commits": [], "error": p.stderr.strip()}
        commits = []
        for rec in p.stdout.split("\x1e"):
            rec = rec.lstrip("\r\n")
            if not rec:
                continue
            parts = rec.split("\x1f", 7)
            if len(parts) < 7:
                continue
            subject = parts[6].strip()
            raw_msg = parts[7].replace("\r\n", "\n").strip() if len(parts) >= 8 else subject
            first_line = raw_msg.splitlines()[0].strip() if raw_msg else subject
            commits.append({
                "sha": parts[0],
                "short_sha": parts[1],
                "date": parts[2],
                "author_name": parts[3],
                "author_email": parts[4],
                "refs": parts[5],
                "subject": first_line or subject,
                "message": raw_msg or subject,
            })
        return {"kind": kind, "commits": commits}

    def get_git_commit_diff(
        self,
        profile_id: str,
        sha: str,
        kind: str = "repo",
        user: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        sha = (sha or "").strip()
        if not sha or not re.match(r"^[A-Za-z0-9._/~^-]+$", sha):
            raise ValueError("非法的 commit 引用")
        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "") if kind == "kernel" else prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("仓库目录不存在")

        p_meta = run_as_user(
            sdk_user,
            ["git", "-C", repo_dir, "show", "-s", "--format=%H%x1f%h%x1f%ci%x1f%an%x1f%ae%x1f%B", sha],
            timeout=10,
        )
        if p_meta.returncode != 0:
            raise RuntimeError(f"读取提交失败: {p_meta.stderr.strip()}")
        parts = p_meta.stdout.split("\x1f", 5)

        p_stat = run_as_user(sdk_user, ["git", "-C", repo_dir, "show", "--shortstat", "--format=", sha], timeout=15)
        p_files = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "diff-tree", "--no-commit-id", "--name-status", "-r", "--root", sha], timeout=15)
        files = []
        added = modified = deleted = 0
        for ln in p_files.stdout.splitlines():
            if not ln.strip():
                continue
            segs = ln.split("\t")
            st = segs[0] if segs else "M"
            fpath = segs[-1] if len(segs) >= 2 else ln
            if st.startswith("A"):
                added += 1
            elif st.startswith("D"):
                deleted += 1
            else:
                modified += 1
            if len(files) < 150:
                files.append({"status": st, "path": fpath})
        return {
            "sha": parts[0] if len(parts) > 0 else sha,
            "short_sha": parts[1] if len(parts) > 1 else sha[:7],
            "date": parts[2] if len(parts) > 2 else "",
            "author_name": parts[3] if len(parts) > 3 else "",
            "author_email": parts[4] if len(parts) > 4 else "",
            "message": parts[5].strip() if len(parts) > 5 else "",
            "shortstat": p_stat.stdout.strip(),
            "added": added,
            "modified": modified,
            "deleted": deleted,
            "total_files": added + modified + deleted,
            "files": files,
        }

    @staticmethod
    def _is_base_candidate_file(rel_path: str) -> bool:
        base_name = os.path.basename(rel_path).lower()
        non_rootfs = {
            "resource.img",
            "boot.img",
            "uboot.img",
            "trust.img",
            "misc.img",
            "recovery.img",
            "parameter.img",
            "oem.img",
            "userdata.img",
        }
        if base_name in non_rootfs:
            return False
        return base_name.endswith((".7z", ".img", ".ext4", ".img.zst", ".ext4.zst"))

    @staticmethod
    def _parse_env_text(text: str) -> Dict[str, str]:
        """Parse KEY=VALUE env text, properly supporting multi-line quoted values like COMMIT_MESSAGE."""
        kv: Dict[str, str] = {}
        cur_key: Optional[str] = None
        cur_quote: str = ""
        cur_lines: List[str] = []

        for raw in (text or "").splitlines():
            if cur_key is not None:
                stripped_r = raw.rstrip("\r")
                if stripped_r.endswith(cur_quote) and not stripped_r.endswith("\\" + cur_quote):
                    cur_lines.append(stripped_r[:-1])
                    kv[cur_key] = "\n".join(cur_lines)
                    cur_key = None
                    cur_quote = ""
                    cur_lines = []
                else:
                    cur_lines.append(stripped_r)
                continue

            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v_raw = raw.split("=", 1)
            k = k.strip()
            if not k or k.startswith("#"):
                continue
            v = v_raw.lstrip(" \t").rstrip("\r")
            if v and v[0] in ('"', "'"):
                q = v[0]
                v_rstripped = v.rstrip(" \t")
                if len(v_rstripped) >= 2 and v_rstripped[-1] == q and not v_rstripped.endswith("\\" + q):
                    kv[k] = v_rstripped[1:-1]
                else:
                    # Multi-line quoted value continues onto subsequent lines
                    cur_key = k
                    cur_quote = q
                    cur_lines = [v[1:]]
            else:
                kv[k] = v.strip()

        if cur_key is not None:
            kv[cur_key] = "\n".join(cur_lines)
        return kv

    def inspect_repo_base_branches(self, profile_id: str, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Inspect all local & remote branches of ROOTFS_REPO to show which branches have base.conf initialized."""
        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        repo_dir = prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("当前 Profile 未配置有效的 ROOTFS_REPO 目录")

        p_head = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
        if p_head.returncode != 0:
            raise RuntimeError("ROOTFS_REPO 不是有效的 Git 仓库")
        current_branch = p_head.stdout.strip()

        p_dirty = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "status", "--porcelain"], timeout=15)
        dirty_count = len([ln for ln in p_dirty.stdout.splitlines() if ln.strip()])

        fmt = "%(refname)\t%(refname:short)\t%(objectname:short)\t%(committerdate:short)\t%(subject)"
        p_refs = run_as_user(
            sdk_user,
            ["git", "-C", repo_dir, "for-each-ref", "--sort=-committerdate", f"--format={fmt}", "refs/heads", "refs/remotes/origin"],
            timeout=20,
        )
        branch_map: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        for ln in p_refs.stdout.splitlines():
            parts = ln.split("\t", 4)
            if len(parts) < 5:
                continue
            full_ref, short_ref, sha, dt, subj = parts
            if full_ref == "refs/remotes/origin/HEAD" or short_ref == "origin/HEAD":
                continue
            is_local = full_ref.startswith("refs/heads/")
            if is_local:
                bname = full_ref[len("refs/heads/"):]
            elif full_ref.startswith("refs/remotes/origin/"):
                bname = full_ref[len("refs/remotes/origin/"):]
            else:
                continue

            if bname not in branch_map:
                order.append(bname)
                branch_map[bname] = {
                    "name": bname,
                    "ref": bname if is_local else f"origin/{bname}",
                    "is_current": (bname == current_branch),
                    "has_local": is_local,
                    "has_remote": not is_local,
                    "commit": sha,
                    "date": dt,
                    "subject": subj,
                }
            else:
                item = branch_map[bname]
                if is_local:
                    item["has_local"] = True
                    item["ref"] = bname
                    item["commit"] = sha
                    item["date"] = dt
                    item["subject"] = subj
                else:
                    item["has_remote"] = True

        branches: List[Dict[str, Any]] = []
        with_base = 0
        without_base = 0

        for bname in order:
            item = branch_map[bname]
            ref = item["ref"]
            p_tree = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "ls-tree", "--name-only", ref], timeout=10)
            top_names = [x.strip() for x in p_tree.stdout.splitlines() if x.strip()]
            top_set = set(top_names)

            has_base = "base.conf" in top_set
            has_ko = "ko_sync.conf" in top_set
            has_overlay = "overlay" in top_set
            base_image = ""
            base_sha256 = ""
            base_label = ""
            base_source_commit = ""
            needs_pull_base = False
            remote_base_author = ""
            remote_base_date = ""
            if has_base:
                p_bc = run_as_user(sdk_user, ["git", "-C", repo_dir, "show", f"{ref}:base.conf"], timeout=10)
                if p_bc.returncode == 0:
                    kv = self._parse_env_text(p_bc.stdout)
                    base_image = kv.get("BASE_IMAGE", "")
                    base_sha256 = kv.get("BASE_SHA256", "")
                    base_label = kv.get("BASE_LABEL", "")
                    base_source_commit = kv.get("BASE_SOURCE_COMMIT", "")
                if not base_image:
                    has_base = False
            elif item.get("has_local") and item.get("has_remote"):
                # Local branch lacks base.conf — check if origin/<branch> already has one from another user!
                rem_ref = f"origin/{bname}"
                p_rbc = run_as_user(sdk_user, ["git", "-C", repo_dir, "show", f"{rem_ref}:base.conf"], timeout=10)
                if p_rbc.returncode == 0:
                    kv_r = self._parse_env_text(p_rbc.stdout)
                    if kv_r.get("BASE_IMAGE"):
                        has_base = True
                        needs_pull_base = True
                        base_image = kv_r.get("BASE_IMAGE", "")
                        base_sha256 = kv_r.get("BASE_SHA256", "")
                        base_label = kv_r.get("BASE_LABEL", "")
                        base_source_commit = kv_r.get("BASE_SOURCE_COMMIT", "")
                        p_rm = run_as_user(
                            sdk_user,
                            ["git", "-C", repo_dir, "log", "-1", "--format=%an\t%ad", "--date=short", rem_ref, "--", "base.conf"],
                            timeout=8,
                        )
                        if p_rm.returncode == 0 and "\t" in p_rm.stdout:
                            au, dt = p_rm.stdout.strip().split("\t", 1)
                            remote_base_author = au.strip()
                            remote_base_date = dt.strip()

            candidates = [f for f in top_names if self._is_base_candidate_file(f)]
            if "base" in top_set:
                p_base_dir = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "ls-tree", "--name-only", ref, "base/"], timeout=10)
                for bf in p_base_dir.stdout.splitlines():
                    bf = bf.strip()
                    if bf and self._is_base_candidate_file(bf):
                        candidates.append(bf)

            if has_base:
                with_base += 1
            else:
                without_base += 1

            item.update({
                "has_base": has_base,
                "needs_pull_base": needs_pull_base,
                "remote_base_author": remote_base_author,
                "remote_base_date": remote_base_date,
                "base_image": base_image,
                "base_sha256": base_sha256,
                "base_label": base_label,
                "base_source_commit": base_source_commit,
                "has_ko_conf": has_ko,
                "has_overlay": has_overlay,
                "candidate_files": candidates[:8],
            })
            branches.append(item)

        # Put current branch at the top, keep rest sorted by committerdate desc
        branches.sort(key=lambda b: (0 if b["is_current"] else 1))

        # Detect whether origin requires HTTP auth (including SSH remotes temporarily rewritten to Gitea HTTP)
        p_rem = run_as_user(sdk_user, ["git", "-C", repo_dir, "remote", "get-url", "origin"], timeout=5)
        remote_url = p_rem.stdout.strip() if p_rem.returncode == 0 else ""
        eff_remote_url, remote_rewritten = rewrite_git_url(remote_url, self.get_git_url_rewrites())
        remote_is_http = eff_remote_url.startswith(("http://", "https://"))
        remote_rewritten_http = bool(remote_rewritten and remote_is_http)
        remote_user = ""
        if remote_is_http:
            try:
                parsed = urllib.parse.urlparse(eff_remote_url)
                remote_user = urllib.parse.unquote(parsed.username or "")
            except Exception:
                remote_user = ""
        p_cred = run_as_user(sdk_user, ["git", "-C", repo_dir, "config", "--get", "credential.helper"], timeout=5)
        has_credential_helper = bool(p_cred.returncode == 0 and p_cred.stdout.strip())

        return {
            "repo_dir": repo_dir,
            "current_branch": current_branch,
            "dirty_count": dirty_count,
            "total": len(branches),
            "with_base": with_base,
            "without_base": without_base,
            "remote_url": remote_url,
            "remote_is_http": remote_is_http,
            "remote_rewritten_http": remote_rewritten_http,
            "remote_user": remote_user,
            "has_credential_helper": has_credential_helper,
            "lfs_cache": self.inspect_lfs_cache(repo_dir),
            "branches": branches,
        }

    @staticmethod
    def inspect_lfs_cache(repo_dir: str) -> Dict[str, Any]:
        """Compute local .git/lfs/objects disk usage & file count quickly."""
        obj_dir = os.path.join(repo_dir, ".git", "lfs", "objects")
        total_bytes = 0
        count = 0
        if os.path.isdir(obj_dir):
            stack = [obj_dir]
            while stack:
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                count += 1
                                try:
                                    total_bytes += entry.stat(follow_symlinks=False).st_size
                                except OSError:
                                    pass
                except OSError:
                    pass
        return {"total_bytes": total_bytes, "object_count": count}

    def prune_lfs_cache(
        self,
        profile_id: str,
        user: Optional[Dict[str, Any]] = None,
        git_user: str = "",
        git_password: str = "",
    ) -> Dict[str, Any]:
        """Run safe `git lfs prune` (only deletes old local objects already pushed to remote & not needed by HEAD)."""
        prof = self.get_profile(profile_id, user=user)
        if user is not None and not can_operate_repo(prof, user):
            raise PermissionError("无权清理该 Profile 关联数据仓的 LFS 缓存")
        repo_dir = prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("当前 Profile 未配置有效的 ROOTFS_REPO 目录")
        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user

        lock_fd, _ = _acquire_brief_lock(
            "repo",
            repo_dir,
            {
                "PID": str(os.getpid()),
                "USER": actor,
                "PROFILE": prof["PROFILE_NAME"],
                "PROFILE_KEY": prof["profile_safe"],
                "REPO_DIR": repo_dir,
                "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                "STAGE": "lfs_prune",
            },
        )
        secret_dir = None
        try:
            env_extra: Dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
            if git_password:
                secret_dir = Path(tempfile.mkdtemp(prefix="rk_lfs_prune_", dir="/tmp"))
                askpass = write_git_askpass_script(secret_dir, sdk_user, git_user, git_password)
                env_extra["GIT_ASKPASS"] = str(askpass)
            rewrite_args = git_rewrite_cli_args(self.get_git_url_rewrites())
            before = self.inspect_lfs_cache(repo_dir)
            p = run_as_user(sdk_user, ["git", *rewrite_args, "-C", repo_dir, "lfs", "prune"], env_extra=env_extra, timeout=300)
            after = self.inspect_lfs_cache(repo_dir)
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "").strip()
                raise RuntimeError(f"git lfs prune 失败: {err}")
            freed = max(0, before["total_bytes"] - after["total_bytes"])
            return {
                "ok": True,
                "before": before,
                "after": after,
                "freed_bytes": freed,
                "output": (p.stdout + "\n" + p.stderr).strip(),
            }
        finally:
            if secret_dir:
                shutil.rmtree(str(secret_dir), ignore_errors=True)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except Exception:
                pass

    KO_PRESET_DEFS: List[Dict[str, Any]] = [
        {
            "id": "wifi_brcmf",
            "name": "WiFi · Broadcom brcmfmac 驱动",
            "desc": "适用于 brcmutil.ko + brcmfmac.ko 方案（RK3588 / RK3568 通用，放 /root/）",
            "mode": "rules",
            "rules": [
                {"src": "kernel/drivers/net/wireless/broadcom/brcm80211/brcmutil/brcmutil.ko", "dst": "/root/brcmutil.ko"},
                {"src": "kernel/drivers/net/wireless/broadcom/brcm80211/brcmfmac/brcmfmac.ko", "dst": "/root/brcmfmac.ko"},
            ],
        },
        {
            "id": "wifi_dhd",
            "name": "WiFi · DHD 驱动 (dhd-cyw43430)",
            "desc": "适用于 rockchip_wlan/dhd-cyw43430.ko 方案（RK3568 / RK3588 通用，放 /root/）",
            "mode": "rules",
            "rules": [
                {"src": "kernel/drivers/net/wireless/rockchip_wlan/dhd-cyw43430/dhd-cyw43430.ko", "dst": "/root/dhd-cyw43430.ko"},
            ],
        },
        {
            "id": "wifi_cyw43438",
            "name": "WiFi · Infineon CYW43438 驱动",
            "desc": "适用于 rockchip_wlan/infineon/cyw43438.ko 方案（放 /root/）",
            "mode": "rules",
            "rules": [
                {"src": "kernel/drivers/net/wireless/rockchip_wlan/infineon/cyw43438/cyw43438.ko", "dst": "/root/cyw43438.ko"},
            ],
        },
        {
            "id": "wifi_aic8800",
            "name": "WiFi6 · AIC8800 驱动 (3 模块)",
            "desc": "适用于 aic8800_bsp / aic8800_btlpm / aic8800_fdrv（放 /root/）",
            "mode": "rules",
            "rules": [
                {"src": "kernel/drivers/net/wireless/aic8800/aic8800_bsp/aic8800_bsp.ko", "dst": "/root/aic8800_bsp.ko"},
                {"src": "kernel/drivers/net/wireless/aic8800/aic8800_btlpm/aic8800_btlpm.ko", "dst": "/root/aic8800_btlpm.ko"},
                {"src": "kernel/drivers/net/wireless/aic8800/aic8800_fdrv/aic8800_fdrv.ko", "dst": "/root/aic8800_fdrv.ko"},
            ],
        },
        {
            "id": "none",
            "name": "无独立 .ko（WiFi 内核 built-in / 显式跳过）",
            "desc": "写入 NONE，明确告知工具本分支不需要同步任何独立 .ko 模块",
            "mode": "none",
            "rules": [],
        },
    ]

    @classmethod
    def _preset_by_id(cls, preset_id: str) -> Optional[Dict[str, Any]]:
        for p in cls.KO_PRESET_DEFS:
            if p["id"] == preset_id:
                return p
        return None

    def detect_active_wifi_ko(
        self,
        prof: Dict[str, Any],
        base_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Auto-detect which WiFi .ko driver is active on the current Kernel & ROOTFS branches.

        Combines 3 fast read-only signals (~5-15ms total):
          1. SDK Kernel defconfig (reflects current checked-out Kernel branch even BEFORE compiling)
          2. SDK Kernel modules.order (reflects last compiled .ko modules; detects stale kernel build)
          3. ROOTFS /etc/rc.local (from overlay/, base.conf .img, or rockdev/rootfs.ext4 via debugfs)
        """
        sdk_dir = prof.get("SDK_DIR", "")
        kgit = prof.get("SDK_KERNEL_GIT_DIR", "") or (os.path.join(sdk_dir, "kernel") if sdk_dir else "")
        repo_dir = prof.get("ROOTFS_REPO", "")
        if base_info is None and repo_dir:
            base_info = self.inspect_base_conf(repo_dir)

        evidence: Dict[str, Any] = {
            "defconfig": {"detected": "", "file": "", "signals": []},
            "modules_order": {"detected": "", "modules": []},
            "rc_local": {"detected": "", "source": "", "insmods": []},
        }

        # --- Signal 1: Kernel defconfig (current branch source config) ---
        if kgit and os.path.isdir(kgit):
            defconfig_name = "rockchip_linux_defconfig"
            bc_mk = os.path.join(sdk_dir, "device", "rockchip", ".BoardConfig.mk") if sdk_dir else ""
            if bc_mk and os.path.isfile(bc_mk):
                try:
                    for ln in Path(bc_mk).read_text(encoding="utf-8", errors="ignore").splitlines():
                        m = re.match(r"^\s*(?:export\s+)?RK_KERNEL_DEFCONFIG\s*=\s*([^\s#]+)", ln)
                        if m and m.group(1).strip():
                            defconfig_name = m.group(1).strip().strip('"').strip("'")
                except OSError:
                    pass
            defconfig_path = ""
            for arch in ("arm64", "arm"):
                cand = os.path.join(kgit, "arch", arch, "configs", defconfig_name)
                if os.path.isfile(cand):
                    defconfig_path = cand
                    break
            if defconfig_path:
                evidence["defconfig"]["file"] = os.path.relpath(defconfig_path, sdk_dir) if sdk_dir else defconfig_name
                cfg_map: Dict[str, str] = {}
                try:
                    for raw in Path(defconfig_path).read_text(encoding="utf-8", errors="ignore").splitlines():
                        ln = raw.strip()
                        if not ln or ln.startswith("#") or "=" not in ln:
                            continue
                        k, v = ln.split("=", 1)
                        cfg_map[k.strip()] = v.strip()
                except OSError:
                    pass

                sigs = []
                det_dc = ""
                if cfg_map.get("CONFIG_BRCMFMAC") == "m" or cfg_map.get("CONFIG_BRCMUTIL") == "m":
                    det_dc = "wifi_brcmf"
                    for k in ("CONFIG_BRCMUTIL", "CONFIG_BRCMFMAC"):
                        if cfg_map.get(k) == "m":
                            sigs.append(f"{k}=m")
                elif cfg_map.get("CONFIG_DHD_CYW43430") == "m" or cfg_map.get("CONFIG_CYW_BCMDHD") == "m":
                    det_dc = "wifi_dhd"
                    for k in ("CONFIG_DHD_CYW43430", "CONFIG_CYW_BCMDHD"):
                        if cfg_map.get(k) == "m":
                            sigs.append(f"{k}=m")
                elif cfg_map.get("CONFIG_AIC8800_WLAN_SUPPORT") == "m":
                    det_dc = "wifi_aic8800"
                    sigs.append("CONFIG_AIC8800_WLAN_SUPPORT=m")
                elif cfg_map.get("CONFIG_INFINEON_DHD") == "m" or cfg_map.get("CONFIG_INFINEON_CYW43438") == "m":
                    det_dc = "wifi_cyw43438"
                    for k in ("CONFIG_INFINEON_DHD", "CONFIG_INFINEON_CYW43438"):
                        if cfg_map.get(k) == "m":
                            sigs.append(f"{k}=m")
                elif cfg_map.get("CONFIG_WIFI_LOAD_DRIVER_WHEN_KERNEL_BOOTUP") == "y" or (
                    cfg_map.get("CONFIG_WL_ROCKCHIP") == "y" and cfg_map.get("CONFIG_WIFI_BUILD_MODULE") != "y"
                ):
                    det_dc = "none"
                    if cfg_map.get("CONFIG_WIFI_LOAD_DRIVER_WHEN_KERNEL_BOOTUP") == "y":
                        sigs.append("CONFIG_WIFI_LOAD_DRIVER_WHEN_KERNEL_BOOTUP=y (内置)")
                    else:
                        sigs.append("未开启 WIFI_BUILD_MODULE (内置)")

                evidence["defconfig"]["detected"] = det_dc
                evidence["defconfig"]["signals"] = sigs

            # --- Signal 2: Kernel modules.order (last compiled .ko modules) ---
            mo_path = os.path.join(kgit, "modules.order")
            if os.path.isfile(mo_path):
                wlan_mods: List[str] = []
                try:
                    for raw in Path(mo_path).read_text(encoding="utf-8", errors="ignore").splitlines():
                        ln = raw.strip()
                        if not ln or not ln.endswith(".ko"):
                            continue
                        if "drivers/net/wireless/" in ln and "/dvb" not in ln:
                            wlan_mods.append(ln)
                except OSError:
                    pass
                evidence["modules_order"]["modules"] = wlan_mods
                joined = " ".join(wlan_mods).lower()
                if "brcmfmac.ko" in joined or "brcmutil.ko" in joined:
                    evidence["modules_order"]["detected"] = "wifi_brcmf"
                elif "dhd-cyw43430.ko" in joined:
                    evidence["modules_order"]["detected"] = "wifi_dhd"
                elif "aic8800" in joined:
                    evidence["modules_order"]["detected"] = "wifi_aic8800"
                elif "cyw43438.ko" in joined:
                    evidence["modules_order"]["detected"] = "wifi_cyw43438"
                elif os.path.getsize(mo_path) >= 0:
                    evidence["modules_order"]["detected"] = "none"

        # --- Signal 3: ROOTFS /etc/rc.local (actual board insmod lines) ---
        rc_text = ""
        rc_source = ""
        rc_authoritative = False
        if repo_dir and os.path.isfile(os.path.join(repo_dir, "overlay", "etc", "rc.local")):
            try:
                rc_text = Path(repo_dir, "overlay", "etc", "rc.local").read_text(encoding="utf-8", errors="ignore")
                rc_source = "数据仓 overlay/etc/rc.local"
                rc_authoritative = True
            except OSError:
                pass

        if not rc_text:
            img_candidates: List[Tuple[str, str, bool]] = []
            if base_info and base_info.get("file_exists") and not base_info.get("is_lfs_pointer"):
                rp = base_info.get("resolved_path", "")
                if rp.lower().endswith((".img", ".ext4")):
                    img_candidates.append((rp, f"底座镜像 ({base_info.get('base_image', '')})", True))
            sdk_out = prof.get("SDK_ROOTFS_OUT", "") or (os.path.join(sdk_dir, "rockdev", "rootfs.ext4") if sdk_dir else "")
            if sdk_out and os.path.isfile(sdk_out) and sdk_out.lower().endswith((".img", ".ext4")):
                img_candidates.append((sdk_out, "SDK 旧输出 rockdev/rootfs.ext4 (仅供参考)", False))

            debugfs_bin = shutil.which("debugfs") or ("/sbin/debugfs" if os.path.isfile("/sbin/debugfs") else "")
            if debugfs_bin:
                for img_p, src_lbl, is_auth in img_candidates:
                    try:
                        p = subprocess.run(
                            [debugfs_bin, "-R", "cat /etc/rc.local", img_p],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            timeout=5,
                        )
                        if p.returncode == 0 and p.stdout.strip():
                            rc_text = p.stdout
                            rc_source = f"{src_lbl} /etc/rc.local"
                            rc_authoritative = is_auth
                            break
                    except Exception:
                        continue

        rc_dst_by_name: Dict[str, str] = {}
        if rc_text:
            evidence["rc_local"]["source"] = rc_source
            insmods: List[str] = []
            for raw in rc_text.splitlines():
                code = raw.split("#", 1)[0].strip()
                if not code:
                    continue
                for m in re.finditer(r"\binsmod\s+([^\s;|&]+\.ko)\b", code):
                    ko_dst = m.group(1).strip().strip('"').strip("'")
                    if ko_dst not in insmods:
                        insmods.append(ko_dst)
                    rc_dst_by_name[os.path.basename(ko_dst).lower()] = ko_dst
            evidence["rc_local"]["insmods"] = insmods
            joined_rc = " ".join(insmods).lower()
            if "brcmfmac.ko" in joined_rc or "brcmutil.ko" in joined_rc:
                evidence["rc_local"]["detected"] = "wifi_brcmf"
            elif "dhd-cyw43430.ko" in joined_rc or "bcmdhd.ko" in joined_rc:
                evidence["rc_local"]["detected"] = "wifi_dhd"
            elif "aic8800" in joined_rc:
                evidence["rc_local"]["detected"] = "wifi_aic8800"
            elif "cyw43438.ko" in joined_rc:
                evidence["rc_local"]["detected"] = "wifi_cyw43438"
            else:
                evidence["rc_local"]["detected"] = "none"

        # --- Synthesize final recommendation & warnings ---
        dc_id = evidence["defconfig"]["detected"]
        mo_id = evidence["modules_order"]["detected"]
        rc_id = evidence["rc_local"]["detected"]

        kernel_id = dc_id or mo_id
        rec_id = kernel_id or rc_id

        stale_build_warning = ""
        if dc_id and mo_id and dc_id != mo_id:
            dc_p = self._preset_by_id(dc_id)
            mo_p = self._preset_by_id(mo_id)
            stale_build_warning = (
                f"当前 Kernel 分支 defconfig 配置为「{dc_p['name'] if dc_p else dc_id}」，"
                f"但上次编译产物 modules.order 仍为「{mo_p['name'] if mo_p else mo_id}」，构建时请务必勾选重编 Kernel！"
            )

        mismatch_warning = ""
        if kernel_id and rc_id and kernel_id != rc_id:
            kp = self._preset_by_id(kernel_id)
            rp_obj = self._preset_by_id(rc_id)
            if rc_authoritative:
                mismatch_warning = (
                    f"Kernel 分支配置 ({kp['name'] if kp else kernel_id}) 与 {rc_source} 加载的驱动 "
                    f"({rp_obj['name'] if rp_obj else rc_id}) 不一致！请核对 Kernel 与 ROOTFS 分支是否配套。"
                )
            elif not stale_build_warning:
                stale_build_warning = (
                    f"当前 Kernel 分支配置为「{kp['name'] if kp else kernel_id}」，"
                    f"SDK 上次输出的 rockdev/rootfs.ext4 中加载的是「{rp_obj['name'] if rp_obj else rc_id}」（当前分支底座尚未本地展开，仅作参考）。"
                )

        agree_sources: List[str] = []
        if dc_id and dc_id == rec_id:
            agree_sources.append("Kernel defconfig")
        if mo_id and mo_id == rec_id:
            agree_sources.append("modules.order")
        if rc_id and rc_id == rec_id:
            agree_sources.append("rc.local")

        if not rec_id:
            confidence = "unknown"
        elif mismatch_warning:
            confidence = "conflict"
        elif len(agree_sources) >= 2:
            confidence = "high"
        else:
            confidence = "medium"

        rec_preset = self._preset_by_id(rec_id) if rec_id else None
        rec_rules: List[Dict[str, str]] = []
        if rec_preset and rec_preset["mode"] == "rules":
            for r in rec_preset["rules"]:
                bname = os.path.basename(r["src"]).lower()
                dst = rc_dst_by_name.get(bname, r["dst"])
                rec_rules.append({"src": r["src"], "dst": dst})

        return {
            "recommended_preset_id": rec_id,
            "recommended_name": rec_preset["name"] if rec_preset else "未识别",
            "recommended_mode": rec_preset["mode"] if rec_preset else "",
            "recommended_rules": rec_rules,
            "confidence": confidence,
            "agree_sources": agree_sources,
            "stale_build_warning": stale_build_warning,
            "mismatch_warning": mismatch_warning,
            "evidence": evidence,
        }

    def detect_firmware_logo_info(self, prof: Dict[str, Any]) -> Dict[str, Any]:
        """Detect whether the current SDK branch defines a logo partition (requires build.sh firmware / mkfirmware.sh)."""
        sdk_dir = prof.get("SDK_DIR", "")
        info: Dict[str, Any] = {
            "sdk_present": False,
            "target_product": "",
            "parameter_file": "",
            "has_logo_partition": False,
            "logo_partition_mb": 0,
            "mkfirmware_supports_logo": False,
            "logo_source": "",
            "rockdev_logo_exists": False,
            "rockdev_logo_bytes": 0,
            "rockdev_ready": False,
            "recommend_firmware": True,
            "reason": "",
        }
        if not sdk_dir or not os.path.isdir(sdk_dir):
            info["recommend_firmware"] = False
            info["reason"] = "无 SDK 模式，跳过 firmware"
            return info

        info["sdk_present"] = True
        prod = ""
        param_name = ""
        bc_mk = os.path.join(sdk_dir, "device", "rockchip", ".BoardConfig.mk")
        if os.path.isfile(bc_mk):
            try:
                for raw in Path(bc_mk).read_text(encoding="utf-8", errors="ignore").splitlines():
                    m_p = re.match(r"^\s*(?:export\s+)?RK_TARGET_PRODUCT\s*=\s*([^\s#]+)", raw)
                    if m_p:
                        prod = m_p.group(1).strip().strip('"').strip("'")
                    m_pm = re.match(r"^\s*(?:export\s+)?RK_PARAMETER\s*=\s*([^\s#]+)", raw)
                    if m_pm:
                        param_name = m_pm.group(1).strip().strip('"').strip("'")
            except OSError:
                pass
        info["target_product"] = prod

        param_candidates: List[str] = []
        if prod and param_name:
            param_candidates.append(os.path.join(sdk_dir, "device", "rockchip", prod, param_name))
        if prod:
            param_candidates.append(os.path.join(sdk_dir, "device", "rockchip", prod, "parameter.txt"))
        param_candidates.append(os.path.join(sdk_dir, "rockdev", "parameter.txt"))

        param_path = next((p for p in param_candidates if os.path.isfile(p)), "")
        if param_path:
            info["parameter_file"] = os.path.relpath(param_path, sdk_dir).replace("\\", "/")
            try:
                ptxt = Path(param_path).read_text(encoding="utf-8", errors="ignore")
                m_logo = re.search(r"(0x[0-9a-fA-F]+)@0x[0-9a-fA-F]+\(logo[:),]", ptxt)
                if m_logo:
                    info["has_logo_partition"] = True
                    try:
                        sectors = int(m_logo.group(1), 16)
                        info["logo_partition_mb"] = round(sectors * 512 / (1024 * 1024))
                    except ValueError:
                        pass
                elif re.search(r"\(logo[:),]", ptxt):
                    info["has_logo_partition"] = True
            except OSError:
                pass

        mkfw_path = os.path.join(sdk_dir, "device", "rockchip", "common", "mkfirmware.sh")
        if os.path.isfile(mkfw_path):
            try:
                mktxt = Path(mkfw_path).read_text(encoding="utf-8", errors="ignore")
                if "gen_logo_image" in mktxt:
                    info["mkfirmware_supports_logo"] = True
            except OSError:
                pass

        # Inspect logo.bmp source priority (board-level device/rockchip/<prod>/logo/ > kernel/)
        board_logo_dir = os.path.join(sdk_dir, "device", "rockchip", prod, "logo") if prod else ""
        has_custom_uboot = bool(board_logo_dir and os.path.isfile(os.path.join(board_logo_dir, "logo.bmp")))
        has_custom_kernel = bool(board_logo_dir and os.path.isfile(os.path.join(board_logo_dir, "logo_kernel.bmp")))
        has_k_uboot = os.path.isfile(os.path.join(sdk_dir, "kernel", "logo.bmp"))
        has_k_kernel = os.path.isfile(os.path.join(sdk_dir, "kernel", "logo_kernel.bmp"))
        if has_custom_uboot or has_custom_kernel:
            info["logo_source"] = f"板级自定义 (device/rockchip/{prod}/logo/)"
        elif has_k_uboot or has_k_kernel:
            info["logo_source"] = "kernel 默认图 (kernel/logo*.bmp)"
        else:
            info["logo_source"] = "未检测到 logo.bmp"

        rockdev_logo = os.path.join(sdk_dir, "rockdev", "logo.img")
        if os.path.isfile(rockdev_logo):
            info["rockdev_logo_exists"] = True
            try:
                info["rockdev_logo_bytes"] = os.path.getsize(rockdev_logo)
            except OSError:
                pass

        rockdev_param = os.path.join(sdk_dir, "rockdev", "parameter.txt")
        info["rockdev_ready"] = os.path.exists(rockdev_param)

        if info["has_logo_partition"]:
            info["recommend_firmware"] = True
            sz_txt = f" ({info['logo_partition_mb']}MB)" if info["logo_partition_mb"] else ""
            info["reason"] = f"检测到 logo 分区{sz_txt}，已自动勾选重编 firmware 以生成 logo.img（图源：{info['logo_source']}）"
        elif not info["rockdev_ready"]:
            info["recommend_firmware"] = True
            info["reason"] = "当前分支无 logo 分区，但 rockdev/parameter.txt 缺失，已自动勾选执行一次 firmware"
        else:
            info["recommend_firmware"] = False
            info["reason"] = f"当前分支无 logo 分区 ({info['parameter_file'] or 'parameter.txt'})，已自动跳过 firmware（可按需手动勾选）"

        return info

    def scan_sdk_ko_and_presets(self, profile_id: str, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Return WiFi/common .ko presets with live SDK availability + auto-detection + scanned .ko files + current ko_sync.conf."""
        prof = self.get_profile(profile_id, user=user)
        sdk_dir = prof.get("SDK_DIR", "")
        kgit = prof.get("SDK_KERNEL_GIT_DIR", "") or (os.path.join(sdk_dir, "kernel") if sdk_dir else "")
        repo_dir = prof.get("ROOTFS_REPO", "")
        sdk_user = prof["SDK_USER"]

        detected = self.detect_active_wifi_ko(prof)
        presets = []
        for pdef in self.KO_PRESET_DEFS:
            item = dict(pdef)
            item["rules"] = [dict(r) for r in pdef["rules"]]
            item["detected_match"] = (pdef["id"] == detected.get("recommended_preset_id"))
            if pdef["mode"] == "none":
                item["available_count"] = 0
                item["total_count"] = 0
            else:
                avail = 0
                for r in pdef["rules"]:
                    if sdk_dir and os.path.isfile(os.path.join(sdk_dir, r["src"])):
                        avail += 1
                item["available_count"] = avail
                item["total_count"] = len(pdef["rules"])
            presets.append(item)

        # Scan compiled non-DVB .ko files in SDK kernel/drivers
        scanned_kos: List[Dict[str, Any]] = []
        drivers_dir = os.path.join(kgit, "drivers") if kgit else ""
        if sdk_dir and drivers_dir and os.path.isdir(drivers_dir):
            found_paths: List[str] = []
            for root_p, dirs, files in os.walk(drivers_dir):
                # Skip noisy media/dvb modules
                dirs[:] = [d for d in dirs if not d.startswith("dvb") and d != ".git"]
                for fn in files:
                    if fn.endswith(".ko"):
                        found_paths.append(os.path.join(root_p, fn))
            # Sort wireless first, then alphabetical
            found_paths.sort(key=lambda fp: (0 if "/wireless/" in fp else 1, fp))
            for fp in found_paths[:120]:
                try:
                    st = os.stat(fp)
                    sz = st.st_size
                    mt = datetime.fromtimestamp(st.st_mtime).astimezone().strftime("%Y-%m-%d %H:%M")
                except OSError:
                    sz = 0
                    mt = ""
                rel = os.path.relpath(fp, sdk_dir).replace("\\", "/")
                bname = os.path.basename(fp)
                scanned_kos.append({
                    "rel_path": rel,
                    "name": bname,
                    "is_wireless": ("/wireless/" in fp),
                    "size_bytes": sz,
                    "mtime": mt,
                    "default_dst": f"/root/{bname}",
                })

        # Parse current repo ko_sync.conf
        ko_conf_exists = False
        ko_conf_is_none = False
        ko_conf_rules: List[Dict[str, str]] = []
        ko_conf_raw = ""
        if repo_dir and os.path.isdir(repo_dir):
            kf = Path(repo_dir) / "ko_sync.conf"
            if kf.is_file():
                ko_conf_exists = True
                ko_conf_raw = kf.read_text(encoding="utf-8", errors="replace")
                for raw in ko_conf_raw.splitlines():
                    line = raw.split("#", 1)[0].strip()
                    if not line:
                        continue
                    if line.upper() == "NONE":
                        ko_conf_is_none = True
                        ko_conf_rules = []
                        break
                    if ":" in line and not line.startswith("KO_SYNC_MAP"):
                        src_p, dst_p = line.split(":", 1)
                        ko_conf_rules.append({"src": src_p.strip(), "dst": dst_p.strip()})

        repo_git = inspect_git_repo(repo_dir, sdk_user) if repo_dir else {}
        kernel_git = inspect_git_repo(kgit, sdk_user) if kgit else {}
        return {
            "sdk_dir": sdk_dir,
            "repo_dir": repo_dir,
            "kernel_branch": kernel_git.get("branch", ""),
            "repo_branch": repo_git.get("branch", ""),
            "ko_conf_exists": ko_conf_exists,
            "ko_conf_is_none": ko_conf_is_none,
            "ko_conf_rules": ko_conf_rules,
            "ko_conf_raw": ko_conf_raw,
            "presets": presets,
            "scanned_kos": scanned_kos,
            "detected": detected,
        }

    def save_ko_sync_conf(
        self,
        profile_id: str,
        mode: str,
        rules: List[Dict[str, str]],
        auto_commit: bool = True,
        commit_msg: str = "",
        user: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Write declarative ko_sync.conf in ROOTFS_REPO and optionally commit it cleanly as an independent commit."""
        prof = self.get_profile(profile_id, user=user)
        if user is not None and not can_operate_repo(prof, user):
            raise PermissionError("无权修改该 Profile 关联数据仓的 ko_sync.conf")
        repo_dir = prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("该 Profile 未配置有效的 ROOTFS_REPO 目录")
        if mode not in ("rules", "none"):
            raise ValueError("mode 必须为 rules 或 none")

        lines = [
            "# 当前分支专属内核模块 (.ko) 同步配置（随 Git 分支切换自动生效）",
            "# 格式: <SDK相对路径或通配符>:<目标rootfs绝对路径或目录/>；写 NONE 表示跳过同步",
        ]
        clean_rules: List[Tuple[str, str]] = []
        if mode == "none":
            lines.append("NONE")
        else:
            if not rules:
                raise ValueError("请至少配置一条 .ko 同步规则，或选择“无独立 .ko (NONE)”")
            bad_chars = ("\n", "\r", "\x00", "`", "$", ";", "&", "|", "<", ">")
            for item in rules:
                src = str((item or {}).get("src") or "").strip()
                dst = str((item or {}).get("dst") or "").strip()
                if not src or not dst:
                    raise ValueError("每条 .ko 规则的源路径与板端目标路径均不能为空")
                if any(c in src or c in dst for c in bad_chars) or ".." in src or ".." in dst:
                    raise ValueError(f"规则含非法字符或路径穿越: {src}:{dst}")
                if not dst.startswith("/"):
                    raise ValueError(f"板端目标路径必须以 / 开头: {dst}")
                clean_rules.append((src, dst))
                lines.append(f"{src}:{dst}")

        if auto_commit and user is not None:
            g_name = str(user.get("git_name") or "").strip()
            g_email = str(user.get("git_email") or "").strip()
            if not g_name or not g_email:
                raise ValueError("当前登录账号未设置 Git 姓名与邮箱，无法自动提交 ko_sync.conf，请先完善个人偏好设置。")

        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user
        lock_fd, _ = _acquire_brief_lock(
            "repo",
            repo_dir,
            {
                "PID": str(os.getpid()),
                "USER": actor,
                "PROFILE": prof["PROFILE_NAME"],
                "PROFILE_KEY": prof["profile_safe"],
                "REPO_DIR": repo_dir,
                "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                "STAGE": "save_ko_sync_conf",
            },
        )
        try:
            ko_path = Path(repo_dir) / "ko_sync.conf"
            content = "\n".join(lines) + "\n"
            tmp = ko_path.with_name("ko_sync.conf.tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(str(tmp), str(ko_path))
            os.chmod(str(ko_path), 0o644)
            chown_to_user(ko_path, sdk_user)

            committed = False
            commit_sha = ""
            if auto_commit:
                g_name = str((user or {}).get("git_name") or sdk_user).strip()
                g_email = str((user or {}).get("git_email") or f"{sdk_user}@localhost").strip()
                if not commit_msg.strip():
                    if mode == "none":
                        commit_msg = "chore(ko): 配置当前分支无独立 .ko 模块 (NONE)"
                    else:
                        names = ", ".join(os.path.basename(s) for s, _ in clean_rules[:3])
                        commit_msg = f"chore(ko): 配置当前分支 .ko 同步规则 ({names})"
                run_as_user(sdk_user, ["git", "-C", repo_dir, "add", "--", "ko_sync.conf"], timeout=15)
                p_diff = run_as_user(sdk_user, ["git", "-C", repo_dir, "diff", "--cached", "--quiet", "--", "ko_sync.conf"], timeout=10)
                if p_diff.returncode != 0:
                    p_ci = run_as_user(
                        sdk_user,
                        ["git", "-C", repo_dir, "-c", f"user.name={g_name}", "-c", f"user.email={g_email}", "commit", "-m", commit_msg.strip(), "--", "ko_sync.conf"],
                        timeout=30,
                    )
                    if p_ci.returncode != 0:
                        raise RuntimeError(f"ko_sync.conf 已保存，但自动 Git 提交失败: {(p_ci.stderr or p_ci.stdout).strip()}")
                    committed = True
                    p_sha = run_as_user(sdk_user, ["git", "-C", repo_dir, "rev-parse", "--short", "HEAD"], timeout=10)
                    commit_sha = p_sha.stdout.strip()

            return {
                "ok": True,
                "committed": committed,
                "commit_sha": commit_sha,
                "ko_preview": self.preview_ko_rules(profile_id, user=user),
                "repo_git": inspect_git_repo(repo_dir, sdk_user),
            }
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except Exception:
                pass

    def inspect_branch_base_commits(
        self,
        profile_id: str,
        branch_ref: str,
        limit: int = 40,
        user: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """List commits on a specific branch ref along with candidate rootfs archive/image files & LFS metadata."""
        branch_ref = (branch_ref or "").strip()
        if not branch_ref or not re.match(r"^[A-Za-z0-9._/-]+$", branch_ref) or ".." in branch_ref or branch_ref.startswith("-"):
            raise ValueError("非法的分支引用")
        limit = max(1, min(int(limit or 40), 100))

        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        repo_dir = prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("当前 Profile 未配置有效的 ROOTFS_REPO 目录")

        fmt = "%H%x1f%h%x1f%ci%x1f%an%x1f%ae%x1f%s"
        p_log = run_as_user(
            sdk_user,
            ["git", "-C", repo_dir, "log", f"-n{limit}", f"--format={fmt}", branch_ref],
            timeout=20,
        )
        if p_log.returncode != 0:
            raise RuntimeError(f"读取分支 {branch_ref} 提交历史失败: {p_log.stderr.strip()}")

        lfs_objects_root = Path(repo_dir) / ".git" / "lfs" / "objects"
        commits: List[Dict[str, Any]] = []

        for ln in p_log.stdout.splitlines():
            parts = ln.split("\x1f")
            if len(parts) < 6:
                continue
            sha, short_sha, dt, aname, aemail, subj = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]

            # Fast non-recursive tree inspection (root + base/ only; never recurses huge overlay/)
            p_ls = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "ls-tree", "--long", sha], timeout=10)
            entries: List[Tuple[str, str, int, str]] = []  # (otype, oid, size, path)
            has_base_conf = False
            has_base_dir = False
            for tln in p_ls.stdout.splitlines():
                if "\t" not in tln:
                    continue
                meta_part, fpath = tln.split("\t", 1)
                mcols = meta_part.split()
                if len(mcols) < 4:
                    continue
                otype, oid, sz_str = mcols[1], mcols[2], mcols[3]
                if fpath == "base.conf" and otype == "blob":
                    has_base_conf = True
                elif fpath == "base" and otype == "tree":
                    has_base_dir = True
                elif otype == "blob" and self._is_base_candidate_file(fpath):
                    entries.append((otype, oid, int(sz_str) if sz_str.isdigit() else 0, fpath))

            if has_base_dir:
                p_bls = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "ls-tree", "--long", sha, "base/"], timeout=10)
                for tln in p_bls.stdout.splitlines():
                    if "\t" not in tln:
                        continue
                    meta_part, fpath = tln.split("\t", 1)
                    mcols = meta_part.split()
                    if len(mcols) < 4:
                        continue
                    otype, oid, sz_str = mcols[1], mcols[2], mcols[3]
                    if otype == "blob" and self._is_base_candidate_file(fpath):
                        entries.append((otype, oid, int(sz_str) if sz_str.isdigit() else 0, fpath))

            candidates: List[Dict[str, Any]] = []
            for _otype, oid, blob_sz, fpath in entries:
                is_lfs = False
                real_size = blob_sz
                lfs_oid = ""
                cached_locally = True
                if blob_sz < 1024:
                    p_cat = run_as_user(sdk_user, ["git", "-C", repo_dir, "cat-file", "-p", oid], timeout=10)
                    if p_cat.returncode == 0 and p_cat.stdout.startswith("version https://git-lfs.github.com/spec/v1"):
                        is_lfs = True
                        for pln in p_cat.stdout.splitlines():
                            if pln.startswith("oid sha256:"):
                                lfs_oid = pln.split("oid sha256:", 1)[1].strip()
                            elif pln.startswith("size "):
                                s_val = pln.split("size ", 1)[1].strip()
                                if s_val.isdigit():
                                    real_size = int(s_val)
                        cached_locally = False
                        if len(lfs_oid) >= 4:
                            obj_p = lfs_objects_root / lfs_oid[:2] / lfs_oid[2:4] / lfs_oid
                            try:
                                if obj_p.is_file() and (real_size <= 0 or obj_p.stat().st_size == real_size):
                                    cached_locally = True
                            except OSError:
                                cached_locally = False

                candidates.append({
                    "path": fpath,
                    "is_lfs": is_lfs,
                    "size_bytes": real_size,
                    "lfs_oid": lfs_oid[:12] if lfs_oid else "",
                    "cached_locally": cached_locally,
                })

            commits.append({
                "sha": sha,
                "short_sha": short_sha,
                "date": dt,
                "author_name": aname,
                "author_email": aemail,
                "subject": subj,
                "has_base_conf": has_base_conf,
                "candidates": candidates,
            })

        return {"ref": branch_ref, "commits": commits}

    def pull_base_lfs(
        self,
        profile_id: str,
        user: Optional[Dict[str, Any]] = None,
        git_user: str = "",
        git_password: str = "",
    ) -> Dict[str, Any]:
        """Pull the LFS object for the current branch's base.conf BASE_IMAGE."""
        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user
        repo_dir = prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("当前 Profile 未配置有效的 ROOTFS_REPO 目录")
        base_info = self.inspect_base_conf(repo_dir)
        if not base_info.get("exists") or not base_info.get("base_image"):
            raise ValueError("当前分支尚未配置 base.conf")
        base_image = base_info["base_image"]
        if os.path.isabs(base_image):
            raise ValueError("当前 BASE_IMAGE 为绝对路径，不在数据仓 LFS 管理范围内")

        lock_fd, _ = _acquire_brief_lock(
            "repo",
            repo_dir,
            {
                "PID": str(os.getpid()),
                "USER": actor,
                "PROFILE": prof["PROFILE_NAME"],
                "PROFILE_KEY": prof["profile_safe"],
                "REPO_DIR": repo_dir,
                "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                "STAGE": "base_lfs_pull",
            },
        )
        secret_dir = None
        try:
            env_extra: Dict[str, str] = {"GIT_TERMINAL_PROMPT": "0"}
            if git_password:
                secret_dir = Path(tempfile.mkdtemp(prefix="rk_lfs_sec_", dir="/tmp"))
                askpass = write_git_askpass_script(secret_dir, sdk_user, git_user, git_password)
                env_extra["GIT_ASKPASS"] = str(askpass)

            # 1) Try local LFS cache checkout first (instant & offline when cached)
            run_as_user(sdk_user, ["git", "-C", repo_dir, "lfs", "checkout", "--", base_image], timeout=120)
            updated = self.inspect_base_conf(repo_dir)
            if not updated.get("is_lfs_pointer"):
                return {"ok": True, "base_info": updated, "from_cache": True}

            # 2) Not in local cache -> pull from remote (with temporary SSH->HTTP URL rewrite if configured)
            rewrite_args = git_rewrite_cli_args(self.get_git_url_rewrites())
            p = run_as_user(sdk_user, ["git", *rewrite_args, "-C", repo_dir, "lfs", "pull", "-I", base_image], env_extra=env_extra, timeout=600)
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "").strip()
                raise RuntimeError(f"拉取底座 LFS 失败: {err or '认证失败或网络异常'}")
            updated = self.inspect_base_conf(repo_dir)
            if updated.get("is_lfs_pointer"):
                raise RuntimeError("执行 git lfs pull 后底座仍为 LFS 指针，请确认远端 LFS 对象或凭据。")
            return {"ok": True, "base_info": updated, "from_cache": False}
        finally:
            if secret_dir:
                shutil.rmtree(str(secret_dir), ignore_errors=True)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except Exception:
                pass

    def checkout_branch(self, profile_id: str, kind: str, target: str, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if kind not in ("kernel", "repo"):
            raise ValueError("kind 必须为 kernel 或 repo")
        target = (target or "").strip()
        if not target or any(c in target for c in ("\n", "\r", "\x00", ";", "&", "|", "$", "`")):
            raise ValueError("分支名称非法")

        prof = self.get_profile(profile_id, user=user)
        sdk_user = prof["SDK_USER"]
        actor = (user.get("username") if user else "") or sdk_user
        if kind == "kernel":
            repo_dir = prof.get("SDK_KERNEL_GIT_DIR", "")
            lock_kind, lock_target = "sdk", prof.get("SDK_DIR", "")
        else:
            repo_dir = prof.get("ROOTFS_REPO", "")
            lock_kind, lock_target = "repo", repo_dir

        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError(f"仓库目录不存在: {repo_dir}")

        lock_fd = -1
        if lock_target:
            lock_fd, _ = _acquire_brief_lock(
                lock_kind,
                lock_target,
                {
                    "PID": str(os.getpid()),
                    "USER": actor,
                    "PROFILE": prof["PROFILE_NAME"],
                    "PROFILE_KEY": prof["profile_safe"],
                    "SDK_DIR": prof.get("SDK_DIR", ""),
                    "REPO_DIR": prof.get("ROOTFS_REPO", ""),
                    "STARTED_AT": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "STAGE": f"git_checkout_{kind}",
                },
            )
        try:
            # Safety check: refuse if working tree is dirty
            p_st = run_as_user(sdk_user, ["git", "-c", "core.quotepath=false", "-C", repo_dir, "status", "--porcelain"], timeout=15)
            dirty_lines = [ln for ln in p_st.stdout.splitlines() if ln.strip()]
            if dirty_lines:
                raise RuntimeError(f"仓库存在 {len(dirty_lines)} 项未提交改动，已阻止切换分支，请先手动处理工作区。")

            env_extra = {"GIT_LFS_SKIP_SMUDGE": "1"} if kind == "repo" else {}

            # Distinguish remote branch ref (refs/remotes/<target>) vs local branch
            p_is_remote = run_as_user(
                sdk_user,
                ["git", "-C", repo_dir, "show-ref", "--verify", "--quiet", f"refs/remotes/{target}"],
                env_extra=env_extra,
                timeout=10,
            )
            if p_is_remote.returncode == 0:
                local_name = target.split("/", 1)[1] if "/" in target else target
                p_has_local = run_as_user(
                    sdk_user,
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

            p_co = run_as_user(sdk_user, cmd, env_extra=env_extra, timeout=60)
            if p_co.returncode != 0:
                err = (p_co.stderr or p_co.stdout or "").strip()
                raise RuntimeError(f"切换分支失败: {err}")

            updated = inspect_git_repo(repo_dir, sdk_user)
            return {
                "kind": kind,
                "target": target,
                "output": (p_co.stdout + "\n" + p_co.stderr).strip(),
                "git": updated,
            }
        finally:
            if lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                except Exception:
                    pass

    def preview_ko_rules(self, profile_id: str, kver: Optional[str] = None, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Invoke scripts/lib_ko.sh directly so Web preview matches release_build.sh 100%."""
        prof = self.get_profile(profile_id, user=user)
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
        proc = run_as_user(
            prof["SDK_USER"],
            ["bash", "-c", bash_code, "_", str(self.scripts_dir / "lib_ko.sh"), prof["file_path"], kver],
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

    def test_board_ssh(self, board_host: str, password: str = "", sdk_user: str = "") -> Dict[str, Any]:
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
            "-o", "LogLevel=ERROR",
        ]
        # Inherit build user's ~/.ssh keys & known_hosts when running as root under systemd
        key_user = (sdk_user or "").strip() or _default_sdk_user()
        key_home = ""
        if os.geteuid() == 0 and key_user and key_user != "root":
            try:
                key_home = pwd.getpwnam(key_user).pw_dir
            except Exception:
                key_home = ""
        if key_home and os.path.isdir(os.path.join(key_home, ".ssh")):
            for kname in ("id_ed25519", "id_rsa", "id_ecdsa"):
                kp = os.path.join(key_home, ".ssh", kname)
                if os.path.isfile(kp):
                    ssh_base.extend(["-i", kp])
            kh = os.path.join(key_home, ".ssh", "known_hosts")
            if os.path.isfile(kh):
                ssh_base.extend(["-o", f"UserKnownHostsFile={kh}"])
            else:
                ssh_base.extend(["-o", "UserKnownHostsFile=/dev/null"])
        else:
            ssh_base.extend(["-o", "UserKnownHostsFile=/dev/null"])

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

    @staticmethod
    def _find_mountpoint(path_str: str) -> str:
        cur = os.path.abspath(path_str)
        while cur != "/" and not os.path.ismount(cur):
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return cur or "/"

    def list_disk_usage(self, profiles: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        if profiles is None:
            profiles = self.list_profiles()
        candidates: List[Tuple[str, str]] = [("/", "系统盘"), ("/tmp", "/tmp")]
        for p in profiles:
            pname = p.get("PROFILE_NAME", p.get("id", ""))
            if p.get("SDK_DIR"):
                candidates.append((p["SDK_DIR"], f"SDK · {pname}"))
            if p.get("ROOTFS_REPO"):
                candidates.append((p["ROOTFS_REPO"], f"数据仓 · {pname}"))
            if p.get("RELEASE_OUT_DIR"):
                candidates.append((p["RELEASE_OUT_DIR"], f"归档 · {pname}"))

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
                mp = self._find_mountpoint(probe)
                rec = {
                    "path": probe,
                    "mountpoint": mp,
                    "labels": [label],
                    "total_gb": total_gb,
                    "used_gb": used_gb,
                    "free_gb": free_gb,
                    "used_pct": pct,
                    "warn": free_gb < 50.0 or pct >= 85.0,
                }
                seen_dev[st.st_dev] = rec
                ordered.append(rec)
            except Exception:
                continue
        return ordered

    def _parse_env_file(self, path: Path) -> Dict[str, str]:
        if not path.is_file():
            return {}
        try:
            return self._parse_env_text(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return {}

    @staticmethod
    def get_samba_shares() -> List[Dict[str, str]]:
        """Dynamically parse browseable Samba shares from /etc/samba/smb.conf (longest path first)."""
        conf = Path("/etc/samba/smb.conf")
        if not conf.is_file():
            return []
        shares: List[Dict[str, str]] = []
        cur_name = ""
        cur_path = ""
        cur_browse = True

        def _flush() -> None:
            if cur_name and cur_path and cur_browse and cur_name.lower() not in ("global", "printers", "print$", "homes"):
                try:
                    rp = os.path.realpath(cur_path)
                    if os.path.isdir(rp):
                        shares.append({"share": cur_name, "path": rp})
                except Exception:
                    pass

        try:
            for raw in conf.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith(("#", ";")):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    _flush()
                    cur_name = line[1:-1].strip()
                    cur_path = ""
                    cur_browse = True
                    continue
                if "=" in line and cur_name:
                    k, v = line.split("=", 1)
                    kl = k.strip().lower()
                    vs = v.strip()
                    if kl == "path":
                        cur_path = vs
                    elif kl in ("browseable", "browsable"):
                        cur_browse = vs.lower() not in ("no", "false", "0")
            _flush()
        except Exception:
            return []
        shares.sort(key=lambda x: len(x["path"]), reverse=True)
        return shares

    @staticmethod
    def detect_host_lan_ip() -> str:
        """Best-effort LAN IP detection without external network traffic."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("10.255.255.255", 1))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127."):
                    return ip
            finally:
                s.close()
        except Exception:
            pass
        try:
            out = subprocess.check_output(["hostname", "-I"], text=True, timeout=2).strip().split()
            for tok in out:
                if "." in tok and not tok.startswith("127."):
                    return tok
        except Exception:
            pass
        return socket.gethostname()

    def resolve_windows_unc_path(self, linux_path: str, host_ip: str = "", shares: Optional[List[Dict[str, str]]] = None) -> str:
        """Translate a Linux path under a Samba share into a Windows File Explorer UNC path."""
        if not linux_path:
            return ""
        sh_list = shares if shares is not None else self.get_samba_shares()
        if not sh_list:
            return ""
        # Use normpath instead of realpath on the leaf so `.../latest` keeps its readable `latest` suffix!
        parent_rp = os.path.realpath(os.path.dirname(linux_path))
        norm_target = os.path.join(parent_rp, os.path.basename(linux_path)) if os.path.basename(linux_path) else parent_rp
        for sh in sh_list:
            base = sh["path"].rstrip("/")
            if norm_target == base or norm_target.startswith(base + "/"):
                rel = norm_target[len(base):].lstrip("/")
                host = (host_ip or "").strip()
                if not host or host in ("127.0.0.1", "localhost", "::1"):
                    host = self.detect_host_lan_ip()
                win_rel = rel.replace("/", "\\")
                return f"\\\\{host}\\{sh['share']}\\{win_rel}" if win_rel else f"\\\\{host}\\{sh['share']}"
        return ""

    def get_default_release_out_dir(self) -> str:
        """Prefer a rootfs_releases folder inside the host's first Samba disk share so Windows can open archives directly."""
        for sh in self.get_samba_shares():
            sp = (sh.get("path") or "").strip()
            if not sp or not os.path.isdir(sp):
                continue
            if sp.startswith(("/var/spool/", "/var/lib/samba", "/tmp")):
                continue
            return os.path.join(sp, "rootfs_releases")
        return str(self.tool_dir / "out")

    def _iter_profile_archive_roots(self, p: Dict[str, Any], user: Optional[Dict[str, Any]] = None) -> List[Tuple[Path, str]]:
        """Return (archive_root_dir, operator_name) pairs for a Profile, isolating per-user archives."""
        rel_bases: List[Path] = [Path(p["RELEASE_OUT_DIR"])]
        legacy_out = self.tool_dir / "out"
        try:
            if legacy_out.is_dir() and str(legacy_out.resolve()) != str(rel_bases[0].resolve()):
                rel_bases.append(legacy_out)
        except Exception:
            pass

        prof_dir_safe = re.sub(r"[^A-Za-z0-9._-]", "_", p.get("PROFILE_NAME") or p["profile_safe"])
        is_admin = bool(user and user.get("role") == "admin")
        uname = str((user or {}).get("username") or "").strip()
        uname_safe = re.sub(r"[^A-Za-z0-9._-]", "_", uname).strip("_") if uname else ""

        roots: List[Tuple[Path, str]] = []
        seen: set = set()

        def _add(root_p: Path, op: str) -> None:
            if not root_p.is_dir():
                return
            key = str(root_p.resolve())
            if key in seen:
                return
            seen.add(key)
            roots.append((root_p, op))

        for rel_base in rel_bases:
            if not rel_base.is_dir():
                continue
            # 1) New per-user isolated layout: <RELEASE_OUT_DIR>/<operator>/<PROFILE_NAME>/
            if is_admin:
                try:
                    for entry in sorted(rel_base.iterdir(), key=lambda x: x.name):
                        if not entry.is_dir() or entry.is_symlink():
                            continue
                        cand = entry / prof_dir_safe
                        if cand.is_dir():
                            _add(cand, entry.name)
                except OSError:
                    pass
            elif uname_safe:
                _add(rel_base / uname_safe / prof_dir_safe, uname_safe)

            # 2) Legacy layout: <RELEASE_OUT_DIR>/<profile_safe>/
            _add(rel_base / p["profile_safe"], "")
        return roots

    def list_archives(self, profile_filter: Optional[str] = None, user: Optional[Dict[str, Any]] = None, host_ip: str = "") -> List[Dict[str, Any]]:
        profiles = self.list_profiles(user=user)
        shares = self.get_samba_shares()
        seen_roots = set()
        items: List[Dict[str, Any]] = []

        for p in profiles:
            if p.get("parse_error"):
                continue
            psafe = p["profile_safe"]
            if profile_filter and profile_filter not in (psafe, p["id"]):
                continue
            for rel_root, op_name in self._iter_profile_archive_roots(p, user=user):
                root_key = str(rel_root.resolve()) if rel_root.exists() else str(rel_root)
                if root_key in seen_roots:
                    continue
                seen_roots.add(root_key)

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
                    md5_map: Dict[str, str] = {}
                    md5_file = sub / "MD5SUMS"
                    if md5_file.is_file():
                        for ln in md5_file.read_text(encoding="utf-8", errors="replace").splitlines():
                            parts = ln.strip().split(None, 1)
                            if len(parts) == 2:
                                md5_map[parts[1].lstrip("*")] = parts[0]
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
                                "md5": md5_map.get(f.name, ""),
                                "sha256": sha_map.get(f.name, ""),
                            })
                        except Exception:
                            continue

                    # Compute unified chronological sort key (newest first across releases & pre_backup_*)
                    sort_ts = 0.0
                    m_ts = re.search(r"(\d{8}_\d{6})", sub.name)
                    if m_ts:
                        try:
                            sort_ts = datetime.strptime(m_ts.group(1), "%Y%m%d_%H%M%S").timestamp()
                        except Exception:
                            sort_ts = 0.0
                    if sort_ts <= 0.0:
                        try:
                            sort_ts = sub.stat().st_mtime
                        except Exception:
                            sort_ts = 0.0
                    display_time = datetime.fromtimestamp(sort_ts).strftime("%Y-%m-%d %H:%M:%S") if sort_ts > 0 else ""

                    eff_op = op_name or meta.get("BUILD_OPERATOR", "")
                    uname = str((user or {}).get("username") or "")
                    is_admin = bool(user and user.get("role") == "admin")
                    can_del = bool(
                        is_admin
                        or (op_name and uname and op_name == re.sub(r"[^A-Za-z0-9._-]", "_", uname).strip("_"))
                        or (not op_name and user and can_edit_profile(p, user))
                    )
                    is_latest = (sub.name == latest_target)
                    smb_path = self.resolve_windows_unc_path(str(sub), host_ip=host_ip, shares=shares)
                    latest_smb_path = self.resolve_windows_unc_path(str(rel_root / "latest"), host_ip=host_ip, shares=shares) if is_latest else ""

                    source_mode = (meta.get("SOURCE_MODE") or "").strip()
                    if not source_mode:
                        if meta.get("BOARD_HOST"):
                            source_mode = "board"
                        elif meta.get("BOARD_IMG"):
                            source_mode = "board-img"
                        elif meta.get("REPO_BRANCH") or meta.get("REPO_COMMIT"):
                            source_mode = "from-git"

                    items.append({
                        "profile_id": p["id"],
                        "profile_name": p["PROFILE_NAME"],
                        "profile_safe": psafe,
                        "profile_owner": p.get("owner", ""),
                        "profile_visibility": p.get("visibility", "public"),
                        "operator": op_name,
                        "build_operator": eff_op,
                        "can_delete": can_del,
                        "release": sub.name,
                        "dir_path": str(sub),
                        "smb_path": smb_path,
                        "latest_smb_path": latest_smb_path,
                        "is_latest": is_latest,
                        "is_backup": is_backup,
                        "commit_message": binfo.get("COMMIT_MESSAGE", ""),
                        "build_timestamp": binfo.get("BUILD_TIMESTAMP", ""),
                        "display_time": display_time,
                        "sort_ts": sort_ts,
                        "kernel_version": meta.get("KERNEL_VERSION") or binfo.get("KERNEL_VERSION", ""),
                        "kernel_branch": meta.get("KERNEL_BRANCH", ""),
                        "kernel_commit": meta.get("KERNEL_COMMIT", ""),
                        "repo_branch": meta.get("REPO_BRANCH", ""),
                        "repo_commit": meta.get("REPO_COMMIT", ""),
                        "source_mode": source_mode,
                        "board_host": meta.get("BOARD_HOST", ""),
                        "board_img": meta.get("BOARD_IMG", ""),
                        "total_bytes": total_bytes,
                        "files": files,
                    })

        items.sort(key=lambda x: (x.get("sort_ts", 0.0), x["release"]), reverse=True)
        return items

    def summarize_archives(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Build archive disk usage dashboard metrics (totals, release vs backup, per-profile, per-disk)."""
        total_bytes = 0
        release_bytes = 0
        release_count = 0
        backup_bytes = 0
        backup_count = 0
        by_prof: Dict[str, Dict[str, Any]] = {}
        disk_map: Dict[int, Dict[str, Any]] = {}

        for it in items:
            sz = int(it.get("total_bytes") or 0)
            is_bak = bool(it.get("is_backup"))
            total_bytes += sz
            if is_bak:
                backup_bytes += sz
                backup_count += 1
            else:
                release_bytes += sz
                release_count += 1

            psafe = str(it.get("profile_safe") or "")
            if psafe not in by_prof:
                by_prof[psafe] = {
                    "profile_safe": psafe,
                    "profile_name": it.get("profile_name") or psafe,
                    "profile_owner": it.get("profile_owner") or "",
                    "total_bytes": 0,
                    "release_count": 0,
                    "backup_count": 0,
                }
            by_prof[psafe]["total_bytes"] += sz
            if is_bak:
                by_prof[psafe]["backup_count"] += 1
            else:
                by_prof[psafe]["release_count"] += 1

            dp = str(it.get("dir_path") or "")
            if dp and os.path.exists(dp):
                try:
                    dev = os.stat(dp).st_dev
                    if dev not in disk_map:
                        du = shutil.disk_usage(dp)
                        mnt = dp
                        while mnt != "/" and os.path.ismount(mnt) is False:
                            parent = os.path.dirname(mnt)
                            if parent == mnt:
                                break
                            mnt = parent
                        used_pct = round((du.used / du.total) * 100, 1) if du.total else 0.0
                        disk_map[dev] = {
                            "mount": mnt,
                            "total_bytes": du.total,
                            "free_bytes": du.free,
                            "used_pct": used_pct,
                            "archive_bytes": 0,
                        }
                    disk_map[dev]["archive_bytes"] += sz
                except Exception:
                    pass

        prof_list = sorted(by_prof.values(), key=lambda x: x["total_bytes"], reverse=True)
        for pr in prof_list:
            pr["share_pct"] = round((pr["total_bytes"] / total_bytes) * 100, 1) if total_bytes > 0 else 0.0

        disks_list: List[Dict[str, Any]] = []
        for dk in sorted(disk_map.values(), key=lambda x: x["archive_bytes"], reverse=True):
            dk["archive_pct"] = round((dk["archive_bytes"] / dk["total_bytes"]) * 100, 2) if dk["total_bytes"] > 0 else 0.0
            disks_list.append(dk)

        return {
            "total_bytes": total_bytes,
            "total_count": len(items),
            "release_bytes": release_bytes,
            "release_count": release_count,
            "backup_bytes": backup_bytes,
            "backup_count": backup_count,
            "by_profile": prof_list,
            "disks": disks_list,
        }

    def resolve_archive_file(self, profile_safe: str, release: str, filename: str, user: Optional[Dict[str, Any]] = None, operator: str = "") -> Path:
        for seg in (profile_safe, release, filename):
            if not seg or "/" in seg or "\\" in seg or ".." in seg:
                raise ValueError("非法的归档文件路径参数")
        if operator and ("/" in operator or "\\" in operator or ".." in operator):
            raise ValueError("非法的归档操作人参数")
        for p in self.list_profiles(user=user):
            if p.get("parse_error"):
                continue
            if p["profile_safe"] != profile_safe and p["id"] != profile_safe:
                continue
            for root_p, op_name in self._iter_profile_archive_roots(p, user=user):
                if operator and op_name != operator:
                    continue
                base_dir = root_p.resolve()
                candidate = (base_dir / release / filename).resolve()
                if not str(candidate).startswith(str(base_dir) + os.sep):
                    raise ValueError("路径越界访问被拒绝")
                if candidate.is_file():
                    return candidate
        raise FileNotFoundError("指定的归档文件不存在")

    def get_or_compute_archive_md5(
        self,
        profile_safe: str,
        release: str,
        filename: str,
        user: Optional[Dict[str, Any]] = None,
        operator: str = "",
        persist: bool = True,
    ) -> Tuple[str, bool]:
        """Return (md5_hex, from_cache) for an archive file, reading MD5SUMS first and caching on miss."""
        fpath = self.resolve_archive_file(profile_safe, release, filename, user=user, operator=operator)
        md5_file = fpath.parent / "MD5SUMS"
        existing: Dict[str, str] = {}
        if md5_file.is_file():
            try:
                for ln in md5_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    parts = ln.strip().split(None, 1)
                    if len(parts) == 2:
                        existing[parts[1].lstrip("*")] = parts[0].strip().lower()
            except Exception:
                pass
        if filename in existing and len(existing[filename]) == 32:
            return existing[filename], True

        h = hashlib.md5()
        with open(fpath, "rb") as fh:
            while True:
                chunk = fh.read(4 * 1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        digest = h.hexdigest()

        if persist:
            try:
                existing[filename] = digest
                lines = [f"{val}  {name}\n" for name, val in sorted(existing.items())]
                tmp = md5_file.with_name("MD5SUMS.tmp")
                tmp.write_text("".join(lines), encoding="utf-8")
                os.replace(str(tmp), str(md5_file))
                chown_to_invoker(md5_file)
            except Exception:
                pass
        return digest, False

    def delete_archive(self, profile_safe: str, release: str, user: Dict[str, Any], operator: str = "") -> Dict[str, Any]:
        for seg in (profile_safe, release):
            if not seg or "/" in seg or "\\" in seg or ".." in seg:
                raise ValueError("非法的归档参数")
        if operator and ("/" in operator or "\\" in operator or ".." in operator):
            raise ValueError("非法的归档操作人参数")
        target_prof = None
        for p in self.list_profiles(user=user):
            if p.get("parse_error"):
                continue
            if p["profile_safe"] == profile_safe or p["id"] == profile_safe:
                target_prof = p
                break
        if not target_prof:
            raise FileNotFoundError("未找到对应的 Profile 或无权访问")

        base_dir = None
        matched_op = ""
        for root_p, op_name in self._iter_profile_archive_roots(target_prof, user=user):
            if operator and op_name != operator:
                continue
            cand_dir = (root_p.resolve() / release).resolve()
            if str(cand_dir).startswith(str(root_p.resolve()) + os.sep) and cand_dir.is_dir() and not cand_dir.is_symlink():
                base_dir = root_p.resolve()
                matched_op = op_name
                break
        if base_dir is None:
            raise FileNotFoundError("指定的归档目录不存在或路径非法")

        uname_safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(user.get("username") or "")).strip("_")
        is_admin = user.get("role") == "admin"
        allowed = bool(is_admin or (matched_op and matched_op == uname_safe) or (not matched_op and can_edit_profile(target_prof, user)))
        if not allowed:
            raise PermissionError("无权删除该发布归档（仅归档所属用户或管理员可删除）")

        arch_dir = (base_dir / release).resolve()

        freed = 0
        for root_p, _, fnames in os.walk(str(arch_dir)):
            for fn in fnames:
                try:
                    freed += os.path.getsize(os.path.join(root_p, fn))
                except OSError:
                    pass

        shutil.rmtree(str(arch_dir))

        # Repair `latest` symlink if it pointed to the deleted release
        latest_link = base_dir / "latest"
        if latest_link.is_symlink():
            try:
                cur_target = os.readlink(str(latest_link))
            except Exception:
                cur_target = ""
            if cur_target == release or not (base_dir / cur_target).is_dir():
                remaining = sorted(
                    [d.name for d in base_dir.iterdir() if d.is_dir() and not d.is_symlink() and not d.name.startswith("pre_backup_")],
                    reverse=True,
                )
                try:
                    latest_link.unlink()
                except Exception:
                    pass
                if remaining:
                    os.symlink(remaining[0], str(latest_link))
                    chown_to_user(latest_link, target_prof["SDK_USER"])

        return {"ok": True, "profile_safe": target_prof["profile_safe"], "release": release, "freed_bytes": freed}

    def list_editable_configs(self, user: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """List visible whitelisted config files: visible profiles/*.local.conf and linked repo ko_sync.conf."""
        items: List[Dict[str, Any]] = []
        visible_profiles = self.list_profiles(user=user)
        for prof in visible_profiles:
            items.append({
                "key": f"profile:{prof['id']}",
                "kind": "profile",
                "name": prof["id"],
                "profile_name": prof.get("PROFILE_NAME", prof["id"]),
                "visibility": prof.get("visibility", "public"),
                "owner": prof.get("owner", ""),
                "path": prof["file_path"],
                "writable": bool(prof.get("can_edit", False)),
                "exists": True,
            })

        seen_repos = set()
        for prof in visible_profiles:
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
                "writable": bool(prof.get("can_operate_repo", False)),
                "exists": ko_file.is_file(),
            })
        return items

    def _resolve_config_target(
        self,
        key: str,
        user: Optional[Dict[str, Any]] = None,
        allow_create: bool = False,
    ) -> Tuple[Path, str, str]:
        """Return (path, kind, owner_user) for a whitelisted config key with ownership checks."""
        if key.startswith("profile:"):
            fname = key[len("profile:"):]
            if not re.match(r"^[A-Za-z0-9._-]+\.local\.conf$", fname):
                raise ValueError("仅允许编辑或新建 profiles/<名称>.local.conf 文件")
            path = self.profiles_dir / fname
            if path.is_file():
                prof = self.get_profile(fname, user=user)
                if user is not None and not can_edit_profile(prof, user):
                    raise PermissionError("无权修改该 Profile（仅创建者或管理员可编辑公开 Profile，私有 Profile 仅创建者可编辑）")
            elif not allow_create and user is not None and user.get("role") != "admin":
                raise PermissionError("请使用“新建 Profile”入口创建新的本地配置")
            return path, "profile", _default_sdk_user()
        if key.startswith("ko_sync:"):
            pid = key[len("ko_sync:"):]
            prof = self.get_profile(pid, user=user)
            if user is not None and not can_operate_repo(prof, user):
                raise PermissionError("无权修改该数据仓的 ko_sync.conf")
            repo_dir = prof.get("ROOTFS_REPO", "")
            if not repo_dir or not os.path.isdir(repo_dir):
                raise ValueError("该 Profile 未配置有效的 ROOTFS_REPO 目录")
            return Path(os.path.realpath(repo_dir)) / "ko_sync.conf", "ko_sync", prof["SDK_USER"]
        raise ValueError("未知配置键")

    def read_config_file(self, key: str, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if key.startswith("profile:"):
            fname = key[len("profile:"):]
            if "/" in fname or "\\" in fname or ".." in fname or not fname.endswith(".conf"):
                raise ValueError("非法配置文件名")
            path = self.profiles_dir / fname
            if path.is_file():
                prof = self.get_profile(fname, user=user)
                can_gui = can_edit_profile(prof, user) if user else fname.endswith(".local.conf")
                writable = bool(user and user.get("role") == "admin" and can_gui) if user else fname.endswith(".local.conf")
                content = path.read_text(encoding="utf-8", errors="replace")
            else:
                can_gui = False
                writable = bool(user and user.get("role") == "admin" and fname.endswith(".local.conf"))
                content = ""
            return {"key": key, "kind": "profile", "path": str(path), "writable": writable, "can_gui_edit": can_gui, "exists": path.is_file(), "content": content}
        path, kind, _ = self._resolve_config_target(key, user=None)
        # Verify visibility on linked profile
        pid = key[len("ko_sync:"):]
        prof = self.get_profile(pid, user=user)
        writable = bool(can_operate_repo(prof, user)) if user is not None else True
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
        return {"key": key, "kind": kind, "path": str(path), "writable": writable, "exists": path.is_file(), "content": content}

    def write_config_file(
        self,
        key: str,
        content: str,
        user: Optional[Dict[str, Any]] = None,
        allow_create: bool = False,
        raw_text_edit: bool = True,
    ) -> Dict[str, Any]:
        path, kind, owner_user = self._resolve_config_target(key, user=user, allow_create=allow_create)
        is_admin = (user is None) or (user.get("role") == "admin")
        if raw_text_edit and kind == "profile" and not is_admin:
            raise PermissionError("普通成员请使用“编辑”窗口修改 Profile，原始 Bash 源码文本编辑仅限管理员")

        # Normalize to pure Unix LF
        norm_content = (content or "").replace("\r\n", "\n").replace("\r", "\n")
        if norm_content and not norm_content.endswith("\n"):
            norm_content += "\n"

        if kind == "ko_sync" and not is_admin:
            if re.search(r"^\s*KO_SYNC_MAP\s*=", norm_content, re.M) or "$(" in norm_content or "`" in norm_content:
                raise PermissionError("普通成员编辑 ko_sync.conf 仅允许声明式 <源>:<目标> 或 NONE 行，不允许使用 Bash 数组或命令替换语法")

        # Syntax check for bash profiles or bash-array ko_sync.conf
        needs_bash_check = (kind == "profile") or bool(re.search(r"^\s*KO_SYNC_MAP\s*=", norm_content, re.M))
        if needs_bash_check:
            fd, tmp_check = tempfile.mkstemp(prefix="rk_cfg_chk_", suffix=".sh", dir="/tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(norm_content)
                os.chmod(tmp_check, 0o644)
                proc = subprocess.run(["bash", "-n", tmp_check], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                if proc.returncode != 0:
                    raise ValueError(f"配置文件 Bash 语法检查未通过:\n{proc.stderr.strip()}")
                if kind == "profile":
                    # Parse candidate profile to prevent owner spoofing or archive key collision across accounts
                    parsed_new = parse_profile_file(Path(tmp_check))
                    new_owner = parsed_new.get("owner", "")
                    if user is not None and user.get("role") != "admin":
                        if new_owner != user.get("username"):
                            raise PermissionError("普通账号保存 Profile 时，PROFILE_OWNER 必须为本人账号，不可修改为他人或留空")
                    new_psafe = parsed_new.get("profile_safe", "")
                    raw_new_rel = str(parsed_new.get("RELEASE_OUT_DIR") or "").strip()
                    if not raw_new_rel or raw_new_rel == str(Path(tmp_check).parent.parent / "out"):
                        raw_new_rel = str(self.tool_dir / "out")
                    new_rel_out = os.path.realpath(raw_new_rel)
                    cur_fname = path.name
                    for other in self._list_all_profiles_raw():
                        if other.get("id") == cur_fname or other.get("parse_error"):
                            continue
                        other_rel_out = os.path.realpath(other.get("RELEASE_OUT_DIR", "") or str(self.tool_dir / "out"))
                        if other.get("profile_safe") == new_psafe and other_rel_out == new_rel_out:
                            raise ValueError(
                                f"归档目录标识 ({new_psafe}) 与已有 Profile 冲突，请在配置中设置唯一的 PROFILE_ARCHIVE_KEY 以防归档产物互相覆盖"
                            )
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

    def _detect_dir_hints(self, dir_path: str) -> List[str]:
        hints: List[str] = []
        try:
            has_git = os.path.exists(os.path.join(dir_path, ".git"))
            if os.path.isfile(os.path.join(dir_path, "build.sh")) or os.path.isdir(os.path.join(dir_path, "rockdev")):
                hints.append("SDK")
            if has_git and (os.path.isfile(os.path.join(dir_path, "base.conf")) or os.path.isdir(os.path.join(dir_path, "overlay"))):
                hints.append("ROOTFS 仓")
            elif has_git:
                hints.append("Git")
        except Exception:
            pass
        return hints

    def _quick_fs_roots(self) -> List[Dict[str, str]]:
        roots: List[Dict[str, str]] = []
        seen = set()

        def _add(label: str, path_str: str) -> None:
            if not path_str or not os.path.isdir(path_str):
                return
            norm = os.path.normpath(path_str)
            if norm in seen:
                return
            seen.add(norm)
            roots.append({"label": label, "path": norm})

        # Discover mounted subdirectories under /mnt and /media
        if os.path.isdir("/mnt"):
            try:
                for ent in sorted(os.scandir("/mnt"), key=lambda e: e.name):
                    if ent.is_dir(follow_symlinks=True) and not ent.name.startswith("."):
                        _add(f"/mnt/{ent.name}", ent.path)
            except Exception:
                pass
            _add("/mnt", "/mnt")

        invoker = _default_sdk_user()
        try:
            inv_home = pwd.getpwnam(invoker).pw_dir
            _add(f"构建用户主目录 ({invoker})", inv_home)
        except Exception:
            pass

        _add("/home", "/home")
        _add("rootfs-kit 工具目录", str(self.tool_dir))
        _add("/tmp", "/tmp")
        _add("根目录 /", "/")
        return roots

    def browse_filesystem(
        self,
        raw_path: str = "",
        mode: str = "any",
        show_hidden: bool = False,
    ) -> Dict[str, Any]:
        """Read-only server filesystem browser for picking SDK/repo/image paths in Web GUI."""
        if mode not in ("dir", "file", "any"):
            mode = "any"
        quick_roots = self._quick_fs_roots()

        target = (raw_path or "").strip()
        if not target:
            target = quick_roots[0]["path"] if quick_roots else "/"

        # If target is a file or does not exist yet, walk up to nearest existing directory
        target = os.path.normpath(target)
        if not target.startswith("/"):
            target = "/"
        fallback_note = ""
        probe = target
        while probe != "/" and not os.path.isdir(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                probe = "/"
                break
            probe = parent
        if probe != target:
            fallback_note = f"路径 {target} 尚不存在或为文件，已定位到目录 {probe}"
        cur_dir = probe

        entries: List[Dict[str, Any]] = []
        error_msg = ""
        truncated = False
        max_entries = 500
        try:
            raw_items = list(os.scandir(cur_dir))
            dirs = []
            files = []
            for ent in raw_items:
                name = ent.name
                if not show_hidden and name.startswith("."):
                    continue
                try:
                    is_dir = ent.is_dir(follow_symlinks=True)
                except OSError:
                    is_dir = False
                if mode == "dir" and not is_dir:
                    continue
                try:
                    st = ent.stat(follow_symlinks=True)
                    size = 0 if is_dir else st.st_size
                    mtime = datetime.fromtimestamp(st.st_mtime).astimezone().strftime("%Y-%m-%d %H:%M")
                except OSError:
                    size = 0
                    mtime = ""
                rec = {
                    "name": name,
                    "path": os.path.join(cur_dir, name),
                    "is_dir": is_dir,
                    "size_bytes": size,
                    "mtime": mtime,
                    "hints": self._detect_dir_hints(ent.path) if is_dir else [],
                }
                if is_dir:
                    dirs.append(rec)
                else:
                    files.append(rec)
            dirs.sort(key=lambda x: x["name"].lower())
            files.sort(key=lambda x: x["name"].lower())
            combined = dirs + files
            if len(combined) > max_entries:
                truncated = True
                combined = combined[:max_entries]
            entries = combined
        except PermissionError:
            error_msg = f"无权读取目录: {cur_dir}"
        except Exception as exc:
            error_msg = f"读取目录失败: {exc}"

        # Breadcrumbs
        breadcrumbs: List[Dict[str, str]] = [{"name": "/", "path": "/"}]
        if cur_dir != "/":
            acc = ""
            for part in cur_dir.strip("/").split("/"):
                acc += "/" + part
                breadcrumbs.append({"name": part, "path": acc})

        parent_dir = os.path.dirname(cur_dir) if cur_dir != "/" else ""
        return {
            "current_path": cur_dir,
            "parent": parent_dir,
            "current_hints": self._detect_dir_hints(cur_dir),
            "breadcrumbs": breadcrumbs,
            "quick_roots": quick_roots,
            "entries": entries,
            "truncated": truncated,
            "fallback_note": fallback_note,
            "error": error_msg,
            "can_mkdir": self._is_mkdir_allowed(cur_dir),
        }

    def _is_mkdir_allowed(self, parent_dir: str) -> bool:
        norm = os.path.realpath(parent_dir)
        allowed_bases = ["/mnt", "/home", "/tmp", os.path.realpath(str(self.tool_dir))]
        for base in allowed_bases:
            if norm == base or norm.startswith(base + os.sep):
                return True
        return False

    def create_fs_directory(self, parent_path: str, name: str) -> Dict[str, Any]:
        parent_path = (parent_path or "").strip()
        name = (name or "").strip()
        if not parent_path or not os.path.isdir(parent_path):
            raise FileNotFoundError(f"父目录不存在: {parent_path}")
        if not self._is_mkdir_allowed(parent_path):
            raise PermissionError("仅允许在 /mnt、/home、/tmp 或工具目录下新建子目录（禁止修改系统目录）")
        if not name or "/" in name or "\\" in name or name in (".", "..") or any(c in name for c in ("\n", "\r", "\x00")):
            raise ValueError("目录名包含非法字符")
        target = Path(os.path.realpath(parent_path)) / name
        if target.exists():
            raise ValueError(f"目标已存在: {target}")
        target.mkdir(parents=False, exist_ok=False)
        chown_to_user(target, _default_sdk_user())
        chown_to_invoker(target)
        return {"ok": True, "path": str(target), "name": name}
