#!/usr/bin/env python3
"""Zero-dependency HTTP/1.1 + SSE + Range download server for rootfs-kit Web UI."""

import argparse
import getpass
import json
import mimetypes
import os
import queue
import re
import socket
import sys
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# Allow running both as `python3 -m web.server` and `python3 web/server.py`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from web.auth import AuditLogger, AuthManager, LoginRateLimiter
    from web.inspector import Inspector, list_active_locks
    from web.runner import JobManager
    from web import smb_client
else:
    from .auth import AuditLogger, AuthManager, LoginRateLimiter
    from .inspector import Inspector, list_active_locks
    from .runner import JobManager
    from . import smb_client

COOKIE_NAME = "rk_session"
MAX_JSON_BODY = 2 * 1024 * 1024  # 2MB
STREAM_CHUNK_SIZE = 1024 * 1024  # 1MB for large update.img downloads


class AppContext:
    def __init__(self, tool_dir: Path, users_file: Path, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(str(data_dir), 0o700)
        except OSError:
            pass
        self.tool_dir = tool_dir
        self.static_dir = tool_dir / "web" / "static"
        self.auth = AuthManager(users_file, sessions_file=data_dir / "sessions.local.json")
        self.rate_limiter = LoginRateLimiter(max_failures=10, window_seconds=300, lock_seconds=60)
        self.audit = AuditLogger(data_dir / "audit.jsonl")
        self.inspector = Inspector(tool_dir)
        self.jobs = JobManager(tool_dir, data_dir, self.inspector)
        self.is_root = (os.geteuid() == 0)
        self.hostname = socket.gethostname()


class RootfsKitHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], ctx: AppContext) -> None:
        self.ctx = ctx
        super().__init__(server_address, RequestHandler)


