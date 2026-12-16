#!/usr/bin/env python3
"""Concurrent PTY job runner with structured interactive prompt bridging and SSE broadcasting."""

import errno
import json
import os
import pty
import queue
import re
import select
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .auth import chown_to_invoker, now_iso
from .inspector import (
    GIT_URL_REWRITES_ENV,
    Inspector,
    can_operate_repo,
    chown_to_user,
    format_git_url_rewrites_env,
    probe_resource_lock,
    write_git_askpass_script,
)
from . import smb_client

EVENT_MARKER = "@@RK_EVENT@@"

STAGE_LABELS = {
    "init": "初始化与预检",
    "backup_existing": "备份旧镜像",
    "sdk_pre_build": "SDK 预置钩子",
    "build_uboot": "编译 U-Boot",
    "build_kernel": "编译 Kernel (单设备树)",
    "build_kernel_multidtb": "编译 Kernel (多设备树)",
    "rsync_board": "直拉板端根文件系统",
    "import_img": "导入本地镜像",
    "apply_git": "Git 分支还原根文件系统",
    "check_sensitive": "敏感残留检查",
    "sync_ko": "同步内核模块 (.ko)",
    "extract_diff": "提取根文件系统差异",
    "pack_rootfs": "打包 rootfs.ext4",
    "git_commit": "Git 本地提交",
    "git_push": "推送到远端 origin",
    "sdk_firmware": "SDK firmware",
    "sdk_updateimg": "生成全量 update.img",
    "sdk_post_updateimg": "SDK 后置钩子",
    "archive": "发布归档与校验",
    "base_init_check": "检查分支与数据仓锁",
    "base_fetch_lfs": "拉取来源提交 (Git LFS)",
    "base_extract": "解压镜像与 ext4 校验",
    "base_write_config": "写入 base.conf 与 LFS 规则",
    "base_git_commit": "Git LFS 校验与独立提交",
    "base_git_push": "推送分支与 LFS 到远端",
    "smb_check": "校验公用服务器与目录",
    "smb_mkdir": "准备目标发布目录",
    "smb_upload_img": "上传系统镜像",
    "smb_upload_log": "生成并上传更新日志",
    "smb_verify": "远端完整性校验",
    "done": "已完成",
}


