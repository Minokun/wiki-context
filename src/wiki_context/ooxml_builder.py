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
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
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


def build_xlsx(
    *,
    sheets: Sequence[dict[str, Any]],
) -> bytes:
    """Build a multi-sheet ``.xlsx`` workbook with column widths, frozen top row, values & formulas."""
    if not sheets:
        raise ValueError("build_xlsx requires at least one sheet definition")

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
            cols_xml_parts.append(
                f'<col min="{c_i + 1}" max="{c_i + 1}" width="{width:.2f}" customWidth="1"/>'
            )

        rows_xml_parts: list[str] = []
        for r_idx, (is_header, row_vals) in enumerate(all_rows, start=1):
            style_id = "1" if is_header else "0"
            cells_xml: list[str] = []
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
                        ss_id = _intern_string(s_val)
                        cells_xml.append(f'<c r="{coord}" t="s" s="{style_id}"><v>{ss_id}</v></c>')
            if cells_xml:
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


def _pptx_slide_xml(slide: dict[str, Any]) -> str:
    title = str(slide.get("title") or "").strip()
    bullets = [str(b) for b in (slide.get("bullets") or []) if str(b).strip()]
    paragraphs = [str(p) for p in (slide.get("paragraphs") or []) if str(p).strip()]
    table = slide.get("table") or []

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
            "<p:txBody><a:bodyPr/><a:lstStyle/>"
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
            '<a:rPr lang="zh-CN" sz="1800"><a:solidFill><a:srgbClr val="1F2937"/></a:solidFill></a:rPr>'
            f'<a:t xml:space="preserve">{_safe_xml(b)}</a:t>'
            "</a:r></a:p>"
        )
    for p in paragraphs:
        body_paras.append(
            "<a:p><a:r>"
            '<a:rPr lang="zh-CN" sz="1800"><a:solidFill><a:srgbClr val="1F2937"/></a:solidFill></a:rPr>'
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
            f"<p:txBody><a:bodyPr/><a:lstStyle/>{''.join(body_paras)}</p:txBody>"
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


def build_pptx(
    *,
    slides: Sequence[dict[str, Any]],
    title: str = "",
) -> bytes:
    """Build a multi-slide ``.pptx`` presentation with titles, bullets, tables & speaker notes."""
    slide_list = [dict(s) for s in slides if isinstance(s, dict)]
    if not slide_list:
        if title:
            slide_list = [{"title": title, "bullets": []}]
        else:
            raise ValueError("build_pptx requires at least one slide definition")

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
