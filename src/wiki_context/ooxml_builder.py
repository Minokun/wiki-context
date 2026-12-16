"""Pure-stdlib OOXML document builder (`.docx`, `.xlsx`, `.pptx`) with zero external dependencies.

All generated packages pass ``zipfile.testzip() is None`` and round-trip cleanly
through :func:`wiki_context.extract.extract_document`.
"""

from __future__ import annotations

import io
import math
import re
import struct
import time
import zipfile
from pathlib import Path
from typing import Any, Sequence
from xml.sax.saxutils import escape as _xml_escape

from .ooxml_patch import optional_office_available

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_INLINE_TOKEN_RE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\)|(?<!\*)\*[^*\n]+\*(?!\*))")


def _safe_xml(text: Any) -> str:
    return _xml_escape(_XML_ILLEGAL_RE.sub("", str(text if text is not None else "")))


def _safe_attr(text: Any) -> str:
    return _safe_xml(text).replace('"', "&quot;").replace("'", "&apos;")


def _format_citation_line(idx: int, cit: dict[str, Any]) -> str:
    vname = str(cit.get("vault_name") or cit.get("vault_id") or "").strip()
    src = str(cit.get("source") or "").strip()
    heading = str(cit.get("heading") or "").strip()
    page_num = cit.get("page_num")
    ls = cit.get("line_start")
    le = cit.get("line_end")
    loc_parts: list[str] = []
    if isinstance(page_num, int):
        loc_parts.append(f"P.{page_num + 1}")
    if isinstance(ls, int) and ls > 0:
        loc_parts.append(f"L{ls}-{le}" if isinstance(le, int) and le >= ls else f"L{ls}")
    loc = f"（{' · '.join(loc_parts)}）" if loc_parts else ""
    prefix = f"「{vname}」" if vname else ""
    title_part = f" — {heading}" if heading and heading != src else ""
    return f"[{idx}] {prefix}{src}{loc}{title_part}"


def build_markdown_report(
    *,
    title: str,
    question: str = "",
    markdown: str,
    citations: list[dict[str, Any]] | None = None,
) -> str:
    """Assemble a standalone Markdown research report with structured reference appendix."""
    clean_title = (title or question[:48] or "深度研究报告").strip()
    body = (markdown or "").strip()
    generated_at = time.strftime("%Y-%m-%d %H:%M:%S")

    parts = [f"# {clean_title}", "", f"> 生成时间：{generated_at}"]
    if question and question.strip() != clean_title:
        parts.append(f"> 研究问题：{question.strip()}")
    parts.extend(["", body])

    cits = [c for c in (citations or []) if isinstance(c, dict)]
    if cits and "## 参考来源" not in body and "## 引用来源" not in body:
        parts.extend(["", "## 参考来源", ""])
        for i, c in enumerate(cits, start=1):
            raw_n = c.get("n") if c.get("n") is not None else c.get("num")
            try:
                num = int(raw_n) if raw_n is not None else i
            except (TypeError, ValueError):
                num = i
            parts.append(f"- {_format_citation_line(num, c)}")

    return "\n".join(parts).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Pure-stdlib OOXML .docx builder
# ---------------------------------------------------------------------------

_DOCX_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Microsoft YaHei"/>
        <w:sz w:val="21"/>
        <w:szCs w:val="21"/>
        <w:color w:val="1F2937"/>
      </w:rPr>
    </w:rPrDefault>
    <w:pPrDefault>
      <w:pPr>
        <w:spacing w:after="120" w:line="300" w:lineRule="auto"/>
      </w:pPr>
    </w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:pPr><w:spacing w:before="280" w:after="140"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="34"/><w:color w:val="111827"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/>
    <w:pPr><w:spacing w:before="240" w:after="100"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="28"/><w:color w:val="1E3A8A"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/>
    <w:pPr><w:spacing w:before="180" w:after="80"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="24"/><w:color w:val="1F2937"/></w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading4">
    <w:name w:val="heading 4"/>
    <w:pPr><w:spacing w:before="140" w:after="60"/></w:pPr>
    <w:rPr><w:b/><w:sz w:val="22"/><w:color w:val="374151"/></w:rPr>
  </w:style>
</w:styles>"""

_DOCX_ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""


def _inline_runs_xml(
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    color: str | None = None,
) -> str:
    runs: list[str] = []
    for part in _INLINE_TOKEN_RE.split(text):
        if not part:
            continue
        rpr_parts: list[str] = []
        txt = part
        tok_bold = bold
        tok_italic = italic
        tok_color = color
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            txt = part[2:-2]
            tok_bold = True
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            txt = part[1:-1]
            rpr_parts.append('<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/>')
            rpr_parts.append('<w:shd w:val="clear" w:color="auto" w:fill="F3F4F6"/>')
        elif part.startswith("[") and "](" in part and part.endswith(")"):
            m_lnk = re.match(r"^\[([^\]]+)\]\(([^)]+)\)$", part)
            if m_lnk:
                txt = m_lnk.group(1)
                if not tok_color:
                    tok_color = "2563EB"
                rpr_parts.append('<w:u w:val="single"/>')
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            txt = part[1:-1]
            tok_italic = True

        if tok_bold:
            rpr_parts.append("<w:b/>")
        if tok_italic:
            rpr_parts.append("<w:i/>")
        if tok_color:
            rpr_parts.append(f'<w:color w:val="{tok_color}"/>')
        rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""
        runs.append(f'<w:r>{rpr}<w:t xml:space="preserve">{_safe_xml(txt)}</w:t></w:r>')
    return "".join(runs) or "<w:r><w:t></w:t></w:r>"


def _docx_paragraph_xml(
    text: str,
    *,
    style: str | None = None,
    indent_left: int = 0,
    quote: bool = False,
    code_block: bool = False,
) -> str:
    ppr_parts: list[str] = []
    if style:
        ppr_parts.append(f'<w:pStyle w:val="{style}"/>')
    if indent_left > 0:
        ppr_parts.append(f'<w:ind w:left="{indent_left}"/>')
    if quote:
        ppr_parts.append(
            '<w:pBdr><w:left w:val="single" w:sz="18" w:space="8" w:color="3B82F6"/></w:pBdr>'
            '<w:shd w:val="clear" w:color="auto" w:fill="F8FAFC"/>'
            '<w:ind w:left="240"/>'
        )
    if code_block:
        ppr_parts.append(
            '<w:shd w:val="clear" w:color="auto" w:fill="F3F4F6"/>'
            '<w:spacing w:before="40" w:after="40" w:line="240" w:lineRule="auto"/>'
        )
        runs = (
            '<w:r><w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:sz w:val="19"/></w:rPr>'
            f'<w:t xml:space="preserve">{_safe_xml(text)}</w:t></w:r>'
        )
    else:
        runs = _inline_runs_xml(text, color="4B5563" if quote else None)
    ppr = f"<w:pPr>{''.join(ppr_parts)}</w:pPr>" if ppr_parts else ""
    return f"<w:p>{ppr}{runs}</w:p>"


def _docx_table_xml(rows: Sequence[Sequence[str]]) -> str:
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    trs: list[str] = []
    for r_idx, row in enumerate(rows):
        padded = list(row) + [""] * (ncols - len(row))
        tcs: list[str] = []
        for cell in padded:
            shd = '<w:shd w:val="clear" w:color="auto" w:fill="EFF6FF"/>' if r_idx == 0 else ""
            cell_runs = _inline_runs_xml(str(cell), bold=(r_idx == 0))
            tcs.append(
                f'<w:tc><w:tcPr>{shd}<w:tcMar><w:top w:w="80" w:type="dxa"/><w:bottom w:w="80" w:type="dxa"/>'
                f'<w:left w:w="120" w:type="dxa"/><w:right w:w="120" w:type="dxa"/></w:tcMar></w:tcPr>'
                f'<w:p><w:pPr><w:spacing w:after="40"/></w:pPr>{cell_runs}</w:p></w:tc>'
            )
        trs.append(f"<w:tr>{''.join(tcs)}</w:tr>")
    return (
        "<w:tbl><w:tblPr>"
        '<w:tblW w:w="5000" w:type="pct"/>'
        "<w:tblBorders>"
        '<w:top w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
        '<w:left w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
        '<w:right w:val="single" w:sz="4" w:space="0" w:color="D1D5DB"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E5E7EB"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="E5E7EB"/>'
        "</w:tblBorders>"
        f"</w:tblPr>{''.join(trs)}</w:tbl>"
    )


def _markdown_to_word_blocks(md_text: str) -> list[str]:
    blocks: list[str] = []
    lines = (md_text or "").splitlines()
    i = 0
    in_code = False
    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()

        if stripped.startswith("```"):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            blocks.append(_docx_paragraph_xml(ln, code_block=True))
            i += 1
            continue

        if not stripped:
            i += 1
            continue

        if "|" in stripped and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:-]+\|[\s|:-]*\s*$", lines[i + 1]):
            table_rows: list[list[str]] = []
            while i < len(lines) and "|" in lines[i]:
                raw_row = lines[i].strip()
                if re.match(r"^\|?[\s:-]+\|[\s|:-]*$", raw_row):
                    i += 1
                    continue
                inner = raw_row[1:] if raw_row.startswith("|") else raw_row
                if inner.endswith("|") and not inner.endswith("\\|"):
                    inner = inner[:-1]
                cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", inner)]
                table_rows.append(cells)
                i += 1
            if table_rows:
                blocks.append(_docx_table_xml(table_rows))
            continue

        if re.match(r"^[-*_]{3,}$", stripped):
            blocks.append(
                '<w:p><w:pPr><w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="D1D5DB"/></w:pBdr>'
                '<w:spacing w:before="80" w:after="120"/></w:pPr><w:r><w:t></w:t></w:r></w:p>'
            )
            i += 1
            continue

        m_h = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if m_h:
            lvl = min(len(m_h.group(1)), 4)
            blocks.append(_docx_paragraph_xml(m_h.group(2).strip(), style=f"Heading{lvl}"))
            i += 1
            continue

        if stripped.startswith(">"):
            blocks.append(_docx_paragraph_xml(stripped.lstrip(">").strip(), quote=True))
            i += 1
            continue

        m_ul = re.match(r"^[-*+]\s+(.*)$", stripped)
        if m_ul:
            blocks.append(_docx_paragraph_xml(f"• {m_ul.group(1).strip()}", indent_left=320))
            i += 1
            continue

        m_ol = re.match(r"^(\d+\.)\s+(.*)$", stripped)
        if m_ol:
            blocks.append(_docx_paragraph_xml(f"{m_ol.group(1)} {m_ol.group(2).strip()}", indent_left=320))
            i += 1
            continue

        blocks.append(_docx_paragraph_xml(stripped))
        i += 1
    return blocks


def _probe_image_dimensions(data: bytes) -> tuple[int, int, str]:
    """Return ``(width_px, height_px, ext)`` for PNG/JPEG payloads with safe fallbacks."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        try:
            w, h = struct.unpack(">II", data[16:24])
            if w > 0 and h > 0:
                return w, h, "png"
        except struct.error:
            pass
        return 800, 500, "png"

    if data.startswith(b"\xff\xd8"):
        idx = 2
        n = len(data)
        while idx + 4 < n:
            if data[idx] != 0xFF:
                break
            marker = data[idx + 1]
            idx += 2
            if marker in {0xD8, 0xD9, 0x01} or 0xD0 <= marker <= 0xD7:
                continue
            if idx + 2 > n:
                break
            seg_len = struct.unpack(">H", data[idx:idx + 2])[0]
            if seg_len < 2 or idx + seg_len > n:
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3} and seg_len >= 7:
                h, w = struct.unpack(">HH", data[idx + 3:idx + 7])
                if w > 0 and h > 0:
                    return w, h, "jpg"
                break
            idx += seg_len
        return 800, 500, "jpg"

    return 800, 500, "png"


