"""Controlled, read-only DingTalk Workspace CLI (dws) host layer.

Pure Python standard library only.
Provides:
- ``DwsBinaryManager``: locate or lazily download/verify ``dws`` into ``<config_dir>/bin``
  without bundling the ~48 MB binary into desktop or wheel distributions.
- ``DwsReadOnlyRunner``: strict static allowlist over ``(service, subcommand)``,
  ``shell=False``, isolated ``DWS_CONFIG_DIR``, forbidden write/confirm flags,
  secret scrubbing, and relative-cwd staging sandbox (``<= 50 MiB`` per file).
- ``DingTalkLoginManager``: single-active login process manager supporting
  device-flow QR login (forced for remote/proxied clients) with offline SVG QR
  rendering, process-group kill on supersede/cancel, watchdog timeout, and
  ``atexit`` cleanup.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterator

from .net import ssl_context
from .qr_svg import render_qr_svg_data_uri
from .state_lock import atomic_write_json, file_lock, resolve_external_tool
from .telemetry import apply_secret_scrub

DEFAULT_MAX_STAGE_FILE_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_DWS_TIMEOUT_SEC = 45
DEFAULT_LOGIN_EXPIRES_SEC = 300
MAX_LOGIN_WATCHDOG_SEC = 930
DWS_RELEASE_API_URL = "https://api.github.com/repos/DingTalk-Real-AI/dingtalk-workspace-cli/releases/latest"

DWS_READONLY_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("auth", "status"),
        ("profile", "list"),
        ("chat", "+at-me"),
        ("chat", "+unread-chats"),
        ("chat", "+my-groups"),
        ("chat", "+chat-list"),
        ("chat", "+chat-search"),
        ("chat", "+chat-messages"),
        ("chat", "+search-msg"),
        ("chat", "+conversation-info"),
        ("chat", "message"),
        ("aisearch", "+search-person"),
        ("aisearch", "enterprise"),
        ("wiki", "+space-list"),
        ("wiki", "+space-get"),
        ("wiki", "+space-search"),
        ("wiki", "+node-list"),
        ("wiki", "+node-get"),
        ("wiki", "+node-search"),
        ("doc", "+search"),
        ("doc", "+fetch"),
        ("doc", "+export"),
        ("doc", "info"),
        ("doc", "read"),
        ("drive", "+download"),
        ("drive", "+inspect"),
        ("drive", "info"),
        ("minutes", "+list-mine"),
        ("minutes", "+list-shared"),
        ("minutes", "+list-all"),
        ("minutes", "+search"),
        ("minutes", "+detail"),
        ("minutes", "+transcript"),
        ("minutes", "+action-items"),
        ("minutes", "+export-pack"),
        ("minutes", "tag"),
        ("sheet", "list"),
        ("sheet", "info"),
        ("sheet", "range"),
        ("aitable", "+base-get"),
        ("aitable", "table"),
        ("aitable", "record"),
    }
)

_MINUTES_TAG_ALLOWED_SUBCOMMANDS = frozenset({"list", "query"})
_NESTED_READONLY_SUBCOMMANDS: dict[tuple[str, str], frozenset[str]] = {
    ("chat", "message"): frozenset({"list-all"}),
    ("minutes", "tag"): _MINUTES_TAG_ALLOWED_SUBCOMMANDS,
    ("sheet", "range"): frozenset({"read", "get"}),
    ("aitable", "table"): frozenset({"list", "get"}),
    ("aitable", "record"): frozenset({"list", "query", "get"}),
}

AUTH_STATES: frozenset[str] = frozenset({"ACTIVE", "LOGIN_IN_PROGRESS", "LOGOUT_PARTIAL", "LOGGED_OUT"})
CMD_LOCK_FILENAME = ".dws.cmd.lock"
LOGIN_LOCK_FILENAME = ".dws.login.lock"
LOGIN_STATE_FILENAME = ".dws.login.json"
LOGIN_LOCK_TIMEOUT_SEC = 15.0

_FORBIDDEN_FLAGS = frozenset(
    {
        "-y",
        "--yes",
        "--force",
        "--overwrite",
        "--include-media",
        "--enable-message-card",
        "--download-resources",
        "--mock",
        "--token",
        "--client-id",
        "--client-secret",
    }
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "[::1]", "::ffff:127.0.0.1"})
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
_USER_CODE_RE = re.compile(
    r"(?:user_code|userCode|授权码|验证码|code)\s*[:=：]\s*([A-Z0-9][A-Z0-9\-]{3,24})",
    re.IGNORECASE,
)
_EXPIRES_RE = re.compile(
    r"(?:expires_in|expiresIn)\s*[:=：]\s*(\d{2,4})|将在\s*(\d{2,4})\s*秒后过期",
    re.IGNORECASE,
)
_VERSION_RE = re.compile(r"v?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.\-]+)?")


class DwsWriteBlockedError(PermissionError):
    """Raised when a caller attempts a non-allowlisted or write-capable dws command."""


class DwsError(RuntimeError):
    """Structured error surfaced from a dws subprocess execution."""

    def __init__(
        self,
        message: str,
        *,
        code: int = 1,
        category: str = "internal",
        reason: str = "",
        retryable: bool = False,
        retry_after_seconds: float | None = None,
        hint: str = "",
        raw: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(apply_secret_scrub(str(message or "dws 调用失败")))
        self.code = int(code)
        self.category = str(category or "internal")
        self.reason = str(reason or "")
        self.retryable = bool(retryable)
        self.retry_after_seconds = retry_after_seconds
        self.hint = apply_secret_scrub(str(hint or ""))
        self.raw = raw or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "message": str(self),
            "code": self.code,
            "category": self.category,
            "reason": self.reason,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
            "hint": self.hint,
        }


def is_remote_client(
    *,
    client_ip: str = "",
    host: str = "",
    forwarded_for: str = "",
    forwarded_proto: str = "",
) -> bool:
    """Return True if the request originates outside direct local loopback or through a proxy."""
    if (forwarded_for or "").strip() or (forwarded_proto or "").strip():
        return True
    ip = (client_ip or "").strip().lower()
    if ip and ip not in _LOOPBACK_HOSTS:
        return True
    raw_host = (host or "").strip().lower()
    if raw_host:
        if raw_host.startswith("["):
            host_only = raw_host.split("]", 1)[0] + "]"
        else:
            host_only = raw_host.rsplit(":", 1)[0] if raw_host.count(":") == 1 else raw_host
        if host_only not in _LOOPBACK_HOSTS:
            return True
    return False


def _validate_readonly_command(service: str, subcommand: str, args: list[str]) -> None:
    svc = str(service or "").strip()
    sub = str(subcommand or "").strip()
    if (svc, sub) not in DWS_READONLY_ALLOWLIST:
        raise DwsWriteBlockedError(f"Blocked non-read-only dws command: {svc} {sub}")
    allowed_nested = _NESTED_READONLY_SUBCOMMANDS.get((svc, sub))
    if allowed_nested is not None:
        first_pos = ""
        for tok in args:
            if tok.startswith("-"):
                break
            first_pos = tok.strip()
            break
        if first_pos not in allowed_nested:
            raise DwsWriteBlockedError(f"Blocked non-read-only {svc} {sub} subcommand: {first_pos or '<empty>'}")
    for tok in args:
        s = str(tok)
        flag_name = s.split("=", 1)[0]
        if flag_name in _FORBIDDEN_FLAGS:
            raise DwsWriteBlockedError(f"Blocked forbidden dws flag: {flag_name}")


def _terminate_pid_group(pid: int | None, pgid: int | None = None, *, wait_sec: float = 3.0) -> None:
    """Safely terminate a cross-process child or process group without ever signalling self or init."""
    try:
        pid_int = int(pid) if pid is not None else 0
    except (TypeError, ValueError):
        pid_int = 0
    try:
        pgid_int = int(pgid) if pgid is not None else 0
    except (TypeError, ValueError):
        pgid_int = 0

    if pid_int <= 1 and pgid_int <= 1:
        return
    my_pid = os.getpid()
    if pid_int == my_pid:
        return

    if os.name == "nt":
        if pid_int > 1:
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(pid_int)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        return

    my_pgrp = os.getpgrp()
    target_pgid = pgid_int if pgid_int > 1 else 0
    if target_pgid == 0 and pid_int > 1:
        try:
            cand = os.getpgid(pid_int)
            if cand > 1:
                target_pgid = cand
        except (ProcessLookupError, PermissionError, OSError):
            target_pgid = 0

    use_pgid = target_pgid > 1 and target_pgid != my_pgrp
    if not use_pgid and pid_int <= 1:
        return

    def _is_alive() -> bool:
        try:
            if use_pgid:
                os.killpg(target_pgid, 0)
            else:
                os.kill(pid_int, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    try:
        if use_pgid:
            os.killpg(target_pgid, signal.SIGTERM)
        else:
            os.kill(pid_int, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return

    deadline = time.monotonic() + max(0.0, float(wait_sec))
    while time.monotonic() < deadline:
        if not _is_alive():
            return
        time.sleep(0.05)

    try:
        if use_pgid:
            os.killpg(target_pgid, signal.SIGKILL)
        else:
            os.kill(pid_int, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _extract_pid_pgid(proc: Any) -> tuple[int | None, int | None]:
    raw_pid = getattr(proc, "pid", None)
    try:
        pid = int(raw_pid) if raw_pid is not None else None
    except (TypeError, ValueError):
        return None, None
    if pid is None or pid <= 1:
        return None, None
    if os.name == "nt":
        return pid, None
    try:
        pgid = int(os.getpgid(pid))
        if pgid <= 1 or pgid == os.getpgrp():
            return pid, None
        return pid, pgid
    except (ProcessLookupError, PermissionError, OSError):
        return pid, None


def _default_auth_state(*, state: str = "ACTIVE", logged_out_all: bool = False) -> dict[str, Any]:
    eff_state = state if state in AUTH_STATES else "LOGGED_OUT"
    return {
        "auth_epoch": 0,
        "state": eff_state,
        "revoked_profiles": [],
        "logged_out_all": bool(logged_out_all),
        "prev_state": eff_state,
        "prev_revoked_profiles": [],
        "active_pid": None,
        "active_pgid": None,
        "active_session_id": "",
        "updated_at": 0.0,
    }


def _normalize_auth_state(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _default_auth_state(state="LOGGED_OUT", logged_out_all=True)
    st = str(raw.get("state") or "").strip().upper()
    if st not in AUTH_STATES:
        st = "LOGGED_OUT"
    prev_st = str(raw.get("prev_state") or "").strip().upper()
    if prev_st not in AUTH_STATES:
        prev_st = "LOGGED_OUT" if st == "LOGGED_OUT" else "ACTIVE"
    try:
        epoch = max(0, int(raw.get("auth_epoch") or 0))
    except (TypeError, ValueError):
        epoch = 0

    def _clean_profiles(val: Any) -> list[str]:
        if not isinstance(val, (list, tuple, set)):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for item in val:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    def _clean_pid(val: Any) -> int | None:
        if val is None or val == "":
            return None
        try:
            iv = int(val)
            return iv if iv > 1 else None
        except (TypeError, ValueError):
            return None

    try:
        updated_at = float(raw.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0

    return {
        "auth_epoch": epoch,
        "state": st,
        "revoked_profiles": _clean_profiles(raw.get("revoked_profiles")),
        "logged_out_all": bool(raw.get("logged_out_all", st == "LOGGED_OUT")),
        "prev_state": prev_st,
        "prev_revoked_profiles": _clean_profiles(raw.get("prev_revoked_profiles")),
        "active_pid": _clean_pid(raw.get("active_pid")),
        "active_pgid": _clean_pid(raw.get("active_pgid")),
        "active_session_id": str(raw.get("active_session_id") or "").strip(),
        "updated_at": updated_at,
    }


def _read_auth_state_unlocked(dws_cfg_dir: Path) -> dict[str, Any]:
    path = Path(dws_cfg_dir) / LOGIN_STATE_FILENAME
    if not path.exists():
        return _default_auth_state(state="ACTIVE", logged_out_all=False)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _default_auth_state(state="LOGGED_OUT", logged_out_all=True)
    return _normalize_auth_state(raw)


def _write_auth_state_unlocked(dws_cfg_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    cfg_dir = Path(dws_cfg_dir)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(cfg_dir, 0o700)
        except OSError:
            pass
    norm = _normalize_auth_state(state)
    atomic_write_json(cfg_dir / LOGIN_STATE_FILENAME, norm, private_mode=True)
    return norm


def read_auth_state(dws_cfg_dir: Path | str) -> dict[str, Any]:
    """Read authoritative `.dws.login.json` auth state under `.dws.login.lock`."""
    cfg_dir = Path(dws_cfg_dir).expanduser().resolve()
    lock_path = cfg_dir / LOGIN_LOCK_FILENAME
    if not lock_path.parent.exists() and not (cfg_dir / LOGIN_STATE_FILENAME).exists():
        return _default_auth_state(state="ACTIVE", logged_out_all=False)
    with file_lock(lock_path, blocking=True, timeout=LOGIN_LOCK_TIMEOUT_SEC, busy_message="dws 登录状态锁繁忙"):
        return dict(_read_auth_state_unlocked(cfg_dir))


def _terminate_process_group(proc: subprocess.Popen[Any], *, wait_sec: float = 3.0) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        else:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            try:
                proc.wait(timeout=wait_sec)
                return
            except subprocess.TimeoutExpired:
                os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _parse_dws_error(stderr: str, stdout: str, returncode: int) -> DwsError:
    for blob in (stderr, stdout):
        raw = (blob or "").strip()
        if not raw:
            continue
        parsed: Any = None
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = _extract_json_object_from_text(raw)
        if not isinstance(parsed, dict):
            continue
        if isinstance(parsed.get("error"), dict):
            err = parsed["error"]
            ra = err.get("retry_after_seconds")
            ra_val: float | None = None
            if ra is not None:
                try:
                    ra_val = float(ra)
                except (TypeError, ValueError):
                    ra_val = None
            hint = str(err.get("hint") or "").strip()
            action_url = str(err.get("action_url") or err.get("uri") or "").strip()
            if action_url and action_url not in hint:
                hint = f"{hint} {action_url}".strip()
            return DwsError(
                str(err.get("message") or f"dws exited with code {returncode}"),
                code=int(err.get("code") or returncode or 1),
                category=str(err.get("category") or "internal"),
                reason=str(err.get("reason") or ""),
                retryable=bool(err.get("retryable", False)),
                retry_after_seconds=ra_val,
                hint=hint,
                raw=err,
            )
        # Handle top-level PAT / action-required JSON payloads without raw JSON noise
        data_obj = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        top_code = str(parsed.get("code") or data_obj.get("code") or "").strip()
        pat_uri = str(data_obj.get("uri") or parsed.get("uri") or "").strip()
        pat_uc = str(data_obj.get("userCode") or data_obj.get("user_code") or "").strip()
        if top_code or pat_uri:
            msg = str(data_obj.get("message") or parsed.get("message") or top_code or f"dws exited with code {returncode}").strip()
            hint_parts: list[str] = []
            if pat_uc:
                hint_parts.append(f"授权码: {pat_uc}")
            if pat_uri:
                hint_parts.append(f"确认链接: {pat_uri}")
            return DwsError(
                msg,
                code=returncode or 1,
                category="auth" if "AUTH" in top_code.upper() or "PAT" in top_code.upper() else "internal",
                reason=top_code,
                hint="；".join(hint_parts),
                raw=parsed,
            )
    msg = (stderr or stdout or f"dws exited with code {returncode}").strip()
    return DwsError(msg[:800], code=returncode or 1, category="internal")


def _extract_json_object_from_text(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw text that may contain prefixed/trailing CLI log markers."""
    raw = str(text or "")
    start = raw.find("{")
    while start != -1:
        end = raw.rfind("}")
        while end > start:
            cand = raw[start : end + 1]
            try:
                obj = json.loads(cand)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                pass
            end = raw.rfind("}", start, end)
        start = raw.find("{", start + 1)
    return None