def load_app_changelog(tool_dir: Path) -> Dict[str, Any]:
    """Load structured release notes from web/changelog.json (newest first)."""
    cl_path = tool_dir / "web" / "changelog.json"
    fallback = {"current": "v1.1.0-261217", "releases": []}
    if not cl_path.is_file():
        return fallback
    try:
        data = json.loads(cl_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return fallback
        releases = data.get("releases") if isinstance(data.get("releases"), list) else []
        current = str(data.get("current") or (releases[0].get("version") if releases else "v1.1.0-261217"))
        return {"current": current, "releases": releases}
    except Exception:
        return fallback


def build_pipeline_docs(tool_dir: Path) -> Dict[str, Any]:
    """Return structured, live-verified documentation of build pipeline, storage concepts, and offline sealing rules."""
    script_path = tool_dir / "scripts" / "release_build.sh"
    seal_snippet = ""
    sanitize_snippet = ""
    try:
        src = script_path.read_text(encoding="utf-8", errors="replace")
        m1 = re.search(r"(seal_firstboot_remote_tools\(\)\s*\{.*?\n\})", src, re.S)
        if m1:
            seal_snippet = m1.group(1)
        m2 = re.search(r"(sanitize_board_stage\(\)\s*\{.*?\n\})", src, re.S)
        if m2:
            sanitize_snippet = m2.group(1)
    except Exception:
        pass

    return {
        "script_path": "scripts/release_build.sh",
        "sync_rule": "所有打包与离线封板清理改动需与独立打包脚本仓库 hw_export_rootfs 保持双向同步（详见仓库根目录 AGENTS.md）",
        "concepts": [
            {
                "id": "backup_existing",
                "name": "覆盖前备份 (pre_backup_<时间戳>)",
                "where": "<发布归档目录>/<操作人>/<Profile>/pre_backup_<时间戳>/{rootfs.ext4, update.img}",
                "when": "Step 0（构建启动最开始，覆盖 SDK rockdev/ 之前）",
                "purpose": "后悔药 / 防误覆盖保险：在本次构建改写 SDK 的 rockdev/rootfs.ext4 和 update.img 前，先把「上一次遗留在 rockdev/ 里的旧镜像」保护起来。若本次新编镜像翻车，可立即回滚。",
                "note": "同分区自动走硬链接（< 1 秒完成且不占双倍空间）；覆盖前先 unlink 解除原链接，备份副本绝对安全。若日常已开启发布归档且不需要留旧 rockdev 备份，可关闭以节省空间。",
            },
            {
                "id": "rockdev_out",
                "name": "SDK 实时输出区 (rockdev/)",
                "where": "<SDK目录>/rockdev/{rootfs.ext4, boot.img, uboot.img, logo.img, update.img}",
                "when": "Step 5 写入 rootfs.ext4，Step 7a/7b 生成 firmware 与 update.img",
                "purpose": "SDK 的工作产物区，每次构建都会覆盖为最新一份，供后续 ./build.sh firmware / updateimg 组装整机烧录包。",
                "note": "只保留最近一次构建产物，不承担历史版本留存职责。",
            },
            {
                "id": "archive_release",
                "name": "发布归档 (<操作人>/<Profile>/<时间戳>)",
                "where": "<发布归档目录>/<操作人>/<Profile>/<YYYYMMDD_HHMMSS>/（含 update.img、MD5SUMS、buildinfo_entry.txt、release_meta.env、build.log）及 latest 软链",
                "when": "Step 8（update.img 成功生成之后）",
                "purpose": "正式可交付的历史版本库：按操作人与 Profile 严格隔离，永久留存每一次成功发布的完整烧录包、校验和与元数据，可在「发布归档」页直接下载、在线看校验值或复制 Windows 共享路径。",
                "note": "与 pre_backup 的区别：pre_backup 备份的是「本次覆盖前的旧现场」，发布归档保存的是「本次新产出的正式成品」。",
            },
            {
                "id": "git_repo",
                "name": "Git 差异数据仓 (base/ + overlay/ + meta/)",
                "where": "<ROOTFS_REPO> 对应分支（base/*.img.zst + overlay/ + meta/ + ko_sync.conf）",
                "when": "Step 4 提取差异 → Step 6 本地 Git 提交 → Step 9 推送远端 Git / Git LFS",
                "purpose": "版本追溯与无板重构：只保存相对底座镜像的增量文件与权限/软链/删除清单（大文件走 Git LFS），既可查看每次改了哪些系统文件，也可脱离开发板用 --from-git 秒级还原任意历史版本。",
                "note": "Git 推送放在 Step 9（出包与归档全部完成后），避免远端网络波动耽误本地拿到 update.img。",
            },
        ],
        "pipeline_steps": [
            {"step": "Step 0", "title": "并发锁预检与覆盖前备份", "mutates_board": False, "detail": "获取 SDK / 数据仓 / 开发板三把并发锁；若开启「备份旧镜像」，优先通过同分区硬链接秒级备份 rockdev/rootfs.ext4 与 update.img。"},
            {"step": "Step 1", "title": "SDK 编译 U-Boot 与 Kernel", "mutates_board": False, "detail": "以 SDK_USER 身份按勾选项执行 ./build.sh uboot 与 ./build.sh kernel，产出最新 uboot.img、boot.img 与内核 .ko 模块。"},
            {"step": "Step 2", "title": "板端校验、同步与暂存区离线封板清理", "mutates_board": False, "detail": "先在板端执行 dpkg --audit（要求零输出）与 apt-get check（要求零报错退出码为 0）拦截依赖断层/半安装包，再执行 sync 落盘并只读 bind mount 根目录，通过 rsync 增量同步至构建机缓存并拷入独立 STAGE_DIR；随后仅在 STAGE_DIR 内执行离线封板清理（绝不修改在线母机！）。"},
            {"step": "Step 2.5", "title": "敏感残留检测（NetworkManager & 垃圾桶）", "mutates_board": False, "detail": "扫描 STAGE_DIR 内的 /etc/NetworkManager/system-connections 与用户 Trash；按预设策略（保留 / 清空 / 运行中实时弹窗询问）处理。"},
            {"step": "Step 3", "title": "按分支规则同步内核 .ko 与写入 /etc/buildinfo", "mutates_board": False, "detail": "读取数据仓分支 ko_sync.conf 校验并更新 WiFi 等 .ko 模块（SHA-256 一致则跳过）；追加本次构建时间、内核版本与版本说明至 /etc/buildinfo。"},
            {"step": "Step 4", "title": "提取 Git 差异与 LFS 规范校验", "mutates_board": False, "detail": "解压分支底座镜像（.img.zst / .img），对比 STAGE_DIR 生成 overlay/ 与 meta/ 清单（权限、属主、软链、空目录、删除列表、apt 包清单），并校验 >=2MB 文件已命中 Git LFS。"},
            {"step": "Step 5", "title": "打包 rootfs.ext4", "mutates_board": False, "detail": "在 NVMe 临时盘执行 mke2fs -d 直写打包、e2fsck 体检与 resize2fs -M 紧缩，先解除旧硬链接再原子输出至 rockdev/rootfs.ext4。"},
            {"step": "Step 6", "title": "Git 本地提交", "mutates_board": False, "detail": "使用当前登录账号绑定的 Git 姓名与邮箱提交 overlay/、meta/、.gitattributes 与分支配置文件到本地数据仓。"},
            {"step": "Step 7", "title": "SDK firmware 与 update.img 整包生成", "mutates_board": False, "detail": "执行 ./build.sh firmware（含自动识别 LOGO 分区）与 ./build.sh updateimg 生成完整烧录镜像 update.img。"},
            {"step": "Step 8", "title": "发布归档与 MD5 校验", "mutates_board": False, "detail": "归档 update.img、buildinfo_entry.txt、release_meta.env、MD5SUMS 与完整构建日志至 <操作人>/<Profile>/<时间戳>/ 并更新 latest 软链。"},
            {"step": "Step 9", "title": "推送数据仓与 Git LFS 对象到远端", "mutates_board": False, "detail": "使用临时 GIT_ASKPASS（优先复用个人账户保存的 Git 凭据）推送本地提交与增量 LFS 对象到远端 origin。"},
        ],
        "cleanup_groups": [
            {
                "id": "sunlogin",
                "title": "向日葵远程控制（企业版 awesunhost / 个人版全变体）",
                "trigger": "仅当 STAGE_DIR 中存在 /opt/firstboot/{awesunhost,sunloginclient,awesun,sunloginenterprise}.deb 时触发",
                "removed": [
                    "离线卸载 dpkg 包记录与文件：awesunhost、sunloginclient、awesun、sunloginenterprise（同步净化 var/lib/dpkg/status 与 info/*.list）",
                    "安装目录与二进制：/usr/local/awesunhost、/usr/local/sunlogin、/usr/local/awesun、/opt/apps/com.oray.sunlogin.client、/usr/bin/awesunhost",
                    "配置与设备识别码指纹：/etc/orayentconfig.conf、/etc/orayconfig.conf、/etc/sys_ent_config.conf、/etc/sys_config.conf",
                    "日志与首启标记：/var/log/awesunhost、/var/log/sunlogin、/var/log/awesun、/var/log/*_firstboot_install.log、/etc/awesunhost_firstboot_done、/etc/sunlogin_firstboot_done",
                    "服务主单元与桌面自启：runawesunhost.service / runsunloginclient.service / runawesun.service（含 multi-user.target.wants 软链）、/etc/xdg/autostart/{awesunhost,sunlogin,awesun}.desktop、/home/*/.config/autostart/*、/home/*/{AweSun,.sunlogin}",
                ],
                "preserved": [
                    "/opt/firstboot/awesunhost.deb（离线首次开机安装包）及系统 GTK/X11 运行依赖",
                    "/etc/systemd/system/runawesunhost.service.d/override.conf（联网等待 + 20s 延迟启动补丁）",
                    "/etc/rc.local 首次开机安装逻辑与默认不自启种子写入代码",
                ],
            },
            {
                "id": "todesk",
                "title": "ToDesk 远程控制",
                "trigger": "仅当 STAGE_DIR 中存在 /opt/firstboot/todesk.deb 时触发（/etc/todesk/reg.conf 无论有无安装包均清除）",
                "removed": [
                    "离线卸载 dpkg 包记录与文件：todesk",
                    "目录、配置与日志：/opt/todesk、/etc/todesk/reg.conf、/var/log/todesk、/var/log/todesk_firstboot_install.log",
                    "服务、自启与用户缓存：todeskd.service、/etc/xdg/autostart/todesk.desktop、/home/*/.config/autostart/todesk.desktop、/home/*/.local/share/todesk、/root/.local/share/todesk、/etc/todesk_firstboot_done",
                ],
                "preserved": [
                    "/opt/firstboot/todesk.deb（离线首次开机安装包）及系统运行依赖",
                ],
            },
            {
                "id": "dummy0_mac",
                "title": "dummy0 虚拟网卡固定 MAC 规则",
                "trigger": "当 STAGE_DIR 中存在 /usr/local/sbin/sunlogin-dummy0-mac.sh 或 sunlogin-dummy0-mac.service 时触发",
                "removed": [
                    "/etc/systemd/network/10-dummy0.link 及 10-dummy0.link.bak*（清除母机已生成的固定 MAC，防止批量刷机多台设备 MAC 相同导致识别码冲突）",
                ],
                "preserved": [
                    "/usr/local/sbin/sunlogin-dummy0-mac.sh 与 /etc/systemd/system/sunlogin-dummy0-mac.service（确保每台新刷板卡首次开机各自随机生成并永久固定独立 MAC）",
                ],
            },
            {
                "id": "wifi_symlinks",
                "title": "CM256 / NM372 动态 WiFi 固件软链",
                "trigger": "当 STAGE_DIR 中存在 /usr/local/bin/setup_wifi_firmware.sh 时触发",
                "removed": [
                    "/vendor/etc/firmware/cyfmac43430-sdio.bin 与 /vendor/etc/firmware/cyfmac43430-sdio.txt（仅删除母机硬件对应的动态软链）",
                ],
                "preserved": [
                    "真实固件原文件（cyw43455.bin / cyw43455_azw256.txt / NM372 固件）与 /usr/local/bin/setup_wifi_firmware.sh（每次开机按实际主板的 WiFi 模组型号自动重建软链）",
                ],
            },
            {
                "id": "system_sanitize",
                "title": "系统首启标记、缓存与日志瘦身（对齐 hw_export_rootfs）",
                "trigger": "开发板直拉模式默认执行（除非显式传入 --no-board-clean）",
                "removed": [
                    "首次开机与扩容标记：/etc/firstboot_done、/etc/.rootfs_resized（确保新刷机触发扩容与重置 machine-id）",
                    "包管理与临时缓存：/var/lib/apt/lists/*、/var/cache/apt/archives/*.deb、/var/lib/snapd/cache/*、/tmp/*、/var/tmp/*",
                    "文档与旧日志：/var/log/journal/*、/usr/share/doc/*、/usr/share/man/*.gz、/var/log/*.gz，并将 /var/log 下常规日志文件截断为 0 字节（保留文件结构与权限）",
                ],
                "preserved": [
                    "重建并校验 /dev、/proc、/sys、/run、/mnt、/media (0755) 与 /tmp (1777) 挂载点权限",
                    "确保 /home/user/.config/autostart 目录存在且属主保持原数字 UID:GID",
                ],
            },
            {
                "id": "sensitive_check",
                "title": "敏感残留检测（NetworkManager 网络配置 & 桌面垃圾桶）",
                "trigger": "Step 2.5 每次构建自动扫描",
                "removed": [
                    "扫描 /etc/NetworkManager/system-connections/*（WiFi 密码/静态 IP）与 /home/*/.local/share/Trash、/root/.local/share/Trash",
                    "按用户所选策略执行：clean=自动清空、keep=显式保留、ask=发现残留时暂停并在任务页列出具体文件等待研发人员实时确认",
                ],
                "preserved": [
                    "不会静默删除用户明确选择保留的网络配置或文件",
                ],
            },
        ],
        "seal_script_snippet": seal_snippet,
        "sanitize_script_snippet": sanitize_snippet,
    }


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Compact access log without noisy static polls
        msg = format % args
        if "/api/dashboard" in msg or "/api/jobs" in msg and "GET " in msg:
            return
        sys.stderr.write(f"[web] {self.client_address[0]} - {msg}\n")

    @property
    def ctx(self) -> AppContext:
        return self.server.ctx  # type: ignore[attr-defined]

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "").strip()
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    def _session_token(self) -> Optional[str]:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        c = cookies.SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        morsel = c.get(COOKIE_NAME)
        return morsel.value if morsel else None

    def _current_user(self) -> Optional[Dict[str, Any]]:
        return self.ctx.auth.validate_session(self._session_token())

    def _resolve_git_http_auth(self, user: Dict[str, Any], raw_user: Any, raw_pass: Any) -> Tuple[str, str]:
        saved_user, saved_pass = self.ctx.auth.get_git_http_credentials(user["username"])
        eff_pass = str(raw_pass or "") or saved_pass
        eff_user = str(raw_user or "").strip() or saved_user
        if eff_pass and not eff_user:
            eff_user = str(user.get("username") or "").strip()
        return eff_user, eff_pass

    def _resolve_smb_auth(self, user: Dict[str, Any], body: Dict[str, Any]) -> Tuple[str, str, str]:
        """Resolve SMB server/user/password strictly for the currently authenticated user."""
        saved_srv, saved_user, saved_pass = self.ctx.auth.get_smb_credentials(user["username"])
        eff_srv = str(body.get("server") or "").strip().lstrip("\\/") or saved_srv
        eff_user = str(body.get("smb_user") or "").strip() or saved_user
        eff_pass = str(body.get("smb_password") or "") or saved_pass
        return eff_srv, eff_user, eff_pass

    def _send_json(self, status: int, payload: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        raw_cl = (self.headers.get("Content-Length") or "0").strip()
        try:
            cl = int(raw_cl)
        except ValueError:
            raise ValueError("非法的 Content-Length 请求头")
        if cl < 0:
            raise ValueError("非法的 Content-Length 请求头")
        if cl == 0:
            return {}
        if cl > MAX_JSON_BODY:
            raise ValueError("请求体过大")
        raw = self.rfile.read(cl)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求体不是合法的 UTF-8 JSON")
        if not isinstance(data, dict):
            raise ValueError("JSON 请求体必须为对象")
        return data

    def _require_auth(self, admin_only: bool = False, allow_must_change: bool = False) -> Optional[Dict[str, Any]]:
        user = self._current_user()
        if not user:
            self._send_json(401, {"error": "未登录或会话已过期", "code": "UNAUTHORIZED"})
            return None
        if not allow_must_change and user.get("must_change_password"):
            self._send_json(403, {"error": "首次登录或密码被重置后，必须先修改初始密码才能继续操作", "code": "PASSWORD_CHANGE_REQUIRED"})
            return None
        if admin_only and user.get("role") != "admin":
            self._send_json(403, {"error": "该操作需要管理员 (admin) 权限", "code": "FORBIDDEN"})
            return None
        return user

    def _serve_static(self, rel_path: str) -> None:
        if rel_path in ("", "/"):
            rel_path = "index.html"
        else:
            rel_path = rel_path.lstrip("/")
        if ".." in rel_path or "\\" in rel_path:
            self._send_json(400, {"error": "非法路径"})
            return
        full = (self.ctx.static_dir / rel_path).resolve()
        if not str(full).startswith(str(self.ctx.static_dir.resolve()) + os.sep) or not full.is_file():
            self._send_json(404, {"error": "文件不存在"})
            return
        ctype, _ = mimetypes.guess_type(str(full))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        data = full.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _serve_file_range(self, file_path: Path, download_name: Optional[str] = None, inline: bool = False) -> None:
        total = file_path.stat().st_size
        start = 0
        end = total - 1 if total > 0 else 0
        status = 200
        range_hdr = self.headers.get("Range", "").strip()

        if range_hdr and total > 0:
            m = re.match(r"^bytes=(\d*)-(\d*)$", range_hdr)
            if not m:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            s_str, e_str = m.group(1), m.group(2)
            if s_str == "" and e_str == "":
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if s_str == "":
                suffix = int(e_str)
                start = max(0, total - suffix)
                end = total - 1
            else:
                start = int(s_str)
                end = int(e_str) if e_str else total - 1
            if start >= total or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, total - 1)
            status = 206

        length = (end - start + 1) if total > 0 else 0
        fname = download_name or file_path.name
        quoted_fname = urllib.parse.quote(fname)

        self.send_response(status)
        is_text_file = inline or fname.lower().endswith((".log", ".txt", ".env", ".conf", ".list", ".tsv", ".md", ".json", ".yaml", ".yml")) or fname in ("MD5SUMS", "SHA256SUMS", "MANIFEST")
        ctype = "text/plain; charset=utf-8" if is_text_file else "application/octet-stream"
        disp = "inline" if inline else "attachment"
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Disposition", f"{disp}; filename=\"{fname}\"; filename*=UTF-8''{quoted_fname}")
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()

        if length == 0:
            return
        try:
            with open(file_path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(STREAM_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _handle_sse_stream(self, job_id: str, user: Dict[str, Any]) -> None:
        job = self.ctx.jobs.get_job(job_id, user=user)
        if not job:
            self._send_json(404, {"error": "任务不存在或无权访问"})
            return

        q, snap, log_text = job.subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def _write_evt(event_name: str, data_obj: Any) -> None:
            payload = f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n"
            self.wfile.write(payload.encode("utf-8"))
            self.wfile.flush()

        try:
            _write_evt("snapshot", {"job": snap, "log": log_text})
            if snap["status"] not in ("running", "waiting_input"):
                return
            while True:
                try:
                    item = q.get(timeout=15.0)
                    _write_evt(item["event"], item["data"])
                    if item["event"] == "done":
                        break
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    if job.status not in ("running", "waiting_input"):
                        break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            job.unsubscribe(q)

    # ---- HTTP Verb Dispatch ----

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/auth/status":
                user = self._current_user()
                cl_info = load_app_changelog(self.ctx.tool_dir)
                self._send_json(200, {
                    "has_users": self.ctx.auth.has_users(),
                    "authenticated": bool(user),
                    "user": user,
                    "is_root": self.ctx.is_root,
                    "hostname": self.ctx.hostname,
                    "app_version": cl_info["current"],
                    "default_release_out_dir": self.ctx.inspector.get_default_release_out_dir(),
                })
                return

            if path == "/api/changelog":
                self._send_json(200, load_app_changelog(self.ctx.tool_dir))
                return

            if path == "/api/auth/me":
                user = self._require_auth(allow_must_change=True)
                if not user:
                    return
                self._send_json(200, {
                    "user": user,
                    "is_root": self.ctx.is_root,
                    "hostname": self.ctx.hostname,
                })
                return

            user = self._require_auth()
            if not user:
                return

            if path == "/api/auth/preferences":
                self._send_json(200, {"user": user, "preferences": user.get("preferences", {})})
                return

            if path == "/api/board-presets":
                self._send_json(200, self.ctx.inspector.get_board_presets())
                return

            if path == "/api/pipeline-docs":
                self._send_json(200, build_pipeline_docs(self.ctx.tool_dir))
                return

            if path == "/api/dashboard":
                profiles = self.ctx.inspector.list_profiles(user=user)
                all_raw = self.ctx.inspector._list_all_profiles_raw()
                private_other_keys = {
                    p.get("profile_safe", "")
                    for p in all_raw
                    if p.get("visibility") == "private" and p.get("owner") and p.get("owner") != user["username"]
                }
                locks = []
                for lk in list_active_locks():
                    item = dict(lk)
                    lk_key = item.get("profile_key") or item.get("profile")
                    if lk_key in private_other_keys:
                        item["profile"] = "(其他成员的私有 Profile)"
                        item["profile_key"] = ""
                    locks.append(item)
                disks = self.ctx.inspector.list_disk_usage(profiles)
                jobs = self.ctx.jobs.list_jobs(limit=20, user=user)
                active_jobs = [j for j in jobs if j["status"] in ("running", "waiting_input")]
                self._send_json(200, {
                    "hostname": self.ctx.hostname,
                    "is_root": self.ctx.is_root,
                    "profiles": profiles,
                    "locks": locks,
                    "disks": disks,
                    "active_jobs": active_jobs,
                    "recent_jobs": jobs[:8],
                })
                return

            if path == "/api/profiles":
                self._send_json(200, {"profiles": self.ctx.inspector.list_profiles(user=user)})
                return

            if path == "/api/repo-references":
                repo_path = qs.get("path", [""])[0]
                exclude = qs.get("exclude", [None])[0]
                refs = self.ctx.inspector.check_repo_references(repo_path, viewer_username=user["username"], exclude_profile_id=exclude)
                self._send_json(200, {"path": repo_path, "references": refs})
                return

            if path == "/api/fs/browse":
                req_path = qs.get("path", [""])[0]
                mode = qs.get("mode", ["any"])[0]
                show_hidden = qs.get("hidden", ["0"])[0] in ("1", "true", "True")
                self._send_json(200, self.ctx.inspector.browse_filesystem(req_path, mode=mode, show_hidden=show_hidden))
                return

            if path == "/api/smb/status":
                prefs = user.get("preferences") or {}
                self._send_json(200, {
                    "smbclient_available": smb_client.smbclient_available(),
                    "smb_server": prefs.get("smb_server", ""),
                    "smb_user": prefs.get("smb_user", ""),
                    "has_smb_password": bool(user.get("has_smb_password")),
                    "smb_last_path": prefs.get("smb_last_path", ""),
                })
                return

            m = re.match(r"^/api/profiles/([^/]+)/detail$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(200, self.ctx.inspector.get_profile_detail(pid, user=user))
                return

            m = re.match(r"^/api/profiles/([^/]+)/ko-preview$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                kver = qs.get("kver", [None])[0]
                self._send_json(200, self.ctx.inspector.preview_ko_rules(pid, kver, user=user))
                return

            m = re.match(r"^/api/profiles/([^/]+)/git-log$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                kind = qs.get("kind", ["repo"])[0]
                limit = int(qs.get("limit", ["30"])[0] or "30")
                self._send_json(200, self.ctx.inspector.get_git_log(pid, kind=kind, limit=limit, user=user))
                return

            m = re.match(r"^/api/profiles/([^/]+)/git-commit-diff$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                sha = qs.get("sha", ["HEAD"])[0]
                kind = qs.get("kind", ["repo"])[0]
                self._send_json(200, self.ctx.inspector.get_git_commit_diff(pid, sha=sha, kind=kind, user=user))
                return

            m = re.match(r"^/api/profiles/([^/]+)/base-branches$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(200, self.ctx.inspector.inspect_repo_base_branches(pid, user=user))
                return

            m = re.match(r"^/api/profiles/([^/]+)/base-commits$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                ref = qs.get("ref", [""])[0]
                limit = int(qs.get("limit", ["40"])[0] or "40")
                self._send_json(200, self.ctx.inspector.inspect_branch_base_commits(pid, branch_ref=ref, limit=limit, user=user))
                return

            m = re.match(r"^/api/profiles/([^/]+)/sdk-ko-scan$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                self._send_json(200, self.ctx.inspector.scan_sdk_ko_and_presets(pid, user=user))
                return

            if path == "/api/jobs":
                limit = max(1, min(int(qs.get("limit", ["50"])[0] or "50"), 500))
                self._send_json(200, {"jobs": self.ctx.jobs.list_jobs(limit=limit, user=user)})
                return

            m = re.match(r"^/api/jobs/([^/]+)$", path)
            if m:
                jid = urllib.parse.unquote(m.group(1))
                job = self.ctx.jobs.get_job(jid, user=user)
                if not job:
                    self._send_json(404, {"error": "任务不存在或无权访问"})
                    return
                self._send_json(200, {"job": job.to_summary(), "log": job.get_log_text()})
                return

            m = re.match(r"^/api/jobs/([^/]+)/stream$", path)
            if m:
                jid = urllib.parse.unquote(m.group(1))
                self._handle_sse_stream(jid, user)
                return

            m = re.match(r"^/api/jobs/([^/]+)/log$", path)
            if m:
                jid = urllib.parse.unquote(m.group(1))
                job = self.ctx.jobs.get_job(jid, user=user)
                if not job or not job.log_path.is_file():
                    self._send_json(404, {"error": "日志文件不存在或无权访问"})
                    return
                self._serve_file_range(job.log_path, download_name=f"rootfs-kit_{jid}.log")
                return

            if path == "/api/archives":
                pf = qs.get("profile", [None])[0]
                req_host = (self.headers.get("Host") or "").split(":")[0].strip()
                items = self.ctx.inspector.list_archives(pf, user=user, host_ip=req_host)
                summary = self.ctx.inspector.summarize_archives(items)
                shares = self.ctx.inspector.get_samba_shares()
                self._send_json(200, {"archives": items, "summary": summary, "smb_shares": shares})
                return

            if path == "/api/archives/md5":
                pf = qs.get("profile", [""])[0]
                rel = qs.get("release", [""])[0]
                fname = qs.get("file", [""])[0]
                op = qs.get("operator", [""])[0]
                digest, cached = self.ctx.inspector.get_or_compute_archive_md5(
                    pf, rel, fname, user=user, operator=op, persist=True
                )
                self._send_json(200, {"md5": digest, "cached": cached, "file": fname})
                return

            if path == "/api/archives/download":
                pf = qs.get("profile", [""])[0]
                rel = qs.get("release", [""])[0]
                fname = qs.get("file", [""])[0]
                op = qs.get("operator", [""])[0]
                want_inline = qs.get("inline", ["0"])[0] in ("1", "true", "yes")
                fpath = self.ctx.inspector.resolve_archive_file(pf, rel, fname, user=user, operator=op)
                if want_inline:
                    sz = fpath.stat().st_size
                    if sz > 5 * 1024 * 1024:
                        raise ValueError("文件超过 5MB，请直接下载查看")
                    self._serve_file_range(fpath, inline=True)
                    return
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "archive.download", {"profile": pf, "operator": op, "release": rel, "file": fname})
                self._serve_file_range(fpath)
                return

            if path == "/api/configs":
                self._send_json(200, {"configs": self.ctx.inspector.list_editable_configs(user=user)})
                return

            if path == "/api/configs/file":
                key = qs.get("key", [""])[0]
                self._send_json(200, self.ctx.inspector.read_config_file(key, user=user))
                return

            if path == "/api/smb/browse":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                unc_raw = str(body.get("unc_path") or "").strip()
                if unc_raw:
                    parsed_p = smb_client.parse_unc_path(unc_raw, default_server=eff_srv)
                    srv = parsed_p["server"]
                    share = parsed_p["share"]
                    rel_parts = parsed_p["rel_parts"]
                else:
                    srv = eff_srv
                    share = str(body.get("share") or "").strip()
                    raw_rel = str(body.get("rel_path") or "").strip().replace("\\", "/")
                    rel_parts = [smb_client._validate_segment(x) for x in raw_rel.split("/") if x]

                if not srv:
                    raise ValueError("请先填写公用服务器地址（例如 192.168.x.x）或粘贴完整 UNC 路径")
                if not eff_user:
                    raise ValueError("请先填写您的个人 SMB 用户名与密码")

                if not share:
                    shares = smb_client.list_shares(srv, eff_user, eff_pass)
                    updated_user = None
                    if body.get("save_credentials"):
                        updated_user = self.ctx.auth.save_smb_state(
                            user["username"],
                            smb_server=srv,
                            smb_user=eff_user,
                            smb_password=body.get("smb_password") or None,
                        )
                    self._send_json(200, {
                        "mode": "shares",
                        "server": srv,
                        "share": "",
                        "rel_parts": [],
                        "unc_path": smb_client.format_unc_path(srv),
                        "exists": True,
                        "shares": shares,
                        "dirs": [],
                        "files": [],
                        "breadcrumbs": [{"label": f"\\\\{srv}", "unc": f"\\\\{srv}"}],
                        "user": updated_user,
                    })
                    return

                dinfo = smb_client.list_dir(srv, share, rel_parts, eff_user, eff_pass)
                # If user pasted a non-existent leaf folder, show parent folder entries while keeping target_unc visible
                browsed_parts = list(rel_parts)
                leaf_not_found = False
                if not dinfo.get("exists") and rel_parts:
                    parent_info = smb_client.list_dir(srv, share, rel_parts[:-1], eff_user, eff_pass)
                    if parent_info.get("exists"):
                        leaf_not_found = True
                        dinfo_view = parent_info
                        browsed_parts = rel_parts[:-1]
                    else:
                        dinfo_view = dinfo
                else:
                    dinfo_view = dinfo

                breadcrumbs = [
                    {"label": f"\\\\{srv}", "unc": f"\\\\{srv}"},
                    {"label": share, "unc": smb_client.format_unc_path(srv, share)},
                ]
                for i in range(len(browsed_parts)):
                    breadcrumbs.append({
                        "label": browsed_parts[i],
                        "unc": smb_client.format_unc_path(srv, share, browsed_parts[: i + 1]),
                    })

                updated_user = None
                if body.get("save_credentials"):
                    updated_user = self.ctx.auth.save_smb_state(
                        user["username"],
                        smb_server=srv,
                        smb_user=eff_user,
                        smb_password=body.get("smb_password") or None,
                    )

                self._send_json(200, {
                    "mode": "dir",
                    "server": srv,
                    "share": share,
                    "rel_parts": browsed_parts,
                    "unc_path": smb_client.format_unc_path(srv, share, browsed_parts),
                    "requested_unc": smb_client.format_unc_path(srv, share, rel_parts),
                    "exists": bool(dinfo.get("exists")),
                    "leaf_not_found": leaf_not_found,
                    "parent_unc": smb_client.format_unc_path(srv, share, browsed_parts[:-1]) if browsed_parts else smb_client.format_unc_path(srv),
                    "dirs": dinfo_view.get("dirs", []),
                    "files": dinfo_view.get("files", []),
                    "free_bytes": dinfo_view.get("free_bytes", 0),
                    "total_bytes": dinfo_view.get("total_bytes", 0),
                    "breadcrumbs": breadcrumbs,
                    "user": updated_user,
                })
                return

            if path == "/api/smb/mkdir":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                parent_unc = str(body.get("parent_unc") or "").strip()
                folder_name = smb_client._validate_segment(str(body.get("name") or "").strip())
                parsed_p = smb_client.parse_unc_path(parent_unc, default_server=eff_srv)
                if not parsed_p["server"] or not parsed_p["share"]:
                    raise ValueError("请先进入具体的共享目录后再新建文件夹")
                new_parts = parsed_p["rel_parts"] + [folder_name]
                smb_client.mkdir_p(parsed_p["server"], parsed_p["share"], new_parts, eff_user, eff_pass)
                new_unc = smb_client.format_unc_path(parsed_p["server"], parsed_p["share"], new_parts)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "smb.mkdir", {"unc": new_unc})
                self._send_json(201, {"ok": True, "unc_path": new_unc, "name": folder_name})
                return

            if path == "/api/smb/suggest-names":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                target_unc = str(body.get("target_unc") or "").strip()
                fallback_stem = str(body.get("fallback_stem") or "").strip()
                res = smb_client.inspect_publish_target_and_references(
                    target_unc,
                    eff_user,
                    eff_pass,
                    default_server=eff_srv,
                    fallback_stem=fallback_stem,
                )
                self._send_json(200, res)
                return

            if path == "/api/smb/publish":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                target_unc = str(body.get("target_unc") or "").strip()
                parsed_p = smb_client.parse_unc_path(target_unc, default_server=eff_srv)
                if not parsed_p["server"] or not parsed_p["share"]:
                    raise ValueError("请填写有效的公用服务器发布目录（含服务器与共享名）")
                # Remember last used path (and optionally save credentials) for this user only
                self.ctx.auth.save_smb_state(
                    user["username"],
                    smb_server=parsed_p["server"] if body.get("save_credentials") else None,
                    smb_user=eff_user if body.get("save_credentials") else None,
                    smb_password=(body.get("smb_password") or None) if body.get("save_credentials") else None,
                    smb_last_path=parsed_p["unc_path"],
                )
                job = self.ctx.jobs.start_smb_publish_job(
                    params=body,
                    user=user,
                    smb_username=eff_user,
                    smb_password=eff_pass,
                    default_server=eff_srv,
                )
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "smb.publish",
                    {
                        "job_id": job.id,
                        "profile": str(body.get("profile") or ""),
                        "release": str(body.get("release") or ""),
                        "target_unc": parsed_p["unc_path"],
                        "remote_image_name": str(body.get("remote_image_name") or ""),
                    },
                )
                self._send_json(201, {"job": job.to_summary(), "user": self.ctx.auth.get_user(user["username"])})
                return

            if path == "/api/users":
                if user.get("role") != "admin":
                    self._send_json(403, {"error": "需要管理员权限"})
                    return
                self._send_json(200, {"users": self.ctx.auth.list_users()})
                return

            if path == "/api/audit":
                limit = max(1, min(int(qs.get("limit", ["100"])[0] or "100"), 500))
                ufilter = None if user.get("role") == "admin" else user["username"]
                raw_entries = self.ctx.audit.list_recent(limit=limit, username_filter=ufilter)
                # Redact other users' private profile IDs/names from audit details
                all_raw = self.ctx.inspector._list_all_profiles_raw()
                priv_other_ids = set()
                priv_other_names = set()
                for p in all_raw:
                    if p.get("visibility") == "private" and p.get("owner") and p.get("owner") != user["username"]:
                        priv_other_ids.add(p.get("id", ""))
                        priv_other_ids.add(p.get("profile_safe", ""))
                        priv_other_names.add(p.get("PROFILE_NAME", ""))
                sanitized = []
                for e in raw_entries:
                    rec = dict(e)
                    det = dict(rec.get("detail") or {})
                    if rec.get("username") != user["username"]:
                        pf_val = str(det.get("profile") or "")
                        key_val = str(det.get("key") or "")
                        if pf_val in priv_other_ids or pf_val in priv_other_names or (
                            key_val.startswith("profile:") and key_val[len("profile:"):] in priv_other_ids
                        ):
                            if "profile" in det:
                                det["profile"] = "(私有 Profile)"
                            if "key" in det:
                                det["key"] = "profile:(私有 Profile)"
                            if "backup" in det:
                                det["backup"] = ""
                    rec["detail"] = det
                    sanitized.append(rec)
                self._send_json(200, {"entries": sanitized})
                return

            self._send_json(404, {"error": "接口不存在"})
        except FileNotFoundError as exc:
            self._send_json(404, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(403, {"error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        try:
            if path == "/api/auth/login":
                ip = self._client_ip()
                wait_sec = self.ctx.rate_limiter.check_blocked(ip)
                if wait_sec > 0:
                    self._send_json(429, {"error": f"登录失败次数过多，请 {wait_sec} 秒后再试"})
                    return
                body = self._read_json()
                uname = str(body.get("username") or "").strip()
                pw = str(body.get("password") or "")
                res = self.ctx.auth.authenticate(uname, pw)
                if not res:
                    locked = self.ctx.rate_limiter.record_failure(ip)
                    self.ctx.audit.log(uname or "anonymous", "none", ip, "auth.login", {"reason": "bad_credentials", "locked_sec": locked}, ok=False)
                    msg = f"用户名或密码错误（已触发防爆破保护，请 {locked} 秒后重试）" if locked else "用户名或密码错误"
                    self._send_json(429 if locked else 401, {"error": msg})
                    return
                self.ctx.rate_limiter.record_success(ip)
                token, user = res
                self.ctx.audit.log(user["username"], user["role"], ip, "auth.login", {})
                cookie_val = f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=86400"
                cl_info = load_app_changelog(self.ctx.tool_dir)
                self._send_json(200, {
                    "user": user,
                    "is_root": self.ctx.is_root,
                    "hostname": self.ctx.hostname,
                    "app_version": cl_info["current"],
                    "default_release_out_dir": self.ctx.inspector.get_default_release_out_dir(),
                }, {"Set-Cookie": cookie_val})
                return

            if path == "/api/auth/logout":
                user = self._current_user()
                self.ctx.auth.logout(self._session_token())
                if user:
                    self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "auth.logout", {})
                cookie_val = f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                self._send_json(200, {"ok": True}, {"Set-Cookie": cookie_val})
                return

            if path == "/api/auth/change-password":
                user = self._require_auth(allow_must_change=True)
                if not user:
                    return
                body = self._read_json()
                old_pw = str(body.get("old_password") or "")
                new_pw = str(body.get("new_password") or "")
                confirm_pw = str(body.get("confirm_password") or "")
                if confirm_pw and new_pw != confirm_pw:
                    self._send_json(400, {"error": "两次输入的新密码不一致"})
                    return
                updated = self.ctx.auth.change_password(user["username"], old_pw, new_pw)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "auth.change_password", {})
                self._send_json(200, {"ok": True, "user": updated})
                return

            user = self._require_auth()
            if not user:
                return

            if path == "/api/fs/mkdir":
                body = self._read_json()
                parent_p = str(body.get("parent") or "")
                dname = str(body.get("name") or "")
                res = self.ctx.inspector.create_fs_directory(parent_p, dname)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "fs.mkdir", {"path": res["path"]})
                self._send_json(201, res)
                return

            if path == "/api/profiles":
                body = self._read_json()
                res = self.ctx.inspector.create_profile(body, user=user)
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "profile.create",
                    {"profile": res["profile"]["id"], "visibility": res["profile"]["visibility"]},
                )
                self._send_json(201, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/checkout$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                kind = str(body.get("kind") or "")
                target = str(body.get("target") or "")
                res = self.ctx.inspector.checkout_branch(pid, kind, target, user=user)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "git.checkout", {"profile": pid, "kind": kind, "target": target})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/git-fetch$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                kind = str(body.get("kind") or "")
                g_user, g_pass = self._resolve_git_http_auth(user, body.get("git_user"), body.get("git_password"))
                res = self.ctx.inspector.git_fetch(pid, kind, user=user, git_user=g_user, git_password=g_pass)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "git.fetch", {"profile": pid, "kind": kind})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/git-pull$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                kind = str(body.get("kind") or "")
                g_user, g_pass = self._resolve_git_http_auth(user, body.get("git_user"), body.get("git_password"))
                res = self.ctx.inspector.git_pull(pid, kind, user=user, git_user=g_user, git_password=g_pass)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "git.pull", {"profile": pid, "kind": kind, "updated": res.get("updated"), "after_sha": res.get("after_sha")})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/git-push$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                kind = str(body.get("kind") or "repo")
                g_user, g_pass = self._resolve_git_http_auth(user, body.get("git_user"), body.get("git_password"))
                res = self.ctx.inspector.git_push(pid, kind, user=user, git_user=g_user, git_password=g_pass)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "git.push", {"profile": pid, "kind": kind})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/ko-sync-conf$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                res = self.ctx.inspector.save_ko_sync_conf(
                    pid,
                    mode=str(body.get("mode") or "rules"),
                    rules=body.get("rules") if isinstance(body.get("rules"), list) else [],
                    auto_commit=bool(body.get("auto_commit", True)),
                    commit_msg=str(body.get("commit_msg") or ""),
                    user=user,
                )
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "ko_sync.save",
                    {"profile": pid, "mode": str(body.get("mode") or "rules"), "committed": res.get("committed", False)},
                )
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/lfs-prune$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                g_user, g_pass = self._resolve_git_http_auth(user, None, None)
                res = self.ctx.inspector.prune_lfs_cache(pid, user=user, git_user=g_user, git_password=g_pass)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "lfs.prune", {"profile": pid, "freed_bytes": res.get("freed_bytes", 0)})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/git-create-branch$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                kind = str(body.get("kind") or "")
                new_branch = str(body.get("new_branch") or "")
                base_ref = str(body.get("base_ref") or "")
                res = self.ctx.inspector.git_create_branch(pid, kind, new_branch, base_ref=base_ref, user=user)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "git.create_branch", {"profile": pid, "kind": kind, "branch": new_branch, "base": base_ref})
                self._send_json(201, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/init-base$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                body["profile_id"] = pid
                g_user, g_pass = self._resolve_git_http_auth(user, body.get("git_user"), body.get("git_password"))
                body["git_user"] = g_user
                body["git_password"] = g_pass
                job = self.ctx.jobs.create_and_start_init_base_job(body, user)
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "base.init",
                    {
                        "job_id": job.id,
                        "profile": job.profile_name,
                        "branch": str(body.get("branch") or ""),
                        "source_mode": str(body.get("source_mode") or ("local" if body.get("local_file") else "commit")),
                        "commit_sha": str(body.get("commit_sha") or "")[:12],
                        "source_file": str(body.get("source_file") or body.get("local_file") or ""),
                        "auto_push": bool(body.get("auto_push", False)),
                    },
                )
                self._send_json(201, {"job": job.to_summary()})
                return

            m = re.match(r"^/api/profiles/([^/]+)/base-lfs-pull$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                g_user, g_pass = self._resolve_git_http_auth(user, body.get("git_user"), body.get("git_password"))
                res = self.ctx.inspector.pull_base_lfs(pid, user=user, git_user=g_user, git_password=g_pass)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "base.lfs_pull", {"profile": pid})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)/test-board$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                board_host = str(body.get("board_host") or "")
                password = str(body.get("board_password") or "")
                preset_id = str(body.get("board_cred_preset_id") or "")
                board_host, password = self.ctx.inspector.resolve_board_credentials(board_host, password, preset_id)
                sdk_user = ""
                if pid and pid != "default":
                    try:
                        sdk_user = self.ctx.inspector.get_profile(pid, user=user).get("SDK_USER", "")
                    except Exception:
                        pass
                res = self.ctx.inspector.test_board_ssh(board_host, password, sdk_user=sdk_user)
                self._send_json(200, res)
                return

            if path == "/api/jobs":
                body = self._read_json()
                g_user, g_pass = self._resolve_git_http_auth(user, body.get("git_push_user"), body.get("git_push_password"))
                body["git_push_user"] = g_user
                body["git_push_password"] = g_pass
                job = self.ctx.jobs.create_and_start_job(body, user)
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "job.start",
                    {
                        "job_id": job.id,
                        "profile": job.profile_name,
                        "mode": job.mode,
                        "dry_run": job.dry_run,
                        "board_host": job.board_host,
                        "git_author": job.git_author,
                        "commit_msg": job.commit_msg[:120],
                    },
                )
                self._send_json(201, {"job": job.to_summary()})
                return

            m = re.match(r"^/api/jobs/([^/]+)/respond$", path)
            if m:
                jid = urllib.parse.unquote(m.group(1))
                job = self.ctx.jobs.get_job(jid, user=user)
                if not job:
                    self._send_json(404, {"error": "任务不存在或无权访问"})
                    return
                if user.get("role") != "admin" and job.operator != user["username"]:
                    self._send_json(403, {"error": "仅任务发起人或管理员可提交交互决策"})
                    return
                body = self._read_json()
                val = str(body.get("value") or "").strip()
                job.send_input(val, user["username"])
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "job.respond", {"job_id": jid, "value": val})
                self._send_json(200, {"ok": True, "job": job.to_summary()})
                return

            m = re.match(r"^/api/jobs/([^/]+)/cancel$", path)
            if m:
                jid = urllib.parse.unquote(m.group(1))
                job = self.ctx.jobs.get_job(jid, user=user)
                if not job:
                    self._send_json(404, {"error": "任务不存在或无权访问"})
                    return
                if user.get("role") != "admin" and job.operator != user["username"]:
                    self._send_json(403, {"error": "仅任务发起人或管理员可中止任务"})
                    return
                job.request_cancel()
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "job.cancel", {"job_id": jid})
                self._send_json(200, {"ok": True, "job": job.to_summary()})
                return

            if path == "/api/smb/browse":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                unc_raw = str(body.get("unc_path") or "").strip()
                if unc_raw:
                    parsed_p = smb_client.parse_unc_path(unc_raw, default_server=eff_srv)
                    srv = parsed_p["server"]
                    share = parsed_p["share"]
                    rel_parts = parsed_p["rel_parts"]
                else:
                    srv = eff_srv
                    share = str(body.get("share") or "").strip()
                    raw_rel = str(body.get("rel_path") or "").strip().replace("\\", "/")
                    rel_parts = [smb_client._validate_segment(x) for x in raw_rel.split("/") if x]

                if not srv:
                    raise ValueError("请先填写公用服务器地址（例如 192.168.x.x）或粘贴完整 UNC 路径")
                if not eff_user:
                    raise ValueError("请先填写您的个人 SMB 用户名与密码")

                if not share:
                    shares = smb_client.list_shares(srv, eff_user, eff_pass)
                    updated_user = None
                    if body.get("save_credentials"):
                        updated_user = self.ctx.auth.save_smb_state(
                            user["username"],
                            smb_server=srv,
                            smb_user=eff_user,
                            smb_password=body.get("smb_password") or None,
                        )
                    self._send_json(200, {
                        "mode": "shares",
                        "server": srv,
                        "share": "",
                        "rel_parts": [],
                        "unc_path": smb_client.format_unc_path(srv),
                        "exists": True,
                        "shares": shares,
                        "dirs": [],
                        "files": [],
                        "breadcrumbs": [{"label": f"\\\\{srv}", "unc": f"\\\\{srv}"}],
                        "user": updated_user,
                    })
                    return

                dinfo = smb_client.list_dir(srv, share, rel_parts, eff_user, eff_pass)
                # If user pasted a non-existent leaf folder, show parent folder entries while keeping target_unc visible
                browsed_parts = list(rel_parts)
                leaf_not_found = False
                if not dinfo.get("exists") and rel_parts:
                    parent_info = smb_client.list_dir(srv, share, rel_parts[:-1], eff_user, eff_pass)
                    if parent_info.get("exists"):
                        leaf_not_found = True
                        dinfo_view = parent_info
                        browsed_parts = rel_parts[:-1]
                    else:
                        dinfo_view = dinfo
                else:
                    dinfo_view = dinfo

                breadcrumbs = [
                    {"label": f"\\\\{srv}", "unc": f"\\\\{srv}"},
                    {"label": share, "unc": smb_client.format_unc_path(srv, share)},
                ]
                for i in range(len(browsed_parts)):
                    breadcrumbs.append({
                        "label": browsed_parts[i],
                        "unc": smb_client.format_unc_path(srv, share, browsed_parts[: i + 1]),
                    })

                updated_user = None
                if body.get("save_credentials"):
                    updated_user = self.ctx.auth.save_smb_state(
                        user["username"],
                        smb_server=srv,
                        smb_user=eff_user,
                        smb_password=body.get("smb_password") or None,
                    )

                self._send_json(200, {
                    "mode": "dir",
                    "server": srv,
                    "share": share,
                    "rel_parts": browsed_parts,
                    "unc_path": smb_client.format_unc_path(srv, share, browsed_parts),
                    "requested_unc": smb_client.format_unc_path(srv, share, rel_parts),
                    "exists": bool(dinfo.get("exists")),
                    "leaf_not_found": leaf_not_found,
                    "parent_unc": smb_client.format_unc_path(srv, share, browsed_parts[:-1]) if browsed_parts else smb_client.format_unc_path(srv),
                    "dirs": dinfo_view.get("dirs", []),
                    "files": dinfo_view.get("files", []),
                    "free_bytes": dinfo_view.get("free_bytes", 0),
                    "total_bytes": dinfo_view.get("total_bytes", 0),
                    "breadcrumbs": breadcrumbs,
                    "user": updated_user,
                })
                return

            if path == "/api/smb/mkdir":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                parent_unc = str(body.get("parent_unc") or "").strip()
                folder_name = smb_client._validate_segment(str(body.get("name") or "").strip())
                parsed_p = smb_client.parse_unc_path(parent_unc, default_server=eff_srv)
                if not parsed_p["server"] or not parsed_p["share"]:
                    raise ValueError("请先进入具体的共享目录后再新建文件夹")
                new_parts = parsed_p["rel_parts"] + [folder_name]
                smb_client.mkdir_p(parsed_p["server"], parsed_p["share"], new_parts, eff_user, eff_pass)
                new_unc = smb_client.format_unc_path(parsed_p["server"], parsed_p["share"], new_parts)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "smb.mkdir", {"unc": new_unc})
                self._send_json(201, {"ok": True, "unc_path": new_unc, "name": folder_name})
                return

            if path == "/api/smb/suggest-names":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                target_unc = str(body.get("target_unc") or "").strip()
                fallback_stem = str(body.get("fallback_stem") or "").strip()
                res = smb_client.inspect_publish_target_and_references(
                    target_unc,
                    eff_user,
                    eff_pass,
                    default_server=eff_srv,
                    fallback_stem=fallback_stem,
                )
                self._send_json(200, res)
                return

            if path == "/api/smb/publish":
                body = self._read_json()
                eff_srv, eff_user, eff_pass = self._resolve_smb_auth(user, body)
                target_unc = str(body.get("target_unc") or "").strip()
                parsed_p = smb_client.parse_unc_path(target_unc, default_server=eff_srv)
                if not parsed_p["server"] or not parsed_p["share"]:
                    raise ValueError("请填写有效的公用服务器发布目录（含服务器与共享名）")
                # Remember last used path (and optionally save credentials) for this user only
                self.ctx.auth.save_smb_state(
                    user["username"],
                    smb_server=parsed_p["server"] if body.get("save_credentials") else None,
                    smb_user=eff_user if body.get("save_credentials") else None,
                    smb_password=(body.get("smb_password") or None) if body.get("save_credentials") else None,
                    smb_last_path=parsed_p["unc_path"],
                )
                job = self.ctx.jobs.start_smb_publish_job(
                    params=body,
                    user=user,
                    smb_username=eff_user,
                    smb_password=eff_pass,
                    default_server=eff_srv,
                )
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "smb.publish",
                    {
                        "job_id": job.id,
                        "profile": str(body.get("profile") or ""),
                        "release": str(body.get("release") or ""),
                        "target_unc": parsed_p["unc_path"],
                        "remote_image_name": str(body.get("remote_image_name") or ""),
                    },
                )
                self._send_json(201, {"job": job.to_summary(), "user": self.ctx.auth.get_user(user["username"])})
                return

            if path == "/api/users":
                if user.get("role") != "admin":
                    self._send_json(403, {"error": "需要管理员权限"})
                    return
                body = self._read_json()
                saved = self.ctx.auth.upsert_user(
                    username=str(body.get("username") or ""),
                    password=body.get("password") if body.get("password") else None,
                    role=str(body.get("role") or "operator"),
                    display_name=body.get("display_name"),
                    git_name=body.get("git_name"),
                    git_email=body.get("git_email"),
                    git_http_user=body.get("git_http_user"),
                    git_http_password=body.get("git_http_password") if body.get("git_http_password") else None,
                    clear_git_http_password=bool(body.get("clear_git_http_password", False)),
                )
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "user.upsert", {"target": saved["username"], "role": saved["role"]})
                self._send_json(200, {"user": saved})
                return

            self._send_json(404, {"error": "接口不存在"})
        except FileNotFoundError as exc:
            self._send_json(404, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(403, {"error": str(exc)})
        except RuntimeError as exc:
            self._send_json(409, {"error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        try:
            user = self._require_auth()
            if not user:
                return

            if path == "/api/auth/preferences":
                body = self._read_json()
                updated = self.ctx.auth.update_profile_and_preferences(
                    username=user["username"],
                    display_name=body.get("display_name"),
                    git_name=body.get("git_name"),
                    git_email=body.get("git_email"),
                    preferences=body.get("preferences"),
                    git_http_password=body.get("git_http_password") if body.get("git_http_password") else None,
                    clear_git_http_password=bool(body.get("clear_git_http_password", False)),
                    smb_password=body.get("smb_password") if body.get("smb_password") else None,
                    clear_smb_password=bool(body.get("clear_smb_password", False)),
                )
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "auth.preferences",
                    {
                        "updated_git_cred": bool(body.get("git_http_password") or body.get("clear_git_http_password")),
                        "updated_smb_cred": bool(body.get("smb_password") or body.get("clear_smb_password")),
                    },
                )
                self._send_json(200, {"ok": True, "user": updated})
                return

            if path == "/api/board-presets":
                if user.get("role") != "admin":
                    self._send_json(403, {"error": "仅管理员可修改全局开发板预设"})
                    return
                body = self._read_json()
                saved = self.ctx.inspector.save_board_presets(
                    subnet_prefix=str(body.get("subnet_prefix") or ""),
                    cred_presets=body.get("cred_presets") if isinstance(body.get("cred_presets"), list) else [],
                )
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "board_presets.update", {"count": len(saved.get("cred_presets", []))})
                self._send_json(200, {"ok": True, **saved})
                return

            m = re.match(r"^/api/profiles/([^/]+)/base-conf$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                res = self.ctx.inspector.update_base_conf(
                    pid,
                    base_image=str(body.get("base_image") or ""),
                    base_label=str(body.get("base_label") or ""),
                    base_sha256=str(body.get("base_sha256") or ""),
                    auto_commit=bool(body.get("auto_commit", False)),
                    commit_msg=str(body.get("commit_msg") or ""),
                    user=user,
                )
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "base_conf.update", {"profile": pid, "base_image": str(body.get("base_image") or ""), "committed": res.get("committed", False)})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                body = self._read_json()
                res = self.ctx.inspector.update_profile(pid, body, user=user)
                self.ctx.audit.log(
                    user["username"],
                    user["role"],
                    self._client_ip(),
                    "profile.update",
                    {"profile": pid, "visibility": res["profile"]["visibility"], "backup": res.get("backup_path", "")},
                )
                self._send_json(200, res)
                return

            if path == "/api/configs/file":
                body = self._read_json()
                key = str(body.get("key") or "")
                content = str(body.get("content") or "")
                res = self.ctx.inspector.write_config_file(key, content, user=user)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "config.write", {"key": key, "backup": res.get("backup_path", "")})
                self._send_json(200, res)
                return

            self._send_json(404, {"error": "接口不存在"})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(403, {"error": str(exc)})
        except FileNotFoundError as exc:
            self._send_json(404, {"error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        try:
            user = self._require_auth()
            if not user:
                return

            if path == "/api/archives":
                qs = urllib.parse.parse_qs(parsed.query)
                pf = qs.get("profile", [""])[0]
                rel = qs.get("release", [""])[0]
                op = qs.get("operator", [""])[0]
                res = self.ctx.inspector.delete_archive(pf, rel, user=user, operator=op)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "archive.delete", {"profile": pf, "operator": op, "release": rel, "freed_bytes": res.get("freed_bytes", 0)})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/profiles/([^/]+)$", path)
            if m:
                pid = urllib.parse.unquote(m.group(1))
                res = self.ctx.inspector.delete_profile(pid, user=user)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "profile.delete", {"profile": pid})
                self._send_json(200, res)
                return

            m = re.match(r"^/api/users/([^/]+)$", path)
            if m:
                if user.get("role") != "admin":
                    self._send_json(403, {"error": "需要管理员权限"})
                    return
                target = urllib.parse.unquote(m.group(1))
                if target == user["username"]:
                    self._send_json(400, {"error": "不能删除当前登录账号"})
                    return
                self.ctx.auth.delete_user(target)
                self.ctx.audit.log(user["username"], user["role"], self._client_ip(), "user.delete", {"target": target})
                self._send_json(200, {"ok": True})
                return

            self._send_json(404, {"error": "接口不存在"})
        except (KeyError, FileNotFoundError) as exc:
            self._send_json(404, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(403, {"error": str(exc)})
        except RuntimeError as exc:
            self._send_json(409, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})


