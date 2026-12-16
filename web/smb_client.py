#!/usr/bin/env python3
"""Zero-dependency SMB/CIFS client wrapper around smbclient with strict per-user auth isolation."""

import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


_LS_LINE_RE = re.compile(
    r"^\s{2}(.+?)\s+([ADHSRN]+)\s+(\d+)\s+([A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4})\s*$"
)
_BLOCKS_RE = re.compile(r"(\d+)\s+blocks\s+of\s+size\s+(\d+)\.\s+(\d+)\s+blocks\s+available")
_SHARE_LINE_RE = re.compile(r"^\s+(.+?)\s+(Disk|Printer|IPC)\s*(.*)$")
_DATE8_SEP_RE = re.compile(r"(?<!\d)(20\d{2})([-_.])(0[1-9]|1[0-2])\2(0[1-9]|[12]\d|3[01])(?!\d)")
_DATE8_RE = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
_DATE6_SEP_RE = re.compile(r"(?<!\d)(\d{2})([-_.])(0[1-9]|1[0-2])\2(0[1-9]|[12]\d|3[01])(?!\d)")
_DATE6_RE = re.compile(r"(?<!\d)(\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")

_IMG_EXTS = (".img", ".7z", ".zip", ".tar.gz", ".tgz", ".img.zst", ".ext4")


def smbclient_available() -> bool:
    return shutil.which("smbclient") is not None


def _check_smbclient() -> str:
    exe = shutil.which("smbclient")
    if not exe:
        raise RuntimeError("宿主机未安装 smbclient 工具，请先执行 apt-get install -y smbclient")
    return exe


def _smb_quote(val: str) -> str:
    """Escape a path or argument inside double-quoted smbclient -c command."""
    s = str(val or "")
    if any(ch in s for ch in ("\x00", "\n", "\r", '"')):
        raise ValueError("SMB 路径包含不支持的控制字符或双引号")
    return f'"{s}"'


def _validate_segment(seg: str) -> str:
    s = str(seg or "").strip()
    if not s or s in (".", ".."):
        raise ValueError(f"非法的路径名称: {seg!r}")
    if any(ch in s for ch in ("/", "\\", "\x00", "\n", "\r", '"', ":", "*", "?", "<", ">", "|")):
        raise ValueError(f"名称包含 Windows/SMB 禁止字符: {seg!r}")
    return s


def parse_unc_path(raw_path: str, default_server: str = "") -> Dict[str, Any]:
    """Parse Windows UNC (\\\\host\\share\\dir\\...) or //host/share/dir into structured parts."""
    raw = (raw_path or "").strip()
    default_srv = (default_server or "").strip().lstrip("\\/").split("\\")[0].split("/")[0]
    if not raw:
        return {
            "server": default_srv,
            "share": "",
            "rel_parts": [],
            "rel_path": "",
            "unc_path": f"\\\\{default_srv}" if default_srv else "",
        }

    norm = raw.replace("/", "\\").strip()
    server = ""
    rest = ""
    if norm.startswith("\\\\"):
        body = norm.lstrip("\\")
        parts = [p for p in body.split("\\") if p]
        if not parts:
            raise ValueError("请输入有效的 SMB 服务器地址或 UNC 路径（例如 \\\\192.168.x.x\\共享名）")
        server = parts[0].strip()
        rest_parts = parts[1:]
    else:
        if not default_srv:
            raise ValueError("请输入完整的 UNC 路径（例如 \\\\192.168.x.x\\共享名\\目录），或先配置默认 SMB 服务器地址")
        server = default_srv
        rest_parts = [p for p in norm.lstrip("\\").split("\\") if p]

    if not server or any(ch in server for ch in ("\x00", "\n", "\r", " ", "/", "\\", '"', "'")):
        raise ValueError(f"非法的 SMB 服务器地址: {server!r}")

    share = ""
    rel_parts: List[str] = []
    if rest_parts:
        share = rest_parts[0].strip()
        if share in (".", "..") or any(ch in share for ch in ("\x00", "\n", "\r", '"', "/", "\\")):
            raise ValueError(f"非法的共享名称: {share!r}")
        for seg in rest_parts[1:]:
            rel_parts.append(_validate_segment(seg))

    unc = format_unc_path(server, share, rel_parts)
    return {
        "server": server,
        "share": share,
        "rel_parts": rel_parts,
        "rel_path": "/".join(rel_parts),
        "unc_path": unc,
    }


