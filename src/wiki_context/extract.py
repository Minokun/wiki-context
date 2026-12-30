"""Zero-dependency native document extractor v2.

Supported formats (zero third-party Python packages):
- OOXML Office v2:
  - `.docx`: recursive `w:sdt` content controls, `w:txbxContent` diagram textboxes
    (deduping `mc:AlternateContent`), `gridSpan`/`vMerge` table spans, headers/footers,
    footnotes/endnotes, comments, and embedded media manifest (`word/media/*`).
  - `.pptx`: ordered slides, recursive `p:grpSp` group shapes, `ppt/diagrams/data*.xml`
    SmartArt diagrams, `ppt/notesSlides/` speaker notes, `ppt/charts/` titles/series,
    and embedded slide media (`ppt/media/*`).
  - `.xlsx`: `<mergeCells>` category/header propagation, single-cell banner promotion
    above true column headers, side-by-side sub-table splitting across empty column
    gutters, `xl/drawings/drawing*.xml` flowchart shape text, and embedded media.
- `.pdf`: `pdftotext -layout` with multi-column table reconstruction + sparse `visual_pages`.
- Rich & Web stdlib formats: `.html`/`.htm` (`html.parser`), `.eml` (`email`),
  `.ipynb` (`json`), `.srt`/`.vtt`/`.lrc` (timestamped blocks), `.rtf` + legacy
  `.doc`/`.xls`/`.ppt` (auto-detecting macOS `/usr/bin/textutil` or `soffice --headless`).
- Mind maps & diagrams (zero-dependency): `.xmind` (ZEN JSON & legacy XML), `.mm` (FreeMind/Freeplane),
  `.opml`, `.mmap` (MindManager), `.emmx` (EdrawMind), `.vsdx` (Visio), `.drawio` (diagrams.net).
- CAD drawings: `.dxf` (pure Python ASCII DXF with GBK/MIF/%%c decoding), `.dwg` (auto-converts via
  `WCTX_DWG_CONVERTER_CMD`, LibreDWG `dwg2dxf`, or `ODAFileConverter` into the DXF extractor).
- Delimited & Plain text: `.csv`, `.tsv`, `.md`, `.markdown`, `.txt`, `.rst` with
  automatic UTF-8 / UTF-8-BOM / GB18030 / UTF-16 encoding detection.
"""

from __future__ import annotations

import csv
import datetime as dt
import email
import email.policy
import html.parser
import io
import json
import posixpath
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

from .axure_rp import extract_axure_rp
from .cad_dwg import extract_dwg, extract_dxf
from .mindmap_diagram import (
    extract_drawio,
    extract_edrawmind,
    extract_freemind,
    extract_mindmanager,
    extract_opml,
    extract_vsdx,
    extract_xmind,
)
from .ooxml_patch import resolve_opc_target
from .state_lock import resolve_external_tool

MAX_ARCHIVE_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB zip-bomb guard
MIN_EMBEDDED_IMAGE_BYTES = 4096             # Skip <4 KiB bullet icons & 1x1 spacers
MAX_EMBEDDED_ASSETS_PER_DOC = 300           # Metadata registration cap (extra assets served on-demand from archive)
MAX_PREEXTRACT_ASSETS_PER_DOC = 48          # Disk pre-extraction cap under mirrors/.assets/
DEFAULT_MAX_PDF_SCAN_PAGES = 200            # Provisional default cap for empty-stdout pure-scan PDFs
HARD_MAX_PDF_SCAN_PAGES = 500               # Provisional hard ceiling for scan page counts
SUPPORTED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


@dataclass
class ExtractedDocument:
    method: str
    markdown: str
    pages: list[dict]
    page_count: int
    warnings: list[str] = field(default_factory=list)
    visual_pages: list[int] = field(default_factory=list)
    embedded_media: list[dict] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    text_char_count: int = 0
    usable: bool = False

    def as_sidecar(self) -> dict:
        out = {
            "method": self.method,
            "pages": self.pages,
            "page_count": self.page_count,
            "warnings": list(self.warnings),
            "visual_pages": list(self.visual_pages),
            "metadata": dict(self.metadata),
            "text_char_count": self.text_char_count,
            "usable": self.usable,
        }
        if self.embedded_media:
            out["assets"] = list(self.embedded_media)
        return out


NATIVE_SUPPORTED_EXTS = frozenset({
    ".docx", ".pptx", ".xlsx", ".pdf",
    ".md", ".markdown", ".txt", ".rst", ".csv", ".tsv",
    ".html", ".htm", ".eml", ".ipynb", ".srt", ".vtt", ".lrc", ".svg",
    ".rtf", ".doc", ".xls", ".ppt", ".rp",
    ".xmind", ".mm", ".opml", ".mmap", ".emmx", ".vsdx", ".drawio",
    ".dxf", ".dwg",
})


def supports_native(path: Path | str) -> bool:
    return Path(path).suffix.lower() in NATIVE_SUPPORTED_EXTS


def extract_document(path: Path | str, *, max_pdf_scan_pages: int = DEFAULT_MAX_PDF_SCAN_PAGES) -> ExtractedDocument:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".docx":
        return _extract_docx(p)
    if ext == ".pptx":
        return _extract_pptx(p)
    if ext == ".xlsx":
        return _extract_xlsx(p)
    if ext == ".pdf":
        return _extract_pdf(p, max_scan_pages=max_pdf_scan_pages)
    if ext == ".rp":
        return extract_axure_rp(p)
    if ext == ".xmind":
        return extract_xmind(p)
    if ext == ".mm":
        return extract_freemind(p)
    if ext == ".opml":
        return extract_opml(p)
    if ext == ".mmap":
        return extract_mindmanager(p)
    if ext == ".emmx":
        return extract_edrawmind(p)
    if ext == ".vsdx":
        return extract_vsdx(p)
    if ext == ".drawio":
        return extract_drawio(p)
    if ext == ".dxf":
        return extract_dxf(p)
    if ext == ".dwg":
        return extract_dwg(p)
    if ext in {".csv", ".tsv"}:
        return _extract_delimited(p, delimiter="\t" if ext == ".tsv" else ",")
    if ext in {".html", ".htm"}:
        return _extract_html_file(p)
    if ext == ".svg":
        return _extract_svg(p)
    if ext == ".eml":
        return _extract_eml(p)
    if ext == ".ipynb":
        return _extract_ipynb(p)
    if ext in {".srt", ".vtt", ".lrc"}:
        return _extract_transcript(p)
    if ext in {".rtf", ".doc", ".xls", ".ppt"}:
        return _extract_legacy_or_rtf(p)
    if ext in {".md", ".markdown", ".txt", ".rst"}:
        return _extract_plain_text(p)
    return ExtractedDocument(
        method="unsupported",
        markdown="",
        pages=[],
        page_count=0,
        warnings=[f"Unsupported format: {ext}"],
        usable=False,
    )


def _read_text_smart(path: Path) -> str:
    raw_bytes = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _clean_text(val: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", val or "").replace("\r\n", "\n").replace("\r", "\n")


def _effective_chars(text: str) -> int:
    return len(re.sub(r"\s+", "", text or ""))


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _read_zip_member(zf: zipfile.ZipFile, name: str) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
        raise ValueError(f"Archive member {name} exceeds {MAX_ARCHIVE_MEMBER_BYTES} bytes")
    return zf.read(name)


def _natural_media_sort_key(filename: str) -> list[int | str]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", filename)]


def _stable_media_asset_id(member: str, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(member).name) or "asset.bin"
    if base not in used:
        used.add(base)
        return base
    stem = Path(base).stem or "asset"
    suf = Path(base).suffix
    idx = 2
    while f"{stem}-{idx}{suf}" in used:
        idx += 1
    cand = f"{stem}-{idx}{suf}"
    used.add(cand)
    return cand


def _collect_zip_media_map(
    zf: zipfile.ZipFile,
    prefix: str,
    *,
    min_bytes: int = MIN_EMBEDDED_IMAGE_BYTES,
) -> dict[str, zipfile.ZipInfo]:
    out: dict[str, zipfile.ZipInfo] = {}
    for info in zf.infolist():
        if not info.filename.startswith(prefix) or info.is_dir():
            continue
        ext = Path(info.filename).suffix.lower()
        if ext not in SUPPORTED_MEDIA_EXTS:
            continue
        if info.file_size < min_bytes or info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
            continue
        out[info.filename] = info
    return out


def _collect_zip_media(zf: zipfile.ZipFile, prefix: str, *, min_bytes: int = MIN_EMBEDDED_IMAGE_BYTES) -> list[dict]:
    candidates = list(_collect_zip_media_map(zf, prefix, min_bytes=min_bytes).values())
    candidates.sort(key=lambda info: _natural_media_sort_key(info.filename))
    items: list[dict] = []
    used_ids: set[str] = set()
    for info in candidates[:MAX_EMBEDDED_ASSETS_PER_DOC]:
        ext = Path(info.filename).suffix.lower()
        items.append({
            "asset_id": _stable_media_asset_id(info.filename, used_ids),
            "archive_member": info.filename,
            "name": Path(info.filename).name,
            "bytes": info.file_size,
            "mime": _mime_for_ext(ext),
        })
    return items


def _mime_for_ext(ext: str) -> str:
    low = ext.lower()
    if low in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if low == ".webp":
        return "image/webp"
    if low == ".gif":
        return "image/gif"
    return "image/png"


def extract_archive_assets(source_path: Path, asset_dir: Path, assets_meta: Sequence[dict]) -> list[dict]:
    """Extract up to ``MAX_PREEXTRACT_ASSETS_PER_DOC`` OOXML images to ``asset_dir`` and retain full metadata."""
    if not assets_meta or not source_path.is_file():
        return []
    saved: list[dict] = []
    try:
        with zipfile.ZipFile(source_path, "r") as zf:
            names = set(zf.namelist())
            asset_dir.mkdir(parents=True, exist_ok=True)
            preextracted = 0
            for idx, item in enumerate(assets_meta, 1):
                member = str(item.get("archive_member") or "")
                if not member or member not in names:
                    continue
                raw_aid = str(item.get("asset_id") or "").strip()
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(member).name)
                out_name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_aid) if raw_aid else f"fig-{idx:02d}-{safe_name}"
                entry = dict(item)
                entry["asset_id"] = out_name
                if preextracted < MAX_PREEXTRACT_ASSETS_PER_DOC:
                    data = _read_zip_member(zf, member)
                    out_file = asset_dir / out_name
                    out_file.write_bytes(data)
                    entry["bytes"] = len(data)
                    entry["extracted"] = True
                    preextracted += 1
                else:
                    entry["extracted"] = False
                saved.append(entry)
    except (OSError, zipfile.BadZipFile, ValueError):
        return saved
    return saved


def _escape_cell(text: str) -> str:
    return re.sub(r"\s*\n\s*", " ", _clean_text(text)).replace("|", "\\|").strip()


