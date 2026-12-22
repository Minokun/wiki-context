"""Self-update manager for Web Control Console deployments (e.g., Linux/DGX).

Desktop sidecar builds continue to use Tauri's signed updater plugin; this
module handles pure-Python Web mode upgrades via GitHub Releases wheel or
clean git fast-forward pulls, followed by an in-place POSIX ``os.execv``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from . import __version__
from .net import ssl_context

GITHUB_REPO = "Minokun/wiki-context"
DEFAULT_LATEST_JSON_URL = (
    f"https://github.com/{GITHUB_REPO}/releases/latest/download/latest.json"
)
DEFAULT_RELEASE_API_URL = (
    f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
)
WHEEL_URL_TEMPLATE = (
    f"https://github.com/{GITHUB_REPO}/releases/download/"
    "v{version}/wiki_context-{version}-py3-none-any.whl"
)
GIT_INSTALL_TEMPLATE = f"git+https://github.com/{GITHUB_REPO}.git@v{{version}}"
DEFAULT_GITHUB_MIRRORS: tuple[str, ...] = (
    "https://edgeone.gh-proxy.org/",
    "https://hk.gh-proxy.org/",
    "https://gh-proxy.org/",
    "https://gh-proxy.com/",
)
MAX_WHEEL_BYTES = 50 * 1024 * 1024

VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.]?([0-9A-Za-z.]+))?$")
_ACTIVE_PHASES = frozenset({"downloading", "installing", "restarting"})


def _github_mirror_prefixes() -> list[str]:
    """Return ordered URL prefixes to try for ``https://github.com/`` downloads."""
    raw = os.environ.get("WCTX_GITHUB_MIRROR", "").strip()
    if raw.lower() in {"none", "0", "false"}:
        return [""]
    if raw:
        norm = raw.rstrip("/") + "/"
        return [norm, ""]
    return ["", *DEFAULT_GITHUB_MIRRORS]


def _apply_github_prefix(url: str, prefix: str) -> str:
    """Prefix ``https://github.com/`` URLs with a mirror; leave other URLs untouched."""
    if not prefix or not url.startswith("https://github.com/"):
        return url
    return f"{prefix}{url}"


def _wheel_candidate_urls(base_wheel_url: str, preferred_url: str = "") -> list[str]:
    """Build a deduplicated ordered list of wheel download URLs for mirror failover."""
    candidates: list[str] = []
    if preferred_url:
        candidates.append(preferred_url)
    for pfx in _github_mirror_prefixes():
        cand = _apply_github_prefix(base_wheel_url, pfx)
        if cand and cand not in candidates:
            candidates.append(cand)
    return candidates


def normalize_version(raw: str) -> str:
    """Validate and normalize a SemVer version string without leading ``v``."""
    text = str(raw or "").strip()
    m = VERSION_RE.match(text)
    if not m:
        raise ValueError(f"Invalid version format: {text!r}")
    return text[1:] if text[:1] in {"v", "V"} else text


