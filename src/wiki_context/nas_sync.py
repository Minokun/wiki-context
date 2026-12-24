"""NAS read-only browse & incremental sync engine for wiki-context.

Pure Python standard library only. Supports:
- Synology DSM FileStation API (POST form login, paginated listing, streaming download, logout)
- Generic WebDAV (HTTP Basic Auth, PROPFIND Depth 0/1, streaming GET)
- Automatic protocol detection (probes Synology DSM first, then falls back to WebDAV)

Writes read-only local mirror files into the managed vault's ``sources_root``,
tracks incremental state in ``.nas_sync_state.json`` (never storing credentials),
enforces strict document-extension/size/secret/path-jail guards, deletes stale
mirrors only when traversal is provably complete with zero errors, and
delegates extraction + SQLite FTS5 indexing to ``sync_vault()``.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .config import VaultConfig
from .policy import READABLE_EXTS, SKIP_DIR_NAMES, _is_secret_filename
from .state_lock import atomic_write_json
from .sync import sync_vault
from .time_utils import iso_shanghai

NAS_SYNC_STATE_FILENAME = ".nas_sync_state.json"
DEFAULT_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB per remote file
DEFAULT_MAX_FOLDER_DEPTH = 14
DEFAULT_REQUEST_TIMEOUT = 15.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY = 0.6
_STREAM_CHUNK_BYTES = 64 * 1024
_SYNO_PAGE_SIZE = 500

NAS_SKIP_DIR_NAMES = SKIP_DIR_NAMES | frozenset(
    {
        "@eaDir",
        "#recycle",
        "#snapshot",
        "$RECYCLE.BIN",
        "System Volume Information",
        "Thumbs.db",
    }
)

_SYNO_AUTH_ERRORS: dict[int, str] = {
    400: "账号或密码错误",
    401: "账号已被停用",
    402: "当前账号权限不足",
    403: "账号已开启两步验证（OTP），暂不支持直接密码登录",
    404: "两步验证代码错误",
    406: "必须完成两步验证（OTP）",
    407: "当前 IP 已被 NAS 自动封禁，请在群晖安全设置中解除",
    408: "密码已过期，请先在网页端修改",
    409: "密码即将过期，请先处理",
    410: "必须修改密码后才能登录",
}

_DAV_NS = {"D": "DAV:"}
_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<propfind xmlns="DAV:"><prop>'
    b"<resourcetype/><getcontentlength/><getlastmodified/><getetag/>"
    b"</prop></propfind>"
)


class NasSyncError(RuntimeError):
    """Raised when a NAS API/WebDAV request fails."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "unknown",
        status_code: int = 0,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.status_code = status_code


def is_private_lan_host(host: str) -> bool:
    """Return True if host is localhost or a private/loopback IP address."""
    raw = str(host or "").strip()
    if not raw:
        return False
    # Strip scheme/path if caller passed full URL
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        raw = parsed.hostname or ""
    elif raw.startswith("[") and "]" in raw:
        raw = raw[1 : raw.index("]")]
    elif ":" in raw and raw.count(":") == 1:
        raw = raw.split(":", 1)[0]
    raw = raw.strip("[]").lower()
    if not raw:
        return False
    if raw == "localhost" or raw.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(raw)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        return False


def _encode_url_path(path: str) -> str:
    return urllib.parse.quote(urllib.parse.unquote(path or "/"), safe="/:@!$&'()*+,;=-._~")


def normalize_nas_url(raw_url: str, *, default_port: int = 5000) -> str:
    """Normalize bare host/IP, host:port, or http(s)://host:port/base URL."""
    s = str(raw_url or "").strip()
    if not s:
        raise NasSyncError("请填写 NAS 服务器地址", category="protocol")
    if "://" not in s:
        if "/" in s:
            host_part, rest = s.split("/", 1)
            rest = "/" + rest
        else:
            host_part, rest = s, ""
        has_port = False
        if host_part.startswith("["):
            has_port = "]:" in host_part
        elif ":" in host_part:
            has_port = True
        if not has_port and default_port > 0:
            host_part = f"{host_part}:{default_port}"
        s = f"http://{host_part}{rest}"

    parsed = urllib.parse.urlparse(s)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise NasSyncError(
            f"不支持的协议「{parsed.scheme}」，请使用 http:// 或 https:// 地址（或直接填写内网 IP）",
            category="protocol",
        )
    if not parsed.netloc:
        raise NasSyncError("NAS 服务器地址格式无效，缺少主机名或 IP", category="protocol")
    path = _encode_url_path(parsed.path or "").rstrip("/")
    return urllib.parse.urlunparse((scheme, parsed.netloc, path, "", "", ""))


