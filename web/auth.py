#!/usr/bin/env python3
"""Multi-user PBKDF2 authentication, session store, and audit logging for rootfs-kit Web UI."""

import base64
import hashlib
import hmac
import json
import os
import pwd
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PBKDF2_ITERATIONS = 200000
SESSION_TTL_SECONDS = 24 * 3600

DEFAULT_PREFERENCES: Dict[str, Any] = {
    "default_board": "",
    "default_profile": "",
    "git_push_user": "",
    "smb_server": "",
    "smb_user": "",
    "smb_last_path": "",
    "build_uboot": True,
    "build_kernel": True,
    "sync_ko": True,
    "build_firmware": True,
    "build_updateimg": True,
    "backup_existing": False,
    "archive_update": True,
    "archive_rootfs": False,
    "nm_policy": "ask",
    "trash_policy": "ask",
    "hide_onboarding_tour": False,
    "dismissed_cred_setup": False,
    "notify_sound": True,
    "notify_desktop": True,
}


def normalize_preferences(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = dict(DEFAULT_PREFERENCES)
    if not isinstance(raw, dict):
        return out
    for k in ("default_board", "default_profile", "git_push_user", "smb_server", "smb_user", "smb_last_path"):
        if k in raw and raw[k] is not None:
            out[k] = str(raw[k]).strip()
    for k in (
        "build_uboot",
        "build_kernel",
        "sync_ko",
        "build_firmware",
        "build_updateimg",
        "backup_existing",
        "archive_update",
        "archive_rootfs",
        "hide_onboarding_tour",
        "dismissed_cred_setup",
        "notify_sound",
        "notify_desktop",
    ):
        if k in raw:
            out[k] = bool(raw[k])
    for k in ("nm_policy", "trash_policy"):
        val = str(raw.get(k, out[k])).strip()
        if val in ("ask", "keep", "clean"):
            out[k] = val
    return out


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def chown_to_invoker(path: Path) -> None:
    """When running under sudo, keep local data files owned by SUDO_USER instead of root."""
    if os.geteuid() != 0:
        return
    sudo_user = os.environ.get("SUDO_USER", "").strip()
    if not sudo_user or sudo_user == "root":
        return
    try:
        pw = pwd.getpwnam(sudo_user)
        os.chown(str(path), pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def hash_password(password: str, salt_hex: Optional[str] = None, iterations: int = PBKDF2_ITERATIONS) -> Tuple[str, str, int]:
    if not salt_hex:
        salt_hex = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt_hex),
        iterations,
    )
    return salt_hex, dk.hex(), iterations


def verify_password(password: str, salt_hex: str, expected_hex: str, iterations: int = PBKDF2_ITERATIONS) -> bool:
    try:
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )
        return hmac.compare_digest(dk.hex(), expected_hex)
    except Exception:
        return False


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_local_secret(key: bytes, plaintext: str) -> str:
    if not plaintext:
        return ""
    raw = plaintext.encode("utf-8")
    nonce = secrets.token_bytes(16)
    ks = _keystream(key, nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, ks))
    mac = hmac.new(key, b"rk-cred-v1:" + nonce + ct, hashlib.sha256).digest()[:16]
    return "v1:" + base64.urlsafe_b64encode(nonce + mac + ct).decode("ascii")


