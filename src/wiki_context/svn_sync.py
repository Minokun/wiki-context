"""HTTP/HTTPS Subversion (mod_dav_svn) read-only browse & incremental sync engine.

Pure Python standard library only (no ``svn`` CLI required). Uses WebDAV/DeltaV
``PROPFIND`` (Depth 0/1) with ``DAV:version-name`` to perform subtree revision
short-circuiting: unchanged directories are never walked again during incremental
syncs. Downloads readable documents strictly into the managed vault's
``sources_root``, stores sync state in ``.svn_sync_state.json`` (never storing
credentials), enforces deletion safety only when complete with zero errors, and
delegates extraction + SQLite FTS5 indexing to ``sync_vault()``.
"""

from __future__ import annotations

import base64
import hashlib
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

SVN_SYNC_STATE_FILENAME = ".svn_sync_state.json"
DEFAULT_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB per remote file
DEFAULT_MAX_FOLDER_DEPTH = 14
DEFAULT_REQUEST_TIMEOUT = 20.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY = 0.6
_STREAM_CHUNK_BYTES = 64 * 1024

_DAV_NS = {"D": "DAV:"}
_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<propfind xmlns="DAV:"><prop>'
    b"<resourcetype/><getcontentlength/><getlastmodified/><getetag/>"
    b'<version-name xmlns="DAV:"/>'
    b"</prop></propfind>"
)


class SvnSyncError(RuntimeError):
    """Raised when an SVN WebDAV/DeltaV request fails."""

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


def _encode_url_path(path: str) -> str:
    return urllib.parse.quote(urllib.parse.unquote(path or "/"), safe="/:@!$&'()*+,;=-._~")


def normalize_svn_url(raw_url: str) -> str:
    """Validate and normalize an HTTP/HTTPS Subversion WebDAV URL."""
    s = str(raw_url or "").strip()
    if not s:
        raise SvnSyncError("请填写 SVN 仓库地址", category="protocol")
    parsed = urllib.parse.urlparse(s)
    scheme = (parsed.scheme or "").lower()
    if scheme == "svn" or scheme == "svn+ssh":
        raise SvnSyncError(
            "暂不支持 svn:// 或 svn+ssh:// 协议，请填写 HTTP/HTTPS WebDAV 地址（如 https://host:8443/svn/...）",
            category="protocol",
        )
    if scheme not in ("http", "https"):
        raise SvnSyncError(
            "SVN 仓库地址必须以 http:// 或 https:// 开头",
            category="protocol",
        )
    if not parsed.netloc:
        raise SvnSyncError("SVN 仓库地址格式无效，缺少主机名或端口", category="protocol")
    path = _encode_url_path(parsed.path or "").rstrip("/")
    return urllib.parse.urlunparse((scheme, parsed.netloc, path, "", "", ""))


def _normalize_subpath(subpath: str) -> str:
    s = str(subpath or "").strip().replace("\\", "/")
    parts = [p for p in PurePosixPath(s).parts if p not in ("", "/", ".")]
    if any(p == ".." for p in parts):
        raise SvnSyncError(f"非法的 SVN 子路径：{subpath}", category="protocol")
    return "/".join(parts)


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
            raise SvnSyncError(f"非法远端路径：{rel_posix}", category="protocol")
        safe_parts.append(_sanitize_segment(p))
    return "/".join(safe_parts)


def _is_skipped_dir_name(name: str) -> bool:
    s = str(name or "").strip()
    return not s or s in SKIP_DIR_NAMES or s.startswith(".") or s.endswith(".assets")


def _is_admitted_doc_filename(name: str) -> bool:
    s = str(name or "").strip()
    if not s or s.startswith(".") or s.startswith("~$"):
        return False
    if _is_secret_filename(s):
        return False
    return Path(s).suffix.lower() in READABLE_EXTS


def _build_ssl_context(insecure_tls: bool) -> ssl.SSLContext:
    if insecure_tls:
        return ssl._create_unverified_context()
    return ssl.create_default_context()


def _is_tls_error(exc: BaseException) -> bool:
    if isinstance(exc, ssl.SSLError):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("certificate verify failed", "ssl:", "tls", "self-signed"))


