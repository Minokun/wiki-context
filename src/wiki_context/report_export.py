"""Report export utilities (Markdown & pure-stdlib OOXML .docx) for Deep Research reports."""

from __future__ import annotations

import io
import re
import time
import zipfile
from typing import Any
from xml.sax.saxutils import escape as _xml_escape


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
# Pure-stdlib OOXML .docx builder (zero external dependencies)
# ---------------------------------------------------------------------------

_CONTENT_TYPES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>"""

_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

_DOC_RELS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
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

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_INLINE_TOKEN_RE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\)|(?<!\*)\*[^*\n]+\*(?!\*))")


def _safe_xml(text: str) -> str:
    return _xml_escape(_XML_ILLEGAL_RE.sub("", str(text or "")))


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
    return "".join(runs) or '<w:r><w:t></w:t></w:r>'


def _paragraph_xml(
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


def _table_xml(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    ncols = max(len(r) for r in rows)
    trs: list[str] = []
    for r_idx, row in enumerate(rows):
        padded = row + [""] * (ncols - len(row))
        tcs: list[str] = []
        for cell in padded:
            shd = '<w:shd w:val="clear" w:color="auto" w:fill="EFF6FF"/>' if r_idx == 0 else ""
            cell_runs = _inline_runs_xml(cell, bold=(r_idx == 0))
            tcs.append(
                f"<w:tc><w:tcPr>{shd}<w:tcMar><w:top w:w=\"80\" w:type=\"dxa\"/><w:bottom w:w=\"80\" w:type=\"dxa\"/>"
                f"<w:left w:w=\"120\" w:type=\"dxa\"/><w:right w:w=\"120\" w:type=\"dxa\"/></w:tcMar></w:tcPr>"
                f"<w:p><w:pPr><w:spacing w:after=\"40\"/></w:pPr>{cell_runs}</w:p></w:tc>"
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
            blocks.append(_paragraph_xml(ln, code_block=True))
            i += 1
            continue

        if not stripped:
            i += 1
            continue

        # GFM Table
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
                blocks.append(_table_xml(table_rows))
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
            blocks.append(_paragraph_xml(m_h.group(2).strip(), style=f"Heading{lvl}"))
            i += 1
            continue

        if stripped.startswith(">"):
            blocks.append(_paragraph_xml(stripped.lstrip(">").strip(), quote=True))
            i += 1
            continue

        m_ul = re.match(r"^[-*+]\s+(.*)$", stripped)
        if m_ul:
            blocks.append(_paragraph_xml(f"• {m_ul.group(1).strip()}", indent_left=320))
            i += 1
            continue

        m_ol = re.match(r"^(\d+\.)\s+(.*)$", stripped)
        if m_ol:
            blocks.append(_paragraph_xml(f"{m_ol.group(1)} {m_ol.group(2).strip()}", indent_left=320))
            i += 1
            continue

        blocks.append(_paragraph_xml(stripped))
        i += 1
    return blocks


def build_docx_report(
    *,
    title: str,
    question: str = "",
    markdown: str,
    citations: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build a valid OOXML .docx binary document from a Markdown research report."""
    full_md = build_markdown_report(title=title, question=question, markdown=markdown, citations=citations)
    body_blocks = _markdown_to_word_blocks(full_md)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_blocks)}"
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr>'
        "</w:body></w:document>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _RELS_XML)
        zf.writestr("word/_rels/document.xml.rels", _DOC_RELS_XML)
        zf.writestr("word/styles.xml", _STYLES_XML)
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()