def decrypt_local_secret(key: bytes, token: str) -> str:
    if not token or not isinstance(token, str) or not token.startswith("v1:"):
        return ""
    try:
        blob = base64.urlsafe_b64decode(token[3:].encode("ascii"))
        if len(blob) < 32:
            return ""
        nonce = blob[:16]
        mac = blob[16:32]
        ct = blob[32:]
        expected = hmac.new(key, b"rk-cred-v1:" + nonce + ct, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(mac, expected):
            return ""
        ks = _keystream(key, nonce, len(ct))
        return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8")
    except Exception:
        return ""


def sanitize_user_public(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "username": rec.get("username", ""),
        "display_name": rec.get("display_name") or rec.get("username", ""),
        "role": rec.get("role", "operator"),
        "git_name": rec.get("git_name", ""),
        "git_email": rec.get("git_email", ""),
        "has_git_http_password": bool(rec.get("git_http_password_enc")),
        "has_smb_password": bool(rec.get("smb_password_enc")),
        "must_change_password": bool(rec.get("must_change_password", False)),
        "preferences": normalize_preferences(rec.get("preferences")),
        "created_at": rec.get("created_at", ""),
        "updated_at": rec.get("updated_at", ""),
    }


class AuditLogger:
    def __init__(self, audit_file: Path) -> None:
        self.audit_file = audit_file
        self._lock = threading.Lock()
        self.audit_file.parent.mkdir(parents=True, exist_ok=True)
        chown_to_invoker(self.audit_file.parent)

    def log(
        self,
        username: str,
        role: str,
        ip: str,
        action: str,
        detail: Optional[Dict[str, Any]] = None,
        ok: bool = True,
    ) -> None:
        entry = {
            "ts": now_iso(),
            "username": username,
            "role": role,
            "ip": ip,
            "action": action,
            "ok": bool(ok),
            "detail": detail or {},
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._lock:
            self.audit_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.audit_file, "a", encoding="utf-8") as fh:
                fh.write(line)
            try:
                os.chmod(str(self.audit_file), 0o640)
            except Exception:
                pass
            chown_to_invoker(self.audit_file)

    def list_recent(self, limit: int = 100, username_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.audit_file.is_file():
            return []
        items: List[Dict[str, Any]] = []
        with self._lock:
            try:
                with open(self.audit_file, "r", encoding="utf-8") as fh:
                    lines = fh.readlines()
            except Exception:
                return []
        for raw in reversed(lines):
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            if username_filter and rec.get("username") != username_filter:
                continue
            items.append(rec)
            if len(items) >= limit:
                break
        return items


class AuthManager:
    def __init__(self, users_file: Path, sessions_file: Optional[Path] = None) -> None:
        self.users_file = users_file
        self.sessions_file = sessions_file
        key_dir = sessions_file.parent if sessions_file else users_file.parent
        self.cred_key_file = key_dir / ".cred_key.local"
        self._lock = threading.Lock()
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._users: Dict[str, Dict[str, Any]] = {}
        self._cred_key = self._load_or_create_cred_key()
        self.reload()
        self._load_sessions()

    def _load_or_create_cred_key(self) -> bytes:
        try:
            if self.cred_key_file.is_file():
                raw = bytes.fromhex(self.cred_key_file.read_text(encoding="utf-8").strip())
                if len(raw) == 32:
                    return raw
        except Exception:
            pass
        key = secrets.token_bytes(32)
        try:
            self.cred_key_file.parent.mkdir(parents=True, exist_ok=True)
            chown_to_invoker(self.cred_key_file.parent)
            tmp = self.cred_key_file.with_suffix(".tmp")
            tmp.write_text(key.hex() + "\n", encoding="utf-8")
            os.chmod(str(tmp), 0o600)
            os.replace(str(tmp), str(self.cred_key_file))
            os.chmod(str(self.cred_key_file), 0o600)
            chown_to_invoker(self.cred_key_file)
        except Exception:
            pass
        return key

    def get_git_http_credentials(self, username: str) -> Tuple[str, str]:
        """Backend-only lookup for saved per-user Git HTTP (e.g. GitBlit) credentials."""
        with self._lock:
            rec = self._users.get((username or "").strip())
            if not rec:
                return "", ""
            prefs = normalize_preferences(rec.get("preferences"))
            git_user = str(prefs.get("git_push_user") or "").strip()
            enc = str(rec.get("git_http_password_enc") or "")
            git_pass = decrypt_local_secret(self._cred_key, enc) if enc else ""
            return git_user, git_pass

    def get_smb_credentials(self, username: str) -> Tuple[str, str, str]:
        """Backend-only lookup for strictly per-user SMB share credentials."""
        with self._lock:
            rec = self._users.get((username or "").strip())
            if not rec:
                return "", "", ""
            prefs = normalize_preferences(rec.get("preferences"))
            srv = str(prefs.get("smb_server") or "").strip()
            smb_user = str(prefs.get("smb_user") or "").strip()
            enc = str(rec.get("smb_password_enc") or "")
            smb_pass = decrypt_local_secret(self._cred_key, enc) if enc else ""
            return srv, smb_user, smb_pass

    def save_smb_state(
        self,
        username: str,
        smb_server: Optional[str] = None,
        smb_user: Optional[str] = None,
        smb_password: Optional[str] = None,
        clear_smb_password: bool = False,
        smb_last_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist strictly per-user SMB credentials and/or last target path."""
        with self._lock:
            rec = self._users.get((username or "").strip())
            if not rec:
                raise KeyError("用户不存在")
            rec = dict(rec)
            prefs = dict(normalize_preferences(rec.get("preferences")))
            if smb_server is not None:
                prefs["smb_server"] = str(smb_server).strip().lstrip("\\/")
            if smb_user is not None:
                prefs["smb_user"] = str(smb_user).strip()
            if smb_last_path is not None:
                prefs["smb_last_path"] = str(smb_last_path).strip()
            rec["preferences"] = normalize_preferences(prefs)
            if clear_smb_password:
                rec.pop("smb_password_enc", None)
            elif smb_password:
                rec["smb_password_enc"] = encrypt_local_secret(self._cred_key, str(smb_password))
            rec["updated_at"] = now_iso()
            self._users[rec["username"]] = rec
            self._save_locked()
            return sanitize_user_public(rec)

    def _load_sessions(self) -> None:
        if not self.sessions_file or not self.sessions_file.is_file():
            return
        now = time.time()
        with self._lock:
            try:
                data = json.loads(self.sessions_file.read_text(encoding="utf-8"))
                raw_sess = data.get("sessions", {}) if isinstance(data, dict) else {}
                loaded: Dict[str, Dict[str, Any]] = {}
                for tok, s in raw_sess.items():
                    if not isinstance(s, dict):
                        continue
                    if now - float(s.get("last_seen", 0)) <= SESSION_TTL_SECONDS and s.get("username") in self._users:
                        loaded[tok] = s
                self._sessions = loaded
            except Exception:
                self._sessions = {}

    def _save_sessions_locked(self) -> None:
        if not self.sessions_file:
            return
        try:
            self.sessions_file.parent.mkdir(parents=True, exist_ok=True)
            chown_to_invoker(self.sessions_file.parent)
            tmp_path = self.sessions_file.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps({"version": 1, "sessions": self._sessions}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.chmod(str(tmp_path), 0o600)
            os.replace(str(tmp_path), str(self.sessions_file))
            os.chmod(str(self.sessions_file), 0o600)
            chown_to_invoker(self.sessions_file)
        except Exception:
            pass

    def reload(self) -> None:
        with self._lock:
            if not self.users_file.is_file():
                self._users = {}
                return
            try:
                with open(self.users_file, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                users = data.get("users", {}) if isinstance(data, dict) else {}
                if isinstance(users, dict):
                    self._users = users
                else:
                    self._users = {}
            except Exception:
                self._users = {}

    def _save_locked(self) -> None:
        self.users_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "users": self._users}
        tmp_path = self.users_file.with_suffix(".json.tmp")
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(str(tmp_path), 0o600)
        os.replace(str(tmp_path), str(self.users_file))
        os.chmod(str(self.users_file), 0o600)
        chown_to_invoker(self.users_file)

    def has_users(self) -> bool:
        with self._lock:
            return len(self._users) > 0

    def list_users(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [sanitize_user_public(self._users[k]) for k in sorted(self._users.keys())]

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._users.get(username)
            return sanitize_user_public(rec) if rec else None

    def upsert_user(
        self,
        username: str,
        password: Optional[str] = None,
        role: str = "operator",
        display_name: Optional[str] = None,
        git_name: Optional[str] = None,
        git_email: Optional[str] = None,
        must_change_password: Optional[bool] = None,
        git_http_user: Optional[str] = None,
        git_http_password: Optional[str] = None,
        clear_git_http_password: bool = False,
    ) -> Dict[str, Any]:
        username = (username or "").strip()
        if not username or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in username):
            raise ValueError("用户名仅允许字母、数字、点、下划线和连字符")
        if role not in ("admin", "operator"):
            raise ValueError("角色必须为 admin 或 operator")

        with self._lock:
            existing = self._users.get(username)
            if existing is None and not password:
                raise ValueError("新建用户必须设置初始密码")
            if password is not None and len(password) < 4:
                raise ValueError("密码长度至少为 4 位")

            eff_git_name = (git_name if git_name is not None else (existing.get("git_name", "") if existing else "")).strip()
            eff_git_email = (git_email if git_email is not None else (existing.get("git_email", "") if existing else "")).strip()
            if not eff_git_name or not eff_git_email:
                raise ValueError("必须设置该用户的 Git 提交身份（Git 姓名与 Git 邮箱均为必填）")
            if "@" not in eff_git_email or " " in eff_git_email:
                raise ValueError("Git 邮箱格式不正确")

            now = now_iso()
            if existing is None:
                salt, pwhash, iters = hash_password(password or "")
                rec = {
                    "username": username,
                    "display_name": (display_name or username).strip(),
                    "role": role,
                    "git_name": eff_git_name,
                    "git_email": eff_git_email,
                    "must_change_password": True if must_change_password is None else bool(must_change_password),
                    "preferences": normalize_preferences(None),
                    "salt": salt,
                    "password_hash": pwhash,
                    "iterations": iters,
                    "created_at": now,
                    "updated_at": now,
                }
            else:
                rec = dict(existing)
                rec["role"] = role
                if display_name is not None:
                    rec["display_name"] = display_name.strip() or username
                rec["git_name"] = eff_git_name
                rec["git_email"] = eff_git_email
                if password:
                    salt, pwhash, iters = hash_password(password)
                    rec["salt"] = salt
                    rec["password_hash"] = pwhash
                    rec["iterations"] = iters
                    # Admin resetting a user's password requires password change on next login
                    rec["must_change_password"] = True if must_change_password is None else bool(must_change_password)
                elif must_change_password is not None:
                    rec["must_change_password"] = bool(must_change_password)
                rec["updated_at"] = now

            if git_http_user is not None:
                prefs = dict(normalize_preferences(rec.get("preferences")))
                prefs["git_push_user"] = str(git_http_user).strip()
                rec["preferences"] = normalize_preferences(prefs)
            if clear_git_http_password:
                rec.pop("git_http_password_enc", None)
            elif git_http_password:
                rec["git_http_password_enc"] = encrypt_local_secret(self._cred_key, str(git_http_password))

            self._users[username] = rec
            self._save_locked()
            return sanitize_user_public(rec)

    def update_profile_and_preferences(
        self,
        username: str,
        display_name: Optional[str] = None,
        git_name: Optional[str] = None,
        git_email: Optional[str] = None,
        preferences: Optional[Dict[str, Any]] = None,
        git_http_password: Optional[str] = None,
        clear_git_http_password: bool = False,
        smb_password: Optional[str] = None,
        clear_smb_password: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            rec = self._users.get(username)
            if not rec:
                raise KeyError("用户不存在")
            rec = dict(rec)
            if display_name is not None and display_name.strip():
                rec["display_name"] = display_name.strip()
            if git_name is not None or git_email is not None:
                gn = (git_name if git_name is not None else rec.get("git_name", "")).strip()
                ge = (git_email if git_email is not None else rec.get("git_email", "")).strip()
                if not gn or not ge:
                    raise ValueError("Git 姓名与 Git 邮箱不能为空")
                if "@" not in ge or " " in ge:
                    raise ValueError("Git 邮箱格式不正确")
                rec["git_name"] = gn
                rec["git_email"] = ge
            if preferences is not None:
                merged = dict(normalize_preferences(rec.get("preferences")))
                merged.update(preferences)
                rec["preferences"] = normalize_preferences(merged)
            if clear_git_http_password:
                rec.pop("git_http_password_enc", None)
            elif git_http_password:
                rec["git_http_password_enc"] = encrypt_local_secret(self._cred_key, str(git_http_password))
            if clear_smb_password:
                rec.pop("smb_password_enc", None)
            elif smb_password:
                rec["smb_password_enc"] = encrypt_local_secret(self._cred_key, str(smb_password))
            rec["updated_at"] = now_iso()
            self._users[username] = rec
            self._save_locked()
            return sanitize_user_public(rec)

    def change_password(self, username: str, old_password: str, new_password: str) -> Dict[str, Any]:
        if not new_password or len(new_password) < 6:
            raise ValueError("新密码长度至少为 6 位")
        if new_password == old_password:
            raise ValueError("新密码不能与原密码相同")
        with self._lock:
            rec = self._users.get(username)
            if not rec:
                raise KeyError("用户不存在")
            if not verify_password(old_password or "", rec.get("salt", ""), rec.get("password_hash", ""), rec.get("iterations", PBKDF2_ITERATIONS)):
                raise ValueError("当前密码验证失败")
            salt, pwhash, iters = hash_password(new_password)
            rec["salt"] = salt
            rec["password_hash"] = pwhash
            rec["iterations"] = iters
            rec["must_change_password"] = False
            rec["updated_at"] = now_iso()
            self._users[username] = rec
            self._save_locked()
            return sanitize_user_public(rec)

    def delete_user(self, username: str) -> None:
        with self._lock:
            if username not in self._users:
                raise KeyError("用户不存在")
            admins = [u for u, r in self._users.items() if r.get("role") == "admin"]
            if self._users[username].get("role") == "admin" and len(admins) <= 1:
                raise ValueError("至少需要保留一个管理员账号，不能删除最后一个 admin")
            del self._users[username]
            # Invalidate sessions belonging to deleted user
            stale = [tok for tok, s in self._sessions.items() if s.get("username") == username]
            for tok in stale:
                del self._sessions[tok]
            self._save_locked()
            self._save_sessions_locked()

    def authenticate(self, username: str, password: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        username = (username or "").strip()
        with self._lock:
            rec = self._users.get(username)
            if not rec:
                return None
            if not verify_password(password or "", rec.get("salt", ""), rec.get("password_hash", ""), rec.get("iterations", PBKDF2_ITERATIONS)):
                return None
            token = secrets.token_urlsafe(32)
            now = time.time()
            self._sessions[token] = {
                "username": username,
                "created_at": now,
                "last_seen": now,
            }
            self._prune_sessions_locked(now)
            self._save_sessions_locked()
            return token, sanitize_user_public(rec)

    def validate_session(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        now = time.time()
        with self._lock:
            sess = self._sessions.get(token)
            if not sess:
                return None
            if now - sess["last_seen"] > SESSION_TTL_SECONDS:
                del self._sessions[token]
                self._save_sessions_locked()
                return None
            rec = self._users.get(sess["username"])
            if not rec:
                del self._sessions[token]
                self._save_sessions_locked()
                return None
            if now - sess["last_seen"] > 300:
                sess["last_seen"] = now
                self._save_sessions_locked()
            else:
                sess["last_seen"] = now
            return sanitize_user_public(rec)

    def logout(self, token: Optional[str]) -> None:
        if not token:
            return
        with self._lock:
            if self._sessions.pop(token, None) is not None:
                self._save_sessions_locked()

    def _prune_sessions_locked(self, now: float) -> None:
        expired = [tok for tok, s in self._sessions.items() if now - s["last_seen"] > SESSION_TTL_SECONDS]
        for tok in expired:
            del self._sessions[tok]


class LoginRateLimiter:
    """In-memory per-IP sliding-window brute-force limiter for LAN login endpoint."""

    def __init__(self, max_failures: int = 10, window_seconds: int = 300, lock_seconds: int = 60) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.lock_seconds = lock_seconds
        self._lock = threading.Lock()
        self._failures: Dict[str, List[float]] = {}
        self._locked_until: Dict[str, float] = {}

    def check_blocked(self, ip: str) -> int:
        now = time.time()
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            if until > now:
                return max(1, int(until - now))
            if ip in self._locked_until:
                del self._locked_until[ip]
            return 0

    def record_failure(self, ip: str) -> int:
        now = time.time()
        with self._lock:
            arr = [ts for ts in self._failures.get(ip, []) if now - ts <= self.window_seconds]
            arr.append(now)
            self._failures[ip] = arr
            if len(arr) >= self.max_failures:
                self._locked_until[ip] = now + self.lock_seconds
                self._failures[ip] = []
                return self.lock_seconds
            return 0

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
            self._locked_until.pop(ip, None)