def _markdown_table(rows: Sequence[Sequence[str]]) -> str:
    if not rows:
        return ""
    width = max((len(r) for r in rows), default=0)
    if width == 0:
        return ""
    norm = [[_escape_cell(r[i]) if i < len(r) else "" for i in range(width)] for r in rows]
    norm = [r for r in norm if any(c for c in r)]
    if not norm:
        return ""
    header = "| " + " | ".join(norm[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm[1:]]
    return "\n".join([header, sep, *body])


def _find_all_local(elem: ET.Element, local: str) -> Iterator[ET.Element]:
    for node in elem.iter():
        if _local_name(node.tag) == local:
            yield node


# -- Plain text & CSV/TSV --------------------------------------------------- #


def _strip_inner_duplicate_frontmatter(raw: str) -> str:
    """Keep clipped Markdown clean while preserving body headings."""
    if not raw.startswith("---\n"):
        return raw
    end = raw.find("\n---\n", 4)
    if end == -1:
        return raw
    fm = raw[4:end]
    body = raw[end + 5:].lstrip("\n")
    meta_lines = []
    for ln in fm.splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            k_s = k.strip().lower()
            v_s = v.strip().strip('"').strip("'")
            if k_s in {"title", "source", "author", "published"} and v_s:
                meta_lines.append(f"- **{k.strip()}**: {v_s}")
    if meta_lines:
        return "\n".join(meta_lines) + "\n\n" + body
    return body


def _extract_plain_text(path: Path) -> ExtractedDocument:
    raw = _clean_text(_read_text_smart(path))
    if path.suffix.lower() in {".md", ".markdown"}:
        raw = _strip_inner_duplicate_frontmatter(raw)
    chars = _effective_chars(raw)
    return ExtractedDocument(
        method="plain-text-copy",
        markdown=raw.strip() + "\n" if raw.strip() else "",
        pages=[{"page_num": 0, "page_label": "Document", "blocks": [{"type": "Text", "content": raw, "format": "text"}]}] if raw.strip() else [],
        page_count=1 if raw.strip() else 0,
        text_char_count=chars,
        usable=chars > 0,
    )


def _extract_delimited(path: Path, *, delimiter: str = ",") -> ExtractedDocument:
    raw = _clean_text(_read_text_smart(path))
    reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    md = _markdown_table(rows)
    chars = _effective_chars(md)
    return ExtractedDocument(
        method="native-csv",
        markdown=(f"# {path.stem}\n\n{md}\n" if md else ""),
        pages=[{"page_num": 0, "page_label": path.stem, "blocks": [{"type": "Table", "content": md, "format": "markdown"}]}] if md else [],
        page_count=1 if md else 0,
        text_char_count=chars,
        usable=chars > 0,
    )


# -- HTML / EML / IPYNB / SRT-VTT / Legacy Office --------------------------- #


class _StdlibHTMLToMarkdown(html.parser.HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript", "svg", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.title = ""
        self._in_title = False
        self.out: list[str] = []
        self._in_table = False
        self._table_rows: list[list[str]] = []
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
            return
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            lvl = int(t[1])
            self.out.append(f"\n\n{'#' * lvl} ")
        elif t in {"p", "div", "section", "article", "blockquote", "pre"}:
            self.out.append("\n\n")
        elif t == "br":
            self.out.append("\n")
        elif t == "li":
            self.out.append("\n- ")
        elif t == "table":
            self._in_table = True
            self._table_rows = []
        elif t == "tr" and self._in_table:
            self._cur_row = []
        elif t in {"td", "th"} and self._in_table and self._cur_row is not None:
            self._cur_cell = []
        elif t == "img":
            alt = dict(attrs).get("alt") or ""
            if alt.strip():
                self.out.append(f" [Image: {alt.strip()}] ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            return
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if t in {"td", "th"} and self._in_table and self._cur_row is not None and self._cur_cell is not None:
            self._cur_row.append("".join(self._cur_cell).strip())
            self._cur_cell = None
        elif t == "tr" and self._in_table and self._cur_row is not None:
            if any(self._cur_row):
                self._table_rows.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table:
            tmd = _markdown_table(self._table_rows)
            if tmd:
                self.out.append(f"\n\n{tmd}\n\n")
            self._in_table = False
            self._table_rows = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip_depth:
            return
        if self._cur_cell is not None:
            self._cur_cell.append(data)
        else:
            self.out.append(data)

    def get_markdown(self) -> str:
        raw = "".join(self.out)
        raw = re.sub(r"[ \t]+\n", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw).strip()
        if self.title.strip() and not raw.startswith("# "):
            raw = f"# {self.title.strip()}\n\n{raw}".strip()
        return raw


def _html_to_md(html_str: str) -> str:
    parser = _StdlibHTMLToMarkdown()
    parser.feed(_clean_text(html_str))
    parser.close()
    return parser.get_markdown()


def _extract_html_file(path: Path) -> ExtractedDocument:
    md = _html_to_md(_read_text_smart(path))
    chars = _effective_chars(md)
    return ExtractedDocument(
        method="native-html",
        markdown=(md + "\n") if md else "",
        pages=[{"page_num": 0, "page_label": path.stem, "blocks": [{"type": "Text", "content": md, "format": "markdown"}]}] if md else [],
        page_count=1 if md else 0,
        text_char_count=chars,
        usable=chars > 0,
    )


def _extract_svg(path: Path) -> ExtractedDocument:
    """Extract human-readable flowchart/architecture labels from SVG XML (`<title>`, `<desc>`, `<text>`, `foreignObject`)."""
    try:
        root = ET.fromstring(_read_text_smart(path))
    except ET.ParseError as exc:
        return ExtractedDocument("native-svg", "", [], 0, [f"SVG XML parse error: {exc}"], usable=False)

    labels: list[str] = []
    seen: set[str] = set()
    for el in root.iter():
        ln = _local_name(el.tag).lower()
        if ln in {"title", "desc", "text", "div", "span", "p"}:
            txt = _clean_text("".join(el.itertext())).strip()
            txt = re.sub(r"\s+", " ", txt)
            if txt and len(txt) >= 2 and txt not in seen:
                seen.add(txt)
                labels.append(txt)

    if not labels:
        return ExtractedDocument("native-svg", "", [], 0, ["SVG contains no text labels (decorative icon)"], usable=False)

    md = f"# {path.stem}\n\n" + "\n".join(f"- {lbl}" for lbl in labels) + "\n"
    chars = _effective_chars("\n".join(labels))
    return ExtractedDocument(
        method="native-svg",
        markdown=md,
        pages=[{"page_num": 0, "page_label": path.stem, "blocks": [{"type": "Text", "content": md, "format": "markdown"}]}],
        page_count=1,
        text_char_count=chars,
        usable=chars >= 6,
    )


def _extract_eml(path: Path) -> ExtractedDocument:
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    subj = str(msg.get("subject") or path.stem).strip()
    sender = str(msg.get("from") or "").strip()
    recip = str(msg.get("to") or "").strip()
    date_s = str(msg.get("date") or "").strip()

    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            cdisp = part.get_content_disposition()
            fname = part.get_filename()
            if cdisp == "attachment" or fname:
                if fname:
                    attachments.append(fname)
                continue
            ctype = part.get_content_type()
            try:
                content = part.get_content()
            except Exception:
                continue
            if isinstance(content, str):
                if ctype == "text/plain":
                    plain_parts.append(_clean_text(content))
                elif ctype == "text/html":
                    html_parts.append(content)
    else:
        try:
            content = msg.get_content()
        except Exception:
            content = ""
        if isinstance(content, str):
            if msg.get_content_type() == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(_clean_text(content))

    body = "\n\n".join(p.strip() for p in plain_parts if p.strip())
    if not body and html_parts:
        body = "\n\n".join(_html_to_md(h) for h in html_parts if h.strip())

    hdr_lines = [f"# {subj}"]
    if sender:
        hdr_lines.append(f"- **From**: {sender}")
    if recip:
        hdr_lines.append(f"- **To**: {recip}")
    if date_s:
        hdr_lines.append(f"- **Date**: {date_s}")
    if attachments:
        hdr_lines.append(f"- **Attachments**: {', '.join(attachments)}")
    md = "\n".join(hdr_lines) + ("\n\n" + body if body else "") + "\n"
    chars = _effective_chars(md)
    return ExtractedDocument(
        method="native-eml",
        markdown=md,
        pages=[{"page_num": 0, "page_label": subj, "blocks": [{"type": "Text", "content": md, "format": "markdown"}]}],
        page_count=1,
        text_char_count=chars,
        usable=chars > 0,
    )


def _extract_ipynb(path: Path) -> ExtractedDocument:
    try:
        nb = json.loads(_read_text_smart(path))
    except ValueError as exc:
        return ExtractedDocument("native-ipynb", "", [], 0, [f"Invalid notebook JSON: {exc}"], usable=False)

    parts: list[str] = [f"# {path.stem}"]
    for idx, cell in enumerate(nb.get("cells") or (), 1):
        if not isinstance(cell, dict):
            continue
        ctype = cell.get("cell_type")
        src = cell.get("source") or ""
        if isinstance(src, list):
            src = "".join(str(x) for x in src)
        src = _clean_text(str(src)).strip()
        if not src:
            continue
        if ctype == "markdown":
            parts.append(src)
        elif ctype == "code":
            parts.append(f"```python\n{src}\n```")
            out_texts: list[str] = []
            for out_item in (cell.get("outputs") or ())[:4]:
                if not isinstance(out_item, dict):
                    continue
                txt_d = out_item.get("text") or (out_item.get("data") or {}).get("text/plain")
                if isinstance(txt_d, list):
                    txt_d = "".join(str(x) for x in txt_d)
                if isinstance(txt_d, str) and txt_d.strip():
                    out_texts.append(_clean_text(txt_d).strip()[:1200])
            if out_texts:
                parts.append("Output:\n```text\n" + "\n".join(out_texts) + "\n```")

    md = "\n\n".join(parts).strip() + "\n"
    chars = _effective_chars(md)
    return ExtractedDocument(
        method="native-ipynb",
        markdown=md if chars else "",
        pages=[{"page_num": 0, "page_label": path.stem, "blocks": [{"type": "Text", "content": md, "format": "markdown"}]}] if chars else [],
        page_count=1 if chars else 0,
        text_char_count=chars,
        usable=chars > 0,
    )


_CUE_TIME_RE = re.compile(
    r"((?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?)\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}(?:[.,]\d{1,3})?)"
)
_LRC_TIME_RE = re.compile(r"^\[(\d{1,2}:\d{2}(?:\.\d{1,3})?)\](.*)$")


def _extract_transcript(path: Path) -> ExtractedDocument:
    raw = _clean_text(_read_text_smart(path))
    lines = raw.splitlines()
    segments: list[tuple[str, str, list[str]]] = []

    if path.suffix.lower() == ".lrc":
        for ln in lines:
            m = _LRC_TIME_RE.match(ln.strip())
            if m and m.group(2).strip():
                segments.append((m.group(1), m.group(1), [m.group(2).strip()]))
    else:
        cur_start, cur_end = "", ""
        cur_buf: list[str] = []
        for ln in lines:
            s = ln.strip()
            if not s or s.upper() == "WEBVTT" or s.isdigit():
                continue
            m = _CUE_TIME_RE.search(s)
            if m:
                if cur_buf:
                    segments.append((cur_start, cur_end, cur_buf))
                    cur_buf = []
                cur_start = m.group(1).split(".")[0].split(",")[0]
                cur_end = m.group(2).split(".")[0].split(",")[0]
            else:
                clean_s = re.sub(r"<[^>]+>", "", s).strip()
                if clean_s:
                    cur_buf.append(clean_s)
        if cur_buf:
            segments.append((cur_start, cur_end, cur_buf))

    if not segments:
        return _extract_plain_text(path)

    # Group adjacent cues into ~8-cue blocks for clean timestamped citations
    md_blocks = [f"# {path.stem}"]
    chunk_size = 8
    for i in range(0, len(segments), chunk_size):
        grp = segments[i: i + chunk_size]
        t0 = grp[0][0] or "00:00"
        t1 = grp[-1][1] or t0
        body_lines = [" ".join(c[2]) for c in grp]
        md_blocks.append(f"## [{t0} - {t1}]\n\n" + "\n".join(body_lines))

    md = "\n\n".join(md_blocks).strip() + "\n"
    chars = _effective_chars(md)
    return ExtractedDocument(
        method="native-transcript",
        markdown=md,
        pages=[{"page_num": 0, "page_label": path.stem, "blocks": [{"type": "Text", "content": md, "format": "markdown"}]}],
        page_count=1,
        text_char_count=chars,
        usable=chars > 0,
    )


def _strip_rtf_basic(raw: str) -> str:
    # Minimal stdlib RTF fallback when neither textutil nor soffice is installed
    out = re.sub(r"\\par[d]?\b", "\n", raw)
    out = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: bytes.fromhex(m.group(1)).decode("latin1", errors="ignore"), out)
    out = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) & 0xFFFF), out)
    out = re.sub(r"\{\\(?:fonttbl|colortbl|stylesheet|info|pict)[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "", out)
    out = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", out)
    return out.replace("{", "").replace("}", "").strip()


def _extract_legacy_or_rtf(path: Path) -> ExtractedDocument:
    ext = path.suffix.lower()
    # 1) macOS `/usr/bin/textutil` handles `.doc` and `.rtf` cleanly out of the box
    textutil = shutil.which("textutil")
    if textutil and ext in {".doc", ".rtf"}:
        try:
            proc = subprocess.run(
                [textutil, "-convert", "txt", "-stdout", str(path)],
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            if proc.returncode == 0 and _effective_chars(proc.stdout) >= 10:
                cleaned = _clean_text(proc.stdout).strip() + "\n"
                return ExtractedDocument(
                    method="os-textutil",
                    markdown=cleaned,
                    pages=[{"page_num": 0, "page_label": path.stem, "blocks": [{"type": "Text", "content": cleaned, "format": "text"}]}],
                    page_count=1,
                    text_char_count=_effective_chars(cleaned),
                    usable=True,
                )
        except (OSError, subprocess.TimeoutExpired):
            pass

    # 2) Headless LibreOffice (`soffice`) converts `.doc/.xls/.ppt/.rtf` to OOXML for full v2 extraction
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        target_fmt = {".doc": "docx", ".rtf": "docx", ".xls": "xlsx", ".ppt": "pptx"}.get(ext, "txt")
        with tempfile.TemporaryDirectory(prefix="wctx-soffice-") as td:
            try:
                proc = subprocess.run(
                    [soffice, "--headless", "--convert-to", target_fmt, "--outdir", td, str(path)],
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )
                converted = list(Path(td).glob(f"*.{target_fmt}"))
                if proc.returncode == 0 and converted:
                    sub_doc = extract_document(converted[0])
                    sub_doc.method = f"soffice-{target_fmt}"
                    return sub_doc
            except (OSError, subprocess.TimeoutExpired):
                pass

    # 3) Pure stdlib RTF fallback
    if ext == ".rtf":
        txt = _clean_text(_strip_rtf_basic(_read_text_smart(path)))
        chars = _effective_chars(txt)
        return ExtractedDocument(
            method="native-rtf",
            markdown=(txt + "\n") if chars else "",
            pages=[{"page_num": 0, "page_label": path.stem, "blocks": [{"type": "Text", "content": txt, "format": "text"}]}] if chars else [],
            page_count=1 if chars else 0,
            text_char_count=chars,
            usable=chars > 0,
        )

    return ExtractedDocument(
        method="ocr-required",
        markdown="",
        pages=[],
        page_count=0,
        warnings=[f"Legacy format {ext} requires LibreOffice (`soffice`), macOS `textutil`, or `WCTX_OCR_CMD`"],
        usable=False,
    )


# -- DOCX v2 ---------------------------------------------------------------- #


def _docx_run_texts_excluding_txbx(node: ET.Element) -> list[str]:
    """Collect paragraph `<w:t>` text while skipping nested `w:txbxContent`, `w:del`, and `mc:Fallback`."""
    pieces: list[str] = []

    def walk(el: ET.Element) -> None:
        ln = _local_name(el.tag)
        if ln in {"txbxContent", "del", "Fallback", "instrText"}:
            return
        if ln == "t" and el.text:
            pieces.append(el.text)
            return
        if ln == "tab":
            pieces.append("\t")
        elif ln == "br":
            pieces.append("\n")
        for ch in el:
            walk(ch)

    walk(node)
    return pieces


def _docx_extract_txbx_paragraphs(node: ET.Element) -> list[str]:
    """Extract unique textbox paragraphs inside a paragraph/drawing, skipping `mc:Fallback` duplicates."""
    results: list[str] = []
    seen: set[str] = set()

    def walk_for_txbx(el: ET.Element) -> None:
        ln = _local_name(el.tag)
        if ln == "Fallback":
            return
        if ln == "txbxContent":
            for p_el in (c for c in el.iter() if _local_name(c.tag) == "p"):
                txt = _clean_text("".join(_docx_run_texts_excluding_txbx(p_el))).strip()
                if txt and txt not in seen:
                    seen.add(txt)
                    results.append(txt)
            return
        for ch in el:
            walk_for_txbx(ch)

    walk_for_txbx(node)
    return results


def _docx_parse_table(tbl_el: ET.Element) -> str:
    """Parse `<w:tbl>` supporting horizontal `gridSpan` and vertical `vMerge` continuation."""
    raw_rows: list[list[tuple[str, bool]]] = []
    max_cols = 0

    for tr in (c for c in tbl_el if _local_name(c.tag) == "tr"):
        row_spec: list[tuple[str, bool]] = []
        for tc in (c for c in tr if _local_name(c.tag) == "tc"):
            span = 1
            is_vmerge_cont = False
            tc_pr = next((c for c in tc if _local_name(c.tag) == "tcPr"), None)
            if tc_pr is not None:
                gs = next((c for c in tc_pr if _local_name(c.tag) == "gridSpan"), None)
                if gs is not None:
                    val_s = next((v for k, v in gs.attrib.items() if _local_name(k) == "val"), "1")
                    if val_s.isdigit():
                        span = max(1, min(int(val_s), 32))
                vm = next((c for c in tc_pr if _local_name(c.tag) == "vMerge"), None)
                if vm is not None:
                    vm_val = next((v for k, v in vm.attrib.items() if _local_name(k) == "val"), "continue")
                    if vm_val.lower() != "restart":
                        is_vmerge_cont = True

            paras: list[str] = []
            for p in (c for c in tc.iter() if _local_name(c.tag) == "p"):
                pt = _clean_text("".join(_docx_run_texts_excluding_txbx(p))).strip()
                if pt:
                    paras.append(pt)
            cell_txt = " ".join(paras).strip()
            for s_i in range(span):
                row_spec.append((cell_txt if s_i == 0 else "", is_vmerge_cont and s_i == 0))
        if row_spec:
            max_cols = max(max_cols, len(row_spec))
            raw_rows.append(row_spec)

    if not raw_rows or max_cols == 0:
        return ""

    carry = [""] * max_cols
    resolved_rows: list[list[str]] = []
    for rspec in raw_rows:
        row_vals: list[str] = []
        for c_i in range(max_cols):
            if c_i < len(rspec):
                txt, is_cont = rspec[c_i]
                if is_cont and not txt:
                    val = carry[c_i]
                else:
                    val = txt
                    carry[c_i] = txt
                row_vals.append(val)
            else:
                row_vals.append("")
        if any(row_vals):
            resolved_rows.append(row_vals)
    return _markdown_table(resolved_rows)


def _extract_docx(path: Path) -> ExtractedDocument:
    warnings: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            if "word/document.xml" not in names:
                return ExtractedDocument("native-docx", "", [], 0, ["Missing word/document.xml"], usable=False)

            style_levels: dict[str, int] = {}
            if "word/styles.xml" in names:
                sroot = ET.fromstring(_read_zip_member(zf, "word/styles.xml"))
                for st in _find_all_local(sroot, "style"):
                    sid = next((v for k, v in st.attrib.items() if _local_name(k) == "styleId"), "")
                    name_el = next(_find_all_local(st, "name"), None)
                    sname = next((v for k, v in (name_el.attrib.items() if name_el is not None else ()) if _local_name(k) == "val"), "")
                    m = re.match(r"heading\s*([1-6])", sname, re.I) or re.match(r"标题\s*([1-6])", sname)
                    if sid and m:
                        style_levels[sid] = int(m.group(1))

            md_parts: list[str] = []
            blocks: list[dict] = []
            has_images = False

            # Optional headers (deduped, concise metadata banners)
            seen_hf: set[str] = set()
            for hf_name in sorted(n for n in names if re.match(r"^word/header\d*\.xml$", n)):
                hroot = ET.fromstring(_read_zip_member(zf, hf_name))
                h_lines = []
                for p in (c for c in hroot.iter() if _local_name(c.tag) == "p"):
                    pt = _clean_text("".join(_docx_run_texts_excluding_txbx(p))).strip()
                    if pt and pt not in seen_hf:
                        seen_hf.add(pt)
                        h_lines.append(pt)
                if h_lines:
                    hdr_str = " | ".join(h_lines)
                    md_parts.append(f"> Header: {hdr_str}")
                    blocks.append({"type": "Text", "content": hdr_str, "format": "text"})

            root = ET.fromstring(_read_zip_member(zf, "word/document.xml"))
            body = next((c for c in root if _local_name(c.tag) == "body"), root)

            rid_to_member: dict[str, str] = {}
            if "word/_rels/document.xml.rels" in names:
                rels_root = ET.fromstring(_read_zip_member(zf, "word/_rels/document.xml.rels"))
                for rel_el in _find_all_local(rels_root, "Relationship"):
                    if str(rel_el.attrib.get("TargetMode") or "").strip().lower() == "external":
                        continue
                    rid = str(rel_el.attrib.get("Id") or "").strip()
                    tgt = resolve_opc_target("word", rel_el.attrib.get("Target", ""))
                    if rid and tgt:
                        rid_to_member[rid] = tgt

            valid_media_info = _collect_zip_media_map(zf, "word/media/")
            media_items: list[dict] = []
            member_to_asset_id: dict[str, str] = {}
            used_asset_ids: set[str] = set()

            def _register_docx_member(member: str) -> str | None:
                if member in member_to_asset_id:
                    return member_to_asset_id[member]
                info = valid_media_info.get(member)
                if info is None or len(media_items) >= MAX_EMBEDDED_ASSETS_PER_DOC:
                    return None
                aid = _stable_media_asset_id(member, used_asset_ids)
                member_to_asset_id[member] = aid
                media_items.append({
                    "asset_id": aid,
                    "archive_member": member,
                    "name": Path(member).name,
                    "bytes": info.file_size,
                    "mime": _mime_for_ext(Path(member).suffix.lower()),
                })
                return aid

            def _extract_el_image_ids(el: ET.Element) -> list[str]:
                found: list[str] = []
                for node in el.iter():
                    ntag = _local_name(node.tag)
                    rid = ""
                    if ntag == "blip":
                        rid = next((v for k, v in node.attrib.items() if _local_name(k) in {"embed", "link"}), "")
                    elif ntag == "imagedata":
                        rid = next((v for k, v in node.attrib.items() if _local_name(k) == "id"), "")
                    if not rid:
                        continue
                    member = rid_to_member.get(rid, "")
                    if not member:
                        continue
                    aid = _register_docx_member(member)
                    if aid and aid not in found:
                        found.append(aid)
                return found

            def walk_blocks(container: ET.Element) -> None:
                nonlocal has_images
                for child in container:
                    lname = _local_name(child.tag)
                    if lname == "Fallback":
                        continue
                    if lname in {"sdt", "sdtContent", "customXml", "AlternateContent", "Choice"}:
                        walk_blocks(child)
                        continue
                    if lname == "p":
                        lvl = 0
                        ppr = next((c for c in child if _local_name(c.tag) == "pPr"), None)
                        if ppr is not None:
                            pstyle = next((c for c in ppr if _local_name(c.tag) == "pStyle"), None)
                            if pstyle is not None:
                                sval = next((v for k, v in pstyle.attrib.items() if _local_name(k) == "val"), "")
                                lvl = style_levels.get(sval, 0)
                                if not lvl and re.match(r"^[1-6]$", sval):
                                    lvl = int(sval)
                        if any(_local_name(n.tag) in {"blip", "imagedata"} for n in child.iter()):
                            has_images = True

                        line = _clean_text("".join(_docx_run_texts_excluding_txbx(child))).strip()
                        if line:
                            if 1 <= lvl <= 6:
                                md_parts.append(f"{'#' * lvl} {line}")
                                blocks.append({"type": "Title", "content": line, "format": "text"})
                            else:
                                md_parts.append(line)
                                blocks.append({"type": "Text", "content": line, "format": "text"})

                        for txbx_line in _docx_extract_txbx_paragraphs(child):
                            md_parts.append(f"- [Diagram/Textbox] {txbx_line}")
                            blocks.append({"type": "Text", "content": txbx_line, "format": "text"})

                        p_imgs = _extract_el_image_ids(child)
                        if p_imgs:
                            has_images = True
                            anchor_line = f"[附图: {', '.join(p_imgs)}]"
                            md_parts.append(anchor_line)
                            blocks.append({"type": "Text", "content": anchor_line, "format": "text"})
                    elif lname == "tbl":
                        tbl_md = _docx_parse_table(child)
                        if tbl_md:
                            md_parts.append(tbl_md)
                            blocks.append({"type": "Table", "content": tbl_md, "format": "markdown"})
                        t_imgs = _extract_el_image_ids(child)
                        if t_imgs:
                            has_images = True
                            anchor_line = f"[附图: {', '.join(t_imgs)}]"
                            md_parts.append(anchor_line)
                            blocks.append({"type": "Text", "content": anchor_line, "format": "text"})

            walk_blocks(body)

            # Footnotes, endnotes & comments
            extra_notes: list[str] = []
            for fn_member in ("word/footnotes.xml", "word/endnotes.xml", "word/comments.xml"):
                if fn_member not in names:
                    continue
                froot = ET.fromstring(_read_zip_member(zf, fn_member))
                for item in froot:
                    fid = next((v for k, v in item.attrib.items() if _local_name(k) == "id"), "")
                    if fid in {"-1", "0"}:
                        continue
                    f_paras = []
                    for p in (c for c in item.iter() if _local_name(c.tag) == "p"):
                        pt = _clean_text("".join(_docx_run_texts_excluding_txbx(p))).strip()
                        if pt:
                            f_paras.append(pt)
                    if f_paras:
                        extra_notes.append(" ".join(f_paras))
            if extra_notes:
                notes_md = "## Footnotes & Annotations\n\n" + "\n".join(f"- {n}" for n in extra_notes)
                md_parts.append(notes_md)
                blocks.append({"type": "Text", "content": notes_md, "format": "markdown"})

            for extra_info in sorted(valid_media_info.values(), key=lambda info: _natural_media_sort_key(info.filename)):
                if len(media_items) >= MAX_EMBEDDED_ASSETS_PER_DOC:
                    break
                _register_docx_member(extra_info.filename)
            if media_items:
                has_images = True

            markdown = "\n\n".join(md_parts).strip()
            if markdown:
                markdown += "\n"
            chars = _effective_chars(markdown)
            visual_pages = [1] if has_images else []
            if has_images:
                warnings.append(f"DOCX contains embedded images/diagrams ({len(media_items)} extractable asset(s))")
            return ExtractedDocument(
                method="native-docx",
                markdown=markdown,
                pages=[{"page_num": 0, "page_label": "Document", "blocks": blocks}] if blocks else [],
                page_count=1 if blocks else 0,
                warnings=warnings,
                visual_pages=visual_pages,
                embedded_media=media_items,
                text_char_count=chars,
                usable=chars > 0 or bool(media_items),
            )
    except (OSError, zipfile.BadZipFile, ET.ParseError, ValueError) as exc:
        return ExtractedDocument("native-docx", "", [], 0, [f"DOCX parse error: {exc}"], usable=False)


# -- PPTX v2 ---------------------------------------------------------------- #


def _extract_pptx_xml_paragraphs(root_el: ET.Element) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in _find_all_local(root_el, "p"):
        pt = _clean_text("".join(t.text for t in _find_all_local(p, "t") if t.text)).strip()
        if pt and pt not in seen:
            seen.add(pt)
            out.append(pt)
    return out


def _extract_pptx(path: Path) -> ExtractedDocument:
    warnings: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            slide_files = sorted(
                (n for n in names if re.match(r"^ppt/slides/slide\d+\.xml$", n)),
                key=lambda s: int(re.search(r"(\d+)", s).group(1)),  # type: ignore[union-attr]
            )
            if "ppt/presentation.xml" in names and "ppt/_rels/presentation.xml.rels" in names:
                rels_root = ET.fromstring(_read_zip_member(zf, "ppt/_rels/presentation.xml.rels"))
                rid_map = {
                    r.attrib.get("Id", ""): resolve_opc_target("ppt", r.attrib.get("Target", ""))
                    for r in _find_all_local(rels_root, "Relationship")
                }
                pres_root = ET.fromstring(_read_zip_member(zf, "ppt/presentation.xml"))
                ordered = []
                for sid in _find_all_local(pres_root, "sldId"):
                    rid = next((v for k, v in sid.attrib.items() if _local_name(k) == "id"), "")
                    tgt = rid_map.get(rid, "")
                    if tgt in names:
                        ordered.append(tgt)
                if ordered:
                    slide_files = ordered

            pages: list[dict] = []
            md_sections: list[str] = []
            visual_pages: list[int] = []
            used_diagrams: set[str] = set()
            used_notes: set[str] = set()
            valid_ppt_media = _collect_zip_media_map(zf, "ppt/media/")
            ppt_media_items: list[dict] = []
            ppt_member_to_aid: dict[str, str] = {}
            ppt_used_aids: set[str] = set()

            def _register_pptx_member(member: str) -> str | None:
                if member in ppt_member_to_aid:
                    return ppt_member_to_aid[member]
                info = valid_ppt_media.get(member)
                if info is None or len(ppt_media_items) >= MAX_EMBEDDED_ASSETS_PER_DOC:
                    return None
                aid = _stable_media_asset_id(member, ppt_used_aids)
                ppt_member_to_aid[member] = aid
                ppt_media_items.append({
                    "asset_id": aid,
                    "archive_member": member,
                    "name": Path(member).name,
                    "bytes": info.file_size,
                    "mime": _mime_for_ext(Path(member).suffix.lower()),
                })
                return aid

            for idx, sfile in enumerate(slide_files):
                sroot = ET.fromstring(_read_zip_member(zf, sfile))
                blocks: list[dict] = []
                slide_lines: list[str] = []
                title_text = ""
                has_pic = any(_local_name(n.tag) in {"pic", "blip"} for n in sroot.iter())
                if has_pic:
                    visual_pages.append(idx + 1)

                def walk_shapes(container: ET.Element) -> None:
                    nonlocal title_text
                    for sp in container:
                        ln = _local_name(sp.tag)
                        if ln in {"cSld", "spTree", "grpSp"}:
                            walk_shapes(sp)
                        elif ln == "graphicFrame":
                            for tbl in _find_all_local(sp, "tbl"):
                                rows = []
                                for tr in (c for c in tbl if _local_name(c.tag) == "tr"):
                                    cells = [
                                        _clean_text("".join(t.text for t in _find_all_local(tc, "t") if t.text)).strip()
                                        for tc in (c for c in tr if _local_name(c.tag) == "tc")
                                    ]
                                    if any(cells):
                                        rows.append(cells)
                                tmd = _markdown_table(rows)
                                if tmd:
                                    slide_lines.append(tmd)
                                    blocks.append({"type": "Table", "content": tmd, "format": "markdown"})
                        elif ln in {"sp", "cxnSp"}:
                            is_title = any(
                                _local_name(ph.tag) == "ph" and ph.attrib.get("type", "") in {"title", "ctrTitle"}
                                for ph in sp.iter()
                            )
                            paras = _extract_pptx_xml_paragraphs(sp)
                            body_txt = "\n".join(paras)
                            if body_txt:
                                if is_title and not title_text:
                                    title_text = paras[0]
                                slide_lines.append(body_txt)
                                blocks.append({"type": "Title" if is_title else "Text", "content": body_txt, "format": "text"})

                walk_shapes(sroot)

                # Discover linked SmartArt diagrams, Charts, and Speaker Notes via slide `.rels` + numeric fallback
                s_num_m = re.search(r"slide(\d+)\.xml$", sfile)
                s_num = s_num_m.group(1) if s_num_m else str(idx + 1)
                rels_file = f"ppt/slides/_rels/{Path(sfile).name}.rels"
                linked_targets: list[str] = []
                slide_rid_to_target: dict[str, str] = {}
                if rels_file in names:
                    sr_root = ET.fromstring(_read_zip_member(zf, rels_file))
                    for rel_el in _find_all_local(sr_root, "Relationship"):
                        if str(rel_el.attrib.get("TargetMode") or "").strip().lower() == "external":
                            continue
                        tgt = posixpath.normpath(posixpath.join("ppt/slides", rel_el.attrib.get("Target", "")))
                        rid = str(rel_el.attrib.get("Id") or "").strip()
                        if rid and tgt:
                            slide_rid_to_target[rid] = tgt
                        if tgt in names:
                            linked_targets.append(tgt)

                slide_imgs: list[str] = []
                for node in sroot.iter():
                    if _local_name(node.tag) == "blip":
                        rid = next((v for k, v in node.attrib.items() if _local_name(k) in {"embed", "link"}), "")
                        tgt = slide_rid_to_target.get(rid, "")
                        if tgt:
                            aid = _register_pptx_member(tgt)
                            if aid and aid not in slide_imgs:
                                slide_imgs.append(aid)
                for tgt in linked_targets:
                    if tgt in valid_ppt_media:
                        aid = _register_pptx_member(tgt)
                        if aid and aid not in slide_imgs:
                            slide_imgs.append(aid)

                fallback_diag = f"ppt/diagrams/data{s_num}.xml"
                if fallback_diag in names and fallback_diag not in linked_targets:
                    linked_targets.append(fallback_diag)
                fallback_note = f"ppt/notesSlides/notesSlide{s_num}.xml"
                if fallback_note in names and fallback_note not in linked_targets:
                    linked_targets.append(fallback_note)

                for tgt in linked_targets:
                    if tgt.startswith("ppt/diagrams/data") and tgt.endswith(".xml") and tgt not in used_diagrams:
                        used_diagrams.add(tgt)
                        d_paras = _extract_pptx_xml_paragraphs(ET.fromstring(_read_zip_member(zf, tgt)))
                        if d_paras:
                            d_txt = "### SmartArt / Diagram\n" + "\n".join(f"- {x}" for x in d_paras)
                            slide_lines.append(d_txt)
                            blocks.append({"type": "Text", "content": d_txt, "format": "markdown"})
                    elif tgt.startswith("ppt/charts/chart") and tgt.endswith(".xml"):
                        c_root = ET.fromstring(_read_zip_member(zf, tgt))
                        c_vals = [
                            _clean_text(v.text).strip()
                            for v in c_root.iter()
                            if _local_name(v.tag) in {"t", "v"} and v.text and not v.text.strip().replace(".", "", 1).isdigit()
                        ]
                        c_uniq = list(dict.fromkeys(x for x in c_vals if x))
                        if c_uniq:
                            c_txt = "### Chart Labels\n- " + " | ".join(c_uniq[:20])
                            slide_lines.append(c_txt)
                            blocks.append({"type": "Text", "content": c_txt, "format": "markdown"})
                    elif tgt.startswith("ppt/notesSlides/notesSlide") and tgt.endswith(".xml") and tgt not in used_notes:
                        used_notes.add(tgt)
                        n_paras = [
                            x for x in _extract_pptx_xml_paragraphs(ET.fromstring(_read_zip_member(zf, tgt)))
                            if not x.isdigit()
                        ]
                        if n_paras:
                            n_txt = "### Speaker Notes\n" + "\n".join(n_paras)
                            slide_lines.append(n_txt)
                            blocks.append({"type": "Text", "content": n_txt, "format": "markdown"})

                if slide_imgs:
                    anchor_line = f"[附图: {', '.join(slide_imgs)}]"
                    slide_lines.append(anchor_line)
                    blocks.append({"type": "Text", "content": anchor_line, "format": "text"})

                heading = f"Slide {idx + 1}" + (f": {title_text}" if title_text else "")
                md_sections.append(f"## {heading}\n\n" + "\n\n".join(slide_lines))
                pages.append({"page_num": idx, "page_label": heading, "blocks": blocks})

            for extra_info in sorted(valid_ppt_media.values(), key=lambda info: _natural_media_sort_key(info.filename)):
                if len(ppt_media_items) >= MAX_EMBEDDED_ASSETS_PER_DOC:
                    break
                _register_pptx_member(extra_info.filename)
            media_items = ppt_media_items
            markdown = "\n\n".join(md_sections).strip()
            if markdown:
                markdown += "\n"
            chars = _effective_chars(markdown)
            if visual_pages or media_items:
                warnings.append(f"PPTX has {len(visual_pages)} visual slide(s) and {len(media_items)} extractable media asset(s)")
            return ExtractedDocument(
                method="native-pptx",
                markdown=markdown,
                pages=pages,
                page_count=len(pages),
                warnings=warnings,
                visual_pages=visual_pages,
                embedded_media=media_items,
                text_char_count=chars,
                usable=chars > 0 or bool(media_items),
            )
    except (OSError, zipfile.BadZipFile, ET.ParseError, ValueError) as exc:
        return ExtractedDocument("native-pptx", "", [], 0, [f"PPTX parse error: {exc}"], usable=False)


# -- XLSX v2 ---------------------------------------------------------------- #


def _col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _parse_cell_coord(ref: str) -> tuple[int, int]:
    """Return `(row_1based, col_0based)` for an A1-style coordinate."""
    m = re.match(r"^([A-Za-z]+)(\d+)$", ref.strip())
    if not m:
        return (1, 0)
    return (int(m.group(2)), _col_index(m.group(1)))


def _format_xlsx_subtables(grid: list[list[str]]) -> list[str]:
    """Split side-by-side tables on empty column gutters and promote 1-cell title banners."""
    if not grid:
        return []
    width = max((len(r) for r in grid), default=0)
    if width == 0:
        return []
    norm = [[r[c].strip() if c < len(r) else "" for c in range(width)] for r in grid]
    norm = [r for r in norm if any(r)]
    if not norm:
        return []

    # Check if row 0 is a single-cell overall sheet title before column-gutter detection
    global_banner = ""
    non_empty_r0 = [x for x in norm[0] if x]
    if len(norm) >= 2 and len(non_empty_r0) == 1 and sum(1 for x in norm[1] if x) >= 2:
        global_banner = non_empty_r0[0]
        norm = norm[1:]

    # Detect completely empty column gutters across remaining rows
    col_has_data = [any(norm[r][c] for r in range(len(norm))) for c in range(width)]
    spans: list[tuple[int, int]] = []
    c = 0
    while c < width:
        if not col_has_data[c]:
            c += 1
            continue
        start_c = c
        while c < width and col_has_data[c]:
            c += 1
        spans.append((start_c, c))

    parts: list[str] = []
    if global_banner:
        parts.append(f"### {global_banner}")

    for s_c, e_c in spans:
        sub = [[row[i] for i in range(s_c, e_c)] for row in norm]
        sub = [r for r in sub if any(r)]
        if not sub:
            continue
        sub_banner = ""
        r0_vals = [x for x in sub[0] if x]
        if len(sub) >= 2 and len(r0_vals) == 1 and sum(1 for x in sub[1] if x) >= 2:
            sub_banner = r0_vals[0]
            sub = sub[1:]
        tmd = _markdown_table(sub)
        if tmd:
            parts.append(f"### {sub_banner}\n\n{tmd}" if sub_banner else tmd)
    return parts


def _extract_xlsx(path: Path) -> ExtractedDocument:
    warnings: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                ss_root = ET.fromstring(_read_zip_member(zf, "xl/sharedStrings.xml"))
                for si in (c for c in ss_root if _local_name(c.tag) == "si"):
                    shared.append(_clean_text("".join(t.text for t in _find_all_local(si, "t") if t.text)))

            date_style_indices: set[int] = set()
            if "xl/styles.xml" in names:
                st_root = ET.fromstring(_read_zip_member(zf, "xl/styles.xml"))
                custom_fmts: dict[int, str] = {}
                for nf in _find_all_local(st_root, "numFmt"):
                    try:
                        custom_fmts[int(nf.attrib.get("numFmtId", "-1"))] = nf.attrib.get("formatCode", "")
                    except ValueError:
                        pass
                cell_xfs = next(_find_all_local(st_root, "cellXfs"), None)
                if cell_xfs is not None:
                    for s_idx, xf in enumerate(c for c in cell_xfs if _local_name(c.tag) == "xf"):
                        try:
                            fmt_id = int(xf.attrib.get("numFmtId", "0"))
                        except ValueError:
                            fmt_id = 0
                        code = custom_fmts.get(fmt_id, "").lower()
                        if fmt_id in set(range(14, 23)) | {45, 46, 47} or (
                            any(tok in code for tok in ("yy", "mm", "dd")) and "#" not in code
                        ):
                            date_style_indices.add(s_idx)

            sheets: list[tuple[str, str]] = []
            if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
                rels_root = ET.fromstring(_read_zip_member(zf, "xl/_rels/workbook.xml.rels"))
                rid_map = {
                    r.attrib.get("Id", ""): resolve_opc_target("xl", r.attrib.get("Target", ""))
                    for r in _find_all_local(rels_root, "Relationship")
                }
                wb_root = ET.fromstring(_read_zip_member(zf, "xl/workbook.xml"))
                for sh in _find_all_local(wb_root, "sheet"):
                    if sh.attrib.get("state") in {"hidden", "veryHidden"}:
                        continue
                    sname = sh.attrib.get("name", "Sheet")
                    rid = next((v for k, v in sh.attrib.items() if _local_name(k) == "id"), "")
                    tgt = rid_map.get(rid, "")
                    if tgt in names:
                        sheets.append((sname, tgt))

            if not sheets:
                for n in sorted(names):
                    if re.match(r"^xl/worksheets/sheet\d+\.xml$", n):
                        sheets.append((Path(n).stem, n))

            pages: list[dict] = []
            md_sections: list[str] = []

            for p_idx, (sname, smember) in enumerate(sheets):
                sroot = ET.fromstring(_read_zip_member(zf, smember))
                cell_matrix: dict[int, dict[int, str]] = {}
                blocks: list[dict] = []
                max_row_seen = 0
                max_col_seen = 0

                for r_seq, row_el in enumerate(_find_all_local(sroot, "row"), 1):
                    r_attr = row_el.attrib.get("r", "")
                    r_num = int(r_attr) if r_attr.isdigit() else r_seq
                    row_map = cell_matrix.setdefault(r_num, {})
                    for cell in (c for c in row_el if _local_name(c.tag) == "c"):
                        cref = cell.attrib.get("r", "A1")
                        ctype = cell.attrib.get("t", "")
                        s_idx_raw = cell.attrib.get("s", "")
                        f_el = next((c for c in cell if _local_name(c.tag) == "f"), None)
                        v_el = next((c for c in cell if _local_name(c.tag) == "v"), None)
                        is_el = next((c for c in cell if _local_name(c.tag) == "is"), None)
                        val = ""
                        if ctype == "s" and v_el is not None and v_el.text:
                            try:
                                val = shared[int(v_el.text)]
                            except (ValueError, IndexError):
                                val = v_el.text
                        elif ctype == "inlineStr" and is_el is not None:
                            val = _clean_text("".join(t.text for t in _find_all_local(is_el, "t") if t.text))
                        elif v_el is not None and v_el.text is not None:
                            raw_v = v_el.text.strip()
                            if ctype in {"", "n"} and s_idx_raw.isdigit() and int(s_idx_raw) in date_style_indices:
                                try:
                                    serial = float(raw_v)
                                    base = dt.datetime(1899, 12, 30) + dt.timedelta(days=serial)
                                    val = base.strftime("%Y-%m-%d")
                                except (ValueError, OverflowError):
                                    val = raw_v
                            else:
                                val = raw_v
                        if f_el is not None and f_el.text and not val:
                            val = f"={f_el.text}"
                        val = _clean_text(val).strip()
                        if val:
                            c_idx = min(_col_index(cref), 63)
                            row_map[c_idx] = val
                            max_row_seen = max(max_row_seen, r_num)
                            max_col_seen = max(max_col_seen, c_idx)
                            blocks.append({
                                "type": "Cell",
                                "content": f"{cref}: {val}",
                                "format": "formula" if f_el is not None else "text",
                            })

                # Expand `<mergeCells>` (vertical category merges & grouped subheaders; keep full-width single banners clean)
                for mc in _find_all_local(sroot, "mergeCell"):
                    ref_range = mc.attrib.get("ref", "")
                    if ":" not in ref_range:
                        continue
                    p1, p2 = ref_range.split(":", 1)
                    r1, c1 = _parse_cell_coord(p1)
                    r2, c2 = _parse_cell_coord(p2)
                    c2 = min(c2, 63)
                    r2 = min(r2, max(max_row_seen, r1))
                    origin_val = (cell_matrix.get(r1) or {}).get(c1, "")
                    if not origin_val:
                        continue
                    # If single-row horizontal banner where no other cells exist on row r1, keep as 1-cell banner!
                    if r1 == r2 and len([v for v in (cell_matrix.get(r1) or {}).values() if v]) == 1:
                        continue
                    for rr in range(r1, r2 + 1):
                        rmap = cell_matrix.setdefault(rr, {})
                        for cc in range(c1, c2 + 1):
                            if not rmap.get(cc):
                                rmap[cc] = origin_val

                rows_grid: list[list[str]] = []
                for rr in sorted(cell_matrix):
                    rmap = cell_matrix[rr]
                    if rmap:
                        width = min(max(max_col_seen, max(rmap)) + 1, 64)
                        rows_grid.append([rmap.get(i, "") for i in range(width)])

                sheet_parts = _format_xlsx_subtables(rows_grid)

                # Extract DrawingML shapes / flowcharts linked to this worksheet (`xl/drawings/drawing*.xml`)
                sh_rels = posixpath.join(posixpath.dirname(smember), "_rels", f"{Path(smember).name}.rels")
                drawing_targets: list[str] = []
                if sh_rels in names:
                    sr_root = ET.fromstring(_read_zip_member(zf, sh_rels))
                    for rel_el in _find_all_local(sr_root, "Relationship"):
                        tgt = posixpath.normpath(posixpath.join(posixpath.dirname(smember), rel_el.attrib.get("Target", "")))
                        if tgt in names and "drawings/" in tgt and tgt.endswith(".xml"):
                            drawing_targets.append(tgt)

                shape_lines: list[str] = []
                seen_sh: set[str] = set()
                for dtgt in drawing_targets:
                    droot = ET.fromstring(_read_zip_member(zf, dtgt))
                    for p in _find_all_local(droot, "p"):
                        pt = _clean_text("".join(t.text for t in _find_all_local(p, "t") if t.text)).strip()
                        if pt and pt not in seen_sh:
                            seen_sh.add(pt)
                            shape_lines.append(pt)
                if shape_lines:
                    drw_md = "### Flowchart & Diagram Shapes\n\n" + "\n".join(f"- {s}" for s in shape_lines)
                    sheet_parts.append(drw_md)
                    blocks.append({"type": "Text", "content": drw_md, "format": "markdown"})

                if sheet_parts:
                    md_sections.append(f"## Sheet: {sname}\n\n" + "\n\n".join(sheet_parts))
                else:
                    warnings.append(f"Sheet '{sname}' contains no extractable cells or shape text")
                pages.append({"page_num": p_idx, "page_label": f"Sheet: {sname}", "blocks": blocks})

            media_items = _collect_zip_media(zf, "xl/media/")
            markdown = "\n\n".join(md_sections).strip()
            if markdown:
                markdown += "\n"
            chars = _effective_chars(markdown)
            return ExtractedDocument(
                method="native-xlsx",
                markdown=markdown,
                pages=pages,
                page_count=len(pages),
                warnings=warnings,
                embedded_media=media_items,
                text_char_count=chars,
                usable=chars > 0 or bool(media_items),
            )
    except (OSError, zipfile.BadZipFile, ET.ParseError, ValueError) as exc:
        return ExtractedDocument("native-xlsx", "", [], 0, [f"XLSX parse error: {exc}"], usable=False)


# -- PDF (`pdftotext -layout` + Aligned Table Reconstruction) --------------- #

_SQL_OR_CODE_LINE_RE = re.compile(
    r"^\s*(?:\d+\s+(?:--|CREATE|DROP|SELECT|INSERT|ALTER|def |class |import |return )|CREATE\s+TABLE|DROP\s+TABLE|\{|\}|//)",
    re.I,
)

_MAX_WM_CLEAN_BYTES = 50 * 1024 * 1024
_PDF_TM_TEXT_RE = re.compile(
    r"([\-0-9.]+)\s+([\-0-9.]+)\s+([\-0-9.]+)\s+([\-0-9.]+)\s+[\-0-9.]+\s+[\-0-9.]+\s+Tm\b"
)
_PDF_CM_OR_STACK_RE = re.compile(
    r"(?P<bt>\bBT\b.*?\bET\b)"
    r"|(?P<cm>([\-0-9.]+)\s+([\-0-9.]+)\s+([\-0-9.]+)\s+([\-0-9.]+)\s+[\-0-9.]+\s+[\-0-9.]+\s+cm\b)"
    r"|(?P<q>\bq\b)"
    r"|(?P<Q>\bQ\b)",
    re.S,
)
_PDF_SKIP_STREAM_MARKERS = (
    b"/Subtype /Image",
    b"/Subtype/Image",
    b"/Subtype /Type1C",
    b"/Subtype/Type1C",
    b"/FontFile",
    b"/Metadata",
    b"/ObjStm",
    b"/XRef",
    b"/DecodeParms",
)
_PDF_INLINE_LEN_RE = re.compile(rb"(/Length\s+)(\d+)(?!\s+\d+\s+R\b)")
_PDF_FILTER_ANY_RE = re.compile(rb"/Filter\b")
_PDF_FILTER_FLATE_RE = re.compile(rb"/Filter\s*/FlateDecode\b(?!\s*\[)")
_PDF_PAGE_NUM_MARGIN_RE = re.compile(
    r"^(?:Page\s+\d+(?:\s+of\s+\d+)?|第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+)$",
    re.I,
)
_PDF_CONT_TITLE_RE = re.compile(
    r"(?:续表|continuation|（续）|\(续\)|\(cont\.?\))",
    re.I,
)
_PDF_MD_SEP_RE = re.compile(r"^\|(?:\s*:?-{3,}:?\s*\|)+\s*$")


def _is_oblique_matrix(a: float, b: float, c: float, d: float) -> bool:
    """Return True for diagonal/oblique rotation matrices (catches ~15-75 deg watermarks, keeps 0/90/180/270)."""
    return (abs(a) > 0.08 and abs(b) > 0.08) or (abs(c) > 0.08 and abs(d) > 0.08)


def _strip_oblique_text_from_stream(stream_text: str) -> tuple[str, int]:
    """Strip oblique `Tm`/`cm` text blocks from a PDF content stream while keeping `q`/`Q` balanced."""
    stack: list[bool] = [False]
    stripped = 0
    out_parts: list[str] = []
    pos = 0

    for m in _PDF_CM_OR_STACK_RE.finditer(stream_text):
        out_parts.append(stream_text[pos : m.start()])
        pos = m.end()
        if m.group("q"):
            stack.append(stack[-1])
            out_parts.append(m.group(0))
        elif m.group("Q"):
            if len(stack) > 1:
                stack.pop()
            out_parts.append(m.group(0))
        elif m.group("cm"):
            try:
                a, b, c, d = float(m.group(3)), float(m.group(4)), float(m.group(5)), float(m.group(6))
                if _is_oblique_matrix(a, b, c, d):
                    stack[-1] = True
            except ValueError:
                pass
            out_parts.append(m.group(0))
        else:
            bt_blk = m.group("bt") or ""
            if stack[-1]:
                stripped += 1
                continue
            tm_matches = list(_PDF_TM_TEXT_RE.finditer(bt_blk))
            if not tm_matches:
                out_parts.append(bt_blk)
                continue
            oblique_flags = []
            for tm_m in tm_matches:
                try:
                    a, b, c, d = float(tm_m.group(1)), float(tm_m.group(2)), float(tm_m.group(3)), float(tm_m.group(4))
                    oblique_flags.append(_is_oblique_matrix(a, b, c, d))
                except ValueError:
                    oblique_flags.append(False)
            if not any(oblique_flags):
                out_parts.append(bt_blk)
                continue
            if all(oblique_flags):
                stripped += 1
                continue
            # Mixed BT..ET block: keep non-oblique Tm segments, drop oblique ones
            rebuilt = [bt_blk[: tm_matches[0].start()]]
            for idx_t, (tm_m, is_obl) in enumerate(zip(tm_matches, oblique_flags)):
                seg_end = tm_matches[idx_t + 1].start() if idx_t + 1 < len(tm_matches) else len(bt_blk) - 2
                if is_obl:
                    stripped += 1
                else:
                    rebuilt.append(bt_blk[tm_m.start() : seg_end])
            rebuilt.append("ET")
            out_parts.append("".join(rebuilt))

    out_parts.append(stream_text[pos:])
    return "".join(out_parts), stripped


def _find_pdf_dict_start(raw: bytes, dict_end: int) -> int:
    """Walk backwards from `>>` at `dict_end` to find the matching `<<`."""
    depth = 1
    i = dict_end - 1
    limit = max(0, dict_end - 8192)
    while i >= limit:
        pair = raw[i : i + 2]
        if pair == b">>":
            depth += 1
            i -= 2
            continue
        if pair == b"<<":
            depth -= 1
            if depth == 0:
                return i
            i -= 2
            continue
        i -= 1
    return -1


def _strip_rotated_pdf_watermarks(path: Path, tmp_dir: Path) -> tuple[Path | None, int]:
    """Rewrite a copy of `path` with oblique watermark text stripped while preserving xref byte offsets."""
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > _MAX_WM_CLEAN_BYTES:
            return None, 0
        raw = path.read_bytes()
    except OSError:
        return None, 0
    if b"/Encrypt" in raw:
        return None, 0

    buf = bytearray(raw)
    total_stripped = 0
    stream_kw_re = re.compile(rb"stream(?:\r\n|\n)")
    pos = 0
    n_raw = len(raw)

    while pos < n_raw:
        m = stream_kw_re.search(raw, pos)
        if not m:
            break
        kw_start = m.start()
        data_start = m.end()
        pos = data_start

        dict_end = raw.rfind(b">>", max(0, kw_start - 16), kw_start)
        if dict_end == -1 or raw[dict_end + 2 : kw_start].strip():
            continue
        dict_start = _find_pdf_dict_start(raw, dict_end)
        if dict_start == -1:
            continue
        dict_bytes = raw[dict_start : dict_end + 2]
        if any(marker in dict_bytes for marker in _PDF_SKIP_STREAM_MARKERS):
            continue

        m_len = _PDF_INLINE_LEN_RE.search(dict_bytes)
        if not m_len:
            continue
        orig_len = int(m_len.group(2))
        data_end = data_start + orig_len
        if data_end > n_raw:
            continue
        tail_slice = raw[data_end : min(n_raw, data_end + 16)]
        if tail_slice.startswith(b"\r\nendstream"):
            eol_bytes = b"\r\n"
        elif tail_slice.startswith(b"\nendstream"):
            eol_bytes = b"\n"
        elif tail_slice.startswith(b"endstream"):
            eol_bytes = b""
        else:
            continue
        endstream_end = data_end + len(eol_bytes) + len(b"endstream")
        pos = endstream_end

        has_filter = bool(_PDF_FILTER_ANY_RE.search(dict_bytes))
        if has_filter:
            if not _PDF_FILTER_FLATE_RE.search(dict_bytes):
                continue
            # Also skip chained array filters like `/Filter [/ASCII85Decode /FlateDecode]`
            if re.search(rb"/Filter\s*\[", dict_bytes):
                continue
            is_flate = True
        else:
            is_flate = False

        stream_raw = raw[data_start:data_end]
        if is_flate:
            try:
                decoded_b = zlib.decompress(stream_raw)
            except zlib.error:
                continue
        else:
            decoded_b = stream_raw

        if b"Tm" not in decoded_b and b"cm" not in decoded_b:
            continue
        if b"BT" not in decoded_b:
            continue

        cleaned_text, n_strip = _strip_oblique_text_from_stream(decoded_b.decode("latin-1"))
        if n_strip <= 0:
            continue

        cleaned_b = cleaned_text.encode("latin-1")
        new_stream_b = zlib.compress(cleaned_b, level=9) if is_flate else cleaned_b
        new_dict_b = dict_bytes[: m_len.start(2)] + str(len(new_stream_b)).encode("ascii") + dict_bytes[m_len.end(2) :]
        sep_b = raw[dict_end + 2 : data_start]
        replacement = new_dict_b + sep_b + new_stream_b + eol_bytes + b"endstream"
        orig_span_len = endstream_end - dict_start
        if len(replacement) > orig_span_len:
            continue
        padded = replacement + (b" " * (orig_span_len - len(replacement)))
        buf[dict_start:endstream_end] = padded
        total_stripped += n_strip

    if total_stripped <= 0:
        return None, 0

    out_path = tmp_dir / "cleaned.pdf"
    out_path.write_bytes(bytes(buf))
    return out_path, total_stripped


def _parse_md_table_block(lines: Sequence[str]) -> tuple[list[str], list[list[str]]] | None:
    """Parse a Markdown pipe table block into `(header_cells, body_rows)`."""
    if len(lines) < 2:
        return None
    if not lines[0].strip().startswith("|") or not _PDF_MD_SEP_RE.match(lines[1].strip()):
        return None

    def _split_row(ln: str) -> list[str]:
        s = ln.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [c.strip() for c in re.split(r"(?<!\\)\|", s)]

    hdr = _split_row(lines[0])
    if not hdr:
        return None
    body: list[list[str]] = []
    for ln in lines[2:]:
        if not ln.strip().startswith("|"):
            break
        body.append(_split_row(ln))
    return hdr, body


def _stitch_pdf_cross_page_tables(pages_formatted: list[str]) -> list[str]:
    """Propagate table headers across page breaks while preserving exact `## Page K` boundaries."""
    if len(pages_formatted) < 2:
        return pages_formatted

    out: list[str] = []
    prev_header: list[str] | None = None
    prev_ncols = 0

    for ptxt in pages_formatted:
        if not ptxt.strip():
            out.append(ptxt)
            prev_header = None
            prev_ncols = 0
            continue

        lines = ptxt.splitlines()
        cur_lines = list(lines)

        if prev_header is not None and prev_ncols >= 2:
            # Skip blank lines and at most 1 short continuation title line at the top of the page
            lead_idx = 0
            while lead_idx < len(cur_lines) and not cur_lines[lead_idx].strip():
                lead_idx += 1
            if (
                lead_idx < len(cur_lines)
                and len(cur_lines[lead_idx].strip()) <= 48
                and not cur_lines[lead_idx].strip().startswith("|")
                and _PDF_CONT_TITLE_RE.search(cur_lines[lead_idx])
            ):
                lead_idx += 1
                while lead_idx < len(cur_lines) and not cur_lines[lead_idx].strip():
                    lead_idx += 1

            if lead_idx < len(cur_lines):
                if cur_lines[lead_idx].strip().startswith("|"):
                    # Case A: Markdown pipe table continuing from previous page
                    t_end = lead_idx
                    while t_end < len(cur_lines) and cur_lines[t_end].strip().startswith("|"):
                        t_end += 1
                    parsed = _parse_md_table_block(cur_lines[lead_idx:t_end])
                    if parsed is not None:
                        cur_hdr, cur_body = parsed
                        if len(cur_hdr) == prev_ncols and [c.lower() for c in cur_hdr] != [c.lower() for c in prev_header]:
                            stitched_md = _markdown_table([prev_header, cur_hdr, *cur_body])
                            cur_lines[lead_idx:t_end] = stitched_md.splitlines()
                else:
                    # Case B: 1-2 continuation multi-column raw lines (below per-page 3-row threshold)
                    raw_rows: list[list[str]] = []
                    r_end = lead_idx
                    while r_end < len(cur_lines) and len(raw_rows) < 2:
                        s_ln = cur_lines[r_end].strip()
                        if not s_ln or s_ln.startswith("|") or _SQL_OR_CODE_LINE_RE.match(cur_lines[r_end]):
                            break
                        cols = [c.strip() for c in re.split(r"\s{2,}", s_ln) if c.strip()]
                        if len(cols) == prev_ncols:
                            raw_rows.append(cols)
                            r_end += 1
                        else:
                            break
                    if raw_rows:
                        stitched_md = _markdown_table([prev_header, *raw_rows])
                        cur_lines[lead_idx:r_end] = stitched_md.splitlines()

        # Find trailing Markdown pipe table on this page (allowing at most 1 short trailing footnote line)
        trail_header: list[str] | None = None
        trail_ncols = 0
        tail_idx = len(cur_lines) - 1
        while tail_idx >= 0 and not cur_lines[tail_idx].strip():
            tail_idx -= 1
        if tail_idx >= 0 and not cur_lines[tail_idx].strip().startswith("|") and len(cur_lines[tail_idx].strip()) <= 48:
            tail_idx -= 1
            while tail_idx >= 0 and not cur_lines[tail_idx].strip():
                tail_idx -= 1
        if tail_idx >= 0 and cur_lines[tail_idx].strip().startswith("|"):
            t_start = tail_idx
            while t_start > 0 and cur_lines[t_start - 1].strip().startswith("|"):
                t_start -= 1
            parsed_tail = _parse_md_table_block(cur_lines[t_start : tail_idx + 1])
            if parsed_tail is not None:
                trail_header, _ = parsed_tail
                trail_ncols = len(trail_header)

        prev_header = trail_header
        prev_ncols = trail_ncols
        out.append("\n".join(cur_lines))

    return out


def _reconstruct_pdf_layout_tables(page_text: str) -> str:
    """Convert contiguous multi-column `pdftotext -layout` blocks into pipe Markdown tables."""
    lines = page_text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()
        if not stripped or stripped.startswith("|") or _SQL_OR_CODE_LINE_RE.match(ln):
            out.append(ln)
            i += 1
            continue
        cols = [c.strip() for c in re.split(r"\s{2,}", stripped) if c.strip()]
        if 2 <= len(cols) <= 12:
            # Look ahead for at least 2 more consecutive compatible multi-column lines
            # (allowing single blank lines separating rows with the exact same column count)
            run_rows = [cols]
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                nxt_s = nxt.strip()
                if not nxt_s:
                    if j + 1 < len(lines):
                        peek = lines[j + 1]
                        peek_s = peek.strip()
                        if peek_s and not _SQL_OR_CODE_LINE_RE.match(peek) and not peek_s.startswith("|"):
                            pcols = [c.strip() for c in re.split(r"\s{2,}", peek_s) if c.strip()]
                            if len(pcols) == len(cols):
                                run_rows.append(pcols)
                                j += 2
                                continue
                    break
                if _SQL_OR_CODE_LINE_RE.match(nxt):
                    break
                ncols = [c.strip() for c in re.split(r"\s{2,}", nxt_s) if c.strip()]
                if len(ncols) == len(cols) or (len(cols) >= 3 and abs(len(ncols) - len(cols)) <= 1 and len(ncols) >= 2):
                    run_rows.append(ncols)
                    j += 1
                else:
                    break
            if len(run_rows) >= 3:
                out.append(_markdown_table(run_rows))
                i = j
                continue
        out.append(ln)
        i += 1
    return "\n".join(out)


def _strip_pdf_repeated_noise(raw_pages: list[str]) -> tuple[list[str], bool]:
    """Remove per-page repeated watermarks and header/footer boilerplate across multi-page PDFs.

    Protects multi-column table header/data rows so repeated per-page tables still reconstruct
    cleanly into Markdown tables in ``_reconstruct_pdf_layout_tables``.
    """
    n_pages = len(raw_pages)
    if n_pages < 3:
        return raw_pages, False

    def _is_multi_col(raw_ln: str) -> bool:
        return len(re.split(r" {2,}|\t+", raw_ln.strip())) >= 2

    page_doc_freq: dict[str, int] = {}
    margin_doc_freq: dict[str, int] = {}
    table_like_norms: set[str] = set()
    multi_col_norms: set[str] = set()

    if n_pages < 5:
        strict_margin_freq: dict[str, int] = {}
        for ptxt in raw_pages:
            raw_lines = ptxt.splitlines()
            non_empty = [(idx, ln, re.sub(r"\s+", " ", ln.strip())) for idx, ln in enumerate(raw_lines) if ln.strip()]
            n_ne = len(non_empty)
            seen_m: set[str] = set()
            for pos, (_idx, raw_ln, norm) in enumerate(non_empty):
                if not norm or norm.startswith("#"):
                    continue
                if _is_multi_col(raw_ln):
                    prev_mc = pos > 0 and _is_multi_col(non_empty[pos - 1][1])
                    next_mc = pos + 1 < n_ne and _is_multi_col(non_empty[pos + 1][1])
                    if prev_mc or next_mc:
                        table_like_norms.add(norm)
                if pos < 2 or pos >= n_ne - 2:
                    seen_m.add(norm)
            for norm in seen_m:
                strict_margin_freq[norm] = strict_margin_freq.get(norm, 0) + 1

        noise_short = {
            norm for norm, df in strict_margin_freq.items()
            if df == n_pages and len(norm) <= 60 and norm not in table_like_norms and not re.match(r"^\|?[\s:\-|]+\|?$", norm)
        }
        changed_short = False
        cleaned_short: list[str] = []
        for ptxt in raw_pages:
            raw_lines = ptxt.splitlines()
            ne_positions = [idx for idx, ln in enumerate(raw_lines) if ln.strip()]
            margin_indices = set(ne_positions[:2] + ne_positions[-2:]) if ne_positions else set()
            kept: list[str] = []
            for idx, ln in enumerate(raw_lines):
                norm = re.sub(r"\s+", " ", ln.strip())
                if idx in margin_indices and norm not in table_like_norms and (
                    norm in noise_short or _PDF_PAGE_NUM_MARGIN_RE.match(norm)
                ):
                    changed_short = True
                    continue
                kept.append(ln)
            cleaned_short.append("\n".join(kept))
        return cleaned_short, changed_short

    for ptxt in raw_pages:
        raw_lines = ptxt.splitlines()
        non_empty = [(idx, ln, re.sub(r"\s+", " ", ln.strip())) for idx, ln in enumerate(raw_lines) if ln.strip()]
        seen_page: set[str] = set()
        seen_margin: set[str] = set()
        n_non_empty = len(non_empty)

        for pos, (_idx, raw_ln, norm) in enumerate(non_empty):
            if not norm or norm.startswith("#"):
                continue
            seen_page.add(norm)
            if pos < 3 or pos >= n_non_empty - 3:
                seen_margin.add(norm)
            if _is_multi_col(raw_ln):
                multi_col_norms.add(norm)
                prev_mc = pos > 0 and _is_multi_col(non_empty[pos - 1][1])
                next_mc = pos + 1 < n_non_empty and _is_multi_col(non_empty[pos + 1][1])
                if prev_mc or next_mc:
                    table_like_norms.add(norm)

        for norm in seen_page:
            page_doc_freq[norm] = page_doc_freq.get(norm, 0) + 1
        for norm in seen_margin:
            margin_doc_freq[norm] = margin_doc_freq.get(norm, 0) + 1

    short_thresh = max(4, int(n_pages * 0.30))
    line_thresh = max(4, int(n_pages * 0.40))
    noise_lines: set[str] = set()
    for norm, df in page_doc_freq.items():
        if re.match(r"^\|?[\s:\-|]+\|?$", norm):
            continue
        if norm in table_like_norms:
            continue
        if len(norm) <= 2 and df >= short_thresh:
            noise_lines.add(norm)
        elif len(norm) <= 60 and df >= line_thresh:
            # Strip repeated header/footer margins, or short single-column watermark phrases
            if margin_doc_freq.get(norm, 0) >= line_thresh or (len(norm) <= 24 and norm not in multi_col_norms):
                noise_lines.add(norm)

    if not noise_lines:
        return raw_pages, False

    cleaned_pages: list[str] = []
    for ptxt in raw_pages:
        kept = [
            ln for ln in ptxt.splitlines()
            if re.sub(r"\s+", " ", ln.strip()) not in noise_lines
        ]
        cleaned_pages.append("\n".join(kept))
    return cleaned_pages, True


def _compact_pdf_layout_padding(text: str) -> str:
    """Collapse excessive `pdftotext -layout` horizontal indentation on non-table prose lines."""
    out: list[str] = []
    for ln in text.splitlines():
        stripped = ln.strip()
        if not stripped:
            out.append("")
            continue
        if stripped.startswith("|") or _SQL_OR_CODE_LINE_RE.match(ln):
            out.append(ln.rstrip())
            continue
        # Remove leading 4+ space layout offsets and collapse long internal gaps on prose lines
        compact = re.sub(r"^[ \t]{4,}", "", ln).rstrip()
        compact = re.sub(r"[ \t]{4,}", "  ", compact)
        out.append(compact)
    return "\n".join(out)


def _extract_pdf(path: Path, *, max_scan_pages: int = DEFAULT_MAX_PDF_SCAN_PAGES) -> ExtractedDocument:
    eff_scan_cap = max(1, min(HARD_MAX_PDF_SCAN_PAGES, int(max_scan_pages or DEFAULT_MAX_PDF_SCAN_PAGES)))
    pdftotext = resolve_external_tool("pdftotext")
    if not pdftotext:
        return ExtractedDocument(
            method="native-pdf",
            markdown="",
            pages=[],
            page_count=0,
            warnings=["pdftotext binary not found in PATH; install poppler or configure an OCR/VLM provider"],
            usable=False,
        )
    try:
        proc = subprocess.run(
            [pdftotext, "-layout", "-enc", "UTF-8", str(path), "-"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ExtractedDocument("native-pdf", "", [], 0, [f"pdftotext failed: {exc}"], usable=False)

    warnings: list[str] = []
    if proc.returncode != 0:
        return ExtractedDocument(
            "native-pdf", "", [], 0, [f"pdftotext exited with {proc.returncode}: {proc.stderr.strip()}"], usable=False
        )
    if proc.stderr.strip():
        warnings.append(f"pdftotext stderr warning: {proc.stderr.strip()[:240]}")

    chosen_stdout = proc.stdout
    with tempfile.TemporaryDirectory(prefix="wctx-pdf-clean-") as td_clean:
        cleaned_pdf, stripped_wm_blocks = _strip_rotated_pdf_watermarks(path, Path(td_clean))
        if cleaned_pdf is not None and stripped_wm_blocks > 0:
            try:
                proc_clean = subprocess.run(
                    [pdftotext, "-layout", "-enc", "UTF-8", str(cleaned_pdf), "-"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
                if proc_clean.returncode == 0:
                    orig_eff = _effective_chars(proc.stdout)
                    clean_eff = _effective_chars(proc_clean.stdout)
                    orig_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                    heavy_wm = len(orig_lines) >= 15 and (
                        sum(1 for ln in orig_lines if len(ln) <= 2) / len(orig_lines) >= 0.30
                    )
                    if clean_eff >= 0.50 * orig_eff or (heavy_wm and clean_eff >= 25):
                        chosen_stdout = proc_clean.stdout
                        warnings.append(
                            f"Stripped oblique rotated PDF watermark operators ({stripped_wm_blocks} block(s))"
                        )
            except (OSError, subprocess.TimeoutExpired):
                pass

    raw_pages = chosen_stdout.split("\f")
    if raw_pages and raw_pages[-1] == "":
        raw_pages.pop()
    total_pdf_pages = len(raw_pages)
    truncated_scan_pages = False
    if not raw_pages:
        n_pages = 0
        pdfinfo = resolve_external_tool("pdfinfo")
        if pdfinfo:
            try:
                info_proc = subprocess.run(
                    [pdfinfo, str(path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
                m_pages = re.search(r"^Pages:\s*(\d+)\b", info_proc.stdout, re.M)
                if m_pages:
                    total_pdf_pages = max(1, int(m_pages.group(1)))
                    n_pages = min(eff_scan_cap, total_pdf_pages)
                    if total_pdf_pages > eff_scan_cap:
                        truncated_scan_pages = True
                        warnings.append(
                            f"PDF has {total_pdf_pages} pages; scan page cap truncated tracking at {eff_scan_cap}"
                        )
            except (OSError, subprocess.TimeoutExpired, ValueError):
                n_pages = 0
        if n_pages == 0:
            try:
                if path.stat().st_size > 0:
                    n_pages = 1
                    total_pdf_pages = max(total_pdf_pages, 1)
            except OSError:
                n_pages = 0
        raw_pages = [""] * n_pages
    elif len(raw_pages) > eff_scan_cap:
        total_pdf_pages = len(raw_pages)

    raw_pages, stripped_noise = _strip_pdf_repeated_noise(raw_pages)
    if stripped_noise:
        warnings.append("Stripped repeated per-page PDF watermark/boilerplate lines")

    visual_pages_set: set[int] = set()
    anomaly_visual_pages: list[int] = []
    cleaned_page_texts: list[str] = []

    for idx, ptxt in enumerate(raw_pages):
        cleaned = _clean_text(ptxt).strip()
        eff = _effective_chars(cleaned)
        if eff < 25:
            visual_pages_set.add(idx + 1)
        else:
            ne_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
            single_char_ratio = (
                sum(1 for ln in ne_lines if len(ln) == 1) / len(ne_lines)
                if len(ne_lines) >= 15
                else 0.0
            )
            repl_ratio = (cleaned.count("\ufffd") / eff) if eff > 0 else 0.0
            if single_char_ratio >= 0.40 or repl_ratio >= 0.08:
                anomaly_visual_pages.append(idx + 1)
                visual_pages_set.add(idx + 1)
        formatted = _reconstruct_pdf_layout_tables(cleaned) if cleaned else ""
        if formatted:
            formatted = _compact_pdf_layout_padding(formatted).strip()
        cleaned_page_texts.append(formatted)

    cleaned_page_texts = _stitch_pdf_cross_page_tables(cleaned_page_texts)

    pages: list[dict] = []
    md_sections: list[str] = []
    for idx, formatted in enumerate(cleaned_page_texts):
        label = f"Page {idx + 1}"
        md_sections.append(f"## {label}\n\n{formatted}" if formatted else f"## {label}\n\n*(visual/scanned page)*")
        pages.append({
            "page_num": idx,
            "page_label": label,
            "blocks": [{"type": "Text", "content": formatted, "format": "markdown"}] if formatted else [],
        })

    visual_pages = sorted(visual_pages_set)
    markdown = "\n\n".join(md_sections).strip()
    if markdown:
        markdown += "\n"
    total_chars = _effective_chars("\n".join(cleaned_page_texts))
    usable = total_chars >= 40 and len(visual_pages) < max(1, len(raw_pages))
    if visual_pages:
        warnings.append(f"PDF contains {len(visual_pages)} sparse/visual page(s): {visual_pages[:10]}")

    metadata: dict = {
        "pdf_scan_rev": 2,
        "total_pdf_pages": int(total_pdf_pages or len(pages)),
    }
    if truncated_scan_pages:
        metadata["truncated_scan_pages"] = True
    if anomaly_visual_pages:
        metadata["anomaly_visual_pages"] = anomaly_visual_pages

    return ExtractedDocument(
        method="native-pdf",
        markdown=markdown,
        pages=pages,
        page_count=len(pages),
        warnings=warnings,
        visual_pages=visual_pages,
        metadata=metadata,
        text_char_count=total_chars,
        usable=usable,
    )
