"""Tencent ima OpenAPI read-only sync engine for wiki-context (v0.6.0 M2).

Pure Python standard library only.
- Authenticates via ``ima-openapi-clientid`` & ``ima-openapi-apikey`` headers.
- Recursively traverses nested folders (``media_type == 99``) in ``get_knowledge_list``
  with cycle protection and depth guards.
- Fetches note bodies via ``POST /openapi/note/v1/get_doc_content`` and file/media
  attachments via ``POST /openapi/wiki/v1/get_media_info`` + signed download URL.
- Writes read-only local mirror files into the managed vault's ``sources_root``,
  tracks incremental state in ``.ima_sync_state.json``, removes deleted remote items,
  and delegates extraction + FTS5 indexing to ``sync_vault()``.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .config import VaultConfig
from .sync import sync_vault

IMA_OPENAPI_BASE = "https://ima.qq.com/openapi"
IMA_PORTAL_URL = "https://ima.qq.com/agent-interface"
IMA_MEDIA_TYPE_FOLDER = 99
IMA_MEDIA_TYPE_NOTE = 11
DEFAULT_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MB per remote file
DEFAULT_MAX_FOLDER_DEPTH = 10
DEFAULT_MAX_PAGES_PER_FOLDER = 100
IMA_RATE_LIMIT_CODES = frozenset({20002})
IMA_PERM_DENIED_CODES = frozenset({220030})
DEFAULT_REQUEST_INTERVAL = 0.15
DEFAULT_MAX_RETRIES = 4
DEFAULT_RETRY_BASE_DELAY = 0.8


class ImaOpenApiError(RuntimeError):
    """Raised when an ima OpenAPI request fails."""

    def __init__(self, message: str, *, status_code: int = 0, api_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.api_code = api_code


def _sanitize_segment(name: str, fallback: str = "untitled", max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", str(name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". -_")
    if not cleaned:
        return fallback
    return cleaned[:max_len].rstrip(". -_") or fallback


def _mask_secret(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "****"
    return f"{s[:4]}****{s[-4:]}"


def _extract_ext_from_url_or_mime(url: str, content_type: str, title: str) -> str:
    # 1. Check title extension if it looks like a known document/image format
    known_exts = {
        ".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls",
        ".md", ".txt", ".csv", ".html", ".htm",
        ".png", ".jpg", ".jpeg", ".webp", ".gif",
    }
    title_low = str(title or "").strip().lower()
    for ext in known_exts:
        if title_low.endswith(ext):
            return ext

    # 2. Check URL path suffix
    url_path = str(url or "").split("?", 1)[0].lower()
    for ext in known_exts:
        if url_path.endswith(ext):
            return ext

    # 3. Check MIME type
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    mime_map = {
        "application/pdf": ".pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
        "text/markdown": ".md",
        "text/plain": ".txt",
        "text/html": ".html",
        "text/csv": ".csv",
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }
    if mime in mime_map:
        return mime_map[mime]
    guessed = mimetypes.guess_extension(mime) if mime else None
    if guessed and guessed.lower() in known_exts:
        return guessed.lower()
    return ".md"


def _format_note_markdown(
    *,
    title: str,
    body: str,
    media_id: str,
    kb_id: str,
    media_type: int | str,
    source_url: str = "",
    updated_at: str = "",
    sync_quality: str = "",
) -> str:
    yaml_title = str(title or "未命名笔记").replace('"', '\\"')
    fm = [
        "---",
        f'title: "{yaml_title}"',
        "source_type: ima",
        f'ima_id: "{str(media_id).replace(chr(34), "")}"',
        f'ima_kb_id: "{str(kb_id).replace(chr(34), "")}"',
        f"ima_media_type: {media_type}",
    ]
    if sync_quality:
        fm.append(f'sync_quality: "{str(sync_quality).replace(chr(34), "")}"')
    if source_url:
        fm.append(f'source_url: "{str(source_url).replace(chr(34), "")}"')
    if updated_at:
        fm.append(f'updated: "{str(updated_at).replace(chr(34), "")}"')
    fm.append("---")
    clean_body = str(body or "").strip()
    if clean_body and not clean_body.startswith("#"):
        return "\n".join(fm) + f"\n\n# {title}\n\n{clean_body}\n"
    if clean_body:
        return "\n".join(fm) + f"\n\n{clean_body}\n"
    return "\n".join(fm) + f"\n\n# {title}\n"


class ImaClient:
    """Thin, zero-dependency HTTP client for Tencent ima OpenAPI."""

    def __init__(
        self,
        client_id: str,
        api_key: str,
        *,
        base_url: str = IMA_OPENAPI_BASE,
        timeout: float = 25.0,
        opener: urllib.request.OpenerDirector | None = None,
        request_interval: float = DEFAULT_REQUEST_INTERVAL,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY,
    ) -> None:
        self.client_id = str(client_id or "").strip()
        self.api_key = str(api_key or "").strip()
        if not self.client_id or not self.api_key:
            raise ImaOpenApiError("缺少 ima Client ID 或 API Key")
        self.base_url = str(base_url or IMA_OPENAPI_BASE).rstrip("/")
        self.timeout = float(timeout)
        self._opener = opener
        self.request_interval = max(0.0, float(request_interval))
        self.max_retries = max(0, int(max_retries))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self._last_request_monotonic: float = 0.0

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "ima-openapi-clientid": self.client_id,
            "ima-openapi-apikey": self.api_key,
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "wiki-context/0.6.0",
        }
        if extra:
            for k, v in extra.items():
                if k and v is not None:
                    h[str(k)] = str(v)
        return h

    def _urlopen(self, req: urllib.request.Request) -> Any:
        if self._opener is not None:
            return self._opener.open(req, timeout=self.timeout)
        return urllib.request.urlopen(req, timeout=self.timeout)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_exc: ImaOpenApiError | None = None

        for attempt in range(self.max_retries + 1):
            if self.request_interval > 0 and self._last_request_monotonic > 0:
                elapsed = time.monotonic() - self._last_request_monotonic
                if elapsed < self.request_interval:
                    time.sleep(self.request_interval - elapsed)

            req = urllib.request.Request(url, data=raw_body, headers=self._headers(), method="POST")
            retryable = False
            try:
                with self._urlopen(req) as resp:
                    status = getattr(resp, "status", 200)
                    data_bytes = resp.read()
                self._last_request_monotonic = time.monotonic()
            except urllib.error.HTTPError as exc:
                self._last_request_monotonic = time.monotonic()
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                if exc.code in (401, 403):
                    raise ImaOpenApiError(
                        f"ima 凭证校验失败（HTTP {exc.code}），请检查 Client ID 与 API Key 是否正确或已撤销",
                        status_code=exc.code,
                    ) from exc
                last_exc = ImaOpenApiError(
                    f"ima 接口请求失败（HTTP {exc.code}）：{err_body or exc.reason}",
                    status_code=exc.code,
                )
                retryable = exc.code in (429, 502, 503, 504)
            except urllib.error.URLError as exc:
                self._last_request_monotonic = time.monotonic()
                raise ImaOpenApiError(f"无法连接腾讯 ima 服务器：{exc.reason}") from exc
            except TimeoutError:
                self._last_request_monotonic = time.monotonic()
                last_exc = ImaOpenApiError("连接腾讯 ima 超时，请检查网络状态")
                retryable = True
            else:
                try:
                    parsed = json.loads(data_bytes.decode("utf-8", errors="replace"))
                except json.JSONDecodeError as exc:
                    raise ImaOpenApiError(f"ima 接口返回非 JSON 内容（HTTP {status}）", status_code=status) from exc

                if not isinstance(parsed, dict):
                    raise ImaOpenApiError("ima 接口返回结构异常", status_code=status)

                code = parsed.get("code")
                if code is not None and int(code) != 0:
                    api_code = int(code)
                    msg = str(parsed.get("msg") or parsed.get("message") or f"错误码 {code}")
                    last_exc = ImaOpenApiError(
                        f"ima OpenAPI 返回错误（code={code}）：{msg}",
                        status_code=status,
                        api_code=api_code,
                    )
                    if api_code in IMA_RATE_LIMIT_CODES:
                        retryable = True
                    else:
                        raise last_exc
                else:
                    data = parsed.get("data")
                    return data if isinstance(data, dict) else parsed

            if retryable and attempt < self.max_retries:
                delay = self.retry_base_delay * (2**attempt)
                if delay > 0:
                    time.sleep(delay)
                continue
            assert last_exc is not None
            raise last_exc

        assert last_exc is not None
        raise last_exc

    def list_knowledge_bases(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """List accessible personal & shared knowledge bases, merging both endpoints."""
        by_id: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        succeeded = False
        addable_limit = max(1, min(int(limit or 50), 50))
        search_limit = max(1, min(int(limit or 20), 20))

        def _ingest_list(items: Any) -> None:
            if not isinstance(items, list):
                return
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                kb_id = str(raw.get("kb_id") or raw.get("knowledge_base_id") or raw.get("id") or "").strip()
                if not kb_id:
                    continue
                name = str(
                    raw.get("kb_name")
                    or raw.get("name")
                    or raw.get("title")
                    or f"ima 知识库 {kb_id[:8]}"
                ).strip()
                desc = str(raw.get("description") or raw.get("desc") or "").strip()
                k_cnt = raw.get("knowledge_count")
                if k_cnt is None:
                    k_cnt = raw.get("doc_count") or raw.get("file_count") or 0
                prev = by_id.get(kb_id)
                rec = {
                    "kb_id": kb_id,
                    "name": name,
                    "description": desc,
                    "knowledge_count": int(k_cnt or 0),
                    "is_shared": bool(raw.get("is_shared") or raw.get("kb_type") == 2),
                }
                if prev is None or (not prev.get("description") and desc) or (rec["knowledge_count"] > prev.get("knowledge_count", 0)):
                    by_id[kb_id] = rec

        # 1. Primary endpoint: get_addable_knowledge_base_list (official limit range: 1..50)
        try:
            cursor = ""
            for _ in range(20):
                data = self._post(
                    "wiki/v1/get_addable_knowledge_base_list",
                    {"cursor": cursor, "limit": addable_limit},
                )
                succeeded = True
                _ingest_list(
                    data.get("addable_knowledge_base_list")
                    or data.get("info_list")
                    or data.get("knowledge_base_list")
                    or data.get("list")
                    or []
                )
                next_cursor = str(data.get("next_cursor") or data.get("cursor") or "").strip()
                is_end = bool(data.get("is_end"))
                if is_end or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        except ImaOpenApiError as exc:
            errors.append(str(exc))

        # 2. Secondary endpoint: search_knowledge_base (official limit range: 1..20)
        try:
            cursor = ""
            for _ in range(20):
                data = self._post(
                    "wiki/v1/search_knowledge_base",
                    {"query": "", "cursor": cursor, "limit": search_limit},
                )
                succeeded = True
                _ingest_list(data.get("info_list") or data.get("knowledge_base_list") or data.get("list") or [])
                next_cursor = str(data.get("next_cursor") or data.get("cursor") or "").strip()
                is_end = bool(data.get("is_end"))
                if is_end or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        except ImaOpenApiError as exc:
            errors.append(str(exc))

        if not by_id and not succeeded and errors:
            raise ImaOpenApiError(errors[0])

        return sorted(by_id.values(), key=lambda x: x["name"].lower())

    def test_connection(self) -> dict[str, Any]:
        kbs = self.list_knowledge_bases(limit=50)
        return {"ok": True, "kb_count": len(kbs), "kbs": kbs}

    def list_all_knowledge_items(
        self,
        kb_id: str,
        *,
        limit: int = 50,
        max_depth: int = DEFAULT_MAX_FOLDER_DEPTH,
    ) -> list[dict[str, Any]]:
        """Recursively traverse a knowledge base including nested folders (media_type == 99)."""
        items: list[dict[str, Any]] = []
        seen_media: set[str] = set()
        visited_folders: set[str] = {""}
        queue: deque[tuple[str, list[str], int]] = deque([("", [], 0)])

        list_limit = max(1, min(int(limit or 50), 50))
        while queue:
            folder_id, folder_path, depth = queue.popleft()
            cursor = ""
            for _ in range(DEFAULT_MAX_PAGES_PER_FOLDER):
                payload: dict[str, Any] = {
                    "knowledge_base_id": kb_id,
                    "cursor": cursor,
                    "limit": list_limit,
                }
                if folder_id:
                    payload["folder_id"] = folder_id
                data = self._post("wiki/v1/get_knowledge_list", payload)
                raw_list = data.get("knowledge_list") or data.get("info_list") or data.get("list") or []
                raw_folders = data.get("folder_list") or []
                combined: list[Any] = []
                if isinstance(raw_list, list):
                    combined.extend(raw_list)
                if isinstance(raw_folders, list):
                    combined.extend(raw_folders)
                for raw in combined:
                    if not isinstance(raw, dict):
                        continue
                    media_id = str(raw.get("media_id") or raw.get("id") or "").strip()
                    raw_folder_id = str(raw.get("folder_id") or "").strip()
                    media_type = raw.get("media_type")
                    try:
                        mt_int = int(media_type) if media_type is not None else 0
                    except (TypeError, ValueError):
                        mt_int = 0
                    title = str(raw.get("title") or raw.get("name") or "").strip()

                    is_official_folder = bool(raw_folder_id) and not media_id
                    if mt_int == IMA_MEDIA_TYPE_FOLDER or bool(raw.get("is_folder")) or is_official_folder:
                        sub_fid = raw_folder_id or media_id
                        if sub_fid and sub_fid not in visited_folders and depth < max_depth:
                            visited_folders.add(sub_fid)
                            seg = _sanitize_segment(title, fallback=f"folder-{sub_fid[:8]}")
                            queue.append((sub_fid, [*folder_path, seg], depth + 1))
                        continue

                    if not media_id or media_id in seen_media:
                        continue
                    seen_media.add(media_id)
                    enriched = dict(raw)
                    enriched["media_id"] = media_id
                    enriched["media_type"] = mt_int
                    enriched["title"] = title or f"文档-{media_id[:8]}"
                    enriched["folder_path"] = list(folder_path)
                    items.append(enriched)

                next_cursor = str(data.get("next_cursor") or data.get("cursor") or "").strip()
                is_end = bool(data.get("is_end"))
                if is_end or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor

        return items

    def get_media_info(self, media_id: str) -> dict[str, Any]:
        return self._post("wiki/v1/get_media_info", {"media_id": str(media_id)})

    def get_note_content(self, note_id: str, *, target_content_format: int = 0) -> dict[str, Any]:
        return self._post(
            "note/v1/get_doc_content",
            {"note_id": str(note_id), "target_content_format": int(target_content_format)},
        )

    def download_signed_url(
        self,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> tuple[bytes, str]:
        scheme = urllib.parse.urlsplit(str(url or "")).scheme.lower()
        if scheme not in {"http", "https"}:
            raise ImaOpenApiError(f"不支持的下载地址协议：{scheme or 'unknown'}")
        headers = {"User-Agent": "wiki-context/0.6.0"}
        if extra_headers:
            for k, v in extra_headers.items():
                if k and v is not None:
                    headers[str(k)] = str(v)
        req = urllib.request.Request(str(url), headers=headers, method="GET")
        try:
            with self._urlopen(req) as resp:
                ctype = str(resp.headers.get("Content-Type") or "")
                chunks: list[bytes] = []
                total = 0
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > max_bytes:
                        raise ImaOpenApiError(f"远端文件超过大小上限（{max_bytes // (1024 * 1024)} MB）")
                    chunks.append(buf)
                return b"".join(chunks), ctype
        except urllib.error.HTTPError as exc:
            raise ImaOpenApiError(f"下载 ima 文件失败（HTTP {exc.code}）", status_code=exc.code) from exc
        except urllib.error.URLError as exc:
            raise ImaOpenApiError(f"下载 ima 文件网络错误：{exc.reason}") from exc


def _extract_note_text(doc_resp: dict[str, Any]) -> str:
    for key in ("content", "markdown", "text", "doc_content", "body"):
        val = doc_resp.get(key)
        if isinstance(val, str) and val.strip():
            return val
    # Nested data check
    inner = doc_resp.get("doc") or doc_resp.get("note")
    if isinstance(inner, dict):
        for key in ("content", "markdown", "text", "body"):
            val = inner.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def _extract_download_info(media_info: dict[str, Any]) -> tuple[str, dict[str, str]]:
    url_info = media_info.get("url_info") if isinstance(media_info.get("url_info"), dict) else {}
    url = str(
        url_info.get("url")
        or url_info.get("download_url")
        or media_info.get("file_url")
        or media_info.get("download_url")
        or ""
    ).strip()
    headers: dict[str, str] = {}
    for container in (url_info.get("headers"), media_info.get("headers")):
        if isinstance(container, dict):
            for k, v in container.items():
                if k and v is not None:
                    headers[str(k)] = str(v)
    return url, headers


def _is_anti_bot_html_page(url: str, raw_bytes: bytes, content_type: str) -> str | None:
    """Detect WeChat/anti-bot verification gate HTML so we never index captcha pages as real docs."""
    ctype_low = str(content_type or "").lower()
    url_low = str(url or "").lower()
    url_path = url_low.split("?", 1)[0]
    if "html" not in ctype_low and not url_path.endswith((".html", ".htm")) and "mp.weixin.qq.com" not in url_low:
        return None
    text = raw_bytes[:65536].decode("utf-8", errors="replace")
    if "环境异常" in text and (
        "完成验证后即可继续访问" in text
        or "wappoc_appmsgcaptcha" in text
        or "去验证" in text
    ):
        return "该微信公众号文章触发了微信环境验证拦截，暂无法直接抓取正文，请通过原链接或腾讯 ima 客户端查看"
    if "mp.weixin.qq.com" in url_low and "访问过于频繁" in text:
        return "该微信公众号文章访问受限（访问过于频繁），暂无法直接抓取正文，请通过原链接或腾讯 ima 客户端查看"
    return None


def _extract_note_id(item: dict[str, Any], media_info: dict[str, Any] | None = None) -> str:
    for obj in (media_info or {}, item):
        if not isinstance(obj, dict):
            continue
        nb = obj.get("notebook_ext_info")
        if isinstance(nb, dict):
            nid = str(nb.get("notebook_id") or nb.get("note_id") or "").strip()
            if nid:
                return nid
        ni = obj.get("note_info")
        if isinstance(ni, dict):
            nid = str(ni.get("content_id") or ni.get("note_id") or "").strip()
            if nid:
                return nid
        nid = str(obj.get("note_id") or "").strip()
        if nid:
            return nid
        url_info = obj.get("url_info")
        if isinstance(url_info, dict):
            raw_u = str(url_info.get("url") or "").strip()
            if raw_u.lower().startswith("chrome://note"):
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(raw_u).query)
                docid = str((qs.get("docid") or [""])[0] or "").strip()
                if docid:
                    return docid
    return ""


def _build_note_or_stub_bytes(
    client: ImaClient,
    *,
    note_id: str,
    title: str,
    media_id: str,
    kb_id: str,
    kb_name: str,
    media_type: int,
    source_url: str,
    update_time: str,
    abstract: str = "",
) -> tuple[bytes, bool]:
    try:
        doc_resp = client.get_note_content(note_id, target_content_format=0)
    except ImaOpenApiError as exc:
        if exc.api_code in {210005, 210011, 210034}:
            md = _format_note_markdown(
                title=title,
                body=abstract or f"（来自腾讯 ima 知识库「{kb_name}」，非本人创建的共享笔记暂不支持导出正文）",
                media_id=media_id,
                kb_id=kb_id,
                media_type=media_type,
                source_url=source_url,
                updated_at=update_time,
                sync_quality="stub_only",
            )
            return md.encode("utf-8"), True
        raise
    body = _extract_note_text(doc_resp)
    md = _format_note_markdown(
        title=title,
        body=body,
        media_id=media_id,
        kb_id=kb_id,
        media_type=media_type,
        source_url=source_url,
        updated_at=update_time,
    )
    return md.encode("utf-8"), False


def sync_ima_kb_to_vault(
    client: ImaClient,
    *,
    kb_id: str,
    kb_name: str,
    vault_dir: Path | str,
    force: bool = False,
    config_dir: Path | str | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Incrementally sync an ima knowledge base into a local managed wiki-context vault."""
    vpath = Path(vault_dir).expanduser().resolve()
    cfg = VaultConfig.load(vpath)
    sources_root = cfg.sources_root
    sources_root.mkdir(parents=True, exist_ok=True)

    state_file = vpath / ".ima_sync_state.json"
    prev_state: dict[str, dict[str, Any]] = {}
    if state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("items"), dict):
                prev_state = loaded["items"]
        except Exception:
            prev_state = {}

    if progress_cb:
        progress_cb({"phase": "listing", "done": 0, "total": 1, "current": f"正在遍历 ima 知识库「{kb_name}」目录..."})

    remote_items = client.list_all_knowledge_items(kb_id)
    total = len(remote_items)
    next_state: dict[str, dict[str, Any]] = {}
    used_rel_paths: set[str] = set()

    synced = 0
    unchanged = 0
    failed = 0
    stub_count = 0
    stub_items: list[dict[str, Any]] = []
    errors: list[str] = []
    consecutive_perm_denied = 0
    real_content_count = 0

    for idx, item in enumerate(remote_items, start=1):
        media_id = str(item.get("media_id") or "").strip()
        title = str(item.get("title") or f"文档-{media_id[:8]}").strip()
        mt = int(item.get("media_type") or 0)
        folder_path = [str(s) for s in (item.get("folder_path") or []) if str(s).strip()]
        update_time = str(
            item.get("update_time") or item.get("updated_at") or item.get("modify_time") or ""
        ).strip()
        source_url = str(item.get("url") or item.get("source_url") or "").strip()

        if progress_cb:
            progress_cb({"phase": "syncing", "done": idx - 1, "total": max(1, total), "current": title})

        prev = prev_state.get(media_id)
        if (
            not force
            and prev
            and update_time not in {"", "0"}
            and prev.get("update_time") == update_time
            and prev.get("folder_path") == folder_path
            and prev.get("title") == title
        ):
            old_rel = str(prev.get("rel_path") or "")
            if old_rel and (sources_root / old_rel).is_file():
                next_state[media_id] = prev
                used_rel_paths.add(old_rel)
                unchanged += 1
                if prev.get("is_stub"):
                    stub_count += 1
                    if len(stub_items) < 20:
                        stub_items.append({
                            "media_id": media_id,
                            "title": title,
                            "rel_path": old_rel,
                        })
                else:
                    real_content_count += 1
                continue

        try:
            raw_bytes: bytes | None = None
            ext = ".md"
            is_stub = False
            note_id = _extract_note_id(item)
            media_info: dict[str, Any] | None = None

            if mt == IMA_MEDIA_TYPE_NOTE and note_id:
                abstract = str(item.get("abstract") or item.get("summary") or item.get("highlight_content") or "").strip()
                raw_bytes, is_stub = _build_note_or_stub_bytes(
                    client,
                    note_id=note_id,
                    title=title,
                    media_id=media_id,
                    kb_id=kb_id,
                    kb_name=kb_name,
                    media_type=mt,
                    source_url=source_url,
                    update_time=update_time,
                    abstract=abstract,
                )
                ext = ".md"
            else:
                try:
                    media_info = client.get_media_info(media_id)
                    consecutive_perm_denied = 0
                except ImaOpenApiError as exc:
                    if exc.api_code in IMA_RATE_LIMIT_CODES or exc.status_code in (401, 403, 429, 500, 502, 503, 504):
                        raise
                    if exc.api_code in IMA_PERM_DENIED_CODES:
                        consecutive_perm_denied += 1
                        if real_content_count == 0 and (
                            ("订阅知识库" in str(exc) and consecutive_perm_denied >= 3)
                            or consecutive_perm_denied >= 5
                        ):
                            abort_exc = ImaOpenApiError(
                                f"腾讯 ima 官方接口限制：知识库「{kb_name}」为订阅/受限知识库，无法导出原文（{exc}）。仅支持同步你自己创建的个人知识库或具备导出权限的知识库。",
                                status_code=exc.status_code,
                                api_code=exc.api_code,
                            )
                            setattr(abort_exc, "_abort_sync", True)
                            raise abort_exc from exc
                    media_info = None

                if isinstance(media_info, dict) and mt == 0 and media_info.get("media_type") is not None:
                    try:
                        mt = int(media_info.get("media_type") or 0)
                    except (TypeError, ValueError):
                        pass

                resolved_note_id = _extract_note_id(item, media_info)
                dl_url, dl_headers = _extract_download_info(media_info or {})
                dl_is_http = dl_url.lower().startswith(("http://", "https://"))

                if resolved_note_id and (mt == IMA_MEDIA_TYPE_NOTE or not dl_is_http):
                    abstract = str(item.get("abstract") or item.get("summary") or item.get("highlight_content") or "").strip()
                    raw_bytes, is_stub = _build_note_or_stub_bytes(
                        client,
                        note_id=resolved_note_id,
                        title=title,
                        media_id=media_id,
                        kb_id=kb_id,
                        kb_name=kb_name,
                        media_type=mt,
                        source_url=source_url,
                        update_time=update_time,
                        abstract=abstract,
                    )
                    ext = ".md"
                elif dl_is_http:
                    dl_bytes, ctype = client.download_signed_url(dl_url, extra_headers=dl_headers)
                    anti_bot_reason = _is_anti_bot_html_page(dl_url, dl_bytes, ctype)
                    if anti_bot_reason is not None:
                        is_stub = True
                        md = _format_note_markdown(
                            title=title,
                            body=f"（{anti_bot_reason}）",
                            media_id=media_id,
                            kb_id=kb_id,
                            media_type=mt,
                            source_url=source_url or dl_url,
                            updated_at=update_time,
                            sync_quality="stub_only",
                        )
                        raw_bytes = md.encode("utf-8")
                        ext = ".md"
                    else:
                        ext = _extract_ext_from_url_or_mime(dl_url, ctype, title)
                        raw_bytes = dl_bytes
                else:
                    # Graceful metadata stub if neither download URL nor note content is exposed
                    is_stub = True
                    abstract = str(item.get("abstract") or item.get("summary") or item.get("highlight_content") or "").strip()
                    md = _format_note_markdown(
                        title=title,
                        body=abstract or f"（来自腾讯 ima 知识库「{kb_name}」，暂未返回可下载正文）",
                        media_id=media_id,
                        kb_id=kb_id,
                        media_type=mt,
                        source_url=source_url,
                        updated_at=update_time,
                        sync_quality="stub_only",
                    )
                    raw_bytes = md.encode("utf-8")
                    ext = ".md"

            # Determine clean local path preserving nested folder_path
            base_stem = _sanitize_segment(title, fallback=f"ima-{media_id[:8]}")
            if base_stem.lower().endswith(ext):
                base_stem = base_stem[: -len(ext)] or f"ima-{media_id[:8]}"
            rel_dir = Path(*folder_path) if folder_path else Path(".")
            candidate_rel = (rel_dir / f"{base_stem}{ext}").as_posix()
            if candidate_rel.startswith("./"):
                candidate_rel = candidate_rel[2:]
            if candidate_rel in used_rel_paths:
                short_id = hashlib.sha256(media_id.encode("utf-8")).hexdigest()[:6]
                candidate_rel = (rel_dir / f"{base_stem}-{short_id}{ext}").as_posix()
                if candidate_rel.startswith("./"):
                    candidate_rel = candidate_rel[2:]

            dest_file = sources_root / candidate_rel
            dest_file.parent.mkdir(parents=True, exist_ok=True)

            content_hash = hashlib.sha256(raw_bytes or b"").hexdigest()
            if not dest_file.is_file() or prev is None or prev.get("content_hash") != content_hash:
                dest_file.write_bytes(raw_bytes or b"")
                synced += 1
            else:
                unchanged += 1

            # Remove old path if renamed/moved in ima
            if prev and prev.get("rel_path") and prev["rel_path"] != candidate_rel:
                old_p = sources_root / str(prev["rel_path"])
                if old_p.is_file():
                    try:
                        old_p.unlink()
                    except OSError:
                        pass

            used_rel_paths.add(candidate_rel)
            state_entry: dict[str, Any] = {
                "rel_path": candidate_rel,
                "update_time": update_time,
                "content_hash": content_hash,
                "media_type": mt,
                "title": title,
                "folder_path": folder_path,
            }
            if is_stub:
                state_entry["is_stub"] = True
                stub_count += 1
                if len(stub_items) < 20:
                    stub_items.append({
                        "media_id": media_id,
                        "title": title,
                        "rel_path": candidate_rel,
                    })
            else:
                real_content_count += 1
            next_state[media_id] = state_entry
        except Exception as exc:
            if getattr(exc, "_abort_sync", False):
                raise
            failed += 1
            errors.append(f"{title}: {exc}")
            # Preserve previous state on transient error so we don't delete good local mirror
            if prev:
                next_state[media_id] = prev
                if prev.get("rel_path"):
                    used_rel_paths.add(str(prev["rel_path"]))
                if prev.get("is_stub"):
                    stub_count += 1
                    if len(stub_items) < 20:
                        stub_items.append({
                            "media_id": media_id,
                            "title": str(prev.get("title") or title),
                            "rel_path": str(prev.get("rel_path") or ""),
                        })

    # Remove mirror files that were deleted in ima
    removed = 0
    for old_mid, old_rec in prev_state.items():
        if old_mid not in next_state:
            old_rel = str(old_rec.get("rel_path") or "")
            if old_rel:
                old_file = sources_root / old_rel
                if old_file.is_file():
                    try:
                        old_file.unlink()
                        removed += 1
                    except OSError:
                        pass

    synced_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tmp_state = state_file.with_suffix(".json.tmp")
    tmp_state.write_text(
        json.dumps(
            {
                "kb_id": kb_id,
                "kb_name": kb_name,
                "synced_at": synced_at,
                "items": next_state,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    os.replace(tmp_state, state_file)

    if progress_cb:
        progress_cb({"phase": "extracting", "done": total, "total": max(1, total), "current": "正在提取文本并重建搜索索引..."})

    vault_sync = sync_vault(vpath, force=force, config_dir=config_dir, rebuild=True, on_progress=progress_cb)

    return {
        "kb_id": kb_id,
        "kb_name": kb_name,
        "total_remote": total,
        "synced": synced,
        "unchanged": unchanged,
        "removed": removed,
        "failed": failed,
        "stub_count": stub_count,
        "stub_items": stub_items[:20],
        "errors": errors[:10],
        "synced_at": synced_at,
        "vault_sync": vault_sync,
    }