def parse_semver(raw: str) -> tuple[int, int, int, int, str]:
    """Parse a version string into a comparable SemVer tuple."""
    norm = normalize_version(raw)
    m = VERSION_RE.match(norm)
    assert m is not None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = m.group(4) or ""
    # Final releases (1) sort strictly after prereleases (0) for the same X.Y.Z.
    return (major, minor, patch, 0 if pre else 1, pre)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if ``latest`` is strictly newer than ``current``."""
    return parse_semver(latest) > parse_semver(current)


def build_restart_argv(
    *,
    host: str,
    port: int,
    config_dir: Path | str,
    allow_remote_admin: bool = False,
    watch_stdin_eof: bool = False,
    extra_vault_specs: dict[str, Path] | None = None,
) -> list[str]:
    """Build explicit CLI arguments for in-place ``python -m wiki_context`` restart."""
    argv = [
        "ui",
        "--host",
        str(host),
        "--port",
        str(int(port)),
        "--config-dir",
        str(config_dir),
        "--no-browser",
    ]
    if allow_remote_admin:
        argv.append("--allow-remote-admin")
    if watch_stdin_eof:
        argv.append("--watch-stdin-eof")
    for vid, vpath in (extra_vault_specs or {}).items():
        argv.extend(["--vault", f"{vid}={vpath}"])
    return argv


def _has_externally_managed(pkg_parent: Path, prefix: Path) -> bool:
    if prefix != Path(getattr(sys, "base_prefix", sys.prefix)):
        return False
    candidates = [
        pkg_parent.parent / "EXTERNALLY-MANAGED",
        pkg_parent / "EXTERNALLY-MANAGED",
        prefix / "EXTERNALLY-MANAGED",
    ]
    lib_dir = prefix / "lib"
    if lib_dir.is_dir():
        for child in lib_dir.iterdir():
            if child.name.startswith("python"):
                candidates.append(child / "EXTERNALLY-MANAGED")
    return any(c.is_file() for c in candidates)


def _probe_pip_available(executable: str) -> bool:
    try:
        res = subprocess.run(
            [executable, "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            shell=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _is_git_worktree_dirty(repo_root: Path, git_bin: str) -> bool | None:
    try:
        res = subprocess.run(
            [git_bin, "-C", str(repo_root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
            shell=False,
        )
        if res.returncode != 0:
            return None
        return bool(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return None


def _classify_python_install(executable: str, pkg_parent: Path) -> str:
    exe_l = executable.lower()
    parent_l = str(pkg_parent).lower()
    if "pipx" in exe_l or "pipx" in parent_l:
        return "pipx"
    if "/uv/tools/" in exe_l or "\\uv\\tools\\" in exe_l or "/uv/tools/" in parent_l or "\\uv\\tools\\" in parent_l:
        return "uv_tool"
    if Path(sys.prefix).resolve() != Path(getattr(sys, "base_prefix", sys.prefix)).resolve():
        return "venv"
    return "pip"


def detect_install_environment(
    *,
    sidecar: bool = False,
    package_file: Path | None = None,
    executable: str | None = None,
    platform_os_name: str | None = None,
) -> dict[str, Any]:
    """Detect how wiki-context is installed and whether Web auto-update is allowed."""
    eff_os = platform_os_name or os.name
    can_restart = eff_os == "posix"
    exe = executable or sys.executable

    if os.environ.get("WCTX_DISABLE_WEB_UPDATE") == "1":
        return {
            "supported": False,
            "method": "disabled",
            "can_auto_install": False,
            "can_restart": False,
            "reason": "已通过环境变量 WCTX_DISABLE_WEB_UPDATE=1 禁用 Web 自动更新。",
            "manual_command": "",
            "repo_root": "",
            "installer_cmd": [],
        }

    if sidecar or bool(getattr(sys, "frozen", False)):
        return {
            "supported": False,
            "method": "frozen",
            "can_auto_install": False,
            "can_restart": False,
            "reason": "当前为桌面打包模式，请通过桌面端更新通道升级。",
            "manual_command": "",
            "repo_root": "",
            "installer_cmd": [],
        }

    pkg_dir = Path(package_file or __file__).resolve().parent
    # Editable / source checkout: <repo>/src/wiki_context
    if pkg_dir.parent.name == "src":
        repo_root = pkg_dir.parent.parent
        if (repo_root / ".git").exists():
            git_bin = shutil.which("git")
            manual = f"cd {repo_root} && git pull --ff-only"
            if not git_bin:
                return {
                    "supported": True,
                    "method": "git",
                    "can_auto_install": False,
                    "can_restart": can_restart,
                    "reason": "未检测到 git 命令，无法自动拉取代码更新，请手动更新。",
                    "manual_command": manual,
                    "repo_root": str(repo_root),
                    "installer_cmd": [],
                }
            dirty = _is_git_worktree_dirty(repo_root, git_bin)
            if dirty is None:
                return {
                    "supported": True,
                    "method": "git",
                    "can_auto_install": False,
                    "can_restart": can_restart,
                    "reason": "无法读取当前 git 仓库状态，为避免覆盖本地改动已禁用自动拉取。",
                    "manual_command": manual,
                    "repo_root": str(repo_root),
                    "installer_cmd": [],
                }
            if dirty:
                return {
                    "supported": True,
                    "method": "git",
                    "can_auto_install": False,
                    "can_restart": can_restart,
                    "reason": "当前代码目录存在未提交修改，为避免覆盖本地改动已禁用自动拉取，请手动更新。",
                    "manual_command": manual,
                    "repo_root": str(repo_root),
                    "installer_cmd": [],
                }
            return {
                "supported": True,
                "method": "git",
                "can_auto_install": True,
                "can_restart": can_restart,
                "reason": "",
                "manual_command": manual,
                "repo_root": str(repo_root),
                "installer_cmd": [],
            }

    pkg_parent = pkg_dir.parent
    method = _classify_python_install(exe, pkg_parent)
    writable = os.access(pkg_parent, os.W_OK)
    externally_managed = _has_externally_managed(pkg_parent, Path(sys.prefix).resolve())

    if method == "uv_tool":
        manual_cmd = "uv tool upgrade wiki-context"
    elif method == "pipx":
        manual_cmd = "pipx upgrade wiki-context"
    else:
        manual_cmd = f"pip install --upgrade git+https://github.com/{GITHUB_REPO}.git"

    if writable and not externally_managed:
        if _probe_pip_available(exe):
            return {
                "supported": True,
                "method": method,
                "can_auto_install": True,
                "can_restart": can_restart,
                "reason": "",
                "manual_command": manual_cmd,
                "repo_root": "",
                "installer_cmd": [exe, "-m", "pip", "install", "--upgrade"],
            }
        uv_bin = shutil.which("uv")
        if uv_bin:
            return {
                "supported": True,
                "method": method,
                "can_auto_install": True,
                "can_restart": can_restart,
                "reason": "",
                "manual_command": manual_cmd,
                "repo_root": "",
                "installer_cmd": [uv_bin, "pip", "install", "--python", exe, "--upgrade"],
            }
        return {
            "supported": True,
            "method": "readonly",
            "can_auto_install": False,
            "can_restart": can_restart,
            "reason": "当前 Python 环境未安装 pip 或 uv，无法在页面内自动升级，请使用下方命令手动更新。",
            "manual_command": manual_cmd,
            "repo_root": "",
            "installer_cmd": [],
        }

    if externally_managed:
        reason = "当前为系统托管的 Python 环境（EXTERNALLY-MANAGED），请使用下方命令手动更新。"
    else:
        reason = "当前安装目录没有写入权限，无法在页面内自动升级，请使用下方命令手动更新。"
    return {
        "supported": True,
        "method": "readonly",
        "can_auto_install": False,
        "can_restart": can_restart,
        "reason": reason,
        "manual_command": manual_cmd,
        "repo_root": "",
        "installer_cmd": [],
    }


def _open_url(req: urllib.request.Request, timeout: float):
    scheme = urlparse(req.full_url).scheme.lower()
    if scheme == "https":
        return urllib.request.urlopen(req, context=ssl_context(), timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _fetch_json(url: str, *, timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"wiki-context/{__version__}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with _open_url(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        with exc:
            raise
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object from {url}")
    return data


def _probe_wheel_url(url: str, *, timeout: float = 6.0) -> tuple[str, int]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"wiki-context/{__version__}"},
        method="HEAD",
    )
    try:
        with _open_url(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if 200 <= int(status) < 300:
                cl = resp.headers.get("Content-Length")
                try:
                    size = int(cl) if cl else 0
                except ValueError:
                    size = 0
                return url, max(0, size)
    except urllib.error.HTTPError as exc:
        with exc:
            return "", 0
    except (urllib.error.URLError, TimeoutError, OSError):
        return "", 0
    return "", 0


def fetch_latest_release(
    *,
    timeout: float = 10.0,
    latest_json_url: str = DEFAULT_LATEST_JSON_URL,
    release_api_url: str = DEFAULT_RELEASE_API_URL,
    wheel_url_template: str = WHEEL_URL_TEMPLATE,
    probe_wheel: bool = True,
) -> dict[str, Any]:
    """Fetch latest release metadata from ``latest.json`` with mirror and API fallback."""
    version = ""
    date = ""
    notes = ""
    working_prefix = ""
    errors: list[str] = []
    prefixes = _github_mirror_prefixes()
    per_try_timeout = min(timeout, 4.0)

    seen_latest_urls: set[str] = set()
    for pfx in prefixes:
        cand_latest = _apply_github_prefix(latest_json_url, pfx)
        if cand_latest in seen_latest_urls:
            continue
        seen_latest_urls.add(cand_latest)
        try:
            data = _fetch_json(cand_latest, timeout=per_try_timeout)
            raw_ver = str(data.get("version") or "").strip()
            if raw_ver:
                version = normalize_version(raw_ver)
                date = str(data.get("pub_date") or "").strip()
                notes = str(data.get("notes") or "").strip()
                working_prefix = pfx
                break
            errors.append(f"latest.json({cand_latest}) missing version field")
        except Exception as exc:
            errors.append(f"latest.json({pfx or 'direct'}): {exc}")

    if not version:
        try:
            api_data = _fetch_json(release_api_url, timeout=per_try_timeout)
            raw_tag = str(api_data.get("tag_name") or "").strip()
            if not raw_tag:
                raise ValueError("release API missing tag_name")
            version = normalize_version(raw_tag)
            date = str(api_data.get("published_at") or "").strip()
            notes = str(api_data.get("body") or "").strip()
        except Exception as exc:
            errors.append(f"github-api: {exc}")

    if not version:
        raise RuntimeError("Failed to fetch latest release metadata: " + "; ".join(errors))

    wheel_url = ""
    wheel_size = 0
    if probe_wheel and wheel_url_template:
        base_wheel_url = wheel_url_template.format(version=version)
        ordered_prefixes = [working_prefix, *[p for p in prefixes if p != working_prefix]]
        seen_wheel_urls: set[str] = set()
        for pfx in ordered_prefixes:
            cand_wheel = _apply_github_prefix(base_wheel_url, pfx)
            if cand_wheel in seen_wheel_urls:
                continue
            seen_wheel_urls.add(cand_wheel)
            found_url, found_size = _probe_wheel_url(cand_wheel, timeout=min(4.0, timeout))
            if found_url:
                wheel_url = found_url
                wheel_size = found_size
                working_prefix = pfx
                break

    return {
        "version": version,
        "date": date,
        "notes": notes,
        "wheel_url": wheel_url,
        "wheel_size": wheel_size,
        "mirror_prefix": working_prefix,
    }


def _scrub_error(text: str, limit: int = 400) -> str:
    cleaned = str(text or "").strip()
    cleaned = re.sub(r"(gh[pousr]_[A-Za-z0-9_]{12,}|token=[A-Za-z0-9._-]{8,})", "***", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > limit:
        cleaned = "…" + cleaned[-limit:]
    return cleaned


class WebUpdateManager:
    """Thread-safe single-slot updater state machine for the Web Control Console."""

    def __init__(
        self,
        *,
        sidecar: bool = False,
        current_version: str = __version__,
        on_request_restart: Callable[[], None] | None = None,
        latest_json_url: str = DEFAULT_LATEST_JSON_URL,
        release_api_url: str = DEFAULT_RELEASE_API_URL,
        wheel_url_template: str = WHEEL_URL_TEMPLATE,
        cache_ttl_sec: float = 60.0,
        restart_delay_sec: float = 0.6,
        env_detector: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self._sidecar = bool(sidecar)
        self._current_version = normalize_version(current_version)
        self._on_request_restart = on_request_restart
        self._latest_json_url = latest_json_url
        self._release_api_url = release_api_url
        self._wheel_url_template = wheel_url_template
        self._cache_ttl_sec = max(0.0, float(cache_ttl_sec))
        self._restart_delay_sec = max(0.0, float(restart_delay_sec))
        self._env_detector = env_detector or detect_install_environment

        self._lock = threading.Lock()
        self._worker_thread: threading.Thread | None = None
        self._cached_release: dict[str, Any] | None = None
        self._cached_at: float = 0.0

        self._phase = "idle"
        self._target_version = ""
        self._downloaded = 0
        self._total = 0
        self._percent: int | None = None
        self._error = ""
        self._can_restart = os.name == "posix"
        self._message = ""

    def _status_locked(self) -> dict[str, Any]:
        return {
            "phase": self._phase,
            "current_version": self._current_version,
            "target_version": self._target_version,
            "downloaded": self._downloaded,
            "total": self._total,
            "percent": self._percent,
            "error": self._error,
            "can_restart": self._can_restart,
            "message": self._message,
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def join(self, timeout: float = 5.0) -> None:
        """Wait for any active background update thread to finish (primarily for tests)."""
        with self._lock:
            t = self._worker_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def _get_release_cached(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._cached_release is not None
                and (now - self._cached_at) < self._cache_ttl_sec
            ):
                return dict(self._cached_release)

        rel = fetch_latest_release(
            latest_json_url=self._latest_json_url,
            release_api_url=self._release_api_url,
            wheel_url_template=self._wheel_url_template,
            probe_wheel=True,
        )
        with self._lock:
            self._cached_release = dict(rel)
            self._cached_at = time.monotonic()
        return rel

    def check(self, force: bool = False) -> dict[str, Any]:
        env = self._env_detector(sidecar=self._sidecar)
        with self._lock:
            self._can_restart = bool(env.get("can_restart", False))
            phase = self._phase

        if not env.get("supported"):
            return {
                "supported": False,
                "can_auto_install": False,
                "can_restart": False,
                "install_method": str(env.get("method") or "disabled"),
                "reason": str(env.get("reason") or ""),
                "manual_command": str(env.get("manual_command") or ""),
                "current_version": self._current_version,
                "available": False,
                "latest_version": self._current_version,
                "date": "",
                "notes": "",
                "wheel_available": False,
                "status": self.get_status(),
            }

        if phase not in _ACTIVE_PHASES:
            with self._lock:
                if self._phase not in _ACTIVE_PHASES:
                    self._phase = "checking"

        try:
            rel = self._get_release_cached(force=force)
        except Exception:
            with self._lock:
                if self._phase == "checking":
                    self._phase = "idle"
            raise

        latest_ver = str(rel["version"])
        available = is_newer_version(latest_ver, self._current_version)
        with self._lock:
            if self._phase not in _ACTIVE_PHASES:
                self._phase = "available" if available else "idle"
                self._target_version = latest_ver if available else ""
            status = self._status_locked()

        return {
            "supported": True,
            "can_auto_install": bool(env.get("can_auto_install")),
            "can_restart": bool(env.get("can_restart")),
            "install_method": str(env.get("method") or ""),
            "reason": str(env.get("reason") or ""),
            "manual_command": str(env.get("manual_command") or ""),
            "current_version": self._current_version,
            "available": available,
            "latest_version": latest_ver,
            "date": str(rel.get("date") or ""),
            "notes": str(rel.get("notes") or ""),
            "wheel_available": bool(rel.get("wheel_url")),
            "status": status,
        }

    def start_install(
        self,
        *,
        target_version: str = "",
        on_request_restart: Callable[[], None] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if self._phase in _ACTIVE_PHASES:
                return 409, {
                    "error": "更新任务正在进行中，请稍候",
                    "status": self._status_locked(),
                }

        env = self._env_detector(sidecar=self._sidecar)
        if not env.get("supported") or not env.get("can_auto_install"):
            with self._lock:
                self._can_restart = bool(env.get("can_restart", False))
                snap = self._status_locked()
            return 400, {
                "error": str(env.get("reason") or "当前环境不支持一键自动更新"),
                "manual_command": str(env.get("manual_command") or ""),
                "status": snap,
            }

        rel: dict[str, Any] | None = None
        if target_version.strip():
            try:
                ver = normalize_version(target_version)
            except ValueError as exc:
                return 400, {"error": f"无效的目标版本号: {exc}", "status": self.get_status()}
            with self._lock:
                if self._cached_release and self._cached_release.get("version") == ver:
                    rel = dict(self._cached_release)
        else:
            with self._lock:
                if self._cached_release:
                    rel = dict(self._cached_release)
            if rel is None:
                try:
                    rel = self._get_release_cached(force=False)
                except Exception as exc:
                    return 502, {
                        "error": f"无法获取最新版本信息：{_scrub_error(str(exc), 200)}",
                        "status": self.get_status(),
                    }
            ver = str(rel["version"])

        if not is_newer_version(ver, self._current_version):
            return 400, {
                "error": f"当前已是最新版本 v{self._current_version}",
                "status": self.get_status(),
            }

        wheel_url = ""
        mirror_prefix = ""
        if rel is not None and rel.get("version") == ver:
            wheel_url = str(rel.get("wheel_url") or "")
            mirror_prefix = str(rel.get("mirror_prefix") or "")
        elif env.get("method") != "git" and self._wheel_url_template:
            base_cand = self._wheel_url_template.format(version=ver)
            for pfx in _github_mirror_prefixes():
                cand = _apply_github_prefix(base_cand, pfx)
                found_url, _ = _probe_wheel_url(cand, timeout=6.0)
                if found_url:
                    wheel_url = found_url
                    mirror_prefix = pfx
                    break

        restart_cb = on_request_restart if on_request_restart is not None else self._on_request_restart

        with self._lock:
            if self._phase in _ACTIVE_PHASES:
                return 409, {
                    "error": "更新任务正在进行中，请稍候",
                    "status": self._status_locked(),
                }
            self._phase = "downloading"
            self._target_version = ver
            self._downloaded = 0
            self._total = int((rel or {}).get("wheel_size") or 0) if wheel_url else 0
            self._percent = 0
            self._error = ""
            self._can_restart = bool(env.get("can_restart", False))
            self._message = "正在准备下载更新..."
            snap = self._status_locked()
            t = threading.Thread(
                target=self._run_install_worker,
                args=(ver, env, wheel_url, mirror_prefix, restart_cb),
                name="wctx-web-updater",
                daemon=True,
            )
            self._worker_thread = t
            t.start()

        return 202, {"ok": True, "status": snap}

    def _set_state(self, **kwargs: Any) -> None:
        with self._lock:
            for key, val in kwargs.items():
                setattr(self, f"_{key}", val)

    def _download_wheel(
        self,
        url: str,
        dest_dir: Path,
        version: str,
        *,
        timeout: float = 20.0,
    ) -> Path:
        filename = f"wiki_context-{version}-py3-none-any.whl"
        dest_path = dest_dir / filename
        req = urllib.request.Request(
            url,
            headers={"User-Agent": f"wiki-context/{self._current_version}"},
            method="GET",
        )
        downloaded = 0
        total = 0
        try:
            with _open_url(req, timeout=timeout) as resp:
                cl = resp.headers.get("Content-Length")
                try:
                    total = int(cl) if cl else 0
                except ValueError:
                    total = 0
                if total > MAX_WHEEL_BYTES:
                    raise ValueError(f"安装包超过安全大小上限（{MAX_WHEEL_BYTES // (1024 * 1024)} MB）")
                self._set_state(total=total, downloaded=0, percent=0 if total else None)
                with dest_path.open("wb") as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > MAX_WHEEL_BYTES:
                            raise ValueError(f"安装包超过安全大小上限（{MAX_WHEEL_BYTES // (1024 * 1024)} MB）")
                        fh.write(chunk)
                        pct = min(99, int(downloaded * 100 / total)) if total > 0 else None
                        self._set_state(downloaded=downloaded, total=total, percent=pct)
            if downloaded <= 0 or not zipfile.is_zipfile(dest_path):
                raise RuntimeError("下载的安装包已损坏或不是有效的 wheel 文件")
        except Exception as exc:
            dest_path.unlink(missing_ok=True)
            if isinstance(exc, urllib.error.HTTPError):
                with exc:
                    raise
            raise

        self._set_state(downloaded=downloaded, total=total or downloaded, percent=100)
        return dest_path

    def _run_cmd(self, cmd: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
        )
        if res.returncode != 0:
            detail = _scrub_error(res.stderr or res.stdout or f"exit code {res.returncode}")
            raise RuntimeError(detail or f"命令执行失败（退出码 {res.returncode}）")
        return res

    def _run_install_worker(
        self,
        version: str,
        env: dict[str, Any],
        wheel_url: str,
        mirror_prefix: str,
        restart_cb: Callable[[], None] | None,
    ) -> None:
        try:
            method = str(env.get("method") or "")
            if method == "git":
                repo_root = Path(str(env["repo_root"]))
                git_bin = shutil.which("git") or "git"
                self._set_state(phase="downloading", percent=20, message="正在从 GitHub 拉取新版本代码...")
                dirty = _is_git_worktree_dirty(repo_root, git_bin)
                if dirty is not False:
                    raise RuntimeError("当前代码目录存在未提交修改，已取消自动拉取")
                self._run_cmd([git_bin, "-C", str(repo_root), "fetch", "--tags", "origin"], timeout=120.0)
                self._set_state(phase="installing", percent=70, message="正在快进更新本地代码...")
                head_res = subprocess.run(
                    [git_bin, "-C", str(repo_root), "symbolic-ref", "-q", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    shell=False,
                )
                if head_res.returncode == 0 and head_res.stdout.strip():
                    self._run_cmd([git_bin, "-C", str(repo_root), "pull", "--ff-only"], timeout=120.0)
                else:
                    self._run_cmd(
                        [git_bin, "-C", str(repo_root), "checkout", "--detach", f"v{version}"],
                        timeout=120.0,
                    )
            else:
                installer_cmd = list(env["installer_cmd"])
                if wheel_url:
                    self._set_state(phase="downloading", percent=0, message="正在下载预编译安装包...")
                    candidates = (
                        _wheel_candidate_urls(
                            self._wheel_url_template.format(version=version),
                            preferred_url=wheel_url,
                        )
                        if self._wheel_url_template
                        else [wheel_url]
                    )
                    with tempfile.TemporaryDirectory(prefix="wctx-update-") as td:
                        whl_path: Path | None = None
                        dl_errors: list[str] = []
                        for idx, cand_url in enumerate(candidates):
                            try:
                                whl_path = self._download_wheel(cand_url, Path(td), version)
                                break
                            except Exception as exc:
                                dl_errors.append(_scrub_error(str(exc), 160))
                                if idx + 1 < len(candidates):
                                    self._set_state(
                                        phase="downloading",
                                        downloaded=0,
                                        percent=0,
                                        message="当前线路下载超时或失败，正在切换备用镜像重试...",
                                    )
                        if whl_path is None:
                            raise RuntimeError("安装包下载失败：" + "; ".join(dl_errors))
                        self._set_state(phase="installing", percent=100, message="正在安装新版本并准备重启服务...")
                        self._run_cmd([*installer_cmd, str(whl_path)], timeout=180.0)
                else:
                    self._set_state(
                        phase="installing",
                        percent=50,
                        message="正在从 GitHub 源码构建并安装...",
                    )
                    raw_source = GIT_INSTALL_TEMPLATE.format(version=version)
                    source = (
                        f"git+{mirror_prefix}{raw_source[4:]}"
                        if mirror_prefix and raw_source.startswith("git+https://github.com/")
                        else raw_source
                    )
                    self._run_cmd([*installer_cmd, source], timeout=180.0)

            if env.get("can_restart") and restart_cb is not None:
                self._set_state(
                    phase="restarting",
                    percent=100,
                    error="",
                    message="新版本已安装完成，正在重启服务并重新连接...",
                )
                if self._restart_delay_sec > 0:
                    time.sleep(self._restart_delay_sec)
                restart_cb()
            else:
                self._set_state(
                    phase="installed_restart_required",
                    percent=100,
                    error="",
                    message="新版本已安装完成，请手动重启 wiki-context 服务使新版本生效。",
                )
        except Exception as exc:
            self._set_state(
                phase="failed",
                error=_scrub_error(str(exc)),
                message="更新失败，旧版本服务仍在正常运行。",
            )