class Job:
    def __init__(
        self,
        job_id: str,
        profile_id: str,
        profile_name: str,
        mode: str,
        dry_run: bool,
        operator: str,
        operator_display: str,
        git_author: str,
        board_host: str,
        commit_msg: str,
        cmd_display: str,
        log_path: Path,
        profile_visibility: str = "public",
        profile_owner: str = "",
    ) -> None:
        self.id = job_id
        self.profile_id = profile_id
        self.profile_name = profile_name
        self.profile_visibility = profile_visibility
        self.profile_owner = profile_owner
        self.mode = mode
        self.dry_run = dry_run
        self.operator = operator
        self.operator_display = operator_display
        self.git_author = git_author
        self.board_host = board_host
        self.commit_msg = commit_msg
        self.cmd_display = cmd_display
        self.log_path = log_path

        self.status = "running"  # running | waiting_input | succeeded | failed | cancelled
        self.stage = "init"
        self.stages_history: List[Dict[str, str]] = [{"stage": "init", "label": STAGE_LABELS["init"], "ts": now_iso()}]
        self.created_at = now_iso()
        self.ended_at = ""
        self.exit_code: Optional[int] = None
        self.pending_prompt: Optional[Dict[str, Any]] = None
        self.archive_info: Optional[Dict[str, Any]] = None
        self.diff_summary: Optional[Dict[str, Any]] = None
        self.base_init_result: Optional[Dict[str, Any]] = None
        self.smb_publish_result: Optional[Dict[str, Any]] = None
        self.cancel_requested = False

        self._lock = threading.Lock()
        self._log_chunks: List[str] = []
        self._log_size = 0
        self._subscribers: List["queue.Queue[Dict[str, Any]]"] = []
        self._master_fd: Optional[int] = None
        self._proc: Optional[subprocess.Popen] = None
        self._pgid: Optional[int] = None

    def to_summary(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "profile_id": self.profile_id,
                "profile_name": self.profile_name,
                "profile_visibility": self.profile_visibility,
                "profile_owner": self.profile_owner,
                "mode": self.mode,
                "dry_run": self.dry_run,
                "operator": self.operator,
                "operator_display": self.operator_display,
                "git_author": self.git_author,
                "board_host": self.board_host,
                "commit_msg": self.commit_msg,
                "cmd_display": self.cmd_display,
                "status": self.status,
                "stage": self.stage,
                "stage_label": STAGE_LABELS.get(self.stage, self.stage),
                "stages_history": list(self.stages_history),
                "created_at": self.created_at,
                "ended_at": self.ended_at,
                "exit_code": self.exit_code,
                "pending_prompt": self.pending_prompt,
                "archive_info": self.archive_info,
                "diff_summary": self.diff_summary,
                "base_init_result": self.base_init_result,
                "smb_publish_result": self.smb_publish_result,
                "has_log": self.log_path.is_file() or bool(self._log_chunks),
            }

    def get_log_text(self) -> str:
        with self._lock:
            if self._log_chunks:
                return "".join(self._log_chunks)
        if self.log_path.is_file():
            try:
                return self.log_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                return ""
        return ""

    def subscribe(self) -> Tuple["queue.Queue[Dict[str, Any]]", Dict[str, Any], str]:
        q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=2048)
        with self._lock:
            snap = {
                "id": self.id,
                "profile_id": self.profile_id,
                "profile_name": self.profile_name,
                "mode": self.mode,
                "dry_run": self.dry_run,
                "operator": self.operator,
                "operator_display": self.operator_display,
                "git_author": self.git_author,
                "board_host": self.board_host,
                "commit_msg": self.commit_msg,
                "cmd_display": self.cmd_display,
                "status": self.status,
                "stage": self.stage,
                "stage_label": STAGE_LABELS.get(self.stage, self.stage),
                "stages_history": list(self.stages_history),
                "created_at": self.created_at,
                "ended_at": self.ended_at,
                "exit_code": self.exit_code,
                "pending_prompt": self.pending_prompt,
                "archive_info": self.archive_info,
                "diff_summary": self.diff_summary,
                "base_init_result": self.base_init_result,
                "smb_publish_result": self.smb_publish_result,
            }
            if self._log_chunks:
                log_text = "".join(self._log_chunks)
            elif self.log_path.is_file():
                try:
                    log_text = self.log_path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    log_text = ""
            else:
                log_text = ""
            self._subscribers.append(q)
        return q, snap, log_text

    def unsubscribe(self, q: "queue.Queue[Dict[str, Any]]") -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def _broadcast_locked(self, evt: Dict[str, Any]) -> None:
        dead = []
        for q in self._subscribers:
            try:
                q.put_nowait(evt)
            except queue.Full:
                dead.append(q)
        for q in dead:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def append_log(self, text: str, log_fh: Any) -> None:
        if not text:
            return
        try:
            log_fh.write(text)
            log_fh.flush()
        except Exception:
            pass
        with self._lock:
            self._log_chunks.append(text)
            self._log_size += len(text)
            # Keep last ~2MB in RAM; full log is always on disk
            while self._log_size > 2 * 1024 * 1024 and len(self._log_chunks) > 1:
                dropped = self._log_chunks.pop(0)
                self._log_size -= len(dropped)
            self._broadcast_locked({"event": "log", "data": {"text": text}})

    def handle_structured_event(self, payload: Dict[str, Any]) -> None:
        etype = payload.get("type")
        with self._lock:
            if etype == "stage":
                st = str(payload.get("stage", "")).strip()
                if st:
                    self.stage = st
                    entry = {"stage": st, "label": STAGE_LABELS.get(st, st), "ts": now_iso()}
                    if not self.stages_history or self.stages_history[-1]["stage"] != st:
                        self.stages_history.append(entry)
                    self._broadcast_locked({
                        "event": "stage",
                        "data": {
                            "stage": st,
                            "stage_label": STAGE_LABELS.get(st, st),
                            "stages_history": list(self.stages_history),
                        },
                    })
            elif etype == "prompt":
                self.status = "waiting_input"
                self.pending_prompt = {
                    "kind": payload.get("kind", "generic"),
                    "title": payload.get("title", "需要确认操作"),
                    "detail": payload.get("detail", ""),
                    "options": payload.get("options", []),
                    "ts": now_iso(),
                }
                self._broadcast_locked({
                    "event": "prompt",
                    "data": {
                        "status": self.status,
                        "pending_prompt": self.pending_prompt,
                    },
                })
            elif etype == "archive":
                self.archive_info = {
                    "dir": payload.get("dir", ""),
                    "profile": payload.get("profile", ""),
                    "stamp": payload.get("stamp", ""),
                }
                self._broadcast_locked({"event": "archive", "data": self.archive_info})
            elif etype == "diff_summary":
                self.diff_summary = {
                    "total": int(payload.get("total", 0)),
                    "added": int(payload.get("added", 0)),
                    "modified": int(payload.get("modified", 0)),
                    "deleted": int(payload.get("deleted", 0)),
                    "samples": list(payload.get("samples", [])),
                }
                self._broadcast_locked({"event": "diff_summary", "data": self.diff_summary})
            elif etype == "base_init_result":
                self.base_init_result = {
                    "branch": str(payload.get("branch", "")),
                    "base_image": str(payload.get("base_image", "")),
                    "base_sha256": str(payload.get("base_sha256", "")),
                    "commit": str(payload.get("commit", "")),
                    "pushed": bool(payload.get("pushed", False)),
                }
                self._broadcast_locked({"event": "base_init_result", "data": self.base_init_result})
            elif etype == "smb_publish_result":
                self.smb_publish_result = {
                    "target_unc": str(payload.get("target_unc", "")),
                    "image_filename": str(payload.get("image_filename", "")),
                    "changelog_filename": str(payload.get("changelog_filename", "")),
                    "uploaded_files": list(payload.get("uploaded_files", [])),
                }
                self._broadcast_locked({"event": "smb_publish_result", "data": self.smb_publish_result})
            elif etype == "cancelled":
                self.cancel_requested = True

    def send_input(self, value: str, operator: str) -> None:
        with self._lock:
            if self.status != "waiting_input" or self._master_fd is None:
                raise RuntimeError("当前任务不在等待交互输入状态")
            prompt = self.pending_prompt or {}
            valid_vals = {str(o.get("value")) for o in prompt.get("options", []) if "value" in o}
            if valid_vals and value not in valid_vals:
                raise ValueError(f"无效选项: {value}")
            fd = self._master_fd
            self.pending_prompt = None
            self.status = "running"
            self._broadcast_locked({
                "event": "prompt_resolved",
                "data": {"status": self.status, "value": value, "operator": operator},
            })
        os.write(fd, (value + "\n").encode("utf-8"))

    def request_cancel(self) -> None:
        with self._lock:
            if self.status not in ("running", "waiting_input"):
                raise RuntimeError("任务已结束，无需中止")
            was_waiting = (self.status == "waiting_input")
            fd = self._master_fd
            self.cancel_requested = True
            self.pending_prompt = None
            pgid = self._pgid
            proc = self._proc
        if was_waiting and fd is not None:
            try:
                os.write(fd, b"\x03\n")
            except Exception:
                pass
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                pass
        elif proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

        def _force_kill_later() -> None:
            time.sleep(8)
            if proc is not None and proc.poll() is None:
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except Exception:
                        pass
                else:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        threading.Thread(target=_force_kill_later, daemon=True).start()

    def finish(self, rc: int) -> None:
        with self._lock:
            self.exit_code = rc
            self.ended_at = now_iso()
            self.pending_prompt = None
            if self.cancel_requested:
                self.status = "cancelled"
            elif rc == 0:
                self.status = "succeeded"
                self.stage = "done"
            else:
                self.status = "failed"
            self._master_fd = None
            self._broadcast_locked({
                "event": "done",
                "data": {
                    "status": self.status,
                    "stage": self.stage,
                    "stage_label": STAGE_LABELS.get(self.stage, self.stage),
                    "exit_code": self.exit_code,
                    "ended_at": self.ended_at,
                    "archive_info": self.archive_info,
                    "base_init_result": self.base_init_result,
                    "smb_publish_result": self.smb_publish_result,
                },
            })