def _extract_pat_pending(lines: list[str]) -> dict[str, Any] | None:
    """Detect ``PAT_BATCH_AUTH_PENDING`` across single-line, prefixed, or multi-line CLI output."""
    candidates: list[dict[str, Any]] = []
    for line in lines:
        s = (line or "").strip()
        if not s or "{" not in s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            obj = _extract_json_object_from_text(s)
        if isinstance(obj, dict):
            candidates.append(obj)
    if lines:
        joined_obj = _extract_json_object_from_text("\n".join(lines))
        if isinstance(joined_obj, dict):
            candidates.append(joined_obj)

    for obj in candidates:
        data_obj = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        code = str(obj.get("code") or data_obj.get("code") or "").strip()
        if code != "PAT_BATCH_AUTH_PENDING":
            continue
        uri = str(data_obj.get("uri") or obj.get("uri") or "").strip()
        user_code = str(data_obj.get("userCode") or data_obj.get("user_code") or obj.get("userCode") or "").strip()
        message = str(data_obj.get("message") or obj.get("message") or "账号已登录，请确认数据访问权限").strip()
        exp_raw = data_obj.get("expiresInSeconds") or data_obj.get("expires_in") or obj.get("expiresInSeconds")
        expires_in = DEFAULT_LOGIN_EXPIRES_SEC
        if exp_raw is not None:
            try:
                expires_in = max(30, int(exp_raw))
            except (TypeError, ValueError):
                expires_in = DEFAULT_LOGIN_EXPIRES_SEC
        return {
            "uri": uri,
            "user_code": user_code,
            "message": message,
            "expires_in": expires_in,
        }
    return None