def _compute_image_emus(width_px: int, height_px: int) -> tuple[int, int]:
    max_cx = 5_200_000  # ~5.7 inches inside A4 margins
    emu_per_px = 9525
    cx = max(914_400, width_px * emu_per_px)
    cy = max(685_800, height_px * emu_per_px)
    if cx > max_cx:
        scale = max_cx / float(cx)
        cx = max_cx
        cy = max(300_000, int(cy * scale))
    return cx, cy


def _docx_image_paragraph_xml(rel_id: str, doc_pr_id: int, name: str, cx: int, cy: int) -> str:
    safe_name = _safe_attr(name)
    return (
        "<w:p><w:r><w:drawing>"
        '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        '<wp:effectExtent l="0" t="0" r="0" b="0"/>'
        f'<wp:docPr id="{doc_pr_id}" name="{safe_name}"/>'
        "<wp:cNvGraphicFramePr>"
        '<a:graphicFrameLocks noChangeAspect="1"/>'
        "</wp:cNvGraphicFramePr>"
        "<a:graphic>"
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        "<pic:pic>"
        "<pic:nvPicPr>"
        f'<pic:cNvPr id="{doc_pr_id}" name="{safe_name}"/>'
        "<pic:cNvPicPr/>"
        "</pic:nvPicPr>"
        "<pic:blipFill>"
        f'<a:blip r:embed="{_safe_attr(rel_id)}"/>'
        "<a:stretch><a:fillRect/></a:stretch>"
        "</pic:blipFill>"
        "<pic:spPr>"
        f'<a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        "</pic:spPr>"
        "</pic:pic>"
        "</a:graphicData>"
        "</a:graphic>"
        "</wp:inline>"
        "</w:drawing></w:r></w:p>"
    )


def build_docx(
    *,
    title: str = "",
    question: str = "",
    markdown: str = "",
    blocks: Sequence[dict[str, Any]] | None = None,
    images: Sequence[dict[str, Any]] | None = None,
    citations: list[dict[str, Any]] | None = None,
    include_report_header: bool = True,
) -> bytes:
    """Build a valid OOXML ``.docx`` archive with headings, paragraphs, tables, embedded images & citations."""
    body_xml_parts: list[str] = []

    if markdown or (title and not blocks):
        if include_report_header:
            full_md = build_markdown_report(
                title=title,
                question=question,
                markdown=markdown,
                citations=citations,
            )
        else:
            full_md = markdown
        body_xml_parts.extend(_markdown_to_word_blocks(full_md))
    elif title:
        body_xml_parts.append(_docx_paragraph_xml(title, style="Heading1"))

    media_entries: list[tuple[str, bytes, str, str]] = []  # (zip_name, data, ext, rid)
    media_exts_used: set[str] = set()
    next_rid = 2
    next_doc_pr = 1

    def _register_image(img_item: dict[str, Any]) -> str:
        nonlocal next_rid, next_doc_pr
        raw_data = img_item.get("data")
        if raw_data is None and img_item.get("path"):
            raw_data = Path(img_item["path"]).read_bytes()
        if not isinstance(raw_data, (bytes, bytearray)) or not raw_data:
            raise ValueError("Image entry requires non-empty 'data' bytes or 'path'")
        data_bytes = bytes(raw_data)
        w_px, h_px, inferred_ext = _probe_image_dimensions(data_bytes)
        ext = str(img_item.get("ext") or Path(str(img_item.get("filename") or "")).suffix or inferred_ext).lower().lstrip(".")
        if ext == "jpeg":
            ext = "jpg"
        if ext not in {"png", "jpg"}:
            ext = inferred_ext
        media_exts_used.add(ext)
        idx = len(media_entries) + 1
        fname = f"image{idx}.{ext}"
        rid = f"rId{next_rid}"
        next_rid += 1
        doc_pr = next_doc_pr
        next_doc_pr += 1
        media_entries.append((f"word/media/{fname}", data_bytes, ext, rid))
        cx, cy = _compute_image_emus(w_px, h_px)
        out_xml = _docx_image_paragraph_xml(rid, doc_pr, fname, cx, cy)
        caption = str(img_item.get("caption") or "").strip()
        if caption:
            out_xml += _docx_paragraph_xml(caption, quote=True)
        return out_xml

    if blocks:
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "paragraph").lower()
            text = str(blk.get("text") or "")
            if btype in {"heading", "title"}:
                lvl = max(1, min(4, int(blk.get("level") or 1)))
                body_xml_parts.append(_docx_paragraph_xml(text, style=f"Heading{lvl}"))
            elif btype == "table":
                rows = blk.get("rows") or []
                if rows:
                    body_xml_parts.append(_docx_table_xml([[str(c) for c in r] for r in rows]))
            elif btype == "quote":
                body_xml_parts.append(_docx_paragraph_xml(text, quote=True))
            elif btype == "code":
                for ln in text.splitlines() or [""]:
                    body_xml_parts.append(_docx_paragraph_xml(ln, code_block=True))
            elif btype == "list":
                items = blk.get("items") or text.splitlines()
                for it in items:
                    if str(it).strip():
                        body_xml_parts.append(_docx_paragraph_xml(f"• {str(it).strip()}", indent_left=320))
            elif btype == "image":
                body_xml_parts.append(_register_image(blk))
            else:
                if text.strip():
                    body_xml_parts.append(_docx_paragraph_xml(text))

    for img in images or ():
        if isinstance(img, dict):
            body_xml_parts.append(_register_image(img))

    if blocks and citations:
        cits = [c for c in citations if isinstance(c, dict)]
        if cits:
            body_xml_parts.append(_docx_paragraph_xml("参考来源", style="Heading2"))
            for i, c in enumerate(cits, start=1):
                raw_n = c.get("n") if c.get("n") is not None else c.get("num")
                try:
                    num = int(raw_n) if raw_n is not None else i
                except (TypeError, ValueError):
                    num = i
                body_xml_parts.append(_docx_paragraph_xml(f"• {_format_citation_line(num, c)}", indent_left=320))

    doc_rels = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    ]
    for zip_name, _data, _ext, rid in media_entries:
        rel_target = zip_name.removeprefix("word/")
        doc_rels.append(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="{_safe_attr(rel_target)}"/>'
        )
    doc_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(doc_rels)
        + "</Relationships>"
    )

    ct_defaults = [
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
    ]
    if "png" in media_exts_used:
        ct_defaults.append('<Default Extension="png" ContentType="image/png"/>')
    if "jpg" in media_exts_used:
        ct_defaults.append('<Default Extension="jpg" ContentType="image/jpeg"/>')
        ct_defaults.append('<Default Extension="jpeg" ContentType="image/jpeg"/>')

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        + "".join(ct_defaults)
        + '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        + '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        + "</Types>"
    )

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f"<w:body>{''.join(body_xml_parts)}"
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr>'
        "</w:body></w:document>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", _DOCX_ROOT_RELS_XML.encode("utf-8"))
        zf.writestr("word/_rels/document.xml.rels", doc_rels_xml.encode("utf-8"))
        zf.writestr("word/styles.xml", _DOCX_STYLES_XML.encode("utf-8"))
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        for zip_name, data_bytes, _ext, _rid in media_entries:
            zf.writestr(zip_name, data_bytes)
    return buf.getvalue()