class JobManager:
    def __init__(self, tool_dir: Path, data_dir: Path, inspector: Inspector) -> None:
        self.tool_dir = tool_dir
        self.data_dir = data_dir
        self.logs_dir = data_dir / "logs"
        self.history_file = data_dir / "jobs.jsonl"
        self.inspector = inspector

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        for _d in (self.data_dir, self.logs_dir):
            try:
                os.chmod(str(_d), 0o700)
            except OSError:
                pass
        chown_to_invoker(self.data_dir)
        chown_to_invoker(self.logs_dir)

        self._lock = threading.Lock()
        self._jobs: Dict[str, Job] = {}
        self._history_order: List[str] = []
        self._load_history()

    def _load_history(self) -> None:
        if not self.history_file.is_file():
            return
        try:
            records: Dict[str, Dict[str, Any]] = {}
            order: List[str] = []
            with open(self.history_file, "r", encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        rec = json.loads(raw)
                        jid = rec.get("id")
                        if not jid:
                            continue
                        if jid not in records:
                            order.append(jid)
                        records[jid] = rec
                    except Exception:
                        continue
            # Keep latest 100 history jobs in memory
            for jid in order[-100:]:
                rec = records[jid]
                log_path = self.logs_dir / f"{jid}.log"
                job = Job(
                    job_id=jid,
                    profile_id=rec.get("profile_id", ""),
                    profile_name=rec.get("profile_name", ""),
                    mode=rec.get("mode", ""),
                    dry_run=bool(rec.get("dry_run", False)),
                    operator=rec.get("operator", ""),
                    operator_display=rec.get("operator_display", rec.get("operator", "")),
                    git_author=rec.get("git_author", ""),
                    board_host=rec.get("board_host", ""),
                    commit_msg=rec.get("commit_msg", ""),
                    cmd_display=rec.get("cmd_display", ""),
                    log_path=log_path,
                    profile_visibility=rec.get("profile_visibility", "public"),
                    profile_owner=rec.get("profile_owner", ""),
                )
                job.status = rec.get("status", "failed")
                if job.status in ("running", "waiting_input"):
                    job.status = "cancelled"
                job.stage = rec.get("stage", "done")
                job.stages_history = rec.get("stages_history", [])
                job.created_at = rec.get("created_at", "")
                job.ended_at = rec.get("ended_at", "")
                job.exit_code = rec.get("exit_code")
                job.archive_info = rec.get("archive_info")
                job.diff_summary = rec.get("diff_summary")
                job.base_init_result = rec.get("base_init_result")
                job.smb_publish_result = rec.get("smb_publish_result")
                self._jobs[jid] = job
                self._history_order.append(jid)
            # Compact oversized jobs.jsonl on startup to keep latest 200 unique jobs
            if len(order) > 200:
                compact_lines = []
                for jid in order[-200:]:
                    s = dict(records[jid])
                    s.pop("pending_prompt", None)
                    compact_lines.append(json.dumps(s, ensure_ascii=False) + "\n")
                tmp_hist = self.history_file.with_suffix(".jsonl.tmp")
                tmp_hist.write_text("".join(compact_lines), encoding="utf-8")
                os.replace(str(tmp_hist), str(self.history_file))
                chown_to_invoker(self.history_file)
        except Exception:
            pass

    def _persist_job(self, job: Job) -> None:
        summary = job.to_summary()
        summary.pop("pending_prompt", None)
        line = json.dumps(summary, ensure_ascii=False) + "\n"
        with self._lock:
            with open(self.history_file, "a", encoding="utf-8") as fh:
                fh.write(line)
            chown_to_invoker(self.history_file)

    def _can_view_job(self, job: Job, user: Optional[Dict[str, Any]]) -> bool:
        if user is None:
            return True
        uname = user.get("username")
        # Check live profile visibility too, so toggling an existing profile from public -> private hides its history immediately
        if job.profile_id:
            try:
                cur_prof = self.inspector.get_profile(job.profile_id, user=None)
                if cur_prof.get("visibility") == "private":
                    owner = cur_prof.get("owner") or job.profile_owner or job.operator
                    return owner == uname
            except Exception:
                pass
        if job.profile_visibility == "private":
            owner = job.profile_owner or job.operator
            return owner == uname
        return True

    def list_jobs(self, limit: int = 50, user: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        with self._lock:
            ids = list(reversed(self._history_order))
            jobs = []
            for i in ids:
                j = self._jobs.get(i)
                if not j or not self._can_view_job(j, user):
                    continue
                jobs.append(j)
                if len(jobs) >= limit:
                    break
        return [j.to_summary() for j in jobs]

    def get_job(self, job_id: str, user: Optional[Dict[str, Any]] = None) -> Optional[Job]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job and user is not None and not self._can_view_job(job, user):
            return None
        return job

    def create_and_start_job(self, params: Dict[str, Any], user: Dict[str, Any]) -> Job:
        profile_id = str(params.get("profile_id") or "").strip()
        if not profile_id:
            raise ValueError("必须选择 SDK Profile")
        prof = self.inspector.get_profile(profile_id, user=user)

        mode = str(params.get("mode") or "board").strip()
        if mode not in ("board", "board-img", "from-git"):
            raise ValueError("模式必须为 board / board-img / from-git")

        dry_run = bool(params.get("dry_run", False))
        if not dry_run and os.geteuid() != 0:
            raise PermissionError("正式构建需要 root 权限，请使用 sudo -E ./scripts/web_start.sh 启动 Web 服务（当前非 root 仅支持 --dry-run 预检）。")

        commit_msg = str(params.get("commit_msg") or "").strip()
        if not commit_msg and mode != "from-git":
            raise ValueError("版本说明 (commit_msg) 为必填项，将写入 /etc/buildinfo 与 Git 提交信息")

        board_host = str(params.get("board_host") or "").strip()
        board_password = str(params.get("board_password") or "")
        board_preset_id = str(params.get("board_cred_preset_id") or "").strip()
        if mode == "board":
            board_host, board_password = self.inspector.resolve_board_credentials(board_host, board_password, board_preset_id)
        board_img = str(params.get("board_img") or "").strip()
        git_ref = str(params.get("git_ref") or "").strip()
        output_path = str(params.get("output_path") or "").strip()

        if git_ref and any(c in git_ref for c in (" ", "\n", "\r", ";", "&", "|", "$", "`")):
            raise ValueError("git_ref 格式非法")

        if mode == "board":
            if not board_host:
                raise ValueError("板子直拉模式必须填写开发板 SSH 地址 (如 root@192.168.x.x)")
        elif mode == "board-img":
            if not board_img:
                raise ValueError("本地镜像输入模式必须填写镜像/目录路径")
        elif mode == "from-git":
            if not prof.get("ROOTFS_REPO"):
                raise ValueError("该 Profile 未配置 ROOTFS_REPO，无法使用 Git 无板反向还原模式")

        build_uboot = bool(params.get("build_uboot", False))
        build_kernel = bool(params.get("build_kernel", False))
        build_kernel_multidtb = bool(params.get("build_kernel_multidtb", False))
        if build_kernel and build_kernel_multidtb:
            raise ValueError("重编 Kernel (单设备树) 与重编 Kernel (多设备树) 互斥，请仅勾选其一")
        sync_ko = bool(params.get("sync_ko", False))
        force_no_ko = bool(params.get("force_no_ko", False))
        skip_firmware = bool(params.get("skip_firmware", False))
        skip_updateimg = bool(params.get("skip_updateimg", False))
        no_extract = bool(params.get("no_extract", False))
        no_commit = bool(params.get("no_commit", False))
        fast_extract = bool(params.get("fast_extract", False))
        auto_push = bool(params.get("auto_push", False))
        backup_existing = bool(params.get("backup_existing", True))
        archive_update = params.get("archive_update", True)
        archive_rootfs = bool(params.get("archive_rootfs", False))
        nm_policy = str(params.get("nm_policy") or "ask").strip()
        trash_policy = str(params.get("trash_policy") or "ask").strip()

        if nm_policy not in ("ask", "keep", "clean"):
            raise ValueError("nm_policy 必须为 ask / keep / clean")
        if trash_policy not in ("ask", "keep", "clean"):
            raise ValueError("trash_policy 必须为 ask / keep / clean")

        # Validate KO rules when sync_ko is enabled (unless force_no_ko confirmed)
        if sync_ko and not force_no_ko:
            ko_info = self.inspector.preview_ko_rules(profile_id, user=user)
            if ko_info.get("rule_count", 0) == 0 and not ko_info.get("explicit_none", False):
                raise ValueError("当前分支未匹配到任何 .ko 同步规则！请在配置中补充规则，或勾选“确认无 .ko 模块并继续”。")

        # Validate Git extraction & author rules (default strictly from logged-in user account, never from repo .git/config)
        has_repo = bool(prof.get("ROOTFS_REPO") and os.path.isdir(prof["ROOTFS_REPO"]))
        will_extract = (mode != "from-git") and (not no_extract)
        will_commit = will_extract and (not no_commit)

        if will_extract and not has_repo:
            raise ValueError("当前 Profile 未配置有效的 ROOTFS_REPO，默认开启差异提取无法继续！请先配置数据仓，或显式勾选“强制跳过差异提取”。")

        # Fast-fail concurrency lock check BEFORE spawning formal build (SDK / board / rootfs repo)
        if not dry_run:
            if prof.get("SDK_DIR"):
                lk = probe_resource_lock("sdk", prof["SDK_DIR"])
                if lk:
                    raise RuntimeError(
                        f"SDK 目录正被并发任务占用 (用户={lk.get('USER', '?')}, 阶段={lk.get('STAGE', '?')}, PID={lk.get('PID', '?')})，请等待完成后再试。"
                    )
            if mode == "board" and board_host:
                lk = probe_resource_lock("board", board_host)
                if lk:
                    raise RuntimeError(
                        f"开发板 {board_host} 正被并发任务占用 (用户={lk.get('USER', '?')}, 阶段={lk.get('STAGE', '?')}, PID={lk.get('PID', '?')})，禁止同时连接同一块板子！"
                    )
            need_repo_lock = has_repo and (mode == "from-git" or not no_extract or will_commit or sync_ko)
            if need_repo_lock:
                lk = probe_resource_lock("repo", prof["ROOTFS_REPO"])
                if lk:
                    raise RuntimeError(
                        f"根文件系统仓库 ({prof['ROOTFS_REPO']}) 正被并发任务占用 (用户={lk.get('USER', '?')}, 阶段={lk.get('STAGE', '?')}, PID={lk.get('PID', '?')})，禁止并发读写同一仓库！"
                    )

        git_author_name = str(params.get("git_author_name") or user.get("git_name") or "").strip()
        git_author_email = str(params.get("git_author_email") or user.get("git_email") or "").strip()
        git_push_user = str(params.get("git_push_user") or (user.get("preferences") or {}).get("git_push_user") or "").strip()
        git_push_password = str(params.get("git_push_password") or "")

        git_author_display = ""
        if will_commit and has_repo:
            if not git_author_name or not git_author_email:
                raise ValueError("当前登录账号未设置完整的 Git 姓名与邮箱（已禁止从根文件系统仓库读取），请先在“个人偏好设置”中完善 Git 身份。")
            git_author_display = f"{git_author_name} <{git_author_email}>"

        # Prepare ephemeral secret files (0700 private dir, cleaned on exit)
        secret_dir = Path(tempfile.mkdtemp(prefix="rk_web_sec_", dir="/tmp"))
        os.chmod(str(secret_dir), 0o700)

        pass_file_path: Optional[Path] = None
        askpass_path: Optional[Path] = None

        try:
            if mode == "board" and board_password:
                pass_file_path = secret_dir / "board.pass"
                pass_file_path.write_text(board_password + "\n", encoding="utf-8")
                os.chmod(str(pass_file_path), 0o600)

            if git_push_password:
                # Allow SDK_USER to execute askpass inside secret_dir (used for BOTH auto-push AND on-demand LFS pull)
                askpass_path = write_git_askpass_script(secret_dir, prof["SDK_USER"], git_push_user, git_push_password)
        except Exception:
            shutil.rmtree(str(secret_dir), ignore_errors=True)
            raise

        # Build argv for scripts/release_build.sh
        script_path = str(self.tool_dir / "scripts" / "release_build.sh")
        argv: List[str] = ["bash", script_path, "-p", prof["file_path"]]
        display_argv: List[str] = ["./scripts/release_build.sh", "-p", f"profiles/{prof['file_name']}"]

        def _add(*args: str, mask_display: Optional[List[str]] = None) -> None:
            argv.extend(args)
            if mask_display is not None:
                display_argv.extend(mask_display)
            else:
                display_argv.extend(args)

        if mode == "board":
            _add("--board", board_host)
            if pass_file_path:
                _add("--board-pass-file", str(pass_file_path), mask_display=["--board-pass-file", "<ephemeral-secret>"])
        elif mode == "board-img":
            _add("--board-img", board_img)
        elif mode == "from-git":
            _add("--from-git")
            if git_ref:
                _add("--git-ref", git_ref)

        if output_path:
            _add("-o", output_path)

        if prof.get("SDK_DIR"):
            if build_uboot:
                _add("--build-uboot")
            if build_kernel:
                _add("--build-kernel")
            elif build_kernel_multidtb:
                _add("--build-kernel-multidtb")
            if sync_ko:
                _add("--sync-ko")
            if skip_firmware:
                _add("--skip-firmware")
            if skip_updateimg:
                _add("--skip-updateimg")

        if mode != "from-git":
            if no_extract:
                _add("--no-extract")
            else:
                if fast_extract:
                    _add("--fast-extract")
                if no_commit:
                    _add("--no-commit")
                else:
                    if auto_push:
                        _add("--auto-push")
                    if git_author_name:
                        _add("--git-author-name", git_author_name)
                    if git_author_email:
                        _add("--git-author-email", git_author_email)

            _add("--nm-policy", nm_policy)
            _add("--trash-policy", trash_policy)

        if backup_existing:
            _add("--backup-existing")
        if archive_update:
            _add("--archive")
        else:
            _add("--no-archive")
        if archive_rootfs:
            _add("--archive-rootfs")

        if commit_msg:
            _add("-m", commit_msg)

        if dry_run:
            _add("--dry-run")

        job_commit_display = commit_msg or (f"Git 离线还原 ({git_ref or 'HEAD'})" if mode == "from-git" else "")
        cmd_display = " ".join(shlex.quote(x) for x in display_argv)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        job_id = f"{stamp}_{uuid.uuid4().hex[:6]}"
        log_path = self.logs_dir / f"{job_id}.log"

        job = Job(
            job_id=job_id,
            profile_id=profile_id,
            profile_name=prof["PROFILE_NAME"],
            mode=mode,
            dry_run=dry_run,
            operator=user["username"],
            operator_display=user.get("display_name") or user["username"],
            git_author=git_author_display,
            board_host=board_host,
            commit_msg=job_commit_display,
            cmd_display=cmd_display,
            log_path=log_path,
            profile_visibility=prof.get("visibility", "public"),
            profile_owner=prof.get("owner", ""),
        )

        with self._lock:
            self._jobs[job_id] = job
            self._history_order.append(job_id)
        self._persist_job(job)

        env = dict(os.environ)
        env["ROOTFS_KIT_WEB_EVENTS"] = "1"
        env["TERM"] = "xterm-256color"
        env["GIT_PAGER"] = "cat"
        env["PAGER"] = "cat"
        env["ROOTFS_KIT_OPERATOR"] = str(user.get("username") or "")
        env["ROOTFS_KIT_DEFAULT_RELEASE_OUT_DIR"] = self.inspector.get_default_release_out_dir()
        if prof.get("SDK_USER"):
            env["ROOTFS_KIT_DEFAULT_SDK_USER"] = str(prof["SDK_USER"])
        if askpass_path:
            env["ROOTFS_KIT_GIT_ASKPASS"] = str(askpass_path)
        rewrite_spec = format_git_url_rewrites_env(self.inspector.get_git_url_rewrites())
        if rewrite_spec:
            env[GIT_URL_REWRITES_ENV] = rewrite_spec

        t = threading.Thread(
            target=self._run_job_thread,
            args=(job, argv, env, secret_dir),
            daemon=True,
        )
        t.start()
        return job

    def create_and_start_init_base_job(self, params: Dict[str, Any], user: Dict[str, Any]) -> Job:
        profile_id = str(params.get("profile_id") or "").strip()
        if not profile_id:
            raise ValueError("必须指定 profile_id")
        prof = self.inspector.get_profile(profile_id, user=user)
        if not can_operate_repo(prof, user):
            raise PermissionError("无权为该 Profile 关联的数据仓建立分支底座")

        repo_dir = prof.get("ROOTFS_REPO", "")
        if not repo_dir or not os.path.isdir(repo_dir):
            raise FileNotFoundError("该 Profile 未配置有效的 ROOTFS_REPO 目录")

        branch = str(params.get("branch") or "").strip()
        source_mode = str(params.get("source_mode") or "").strip()
        local_file = str(params.get("local_file") or "").strip()
        if not source_mode:
            source_mode = "local" if local_file else "commit"
        commit_sha = str(params.get("commit_sha") or "").strip()
        source_file = str(params.get("source_file") or "").strip()
        base_label = str(params.get("base_label") or "").strip()
        fs_label = str(params.get("fs_label") or "rootfs").strip() or "rootfs"
        extra_space_mb = str(params.get("extra_space_mb") or "256").strip() or "256"
        remove_old_archive = bool(params.get("remove_old_archive", True))
        compress_zst = bool(params.get("compress_zst", True))
        commit_msg = str(params.get("commit_msg") or "").strip()
        auto_push = bool(params.get("auto_push", False))
        dry_run = bool(params.get("dry_run", False))

        if not branch or not re.match(r"^[A-Za-z0-9._/-]+$", branch) or ".." in branch or branch.startswith("/") or branch.endswith("/") or branch.startswith("-"):
            raise ValueError("非法的分支名")
        if source_mode == "local":
            if not local_file or not os.path.isabs(local_file) or any(c in local_file for c in ("\n", "\r", "\x00")):
                raise ValueError("本地底座文件路径必须为合法的绝对路径")
            if not os.path.isfile(local_file):
                raise FileNotFoundError(f"本地底座文件不存在: {local_file}")
            if not local_file.lower().endswith((".7z", ".img", ".ext4", ".img.zst", ".ext4.zst")):
                raise ValueError("本地底座文件仅支持 .img / .ext4 / .7z / .img.zst / .ext4.zst 格式")
            remove_old_archive = False
        elif source_mode == "commit":
            if not commit_sha or not re.match(r"^[0-9a-fA-F]{7,40}$", commit_sha):
                raise ValueError("非法的提交 SHA")
            if not source_file or source_file.startswith("/") or ".." in source_file or any(c in source_file for c in ("\n", "\r", "\x00")):
                raise ValueError("非法的源镜像/归档路径")
        else:
            raise ValueError("source_mode 必须为 commit 或 local")
        if not extra_space_mb.isdigit():
            raise ValueError("EXTRA_SPACE_MB 必须为非负整数")
        if any(c in fs_label for c in ("\n", "\r", "`", "$", '"')):
            raise ValueError("卷标 (FS_LABEL) 含非法字符")
        if any(c in base_label for c in ("\n", "\r", "`", "$")):
            raise ValueError("底座说明标签含非法字符")

        if not commit_msg:
            if source_mode == "local":
                commit_msg = f"chore(base): 导入本地镜像 {os.path.basename(local_file)} 建立分支底座"
            else:
                commit_msg = f"chore(base): 基于 {commit_sha[:7]} ({os.path.basename(source_file)}) 建立分支底座"

        git_author_name = str(params.get("git_author_name") or user.get("git_name") or "").strip()
        git_author_email = str(params.get("git_author_email") or user.get("git_email") or "").strip()
        if not git_author_name or not git_author_email:
            raise ValueError("当前登录账号未设置完整的 Git 姓名与邮箱，请先在“个人偏好设置”中完善 Git 身份。")
        git_author_display = f"{git_author_name} <{git_author_email}>"

        if not dry_run:
            lk = probe_resource_lock("repo", repo_dir)
            if lk:
                raise RuntimeError(
                    f"根文件系统仓库 ({repo_dir}) 正被并发任务占用 (用户={lk.get('USER', '?')}, 阶段={lk.get('STAGE', '?')}, PID={lk.get('PID', '?')})，禁止并发读写同一仓库！"
                )

        git_user = str(params.get("git_user") or (user.get("preferences") or {}).get("git_push_user") or "").strip()
        git_password = str(params.get("git_password") or "")

        secret_dir = Path(tempfile.mkdtemp(prefix="rk_web_sec_", dir="/tmp"))
        os.chmod(str(secret_dir), 0o700)
        askpass_path: Optional[Path] = None
        try:
            if git_password:
                askpass_path = write_git_askpass_script(secret_dir, prof["SDK_USER"], git_user, git_password)
        except Exception:
            shutil.rmtree(str(secret_dir), ignore_errors=True)
            raise

        script_path = str(self.tool_dir / "scripts" / "init_base.sh")
        argv: List[str] = [
            "bash",
            script_path,
            "-p",
            prof["file_path"],
            "--branch",
            branch,
        ]
        display_argv: List[str] = [
            "./scripts/init_base.sh",
            "-p",
            f"profiles/{prof['file_name']}",
            "--branch",
            branch,
        ]
        if prof.get("SDK_USER"):
            argv.extend(["--sdk-user", str(prof["SDK_USER"])])
        if source_mode == "local":
            argv.extend(["--local-file", local_file])
            display_argv.extend(["--local-file", local_file])
        else:
            argv.extend(["--commit", commit_sha, "--source-file", source_file])
            display_argv.extend(["--commit", commit_sha[:12], "--source-file", source_file])
        argv.extend([
            "--fs-label",
            fs_label,
            "--extra-space-mb",
            extra_space_mb,
            "--git-author-name",
            git_author_name,
            "--git-author-email",
            git_author_email,
            "-m",
            commit_msg,
        ])
        display_argv.extend(["-m", commit_msg])
        if base_label:
            argv.extend(["--base-label", base_label])
        if source_mode == "commit":
            if remove_old_archive:
                argv.append("--remove-old-archive")
                display_argv.append("--remove-old-archive")
            else:
                argv.append("--keep-old-archive")
                display_argv.append("--keep-old-archive")
        if compress_zst:
            argv.append("--compress-zst")
            display_argv.append("--compress-zst")
        else:
            argv.append("--no-compress-zst")
            display_argv.append("--no-compress-zst")
        if auto_push:
            argv.append("--auto-push")
            display_argv.append("--auto-push")
        if dry_run:
            argv.append("--dry-run")
            display_argv.append("--dry-run")

        cmd_display = " ".join(shlex.quote(x) for x in display_argv)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        job_id = f"{stamp}_{uuid.uuid4().hex[:6]}"
        log_path = self.logs_dir / f"{job_id}.log"

        job = Job(
            job_id=job_id,
            profile_id=profile_id,
            profile_name=prof["PROFILE_NAME"],
            mode="init-base",
            dry_run=dry_run,
            operator=user["username"],
            operator_display=user.get("display_name") or user["username"],
            git_author=git_author_display,
            board_host=f"{branch} @ {'local' if source_mode == 'local' else commit_sha[:7]}",
            commit_msg=commit_msg,
            cmd_display=cmd_display,
            log_path=log_path,
            profile_visibility=prof.get("visibility", "public"),
            profile_owner=prof.get("owner", ""),
        )
        job.stage = "base_init_check"
        job.stages_history = [{"stage": "base_init_check", "label": STAGE_LABELS["base_init_check"], "ts": now_iso()}]

        with self._lock:
            self._jobs[job_id] = job
            self._history_order.append(job_id)
        self._persist_job(job)

        env = dict(os.environ)
        env["ROOTFS_KIT_WEB_EVENTS"] = "1"
        env["TERM"] = "xterm-256color"
        env["GIT_PAGER"] = "cat"
        env["PAGER"] = "cat"
        env["ROOTFS_KIT_OPERATOR"] = str(user.get("username") or "")
        env["ROOTFS_KIT_DEFAULT_RELEASE_OUT_DIR"] = self.inspector.get_default_release_out_dir()
        if prof.get("SDK_USER"):
            env["ROOTFS_KIT_DEFAULT_SDK_USER"] = str(prof["SDK_USER"])
        if askpass_path:
            env["ROOTFS_KIT_GIT_ASKPASS"] = str(askpass_path)
        rewrite_spec = format_git_url_rewrites_env(self.inspector.get_git_url_rewrites())
        if rewrite_spec:
            env[GIT_URL_REWRITES_ENV] = rewrite_spec

        t = threading.Thread(
            target=self._run_job_thread,
            args=(job, argv, env, secret_dir),
            daemon=True,
        )
        t.start()
        return job

    def _run_job_thread(self, job: Job, argv: List[str], env: Dict[str, str], secret_dir: Path) -> None:
        master_fd, slave_fd = pty.openpty()
        rc = -1
        try:
            with open(job.log_path, "w", encoding="utf-8", errors="replace") as log_fh:
                header = (
                    f"\x1b[36m[Web 任务 #{job.id}]\x1b[0m 操作人: {job.operator_display} ({job.operator})\n"
                    f"\x1b[36m[执行命令]\x1b[0m {job.cmd_display}\n"
                    f"------------------------------------------------------------\n"
                )
                job.append_log(header, log_fh)

                proc = subprocess.Popen(
                    argv,
                    cwd=str(self.tool_dir),
                    env=env,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    preexec_fn=os.setsid,
                    close_fds=True,
                )
                os.close(slave_fd)
                slave_fd = -1

                with job._lock:
                    job._master_fd = master_fd
                    job._proc = proc
                    try:
                        job._pgid = os.getpgid(proc.pid)
                    except Exception:
                        job._pgid = None

                pending_buf = ""

                def _emit_clean_text(text_chunk: str) -> None:
                    nonlocal pending_buf
                    pending_buf += text_chunk
                    while True:
                        idx = pending_buf.find(EVENT_MARKER)
                        if idx == -1:
                            # Keep trailing partial prefix if buffer ends with start of EVENT_MARKER
                            keep = 0
                            max_k = min(len(EVENT_MARKER) - 1, len(pending_buf))
                            for k in range(max_k, 0, -1):
                                if EVENT_MARKER.startswith(pending_buf[-k:]):
                                    keep = k
                                    break
                            emit_now = pending_buf[: len(pending_buf) - keep]
                            pending_buf = pending_buf[len(pending_buf) - keep :]
                            if emit_now:
                                job.append_log(emit_now, log_fh)
                            break

                        # Flush text before EVENT_MARKER
                        if idx > 0:
                            job.append_log(pending_buf[:idx], log_fh)
                            pending_buf = pending_buf[idx:]

                        nl = pending_buf.find("\n")
                        if nl == -1:
                            # Wait for full event line
                            break
                        line = pending_buf[:nl].rstrip("\r")
                        pending_buf = pending_buf[nl + 1 :]
                        json_str = line[len(EVENT_MARKER) :].strip()
                        try:
                            payload = json.loads(json_str)
                            if isinstance(payload, dict):
                                job.handle_structured_event(payload)
                        except Exception:
                            # Malformed event, ignore silently
                            pass

                while True:
                    rlist, _, _ = select.select([master_fd], [], [], 0.25)
                    if master_fd in rlist:
                        try:
                            chunk = os.read(master_fd, 4096)
                        except OSError as exc:
                            if exc.errno == errno.EIO:
                                break
                            raise
                        if not chunk:
                            break
                        _emit_clean_text(chunk.decode("utf-8", errors="replace"))
                    else:
                        if proc.poll() is not None:
                            # Drain any remaining buffered data
                            while True:
                                r2, _, _ = select.select([master_fd], [], [], 0.05)
                                if master_fd not in r2:
                                    break
                                try:
                                    c2 = os.read(master_fd, 4096)
                                except OSError:
                                    break
                                if not c2:
                                    break
                                _emit_clean_text(c2.decode("utf-8", errors="replace"))
                            break

                if pending_buf:
                    job.append_log(pending_buf, log_fh)
                    pending_buf = ""

                rc = proc.wait()
                footer = f"\n------------------------------------------------------------\n"
                if job.cancel_requested:
                    footer += f"\x1b[33m[Web 任务已中止]\x1b[0m 退出码: {rc}\n"
                elif rc == 0:
                    footer += f"\x1b[32m[Web 任务完成]\x1b[0m 退出码: 0\n"
                else:
                    footer += f"\x1b[31m[Web 任务失败]\x1b[0m 退出码: {rc}\n"
                job.append_log(footer, log_fh)
        except Exception as exc:
            try:
                with open(job.log_path, "a", encoding="utf-8") as efh:
                    job.append_log(f"\n\x1b[31m[Web 调度器异常]\x1b[0m {exc}\n", efh)
            except Exception:
                pass
            rc = 1
        finally:
            if slave_fd >= 0:
                try:
                    os.close(slave_fd)
                except Exception:
                    pass
            try:
                os.close(master_fd)
            except Exception:
                pass
            shutil.rmtree(str(secret_dir), ignore_errors=True)
            chown_to_invoker(job.log_path)
            job.finish(rc)
            self._persist_job(job)

    def start_smb_publish_job(
        self,
        params: Dict[str, Any],
        user: Dict[str, Any],
        smb_username: str,
        smb_password: str,
        default_server: str = "",
    ) -> Job:
        if not smb_client.smbclient_available():
            raise RuntimeError("宿主机未安装 smbclient 工具，无法发布到公用服务器")

        profile_safe = str(params.get("profile") or "").strip()
        release = str(params.get("release") or "").strip()
        archive_operator = str(params.get("operator") or "").strip()
        source_file = str(params.get("source_file") or "").strip()
        target_unc_raw = str(params.get("target_unc") or "").strip()
        remote_image_name = str(params.get("remote_image_name") or "").strip()
        changelog_filename = str(params.get("changelog_filename") or "更新日志.txt").strip() or "更新日志.txt"
        kernel_notes = str(params.get("kernel_notes") or "")
        rootfs_notes = str(params.get("rootfs_notes") or "")
        rootfs_title = str(params.get("rootfs_title") or "").replace("\r", "").replace("\n", "").strip()[:32] or "Rootfs 修改"
        include_changelog = bool(params.get("include_changelog", True))
        include_md5 = bool(params.get("include_md5", True))
        extra_files_req = params.get("extra_files") if isinstance(params.get("extra_files"), list) else []
        overwrite = bool(params.get("overwrite", False))

        if not profile_safe or not release or not source_file:
            raise ValueError("缺少归档来源信息（profile / release / source_file）")
        if not target_unc_raw:
            raise ValueError("请指定公用服务器目标发布目录")
        if not remote_image_name:
            raise ValueError("请填写发布后的镜像文件名")
        if not smb_username:
            raise ValueError("未配置个人 SMB 账号，请先填写您的公用服务器账号与密码")

        parsed = smb_client.parse_unc_path(target_unc_raw, default_server=default_server)
        if not parsed["server"] or not parsed["share"]:
            raise ValueError("目标路径必须包含服务器地址与共享名称（例如 \\\\192.168.x.x\\共享名\\目录）")

        remote_image_name = smb_client._validate_segment(remote_image_name)
        changelog_filename = smb_client._validate_segment(changelog_filename)

        # Resolve and verify local archive permissions & file existence
        primary_path = self.inspector.resolve_archive_file(
            profile_safe, release, source_file, user=user, operator=archive_operator
        )
        extra_resolved: List[Tuple[Path, str]] = []
        for ef in extra_files_req:
            ef_name = str(ef or "").strip()
            if not ef_name or ef_name == source_file:
                continue
            ep = self.inspector.resolve_archive_file(
                profile_safe, release, ef_name, user=user, operator=archive_operator
            )
            extra_resolved.append((ep, smb_client._validate_segment(ef_name)))

        if include_changelog and not (kernel_notes.strip() or rootfs_notes.strip() or include_md5):
            include_changelog = False

        # Find profile display info
        prof_name = profile_safe
        prof_vis = "public"
        prof_owner = ""
        for p in self.inspector.list_profiles(user=user):
            if p.get("profile_safe") == profile_safe or p.get("id") == profile_safe:
                prof_name = p.get("PROFILE_NAME") or profile_safe
                prof_vis = p.get("visibility", "public")
                prof_owner = p.get("owner", "")
                break

        stamp = time.strftime("%Y%m%d_%H%M%S")
        job_id = f"{stamp}_{uuid.uuid4().hex[:6]}"
        log_path = self.logs_dir / f"{job_id}.log"
        target_unc = parsed["unc_path"]
        cmd_display = (
            f"smb-publish {profile_safe}/{release}/{source_file} -> "
            f"{target_unc}\\{remote_image_name} (SMB 用户: {smb_username})"
        )
        summary_msg = f"发布至 {target_unc}\\{remote_image_name}"

        job = Job(
            job_id=job_id,
            profile_id=profile_safe,
            profile_name=prof_name,
            mode="publish-smb",
            dry_run=False,
            operator=user["username"],
            operator_display=user.get("display_name") or user["username"],
            git_author="",
            board_host=target_unc,
            commit_msg=summary_msg,
            cmd_display=cmd_display,
            log_path=log_path,
            profile_visibility=prof_vis,
            profile_owner=prof_owner,
        )
        job.stage = "smb_check"
        job.stages_history = [{"stage": "smb_check", "label": STAGE_LABELS["smb_check"], "ts": now_iso()}]

        with self._lock:
            self._jobs[job_id] = job
            self._history_order.append(job_id)
        self._persist_job(job)

        ctx_cfg = {
            "server": parsed["server"],
            "share": parsed["share"],
            "rel_parts": parsed["rel_parts"],
            "target_unc": target_unc,
            "primary_path": primary_path,
            "remote_image_name": remote_image_name,
            "extra_resolved": extra_resolved,
            "include_changelog": include_changelog,
            "include_md5": include_md5,
            "changelog_filename": changelog_filename,
            "kernel_notes": kernel_notes,
            "rootfs_notes": rootfs_notes,
            "rootfs_title": rootfs_title,
            "archive_profile_safe": profile_safe,
            "archive_release": release,
            "archive_source_file": source_file,
            "archive_operator": archive_operator,
            "archive_user": user,
            "overwrite": overwrite,
            "smb_username": smb_username,
            "smb_password": smb_password,
        }
        t = threading.Thread(
            target=self._run_smb_publish_thread,
            args=(job, ctx_cfg),
            daemon=True,
        )
        t.start()
        return job

    def _run_smb_publish_thread(self, job: Job, cfg: Dict[str, Any]) -> None:
        rc = 1
        tmp_dir: Optional[Path] = None
        try:
            with open(job.log_path, "w", encoding="utf-8", errors="replace") as log_fh:
                def emit(msg: str) -> None:
                    job.append_log(msg, log_fh)

                def set_stage(st: str) -> None:
                    job.handle_structured_event({"type": "stage", "stage": st})

                server = cfg["server"]
                share = cfg["share"]
                rel_parts = cfg["rel_parts"]
                target_unc = cfg["target_unc"]
                smb_user = cfg["smb_username"]
                smb_pass = cfg["smb_password"]
                primary_path: Path = cfg["primary_path"]
                remote_image_name: str = cfg["remote_image_name"]
                extra_resolved: List[Tuple[Path, str]] = cfg["extra_resolved"]
                include_changelog: bool = cfg["include_changelog"]
                include_md5: bool = bool(cfg.get("include_md5", True))
                changelog_filename: str = cfg["changelog_filename"]
                kernel_notes: str = cfg.get("kernel_notes", "")
                rootfs_notes: str = cfg.get("rootfs_notes", "")
                overwrite: bool = cfg["overwrite"]

                emit(
                    f"\x1b[36m[Web 发布任务 #{job.id}]\x1b[0m 操作人: {job.operator_display} ({job.operator})\n"
                    f"\x1b[36m[目标路径]\x1b[0m {target_unc}\n"
                    f"\x1b[36m[SMB 账号]\x1b[0m {smb_user} (个人加密凭据)\n"
                    f"------------------------------------------------------------\n"
                )

                # 1. Check remote directory & overwrite conflicts
                set_stage("smb_check")
                emit("==> [1/5] 校验公用服务器连通性、权限与目标目录状态...\n")
                dinfo = smb_client.list_dir(server, share, rel_parts, smb_user, smb_pass)
                if dinfo.get("exists"):
                    existing_names = {f["name"] for f in dinfo.get("files", [])}
                    planned = [remote_image_name] + [rn for _, rn in extra_resolved]
                    if include_changelog:
                        planned.append(changelog_filename)
                    conflicts = [nm for nm in planned if nm in existing_names]
                    if conflicts and not overwrite:
                        raise RuntimeError(
                            f"目标目录已存在同名文件 ({', '.join(conflicts)})，且未勾选「覆盖同名文件」，已取消发布以防误覆盖！"
                        )
                    if conflicts:
                        emit(f"  ⚠ 目标目录已存在同名文件: {', '.join(conflicts)}（已确认覆盖）\n")
                    else:
                        emit(f"  ✓ 目标目录已存在，无同名文件冲突\n")
                else:
                    emit("  ℹ 目标目录尚不存在，将在下一步自动逐级创建\n")

                # Check remote disk free space if reported
                free_b = int(dinfo.get("free_bytes") or 0)
                need_b = primary_path.stat().st_size + sum(p.stat().st_size for p, _ in extra_resolved)
                if free_b > 0 and free_b < need_b + 64 * 1024 * 1024:
                    raise RuntimeError(
                        f"公用服务器剩余空间不足：需 {need_b / (1024**3):.2f} GB，当前仅剩 {free_b / (1024**3):.2f} GB"
                    )
                if free_b > 0:
                    emit(f"  ✓ 公用服务器剩余空间充足: {free_b / (1024**3):.1f} GB（本次预计上传 {need_b / (1024**3):.2f} GB）\n")

                if job.cancel_requested:
                    raise RuntimeError("用户已中止任务")

                # 2. Ensure target directory exists
                set_stage("smb_mkdir")
                if not dinfo.get("exists"):
                    emit(f"\n==> [2/5] 创建目标目录: {target_unc} ...\n")
                    smb_client.mkdir_p(server, share, rel_parts, smb_user, smb_pass)
                    emit("  ✓ 目标目录创建成功\n")
                else:
                    emit("\n==> [2/5] 目标目录已就绪，跳过创建。\n")

                # 3. Upload primary image file
                set_stage("smb_upload_img")
                img_mb = primary_path.stat().st_size / (1024 ** 2)
                emit(f"\n==> [3/5] 上传系统镜像: {primary_path.name} -> {remote_image_name} ({img_mb:.1f} MB)...\n")
                uploaded_files: List[Dict[str, Any]] = []
                res_img = smb_client.upload_file_with_progress(
                    server=server,
                    share=share,
                    rel_parts=rel_parts,
                    local_file=primary_path,
                    remote_name=remote_image_name,
                    username=smb_user,
                    password=smb_pass,
                    on_log=emit,
                    cancel_check=lambda: job.cancel_requested,
                )
                uploaded_files.append(res_img)
                emit(
                    f"  \x1b[32m✓ 镜像上传并校验完成:\x1b[0m {remote_image_name} "
                    f"({res_img['size_bytes']} bytes, 耗时 {res_img['elapsed_sec']}s, 平均 {res_img['speed_mb_s']} MB/s)\n"
                )

                for ep, rn in extra_resolved:
                    if job.cancel_requested:
                        raise RuntimeError("用户已中止任务")
                    emit(f"  正在上传附加文件: {ep.name} -> {rn} ({ep.stat().st_size / (1024**2):.2f} MB)...\n")
                    res_ex = smb_client.upload_file_with_progress(
                        server=server,
                        share=share,
                        rel_parts=rel_parts,
                        local_file=ep,
                        remote_name=rn,
                        username=smb_user,
                        password=smb_pass,
                        on_log=emit,
                        cancel_check=lambda: job.cancel_requested,
                    )
                    uploaded_files.append(res_ex)
                    emit(f"  ✓ 附加文件完成: {rn} ({res_ex['size_bytes']} bytes)\n")

                # 4. Generate & upload changelog (with optional MD5 checksum)
                set_stage("smb_upload_log")
                actual_cl_name = ""
                if include_changelog:
                    img_md5 = ""
                    if include_md5:
                        emit(f"\n==> [4/5] 读取/计算镜像 MD5 并生成发布日志: {changelog_filename} ...\n")
                        img_md5, cached_md5 = self.inspector.get_or_compute_archive_md5(
                            cfg["archive_profile_safe"],
                            cfg["archive_release"],
                            cfg["archive_source_file"],
                            user=cfg["archive_user"],
                            operator=cfg["archive_operator"],
                            persist=True,
                        )
                        emit(f"  ✓ 镜像 MD5 ({'读取缓存 MD5SUMS' if cached_md5 else '实时计算并写入 MD5SUMS'}): {img_md5}\n")
                    else:
                        emit(f"\n==> [4/5] 生成并上传发布日志: {changelog_filename} ...\n")
                    changelog_text = smb_client.format_changelog_text(
                        kernel_notes,
                        rootfs_notes,
                        image_filename=remote_image_name,
                        image_md5=img_md5,
                        rootfs_title=cfg.get("rootfs_title") or "Rootfs 修改",
                    )
                    if changelog_text.strip():
                        tmp_dir = Path(tempfile.mkdtemp(prefix="rk_smb_log_", dir="/tmp"))
                        cl_file = tmp_dir / changelog_filename
                        cl_file.write_bytes(changelog_text.encode("utf-8"))
                        res_cl = smb_client.upload_file_with_progress(
                            server=server,
                            share=share,
                            rel_parts=rel_parts,
                            local_file=cl_file,
                            remote_name=changelog_filename,
                            username=smb_user,
                            password=smb_pass,
                            on_log=emit,
                            cancel_check=lambda: job.cancel_requested,
                        )
                        uploaded_files.append(res_cl)
                        actual_cl_name = changelog_filename
                        emit(f"  \x1b[32m✓ 更新日志已上传:\x1b[0m {changelog_filename} ({res_cl['size_bytes']} bytes)\n")
                    else:
                        emit("  ℹ 发布日志内容为空，跳过上传。\n")
                else:
                    emit("\n==> [4/5] 未启用发布日志上传，跳过此步骤。\n")

                # 5. Final listing verification
                set_stage("smb_verify")
                emit("\n==> [5/5] 远端目标目录最终核验...\n")
                final_dir = smb_client.list_dir(server, share, rel_parts, smb_user, smb_pass)
                for f in final_dir.get("files", []):
                    emit(f"  • {f['name']}  ({f['size_bytes']} bytes, {f['mtime']})\n")

                job.handle_structured_event({
                    "type": "smb_publish_result",
                    "target_unc": target_unc,
                    "image_filename": remote_image_name,
                    "changelog_filename": actual_cl_name,
                    "uploaded_files": uploaded_files,
                })
                emit(
                    f"\n------------------------------------------------------------\n"
                    f"\x1b[32m✓ 发布到公用服务器全部完成！\x1b[0m\n"
                    f"  Windows 路径: {target_unc}\n"
                    f"  镜像文件    : {remote_image_name}\n"
                    + (f"  更新日志    : {actual_cl_name}\n" if actual_cl_name else "")
                )
                rc = 0
        except Exception as exc:
            try:
                with open(job.log_path, "a", encoding="utf-8", errors="replace") as efh:
                    job.append_log(f"\n\x1b[31m[公用服务器发布失败]\x1b[0m {exc}\n", efh)
            except Exception:
                pass
            rc = 1
        finally:
            if tmp_dir:
                shutil.rmtree(str(tmp_dir), ignore_errors=True)
            chown_to_invoker(job.log_path)
            job.finish(rc)
            self._persist_job(job)
