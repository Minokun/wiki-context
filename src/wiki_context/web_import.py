"""Web page and WeChat Official Account URL importer for wiki-context.

Pure Python stdlib implementation (no third-party HTML/HTTP dependencies):
- SSRF-safe HTTP/HTTPS validation & redirect checking
- Canonical URL normalization & SHA-256 deduplication
- HTML-to-Markdown content extraction with dedicated WeChat (`mp.weixin.qq.com`) support
- Safe storage into in-place `sources_root` or managed `wiki_root` + automatic re-indexing
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from .config import VaultConfig
from .indexer import rebuild_index
from .sync import sync_vault

MAX_URLS_PER_BATCH = 20
DEFAULT_FETCH_TIMEOUT = 15.0
DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MB

_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "spm",
    "from",
    "isappinstalled",
    "chksm",
    "scene",
    "poc_token",
    "subscene",
    "clicktime",
    "enterid",
    "mpshare",
    "srcid",
    "sharer_sharetime",
    "sharer_shareid",
    "fbclid",
    "gclid",
    "ref",
}

_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def normalize_url(raw_url: str) -> str:
    """Normalize an HTTP(S) URL for deterministic hashing and deduplication."""
    s = (raw_url or "").strip()
    if not s:
        raise ValueError("URL 不能为空")
    parsed = urllib.parse.urlsplit(s)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError("仅支持 http:// 或 https:// 链接")
    if parsed.username or parsed.password:
        raise ValueError("不支持包含用户名或密码的链接")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL 缺少有效主机名")

    port = parsed.port
    default_port = 80 if scheme == "http" else 443
    netloc = host if (port is None or port == default_port) else f"{host}:{port}"

    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    # Strip tracking params while keeping meaningful query params (e.g. WeChat __biz/mid/idx/sn)
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    filtered = sorted(
        (k, v)
        for k, v in pairs
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    )
    query = urllib.parse.urlencode(filtered)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def compute_url_hash(normalized_url: str) -> str:
    return hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()[:16]


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_public_http_url(raw_url: str, *, allow_private: bool = False) -> str:
    """Validate URL syntax and reject loopback/private/link-local targets unless allow_private=True."""
    norm = normalize_url(raw_url)
    if allow_private:
        return norm
    parsed = urllib.parse.urlsplit(norm)
    host = (parsed.hostname or "").strip().lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise ValueError(f"出于安全限制，不允许抓取本机或内网地址：{host}")
    try:
        ipaddress.ip_address(host)
        if _is_forbidden_ip(host):
            raise ValueError(f"出于安全限制，不允许抓取内网或保留地址：{host}")
        return norm
    except ValueError as exc:
        if "出于安全限制" in str(exc):
            raise
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析域名 {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"域名 {host} 无有效解析记录")
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_forbidden_ip(str(sockaddr[0])):
            raise ValueError(f"出于安全限制，不允许抓取解析到内网地址的域名：{host}")
    return norm


def _detect_charset(content_type: str, raw_head: bytes) -> str:
    m = re.search(r"charset\s*=\s*['\"]?([a-zA-Z0-9._-]+)", content_type or "", re.IGNORECASE)
    if m:
        return m.group(1).strip()
    head_ascii = raw_head[:4096].decode("latin-1", errors="ignore")
    m2 = re.search(r"<meta[^>]+charset\s*=\s*['\"]?([a-zA-Z0-9._-]+)", head_ascii, re.IGNORECASE)
    if m2:
        return m2.group(1).strip()
    return "utf-8"


def fetch_url_html(
    url: str,
    *,
    timeout: float = DEFAULT_FETCH_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allow_private: bool = False,
) -> tuple[str, str]:
    """Fetch HTML from a validated URL and return ``(final_url, html_text)``."""
    safe_url = validate_public_http_url(url, allow_private=allow_private)

    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            target = urllib.parse.urljoin(req.full_url, newurl)
            validate_public_http_url(target, allow_private=allow_private)
            return super().redirect_request(req, fp, code, msg, headers, target)

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": _DESKTOP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = str(resp.geturl() or safe_url)
            ctype = str(resp.headers.get("Content-Type") or "")
            if ctype and not any(
                tok in ctype.lower()
                for tok in ("text/html", "application/xhtml", "text/plain", "text/markdown", "application/xml")
            ):
                raise ValueError(f"不支持的页面内容类型：{ctype.split(';')[0].strip()}")
            chunks: list[bytes] = []
            total = 0
            while True:
                buf = resp.read(65536)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    chunks.append(buf[: max_bytes - (total - len(buf))])
                    break
                chunks.append(buf)
            raw = b"".join(chunks)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"抓取失败（HTTP {exc.code}）") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"网络请求失败：{exc.reason}") from exc

    charset = _detect_charset(ctype, raw)
    try:
        html_text = raw.decode(charset, errors="replace")
    except LookupError:
        html_text = raw.decode("utf-8", errors="replace")
    return final_url, html_text


_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "iframe",
    "object",
    "embed",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "button",
    "select",
    "textarea",
    "template",
}

_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

_DANGEROUS_PROTOCOLS = ("javascript:", "vbscript:", "data:")


def _is_dangerous_url(raw_url: str, *, reject_mailto: bool = False, reject_hash: bool = False) -> bool:
    """Return True when a URL uses a dangerous or disallowed scheme after unescape & control stripping."""
    cleaned = re.sub(r"[\x00-\x20\x7f]+", "", unescape(raw_url or "")).lower()
    if not cleaned:
        return False
    if cleaned.startswith(_DANGEROUS_PROTOCOLS):
        return True
    if reject_mailto and cleaned.startswith("mailto:"):
        return True
    if reject_hash and cleaned.startswith("#"):
        return True
    return False


class _ArticleHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-Markdown converter with WeChat and semantic container detection."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.is_wechat = "mp.weixin.qq.com" in base_url.lower()

        self.meta_title = ""
        self.og_title = ""
        self.wechat_title = ""
        self.author = ""
        self.published_at = ""
        self.description = ""

        self._in_title_tag = False
        self._title_buf: list[str] = []
        self._capture_meta_id: str = ""
        self._capture_meta_buf: list[str] = []
        self._capture_meta_stack_len: int | None = None

        # Body & preferred container tracking via explicit open-tag stack
        self._tag_stack: list[str] = []
        self._skip_stack_len: int | None = None
        self._in_body = False
        self._container_stack_len: int | None = None
        self._container_priority = 0  # 3=wechat #js_content, 2=article/main, 1=content div

        self._body_out: list[str] = []
        self._container_out: list[str] = []

        # Inline / block formatting stacks
        self._list_stack: list[tuple[str, int]] = []  # ("ul"|"ol", counter)
        self._in_pre = False
        self._in_code = False
        self._blockquote_depth = 0
        self._link_stack: list[tuple[str, list[str]]] = []
        self._table_rows: list[list[str]] = []
        self._in_table = False
        self._current_row: list[str] | None = None
        self._current_cell: list[str] | None = None

    def _emit(self, text: str) -> None:
        if not text:
            return
        if self._current_cell is not None:
            self._current_cell.append(text)
            return
        if self._link_stack:
            self._link_stack[-1][1].append(text)
            return
        if self._container_stack_len is not None:
            self._container_out.append(text)
        if self._in_body:
            self._body_out.append(text)

    def _match_container_priority(self, tag: str, attrs: dict[str, str]) -> int:
        el_id = (attrs.get("id") or "").strip().lower()
        el_cls = (attrs.get("class") or "").strip().lower()
        if el_id == "js_content" or "rich_media_content" in el_cls:
            return 3
        if tag in {"article", "main"}:
            return 2
        if tag in {"div", "section"} and (
            el_id in {"content", "article", "article-content", "post-content", "main-content", "markdown-body"}
            or any(
                k in el_cls
                for k in ("article-content", "post-content", "markdown-body", "entry-content", "rich-text", "doc-content")
            )
        ):
            return 1
        return 0

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs = {k.lower(): (v or "") for k, v in attrs_list}
        is_void = tag in _VOID_TAGS
        if not is_void:
            self._tag_stack.append(tag)
        stack_len = len(self._tag_stack)

        if tag == "meta":
            name = (attrs.get("name") or "").strip().lower()
            prop = (attrs.get("property") or "").strip().lower()
            content = (attrs.get("content") or "").strip()
            if prop == "og:title" and content and not self.og_title:
                self.og_title = content
            elif name == "author" and content and not self.author:
                self.author = content
            elif prop in {"article:published_time", "og:article:published_time"} and content and not self.published_at:
                self.published_at = content
            elif name == "description" and content and not self.description:
                self.description = content
            return

        if tag == "title":
            self._in_title_tag = True
            return

        if tag == "body":
            self._in_body = True
            return

        el_id = (attrs.get("id") or "").strip().lower()
        if el_id in {"activity-name", "js_name", "publish_time"} and not is_void:
            self._capture_meta_id = el_id
            self._capture_meta_buf = []
            self._capture_meta_stack_len = stack_len

        if self._skip_stack_len is not None:
            return
        if tag in _SKIP_TAGS:
            if not is_void:
                self._skip_stack_len = stack_len
            return

        # Track highest-priority main content container
        if not is_void:
            prio = self._match_container_priority(tag, attrs)
            if prio > self._container_priority:
                self._container_priority = prio
                self._container_stack_len = stack_len
                self._container_out = []

        if not self._in_body and self._container_stack_len is None:
            return

        # Formatting tags
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            level = int(tag[1])
            self._emit(f"\n\n{'#' * level} ")
        elif tag in {"p", "div", "section"}:
            if self._current_cell is None:
                self._emit("\n\n")
        elif tag == "br":
            self._emit("  \n" if self._current_cell is None else " ")
        elif tag == "hr":
            self._emit("\n\n---\n\n")
        elif tag == "blockquote":
            self._blockquote_depth += 1
            self._emit("\n\n> ")
        elif tag == "ul":
            self._list_stack.append(("ul", 0))
            self._emit("\n")
        elif tag == "ol":
            self._list_stack.append(("ol", 0))
            self._emit("\n")
        elif tag == "li":
            indent = "  " * max(0, len(self._list_stack) - 1)
            if self._list_stack:
                kind, cnt = self._list_stack[-1]
                cnt += 1
                self._list_stack[-1] = (kind, cnt)
                bullet = f"{cnt}. " if kind == "ol" else "- "
            else:
                bullet = "- "
            self._emit(f"\n{indent}{bullet}")
        elif tag == "pre":
            self._in_pre = True
            self._emit("\n\n```\n")
        elif tag == "code":
            if not self._in_pre:
                self._in_code = True
                self._emit("`")
        elif tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")
        elif tag == "a":
            href = (attrs.get("href") or "").strip()
            if href and not _is_dangerous_url(href, reject_mailto=True, reject_hash=True):
                abs_href = urllib.parse.urljoin(self.base_url, href)
                self._link_stack.append((abs_href, []))
        elif tag == "img":
            src = (attrs.get("data-src") or attrs.get("src") or "").strip()
            if src and not _is_dangerous_url(src):
                abs_src = urllib.parse.urljoin(self.base_url, src)
                alt = (attrs.get("alt") or "").strip().replace("]", "")
                self._emit(f"\n\n![{alt}]({abs_src})\n\n" if self._current_cell is None else f"![{alt}]({abs_src})")
        elif tag == "table":
            self._in_table = True
            self._table_rows = []
        elif tag == "tr" and self._in_table:
            self._current_row = []
        elif tag in {"td", "th"} and self._current_row is not None:
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return

        if tag == "title":
            self._in_title_tag = False
            if not self.meta_title:
                self.meta_title = "".join(self._title_buf).strip()

        # Unwind tag stack back to nearest matching tag (tolerating unclosed <p>/<li>/etc.)
        matched_idx = -1
        search_floor = max(0, len(self._tag_stack) - 16)
        for idx in range(len(self._tag_stack) - 1, search_floor - 1, -1):
            if self._tag_stack[idx] == tag:
                matched_idx = idx
                break
        if matched_idx >= 0:
            del self._tag_stack[matched_idx:]
        new_len = len(self._tag_stack)

        if self._capture_meta_id and self._capture_meta_stack_len is not None and new_len < self._capture_meta_stack_len:
            val = re.sub(r"\s+", " ", "".join(self._capture_meta_buf)).strip()
            if self._capture_meta_id == "activity-name" and val:
                self.wechat_title = val
            elif self._capture_meta_id == "js_name" and val and not self.author:
                self.author = val
            elif self._capture_meta_id == "publish_time" and val and not self.published_at:
                self.published_at = val
            self._capture_meta_id = ""
            self._capture_meta_buf = []
            self._capture_meta_stack_len = None

        if self._skip_stack_len is not None:
            if new_len < self._skip_stack_len:
                self._skip_stack_len = None
            return

        if tag == "body":
            self._in_body = False

        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._emit("\n\n")
        elif tag == "blockquote":
            self._blockquote_depth = max(0, self._blockquote_depth - 1)
            self._emit("\n\n")
        elif tag in {"ul", "ol"}:
            if self._list_stack:
                self._list_stack.pop()
            self._emit("\n")
        elif tag == "pre":
            self._in_pre = False
            self._emit("\n```\n\n")
        elif tag == "code":
            if self._in_code:
                self._in_code = False
                self._emit("`")
        elif tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")
        elif tag == "a":
            if self._link_stack:
                href, buf = self._link_stack.pop()
                label = re.sub(r"\s+", " ", "".join(buf)).strip()
                if label:
                    self._emit(f"[{label}]({href})")
        elif tag in {"td", "th"} and self._current_cell is not None and self._current_row is not None:
            cell_txt = re.sub(r"\s+", " ", "".join(self._current_cell)).strip().replace("|", "\\|")
            self._current_row.append(cell_txt)
            self._current_cell = None
        elif tag == "tr" and self._current_row is not None:
            if any(c for c in self._current_row):
                self._table_rows.append(self._current_row)
            self._current_row = None
        elif tag == "table" and self._in_table:
            self._in_table = False
            if self._table_rows:
                ncols = max(len(r) for r in self._table_rows)
                lines = []
                for idx, row in enumerate(self._table_rows):
                    padded = row + [""] * (ncols - len(row))
                    lines.append("| " + " | ".join(padded) + " |")
                    if idx == 0:
                        lines.append("| " + " | ".join(["---"] * ncols) + " |")
                self._emit("\n\n" + "\n".join(lines) + "\n\n")
            self._table_rows = []

        if self._container_stack_len is not None and new_len < self._container_stack_len:
            self._container_stack_len = None

    def handle_data(self, data: str) -> None:
        if self._in_title_tag:
            self._title_buf.append(data)
            return
        if self._capture_meta_id:
            self._capture_meta_buf.append(data)
        if self._skip_stack_len is not None:
            return
        if not self._in_body and self._container_stack_len is None:
            return
        if self._in_pre:
            self._emit(data)
            return
        text = re.sub(r"[ \t\r\n]+", " ", data)
        if text == " ":
            self._emit(" ")
        elif text.strip():
            self._emit(text)


def _clean_markdown(raw_md: str) -> str:
    # Remove empty bold/italic markers caused by empty tags
    md = re.sub(r"\*\*\s*\*\*", "", raw_md)
    md = re.sub(r"(?<!\*)\*\s*\*(?!\*)", "", md)
    # Trim trailing spaces on each line (except intentional two-space breaks)
    lines = [ln.rstrip() for ln in md.splitlines()]
    md = "\n".join(lines)
    # Collapse 3+ newlines into 2
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def extract_article_markdown(html: str, url: str) -> dict[str, Any]:
    """Extract title, metadata, and clean Markdown body from an HTML page."""
    parser = _ArticleHTMLParser(url)
    parser.feed(html or "")
    parser.close()

    # Fallback regex for WeChat publish timestamp `var ct = "1700000000";`
    published_at = parser.published_at
    if not published_at and parser.is_wechat:
        m_ct = re.search(r"""var\s+ct\s*=\s*["'](\d{10})["']""", html or "")
        if m_ct:
            try:
                ts = int(m_ct.group(1))
                published_at = _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).strftime("%Y-%m-%d")
            except (ValueError, OSError):
                pass

    # Choose best container output
    container_md = _clean_markdown("".join(parser._container_out))
    body_md = _clean_markdown("".join(parser._body_out))
    markdown = container_md if len(container_md) >= 80 else (body_md or container_md)

    title = (
        parser.wechat_title
        or parser.og_title
        or parser.meta_title
        or urllib.parse.urlsplit(url).netloc
        or "网页剪藏"
    )
    title = re.sub(r"\s+", " ", unescape(title)).strip()

    # If plain text/markdown response with no HTML tags
    if not markdown and html and "<html" not in html.lower() and "<body" not in html.lower():
        markdown = html.strip()

    excerpt = re.sub(r"\s+", " ", markdown)[:200]
    return {
        "title": title,
        "author": parser.author.strip(),
        "published_at": published_at.strip(),
        "description": parser.description.strip(),
        "markdown": markdown,
        "excerpt": excerpt,
    }