def format_unc_path(server: str, share: str = "", rel_parts: Optional[List[str]] = None) -> str:
    srv = (server or "").strip().lstrip("\\/")
    if not srv:
        return ""
    if not share:
        return f"\\\\{srv}"
    parts = [p for p in (rel_parts or []) if p]
    if not parts:
        return f"\\\\{srv}\\{share}"
    return f"\\\\{srv}\\{share}\\" + "\\".join(parts)


class _TempAuthFile:
    """Context manager creating a 0600 temporary smbclient authentication file."""

    def __init__(self, username: str, password: str, domain: str = "") -> None:
        self.username = (username or "").strip()
        self.password = password or ""
        self.domain = (domain or "").strip()
        self._dir: Optional[Path] = None
        self.path: Optional[Path] = None

    def __enter__(self) -> Path:
        self._dir = Path(tempfile.mkdtemp(prefix="rk_smb_auth_", dir="/tmp"))
        os.chmod(str(self._dir), 0o700)
        p = self._dir / "auth"
        lines = [f"username={self.username}", f"password={self.password}"]
        if self.domain:
            lines.append(f"domain={self.domain}")
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(str(p), 0o600)
        self.path = p
        return p

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._dir:
            shutil.rmtree(str(self._dir), ignore_errors=True)
            self._dir = None
            self.path = None


def _friendly_smb_error(raw_out: str, rc: int) -> str:
    txt = (raw_out or "").strip()
    if "NT_STATUS_LOGON_FAILURE" in txt:
        return "SMB 登录认证失败：用户名或密码不正确（请检查个人 SMB 账号密码）"
    if "NT_STATUS_ACCESS_DENIED" in txt:
        return "SMB 权限不足（ACCESS_DENIED）：当前个人账号无权访问或写入该共享/目录"
    if "NT_STATUS_BAD_NETWORK_NAME" in txt:
        return "指定的共享名称不存在或不可访问（NT_STATUS_BAD_NETWORK_NAME）"
    if "NT_STATUS_OBJECT_NAME_NOT_FOUND" in txt or "NT_STATUS_OBJECT_PATH_NOT_FOUND" in txt:
        return "目标目录或文件在公用服务器上不存在"
    if "NT_STATUS_HOST_UNREACHABLE" in txt or "NT_STATUS_CONNECTION_REFUSED" in txt or "NT_STATUS_IO_TIMEOUT" in txt:
        return "无法连接到 SMB 公用服务器，请检查服务器 IP 与网络连通性"
    if "NT_STATUS_ACCOUNT_LOCKED_OUT" in txt:
        return "SMB 账号已被服务器锁定，请联系管理员解锁"
    if "NT_STATUS_DISK_FULL" in txt:
        return "公用服务器目标磁盘空间不足（NT_STATUS_DISK_FULL）"
    first_lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    tail = " | ".join(first_lines[-3:]) if first_lines else f"exit={rc}"
    return f"SMB 操作失败: {tail}"


def _run_smbclient(
    args: List[str],
    username: str,
    password: str,
    timeout: int = 30,
) -> Tuple[int, str]:
    exe = _check_smbclient()
    if not username:
        raise ValueError("未配置个人 SMB 用户名，请先填写您的公用服务器账号和密码")
    with _TempAuthFile(username, password) as auth_path:
        cmd = [exe] + args + ["-A", str(auth_path)]
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or ""