def _extract_version(text: str) -> str:
    m = _VERSION_RE.search(text or "")
    return m.group(0) if m else ""


def _parse_platform_asset_hints() -> tuple[str, str]:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name == "darwin":
        os_tok = "darwin"
    elif sys_name == "windows":
        os_tok = "windows"
    else:
        os_tok = "linux"
    if mach in {"arm64", "aarch64"}:
        arch_tok = "arm64"
    else:
        arch_tok = "amd64"
    return os_tok, arch_tok


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


_PYI_ENV_KEYS = (
    "_PYI_ARCHIVE_FILE",
    "_PYI_PARENT_PROCESS_LEVEL",
    "_PYI_SPLASH_IPC",
    "PYTHONHOME",
    "PYTHONPATH",
)


def _find_system_python3() -> str | None:
    """Locate a non-frozen system ``python3`` interpreter for Python wrapper scripts."""
    found = shutil.which("python3")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _build_dws_argv(bin_path: str, args: list[str]) -> list[str]:
    """Run Python-shebang ``dws`` wrappers with ``python3 -S`` to skip ``site.py`` / Desktop `.pth` TCC hangs.

    Preserves the full wrapper script execution (including local send-guard policy checks).
    """
    try:
        with open(bin_path, "rb") as fh:
            head = fh.read(128)
    except OSError:
        head = b""
    first_line = head.splitlines()[0].lower() if head else b""
    if first_line.startswith(b"#!") and b"python" in first_line:
        py3 = _find_system_python3()
        if py3:
            return [py3, "-S", bin_path, *args]
    return [bin_path, *args]


def _build_isolated_dws_env(dws_home: Path, *, intl: bool = False, lang: str = "") -> dict[str, str]:
    """Build an isolated subprocess environment that preserves send-guard policy & strips PyInstaller vars."""
    env = dict(os.environ)
    for k in _PYI_ENV_KEYS:
        env.pop(k, None)
    if not env.get("DWS_GUARD_HOME"):
        env["DWS_GUARD_HOME"] = str(Path.home() / ".dws")
    dws_cfg_dir = dws_home / ".dws"
    if os.name == "nt":
        env["USERPROFILE"] = str(dws_home)
    else:
        env["HOME"] = str(dws_home)
    env["DWS_CONFIG_DIR"] = str(dws_cfg_dir)
    env["DWS_DISABLE_KEYCHAIN"] = "1"
    env["DWS_ALLOW_SEND"] = "0"
    if intl and lang:
        env["DWS_LANG"] = lang
    return env


def _parse_checksums_txt(text: str, target_name: str) -> str:
    want = target_name.strip().lower()
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            digest = parts[0].strip().lower()
            fname = parts[-1].lstrip("*").strip().lower()
            if fname == want and re.fullmatch(r"[0-9a-f]{64}", digest):
                return digest
    return ""


class DwsBinaryManager:
    """Locate or lazily install ``dws`` into ``<config_dir>/bin``."""

    def __init__(
        self,
        config_dir: Path,
        *,
        dws_home: Path | None = None,
        bin_locator: Callable[[str], str | None] | None = None,
        version_runner: Callable[[list[str]], tuple[int, str, str]] | None = None,
        http_opener: Callable[..., Any] | None = None,
    ) -> None:
        self.config_dir = Path(config_dir).expanduser().resolve()
        if dws_home is not None and str(dws_home).strip():
            self.dws_home = Path(dws_home).expanduser().resolve()
        else:
            self.dws_home = self.config_dir / "integrations" / "dingtalk" / "dws_home"
        self.dws_cfg_dir = self.dws_home / ".dws"
        self.stage_root = self.config_dir / "tmp" / "dws-jobs"
        self.managed_bin_path = self.config_dir / "bin" / ("dws.exe" if os.name == "nt" else "dws")
        self._bin_locator = bin_locator or resolve_external_tool
        self._version_runner = version_runner
        self._http_opener = http_opener

    def ensure_dirs(self) -> None:
        self.dws_home.mkdir(parents=True, exist_ok=True)
        self.dws_cfg_dir.mkdir(parents=True, exist_ok=True)
        self.stage_root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.dws_home, 0o700)
                os.chmod(self.dws_cfg_dir, 0o700)
            except OSError:
                pass

    def resolve_binary(self) -> tuple[str | None, bool]:
        if self.managed_bin_path.is_file() and (os.name == "nt" or os.access(self.managed_bin_path, os.X_OK)):
            return str(self.managed_bin_path), True
        found = self._bin_locator("dws")
        if found:
            is_managed = Path(found).expanduser().resolve() == self.managed_bin_path
            return str(found), is_managed
        return None, False

    def _run_version(self, bin_path: str) -> str:
        cmd = _build_dws_argv(bin_path, ["--version"])
        if self._version_runner is not None:
            rc, out, err = self._version_runner(cmd)
            return _extract_version(out or err) if rc == 0 else ""
        try:
            self.ensure_dirs()
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=8,
                cwd=str(self.dws_home),
                env=_build_isolated_dws_env(self.dws_home),
                stdin=subprocess.DEVNULL,
                shell=False,
                check=False,
            )
            if proc.returncode == 0:
                return _extract_version(proc.stdout or proc.stderr)
        except (OSError, subprocess.SubprocessError):
            return ""
        return ""

    def detect(self) -> dict[str, Any]:
        bin_path, managed = self.resolve_binary()
        version = self._run_version(bin_path) if bin_path else ""
        return {
            "installed": bool(bin_path),
            "bin_path": bin_path or "",
            "version": version,
            "managed": managed,
            "dws_home": str(self.dws_home),
        }

    def _fetch_bytes(self, url: str, *, timeout: int = 120, max_bytes: int = 120 * 1024 * 1024) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "wiki-context-dws-installer/1.0"})
        opener = self._http_opener
        if opener is None:
            resp_ctx = urllib.request.urlopen(req, timeout=timeout, context=ssl_context())
        else:
            resp_ctx = opener(req, timeout=timeout)
        with resp_ctx as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                blk = resp.read(256 * 1024)
                if not blk:
                    break
                total += len(blk)
                if total > max_bytes:
                    raise DwsError("dws 安装包超过大小上限", category="internal")
                chunks.append(blk)
            return b"".join(chunks)

    def install_managed(self, *, force: bool = False) -> dict[str, Any]:
        if not force and self.managed_bin_path.is_file():
            return {
                "ok": True,
                "bin_path": str(self.managed_bin_path),
                "bin_version": self._run_version(str(self.managed_bin_path)),
                "sha256_verified": False,
                "reused": True,
            }

        os_tok, arch_tok = _parse_platform_asset_hints()
        try:
            meta_bytes = self._fetch_bytes(DWS_RELEASE_API_URL, timeout=30, max_bytes=4 * 1024 * 1024)
            release = json.loads(meta_bytes.decode("utf-8"))
        except (OSError, ValueError, urllib.error.URLError) as exc:
            raise DwsError(f"获取 dws 最新版本元数据失败: {exc}", category="api") from exc

        assets = release.get("assets") if isinstance(release, dict) else None
        if not isinstance(assets, list) or not assets:
            raise DwsError("未找到可用的 dws 发布资源", category="api")

        target_asset: dict[str, Any] | None = None
        checksum_asset: dict[str, Any] | None = None
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            aname = str(asset.get("name") or "").lower()
            if "checksum" in aname or aname.endswith("sha256sums") or aname.endswith("sha256sums.txt"):
                checksum_asset = asset
                continue
            if os_tok in aname and arch_tok in aname and (
                aname.endswith(".tar.gz") or aname.endswith(".tgz") or aname.endswith(".zip") or "dws" in aname
            ):
                if target_asset is None:
                    target_asset = asset

        if target_asset is None:
            raise DwsError(f"未找到适配当前平台 ({os_tok}/{arch_tok}) 的 dws 安装包", category="api")
        if checksum_asset is None:
            raise DwsError("官方发布缺少 SHA-256 校验文件，已拒绝无校验自动安装", category="api")

        asset_name = str(target_asset.get("name") or "")
        asset_url = str(target_asset.get("browser_download_url") or "")
        chk_url = str(checksum_asset.get("browser_download_url") or "")
        if not asset_url or not chk_url:
            raise DwsError("dws 安装包或校验文件下载地址缺失", category="api")

        chk_text = self._fetch_bytes(chk_url, timeout=30, max_bytes=2 * 1024 * 1024).decode("utf-8", errors="replace")
        expected_sha = _parse_checksums_txt(chk_text, asset_name)
        if not expected_sha:
            raise DwsError(f"校验文件中未找到 {asset_name} 的 SHA-256 摘要，已拒绝安装", category="api")

        with tempfile.TemporaryDirectory(prefix="wctx-dws-dl-") as tmp_s:
            tmp_dir = Path(tmp_s)
            dl_path = tmp_dir / Path(asset_name).name
            dl_path.write_bytes(self._fetch_bytes(asset_url, timeout=180))
            actual_sha = _sha256_file(dl_path)
            if actual_sha != expected_sha:
                raise DwsError(
                    f"dws 安装包 SHA-256 校验失败（expected {expected_sha[:12]}..., got {actual_sha[:12]}...）",
                    category="api",
                )

            extracted_bin: Path | None = None
            lname = dl_path.name.lower()
            extract_dir = tmp_dir / "extract"
            extract_dir.mkdir(parents=True, exist_ok=True)
            if lname.endswith(".tar.gz") or lname.endswith(".tgz"):
                with tarfile.open(dl_path, "r:gz") as tf:
                    for member in tf.getmembers():
                        if member.isfile() and Path(member.name).name in {"dws", "dws.exe"}:
                            m_dest = (extract_dir / Path(member.name).name).resolve()
                            src_fh = tf.extractfile(member)
                            if src_fh is not None:
                                m_dest.write_bytes(src_fh.read())
                                extracted_bin = m_dest
                                break
            elif lname.endswith(".zip"):
                with zipfile.ZipFile(dl_path, "r") as zf:
                    for info in zf.infolist():
                        if not info.is_dir() and Path(info.filename).name in {"dws", "dws.exe"}:
                            m_dest = (extract_dir / Path(info.filename).name).resolve()
                            m_dest.write_bytes(zf.read(info))
                            extracted_bin = m_dest
                            break
            else:
                extracted_bin = dl_path

            if extracted_bin is None or not extracted_bin.is_file():
                raise DwsError("安装包内未找到 dws 可执行文件", category="internal")

            self.managed_bin_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_target = self.managed_bin_path.parent / f".dws-{uuid.uuid4().hex}.tmp"
            shutil.copy2(extracted_bin, tmp_target)
            if os.name != "nt":
                os.chmod(tmp_target, 0o755)
            os.replace(tmp_target, self.managed_bin_path)

        ver = _extract_version(str(release.get("tag_name") or "")) or self._run_version(str(self.managed_bin_path))
        return {
            "ok": True,
            "bin_path": str(self.managed_bin_path),
            "bin_version": ver,
            "sha256_verified": True,
            "reused": False,
        }


