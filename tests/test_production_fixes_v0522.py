"""Regression tests for v0.5.22 MVP feedback & log-audit fixes (REQ-01..REQ-08)."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from wiki_context.console import ConsoleState, _mint_token_into_file, create_console_server
from wiki_context.context import Principal
from wiki_context.mcp_server import KBService
from wiki_context.scaffold import init_vault
from wiki_context.sync import sync_vault


# Minimal valid 1x1 transparent PNG
_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class _FakeHTTPResponse:
    def __init__(self, body: bytes, content_type: str = "image/png", status: int = 200) -> None:
        self._buf = io.BytesIO(body)
        self.headers = {"Content-Type": content_type}
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *_args) -> None:
        self._buf.close()


class ProductionFixesV0522Test(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-v0522-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _make_zh_vault(self, name: str = "vault") -> Path:
        v = self.root / name
        init_vault(v, layout="zh")
        return v

    # REQ-01: wiki_inspect_visual recognizes Markdown embedded MinIO/external image URLs
    def test_req01_visual_markdown_embedded_image_urls(self) -> None:
        v = self._make_zh_vault("v_req01")
        src_dir = v / "史料" / "svn" / "JC24-11重庆27号线"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "详细技术方案V0.docx.md").write_text(
            "### 9.3.4 数据流\n\n"
            "![](http://10.10.10.96:9000/knowledgebase/wiki-image-v1-testflow.png)\n"
            "图 65 高配系统数据流图\n",
            encoding="utf-8",
        )
        sync_vault(v)
        with KBService(v) as svc:
            # 1) Allowlisted host + reachable image -> returns native image block + caption metadata
            with mock.patch.dict(os.environ, {"WCTX_VISUAL_IMAGE_HOSTS": "10.10.10.96:9000"}):
                with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(_PNG_1X1, "image/png")):
                    res_blocks, is_err = svc.tool_inspect_visual({
                        "source": "史料/svn/JC24-11重庆27号线/详细技术方案V0.docx",
                        "asset": "图 65",
                    })
            self.assertFalse(is_err, f"Unexpected error: {res_blocks}")
            self.assertIsInstance(res_blocks, list)
            img_blocks = [b for b in res_blocks if b.get("type") == "image"]
            self.assertEqual(len(img_blocks), 1)
            meta = json.loads(res_blocks[0]["text"])
            self.assertIn("图 65 高配系统数据流图", meta.get("caption", ""))

            # 2) Unreachable / blocked host -> structured external_images payload without misleading text
            with mock.patch.dict(os.environ, {"WCTX_VISUAL_IMAGE_HOSTS": "10.10.10.96:9000"}):
                with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timeout")):
                    res_err, is_err2 = svc.tool_inspect_visual({
                        "source": "史料/svn/JC24-11重庆27号线/详细技术方案V0.docx.md",
                    })
            self.assertTrue(is_err2)
            txt = json.dumps(res_err, ensure_ascii=False)
            self.assertIn("http://10.10.10.96:9000/knowledgebase/wiki-image-v1-testflow.png", txt)
            self.assertIn("图 65 高配系统数据流图", txt)
            self.assertNotIn("no embedded diagrams", txt.lower())
            self.assertNotIn("docs_with_visual=0", txt)

    # REQ-02: index & wiki_list preserve timestamps/author and support sort_by='recent'
    def test_req02_list_metadata_and_recent_sort(self) -> None:
        v = self._make_zh_vault("v_req02")
        s_dir = v / "史料" / "svn" / "JC26-04成德线"
        s_dir.mkdir(parents=True, exist_ok=True)
        (s_dir / "会议纪要-20261013.pdf.md").write_text(
            "---\n"
            'source_mtime: "2026-10-13T09:00:00+08:00"\n'
            'source_author: "mao"\n'
            "---\n\n# 会议纪要\n",
            encoding="utf-8",
        )
        (s_dir / "轨道检测装置（装配图）.PDF.md").write_text(
            "---\n"
            'source_mtime: "2026-11-25T11:40:50+08:00"\n'
            'source_author: "likai"\n'
            "---\n\n# 轨道检测装置装配图\n",
            encoding="utf-8",
        )
        sync_vault(v)
        with KBService(v) as svc:
            out = svc.tool_list({"filter": "JC26-04", "sort_by": "recent", "limit": 10})
            self.assertEqual(out["count"], 2)
            first = out["docs"][0]
            self.assertIn("轨道检测装置（装配图）", first["source"])
            self.assertEqual(first.get("source_author"), "likai")
            self.assertTrue(str(first.get("source_mtime", "")).startswith("2026-11-25"))
            self.assertTrue(str(first.get("converted_at", "")).endswith("+08:00"))

    # REQ-03: default minted token groups = ["reader"], and reader tokens cannot access console admin API
    def test_req03_token_default_least_privilege_reader(self) -> None:
        cfg_dir = self.root / "cfg"
        cfg_dir.mkdir(parents=True)
        tok_path = cfg_dir / "tokens.json"
        lock_path = cfg_dir / ".state.lock"
        minted = _mint_token_into_file(tok_path, lock_path, uid="dsh-client-1")
        self.assertEqual(minted["record"]["groups"], ["reader"])

        state = ConsoleState(config_dir=cfg_dir)
        try:
            created = state.create_token(uid="dsh-client-2")
            self.assertEqual(created["record"]["groups"], ["reader"])

            srv = create_console_server(state, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            try:
                import threading
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/overview",
                    headers={
                        "Authorization": f"Bearer {created['token']}",
                        "X-WCTX-Admin-Token": created["token"],
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                ctx.exception.close()
                self.assertEqual(ctx.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            state.close()

    # REQ-04: wiki_list returns total, shown, truncated and supports offset pagination
    def test_req04_list_pagination_total_and_truncated(self) -> None:
        v = self._make_zh_vault("v_req04")
        base = v / "史料" / "轨道巡检"
        base.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            (base / f"doc_{i:02d}.md").write_text(f"# 轨道巡检文档 {i}\n\n内容 {i}。\n", encoding="utf-8")
        sync_vault(v)
        with KBService(v) as svc:
            p1 = svc.tool_list({"filter": "轨道巡检", "limit": 2, "offset": 0})
            self.assertEqual(p1["total"], 5)
            self.assertEqual(p1["shown"], 2)
            self.assertEqual(p1["count"], 2)
            self.assertTrue(p1["truncated"])

            p2 = svc.tool_list({"filter": "轨道巡检", "limit": 2, "offset": 2})
            self.assertEqual(p2["total"], 5)
            self.assertEqual(p2["shown"], 2)
            self.assertTrue(p2["truncated"])

            p3 = svc.tool_list({"filter": "轨道巡检", "limit": 2, "offset": 4})
            self.assertEqual(p3["total"], 5)
            self.assertEqual(p3["shown"], 1)
            self.assertFalse(p3["truncated"])

            all_srcs = [d["source"] for p in (p1, p2, p3) for d in p["docs"]]
            self.assertEqual(len(set(all_srcs)), 5)

    # REQ-05: explicit project entity scoping prevents cross-project hijack of [S1]
    def test_req05_project_entity_scoping_prevents_cross_project_hijack(self) -> None:
        v = self._make_zh_vault("v_req05")
        cq_dir = v / "史料" / "svn" / "JC24-11重庆市轨道交通27号线" / "02启动"
        tj_dir = v / "史料" / "svn" / "JC26-05 天津z2电客车" / "02规划"
        cq_dir.mkdir(parents=True, exist_ok=True)
        tj_dir.mkdir(parents=True, exist_ok=True)

        (cq_dir / "项目风险登记册.md").write_text(
            "# 项目风险登记册\n\n## R-0001\n\n客户需求不明确风险，应对措施：需求评审。\n",
            encoding="utf-8",
        )
        for idx in range(6):
            (cq_dir / f"发货回执_{idx}.md").write_text(
                f"# 重庆27号线发货回执 {idx}\n\n设备清单与签收记录 {idx}。\n",
                encoding="utf-8",
            )
        (tj_dir / "总体设计方案.md").write_text(
            "# 天津Z2线总体设计方案\n\n## 3.6 风险项点\n\n风险项点1：接口风险项点。风险项点2：进度风险项点。风险项点3：施工风险项点。\n",
            encoding="utf-8",
        )
        sync_vault(v)
        with KBService(v) as svc:
            out = svc.tool_context({
                "question": "重庆27号线风险项点有哪些",
                "focus_terms": ["重庆27号线", "风险项点", "风险"],
            })
            hits = out.get("primary_hits") or []
            self.assertTrue(hits, "Expected primary hits for Chongqing Line 27")
            self.assertIn("JC24-11", hits[0]["source"])
            self.assertNotIn("JC26-05", hits[0]["source"])

    # REQ-06: boundary notes scope failed_sources by project & header surfaces updated_at
    def test_req06_boundary_notes_scoped_failed_sources_and_updated_at(self) -> None:
        v = self._make_zh_vault("v_req06")
        cq_dir = v / "史料" / "svn" / "JC24-11重庆27号线"
        cq_dir.mkdir(parents=True, exist_ok=True)
        (cq_dir / "技术方案.md").write_text(
            "# 重庆27号线技术方案\n\n## 9.10 弓网监测系统\n\n含低配、中配、高配。\n",
            encoding="utf-8",
        )
        sync_vault(v)
        with KBService(v) as svc:
            snap = svc._get_snapshot()
            # Inject failed_sources belonging to OTHER projects into summary for testing
            snap.summary["failed_count"] = 2
            snap.summary["failed_sources"] = [
                "史料/svn/JC22-06 广州地铁/损坏文件A.pdf",
                "史料/svn/JC25-03 乌鲁木齐2号/损坏文件B.pdf",
            ]
            out = svc.tool_context({
                "question": "重庆27号线技术方案 9.10 弓网监测系统",
                "focus_terms": ["重庆27号线", "9.10", "弓网监测系统"],
            })
            md = out["context_markdown"]
            first_line = md.splitlines()[0]
            self.assertIn('updated_at="', first_line)
            self.assertIn("+08:00", first_line)
            self.assertNotIn("全库另有 2 份史料转换失败未入索引", md)

    # REQ-07: wiki_read missing mirror returns basename-prioritized suggestions
    def test_req07_read_missing_mirror_basename_suggestions(self) -> None:
        v = self._make_zh_vault("v_req07")
        (v / "史料" / "svn" / "JC24-11重庆27号线").mkdir(parents=True, exist_ok=True)
        (v / "史料" / "svn" / "JC24-11重庆27号线" / "重庆27带宽计算.docx.md").write_text(
            "# 重庆27带宽计算\n\n总带宽 1.9GB/天。\n",
            encoding="utf-8",
        )
        (v / "史料" / "svn" / "JC24-11重庆27号线" / "010列").mkdir(parents=True, exist_ok=True)
        (v / "史料" / "svn" / "JC24-11重庆27号线" / "010列" / "2.pdf.md").write_text(
            "# 发货清单\n",
            encoding="utf-8",
        )
        sync_vault(v)
        with KBService(v) as svc:
            res = svc.tool_read({
                "source": "史料/svn/JC24-11重庆27号线/正式库补充/重庆27带宽计算.docx.md",
                "start": 1,
                "end": 60,
            })
            self.assertIn("error", res)
            suggs = res.get("suggestions") or []
            self.assertTrue(suggs, f"Expected suggestions in {res}")
            self.assertEqual(suggs[0], "史料/svn/JC24-11重庆27号线/重庆27带宽计算.docx.md")

    # REQ-08: MCP tools spec and instructions expose sort_by/offset, markdown visual, and business-friendly guidance
    def test_req08_mcp_instructions_and_tool_schema(self) -> None:
        v = self._make_zh_vault("v_req08")
        sync_vault(v)
        with KBService(v) as svc:
            for slim in (False, True):
                specs = {t["name"]: t for t in svc.build_tools_spec(slim_remote=slim)}
                wl_props = specs["wiki_list"]["inputSchema"]["properties"]
                self.assertIn("sort_by", wl_props)
                self.assertIn("offset", wl_props)
                self.assertIn("recent", specs["wiki_list"]["description"])
                self.assertIn("Markdown", specs["wiki_inspect_visual"]["description"])
            instr_zh = svc.build_server_instructions(slim_remote=True)
            self.assertIn("sort_by", instr_zh)
            self.assertIn("docs_with_visual", instr_zh)


if __name__ == "__main__":
    unittest.main()