def list_shares(
    server: str,
    username: str,
    password: str,
    include_hidden: bool = False,
) -> List[Dict[str, str]]:
    srv = (server or "").strip().lstrip("\\/")
    if not srv:
        raise ValueError("请先填写 SMB 服务器地址")
    rc, out = _run_smbclient(["-L", f"//{srv}", "-g"], username, password, timeout=20)
    if rc != 0 and "Disk|" not in out:
        raise RuntimeError(_friendly_smb_error(out, rc))

    shares: List[Dict[str, str]] = []
    for ln in out.splitlines():
        if not ln.startswith("Disk|"):
            continue
        parts = ln.split("|", 2)
        if len(parts) < 2:
            continue
        name = parts[1].strip()
        comment = parts[2].strip() if len(parts) > 2 else ""
        if not name:
            continue
        if not include_hidden and name.endswith("$"):
            continue
        shares.append({"name": name, "comment": comment})
    shares.sort(key=lambda s: s["name"].lower())
    return shares


def _parse_ls_output(out: str) -> Dict[str, Any]:
    dirs: List[Dict[str, Any]] = []
    files: List[Dict[str, Any]] = []
    total_bytes = 0
    free_bytes = 0

    for ln in (out or "").splitlines():
        bm = _BLOCKS_RE.search(ln)
        if bm:
            blk_total = int(bm.group(1))
            blk_sz = int(bm.group(2))
            blk_free = int(bm.group(3))
            total_bytes = blk_total * blk_sz
            free_bytes = blk_free * blk_sz
            continue
        m = _LS_LINE_RE.match(ln)
        if not m:
            continue
        name = m.group(1).strip()
        attrs = m.group(2)
        size = int(m.group(3))
        date_str = m.group(4)
        if name in (".", ".."):
            continue
        ts = 0.0
        mtime_iso = date_str
        try:
            dt = datetime.strptime(date_str, "%a %b %d %H:%M:%S %Y")
            ts = dt.timestamp()
            mtime_iso = dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
        is_dir = "D" in attrs
        entry = {
            "name": name,
            "is_dir": is_dir,
            "size_bytes": size,
            "mtime": mtime_iso,
            "mtime_ts": ts,
            "attrs": attrs,
        }
        if is_dir:
            dirs.append(entry)
        else:
            files.append(entry)

    dirs.sort(key=lambda x: (-x["mtime_ts"], x["name"].lower()))
    files.sort(key=lambda x: (-x["mtime_ts"], x["name"].lower()))
    return {
        "dirs": dirs,
        "files": files,
        "total_bytes": total_bytes,
        "free_bytes": free_bytes,
    }


def list_dir(
    server: str,
    share: str,
    rel_parts: List[str],
    username: str,
    password: str,
) -> Dict[str, Any]:
    if not server or not share:
        raise ValueError("缺少 SMB 服务器或共享名称")
    cmds: List[str] = []
    if rel_parts:
        win_rel = "\\".join(rel_parts)
        cmds.append(f"cd {_smb_quote(win_rel)}")
    cmds.append("ls")
    rc, out = _run_smbclient(
        [f"//{server}/{share}", "-c", "; ".join(cmds)],
        username,
        password,
        timeout=25,
    )
    if rc != 0:
        if "NT_STATUS_OBJECT_NAME_NOT_FOUND" in out or "NT_STATUS_OBJECT_PATH_NOT_FOUND" in out:
            return {
                "exists": False,
                "dirs": [],
                "files": [],
                "total_bytes": 0,
                "free_bytes": 0,
            }
        raise RuntimeError(_friendly_smb_error(out, rc))

    parsed = _parse_ls_output(out)
    parsed["exists"] = True
    return parsed


def mkdir_p(
    server: str,
    share: str,
    rel_parts: List[str],
    username: str,
    password: str,
) -> None:
    if not server or not share:
        raise ValueError("缺少 SMB 服务器或共享名称")
    if not rel_parts:
        return
    clean_parts = [_validate_segment(p) for p in rel_parts]
    # Create progressively so missing intermediate levels are also created
    cmds: List[str] = []
    for seg in clean_parts:
        q = _smb_quote(seg)
        cmds.append(f"mkdir {q}")
        cmds.append(f"cd {q}")
    rc, out = _run_smbclient(
        [f"//{server}/{share}", "-c", "; ".join(cmds)],
        username,
        password,
        timeout=25,
    )
    # Verify target directory actually exists (smbclient returns non-zero if mkdir hits COLLISION on existing dir)
    chk = list_dir(server, share, clean_parts, username, password)
    if not chk.get("exists"):
        raise RuntimeError(_friendly_smb_error(out, rc))


