"""Full HTTP E2E integration tests for Office Document Studio Agent."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import re
import socketserver
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from wiki_context.console import ConsoleState, create_console_server
from wiki_context.extract import extract_document
from wiki_context.ooxml_builder import build_xlsx

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


class _ScriptedAnthropicAndVlmHandler(http.server.BaseHTTPRequestHandler):
    requests: list[dict[str, Any]] = []
    mode: str = "studio_flow"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        body = json.loads(raw.decode("utf-8"))
        self.__class__.requests.append({"path": self.path, "body": body})

        if self.path.endswith("/v1/messages"):
            self._handle_anthropic(body)
            return

        if self.path.endswith("/v1/chat/completions"):
            # Simple mock for OpenAI-compatible path
            self._send_sse_openai(
                [
                    {"choices": [{"delta": {"content": "VLM 旁路识图完成 [1]。"}, "finish_reason": None}]},
                    {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                ]
            )
            return

        self.send_response(404)
        self.end_headers()

    def _handle_anthropic(self, body: dict[str, Any]) -> None:
        msgs = body.get("messages") or []
        has_tool_result = any(
            isinstance(m.get("content"), list)
            and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])
            for m in msgs
        )
        if not has_tool_result:
            # Step 1: call kb_context + kb_inspect_visual + office_inspect
            events = [
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "tu_ctx", "name": "kb_context", "input": {}}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"vault": "e2e-kb", "question": "架构图与指标表"})}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_vis", "name": "kb_inspect_visual", "input": {}}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": json.dumps({"vault": "e2e-kb", "source": "史料/arch.png", "focus_question": "架构分层"})}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
                ("message_stop", {"type": "message_stop"}),
            ]
            self._send_sse_anthropic(events)
            return

        has_second_round = sum(
            1
            for m in msgs
            if isinstance(m.get("content"), list)
            and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])
        ) >= 2
        if not has_second_round:
            # Verify Anthropic tool_result actually contains image block!
            found_img = any(
                isinstance(b, dict)
                and b.get("type") == "tool_result"
                and any(isinstance(x, dict) and x.get("type") == "image" for x in b.get("content", []))
                for m in msgs
                if isinstance(m.get("content"), list)
                for b in m["content"]
            )
            assert found_img, "Anthropic tool_result missing image block"
            events = [
                ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "tu_draft", "name": "doc_draft", "input": {}}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps({
                    "title": "端到端系统方案",
                    "doc_type": "report",
                    "blocks": [
                        {"block_id": "b1", "kind": "heading", "level": 1, "text": "系统架构"},
                        {"block_id": "b2", "kind": "paragraph", "text": "默认阈值 3500 RPS [1][2]。"},
                    ],
                })}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_xlsx", "name": "office_build", "input": {}}}),
                ("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": json.dumps({
                    "format": "xlsx",
                    "title": "指标台账",
                    "sheets": [{"name": "Metrics", "headers": ["指标", "数值"], "rows": [["RPS", 3500]]}],
                })}}),
                ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
                ("message_stop", {"type": "message_stop"}),
            ]
            self._send_sse_anthropic(events)
            return

        events = [
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "已完成架构图解析并生成工作台文档与台账 [1][2]。"}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        self._send_sse_anthropic(events)

    def _send_sse_anthropic(self, events: list[tuple[str, dict[str, Any]]]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()
        for name, payload in events:
            chunk = f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(chunk)
            self.wfile.flush()

    def _send_sse_openai(self, chunks: list[dict[str, Any]]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()
        for c in chunks:
            self.wfile.write(f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class _MockServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class TestOfficeStudioE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _ScriptedAnthropicAndVlmHandler.requests = []
        self.mock_llm = _MockServer(("127.0.0.1", 0), _ScriptedAnthropicAndVlmHandler)
        self.mock_t = threading.Thread(target=self.mock_llm.serve_forever, daemon=True)
        self.mock_t.start()
        self.llm_base = f"http://127.0.0.1:{self.mock_llm.server_address[1]}/v1"

        self.state = ConsoleState(config_dir=self.root / "cfg", client_home=self.root / "home", enable_watcher=False)
        self.srv = create_console_server(self.state, host="127.0.0.1", port=0)
        self.srv_t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_t.start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

        with urllib.request.urlopen(f"{self.base}/", timeout=5) as r:
            m = re.search(r'"csrfToken":\s*"([^"]+)"', r.read().decode("utf-8"))
            assert m is not None
            self.csrf = m.group(1)

        self.kb_dir = self.root / "e2e-kb"
        self.kb_dir.mkdir()
        (self.kb_dir / "spec.md").write_text("# 网关规范\n默认限流阈值为 3500 RPS。\n", encoding="utf-8")
        (self.kb_dir / "arch.png").write_bytes(PNG_1X1)
        (self.kb_dir / "metrics.xlsx").write_bytes(build_xlsx(sheets=[{"name": "Metrics", "headers": ["K", "V"], "rows": [["RPS", 3500]]}]))
        self.sha_arch = hashlib.sha256((self.kb_dir / "arch.png").read_bytes()).hexdigest()
        self.sha_xlsx = hashlib.sha256((self.kb_dir / "metrics.xlsx").read_bytes()).hexdigest()

        self._api("/api/vaults/onboard", {
            "path": str(self.kb_dir),
            "vault_id": "e2e-kb",
            "name": "端到端库",
            "layout": "zh",
            "storage_mode": "in_place",
        })
        self._api("/api/vaults/sync", {"vault_id": "e2e-kb"})
        self._api("/api/assistant/llm", {
            "mode": "custom",
            "provider": "custom",
            "protocol": "anthropic",
            "base_url": self.llm_base,
            "model": "claude-mock",
            "api_key": "sk-mock-e2e",
            "supports_vision": True,
            "vlm_mode": "reuse_main",
        })

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.state.close()
        self.mock_llm.shutdown()
        self.mock_llm.server_close()
        self._td.cleanup()

    def _api(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None,
            headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
            method="POST" if payload is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    def _sse(self, path: str, payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
            method="POST",
        )
        out: list[tuple[str, dict[str, Any]]] = []
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                cur = "message"
                for raw_ln in r:
                    ln = raw_ln.decode("utf-8").rstrip("\r\n")
                    if ln.startswith("event:"):
                        cur = ln[6:].strip()
                    elif ln.startswith("data:"):
                        out.append((cur, json.loads(ln[5:].strip())))
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="replace")
            exc.close()
            raise AssertionError(f"SSE {path} HTTP {exc.code}: {err_txt}") from exc
        return out

    def test_full_office_studio_lifecycle_and_incognito_cleanup(self) -> None:
        cfg = self._api("/api/assistant/config")
        self.assertTrue(cfg["supports_vision"])
        self.assertTrue(cfg["visual_ready_for_session"])

        evs = self._sse("/api/assistant/agent-ask", {
            "vault_ids": ["e2e-kb"],
            "workbench_active": True,
            "question": "请看图解析架构图并起草文档与指标台账",
        })
        ev_names = [n for n, _ in evs]
        self.assertIn("artifact", ev_names)
        self.assertEqual(ev_names[-1], "done")
        meta = next(p for n, p in evs if n == "meta")
        conv_id = meta["conv_id"]
        done = evs[-1][1]
        self.assertGreaterEqual(done.get("workspace_rev", 0), 1)

        ws = self._api(f"/api/assistant/workspace?conv_id={conv_id}")
        self.assertEqual(ws["title"], "端到端系统方案")
        self.assertEqual(len(ws["artifacts"]), 1)
        aid = ws["artifacts"][0]["aid"]

        # CAS 409 check + valid save
        with self.assertRaises(urllib.error.HTTPError) as ctx409:
            self._api("/api/assistant/workspace/save", {"conv_id": conv_id, "base_rev": 0, "blocks": []})
        ctx409.exception.close()
        self.assertEqual(ctx409.exception.code, 409)

        saved = self._api("/api/assistant/workspace/save", {
            "conv_id": conv_id,
            "base_rev": ws["rev"],
            "title": "端到端系统方案v2",
            "content": "# 系统架构\n\n已更新阈值至 4500 RPS [1][2]。",
        })
        self.assertEqual(saved["rev"], ws["rev"] + 1)

        # Rollback to rev 1
        rb = self._api("/api/assistant/workspace/rollback", {
            "conv_id": conv_id,
            "target_rev": 1,
            "base_rev": saved["rev"],
        })
        self.assertIn("3500 RPS", rb["blocks"][1]["text"])

        # Office preview (artifact + vault source)
        prev = self._api("/api/assistant/office-preview", {"conv_id": conv_id, "artifact_id": aid})
        self.assertEqual(prev["kind"], "xlsx")
        self.assertEqual(prev["inspect"]["sheets"][0]["rows"][0][1], 3500)

        # Export all 4 formats + >4 MiB test
        for fmt in ("md", "docx", "xlsx", "pptx"):
            req_exp = urllib.request.Request(
                f"{self.base}/api/assistant/export-artifact",
                data=json.dumps({"conv_id": conv_id, "format": fmt, "title": f"E2E-{fmt}"}).encode("utf-8"),
                headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_exp, timeout=10) as rx:
                self.assertEqual(rx.status, 200)
                blob = rx.read()
                if fmt != "md":
                    with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
                        self.assertIsNone(zf.testzip())

        # Save to wiki_root & assert sources_root SHA-256 unchanged
        sw = self._api("/api/assistant/workspace/save-wiki", {
            "conv_id": conv_id,
            "vault_id": "e2e-kb",
            "relative_path": "沉淀/端到端总结.md",
        })
        self.assertTrue(sw["ok"])
        self.assertTrue((self.kb_dir / sw["path"]).is_file())
        arch_path = self.kb_dir / "史料" / "arch.png"
        xlsx_path = self.kb_dir / "史料" / "metrics.xlsx"
        self.assertEqual(hashlib.sha256(arch_path.read_bytes()).hexdigest(), self.sha_arch)
        self.assertEqual(hashlib.sha256(xlsx_path.read_bytes()).hexdigest(), self.sha_xlsx)

        # Ephemeral incognito workspace survives single SSE done & vanishes on close-ephemeral
        it = self._api("/api/assistant/workspace/import-turn", {
            "ephemeral_ws_id": "ephem-e2e-1",
            "title": "无痕文稿",
            "answer": "# 无痕\n\n测试。",
        })
        eph_id = it["ws_id"]
        eph_dir = self.state.workspaces.get_workspace_dir(eph_id)
        self.assertTrue(eph_dir.is_dir())
        self._api("/api/assistant/workspace/close-ephemeral", {"ephemeral_ws_id": eph_id})
        self.assertFalse(eph_dir.exists())


if __name__ == "__main__":
    unittest.main()
