"""Tests for structured Office inspection, isolated preview rendering, soffice discovery, and doctor."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.office_preview import inspect_office_file, render_office_preview  # noqa: E402
from wiki_context.ooxml_builder import build_docx, build_pptx, build_xlsx  # noqa: E402
from wiki_context.ops import run_doctor  # noqa: E402
from wiki_context.state_lock import resolve_external_tool  # noqa: E402


class TestOfficePreview(unittest.TestCase):
    def test_inspect_docx_xlsx_pptx_structures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            docx_p = root / "sample.docx"
            docx_p.write_bytes(
                build_docx(
                    title="架构说明",
                    markdown="## 第一章\n\n包含 **加粗** 和普通文本。\n",
                    include_report_header=False,
                )
            )
            docx_info = inspect_office_file(docx_p)
            self.assertEqual(docx_info["format"], "docx")
            self.assertEqual(docx_info["outline"][0]["text"], "第一章")
            self.assertTrue(any(r["bold"] for p in docx_info["paragraphs"] for r in p["runs"]))

            # XLSX with > 50 rows, merges & formulas
            rows_60 = [[f"Row-{i}", i, f"=B{i + 1}*2"] for i in range(1, 61)]
            xlsx_p = root / "data.xlsx"
            xlsx_p.write_bytes(
                build_xlsx(
                    sheets=[
                        {
                            "name": "Summary",
                            "headers": ["Name", "Val", "Double"],
                            "rows": rows_60,
                            "merges": ["A1:A1"],
                        }
                    ]
                )
            )
            xlsx_info = inspect_office_file(xlsx_p)
            self.assertEqual(xlsx_info["format"], "xlsx")
            sh = xlsx_info["sheets"][0]
            self.assertEqual(sh["headers"], ["Name", "Val", "Double"])
            self.assertEqual(len(sh["rows"]), 50)
            self.assertTrue(sh["truncated"])
            self.assertEqual(sh["row_count"], 60)
            self.assertEqual(sh["merges"], ["A1:A1"])
            self.assertTrue(sh["has_formulas"])
            self.assertEqual(sh["formula_cells"]["C2"], "=B2*2")

            pptx_p = root / "slides.pptx"
            pptx_p.write_bytes(
                build_pptx(
                    slides=[
                        {"title": "封面", "bullets": ["要点A", "要点B"], "notes": "演讲者备注"}
                    ]
                )
            )
            pptx_info = inspect_office_file(pptx_p)
            self.assertEqual(pptx_info["format"], "pptx")
            self.assertEqual(pptx_info["slide_count"], 1)
            sl = pptx_info["slides"][0]
            self.assertEqual(sl["title"], "封面")
            self.assertEqual(sl["notes"], "演讲者备注")
            self.assertGreaterEqual(len(sl["text_boxes"]), 2)

    def test_render_preview_degrades_gracefully_without_soffice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docx_p = root / "doc.docx"
            docx_p.write_bytes(build_docx(title="无 soffice 测试", markdown="正文内容"))

            with mock.patch("wiki_context.office_preview.resolve_external_tool", return_value=None):
                res = render_office_preview(docx_p, output_dir=root / "previews", aid="art1", rev=2)

            self.assertFalse(res["ok"])
            self.assertTrue(res["degraded"])
            self.assertEqual(res["reason"], "soffice_unavailable")
            self.assertEqual(res["pages"], [])
            self.assertEqual(res["inspect"]["format"], "docx")

    def test_render_preview_isolated_profile_and_aid_rev_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docx_p = root / "doc.docx"
            docx_p.write_bytes(build_docx(title="预览测试", markdown="正文内容"))
            calls: list[list[str]] = []

            class _FakeProc:
                def __init__(self, cmd: list[str]) -> None:
                    self.cmd = cmd
                    self.pid = 99999
                    self.returncode = 0

                def communicate(self, timeout: float = 30.0):
                    exe = Path(self.cmd[0]).name
                    if exe == "soffice":
                        outdir = Path(self.cmd[self.cmd.index("--outdir") + 1])
                        (outdir / "doc.pdf").write_bytes(b"%PDF-1.4\n%fake\n")
                    elif exe == "pdftoppm":
                        stem = Path(self.cmd[-1])
                        Path(f"{stem}-1.png").write_bytes(b"\x89PNG\r\n\x1a\npage1")
                        Path(f"{stem}-2.png").write_bytes(b"\x89PNG\r\n\x1a\npage2")
                    return "", ""

            def fake_popen(cmd, **_kwargs):
                calls.append(list(cmd))
                return _FakeProc(list(cmd))

            with (
                mock.patch("wiki_context.office_preview.resolve_external_tool", side_effect=lambda n: f"/mock/{n}"),
                mock.patch("wiki_context.office_preview.subprocess.Popen", side_effect=fake_popen),
            ):
                r1 = render_office_preview(docx_p, output_dir=root / "previews", aid="doc1", rev=1)
                self.assertTrue(r1["ok"])
                self.assertFalse(r1["cached"])
                self.assertEqual(r1["page_count"], 2)
                self.assertEqual(len(calls), 2)
                soffice_cmd = calls[0]
                self.assertIn("--headless", soffice_cmd)
                self.assertIn("--norestore", soffice_cmd)
                self.assertTrue(any(arg.startswith("-env:UserInstallation=file://") for arg in soffice_cmd))
                ppm_cmd = calls[1]
                self.assertEqual(ppm_cmd[1:8], ["-png", "-r", "150", "-f", "1", "-l", "20"])

                # Same (aid, rev) hits cache without invoking soffice/pdftoppm again
                r2 = render_office_preview(docx_p, output_dir=root / "previews", aid="doc1", rev=1)
                self.assertTrue(r2["ok"])
                self.assertTrue(r2["cached"])
                self.assertEqual(len(calls), 2)

                # New rev triggers fresh render
                r3 = render_office_preview(docx_p, output_dir=root / "previews", aid="doc1", rev=2)
                self.assertTrue(r3["ok"])
                self.assertFalse(r3["cached"])
                self.assertEqual(len(calls), 4)

    def test_render_preview_timeout_kills_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docx_p = root / "doc.docx"
            docx_p.write_bytes(build_docx(title="超时测试", markdown="正文"))

            class _SlowProc:
                pid = 42424
                returncode = -9

                def communicate(self, timeout: float = 30.0):
                    raise subprocess.TimeoutExpired(cmd=["soffice"], timeout=timeout)

                def wait(self, timeout: float = 5.0):
                    return -9

                def kill(self):
                    pass

            with (
                mock.patch("wiki_context.office_preview.resolve_external_tool", side_effect=lambda n: f"/mock/{n}"),
                mock.patch("wiki_context.office_preview.subprocess.Popen", return_value=_SlowProc()),
                mock.patch("wiki_context.office_preview.os.killpg" if os.name != "nt" else "wiki_context.office_preview._kill_process_group") as kill_mock,
            ):
                res = render_office_preview(docx_p, output_dir=root / "previews", aid="doc-to", rev=0, timeout_sec=0.2)
                self.assertFalse(res["ok"])
                self.assertTrue(res["degraded"])
                self.assertEqual(res["reason"], "soffice_timeout")
                kill_mock.assert_called_once()

    def test_soffice_candidate_resolution_doctor_and_pyproject(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            home_dir = root / "home"
            cfg_dir.mkdir()
            home_dir.mkdir()

            def _only_libreoffice_app(path_obj: Path) -> bool:
                return path_obj.as_posix() == "/Applications/LibreOffice.app/Contents/MacOS/soffice"

            with (
                mock.patch("wiki_context.state_lock.shutil.which", return_value=None),
                mock.patch("wiki_context.state_lock.sys.platform", "darwin"),
                mock.patch.object(Path, "is_file", autospec=True, side_effect=_only_libreoffice_app),
                mock.patch("wiki_context.state_lock.os.access", return_value=True),
            ):
                found = resolve_external_tool("soffice")
                self.assertIsNotNone(found)
                self.assertEqual(Path(found).as_posix(), "/Applications/LibreOffice.app/Contents/MacOS/soffice")

            doc = run_doctor(config_dir=cfg_dir, client_home=home_dir)
            self.assertIn("soffice", doc["tools"])
            self.assertIn("office", doc["tools"])
            check_ids = {c["id"] for c in doc["checks"]}
            self.assertIn("soffice", check_ids)
            self.assertIn("office_optional", check_ids)

            pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
            self.assertEqual(pyproject["project"]["dependencies"], [])
            self.assertEqual(
                pyproject["project"]["optional-dependencies"]["office"],
                ["python-docx>=1.1", "openpyxl>=3.1", "python-pptx>=1.0"],
            )


if __name__ == "__main__":
    unittest.main()
