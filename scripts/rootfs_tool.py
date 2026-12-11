#!/usr/bin/env python3
"""RootFS diff extraction, reconstruction, comparison, and verification tool.

Stdlib-only (Python 3.8+) engine designed for Plan B:
  Base rootfs (Git LFS) + Git-tracked overlay/ & meta/ -> reproducible rootfs.
"""

import argparse
import base64
import fnmatch
import os
from pathlib import PurePosixPath
import re
import shutil
import stat
import sys
import tarfile
from typing import Dict, List, Optional, Set, Tuple


CHUNK_SIZE = 65536
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}
WINDOWS_INVALID_CHARS = set('<>:"\\|?*')


def escape_field(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def unescape_field(value: str) -> str:
    out: List[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "\\" and i + 1 < n:
            nxt = value[i + 1]
            if nxt == "\\":
                out.append("\\")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "r":
                out.append("\r")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def safe_relpath(relpath: str) -> str:
    relpath = relpath.strip("/")
    if not relpath or relpath == ".":
        raise ValueError(f"Invalid empty relative path: {relpath!r}")
    parts = PurePosixPath(relpath).parts
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe relative path: {relpath!r}")
    return "/".join(parts)


def safe_join(root: str, relpath: str) -> str:
    clean = safe_relpath(relpath)
    return os.path.join(root, *clean.split("/"))


def is_windows_safe_path(relpath: str) -> bool:
    for segment in relpath.split("/"):
        if not segment:
            return False
        if segment.endswith(".") or segment.endswith(" "):
            return False
        if any(ord(ch) < 32 or ch in WINDOWS_INVALID_CHARS for ch in segment):
            return False
        stem = segment.split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED_NAMES:
            return False
    return True


def _glob_to_regex(pattern: str) -> re.Pattern:
    """Convert an exclude.list pattern (with leading '/') to a compiled regex."""
    pat = pattern.strip()
    if not pat.startswith("/"):
        pat = "/" + pat

    dir_children_only = False
    if pat.endswith("/*"):
        dir_children_only = True
        pat = pat[:-2]

    i = 0
    n = len(pat)
    parts: List[str] = ["^"]
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                parts.append(".*")
                i += 2
                continue
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(ch))
        i += 1

    if dir_children_only:
        parts.append("/.+$")
    else:
        parts.append("$")

    return re.compile("".join(parts))


class ExcludeMatcher:
    def __init__(self, rules: Optional[List[Tuple[bool, re.Pattern, str]]] = None):
        self.rules = rules or []
        self.has_negations = any(neg for neg, _, _ in self.rules)

    @classmethod
    def from_file(cls, path: Optional[str]) -> "ExcludeMatcher":
        if not path or not os.path.isfile(path):
            return cls([])
        rules: List[Tuple[bool, re.Pattern, str]] = []
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                neg = False
                if line.startswith("!"):
                    neg = True
                    line = line[1:].strip()
                if not line:
                    continue
                rules.append((neg, _glob_to_regex(line), line))
        return cls(rules)

    def is_excluded(self, relpath: str) -> bool:
        norm = "/" + relpath.lstrip("/")
        excluded = False
        for neg, regex, _ in self.rules:
            if regex.match(norm):
                excluded = not neg
        return excluded


class Entry:
    __slots__ = (
        "relpath",
        "kind",
        "mode",
        "uid",
        "gid",
        "size",
        "mtime_ns",
        "dev",
        "ino",
        "nlink",
        "rdev",
        "target",
        "xattrs",
    )

    def __init__(
        self,
        relpath: str,
        kind: str,
        mode: int,
        uid: int,
        gid: int,
        size: int,
        mtime_ns: int,
        dev: int,
        ino: int,
        nlink: int,
        rdev: int = 0,
        target: str = "",
        xattrs: Optional[Dict[str, bytes]] = None,
    ):
        self.relpath = relpath
        self.kind = kind
        self.mode = mode
        self.uid = uid
        self.gid = gid
        self.size = size
        self.mtime_ns = mtime_ns
        self.dev = dev
        self.ino = ino
        self.nlink = nlink
        self.rdev = rdev
        self.target = target
        self.xattrs = xattrs or {}

    @property
    def mode_str(self) -> str:
        return f"{self.mode:04o}"

    @property
    def owner_str(self) -> str:
        return f"{self.uid}:{self.gid}"


def _read_xattrs(full_path: str) -> Dict[str, bytes]:
    if not hasattr(os, "listxattr"):
        return {}
    result: Dict[str, bytes] = {}
    try:
        names = os.listxattr(full_path, follow_symlinks=False)
    except OSError:
        return {}
    for name in sorted(names):
        try:
            result[name] = os.getxattr(full_path, name, follow_symlinks=False)
        except OSError:
            continue
    return result


def _entry_from_lstat(full_path: str, relpath: str) -> Optional[Entry]:
    st = os.lstat(full_path)
    fmt = stat.S_IFMT(st.st_mode)
    mode = stat.S_IMODE(st.st_mode)
    target = ""
    if fmt == stat.S_IFREG:
        kind = "file"
    elif fmt == stat.S_IFDIR:
        kind = "dir"
    elif fmt == stat.S_IFLNK:
        kind = "symlink"
        target = os.readlink(full_path)
    elif fmt == stat.S_IFCHR:
        kind = "char"
    elif fmt == stat.S_IFBLK:
        kind = "block"
    elif fmt == stat.S_IFIFO:
        kind = "fifo"
    elif fmt == stat.S_IFSOCK:
        return None
    else:
        return None

    return Entry(
        relpath=relpath,
        kind=kind,
        mode=mode,
        uid=st.st_uid,
        gid=st.st_gid,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        dev=st.st_dev,
        ino=st.st_ino,
        nlink=st.st_nlink,
        rdev=st.st_rdev,
        target=target,
        xattrs=_read_xattrs(full_path),
    )


def scan_tree(root: str, matcher: ExcludeMatcher) -> Dict[str, Entry]:
    root = os.path.abspath(root)
    entries: Dict[str, Entry] = {}

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")

        # Evaluate subdirectories (and note: os.walk keeps symlinked dirs in dirnames if not followed)
        kept_dirs: List[str] = []
        for dname in sorted(dirnames):
            child_rel = f"{rel_dir}/{dname}" if rel_dir else dname
            if matcher.is_excluded(child_rel):
                if matcher.has_negations:
                    kept_dirs.append(dname)
                continue
            full_child = os.path.join(dirpath, dname)
            entry = _entry_from_lstat(full_child, child_rel)
            if entry is None:
                continue
            entries[child_rel] = entry
            if entry.kind == "dir":
                # If /dir/* is excluded and no negations exist, don't descend into dir
                if matcher.has_negations or not matcher.is_excluded(child_rel + "/__probe__"):
                    kept_dirs.append(dname)

        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            child_rel = f"{rel_dir}/{fname}" if rel_dir else fname
            if matcher.is_excluded(child_rel):
                continue
            full_child = os.path.join(dirpath, fname)
            entry = _entry_from_lstat(full_child, child_rel)
            if entry is not None:
                entries[child_rel] = entry

    return entries


def files_equal(path_a: str, path_b: str, entry_a: Entry, entry_b: Entry, fast: bool = False) -> bool:
    if entry_a.size != entry_b.size:
        return False
    if fast and entry_a.mtime_ns == entry_b.mtime_ns:
        return True
    with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
        while True:
            ca = fa.read(CHUNK_SIZE)
            cb = fb.read(CHUNK_SIZE)
            if ca != cb:
                return False
            if not ca:
                return True


def _collapse_deleted_paths(paths: List[str]) -> List[str]:
    """Collapse child paths when an ancestor directory is already deleted."""
    sorted_paths = sorted(set(paths))
    collapsed: List[str] = []
    for p in sorted_paths:
        if any(p.startswith(parent + "/") for parent in collapsed):
            continue
        collapsed.append(p)
    return collapsed


def _extract_apt_packages(target_root: str) -> List[str]:
    status_file = os.path.join(target_root, "var", "lib", "dpkg", "status")
    if not os.path.isfile(status_file):
        return []
    packages: List[Tuple[str, str, str]] = []
    with open(status_file, "r", encoding="utf-8", errors="replace") as fh:
        pkg = ""
        ver = ""
        arch = ""
        status = ""
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                if pkg and "install ok installed" in status:
                    packages.append((pkg, ver, arch))
                pkg = ver = arch = status = ""
                continue
            if line.startswith("Package: "):
                pkg = line[9:].strip()
            elif line.startswith("Version: "):
                ver = line[9:].strip()
            elif line.startswith("Architecture: "):
                arch = line[14:].strip()
            elif line.startswith("Status: "):
                status = line[8:].strip()
        if pkg and "install ok installed" in status:
            packages.append((pkg, ver, arch))
    packages.sort(key=lambda x: (x[0], x[2], x[1]))
    return [f"{p}\t{v}\t{a}" for p, v, a in packages]


def _clear_overlay_dir(overlay_dir: str) -> None:
    os.makedirs(overlay_dir, exist_ok=True)
    for item in os.listdir(overlay_dir):
        if item == ".gitkeep":
            continue
        full = os.path.join(overlay_dir, item)
        if os.path.islink(full) or not os.path.isdir(full):
            os.unlink(full)
        else:
            shutil.rmtree(full)
    gitkeep = os.path.join(overlay_dir, ".gitkeep")
    if not os.path.exists(gitkeep):
        with open(gitkeep, "w", encoding="utf-8"):
            pass


def _write_lines(path: str, header: str, lines: List[str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(header.rstrip("\n") + "\n")
        for line in lines:
            fh.write(line + "\n")


def cmd_extract(args: argparse.Namespace) -> int:
    base_root = os.path.abspath(args.base)
    target_root = os.path.abspath(args.target)
    repo_root = os.path.abspath(args.repo)
    matcher = ExcludeMatcher.from_file(args.exclude)

    print(f"[1/4] 扫描 Base 目录: {base_root}")
    base_entries = scan_tree(base_root, matcher)
    print(f"      Base 条目数: {len(base_entries)}")

    print(f"[2/4] 扫描 Target 目录: {target_root}")
    target_entries = scan_tree(target_root, matcher)
    print(f"      Target 条目数: {len(target_entries)}")

    overlay_dir = os.path.join(repo_root, "overlay")
    meta_dir = os.path.join(repo_root, "meta")
    os.makedirs(meta_dir, exist_ok=True)
    _clear_overlay_dir(overlay_dir)

    special_tar_path = os.path.join(meta_dir, "special_files.tar.gz")
    if os.path.exists(special_tar_path):
        os.unlink(special_tar_path)

    # 1. Deletions & type replacements
    raw_deleted: List[str] = []
    for p, b_ent in base_entries.items():
        t_ent = target_entries.get(p)
        if t_ent is None or t_ent.kind != b_ent.kind:
            raw_deleted.append(p)
    deleted_list = _collapse_deleted_paths(raw_deleted)

    # 2. Identify non-empty vs empty directories in Target
    non_empty_dirs: Set[str] = set()
    for p in target_entries:
        parent = p.rsplit("/", 1)[0] if "/" in p else ""
        while parent:
            if parent in non_empty_dirs:
                break
            non_empty_dirs.add(parent)
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""

    # 3. Group hardlinks in Target regular files
    inode_groups: Dict[Tuple[int, int], List[str]] = {}
    for p, t_ent in target_entries.items():
        if t_ent.kind == "file" and t_ent.nlink > 1:
            inode_groups.setdefault((t_ent.dev, t_ent.ino), []).append(p)

    hardlink_canon: Dict[str, str] = {}
    for _, paths in inode_groups.items():
        if len(paths) < 2:
            continue
        paths_sorted = sorted(paths)
        # Prefer an unchanged file in Base as canonical so overlay stays minimal
        canon = None
        for cand in paths_sorted:
            b_ent = base_entries.get(cand)
            t_ent = target_entries[cand]
            if (
                b_ent is not None
                and b_ent.kind == "file"
                and files_equal(
                    os.path.join(base_root, cand),
                    os.path.join(target_root, cand),
                    b_ent,
                    t_ent,
                    fast=args.fast,
                )
            ):
                canon = cand
                break
        if canon is None:
            canon = paths_sorted[0]
        for p in paths_sorted:
            if p != canon:
                hardlink_canon[p] = canon

    # 4. Collect diffs
    files_to_copy: List[str] = []
    permissions_rows: List[Tuple[str, str]] = []  # (path, line)
    symlinks_rows: List[Tuple[str, str]] = []
    empty_dirs_rows: List[Tuple[str, str]] = []
    special_rows: List[Tuple[str, str]] = []

    print("[3/4] 计算差异与元数据...")
    for p in sorted(target_entries.keys()):
        t_ent = target_entries[p]
        b_ent = base_entries.get(p)
        type_changed = b_ent is None or b_ent.kind != t_ent.kind

        if t_ent.kind == "file":
            if p in hardlink_canon:
                canon = hardlink_canon[p]
                b_canon = base_entries.get(canon)
                need_link = (
                    type_changed
                    or b_canon is None
                    or b_canon.kind != "file"
                    or (b_ent.dev, b_ent.ino) != (b_canon.dev, b_canon.ino)
                    or not files_equal(
                        os.path.join(base_root, canon),
                        os.path.join(target_root, canon),
                        b_canon,
                        target_entries[canon],
                        fast=args.fast,
                    )
                )
                if need_link:
                    special_rows.append(
                        (p, f"hardlink\t{escape_field(canon)}\t{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                    )
                continue

            content_changed = type_changed or not files_equal(
                os.path.join(base_root, p),
                os.path.join(target_root, p),
                b_ent,
                t_ent,
                fast=args.fast,
            )
            meta_changed = (
                type_changed
                or b_ent.mode != t_ent.mode
                or b_ent.uid != t_ent.uid
                or b_ent.gid != t_ent.gid
            )
            if content_changed:
                files_to_copy.append(p)
                permissions_rows.append(
                    (p, f"{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                )
            elif meta_changed:
                permissions_rows.append(
                    (p, f"{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                )

        elif t_ent.kind == "dir":
            is_empty = p not in non_empty_dirs
            if type_changed and is_empty:
                empty_dirs_rows.append(
                    (p, f"{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                )
            if (
                type_changed
                or b_ent.mode != t_ent.mode
                or b_ent.uid != t_ent.uid
                or b_ent.gid != t_ent.gid
            ):
                permissions_rows.append(
                    (p, f"{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                )

        elif t_ent.kind == "symlink":
            if (
                type_changed
                or b_ent.target != t_ent.target
                or b_ent.uid != t_ent.uid
                or b_ent.gid != t_ent.gid
            ):
                symlinks_rows.append(
                    (p, f"{t_ent.owner_str}\t{escape_field(t_ent.target)}\t{escape_field(p)}")
                )

        elif t_ent.kind in ("char", "block", "fifo"):
            detail = "-"
            if t_ent.kind in ("char", "block"):
                detail = f"{os.major(t_ent.rdev)}:{os.minor(t_ent.rdev)}"
            if (
                type_changed
                or b_ent.rdev != t_ent.rdev
                or b_ent.mode != t_ent.mode
                or b_ent.uid != t_ent.uid
                or b_ent.gid != t_ent.gid
            ):
                special_rows.append(
                    (p, f"{t_ent.kind}\t{detail}\t{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                )

        # Xattrs (apply to non-symlink or symlink alike if changed)
        b_xattrs = {} if type_changed else b_ent.xattrs
        if t_ent.xattrs != b_xattrs and t_ent.xattrs:
            for attr_name, attr_val in sorted(t_ent.xattrs.items()):
                b64 = base64.b64encode(attr_val).decode("ascii")
                detail = f"{escape_field(attr_name)}={b64}"
                special_rows.append(
                    (p, f"xattr\t{detail}\t{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                )

    # 5. Detect Windows-unsafe paths & case-insensitive collisions in overlay/
    lower_seen: Dict[str, Set[str]] = {}
    for p in files_to_copy:
        parts = p.split("/")
        for idx in range(1, len(parts) + 1):
            sub_orig = "/".join(parts[:idx])
            sub_low = sub_orig.lower()
            lower_seen.setdefault(sub_low, set()).add(sub_orig)
    colliding_prefixes = {
        orig for group in lower_seen.values() if len(group) > 1 for orig in group
    }

    overlay_files: List[str] = []
    special_tar_files: List[str] = []
    for p in files_to_copy:
        parts = p.split("/")
        has_case_collision = any(
            "/".join(parts[:idx]) in colliding_prefixes for idx in range(1, len(parts) + 1)
        )
        if p == ".gitkeep" or not is_windows_safe_path(p) or has_case_collision:
            special_tar_files.append(p)
        else:
            overlay_files.append(p)

    print("[4/4] 写入 overlay/ 与 meta/ 清单...")
    for p in overlay_files:
        src = safe_join(target_root, p)
        dst = safe_join(overlay_dir, p)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)

    if special_tar_files:
        with tarfile.open(special_tar_path, "w:gz") as tf:
            for p in special_tar_files:
                src = safe_join(target_root, p)
                tf.add(src, arcname=p, recursive=False)
                t_ent = target_entries[p]
                special_rows.append(
                    (p, f"special_tar\tspecial_files.tar.gz\t{t_ent.mode_str}\t{t_ent.owner_str}\t{escape_field(p)}")
                )

    permissions_rows.sort(key=lambda x: x[0])
    symlinks_rows.sort(key=lambda x: x[0])
    empty_dirs_rows.sort(key=lambda x: x[0])
    special_rows.sort(key=lambda x: x[0])

    _write_lines(
        os.path.join(meta_dir, "permissions.tsv"),
        "# mode\tuid:gid\tpath",
        [row for _, row in permissions_rows],
    )
    _write_lines(
        os.path.join(meta_dir, "symlinks.tsv"),
        "# uid:gid\ttarget\tpath",
        [row for _, row in symlinks_rows],
    )
    _write_lines(
        os.path.join(meta_dir, "empty_dirs.list"),
        "# mode\tuid:gid\tpath",
        [row for _, row in empty_dirs_rows],
    )
    _write_lines(
        os.path.join(meta_dir, "deleted.list"),
        "# path",
        [escape_field(p) for p in deleted_list],
    )
    _write_lines(
        os.path.join(meta_dir, "special_nodes.tsv"),
        "# kind\tdetail\tmode\tuid:gid\tpath",
        [row for _, row in special_rows],
    )

    apt_lines = _extract_apt_packages(target_root)
    _write_lines(
        os.path.join(meta_dir, "apt_packages.txt"),
        "# 由 extract_diff.sh 从 /var/lib/dpkg/status 自动生成：package\tversion\tarch",
        apt_lines,
    )

    print("\n=== 提取完成 ===")
    print(f"  overlay 新增/修改文件 : {len(overlay_files)}")
    print(f"  special_tar 特殊文件名: {len(special_tar_files)}")
    print(f"  权限/属主变更条目     : {len(permissions_rows)}")
    print(f"  新增空目录            : {len(empty_dirs_rows)}")
    print(f"  新增/修改软链接       : {len(symlinks_rows)}")
    print(f"  删除路径              : {len(deleted_list)}")
    print(f"  特殊节点/硬链/xattr   : {len(special_rows)}")
    print(f"  已安装软件包记录      : {len(apt_lines)}")
    return 0


def _iter_data_lines(path: str) -> List[str]:
    if not os.path.isfile(path):
        return []
    lines: List[str] = []
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if not line or line.startswith("#"):
                continue
            lines.append(line)
    return lines


def _remove_existing(dest: str) -> None:
    if not os.path.lexists(dest):
        return
    if os.path.islink(dest) or not os.path.isdir(dest):
        os.unlink(dest)
    else:
        shutil.rmtree(dest)


def _chown_safe(path: str, uid: int, gid: int, allow_nonroot: bool, follow_symlinks: bool = True) -> None:
    try:
        if follow_symlinks:
            os.chown(path, uid, gid)
        else:
            os.lchown(path, uid, gid)
    except PermissionError:
        if allow_nonroot:
            print(f"[警告] 非 root 环境无法 chown {path} -> {uid}:{gid}", file=sys.stderr)
        else:
            raise


def cmd_apply(args: argparse.Namespace) -> int:
    target_root = os.path.abspath(args.target)
    repo_root = os.path.abspath(args.repo)
    overlay_dir = os.path.join(repo_root, "overlay")
    meta_dir = os.path.join(repo_root, "meta")
    allow_nonroot = args.allow_nonroot

    # 1. Deletions
    deleted_lines = _iter_data_lines(os.path.join(meta_dir, "deleted.list"))
    for raw in deleted_lines:
        rel = safe_relpath(unescape_field(raw))
        dest = safe_join(target_root, rel)
        _remove_existing(dest)

    # 2. Empty directories
    empty_dir_meta: Dict[str, Tuple[int, int, int]] = {}
    for line in _iter_data_lines(os.path.join(meta_dir, "empty_dirs.list")):
        mode_s, owner_s, path_s = line.split("\t", 2)
        rel = safe_relpath(unescape_field(path_s))
        uid_s, gid_s = owner_s.split(":", 1)
        empty_dir_meta[rel] = (int(mode_s, 8), int(uid_s), int(gid_s))
        dest = safe_join(target_root, rel)
        if os.path.lexists(dest) and (os.path.islink(dest) or not os.path.isdir(dest)):
            os.unlink(dest)
        os.makedirs(dest, exist_ok=True)

    # 3. Regular overlay files
    overlay_count = 0
    if os.path.isdir(overlay_dir):
        for dirpath, dirnames, filenames in os.walk(overlay_dir, followlinks=False):
            dirnames.sort()
            filenames.sort()
            rel_dir = os.path.relpath(dirpath, overlay_dir)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            for fname in filenames:
                if not rel_dir and fname == ".gitkeep":
                    continue
                rel = f"{rel_dir}/{fname}" if rel_dir else fname
                src = os.path.join(dirpath, fname)
                dest = safe_join(target_root, safe_relpath(rel))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.lexists(dest):
                    _remove_existing(dest)
                shutil.copyfile(src, dest)
                overlay_count += 1

    # 4. Special tar (Windows-unsafe filenames / case-colliding files)
    special_tar_path = os.path.join(meta_dir, "special_files.tar.gz")
    if os.path.isfile(special_tar_path):
        with tarfile.open(special_tar_path, "r:gz") as tf:
            for member in tf.getmembers():
                rel = safe_relpath(member.name)
                dest = safe_join(target_root, rel)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if member.isfile():
                    if os.path.lexists(dest):
                        _remove_existing(dest)
                    src_f = tf.extractfile(member)
                    if src_f is not None:
                        with src_f, open(dest, "wb") as out_f:
                            shutil.copyfileobj(src_f, out_f)

    # 5. Symlinks
    symlink_count = 0
    for line in _iter_data_lines(os.path.join(meta_dir, "symlinks.tsv")):
        owner_s, target_s, path_s = line.split("\t", 2)
        uid_s, gid_s = owner_s.split(":", 1)
        link_target = unescape_field(target_s)
        rel = safe_relpath(unescape_field(path_s))
        dest = safe_join(target_root, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _remove_existing(dest)
        os.symlink(link_target, dest)
        _chown_safe(dest, int(uid_s), int(gid_s), allow_nonroot, follow_symlinks=False)
        symlink_count += 1

    # 6. Special nodes (hardlink, char, block, fifo) + collect xattrs for after chmod
    xattr_entries: List[Tuple[str, str, bytes]] = []
    special_lines = _iter_data_lines(os.path.join(meta_dir, "special_nodes.tsv"))
    for line in special_lines:
        kind, detail, mode_s, owner_s, path_s = line.split("\t", 4)
        rel = safe_relpath(unescape_field(path_s))
        mode = int(mode_s, 8)
        uid_s, gid_s = owner_s.split(":", 1)
        uid, gid = int(uid_s), int(gid_s)
        dest = safe_join(target_root, rel)

        if kind == "xattr":
            attr_esc, b64 = detail.split("=", 1)
            xattr_entries.append((rel, unescape_field(attr_esc), base64.b64decode(b64)))
            continue
        if kind == "special_tar":
            continue

        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _remove_existing(dest)
        if kind == "hardlink":
            canon_rel = safe_relpath(unescape_field(detail))
            canon_dest = safe_join(target_root, canon_rel)
            os.link(canon_dest, dest)
        elif kind == "fifo":
            os.mkfifo(dest, mode)
            _chown_safe(dest, uid, gid, allow_nonroot)
            os.chmod(dest, mode)
        elif kind in ("char", "block"):
            maj_s, min_s = detail.split(":", 1)
            dev_type = stat.S_IFCHR if kind == "char" else stat.S_IFBLK
            try:
                os.mknod(dest, dev_type | mode, os.makedev(int(maj_s), int(min_s)))
                _chown_safe(dest, uid, gid, allow_nonroot)
                os.chmod(dest, mode)
            except PermissionError:
                if allow_nonroot:
                    print(f"[警告] 非 root 环境无法 mknod {dest}", file=sys.stderr)
                else:
                    raise

    # 7. Permissions & ownership (deepest-first, chown BEFORE chmod to preserve SUID/SGID!)
    perm_map: Dict[str, Tuple[int, int, int]] = dict(empty_dir_meta)
    for line in _iter_data_lines(os.path.join(meta_dir, "permissions.tsv")):
        mode_s, owner_s, path_s = line.split("\t", 2)
        rel = safe_relpath(unescape_field(path_s))
        uid_s, gid_s = owner_s.split(":", 1)
        perm_map[rel] = (int(mode_s, 8), int(uid_s), int(gid_s))

    sorted_perms = sorted(perm_map.items(), key=lambda kv: (-kv[0].count("/"), kv[0]))
    for rel, (mode, uid, gid) in sorted_perms:
        dest = safe_join(target_root, rel)
        if not os.path.lexists(dest) or os.path.islink(dest):
            continue
        _chown_safe(dest, uid, gid, allow_nonroot)
        os.chmod(dest, mode)

    # 8. Xattrs (applied after chown/chmod because chown clears security.capability)
    for rel, attr_name, raw_val in xattr_entries:
        dest = safe_join(target_root, rel)
        if not os.path.lexists(dest):
            continue
        try:
            os.setxattr(dest, attr_name, raw_val, follow_symlinks=False)
        except OSError as exc:
            if allow_nonroot:
                print(f"[警告] 无法设置 xattr {attr_name} on {dest}: {exc}", file=sys.stderr)
            else:
                raise

    print(
        f"已应用差异: 删除 {len(deleted_lines)} 项, 覆盖文件 {overlay_count} 个, "
        f"软链接 {symlink_count} 个, 权限修复 {len(sorted_perms)} 项"
    )
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    root_a = os.path.abspath(args.a)
    root_b = os.path.abspath(args.b)
    matcher = ExcludeMatcher.from_file(args.exclude)

    entries_a = scan_tree(root_a, matcher)
    entries_b = scan_tree(root_b, matcher)

    diffs: List[str] = []
    all_paths = sorted(set(entries_a.keys()) | set(entries_b.keys()))
    for p in all_paths:
        ea = entries_a.get(p)
        eb = entries_b.get(p)
        if ea is None:
            diffs.append(f"仅 B 存在: /{p} ({eb.kind})")
            continue
        if eb is None:
            diffs.append(f"仅 A 存在: /{p} ({ea.kind})")
            continue
        if ea.kind != eb.kind:
            diffs.append(f"类型不同: /{p} (A={ea.kind}, B={eb.kind})")
            continue
        if ea.uid != eb.uid or ea.gid != eb.gid:
            diffs.append(f"属主不同: /{p} (A={ea.owner_str}, B={eb.owner_str})")
        if ea.kind != "symlink" and ea.mode != eb.mode:
            diffs.append(f"权限不同: /{p} (A={ea.mode_str}, B={eb.mode_str})")
        if ea.kind == "symlink" and ea.target != eb.target:
            diffs.append(f"软链目标不同: /{p} (A={ea.target!r}, B={eb.target!r})")
        if ea.kind == "file":
            pa = os.path.join(root_a, p)
            pb = os.path.join(root_b, p)
            if not files_equal(pa, pb, ea, eb, fast=False):
                diffs.append(f"文件内容不同: /{p} (A_size={ea.size}, B_size={eb.size})")
        if ea.kind in ("char", "block") and ea.rdev != eb.rdev:
            diffs.append(f"设备号不同: /{p}")
        if ea.xattrs != eb.xattrs:
            diffs.append(f"xattr 不同: /{p}")

    if diffs:
        print(f"发现 {len(diffs)} 处差异:")
        for line in diffs[:100]:
            print("  -", line)
        if len(diffs) > 100:
            print(f"  ... 另有 {len(diffs) - 100} 处差异未展开")
        return 1

    print(f"校验通过: 两棵根文件系统树完全一致（共 {len(all_paths)} 个条目）。")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    target = os.path.abspath(args.target)
    errors: List[str] = []
    warnings: List[str] = []

    required_dirs = ("proc", "sys", "dev", "tmp", "etc", "usr")
    for d in required_dirs:
        p = os.path.join(target, d)
        if not os.path.isdir(p) or os.path.islink(p):
            errors.append(f"缺少关键系统目录: /{d}")

    tmp_path = os.path.join(target, "tmp")
    if os.path.isdir(tmp_path) and not os.path.islink(tmp_path):
        tmp_mode = stat.S_IMODE(os.lstat(tmp_path).st_mode)
        if tmp_mode != 0o1777:
            errors.append(f"/tmp 权限异常: 当前 {tmp_mode:04o}，应为 1777")

    sudo_path = os.path.join(target, "usr", "bin", "sudo")
    if os.path.lexists(sudo_path):
        st = os.lstat(sudo_path)
        mode = stat.S_IMODE(st.st_mode)
        if not stat.S_ISREG(st.st_mode) or mode != 0o4755 or st.st_uid != 0 or st.st_gid != 0:
            errors.append(
                f"/usr/bin/sudo 权限/属主异常: 当前 {mode:04o} {st.st_uid}:{st.st_gid}，应为 4755 0:0"
            )

    sudoers_path = os.path.join(target, "etc", "sudoers")
    if os.path.lexists(sudoers_path):
        st = os.lstat(sudoers_path)
        mode = stat.S_IMODE(st.st_mode)
        if mode not in (0o440, 0o400) or st.st_uid != 0 or st.st_gid != 0:
            errors.append(
                f"/etc/sudoers 权限/属主异常: 当前 {mode:04o} {st.st_uid}:{st.st_gid}，应为 0440 0:0"
            )

    shadow_path = os.path.join(target, "etc", "shadow")
    if os.path.lexists(shadow_path):
        st = os.lstat(shadow_path)
        mode = stat.S_IMODE(st.st_mode)
        if (mode & 0o007) != 0 or st.st_uid != 0:
            errors.append(f"/etc/shadow 权限过宽或属主异常: 当前 {mode:04o} {st.st_uid}:{st.st_gid}")

    sudoers_d = os.path.join(target, "etc", "sudoers.d")
    if os.path.isdir(sudoers_d):
        for fname in sorted(os.listdir(sudoers_d)):
            fpath = os.path.join(sudoers_d, fname)
            if os.path.isfile(fpath) and not os.path.islink(fpath):
                mode = stat.S_IMODE(os.lstat(fpath).st_mode)
                if (mode & 0o022) != 0:
                    errors.append(f"/etc/sudoers.d/{fname} 存在组/全局写权限: {mode:04o}")

    for marker in ("etc/firstboot_done", "etc/.rootfs_resized", "etc/todesk/reg.conf"):
        if os.path.lexists(os.path.join(target, marker)):
            warnings.append(f"存在首次启动/设备唯一标识文件 /{marker}，建议清理后再烧录")

    nm_dir = os.path.join(target, "etc", "NetworkManager", "system-connections")
    if os.path.isdir(nm_dir):
        nm_files = [f for f in os.listdir(nm_dir) if f != ".gitkeep"]
        if nm_files:
            warnings.append(f"/etc/NetworkManager/system-connections 含 {len(nm_files)} 个网络配置: {', '.join(nm_files)}")

    home_dir = os.path.join(target, "home")
    if os.path.isdir(home_dir):
        for uname in sorted(os.listdir(home_dir)):
            trash_files = os.path.join(home_dir, uname, ".local", "share", "Trash", "files")
            if os.path.isdir(trash_files) and os.listdir(trash_files):
                warnings.append(f"/home/{uname} 垃圾桶非空")

    for w in warnings:
        print(f"[警告] {w}")
    for e in errors:
        print(f"[错误] {e}", file=sys.stderr)

    if errors:
        print(f"体检失败: 发现 {len(errors)} 个严重问题, {len(warnings)} 个警告。", file=sys.stderr)
        return 1

    print(f"体检通过: 关键权限与目录结构正常 ({len(warnings)} 个警告)。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="RootFS diff extraction & reconstruction tool")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ext = sub.add_parser("extract", help="Extract diff from target rootfs against base rootfs")
    p_ext.add_argument("--base", required=True, help="Mounted/extracted base rootfs directory")
    p_ext.add_argument("--target", required=True, help="Mounted/extracted modified rootfs directory")
    p_ext.add_argument("--repo", required=True, help="Git repository root containing overlay/ and meta/")
    p_ext.add_argument("--exclude", default=None, help="Path to exclude.list")
    p_ext.add_argument("--fast", action="store_true", help="Skip byte comparison when size and mtime_ns match")
    p_ext.set_defaults(func=cmd_extract)

    p_app = sub.add_parser("apply", help="Apply overlay/ and meta/ onto target rootfs directory")
    p_app.add_argument("--target", required=True, help="Target rootfs directory initialized from base")
    p_app.add_argument("--repo", required=True, help="Git repository root containing overlay/ and meta/")
    p_app.add_argument("--allow-nonroot", action="store_true", help="Warn instead of failing on chown/mknod EPERM")
    p_app.set_defaults(func=cmd_apply)

    p_cmp = sub.add_parser("compare", help="Compare two rootfs directories")
    p_cmp.add_argument("--a", required=True, help="First rootfs directory")
    p_cmp.add_argument("--b", required=True, help="Second rootfs directory")
    p_cmp.add_argument("--exclude", default=None, help="Path to exclude.list")
    p_cmp.set_defaults(func=cmd_compare)

    p_ver = sub.add_parser("verify", help="Verify critical rootfs permissions and layout")
    p_ver.add_argument("--target", required=True, help="Rootfs directory to verify")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