def _detect_lan_ips() -> list:
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.append(ip)
    except Exception:
        pass
    return ips


def cli_manage_users(auth: AuthManager, args: argparse.Namespace) -> int:
    if args.list_users:
        users = auth.list_users()
        if not users:
            print("当前尚未配置任何 Web 用户。请运行 --init-admin 创建管理员账号。")
            return 0
        print(f"{'用户名':<16} {'角色':<10} {'显示名':<16} {'Git 提交身份'}")
        print("-" * 72)
        for u in users:
            git_id = f"{u['git_name']} <{u['git_email']}>" if (u["git_name"] or u["git_email"]) else "(未绑定)"
            print(f"{u['username']:<16} {u['role']:<10} {u['display_name']:<16} {git_id}")
        return 0

    if args.init_admin or args.add_user:
        role = "admin" if args.init_admin else (args.role or "operator")
        username = args.username
        if not username:
            default_u = "admin" if args.init_admin else ""
            prompt = f"请输入用户名 [{default_u}]: " if default_u else "请输入用户名: "
            username = input(prompt).strip() or default_u
        display_name = args.display_name
        if display_name is None:
            display_name = input(f"显示名称 [{username}]: ").strip() or username
        git_name = args.git_name
        if git_name is None:
            git_name = input("绑定的 Git 提交人姓名 (必填): ").strip()
        git_email = args.git_email
        if git_email is None:
            git_email = input("绑定的 Git 提交人邮箱 (必填): ").strip()
        password = args.password
        if not password:
            pw1 = getpass.getpass("设置初始登录密码 (至少4位): ")
            pw2 = getpass.getpass("再次确认密码: ")
            if pw1 != pw2:
                print("错误: 两次输入密码不一致", file=sys.stderr)
                return 1
            password = pw1
        saved = auth.upsert_user(
            username=username,
            password=password,
            role=role,
            display_name=display_name,
            git_name=git_name,
            git_email=git_email,
            must_change_password=True,
        )
        print(f"已保存用户: {saved['username']} (角色={saved['role']}, Git={saved['git_name']} <{saved['git_email']}>, 首次登录需改密={saved['must_change_password']})")
        print(f"账号文件: {auth.users_file}")
        return 0

    return 0


