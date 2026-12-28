"""Zero-dependency native extractors for Mind Maps and Engineering Diagrams.

Supported formats (pure Python stdlib):
- `.xmind`: XMind ZEN / 2020+ (`content.json` + `comments.json`) & XMind 8 (`content.xml` + `comments.xml`)
- `.mm`: FreeMind / Freeplane / Baidu Naotu XML mind maps
- `.opml`: OPML outlines (Mubu, MindNode, OmniOutliner, etc.)
- `.mmap`: MindManager ZIP XML mind maps
- `.emmx`: EdrawMind (亿图脑图) ZIP XML/JSON mind maps
- `.vsdx`: Microsoft Visio OOXML multi-page flowcharts & diagrams
- `.drawio`: diagrams.net / draw.io multi-tab XML (uncompressed & deflate+base64)
"""

from __future__ import annotations

import base64
import html
import html.parser
import json
import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any

MAX_TREE_DEPTH = 48
MAX_DIAGRAM_ITEMS = 20000
_WHITESPACE_COLLAPSE_RE = re.compile(r"[ \t\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


class _HTMLStripper(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if data:
            self.parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self.parts)
        lines = [_WHITESPACE_COLLAPSE_RE.sub(" ", ln).strip() for ln in raw.splitlines()]
        out = "\n".join(ln for ln in lines if ln)
        return _MULTI_NL_RE.sub("\n\n", out).strip()


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    if "<" not in raw and "&" not in raw:
        return _WHITESPACE_COLLAPSE_RE.sub(" ", raw).strip()
    if "<" not in raw:
        return _WHITESPACE_COLLAPSE_RE.sub(" ", html.unescape(raw)).strip()
    stripper = _HTMLStripper()
    try:
        stripper.feed(raw)
        stripper.close()
        return stripper.get_text()
    except Exception:
        cleaned = re.sub(r"<[^>]+>", " ", raw)
        return _WHITESPACE_COLLAPSE_RE.sub(" ", html.unescape(cleaned)).strip()


def _one_line(text: str) -> str:
    from .extract import _clean_text

    return re.sub(r"\s+", " ", _clean_text(text)).strip()


def _safe_xml_from_bytes(data: bytes) -> ET.Element | None:
    if not data:
        return None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            text = data.decode(enc)
            return ET.fromstring(text)
        except (UnicodeDecodeError, ET.ParseError):
            continue
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        return None


def _safe_xml_from_text(text: str) -> ET.Element | None:
    if not text or not text.strip():
        return None
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


def _collect_zip_assets(
    zf: zipfile.ZipFile,
    prefixes: tuple[str, ...],
) -> list[dict[str, Any]]:
    from .extract import (
        MAX_ARCHIVE_MEMBER_BYTES,
        MAX_EMBEDDED_ASSETS_PER_DOC,
        MIN_EMBEDDED_IMAGE_BYTES,
        SUPPORTED_MEDIA_EXTS,
        _mime_for_ext,
        _stable_media_asset_id,
    )

    used: set[str] = set()
    assets: list[dict[str, Any]] = []
    for info in sorted(zf.infolist(), key=lambda i: i.filename):
        if info.is_dir():
            continue
        if not any(info.filename.startswith(pfx) for pfx in prefixes):
            continue
        ext = Path(info.filename).suffix.lower()
        if ext not in SUPPORTED_MEDIA_EXTS:
            continue
        if info.file_size < MIN_EMBEDDED_IMAGE_BYTES or info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
            continue
        aid = _stable_media_asset_id(info.filename, used)
        assets.append({
            "asset_id": aid,
            "archive_member": info.filename,
            "bytes": info.file_size,
            "mime": _mime_for_ext(ext),
        })
        if len(assets) >= MAX_EMBEDDED_ASSETS_PER_DOC:
            break
    return assets


def _is_zip_encrypted(zf: zipfile.ZipFile) -> bool:
    return any(bool(info.flag_bits & 0x1) for info in zf.infolist())


def _safe_zip_read(zf: zipfile.ZipFile, name: str) -> bytes:
    from .extract import _read_zip_member

    return _read_zip_member(zf, name)


def _child_by_local(elem: ET.Element, name: str) -> ET.Element | None:
    from .extract import _local_name

    for ch in elem:
        if _local_name(ch.tag) == name:
            return ch
    return None


def _first_child_by_local(elem: ET.Element, *names: str) -> ET.Element | None:
    for name in names:
        found = _child_by_local(elem, name)
        if found is not None:
            return found
    return None


def _children_by_local(elem: ET.Element, name: str) -> list[ET.Element]:
    from .extract import _local_name

    return [ch for ch in elem if _local_name(ch.tag) == name]


def _iter_by_local(elem: ET.Element, name: str) -> list[ET.Element]:
    from .extract import _local_name

    return [el for el in elem.iter() if _local_name(el.tag) == name]


def _make_doc(
    method: str,
    title: str,
    sections: list[tuple[str, str]],
    *,
    warnings: list[str] | None = None,
    embedded_media: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
    min_chars: int = 10,
) -> Any:
    from .extract import ExtractedDocument, _effective_chars

    md_parts: list[str] = [f"# {title}"]
    pages: list[dict[str, Any]] = []
    for idx, (label, body) in enumerate(sections):
        clean_body = body.strip()
        if clean_body:
            md_parts.append(f"## {label}\n\n{clean_body}")
        else:
            md_parts.append(f"## {label}\n\n*（无文本内容）*")
        pages.append({
            "page_num": idx,
            "page_label": label,
            "blocks": [{"type": "Text", "content": clean_body, "format": "markdown"}] if clean_body else [],
        })
    markdown = "\n\n".join(md_parts).strip() + "\n"
    total_chars = _effective_chars(markdown)
    return ExtractedDocument(
        method=method,
        markdown=markdown,
        pages=pages,
        page_count=len(pages),
        warnings=list(warnings or []),
        embedded_media=list(embedded_media or []),
        metadata=dict(metadata or {}),
        text_char_count=total_chars,
        usable=bool(sections) and total_chars >= min_chars,
    )


def _fail_doc(method: str, warning: str, metadata: dict[str, Any] | None = None) -> Any:
    from .extract import ExtractedDocument

    return ExtractedDocument(
        method=method,
        markdown="",
        pages=[],
        page_count=0,
        warnings=[warning],
        metadata=dict(metadata or {}),
        text_char_count=0,
        usable=False,
    )


# -- 1. XMind (`.xmind`: ZEN JSON & Legacy 8 XML) --------------------------- #


def _xmind_json_note(topic: dict[str, Any]) -> str:
    notes = topic.get("notes")
    if not isinstance(notes, dict):
        return ""
    plain = notes.get("plain")
    if isinstance(plain, dict) and plain.get("content"):
        return _one_line(str(plain["content"]))
    real_html = notes.get("realHTML")
    if isinstance(real_html, dict) and real_html.get("content"):
        return _one_line(_strip_html(str(real_html["content"])))
    if isinstance(notes.get("content"), str):
        return _one_line(_strip_html(notes["content"]))
    return ""


def _parse_xmind_json(zf: zipfile.ZipFile, names: set[str], stem: str) -> tuple[list[tuple[str, str]], list[str]]:
    raw = _safe_zip_read(zf, "content.json")
    data = json.loads(raw.decode("utf-8", errors="replace"))
    if isinstance(data, dict):
        sheets = [data]
    elif isinstance(data, list):
        sheets = [s for s in data if isinstance(s, dict)]
    else:
        return [], ["Invalid XMind content.json structure"]

    comments_by_id: dict[str, list[str]] = {}
    if "comments.json" in names:
        try:
            c_data = json.loads(_safe_zip_read(zf, "comments.json").decode("utf-8", errors="replace"))
            if isinstance(c_data, list):
                for c in c_data:
                    if not isinstance(c, dict):
                        continue
                    oid = str(c.get("objectId") or "").strip()
                    txt = _one_line(str(c.get("content") or ""))
                    if oid and txt:
                        author = _one_line(str(c.get("author") or ""))
                        comments_by_id.setdefault(oid, []).append(f"{author}: {txt}" if author else txt)
        except (ValueError, OSError, zipfile.BadZipFile):
            pass

    sections: list[tuple[str, str]] = []
    for s_idx, sheet in enumerate(sheets, start=1):
        sheet_title = _one_line(str(sheet.get("title") or f"画布 {s_idx}"))
        id_to_title: dict[str, str] = {}
        lines: list[str] = []
        visited: set[int] = set()

        def _walk_topic(node: dict[str, Any], depth: int, prefix: str = "") -> None:
            if depth > MAX_TREE_DEPTH or len(lines) >= MAX_DIAGRAM_ITEMS:
                return
            nid = id(node)
            if nid in visited:
                return
            visited.add(nid)

            tid = str(node.get("id") or "").strip()
            title = _one_line(str(node.get("title") or ""))
            if tid and title:
                id_to_title[tid] = title

            extras: list[str] = []
            labels = node.get("labels")
            if isinstance(labels, list):
                clean_lbls = [_one_line(str(lb)) for lb in labels if _one_line(str(lb))]
                if clean_lbls:
                    extras.append(f"标签：{', '.join(clean_lbls)}")
            href = _one_line(str(node.get("href") or ""))
            if href:
                extras.append(f"链接：{href}")

            indent = "  " * min(depth, 10)
            label_part = f"{prefix}{title}" if title else (prefix.rstrip("： ") or "（空节点）")
            suffix = f"（{'；'.join(extras)}）" if extras else ""
            lines.append(f"{indent}- {label_part}{suffix}")

            note = _xmind_json_note(node)
            if note:
                lines.append(f"{indent}  - 备注：{note}")
            for c_txt in comments_by_id.get(tid, ()):
                lines.append(f"{indent}  - 批注：{c_txt}")

            children = node.get("children")
            if isinstance(children, dict):
                for group_key, group_prefix in (
                    ("attached", ""),
                    ("callout", "[标注] "),
                    ("summary", "[概要] "),
                    ("detached", "[自由主题] "),
                ):
                    arr = children.get(group_key)
                    if isinstance(arr, list):
                        for ch in arr:
                            if isinstance(ch, dict):
                                _walk_topic(ch, depth + 1, prefix=group_prefix)

        root = sheet.get("rootTopic")
        if isinstance(root, dict):
            _walk_topic(root, 0)

        # Relationships
        rels = sheet.get("relationships")
        if isinstance(rels, list):
            rel_lines: list[str] = []
            for rel in rels:
                if not isinstance(rel, dict):
                    continue
                e1 = id_to_title.get(str(rel.get("end1Id") or ""), "")
                e2 = id_to_title.get(str(rel.get("end2Id") or ""), "")
                rt = _one_line(str(rel.get("title") or ""))
                if e1 and e2:
                    rel_lines.append(f"- {e1} --[{rt}]--> {e2}" if rt else f"- {e1} -> {e2}")
            if rel_lines:
                lines.append("\n### 主题关联\n\n" + "\n".join(rel_lines))

        sections.append((f"画布 {s_idx}：{sheet_title}", "\n".join(lines).strip()))
    return sections, []


def _xmind_xml_note(topic: ET.Element) -> str:
    notes_el = _child_by_local(topic, "notes")
    if notes_el is None:
        return ""
    plain = _child_by_local(notes_el, "plain")
    if plain is not None and (plain.text or "").strip():
        return _one_line(plain.text or "")
    html_el = _child_by_local(notes_el, "html")
    if html_el is not None:
        raw = ET.tostring(html_el, encoding="unicode", method="html")
        return _one_line(_strip_html(raw))
    return ""


def _parse_xmind_xml(zf: zipfile.ZipFile, names: set[str]) -> tuple[list[tuple[str, str]], list[str]]:
    root = _safe_xml_from_bytes(_safe_zip_read(zf, "content.xml"))
    if root is None:
        return [], ["Failed to parse XMind content.xml"]

    comments_by_id: dict[str, list[str]] = {}
    if "comments.xml" in names:
        c_root = _safe_xml_from_bytes(_safe_zip_read(zf, "comments.xml"))
        if c_root is not None:
            for c_el in _iter_by_local(c_root, "comment"):
                oid = (c_el.attrib.get("object-id") or "").strip()
                author = _one_line(c_el.attrib.get("author") or "")
                content_el = _child_by_local(c_el, "content")
                txt = _one_line(content_el.text or "") if content_el is not None else ""
                if oid and txt:
                    comments_by_id.setdefault(oid, []).append(f"{author}: {txt}" if author else txt)

    sheets = _children_by_local(root, "sheet") or [root]
    sections: list[tuple[str, str]] = []
    for s_idx, sheet in enumerate(sheets, start=1):
        title_el = _child_by_local(sheet, "title")
        sheet_title = _one_line(title_el.text or "") if (title_el is not None and title_el.text) else f"画布 {s_idx}"
        id_to_title: dict[str, str] = {}
        lines: list[str] = []
        visited: set[int] = set()

        def _walk_topic(topic: ET.Element, depth: int, prefix: str = "") -> None:
            if depth > MAX_TREE_DEPTH or len(lines) >= MAX_DIAGRAM_ITEMS:
                return
            if id(topic) in visited:
                return
            visited.add(id(topic))
            tid = (topic.attrib.get("id") or "").strip()
            t_el = _child_by_local(topic, "title")
            t_txt = _one_line("".join(t_el.itertext())) if t_el is not None else ""
            if tid and t_txt:
                id_to_title[tid] = t_txt

            extras: list[str] = []
            labels_el = _child_by_local(topic, "labels")
            if labels_el is not None:
                lbls = [_one_line(lb.text or "") for lb in _children_by_local(labels_el, "label") if _one_line(lb.text or "")]
                if lbls:
                    extras.append(f"标签：{', '.join(lbls)}")
            href = ""
            for k, v in topic.attrib.items():
                if k.endswith("href") and v:
                    href = _one_line(v)
                    break
            if href:
                extras.append(f"链接：{href}")

            indent = "  " * min(depth, 10)
            label_part = f"{prefix}{t_txt}" if t_txt else (prefix.rstrip("： ") or "（空节点）")
            suffix = f"（{'；'.join(extras)}）" if extras else ""
            lines.append(f"{indent}- {label_part}{suffix}")

            note = _xmind_xml_note(topic)
            if note:
                lines.append(f"{indent}  - 备注：{note}")
            for c_txt in comments_by_id.get(tid, ()):
                lines.append(f"{indent}  - 批注：{c_txt}")

            children_el = _child_by_local(topic, "children")
            if children_el is not None:
                for topics_el in _children_by_local(children_el, "topics"):
                    t_type = (topics_el.attrib.get("type") or "attached").lower()
                    gp = (
                        "[标注] " if t_type == "callout"
                        else "[概要] " if t_type == "summary"
                        else "[自由主题] " if t_type == "detached"
                        else ""
                    )
                    for ch in _children_by_local(topics_el, "topic"):
                        _walk_topic(ch, depth + 1, prefix=gp)

        root_topic = _child_by_local(sheet, "topic")
        if root_topic is not None:
            _walk_topic(root_topic, 0)

        rels_el = _child_by_local(sheet, "relationships")
        if rels_el is not None:
            rel_lines: list[str] = []
            for rel in _children_by_local(rels_el, "relationship"):
                e1 = id_to_title.get(rel.attrib.get("end1") or "", "")
                e2 = id_to_title.get(rel.attrib.get("end2") or "", "")
                rt_el = _child_by_local(rel, "title")
                rt = _one_line(rt_el.text or "") if rt_el is not None else ""
                if e1 and e2:
                    rel_lines.append(f"- {e1} --[{rt}]--> {e2}" if rt else f"- {e1} -> {e2}")
            if rel_lines:
                lines.append("\n### 主题关联\n\n" + "\n".join(rel_lines))

        sections.append((f"画布 {s_idx}：{sheet_title}", "\n".join(lines).strip()))
    return sections, []


def extract_xmind(path: Path | str) -> Any:
    """Extract structured Markdown tree from an XMind `.xmind` file (ZEN JSON or Legacy XML)."""
    p = Path(path)
    try:
        with zipfile.ZipFile(p, "r") as zf:
            if _is_zip_encrypted(zf):
                return _fail_doc("xmind", "Encrypted .xmind archive is not supported")
            names = set(zf.namelist())
            assets = _collect_zip_assets(zf, ("resources/",))
            if "content.json" in names:
                sections, warnings = _parse_xmind_json(zf, names, p.stem)
                fmt = "xmind-zen"
            elif "content.xml" in names:
                sections, warnings = _parse_xmind_xml(zf, names)
                fmt = "xmind-xml"
            else:
                return _fail_doc("xmind", "Unrecognized .xmind archive (missing content.json and content.xml)")
    except (OSError, zipfile.BadZipFile, ValueError, RuntimeError) as exc:
        return _fail_doc("xmind", f"Failed to read .xmind file: {exc}")

    if not sections:
        return _fail_doc("xmind", "; ".join(warnings) or "No sheets found in .xmind file")
    return _make_doc(
        "xmind",
        f"{p.stem}（XMind 思维导图）",
        sections,
        warnings=warnings,
        embedded_media=assets,
        metadata={"format": fmt, "sheets": len(sections)},
    )


# -- 2. FreeMind / Freeplane (`.mm`) ---------------------------------------- #


def extract_freemind(path: Path | str) -> Any:
    """Extract structured Markdown tree from a FreeMind/Freeplane `.mm` XML file."""
    from .extract import _read_text_smart

    p = Path(path)
    try:
        raw = _read_text_smart(p)
    except OSError as exc:
        return _fail_doc("freemind", f"Failed to read .mm file: {exc}")

    root = _safe_xml_from_text(raw)
    if root is None:
        return _fail_doc("freemind", "Invalid XML in .mm file")

    id_to_text: dict[str, str] = {}
    lines: list[str] = []
    arrow_pairs: list[tuple[str, str, str]] = []
    visited: set[int] = set()

    def _walk(node: ET.Element, depth: int) -> None:
        if depth > MAX_TREE_DEPTH or len(lines) >= MAX_DIAGRAM_ITEMS:
            return
        if id(node) in visited:
            return
        visited.add(id(node))

        nid = (node.attrib.get("ID") or node.attrib.get("id") or "").strip()
        txt = _one_line(node.attrib.get("TEXT") or node.attrib.get("text") or "")
        rich_notes: list[str] = []
        for rc in _children_by_local(node, "richcontent"):
            rtype = (rc.attrib.get("TYPE") or "").upper()
            rc_text = _one_line(_strip_html(ET.tostring(rc, encoding="unicode", method="html")))
            if not rc_text:
                continue
            if rtype == "NODE" and not txt:
                txt = rc_text
            elif rtype in {"NOTE", "DETAILS"}:
                rich_notes.append(f"{'备注' if rtype == 'NOTE' else '详情'}：{rc_text}")
            elif not txt:
                txt = rc_text

        if nid and txt:
            id_to_text[nid] = txt

        extras: list[str] = []
        link = _one_line(node.attrib.get("LINK") or "")
        if link:
            extras.append(f"链接：{link}")
        attrs_list: list[str] = []
        for att in _children_by_local(node, "attribute"):
            an = _one_line(att.attrib.get("NAME") or "")
            av = _one_line(att.attrib.get("VALUE") or "")
            if an or av:
                attrs_list.append(f"{an}={av}" if (an and av) else (an or av))
        if attrs_list:
            extras.append(f"属性：{', '.join(attrs_list)}")

        indent = "  " * min(depth, 10)
        suffix = f"（{'；'.join(extras)}）" if extras else ""
        lines.append(f"{indent}- {txt or '（空节点）'}{suffix}")
        for rn in rich_notes:
            lines.append(f"{indent}  - {rn}")

        for al in _children_by_local(node, "arrowlink"):
            dest = (al.attrib.get("DESTINATION") or "").strip()
            lbl = _one_line(al.attrib.get("TEXT") or "")
            if nid and dest:
                arrow_pairs.append((nid, dest, lbl))

        for ch in _children_by_local(node, "node"):
            _walk(ch, depth + 1)

    top_nodes = _children_by_local(root, "node")
    if not top_nodes:
        return _fail_doc("freemind", "No <node> elements found in .mm file")
    for tn in top_nodes:
        _walk(tn, 0)

    rel_lines = []
    for src_id, dst_id, lbl in arrow_pairs:
        s_t = id_to_text.get(src_id, "")
        d_t = id_to_text.get(dst_id, "")
        if s_t and d_t:
            rel_lines.append(f"- {s_t} --[{lbl}]--> {d_t}" if lbl else f"- {s_t} -> {d_t}")
    if rel_lines:
        lines.append("\n### 节点关联\n\n" + "\n".join(rel_lines))

    return _make_doc(
        "freemind",
        f"{p.stem}（FreeMind 思维导图）",
        [("导图结构", "\n".join(lines).strip())],
        metadata={"node_count": len(id_to_text)},
    )


# -- 3. OPML (`.opml`) ------------------------------------------------------ #


def extract_opml(path: Path | str) -> Any:
    """Extract structured Markdown outline from an `.opml` file."""
    from .extract import _read_text_smart

    p = Path(path)
    try:
        raw = _read_text_smart(p)
    except OSError as exc:
        return _fail_doc("opml", f"Failed to read .opml file: {exc}")

    root = _safe_xml_from_text(raw)
    if root is None:
        return _fail_doc("opml", "Invalid XML in .opml file")

    head_title = ""
    head = _child_by_local(root, "head")
    if head is not None:
        t_el = _child_by_local(head, "title")
        if t_el is not None and t_el.text:
            head_title = _one_line(t_el.text)

    body = _child_by_local(root, "body")
    if body is None:
        return _fail_doc("opml", "Missing <body> in .opml file")

    lines: list[str] = []
    visited: set[int] = set()
    node_count = 0

    def _walk(outline: ET.Element, depth: int) -> None:
        nonlocal node_count
        if depth > MAX_TREE_DEPTH or len(lines) >= MAX_DIAGRAM_ITEMS:
            return
        if id(outline) in visited:
            return
        visited.add(id(outline))

        txt = _one_line(outline.attrib.get("text") or outline.attrib.get("title") or "")
        note = _one_line(
            _strip_html(
                outline.attrib.get("_note")
                or outline.attrib.get("note")
                or outline.attrib.get("description")
                or ""
            )
        )
        url = _one_line(outline.attrib.get("url") or outline.attrib.get("htmlUrl") or "")
        indent = "  " * min(depth, 10)
        suffix = f"（链接：{url}）" if url else ""
        if txt or note or url:
            lines.append(f"{indent}- {txt or '（未命名项）'}{suffix}")
            node_count += 1
            if note and note != txt:
                lines.append(f"{indent}  - 备注：{note}")
        for ch in _children_by_local(outline, "outline"):
            _walk(ch, depth + 1)

    for ol in _children_by_local(body, "outline"):
        _walk(ol, 0)

    if not lines:
        return _fail_doc("opml", "No <outline> text found in .opml file")
    doc_title = f"{head_title}（OPML 大纲）" if head_title else f"{p.stem}（OPML 大纲）"
    return _make_doc(
        "opml",
        doc_title,
        [("大纲内容", "\n".join(lines).strip())],
        metadata={"node_count": node_count, "head_title": head_title},
    )


# -- 4. MindManager (`.mmap`) ----------------------------------------------- #


def _mmap_extract_text(elem: ET.Element) -> str:
    text_el = _child_by_local(elem, "Text")
    if text_el is None:
        return ""
    plain = text_el.attrib.get("PlainText")
    if plain:
        return _one_line(plain)
    return _one_line(_strip_html(ET.tostring(text_el, encoding="unicode", method="html")))


def extract_mindmanager(path: Path | str) -> Any:
    """Extract structured Markdown tree from a MindManager `.mmap` ZIP archive."""
    p = Path(path)
    try:
        with zipfile.ZipFile(p, "r") as zf:
            if _is_zip_encrypted(zf):
                return _fail_doc("mindmanager", "Encrypted .mmap archive is not supported")
            names = zf.namelist()
            doc_member = next((n for n in names if n.lower() == "document.xml"), "")
            if not doc_member:
                doc_member = next((n for n in names if n.lower().endswith("/document.xml")), "")
            if not doc_member:
                return _fail_doc("mindmanager", "Missing Document.xml in .mmap archive")
            root = _safe_xml_from_bytes(_safe_zip_read(zf, doc_member))
    except (OSError, zipfile.BadZipFile, ValueError, RuntimeError) as exc:
        return _fail_doc("mindmanager", f"Failed to read .mmap file: {exc}")

    if root is None:
        return _fail_doc("mindmanager", "Failed to parse Document.xml in .mmap archive")

    id_to_text: dict[str, str] = {}
    lines: list[str] = []
    visited: set[int] = set()

    def _walk_topic(topic: ET.Element, depth: int, prefix: str = "") -> None:
        if depth > MAX_TREE_DEPTH or len(lines) >= MAX_DIAGRAM_ITEMS:
            return
        if id(topic) in visited:
            return
        visited.add(id(topic))

        oid = (topic.attrib.get("OId") or topic.attrib.get("ID") or "").strip()
        txt = _mmap_extract_text(topic)
        if oid and txt:
            id_to_text[oid] = txt

        extras: list[str] = []
        hl = _child_by_local(topic, "Hyperlink")
        if hl is not None:
            url = _one_line(hl.attrib.get("Url") or hl.attrib.get("URL") or "")
            if url:
                extras.append(f"链接：{url}")
        task_el = _child_by_local(topic, "Task")
        if task_el is not None:
            pct = task_el.attrib.get("TaskPercentage")
            due = task_el.attrib.get("DueDate")
            t_bits = []
            if pct:
                t_bits.append(f"进度 {pct}%")
            if due:
                t_bits.append(f"截止 {due}")
            if t_bits:
                extras.append("任务：" + " ".join(t_bits))

        indent = "  " * min(depth, 10)
        suffix = f"（{'；'.join(extras)}）" if extras else ""
        lines.append(f"{indent}- {prefix}{txt or '（空主题）'}{suffix}")

        notes_grp = _child_by_local(topic, "NotesGroup")
        if notes_grp is not None:
            for child in notes_grp.iter():
                if child is notes_grp:
                    continue
                if child.attrib.get("PlainText"):
                    nt = _one_line(child.attrib["PlainText"])
                    if nt:
                        lines.append(f"{indent}  - 备注：{nt}")
                        break
            else:
                nt = _one_line(_strip_html("".join(notes_grp.itertext())))
                if nt:
                    lines.append(f"{indent}  - 备注：{nt}")

        callouts = _child_by_local(topic, "Callouts")
        if callouts is not None:
            for co in _children_by_local(callouts, "Topic"):
                _walk_topic(co, depth + 1, prefix="[标注] ")

        sub_topics = _child_by_local(topic, "SubTopics")
        if sub_topics is not None:
            for st in _children_by_local(sub_topics, "Topic"):
                _walk_topic(st, depth + 1)

    one_topic = _child_by_local(root, "OneTopic")
    roots = _children_by_local(one_topic, "Topic") if one_topic is not None else _children_by_local(root, "Topic")
    for rt in roots:
        _walk_topic(rt, 0)

    rels_grp = _child_by_local(root, "Relationships")
    if rels_grp is not None:
        rel_lines: list[str] = []
        for rel in _children_by_local(rels_grp, "Relationship"):
            oids = [
                el.attrib.get("OIdRef") or el.attrib.get("ObjectOIdRef") or ""
                for el in _iter_by_local(rel, "Connection")
            ]
            oids = [o.strip() for o in oids if o.strip()]
            label_el = _child_by_local(rel, "Label")
            r_lbl = _mmap_extract_text(label_el) if label_el is not None else ""
            if len(oids) >= 2:
                s_t = id_to_text.get(oids[0], "")
                d_t = id_to_text.get(oids[1], "")
                if s_t and d_t:
                    rel_lines.append(f"- {s_t} --[{r_lbl}]--> {d_t}" if r_lbl else f"- {s_t} -> {d_t}")
        if rel_lines:
            lines.append("\n### 主题关联\n\n" + "\n".join(rel_lines))

    if not lines:
        return _fail_doc("mindmanager", "No topics found in .mmap file")
    return _make_doc(
        "mindmanager",
        f"{p.stem}（MindManager 思维导图）",
        [("导图结构", "\n".join(lines).strip())],
        metadata={"topic_count": len(id_to_text)},
    )


# -- 5. EdrawMind (`.emmx`) ------------------------------------------------- #


def _edraw_walk_json(node: dict[str, Any], depth: int, lines: list[str], visited: set[int]) -> None:
    if depth > MAX_TREE_DEPTH or len(lines) >= MAX_DIAGRAM_ITEMS or id(node) in visited:
        return
    visited.add(id(node))
    txt = _one_line(str(node.get("text") or node.get("title") or node.get("name") or ""))
    note = _one_line(_strip_html(str(node.get("note") or node.get("notes") or "")))
    labels = node.get("labels") or node.get("tags")
    lbl_s = ""
    if isinstance(labels, list):
        clean_l = [_one_line(str(x)) for x in labels if _one_line(str(x))]
        if clean_l:
            lbl_s = f"（标签：{', '.join(clean_l)}）"
    indent = "  " * min(depth, 10)
    if txt:
        lines.append(f"{indent}- {txt}{lbl_s}")
        if note:
            lines.append(f"{indent}  - 备注：{note}")
    for key in ("children", "subTopics", "topics", "callouts"):
        arr = node.get(key)
        if isinstance(arr, list):
            for ch in arr:
                if isinstance(ch, dict):
                    _edraw_walk_json(ch, depth + (1 if txt else 0), lines, visited)


def _edraw_extract_xml_page(root: ET.Element) -> str:
    from .extract import _local_name

    lines: list[str] = []
    id_to_text: dict[str, str] = {}
    rels: list[tuple[str, str, str]] = []
    visited: set[int] = set()

    def _node_label(el: ET.Element) -> str:
        for attr in ("Text", "text", "Title", "title", "Name", "name", "Value", "value"):
            val = el.attrib.get(attr)
            if val and _one_line(val):
                return _one_line(val)
        t_el = _first_child_by_local(el, "Text", "text", "Title")
        if t_el is not None:
            return _one_line(_strip_html("".join(t_el.itertext())))
        return ""

    def _walk(el: ET.Element, depth: int) -> None:
        if depth > MAX_TREE_DEPTH or len(lines) >= MAX_DIAGRAM_ITEMS or id(el) in visited:
            return
        tag = _local_name(el.tag).lower()
        if tag in {"relationship", "relation", "connector", "link"}:
            s_id = el.attrib.get("From") or el.attrib.get("from") or el.attrib.get("Source") or el.attrib.get("StartID") or ""
            d_id = el.attrib.get("To") or el.attrib.get("to") or el.attrib.get("Target") or el.attrib.get("EndID") or ""
            lbl = _node_label(el)
            if s_id and d_id:
                rels.append((s_id, d_id, lbl))
            return

        if tag in {"topic", "shape", "node", "callout"}:
            visited.add(id(el))
            txt = _node_label(el)
            nid = (el.attrib.get("ID") or el.attrib.get("id") or "").strip()
            if nid and txt:
                id_to_text[nid] = txt
            prefix = "[标注] " if tag == "callout" else ""
            indent = "  " * min(depth, 10)
            note_el = _first_child_by_local(el, "Note", "Notes", "note")
            note = _one_line(_strip_html("".join(note_el.itertext()))) if note_el is not None else _one_line(el.attrib.get("Note") or "")
            tags_el = _first_child_by_local(el, "Tags", "Labels")
            lbl_s = ""
            if tags_el is not None:
                t_vals = [_one_line(t.attrib.get("Text") or t.text or "") for t in tags_el if _one_line(t.attrib.get("Text") or t.text or "")]
                if t_vals:
                    lbl_s = f"（标签：{', '.join(t_vals)}）"
            if txt:
                lines.append(f"{indent}- {prefix}{txt}{lbl_s}")
                if note and note != txt:
                    lines.append(f"{indent}  - 备注：{note}")
            next_depth = depth + (1 if txt else 0)
            for ch in el:
                _walk(ch, next_depth)
        else:
            for ch in el:
                _walk(ch, depth)

    _walk(root, 0)
    rel_lines = []
    for s_id, d_id, lbl in rels:
        s_t = id_to_text.get(s_id, "")
        d_t = id_to_text.get(d_id, "")
        if s_t and d_t:
            rel_lines.append(f"- {s_t} --[{lbl}]--> {d_t}" if lbl else f"- {s_t} -> {d_t}")
    if rel_lines:
        lines.append("\n### 主题关联\n\n" + "\n".join(rel_lines))
    return "\n".join(lines).strip()


def extract_edrawmind(path: Path | str) -> Any:
    """Extract structured Markdown tree from an EdrawMind `.emmx` ZIP archive."""
    p = Path(path)
    try:
        with zipfile.ZipFile(p, "r") as zf:
            if _is_zip_encrypted(zf):
                return _fail_doc("edrawmind", "Encrypted .emmx archive is not supported")
            names = sorted(zf.namelist())
            sections: list[tuple[str, str]] = []

            json_members = [n for n in names if n.lower() in {"document.json", "content.json"} or n.lower().endswith("/document.json")]
            if json_members:
                for idx, jm in enumerate(json_members, start=1):
                    try:
                        data = json.loads(_safe_zip_read(zf, jm).decode("utf-8", errors="replace"))
                    except (ValueError, OSError):
                        continue
                    lines: list[str] = []
                    if isinstance(data, dict):
                        _edraw_walk_json(data, 0, lines, set())
                    elif isinstance(data, list):
                        for item in data:
                            if isinstance(item, dict):
                                _edraw_walk_json(item, 0, lines, set())
                    if lines:
                        sections.append((f"页面 {idx}", "\n".join(lines)))

            if not sections:
                page_xmls = [
                    n for n in names
                    if n.lower().endswith(".xml")
                    and (
                        n.lower().startswith("pages/page")
                        or n.lower() == "document/document.xml"
                        or n.lower() == "document.xml"
                    )
                ]
                if not page_xmls:
                    page_xmls = [
                        n for n in names
                        if n.lower().endswith(".xml")
                        and not n.lower().startswith(("_rels/", "docprops/", "theme/"))
                    ]
                for idx, xm in enumerate(page_xmls, start=1):
                    root = _safe_xml_from_bytes(_safe_zip_read(zf, xm))
                    if root is None:
                        continue
                    body = _edraw_extract_xml_page(root)
                    if body:
                        label = Path(xm).stem or f"页面 {idx}"
                        sections.append((f"页面 {len(sections) + 1}：{label}", body))
    except (OSError, zipfile.BadZipFile, ValueError, RuntimeError) as exc:
        return _fail_doc("edrawmind", f"Failed to read .emmx file: {exc}")

    if not sections:
        return _fail_doc("edrawmind", "No readable mind map topics found in .emmx archive (may be encrypted or unsupported version)")
    return _make_doc(
        "edrawmind",
        f"{p.stem}（亿图脑图）",
        sections,
        metadata={"pages": len(sections)},
    )


# -- 6. Microsoft Visio (`.vsdx`) ------------------------------------------- #


def _vsdx_shape_text(shape: ET.Element) -> str:
    text_el = _child_by_local(shape, "Text")
    if text_el is None:
        return ""
    parts: list[str] = []
    if text_el.text:
        parts.append(text_el.text)
    from .extract import _local_name

    for ch in text_el:
        ctag = _local_name(ch.tag)
        if ctag in {"pp", "cp"}:
            parts.append(" ")
        if ch.text:
            parts.append(ch.text)
        if ch.tail:
            parts.append(ch.tail)
    return _one_line("".join(parts))


def _resolve_vsdx_pages(zf: zipfile.ZipFile, names: set[str]) -> list[tuple[str, str]]:
    rels: dict[str, str] = {}
    rels_member = "visio/pages/_rels/pages.xml.rels"
    if rels_member in names:
        r_root = _safe_xml_from_bytes(_safe_zip_read(zf, rels_member))
        if r_root is not None:
            for rel in _iter_by_local(r_root, "Relationship"):
                rid = (rel.attrib.get("Id") or "").strip()
                tgt = (rel.attrib.get("Target") or "").strip()
                if rid and tgt:
                    if tgt.startswith("/"):
                        norm = tgt.lstrip("/")
                    else:
                        norm = posixpath.normpath(posixpath.join("visio/pages", tgt))
                    rels[rid] = norm

    pages: list[tuple[str, str]] = []
    pages_xml = "visio/pages/pages.xml"
    if pages_xml in names:
        p_root = _safe_xml_from_bytes(_safe_zip_read(zf, pages_xml))
        if p_root is not None:
            for idx, page in enumerate(_iter_by_local(p_root, "Page"), start=1):
                pname = _one_line(page.attrib.get("Name") or page.attrib.get("NameU") or f"Page {idx}")
                rel_el = _child_by_local(page, "Rel")
                rid = ""
                if rel_el is not None:
                    for k, v in rel_el.attrib.items():
                        if k.endswith("id") and v:
                            rid = v.strip()
                            break
                member = rels.get(rid, "")
                if member and member in names:
                    pages.append((pname, member))

    if not pages:
        for nm in sorted(names):
            if re.fullmatch(r"visio/pages/page\d+\.xml", nm, re.I):
                pages.append((Path(nm).stem, nm))
    return pages


def extract_vsdx(path: Path | str) -> Any:
    """Extract ordered pages, shape labels, connector flows, and media from Visio `.vsdx`."""
    p = Path(path)
    try:
        with zipfile.ZipFile(p, "r") as zf:
            if _is_zip_encrypted(zf):
                return _fail_doc("visio-vsdx", "Encrypted .vsdx archive is not supported")
            names = set(zf.namelist())
            assets = _collect_zip_assets(zf, ("visio/media/",))
            page_defs = _resolve_vsdx_pages(zf, names)
            if not page_defs:
                return _fail_doc("visio-vsdx", "No Visio page XML found in .vsdx archive")

            sections: list[tuple[str, str]] = []
            for p_idx, (pname, member) in enumerate(page_defs, start=1):
                root = _safe_xml_from_bytes(_safe_zip_read(zf, member))
                if root is None:
                    continue
                shape_labels: dict[str, str] = {}
                ordered_texts: list[str] = []
                seen_texts: set[str] = set()

                def _walk_shapes(container: ET.Element, depth: int) -> None:
                    if depth > MAX_TREE_DEPTH:
                        return
                    for sh in _children_by_local(container, "Shape"):
                        sid = (sh.attrib.get("ID") or "").strip()
                        txt = _vsdx_shape_text(sh)
                        if sid and txt:
                            shape_labels[sid] = txt
                        if txt and txt not in seen_texts:
                            seen_texts.add(txt)
                            ordered_texts.append(txt)
                        sub_shapes = _child_by_local(sh, "Shapes")
                        if sub_shapes is not None:
                            _walk_shapes(sub_shapes, depth + 1)

                top_shapes = _child_by_local(root, "Shapes")
                if top_shapes is not None:
                    _walk_shapes(top_shapes, 0)

                # Reconstruct directed connector flows (BeginX -> EndX)
                edge_endpoints: dict[str, dict[str, str]] = {}
                connects_el = _child_by_local(root, "Connects")
                if connects_el is not None:
                    for conn in _children_by_local(connects_el, "Connect"):
                        from_sheet = (conn.attrib.get("FromSheet") or "").strip()
                        from_cell = (conn.attrib.get("FromCell") or "").strip()
                        to_sheet = (conn.attrib.get("ToSheet") or "").strip()
                        if not (from_sheet and to_sheet):
                            continue
                        if from_cell == "BeginX":
                            edge_endpoints.setdefault(from_sheet, {})["begin"] = to_sheet
                        elif from_cell == "EndX":
                            edge_endpoints.setdefault(from_sheet, {})["end"] = to_sheet

                flow_lines: list[str] = []
                for conn_id, ep in edge_endpoints.items():
                    b_id = ep.get("begin", "")
                    e_id = ep.get("end", "")
                    b_lbl = shape_labels.get(b_id, "")
                    e_lbl = shape_labels.get(e_id, "")
                    c_lbl = shape_labels.get(conn_id, "")
                    if b_lbl and e_lbl:
                        flow_lines.append(f"- {b_lbl} --[{c_lbl}]--> {e_lbl}" if c_lbl else f"- {b_lbl} -> {e_lbl}")

                parts: list[str] = []
                if ordered_texts:
                    parts.append("### 图形节点文本\n\n" + "\n".join(f"- {t}" for t in ordered_texts))
                if flow_lines:
                    parts.append("### 连接流程\n\n" + "\n".join(flow_lines))
                sections.append((f"页面 {p_idx}：{pname}", "\n\n".join(parts)))
    except (OSError, zipfile.BadZipFile, ValueError, RuntimeError) as exc:
        return _fail_doc("visio-vsdx", f"Failed to read .vsdx file: {exc}")

    if not sections:
        return _fail_doc("visio-vsdx", "No readable shapes found in .vsdx file")
    return _make_doc(
        "visio-vsdx",
        f"{p.stem}（Visio 流程图）",
        sections,
        embedded_media=assets,
        metadata={"pages": len(sections)},
    )


# -- 7. draw.io / diagrams.net (`.drawio`) ---------------------------------- #


def _decode_drawio_diagram(diagram: ET.Element) -> ET.Element | None:
    model = _child_by_local(diagram, "mxGraphModel")
    if model is not None:
        return model
    payload = re.sub(r"\s+", "", "".join(diagram.itertext()))
    if not payload:
        return None
    if payload.lstrip().startswith("<"):
        return _safe_xml_from_text(payload)
    try:
        raw = base64.b64decode(payload)
    except (ValueError, TypeError):
        return None
    xml_bytes: bytes | None = None
    for wbits in (-15, 15, 47):
        try:
            xml_bytes = zlib.decompress(raw, wbits)
            break
        except zlib.error:
            continue
    if xml_bytes is None:
        return None
    try:
        decoded = urllib.parse.unquote(xml_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return None
    return _safe_xml_from_text(decoded)


def _extract_drawio_model(model: ET.Element) -> str:
    from .extract import _local_name

    nodes: dict[str, str] = {}
    node_notes: list[tuple[str, str]] = []
    edges: list[tuple[str, str, str]] = []
    edge_labels_by_parent: dict[str, list[str]] = {}

    # Inspect mxCell directly and wrapped in <object> / <UserObject>
    root_el = _child_by_local(model, "root")
    if root_el is None:
        root_el = model
    for el in root_el:
        etag = _local_name(el.tag)
        if etag in {"object", "UserObject"}:
            cell = _child_by_local(el, "mxCell")
            cid = (el.attrib.get("id") or "").strip()
            raw_lbl = el.attrib.get("label") or el.attrib.get("value") or ""
            tooltip = _one_line(_strip_html(el.attrib.get("tooltip") or ""))
            link = _one_line(el.attrib.get("link") or "")
            extra_props = []
            if tooltip:
                extra_props.append(f"说明：{tooltip}")
            if link:
                extra_props.append(f"链接：{link}")
            for ak, av in el.attrib.items():
                if ak not in {"id", "label", "value", "tooltip", "link", "placeholders", "tags"} and _one_line(av):
                    extra_props.append(f"{ak}={_one_line(av)}")
            if cell is None:
                continue
        elif etag == "mxCell":
            cell = el
            cid = (cell.attrib.get("id") or "").strip()
            raw_lbl = cell.attrib.get("value") or ""
            extra_props = []
        else:
            continue

        lbl = _one_line(_strip_html(raw_lbl))
        is_vertex = cell.attrib.get("vertex") == "1"
        is_edge = cell.attrib.get("edge") == "1"
        style = (cell.attrib.get("style") or "").lower()
        parent_id = (cell.attrib.get("parent") or "").strip()

        if is_edge:
            src = (cell.attrib.get("source") or "").strip()
            tgt = (cell.attrib.get("target") or "").strip()
            if src and tgt:
                edges.append((src, tgt, lbl))
            continue

        if "edgelabel" in style and parent_id and lbl:
            edge_labels_by_parent.setdefault(parent_id, []).append(lbl)
            continue

        if is_vertex and cid:
            if lbl:
                nodes[cid] = lbl
            if lbl and extra_props:
                node_notes.append((lbl, "；".join(extra_props)))
        elif not is_vertex and not is_edge and lbl and cid not in {"0", "1"}:
            nodes[cid] = lbl

    # Backfill edge labels attached as separate edgeLabel mxCells
    cell_id_for_edge: list[str] = []
    for el in root_el:
        etag = _local_name(el.tag)
        if etag in {"object", "UserObject"}:
            cell = _child_by_local(el, "mxCell")
            cid = (el.attrib.get("id") or "").strip()
        elif etag == "mxCell":
            cell = el
            cid = (cell.attrib.get("id") or "").strip()
        else:
            continue
        if cell is not None and cell.attrib.get("edge") == "1":
            if cell.attrib.get("source") and cell.attrib.get("target"):
                cell_id_for_edge.append(cid)

    flow_lines: list[str] = []
    for idx, (src, tgt, lbl) in enumerate(edges):
        s_t = nodes.get(src, "")
        d_t = nodes.get(tgt, "")
        eff_lbl = lbl
        if not eff_lbl and idx < len(cell_id_for_edge):
            attached = edge_labels_by_parent.get(cell_id_for_edge[idx], [])
            if attached:
                eff_lbl = " / ".join(attached)
        if s_t and d_t:
            flow_lines.append(f"- {s_t} --[{eff_lbl}]--> {d_t}" if eff_lbl else f"- {s_t} -> {d_t}")

    parts: list[str] = []
    if nodes:
        seen: set[str] = set()
        node_lines: list[str] = []
        note_map = dict(node_notes)
        for lbl in nodes.values():
            if lbl in seen:
                continue
            seen.add(lbl)
            extra = note_map.get(lbl, "")
            node_lines.append(f"- {lbl}（{extra}）" if extra else f"- {lbl}")
        parts.append("### 图形节点\n\n" + "\n".join(node_lines))
    if flow_lines:
        parts.append("### 连接流程\n\n" + "\n".join(flow_lines))
    return "\n\n".join(parts)


def extract_drawio(path: Path | str) -> Any:
    """Extract structured Markdown tabs, nodes, and edges from a `.drawio` file."""
    from .extract import _local_name, _read_text_smart

    p = Path(path)
    try:
        raw = _read_text_smart(p)
    except OSError as exc:
        return _fail_doc("drawio", f"Failed to read .drawio file: {exc}")

    root = _safe_xml_from_text(raw)
    if root is None:
        return _fail_doc("drawio", "Invalid XML in .drawio file")

    sections: list[tuple[str, str]] = []
    rtag = _local_name(root.tag)
    if rtag == "mxGraphModel":
        body = _extract_drawio_model(root)
        if body:
            sections.append(("画布 1", body))
    else:
        diagrams = _children_by_local(root, "diagram")
        for idx, diag in enumerate(diagrams, start=1):
            dname = _one_line(diag.attrib.get("name") or f"画布 {idx}")
            model = _decode_drawio_diagram(diag)
            if model is None:
                continue
            body = _extract_drawio_model(model)
            if body:
                sections.append((f"画布 {idx}：{dname}", body))

    if not sections:
        return _fail_doc("drawio", "No readable graph content found in .drawio file")
    return _make_doc(
        "drawio",
        f"{p.stem}（draw.io 流程图）",
        sections,
        metadata={"tabs": len(sections)},
    )