def _format_url_error(exc: BaseException, target: str) -> SvnSyncError:
    if isinstance(exc, SvnSyncError):
        return exc
    if isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code)
        if code == 401:
            return SvnSyncError("SVN 认证失败（401），请检查账号或密码", category="auth", status_code=401)
        if code == 403:
            return SvnSyncError("无权限访问该 SVN 路径（403）", category="permission", status_code=403)
        if code == 404:
            return SvnSyncError(f"未找到 SVN 路径（404）：{target}", category="not_found", status_code=404)
        if code in (405, 501):
            return SvnSyncError(
                f"目标服务不支持 WebDAV PROPFIND（{code}），请确认地址指向 SVN 仓库",
                category="protocol",
                status_code=code,
            )
        return SvnSyncError(f"SVN 返回 HTTP 错误 {code}", category="network", status_code=code)
    reason = getattr(exc, "reason", exc)
    if _is_tls_error(reason) or _is_tls_error(exc):
        return SvnSyncError(
            "HTTPS 证书校验失败；若为内网自签名证书，请勾选「允许内网自签名 HTTPS 证书」",
            category="tls",
        )
    if isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError):
        return SvnSyncError("连接 SVN 超时，请确认地址、端口与内网/VPN 连接", category="network")
    return SvnSyncError(f"连接 SVN 失败：{reason}", category="network")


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
                    raise SvnSyncError(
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


def _prune_empty_dirs(root: Path, start: Path) -> None:
    cur = start
    root_resolved = root.resolve()
    while cur != root_resolved and root_resolved in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


class SvnDavClient:
    """Read-only HTTP/HTTPS Subversion (mod_dav_svn) client using pure stdlib."""

    def __init__(
        self,
        repo_url: str,
        username: str = "",
        password: str = "",
        *,
        insecure_tls: bool = False,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        self.repo_url = normalize_svn_url(repo_url)
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.insecure_tls = bool(insecure_tls)
        self.timeout = float(timeout)
        self._ctx = _build_ssl_context(self.insecure_tls)
        parsed = urllib.parse.urlparse(self.repo_url)
        self._repo_path = urllib.parse.unquote(parsed.path or "").rstrip("/")

    def _auth_headers(self) -> dict[str, str]:
        if not self.username and not self.password:
            return {}
        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {token}"}

    def _build_url(self, subpath: str = "", *, trailing_slash: bool = False) -> str:
        clean_sub = _normalize_subpath(subpath)
        full_path = f"{self._repo_path}/{clean_sub}" if clean_sub else (self._repo_path or "/")
        encoded = _encode_url_path(full_path)
        if trailing_slash and not encoded.endswith("/"):
            encoded += "/"
        parsed = urllib.parse.urlparse(self.repo_url)
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, encoded, "", "", ""))

    def _open_url(self, req: urllib.request.Request) -> Any:
        return urllib.request.urlopen(req, context=self._ctx, timeout=self.timeout)

    def _propfind(self, subpath: str = "", depth: str = "1") -> tuple[str, list[dict[str, Any]]]:
        clean_sub = _normalize_subpath(subpath)
        url = self._build_url(clean_sub, trailing_slash=True)
        headers = {
            **self._auth_headers(),
            "Depth": depth,
            "Content-Type": "application/xml; charset=utf-8",
        }
        last_err: SvnSyncError | None = None
        for attempt in range(DEFAULT_MAX_RETRIES):
            req = urllib.request.Request(url, data=_PROPFIND_BODY, headers=headers, method="PROPFIND")
            try:
                with self._open_url(req) as resp:
                    status = int(getattr(resp, "status", 200))
                    raw = resp.read()
                if status not in (200, 207):
                    raise SvnSyncError(f"SVN 返回异常状态码 {status}", category="protocol", status_code=status)
                break
            except urllib.error.HTTPError as exc:
                err = _format_url_error(exc, clean_sub or "/")
                if exc.code >= 500 and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                err = _format_url_error(exc, clean_sub or "/")
                if err.category == "tls":
                    raise err from exc
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
        else:
            raise last_err or SvnSyncError("SVN PROPFIND 请求失败", category="network")

        try:
            root = ET.fromstring(raw)
        except ET.ParseError as exc:
            raise SvnSyncError("SVN 返回的 XML 无法解析，请确认地址为 mod_dav_svn 仓库", category="protocol") from exc

        self_rev = ""
        entries: list[dict[str, Any]] = []
        for resp_el in root.findall("D:response", _DAV_NS):
            href_raw = resp_el.findtext("D:href", "", _DAV_NS)
            href_parsed = urllib.parse.urlparse(href_raw)
            href_path = urllib.parse.unquote(href_parsed.path or "").rstrip("/")
            if self._repo_path and href_path == self._repo_path:
                rel_path = ""
            elif self._repo_path and href_path.startswith(self._repo_path + "/"):
                rel_path = href_path[len(self._repo_path) + 1 :]
            elif not self._repo_path:
                rel_path = href_path.lstrip("/")
            else:
                rel_path = href_path.lstrip("/")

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
            ver = (prop.findtext("D:version-name", "", _DAV_NS) or "").strip()

            if rel_path == clean_sub:
                self_rev = ver
                if depth == "0":
                    entries.append(
                        {
                            "href": href_raw,
                            "path": rel_path,
                            "name": PurePosixPath(rel_path).name if rel_path else "/",
                            "is_dir": is_dir,
                            "size": size_int,
                            "mtime": mtime,
                            "etag": etag,
                            "rev": ver,
                        }
                    )
                continue

            name = PurePosixPath(rel_path).name if rel_path else ""
            if not name:
                continue
            entries.append(
                {
                    "href": href_raw,
                    "path": rel_path,
                    "name": name,
                    "is_dir": is_dir,
                    "size": size_int,
                    "mtime": mtime,
                    "etag": etag,
                    "rev": ver,
                }
            )

        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        return self_rev, entries

    def test_connection(self) -> dict[str, Any]:
        rev, _ = self._propfind("", depth="0")
        return {
            "ok": True,
            "revision": rev,
            "url": self.repo_url,
        }

    def get_revision(self, subpath: str = "") -> str:
        rev, _ = self._propfind(subpath, depth="0")
        return rev

    def list_dir(self, subpath: str = "") -> dict[str, Any]:
        clean_sub = _normalize_subpath(subpath)
        rev, entries = self._propfind(clean_sub, depth="1")
        return {
            "path": clean_sub,
            "revision": rev,
            "entries": entries,
        }

    def download_file(
        self,
        subpath: str,
        dest_path: Path,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> int:
        clean_sub = _normalize_subpath(subpath)
        url = self._build_url(clean_sub, trailing_slash=False)
        headers = self._auth_headers()
        last_err: SvnSyncError | None = None
        for attempt in range(DEFAULT_MAX_RETRIES):
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with self._open_url(req) as resp:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        raise SvnSyncError(
                            f"文件超过单文件上限（{max_bytes // (1024 * 1024)} MB），已跳过",
                            category="oversize",
                        )
                    return _stream_response_to_file(resp, dest_path, max_bytes)
            except SvnSyncError as exc:
                if exc.category == "oversize":
                    raise
                raise
            except urllib.error.HTTPError as exc:
                err = _format_url_error(exc, clean_sub)
                if exc.code >= 500 and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                err = _format_url_error(exc, clean_sub)
                if err.category == "tls":
                    raise err from exc
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = err
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise err from exc
        raise last_err or SvnSyncError(f"下载 SVN 文件失败：{clean_sub}", category="network")


def _rel_under_root(root_sub: str, item_sub: str) -> str:
    if not root_sub:
        raw_rel = item_sub
    elif item_sub == root_sub:
        raw_rel = PurePosixPath(item_sub).name
    elif item_sub.startswith(root_sub + "/"):
        raw_rel = item_sub[len(root_sub) + 1 :]
    else:
        raise SvnSyncError(f"SVN 路径越界：{item_sub}", category="protocol")
    return _sanitize_rel_path(raw_rel)


def _subtree_files_intact(
    prefix_rel: str,
    prev_items: dict[str, dict[str, Any]],
    sources_root: Path,
) -> list[tuple[str, dict[str, Any]]]:
    """Return all previous items under prefix_rel if every mirrored file exists on disk; else empty/None signal via tuple."""
    needle = f"{prefix_rel}/" if prefix_rel else ""
    matched: list[tuple[str, dict[str, Any]]] = []
    for fpath, meta in prev_items.items():
        if not isinstance(meta, dict):
            continue
        if not needle or fpath.startswith(needle):
            rel = str(meta.get("rel_path") or "").strip()
            if not rel:
                return []
            lp = (sources_root / rel).resolve()
            if not lp.is_relative_to(sources_root) or not lp.is_file():
                raise FileNotFoundError(rel)
            matched.append((fpath, meta))
    return matched


def sync_svn_to_vault(
    client: SvnDavClient,
    *,
    connection_id: str,
    remote_path: str = "",
    vault_name: str,
    vault_dir: Path | str,
    force: bool = False,
    config_dir: Path | str | None = None,
    max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    max_depth: int = DEFAULT_MAX_FOLDER_DEPTH,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Incrementally sync readable documents from an SVN path using subtree revision short-circuiting."""
    vpath = Path(vault_dir).expanduser().resolve()
    cfg = VaultConfig.load(vpath)
    sources_root = cfg.sources_root.resolve()
    sources_root.mkdir(parents=True, exist_ok=True)
    root_sub = _normalize_subpath(remote_path)

    state_file = vpath / SVN_SYNC_STATE_FILENAME
    prev_root_rev = ""
    prev_complete = False
    prev_error_count = 1
    prev_dir_revs: dict[str, str] = {}
    prev_items: dict[str, dict[str, Any]] = {}

    if state_file.is_file():
        try:
            raw_state = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(raw_state, dict):
                prev_root_rev = str(raw_state.get("root_rev") or "")
                prev_complete = bool(raw_state.get("complete", False))
                prev_error_count = int(raw_state.get("error_count") or 0)
                if isinstance(raw_state.get("dir_revs"), dict):
                    prev_dir_revs = {str(k): str(v) for k, v in raw_state["dir_revs"].items()}
                if isinstance(raw_state.get("items"), dict):
                    prev_items = raw_state["items"]
        except (OSError, ValueError):
            pass

    if progress_cb:
        progress_cb(
            {
                "phase": "listing",
                "done": 0,
                "total": 0,
                "current": f"正在检查 SVN 仓库版本「{vault_name}」...",
            }
        )

    root_rev = client.get_revision(root_sub)

    # Full-root revision short-circuit when unchanged and previous sync completed cleanly.
    if (
        not force
        and root_rev
        and root_rev == prev_root_rev
        and prev_complete
        and prev_error_count == 0
    ):
        try:
            _subtree_files_intact("", prev_items, sources_root)
            synced_at = iso_shanghai()
            atomic_write_json(
                state_file,
                {
                    "version": 1,
                    "connection_id": connection_id,
                    "remote_path": root_sub,
                    "root_rev": root_rev,
                    "dir_revs": prev_dir_revs,
                    "synced_at": synced_at,
                    "complete": True,
                    "error_count": 0,
                    "items": prev_items,
                },
            )
            if progress_cb:
                progress_cb(
                    {
                        "phase": "extracting",
                        "done": len(prev_items),
                        "total": max(1, len(prev_items)),
                        "current": f"版本未变化（r{root_rev}），校验本地索引...",
                    }
                )
            vault_sync = sync_vault(
                vpath,
                force=False,
                config_dir=config_dir,
                rebuild=True,
                on_progress=progress_cb,
            )
            return {
                "connection_id": connection_id,
                "remote_path": root_sub,
                "revision": root_rev,
                "synced_at": synced_at,
                "complete": True,
                "short_circuited_dirs": 1,
                "downloaded": 0,
                "unchanged": len(prev_items),
                "removed": 0,
                "skipped_non_doc": 0,
                "skipped_oversize": 0,
                "error_count": 0,
                "errors": [],
                "vault_sync": vault_sync,
            }
        except FileNotFoundError:
            pass

    queue: deque[tuple[str, int]] = deque([(root_sub, 0)])
    visited_dirs: set[str] = {root_sub}
    next_dir_revs: dict[str, str] = {}
    if root_rev:
        next_dir_revs[root_sub] = root_rev

    files_to_check: list[dict[str, Any]] = []
    next_items: dict[str, dict[str, Any]] = {}
    seen_files: set[str] = set()
    short_circuited_dirs = 0
    unchanged = 0
    downloaded = 0
    skipped_non_doc = 0
    skipped_oversize = 0
    errors: list[dict[str, str]] = []
    complete = True

    while queue:
        cur_sub, depth = queue.popleft()
        try:
            listing = client.list_dir(cur_sub)
        except SvnSyncError as exc:
            complete = False
            errors.append({"path": cur_sub or "/", "error": str(exc)})
            continue
        except Exception as exc:
            complete = False
            errors.append({"path": cur_sub or "/", "error": str(exc)})
            continue

        cur_rev = str(listing.get("revision") or "")
        if cur_rev:
            next_dir_revs[cur_sub] = cur_rev

        for entry in listing.get("entries") or []:
            name = str(entry.get("name") or "").strip()
            epath = _normalize_subpath(str(entry.get("path") or ""))
            erev = str(entry.get("rev") or "")

            if entry.get("is_dir"):
                if _is_skipped_dir_name(name):
                    continue
                if depth + 1 > max_depth:
                    complete = False
                    errors.append({"path": epath, "error": f"超过最大目录深度 ({max_depth})"})
                    continue

                # Subtree revision short-circuit: skip recursing into unchanged directory
                if (
                    not force
                    and erev
                    and prev_complete
                    and prev_error_count == 0
                    and erev == prev_dir_revs.get(epath)
                ):
                    try:
                        matched = _subtree_files_intact(epath, prev_items, sources_root)
                        for fpath, meta in matched:
                            seen_files.add(fpath)
                            next_items[fpath] = dict(meta)
                            unchanged += 1
                        # Carry forward dir_revs for this directory and its descendants
                        prefix_slash = f"{epath}/"
                        for dk, dv in prev_dir_revs.items():
                            if dk == epath or dk.startswith(prefix_slash):
                                next_dir_revs[dk] = dv
                        short_circuited_dirs += 1
                        continue
                    except FileNotFoundError:
                        pass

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
            files_to_check.append(entry)

        if progress_cb:
            progress_cb(
                {
                    "phase": "listing",
                    "done": len(files_to_check) + unchanged,
                    "total": 0,
                    "current": f"已检查 {len(files_to_check) + unchanged} 个文档（跳过未变更目录 {short_circuited_dirs} 个）...",
                }
            )

    total_to_check = len(files_to_check)
    for idx, entry in enumerate(files_to_check, start=1):
        epath = _normalize_subpath(str(entry.get("path") or ""))
        size_int = int(entry.get("size") or 0)
        mtime = str(entry.get("mtime") or "")
        etag = str(entry.get("etag") or "")
        erev = str(entry.get("rev") or "")

        try:
            rel_path = _rel_under_root(root_sub, epath)
        except SvnSyncError as exc:
            complete = False
            errors.append({"path": epath, "error": str(exc)})
            continue

        local_path = (sources_root / rel_path).resolve()
        if not local_path.is_relative_to(sources_root):
            complete = False
            errors.append({"path": epath, "error": "本地目标路径越界，已拒绝写入"})
            continue

        seen_files.add(epath)
        if progress_cb:
            progress_cb(
                {
                    "phase": "syncing",
                    "done": idx - 1,
                    "total": max(1, total_to_check),
                    "current": rel_path,
                }
            )

        prev = prev_items.get(epath) if isinstance(prev_items.get(epath), dict) else None
        if (
            not force
            and prev is not None
            and prev.get("rel_path") == rel_path
            and str(prev.get("rev") or "") == erev
            and str(prev.get("etag") or "") == etag
            and int(prev.get("remote_size", prev.get("size")) or 0) == size_int
            and local_path.is_file()
        ):
            unchanged += 1
            next_items[epath] = dict(prev)
            continue

        try:
            written = client.download_file(epath, local_path, max_bytes=max_download_bytes)
            sha256 = _sha256_file(local_path)
            downloaded += 1
            next_items[epath] = {
                "rel_path": rel_path,
                "rev": erev,
                "etag": etag,
                "size": written or size_int,
                "remote_size": size_int,
                "mtime": mtime,
                "sha256": sha256,
            }
        except SvnSyncError as exc:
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

    # Strict deletion guard: only unlink stale mirrors when complete with zero errors.
    removed = 0
    error_count = len(errors)
    if complete and error_count == 0:
        for old_fpath, old_meta in prev_items.items():
            if old_fpath in seen_files:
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
        for old_fpath, old_meta in prev_items.items():
            if old_fpath not in next_items and isinstance(old_meta, dict):
                next_items[old_fpath] = dict(old_meta)

    synced_at = iso_shanghai()
    is_clean = bool(complete and error_count == 0)
    atomic_write_json(
        state_file,
        {
            "version": 1,
            "connection_id": connection_id,
            "remote_path": root_sub,
            "root_rev": root_rev if is_clean else prev_root_rev,
            "dir_revs": next_dir_revs if is_clean else prev_dir_revs,
            "synced_at": synced_at,
            "complete": is_clean,
            "error_count": error_count,
            "items": next_items,
        },
    )

    if progress_cb:
        progress_cb(
            {
                "phase": "extracting",
                "done": total_to_check,
                "total": max(1, total_to_check),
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
        "remote_path": root_sub,
        "revision": root_rev,
        "synced_at": synced_at,
        "complete": is_clean,
        "short_circuited_dirs": short_circuited_dirs,
        "downloaded": downloaded,
        "unchanged": unchanged,
        "removed": removed,
        "skipped_non_doc": skipped_non_doc,
        "skipped_oversize": skipped_oversize,
        "error_count": error_count,
        "errors": errors[:20],
        "vault_sync": vault_sync,
    }
