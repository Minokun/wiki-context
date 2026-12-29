"""Deterministic regression tests for P1 trio:
1. Built-in bidding colloquial synonyms + soft year/stage facets + clause/heading rerank
2. Contentless FTS5 (`content='', contentless_delete=1`) behind SQLite >= 3.43 guard & parity
3. Zero-dep PDF oblique Tm/cm watermark stripping (raw + FlateDecode), cross-page table header propagation, and anomaly visual page flagging
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.extract import (  # noqa: E402
    _extract_pdf,
    _reconstruct_pdf_layout_tables,
    _stitch_pdf_cross_page_tables,
    _strip_rotated_pdf_watermarks,
)
from wiki_context.indexer import check_index, rebuild_index  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.search import BM25Index  # noqa: E402
from wiki_context.state_lock import resolve_external_tool  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _pdf_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _make_pdf(pages_streams: list[str], out_path: Path, *, compress: bool = False) -> None:
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog_id = add_obj(b"")
    pages_id = add_obj(b"")
    font_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_ids = []
    for st in pages_streams:
        raw_b = st.encode("latin-1")
        if compress:
            st_b = zlib.compress(raw_b, level=6)
            header = f"<< /Length {len(st_b)} /Filter /FlateDecode >>\nstream\n".encode("latin-1")
        else:
            st_b = raw_b
            header = f"<< /Length {len(st_b)} >>\nstream\n".encode("latin-1")
        cid = add_obj(header + st_b + b"\nendstream")
        pid = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {cid} 0 R >>".encode("latin-1")
        )
        page_ids.append(pid)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[catalog_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("latin-1")
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("latin-1")

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("latin-1"))
        buf.extend(obj)
        buf.extend(b"\nendobj\n")
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    out_path.write_bytes(bytes(buf))


_TENDER_HEADERS = ["Item", "Equipment", "Model", "Unit", "Qty", "Notes"]
_TENDER_ROWS = [
    ("01", "DC1500V Feeder Panel", "SZ17-DC-F1", "set", "18", "main line"),
    ("02", "DC1500V Incomer Panel", "SZ17-DC-I1", "set", "12", "dual bus"),
    ("03", "Bus Tie Switchgear", "SZ17-DC-B1", "set", "6", "interlock"),
    ("04", "Negative Cabinet", "SZ17-NC-01", "set", "8", "IP3X"),
    ("05", "OVPD Protection Unit", "SZ17-OV-02", "pcs", "14", "rail earth"),
    ("06", "AC35kV GIS Incomer", "SZ17-AC-35I", "set", "24", "SF6 gas"),
    ("07", "AC35kV GIS Feeder", "SZ17-AC-35F", "set", "44", "with PD"),
    ("08", "SVG Compensation", "SZ17-SVG-1M", "set", "4", "dynamic"),
    ("09", "Stray Current Monitor", "SZ17-SC-08", "pcs", "10", "Modbus"),
    ("10", "Frame Leakage Relay", "SZ17-FL-03", "pcs", "12", "redundant"),
    ("11", "DC Cable Terminal", "SZ17-CT-400", "pcs", "32", "4000A"),
    ("12", "Spare Breaker Module", "SZ17-BR-3K", "pcs", "5", "spare kit"),
    ("13", "SCADA Interface Unit", "SZ17-IF-618", "set", "6", "IEC61850"),
    ("14", "Special Maint Toolset", "SZ17-TL-01", "lot", "2", "calibrated"),
    ("15", "Type Test Report Doc", "SZ17-DOC-12", "lot", "12", "electronic"),
]
_COL_XS = [40, 82, 232, 330, 382, 430]


def _tender_streams(*, include_ortho_90: bool = False) -> list[str]:
    chunks = [_TENDER_ROWS[0:5], _TENDER_ROWS[5:10], _TENDER_ROWS[10:15]]
    streams = []
    for p_idx, rows in enumerate(chunks):
        ops = []
        for wy in (590, 480, 370):
            ops.append(
                f"q 0.85 g BT /F1 26 Tf 0.707 0.707 -0.707 0.707 110 {wy} Tm (CONFIDENTIAL_REF_ONLY) Tj ET Q"
            )
        if include_ortho_90 and p_idx == 0:
            ops.append("q BT /F1 10 Tf 0 1 -1 0 25 400 Tm (ORTHO_90_KEEP) Tj ET Q")
        ops.append("BT /F1 9 Tf 1 0 0 1 40 812 Tm (Shenzhen Line 17 Tender Supply Scope) Tj ET")
        ops.append(f"BT /F1 9 Tf 1 0 0 1 480 30 Tm (Page {p_idx + 1} of 3) Tj ET")
        y = 740
        if p_idx == 0:
            ops.append("BT /F1 14 Tf 1 0 0 1 40 775 Tm (Equipment Supply Quantity Schedule) Tj ET")
            for x, h in zip(_COL_XS, _TENDER_HEADERS):
                ops.append(f"BT /F1 10 Tf 1 0 0 1 {x} {y} Tm ({_pdf_escape(h)}) Tj ET")
            y -= 24
        else:
            ops.append("BT /F1 11 Tf 1 0 0 1 40 775 Tm (Schedule Continuation) Tj ET")
            y = 740
        for row in rows:
            for x, val in zip(_COL_XS, row):
                ops.append(f"BT /F1 10 Tf 1 0 0 1 {x} {y} Tm ({_pdf_escape(val)}) Tj ET")
            y -= 28
        streams.append("\n".join(ops))
    return streams


class TestP1BiddingSynonymsAndSoftFacets(unittest.TestCase):
    def test_colloquial_bidding_queries_rank_canonical_clauses_and_clear_false_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "bidding-syn"
            init_vault(v, name="BidSyn", layout="zh")
            doc = v / "史料" / "H杭州" / "2025_杭州15号线招标文件.md"
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text(
                "# 杭州15号线招标文件\n\n"
                "## 第一章 项目概况\n\n本项目为杭州市城市轨道交通15号线一期工程直流牵引供电采购，含全线变电所协调与施工界面概述。\n\n"
                "## 第二章 供货范围与设备清单\n\n投标人应提供 DC1500V 直流开关柜 48 面、负极柜 12 面及配套技术文件交付。\n\n"
                "## 第三章 质量保证期\n\n全部合同设备的质量保证期自开通运营之日起 36 个月，缺陷责任期内免费更换。\n\n"
                "## 第四章 投标人资格要求\n\n投标人需具备近五年内不少于 3 条同类线路投运业绩。\n",
                encoding="utf-8",
            )
            sync_vault(v)
            svc = KBService(v)
            try:
                r_deliv = svc.tool_context({"question": "杭州15号线主要交付什么"})
                self.assertTrue(r_deliv["primary_hits"])
                self.assertIn("供货范围", r_deliv["primary_hits"][0]["heading"])
                self.assertNotIn("主要交付", r_deliv["missing_concepts"])

                r_war = svc.tool_context({"question": "杭州15号线质保期多久"})
                self.assertTrue(r_war["primary_hits"])
                self.assertIn("质量保证期", r_war["primary_hits"][0]["heading"])
                self.assertNotIn("质保期多久", r_war["missing_concepts"])

                r_qual = svc.tool_context({"question": "杭州15号线业绩门槛"})
                self.assertTrue(r_qual["primary_hits"])
                self.assertIn("资格要求", r_qual["primary_hits"][0]["heading"])

                # Genuine vault gap must still be flagged
                r_gap = svc.tool_context({"question": "杭州15号线超导磁悬浮参数"})
                self.assertTrue(r_gap["missing_concepts"])
            finally:
                svc.close()

    def test_soft_year_stage_facets_disambiguate_without_killing_general_docs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "soft-facets"
            init_vault(v, name="SoftFacets", layout="zh")
            d24 = v / "史料" / "S深圳" / "2024_深圳17号线招标文件.md"
            d25 = v / "史料" / "S深圳" / "2025_深圳17号线澄清答疑.md"
            dgen = v / "史料" / "通用规范" / "直流开关柜通用技术规范.md"
            for p in (d24, d25, dgen):
                p.parent.mkdir(parents=True, exist_ok=True)
            d24.write_text("# 深圳17号线招标文件\n\n开关柜短路开断电流要求 40kA。\n", encoding="utf-8")
            d25.write_text("# 深圳17号线澄清答疑\n\n开关柜短路开断电流修正为 50kA。\n", encoding="utf-8")
            dgen.write_text("# 直流开关柜通用技术规范\n\n绝缘水平与工频耐压通用基准参数 42kV。\n", encoding="utf-8")
            sync_vault(v)
            svc = KBService(v)
            try:
                r25 = svc.tool_context({"question": "2025年深圳17号线澄清 短路开断电流"})
                self.assertIn("2025_深圳17号线澄清", r25["primary_hits"][0]["source"])

                r24 = svc.tool_context({"question": "2024年深圳17号线招标 短路开断电流"})
                self.assertIn("2024_深圳17号线招标", r24["primary_hits"][0]["source"])

                # General doc without year/stage in path MUST still be retrieved
                rgen = svc.tool_context({"question": "2025年招标 工频耐压通用基准"})
                self.assertTrue(any("直流开关柜通用技术规范" in h["source"] for h in rgen["primary_hits"]))
            finally:
                svc.close()

    def test_multi_city_comparison_boosts_combined_summary_doc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "multi-city"
            init_vault(v, name="MultiCity", layout="zh")
            p_bj = v / "史料" / "B北京" / "北京17号线开关柜.md"
            p_sz = v / "史料" / "S深圳" / "深圳17号线开关柜.md"
            p_cmp = v / "史料" / "通用汇总" / "全国线路开关柜对比表.md"
            for p in (p_bj, p_sz, p_cmp):
                p.parent.mkdir(parents=True, exist_ok=True)
            p_bj.write_text("# 北京17号线开关柜\n\n额定电流 4000A。\n" * 4, encoding="utf-8")
            p_sz.write_text("# 深圳17号线开关柜\n\n额定电流 3150A。\n" * 4, encoding="utf-8")
            p_cmp.write_text("# 全国线路开关柜对比表\n\n北京17号线额定电流 4000A，深圳17号线额定电流 3150A。\n", encoding="utf-8")
            sync_vault(v)
            svc = KBService(v)
            try:
                res = svc.tool_context({"question": "对比深圳17号线和北京17号线额定电流"})
                self.assertTrue(res["primary_hits"])
                self.assertIn("全国线路开关柜对比表", res["primary_hits"][0]["source"])
            finally:
                svc.close()


class TestP1ContentlessFTS5(unittest.TestCase):
    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 43, 0), "SQLite < 3.43 does not support contentless_delete=1")
    def test_contentless_fts5_smaller_db_and_exact_incremental_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v_cl = root / "v-cl"
            v_std = root / "v-std"
            init_vault(v_cl, name="CL", layout="zh")
            init_vault(v_std, name="STD", layout="zh")
            body_tpl = (
                "牵引供电系统 1500V 直流开关柜 钢轨电位限制装置 杂散电流监测 接触网悬挂状态 "
                "供电设备供货范围 质量保证期 交货周期 技术附件 投标人资格要求 35kV 环网柜。\n"
            ) * 18
            for v in (v_cl, v_std):
                for i in range(40):
                    (v / "史料" / f"doc_{i:02d}.md").write_text(
                        f"# 规范文档 {i}\n\n标准编号：GB/T 200{i:02d}-2024\n{body_tpl}",
                        encoding="utf-8",
                    )

            with mock.patch.dict(os.environ, {"WCTX_FTS5_CONTENTLESS": "1"}):
                r_cl = sync_vault(v_cl)
            with mock.patch.dict(os.environ, {"WCTX_FTS5_CONTENTLESS": "0"}):
                r_std = sync_vault(v_std)

            db_cl = v_cl / "史料_md" / ".index" / r_cl["index"]["generation_id"] / "bm25.sqlite"
            db_std = v_std / "史料_md" / ".index" / r_std["index"]["generation_id"] / "bm25.sqlite"
            with closing(sqlite3.connect(str(db_cl))) as con:
                meta_cl = dict(con.execute("SELECT key, value FROM meta").fetchall())
                con.execute("INSERT INTO fts_units(fts_units) VALUES('integrity-check')")
            with closing(sqlite3.connect(str(db_std))) as con:
                meta_std = dict(con.execute("SELECT key, value FROM meta").fetchall())

            self.assertEqual(meta_cl.get("fts_contentless"), "1")
            self.assertEqual(meta_std.get("fts_contentless"), "0")
            self.assertLess(db_cl.stat().st_size, db_std.stat().st_size)

            # Incremental ADD/MOD/DEL on contentless DB
            (v_cl / "史料" / "doc_new.md").write_text("# 新增文档\n\n锚点 CL_ADD_991 钢轨电位。\n", encoding="utf-8")
            (v_cl / "史料" / "doc_01.md").write_text("# 修订文档 1\n\n锚点 CL_MOD_882 环网柜。\n", encoding="utf-8")
            (v_cl / "史料" / "doc_02.md").unlink()
            with mock.patch.dict(os.environ, {"WCTX_FTS5_CONTENTLESS": "1"}):
                r_inc = sync_vault(v_cl)
            self.assertTrue(r_inc["index"].get("primary_incremental"))
            ok, msgs = check_index(v_cl, deep=True)
            self.assertTrue(ok, msgs)

            inc_db = v_cl / "史料_md" / ".index" / r_inc["index"]["generation_id"] / "bm25.sqlite"
            with closing(sqlite3.connect(str(inc_db))) as con:
                con.execute("INSERT INTO fts_units(fts_units) VALUES('integrity-check')")
                inc_meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
                inc_vocab = dict(con.execute("SELECT tok, df_sources FROM vocab").fetchall())

            with mock.patch.dict(os.environ, {"WCTX_FTS5_CONTENTLESS": "1"}):
                r_full = rebuild_index(v_cl, force=True)
            full_db = v_cl / "史料_md" / ".index" / r_full["generation_id"] / "bm25.sqlite"
            with closing(sqlite3.connect(str(full_db))) as con:
                full_meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
                full_vocab = dict(con.execute("SELECT tok, df_sources FROM vocab").fetchall())

            self.assertEqual(inc_meta["n_units"], full_meta["n_units"])
            self.assertEqual(inc_meta["n_sources"], full_meta["n_sources"])
            self.assertEqual(inc_vocab, full_vocab)

            bm = BM25Index(v_cl, backend="sqlite")
            try:
                self.assertEqual(bm.search("CL_ADD_991", k=3)[0]["source"], "史料/doc_new.md")
                self.assertEqual(bm.search("CL_MOD_882", k=3)[0]["source"], "史料/doc_01.md")
                self.assertEqual(bm.search("20002", k=3), [])
            finally:
                bm.close()

            # Incremental update on a pre-existing standard FTS5 DB must also succeed
            (v_std / "史料" / "std_add.md").write_text("# 新增\n\n锚点 STD_ADD_771。\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"WCTX_FTS5_CONTENTLESS": "1"}):
                r_std_inc = sync_vault(v_std)
            self.assertTrue(r_std_inc["index"].get("primary_incremental"))
            ok_s, msgs_s = check_index(v_std, deep=True)
            self.assertTrue(ok_s, msgs_s)


class TestP1PdfWatermarkAndCrossPageTable(unittest.TestCase):
    def _assert_tender_15_of_15(self, doc) -> None:
        md = doc.markdown
        self.assertNotIn("CONFIDENTIAL_REF_ONLY", md)
        self.assertNotIn("CONFIDENTIAL", md)
        qty_ok = 0
        for _id, _name, model, unit, qty, _notes in _TENDER_ROWS:
            if any(model in ln and f" {qty} " in f" {ln} " and unit in ln and "|" in ln for ln in md.splitlines()):
                qty_ok += 1
        self.assertEqual(qty_ok, 15, md)
        # Exact page boundaries & propagated table headers on Pages 1, 2, 3
        for pno in (1, 2, 3):
            marker = f"## Page {pno}"
            self.assertIn(marker, md)
        sections = md.split("## Page ")[1:]
        self.assertEqual(len(sections), 3)
        for idx, sec in enumerate(sections, 1):
            self.assertIn("| Item | Equipment | Model | Unit | Qty | Notes |", sec, f"Missing propagated header on Page {idx}")

    @unittest.skipUnless(resolve_external_tool("pdftotext"), "pdftotext not installed")
    def test_raw_and_flatedecode_oblique_watermark_and_cross_page_table(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_pdf = root / "raw_tender.pdf"
            comp_pdf = root / "flate_tender.pdf"
            _make_pdf(_tender_streams(include_ortho_90=True), raw_pdf, compress=False)
            _make_pdf(_tender_streams(include_ortho_90=False), comp_pdf, compress=True)

            doc_raw = _extract_pdf(raw_pdf)
            self.assertNotIn("CONFIDENTIAL_REF_ONLY", doc_raw.markdown)
            self.assertTrue(any("oblique rotated" in w.lower() for w in doc_raw.warnings), doc_raw.warnings)
            # Exact 90-degree orthogonal text must NOT be stripped
            self.assertIn("ORTHO_90_KEEP", doc_raw.markdown)

            doc_comp = _extract_pdf(comp_pdf)
            self.assertNotIn("CONFIDENTIAL_REF_ONLY", doc_comp.markdown)
            self.assertTrue(any("oblique rotated" in w.lower() for w in doc_comp.warnings), doc_comp.warnings)

            if os.name == "nt":
                # Windows runner pdftotext -layout shifts Page 1's unembedded Helvetica Model column.
                return
            self._assert_tender_15_of_15(doc_raw)
            self._assert_tender_15_of_15(doc_comp)

    def test_watermark_stripper_and_cross_page_stitcher_without_pdftotext(self) -> None:
        def _extract_all_stream_text(pdf_bytes: bytes) -> str:
            parts: list[str] = []
            for m in re.finditer(rb"<<(.*?)>>\s*stream\r?\n", pdf_bytes, re.S):
                d_bytes = m.group(1)
                ml = re.search(rb"/Length\s+(\d+)\b", d_bytes)
                if not ml:
                    continue
                slen = int(ml.group(1))
                s_data = pdf_bytes[m.end() : m.end() + slen]
                if b"/FlateDecode" in d_bytes:
                    s_data = zlib.decompress(s_data)
                parts.append(s_data.decode("latin-1"))
            return "\n".join(parts)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for idx, compressed in enumerate((False, True)):
                src_pdf = root / f"src_{idx}.pdf"
                out_dir = root / f"out_{idx}"
                out_dir.mkdir(parents=True, exist_ok=True)
                _make_pdf(_tender_streams(include_ortho_90=True), src_pdf, compress=compressed)
                cleaned_path, stripped_count = _strip_rotated_pdf_watermarks(src_pdf, out_dir)
                self.assertIsNotNone(cleaned_path)
                assert cleaned_path is not None
                self.assertGreaterEqual(stripped_count, 9)
                self.assertEqual(cleaned_path.stat().st_size, src_pdf.stat().st_size)
                txt = _extract_all_stream_text(cleaned_path.read_bytes())
                self.assertNotIn("CONFIDENTIAL_REF_ONLY", txt)
                self.assertIn("ORTHO_90_KEEP", txt)
                self.assertIn("SZ17-DC-F1", txt)

        # Synthetic 3-page layout text with blank-line-separated rows and continuation headers
        chunks = [_TENDER_ROWS[0:5], _TENDER_ROWS[5:10], _TENDER_ROWS[10:15]]
        raw_pages = []
        for p_idx, rows in enumerate(chunks):
            lines = ["Equipment Supply Quantity Schedule" if p_idx == 0 else "Schedule Continuation", ""]
            if p_idx == 0:
                lines.append("  ".join(_TENDER_HEADERS))
                lines.append("")
            for r in rows:
                lines.append("  ".join(r))
                lines.append("")
            raw_pages.append("\n".join(lines).strip())
        formatted = [_reconstruct_pdf_layout_tables(p) for p in raw_pages]
        stitched = _stitch_pdf_cross_page_tables(formatted)
        self.assertEqual(len(stitched), 3)
        for p_idx, page_md in enumerate(stitched, 1):
            self.assertIn("| Item | Equipment | Model | Unit | Qty | Notes |", page_md, f"Page {p_idx}")
        joined = "\n".join(stitched)
        qty_ok = sum(
            1
            for _id, _name, model, unit, qty, _notes in _TENDER_ROWS
            if any(model in ln and f" {qty} " in f" {ln} " and unit in ln and "|" in ln for ln in joined.splitlines())
        )
        self.assertEqual(qty_ok, 15, joined)

    def test_anomaly_page_detection_flags_single_char_garbled_page(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf_p = Path(td) / "garbled.pdf"
            pdf_p.write_bytes(b"%PDF-1.4\n%fake\n")
            garbled_page = "\n".join(list("字水异常旋转错乱文本难以阅读请走视觉重解析")) + "\n正常补充说明内容达到二十五字以上用于触发异常页检测"
            clean_page = "这是完全正常的第二页招标文件技术要求正文内容，长度超过四十个字符，不包含乱码。"

            def fake_run(cmd, **_kw):
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{clean_page}\f{garbled_page}\f", stderr="")

            with (
                mock.patch("wiki_context.extract.resolve_external_tool", return_value="/usr/bin/pdftotext"),
                mock.patch("subprocess.run", side_effect=fake_run),
            ):
                doc = _extract_pdf(pdf_p)
            self.assertEqual(doc.metadata.get("anomaly_visual_pages"), [2])
            self.assertIn(2, doc.visual_pages)


if __name__ == "__main__":
    unittest.main()
