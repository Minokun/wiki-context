"""PR-1 unit tests: fail-closed egress, split anti-SSRF, mirror caps, 25p scans, OOXML opt-in & sentinel strip."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.config import VaultConfig, assert_vault_llm_allowed  # noqa: E402
from wiki_context.indexer import split_markdown_sections  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.memory import is_vault_private, load_privacy_policy  # noqa: E402
from wiki_context.net import (  # noqa: E402
    _NoRedirectHandler,
    is_local_llm_url,
    is_loopback_host,
    resolve_and_pin_host,
    validate_service_base_url,
)
from wiki_context.policy import (  # noqa: E402
    MAX_ENRICHED_MIRROR_BYTES,
    effective_mirror_max_bytes,
    mirror_skip_reason,
    source_skip_reason,
)
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import (  # noqa: E402
    HttpVLMProvider,
    _strip_legacy_generated_blocks,
    sync_vault,
)


def _make_png() -> bytes:
    # > 4096 bytes valid PNG so MIN_EMBEDDED_IMAGE_BYTES does not filter it out
    return b"\x89PNG\r\n\x1a\n" + (b"\x00" * 4200)


def _build_minimal_scan_pdf(path: Path, n_pages: int) -> None:
    objs: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    raw_img = bytes([240, 240, 240] * 64)
    z_img = zlib.compress(raw_img)
    objs.append(
        f"<< /Type /XObject /Subtype /Image /Width 8 /Height 8 /ColorSpace /DeviceRGB "
        f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(z_img)} >>\nstream\n".encode("ascii")
        + z_img
        + b"\nendstream"
    )
    page_ids: list[int] = []
    for _ in range(n_pages):
        stream = b"q 500 0 0 700 50 50 cm /Im0 Do Q"
        c_id = len(objs) + 1
        objs.append(f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream")
        p_id = len(objs) + 1
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /XObject << /Im0 3 0 R >> >> /Contents {c_id} 0 R >>".encode("ascii")
        )
        page_ids.append(p_id)
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[1] = f"<< /Type /Pages /Count {len(page_ids)} /Kids [{kids}] >>".encode("ascii")

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for idx, body in enumerate(objs, 1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_off = len(buf)
    buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_off}\n%%EOF\n".encode("ascii"))
    path.write_bytes(bytes(buf))


class TestNetSplitAntiSSRF(unittest.TestCase):
    def test_loopback_edge_cases(self) -> None:
        for h in ("localhost", "127.0.0.1", "127.0.0.2", "[::1]", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(is_loopback_host(h), f"expected loopback: {h}")
        for h in ("127.0.0.1%lo0", "[fe80::1%en0]", "10.0.0.1", "192.168.1.5", "example.com", ""):
            self.assertFalse(is_loopback_host(h), f"expected non-loopback: {h}")
        self.assertTrue(is_local_llm_url("http://[::1]:8080/v1"))
        self.assertTrue(is_local_llm_url("http://127.0.0.5:11434/v1"))
        self.assertFalse(is_local_llm_url("http://10.0.0.5:8000/v1"))

    def test_service_url_ignores_llm_allowlist_and_allows_cgnat_lan(self) -> None:
        with mock.patch.dict(os.environ, {"WCTX_ALLOWED_LLM_HOSTS": "only-llm.example.com"}):
            self.assertEqual(
                validate_service_base_url("http://mineru.internal:8000/"),
                "http://mineru.internal:8000",
            )
            self.assertEqual(
                validate_service_base_url("http://100.64.10.2:8000"),
                "http://100.64.10.2:8000",
            )
            self.assertEqual(
                validate_service_base_url("http://192.168.1.20:8000"),
                "http://192.168.1.20:8000",
            )
        with self.assertRaises(ValueError):
            validate_service_base_url("http://169.254.169.254/latest/meta-data")
        with self.assertRaises(ValueError):
            validate_service_base_url("http://user:pass@127.0.0.1:8000")
        with self.assertRaises(ValueError):
            resolve_and_pin_host("http://100.64.10.2:8000", require_loopback=True)
        with self.assertRaises(ValueError):
            resolve_and_pin_host("http://169.254.169.254:80")
        with self.assertRaises(ValueError):
            resolve_and_pin_host("http://8.8.8.8:8000", require_private_or_loopback=True)

    def test_redirect_handler_blocks_302(self) -> None:
        handler = _NoRedirectHandler()

        class _FakeFP:
            closed = False

            def close(self) -> None:
                self.closed = True

        fp = _FakeFP()
        with self.assertRaises(RuntimeError):
            handler.redirect_request(None, fp, 302, "Found", {}, "http://169.254.169.254/")
        self.assertTrue(fp.closed)


class TestFailClosedConfigAndEgress(unittest.TestCase):
    def test_corrupt_vault_json_aborts_before_tier0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "bad-vault"
            init_vault(v, name="Bad")
            (v / "sources" / "doc.md").write_text("# Hello\n\nBody text.\n", encoding="utf-8")
            (v / "vault.json").write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                sync_vault(v, rebuild=False)
            self.assertIn("vault_config_unreadable", str(ctx.exception))
            self.assertFalse((v / "mirrors" / "doc.md.md").exists())

    def test_corrupt_console_json_blocks_egress_but_allows_native(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "console.json").write_text("{broken", encoding="utf-8")

            with self.assertRaises(ValueError):
                load_privacy_policy(config_dir=cfg_dir, strict=True)
            self.assertTrue(is_vault_private("any-vault", config_dir=cfg_dir, fail_closed=True))

            res = HttpVLMProvider.resolve_from_console_config_detailed(cfg_dir)
            self.assertEqual(res.config_error, "config_unreadable_egress_blocked")
            self.assertIsNone(res.vlm)
            self.assertEqual(HttpVLMProvider.resolve_from_console_config(cfg_dir), (None, ""))

            v = root / "v"
            init_vault(v, name="OkNative")
            (v / "sources" / "note.md").write_text("# Native\n\nPlain text works.\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"WCTX_VLM_MODEL": "gpt-4o-mini", "WCTX_VLM_API_KEY": "sk-test"}):
                rep = sync_vault(v, config_dir=cfg_dir, rebuild=True)
            self.assertEqual(rep["converted"], 1)
            self.assertIn("config_unreadable_egress_blocked", rep.get("warnings") or [])

    def test_forbid_only_local_and_private_vault_id_reverse_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            cfg_dir.mkdir()
            v = root / "priv-vault"
            init_vault(v, name="Priv")
            (v / "sources" / "doc.md").write_text("# Secret\n\nData.\n", encoding="utf-8")
            (cfg_dir / "console.json").write_text(
                json.dumps({
                    "vaults": [{"id": "vid-secret", "path": str(v)}],
                    "private_vaults": ["vid-secret"],
                }),
                encoding="utf-8",
            )
            cfg = VaultConfig.load(v)
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(cfg, "https://api.openai.com/v1", vault_id="vid-secret", config_dir=cfg_dir)
            # Loopback allowed for private_vaults
            assert_vault_llm_allowed(cfg, "http://127.0.0.1:8080/v1", vault_id="vid-secret", config_dir=cfg_dir)

            # sync_vault with vault_id=None reverse-resolves vid-secret and blocks cloud VLM
            cloud_vlm = HttpVLMProvider(model="gpt-4o-mini", api_key="sk-x", base_url="https://api.openai.com/v1")
            rep = sync_vault(v, config_dir=cfg_dir, vlm_provider=cloud_vlm, ocr_cmd="echo hi {input}", rebuild=False)
            self.assertIn("egress_blocked:vlm", rep.get("warnings") or [])
            self.assertIn("egress_blocked:cmd-ocr", rep.get("warnings") or [])

            # llm_egress=forbid blocks even loopback VLM
            (v / "vault.json").write_text(json.dumps({"name": "Forbid", "llm_egress": "forbid"}), encoding="utf-8")
            local_vlm = HttpVLMProvider(model="local-vl", base_url="http://127.0.0.1:8080/v1")
            rep_f = sync_vault(v, config_dir=cfg_dir, vlm_provider=local_vlm, rebuild=False)
            self.assertIn("egress_blocked:vlm", rep_f.get("warnings") or [])


class TestMirrorCapsOOXMLAndScanMigration(unittest.TestCase):
    def test_enriched_mirror_cap_8mib_vs_plain_2mib(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "cap-vault"
            init_vault(v, name="Cap")
            cfg = VaultConfig.load(v)
            big_body = "---\nsource: \"sources/big.pdf\"\n---\n\n" + ("A" * (3 * 1024 * 1024))
            pdf_m = v / "mirrors" / "big.pdf.md"
            txt_m = v / "mirrors" / "big.md.md"
            pdf_m.write_text(big_body, encoding="utf-8")
            txt_m.write_text(big_body, encoding="utf-8")
            self.assertEqual(effective_mirror_max_bytes(cfg, "big.pdf.md"), MAX_ENRICHED_MIRROR_BYTES)
            self.assertEqual(effective_mirror_max_bytes(cfg, "big.md.md"), cfg.max_doc_bytes)
            self.assertIsNone(mirror_skip_reason(pdf_m, "big.pdf.md", cfg=cfg))
            self.assertIsNotNone(mirror_skip_reason(txt_m, "big.md.md", cfg=cfg))

            # Ambient env VLM must not admit standalone images without explicit/ocr_image_dirs/include_all_images
            img = v / "sources" / "photo.png"
            img.write_bytes(_make_png())
            with mock.patch.dict(os.environ, {"WCTX_VLM_MODEL": "gpt-4o", "WCTX_VLM_API_KEY": "sk-1"}):
                self.assertEqual(source_skip_reason(img, "photo.png", cfg=cfg), "image-skipped-by-default")

    def test_ooxml_embedded_images_default_off_and_opt_in_sentinel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "ooxml-vault"
            init_vault(v, name="OOXML")
            docx_p = v / "sources" / "design.docx"
            with zipfile.ZipFile(docx_p, "w") as zf:
                zf.writestr(
                    "word/document.xml",
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                    "<w:body><w:p><w:r><w:t>Design spec body text.</w:t><a:blip/></w:r></w:p></w:body></w:document>",
                )
                zf.writestr("word/media/fig1.png", _make_png())

            calls: list[str] = []

            class MockVLM:
                def caption_image(self, image_path: Path) -> str:
                    calls.append(image_path.name)
                    return f"Caption for {image_path.name}"

            # Default: include_all_images=False -> ZERO ingest VLM calls
            sync_vault(v, vlm_provider=MockVLM(), rebuild=False)  # type: ignore[arg-type]
            self.assertEqual(calls, [])

            # Opt-in: include_all_images=True -> sentinel-wrapped caption
            sync_vault(v, force=True, include_all_images=True, vlm_provider=MockVLM(), rebuild=False)  # type: ignore[arg-type]
            self.assertEqual(len(calls), 1)
            mirror_txt = (v / "mirrors" / "design.docx.md").read_text(encoding="utf-8")
            self.assertIn("<!-- wctx-asset:", mirror_txt)
            self.assertIn("Caption for", mirror_txt)

    def test_25p_scanned_pdf_no_12p_drop_and_sentinel_strip(self) -> None:
        if not subprocess.run(["which", "pdftotext"], capture_output=True).returncode == 0:
            self.skipTest("pdftotext not installed")
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "scan-vault"
            init_vault(v, name="Scan")
            pdf_p = v / "sources" / "scan25.pdf"
            _build_minimal_scan_pdf(pdf_p, 25)

            seen_pages: list[str] = []

            class MockScanVLM:
                def caption_image(self, image_path: Path) -> str:
                    seen_pages.append(image_path.name)
                    return f"Scanned clause token_{image_path.stem} verified."

            rep = sync_vault(v, vlm_provider=MockScanVLM(), max_vlm_pages_per_doc=30, rebuild=True)  # type: ignore[arg-type]
            self.assertEqual(rep["converted"], 1)
            self.assertEqual(len(seen_pages), 25)
            mirror_txt = (v / "mirrors" / "scan25.pdf.md").read_text(encoding="utf-8")
            self.assertIn("<!-- wctx-page:25:begin engine=vlm-caption asset=page-025.png -->", mirror_txt)
            self.assertIn("token_page-025", mirror_txt)

            # Sentinel stripped from indexed chunk text while line_start/line_end stay aligned
            secs = split_markdown_sections(mirror_txt)
            self.assertTrue(any("token_page-025" in s["text"] for s in secs))
            for s in secs:
                self.assertNotIn("<!-- wctx-page:", s["text"])
                self.assertNotIn("<!-- wctx-page:", s["heading_path"])

            # Legacy bottom-appended blocks stripped cleanly
            cleaned, changed = _strip_legacy_generated_blocks(
                "## Page 1\n\nBody.\n\n## Extracted Visual Figures\n\n### [Visual Figure: a.png]\n\nOld\n"
                "\n## OCR Visual Pages\n\n### [OCR Visual page-001.png]\n\nOldOCR\n"
            )
            self.assertTrue(changed)
            self.assertNotIn("Extracted Visual Figures", cleaned)
            self.assertNotIn("OCR Visual Pages", cleaned)

            # 3 MiB enriched .pdf.md readable via wiki_read Branch 3
            big_pdf_m = v / "mirrors" / "scan25.pdf.md"
            big_pdf_m.write_text(mirror_txt + ("X" * (3 * 1024 * 1024)), encoding="utf-8")
            svc = KBService(v)
            try:
                out = svc.tool_read({"source": "sources/scan25.pdf", "start": 1, "end": 5})
                self.assertNotIn("error", out)
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
