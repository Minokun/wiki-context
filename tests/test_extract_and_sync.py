"""Tests for native OOXML/CSV extraction, admission policy, and incremental sync."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.config import VaultConfig, normalize_domain_profile  # noqa: E402
from wiki_context.extract import (  # noqa: E402
    _compact_pdf_layout_padding,
    _strip_pdf_repeated_noise,
    extract_document,
)
from wiki_context.ops import run_doctor  # noqa: E402
from wiki_context.policy import source_skip_reason  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import (  # noqa: E402
    HttpVLMProvider,
    _split_command_template,
    detect_unsynced_sources,
    resolve_asr_cmd_from_console_config,
    sync_vault,
)


def _write_minimal_docx(path: Path, heading: str, cell_a: str, cell_b: str) -> None:
    doc_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body>
        <w:p><w:pPr><w:pStyle w:val="1"/></w:pPr><w:r><w:t>{heading}</w:t></w:r></w:p>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>Metric</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>Target</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:p><w:r><w:t>{cell_a}</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>{cell_b}</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)


def _write_minimal_xlsx(path: Path) -> None:
    wb = """<?xml version="1.0" encoding="UTF-8"?>
    <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
              xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
      <sheets><sheet name="Quotas" sheetId="1" r:id="rId1"/></sheets>
    </workbook>"""
    rels = """<?xml version="1.0" encoding="UTF-8"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rId1" Target="worksheets/sheet1.xml"/>
    </Relationships>"""
    ss = """<?xml version="1.0" encoding="UTF-8"?>
    <sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <si><t>Plan</t></si><si><t>MaxRPS</t></si><si><t>Pro</t></si>
    </sst>"""
    sheet = """<?xml version="1.0" encoding="UTF-8"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheetData>
        <row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>
        <row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>5000</v></c></row>
      </sheetData>
    </worksheet>"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", wb)
        zf.writestr("xl/_rels/workbook.xml.rels", rels)
        zf.writestr("xl/sharedStrings.xml", ss)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)