def build_docx_report(
    *,
    title: str,
    question: str = "",
    markdown: str,
    citations: list[dict[str, Any]] | None = None,
    images: Sequence[dict[str, Any]] | None = None,
) -> bytes:
    """Backwards-compatible wrapper building an OOXML ``.docx`` report."""
    return build_docx(
        title=title,
        question=question,
        markdown=markdown,
        images=images,
        citations=citations,
        include_report_header=True,
    )


# ---------------------------------------------------------------------------
# Pure-stdlib OOXML .xlsx builder
# ---------------------------------------------------------------------------

_XLSX_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="2">
    <font><sz val="11"/><name val="Calibri"/></font>
    <font><b/><sz val="11"/><color rgb="FF111827"/><name val="Calibri"/></font>
  </fonts>
  <fills count="3">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFEFF6FF"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD1D5DB"/></left>
      <right style="thin"><color rgb="FFD1D5DB"/></right>
      <top style="thin"><color rgb="FFD1D5DB"/></top>
      <bottom style="thin"><color rgb="FFD1D5DB"/></bottom>
      <diagonal/>
    </border>
  </borders>
  <cellStyleXfs count="1">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>
  </cellStyleXfs>
  <cellXfs count="2">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">
      <alignment wrapText="1" vertical="center"/>
    </xf>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">
      <alignment wrapText="1" vertical="center"/>
    </xf>
  </cellXfs>
  <cellStyles count="1">
    <cellStyle name="Normal" xfId="0" builtinId="0"/>
  </cellStyles>
</styleSheet>"""

_XLSX_ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""


def _col_letter(idx_0: int) -> str:
    n = idx_0 + 1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _sanitize_sheet_name(raw_name: str, existing_lower: set[str], fallback_idx: int) -> str:
    cleaned = re.sub(r"[\[\]:*?/\\]", "_", str(raw_name or "")).strip().strip("'")
    if not cleaned:
        cleaned = f"Sheet{fallback_idx}"
    base = cleaned[:31]
    cand = base
    suffix_n = 2
    while cand.lower() in existing_lower:
        suf = f"_{suffix_n}"
        cand = base[: 31 - len(suf)] + suf
        suffix_n += 1
    existing_lower.add(cand.lower())
    return cand


def _display_width(val: Any) -> float:
    s = str(val if val is not None else "")
    w = 0.0
    for ch in s:
        w += 2.0 if ord(ch) > 127 else 1.0
    return w


def _estimate_wrapped_lines(val: Any, units_per_line: float) -> int:
    """Estimate rendered line count using display width (CJK=2, ASCII=1)."""
    txt = str(val if val is not None else "")
    if not txt:
        return 1
    cap = max(1.0, float(units_per_line))
    total = 0
    for seg in txt.split("\n"):
        total += max(1, math.ceil(_display_width(seg) / cap))
    return max(1, total)


_XLSX_NUMBER_FORMAT_ALIASES: dict[str, str] = {
    "percent": "0.0%",
    "percentage": "0.0%",
    "currency": "¥#,##0.00",
    "cny": "¥#,##0.00",
    "usd": "$#,##0.00",
    "integer": "#,##0",
    "int": "#,##0",
    "decimal": "#,##0.00",
    "float": "#,##0.00",
    "date": "yyyy-mm-dd",
}


def _resolve_number_format(fmt: Any) -> str:
    s = str(fmt or "").strip()
    return _XLSX_NUMBER_FORMAT_ALIASES.get(s.lower(), s)


def _sheet_needs_openpyxl(sheets: Sequence[dict[str, Any]]) -> bool:
    return any(
        isinstance(sh, dict)
        and (
            bool(sh.get("charts"))
            or bool(sh.get("conditional_formats"))
            or bool(sh.get("number_formats"))
        )
        for sh in sheets
    )


def _ensure_workbook_full_calc(raw_bytes: bytes) -> bytes:
    """Guarantee ``xl/workbook.xml`` declares ``fullCalcOnLoad="1"`` after openpyxl save."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zin:
        if "xl/workbook.xml" not in zin.namelist():
            return raw_bytes
        wb_xml = zin.read("xl/workbook.xml").decode("utf-8", errors="replace")
        if 'fullCalcOnLoad="1"' in wb_xml:
            return raw_bytes
        if "<calcPr" in wb_xml:
            wb_xml = re.sub(
                r"<calcPr\b([^/>]*)(/?)>",
                lambda m: f'<calcPr{m.group(1)} fullCalcOnLoad="1"{m.group(2)}>',
                wb_xml,
                count=1,
            )
        else:
            wb_xml = wb_xml.replace("</workbook>", '<calcPr fullCalcOnLoad="1"/></workbook>', 1)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                payload = wb_xml.encode("utf-8") if info.filename == "xl/workbook.xml" else zin.read(info.filename)
                zout.writestr(info.filename, payload, compress_type=info.compress_type)
        return out.getvalue()