def _build_ssl_context(insecure_tls: bool) -> ssl.SSLContext:
    if insecure_tls:
        return ssl._create_unverified_context()
    return ssl.create_default_context()


def _sanitize_segment(name: str, fallback: str = "untitled", max_len: int = 120) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", str(name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned in ("", ".", ".."):
        return fallback
    return cleaned[:max_len].rstrip(". ") or fallback


def _sanitize_rel_path(rel_posix: str) -> str:
    parts = [p for p in PurePosixPath(str(rel_posix or "").replace("\\", "/")).parts if p not in ("", "/", ".")]
    safe_parts: list[str] = []
    for p in parts:
        if p == "..":
            raise NasSyncError(f"非法远端路径：{rel_posix}", category="protocol")
        safe_parts.append(_sanitize_segment(p))
    return "/".join(safe_parts)


def _is_skipped_dir_name(name: str) -> bool:
    s = str(name or "").strip()
    if not s:
        return True
    if s in NAS_SKIP_DIR_NAMES or s.startswith(".") or s.endswith(".assets"):
        return True
    if s.startswith("@") or s.startswith("#"):
        return True
    return False


def _is_admitted_doc_filename(name: str) -> bool:
    s = str(name or "").strip()
    if not s or s.startswith(".") or s.startswith("~$"):
        return False
    if _is_secret_filename(s):
        return False
    return Path(s).suffix.lower() in READABLE_EXTS


def _is_tls_error(exc: BaseException) -> bool:
    if isinstance(exc, ssl.SSLError):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("certificate verify failed", "ssl:", "tls", "self-signed"))


def _format_url_error(exc: BaseException, url: str) -> NasSyncError:
    if isinstance(exc, NasSyncError):
        return exc
    if isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code)
        if code == 401:
            return NasSyncError("认证失败（401），请检查账号或密码是否正确", category="auth", status_code=401)
        if code == 403:
            return NasSyncError("无权限访问目标目录（403），请检查账号权限", category="permission", status_code=403)
        if code == 404:
            return NasSyncError(f"未找到目标路径（404）：{url}", category="protocol", status_code=404)
        return NasSyncError(f"NAS 返回 HTTP 错误 {code}", category="network", status_code=code)
    reason = getattr(exc, "reason", exc)
    if _is_tls_error(reason) or _is_tls_error(exc):
        return NasSyncError(
            "HTTPS 证书校验失败；若为内网自签名证书，请勾选「允许内网自签名 HTTPS 证书」",
            category="tls",
        )
    if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
        return NasSyncError("连接 NAS 超时，请确认地址、端口与内网/VPN 连接", category="network")
    return NasSyncError(f"连接 NAS 失败：{reason}", category="network")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _stream_response_to_file(resp: Any, dest_path: Path, max_bytes: int) -> int:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.wctx_tmp")
    total = 0
    try:
        with tmp_path.open("wb") as out:
            while True:
                chunk = resp.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise NasSyncError(
                        f"文件超过单文件上限（{max_bytes // (1024 * 1024)} MB），已跳过",
                        category="oversize",
                    )
                out.write(chunk)
        os.replace(tmp_path, dest_path)
        return total
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _normalize_remote_nas_path(remote_path: str) -> str:
    s = str(remote_path or "").strip().replace("\\", "/")
    if not s or s == "/":
        return "/"
    parts = [p for p in PurePosixPath(s).parts if p not in ("", "/")]
    if any(p == ".." for p in parts):
        raise NasSyncError(f"非法远端路径：{remote_path}", category="protocol")
    return "/" + "/".join(parts)