class TestExtractAndSync(unittest.TestCase):
    def test_docx_xlsx_csv_extraction_and_incremental_sync(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="TestVault")
            _write_minimal_docx(v / "sources" / "sla.docx", "Service SLA", "Latency", "12ms")
            _write_minimal_xlsx(v / "sources" / "plans.xlsx")
            (v / "sources" / "matrix.csv").write_text("Code,Limit\nA100,950\n", encoding="utf-8")

            # Machine logs and secret files must be skipped by admission policy
            (v / "sources" / "app.log").write_text("INFO boot\n", encoding="utf-8")
            (v / "sources" / ".env").write_text("SECRET=123\n", encoding="utf-8")
            self.assertEqual(source_skip_reason(v / "sources" / ".env", ".env"), "secret-credential-file")

            res1 = sync_vault(v)
            self.assertEqual(res1["converted"], 3)
            self.assertEqual(res1["failed"], 0)
            self.assertFalse((v / "mirrors" / "app.log.md").exists())
            self.assertFalse((v / "mirrors" / ".env.md").exists())

            # Second sync with unchanged SHA-256 is a fast no-op
            res2 = sync_vault(v)
            self.assertEqual(res2["converted"], 0)
            self.assertEqual(res2["up_to_date"], 3)
            self.assertTrue(res2["index"]["noop"])

            docx_doc = extract_document(v / "sources" / "sla.docx")
            self.assertIn("# Service SLA", docx_doc.markdown)
            self.assertIn("| Latency | 12ms |", docx_doc.markdown)

    def test_pluggable_ocr_command_hook(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "ocr-vault"
            init_vault(v)
            img = v / "sources" / "diagram.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

            ocr_cmd = f"{sys.executable} -c \"print('# OCR Diagram\\n\\nExtracted port 8443')\""
            res = sync_vault(v, source="sources/diagram.png", ocr_cmd=ocr_cmd)
            self.assertEqual(res["converted"], 1)
            mirror_txt = (v / "mirrors" / "diagram.png.md").read_text(encoding="utf-8")
            self.assertIn("Extracted port 8443", mirror_txt)

    def test_split_command_template_preserves_windows_backslashes(self):
        win_cmd = r'"C:\Program Files\Python\python.exe" -c ' + '"print(\'# OCR\\n\\n8443\')" "{input}"'
        argv = _split_command_template(win_cmd, is_windows=True)
        self.assertEqual(
            argv,
            [
                r"C:\Program Files\Python\python.exe",
                "-c",
                r"print('# OCR\n\n8443')",
                "{input}",
            ],
        )
        unquoted_cmd = r"C:\Python314\python.exe -c " + '"print(\'ok\')"'
        self.assertEqual(
            _split_command_template(unquoted_cmd, is_windows=True),
            [r"C:\Python314\python.exe", "-c", "print('ok')"],
        )

    def test_rich_binary_size_limit_and_pdf_watermark_denoising(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "size-vault"
            init_vault(v)
            cfg = VaultConfig.load(v)
            self.assertEqual(cfg.max_doc_bytes, 2 * 1024 * 1024)
            self.assertEqual(cfg.max_source_bytes, 50 * 1024 * 1024)

            big_pdf = v / "sources" / "slides.pdf"
            big_pdf.write_bytes(b"%PDF-1.4\n" + b"0" * (3 * 1024 * 1024))
            big_txt = v / "sources" / "dump.txt"
            big_txt.write_bytes(b"A" * (3 * 1024 * 1024))
            # 3 MiB PDF/PPTX is admitted under 50 MiB max_source_bytes, while 3 MiB plain text is still rejected
            self.assertIsNone(source_skip_reason(big_pdf, "slides.pdf", cfg=cfg))
            self.assertTrue(str(source_skip_reason(big_txt, "dump.txt", cfg=cfg)).startswith("oversized("))

        # Multi-page PDF diagonal watermark & repeated footer stripping
        raw_pages = []
        for idx in range(1, 11):
            raw_pages.append(
                f"                    资\n"
                f"             教\n"
                f"          学\n"
                f"                  第 {idx} 节核心内容：导高 4000-6500mm，误差 ±3mm。\n"
                f"  课程中所涉及案例均仅做案例讲解，不构成任何投资建议\n"
            )
        cleaned_pages, stripped = _strip_pdf_repeated_noise(raw_pages)
        self.assertTrue(stripped)
        joined = "\n".join(_compact_pdf_layout_padding(p) for p in cleaned_pages)
        self.assertNotIn("不构成任何投资建议", joined)
        self.assertNotIn("\n资\n", joined)
        self.assertIn("第 10 节核心内容：导高 4000-6500mm，误差 ±3mm。", joined)

    def test_pdf_noise_stripper_preserves_repeated_table_headers_and_single_source_nested_dir(self):
        from wiki_context.extract import _reconstruct_pdf_layout_tables, _strip_pdf_repeated_noise

        # F2 regression: one-table-per-page PDF repeating the same column header row must NOT lose its header
        pages = [
            f"Company Confidential Header\n"
            f"Item                Amount      Notes\n"
            f"widget-{i}            {i * 10}        ok\n"
            f"gadget-{i}            {i * 7}         fine\n"
            f"Section {i} summary: revenue for period {i}.\n"
            for i in range(1, 11)
        ]
        cleaned_pages, changed = _strip_pdf_repeated_noise(pages)
        self.assertTrue(changed)
        self.assertNotIn("Company Confidential Header", cleaned_pages[0])
        self.assertIn("Item", cleaned_pages[0])
        reconstructed = _reconstruct_pdf_layout_tables(cleaned_pages[0])
        self.assertIn("| Item | Amount | Notes |", reconstructed)
        self.assertIn("| widget-1 | 10 | ok |", reconstructed)

        # F7 regression: sync_vault(source="sources/sources/foo.md") must not double-strip `sources/`
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "nested-src-vault"
            init_vault(v, name="NestedSrc", layout="en")
            (v / "sources" / "sources").mkdir(parents=True)
            (v / "sources" / "foo.md").write_text("# Outer\nOUTER_CONTENT\n", encoding="utf-8")
            (v / "sources" / "sources" / "foo.md").write_text("# Inner\nINNER_TARGET_987\n", encoding="utf-8")

            rep = sync_vault(v, source="sources/sources/foo.md", rebuild=True)
            self.assertEqual(rep["converted"], 1)
            mirror_inner = v / "mirrors" / "sources" / "foo.md.md"
            self.assertTrue(mirror_inner.is_file())
            self.assertIn("INNER_TARGET_987", mirror_inner.read_text(encoding="utf-8"))
            self.assertNotIn("OUTER_CONTENT", mirror_inner.read_text(encoding="utf-8"))

    def test_pure_scanned_pdf_visual_pages_and_vlm_sync(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "scan-vault"
            init_vault(v, name="ScanVault", layout="en")
            pdf_path = v / "sources" / "scanned.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n%fake-scanned-pdf\n")

            def fake_run(cmd, **_kwargs):
                exe = Path(cmd[0]).name
                if exe == "pdftotext":
                    return subprocess.CompletedProcess(cmd, 0, stdout="\f\f", stderr="")
                if exe == "pdfinfo":
                    return subprocess.CompletedProcess(cmd, 0, stdout="Pages: 2\n", stderr="")
                if exe == "pdftoppm":
                    out_stem = Path(cmd[-1])
                    out_stem.parent.mkdir(parents=True, exist_ok=True)
                    Path(f"{out_stem}.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-page")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

            with (
                mock.patch("wiki_context.extract.resolve_external_tool", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch("subprocess.run", side_effect=fake_run),
            ):
                doc = extract_document(pdf_path)
                self.assertEqual(doc.visual_pages, [1, 2])
                self.assertFalse(doc.usable)

            class FakeVLM:
                def caption_image(self, image_path: Path) -> str:
                    return f"Transcribed content from {image_path.name}: Threshold 42ms"

            with (
                mock.patch("wiki_context.extract.resolve_external_tool", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch("wiki_context.sync.resolve_external_tool", side_effect=lambda name: f"/usr/bin/{name}"),
                mock.patch("subprocess.run", side_effect=fake_run),
            ):
                rep = sync_vault(v, vlm_provider=FakeVLM(), rebuild=True)  # type: ignore[arg-type]
                self.assertEqual(rep["converted"], 1)
                self.assertEqual(rep["failed"], 0)
                mirror_txt = (v / "mirrors" / "scanned.pdf.md").read_text(encoding="utf-8")
                self.assertIn("Threshold 42ms", mirror_txt)
                self.assertIn("page-001.png", mirror_txt)
                self.assertIn("page-002.png", mirror_txt)

    def test_console_vlm_ocr_config_and_http_vlm_protocols(self):
        from wiki_context.console import ConsoleState
        from wiki_context.sync import HttpVLMProvider

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            home_dir = root / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            state = ConsoleState(config_dir=cfg_dir, client_home=home_dir, enable_watcher=False)
            try:
                # 1. Reuse main multimodal model
                st1 = state.save_llm_compiler_config({
                    "provider": "openai",
                    "protocol": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "model": "gpt-4o-mini",
                    "api_key": "sk-main-secret-12345678",
                    "supports_vision": True,
                })
                self.assertTrue(st1["supports_vision"])
                self.assertEqual(st1["vlm_mode"], "reuse_main")
                self.assertTrue(st1["vlm_ready"])
                self.assertNotIn("api_key", st1)
                self.assertNotIn("vlm_api_key", st1)

                prov1, ocr1 = HttpVLMProvider.resolve_from_console_config(cfg_dir)
                self.assertIsNotNone(prov1)
                assert prov1 is not None
                self.assertEqual(prov1.model, "gpt-4o-mini")
                self.assertEqual(prov1.api_key, "sk-main-secret-12345678")
                self.assertEqual(ocr1, "")

                # 2. Switch to text-only main model + separate custom VLM & OCR cmd
                st2 = state.save_llm_compiler_config({
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "base_url": "https://api.deepseek.com/v1",
                    "supports_vision": False,
                    "vlm_protocol": "anthropic",
                    "vlm_base_url": "https://api.anthropic.com/v1",
                    "vlm_model": "claude-sonnet-4-20250514",
                    "vlm_api_key": "sk-ant-vlm-99998888",
                    "ocr_cmd": "mineru -p {input} -o {output}",
                })
                self.assertFalse(st2["supports_vision"])
                self.assertEqual(st2["vlm_mode"], "custom")
                self.assertTrue(st2["vlm_ready"])
                self.assertTrue(st2["has_vlm_api_key"])
                self.assertTrue(st2["ocr_ready"])
                self.assertEqual(st2["ocr_cmd"], "mineru -p {input} -o {output}")
                # Main key must remain intact in llm_secret.json
                self.assertEqual(state._load_llm_secret(), "sk-main-secret-12345678")

                prov2, ocr2 = HttpVLMProvider.resolve_from_console_config(cfg_dir)
                assert prov2 is not None
                self.assertEqual(prov2.protocol, "anthropic")
                self.assertEqual(prov2.model, "claude-sonnet-4-20250514")
                self.assertEqual(prov2.api_key, "sk-ant-vlm-99998888")
                self.assertEqual(ocr2, "mineru -p {input} -o {output}")
            finally:
                state.close()

            # 3. Verify OpenAI and Anthropic request/response payloads on HttpVLMProvider
            img = root / "fig.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nimg")
            seen_reqs: list[tuple[str, dict, dict]] = []

            class _FakeResp:
                def __init__(self, body: dict):
                    self._raw = json.dumps(body).encode("utf-8")

                def read(self) -> bytes:
                    return self._raw

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

            def fake_open(req, **_kwargs):
                seen_reqs.append((
                    req.full_url,
                    {k.lower(): v for k, v in req.header_items()},
                    json.loads(req.data.decode("utf-8")),
                ))
                if req.full_url.endswith("/messages"):
                    return _FakeResp({"content": [{"type": "text", "text": "Anthropic OCR text"}]})
                return _FakeResp({"choices": [{"message": {"content": "OpenAI OCR text"}}]})

            class _FakeOpener:
                def open(self, req, **kwargs):
                    return fake_open(req, **kwargs)

            with mock.patch("wiki_context.sync.build_safe_llm_opener", return_value=(_FakeOpener(), "1.2.3.4")):
                oa = HttpVLMProvider(model="gpt-4o-mini", api_key="sk-oa", base_url="https://api.openai.com/v1", protocol="openai")
                self.assertEqual(oa.caption_image(img), "OpenAI OCR text")
                ant = HttpVLMProvider(model="claude-sonnet-4-20250514", api_key="sk-ant", base_url="https://api.anthropic.com/v1", protocol="anthropic")
                self.assertEqual(ant.caption_image(img), "Anthropic OCR text")

            self.assertTrue(seen_reqs[0][0].endswith("/chat/completions"))
            self.assertEqual(seen_reqs[0][1]["authorization"], "Bearer sk-oa")
            self.assertTrue(seen_reqs[1][0].endswith("/messages"))
            self.assertEqual(seen_reqs[1][1]["x-api-key"], "sk-ant")
            self.assertEqual(seen_reqs[1][2]["messages"][0]["content"][0]["type"], "image")

    def test_asr_cmd_console_config_sync_detect_unsynced_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg_dir = root / "cfg"
            home_dir = root / "home"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            home_dir.mkdir(parents=True, exist_ok=True)
            v = root / "asr-vault"
            init_vault(v, name="ASRVault")

            audio_file = v / "sources" / "meeting.mp3"
            audio_file.write_bytes(b"ID3fake-audio-bytes")

            asr_script = root / "fake_asr.py"
            asr_script.write_text(
                "import pathlib, sys\n"
                "pathlib.Path(sys.argv[2]).write_text('00:00:01.000 --> 00:00:04.000\\n讨论Q3 ASR配置透传\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            asr_cmd = f'"{sys.executable}" "{asr_script}" "{{input}}" "{{output}}"'
            (cfg_dir / "console.json").write_text(
                json.dumps(
                    {
                        "llm_compiler": {
                            "ocr_cmd": "echo ocr {input}",
                            "asr_cmd": asr_cmd,
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"WCTX_ASR_CMD": "", "WCTX_OCR_CMD": ""}):
                # HttpVLMProvider.resolve_from_console_config preserves 2-tuple return
                vlm_prov, ocr_cmd_res = HttpVLMProvider.resolve_from_console_config(cfg_dir)
                self.assertIsNone(vlm_prov)
                self.assertEqual(ocr_cmd_res, "echo ocr {input}")
                self.assertEqual(resolve_asr_cmd_from_console_config(cfg_dir), asr_cmd)

                # detect_unsynced_sources respects config_dir and explicit has_asr override
                u_no_cfg = detect_unsynced_sources(v)
                self.assertEqual(u_no_cfg["unsynced_count"], 0)
                u_with_cfg = detect_unsynced_sources(v, config_dir=cfg_dir)
                self.assertEqual(u_with_cfg["unsynced_count"], 1)
                self.assertEqual(u_with_cfg["sample_paths"], ["meeting.mp3"])
                u_disabled = detect_unsynced_sources(v, has_asr=False, config_dir=cfg_dir)
                self.assertEqual(u_disabled["unsynced_count"], 0)

                # run_doctor reads console.json llm_compiler ocr_cmd/asr_cmd
                doc = run_doctor(config_dir=cfg_dir, client_home=home_dir)
                self.assertTrue(doc["tools"]["ocr_cmd_configured"])
                self.assertTrue(doc["tools"]["asr_cmd_configured"])

                # sync_vault executes cmd-asr without shell=True
                orig_run = subprocess.run

                def _assert_no_shell_run(*args, **kwargs):
                    self.assertFalse(kwargs.get("shell", False))
                    return orig_run(*args, **kwargs)

                with mock.patch("wiki_context.sync.subprocess.run", side_effect=_assert_no_shell_run):
                    res = sync_vault(v, config_dir=cfg_dir, rebuild=True)
                self.assertEqual(res["converted"], 1)
                self.assertEqual(res["failed"], 0)
                mirror_txt = (v / "mirrors" / "meeting.mp3.md").read_text(encoding="utf-8")
                self.assertIn('converter: "cmd-asr"', mirror_txt)
                self.assertIn("讨论Q3 ASR配置透传", mirror_txt)

    def test_normalize_domain_profile_exclusion_hint(self) -> None:
        # Clamped to 30 chars and counts toward non-empty check
        prof = normalize_domain_profile({"exclusion_hint": "不含  财务报表与人事" + "x" * 40})
        self.assertEqual(len(prof["exclusion_hint"]), 30)
        self.assertTrue(prof["exclusion_hint"].startswith("不含 财务报表与人事"))
        self.assertEqual(normalize_domain_profile({"exclusion_hint": "   "}), {})

    def test_zero_diff_sync_with_persistent_failed_csv_hits_index_noop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="NoopFailedTest")
            cfg = VaultConfig.load(v)
            (cfg.sources_root / "note.md").write_text("# Note\n\nContent.\n", encoding="utf-8")
            (cfg.sources_root / "empty.csv").write_text("", encoding="utf-8")

            r1 = sync_vault(v, rebuild=True)
            self.assertEqual(r1["failed"], 1)
            self.assertFalse(r1["index"].get("noop"))

            failed_p = cfg.mirrors_root / ".failed.json"
            first_failed_raw = failed_p.read_text(encoding="utf-8")
            first_mtime_ns = failed_p.stat().st_mtime_ns

            r2 = sync_vault(v, rebuild=True)
            self.assertEqual(r2["failed"], 1)
            self.assertTrue(r2["index"].get("noop"))
            self.assertEqual(failed_p.read_text(encoding="utf-8"), first_failed_raw)
            self.assertEqual(failed_p.stat().st_mtime_ns, first_mtime_ns)

    def test_docx_natural_media_order_and_legacy_asset_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="DocxMediaBackfill")
            cfg = VaultConfig.load(v)
            docx_p = cfg.sources_root / "4c_spec.docx"
            # Write zip entries out of natural order (image10 before image2 before image1) and 30 items (>24)
            img_blob = b"\x89PNG\r\n\x1a\n" + (b"x" * 5000)
            doc_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>4C 标注规范正文</w:t></w:r></w:p></w:body></w:document>'
            )
            ct_xml = '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>'
            with zipfile.ZipFile(docx_p, "w") as zf:
                zf.writestr("[Content_Types].xml", ct_xml)
                zf.writestr("word/document.xml", doc_xml)
                for idx in [10, 2, 1] + list(range(3, 10)) + list(range(11, 31)):
                    zf.writestr(f"word/media/image{idx}.png", img_blob)

            extracted = extract_document(docx_p)
            self.assertEqual(len(extracted.embedded_media), 30)
            self.assertEqual(
                [m["name"] for m in extracted.embedded_media[:3]],
                ["image1.png", "image2.png", "image3.png"],
            )

            # Simulate a legacy mirror + sidecar synced before .assets/ extraction existed
            r1 = sync_vault(v, rebuild=False)
            self.assertEqual(r1["converted"], 1)
            asset_dir = cfg.mirrors_root / ".assets" / "4c_spec.docx"
            for f in asset_dir.iterdir():
                f.unlink()
            asset_dir.rmdir()
            sidecar_p = cfg.mirrors_root / "4c_spec.docx.json"
            sc = json.loads(sidecar_p.read_text(encoding="utf-8"))
            sc.pop("assets", None)
            sc["metadata"] = {"images": 30}
            sc["warnings"] = ["DOCX 含 30 处图片，仅作占位"]
            sidecar_p.write_text(json.dumps(sc, ensure_ascii=False), encoding="utf-8")

            # Normal incremental sync (force=False) must detect legacy sidecar and backfill .assets/
            r2 = sync_vault(v, force=False, rebuild=False)
            self.assertEqual(r2["converted"], 1)
            backfilled = sorted(p.name for p in asset_dir.iterdir())
            self.assertEqual(len(backfilled), 30)
            self.assertTrue(backfilled[0].endswith("image1.png"))

            # Subsequent sync must be a pure up_to_date skip (no loop)
            r3 = sync_vault(v, force=False, rebuild=False)
            self.assertEqual(r3["converted"], 0)
            self.assertEqual(r3["up_to_date"], 1)

    def test_docx_inline_anchors_cap_300_and_zip_ondemand_inspect_visual(self) -> None:
        import base64
        import json
        import zipfile
        from wiki_context.mcp_server import KBService

        tiny_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
            b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
        ) + (b"\x00" * 5000)
        with tempfile.TemporaryDirectory() as tmp:
            v = Path(tmp) / "vault"
            init_vault(v, layout="zh")
            doc_path = v / "史料" / "spec.docx"
            doc_path.parent.mkdir(parents=True, exist_ok=True)
            doc_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<w:body>"
                "<w:p><w:r><w:t>C_ITEM1 吊弦线夹</w:t></w:r></w:p>"
                '<w:p><w:r><w:drawing><a:blip r:embed="rId1"/></w:drawing></w:r></w:p>'
                "<w:p><w:r><w:t>C_ITEM2 定位管线夹</w:t></w:r></w:p>"
                '<w:p><w:r><w:drawing><a:blip r:embed="rId2"/></w:drawing></w:r></w:p>'
                "</w:body></w:document>"
            )
            rels_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image2.png"/>'
                "</Relationships>"
            )
            with zipfile.ZipFile(doc_path, "w") as zf:
                zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>')
                zf.writestr("word/document.xml", doc_xml)
                zf.writestr("word/_rels/document.xml.rels", rels_xml)
                for idx in range(1, 61):
                    zf.writestr(f"word/media/image{idx}.png", tiny_png)

            res = sync_vault(v, force=True, config_dir=None, rebuild=True)
            self.assertEqual(res["converted"], 1)

            md_text = (v / "史料_md" / "spec.docx.md").read_text(encoding="utf-8")
            p1 = md_text.find("C_ITEM1")
            a1 = md_text.find("[附图: image1.png]")
            p2 = md_text.find("C_ITEM2")
            a2 = md_text.find("[附图: image2.png]")
            self.assertTrue(0 <= p1 < a1 < p2 < a2, md_text)

            sidecar = json.loads((v / "史料_md" / "spec.docx.json").read_text(encoding="utf-8"))
            assets = sidecar.get("assets") or []
            self.assertEqual(len(assets), 60)
            extracted_cnt = sum(1 for a in assets if a.get("extracted", True))
            deferred = [a for a in assets if not a.get("extracted", True)]
            self.assertEqual(extracted_cnt, 48)
            self.assertEqual(len(deferred), 12)
            self.assertTrue(all(a.get("archive_member") for a in deferred))

            svc = KBService(v)
            try:
                blocks1, err1 = svc.tool_inspect_visual({"source": "史料/spec.docx", "asset_id": "image1.png"})
                blocks55, err55 = svc.tool_inspect_visual({"source": "史料/spec.docx", "asset_id": "image55.png"})
                self.assertFalse(err1, blocks1)
                self.assertFalse(err55, blocks55)
                img1 = next(b for b in blocks1 if b.get("type") == "image")
                img55 = next(b for b in blocks55 if b.get("type") == "image")
                self.assertEqual(base64.b64decode(img1["data"])[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(base64.b64decode(img55["data"])[:8], b"\x89PNG\r\n\x1a\n")
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
