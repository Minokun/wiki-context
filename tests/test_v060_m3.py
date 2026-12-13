"""Unit and integration tests for v0.6.0 M3 features:
- P1-1: Web / WeChat URL import (`web_import.py`), managed-vault indexing & wiki_read
- P1-2: Deep Research (`deep_research_answer`) & report export (`report_export.py` + CORS)
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.assistant import deep_research_answer  # noqa: E402
from wiki_context.assistant_tools import EvidencePool  # noqa: E402
from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.context import Principal  # noqa: E402
from wiki_context.report_export import build_docx_report, build_markdown_report  # noqa: E402
from wiki_context.scaffold import create_managed_vault, init_vault  # noqa: E402
from wiki_context.web_import import (  # noqa: E402
    extract_article_markdown,
    import_raw_content_to_vault,
    import_urls_to_vault,
    normalize_url,
    validate_public_http_url,
)


class TestWebImport(unittest.TestCase):
    def test_normalize_and_ssrf_validation(self) -> None:
        u1 = normalize_url("https://mp.weixin.qq.com/s?__biz=MzA&mid=123&utm_source=wx&from=singlemessage#frag")
        u2 = normalize_url("HTTPS://MP.WEIXIN.QQ.COM:443/s/?mid=123&__biz=MzA&fbclid=xyz")
        self.assertEqual(u1, u2)
        self.assertNotIn("utm_source", u1)
        self.assertNotIn("from=", u1)

        for bad in [
            "http://127.0.0.1:8080/admin",
            "http://localhost/secret",
            "http://10.0.0.5/internal",
            "http://169.254.169.254/latest/meta-data",
            "file:///etc/passwd",
            "https://user:pass@example.com/",
        ]:
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                validate_public_http_url(bad)

    def test_wechat_extraction_tolerates_unclosed_tags(self) -> None:
        html = """<!doctype html>
        <html>
        <head><title>Ignored Title</title></head>
        <body>
          <div class="nav">导航栏垃圾</div>
          <h1 id="activity-name">大模型推理加速实践</h1>
          <span id="js_name">工程技术专栏</span>
          <script>var ct = "1733961600";</script>
          <div id="js_content" class="rich_media_content">
            <p>第一段未闭合的正文内容，介绍 PagedAttention 核心原理。
            <ul>
              <li>要点一：减少显存碎片
              <li>要点二：提高吞吐量
            </ul>
            <p>第二段结论包含足够长的说明文本，以确保优先命中微信正文容器而非整页噪声。</p>
            <img data-src="https://mmbiz.qpic.cn/test.png" alt="架构图" />
          </div>
          <footer>页脚版权信息不应混入正文</footer>
        </body>
        </html>"""
        art = extract_article_markdown(html, "https://mp.weixin.qq.com/s/demo123")
        self.assertEqual(art["title"], "大模型推理加速实践")
        self.assertEqual(art["author"], "工程技术专栏")
        self.assertEqual(art["published_at"], "2024-12-12")
        self.assertIn("PagedAttention", art["markdown"])
        self.assertIn("- 要点一：减少显存碎片", art["markdown"])
        self.assertIn("![架构图](https://mmbiz.qpic.cn/test.png)", art["markdown"])
        self.assertNotIn("导航栏垃圾", art["markdown"])
        self.assertNotIn("页脚版权信息", art["markdown"])

    def test_managed_vault_import_is_indexed_searchable_and_readable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            src_ro = root / "readonly_sources"
            src_ro.mkdir()
            (src_ro / "existing.md").write_text("# 已有文档\n\n原始只读内容。\n", encoding="utf-8")

            ws = root / "managed_ws"
            create_managed_vault(ws, source_dir=src_ro, layout="zh", name="受管库")
            vcfg = VaultConfig.load(ws)

            sample_html = (
                "<html><head><title>4C接触网智能检测综述</title></head>"
                "<body><article><h2>核心算法</h2>"
                "<p>采用高分辨率线阵相机与边缘计算节点，实现接触网吊弦与绝缘子缺陷实时识别，准确率达到99.2%。</p>"
                "</article></body></html>"
            )

            with mock.patch("wiki_context.web_import.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                res = import_urls_to_vault(
                    ws,
                    ["https://example.com/articles/4c-review?utm_source=wechat"],
                    fetcher=lambda u: (u, sample_html),
                )
                self.assertEqual(res["imported_count"], 1)
                self.assertEqual(res["error_count"], 0)
                rel_path = res["items"][0]["rel_path"]
                self.assertTrue(rel_path.startswith("知识库/网页剪藏/"))
                # Original read-only source directory remains untouched
                self.assertEqual(list(src_ro.iterdir()), [src_ro / "existing.md"])

                # Cross-folder duplicate detection skips importing same canonical URL into another folder
                res_dup = import_urls_to_vault(
                    ws,
                    ["https://example.com/articles/4c-review/"],
                    folder="其他目录",
                    fetcher=lambda u: (u, sample_html),
                )
                self.assertEqual(res_dup["imported_count"], 0)
                self.assertEqual(res_dup["skipped_count"], 1)
                self.assertEqual(res_dup["items"][0]["status"], "skipped_duplicate")

                # Overwrite re-imports cleanly
                res_ov = import_urls_to_vault(
                    ws,
                    ["https://example.com/articles/4c-review"],
                    overwrite=True,
                    fetcher=lambda u: (u, sample_html.replace("99.2%", "99.5%")),
                )
                self.assertEqual(res_ov["imported_count"], 1)

            # Verify indexed & searchable & readable via KBService
            from wiki_context.mcp_server import KBService

            svc = KBService(ws)
            try:
                p = Principal(uid="console-admin", groups=("admin",))
                search_res = svc.tool_search({"query": "线阵相机 99.5%", "k": 5}, principal=p)
                wiki_hits = search_res.get("wiki_hits") or []
                self.assertTrue(
                    any("网页剪藏/" in str(h.get("source") or "") for h in wiki_hits),
                    f"Expected imported web clip in wiki_hits, got: {wiki_hits}",
                )
                clip_src = next(str(h["source"]) for h in wiki_hits if "网页剪藏/" in str(h.get("source") or ""))
                read_res = svc.tool_read({"source": clip_src, "start_line": 1, "end_line": 40}, principal=p)
                self.assertNotIn("error", read_res, f"wiki_read failed for {clip_src}: {read_res}")
                self.assertIn("99.5%", read_res.get("text", ""))
            finally:
                svc.close()

    def test_raw_content_markdown_sanitization_code_preservation_and_managed_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            src_ro = root / "ro_src"
            src_ro.mkdir()
            (src_ro / "base.md").write_text("# 原件\n\n保持只读。\n", encoding="utf-8")

            ws = root / "managed_raw"
            create_managed_vault(ws, source_dir=src_ro, layout="zh", name="受管粘贴库")

            md_payload = (
                "# 内网接口规范\n\n"
                "- 保留列表项与内联 <span class=\"tag\">v2</span> 标签\n"
                "- 行内代码应完整保留 `<script>inline_keep()</script>` 与 `[x](javascript:inline_keep())`\n\n"
                "```html\n<script>fenced_keep()</script>\n<a href=\"javascript:fenced_keep()\">demo</a>\n```\n\n"
                "<script>alert('xss1')</script>\n"
                "<style>body{display:none}</style>\n"
                "<iframe src=\"https://evil.invalid/frame\"></iframe>\n"
                "<object data=\"https://evil.invalid/obj\"></object>\n"
                "<embed src=\"https://evil.invalid/emb\">\n"
                "<svg onload=\"alert(2)\"><script>alert(3)</script></svg>\n"
                "<a href=\"java&#x09;script:alert(4)\" onclick=\"evil()\">安全文本</a>\n"
                "危险链接 [点我](javascript:alert(5)) 与 ![图](vbscript:msgbox(1))\n"
                "<script>unclosed_payload()"
            )

            res = import_raw_content_to_vault(
                ws,
                content=md_payload,
                source_url="http://10.0.0.8/wiki/api-spec?utm_source=copy",
                title="Line1\n# Injected\n" + "A" * 150,
            )
            self.assertEqual(res["status"], "imported")
            self.assertEqual(res["content_format"], "markdown")
            self.assertTrue(res["rel_path"].startswith("知识库/网页剪藏/"))
            # sources_root strictly read-only
            self.assertEqual(list(src_ro.iterdir()), [src_ro / "base.md"])

            saved_text = (ws / res["rel_path"]).read_text(encoding="utf-8")
            # content_hash & source_url_hash placed on lines 2 & 3 (top of frontmatter)
            fm_lines = saved_text.splitlines()
            self.assertEqual(fm_lines[0], "---")
            self.assertTrue(fm_lines[1].startswith("content_hash: "))
            self.assertTrue(fm_lines[2].startswith("source_url_hash: "))
            self.assertNotIn("\nurl_hash:", saved_text)
            # Single-line sanitized title clamped to 120 chars
            self.assertLessEqual(len(res["title"]), 120)
            self.assertNotIn("\n", res["title"])
            # Code spans preserved
            self.assertIn("`<script>inline_keep()</script>`", saved_text)
            self.assertIn("<script>fenced_keep()</script>", saved_text)
            # Non-code dangerous payloads stripped
            self.assertNotIn("alert('xss1')", saved_text)
            self.assertNotIn("body{display:none}", saved_text)
            self.assertNotIn("evil.invalid", saved_text)
            self.assertNotIn("onclick=", saved_text)
            self.assertNotIn("unclosed_payload", saved_text)
            self.assertNotIn("javascript:alert(5)", saved_text)
            self.assertNotIn("vbscript:msgbox", saved_text)
            self.assertIn("- 保留列表项与内联 <span class=\"tag\">v2</span> 标签", saved_text)
            self.assertIn("安全文本", saved_text)
            self.assertIn("点我", saved_text)

            from wiki_context.mcp_server import KBService

            svc = KBService(ws)
            try:
                p = Principal(uid="console-admin", groups=("admin",))
                sr = svc.tool_search({"query": "保留列表项", "k": 5}, principal=p)
                self.assertTrue(any("网页剪藏/" in str(h.get("source") or "") for h in (sr.get("wiki_hits") or [])))
            finally:
                svc.close()

    def test_raw_content_html_fragment_protocol_bypass_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "inplace_raw"
            init_vault(ws, layout="zh", name="原地库")

            # 1. Plain-text fallback in extract_article_markdown must remain intact for import_urls_to_vault
            plain_art = extract_article_markdown("纯文本或Markdown直通内容", "https://example.com/plain")
            self.assertEqual(plain_art["markdown"], "纯文本或Markdown直通内容")

            # 2. Script-only HTML fragment must be rejected, not passed through raw
            with self.assertRaises(ValueError):
                import_raw_content_to_vault(ws, content="<script>alert(1)</script>", content_format="html")

            # 3. HTML fragment without <body> + protocol obfuscation + <object>/<embed>
            html_frag = (
                '<article><h2>粘贴 HTML 片段</h2>'
                '<p>含正常链接 <a href="https://example.org/ok">正常</a>，'
                '混淆协议 <a href="&#106;avascript:alert(1)">绕过</a>，'
                '图片 <img src="java&#x09;script:alert(2)" alt="坏图" />'
                '<img src="data:text/html,evil" alt="坏图2" />'
                '<object data="https://evil.invalid/a"></object>'
                '<embed src="https://evil.invalid/b" />'
                '</p></article>'
            )
            cfg_dir = root / "cfg"
            with mock.patch("wiki_context.web_import.sync_vault", wraps=__import__("wiki_context.sync", fromlist=["sync_vault"]).sync_vault) as m_sync:
                res1 = import_raw_content_to_vault(
                    ws,
                    content=html_frag,
                    source_url="https://intranet.corp/doc/1",
                    config_dir=cfg_dir,
                )
                self.assertEqual(res1["content_format"], "html")
                self.assertEqual(res1["status"], "imported")
                self.assertEqual(m_sync.call_count, 1)
                self.assertEqual(m_sync.call_args.kwargs.get("config_dir"), cfg_dir)

            doc_text = (ws / res1["rel_path"]).read_text(encoding="utf-8")
            self.assertIn("[正常](https://example.org/ok)", doc_text)
            self.assertIn("绕过", doc_text)
            self.assertNotIn("javascript:", doc_text.lower())
            self.assertNotIn("data:text/html", doc_text.lower())
            self.assertNotIn("evil.invalid", doc_text)

            # 4. Same content -> skipped_duplicate
            res_dup = import_raw_content_to_vault(ws, content=html_frag, source_url="https://intranet.corp/doc/1")
            self.assertEqual(res_dup["status"], "skipped_duplicate")

            # 5. Same source_url with different content -> coexists when overwrite=False; overwrites when overwrite=True
            res_diff = import_raw_content_to_vault(
                ws,
                content="<p>同一链接的补充段落内容</p>",
                source_url="https://intranet.corp/doc/1",
            )
            self.assertEqual(res_diff["status"], "imported")
            self.assertNotEqual(res_diff["rel_path"], res1["rel_path"])

            res_ov = import_raw_content_to_vault(
                ws,
                content="<p>覆盖后的最新版本内容</p>",
                source_url="https://intranet.corp/doc/1",
                overwrite=True,
            )
            self.assertEqual(res_ov["status"], "imported")
            self.assertIn("覆盖后的最新版本内容", (ws / res_ov["rel_path"]).read_text(encoding="utf-8"))

            # 6. Long frontmatter (>1024B, <4096B) URL-hash dedup scan in import_urls_to_vault
            long_url = "https://example.com/articles/long?" + "&".join(f"k{i}={'v' * 40}" for i in range(28))
            long_html = f"<html><head><title>{'标题' * 50}</title></head><body><article><p>长头测试正文内容。</p></article></body></html>"
            with mock.patch("wiki_context.web_import.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                u_first = import_urls_to_vault(ws, [long_url], fetcher=lambda u: (u, long_html))
                self.assertEqual(u_first["imported_count"], 1)
                u_second = import_urls_to_vault(ws, [long_url], fetcher=lambda u: (u, long_html))
                self.assertEqual(u_second["imported_count"], 0)
                self.assertEqual(u_second["skipped_count"], 1)


class TestReportExportAndCors(unittest.TestCase):
    def test_markdown_and_docx_sanitization_citations_and_tables(self) -> None:
        cits = [
            {
                "n": 2,
                "vault_name": "工程库",
                "source": "史料/spec.md",
                "heading": "性能指标",
                "line_start": 12,
                "line_end": 20,
            },
            {
                "n": 5,
                "vault_name": "个人库",
                "source": "史料/notes.pdf",
                "page_num": 0,
            },
        ]
        md_body = (
            "## 执行摘要\n\n"
            "系统吞吐达到 3500 RPS [2]，PDF 首节含非法控制符\x0c\x00和链接 [参考文档](https://example.com) 与 *斜体*。\n\n"
            "---\n\n"
            "#### 详细参数表\n\n"
            "| **指标** | 说明 |\n"
            "| --- | --- |\n"
            "| QPS \\| 峰值 | 稳定 3500 [5] |\n"
        )
        out_md = build_markdown_report(title="系统报告", question="系统性能如何？", markdown=md_body, citations=cits)
        self.assertIn("[2] 「工程库」史料/spec.md（L12-20） — 性能指标", out_md)
        self.assertIn("[5] 「个人库」史料/notes.pdf（P.1）", out_md)

        docx_bytes = build_docx_report(title="系统报告", question="系统性能如何？", markdown=md_body, citations=cits)
        with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("word/document.xml", names)
            self.assertIn("word/styles.xml", names)
            doc_xml_bytes = zf.read("word/document.xml")
            doc_xml_str = doc_xml_bytes.decode("utf-8")
            # Valid XML (no control characters breaking parser)
            ET.fromstring(doc_xml_bytes)
            self.assertNotIn("\x0c", doc_xml_str)
            self.assertNotIn("****", doc_xml_str)
            self.assertNotIn("https://example.com", doc_xml_str)
            self.assertIn("参考文档", doc_xml_str)
            self.assertIn("QPS | 峰值", doc_xml_str)
            self.assertIn("Heading4", doc_xml_str)

    def test_export_report_endpoint_includes_tauri_cors_headers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            state = ConsoleState(config_dir=root / "cfg", enable_watcher=False)
            srv = create_console_server(state, host="127.0.0.1", port=0)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                port = srv.server_address[1]
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/", timeout=5) as r:
                    html = r.read().decode("utf-8")
                import re

                m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
                assert m is not None
                csrf = m.group(1)

                req = urllib.request.Request(
                    f"{base}/api/assistant/export-report",
                    data=json.dumps({
                        "title": "桌面导出测试",
                        "question": "测试问题",
                        "markdown": "## 结论\n\n测试正文 [1]。",
                        "citations": [{"n": 1, "source": "史料/a.md"}],
                        "format": "docx",
                    }).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-WCTX-CSRF": csrf,
                        "Origin": "tauri://localhost",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "tauri://localhost")
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    payload = resp.read()
                with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
                    ET.fromstring(zf.read("word/document.xml"))
            finally:
                srv.shutdown()
                srv.server_close()
                state.close()


class TestDeepResearch(unittest.TestCase):
    def _start_llm(self, mode: str = "ok") -> tuple[ThreadingHTTPServer, str]:
        calls: list[dict[str, Any]] = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                ln = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln > 0 else {}
                calls.append(body)
                if mode == "auth_fail":
                    err = json.dumps({"error": {"message": "Invalid API Key"}}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                sys_txt = ""
                for msg in body.get("messages") or []:
                    if msg.get("role") == "system":
                        sys_txt = str(msg.get("content") or "")
                        break
                if "规划专家" in sys_txt:
                    reply = json.dumps({
                        "title": "多库综合报告",
                        "outline": ["一、核心发现", "二、跨库对比"],
                        "sub_questions": [
                            {"query": "子课题一", "focus_terms": ["指标A"]},
                            {"query": "子课题二", "focus_terms": ["指标B"]},
                        ],
                    }, ensure_ascii=False)
                else:
                    reply = "## 执行摘要\n\n综合五库证据得出结论 [1][5]。\n"

                sse = (
                    f'data: {json.dumps({"choices": [{"delta": {"content": reply}}]}, ensure_ascii=False)}\n\n'
                    f'data: {json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]})}\n\n'
                    "data: [DONE]\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def test_parallel_retrieval_covers_all_five_vaults(self) -> None:
        srv, base_url = self._start_llm(mode="ok")
        try:
            pool = EvidencePool()
            catalog = [{"id": f"v{i}", "name": f"库{i}"} for i in range(1, 6)]
            called_vaults: list[str] = []
            lock = threading.Lock()

            def prepare_tool(name: str, args: dict[str, Any], _tok: Any) -> dict[str, Any]:
                vid = str(args.get("vault") or "")
                with lock:
                    called_vaults.append(vid)
                return {
                    "vid": vid,
                    "q": str(args.get("question") or ""),
                }

            def commit_tool(prep: dict[str, Any]) -> dict[str, Any]:
                vid = prep["vid"]
                pool.add_context_result(
                    vid,
                    f"库{vid}",
                    {
                        "primary_hits": [
                            {
                                "source": f"史料/{vid}.md",
                                "heading": "节",
                                "line_start": 1,
                                "line_end": 5,
                                "content": f"来自 {vid} 的关键证据。",
                            }
                        ]
                    },
                )
                return {"hits_count": 1}

            events = list(
                deep_research_answer(
                    question="请对比五个知识库的关键指标",
                    vault_catalog=catalog,
                    execute_tool=lambda n, a, t: commit_tool(prepare_tool(n, a, t)),
                    prepare_tool=prepare_tool,
                    commit_tool=commit_tool,
                    fallback_retrieve_all=lambda q, t: {},
                    get_evidence_snapshot=pool.snapshot,
                    llm_runtime={"protocol": "openai", "base_url": base_url, "model": "test-model"},
                )
            )
            ev_names = [k for k, _ in events]
            self.assertIn("done", ev_names)
            self.assertNotIn("error", ev_names)
            self.assertEqual(set(called_vaults), {"v1", "v2", "v3", "v4", "v5"})
            cits, _ = pool.snapshot()
            self.assertEqual({c["vault_id"] for c in cits}, {"v1", "v2", "v3", "v4", "v5"})
        finally:
            srv.shutdown()
            srv.server_close()

    def test_stage1_auth_error_fails_fast_without_retrieval(self) -> None:
        srv, base_url = self._start_llm(mode="auth_fail")
        try:
            called: list[str] = []
            events = list(
                deep_research_answer(
                    question="测试鉴权失败",
                    vault_catalog=[{"id": "v1", "name": "库1"}],
                    execute_tool=lambda n, a, t: called.append(n) or {"hits_count": 0},
                    fallback_retrieve_all=lambda q, t: {},
                    llm_runtime={"protocol": "openai", "base_url": base_url, "model": "test-model"},
                )
            )
            self.assertEqual(called, [])
            self.assertEqual(events[-1][0], "error")
            self.assertIn("401", str(events[-1][1].get("error") or ""))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