_MAX_FRONTMATTER_SCAN_BYTES = 4096


def _read_frontmatter_head(md_file: Path) -> str:
    """Read YAML frontmatter up to the closing ``---`` line (capped at 4096 bytes)."""
    try:
        head = md_file.read_text(encoding="utf-8", errors="ignore")[:_MAX_FRONTMATTER_SCAN_BYTES]
    except OSError:
        return ""
    if not (head.startswith("---\n") or head.startswith("---\r\n")):
        return ""
    m_end = re.search(r"\r?\n---(?:\r?\n|$)", head[3:])
    if m_end is not None:
        return head[: 3 + m_end.start()]
    return head


def _iter_safe_md_files(base_root: Path):
    if not base_root.is_dir():
        return
    base_res = base_root.resolve()
    for md_file in base_root.rglob("*.md"):
        if md_file.is_symlink():
            continue
        try:
            rel_parts = md_file.relative_to(base_root).parts
            if any(part.startswith(".") for part in rel_parts):
                continue
            if base_res not in md_file.resolve().parents:
                continue
        except (OSError, ValueError):
            continue
        yield md_file


def _scan_existing_url_hashes(base_root: Path) -> dict[str, Path]:
    """Scan existing .md files under base_root for frontmatter `url_hash:` entries."""
    hashes: dict[str, Path] = {}
    for md_file in _iter_safe_md_files(base_root):
        fm = _read_frontmatter_head(md_file)
        if not fm:
            continue
        m = re.search(r"^url_hash:\s*['\"]?([0-9a-fA-F]{8,64})['\"]?\s*$", fm, re.MULTILINE)
        if m:
            hashes[m.group(1).lower()] = md_file
    return hashes