def main() -> int:
    tool_dir = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="rootfs-kit 局域网 Web 可视化管理端")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址 (默认: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8088, help="监听端口 (默认: 8088)")
    parser.add_argument("--users-file", default=str(tool_dir / "web" / "users.local.json"), help="多用户账号表路径")
    parser.add_argument("--data-dir", default=str(tool_dir / "web" / "data.local"), help="本地任务日志与审计数据目录")
    parser.add_argument("--init-admin", action="store_true", help="交互式创建/重置管理员账号后退出")
    parser.add_argument("--add-user", action="store_true", help="创建或更新团队用户后退出")
    parser.add_argument("--list-users", action="store_true", help="列出当前已配置的账号后退出")
    parser.add_argument("--username", default="", help="配合 --init-admin / --add-user 使用")
    parser.add_argument("--password", default="", help="配合 --init-admin / --add-user 使用")
    parser.add_argument("--role", default="operator", choices=["admin", "operator"], help="配合 --add-user 使用")
    parser.add_argument("--display-name", default=None, help="显示名称")
    parser.add_argument("--git-name", default=None, help="绑定的 Git user.name")
    parser.add_argument("--git-email", default=None, help="绑定的 Git user.email")
    args = parser.parse_args()

    users_file = Path(args.users_file)
    data_dir = Path(args.data_dir)
    auth = AuthManager(users_file)

    if args.init_admin or args.add_user or args.list_users:
        return cli_manage_users(auth, args)

    if not auth.has_users():
        print("错误: 尚未配置任何登录账号！为保证局域网访问安全，请先运行:", file=sys.stderr)
        print("  ./scripts/web_start.sh --init-admin", file=sys.stderr)
        return 1

    ctx = AppContext(tool_dir, users_file, data_dir)
    server = RootfsKitHTTPServer((args.host, args.port), ctx)

    print("=" * 64)
    print("  rootfs-kit 局域网 Web 可视化管理端 已启动")
    print("=" * 64)
    print(f"  监听地址: http://{args.host}:{args.port}")
    for ip in _detect_lan_ips():
        print(f"  局域网访问: http://{ip}:{args.port}")
    print(f"  本地访问:   http://127.0.0.1:{args.port}")
    print(f"  运行权限:   {'root (支持完整构建与预检)' if ctx.is_root else '非 root (仅支持 --dry-run 预检与查看；正式打包请用 sudo -E 启动)'}")
    print(f"  账号配置:   {users_file}")
    print("=" * 64)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 Web 服务...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