def _build_xlsx_openpyxl(*, sheets: Sequence[dict[str, Any]]) -> bytes:
    """Optional Track-B ``openpyxl`` builder supporting charts, conditional formatting & number formats."""
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.formatting.rule import CellIsRule, ColorScaleRule, DataBarRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import column_index_from_string, get_column_letter
    from openpyxl.utils.cell import range_boundaries

    wb = Workbook()
    default_ws = wb.active
    wb.remove(default_ws)
    wb.calculation.fullCalcOnLoad = True

    thin_side = Side(style="thin", color="D1D5DB")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    body_font = Font(name="Calibri", size=11, color="1F2937")
    hdr_font = Font(name="Calibri", size=11, bold=True, color="111827")
    hdr_fill = PatternFill(fill_type="solid", fgColor="EFF6FF")
    cell_align = Alignment(wrap_text=True, vertical="center")

    seen_names_lower: set[str] = set()
    for s_idx, sh in enumerate(sheets, start=1):
        if not isinstance(sh, dict):
            raise ValueError(f"Sheet at index {s_idx - 1} must be a dict")
        sname = _sanitize_sheet_name(str(sh.get("name") or f"Sheet{s_idx}"), seen_names_lower, s_idx)
        ws = wb.create_sheet(title=sname)

        headers = [str(h) for h in (sh.get("headers") or [])]
        raw_rows = [list(r) for r in (sh.get("rows") or [])]
        freeze_top = bool(sh.get("freeze_top_row", True))
        merges = [str(m).strip() for m in (sh.get("merges") or []) if str(m).strip()]

        all_rows: list[tuple[bool, list[Any]]] = []
        if headers:
            all_rows.append((True, headers))
        for r in raw_rows:
            all_rows.append((False, r))

        max_cols = max((len(r) for _, r in all_rows), default=0)
        col_max_lens = [8.0] * max_cols
        for _, r in all_rows:
            for c_i, val in enumerate(r):
                if val is not None:
                    col_max_lens[c_i] = max(col_max_lens[c_i], _display_width(val))

        explicit_widths = sh.get("col_widths")
        col_widths: list[float] = []
        for c_i in range(max_cols):
            width = min(50.0, max(10.0, col_max_lens[c_i] + 3.0))
            if isinstance(explicit_widths, (list, tuple)) and c_i < len(explicit_widths):
                width = max(4.0, float(explicit_widths[c_i]))
            elif isinstance(explicit_widths, dict):
                if c_i in explicit_widths:
                    width = max(4.0, float(explicit_widths[c_i]))
                elif str(c_i) in explicit_widths:
                    width = max(4.0, float(explicit_widths[str(c_i)]))
            col_widths.append(width)
            ws.column_dimensions[get_column_letter(c_i + 1)].width = round(width, 2)

        for r_idx, (is_header, row_vals) in enumerate(all_rows, start=1):
            max_lines = 1
            for c_i, val in enumerate(row_vals):
                if val is None:
                    continue
                cell = ws.cell(row=r_idx, column=c_i + 1, value=val)
                cell.border = cell_border
                cell.alignment = cell_align
                if is_header:
                    cell.font = hdr_font
                    cell.fill = hdr_fill
                else:
                    cell.font = body_font
                if isinstance(val, str) and not (val.startswith("=") and len(val) > 1):
                    col_w = col_widths[c_i] if c_i < len(col_widths) else 12.0
                    max_lines = max(max_lines, _estimate_wrapped_lines(val, max(6.0, col_w - 2.0)))
            if is_header or max_lines > 1:
                ws.row_dimensions[r_idx].height = round(
                    min(180.0, max(22.0 if is_header else 18.0, max_lines * 15.0 + 6.0)),
                    1,
                )

        if freeze_top and all_rows:
            ws.freeze_panes = "A2"

        for m in merges:
            try:
                ws.merge_cells(m)
            except ValueError:
                pass

        data_start_row = 2 if headers else 1
        last_row = max(data_start_row, len(all_rows))

        # Apply adaptive number formats (by column letter, 0-based index, header name, or cell coordinate)
        num_fmts = sh.get("number_formats")
        if isinstance(num_fmts, dict) and all_rows:
            header_to_col = {str(h): idx + 1 for idx, h in enumerate(headers)}
            for key, raw_fmt in num_fmts.items():
                fmt_code = _resolve_number_format(raw_fmt)
                if not fmt_code:
                    continue
                k_str = str(key).strip()
                if re.fullmatch(r"[A-Za-z]{1,3}\d+", k_str):
                    ws[k_str.upper()].number_format = fmt_code
                    continue
                target_col: int | None = None
                if isinstance(key, int) or k_str.isdigit():
                    target_col = int(k_str) + 1
                elif k_str in header_to_col:
                    target_col = header_to_col[k_str]
                elif re.fullmatch(r"[A-Za-z]{1,3}", k_str):
                    target_col = column_index_from_string(k_str.upper())
                if target_col is not None and 1 <= target_col <= max(1, max_cols):
                    for rr in range(data_start_row, last_row + 1):
                        ws.cell(row=rr, column=target_col).number_format = fmt_code

        # Apply conditional formatting rules
        cond_fmts = sh.get("conditional_formats")
        if isinstance(cond_fmts, list) and all_rows:
            for cf in cond_fmts:
                if not isinstance(cf, dict):
                    continue
                cf_range = str(cf.get("range") or "").strip()
                if not cf_range and cf.get("col") is not None:
                    c_raw = str(cf["col"]).strip()
                    col_l = get_column_letter(int(c_raw) + 1) if c_raw.isdigit() else c_raw.upper()
                    cf_range = f"{col_l}{data_start_row}:{col_l}{last_row}"
                if not cf_range:
                    continue
                cf_type = str(cf.get("type") or "data_bar").strip().lower()
                if cf_type == "data_bar":
                    color_hex = str(cf.get("color") or "2563EB").lstrip("#") or "2563EB"
                    ws.conditional_formatting.add(
                        cf_range,
                        DataBarRule(start_type="min", end_type="max", color=color_hex),
                    )
                elif cf_type == "color_scale":
                    low_c = str(cf.get("start_color") or "DC2626").lstrip("#")
                    mid_c = str(cf.get("mid_color") or "FACC15").lstrip("#")
                    high_c = str(cf.get("end_color") or "16A34A").lstrip("#")
                    if cf.get("two_color"):
                        rule = ColorScaleRule(
                            start_type="min", start_color=low_c,
                            end_type="max", end_color=high_c,
                        )
                    else:
                        rule = ColorScaleRule(
                            start_type="min", start_color=low_c,
                            mid_type="percentile", mid_value=50, mid_color=mid_c,
                            end_type="max", end_color=high_c,
                        )
                    ws.conditional_formatting.add(cf_range, rule)
                elif cf_type == "cell_is":
                    op = str(cf.get("operator") or "greaterThan").strip()
                    vals = cf.get("formula") or ([cf["value"]] if "value" in cf else ["0"])
                    f_list = [str(v) for v in (vals if isinstance(vals, (list, tuple)) else [vals])]
                    fill_c = str(cf.get("fill_color") or "FEE2E2").lstrip("#")
                    font_c = str(cf.get("font_color") or "991B1B").lstrip("#")
                    ws.conditional_formatting.add(
                        cf_range,
                        CellIsRule(
                            operator=op,
                            formula=f_list,
                            fill=PatternFill(fill_type="solid", fgColor=fill_c),
                            font=Font(color=font_c),
                        ),
                    )

        # Apply native openpyxl charts
        charts = sh.get("charts")
        if isinstance(charts, list) and all_rows and max_cols >= 2:
            for ch_idx, ch in enumerate(charts):
                if not isinstance(ch, dict):
                    continue
                ctype = str(ch.get("type") or "bar").strip().lower()
                if ctype == "line":
                    chart_obj = LineChart()
                elif ctype == "pie":
                    chart_obj = PieChart()
                else:
                    chart_obj = BarChart()
                    chart_obj.type = "bar" if ctype == "bar_horizontal" else "col"

                if ch.get("title"):
                    chart_obj.title = str(ch["title"])
                chart_obj.style = 10

                data_range = str(ch.get("data_range") or "").strip()
                cats_range = str(ch.get("categories_range") or "").strip()
                has_titles = bool(headers)
                if data_range:
                    min_c, min_r, max_c, max_r = range_boundaries(data_range)
                    if ctype == "pie":
                        max_c = min_c
                    data_ref = Reference(ws, min_col=min_c, min_row=min_r, max_col=max_c, max_row=max_r)
                    chart_obj.add_data(data_ref, titles_from_data=has_titles)
                    if cats_range:
                        c_min_c, c_min_r, c_max_c, c_max_r = range_boundaries(cats_range)
                        cats_ref = Reference(ws, min_col=c_min_c, min_row=c_min_r, max_col=c_max_c, max_row=c_max_r)
                        chart_obj.set_categories(cats_ref)
                else:
                    cat_col_0 = int(ch.get("categories_col", ch.get("category_col", 0)))
                    raw_dcols = ch.get("data_cols")
                    if isinstance(raw_dcols, (list, tuple)) and raw_dcols:
                        d_cols_0 = [int(c) for c in raw_dcols]
                    else:
                        d_cols_0 = [c for c in range(max_cols) if c != cat_col_0]
                    if ctype == "pie" and len(d_cols_0) > 1:
                        d_cols_0 = d_cols_0[:1]
                    for dc in d_cols_0:
                        if 0 <= dc < max_cols:
                            col_ref = Reference(
                                ws,
                                min_col=dc + 1,
                                min_row=1 if has_titles else data_start_row,
                                max_col=dc + 1,
                                max_row=last_row,
                            )
                            chart_obj.add_data(col_ref, titles_from_data=has_titles)
                    if 0 <= cat_col_0 < max_cols:
                        cats_ref = Reference(
                            ws,
                            min_col=cat_col_0 + 1,
                            min_row=data_start_row,
                            max_col=cat_col_0 + 1,
                            max_row=last_row,
                        )
                        chart_obj.set_categories(cats_ref)

                anchor = str(ch.get("anchor") or "").strip().upper()
                if not anchor:
                    anchor = f"{get_column_letter(max_cols + 2)}{2 + ch_idx * 16}"
                ws.add_chart(chart_obj, anchor)

    out_buf = io.BytesIO()
    wb.save(out_buf)
    return _ensure_workbook_full_calc(out_buf.getvalue())