def _scan_existing_raw_hashes(base_root: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    """Scan existing .md files for `content_hash:` and `source_url_hash:` frontmatter entries."""
    content_hashes: dict[str, Path] = {}
    source_url_hashes: dict[str, Path] = {}
    for md_file in _iter_safe_md_files(base_root):
        fm = _read_frontmatter_head(md_file)
        if not fm:
            continue
        m_ch = re.search(r"^content_hash:\s*['\"]?([0-9a-fA-F]{8,64})['\"]?\s*$", fm, re.MULTILINE)
        if m_ch:
            content_hashes[m_ch.group(1).lower()] = md_file
        m_su = re.search(r"^source_url_hash:\s*['\"]?([0-9a-fA-F]{8,64})['\"]?\s*$", fm, re.MULTILINE)
        if m_su:
            source_url_hashes[m_su.group(1).lower()] = md_file
    return content_hashes, source_url_hashes


def _safe_slug(title: str, url_hash: str) -> str:
    slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", (title or "").strip())
    slug = re.sub(r"-+", "-", slug).strip(".-_")[:60]
    return slug or f"web-clip-{url_hash[:8]}"


def _sanitize_subfolder(folder: str, layout: str) -> str:
    raw = (folder or "").strip().replace("\\", "/")
    parts = [p.strip() for p in raw.split("/") if p.strip() and p.strip() not in {".", ".."}]
    if parts:
        return "/".join(parts)
    return "网页剪藏" if layout == "zh" else "web-clips"


def import_urls_to_vault(
    vault_path: Path,
    urls: list[str],
    *,
    folder: str = "",
    overwrite: bool = False,
    allow_private: bool = False,
    timeout: float = DEFAULT_FETCH_TIMEOUT,
    fetcher: Callable[[str], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Batch-import web/WeChat URLs into a local vault as Markdown files with URL-hash deduplication."""
    raw_urls = [str(u).strip() for u in (urls or []) if str(u).strip()]
    if not raw_urls:
        raise ValueError("请至少提供一个有效的网页链接")
    if len(raw_urls) > MAX_URLS_PER_BATCH:
        raise ValueError(f"单次最多支持导入 {MAX_URLS_PER_BATCH} 个链接")

    cfg = VaultConfig.load(vault_path)
    sub = _sanitize_subfolder(folder, cfg.layout)

    # Zero-invasion rule: never write into external managed read-only sources_root.
    if cfg.storage_mode == "managed":
        base_root = cfg.wiki_root
        use_rebuild_only = True
    else:
        base_root = cfg.sources_root
        use_rebuild_only = False

    target_dir = (base_root / sub).resolve()
    try:
        target_dir.relative_to(base_root.resolve())
    except ValueError as exc:
        raise ValueError("目标子目录路径不合法") from exc
    target_dir.mkdir(parents=True, exist_ok=True)

    existing_hashes = _scan_existing_url_hashes(base_root)
    seen_in_batch: set[str] = set()

    results: list[dict[str, Any]] = []
    imported_count = 0
    skipped_count = 0
    error_count = 0

    for raw_url in raw_urls:
        try:
            norm_url = validate_public_http_url(raw_url, allow_private=allow_private)
            url_hash = compute_url_hash(norm_url)
        except ValueError as exc:
            error_count += 1
            results.append({"url": raw_url, "status": "error", "error": str(exc)})
            continue

        if url_hash in seen_in_batch:
            skipped_count += 1
            results.append({"url": raw_url, "normalized_url": norm_url, "url_hash": url_hash, "status": "skipped_duplicate", "reason": "批次内重复链接"})
            continue
        seen_in_batch.add(url_hash)

        existing_file = existing_hashes.get(url_hash)
        if existing_file is not None and not overwrite:
            skipped_count += 1
            rel_existing = existing_file.relative_to(vault_path.resolve()).as_posix()
            results.append({
                "url": raw_url,
                "normalized_url": norm_url,
                "url_hash": url_hash,
                "status": "skipped_duplicate",
                "rel_path": rel_existing,
                "reason": "该链接已入库（自动去重跳过）",
            })
            continue

        try:
            if fetcher is not None:
                final_url, html_text = fetcher(norm_url)
            else:
                final_url, html_text = fetch_url_html(norm_url, timeout=timeout, allow_private=allow_private)
            article = extract_article_markdown(html_text, final_url or norm_url)
            body_md = str(article.get("markdown") or "").strip()
            if not body_md:
                raise ValueError("未能从页面提取到有效正文内容")
        except Exception as exc:
            error_count += 1
            results.append({"url": raw_url, "normalized_url": norm_url, "url_hash": url_hash, "status": "error", "error": str(exc)})
            continue

        title = str(article.get("title") or "网页剪藏")
        author = str(article.get("author") or "")
        published_at = str(article.get("published_at") or "")
        imported_at = time.strftime("%Y-%m-%d %H:%M:%S")

        if existing_file is not None and overwrite:
            out_path = existing_file
        else:
            slug = _safe_slug(title, url_hash)
            out_path = target_dir / f"{slug}.md"
            suffix = 2
            while out_path.exists():
                out_path = target_dir / f"{slug}-{suffix}.md"
                suffix += 1

        def _q(val: str) -> str:
            return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")

        fm_lines = [
            "---",
            f'title: "{_q(title)}"',
            f'source_url: "{_q(final_url or norm_url)}"',
            f"url_hash: {url_hash}",
            "source_type: web_clip",
            f'imported_at: "{imported_at}"',
        ]
        if author:
            fm_lines.append(f'author: "{_q(author)}"')
        if published_at:
            fm_lines.append(f'published_at: "{_q(published_at)}"')
        fm_lines.append("---")

        meta_parts = [f"原文链接：{final_url or norm_url}"]
        if author:
            meta_parts.append(f"作者：{author}")
        if published_at:
            meta_parts.append(f"发布时间：{published_at}")

        full_doc = "\n".join(fm_lines) + f"\n\n# {title}\n\n> " + " · ".join(meta_parts) + f"\n\n{body_md}\n"
        out_path.write_text(full_doc, encoding="utf-8")
        existing_hashes[url_hash] = out_path
        imported_count += 1

        rel_path = out_path.relative_to(vault_path.resolve()).as_posix()
        results.append({
            "url": raw_url,
            "normalized_url": norm_url,
            "url_hash": url_hash,
            "status": "imported",
            "title": title,
            "rel_path": rel_path,
            "chars": len(body_md),
        })

    if imported_count > 0:
        if use_rebuild_only:
            rebuild_index(vault_path)
        else:
            sync_vault(vault_path)

    return {
        "ok": True,
        "imported_count": imported_count,
        "skipped_count": skipped_count,
        "error_count": error_count,
        "target_folder": sub,
        "items": results,
    }


_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_MD_STRUCTURAL_LINE_RE = re.compile(
    r"^\s{0,3}(?:#{1,6}\s+\S|[-*+]\s+\S|\d+\.\s+\S|>\s+\S|\|(?:[^|\n]*\|)+)"
)
_PAIRED_HTML_BLOCK_RE = re.compile(
    r"(?is)<\s*(html|head|body|article|main|section|div|p|header|footer|aside|nav|"
    r"ul|ol|li|table|thead|tbody|tr|th|td|h[1-6]|blockquote|pre)\b[^>]*>.*?</\s*\1\s*>"
)
_DANGEROUS_MD_PAIR_RE = re.compile(
    r"(?is)<\s*(script|style|iframe|object|embed|svg|noscript|template|form)\b[^>]*>.*?</\s*\1\s*>"
)
_DANGEROUS_MD_VOID_RE = re.compile(r"(?is)<\s*embed\b[^>]*>")
_DANGEROUS_MD_SELFCLOSE_RE = re.compile(
    r"(?is)<\s*(?:script|style|iframe|object|svg|noscript|template|form)\b[^>]*/\s*>"
)
_DANGEROUS_MD_UNCLOSED_RE = re.compile(
    r"(?is)<\s*(?:script|style|iframe|object|svg|noscript|template|form)\b[^>]*>.*$"
)
_DANGEROUS_MD_STRAY_CLOSE_RE = re.compile(
    r"(?is)</\s*(?:script|style|iframe|object|embed|svg|noscript|template|form)\s*>"
)
_HTML_TAG_RE = re.compile(r"<([A-Za-z][A-Za-z0-9:-]*)(\s+[^>]*?)?(\s*/?)>")
_HTML_ATTR_RE = re.compile(r"""([A-Za-z_:][A-Za-z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")
_MD_LINK_OR_IMG_RE = re.compile(r"(!?)\[([^\]\n]*)\]\(([^)\n]+)\)")
_URL_ATTR_NAMES = {"href", "src", "xlink:href", "action", "formaction", "poster", "data"}


def _protect_markdown_code_spans(text: str) -> tuple[str, list[str], str]:
    """Replace fenced code blocks and inline backtick spans with collision-free placeholders."""
    prefix = "@@WCTX_CODE_"
    while prefix in text:
        prefix += "_"

    placeholders: list[str] = []

    def _alloc(raw: str) -> str:
        idx = len(placeholders)
        placeholders.append(raw)
        return f"{prefix}{idx}@@"

    # Pass 1: fenced code blocks (line-based)
    out_chunks: list[str] = []
    lines = text.splitlines(keepends=True)
    i = 0
    n_lines = len(lines)
    while i < n_lines:
        ln = lines[i]
        ln_no_nl = ln.rstrip("\r\n")
        m = _FENCE_OPEN_RE.match(ln_no_nl)
        if m:
            marker = m.group(1)
            info = m.group(2)
            # Per CommonMark, backtick fence info strings cannot contain backticks
            if marker[0] == "`" and "`" in info:
                m = None
        if m:
            f_char = marker[0]
            f_len = len(marker)
            close_re = re.compile(rf"^[ \t]{{0,3}}{re.escape(f_char)}{{{f_len},}}[ \t]*$")
            block_parts = [ln]
            j = i + 1
            while j < n_lines:
                block_parts.append(lines[j])
                if close_re.match(lines[j].rstrip("\r\n")):
                    j += 1
                    break
                j += 1
            last_part = block_parts[-1]
            if last_part.endswith("\r\n"):
                trail = "\r\n"
                block_parts[-1] = last_part[:-2]
            elif last_part.endswith("\n") or last_part.endswith("\r"):
                trail = last_part[-1]
                block_parts[-1] = last_part[:-1]
            else:
                trail = ""
            out_chunks.append(_alloc("".join(block_parts)) + trail)
            i = j
        else:
            out_chunks.append(ln)
            i += 1

    # Pass 2: inline backtick spans in non-fenced chunks
    stage1 = "".join(out_chunks)
    final_parts: list[str] = []
    pos = 0
    n = len(stage1)
    while pos < n:
        if stage1[pos] == "`":
            run_end = pos
            while run_end < n and stage1[run_end] == "`":
                run_end += 1
            k = run_end - pos
            para_break = stage1.find("\n\n", run_end)
            search_limit = n if para_break == -1 else para_break
            cur = run_end
            matched_end = -1
            while cur < search_limit:
                if stage1[cur] == "`":
                    c_end = cur
                    while c_end < search_limit and stage1[c_end] == "`":
                        c_end += 1
                    if (c_end - cur) == k:
                        matched_end = c_end
                        break
                    cur = c_end
                else:
                    cur += 1
            if matched_end != -1:
                final_parts.append(_alloc(stage1[pos:matched_end]))
                pos = matched_end
            else:
                final_parts.append(stage1[pos:run_end])
                pos = run_end
        else:
            next_bt = stage1.find("`", pos)
            if next_bt == -1:
                final_parts.append(stage1[pos:])
                break
            final_parts.append(stage1[pos:next_bt])
            pos = next_bt

    return "".join(final_parts), placeholders, prefix


def _detect_content_format(content: str) -> str:
    """Classify pasted content as ``'html'`` or ``'markdown'`` after stripping code spans."""
    masked, _, prefix = _protect_markdown_code_spans(content)
    stripped = re.sub(re.escape(prefix) + r"\d+@@", "", masked)
    if re.search(r"^\s*(?:<!doctype\s+html\b|<html\b)", stripped, re.IGNORECASE):
        return "html"
    low = stripped.lower()
    if "<html" in low and "<body" in low:
        return "html"

    md_struct = sum(1 for ln in stripped.splitlines() if _MD_STRUCTURAL_LINE_RE.match(ln))
    md_links = len(_MD_LINK_OR_IMG_RE.findall(stripped))
    html_blocks = len(_PAIRED_HTML_BLOCK_RE.findall(stripped))

    if md_struct > 0 and html_blocks == 0:
        return "markdown"
    if html_blocks > 0 and md_struct == 0 and md_links == 0:
        return "html"
    if md_struct > 0 and html_blocks > 0:
        if stripped.lstrip().startswith("<") and html_blocks > md_struct:
            return "html"
        return "markdown"
    if (
        md_struct == 0
        and md_links == 0
        and stripped.lstrip().startswith("<")
        and re.match(
            r"^\s*<\s*(?:body|article|main|section|div|p|h[1-6]|ul|ol|table|blockquote)\b",
            stripped,
            re.IGNORECASE,
        )
    ):
        return "html"
    return "markdown"


def _sanitize_markdown_content(raw_md: str) -> str:
    """Strip active HTML/script payloads and dangerous URLs from Markdown while preserving code spans."""
    masked, placeholders, prefix = _protect_markdown_code_spans(raw_md)

    for _ in range(10):
        updated = _DANGEROUS_MD_PAIR_RE.sub("", masked)
        if updated == masked:
            break
        masked = updated
    masked = _DANGEROUS_MD_VOID_RE.sub("", masked)
    masked = _DANGEROUS_MD_SELFCLOSE_RE.sub("", masked)
    masked = _DANGEROUS_MD_UNCLOSED_RE.sub("", masked)
    masked = _DANGEROUS_MD_STRAY_CLOSE_RE.sub("", masked)

    def _clean_tag(match: re.Match[str]) -> str:
        tag_name = match.group(1)
        attrs_raw = match.group(2) or ""
        self_close = match.group(3) or ""
        if not attrs_raw:
            return match.group(0)
        kept_parts: list[str] = []
        last_end = 0
        for am in _HTML_ATTR_RE.finditer(attrs_raw):
            attr_name = am.group(1).lower()
            attr_val = next((g for g in (am.group(2), am.group(3), am.group(4)) if g is not None), "")
            if attr_name.startswith("on"):
                last_end = am.end()
                continue
            if attr_name in _URL_ATTR_NAMES and _is_dangerous_url(attr_val):
                last_end = am.end()
                continue
            kept_parts.append(attrs_raw[last_end : am.end()])
            last_end = am.end()
        tail = attrs_raw[last_end:]
        # Strip any bare valueless/malformed on* token in remaining tail
        tail = re.sub(r"(?i)\s+on[a-z0-9_.:-]+\b", "", tail)
        rebuilt_attrs = "".join(kept_parts) + tail
        return f"<{tag_name}{rebuilt_attrs}{self_close}>"

    masked = _HTML_TAG_RE.sub(_clean_tag, masked)

    def _clean_md_link(match: re.Match[str]) -> str:
        bang = match.group(1)
        label = match.group(2)
        target_raw = match.group(3).strip()
        if target_raw.startswith("<") and ">" in target_raw:
            target_url = target_raw[1 : target_raw.index(">")].strip()
        else:
            target_url = target_raw.split()[0] if target_raw else ""
        if _is_dangerous_url(target_url):
            return label if label or not bang else ""
        return match.group(0)

    masked = _MD_LINK_OR_IMG_RE.sub(_clean_md_link, masked)

    if placeholders:
        ph_re = re.compile(re.escape(prefix) + r"(\d+)@@")
        masked = ph_re.sub(lambda m: placeholders[int(m.group(1))], masked)

    masked = re.sub(r"\n{3,}", "\n\n", masked)
    return masked.strip()


def _infer_markdown_title(body_md: str) -> str:
    for ln in body_md.splitlines():
        s = ln.strip()
        if s.startswith("# "):
            cand = s[2:].strip()
            if cand:
                return cand
    return ""


def import_raw_content_to_vault(
    vault_path: Path | str,
    *,
    content: str,
    source_url: str = "",
    title: str = "",
    content_format: str = "auto",
    folder: str = "",
    overwrite: bool = False,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Import pasted HTML or Markdown content directly into a local vault with sanitization & deduplication."""
    vpath = Path(vault_path).expanduser().resolve()
    raw_content = str(content or "")
    if not raw_content.strip():
        raise ValueError("导入内容不能为空")

    fmt_arg = (content_format or "auto").strip().lower()
    if fmt_arg == "md":
        fmt_arg = "markdown"
    if fmt_arg not in {"auto", "html", "markdown"}:
        raise ValueError("内容格式仅支持 auto、html 或 markdown")

    raw_source_url = (source_url or "").strip()
    norm_url = normalize_url(raw_source_url) if raw_source_url else ""
    source_url_hash = compute_url_hash(norm_url) if norm_url else ""

    fmt = _detect_content_format(raw_content) if fmt_arg == "auto" else fmt_arg
    author = ""
    published_at = ""
    extracted_title = ""

    if fmt == "html":
        html_input = raw_content
        if "<body" not in html_input.lower():
            html_input = f"<html><body>{html_input}</body></html>"
        article = extract_article_markdown(html_input, norm_url)
        body_md = str(article.get("markdown") or "").strip()
        if not body_md:
            raise ValueError("未能从 HTML 内容中提取到有效正文")
        extracted_title = str(article.get("title") or "").strip()
        if extracted_title == "网页剪藏":
            extracted_title = ""
        author = str(article.get("author") or "").strip()
        published_at = str(article.get("published_at") or "").strip()
    else:
        body_md = _sanitize_markdown_content(raw_content)
        if not body_md:
            raise ValueError("净化后正文内容为空，无法导入")
        extracted_title = _infer_markdown_title(body_md)

    raw_title = (title or "").strip() or extracted_title or (urllib.parse.urlsplit(norm_url).netloc if norm_url else "")
    clean_title = re.sub(r"\s+", " ", unescape(raw_title)).strip()[:120].strip() or "网页剪藏"

    content_hash = hashlib.sha256(body_md.encode("utf-8")).hexdigest()

    cfg = VaultConfig.load(vpath)
    sub = _sanitize_subfolder(folder, cfg.layout)

    if cfg.storage_mode == "managed":
        base_root = cfg.wiki_root
        use_rebuild_only = True
    else:
        base_root = cfg.sources_root
        use_rebuild_only = False

    target_dir = (base_root / sub).resolve()
    try:
        target_dir.relative_to(base_root.resolve())
    except ValueError as exc:
        raise ValueError("目标子目录路径不合法") from exc
    target_dir.mkdir(parents=True, exist_ok=True)

    existing_content_hashes, existing_source_url_hashes = _scan_existing_raw_hashes(base_root)
    existing_by_content = existing_content_hashes.get(content_hash)

    if not overwrite and existing_by_content is not None:
        rel_existing = existing_by_content.relative_to(vpath).as_posix()
        return {
            "ok": True,
            "status": "skipped_duplicate",
            "imported_count": 0,
            "skipped_count": 1,
            "title": clean_title,
            "rel_path": rel_existing,
            "target_folder": sub,
            "content_format": fmt,
            "content_hash": content_hash,
            "source_url_hash": source_url_hash,
            "normalized_url": norm_url,
            "reason": "相同正文内容已入库（自动去重跳过）",
        }

    existing_overwrite_target = existing_by_content or (
        existing_source_url_hashes.get(source_url_hash) if source_url_hash else None
    )
    if overwrite and existing_overwrite_target is not None:
        out_path = existing_overwrite_target
    else:
        slug = _safe_slug(clean_title, content_hash[:8])
        out_path = target_dir / f"{slug}.md"
        suffix = 2
        while out_path.exists():
            out_path = target_dir / f"{slug}-{suffix}.md"
            suffix += 1

    def _q(val: str) -> str:
        return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")

    imported_at = time.strftime("%Y-%m-%d %H:%M:%S")
    fm_lines = [
        "---",
        f"content_hash: {content_hash}",
    ]
    if source_url_hash:
        fm_lines.append(f"source_url_hash: {source_url_hash}")
    fm_lines.append(f'title: "{_q(clean_title)}"')
    if norm_url:
        fm_lines.append(f'source_url: "{_q(norm_url)}"')
    fm_lines.extend([
        "source_type: web_paste",
        f"content_format: {fmt}",
        f'imported_at: "{imported_at}"',
    ])
    if author:
        fm_lines.append(f'author: "{_q(author)}"')
    if published_at:
        fm_lines.append(f'published_at: "{_q(published_at)}"')
    fm_lines.append("---")

    meta_parts: list[str] = []
    if norm_url:
        meta_parts.append(f"原文链接：{norm_url}")
    if author:
        meta_parts.append(f"作者：{author}")
    if published_at:
        meta_parts.append(f"发布时间：{published_at}")

    header_block = f"\n\n# {clean_title}"
    if meta_parts:
        header_block += "\n\n> " + " · ".join(meta_parts)
    full_doc = "\n".join(fm_lines) + header_block + f"\n\n{body_md}\n"
    out_path.write_text(full_doc, encoding="utf-8")

    if use_rebuild_only:
        rebuild_index(vpath)
    else:
        sync_vault(vpath, config_dir=config_dir)

    rel_path = out_path.relative_to(vpath).as_posix()
    return {
        "ok": True,
        "status": "imported",
        "imported_count": 1,
        "skipped_count": 0,
        "title": clean_title,
        "rel_path": rel_path,
        "target_folder": sub,
        "content_format": fmt,
        "content_hash": content_hash,
        "source_url_hash": source_url_hash,
        "normalized_url": norm_url,
        "chars": len(body_md),
    }
