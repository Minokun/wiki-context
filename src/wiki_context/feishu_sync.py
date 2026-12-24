"""Feishu / Lark Open Platform read-only Wiki & Cloud Doc sync engine.

Pure Python standard library only. Supports:
- App identity (`tenant_access_token`) and optional browser OAuth (`user_access_token`)
  with serialized single-use `refresh_token` rotation via caller-supplied lock & callback.
- Recursive paginated traversal of `wiki/v2/spaces` and `wiki/v2/spaces/:space_id/nodes`
  with shortcut cycle protection and depth guards.
- Content adapters:
  - `docx` -> rich Markdown converted from paginated `docx/v1/documents/:id/blocks`
    (headings, paragraphs, nested lists, todo, code, quotes, callouts, dividers, GFM tables),
    falling back to `raw_content` if blocks fail or yield empty text.
  - `doc` -> `doc/v2/:token/raw_content` (fallback: export `.docx`).
  - `sheet` / `bitable` -> async `drive/v1/export_tasks` (`.xlsx`), degrading gracefully
    to a stub `.md` if export fails or times out.
  - `file` -> `drive/v1/files/:token/download` gated by `READABLE_EXTS`, secret guards,
    and 50 MiB limit.
  - `mindnote` / `slides` / `board` / other -> stub `.md` with title, type, and link.
- Strict deletion guard: removes stale local mirrors ONLY when complete with zero errors.
- Credentials are NEVER stored in `.feishu_sync_state.json`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .config import VaultConfig
from .policy import READABLE_EXTS, _is_secret_filename
from .state_lock import atomic_write_json, atomic_write_text
from .sync import sync_vault
from .time_utils import iso_shanghai

FEISHU_SYNC_STATE_FILENAME = ".feishu_sync_state.json"

FEISHU_DOMAINS: dict[str, tuple[str, str, str]] = {
    "feishu": ("https://open.feishu.cn", "https://accounts.feishu.cn", "https://feishu.cn"),
    "lark": ("https://open.larksuite.com", "https://accounts.larksuite.com", "https://larksuite.com"),
}

FEISHU_OAUTH_SCOPES = (
    "offline_access wiki:wiki:readonly docx:document:readonly "
    "drive:drive:readonly drive:export:readonly"
)
FEISHU_APP_REGISTRATION_PATH = "/oauth/v1/app/registration"
FEISHU_DEVICE_AUTH_PATH = "/oauth/v1/device_authorization"
FEISHU_DEVICE_TOKEN_PATH = "/oauth/v3/token"

DEFAULT_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_DEPTH = 14
DEFAULT_REQUEST_TIMEOUT = 20.0
DEFAULT_REQUEST_INTERVAL = 0.12
DEFAULT_MAX_RETRIES = 4
DEFAULT_RETRY_BASE_DELAY = 0.6
DEFAULT_EXPORT_MAX_WAIT_SEC = 45.0
_STREAM_CHUNK_BYTES = 64 * 1024

_RATE_LIMIT_CODES = frozenset({99991400, 99991403})
_TOKEN_EXPIRED_CODES = frozenset({99991663, 99991664, 99991668, 99991677})
_PERM_DENIED_CODES = frozenset({99991672, 131006, 1770032, 1061004, 1069901})
_NOT_FOUND_CODES = frozenset({131005, 1770002, 1061003})

_DOCX_CODE_LANGS: dict[int, str] = {
    1: "",
    2: "abap",
    3: "ada",
    4: "apache",
    5: "apex",
    6: "assembly",
    7: "bash",
    8: "csharp",
    9: "cpp",
    10: "c",
    12: "cmake",
    15: "css",
    18: "dockerfile",
    22: "go",
    24: "groovy",
    25: "html",
    28: "java",
    29: "javascript",
    30: "json",
    32: "kotlin",
    34: "latex",
    36: "lua",
    39: "markdown",
    40: "matlab",
    43: "nginx",
    44: "objectivec",
    49: "php",
    50: "plaintext",
    52: "powershell",
    53: "prolog",
    56: "python",
    57: "r",
    58: "ruby",
    59: "rust",
    61: "scala",
    63: "shell",
    64: "sql",
    65: "swift",
    67: "typescript",
    69: "vbnet",
    70: "xml",
    71: "yaml",
}


class FeishuSyncError(RuntimeError):
    """Raised when a Feishu / Lark OpenAPI request fails."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "unknown",
        code: int = 0,
        status_code: int = 0,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.code = code
        self.status_code = status_code


def normalize_feishu_domain(domain: str) -> str:
    d = str(domain or "feishu").strip().lower()
    return "lark" if d == "lark" else "feishu"


def _mask_app_id(app_id: str) -> str:
    s = str(app_id or "").strip()
    if len(s) <= 8:
        return "••••" if s else ""
    return f"{s[:6]}…{s[-4:]}"


def parse_feishu_wiki_token(raw: str) -> str:
    """Extract a wiki/docx node token from a bare token or pasted Feishu/Lark URL."""
    s = str(raw or "").strip()
    if not s:
        raise FeishuSyncError("请输入飞书知识库链接或节点 Token", category="protocol")
    if "://" in s:
        parsed = urllib.parse.urlparse(s)
        parts = [p for p in parsed.path.split("/") if p]
        for marker in ("wiki", "docx", "docs", "sheets", "base", "file", "mindnotes", "slides"):
            if marker in parts:
                idx = parts.index(marker)
                if idx + 1 < len(parts):
                    tok = parts[idx + 1].strip()
                    if tok:
                        return tok
        if parts:
            return parts[-1].strip()
        raise FeishuSyncError("无法从链接中识别知识库节点 Token", category="protocol")
    # Strip accidental query fragments
    tok = s.split("?", 1)[0].split("#", 1)[0].strip("/")
    if not re.match(r"^[A-Za-z0-9_-]{6,128}$", tok):
        raise FeishuSyncError("输入的飞书链接或节点 Token 格式无效", category="protocol")
    return tok