def replace_date_in_filename(filename: str, today: Optional[datetime] = None) -> str:
    """Replace date token (YYYY-MM-DD / YYYYMMDD / YY-MM-DD / YYMMDD) in filename with today's date."""
    dt = today or datetime.now()
    name = str(filename or "").strip()
    if not name:
        return ""
    m8s = _DATE8_SEP_RE.search(name)
    if m8s:
        sep = m8s.group(2)
        return _DATE8_SEP_RE.sub(dt.strftime(f"%Y{sep}%m{sep}%d"), name, count=1)
    if _DATE8_RE.search(name):
        return _DATE8_RE.sub(dt.strftime("%Y%m%d"), name, count=1)
    m6s = _DATE6_SEP_RE.search(name)
    if m6s:
        sep = m6s.group(2)
        return _DATE6_SEP_RE.sub(dt.strftime(f"%y{sep}%m{sep}%d"), name, count=1)
    if _DATE6_RE.search(name):
        return _DATE6_RE.sub(dt.strftime("%y%m%d"), name, count=1)
    # If no date found, insert -YYMMDD before extension
    stem, ext = os.path.splitext(name)
    if stem.lower().endswith(".tar") and ext.lower() in (".gz", ".xz", ".bz2"):
        stem2, ext2 = os.path.splitext(stem)
        return f"{stem2}-{dt.strftime('%y%m%d')}{ext2}{ext}"
    if stem.lower().endswith(".img") and ext.lower() == ".zst":
        stem2, ext2 = os.path.splitext(stem)
        return f"{stem2}-{dt.strftime('%y%m%d')}{ext2}{ext}"
    return f"{stem}-{dt.strftime('%y%m%d')}{ext}"


def _is_image_filename(name: str) -> bool:
    low = (name or "").lower()
    return any(low.endswith(ext) for ext in _IMG_EXTS)


