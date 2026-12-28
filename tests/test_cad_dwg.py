"""Unit & integration tests for native ASCII DXF and external-converter DWG extraction."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.cad_dwg import _decode_dxf_text  # noqa: E402
from wiki_context.extract import extract_document, supports_native  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.policy import source_skip_reason  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _build_sample_dxf(*, codepage: str = "ANSI_936", acad_ver: str = "AC1018") -> str:
    pairs = [
        ("0", "SECTION"), ("2", "HEADER"),
        ("9", "$ACADVER"), ("1", acad_ver),
        ("9", "$DWGCODEPAGE"), ("3", codepage),
        ("0", "ENDSEC"),
        ("0", "SECTION"), ("2", "BLOCKS"),
        ("0", "BLOCK"), ("2", "LEGEND_BLK"),
        ("0", "TEXT"), ("8", "0"), ("1", "图例：红线为接触线中心"),
        ("0", "ENDBLK"),
        ("0", "ENDSEC"),
        ("0", "SECTION"), ("2", "ENTITIES"),
        # INSERT + ATTRIB title block
        ("0", "INSERT"), ("8", "TITLE"), ("2", "TITLE_BLOCK"),
        ("0", "ATTRIB"), ("8", "TITLE"), ("2", "图名"), ("1", "刚性接触网悬挂装配图"),
        ("0", "ATTRIB"), ("8", "TITLE"), ("2", "图号"), ("1", "GW-CAD-2026-01"),
        ("0", "ATTRIB"), ("8", "TITLE"), ("2", "比例"), ("1", "1:50"),
        ("0", "SEQEND"),
        # Reference LEGEND_BLK so its block text is included
        ("0", "INSERT"), ("8", "0"), ("2", "LEGEND_BLK"),
        # TEXT with %%c / %%d / %%p & \U+
        ("0", "TEXT"), ("8", "NOTES"), ("10", "10"), ("20", "100"),
        ("1", r"导线直径 %%c15mm，偏差 %%p0.5mm，角度 30%%d \U+00B11"),
        # MTEXT with formatting codes, \P, stacked fraction, \M+5 (GBK bytes for "导高")
        ("0", "MTEXT"), ("8", "NOTES"), ("10", "10"), ("20", "80"),
        ("3", r"{\fSimSun|b0|i0;\H2.5;技术要求："),
        ("1", r"\M+5B5BC\M+5B8DF 4050mm\P螺栓力矩 \S1^2; 拧紧}"),
        # DIMENSION with <> + measurement 42
        ("0", "DIMENSION"), ("8", "DIM"), ("10", "20"), ("20", "60"),
        ("1", "净空 <> mm"), ("42", "4250.0"),
        # MULTILEADER
        ("0", "MULTILEADER"), ("8", "NOTES"), ("10", "10"), ("20", "40"),
        ("304", "锚段关节检修孔位置"),
        ("0", "ENDSEC"),
        ("0", "EOF"),
    ]
    return "\n".join(f"{c}\n{v}" for c, v in pairs) + "\n"


class CadDxfAndDwgTest(unittest.TestCase):
    def test_policy_admits_dxf_and_dwg_with_large_source_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for ext in (".dxf", ".dwg"):
                fp = root / f"drawing{ext}"
                # 3 MiB > default 2 MiB max_doc_bytes, must still be admitted under max_source_bytes
                fp.write_bytes(b"0" * (3 * 1024 * 1024))
                self.assertTrue(supports_native(fp), ext)
                self.assertIsNone(source_skip_reason(fp, f"cad/drawing{ext}"), ext)

    def test_decode_dxf_text_escapes(self) -> None:
        self.assertEqual(
            _decode_dxf_text(r"{\fSimSun|b0;直径%%c12%%p0.2\P倾角45%%d \S3^4;}"),
            "直径Ø12±0.2\n倾角45° 3/4",
        )
        # GBK hex for "中文" = D6D0 CEC4
        self.assertEqual(_decode_dxf_text(r"\M+5D6D0\M+5CEC4"), "中文")
        self.assertEqual(_decode_dxf_text(r"100%%%合格"), "100%合格")

    def test_ascii_dxf_gbk_full_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "assembly.dxf"
            fp.write_bytes(_build_sample_dxf().encode("gb18030"))
            doc = extract_document(fp)
            self.assertEqual(doc.method, "native-dxf")
            self.assertTrue(doc.usable)
            self.assertEqual(doc.metadata["encoding"], "gb18030")
            for expected in (
                "## 图签与块属性",
                "| TITLE_BLOCK | 图名 | 刚性接触网悬挂装配图 |",
                "| TITLE_BLOCK | 图号 | GW-CAD-2026-01 |",
                "导线直径 Ø15mm，偏差 ±0.5mm，角度 30° ±1",
                "技术要求：导高 4050mm / 螺栓力矩 1/2 拧紧",
                "净空 4250 mm",
                "锚段关节检修孔位置",
                "LEGEND_BLK",
                "图例：红线为接触线中心",
            ):
                self.assertIn(expected, doc.markdown)

    def test_binary_dxf_refused_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "bin.dxf"
            fp.write_bytes(b"AutoCAD Binary DXF\r\n\x1a\x00" + b"\xff" * 64)
            doc = extract_document(fp)
            self.assertFalse(doc.usable)
            self.assertEqual(doc.markdown, "")
            self.assertTrue(doc.metadata.get("binary_dxf"))

    def test_dwg_missing_converter_skips_without_garbage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="CadKB", layout="zh")
            cad_dir = v / "史料" / "图纸"
            cad_dir.mkdir(parents=True, exist_ok=True)
            dwg_fp = cad_dir / "track_plan.dwg"
            dwg_fp.write_bytes(b"AC1032" + b"\x00\x01\xff\xfe" * 32)

            with (
                mock.patch.dict(os.environ, {"WCTX_DWG_CONVERTER_CMD": ""}, clear=False),
                mock.patch("wiki_context.cad_dwg.resolve_external_tool", return_value=None),
            ):
                doc = extract_document(dwg_fp)
                self.assertEqual(doc.method, "dwg-unconverted")
                self.assertFalse(doc.usable)
                self.assertEqual(doc.markdown, "")
                self.assertEqual(doc.metadata["dwg_version"], "AutoCAD 2018+")
                self.assertTrue(doc.metadata["converter_missing"])
                self.assertIn("dwg2dxf", doc.warnings[0])

                # End-to-end sync must NOT write a garbage mirror
                res = sync_vault(v)
                self.assertEqual(res["failed"], 1)
                self.assertFalse((v / "史料_md" / "图纸" / "track_plan.dwg.md").exists())

    def test_dwg_invalid_header(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "broken.dwg"
            fp.write_bytes(b"NOTDWG123456")
            doc = extract_document(fp)
            self.assertFalse(doc.usable)
            self.assertIn("Unrecognized .dwg header", doc.warnings[0])

    def test_dwg_via_dwg2dxf_and_search(self) -> None:
        dxf_txt = _build_sample_dxf(codepage="UTF-8", acad_ver="AC1032")

        def _fake_run(argv, **_kw):
            # Simulate dwg2dxf -o <out_dxf> <in_dwg>
            out_idx = argv.index("-o") + 1
            Path(argv[out_idx]).write_text(dxf_txt, encoding="utf-8")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="CadKB", layout="zh")
            cad_dir = v / "史料" / "图纸"
            cad_dir.mkdir(parents=True, exist_ok=True)
            dwg_fp = cad_dir / "catenary_detail.dwg"
            dwg_fp.write_bytes(b"AC1032" + b"\x00" * 64)

            def _fake_resolve(name: str):
                return "/usr/bin/dwg2dxf" if name == "dwg2dxf" else None

            with (
                mock.patch.dict(os.environ, {"WCTX_DWG_CONVERTER_CMD": ""}, clear=False),
                mock.patch("wiki_context.cad_dwg.resolve_external_tool", side_effect=_fake_resolve),
                mock.patch("wiki_context.cad_dwg.subprocess.run", side_effect=_fake_run) as run_mock,
            ):
                sync_vault(v)
                self.assertTrue(run_mock.called)
                # Must never pass shell=True
                self.assertFalse(run_mock.call_args.kwargs.get("shell", False))

            svc = KBService(v)
            try:
                res = svc.tool_context({"question": "GW-CAD-2026-01 导高和净空是多少"})
                self.assertIn("4050mm", res["context_markdown"])
                self.assertIn("4250 mm", res["context_markdown"])
                self.assertTrue(any("catenary_detail.dwg" in h["source"] for h in res["primary_hits"]))
            finally:
                svc.close()

    def test_dwg_via_oda_and_custom_cmd(self) -> None:
        dxf_txt = _build_sample_dxf(codepage="UTF-8", acad_ver="AC1027")

        with tempfile.TemporaryDirectory() as td:
            dwg_fp = Path(td) / "station.dwg"
            dwg_fp.write_bytes(b"AC1027" + b"\x00" * 64)

            # 1. ODAFileConverter fallback
            def _fake_oda_run(argv, **_kw):
                out_dir = Path(argv[2])
                (out_dir / "station.dxf").write_text(dxf_txt, encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.dict(os.environ, {"WCTX_DWG_CONVERTER_CMD": ""}, clear=False),
                mock.patch(
                    "wiki_context.cad_dwg.resolve_external_tool",
                    side_effect=lambda n: "/usr/bin/ODAFileConverter" if n == "ODAFileConverter" else None,
                ),
                mock.patch("wiki_context.cad_dwg.subprocess.run", side_effect=_fake_oda_run) as m_oda,
            ):
                doc_oda = extract_document(dwg_fp)
                self.assertEqual(doc_oda.method, "dwg-via-dxf")
                self.assertEqual(doc_oda.metadata["dwg_converter"], "ODAFileConverter")
                self.assertTrue(doc_oda.usable)
                self.assertFalse(m_oda.call_args.kwargs.get("shell", False))

            # 2. Custom WCTX_DWG_CONVERTER_CMD (safe shlex.split, no shell=True)
            def _fake_custom_run(argv, **_kw):
                self.assertEqual(argv[0], "myconv")
                Path(argv[2]).write_text(dxf_txt, encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            with (
                mock.patch.dict(
                    os.environ,
                    {"WCTX_DWG_CONVERTER_CMD": "myconv {input} {output_dxf}"},
                    clear=False,
                ),
                mock.patch("wiki_context.cad_dwg.resolve_external_tool", return_value=None),
                mock.patch("wiki_context.cad_dwg.subprocess.run", side_effect=_fake_custom_run) as m_cus,
            ):
                doc_cus = extract_document(dwg_fp)
                self.assertEqual(doc_cus.method, "dwg-via-dxf")
                self.assertEqual(doc_cus.metadata["dwg_converter"], "custom")
                self.assertTrue(doc_cus.usable)
                self.assertFalse(m_cus.call_args.kwargs.get("shell", False))


if __name__ == "__main__":
    unittest.main()