class SynologyFileStationClient:
    """Read-only Synology DSM FileStation WebAPI client (pure stdlib)."""

    protocol = "synology"

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        insecure_tls: bool = False,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        self.base_url = normalize_nas_url(base_url, default_port=5000)
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.insecure_tls = bool(insecure_tls)
        self.timeout = float(timeout)
        self._ctx = _build_ssl_context(self.insecure_tls)
        self._sid: str = ""
        self._api_paths: dict[str, str] = {}

    def _open_url(self, req: urllib.request.Request) -> Any:
        return urllib.request.urlopen(req, context=self._ctx, timeout=self.timeout)

    def _request_json(
        self,
        url: str,
        *,
        data: bytes | None = None,
        method: str = "GET",
    ) -> dict[str, Any]:
        last_err: NasSyncError | None = None
        for attempt in range(DEFAULT_MAX_RETRIES):
            req = urllib.request.Request(url, data=data, method=method)
            try:
                with self._open_url(req) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise NasSyncError("群晖接口返回格式异常", category="protocol")
                return parsed
            except urllib.error.HTTPError as exc:
                err = _format_url_error(exc, url)
                if exc.code >= 500 and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                err = _format_url_error(exc, url)
                if err.category == "tls":
                    raise err from exc
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
            except ValueError as exc:
                raise NasSyncError("群晖接口返回的不是有效 JSON", category="protocol") from exc
        raise last_err or NasSyncError("群晖接口请求失败", category="network")

    def _ensure_api_info(self) -> None:
        if self._api_paths:
            return
        q = urllib.parse.urlencode(
            {
                "api": "SYNO.API.Info",
                "version": "1",
                "method": "query",
                "query": "SYNO.API.Auth,SYNO.FileStation.List,SYNO.FileStation.Download",
            }
        )
        res = self._request_json(f"{self.base_url}/webapi/query.cgi?{q}")
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        if not res.get("success") or "SYNO.FileStation.List" not in data:
            raise NasSyncError("目标地址未响应群晖 FileStation API", category="protocol")
        self._api_paths = {
            k: str(v.get("path") or "entry.cgi")
            for k, v in data.items()
            if isinstance(v, dict)
        }

    def _ensure_login(self) -> str:
        if self._sid:
            return self._sid
        if not self.username:
            raise NasSyncError("请填写群晖 NAS 登录账号", category="auth")
        self._ensure_api_info()
        auth_path = self._api_paths.get("SYNO.API.Auth", "entry.cgi")
        body = urllib.parse.urlencode(
            {
                "api": "SYNO.API.Auth",
                "version": "3",
                "method": "login",
                "account": self.username,
                "passwd": self.password,
                "session": "FileStation",
                "format": "sid",
            }
        ).encode("utf-8")
        res = self._request_json(f"{self.base_url}/webapi/{auth_path}", data=body, method="POST")
        if not res.get("success"):
            code = int((res.get("error") or {}).get("code") or 0)
            msg = _SYNO_AUTH_ERRORS.get(code, f"群晖登录失败（错误码 {code}）")
            cat = "permission" if code == 402 else "auth"
            raise NasSyncError(msg, category=cat, status_code=code)
        sid = str((res.get("data") or {}).get("sid") or "").strip()
        if not sid:
            raise NasSyncError("群晖登录未返回有效会话令牌", category="auth")
        self._sid = sid
        return sid

    def test_connection(self) -> dict[str, Any]:
        self._ensure_login()
        shares = self.list_dir("/")
        return {
            "ok": True,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "share_count": len(shares),
        }

    def list_dir(self, remote_path: str = "/") -> list[dict[str, Any]]:
        sid = self._ensure_login()
        norm_path = _normalize_remote_nas_path(remote_path)
        fs_path = self._api_paths.get("SYNO.FileStation.List", "entry.cgi")
        entries: list[dict[str, Any]] = []
        offset = 0
        is_root = norm_path == "/"

        while True:
            params: dict[str, str] = {
                "api": "SYNO.FileStation.List",
                "version": "2",
                "method": "list_share" if is_root else "list",
                "offset": str(offset),
                "limit": str(_SYNO_PAGE_SIZE),
                "additional": json.dumps(["real_path", "size", "time"] if is_root else ["size", "time"]),
                "_sid": sid,
            }
            if not is_root:
                params["folder_path"] = norm_path
            url = f"{self.base_url}/webapi/{fs_path}?{urllib.parse.urlencode(params)}"
            res = self._request_json(url)
            if not res.get("success"):
                code = int((res.get("error") or {}).get("code") or 0)
                if code in (105, 119):
                    # Session expired: re-auth once would be nice, surface auth cleanly
                    self._sid = ""
                    raise NasSyncError("群晖会话已失效，请重试", category="auth", status_code=code)
                if code in (407, 408, 409, 418):
                    raise NasSyncError(f"无法访问目录「{norm_path}」（错误码 {code}）", category="permission", status_code=code)
                raise NasSyncError(f"读取群晖目录「{norm_path}」失败（错误码 {code}）", category="protocol", status_code=code)

            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            batch = data.get("shares" if is_root else "files") or []
            for item in batch:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                item_path = _normalize_remote_nas_path(str(item.get("path") or ""))
                if not name:
                    continue
                if is_root and (name.startswith("@") or name.startswith("#")):
                    continue
                additional = item.get("additional") if isinstance(item.get("additional"), dict) else {}
                time_info = additional.get("time") if isinstance(additional.get("time"), dict) else {}
                mtime_val = time_info.get("mtime")
                size_val = additional.get("size")
                try:
                    size_int = int(size_val) if size_val is not None else 0
                except (TypeError, ValueError):
                    size_int = 0
                entries.append(
                    {
                        "name": name,
                        "path": item_path,
                        "is_dir": bool(item.get("isdir", is_root)),
                        "size": size_int,
                        "mtime": str(mtime_val) if mtime_val is not None else "",
                        "etag": "",
                    }
                )
            total = int(data.get("total") or 0)
            offset += len(batch)
            if not batch or offset >= total:
                break

        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        return entries

    def download_file(
        self,
        remote_path: str,
        dest_path: Path,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> int:
        sid = self._ensure_login()
        norm_path = _normalize_remote_nas_path(remote_path)
        dl_path = self._api_paths.get("SYNO.FileStation.Download", "entry.cgi")
        q = urllib.parse.urlencode(
            {
                "api": "SYNO.FileStation.Download",
                "version": "2",
                "method": "download",
                "path": norm_path,
                "mode": "download",
                "_sid": sid,
            }
        )
        url = f"{self.base_url}/webapi/{dl_path}?{q}"
        last_err: NasSyncError | None = None
        for attempt in range(DEFAULT_MAX_RETRIES):
            req = urllib.request.Request(url, method="GET")
            try:
                with self._open_url(req) as resp:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        raise NasSyncError(
                            f"文件超过单文件上限（{max_bytes // (1024 * 1024)} MB），已跳过",
                            category="oversize",
                        )
                    return _stream_response_to_file(resp, dest_path, max_bytes)
            except NasSyncError as exc:
                if exc.category == "oversize":
                    raise
                last_err = exc
                raise
            except urllib.error.HTTPError as exc:
                err = _format_url_error(exc, norm_path)
                if exc.code >= 500 and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                err = _format_url_error(exc, norm_path)
                if err.category == "tls":
                    raise err from exc
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
        raise last_err or NasSyncError(f"下载文件失败：{norm_path}", category="network")

    def close(self) -> None:
        if not self._sid:
            return
        sid = self._sid
        self._sid = ""
        auth_path = self._api_paths.get("SYNO.API.Auth", "entry.cgi")
        q = urllib.parse.urlencode(
            {
                "api": "SYNO.API.Auth",
                "version": "1",
                "method": "logout",
                "session": "FileStation",
                "_sid": sid,
            }
        )
        try:
            req = urllib.request.Request(f"{self.base_url}/webapi/{auth_path}?{q}", method="GET")
            with self._open_url(req) as resp:
                resp.read(256)
        except Exception:
            pass


class WebDavClient:
    """Read-only generic WebDAV client using HTTP Basic Auth (pure stdlib)."""

    protocol = "webdav"

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        *,
        insecure_tls: bool = False,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        self.base_url = normalize_nas_url(base_url, default_port=0)
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.insecure_tls = bool(insecure_tls)
        self.timeout = float(timeout)
        self._ctx = _build_ssl_context(self.insecure_tls)
        parsed = urllib.parse.urlparse(self.base_url)
        self._base_path = urllib.parse.unquote(parsed.path or "").rstrip("/")

    def _auth_headers(self) -> dict[str, str]:
        if not self.username and not self.password:
            return {}
        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {token}"}

    def _join_url(self, remote_path: str, *, trailing_slash: bool = False) -> str:
        norm = _normalize_remote_nas_path(remote_path)
        full_path = self._base_path if norm == "/" else f"{self._base_path}{norm}"
        encoded = _encode_url_path(full_path or "/")
        if trailing_slash and not encoded.endswith("/"):
            encoded += "/"
        parsed = urllib.parse.urlparse(self.base_url)
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, encoded, "", "", ""))

    def _open_url(self, req: urllib.request.Request) -> Any:
        return urllib.request.urlopen(req, context=self._ctx, timeout=self.timeout)

    def _propfind(self, remote_path: str, depth: str = "1") -> list[dict[str, Any]]:
        url = self._join_url(remote_path, trailing_slash=True)
        headers = {
            **self._auth_headers(),
            "Depth": depth,
            "Content-Type": "application/xml; charset=utf-8",
        }
        last_err: NasSyncError | None = None
        for attempt in range(DEFAULT_MAX_RETRIES):
            req = urllib.request.Request(url, data=_PROPFIND_BODY, headers=headers, method="PROPFIND")
            try:
                with self._open_url(req) as resp:
                    status = int(getattr(resp, "status", 200))
                    raw = resp.read()
                if status not in (200, 207):
                    raise NasSyncError(f"WebDAV 返回异常状态码 {status}", category="protocol", status_code=status)
                break
            except urllib.error.HTTPError as exc:
                err = _format_url_error(exc, url)
                if exc.code >= 500 and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                err = _format_url_error(exc, url)
                if err.category == "tls":
                    raise err from exc
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
        else:
            raise last_err or NasSyncError("WebDAV 请求失败", category="network")

        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            raise NasSyncError("WebDAV 返回的 XML 无法解析，请确认服务器地址支持 WebDAV", category="protocol") from exc

        req_norm = _normalize_remote_nas_path(remote_path).rstrip("/") or "/"
        results: list[dict[str, Any]] = []
        for resp_el in root.findall("D:response", _DAV_NS):
            href_raw = resp_el.findtext("D:href", "", _DAV_NS)
            href_parsed = urllib.parse.urlparse(href_raw)
            href_path = urllib.parse.unquote(href_parsed.path or "")
            # Convert absolute server path to relative path under self._base_path
            rel_path = href_path
            if self._base_path and rel_path.startswith(self._base_path):
                rel_path = rel_path[len(self._base_path) :]
            rel_norm = _normalize_remote_nas_path(rel_path).rstrip("/") or "/"
            if depth == "1" and rel_norm == req_norm:
                continue
            prop = resp_el.find(".//D:prop", _DAV_NS)
            if prop is None:
                continue
            is_dir = prop.find("D:resourcetype/D:collection", _DAV_NS) is not None
            size_raw = (prop.findtext("D:getcontentlength", "", _DAV_NS) or "").strip()
            try:
                size_int = int(size_raw) if size_raw else 0
            except ValueError:
                size_int = 0
            mtime = (prop.findtext("D:getlastmodified", "", _DAV_NS) or "").strip()
            etag = (prop.findtext("D:getetag", "", _DAV_NS) or "").strip()
            name = PurePosixPath(rel_norm).name if rel_norm != "/" else ""
            if depth == "1" and not name:
                continue
            results.append(
                {
                    "name": name or "/",
                    "path": rel_norm,
                    "is_dir": is_dir,
                    "size": size_int,
                    "mtime": mtime,
                    "etag": etag,
                }
            )
        results.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        return results

    def test_connection(self) -> dict[str, Any]:
        self._propfind("/", depth="0")
        return {
            "ok": True,
            "protocol": self.protocol,
            "base_url": self.base_url,
        }

    def list_dir(self, remote_path: str = "/") -> list[dict[str, Any]]:
        return self._propfind(remote_path, depth="1")

    def download_file(
        self,
        remote_path: str,
        dest_path: Path,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> int:
        url = self._join_url(remote_path, trailing_slash=False)
        headers = self._auth_headers()
        last_err: NasSyncError | None = None
        for attempt in range(DEFAULT_MAX_RETRIES):
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with self._open_url(req) as resp:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        raise NasSyncError(
                            f"文件超过单文件上限（{max_bytes // (1024 * 1024)} MB），已跳过",
                            category="oversize",
                        )
                    return _stream_response_to_file(resp, dest_path, max_bytes)
            except NasSyncError as exc:
                if exc.category == "oversize":
                    raise
                raise
            except urllib.error.HTTPError as exc:
                err = _format_url_error(exc, remote_path)
                if exc.code >= 500 and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                err = _format_url_error(exc, remote_path)
                if err.category == "tls":
                    raise err from exc
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
        raise last_err or NasSyncError(f"下载文件失败：{remote_path}", category="network")

    def close(self) -> None:
        pass


def _probe_synology_info(base_url: str, *, insecure_tls: bool, timeout: float = 4.0) -> bool:
    ctx = _build_ssl_context(insecure_tls)
    q = urllib.parse.urlencode(
        {
            "api": "SYNO.API.Info",
            "version": "1",
            "method": "query",
            "query": "SYNO.API.Auth,SYNO.FileStation.List",
        }
    )
    req = urllib.request.Request(f"{base_url}/webapi/query.cgi?{q}", method="GET")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            if int(getattr(resp, "status", 0)) != 200:
                return False
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
        return bool(
            isinstance(parsed, dict)
            and parsed.get("success")
            and isinstance(parsed.get("data"), dict)
            and "SYNO.FileStation.List" in parsed["data"]
        )
    except Exception:
        return False


def create_nas_client(
    protocol: str,
    base_url: str,
    username: str,
    password: str,
    *,
    insecure_tls: bool = False,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[str, SynologyFileStationClient | WebDavClient]:
    """Create a NAS client, auto-detecting Synology DSM vs WebDAV when protocol='auto'."""
    proto = str(protocol or "auto").strip().lower()
    raw = str(base_url or "").strip()
    if proto == "synology":
        norm = normalize_nas_url(raw, default_port=5000)
        return "synology", SynologyFileStationClient(
            norm, username, password, insecure_tls=insecure_tls, timeout=timeout
        )
    if proto == "webdav":
        norm = normalize_nas_url(raw, default_port=0)
        return "webdav", WebDavClient(
            norm, username, password, insecure_tls=insecure_tls, timeout=timeout
        )

    # Auto-detect: try Synology candidates first
    candidates: list[str] = []
    if "://" not in raw and ":" not in raw and "/" not in raw:
        candidates.extend([f"http://{raw}:5000", f"https://{raw}:5001"])
    else:
        candidates.append(normalize_nas_url(raw, default_port=5000))
    for cand in candidates:
        if _probe_synology_info(cand, insecure_tls=insecure_tls):
            return "synology", SynologyFileStationClient(
                cand, username, password, insecure_tls=insecure_tls, timeout=timeout
            )

    fallback_url = normalize_nas_url(raw, default_port=0)
    return "webdav", WebDavClient(
        fallback_url, username, password, insecure_tls=insecure_tls, timeout=timeout
    )


def _prune_empty_dirs(root: Path, start: Path) -> None:
    cur = start
    root_resolved = root.resolve()
    while cur != root_resolved and root_resolved in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _compute_rel_from_remote_root(remote_root: str, item_path: str) -> str:
    root_norm = _normalize_remote_nas_path(remote_root).rstrip("/")
    item_norm = _normalize_remote_nas_path(item_path)
    if not root_norm or root_norm == "/":
        raw_rel = item_norm.lstrip("/")
    elif item_norm == root_norm:
        raw_rel = PurePosixPath(item_norm).name
    elif item_norm.startswith(root_norm + "/"):
        raw_rel = item_norm[len(root_norm) + 1 :]
    else:
        raise NasSyncError(f"远端路径越界：{item_path}", category="protocol")
    return _sanitize_rel_path(raw_rel)


def sync_nas_to_vault(
    client: SynologyFileStationClient | WebDavClient,
    *,
    connection_id: str,
    remote_path: str,
    vault_name: str,
    vault_dir: Path | str,
    force: bool = False,
    config_dir: Path | str | None = None,
    max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    max_depth: int = DEFAULT_MAX_FOLDER_DEPTH,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Incrementally mirror readable documents from a NAS directory into a managed vault."""
    vpath = Path(vault_dir).expanduser().resolve()
    cfg = VaultConfig.load(vpath)
    sources_root = cfg.sources_root.resolve()
    sources_root.mkdir(parents=True, exist_ok=True)
    root_norm = _normalize_remote_nas_path(remote_path)

    state_file = vpath / NAS_SYNC_STATE_FILENAME
    prev_items: dict[str, dict[str, Any]] = {}
    if state_file.is_file():
        try:
            raw_state = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(raw_state, dict) and isinstance(raw_state.get("items"), dict):
                prev_items = raw_state["items"]
        except (OSError, ValueError):
            prev_items = {}

    if progress_cb:
        progress_cb(
            {
                "phase": "listing",
                "done": 0,
                "total": 0,
                "current": f"正在扫描 NAS 目录「{vault_name}」...",
            }
        )

    queue: deque[tuple[str, int]] = deque([(root_norm, 0)])
    visited_dirs: set[str] = {root_norm}
    discovered_files: list[dict[str, Any]] = []
    skipped_non_doc = 0
    skipped_oversize = 0
    errors: list[dict[str, str]] = []
    complete = True

    while queue:
        cur_dir, depth = queue.popleft()
        try:
            entries = client.list_dir(cur_dir)
        except NasSyncError as exc:
            complete = False
            errors.append({"path": cur_dir, "error": str(exc)})
            continue
        except Exception as exc:
            complete = False
            errors.append({"path": cur_dir, "error": str(exc)})
            continue

        for entry in entries:
            name = str(entry.get("name") or "").strip()
            epath = _normalize_remote_nas_path(str(entry.get("path") or ""))
            if entry.get("is_dir"):
                if _is_skipped_dir_name(name):
                    continue
                if depth + 1 > max_depth:
                    complete = False
                    errors.append({"path": epath, "error": f"超过最大目录深度 ({max_depth})"})
                    continue
                if epath not in visited_dirs:
                    visited_dirs.add(epath)
                    queue.append((epath, depth + 1))
                continue

            if not _is_admitted_doc_filename(name):
                skipped_non_doc += 1
                continue
            try:
                size_int = int(entry.get("size") or 0)
            except (TypeError, ValueError):
                size_int = 0
            if size_int > max_download_bytes:
                skipped_oversize += 1
                continue
            discovered_files.append(entry)

        if progress_cb:
            progress_cb(
                {
                    "phase": "listing",
                    "done": len(discovered_files),
                    "total": 0,
                    "current": f"已发现 {len(discovered_files)} 个文档...",
                }
            )

    total = len(discovered_files)
    next_items: dict[str, dict[str, Any]] = {}
    seen_remote_paths: set[str] = set()
    downloaded = 0
    unchanged = 0

    for idx, entry in enumerate(discovered_files, start=1):
        epath = _normalize_remote_nas_path(str(entry.get("path") or ""))
        size_int = int(entry.get("size") or 0)
        mtime = str(entry.get("mtime") or "")
        etag = str(entry.get("etag") or "")
        try:
            rel_path = _compute_rel_from_remote_root(root_norm, epath)
        except NasSyncError as exc:
            complete = False
            errors.append({"path": epath, "error": str(exc)})
            continue

        local_path = (sources_root / rel_path).resolve()
        if not local_path.is_relative_to(sources_root):
            complete = False
            errors.append({"path": epath, "error": "本地目标路径越界，已拒绝写入"})
            continue

        seen_remote_paths.add(epath)
        if progress_cb:
            progress_cb(
                {
                    "phase": "syncing",
                    "done": idx - 1,
                    "total": max(1, total),
                    "current": rel_path,
                }
            )

        prev = prev_items.get(epath) if isinstance(prev_items.get(epath), dict) else None
        if (
            not force
            and prev is not None
            and prev.get("rel_path") == rel_path
            and int(prev.get("remote_size", prev.get("size")) or 0) == size_int
            and str(prev.get("mtime") or "") == mtime
            and str(prev.get("etag") or "") == etag
            and local_path.is_file()
        ):
            unchanged += 1
            next_items[epath] = dict(prev)
            continue

        try:
            written_bytes = client.download_file(epath, local_path, max_bytes=max_download_bytes)
            sha256 = _sha256_file(local_path)
            downloaded += 1
            next_items[epath] = {
                "rel_path": rel_path,
                "size": written_bytes or size_int,
                "remote_size": size_int,
                "mtime": mtime,
                "etag": etag,
                "sha256": sha256,
            }
        except NasSyncError as exc:
            if exc.category == "oversize":
                skipped_oversize += 1
                continue
            complete = False
            errors.append({"path": epath, "error": str(exc)})
            if prev is not None and local_path.is_file():
                next_items[epath] = dict(prev)
        except Exception as exc:
            complete = False
            errors.append({"path": epath, "error": str(exc)})
            if prev is not None and local_path.is_file():
                next_items[epath] = dict(prev)

    # Strict deletion guard: ONLY delete stale local mirrors when listing AND downloads succeeded completely.
    removed = 0
    error_count = len(errors)
    if complete and error_count == 0:
        for old_remote, old_meta in prev_items.items():
            if old_remote in seen_remote_paths:
                continue
            old_rel = str((old_meta or {}).get("rel_path") or "").strip()
            if not old_rel:
                continue
            old_local = (sources_root / old_rel).resolve()
            if not old_local.is_relative_to(sources_root):
                continue
            if old_local.is_file():
                try:
                    old_local.unlink()
                    _prune_empty_dirs(sources_root, old_local.parent)
                    removed += 1
                except OSError:
                    pass
    else:
        # Preserve entries for unseen previous items so a subsequent complete sync can reconcile deletions.
        for old_remote, old_meta in prev_items.items():
            if old_remote not in next_items and isinstance(old_meta, dict):
                next_items[old_remote] = dict(old_meta)

    synced_at = iso_shanghai()
    atomic_write_json(
        state_file,
        {
            "version": 1,
            "connection_id": connection_id,
            "protocol": getattr(client, "protocol", "nas"),
            "remote_path": root_norm,
            "synced_at": synced_at,
            "complete": bool(complete and error_count == 0),
            "error_count": error_count,
            "items": next_items,
        },
    )

    if progress_cb:
        progress_cb(
            {
                "phase": "extracting",
                "done": total,
                "total": max(1, total),
                "current": "正在提取文本并重建搜索索引...",
            }
        )

    vault_sync = sync_vault(
        vpath,
        force=force,
        config_dir=config_dir,
        rebuild=True,
        on_progress=progress_cb,
    )

    return {
        "connection_id": connection_id,
        "remote_path": root_norm,
        "synced_at": synced_at,
        "complete": bool(complete and error_count == 0),
        "total_remote_docs": total,
        "downloaded": downloaded,
        "unchanged": unchanged,
        "removed": removed,
        "skipped_non_doc": skipped_non_doc,
        "skipped_oversize": skipped_oversize,
        "error_count": error_count,
        "errors": errors[:20],
        "vault_sync": vault_sync,
    }
