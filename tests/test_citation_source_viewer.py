"""Tests for removing [REDACTED_*] scrubbing, origin_sources provenance, and original source viewer APIs."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.assistant_tools import EvidencePool  # noqa: E402
from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.conversation_store import ConversationStore  # noqa: E402
from wiki_context.mcp_server import KBService, scrub_secrets  # noqa: E402
from wiki_context.memory_mcp import GlobalMemoryService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.state_lock import resolve_external_tool  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import apply_secret_scrub  # noqa: E402


def _make_minimal_pdf_bytes(text: str = "Hello PDF") -> bytes:
    """Build a valid minimal single-page PDF 1.4 document with zero third-party deps."""
    stream_body = f"BT /F1 14 Tf 72 720 Td ({text}) Tj ET".encode("latin-1", errors="replace")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Length " + str(len(stream_body)).encode("ascii") + b" >>\nstream\n" + stream_body + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\x0bIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class TestNoRedactionAndCitationSourceViewer(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.cfg_dir = self.root / "cfg"
        self.vault_dir = self.root / "vault-zh"
        init_vault(self.vault_dir, name="个人资料库", layout="zh")

        # 1. Markdown original with >3000 chars and credentials/PIN/key text
        long_lines = [f"第 {i} 行：普通技术记录内容。" for i in range(1, 200)]
        long_lines[119] = "第 120 行：服务器 root 密码：MyPass99!，API_KEY=sk-proj-testkey1234567890abcdef，PIN码：4826。"
        (self.vault_dir / "史料" / "笔记").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "史料" / "笔记" / "运维台账.md").write_text(
            "# 运维台账\n\n" + "\n".join(long_lines) + "\n",
            encoding="utf-8",
        )

        # 2. Image original (no mirror text or minimal stub)
        (self.vault_dir / "史料" / "截图").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "史料" / "截图" / "架构图.png").write_bytes(_PNG_1X1)

        # 3. PDF original + simulated multi-page mirror for page inference
        (self.vault_dir / "史料" / "手册").mkdir(parents=True, exist_ok=True)
        self.pdf_bytes = _make_minimal_pdf_bytes("Spec Valve 4.8 MPa")
        (self.vault_dir / "史料" / "手册" / "规格书.pdf").write_bytes(self.pdf_bytes)

        # 4. Compiled wiki page pointing to original sources
        cfg = VaultConfig.load(self.vault_dir)
        cfg.wiki_root.mkdir(parents=True, exist_ok=True)
        (cfg.wiki_root / "运维总览.md").write_text(
            "---\n"
            "title: 运维总览\n"
            "sources:\n"
            "  - 史料/笔记/运维台账.md\n"
            "  - 史料/手册/规格书.pdf\n"
            "---\n"
            "# 运维总览\n\n"
            "核心密码与参数见原始台账与规格书。\n",
            encoding="utf-8",
        )
        sync_vault(self.vault_dir)

        # Write a clean multi-page mirror for 规格书.pdf so PDF page inference from line_start is deterministic
        pdf_mirror = cfg.mirrors_root / "手册" / "规格书.pdf.md"
        pdf_mirror.parent.mkdir(parents=True, exist_ok=True)
        pdf_mirror.write_text(
            '---\nsource: "史料/手册/规格书.pdf"\n---\n\n'
            "## Page 1\n\n首页目录\n\n"
            "## Page 2\n\n关键参数：额定压力 4.8 MPa。\n",
            encoding="utf-8",
        )

        self.state = ConsoleState(
            config_dir=self.cfg_dir,
            extra_vault_specs={"local-zh": self.vault_dir},
            enable_watcher=False,
        )
        self.state.maybe_auto_generate_domain_profile_async = lambda *a, **kw: False  # type: ignore[method-assign]
        self.server = create_console_server(self.state, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

        with urllib.request.urlopen(f"{self.base_url}/api/bootstrap", timeout=5) as resp:
            boot = json.loads(resp.read().decode("utf-8"))
        self.csrf_token = str(boot["csrfToken"])

        self._req(
            "/api/llm/config",
            method="POST",
            payload={
                "provider": "local",
                "protocol": "openai",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "qwen-local",
                "api_key": "",
            },
        )
        self._req(
            "/api/assistant/config",
            method="POST",
            payload={"vault_id": "local-zh", "enabled": True},
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.state.close()
        self._td.cleanup()

    def _req(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        headers = {"X-WCTX-CSRF": self.csrf_token}
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def test_01_no_redaction_across_scrub_context_read_and_memory(self) -> None:
        sample = "账号 root 密码：MyPass99! sk-ant-api03-1234567890abcdef PIN码：4826 钱包 0x1234567890abcdef1234567890abcdef12345678"
        self.assertEqual(apply_secret_scrub(sample), sample)
        self.assertEqual(scrub_secrets(sample), sample)

        svc = KBService(self.vault_dir)
        try:
            ctx = svc.tool_context({"question": "服务器 root 密码 PIN码 sk-proj"})
            self.assertIn("MyPass99!", ctx["context_markdown"])
            self.assertIn("sk-proj-testkey1234567890abcdef", ctx["context_markdown"])
            self.assertIn("4826", ctx["context_markdown"])
            self.assertNotIn("[REDACTED", ctx["context_markdown"])

            rd = svc.tool_read({"source": "史料/笔记/运维台账.md", "start": 115, "end": 130})
            self.assertIn("MyPass99!", rd["text"])
            self.assertNotIn("[REDACTED", rd["text"])

            rem = svc.tool_remember({"text": sample, "related_sources": ["史料/笔记/运维台账.md"]})
            self.assertTrue(rem["saved"])
            self.assertNotIn("redacted", rem)
            self.assertIn("MyPass99!", (self.vault_dir / rem["file"]).read_text(encoding="utf-8"))
        finally:
            svc.close()

        gmem = GlobalMemoryService(config_dir=self.cfg_dir)
        saved_mem = gmem.tool_save({"text": sample, "scope": "global"})
        self.assertTrue(saved_mem["saved"])
        self.assertNotIn("redacted", saved_mem)
        self.assertIn("MyPass99!", Path(saved_mem["file"]).read_text(encoding="utf-8"))

    def test_02_origin_sources_propagated_across_tools_pool_and_store(self) -> None:
        svc = KBService(self.vault_dir)
        try:
            ctx = svc.tool_context({"question": "运维总览"})
            wiki_hits = ctx.get("wiki_hits") or []
            self.assertTrue(wiki_hits)
            self.assertEqual(
                wiki_hits[0].get("origin_sources"),
                ["史料/笔记/运维台账.md", "史料/手册/规格书.pdf"],
            )

            srch = svc.tool_search({"query": "运维总览", "kind": "wiki"})
            self.assertTrue(srch["wiki_hits"])
            self.assertIn("史料/笔记/运维台账.md", srch["wiki_hits"][0].get("origin_sources") or [])

            wread = svc.tool_read({"source": "知识库/运维总览.md", "start": 1, "end": 20})
            self.assertEqual(
                wread.get("origin_sources"),
                ["史料/笔记/运维台账.md", "史料/手册/规格书.pdf"],
            )
        finally:
            svc.close()

        pool = EvidencePool()
        added = pool.add_context_result("local-zh", "个人资料库", ctx)
        self.assertTrue(added)
        wiki_cit = next(c for c, _m in added if c["layer"] == "wiki")
        self.assertEqual(wiki_cit["origin_sources"], ["史料/笔记/运维台账.md", "史料/手册/规格书.pdf"])

        cstore = ConversationStore(self.root / "convs")
        cid = cstore.new_conv_id()
        tid = cstore.begin_turn(
            conv_id=cid,
            question="看下运维总览",
            model_signature={"base_url": "http://127.0.0.1:11434/v1", "model": "qwen-local"},
            vault_ids=["local-zh"],
        )
        cstore.finish_turn(
            conv_id=cid,
            turn_id=tid,
            answer="见 [1]",
            status="done",
            citations=[wiki_cit],
        )
        loaded = cstore.get_conversation(cid)
        assert loaded is not None
        persisted_cit = loaded["turns"][0]["citations"][0]
        self.assertEqual(persisted_cit["origin_sources"], ["史料/笔记/运维台账.md", "史料/手册/规格书.pdf"])

    def test_03_citation_read_full_document_pdf_page_inference_and_image_fallback(self) -> None:
        # 1. Full document read (> 3000 chars not truncated) + highlight coordinates
        st, raw, _ = self._req(
            "/api/assistant/citation-read",
            method="POST",
            payload={
                "vault_id": "local-zh",
                "source": "史料/笔记/运维台账.md",
                "start_line": 122,
                "end_line": 125,
                "full_document": True,
            },
        )
        self.assertEqual(st, 200)
        res = json.loads(raw.decode("utf-8"))
        self.assertEqual(res["status"], "ok")
        self.assertFalse(res["truncated"])
        self.assertGreater(len(res["content"]), 3500)
        self.assertIn("MyPass99!", res["content"])
        self.assertEqual(res["highlight_start"], 122)
        self.assertEqual(res["highlight_end"], 125)
        self.assertEqual(res["source_file_kind"], "markdown")
        self.assertTrue(res["has_original_file"])
        self.assertTrue(res["can_open_native"])

        # 2. Wiki page returns origin_sources
        st_w, raw_w, _ = self._req(
            "/api/assistant/citation-read",
            method="POST",
            payload={
                "vault_id": "local-zh",
                "source": "知识库/运维总览.md",
                "start_line": 1,
                "end_line": 10,
                "full_document": True,
            },
        )
        self.assertEqual(st_w, 200)
        res_w = json.loads(raw_w.decode("utf-8"))
        self.assertEqual(res_w["origin_sources"], ["史料/笔记/运维台账.md", "史料/手册/规格书.pdf"])

        # 3. PDF line-range citation infers resolved_page_num=1 (0-based for Page 2)
        st_p, raw_p, _ = self._req(
            "/api/assistant/citation-read",
            method="POST",
            payload={
                "vault_id": "local-zh",
                "source": "史料/手册/规格书.pdf",
                "start_line": 11,
                "end_line": 11,
                "full_document": True,
            },
        )
        self.assertEqual(st_p, 200)
        res_p = json.loads(raw_p.decode("utf-8"))
        self.assertEqual(res_p["source_file_kind"], "pdf")
        self.assertTrue(res_p["has_original_file"])
        self.assertEqual(res_p["resolved_page_num"], 1)

        # 4. Image without mirror still returns ok metadata in full_document mode
        cfg = VaultConfig.load(self.vault_dir)
        img_mirror = cfg.mirrors_root / "截图" / "架构图.png.md"
        if img_mirror.exists():
            img_mirror.unlink()
        st_i, raw_i, _ = self._req(
            "/api/assistant/citation-read",
            method="POST",
            payload={
                "vault_id": "local-zh",
                "source": "史料/截图/架构图.png",
                "full_document": True,
            },
        )
        self.assertEqual(st_i, 200)
        res_i = json.loads(raw_i.decode("utf-8"))
        self.assertEqual(res_i["source_file_kind"], "image")
        self.assertTrue(res_i["has_original_file"])

    def test_04_source_file_pdf_page_and_open_native_security_and_behavior(self) -> None:
        # 1. GET /api/assistant/source-file serves PDF & PNG bytes with correct MIME
        q_pdf = urllib.parse.urlencode({"vault_id": "local-zh", "source": "史料/手册/规格书.pdf"})
        st_pdf, body_pdf, hdr_pdf = self._req(f"/api/assistant/source-file?{q_pdf}")
        self.assertEqual(st_pdf, 200)
        self.assertEqual(body_pdf, self.pdf_bytes)
        self.assertEqual(hdr_pdf.get("content-type"), "application/pdf")
        self.assertEqual(hdr_pdf.get("x-content-type-options"), "nosniff")

        q_img = urllib.parse.urlencode({"vault_id": "local-zh", "source": "史料/截图/架构图.png"})
        st_img, body_img, hdr_img = self._req(f"/api/assistant/source-file?{q_img}")
        self.assertEqual(st_img, 200)
        self.assertEqual(body_img, _PNG_1X1)
        self.assertEqual(hdr_img.get("content-type"), "image/png")

        # 2. Traversal & symlink rejected
        q_trav = urllib.parse.urlencode({"vault_id": "local-zh", "source": "史料/../../etc/passwd"})
        st_trav, _, _ = self._req(f"/api/assistant/source-file?{q_trav}")
        self.assertEqual(st_trav, 400)

        sym_target = self.root / "outside.txt"
        sym_target.write_text("outside secret", encoding="utf-8")
        sym_link = self.vault_dir / "史料" / "笔记" / "leak.txt"
        os.symlink(sym_target, sym_link)
        q_sym = urllib.parse.urlencode({"vault_id": "local-zh", "source": "史料/笔记/leak.txt"})
        st_sym, _, _ = self._req(f"/api/assistant/source-file?{q_sym}")
        self.assertEqual(st_sym, 403)

        # 3. GET /api/assistant/source-pdf-page
        if resolve_external_tool("pdftoppm"):
            q_pg = urllib.parse.urlencode({"vault_id": "local-zh", "source": "史料/手册/规格书.pdf", "page_num": "0", "dpi": "100"})
            st_pg, body_pg, hdr_pg = self._req(f"/api/assistant/source-pdf-page?{q_pg}")
            self.assertEqual(st_pg, 200)
            self.assertTrue(body_pg.startswith(b"\x89PNG"))
            self.assertEqual(hdr_pg.get("content-type"), "image/png")

        q_nonpdf = urllib.parse.urlencode({"vault_id": "local-zh", "source": "史料/截图/架构图.png", "page_num": "0"})
        st_np, _, _ = self._req(f"/api/assistant/source-pdf-page?{q_nonpdf}")
        self.assertEqual(st_np, 400)

        # 4. POST /api/assistant/open-source-file invokes OS opener (mocked) and rejects non-loopback
        with mock.patch("wiki_context.console.subprocess.Popen") as mock_popen:
            st_open, raw_open, _ = self._req(
                "/api/assistant/open-source-file",
                method="POST",
                payload={"vault_id": "local-zh", "source": "史料/手册/规格书.pdf"},
            )
            self.assertEqual(st_open, 200)
            self.assertTrue(json.loads(raw_open.decode("utf-8"))["ok"])
            if sys.platform == "darwin" or os.name != "nt":
                mock_popen.assert_called_once()

        with mock.patch("wiki_context.console.is_loopback_ip", return_value=False):
            st_nonloop, _, _ = self._req(
                "/api/assistant/open-source-file",
                method="POST",
                payload={"vault_id": "local-zh", "source": "史料/手册/规格书.pdf"},
            )
            self.assertEqual(st_nonloop, 403)


if __name__ == "__main__":
    unittest.main()