def inspect_publish_target_and_references(
    unc_path: str,
    username: str,
    password: str,
    default_server: str = "",
    fallback_stem: str = "",
    max_siblings: int = 8,
    today: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Inspect the chosen SMB publish directory AND scan sibling folders in its parent
    directory to discover historical image naming patterns and suggest today's filename.
    """
    parsed = parse_unc_path(unc_path, default_server=default_server)
    server = parsed["server"]
    share = parsed["share"]
    target_parts = parsed["rel_parts"]
    if not server or not share:
        raise ValueError("请选择具体的共享目录路径（至少包含服务器与共享名）")

    target_info = list_dir(server, share, target_parts, username, password)
    parent_parts = target_parts[:-1] if target_parts else []
    target_leaf = target_parts[-1] if target_parts else ""
    parent_unc = format_unc_path(server, share, parent_parts)
    parent_info = list_dir(server, share, parent_parts, username, password) if target_parts else target_info

    references: List[Dict[str, Any]] = []
    # Also check image files directly inside target or parent (if user publishes flat files)
    for f in target_info.get("files", []):
        if _is_image_filename(f["name"]):
            references.append({
                "folder": target_leaf or share,
                "filename": f["name"],
                "size_bytes": f["size_bytes"],
                "mtime": f["mtime"],
                "mtime_ts": f["mtime_ts"],
                "suggested": replace_date_in_filename(f["name"], today=today),
                "from_target": True,
            })

    # Scan newest sibling directories in a single batched smbclient invocation
    sib_dirs = [
        d for d in parent_info.get("dirs", [])
        if d["name"] != target_leaf
    ][:max_siblings]

    if sib_dirs:
        cmds: List[str] = []
        for sd in sib_dirs:
            sub_abs = "\\" + "\\".join(parent_parts + [sd["name"]])
            cmds.append(f"cd {_smb_quote(sub_abs)}")
            cmds.append("pwd")
            cmds.append("ls")
        rc, out = _run_smbclient(
            [f"//{server}/{share}", "-c", "; ".join(cmds)],
            username,
            password,
            timeout=30,
        )
        # Parse batched output delimited by "Current directory is \\server\share\...\subdir\"
        cur_folder = ""
        buckets: Dict[str, List[str]] = {}
        sib_name_set = {sd["name"]: sd for sd in sib_dirs}
        for ln in (out or "").splitlines():
            s = ln.strip()
            if s.startswith("Current directory is "):
                path_part = s[len("Current directory is "):].rstrip("\\/ ")
                leaf = path_part.split("\\")[-1] if "\\" in path_part else path_part.split("/")[-1]
                cur_folder = leaf if leaf in sib_name_set else ""
                if cur_folder:
                    buckets.setdefault(cur_folder, [])
                continue
            if cur_folder:
                buckets.setdefault(cur_folder, []).append(ln)

        for sd in sib_dirs:
            sub_parsed = _parse_ls_output("\n".join(buckets.get(sd["name"], [])))
            for f in sub_parsed.get("files", []):
                if _is_image_filename(f["name"]):
                    references.append({
                        "folder": sd["name"],
                        "filename": f["name"],
                        "size_bytes": f["size_bytes"],
                        "mtime": f["mtime"],
                        "mtime_ts": max(f["mtime_ts"], sd["mtime_ts"]),
                        "suggested": replace_date_in_filename(f["name"], today=today),
                        "from_target": False,
                    })

    # Also include flat image files directly in parent directory if any
    for f in parent_info.get("files", []):
        if _is_image_filename(f["name"]):
            references.append({
                "folder": "(同级文件)",
                "filename": f["name"],
                "size_bytes": f["size_bytes"],
                "mtime": f["mtime"],
                "mtime_ts": f["mtime_ts"],
                "suggested": replace_date_in_filename(f["name"], today=today),
                "from_target": False,
            })

    references.sort(key=lambda r: (-r["mtime_ts"], r["filename"].lower()))
    # Deduplicate by (folder, filename)
    seen = set()
    uniq_refs: List[Dict[str, Any]] = []
    for r in references:
        key = (r["folder"], r["filename"])
        if key not in seen:
            seen.add(key)
            uniq_refs.append(r)

    dt = today or datetime.now()
    if uniq_refs:
        suggested_name = uniq_refs[0]["suggested"]
    elif fallback_stem:
        clean_stem = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "-", fallback_stem).strip("-")
        suggested_name = f"{clean_stem}-{dt.strftime('%y%m%d')}.img"
    else:
        suggested_name = f"update-{dt.strftime('%y%m%d')}.img"

    return {
        "server": server,
        "share": share,
        "rel_parts": target_parts,
        "target_unc": parsed["unc_path"],
        "parent_unc": parent_unc,
        "target_exists": bool(target_info.get("exists")),
        "parent_exists": bool(parent_info.get("exists")),
        "existing_files": target_info.get("files", []),
        "free_bytes": target_info.get("free_bytes") or parent_info.get("free_bytes") or 0,
        "total_bytes": target_info.get("total_bytes") or parent_info.get("total_bytes") or 0,
        "references": uniq_refs[:12],
        "suggested_filename": suggested_name,
    }


def format_changelog_text(
    kernel_notes: str,
    rootfs_notes: str,
    image_filename: str = "",
    image_md5: str = "",
    rootfs_title: str = "Rootfs 修改",
) -> str:
    """Format release changelog with Kernel/Rootfs sections and optional image MD5 (UTF-8 + Windows CRLF)."""
    k = (kernel_notes or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    r = (rootfs_notes or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    r_title = (rootfs_title or "Rootfs 修改").replace("\r", "").replace("\n", "").strip() or "Rootfs 修改"
    md5_val = (image_md5 or "").strip().lower()
    img_name = (image_filename or "").strip()

    blocks: List[str] = []
    if k:
        blocks.append(f"【Kernel 修改】\n{k}")
    if r:
        blocks.append(f"【{r_title}】\n{r}")

    if md5_val:
        if img_name:
            blocks.append(f"【镜像校验】\n文件：{img_name}\nMD5：{md5_val}")
        else:
            blocks.append(f"【镜像校验】\nMD5：{md5_val}")

    if not blocks:
        return ""
    body = "\n\n".join(blocks) + "\n"
    return body.replace("\n", "\r\n")


def upload_file_with_progress(
    server: str,
    share: str,
    rel_parts: List[str],
    local_file: Path,
    remote_name: str,
    username: str,
    password: str,
    on_log: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    Upload a local file to SMB directory using native smbclient put, emitting periodic
    progress updates by polling remote file size, and verify exact final size.
    """
    exe = _check_smbclient()
    remote_clean = _validate_segment(remote_name)
    if not local_file.is_file():
        raise FileNotFoundError(f"本地源文件不存在: {local_file}")
    local_size = local_file.stat().st_size

    cmds: List[str] = []
    if rel_parts:
        cmds.append(f"cd {_smb_quote(chr(92).join(rel_parts))}")
    cmds.append(f"put {_smb_quote(str(local_file))} {_smb_quote(remote_clean)}")

    with _TempAuthFile(username, password) as auth_path:
        cmd = [exe, f"//{server}/{share}", "-A", str(auth_path), "-c", "; ".join(cmds)]
        t0 = time.time()
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        # Poll remote file size periodically while smbclient transfers at native wire speed
        last_poll = t0
        last_reported_mb = -1.0
        while proc.poll() is None:
            if cancel_check and cancel_check():
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                raise RuntimeError("用户中止了公用服务器发布任务")
            time.sleep(0.5)
            now = time.time()
            if local_size >= 20 * 1024 * 1024 and (now - last_poll) >= 3.0:
                last_poll = now
                try:
                    dinfo = list_dir(server, share, rel_parts, username, password)
                    cur_entry = next((f for f in dinfo.get("files", []) if f["name"] == remote_clean), None)
                    if cur_entry and on_log:
                        done_b = int(cur_entry.get("size_bytes", 0))
                        done_mb = done_b / (1024 ** 2)
                        tot_mb = local_size / (1024 ** 2)
                        pct = min(99.9, (done_b / local_size * 100.0)) if local_size > 0 else 0.0
                        elapsed = max(0.1, now - t0)
                        speed = done_mb / elapsed
                        if done_mb != last_reported_mb:
                            last_reported_mb = done_mb
                            on_log(
                                f"  [上传进度] {remote_clean}: {done_mb:.1f} MB / {tot_mb:.1f} MB "
                                f"({pct:.1f}%) · 平均 {speed:.1f} MB/s\n"
                            )
                except Exception:
                    pass

        out = proc.stdout.read() if proc.stdout else ""
        rc = proc.returncode
        elapsed = max(0.01, time.time() - t0)
        if rc != 0:
            raise RuntimeError(_friendly_smb_error(out, rc))

    # Post-upload size verification
    verify_dir = list_dir(server, share, rel_parts, username, password)
    rem_entry = next((f for f in verify_dir.get("files", []) if f["name"] == remote_clean), None)
    if not rem_entry:
        raise RuntimeError(f"远端校验失败：未在目标目录找到已上传文件 {remote_clean}")
    rem_size = int(rem_entry.get("size_bytes", -1))
    if rem_size != local_size:
        raise RuntimeError(
            f"远端文件大小校验不一致：{remote_clean} 本地 {local_size} 字节 vs 远端 {rem_size} 字节"
        )

    speed_mb = (local_size / (1024 ** 2)) / elapsed if local_size > 0 else 0.0
    return {
        "remote_name": remote_clean,
        "size_bytes": local_size,
        "elapsed_sec": round(elapsed, 2),
        "speed_mb_s": round(speed_mb, 1),
    }