class DwsReadOnlyRunner:
    """Strictly allowlisted, read-only subprocess wrapper around ``dws``."""

    def __init__(
        self,
        binary_manager: DwsBinaryManager,
        *,
        subprocess_run: Callable[..., Any] | None = None,
        default_timeout_sec: int = DEFAULT_DWS_TIMEOUT_SEC,
        max_stage_file_bytes: int = DEFAULT_MAX_STAGE_FILE_BYTES,
    ) -> None:
        self.binary_manager = binary_manager
        self._subprocess_run = subprocess_run or subprocess.run
        self.default_timeout_sec = max(5, int(default_timeout_sec))
        self.max_stage_file_bytes = max(1024, int(max_stage_file_bytes))

    def _build_env(self) -> dict[str, str]:
        self.binary_manager.ensure_dirs()
        return _build_isolated_dws_env(self.binary_manager.dws_home)

    def _resolve_bin_or_raise(self) -> str:
        bin_path, _ = self.binary_manager.resolve_binary()
        if not bin_path:
            raise DwsError("尚未安装 dws-cli，请先点击安装或配置本机 dws", category="discovery", reason="dws_missing")
        return bin_path

    @contextlib.contextmanager
    def _cmd_lock(self, eff_timeout: int) -> Iterator[None]:
        self.binary_manager.ensure_dirs()
        lock_path = self.binary_manager.dws_cfg_dir / CMD_LOCK_FILENAME
        wait_sec = max(60.0, float(eff_timeout) + 40.0)
        try:
            cm = file_lock(
                lock_path,
                blocking=True,
                timeout=wait_sec,
                busy_message=f"另一个 dws 命令正在执行（等待超过 {int(wait_sec)}s）",
            )
            cm.__enter__()
        except RuntimeError as exc:
            raise DwsError(
                str(exc) or "dws 命令锁繁忙，请稍后重试",
                code=1,
                category="api",
                reason="dws_busy",
                retryable=True,
            ) from exc
        try:
            yield
        finally:
            cm.__exit__(*sys.exc_info())

    def _exec_dws_unlocked(
        self,
        service: str,
        subcommand: str,
        args: list[str] | None = None,
        *,
        profile: str = "",
        timeout_sec: int | None = None,
        cwd: Path | None = None,
    ) -> Any:
        extra = [str(a) for a in (args or [])]
        _validate_readonly_command(service, subcommand, extra)
        bin_path = self._resolve_bin_or_raise()
        eff_timeout = max(5, int(timeout_sec or self.default_timeout_sec))

        cmd = _build_dws_argv(bin_path, [service, subcommand, *extra, "--format", "json", "--timeout", str(eff_timeout)])
        prof = str(profile or "").strip()
        if prof and not (service == "profile" and subcommand == "list"):
            cmd.extend(["--profile", prof])

        eff_cwd = cwd if cwd is not None else self.binary_manager.dws_home
        try:
            proc = self._subprocess_run(
                cmd,
                capture_output=True,
                text=True,
                timeout=eff_timeout + 10,
                cwd=str(eff_cwd),
                env=self._build_env(),
                stdin=subprocess.DEVNULL,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DwsError(
                f"dws {service} {subcommand} 执行超时（>{eff_timeout}s）",
                code=124,
                category="api",
                reason="timeout",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise DwsError(f"启动 dws 失败: {exc}", category="internal") from exc

        if int(proc.returncode) != 0:
            raise _parse_dws_error(proc.stderr or "", proc.stdout or "", int(proc.returncode))

        out = (proc.stdout or "").strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except ValueError as exc:
            raise DwsError(
                f"dws 返回非 JSON 内容: {out[:240]}",
                category="internal",
                reason="invalid_json",
            ) from exc

    def _exec_auth_logout_unlocked(
        self,
        bin_path: str,
        *,
        profile: str = "",
        all_accounts: bool = False,
        timeout_sec: int = 20,
    ) -> None:
        """Execute strictly `auth logout` under an already-held `.dws.cmd.lock`."""
        cmd = _build_dws_argv(bin_path, ["auth", "logout", "--format", "json"])
        prof = str(profile or "").strip()
        if prof and not all_accounts:
            cmd.extend(["--profile", prof])
        try:
            proc = self._subprocess_run(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(5, int(timeout_sec)),
                cwd=str(self.binary_manager.dws_home),
                env=self._build_env(),
                stdin=subprocess.DEVNULL,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DwsError(f"退出钉钉登录失败: {exc}", category="internal") from exc
        if int(proc.returncode) != 0:
            raise _parse_dws_error(proc.stderr or "", proc.stdout or "", int(proc.returncode))

    def run_json(
        self,
        service: str,
        subcommand: str,
        args: list[str] | None = None,
        *,
        profile: str = "",
        timeout_sec: int | None = None,
        cwd: Path | None = None,
    ) -> Any:
        extra = [str(a) for a in (args or [])]
        _validate_readonly_command(service, subcommand, extra)
        self._resolve_bin_or_raise()
        eff_timeout = max(5, int(timeout_sec or self.default_timeout_sec))
        with self._cmd_lock(eff_timeout):
            return self._exec_dws_unlocked(
                service,
                subcommand,
                extra,
                profile=profile,
                timeout_sec=eff_timeout,
                cwd=cwd,
            )

    def run_in_stage_dir(
        self,
        service: str,
        subcommand: str,
        args_builder: Callable[[str], list[str]],
        *,
        rel_output: str,
        profile: str = "",
        timeout_sec: int = 120,
    ) -> tuple[Any, Path, list[Path]]:
        """Execute a read-only download/export inside an isolated relative-path stage directory.

        Returns ``(parsed_json, stage_dir, validated_files)``. Caller is responsible for
        removing ``stage_dir`` when finished (use ``try ... finally: shutil.rmtree``).
        """
        rel_clean = str(rel_output or "").strip()
        if not rel_clean or rel_clean.startswith("/") or ".." in Path(rel_clean).parts:
            raise DwsWriteBlockedError(f"Unsafe stage relative output path: {rel_clean!r}")

        self.binary_manager.ensure_dirs()
        stage_dir = (self.binary_manager.stage_root / f"job-{uuid.uuid4().hex}").resolve()
        stage_dir.mkdir(parents=True, exist_ok=False)
        try:
            extra_args = [str(a) for a in args_builder(rel_clean)]
            _validate_readonly_command(service, subcommand, extra_args)
            self._resolve_bin_or_raise()
            eff_timeout = max(5, int(timeout_sec))
            with self._cmd_lock(eff_timeout):
                res = self._exec_dws_unlocked(
                    service,
                    subcommand,
                    extra_args,
                    profile=profile,
                    timeout_sec=eff_timeout,
                    cwd=stage_dir,
                )
            found_files: list[Path] = []
            for p in stage_dir.rglob("*"):
                if p.is_symlink():
                    raise DwsWriteBlockedError(f"Symlink rejected inside dws stage directory: {p.name}")
                if not p.is_file():
                    continue
                resolved = p.resolve()
                try:
                    resolved.relative_to(stage_dir)
                except ValueError as exc:
                    raise DwsWriteBlockedError(f"Path traversal detected inside dws stage directory: {p}") from exc
                sz = resolved.stat().st_size
                if sz > self.max_stage_file_bytes:
                    raise DwsError(
                        f"下载文件 {p.name} 超过上限（{sz} > {self.max_stage_file_bytes} 字节）",
                        category="validation",
                        reason="file_too_large",
                    )
                found_files.append(resolved)
            return res, stage_dir, found_files
        except Exception:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise


def _parse_profiles_payload(payload: Any) -> list[dict[str, Any]]:
    raw_list: list[Any] = []
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        for key in ("profiles", "accounts", "items", "data"):
            cand = payload.get(key)
            if isinstance(cand, list):
                raw_list = cand
                break
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        corp_id = str(item.get("corpId") or item.get("corp_id") or "").strip()
        user_id = str(item.get("userId") or item.get("user_id") or "").strip()
        profile_sel = str(item.get("profile") or "").strip()
        if not profile_sel and corp_id and user_id:
            profile_sel = f"{corp_id}:{user_id}"
        if not profile_sel:
            continue
        if "tokenValid" in item:
            token_valid = bool(item.get("tokenValid"))
        elif "token_valid" in item:
            token_valid = bool(item.get("token_valid"))
        else:
            st_val = str(item.get("status") or "").strip().lower()
            token_valid = st_val not in {"expired", "invalid", "revoked"}
        out.append(
            {
                "profile": profile_sel,
                "corp_id": corp_id,
                "corp_name": str(item.get("corpName") or item.get("corp_name") or corp_id).strip(),
                "user_id": user_id,
                "user_name": str(item.get("userName") or item.get("user_name") or user_id).strip(),
                "is_current": bool(item.get("isCurrent") or item.get("is_current")),
                "is_org_current": bool(item.get("isOrgCurrent") or item.get("is_org_current")),
                "token_valid": token_valid,
                "region": str(item.get("region") or "").strip() or "cn",
            }
        )
    return out


def compute_needs_profile_pick(profiles: list[dict[str, Any]], active_profile: str = "") -> bool:
    if not profiles:
        return False
    if active_profile and any(p.get("profile") == active_profile for p in profiles):
        return False
    if len(profiles) == 1:
        return False
    org_ids = {p.get("corp_id") or p.get("corp_name") for p in profiles}
    if len(org_ids) > 1:
        return True
    org_currents = [p for p in profiles if p.get("is_org_current")]
    return len(org_currents) != 1


def _extract_device_prompt(lines: list[str]) -> tuple[str, str, int]:
    uri = ""
    user_code = ""
    expires_in = DEFAULT_LOGIN_EXPIRES_SEC
    for line in lines:
        s = (line or "").strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            u = str(
                obj.get("verification_uri_complete")
                or obj.get("verificationUriComplete")
                or obj.get("verification_uri")
                or obj.get("verificationUri")
                or obj.get("auth_url")
                or obj.get("url")
                or ""
            ).strip()
            if u.startswith(("http://", "https://")) and not uri:
                uri = u
            c = str(obj.get("user_code") or obj.get("userCode") or obj.get("code") or "").strip()
            if c and not user_code:
                user_code = c
            exp = obj.get("expires_in") or obj.get("expiresIn")
            if exp is not None:
                try:
                    expires_in = max(30, int(exp))
                except (TypeError, ValueError):
                    pass
            continue
        if not uri:
            m_url = _URL_RE.search(s)
            if m_url:
                uri = m_url.group(0).rstrip(".,;:")
        if not user_code:
            m_code = _USER_CODE_RE.search(s)
            if m_code:
                user_code = m_code.group(1).strip()
        m_exp = _EXPIRES_RE.search(s)
        if m_exp:
            try:
                expires_in = max(30, int(m_exp.group(1) or m_exp.group(2)))
            except (ValueError, TypeError):
                pass
    return uri, user_code, expires_in


class DingTalkLoginManager:
    """Single-active login session controller for device-flow & optional loopback OAuth."""

    def __init__(
        self,
        binary_manager: DwsBinaryManager,
        runner: DwsReadOnlyRunner,
        *,
        popen_factory: Callable[..., Any] | None = None,
        register_atexit: bool = True,
    ) -> None:
        self.binary_manager = binary_manager
        self.runner = runner
        self._popen_factory = popen_factory or subprocess.Popen
        self._lock = threading.Lock()
        self._active_proc: Any = None
        self._active_session_id: str = ""
        self._sessions: dict[str, dict[str, Any]] = {}
        self._watchdog_timer: threading.Timer | None = None
        if register_atexit:
            atexit.register(self.shutdown)

    @contextlib.contextmanager
    def _login_lock(self) -> Iterator[None]:
        cfg_dir = self.binary_manager.dws_cfg_dir
        cfg_dir.mkdir(parents=True, exist_ok=True)
        lock_path = cfg_dir / LOGIN_LOCK_FILENAME
        with file_lock(
            lock_path,
            blocking=True,
            timeout=LOGIN_LOCK_TIMEOUT_SEC,
            busy_message="dws 登录状态锁繁忙",
        ):
            yield

    def _build_env(self, *, intl: bool = False, lang: str = "zh") -> dict[str, str]:
        self.binary_manager.ensure_dirs()
        return _build_isolated_dws_env(self.binary_manager.dws_home, intl=intl, lang=lang)

    def _cancel_timer_locked(self) -> None:
        if self._watchdog_timer is not None:
            try:
                self._watchdog_timer.cancel()
            except Exception:
                pass
            self._watchdog_timer = None

    def _kill_active_locked(self) -> Any:
        proc = self._active_proc
        self._active_proc = None
        self._cancel_timer_locked()
        if self._active_session_id and self._active_session_id in self._sessions:
            prev = self._sessions[self._active_session_id]
            if prev.get("state") in {"STARTING", "WAITING_SCAN"}:
                prev["state"] = "CANCELLED"
                prev["error"] = "登录会话已取消或被新请求替代"
        return proc

    def _fetch_profiles_safe(self) -> list[dict[str, Any]]:
        try:
            payload = self.runner.run_json("profile", "list", [], timeout_sec=15)
            return _parse_profiles_payload(payload)
        except Exception:
            return []

    def start_login(
        self,
        *,
        mode: str = "device",
        intl: bool = False,
        lang: str = "zh",
        remote_client: bool = False,
        active_profile_hint: str = "",
    ) -> dict[str, Any]:
        bin_path, _ = self.binary_manager.resolve_binary()
        if not bin_path:
            raise DwsError("尚未安装 dws-cli，请先安装后再扫码登录", category="discovery", reason="dws_missing")

        req_mode = str(mode or "device").strip().lower()
        if req_mode not in {"device", "loopback"}:
            req_mode = "device"
        mode_forced = False
        if remote_client and req_mode == "loopback":
            req_mode = "device"
            mode_forced = True

        cmd = _build_dws_argv(bin_path, ["auth", "login", "--recommend", "--format", "json"])
        if req_mode == "device":
            cmd.extend(["--device", "--no-browser"])
        if intl:
            cmd.append("--intl")

        session_id = uuid.uuid4().hex[:16]
        now = time.time()
        dws_cfg_dir = self.binary_manager.dws_cfg_dir
        with self._login_lock():
            with self._lock:
                disk = _read_auth_state_unlocked(dws_cfg_dir)
                old_proc = self._kill_active_locked()
                old_pid = disk.get("active_pid")
                old_pgid = disk.get("active_pgid")
                if disk["state"] == "LOGIN_IN_PROGRESS":
                    prev_state = str(disk["prev_state"])
                    prev_revoked = list(disk["prev_revoked_profiles"])
                else:
                    prev_state = str(disk["state"])
                    prev_revoked = list(disk["revoked_profiles"])
                session_epoch = int(disk["auth_epoch"]) + 1
                self._sessions[session_id] = {
                    "session_id": session_id,
                    "session_epoch": session_epoch,
                    "stale_epoch": False,
                    "mode_used": req_mode,
                    "mode_forced": mode_forced,
                    "intl": bool(intl),
                    "state": "STARTING",
                    "verification_uri": "",
                    "user_code": "",
                    "qr_svg_data_uri": "",
                    "pat_auth_uri": "",
                    "pat_user_code": "",
                    "pat_message": "",
                    "pat_qr_svg_data_uri": "",
                    "expires_at": int(now + DEFAULT_LOGIN_EXPIRES_SEC),
                    "profiles": [],
                    "needs_profile_pick": False,
                    "error": "",
                    "_lines": [],
                }
                self._active_session_id = session_id
                disk["auth_epoch"] = session_epoch
                disk["state"] = "LOGIN_IN_PROGRESS"
                disk["prev_state"] = prev_state
                disk["prev_revoked_profiles"] = prev_revoked
                disk["active_pid"] = None
                disk["active_pgid"] = None
                disk["active_session_id"] = session_id
                disk["updated_at"] = now
                _write_auth_state_unlocked(dws_cfg_dir, disk)

        if old_proc is not None:
            _terminate_process_group(old_proc)
        if old_pid and (old_proc is None or getattr(old_proc, "pid", None) != old_pid):
            _terminate_pid_group(old_pid, old_pgid)

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "bufsize": 1,
            "cwd": str(self.binary_manager.dws_home),
            "env": self._build_env(intl=intl, lang=lang),
            "stdin": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = self._popen_factory(cmd, **popen_kwargs)
        except OSError as exc:
            with self._login_lock():
                with self._lock:
                    if session_id in self._sessions:
                        self._sessions[session_id]["state"] = "FAILED"
                        self._sessions[session_id]["error"] = apply_secret_scrub(f"启动登录进程失败: {exc}")
                    if self._active_session_id == session_id:
                        self._active_session_id = ""
                    disk = _read_auth_state_unlocked(dws_cfg_dir)
                    if int(disk["auth_epoch"]) == session_epoch:
                        disk["state"] = disk["prev_state"]
                        disk["revoked_profiles"] = list(disk["prev_revoked_profiles"])
                        disk["active_pid"] = None
                        disk["active_pgid"] = None
                        disk["active_session_id"] = ""
                        disk["updated_at"] = time.time()
                        _write_auth_state_unlocked(dws_cfg_dir, disk)
            raise DwsError(f"启动登录进程失败: {exc}", category="internal") from exc

        proc_pid, proc_pgid = _extract_pid_pgid(proc)
        ready_evt = threading.Event()
        with self._login_lock():
            with self._lock:
                disk = _read_auth_state_unlocked(dws_cfg_dir)
                # Handle race where cancel/supersede/logout happened during Popen
                if int(disk["auth_epoch"]) != session_epoch or self._active_session_id != session_id:
                    stale_proc = proc
                    sess = self._sessions.get(session_id)
                    if sess is not None and sess.get("state") in {"STARTING", "WAITING_SCAN"}:
                        sess["state"] = "CANCELLED"
                        sess["stale_epoch"] = True
                        sess["error"] = "登录会话已过期或被注销取消"
                else:
                    self._active_proc = proc
                    stale_proc = None
                    disk["active_pid"] = proc_pid
                    disk["active_pgid"] = proc_pgid
                    disk["updated_at"] = time.time()
                    _write_auth_state_unlocked(dws_cfg_dir, disk)
                    self._schedule_watchdog_locked(session_id, DEFAULT_LOGIN_EXPIRES_SEC, session_epoch=session_epoch)

        if stale_proc is not None:
            _terminate_process_group(stale_proc)
            return self.get_status(session_id)

        def _ingest_line(line: str) -> None:
            clean = (line or "").strip()
            if not clean:
                return
            with self._lock:
                sess = self._sessions.get(session_id)
                if not sess or sess.get("state") in {"CANCELLED", "EXPIRED", "FAILED", "AUTHENTICATED", "PAT_PENDING"}:
                    return
                sess["_lines"].append(clean)
                uri, code, exp_sec = _extract_device_prompt(sess["_lines"])
                updated_uri = False
                if uri and not sess["verification_uri"]:
                    sess["verification_uri"] = uri
                    updated_uri = True
                if code and not sess["user_code"]:
                    sess["user_code"] = code
                if exp_sec and exp_sec != DEFAULT_LOGIN_EXPIRES_SEC:
                    sess["expires_at"] = int(time.time() + exp_sec)
                    self._schedule_watchdog_locked(session_id, exp_sec, session_epoch=session_epoch)
                if updated_uri:
                    try:
                        sess["qr_svg_data_uri"] = render_qr_svg_data_uri(uri, module_px=6, border=4)
                    except ValueError:
                        sess["qr_svg_data_uri"] = ""
                    sess["state"] = "WAITING_SCAN"
                    ready_evt.set()
                elif code and sess["state"] == "STARTING":
                    sess["state"] = "WAITING_SCAN"

        def _read_pipe(pipe: Any) -> None:
            if pipe is None:
                return
            try:
                for line in iter(pipe.readline, ""):
                    _ingest_line(line)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    pipe.close()
                except OSError:
                    pass

        def _monitor() -> None:
            t_out = threading.Thread(target=_read_pipe, args=(getattr(proc, "stdout", None),), daemon=True)
            t_err = threading.Thread(target=_read_pipe, args=(getattr(proc, "stderr", None),), daemon=True)
            t_out.start()
            t_err.start()
            rc = proc.wait()
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)

            # Fence BEFORE calling _fetch_profiles_safe()
            try:
                with self._login_lock():
                    with self._lock:
                        disk_pre = _read_auth_state_unlocked(dws_cfg_dir)
                        pre_stale = (
                            int(disk_pre["auth_epoch"]) != session_epoch
                            or disk_pre["state"] == "LOGGED_OUT"
                        )
                        sess_pre = self._sessions.get(session_id)
                        if pre_stale or (sess_pre is not None and sess_pre.get("state") in {"CANCELLED", "EXPIRED"}):
                            if self._active_proc is proc:
                                self._active_proc = None
                                self._cancel_timer_locked()
                            if self._active_session_id == session_id:
                                self._active_session_id = ""
                            if pre_stale and sess_pre is not None and sess_pre.get("state") in {"STARTING", "WAITING_SCAN"}:
                                sess_pre["state"] = "CANCELLED"
                                sess_pre["stale_epoch"] = True
                                sess_pre["error"] = "登录会话已过期或被注销取消"
                            ready_evt.set()
                            return
                        captured_lines = list(sess_pre.get("_lines") or []) if sess_pre else []
            except OSError:
                ready_evt.set()
                return

            pat_info = _extract_pat_pending(captured_lines)
            profiles = self._fetch_profiles_safe()

            # Fence again BEFORE committing final state
            with self._login_lock():
                with self._lock:
                    if self._active_proc is proc:
                        self._active_proc = None
                        self._cancel_timer_locked()
                    if self._active_session_id == session_id:
                        self._active_session_id = ""
                    disk = _read_auth_state_unlocked(dws_cfg_dir)
                    sess = self._sessions.get(session_id)
                    epoch_ok = (
                        int(disk["auth_epoch"]) == session_epoch
                        and disk["state"] != "LOGGED_OUT"
                    )
                    if not epoch_ok:
                        if sess is not None and sess.get("state") in {"STARTING", "WAITING_SCAN"}:
                            sess["state"] = "CANCELLED"
                            sess["stale_epoch"] = True
                            sess["error"] = "登录会话已过期或被注销取消"
                        ready_evt.set()
                        return
                    if sess is not None and sess.get("state") in {"STARTING", "WAITING_SCAN"}:
                        if disk["state"] != "LOGIN_IN_PROGRESS" or disk.get("active_session_id") not in {"", session_id}:
                            sess["state"] = "CANCELLED"
                            sess["stale_epoch"] = True
                            sess["error"] = "登录会话已取消或被新请求替代"
                            ready_evt.set()
                            return
                        if pat_info is not None:
                            pat_uri = str(pat_info.get("uri") or "")
                            pat_qr = ""
                            if pat_uri:
                                try:
                                    pat_qr = render_qr_svg_data_uri(pat_uri, module_px=5, border=4)
                                except ValueError:
                                    pat_qr = ""
                            sess["state"] = "PAT_PENDING"
                            sess["pat_auth_uri"] = pat_uri
                            sess["pat_user_code"] = str(pat_info.get("user_code") or "")
                            sess["pat_message"] = str(pat_info.get("message") or "账号已登录，请确认数据访问权限")
                            sess["pat_qr_svg_data_uri"] = pat_qr
                            sess["profiles"] = profiles
                            sess["needs_profile_pick"] = compute_needs_profile_pick(profiles, active_profile_hint)
                            sess["error"] = ""
                            reauthed = {
                                str(p.get("profile") or "").strip()
                                for p in profiles
                                if bool(p.get("token_valid", True)) and str(p.get("profile") or "").strip()
                            }
                            new_revoked = [rp for rp in disk["revoked_profiles"] if rp not in reauthed]
                            disk["state"] = "ACTIVE"
                            disk["logged_out_all"] = False
                            disk["revoked_profiles"] = new_revoked
                            disk["prev_state"] = "ACTIVE"
                            disk["prev_revoked_profiles"] = list(new_revoked)
                            disk["active_pid"] = None
                            disk["active_pgid"] = None
                            disk["active_session_id"] = ""
                            disk["updated_at"] = time.time()
                            _write_auth_state_unlocked(dws_cfg_dir, disk)
                        elif rc == 0:
                            sess["state"] = "AUTHENTICATED"
                            sess["profiles"] = profiles
                            sess["needs_profile_pick"] = compute_needs_profile_pick(profiles, active_profile_hint)
                            reauthed = {
                                str(p.get("profile") or "").strip()
                                for p in profiles
                                if bool(p.get("token_valid", True)) and str(p.get("profile") or "").strip()
                            }
                            new_revoked = [rp for rp in disk["revoked_profiles"] if rp not in reauthed]
                            disk["state"] = "ACTIVE"
                            disk["logged_out_all"] = False
                            disk["revoked_profiles"] = new_revoked
                            disk["prev_state"] = "ACTIVE"
                            disk["prev_revoked_profiles"] = list(new_revoked)
                            disk["active_pid"] = None
                            disk["active_pgid"] = None
                            disk["active_session_id"] = ""
                            disk["updated_at"] = time.time()
                            _write_auth_state_unlocked(dws_cfg_dir, disk)
                        else:
                            joined = " ".join(sess["_lines"][-3:])
                            sess["state"] = "FAILED"
                            if profiles:
                                sess["profiles"] = profiles
                                sess["needs_profile_pick"] = compute_needs_profile_pick(profiles, active_profile_hint)
                                sess["error"] = apply_secret_scrub(
                                    "账号登录可能已完成，但后续授权步骤中断；请点击「刷新」确认状态。"
                                )
                            else:
                                sess["error"] = apply_secret_scrub(joined or f"登录进程异常退出 (code={rc})")
                            disk["state"] = disk["prev_state"]
                            disk["revoked_profiles"] = list(disk["prev_revoked_profiles"])
                            disk["active_pid"] = None
                            disk["active_pgid"] = None
                            disk["active_session_id"] = ""
                            disk["updated_at"] = time.time()
                            _write_auth_state_unlocked(dws_cfg_dir, disk)
            ready_evt.set()

        threading.Thread(target=_monitor, name=f"wctx-dws-login-{session_id}", daemon=True).start()
        ready_evt.wait(timeout=3.0)
        return self.get_status(session_id)

    def _schedule_watchdog_locked(self, session_id: str, expires_in: int, *, session_epoch: int) -> None:
        self._cancel_timer_locked()
        delay = min(max(30, int(expires_in) + 15), MAX_LOGIN_WATCHDOG_SEC)
        dws_cfg_dir = self.binary_manager.dws_cfg_dir

        def _on_expire() -> None:
            proc_to_kill: Any = None
            old_pid: int | None = None
            old_pgid: int | None = None
            with self._login_lock():
                with self._lock:
                    sess = self._sessions.get(session_id)
                    if sess and sess.get("state") in {"STARTING", "WAITING_SCAN"}:
                        sess["state"] = "EXPIRED"
                        sess["error"] = "二维码已过期，请重新生成"
                    if self._active_session_id == session_id:
                        proc_to_kill = self._active_proc
                        self._active_proc = None
                        self._active_session_id = ""
                    disk = _read_auth_state_unlocked(dws_cfg_dir)
                    if int(disk["auth_epoch"]) == session_epoch and disk.get("active_session_id") in {"", session_id}:
                        old_pid = disk.get("active_pid")
                        old_pgid = disk.get("active_pgid")
                        disk["active_pid"] = None
                        disk["active_pgid"] = None
                        disk["active_session_id"] = ""
                        if disk["state"] == "LOGIN_IN_PROGRESS":
                            disk["state"] = disk["prev_state"]
                            disk["revoked_profiles"] = list(disk["prev_revoked_profiles"])
                        disk["updated_at"] = time.time()
                        _write_auth_state_unlocked(dws_cfg_dir, disk)
            if proc_to_kill is not None:
                _terminate_process_group(proc_to_kill)
            if old_pid and (proc_to_kill is None or getattr(proc_to_kill, "pid", None) != old_pid):
                _terminate_pid_group(old_pid, old_pgid)

        timer = threading.Timer(delay, _on_expire)
        timer.daemon = True
        self._watchdog_timer = timer
        timer.start()

    def get_status(self, session_id: str) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        dws_cfg_dir = self.binary_manager.dws_cfg_dir
        with self._login_lock():
            with self._lock:
                sess = self._sessions.get(sid)
                if sess is None:
                    raise KeyError(f"Login session not found: {sid}")
                disk = _read_auth_state_unlocked(dws_cfg_dir)
                sess_epoch = int(sess.get("session_epoch") or 0)
                disk_epoch = int(disk.get("auth_epoch") or 0)
                disk_state = str(disk.get("state") or "")
                stale_epoch = bool(sess.get("stale_epoch", False))
                state_out = str(sess["state"])
                err_out = str(sess["error"])
                profiles_out = list(sess["profiles"])
                needs_pick = bool(sess["needs_profile_pick"])
                if disk_epoch != sess_epoch or disk_state == "LOGGED_OUT":
                    stale_epoch = True
                    state_out = "CANCELLED"
                    profiles_out = []
                    needs_pick = False
                    if not err_out:
                        err_out = "登录会话已过期或被注销取消"
                return {
                    "session_id": sess["session_id"],
                    "auth_epoch": sess_epoch,
                    "stale_epoch": stale_epoch,
                    "mode_used": sess["mode_used"],
                    "mode_forced": sess["mode_forced"],
                    "intl": sess["intl"],
                    "state": state_out,
                    "verification_uri": sess["verification_uri"],
                    "user_code": sess["user_code"],
                    "qr_svg_data_uri": sess["qr_svg_data_uri"],
                    "pat_auth_uri": sess["pat_auth_uri"],
                    "pat_user_code": sess["pat_user_code"],
                    "pat_message": sess["pat_message"],
                    "pat_qr_svg_data_uri": sess["pat_qr_svg_data_uri"],
                    "expires_at": sess["expires_at"],
                    "profiles": profiles_out,
                    "needs_profile_pick": needs_pick,
                    "error": err_out,
                }

    def current_state(self) -> str:
        with self._lock:
            sid = self._active_session_id
            if not sid or sid not in self._sessions:
                return "IDLE"
            return str(self._sessions[sid].get("state") or "IDLE")

    def cancel_login(self, session_id: str) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        dws_cfg_dir = self.binary_manager.dws_cfg_dir
        proc_to_kill: Any = None
        old_pid: int | None = None
        old_pgid: int | None = None
        with self._login_lock():
            with self._lock:
                sess = self._sessions.get(sid)
                if sess is None:
                    raise KeyError(f"Login session not found: {sid}")
                sess_epoch = int(sess.get("session_epoch") or 0)
                if sess.get("state") in {"STARTING", "WAITING_SCAN"}:
                    sess["state"] = "CANCELLED"
                    sess["error"] = "用户已取消登录"
                if self._active_session_id == sid:
                    proc_to_kill = self._active_proc
                    self._active_proc = None
                    self._active_session_id = ""
                    self._cancel_timer_locked()
                disk = _read_auth_state_unlocked(dws_cfg_dir)
                if int(disk["auth_epoch"]) == sess_epoch and disk.get("active_session_id") in {"", sid}:
                    old_pid = disk.get("active_pid")
                    old_pgid = disk.get("active_pgid")
                    disk["active_pid"] = None
                    disk["active_pgid"] = None
                    disk["active_session_id"] = ""
                    if disk["state"] == "LOGIN_IN_PROGRESS":
                        disk["state"] = disk["prev_state"]
                        disk["revoked_profiles"] = list(disk["prev_revoked_profiles"])
                    disk["updated_at"] = time.time()
                    _write_auth_state_unlocked(dws_cfg_dir, disk)
                state_out = str(sess["state"])
        if proc_to_kill is not None:
            _terminate_process_group(proc_to_kill)
        if old_pid and (proc_to_kill is None or getattr(proc_to_kill, "pid", None) != old_pid):
            _terminate_pid_group(old_pid, old_pgid)
        return {"ok": True, "session_id": sid, "state": state_out, "auth_epoch": sess_epoch}

    def logout(self, *, profile: str = "", all_accounts: bool = False) -> dict[str, Any]:
        prof = str(profile or "").strip()
        is_logout_all = bool(all_accounts or not prof)
        bin_path, _ = self.binary_manager.resolve_binary()
        dws_cfg_dir = self.binary_manager.dws_cfg_dir
        old_proc: Any = None
        old_pid: int | None = None
        old_pgid: int | None = None
        with self._login_lock():
            with self._lock:
                disk = _read_auth_state_unlocked(dws_cfg_dir)
                logout_epoch = int(disk["auth_epoch"]) + 1
                old_proc = self._kill_active_locked()
                self._active_session_id = ""
                old_pid = disk.get("active_pid")
                old_pgid = disk.get("active_pgid")
                for sess in self._sessions.values():
                    if int(sess.get("session_epoch") or 0) < logout_epoch:
                        if sess.get("state") in {"STARTING", "WAITING_SCAN"}:
                            sess["state"] = "CANCELLED"
                            sess["error"] = "登录会话已取消或被注销"
                        sess["stale_epoch"] = True
                new_revoked = list(disk.get("revoked_profiles") or [])
                if not is_logout_all and prof not in new_revoked:
                    new_revoked.append(prof)
                pre_state = "LOGGED_OUT" if is_logout_all else "LOGOUT_PARTIAL"
                disk["auth_epoch"] = logout_epoch
                disk["state"] = pre_state
                disk["revoked_profiles"] = new_revoked
                disk["logged_out_all"] = is_logout_all
                disk["prev_state"] = pre_state
                disk["prev_revoked_profiles"] = list(new_revoked)
                disk["active_pid"] = None
                disk["active_pgid"] = None
                disk["active_session_id"] = ""
                disk["updated_at"] = time.time()
                _write_auth_state_unlocked(dws_cfg_dir, disk)

        if old_proc is not None:
            _terminate_process_group(old_proc)
        if old_pid and (old_proc is None or getattr(old_proc, "pid", None) != old_pid):
            _terminate_pid_group(old_pid, old_pgid)

        if not bin_path:
            final_state = pre_state
            with self._login_lock():
                disk = _read_auth_state_unlocked(dws_cfg_dir)
                if int(disk["auth_epoch"]) == logout_epoch:
                    final_state = "LOGGED_OUT"
                    disk["state"] = "LOGGED_OUT"
                    disk["logged_out_all"] = True
                    disk["prev_state"] = "LOGGED_OUT"
                    disk["updated_at"] = time.time()
                    _write_auth_state_unlocked(dws_cfg_dir, disk)
                else:
                    final_state = str(disk["state"])
            return {"ok": True, "auth_epoch": logout_epoch, "profiles": [], "state": final_state}

        rem_profiles: list[dict[str, Any]] = []
        profiles_ok = False
        with self.runner._cmd_lock(20):
            self.runner._exec_auth_logout_unlocked(
                bin_path,
                profile=prof,
                all_accounts=is_logout_all,
                timeout_sec=20,
            )
            try:
                pl_payload = self.runner._exec_dws_unlocked("profile", "list", [], timeout_sec=15)
                rem_profiles = _parse_profiles_payload(pl_payload)
                profiles_ok = True
            except Exception:
                rem_profiles = []
                profiles_ok = False

        final_state = pre_state
        with self._login_lock():
            with self._lock:
                disk = _read_auth_state_unlocked(dws_cfg_dir)
                if int(disk["auth_epoch"]) == logout_epoch:
                    disk_revoked = set(disk.get("revoked_profiles") or [])
                    has_valid_rem = profiles_ok and any(
                        bool(p.get("token_valid", True)) and str(p.get("profile") or "").strip() not in disk_revoked
                        for p in rem_profiles
                    )
                    if is_logout_all or (profiles_ok and not has_valid_rem):
                        final_state = "LOGGED_OUT"
                        disk["state"] = "LOGGED_OUT"
                        disk["logged_out_all"] = True
                    elif has_valid_rem:
                        final_state = "ACTIVE"
                        disk["state"] = "ACTIVE"
                        disk["logged_out_all"] = False
                    else:
                        final_state = "LOGOUT_PARTIAL"
                        disk["state"] = "LOGOUT_PARTIAL"
                        disk["logged_out_all"] = False
                    disk["prev_state"] = final_state
                    disk["prev_revoked_profiles"] = list(disk.get("revoked_profiles") or [])
                    disk["updated_at"] = time.time()
                    _write_auth_state_unlocked(dws_cfg_dir, disk)
                else:
                    final_state = str(disk["state"])

        return {"ok": True, "auth_epoch": logout_epoch, "profiles": rem_profiles, "state": final_state}

    def shutdown(self) -> None:
        dws_cfg_dir = self.binary_manager.dws_cfg_dir
        old_pid: int | None = None
        old_pgid: int | None = None
        try:
            with self._login_lock():
                with self._lock:
                    sid = self._active_session_id
                    sess_epoch = int(self._sessions.get(sid, {}).get("session_epoch") or 0) if sid else 0
                    proc = self._kill_active_locked()
                    self._active_session_id = ""
                    if sid and sess_epoch:
                        disk = _read_auth_state_unlocked(dws_cfg_dir)
                        if int(disk["auth_epoch"]) == sess_epoch and disk.get("active_session_id") in {"", sid}:
                            old_pid = disk.get("active_pid")
                            old_pgid = disk.get("active_pgid")
                            disk["active_pid"] = None
                            disk["active_pgid"] = None
                            disk["active_session_id"] = ""
                            if disk["state"] == "LOGIN_IN_PROGRESS":
                                disk["state"] = disk["prev_state"]
                                disk["revoked_profiles"] = list(disk["prev_revoked_profiles"])
                            disk["updated_at"] = time.time()
                            _write_auth_state_unlocked(dws_cfg_dir, disk)
        except Exception:
            with self._lock:
                proc = self._kill_active_locked()
                self._active_session_id = ""
        if proc is not None:
            _terminate_process_group(proc)
        if old_pid and (proc is None or getattr(proc, "pid", None) != old_pid):
            _terminate_pid_group(old_pid, old_pgid)
