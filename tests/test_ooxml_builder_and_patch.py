"""Tests for pure-stdlib OOXML builder (.docx/.xlsx/.pptx) and thread-safe lossless OOXMLPatchEngine."""

from __future__ import annotations

import io
import struct
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unittest import mock

from wiki_context.extract import extract_document  # noqa: E402
from wiki_context.office_preview import inspect_office_file  # noqa: E402
from wiki_context.ooxml_builder import (  # noqa: E402
    _normalize_pptx_template_bytes,
    build_docx,
    build_pptx,
    build_pptx_with_template,
    build_xlsx,
)
from wiki_context.ooxml_patch import (  # noqa: E402
    FormulaProtectionError,
    OOXMLPatchEngine,
    optional_office_available,
)
from wiki_context.report_export import build_docx_report, build_markdown_report  # noqa: E402


def _make_png_bytes(width: int = 32, height: int = 24, min_bytes: int = 4500) -> bytes:
    """Generate a valid PNG image >= min_bytes using pure stdlib zlib."""
    raw_rows = b"".join(b"\x00" + (b"\x1e\x64\xc8" * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    # Add uncompressed padding chunk (tEXt) so embedded asset passes >=4KiB extract threshold
    pad_len = max(0, min_bytes - 200)
    chunks = [
        b"\x89PNG\r\n\x1a\n",
        _chunk(b"IHDR", ihdr),
        _chunk(b"IDAT", zlib.compress(raw_rows)),
    ]
    if pad_len > 0:
        chunks.append(_chunk(b"tEXt", b"Comment\x00" + (b"A" * pad_len)))
    chunks.append(_chunk(b"IEND", b""))
    return b"".join(chunks)


class TestOOXMLBuilderAndPatch(unittest.TestCase):
    def test_build_docx_xlsx_pptx_roundtrip_with_extract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            png = _make_png_bytes()

            # 1. DOCX with headings, paragraphs, table, embedded PNG, citations
            docx_bytes = build_docx(
                title="弓网检测系统报告",
                question="接触网导高检测精度是多少？",
                markdown=(
                    "## 核心结论\n\n"
                    "动态检测误差控制在 **±2mm** 以内。\n\n"
                    "| 指标 | 数值 |\n"
                    "| --- | --- |\n"
                    "| 导高范围 | 4000-6500mm |\n"
                ),
                images=[{"data": png, "ext": "png", "caption": "图1 检测曲线"}],
                citations=[{"n": 1, "vault_name": "弓网库", "source": "史料/规范.md", "line_start": 5, "line_end": 12}],
            )
            docx_path = root / "report.docx"
            docx_path.write_bytes(docx_bytes)
            with zipfile.ZipFile(docx_path, "r") as zf:
                self.assertIsNone(zf.testzip())
                self.assertIn("word/media/image1.png", zf.namelist())
            doc_ext = extract_document(docx_path)
            self.assertTrue(doc_ext.usable)
            self.assertIn("弓网检测系统报告", doc_ext.markdown)
            self.assertIn("4000-6500mm", doc_ext.markdown)
            self.assertEqual(len(doc_ext.embedded_media), 1)
            self.assertEqual(doc_ext.visual_pages, [1])

            # Backwards-compatible report_export delegation
            md_rep = build_markdown_report(title="T", markdown="Body", citations=[{"n": 1, "source": "a.md"}])
            self.assertIn("# T", md_rep)
            self.assertIn("[1] a.md", md_rep)
            self.assertTrue(build_docx_report(title="T", markdown="Body").startswith(b"PK\x03\x04"))

            # 2. XLSX with multi-sheet, col widths, frozen top row, values & SUM/AVERAGE formulas
            xlsx_bytes = build_xlsx(
                sheets=[
                    {
                        "name": "Metrics",
                        "headers": ["Item", "Q1", "Q2", "Total", "Avg"],
                        "rows": [
                            ["Alpha", 100, 200, "=SUM(B2:C2)", "=AVERAGE(B2:C2)"],
                            ["Beta", 150, 250, "=SUM(B3:C3)", "=AVERAGE(B3:C3)"],
                        ],
                        "freeze_top_row": True,
                    },
                    {
                        "name": "Notes",
                        "headers": ["Key", "Detail"],
                        "rows": [["Owner", "Platform Team"]],
                        "freeze_top_row": False,
                    },
                ]
            )
            xlsx_path = root / "metrics.xlsx"
            xlsx_path.write_bytes(xlsx_bytes)
            with zipfile.ZipFile(xlsx_path, "r") as zf:
                self.assertIsNone(zf.testzip())
                s1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                self.assertIn('state="frozen"', s1)
                self.assertIn("<cols>", s1)
                self.assertIn("<f>SUM(B2:C2)</f>", s1)
                self.assertIn("<f>AVERAGE(B2:C2)</f>", s1)
            xlsx_ext = extract_document(xlsx_path)
            self.assertTrue(xlsx_ext.usable)
            self.assertIn("Sheet: Metrics", xlsx_ext.markdown)
            self.assertIn("=SUM(B2:C2)", xlsx_ext.markdown)
            self.assertIn("Platform Team", xlsx_ext.markdown)

            # 3. PPTX with multiple slides, titles, bullets, table, speaker notes
            pptx_bytes = build_pptx(
                slides=[
                    {
                        "title": "项目总览",
                        "bullets": ["零核心依赖", "纯 stdlib 生成"],
                        "notes": "开场介绍整体架构",
                    },
                    {
                        "title": "性能对比",
                        "table": [["方案", "耗时"], ["stdlib", "12ms"], ["外部库", "180ms"]],
                    },
                ]
            )
            pptx_path = root / "deck.pptx"
            pptx_path.write_bytes(pptx_bytes)
            with zipfile.ZipFile(pptx_path, "r") as zf:
                self.assertIsNone(zf.testzip())
            pptx_ext = extract_document(pptx_path)
            self.assertTrue(pptx_ext.usable)
            self.assertIn("Slide 1: 项目总览", pptx_ext.markdown)
            self.assertIn("纯 stdlib 生成", pptx_ext.markdown)
            self.assertIn("开场介绍整体架构", pptx_ext.markdown)
            self.assertIn("| stdlib | 12ms |", pptx_ext.markdown)

    def test_docx_run_style_preserving_patch_and_untouched_zip_copy(self) -> None:
        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
            'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml">'
            "<w:body>"
            '<w:p w14:paraId="11AA22BB">'
            '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
            '<w:bookmarkStart w:id="0" w:name="sec1"/>'
            '<w:r><w:rPr><w:b/><w:color w:val="FF0000"/></w:rPr><w:t>Hello </w:t></w:r>'
            '<w:r><w:rPr><w:i/></w:rPr><w:t>World</w:t></w:r>'
            '<w:bookmarkEnd w:id="0"/>'
            "</w:p>"
            "</w:body></w:document>"
        )
        styles_raw = b"<w:styles xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><!-- raw --></w:styles>"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("[Content_Types].xml", b"<Types/>")
            zf.writestr("word/styles.xml", styles_raw)
            zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        src_bytes = buf.getvalue()

        # Patch run_idx=1 by w14:paraId preserving run_idx=0 color/bold, run_idx=1 italic, pPr, bookmarks & prefixes
        patched = OOXMLPatchEngine.patch_docx_bytes(
            src_bytes,
            [{"para_id": "11AA22BB", "run_idx": 1, "text": "Antigravity"}],
        )
        with zipfile.ZipFile(io.BytesIO(patched), "r") as zf_out:
            self.assertIsNone(zf_out.testzip())
            self.assertEqual(zf_out.read("word/styles.xml"), styles_raw)
            self.assertEqual(zf_out.read("[Content_Types].xml"), b"<Types/>")
            out_xml = zf_out.read("word/document.xml").decode("utf-8")
            self.assertIn('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"', out_xml)
            self.assertIn('xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"', out_xml)
            self.assertIn('w14:paraId="11AA22BB"', out_xml)
            self.assertIn("<w:bookmarkStart", out_xml)
            self.assertIn('<w:color w:val="FF0000"/>', out_xml)
            self.assertIn("<w:i/>", out_xml)
            self.assertIn("Antigravity", out_xml)
            self.assertIn('xml:space="preserve"', out_xml)
            self.assertNotIn("ns0:", out_xml)

        # Anchor patch keeping surrounding runs intact
        patched_anchor = OOXMLPatchEngine.patch_docx_bytes(
            patched,
            [{"anchor": "Antigravity", "replace": "World v2"}],
        )
        with zipfile.ZipFile(io.BytesIO(patched_anchor), "r") as zf_a:
            xml_a = zf_a.read("word/document.xml").decode("utf-8")
            self.assertIn("<w:t xml:space=\"preserve\">Hello </w:t>", xml_a)
            self.assertIn("World v2", xml_a)
            self.assertIn("<w:i/>", xml_a)

        # Cross-run anchor patch preserves run-level rPr on both runs
        cross_patched = OOXMLPatchEngine.patch_docx_bytes(
            patched_anchor,
            [{"anchor": "llo World", "replace": "y Team"}],
        )
        with zipfile.ZipFile(io.BytesIO(cross_patched), "r") as zf_c:
            xml_c = zf_c.read("word/document.xml").decode("utf-8")
            self.assertIn("Hey Team", xml_c)
            self.assertIn("v2", xml_c)
            self.assertIn('<w:color w:val="FF0000"/>', xml_c)
            self.assertIn("<w:i/>", xml_c)

    def test_xlsx_append_only_sst_inlinestr_formula_guard_and_recalc(self) -> None:
        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>"
        )
        rels_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        )
        sst_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="2" uniqueCount="1">'
            "<si><t>SharedLabel</t></si>"
            "</sst>"
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>0</v></c></row>'
            '<row r="2"><c r="A2"><v>10</v></c><c r="B2"><v>20</v></c><c r="C2"><f>SUM(A2:B2)</f><v>30</v></c></row>'
            "</sheetData></worksheet>"
        )
        styles_raw = b"<styleSheet/>"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
            zf.writestr("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8"))
            zf.writestr("xl/sharedStrings.xml", sst_xml.encode("utf-8"))
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
            zf.writestr("xl/styles.xml", styles_raw)
        src_bytes = buf.getvalue()

        # 1. Formula cell refuses literal overwrite by default
        with self.assertRaises(FormulaProtectionError):
            OOXMLPatchEngine.patch_xlsx_bytes(src_bytes, [{"sheet": "Data", "cell": "C2", "value": 999}])

        # 2. Updating A1 appends new <si> without corrupting B1 ("SharedLabel"), updates A2, clears C2 stale <v>, sets calcPr
        patched = OOXMLPatchEngine.patch_xlsx_bytes(
            src_bytes,
            [
                {"sheet": "Data", "cell": "A1", "value": "UpdatedA1"},
                {"sheet": "Data", "cell": "B1", "value": "InlineCell", "string_mode": "inline_str"},
                {"sheet": "Data", "cell": "A2", "value": 50},
            ],
        )
        with zipfile.ZipFile(io.BytesIO(patched), "r") as zf_out:
            self.assertIsNone(zf_out.testzip())
            self.assertEqual(zf_out.read("xl/styles.xml"), styles_raw)

            sst_root = ET.fromstring(zf_out.read("xl/sharedStrings.xml"))
            si_texts = ["".join(t.text or "" for t in si.iter() if t.tag.endswith("t")) for si in sst_root]
            self.assertEqual(si_texts, ["SharedLabel", "UpdatedA1"])
            self.assertEqual(sst_root.attrib["uniqueCount"], "2")

            sh_root = ET.fromstring(zf_out.read("xl/worksheets/sheet1.xml"))
            cells = {c.attrib["r"]: c for c in sh_root.iter() if c.tag.endswith("}c") or c.tag == "c"}
            self.assertEqual(cells["A1"].attrib.get("t"), "s")
            self.assertEqual(cells["A1"][0].text, "1")
            self.assertEqual(cells["B1"].attrib.get("t"), "inlineStr")
            # C2 formula preserved, stale <v>30</v> cleared!
            c2_children = [ch.tag.rsplit("}", 1)[-1] for ch in cells["C2"]]
            self.assertIn("f", c2_children)
            self.assertNotIn("v", c2_children)

            wb_out = zf_out.read("xl/workbook.xml").decode("utf-8")
            self.assertIn('fullCalcOnLoad="1"', wb_out)

        # 3. Explicit set_formula & replace_formula succeed
        p_set = OOXMLPatchEngine.patch_xlsx_bytes(
            patched,
            [{"sheet": "Data", "cell": "C2", "mode": "set_formula", "formula": "=AVERAGE(A2:B2)"}],
        )
        with zipfile.ZipFile(io.BytesIO(p_set), "r") as zf_f:
            self.assertIn("<f>AVERAGE(A2:B2)</f>", zf_f.read("xl/worksheets/sheet1.xml").decode("utf-8"))

        p_rep = OOXMLPatchEngine.patch_xlsx_bytes(
            p_set,
            [{"sheet": "Data", "cell": "C2", "mode": "replace_formula", "value": 77}],
        )
        with zipfile.ZipFile(io.BytesIO(p_rep), "r") as zf_r:
            sh_r = zf_r.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertNotIn("<f>", sh_r)
            self.assertIn("<v>77</v>", sh_r)

    def test_pptx_patch_and_multithreaded_lossless_xml(self) -> None:
        src = build_pptx(
            slides=[
                {"title": "Slide One", "bullets": ["Keep untouched"]},
                {"title": "Slide Two", "bullets": ["Target bullet"]},
            ]
        )
        with zipfile.ZipFile(io.BytesIO(src), "r") as zf_in:
            orig_s1 = zf_in.read("ppt/slides/slide1.xml")
            orig_theme = zf_in.read("ppt/theme/theme1.xml")

        errors: list[Exception] = []

        def _worker(tid: int) -> None:
            try:
                out = OOXMLPatchEngine.patch_pptx_bytes(
                    src,
                    [{"slide_idx": 1, "anchor": "Target bullet", "replace": f"Patched-{tid}"}],
                )
                with zipfile.ZipFile(io.BytesIO(out), "r") as zf_out:
                    self.assertEqual(zf_out.read("ppt/slides/slide1.xml"), orig_s1)
                    self.assertEqual(zf_out.read("ppt/theme/theme1.xml"), orig_theme)
                    s2 = zf_out.read("ppt/slides/slide2.xml").decode("utf-8")
                    self.assertIn(f"Patched-{tid}", s2)
                    self.assertIn('xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"', s2)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_pptx_overflow_protection_shrinks_and_paginates(self) -> None:
        dense_bullets = [
            f"第 {i} 条技术指标说明：接触网动态检测系统在高速巡检场景下的精密成像与误差标定流程规范（分段序号 {i}）。"
            for i in range(1, 13)
        ]
        # Medium-dense slide should shrink font size rather than splitting prematurely
        medium_pptx = build_pptx(
            slides=[{"title": "字号自适应页", "bullets": dense_bullets[:7]}],
        )
        with zipfile.ZipFile(io.BytesIO(medium_pptx), "r") as zf_med:
            self.assertIsNone(zf_med.testzip())
            s1_xml = zf_med.read("ppt/slides/slide1.xml").decode("utf-8")
            self.assertIn("<a:normAutofit/>", s1_xml)
            self.assertTrue('sz="1500"' in s1_xml or 'sz="1300"' in s1_xml)

        # Very dense slide + 10+ slides complex deck splits into continuation slides without data loss
        complex_slides = [{"title": "高密度要点拆分页", "bullets": dense_bullets, "notes": "详细证据 [1][2]"}]
        for idx in range(2, 11):
            complex_slides.append({"title": f"分节汇报 {idx}", "bullets": [f"要点 {idx}-A", f"要点 {idx}-B"]})
        pptx_bytes = build_pptx(slides=complex_slides, title="复杂巡检汇报")
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "overflow_deck.pptx"
            out_path.write_bytes(pptx_bytes)
            with zipfile.ZipFile(out_path, "r") as zf_out:
                self.assertIsNone(zf_out.testzip())
                slide_files = [n for n in zf_out.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml")]
                self.assertGreater(len(slide_files), 10)
            ext = extract_document(out_path)
            self.assertTrue(ext.usable)
            self.assertIn("（续）", ext.markdown)
            for item in dense_bullets:
                self.assertIn(item[:24], ext.markdown)

    def test_xlsx_wrap_text_and_multiline_row_height(self) -> None:
        long_cell = "第一行：接触网导高检测技术要求与参数边界；\n第二行：超限告警判定阈值 ±2mm 与复核规范说明。"
        xlsx_bytes = build_xlsx(
            sheets=[
                {
                    "name": "WrapCheck",
                    "headers": ["指标名称", "详细说明"],
                    "rows": [["导高检测精度", long_cell], ["短行", "OK"]],
                    "col_widths": [16.0, 24.0],
                }
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "wrap.xlsx"
            p.write_bytes(xlsx_bytes)
            with zipfile.ZipFile(p, "r") as zf:
                self.assertIsNone(zf.testzip())
                styles = zf.read("xl/styles.xml").decode("utf-8")
                self.assertIn('wrapText="1"', styles)
                s1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                self.assertIn('customHeight="1"', s1)
                self.assertRegex(s1, r'<row r="2" ht="[3-9]\d\.\d|1\d\d\.\d" customHeight="1"')
            ext = extract_document(p)
            self.assertTrue(ext.usable)
            self.assertIn("超限告警判定阈值", ext.markdown)

    def test_potx_template_normalization_and_pptx_charts_with_fallback(self) -> None:
        # Build a synthetic .potx from stdlib build_pptx with template.main+xml and custom theme accent color #AA11BB
        base_pptx = build_pptx(slides=[{"title": "母版占位页", "bullets": ["样本内容"]}])
        buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(base_pptx), "r") as zin, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                raw = zin.read(info.filename)
                if info.filename == "[Content_Types].xml":
                    txt = raw.decode("utf-8").replace(
                        "presentationml.presentation.main+xml",
                        "presentationml.template.main+xml",
                    )
                    raw = txt.encode("utf-8")
                elif info.filename == "ppt/theme/theme1.xml":
                    txt = raw.decode("utf-8").replace("2563EB", "AA11BB")
                    raw = txt.encode("utf-8")
                zout.writestr(info.filename, raw, compress_type=info.compress_type)
        potx_bytes = buf.getvalue()

        # Verify pure-stdlib Content_Types normalizer works cleanly
        norm_bytes = _normalize_pptx_template_bytes(potx_bytes)
        with zipfile.ZipFile(io.BytesIO(norm_bytes), "r") as zn:
            self.assertIsNone(zn.testzip())
            self.assertIn("presentationml.presentation.main+xml", zn.read("[Content_Types].xml").decode("utf-8"))

        chart_slides = [
            {"title": "月度巡检缺陷统计"},
            {
                "title": "季度缺陷趋势",
                "bullets": ["Q3 起高频巡检收敛显著", "核心线路告警下降 35%"],
                "chart": {
                    "type": "bar",
                    "title": "季度缺陷数",
                    "categories": ["Q1", "Q2", "Q3", "Q4"],
                    "series": [{"name": "柔性缺陷", "values": [42, 38, 25, 19]}],
                },
                "notes": "图表数据来源：台账 [1]。",
            },
            {
                "title": "故障类型占比",
                "chart": {
                    "type": "pie",
                    "title": "占比分析",
                    "categories": ["拉出值", "导高", "磨耗"],
                    "series": [{"name": "占比", "values": [45, 35, 20]}],
                },
            },
        ]

        # 1. Forced Track-A zero-dep fallback preserves chart data as table
        with mock.patch(
            "wiki_context.ooxml_builder.optional_office_available",
            return_value={"python-docx": False, "openpyxl": False, "python-pptx": False},
        ):
            fb_bytes = build_pptx_with_template(slides=chart_slides, title="降级验证", template_bytes=potx_bytes)
        with tempfile.TemporaryDirectory() as td:
            fb_p = Path(td) / "fallback.pptx"
            fb_p.write_bytes(fb_bytes)
            with zipfile.ZipFile(fb_p, "r") as zfb:
                self.assertIsNone(zfb.testzip())
            ext_fb = extract_document(fb_p)
            self.assertTrue(ext_fb.usable)
            self.assertIn("柔性缺陷", ext_fb.markdown)

        # 2. Track-B [office] native python-pptx template + native chart path when installed
        if optional_office_available().get("python-pptx"):
            rich_bytes = build_pptx_with_template(slides=chart_slides, title="母版图表汇报", template_bytes=potx_bytes)
            with tempfile.TemporaryDirectory() as td:
                rp = Path(td) / "templated.pptx"
                rp.write_bytes(rich_bytes)
                with zipfile.ZipFile(rp, "r") as zf_r:
                    self.assertIsNone(zf_r.testzip())
                    names = zf_r.namelist()
                    self.assertIn("ppt/charts/chart1.xml", names)
                    self.assertIn("ppt/charts/chart2.xml", names)
                    self.assertIn("AA11BB", zf_r.read("ppt/theme/theme1.xml").decode("utf-8"))
                ext_r = extract_document(rp)
                self.assertTrue(ext_r.usable)
                self.assertIn("季度缺陷趋势", ext_r.markdown)
                insp_r = inspect_office_file(rp)
                self.assertEqual(insp_r["format"], "pptx")
                self.assertEqual(insp_r["slide_count"], 3)

    def test_xlsx_openpyxl_charts_cf_numfmt_and_fallback(self) -> None:
        rich_sheets = [
            {
                "name": "KPI指标",
                "headers": ["季度", "检测里程", "缺陷率", "同比增量"],
                "rows": [
                    ["Q1", 1200, 0.042, "=B2-1000"],
                    ["Q2", 1450, 0.031, "=B3-B2"],
                    ["Q3", 1680, 0.024, "=B4-B3"],
                ],
                "number_formats": {"检测里程": "integer", "缺陷率": "percent", "D": "#,##0"},
                "conditional_formats": [
                    {"type": "data_bar", "col": 1, "color": "2563EB"},
                    {"type": "color_scale", "range": "C2:C4"},
                    {"type": "cell_is", "range": "D2:D4", "operator": "greaterThan", "formula": ["200"]},
                ],
                "charts": [
                    {"type": "bar", "title": "里程增长", "categories_col": 0, "data_cols": [1, 3]},
                    {"type": "line", "title": "缺陷率走势", "categories_col": 0, "data_cols": [2]},
                    {"type": "pie", "title": "里程分布", "categories_col": 0, "data_cols": [1]},
                ],
            }
        ]

        # 1. Track-A forced zero-dep fallback succeeds cleanly
        with mock.patch(
            "wiki_context.ooxml_builder.optional_office_available",
            return_value={"python-docx": False, "openpyxl": False, "python-pptx": False},
        ):
            fb_xlsx = build_xlsx(sheets=rich_sheets)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "fb.xlsx"
            fp.write_bytes(fb_xlsx)
            with zipfile.ZipFile(fp, "r") as zfb:
                self.assertIsNone(zfb.testzip())
            insp_fb = inspect_office_file(fp)
            self.assertTrue(insp_fb["sheets"][0]["has_formulas"])

        # 2. Track-B [office] openpyxl native chart + CF + numFmt path when installed
        if optional_office_available().get("openpyxl"):
            rich_xlsx = build_xlsx(sheets=rich_sheets)
            with tempfile.TemporaryDirectory() as td:
                rp = Path(td) / "rich.xlsx"
                rp.write_bytes(rich_xlsx)
                with zipfile.ZipFile(rp, "r") as zf_r:
                    self.assertIsNone(zf_r.testzip())
                    names = zf_r.namelist()
                    self.assertIn("xl/charts/chart1.xml", names)
                    self.assertIn("xl/charts/chart2.xml", names)
                    self.assertIn("xl/charts/chart3.xml", names)
                    self.assertIn("<conditionalFormatting", zf_r.read("xl/worksheets/sheet1.xml").decode("utf-8"))
                    self.assertIn('fullCalcOnLoad="1"', zf_r.read("xl/workbook.xml").decode("utf-8"))
                insp = inspect_office_file(rp)
                self.assertEqual(insp["format"], "xlsx")
                self.assertEqual(insp["sheets"][0]["name"], "KPI指标")
                self.assertTrue(insp["sheets"][0]["has_formulas"])
                ext = extract_document(rp)
                self.assertTrue(ext.usable)
                self.assertIn("检测里程", ext.markdown)

                # Confirm OOXMLPatchEngine remains strictly stdlib & preserves formulas/fidelity
                patched_rich = OOXMLPatchEngine.patch_xlsx_bytes(
                    rich_xlsx,
                    [{"sheet": "KPI指标", "cell": "B2", "value": 1300}],
                )
                with zipfile.ZipFile(io.BytesIO(patched_rich), "r") as zfp:
                    self.assertIsNone(zfp.testzip())
                    self.assertEqual(zfp.read("xl/charts/chart1.xml"), zipfile.ZipFile(rp, "r").read("xl/charts/chart1.xml"))


if __name__ == "__main__":
    unittest.main()