def build_xlsx(
    *,
    sheets: Sequence[dict[str, Any]],
    use_openpyxl: bool | None = None,
) -> bytes:
    """Build a multi-sheet ``.xlsx`` workbook with column widths, wrapText, frozen top row, values & formulas.

    When ``optional_office_available()["openpyxl"]`` is ``True`` and either ``use_openpyxl=True``
    or a sheet specifies ``charts``, ``conditional_formats``, or ``number_formats``, upgrades cleanly
    to native ``openpyxl`` charts and formatting; otherwise uses the pure-stdlib builder.
    """
    if not sheets:
        raise ValueError("build_xlsx requires at least one sheet definition")

    want_openpyxl = (use_openpyxl is True) or (use_openpyxl is None and _sheet_needs_openpyxl(sheets))
    if want_openpyxl and optional_office_available().get("openpyxl"):
        return _build_xlsx_openpyxl(sheets=sheets)

    sst_strings: list[str] = []
    sst_index: dict[str, int] = {}
    sst_total_refs = 0

    def _intern_string(text: str) -> int:
        nonlocal sst_total_refs
        clean = _XML_ILLEGAL_RE.sub("", text)
        sst_total_refs += 1
        idx = sst_index.get(clean)
        if idx is None:
            idx = len(sst_strings)
            sst_strings.append(clean)
            sst_index[clean] = idx
        return idx

    seen_names_lower: set[str] = set()
    sheet_entries: list[tuple[str, str]] = []  # (sheet_name, sheet_xml)

    for s_idx, sh in enumerate(sheets, start=1):
        if not isinstance(sh, dict):
            raise ValueError(f"Sheet at index {s_idx - 1} must be a dict")
        sname = _sanitize_sheet_name(str(sh.get("name") or f"Sheet{s_idx}"), seen_names_lower, s_idx)
        headers = [str(h) for h in (sh.get("headers") or [])]
        raw_rows = [list(r) for r in (sh.get("rows") or [])]
        freeze_top = bool(sh.get("freeze_top_row", True))
        merges = [str(m).strip() for m in (sh.get("merges") or []) if str(m).strip()]

        all_rows: list[tuple[bool, list[Any]]] = []
        if headers:
            all_rows.append((True, headers))
        for r in raw_rows:
            all_rows.append((False, r))

        max_cols = max((len(r) for _, r in all_rows), default=0)
        col_max_lens = [8.0] * max_cols
        for _, r in all_rows:
            for c_i, val in enumerate(r):
                if val is not None:
                    col_max_lens[c_i] = max(col_max_lens[c_i], _display_width(val))

        explicit_widths = sh.get("col_widths")
        col_widths: list[float] = []
        cols_xml_parts: list[str] = []
        for c_i in range(max_cols):
            width = min(50.0, max(10.0, col_max_lens[c_i] + 3.0))
            if isinstance(explicit_widths, (list, tuple)) and c_i < len(explicit_widths):
                width = max(4.0, float(explicit_widths[c_i]))
            elif isinstance(explicit_widths, dict):
                if c_i in explicit_widths:
                    width = max(4.0, float(explicit_widths[c_i]))
                elif str(c_i) in explicit_widths:
                    width = max(4.0, float(explicit_widths[str(c_i)]))
            col_widths.append(width)
            cols_xml_parts.append(
                f'<col min="{c_i + 1}" max="{c_i + 1}" width="{width:.2f}" customWidth="1"/>'
            )

        rows_xml_parts: list[str] = []
        for r_idx, (is_header, row_vals) in enumerate(all_rows, start=1):
            style_id = "1" if is_header else "0"
            cells_xml: list[str] = []
            max_lines = 1
            for c_i, val in enumerate(row_vals):
                if val is None:
                    continue
                coord = f"{_col_letter(c_i)}{r_idx}"
                if isinstance(val, bool):
                    cells_xml.append(f'<c r="{coord}" t="b" s="{style_id}"><v>{1 if val else 0}</v></c>')
                elif isinstance(val, (int, float)) and math.isfinite(float(val)):
                    cells_xml.append(f'<c r="{coord}" s="{style_id}"><v>{val}</v></c>')
                else:
                    s_val = str(val)
                    if s_val.startswith("=") and len(s_val) > 1:
                        formula = _safe_xml(s_val[1:])
                        cells_xml.append(f'<c r="{coord}" s="{style_id}"><f>{formula}</f></c>')
                    else:
                        col_w = col_widths[c_i] if c_i < len(col_widths) else 12.0
                        max_lines = max(max_lines, _estimate_wrapped_lines(s_val, max(6.0, col_w - 2.0)))
                        ss_id = _intern_string(s_val)
                        cells_xml.append(f'<c r="{coord}" t="s" s="{style_id}"><v>{ss_id}</v></c>')
            if cells_xml:
                if is_header or max_lines > 1:
                    row_ht = min(180.0, max(22.0 if is_header else 18.0, max_lines * 15.0 + 6.0))
                    rows_xml_parts.append(f'<row r="{r_idx}" ht="{row_ht:.1f}" customHeight="1">{"".join(cells_xml)}</row>')
                else:
                    rows_xml_parts.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

        pane_xml = (
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            if freeze_top and all_rows
            else ""
        )
        tab_sel = ' tabSelected="1"' if s_idx == 1 else ""
        cols_block = f"<cols>{''.join(cols_xml_parts)}</cols>" if cols_xml_parts else ""
        merge_block = (
            f'<mergeCells count="{len(merges)}">'
            + "".join(f'<mergeCell ref="{_safe_attr(m)}"/>' for m in merges)
            + "</mergeCells>"
            if merges
            else ""
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetViews>"
            f'<sheetView{tab_sel} workbookViewId="0">{pane_xml}</sheetView>'
            "</sheetViews>"
            f"{cols_block}"
            f"<sheetData>{''.join(rows_xml_parts)}</sheetData>"
            f"{merge_block}"
            "</worksheet>"
        )
        sheet_entries.append((sname, sheet_xml))

    sst_items_xml: list[str] = []
    for txt in sst_strings:
        preserve = ' xml:space="preserve"' if (txt[:1].isspace() or txt[-1:].isspace()) else ""
        sst_items_xml.append(f"<si><t{preserve}>{_safe_xml(txt)}</t></si>")
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="{sst_total_refs}" uniqueCount="{len(sst_strings)}">'
        f"{''.join(sst_items_xml)}</sst>"
    )

    wb_sheets_xml: list[str] = []
    wb_rels_xml: list[str] = [
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
        '<Relationship Id="rIdSharedStrings" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>',
    ]
    ct_overrides: list[str] = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>',
    ]

    for idx, (sname, _sxml) in enumerate(sheet_entries, start=1):
        rid = f"rId{idx}"
        wb_sheets_xml.append(f'<sheet name="{_safe_attr(sname)}" sheetId="{idx}" r:id="{rid}"/>')
        wb_rels_xml.append(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        )
        ct_overrides.append(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{''.join(wb_sheets_xml)}</sheets>"
        '<calcPr fullCalcOnLoad="1"/>'
        "</workbook>"
    )
    wb_rels_doc = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels_xml)
        + "</Relationships>"
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(ct_overrides)
        + "</Types>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", _XLSX_ROOT_RELS_XML.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_doc.encode("utf-8"))
        zf.writestr("xl/styles.xml", _XLSX_STYLES_XML.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", sst_xml.encode("utf-8"))
        for idx, (_sname, sxml) in enumerate(sheet_entries, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", sxml.encode("utf-8"))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Pure-stdlib OOXML .pptx builder
# ---------------------------------------------------------------------------

_PPTX_ROOT_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
</Relationships>"""

_PPTX_THEME_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Office Theme">
  <a:themeElements>
    <a:clrScheme name="Office">
      <a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>
      <a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>
      <a:dk2><a:srgbClr val="1F2937"/></a:dk2>
      <a:lt2><a:srgbClr val="F3F4F6"/></a:lt2>
      <a:accent1><a:srgbClr val="2563EB"/></a:accent1>
      <a:accent2><a:srgbClr val="0F766E"/></a:accent2>
      <a:accent3><a:srgbClr val="D97706"/></a:accent3>
      <a:accent4><a:srgbClr val="7C3AED"/></a:accent4>
      <a:accent5><a:srgbClr val="DC2626"/></a:accent5>
      <a:accent6><a:srgbClr val="059669"/></a:accent6>
      <a:hlink><a:srgbClr val="2563EB"/></a:hlink>
      <a:folHlink><a:srgbClr val="7C3AED"/></a:folHlink>
    </a:clrScheme>
    <a:fontScheme name="Office">
      <a:majorFont><a:latin typeface="Calibri"/><a:ea typeface="Microsoft YaHei"/><a:cs typeface=""/></a:majorFont>
      <a:minorFont><a:latin typeface="Calibri"/><a:ea typeface="Microsoft YaHei"/><a:cs typeface=""/></a:minorFont>
    </a:fontScheme>
    <a:fmtScheme name="Office">
      <a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>
      <a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>
      <a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>
      <a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>
    </a:fmtScheme>
  </a:themeElements>
</a:theme>"""

_PPTX_SLIDE_MASTER_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
             xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
             xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld>
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr/>
    </p:spTree>
  </p:cSld>
  <p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>
  <p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>
</p:sldMaster>"""

_PPTX_SLIDE_MASTER_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>
</Relationships>"""

_PPTX_SLIDE_LAYOUT_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
             xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
             xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
             type="titleAndObj">
  <p:cSld name="Title and Content">
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr/>
    </p:spTree>
  </p:cSld>
</p:sldLayout>"""

_PPTX_SLIDE_LAYOUT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>
</Relationships>"""


def _pptx_table_xml(shape_id: int, rows: Sequence[Sequence[Any]], *, y_emu: int) -> str:
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    if ncols <= 0:
        return ""
    total_w = 10_800_000
    col_w = total_w // ncols
    row_h = 460_000
    total_h = row_h * len(rows)

    grid_cols = "".join(f'<a:gridCol w="{col_w}"/>' for _ in range(ncols))
    trs: list[str] = []
    for r_idx, row in enumerate(rows):
        padded = list(row) + [""] * (ncols - len(row))
        tcs: list[str] = []
        for cell in padded:
            fill = (
                '<a:solidFill><a:srgbClr val="EFF6FF"/></a:solidFill>'
                if r_idx == 0
                else '<a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill>'
            )
            bold_attr = ' b="1"' if r_idx == 0 else ""
            tcs.append(
                "<a:tc>"
                "<a:txBody><a:bodyPr/><a:lstStyle/>"
                "<a:p><a:r>"
                f'<a:rPr lang="zh-CN" sz="1400"{bold_attr}><a:solidFill><a:srgbClr val="1F2937"/></a:solidFill></a:rPr>'
                f'<a:t xml:space="preserve">{_safe_xml(cell)}</a:t>'
                "</a:r></a:p></a:txBody>"
                f"<a:tcPr>{fill}</a:tcPr>"
                "</a:tc>"
            )
        trs.append(f'<a:tr h="{row_h}">{"".join(tcs)}</a:tr>')

    return (
        "<p:graphicFrame>"
        "<p:nvGraphicFramePr>"
        f'<p:cNvPr id="{shape_id}" name="Table {shape_id}"/>'
        "<p:cNvGraphicFramePr><a:graphicFrameLocks noGrp=\"1\"/></p:cNvGraphicFramePr>"
        "<p:nvPr/>"
        "</p:nvGraphicFramePr>"
        f'<p:xfrm><a:off x="685800" y="{y_emu}"/><a:ext cx="{total_w}" cy="{total_h}"/></p:xfrm>'
        "<a:graphic>"
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        f"<a:tbl><a:tblPr firstRow=\"1\" bandRow=\"1\"/><a:tblGrid>{grid_cols}</a:tblGrid>{''.join(trs)}</a:tbl>"
        "</a:graphicData>"
        "</a:graphic>"
        "</p:graphicFrame>"
    )


def _extract_primary_chart_spec(slide: dict[str, Any]) -> dict[str, Any] | None:
    chart = slide.get("chart")
    if isinstance(chart, dict) and (chart.get("categories") or chart.get("series")):
        return chart
    charts = slide.get("charts")
    if isinstance(charts, list):
        for ch in charts:
            if isinstance(ch, dict) and (ch.get("categories") or ch.get("series")):
                return ch
    return None


def _chart_spec_to_table(chart_spec: dict[str, Any] | None) -> list[list[Any]]:
    """Convert a chart dict into a fallback table so Track-A stdlib mode preserves chart data."""
    if not isinstance(chart_spec, dict):
        return []
    cats = [str(c) for c in (chart_spec.get("categories") or [])]
    series_list = [s for s in (chart_spec.get("series") or []) if isinstance(s, dict)]
    if not cats and not series_list:
        return []
    if not series_list:
        return [["项目"], *([c] for c in cats)]
    header = ["类别"] + [str(s.get("name") or f"系列{i + 1}") for i, s in enumerate(series_list)]
    n_rows = max(len(cats), max((len(s.get("values") or []) for s in series_list), default=0))
    rows: list[list[Any]] = [header]
    for idx in range(n_rows):
        row: list[Any] = [cats[idx] if idx < len(cats) else f"#{idx + 1}"]
        for s in series_list:
            vals = s.get("values") or []
            row.append(vals[idx] if idx < len(vals) else "")
        rows.append(row)
    return rows


def _pptx_item_lines(items: list[tuple[str, str]], units_per_line: float) -> int:
    return sum(_estimate_wrapped_lines(txt, units_per_line) for _, txt in items)


def _paginate_pptx_slides(slide_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply pure-stdlib overflow protection: shrink body font (18->15->13pt) then split continuation slides."""
    out: list[dict[str, Any]] = []
    for raw_slide in slide_list:
        slide = dict(raw_slide)
        title = str(slide.get("title") or "").strip()
        bullets = [str(b) for b in (slide.get("bullets") or []) if str(b).strip()]
        paragraphs = [str(p) for p in (slide.get("paragraphs") or []) if str(p).strip()]
        has_extra = bool(slide.get("table") or _extract_primary_chart_spec(slide))

        items: list[tuple[str, str]] = [("bullet", b) for b in bullets] + [("para", p) for p in paragraphs]
        if not items:
            out.append(slide)
            continue

        tiers = (
            (1800, 64.0 if has_extra else 68.0, 5 if has_extra else 11),
            (1500, 76.0 if has_extra else 82.0, 6 if has_extra else 13),
            (1300, 86.0 if has_extra else 92.0, 7 if has_extra else 15),
        )
        chosen_sz: int | None = None
        for sz_val, u_per_line, max_lines in tiers:
            if _pptx_item_lines(items, u_per_line) <= max_lines:
                chosen_sz = sz_val
                break

        if chosen_sz is not None:
            if chosen_sz != 1800:
                slide["_body_font_sz"] = chosen_sz
            out.append(slide)
            continue

        # Overflow exceeds 13pt budget: split across continuation slides using clean 15pt density.
        first_u, first_max = 76.0 if has_extra else 82.0, 6 if has_extra else 13
        cont_u, cont_max = 82.0, 13
        pages: list[list[tuple[str, str]]] = []
        cur_page: list[tuple[str, str]] = []
        cur_lines = 0
        for kind, txt in items:
            is_first = not pages
            u_lim = first_u if is_first else cont_u
            l_lim = first_max if is_first else cont_max
            item_lines = _estimate_wrapped_lines(txt, u_lim)
            if cur_page and cur_lines + item_lines > l_lim:
                pages.append(cur_page)
                cur_page = [(kind, txt)]
                cur_lines = _estimate_wrapped_lines(txt, cont_u)
            else:
                cur_page.append((kind, txt))
                cur_lines += item_lines
        if cur_page:
            pages.append(cur_page)

        for p_idx, p_items in enumerate(pages):
            p_slide = dict(slide) if p_idx == 0 else {}
            if p_idx == 0:
                p_slide["title"] = title
            else:
                base_title = title or "汇报内容"
                p_slide["title"] = f"{base_title}（续）" if p_idx == 1 else f"{base_title}（续 {p_idx}）"
                p_slide.pop("table", None)
                p_slide.pop("chart", None)
                p_slide.pop("charts", None)
                p_slide.pop("notes", None)
            p_slide["bullets"] = [t for k, t in p_items if k == "bullet"]
            p_slide["paragraphs"] = [t for k, t in p_items if k == "para"]
            p_slide["_body_font_sz"] = 1500
            out.append(p_slide)
    return out


def _pptx_slide_xml(slide: dict[str, Any]) -> str:
    title = str(slide.get("title") or "").strip()
    bullets = [str(b) for b in (slide.get("bullets") or []) if str(b).strip()]
    paragraphs = [str(p) for p in (slide.get("paragraphs") or []) if str(p).strip()]
    table = slide.get("table") or _chart_spec_to_table(_extract_primary_chart_spec(slide))
    font_sz = int(slide.get("_body_font_sz") or 1800)

    shapes: list[str] = []
    next_id = 2

    if title:
        shapes.append(
            "<p:sp>"
            "<p:nvSpPr>"
            f'<p:cNvPr id="{next_id}" name="Title"/>'
            '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
            '<p:nvPr><p:ph type="title"/></p:nvPr>'
            "</p:nvSpPr>"
            "<p:spPr>"
            '<a:xfrm><a:off x="685800" y="365760"/><a:ext cx="10800000" cy="914400"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            "</p:spPr>"
            "<p:txBody><a:bodyPr wrap=\"square\"><a:normAutofit/></a:bodyPr><a:lstStyle/>"
            "<a:p><a:r>"
            '<a:rPr lang="zh-CN" sz="2800" b="1"><a:solidFill><a:srgbClr val="111827"/></a:solidFill></a:rPr>'
            f'<a:t xml:space="preserve">{_safe_xml(title)}</a:t>'
            "</a:r></a:p>"
            "</p:txBody>"
            "</p:sp>"
        )
        next_id += 1

    body_y = 1_450_000 if title else 500_000
    body_h = 2_400_000 if table else 4_800_000
    body_paras: list[str] = []
    for b in bullets:
        body_paras.append(
            "<a:p>"
            '<a:pPr marL="285750" indent="-285750"><a:buChar char="•"/></a:pPr>'
            "<a:r>"
            f'<a:rPr lang="zh-CN" sz="{font_sz}"><a:solidFill><a:srgbClr val="1F2937"/></a:solidFill></a:rPr>'
            f'<a:t xml:space="preserve">{_safe_xml(b)}</a:t>'
            "</a:r></a:p>"
        )
    for p in paragraphs:
        body_paras.append(
            "<a:p><a:r>"
            f'<a:rPr lang="zh-CN" sz="{font_sz}"><a:solidFill><a:srgbClr val="1F2937"/></a:solidFill></a:rPr>'
            f'<a:t xml:space="preserve">{_safe_xml(p)}</a:t>'
            "</a:r></a:p>"
        )
    if body_paras:
        shapes.append(
            "<p:sp>"
            "<p:nvSpPr>"
            f'<p:cNvPr id="{next_id}" name="Content"/>'
            '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
            '<p:nvPr><p:ph idx="1"/></p:nvPr>'
            "</p:nvSpPr>"
            "<p:spPr>"
            f'<a:xfrm><a:off x="685800" y="{body_y}"/><a:ext cx="10800000" cy="{body_h}"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            "</p:spPr>"
            f'<p:txBody><a:bodyPr wrap="square"><a:normAutofit/></a:bodyPr><a:lstStyle/>{"".join(body_paras)}</p:txBody>'
            "</p:sp>"
        )
        next_id += 1

    if table:
        tbl_y = (body_y + body_h + 200_000) if body_paras else body_y
        shapes.append(_pptx_table_xml(next_id, table, y_emu=tbl_y))

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        "<p:grpSpPr/>"
        + "".join(shapes)
        + "</p:spTree></p:cSld>"
        "</p:sld>"
    )


def _pptx_notes_slide_xml(notes_text: str) -> str:
    paras = "".join(
        "<a:p><a:r>"
        '<a:rPr lang="zh-CN" sz="1400"/>'
        f'<a:t xml:space="preserve">{_safe_xml(ln)}</a:t>'
        "</a:r></a:p>"
        for ln in (notes_text.splitlines() or [""])
        if ln.strip()
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:notes xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree>"
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        "<p:grpSpPr/>"
        "<p:sp>"
        '<p:nvSpPr><p:cNvPr id="2" name="Notes"/><p:cNvSpPr/><p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr>'
        "<p:spPr/>"
        f"<p:txBody><a:bodyPr/><a:lstStyle/>{paras}</p:txBody>"
        "</p:sp>"
        "</p:spTree></p:cSld>"
        "</p:notes>"
    )


def _normalize_pptx_template_bytes(template_bytes: bytes) -> bytes:
    """Rewrite ``.potx`` template main content-type to presentation main content-type in memory."""
    old_ct = "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"
    new_ct = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
    with zipfile.ZipFile(io.BytesIO(template_bytes), "r") as zin:
        if "[Content_Types].xml" not in zin.namelist():
            return template_bytes
        ct_xml = zin.read("[Content_Types].xml").decode("utf-8", errors="replace")
        if old_ct not in ct_xml:
            return template_bytes
        rewritten = ct_xml.replace(old_ct, new_ct).encode("utf-8")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                payload = rewritten if info.filename == "[Content_Types].xml" else zin.read(info.filename)
                zout.writestr(info.filename, payload, compress_type=info.compress_type)
        return out.getvalue()


def _pptx_remove_placeholder_shape(shape_obj: Any) -> None:
    el = shape_obj._element
    parent = el.getparent()
    if parent is not None:
        parent.remove(el)


def _build_pptx_python_pptx(
    *,
    slides: Sequence[dict[str, Any]],
    title: str = "",
    template_bytes: bytes | None = None,
) -> bytes:
    """Optional Track-B ``python-pptx`` builder supporting corporate `.potx`/`.pptx` templates & native charts."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.enum.shapes import PP_PLACEHOLDER
    from pptx.util import Inches, Pt

    if template_bytes is not None:
        norm_bytes = _normalize_pptx_template_bytes(template_bytes)
        prs = Presentation(io.BytesIO(norm_bytes))
        sld_id_lst = prs.slides._sldIdLst
        for sld_id in list(sld_id_lst):
            r_id = sld_id.rId
            prs.part.drop_rel(r_id)
            sld_id_lst.remove(sld_id)
    else:
        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)

    slide_w = int(prs.slide_width)
    slide_h = int(prs.slide_height)
    title_ph_types = {PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE}
    body_ph_types = {PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT}

    def _pick_layout(is_cover: bool) -> Any:
        layouts = list(prs.slide_layouts)
        if not layouts:
            raise ValueError("Template presentation contains no slide layouts")
        if is_cover:
            for lo in layouts:
                ph_types = {ph.placeholder_format.type for ph in lo.placeholders}
                if ph_types & title_ph_types:
                    return lo
            return layouts[0]
        for lo in layouts:
            ph_types = {ph.placeholder_format.type for ph in lo.placeholders}
            if (ph_types & title_ph_types) and (ph_types & body_ph_types):
                return lo
        return layouts[1] if len(layouts) > 1 else layouts[0]

    for idx, sl in enumerate(slides):
        sl_title = str(sl.get("title") or "").strip()
        bullets = [str(b) for b in (sl.get("bullets") or []) if str(b).strip()]
        paragraphs = [str(p) for p in (sl.get("paragraphs") or []) if str(p).strip()]
        table = sl.get("table") or []
        chart_spec = _extract_primary_chart_spec(sl)
        notes = str(sl.get("notes") or "").strip()
        has_text = bool(bullets or paragraphs)
        is_cover = idx == 0 and bool(sl_title) and not has_text and not table and not chart_spec

        slide_obj = prs.slides.add_slide(_pick_layout(is_cover))
        font_pt = Pt(max(11.0, float(sl.get("_body_font_sz") or 1800) / 100.0))

        # Populate title placeholder or add clean fallback textbox
        title_shape = getattr(slide_obj.shapes, "title", None)
        if title_shape is not None:
            if sl_title:
                title_shape.text = sl_title
            else:
                _pptx_remove_placeholder_shape(title_shape)
        elif sl_title:
            tb = slide_obj.shapes.add_textbox(Inches(0.6), Inches(0.35), slide_w - Inches(1.2), Inches(0.85))
            p0 = tb.text_frame.paragraphs[0]
            r0 = p0.add_run()
            r0.text = sl_title
            r0.font.size = Pt(26)
            r0.font.bold = True

        # Find reusable body/object placeholder and remove unused placeholders
        body_shape = None
        unused_placeholders: list[Any] = []
        for ph in slide_obj.placeholders:
            if ph == title_shape:
                continue
            pht = ph.placeholder_format.type
            if body_shape is None and pht in body_ph_types:
                body_shape = ph
            else:
                unused_placeholders.append(ph)

        for ph in unused_placeholders:
            if getattr(ph.placeholder_format, "type", None) not in title_ph_types:
                _pptx_remove_placeholder_shape(ph)

        margin_x = Inches(0.65)
        top_y = Inches(1.45) if sl_title else Inches(0.65)
        avail_w = slide_w - 2 * margin_x
        avail_h = slide_h - top_y - Inches(0.55)

        if has_text:
            if chart_spec is not None:
                # Split side-by-side: text on left half, chart on right half
                text_w = int(avail_w * 0.46)
                text_h = avail_h
                if body_shape is not None:
                    body_shape.left = margin_x
                    body_shape.top = top_y
                    body_shape.width = text_w
                    body_shape.height = text_h
                    target_tf = body_shape.text_frame
                else:
                    tb = slide_obj.shapes.add_textbox(margin_x, top_y, text_w, text_h)
                    target_tf = tb.text_frame
            elif table:
                text_h = int(avail_h * 0.45)
                if body_shape is not None:
                    body_shape.left = margin_x
                    body_shape.top = top_y
                    body_shape.width = avail_w
                    body_shape.height = text_h
                    target_tf = body_shape.text_frame
                else:
                    tb = slide_obj.shapes.add_textbox(margin_x, top_y, avail_w, text_h)
                    target_tf = tb.text_frame
            else:
                if body_shape is not None:
                    target_tf = body_shape.text_frame
                else:
                    tb = slide_obj.shapes.add_textbox(margin_x, top_y, avail_w, avail_h)
                    target_tf = tb.text_frame

            target_tf.clear()
            target_tf.word_wrap = True
            first_para = True
            for b in bullets:
                p = target_tf.paragraphs[0] if first_para else target_tf.add_paragraph()
                first_para = False
                p.level = 0
                r = p.add_run()
                r.text = f"• {b}"
                r.font.size = font_pt
            for para_txt in paragraphs:
                p = target_tf.paragraphs[0] if first_para else target_tf.add_paragraph()
                first_para = False
                r = p.add_run()
                r.text = para_txt
                r.font.size = font_pt
        elif body_shape is not None:
            _pptx_remove_placeholder_shape(body_shape)

        # Render optional table
        if table:
            clean_rows = [list(r) for r in table if isinstance(r, (list, tuple))]
            ncols = max((len(r) for r in clean_rows), default=0)
            if clean_rows and ncols > 0:
                tbl_top = (top_y + int(avail_h * 0.48)) if has_text else top_y
                tbl_w = int(avail_w * 0.48) if chart_spec and not has_text else avail_w
                row_h = min(Inches(0.55), int((slide_h - tbl_top - Inches(0.45)) / max(1, len(clean_rows))))
                tbl_h = max(Inches(0.8), row_h * len(clean_rows))
                tbl_shape = slide_obj.shapes.add_table(len(clean_rows), ncols, margin_x, tbl_top, tbl_w, tbl_h)
                tbl_obj = tbl_shape.table
                for r_i, row in enumerate(clean_rows):
                    for c_i in range(ncols):
                        val_str = str(row[c_i] if c_i < len(row) and row[c_i] is not None else "")
                        cell = tbl_obj.cell(r_i, c_i)
                        cell.text = val_str
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = RGBColor(0xEF, 0xF6, 0xFF) if r_i == 0 else RGBColor(0xFF, 0xFF, 0xFF)
                        for p in cell.text_frame.paragraphs:
                            for r in p.runs:
                                r.font.size = Pt(12)
                                r.font.bold = (r_i == 0)
                                r.font.color.rgb = RGBColor(0x1F, 0x29, 0x37)

        # Render native <c:chart>
        if chart_spec is not None:
            cats = [str(c) for c in (chart_spec.get("categories") or [])]
            series_list = [s for s in (chart_spec.get("series") or []) if isinstance(s, dict)]
            if cats and series_list:
                chart_data = CategoryChartData()
                chart_data.categories = cats
                ctype_str = str(chart_spec.get("type") or "bar").strip().lower()
                xl_type = {
                    "bar": XL_CHART_TYPE.COLUMN_CLUSTERED,
                    "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
                    "bar_horizontal": XL_CHART_TYPE.BAR_CLUSTERED,
                    "line": XL_CHART_TYPE.LINE_MARKERS,
                    "pie": XL_CHART_TYPE.PIE,
                }.get(ctype_str, XL_CHART_TYPE.COLUMN_CLUSTERED)
                active_series = series_list[:1] if xl_type == XL_CHART_TYPE.PIE else series_list
                for s_i, s_item in enumerate(active_series):
                    raw_vals = s_item.get("values") or []
                    num_vals: list[float] = []
                    for k in range(len(cats)):
                        v = raw_vals[k] if k < len(raw_vals) else 0.0
                        try:
                            fv = float(v)
                            num_vals.append(fv if math.isfinite(fv) else 0.0)
                        except (TypeError, ValueError):
                            num_vals.append(0.0)
                    chart_data.add_series(str(s_item.get("name") or f"系列{s_i + 1}"), num_vals)

                if has_text or table:
                    ch_left = margin_x + int(avail_w * 0.50)
                    ch_w = int(avail_w * 0.50)
                else:
                    ch_left = margin_x
                    ch_w = avail_w
                ch_shape = slide_obj.shapes.add_chart(xl_type, ch_left, top_y, ch_w, avail_h, chart_data)
                ch_obj = ch_shape.chart
                ch_obj.has_legend = True
                if chart_spec.get("title"):
                    ch_obj.has_title = True
                    ch_obj.chart_title.text_frame.text = str(chart_spec["title"])
                if xl_type == XL_CHART_TYPE.PIE and ch_obj.plots:
                    ch_obj.plots[0].has_data_labels = True
                    ch_obj.plots[0].data_labels.show_percentage = True

        if notes:
            slide_obj.notes_slide.notes_text_frame.text = notes

    out_buf = io.BytesIO()
    prs.save(out_buf)
    return out_buf.getvalue()


def build_pptx_with_template(
    *,
    slides: Sequence[dict[str, Any]],
    title: str = "",
    template_bytes: bytes | None = None,
    auto_paginate: bool = True,
) -> bytes:
    """Build ``.pptx`` using ``python-pptx`` when ``[office]`` is installed, falling back to pure stdlib."""
    return build_pptx(
        slides=slides,
        title=title,
        template_bytes=template_bytes,
        auto_paginate=auto_paginate,
    )


def build_pptx(
    *,
    slides: Sequence[dict[str, Any]],
    title: str = "",
    template_bytes: bytes | None = None,
    auto_paginate: bool = True,
) -> bytes:
    """Build a multi-slide ``.pptx`` presentation with overflow protection, optional templates & native charts."""
    slide_list = [dict(s) for s in slides if isinstance(s, dict)]
    if not slide_list:
        if title:
            slide_list = [{"title": title, "bullets": []}]
        else:
            raise ValueError("build_pptx requires at least one slide definition")
    if auto_paginate:
        slide_list = _paginate_pptx_slides(slide_list)

    has_chart = any(_extract_primary_chart_spec(sl) is not None for sl in slide_list)
    if (template_bytes is not None or has_chart) and optional_office_available().get("python-pptx"):
        return _build_pptx_python_pptx(
            slides=slide_list,
            title=title,
            template_bytes=template_bytes,
        )

    pres_rels: list[str] = [
        '<Relationship Id="rIdMaster1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>',
        '<Relationship Id="rIdTheme1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>',
    ]
    sld_ids: list[str] = []
    ct_overrides: list[str] = [
        '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>',
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>',
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>',
        '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>',
    ]

    slide_xml_files: list[tuple[str, str]] = []
    for idx, sl in enumerate(slide_list, start=1):
        rid = f"rIdSlide{idx}"
        sld_ids.append(f'<p:sldId id="{255 + idx}" r:id="{rid}"/>')
        pres_rels.append(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{idx}.xml"/>'
        )
        ct_overrides.append(
            f'<Override PartName="/ppt/slides/slide{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        )
        slide_xml_files.append((f"ppt/slides/slide{idx}.xml", _pptx_slide_xml(sl)))

        s_rels = [
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        ]
        notes = str(sl.get("notes") or "").strip()
        if notes:
            s_rels.append(
                f'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" Target="../notesSlides/notesSlide{idx}.xml"/>'
            )
            ct_overrides.append(
                f'<Override PartName="/ppt/notesSlides/notesSlide{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"/>'
            )
            slide_xml_files.append((f"ppt/notesSlides/notesSlide{idx}.xml", _pptx_notes_slide_xml(notes)))
            slide_xml_files.append((
                f"ppt/notesSlides/_rels/notesSlide{idx}.xml.rels",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="../slides/slide{idx}.xml"/>'
                "</Relationships>",
            ))

        slide_xml_files.append((
            f"ppt/slides/_rels/slide{idx}.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(s_rels)
            + "</Relationships>",
        ))

    presentation_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rIdMaster1"/></p:sldMasterIdLst>'
        f"<p:sldIdLst>{''.join(sld_ids)}</p:sldIdLst>"
        '<p:sldSz cx="12192000" cy="6858000"/>'
        '<p:notesSz cx="6858000" cy="9144000"/>'
        "</p:presentation>"
    )
    pres_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(pres_rels)
        + "</Relationships>"
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(ct_overrides)
        + "</Types>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", _PPTX_ROOT_RELS_XML.encode("utf-8"))
        zf.writestr("ppt/presentation.xml", presentation_xml.encode("utf-8"))
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels_xml.encode("utf-8"))
        zf.writestr("ppt/theme/theme1.xml", _PPTX_THEME_XML.encode("utf-8"))
        zf.writestr("ppt/slideMasters/slideMaster1.xml", _PPTX_SLIDE_MASTER_XML.encode("utf-8"))
        zf.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", _PPTX_SLIDE_MASTER_RELS.encode("utf-8"))
        zf.writestr("ppt/slideLayouts/slideLayout1.xml", _PPTX_SLIDE_LAYOUT_XML.encode("utf-8"))
        zf.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", _PPTX_SLIDE_LAYOUT_RELS.encode("utf-8"))
        for zip_name, content_xml in slide_xml_files:
            zf.writestr(zip_name, content_xml.encode("utf-8"))
    return buf.getvalue()