def _sanitize_segment(name: str, fallback: str = "untitled", max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", str(name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". -_")
    if cleaned in ("", ".", ".."):
        return fallback
    return cleaned[:max_len].rstrip(". -_") or fallback


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _prune_empty_dirs(root: Path, start: Path) -> None:
    cur = start
    root_resolved = root.resolve()
    while cur != root_resolved and root_resolved in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _stream_to_file(resp: Any, dest_path: Path, max_bytes: int) -> int:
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
                    raise FeishuSyncError(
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


def _yaml_escape(val: str) -> str:
    return json.dumps(str(val or ""), ensure_ascii=False)


# ---- Docx Blocks -> Markdown Renderer ----

def _render_inline_elements(elements: list[dict[str, Any]] | None) -> str:
    if not elements:
        return ""
    parts: list[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        if isinstance(el.get("text_run"), dict):
            tr = el["text_run"]
            txt = str(tr.get("content") or "")
            if not txt:
                continue
            style = tr.get("text_element_style") if isinstance(tr.get("text_element_style"), dict) else {}
            if style.get("inline_code"):
                if "`" in txt:
                    txt = f"`` {txt} ``"
                else:
                    txt = f"`{txt}`"
            else:
                if style.get("bold"):
                    txt = f"**{txt}**"
                if style.get("italic"):
                    txt = f"*{txt}*"
                if style.get("strikethrough"):
                    txt = f"~~{txt}~~"
            link = style.get("link") if isinstance(style.get("link"), dict) else None
            url = urllib.parse.unquote(str((link or {}).get("url") or "")).strip()
            if url and (url.startswith("http://") or url.startswith("https://")):
                txt = f"[{txt}]({url})"
            parts.append(txt)
        elif isinstance(el.get("mention_user"), dict):
            mu = el["mention_user"]
            label = str(mu.get("user_id") or "用户").strip()
            parts.append(f"@{label}")
        elif isinstance(el.get("mention_doc"), dict):
            md = el["mention_doc"]
            label = str(md.get("title") or "文档").strip()
            url = str(md.get("url") or "").strip()
            parts.append(f"[{label}]({url})" if url.startswith(("http://", "https://")) else label)
        elif isinstance(el.get("equation"), dict):
            eq = str(el["equation"].get("content") or "").strip()
            if eq:
                parts.append(f"${eq}$")
    return "".join(parts)


def _extract_plain_text_from_elements(elements: list[dict[str, Any]] | None) -> str:
    if not elements:
        return ""
    out: list[str] = []
    for el in elements:
        if isinstance(el, dict) and isinstance(el.get("text_run"), dict):
            out.append(str(el["text_run"].get("content") or ""))
    return "".join(out)


def _render_block_text(block: dict[str, Any], key: str) -> str:
    body = block.get(key)
    if not isinstance(body, dict):
        return ""
    return _render_inline_elements(body.get("elements"))


def _render_table_markdown(
    table_block: dict[str, Any],
    block_map: dict[str, dict[str, Any]],
) -> str:
    tbl = table_block.get("table") if isinstance(table_block.get("table"), dict) else {}
    prop = tbl.get("property") if isinstance(tbl.get("property"), dict) else {}
    row_size = int(prop.get("row_size") or 0)
    col_size = int(prop.get("column_size") or 0)
    cell_ids = list(table_block.get("children") or tbl.get("cells") or [])
    if row_size <= 0 or col_size <= 0 or not cell_ids:
        return ""

    rows: list[list[str]] = []
    for r in range(row_size):
        row_cells: list[str] = []
        for c in range(col_size):
            idx = r * col_size + c
            cell_text = ""
            if idx < len(cell_ids):
                cell_blk = block_map.get(str(cell_ids[idx]))
                if isinstance(cell_blk, dict):
                    inner_lines: list[str] = []
                    for cid in cell_blk.get("children") or []:
                        cb = block_map.get(str(cid))
                        if not isinstance(cb, dict):
                            continue
                        bt = int(cb.get("block_type") or 0)
                        line = ""
                        if bt == 2:
                            line = _render_block_text(cb, "text")
                        elif 3 <= bt <= 11:
                            line = _render_block_text(cb, f"heading{bt - 2}")
                        elif bt == 12:
                            line = _render_block_text(cb, "bullet")
                        elif bt == 13:
                            line = _render_block_text(cb, "ordered")
                        elif bt == 17:
                            line = _render_block_text(cb, "todo")
                        elif bt == 14:
                            code_obj = cb.get("code") if isinstance(cb.get("code"), dict) else {}
                            line = _extract_plain_text_from_elements(code_obj.get("elements"))
                        line = line.strip()
                        if line:
                            inner_lines.append(line)
                    cell_text = "<br>".join(inner_lines)
            cell_text = cell_text.replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")
            row_cells.append(cell_text)
        rows.append(row_cells)

    if not rows:
        return ""
    header = "| " + " | ".join(rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * col_size) + " |"
    body_rows = ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join([header, sep, *body_rows])


def render_docx_blocks_to_markdown(blocks: list[dict[str, Any]], *, title: str = "") -> str:
    """Convert Feishu docx v1 blocks list into clean GFM Markdown."""
    block_map: dict[str, dict[str, Any]] = {}
    root_block: dict[str, Any] | None = None
    for b in blocks:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("block_id") or "")
        if bid:
            block_map[bid] = b
        if int(b.get("block_type") or 0) == 1 and root_block is None:
            root_block = b

    visited: set[str] = set()

    def render_children(ids: list[Any], indent: int = 0) -> list[str]:
        out: list[str] = []
        for raw_id in ids:
            blk = block_map.get(str(raw_id))
            if blk is not None:
                rendered = render_block(blk, indent=indent)
                if rendered:
                    out.append(rendered)
        return out

    def render_block(blk: dict[str, Any], indent: int = 0) -> str:
        bid = str(blk.get("block_id") or "")
        if bid:
            if bid in visited:
                return ""
            visited.add(bid)

        bt = int(blk.get("block_type") or 0)
        pad = "  " * indent
        children = list(blk.get("children") or [])

        if bt == 1:
            return "\n\n".join(render_children(children, indent=0))
        if bt == 2:
            txt = _render_block_text(blk, "text").strip()
            nested = render_children(children, indent=indent)
            parts = ([f"{pad}{txt}"] if txt else []) + nested
            return "\n\n".join(parts)
        if 3 <= bt <= 11:
            lvl = min(6, bt - 2)
            txt = _render_block_text(blk, f"heading{bt - 2}").strip()
            return f"{'#' * lvl} {txt}" if txt else ""
        if bt == 12:
            txt = _render_block_text(blk, "bullet").strip()
            lines = [f"{pad}- {txt}"] if txt else []
            for ch in render_children(children, indent=indent + 1):
                lines.append(ch)
            return "\n".join(lines)
        if bt == 13:
            txt = _render_block_text(blk, "ordered").strip()
            lines = [f"{pad}1. {txt}"] if txt else []
            for ch in render_children(children, indent=indent + 1):
                lines.append(ch)
            return "\n".join(lines)
        if bt == 14:
            code_obj = blk.get("code") if isinstance(blk.get("code"), dict) else {}
            style = code_obj.get("style") if isinstance(code_obj.get("style"), dict) else {}
            lang = _DOCX_CODE_LANGS.get(int(style.get("language") or 0), "")
            body = _extract_plain_text_from_elements(code_obj.get("elements")).rstrip("\n")
            return f"```{lang}\n{body}\n```"
        if bt == 15:
            txt = _render_block_text(blk, "quote").strip()
            return f"> {txt}" if txt else ""
        if bt == 17:
            todo_obj = blk.get("todo") if isinstance(blk.get("todo"), dict) else {}
            style = todo_obj.get("style") if isinstance(todo_obj.get("style"), dict) else {}
            mark = "x" if style.get("done") else " "
            txt = _render_inline_elements(todo_obj.get("elements")).strip()
            lines = [f"{pad}- [{mark}] {txt}"]
            for ch in render_children(children, indent=indent + 1):
                lines.append(ch)
            return "\n".join(lines)
        if bt == 19 or bt == 34:
            # Callout / quote container
            inner = render_children(children, indent=0)
            if not inner:
                return ""
            quoted_lines: list[str] = []
            for chunk in inner:
                for ln in chunk.splitlines():
                    quoted_lines.append(f"> {ln}" if ln.strip() else ">")
            return "\n".join(quoted_lines)
        if bt == 22:
            return "---"
        if bt == 31:
            return _render_table_markdown(blk, block_map)
        if bt == 27:
            # Image block placeholder
            return "![图片]"
        if children and bt != 32:
            return "\n\n".join(render_children(children, indent=indent))
        return ""

    sections: list[str] = []
    if root_block is not None:
        body = render_block(root_block, indent=0).strip()
        if body:
            sections.append(body)
    else:
        for b in blocks:
            if isinstance(b, dict) and str(b.get("block_id") or "") not in visited:
                txt = render_block(b, indent=0).strip()
                if txt:
                    sections.append(txt)

    text = "\n\n".join(s for s in sections if s).strip()
    if title and not text.startswith(f"# {title}"):
        return f"# {title}\n\n{text}\n" if text else f"# {title}\n"
    return (text + "\n") if text else ""


def _map_feishu_error(code: int, msg: str, *, status_code: int = 0) -> FeishuSyncError:
    text = str(msg or "").strip() or f"错误码 {code}"
    if code in _RATE_LIMIT_CODES or status_code == 429:
        return FeishuSyncError(f"飞书接口触发限流（{code or 429}）：{text}", category="rate_limit", code=code, status_code=status_code)
    if code in _TOKEN_EXPIRED_CODES or status_code == 401:
        return FeishuSyncError(f"飞书认证失效（{code or 401}）：{text}", category="auth", code=code, status_code=status_code)
    if code in _PERM_DENIED_CODES or status_code == 403:
        return FeishuSyncError(
            f"无权限访问飞书资源（{code or 403}）：{text}。请确认应用已开通只读权限并发布版本，或将应用添加为对应知识空间成员 / 改用个人账号授权。",
            category="permission",
            code=code,
            status_code=status_code,
        )
    if code in _NOT_FOUND_CODES or status_code == 404:
        return FeishuSyncError(f"未找到目标飞书资源（{code or 404}）：{text}", category="not_found", code=code, status_code=status_code)
    return FeishuSyncError(f"飞书接口错误（{code or status_code}）：{text}", category="unknown", code=code, status_code=status_code)


class FeishuClient:
    """Pure-stdlib Feishu / Lark OpenAPI read-only client."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        domain: str = "feishu",
        user_access_token: str = "",
        refresh_token: str = "",
        user_token_expires_at: float = 0.0,
        token_lock: threading.Lock | None = None,
        on_token_rotated: Callable[[str, str, float], None] | None = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        request_interval: float = DEFAULT_REQUEST_INTERVAL,
        api_base_override: str = "",
    ) -> None:
        self.app_id = str(app_id or "").strip()
        self.app_secret = str(app_secret or "").strip()
        self.domain = normalize_feishu_domain(domain)
        api_base, accounts_base, web_base = FEISHU_DOMAINS[self.domain]
        self.api_base = (api_base_override or api_base).rstrip("/")
        self.accounts_base = (api_base_override or accounts_base).rstrip("/")
        self.web_base = web_base.rstrip("/")
        self.user_access_token = str(user_access_token or "").strip()
        self.refresh_token = str(refresh_token or "").strip()
        self.user_token_expires_at = float(user_token_expires_at or 0.0)
        self._token_lock = token_lock or threading.Lock()
        self._on_token_rotated = on_token_rotated
        self.timeout = float(timeout)
        self.request_interval = float(request_interval)
        self._tenant_token = ""
        self._tenant_expires_at = 0.0
        self._last_req_ts = 0.0

    @property
    def uses_user_auth(self) -> bool:
        return bool(self.user_access_token or self.refresh_token)

    def _pace(self) -> None:
        if self.request_interval <= 0:
            return
        now = time.monotonic()
        wait = self.request_interval - (now - self._last_req_ts)
        if wait > 0:
            time.sleep(wait)
        self._last_req_ts = time.monotonic()

    def _get_tenant_token(self, *, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and self._tenant_token and now < self._tenant_expires_at - 120:
            return self._tenant_token
        if not self.app_id or not self.app_secret:
            raise FeishuSyncError("请填写飞书应用的 App ID 与 App Secret", category="auth")
        res = self._request_json(
            "POST",
            "/open-apis/auth/v3/tenant_access_token/internal",
            body={"app_id": self.app_id, "app_secret": self.app_secret},
            auth=False,
            allow_token_retry=False,
        )
        tok = str(res.get("tenant_access_token") or "").strip()
        if not tok:
            raise FeishuSyncError("未能获取 tenant_access_token，请检查 App ID / App Secret", category="auth")
        ttl = int(res.get("expire") or 7200)
        self._tenant_token = tok
        self._tenant_expires_at = now + ttl
        return tok

    def _get_user_token(self, *, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and self.user_access_token and now < self.user_token_expires_at - 120:
            return self.user_access_token
        with self._token_lock:
            now = time.time()
            if not force_refresh and self.user_access_token and now < self.user_token_expires_at - 120:
                return self.user_access_token
            if not self.refresh_token:
                if self.user_access_token and not force_refresh:
                    return self.user_access_token
                raise FeishuSyncError("个人飞书授权已过期，请重新点击「使用个人飞书账号授权」", category="auth")
            res = self._request_json(
                "POST",
                "/open-apis/authen/v2/oauth/token",
                body={
                    "grant_type": "refresh_token",
                    "client_id": self.app_id,
                    "client_secret": self.app_secret,
                    "refresh_token": self.refresh_token,
                },
                auth=False,
                allow_token_retry=False,
            )
            data = res.get("data") if isinstance(res.get("data"), dict) else res
            new_at = str(data.get("access_token") or "").strip()
            new_rt = str(data.get("refresh_token") or self.refresh_token).strip()
            expires_in = int(data.get("expires_in") or 7200)
            if not new_at:
                raise FeishuSyncError("刷新飞书个人授权令牌失败，请重新授权", category="auth")
            new_exp = time.time() + expires_in
            self.user_access_token = new_at
            self.refresh_token = new_rt
            self.user_token_expires_at = new_exp
            if self._on_token_rotated is not None:
                self._on_token_rotated(new_at, new_rt, new_exp)
            return new_at

    def _active_bearer(self, *, force_refresh: bool = False) -> str:
        if self.uses_user_auth:
            return self._get_user_token(force_refresh=force_refresh)
        return self._get_tenant_token(force_refresh=force_refresh)

    def _build_url(self, path: str, query: dict[str, Any] | None = None) -> str:
        base = f"{self.api_base}{path}"
        if query:
            clean = {k: str(v) for k, v in query.items() if v is not None and str(v) != ""}
            if clean:
                return f"{base}?{urllib.parse.urlencode(clean)}"
        return base

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = True,
        allow_token_retry: bool = True,
    ) -> dict[str, Any]:
        url = self._build_url(path, query)
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        token_retried = False
        last_err: FeishuSyncError | None = None

        for attempt in range(DEFAULT_MAX_RETRIES):
            self._pace()
            headers = {"Accept": "application/json"}
            if payload is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            if auth:
                headers["Authorization"] = f"Bearer {self._active_bearer(force_refresh=False)}"
            req = urllib.request.Request(url, data=payload, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    status = int(getattr(resp, "status", 200))
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise FeishuSyncError("飞书接口返回格式异常", category="protocol", status_code=status)
                code = int(parsed.get("code") or 0)
                if code == 0:
                    return parsed
                if code in _TOKEN_EXPIRED_CODES and auth and allow_token_retry and not token_retried:
                    token_retried = True
                    self._active_bearer(force_refresh=True)
                    continue
                if code in _RATE_LIMIT_CODES and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = _map_feishu_error(code, str(parsed.get("msg") or ""), status_code=status)
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise _map_feishu_error(code, str(parsed.get("msg") or ""), status_code=status)
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
                code = 0
                msg = ""
                try:
                    p = json.loads(raw)
                    if isinstance(p, dict):
                        code = int(p.get("code") or 0)
                        msg = str(p.get("msg") or p.get("error_description") or p.get("error") or "")
                except ValueError:
                    msg = raw[:200]
                if code in _TOKEN_EXPIRED_CODES and auth and allow_token_retry and not token_retried:
                    token_retried = True
                    self._active_bearer(force_refresh=True)
                    continue
                if (exc.code == 429 or exc.code >= 500 or code in _RATE_LIMIT_CODES) and attempt < DEFAULT_MAX_RETRIES - 1:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else DEFAULT_RETRY_BASE_DELAY * (2**attempt)
                    last_err = _map_feishu_error(code, msg, status_code=exc.code)
                    time.sleep(min(delay, 10.0))
                    continue
                raise _map_feishu_error(code, msg, status_code=exc.code) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                last_err = FeishuSyncError(f"连接飞书接口失败：{reason}", category="network")
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise last_err from exc
            except ValueError as exc:
                raise FeishuSyncError("飞书接口返回非 JSON 内容", category="protocol") from exc

        raise last_err or FeishuSyncError("飞书接口请求失败", category="network")

    def _download_binary(
        self,
        path: str,
        dest_path: Path,
        max_bytes: int,
    ) -> int:
        url = self._build_url(path)
        token_retried = False
        last_err: FeishuSyncError | None = None
        for attempt in range(DEFAULT_MAX_RETRIES):
            self._pace()
            headers = {"Authorization": f"Bearer {self._active_bearer(force_refresh=False)}"}
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        raise FeishuSyncError(
                            f"文件超过单文件上限（{max_bytes // (1024 * 1024)} MB），已跳过",
                            category="oversize",
                        )
                    return _stream_to_file(resp, dest_path, max_bytes)
            except FeishuSyncError as exc:
                if exc.category == "oversize":
                    raise
                raise
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and not token_retried:
                    token_retried = True
                    self._active_bearer(force_refresh=True)
                    continue
                if (exc.code == 429 or exc.code >= 500) and attempt < DEFAULT_MAX_RETRIES - 1:
                    last_err = _map_feishu_error(0, str(exc), status_code=exc.code)
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise _map_feishu_error(0, str(exc), status_code=exc.code) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                last_err = FeishuSyncError(f"下载飞书文件失败：{reason}", category="network")
                if attempt < DEFAULT_MAX_RETRIES - 1:
                    time.sleep(DEFAULT_RETRY_BASE_DELAY * (2**attempt))
                    continue
                raise last_err from exc
        raise last_err or FeishuSyncError("下载飞书文件失败", category="network")

    def build_oauth_authorize_url(self, redirect_uri: str, state: str) -> str:
        params = urllib.parse.urlencode(
            {
                "client_id": self.app_id,
                "redirect_uri": redirect_uri,
                "scope": FEISHU_OAUTH_SCOPES,
                "state": state,
            }
        )
        return f"{self.accounts_base}/open-apis/authen/v1/authorize?{params}"

    def exchange_oauth_code(self, code: str, redirect_uri: str) -> dict[str, Any]:
        res = self._request_json(
            "POST",
            "/open-apis/authen/v2/oauth/token",
            body={
                "grant_type": "authorization_code",
                "client_id": self.app_id,
                "client_secret": self.app_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            auth=False,
            allow_token_retry=False,
        )
        data = res.get("data") if isinstance(res.get("data"), dict) else res
        access_token = str(data.get("access_token") or "").strip()
        refresh_token = str(data.get("refresh_token") or "").strip()
        expires_in = int(data.get("expires_in") or 7200)
        if not access_token:
            raise FeishuSyncError("换取飞书用户令牌失败，请重新授权", category="auth")
        self.user_access_token = access_token
        self.refresh_token = refresh_token
        self.user_token_expires_at = time.time() + expires_in

        user_name = ""
        user_open_id = ""
        try:
            uinfo = self._request_json("GET", "/open-apis/authen/v1/user_info", auth=True)
            ud = uinfo.get("data") if isinstance(uinfo.get("data"), dict) else {}
            user_name = str(ud.get("name") or ud.get("en_name") or "").strip()
            user_open_id = str(ud.get("open_id") or "").strip()
        except Exception:
            pass
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": self.user_token_expires_at,
            "user_name": user_name,
            "user_open_id": user_open_id,
        }

    def test_connection(self) -> dict[str, Any]:
        self._active_bearer(force_refresh=True)
        space_count = 0
        warning = ""
        try:
            spaces = self.list_spaces(page_size=20)
            space_count = len(spaces)
        except FeishuSyncError as exc:
            if exc.category == "permission":
                warning = str(exc)
            else:
                raise
        return {
            "ok": True,
            "auth_mode": "user" if self.uses_user_auth else "tenant",
            "space_count": space_count,
            "warning": warning,
        }

    def list_spaces(self, page_size: int = 50) -> list[dict[str, Any]]:
        spaces: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        while True:
            q: dict[str, Any] = {"page_size": min(max(1, page_size), 50)}
            if page_token:
                q["page_token"] = page_token
            res = self._request_json("GET", "/open-apis/wiki/v2/spaces", query=q)
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("space_id") or "").strip()
                if not sid:
                    continue
                spaces.append(
                    {
                        "space_id": sid,
                        "name": str(item.get("name") or sid).strip(),
                        "description": str(item.get("description") or "").strip(),
                        "space_type": str(item.get("space_type") or "").strip(),
                        "visibility": str(item.get("visibility") or "").strip(),
                    }
                )
            has_more = bool(data.get("has_more"))
            next_tok = str(data.get("page_token") or "").strip()
            if not has_more or not next_tok or next_tok in seen_tokens:
                break
            seen_tokens.add(next_tok)
            page_token = next_tok
        return spaces

    def list_nodes(self, space_id: str, parent_node_token: str = "") -> list[dict[str, Any]]:
        nodes: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        while True:
            q: dict[str, Any] = {"page_size": 50}
            if parent_node_token:
                q["parent_node_token"] = parent_node_token
            if page_token:
                q["page_token"] = page_token
            res = self._request_json("GET", f"/open-apis/wiki/v2/spaces/{urllib.parse.quote(space_id)}/nodes", query=q)
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                nodes.append(_normalize_node(item))
            has_more = bool(data.get("has_more"))
            next_tok = str(data.get("page_token") or "").strip()
            if not has_more or not next_tok or next_tok in seen_tokens:
                break
            seen_tokens.add(next_tok)
            page_token = next_tok
        return nodes

    def get_node(self, token: str) -> dict[str, Any]:
        res = self._request_json("GET", "/open-apis/wiki/v2/spaces/get_node", query={"token": token})
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        node = data.get("node") if isinstance(data.get("node"), dict) else None
        if not node:
            raise FeishuSyncError("未找到对应的飞书知识库节点", category="not_found")
        return _normalize_node(node)

    def fetch_docx_markdown(self, document_id: str, *, title: str = "") -> str:
        blocks: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        try:
            while True:
                q: dict[str, Any] = {"page_size": 500}
                if page_token:
                    q["page_token"] = page_token
                res = self._request_json(
                    "GET",
                    f"/open-apis/docx/v1/documents/{urllib.parse.quote(document_id)}/blocks",
                    query=q,
                )
                data = res.get("data") if isinstance(res.get("data"), dict) else {}
                for item in data.get("items") or []:
                    if isinstance(item, dict):
                        blocks.append(item)
                has_more = bool(data.get("has_more"))
                next_tok = str(data.get("page_token") or "").strip()
                if not has_more or not next_tok or next_tok in seen_tokens:
                    break
                seen_tokens.add(next_tok)
                page_token = next_tok
            md = render_docx_blocks_to_markdown(blocks, title=title)
            if md.strip():
                return md
        except FeishuSyncError as exc:
            if exc.category in ("auth", "permission"):
                raise
        # Fallback to plain raw_content
        res_raw = self._request_json(
            "GET",
            f"/open-apis/docx/v1/documents/{urllib.parse.quote(document_id)}/raw_content",
        )
        data = res_raw.get("data") if isinstance(res_raw.get("data"), dict) else {}
        content = str(data.get("content") or "").strip()
        if title and content and not content.startswith(f"# {title}"):
            return f"# {title}\n\n{content}\n"
        return (content + "\n") if content else (f"# {title}\n" if title else "")

    def fetch_doc_raw_content(self, doc_token: str) -> str:
        res = self._request_json(
            "GET",
            f"/open-apis/doc/v2/{urllib.parse.quote(doc_token)}/raw_content",
        )
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        return str(data.get("content") or "").strip()

    def export_cloud_file(
        self,
        obj_token: str,
        obj_type: str,
        file_extension: str,
        dest_path: Path,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        *,
        max_wait_sec: float = DEFAULT_EXPORT_MAX_WAIT_SEC,
    ) -> int:
        create_res = self._request_json(
            "POST",
            "/open-apis/drive/v1/export_tasks",
            body={
                "file_extension": file_extension,
                "token": obj_token,
                "type": obj_type,
            },
        )
        ticket = str(((create_res.get("data") or {}).get("ticket")) or "").strip()
        if not ticket:
            raise FeishuSyncError("创建飞书导出任务未返回 ticket", category="protocol")

        deadline = time.monotonic() + max_wait_sec
        delay = 0.8
        file_token = ""
        while True:
            poll_res = self._request_json(
                "GET",
                f"/open-apis/drive/v1/export_tasks/{urllib.parse.quote(ticket)}",
                query={"token": obj_token},
            )
            result = ((poll_res.get("data") or {}).get("result")) or {}
            job_status = int(result.get("job_status") if result.get("job_status") is not None else 1)
            if job_status == 0:
                file_token = str(result.get("file_token") or "").strip()
                break
            if job_status >= 3:
                err_msg = str(result.get("job_error_msg") or f"导出失败（状态 {job_status}）")
                raise FeishuSyncError(err_msg, category="protocol")
            if time.monotonic() >= deadline:
                raise FeishuSyncError("飞书文档导出超时", category="network")
            time.sleep(delay)
            delay = min(delay * 1.5, 4.0)

        if not file_token:
            raise FeishuSyncError("飞书导出完成但未返回下载令牌", category="protocol")
        return self._download_binary(
            f"/open-apis/drive/v1/export_tasks/file/{urllib.parse.quote(file_token)}/download",
            dest_path,
            max_bytes,
        )

    def download_drive_file(
        self,
        file_token: str,
        dest_path: Path,
        max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> int:
        return self._download_binary(
            f"/open-apis/drive/v1/files/{urllib.parse.quote(file_token)}/download",
            dest_path,
            max_bytes,
        )

    def node_url(self, node_token: str) -> str:
        return f"{self.web_base}/wiki/{node_token}"


def _normalize_node(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "space_id": str(item.get("space_id") or "").strip(),
        "node_token": str(item.get("node_token") or "").strip(),
        "obj_token": str(item.get("obj_token") or "").strip(),
        "obj_type": str(item.get("obj_type") or "").strip().lower(),
        "node_type": str(item.get("node_type") or "").strip().lower(),
        "origin_node_token": str(item.get("origin_node_token") or "").strip(),
        "origin_space_id": str(item.get("origin_space_id") or "").strip(),
        "parent_node_token": str(item.get("parent_node_token") or "").strip(),
        "title": str(item.get("title") or "").strip() or "未命名文档",
        "has_child": bool(item.get("has_child")),
        "obj_edit_time": str(item.get("obj_edit_time") or "").strip(),
        "obj_create_time": str(item.get("obj_create_time") or "").strip(),
    }


def _choose_node_filename(node: dict[str, Any], used_names: set[str]) -> tuple[str, str]:
    """Return (filename, extension_kind) ensuring sibling uniqueness."""
    title = str(node.get("title") or "untitled").strip()
    obj_type = str(node.get("obj_type") or "").lower()
    ntok = str(node.get("node_token") or "")[:6] or "node"

    if obj_type == "file":
        ext = Path(title).suffix.lower()
        stem = _sanitize_segment(Path(title).stem if ext else title)
        base_name = f"{stem}{ext}"
    elif obj_type in ("sheet", "bitable"):
        stem = _sanitize_segment(title)
        base_name = f"{stem}.xlsx"
    else:
        stem = _sanitize_segment(title)
        base_name = f"{stem}.md"

    candidate = base_name
    if candidate.lower() in used_names:
        ext = Path(base_name).suffix
        candidate = f"{Path(base_name).stem}-{ntok}{ext}"
    used_names.add(candidate.lower())
    return candidate, obj_type


def _build_frontmatter(node: dict[str, Any], url: str, *, is_stub: bool = False, note: str = "") -> str:
    lines = [
        "---",
        f"title: {_yaml_escape(node.get('title') or '')}",
        f"source: {_yaml_escape(url)}",
        f"feishu_obj_type: {_yaml_escape(node.get('obj_type') or '')}",
        f"feishu_node_token: {_yaml_escape(node.get('node_token') or '')}",
    ]
    if node.get("obj_edit_time"):
        lines.append(f"source_mtime: {_yaml_escape(node['obj_edit_time'])}")
    if is_stub:
        lines.append("sync_quality: stub")
    if note:
        lines.append(f"sync_note: {_yaml_escape(note)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def sync_feishu_to_vault(
    client: FeishuClient,
    *,
    connection_id: str,
    space_id: str,
    root_node_token: str = "",
    vault_name: str,
    vault_dir: Path | str,
    force: bool = False,
    config_dir: Path | str | None = None,
    max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    max_depth: int = DEFAULT_MAX_DEPTH,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Incrementally mirror a Feishu wiki space (or subtree) into a local managed vault."""
    vpath = Path(vault_dir).expanduser().resolve()
    cfg = VaultConfig.load(vpath)
    sources_root = cfg.sources_root.resolve()
    sources_root.mkdir(parents=True, exist_ok=True)

    state_file = vpath / FEISHU_SYNC_STATE_FILENAME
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
                "current": f"正在遍历飞书知识空间「{vault_name}」目录...",
            }
        )

    # Traverse tree: queue holds (parent_node_token, dir_rel_prefix, depth)
    discovered: list[tuple[dict[str, Any], str]] = []
    visited_nodes: set[str] = set()
    queue: deque[tuple[str, str, int]] = deque()
    errors: list[dict[str, str]] = []
    complete = True

    root_tok = str(root_node_token or "").strip()
    if root_tok:
        try:
            root_node = client.get_node(root_tok)
            if root_node.get("node_token"):
                visited_nodes.add(root_node["node_token"])
            if root_node.get("origin_node_token"):
                visited_nodes.add(root_node["origin_node_token"])
            fname, _ = _choose_node_filename(root_node, set())
            discovered.append((root_node, fname))
            if root_node.get("has_child"):
                queue.append((root_tok, _sanitize_segment(root_node.get("title") or "root"), 1))
        except Exception as exc:
            complete = False
            errors.append({"node": root_tok, "error": str(exc)})
    else:
        queue.append(("", "", 0))

    while queue:
        parent_tok, dir_prefix, depth = queue.popleft()
        try:
            children = client.list_nodes(space_id, parent_tok)
        except Exception as exc:
            complete = False
            errors.append({"node": parent_tok or space_id, "error": str(exc)})
            continue

        used_names: set[str] = set()
        used_dirs: set[str] = set()
        for node in children:
            ntok = node.get("node_token") or ""
            origin_tok = node.get("origin_node_token") or ""
            # Cycle guard (handles wiki shortcuts pointing back to ancestors)
            if not ntok or ntok in visited_nodes or (origin_tok and origin_tok in visited_nodes):
                continue
            visited_nodes.add(ntok)
            if origin_tok:
                visited_nodes.add(origin_tok)

            fname, _ = _choose_node_filename(node, used_names)
            rel_path = f"{dir_prefix}/{fname}" if dir_prefix else fname
            discovered.append((node, rel_path))

            if node.get("has_child"):
                if depth + 1 > max_depth:
                    complete = False
                    errors.append({"node": ntok, "error": f"超过最大目录深度 ({max_depth})"})
                    continue
                sub_dir = _sanitize_segment(node.get("title") or ntok[:6])
                if sub_dir.lower() in used_dirs:
                    sub_dir = f"{sub_dir}-{ntok[:6]}"
                used_dirs.add(sub_dir.lower())
                child_prefix = f"{dir_prefix}/{sub_dir}" if dir_prefix else sub_dir
                queue.append((ntok, child_prefix, depth + 1))

        if progress_cb:
            progress_cb(
                {
                    "phase": "listing",
                    "done": len(discovered),
                    "total": 0,
                    "current": f"已发现 {len(discovered)} 个飞书节点...",
                }
            )

    total = len(discovered)
    next_items: dict[str, dict[str, Any]] = {}
    seen_tokens: set[str] = set()
    downloaded = 0
    unchanged = 0
    stub_count = 0
    skipped_non_doc = 0
    skipped_oversize = 0

    for idx, (node, rel_path) in enumerate(discovered, start=1):
        ntok = str(node.get("node_token") or "")
        obj_token = str(node.get("obj_token") or "")
        obj_type = str(node.get("obj_type") or "").lower()
        title = str(node.get("title") or ntok)
        edit_time = str(node.get("obj_edit_time") or "")
        url = client.node_url(ntok)

        local_path = (sources_root / rel_path).resolve()
        if not local_path.is_relative_to(sources_root):
            complete = False
            errors.append({"node": ntok, "error": "本地目标路径越界，已拒绝写入"})
            continue

        # Skip non-readable file attachments before recording or downloading
        if obj_type == "file":
            ext = Path(title).suffix.lower()
            if not ext or ext not in READABLE_EXTS or _is_secret_filename(title):
                skipped_non_doc += 1
                continue

        seen_tokens.add(ntok)
        if progress_cb:
            progress_cb(
                {
                    "phase": "syncing",
                    "done": idx - 1,
                    "total": max(1, total),
                    "current": rel_path,
                }
            )

        prev = prev_items.get(ntok) if isinstance(prev_items.get(ntok), dict) else None
        if (
            not force
            and prev is not None
            and not prev.get("is_stub")
            and prev.get("obj_token") == obj_token
            and prev.get("obj_type") == obj_type
            and prev.get("obj_edit_time") == edit_time
            and prev.get("title") == title
            and prev.get("rel_path") == rel_path
            and local_path.is_file()
        ):
            unchanged += 1
            next_items[ntok] = dict(prev)
            continue

        is_stub = False
        try:
            if obj_type == "docx":
                md_body = client.fetch_docx_markdown(obj_token, title=title)
                full_md = _build_frontmatter(node, url) + md_body
                atomic_write_text(local_path, full_md)
            elif obj_type == "doc":
                try:
                    raw_txt = client.fetch_doc_raw_content(obj_token)
                    md_body = f"# {title}\n\n{raw_txt}\n" if raw_txt else f"# {title}\n"
                    atomic_write_text(local_path, _build_frontmatter(node, url) + md_body)
                except FeishuSyncError:
                    # Fallback to export docx
                    docx_rel = str(Path(rel_path).with_suffix(".docx"))
                    docx_local = (sources_root / docx_rel).resolve()
                    if not docx_local.is_relative_to(sources_root):
                        raise FeishuSyncError("本地导出路径越界", category="protocol")
                    client.export_cloud_file(obj_token, "doc", "docx", docx_local, max_bytes=max_download_bytes)
                    rel_path = docx_rel
                    local_path = docx_local
            elif obj_type in ("sheet", "bitable"):
                try:
                    client.export_cloud_file(obj_token, obj_type, "xlsx", local_path, max_bytes=max_download_bytes)
                except FeishuSyncError as exc:
                    if exc.category == "oversize":
                        skipped_oversize += 1
                        continue
                    # Graceful stub fallback on export failure/timeout
                    stub_rel = str(Path(rel_path).with_suffix(".md"))
                    stub_local = (sources_root / stub_rel).resolve()
                    if not stub_local.is_relative_to(sources_root):
                        raise
                    stub_body = (
                        _build_frontmatter(node, url, is_stub=True, note=str(exc))
                        + f"# {title}\n\n> 该飞书{'电子表格' if obj_type == 'sheet' else '多维表格'}暂未完成导出：{exc}\n\n原链接：{url}\n"
                    )
                    atomic_write_text(stub_local, stub_body)
                    rel_path = stub_rel
                    local_path = stub_local
                    is_stub = True
                    stub_count += 1
            elif obj_type == "file":
                client.download_drive_file(obj_token, local_path, max_bytes=max_download_bytes)
            else:
                stub_body = (
                    _build_frontmatter(node, url, is_stub=True, note=f"暂不支持直接提取类型：{obj_type}")
                    + f"# {title}\n\n> 节点类型 `{obj_type or 'unknown'}` 暂仅保留标题与原文链接索引。\n\n原链接：{url}\n"
                )
                atomic_write_text(local_path, stub_body)
                is_stub = True
                stub_count += 1

            sha256 = _sha256_file(local_path)
            downloaded += 1
            next_items[ntok] = {
                "rel_path": rel_path,
                "obj_token": obj_token,
                "obj_type": obj_type,
                "obj_edit_time": edit_time,
                "title": title,
                "is_stub": is_stub,
                "sha256": sha256,
            }
        except FeishuSyncError as exc:
            if exc.category == "oversize":
                skipped_oversize += 1
                continue
            complete = False
            errors.append({"node": ntok, "error": str(exc)})
            if prev is not None and local_path.is_file():
                next_items[ntok] = dict(prev)
        except Exception as exc:
            complete = False
            errors.append({"node": ntok, "error": str(exc)})
            if prev is not None and local_path.is_file():
                next_items[ntok] = dict(prev)

    # Strict deletion guard: only unlink stale mirrors when traversal + fetch completed cleanly.
    removed = 0
    error_count = len(errors)
    if complete and error_count == 0:
        for old_tok, old_meta in prev_items.items():
            if old_tok in seen_tokens:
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
        for old_tok, old_meta in prev_items.items():
            if old_tok not in next_items and isinstance(old_meta, dict):
                next_items[old_tok] = dict(old_meta)

    synced_at = iso_shanghai()
    atomic_write_json(
        state_file,
        {
            "version": 1,
            "connection_id": connection_id,
            "space_id": space_id,
            "root_node_token": root_tok,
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
        "space_id": space_id,
        "root_node_token": root_tok,
        "synced_at": synced_at,
        "complete": bool(complete and error_count == 0),
        "total_nodes": total,
        "downloaded": downloaded,
        "unchanged": unchanged,
        "removed": removed,
        "stub_count": stub_count,
        "skipped_non_doc": skipped_non_doc,
        "skipped_oversize": skipped_oversize,
        "error_count": error_count,
        "errors": errors[:20],
        "vault_sync": vault_sync,
    }


# ---- Zero-Config QR Login (Official App Registration + RFC 8628 Device Flow) ----

def _post_form_json(
    url: str,
    fields: dict[str, str],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[int, dict[str, Any]]:
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req_headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise FeishuSyncError(f"连接飞书认证服务失败：{reason}", category="network") from exc
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            parsed = {}
    except ValueError:
        parsed = {}
    return status, parsed


def start_feishu_app_registration(
    *,
    domain: str = "feishu",
    accounts_base_override: str = "",
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> dict[str, Any]:
    """Start Feishu/Lark official one-click app registration device flow (Stage 1)."""
    dom = normalize_feishu_domain(domain)
    open_base, _, _ = FEISHU_DOMAINS[dom]
    # Per official larksuite/cli protocol, registration always bootstraps against Feishu accounts host.
    accounts_base = (accounts_base_override or FEISHU_DOMAINS["feishu"][1]).rstrip("/")
    url = f"{accounts_base}{FEISHU_APP_REGISTRATION_PATH}"
    status, data = _post_form_json(
        url,
        {
            "action": "begin",
            "archetype": "PersonalAgent",
            "auth_method": "client_secret",
            "request_user_info": "open_id tenant_brand",
        },
        timeout=timeout,
    )
    if status >= 400 or data.get("error") or int(data.get("code") or 0) != 0:
        msg = str(data.get("error_description") or data.get("msg") or data.get("error") or f"HTTP {status}")
        raise FeishuSyncError(f"发起飞书扫码创建应用失败：{msg}", category="auth", status_code=status)

    device_code = str(data.get("device_code") or "").strip()
    user_code = str(data.get("user_code") or "").strip()
    if not device_code:
        raise FeishuSyncError("飞书未返回有效的设备注册码", category="protocol", status_code=status)
    ver_uri = str(data.get("verification_uri") or "").strip()
    ver_complete = str(data.get("verification_uri_complete") or "").strip()
    if not ver_complete:
        ver_complete = f"{open_base}/page/launcher?user_code={urllib.parse.quote(user_code)}"
    raw_exp = int(data.get("expire_in") or data.get("expires_in") or 600)
    expires_in = raw_exp if raw_exp > 0 else 600
    raw_iv = int(data.get("interval") or 5)
    interval = max(1, min(raw_iv if raw_iv > 0 else 5, 60))
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": ver_uri or ver_complete,
        "verification_uri_complete": ver_complete,
        "expires_in": expires_in,
        "interval": interval,
    }


def poll_feishu_app_registration(
    device_code: str,
    *,
    domain: str = "feishu",
    accounts_base_override: str = "",
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> dict[str, Any]:
    """Poll Feishu/Lark official app registration status (Stage 1)."""
    dom = normalize_feishu_domain(domain)
    accounts_base = (accounts_base_override or FEISHU_DOMAINS[dom][1]).rstrip("/")
    url = f"{accounts_base}{FEISHU_APP_REGISTRATION_PATH}"
    status, data = _post_form_json(
        url,
        {
            "action": "poll",
            "device_code": str(device_code or "").strip(),
        },
        timeout=timeout,
    )
    oauth_err = str(data.get("error") or "").strip()
    user_info = data.get("user_info") if isinstance(data.get("user_info"), dict) else {}
    tenant_brand = str(user_info.get("tenant_brand") or "").strip().lower()
    open_id = str(user_info.get("open_id") or "").strip()

    if oauth_err == "access_denied":
        msg = str(data.get("status_message") or data.get("error_description") or data.get("msg") or "你已取消本次授权")
        return {"status": "denied", "message": msg}
    if oauth_err in ("expired_token", "invalid_grant"):
        msg = str(data.get("error_description") or data.get("msg") or "二维码已过期，请重新生成")
        return {"status": "expired", "message": msg}
    if oauth_err == "slow_down":
        return {"status": "slow_down"}
    if oauth_err == "authorization_pending":
        if tenant_brand in ("feishu", "lark") and tenant_brand != dom:
            return {"status": "switch_brand", "tenant_brand": tenant_brand}
        return {"status": "pending"}
    if oauth_err:
        msg = str(data.get("error_description") or data.get("msg") or oauth_err)
        return {"status": "error", "message": msg}
    if status in (401, 403):
        msg = str(data.get("error_description") or data.get("msg") or f"HTTP {status}")
        return {"status": "denied", "message": msg}

    if tenant_brand in ("feishu", "lark") and tenant_brand != dom:
        return {"status": "switch_brand", "tenant_brand": tenant_brand}

    code_val = int(data.get("code") or 0)
    if code_val != 0:
        msg = str(data.get("msg") or data.get("error_description") or f"错误码 {code_val}")
        return {"status": "error", "message": msg}

    client_id = str(data.get("client_id") or "").strip()
    client_secret = str(data.get("client_secret") or "").strip()
    if client_id and client_secret and 200 <= status < 300:
        return {
            "status": "ok",
            "client_id": client_id,
            "client_secret": client_secret,
            "open_id": open_id,
            "tenant_brand": tenant_brand or dom,
        }
    return {"status": "pending"}


def start_feishu_device_authorization(
    app_id: str,
    app_secret: str,
    *,
    domain: str = "feishu",
    scope: str = FEISHU_OAUTH_SCOPES,
    accounts_base_override: str = "",
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> dict[str, Any]:
    """Start RFC 8628 device authorization flow for user_access_token (Stage 2)."""
    dom = normalize_feishu_domain(domain)
    accounts_base = (accounts_base_override or FEISHU_DOMAINS[dom][1]).rstrip("/")
    url = f"{accounts_base}{FEISHU_DEVICE_AUTH_PATH}"
    eff_scope = str(scope or "").strip()
    if "offline_access" not in eff_scope.split():
        eff_scope = f"{eff_scope} offline_access".strip()
    basic = base64.b64encode(f"{app_id}:{app_secret}".encode("utf-8")).decode("ascii")
    status, data = _post_form_json(
        url,
        {
            "client_id": str(app_id or "").strip(),
            "scope": eff_scope,
        },
        headers={"Authorization": f"Basic {basic}"},
        timeout=timeout,
    )
    if status >= 400 or data.get("error"):
        msg = str(data.get("error_description") or data.get("msg") or data.get("error") or f"HTTP {status}")
        raise FeishuSyncError(f"发起飞书账号扫码授权失败：{msg}", category="auth", status_code=status)

    device_code = str(data.get("device_code") or "").strip()
    user_code = str(data.get("user_code") or "").strip()
    ver_uri = str(data.get("verification_uri") or "").strip()
    ver_complete = str(data.get("verification_uri_complete") or "").strip() or ver_uri
    if not device_code or not ver_complete:
        raise FeishuSyncError("飞书未返回有效的授权链接或设备码", category="protocol", status_code=status)
    raw_exp = int(data.get("expires_in") or 240)
    raw_iv = int(data.get("interval") or 5)
    return {
        "device_code": device_code,
        "user_code": user_code,
        "verification_uri": ver_uri or ver_complete,
        "verification_uri_complete": ver_complete,
        "expires_in": raw_exp if raw_exp > 0 else 240,
        "interval": max(1, min(raw_iv if raw_iv > 0 else 5, 60)),
    }


def poll_feishu_device_token(
    app_id: str,
    app_secret: str,
    device_code: str,
    *,
    domain: str = "feishu",
    accounts_base_override: str = "",
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> dict[str, Any]:
    """Poll RFC 8628 token endpoint for user_access_token + refresh_token (Stage 2)."""
    dom = normalize_feishu_domain(domain)
    accounts_base = (accounts_base_override or FEISHU_DOMAINS[dom][1]).rstrip("/")
    url = f"{accounts_base}{FEISHU_DEVICE_TOKEN_PATH}"
    status, data = _post_form_json(
        url,
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": str(device_code or "").strip(),
            "client_id": str(app_id or "").strip(),
            "client_secret": str(app_secret or "").strip(),
        },
        timeout=timeout,
    )
    oauth_err = str(data.get("error") or "").strip()
    if oauth_err == "authorization_pending":
        return {"status": "pending"}
    if oauth_err == "slow_down":
        return {"status": "slow_down"}
    if oauth_err == "access_denied":
        msg = str(data.get("error_description") or "你已取消本次授权")
        return {"status": "denied", "message": msg}
    if oauth_err in ("expired_token", "invalid_grant"):
        msg = str(data.get("error_description") or "授权二维码已过期，请重试")
        return {"status": "expired", "message": msg}
    if oauth_err:
        msg = str(data.get("error_description") or oauth_err)
        return {"status": "error", "message": msg}
    if status >= 400:
        msg = str(data.get("error_description") or data.get("msg") or f"HTTP {status}")
        return {"status": "error", "message": msg}

    access_token = str(data.get("access_token") or "").strip()
    if access_token:
        return {
            "status": "ok",
            "access_token": access_token,
            "refresh_token": str(data.get("refresh_token") or "").strip(),
            "expires_in": int(data.get("expires_in") or 7200),
            "scope": str(data.get("scope") or ""),
        }
    return {"status": "pending"}
