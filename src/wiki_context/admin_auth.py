"""Zero-dependency password authentication store for the remote Web Console.

Provides:
- ``AdminAuthStore``: PBKDF2-HMAC-SHA256 hashed credentials stored with exact ``0o600``
  permissions in ``~/.wiki-context/admin_auth.json``, hot-reloaded on ``(mtime_ns, size, ino)``,
  supporting first-login forced password change, restart-persistent HMAC-signed session cookies,
  and CSRF tokens for the standalone force-change HTML form.
- ``LoginRateLimiter``: thread-safe bounded per-IP failure rate limiter.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .state_lock import atomic_write_json, file_lock
from .time_utils import iso_shanghai

DEFAULT_ADMIN_USERNAME = "root"
DEFAULT_ADMIN_PASSWORD = "1234"
MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_LENGTH = 128
PBKDF2_ITERATIONS = 260_000
PASSWORD_SESSION_TTL_SECONDS = 30 * 86400
MUST_CHANGE_SESSION_TTL_SECONDS = 3600
ADMIN_AUTH_FILENAME = "admin_auth.json"
RATE_LIMIT_WINDOW_SEC = 600
RATE_LIMIT_MAX_FAILURES = 5
RATE_LIMIT_LOCKOUT_SEC = 60
_MAX_RATE_LIMIT_IPS = 1024
_MAX_REVOKED_JTIS = 4096
_COOKIE_PREFIX = "p."


def _hash_password(password: str, salt_hex: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = bytes.fromhex(salt_hex)
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations)).hex()


def _verify_password(password: str, doc: dict[str, Any]) -> bool:
    salt_hex = str(doc.get("password_salt") or "").strip()
    expected_hex = str(doc.get("password_hash") or "").strip().lower()
    raw_iter = doc.get("iterations", PBKDF2_ITERATIONS)
    try:
        iterations = int(raw_iter)
    except (TypeError, ValueError):
        return False
    if not salt_hex or not expected_hex or iterations < 1:
        return False
    try:
        actual_hex = _hash_password(password, salt_hex, iterations=iterations).lower()
    except ValueError:
        return False
    return hmac.compare_digest(actual_hex, expected_hex)


def validate_new_password(
    new_password: str,
    confirm_password: str | None = None,
    *,
    current_password: str | None = None,
) -> str | None:
    """Validate a new admin password. Returns a Chinese error string or ``None`` when valid."""
    if not new_password:
        return "新密码不能为空"
    if len(new_password) < MIN_PASSWORD_LENGTH:
        return f"新密码长度至少为 {MIN_PASSWORD_LENGTH} 位"
    if len(new_password) > MAX_PASSWORD_LENGTH:
        return f"新密码长度不能超过 {MAX_PASSWORD_LENGTH} 位"
    if new_password == DEFAULT_ADMIN_PASSWORD:
        return f"新密码不能与初始密码 {DEFAULT_ADMIN_PASSWORD} 相同"
    if current_password is not None and new_password == current_password:
        return "新密码不能与当前密码相同"
    if confirm_password is not None and new_password != confirm_password:
        return "两次输入的新密码不一致"
    return None


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(encoded: str) -> bytes:
    pad = "=" * ((4 - len(encoded) % 4) % 4)
    return base64.urlsafe_b64decode((encoded + pad).encode("ascii"))


def _validate_doc(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise RuntimeError("admin_auth.json 格式无效（必须为 JSON 对象）")
    required = ("username", "password_salt", "password_hash", "session_secret", "password_version")
    for key in required:
        if key not in doc or doc[key] in (None, ""):
            raise RuntimeError(f"admin_auth.json 缺少必要字段：{key}")
    try:
        bytes.fromhex(str(doc["password_salt"]))
        bytes.fromhex(str(doc["password_hash"]))
        bytes.fromhex(str(doc["session_secret"]))
        int(doc["password_version"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"admin_auth.json 字段格式损坏：{exc}") from exc
    return doc


def _build_default_doc() -> dict[str, Any]:
    salt_hex = secrets.token_hex(16)
    return {
        "schema_version": 1,
        "username": DEFAULT_ADMIN_USERNAME,
        "password_salt": salt_hex,
        "password_hash": _hash_password(DEFAULT_ADMIN_PASSWORD, salt_hex, PBKDF2_ITERATIONS),
        "iterations": PBKDF2_ITERATIONS,
        "must_change_password": True,
        "password_version": 1,
        "session_secret": secrets.token_hex(32),
        "created_at": iso_shanghai(),
        "password_updated_at": None,
    }


def _public_summary(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "username": str(doc.get("username") or DEFAULT_ADMIN_USERNAME),
        "must_change_password": bool(doc.get("must_change_password")),
        "password_version": int(doc.get("password_version") or 1),
        "created_at": doc.get("created_at"),
        "password_updated_at": doc.get("password_updated_at"),
    }


class AdminAuthStore:
    """Thread- and multi-process-safe store for remote Web Console username/password auth."""

    def __init__(
        self,
        config_dir: Path | str,
        *,
        lock: threading.RLock | None = None,
        state_lock_file: Path | None = None,
    ) -> None:
        self.config_dir = Path(config_dir).expanduser().resolve()
        self.auth_file = self.config_dir / ADMIN_AUTH_FILENAME
        self._lock = lock or threading.RLock()
        self.state_lock_file = state_lock_file or (self.config_dir / ".state.lock")
        self._cache_sig: tuple[int, int, int] | None = None
        self._cache_doc: dict[str, Any] | None = None
        self._revoked_lock = threading.Lock()
        # jti -> expiry unix timestamp
        self._revoked_jtis: dict[str, float] = {}

    def _invalidate_cache(self) -> None:
        self._cache_sig = None
        self._cache_doc = None

    def _stat_sig(self) -> tuple[int, int, int] | None:
        try:
            st = self.auth_file.stat()
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def _read_disk_doc(self) -> dict[str, Any]:
        try:
            raw = self.auth_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except Exception as exc:
            raise RuntimeError(f"无法读取 admin_auth.json：{exc}") from exc
        return _validate_doc(parsed)

    def _load_cached_doc(self) -> dict[str, Any]:
        with self._lock:
            sig = self._stat_sig()
            if sig is not None and sig == self._cache_sig and self._cache_doc is not None:
                return self._cache_doc
            if sig is None:
                return self.ensure_initialized()
            doc = self._read_disk_doc()
            self._cache_sig = sig
            self._cache_doc = doc
            return doc

    def ensure_initialized(self) -> dict[str, Any]:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, file_lock(self.state_lock_file):
            if self.auth_file.exists():
                doc = self._read_disk_doc()
                self._cache_sig = self._stat_sig()
                self._cache_doc = doc
                return dict(doc)
            doc = _build_default_doc()
            atomic_write_json(self.auth_file, doc, private_mode=True)
            self._cache_sig = self._stat_sig()
            self._cache_doc = doc
            return dict(doc)

    def get_status(self) -> dict[str, Any]:
        return _public_summary(self._load_cached_doc())

    def is_must_change_password(self) -> bool:
        return bool(self._load_cached_doc().get("must_change_password"))

    def get_username(self) -> str:
        return str(self._load_cached_doc().get("username") or DEFAULT_ADMIN_USERNAME)

    def authenticate(self, username: str, password: str) -> tuple[bool, bool, str]:
        """Verify credentials. Returns ``(ok, must_change_password, canonical_username)``."""
        doc = self._load_cached_doc()
        expected_user = str(doc.get("username") or DEFAULT_ADMIN_USERNAME)
        supplied_user = (username or "").strip()
        # Always run PBKDF2 even if username mismatches to reduce timing leaks.
        pwd_ok = _verify_password(password or "", doc)
        user_ok = hmac.compare_digest(supplied_user.encode("utf-8"), expected_user.encode("utf-8"))
        if not (pwd_ok and user_ok):
            return False, False, expected_user
        return True, bool(doc.get("must_change_password")), expected_user

    def change_password(
        self,
        current_password: str,
        new_password: str,
        confirm_password: str | None = None,
    ) -> dict[str, Any]:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, file_lock(self.state_lock_file):
            doc = self._read_disk_doc() if self.auth_file.exists() else _build_default_doc()
            if not _verify_password(current_password or "", doc):
                raise PermissionError("当前密码错误")
            err = validate_new_password(
                new_password,
                confirm_password,
                current_password=current_password,
            )
            if err:
                raise ValueError(err)
            salt_hex = secrets.token_hex(16)
            doc["password_salt"] = salt_hex
            doc["password_hash"] = _hash_password(new_password, salt_hex, PBKDF2_ITERATIONS)
            doc["iterations"] = PBKDF2_ITERATIONS
            doc["must_change_password"] = False
            doc["password_version"] = int(doc.get("password_version") or 1) + 1
            doc["password_updated_at"] = iso_shanghai()
            atomic_write_json(self.auth_file, doc, private_mode=True)
            self._invalidate_cache()
            return _public_summary(doc)

    def set_password_admin(
        self,
        new_password: str,
        *,
        username: str | None = None,
        must_change: bool = False,
    ) -> dict[str, Any]:
        """Set admin password without requiring the old password (for local CLI)."""
        if not must_change:
            err = validate_new_password(new_password)
            if err:
                raise ValueError(err)
        elif not new_password:
            raise ValueError("密码不能为空")
        self.config_dir.mkdir(parents=True, exist_ok=True)
        with self._lock, file_lock(self.state_lock_file):
            if self.auth_file.exists():
                doc = self._read_disk_doc()
            else:
                doc = _build_default_doc()
            if username is not None:
                clean_user = username.strip()
                if not clean_user or len(clean_user) > 64:
                    raise ValueError("用户名长度必须在 1 到 64 个字符之间")
                doc["username"] = clean_user
            salt_hex = secrets.token_hex(16)
            doc["password_salt"] = salt_hex
            doc["password_hash"] = _hash_password(new_password, salt_hex, PBKDF2_ITERATIONS)
            doc["iterations"] = PBKDF2_ITERATIONS
            doc["must_change_password"] = bool(must_change)
            doc["password_version"] = int(doc.get("password_version") or 1) + 1
            doc["password_updated_at"] = iso_shanghai()
            atomic_write_json(self.auth_file, doc, private_mode=True)
            self._invalidate_cache()
            return _public_summary(doc)

    def reset_to_default(self) -> dict[str, Any]:
        return self.set_password_admin(
            DEFAULT_ADMIN_PASSWORD,
            username=DEFAULT_ADMIN_USERNAME,
            must_change=True,
        )

    def _sign(self, secret_hex: str, message: bytes) -> str:
        return hmac.new(bytes.fromhex(secret_hex), message, hashlib.sha256).hexdigest()

    def mint_session_cookie(self, username: str, *, must_change_password: bool) -> tuple[str, int]:
        doc = self._load_cached_doc()
        ttl = MUST_CHANGE_SESSION_TTL_SECONDS if must_change_password else PASSWORD_SESSION_TTL_SECONDS
        claims = {
            "u": str(username),
            "pv": int(doc.get("password_version") or 1),
            "exp": int(time.time()) + ttl,
            "mcp": bool(must_change_password),
            "jti": secrets.token_hex(8),
        }
        payload_bytes = json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        b64 = _b64url_encode(payload_bytes)
        sig = self._sign(str(doc["session_secret"]), f"{_COOKIE_PREFIX}{b64}".encode("ascii"))
        return f"{_COOKIE_PREFIX}{b64}.{sig}", ttl

    def _parse_and_verify_claims(self, cookie_val: str, doc: dict[str, Any]) -> dict[str, Any] | None:
        raw = (cookie_val or "").strip()
        if not raw.startswith(_COOKIE_PREFIX):
            return None
        rest = raw[len(_COOKIE_PREFIX):]
        parts = rest.split(".")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None
        b64, supplied_sig = parts
        expected_sig = self._sign(str(doc["session_secret"]), f"{_COOKIE_PREFIX}{b64}".encode("ascii"))
        if not hmac.compare_digest(supplied_sig.lower(), expected_sig.lower()):
            return None
        try:
            claims = json.loads(_b64url_decode(b64).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(claims, dict):
            return None
        try:
            exp = int(claims.get("exp") or 0)
            pv = int(claims.get("pv") or 0)
        except (TypeError, ValueError):
            return None
        u = str(claims.get("u") or "")
        jti = str(claims.get("jti") or "")
        if not u or not jti:
            return None
        if exp <= int(time.time()):
            return None
        if pv != int(doc.get("password_version") or 1):
            return None
        if not hmac.compare_digest(u.encode("utf-8"), str(doc.get("username") or "").encode("utf-8")):
            return None
        return claims

    def verify_session_cookie(self, cookie_val: str) -> tuple[str, dict[str, Any] | None]:
        """Return ``(state, claims)`` where state is ``none``, ``must_change_password``, or ``authenticated``."""
        if not cookie_val or not cookie_val.startswith(_COOKIE_PREFIX):
            return "none", None
        try:
            doc = self._load_cached_doc()
        except Exception:
            return "none", None
        claims = self._parse_and_verify_claims(cookie_val, doc)
        if claims is None:
            return "none", None
        jti = str(claims["jti"])
        now = time.time()
        with self._revoked_lock:
            exp_rev = self._revoked_jtis.get(jti)
            if exp_rev is not None:
                if exp_rev > now:
                    return "none", None
                self._revoked_jtis.pop(jti, None)
        if bool(doc.get("must_change_password")) or bool(claims.get("mcp")):
            return "must_change_password", claims
        return "authenticated", claims

    def revoke_session_cookie(self, cookie_val: str) -> None:
        if not cookie_val or not cookie_val.startswith(_COOKIE_PREFIX):
            return
        with contextlib.suppress(Exception):
            doc = self._load_cached_doc()
            claims = self._parse_and_verify_claims(cookie_val, doc)
            if claims is not None:
                self.revoke_jti(str(claims["jti"]), float(claims["exp"]))

    def revoke_jti(self, jti: str, exp: float | None = None) -> None:
        clean = (jti or "").strip()
        if not clean:
            return
        now = time.time()
        deadline = float(exp) if exp is not None else (now + PASSWORD_SESSION_TTL_SECONDS)
        with self._revoked_lock:
            if len(self._revoked_jtis) >= _MAX_REVOKED_JTIS:
                expired = [k for k, v in self._revoked_jtis.items() if v <= now]
                for k in expired:
                    self._revoked_jtis.pop(k, None)
                if len(self._revoked_jtis) >= _MAX_REVOKED_JTIS:
                    oldest = min(self._revoked_jtis, key=lambda k: self._revoked_jtis[k])
                    self._revoked_jtis.pop(oldest, None)
            self._revoked_jtis[clean] = deadline

    def mint_form_csrf(self, jti: str) -> str:
        doc = self._load_cached_doc()
        return self._sign(str(doc["session_secret"]), f"chg:{jti}".encode("utf-8"))

    def verify_form_csrf(self, jti: str, token: str) -> bool:
        if not jti or not token:
            return False
        try:
            expected = self.mint_form_csrf(jti)
        except Exception:
            return False
        return hmac.compare_digest(token.strip().lower(), expected.lower())


class LoginRateLimiter:
    """Thread-safe bounded per-IP login failure rate limiter."""

    def __init__(
        self,
        *,
        window_sec: float = RATE_LIMIT_WINDOW_SEC,
        max_failures: int = RATE_LIMIT_MAX_FAILURES,
        lockout_sec: float = RATE_LIMIT_LOCKOUT_SEC,
        max_ips: int = _MAX_RATE_LIMIT_IPS,
    ) -> None:
        self._window_sec = float(window_sec)
        self._max_failures = int(max_failures)
        self._lockout_sec = float(lockout_sec)
        self._max_ips = int(max_ips)
        self._lock = threading.Lock()
        # ip -> (failure_timestamps, locked_until)
        self._entries: dict[str, tuple[list[float], float]] = {}

    def _prune_locked(self, now: float) -> None:
        stale = [
            ip
            for ip, (ts_list, locked_until) in self._entries.items()
            if locked_until <= now and (not ts_list or now - ts_list[-1] > self._window_sec)
        ]
        for ip in stale:
            self._entries.pop(ip, None)
        if len(self._entries) >= self._max_ips:
            oldest = min(
                self._entries,
                key=lambda k: max(self._entries[k][1], self._entries[k][0][-1] if self._entries[k][0] else 0.0),
            )
            self._entries.pop(oldest, None)

    def check_locked(self, ip: str) -> int:
        key = (ip or "unknown").strip()
        now = time.monotonic()
        with self._lock:
            rec = self._entries.get(key)
            if not rec:
                return 0
            _, locked_until = rec
            if locked_until > now:
                return max(1, int(locked_until - now + 0.999))
            return 0

    def record_failure(self, ip: str) -> int:
        key = (ip or "unknown").strip()
        now = time.monotonic()
        cutoff = now - self._window_sec
        with self._lock:
            if key not in self._entries and len(self._entries) >= self._max_ips:
                self._prune_locked(now)
            ts_list, locked_until = self._entries.get(key, ([], 0.0))
            ts_list = [t for t in ts_list if t >= cutoff]
            ts_list.append(now)
            if len(ts_list) >= self._max_failures:
                locked_until = now + self._lockout_sec
                ts_list = []
                self._entries[key] = (ts_list, locked_until)
                return max(1, int(self._lockout_sec))
            self._entries[key] = (ts_list, locked_until)
            return 0

    def record_success(self, ip: str) -> None:
        key = (ip or "unknown").strip()
        with self._lock:
            self._entries.pop(key, None)
