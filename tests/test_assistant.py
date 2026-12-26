"""Automated acceptance tests (G2-G7 + security/telemetry invariants) for Assistant Q&A.

Uses pure stdlib unittest and a local fake HTTP LLM server (no network calls).
"""

from __future__ import annotations

import json
import os
import re
import select
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import wiki_context.assistant as assistant_mod  # noqa: E402
from wiki_context.console import ConsoleState, create_console_server  # noqa: E402


def _parse_sse_response(raw_bytes: bytes) -> list[tuple[str, Any]]:
    text = raw_bytes.decode("utf-8", errors="replace")
    events: list[tuple[str, Any]] = []
    cur_ev = "message"
    cur_data: list[str] = []
    for line in text.splitlines():
        if line == "":
            if cur_data:
                joined = "\n".join(cur_data)
                try:
                    events.append((cur_ev, json.loads(joined)))
                except ValueError:
                    events.append((cur_ev, joined))
                cur_ev = "message"
                cur_data = []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            cur_ev = line[6:].strip()
        elif line.startswith("data:"):
            cur_data.append(line[5:].lstrip())
    if cur_data:
        joined = "\n".join(cur_data)
        try:
            events.append((cur_ev, json.loads(joined)))
        except ValueError:
            events.append((cur_ev, joined))
    return events


class _FakeLLMServer:
    """Configurable local fake OpenAI / Anthropic server for deterministic testing."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.mode = "openai_stream"
        self.reply_text = "根据知识库 [1]，默认限流阈值为 3500 RPS。"
        self.disconnect_events: list[threading.Event] = []
        self.first_chunk_sent = threading.Event()
        self.before_headers_entered = threading.Event()
        self.release_hang = threading.Event()
        self._lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _wait_for_client_disconnect(self, ev: threading.Event, timeout: float = 5.0) -> None:
                deadline = time.monotonic() + timeout
                sock = self.connection
                while time.monotonic() < deadline and not parent.release_hang.is_set():
                    try:
                        r, _, _ = select.select([sock], [], [], 0.05)
                        if r:
                            peek = sock.recv(1, socket.MSG_PEEK)
                            if peek == b"":
                                ev.set()
                                return
                    except OSError:
                        ev.set()
                        return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                with parent._lock:
                    parent.requests.append({
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    })
                    mode = parent.mode
                    reply = parent.reply_text

                if mode == "redirect_307":
                    self.send_response(307)
                    self.send_header("Location", "https://evil.example.com/v1/chat/completions")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                if mode == "silent_before_headers":
                    ev = threading.Event()
                    with parent._lock:
                        parent.disconnect_events.append(ev)
                    parent.before_headers_entered.set()
                    self._wait_for_client_disconnect(ev)
                    return

                if mode == "silent_after_headers":
                    ev = threading.Event()
                    with parent._lock:
                        parent.disconnect_events.append(ev)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    chunk = json.dumps({"choices": [{"delta": {"content": "首段"}}]})
                    self.wfile.write(f"data: {chunk}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    parent.first_chunk_sent.set()
                    self._wait_for_client_disconnect(ev)
                    return

                if mode == "silent_idle":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    parent.release_hang.wait(timeout=3.0)
                    return

                if mode == "reject_thinking_kwarg_then_stream":
                    if "chat_template_kwargs" in body:
                        err = json.dumps({"error": "unknown field chat_template_kwargs"}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(err)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(err)
                        return
                    mode = "openai_stream"

                if mode == "reject_stream_400_then_plain":
                    if body.get("stream") is True:
                        err = json.dumps({"error": "stream unsupported"}).encode("utf-8")
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(err)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(err)
                        return
                    resp_obj = {
                        "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
                    }
                    raw_out = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw_out)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw_out)
                    return

                if mode == "thinking_empty_then_8192":
                    max_tok = int(body.get("max_tokens") or 0)
                    if max_tok < 8192:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        c1 = json.dumps({"choices": [{"delta": {"reasoning_content": "思考中..."}, "finish_reason": "length"}]})
                        self.wfile.write(f"data: {c1}\n\ndata: [DONE]\n\n".encode("utf-8"))
                        self.wfile.flush()
                        return
                    mode = "openai_stream"

                if mode == "thinking_always_empty":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    c1 = json.dumps({"choices": [{"delta": {"reasoning_content": "还在想..."}, "finish_reason": "length"}]})
                    self.wfile.write(f"data: {c1}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    self.wfile.flush()
                    return

                if mode == "bad_midstream":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    c1 = json.dumps({"choices": [{"delta": {"content": "前一半"}}]})
                    self.wfile.write(f"data: {c1}\n\ndata: {{broken-json\n\n".encode("utf-8"))
                    self.wfile.flush()
                    return

                if mode == "length_truncated":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    c1 = json.dumps({"choices": [{"delta": {"content": "截断回答"}, "finish_reason": "length"}]})
                    self.wfile.write(f"data: {c1}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    self.wfile.flush()
                    return

                if mode == "anthropic_plain" or self.path.endswith("/messages"):
                    resp_obj = {
                        "id": "msg_1",
                        "content": [{"type": "text", "text": reply}],
                        "stop_reason": "end_turn",
                    }
                    raw_out = json.dumps(resp_obj, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw_out)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw_out)
                    return

                # Default: openai_stream
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                mid = max(1, len(reply) // 2)
                for part, fin in [(reply[:mid], None), (reply[mid:], "stop")]:
                    chunk = {"choices": [{"delta": {"content": part}, "finish_reason": fin}]}
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def reset(self, *, mode: str = "openai_stream", reply_text: str | None = None) -> None:
        with self._lock:
            self.requests.clear()
            self.disconnect_events.clear()
            self.mode = mode
            if reply_text is not None:
                self.reply_text = reply_text
        self.first_chunk_sent.clear()
        self.before_headers_entered.clear()
        self.release_hang.clear()

    def close(self) -> None:
        self.release_hang.set()
        self.server.shutdown()
        self.server.server_close()


class TestAssistant(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "wctx-home"
        self.fake_home = self.root / "fake-home"
        self.fake_home.mkdir(parents=True)

        self.llm = _FakeLLMServer()
        self.state = ConsoleState(config_dir=self.cfg_dir, client_home=self.fake_home)
        self.state.maybe_auto_generate_domain_profile_async = lambda *a, **kw: False  # type: ignore[method-assign]
        self.srv = create_console_server(self.state, host="127.0.0.1", port=0)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

        with urllib.request.urlopen(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
        assert m is not None
        self.csrf = m.group(1)

        # Onboard a realistic vault with public, restricted, secret, wiki, and errata
        self.vault_dir = self.root / "kb-main"
        (self.vault_dir / "公开").mkdir(parents=True)
        (self.vault_dir / "机密").mkdir(parents=True)
        (self.vault_dir / "公开" / "网关限流规范.md").write_text(
            "# 网关限流规范\n默认单租户限流阈值为 3500 RPS。\n示例凭据请勿外传：sk-1234567890abcdefghijklmnop。\n",
            encoding="utf-8",
        )
        (self.vault_dir / "公开" / "发布流程.md").write_text(
            "# 发布流程\n灰度发布前需完成自动化回归并通知值班工程师。\n",
            encoding="utf-8",
        )
        (self.vault_dir / "机密" / "底价核算.md").write_text(
            "# 内部底价秘密\nSECRET_INTERNAL_FLOOR_PRICE_999 万元。\n",
            encoding="utf-8",
        )
        self._api("/api/vaults/onboard", {
            "path": str(self.vault_dir),
            "vault_id": "kb-main",
            "name": "主知识库",
            "layout": "zh",
            "storage_mode": "in_place",
        })
        (self.vault_dir / "知识库" / "网关限流综述.md").write_text(
            "---\ntitle: 网关限流综述\nsources:\n  - 史料/公开/网关限流规范.md\n---\n\n# 网关限流综述\n标准单租户限流为 3500 RPS。\n",
            encoding="utf-8",
        )
        self._api("/api/vaults/sync", {"vault_id": "kb-main"})

        # Add errata pin + standalone memory
        self._api("/api/memory/create", {
            "vault_id": "kb-main",
            "kind": "errata",
            "text": "2026Q4 勘误：网关限流阈值已上调至 5000 RPS",
            "related_sources": ["史料/公开/网关限流规范.md"],
            "tags": ["限流"],
        })
        self._api("/api/memory/create", {
            "vault_id": "kb-main",
            "kind": "rule",
            "text": "灰度发布补充约定：网关限流调整必须在周二窗口执行",
            "triggers": ["网关限流", "灰度"],
            "tags": ["网关限流", "灰度"],
        })

        # ACL + Token restricted to other vault / partner group
        self._api("/api/acl/save", {
            "acl": {"partner": {"allow": ["**"], "deny": ["史料/机密/**"]}},
        })
        tok = self._api("/api/tokens/create", {
            "uid": "other-only",
            "label": "无权访问主库",
            "groups": ["partner"],
            "allowed_vaults": ["other-vault"],
        })
        self.denied_token_id = tok["record"]["id"]

        # Configure LLM pointing to local fake server
        self._api("/api/llm/config", {
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "mock-chat",
            "api_key": "local-test-key",
            "disable_thinking": True,
        })

    def tearDown(self) -> None:
        self.llm.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.state.close()
        self._tmp.cleanup()

    def _api(self, path: str, body: dict | None = None, *, base: str | None = None) -> dict:
        hdrs = {"X-WCTX-CSRF": self.csrf}
        data = None
        method = "GET"
        if body is not None:
            method = "POST"
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{base or self.base}{path}", data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _ask_sse(self, payload: dict[str, Any], *, timeout: float = 10.0) -> list[tuple[str, Any]]:
        hdrs = {"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"}
        req = urllib.request.Request(
            f"{self.base}/api/assistant/ask",
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        t0 = time.monotonic()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        self.assertLess(time.monotonic() - t0, timeout)
        return _parse_sse_response(raw)

    def _enable_vault(self, vault_id: str = "kb-main") -> dict:
        return self._api("/api/assistant/config", {"vault_id": vault_id, "enabled": True})

    def test_g2_permissions_scrub_errata_and_citations(self) -> None:
        self._enable_vault("kb-main")

        # 1. Restricted group perspective: denied file never enters prompt, secret scrubbed, errata included
        events = self._ask_sse({
            "vault_id": "kb-main",
            "question": "网关限流规范和内部底价是多少？",
            "principal_spec": {"type": "group", "groups": ["partner"]},
        })
        ev_names = [e[0] for e in events]
        self.assertEqual(ev_names[0], "evidence")
        self.assertIn("delta", ev_names)
        self.assertEqual(ev_names[-1], "done")

        ev_payload = events[0][1]
        citations = ev_payload["citations"]
        res = ev_payload["result"]
        for c in citations:
            layer = c["layer"]
            idx = c["idx"]
            if layer == "memory":
                m = res["memory_hits"][idx]
                expected_src = (m.get("related_sources") or [f"补充/{m.get('id')}.md"])[0]
                self.assertEqual(c["source"], expected_src)
            elif layer == "wiki":
                self.assertEqual(c["source"], res["wiki_hits"][idx]["source"])
            elif layer == "primary":
                self.assertEqual(c["source"], res["primary_hits"][idx]["source"])

        self.assertEqual(len(self.llm.requests), 1)
        req_text = json.dumps(self.llm.requests[0]["body"], ensure_ascii=False)
        self.assertNotIn("SECRET_INTERNAL_FLOOR_PRICE_999", req_text)
        self.assertNotIn("底价核算.md", req_text)
        self.assertIn("sk-1234567890abcdefghijklmnop", req_text)
        self.assertNotIn("[REDACTED", req_text)
        self.assertIn("5000 RPS", req_text)  # errata_pins included

        # 2. Token denied access to vault -> 0 LLM calls + fixed empty message
        self.llm.reset()
        events_denied = self._ask_sse({
            "vault_id": "kb-main",
            "question": "网关限流是多少？",
            "principal_spec": {"type": "token", "token_id": self.denied_token_id},
        })
        self.assertEqual(len(self.llm.requests), 0)
        deltas = "".join(p["text"] for n, p in events_denied if n == "delta")
        self.assertIn("知识库中未找到相关内容", deltas)

    def test_g3_authorization_sensitive_remote_redirect_and_rollback(self) -> None:
        # 1. Unenabled vault -> 403 and 0 LLM requests
        self._api("/api/assistant/config", {"vault_id": "kb-main", "enabled": False})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._ask_sse({"vault_id": "kb-main", "question": "限流"})
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(len(self.llm.requests), 0)

        # 2. Enable then change model -> non-sensitive local vault stays authorized (Phase 2 M4 decoupling)
        self._enable_vault("kb-main")
        self._api("/api/llm/config", {
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "mock-chat-v2",
            "api_key": "local-test-key",
        })
        cfg = self._api("/api/assistant/config")
        self.assertFalse(cfg["vaults"]["kb-main"]["needs_reconfirm"])
        self.assertTrue(cfg["vaults"]["kb-main"]["authorized"])
        ev_after_switch = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_after_switch[-1][0], "done")

        # 3. Empty evidence -> 0 LLM requests + fixed text + missing concepts
        self.llm.reset()
        ev_empty = self._ask_sse({"vault_id": "kb-main", "question": "量子纠缠超导协议参数是多少"})
        self.assertEqual(len(self.llm.requests), 0)
        delta_empty = "".join(p["text"] for n, p in ev_empty if n == "delta")
        self.assertIn("知识库中未找到相关内容", delta_empty)
        self.assertIn("库内未找到", delta_empty)

        # 4. Sensitive vault + non-loopback model -> 403 on enable and ask
        sens_dir = self.root / "kb-sens"
        sens_dir.mkdir()
        (sens_dir / "doc.md").write_text("# 敏感\n内容\n", encoding="utf-8")
        self._api("/api/vaults/onboard", {
            "path": str(sens_dir),
            "vault_id": "kb-sens",
            "name": "敏感库",
            "storage_mode": "in_place",
        })
        vjson = sens_dir / "vault.json"
        vdata = json.loads(vjson.read_text(encoding="utf-8"))
        vdata["sensitive"] = True
        vjson.write_text(json.dumps(vdata), encoding="utf-8")

        self._api("/api/llm/config", {
            "provider": "custom",
            "protocol": "openai",
            "base_url": "https://api.example.com/v1",
            "model": "cloud-model",
            "api_key": "sk-cloud-test",
        })
        with self.assertRaises(urllib.error.HTTPError) as ctx_s:
            self._enable_vault("kb-sens")
        ctx_s.exception.close()
        self.assertEqual(ctx_s.exception.code, 403)

        # Restore local LLM and test HTTP 307 redirect rejection
        self._api("/api/llm/config", {
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "mock-chat",
            "api_key": "local-test-key",
        })
        self._enable_vault("kb-main")
        self.llm.reset(mode="redirect_307")
        ev_redir = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_redir[-1][0], "error")
        self.assertIn("重定向", ev_redir[-1][1]["error"])

        # 5. Remote vault -> 400
        with self.state._lock:
            cdata = self.state._load_console_data()
            cdata["vaults"].append({"id": "rem-1", "kind": "remote", "gateway_url": "http://127.0.0.1:9999"})
            self.state._save_console_data(cdata)
        with self.assertRaises(urllib.error.HTTPError) as ctx_r:
            self._ask_sse({"vault_id": "rem-1", "question": "hello"})
        ctx_r.exception.close()
        self.assertEqual(ctx_r.exception.code, 400)

        # 6. Non-loopback binding with allow_remote_admin allows config & ask
        self.llm.reset(mode="openai_stream")
        with mock.patch("wiki_context.console._is_loopback_host", return_value=False):
            srv2 = create_console_server(
                self.state, host="0.0.0.0", port=0, allow_remote_admin=True, require_remote_token=False,
            )
            t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            t2.start()
            try:
                base2 = f"http://127.0.0.1:{srv2.server_address[1]}"
                with urllib.request.urlopen(f"{base2}/", timeout=5) as r2:
                    m2 = re.search(r'"csrfToken":\s*"([^"]+)"', r2.read().decode("utf-8"))
                    assert m2 is not None
                    csrf2 = m2.group(1)
                req_cfg = urllib.request.Request(
                    f"{base2}/api/assistant/config",
                    headers={"X-WCTX-CSRF": csrf2},
                    method="GET",
                )
                with urllib.request.urlopen(req_cfg, timeout=5) as r_cfg:
                    self.assertEqual(r_cfg.status, 200)
                req_ask = urllib.request.Request(
                    f"{base2}/api/assistant/ask",
                    data=json.dumps({"vault_id": "kb-main", "question": "网关限流"}).encode("utf-8"),
                    headers={"X-WCTX-CSRF": csrf2, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ask, timeout=5) as r_ask:
                    self.assertEqual(r_ask.status, 200)
                    evs_nl = _parse_sse_response(r_ask.read())
                self.assertEqual(evs_nl[-1][0], "done")
            finally:
                srv2.shutdown()
                srv2.server_close()

        # 7. assistant.disabled = true takes effect immediately WITHOUT restart (404)
        with self.state._lock:
            cdata = self.state._load_console_data()
            cdata.setdefault("assistant", {})["disabled"] = True
            self.state._save_console_data(cdata)
        with self.assertRaises(urllib.error.HTTPError) as ctx_dis:
            self._api("/api/assistant/config")
        ctx_dis.exception.close()
        self.assertEqual(ctx_dis.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as ctx_dis2:
            self._ask_sse({"vault_id": "kb-main", "question": "限流"})
        ctx_dis2.exception.close()
        self.assertEqual(ctx_dis2.exception.code, 404)

    def test_g4_stream_eof_bad_midstream_and_telemetry_isolation(self) -> None:
        self._enable_vault("kb-main")

        # Seed a fast MCP call first so we verify telemetry.stats() isn't polluted by assistant_ask
        self._api("/api/playground/inspect", {"vault_id": "kb-main", "question": "限流", "mode": "wiki_context"})
        self.state.telemetry.flush()
        before_stats = self._api("/api/logs/stats?hours=24")
        before_stdio = before_stats["stdio_calls"]
        before_p50 = before_stats["p50_ms"]

        # 1. Normal SSE ends within 1s and logs exactly 1 assistant row
        events = self._ask_sse({"vault_id": "kb-main", "question": "网关限流阈值是多少"}, timeout=2.0)
        self.assertEqual(events[0][0], "evidence")
        self.assertEqual(events[-1][0], "done")
        done_meta = events[-1][1]
        self.assertEqual(done_meta["channel"], "stream")

        self.state.telemetry.flush()
        logs = self._api("/api/logs/list?client=assistant&limit=10")["items"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["client"], "assistant")
        self.assertEqual(logs[0]["tool"], "assistant_ask")
        self.assertEqual(logs[0]["mode"], "stream")

        after_stats = self._api("/api/logs/stats?hours=24")
        self.assertEqual(after_stats["stdio_calls"], before_stdio)
        self.assertEqual(after_stats["p50_ms"], before_p50)

        # 2. Bad midstream data -> stream ends with event: error and no raw JSON 400 appended
        self.llm.reset(mode="bad_midstream")
        raw_req = urllib.request.Request(
            f"{self.base}/api/assistant/ask",
            data=json.dumps({"vault_id": "kb-main", "question": "网关限流"}).encode("utf-8"),
            headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(raw_req, timeout=5) as resp:
            raw_bytes = resp.read()
        self.assertNotIn(b'{"error": "bad', raw_bytes)
        bad_events = _parse_sse_response(raw_bytes)
        self.assertEqual(bad_events[-1][0], "error")

    def test_g5_cancellation_supersede_idle_timeout_and_noop_shutdown(self) -> None:
        self._enable_vault("kb-main")

        # 1. Client disconnects after first SSE chunk -> upstream detects disconnect within 3s
        self.llm.reset(mode="silent_after_headers")
        req = urllib.request.Request(
            f"{self.base}/api/assistant/ask",
            data=json.dumps({"vault_id": "kb-main", "question": "网关限流"}).encode("utf-8"),
            headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
            method="POST",
        )
        resp = urllib.request.urlopen(req, timeout=5)
        self.assertTrue(self.llm.first_chunk_sent.wait(timeout=3.0))
        # Read available initial bytes then drop connection
        resp.fp.read1(1024)
        resp.close()
        self.assertEqual(len(self.llm.disconnect_events), 1)
        self.assertTrue(self.llm.disconnect_events[0].wait(timeout=3.0))

        # 2. Client disconnects BEFORE upstream sends headers -> upstream detects disconnect within 3s
        self.llm.reset(mode="silent_before_headers")
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        payload = json.dumps({"vault_id": "kb-main", "question": "网关限流"}).encode("utf-8")
        http_req = (
            f"POST /api/assistant/ask HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            f"X-WCTX-CSRF: {self.csrf}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n"
        ).encode("utf-8") + payload
        s.sendall(http_req)
        self.assertTrue(self.llm.before_headers_entered.wait(timeout=3.0))
        s.close()
        self.assertEqual(len(self.llm.disconnect_events), 1)
        self.assertTrue(self.llm.disconnect_events[0].wait(timeout=3.0))

        # 3. Supersede in-flight request with new ask -> old stream ends with error within 2s & old upstream closes
        self.llm.reset(mode="silent_after_headers")
        old_events_box: list[list[tuple[str, Any]]] = []
        old_done = threading.Event()

        def _run_old() -> None:
            old_events_box.append(self._ask_sse({"vault_id": "kb-main", "question": "网关限流"}, timeout=5.0))
            old_done.set()

        t_old = threading.Thread(target=_run_old, daemon=True)
        t_old.start()
        self.assertTrue(self.llm.first_chunk_sent.wait(timeout=3.0))
        old_disc = self.llm.disconnect_events[0]

        self.llm.mode = "openai_stream"
        new_events = self._ask_sse({"vault_id": "kb-main", "question": "发布流程"}, timeout=5.0)
        self.assertEqual(new_events[-1][0], "done")
        self.assertTrue(old_done.wait(timeout=2.0))
        self.assertTrue(old_disc.wait(timeout=2.0))
        self.assertEqual(old_events_box[0][-1][0], "error")

        # 4. Stream idle timeout -> error event
        old_timeout = self.state._assistant_stream_timeout
        self.state._assistant_stream_timeout = 0.4
        try:
            self.llm.reset(mode="silent_idle")
            ev_idle = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"}, timeout=4.0)
            self.assertEqual(ev_idle[-1][0], "error")
        finally:
            self.state._assistant_stream_timeout = old_timeout

        # 5. Monkeypatch _shutdown_socket to no-op -> request thread still returns < 3s when cancelled
        self.llm.reset(mode="silent_after_headers")
        with mock.patch.object(assistant_mod, "_shutdown_socket", lambda _s: None):
            tok = self.state._assistant_sessions.begin()
            out_events: list[tuple[str, Any]] = []
            gen_done = threading.Event()

            def _run_gen() -> None:
                for item in assistant_mod.answer(
                    retrieve_fn=lambda q, ext: {"primary_hits": [{"source": "a.md", "content": "限流 3500"}]},
                    question="限流",
                    llm_runtime={"protocol": "openai", "base_url": self.llm.base_url, "model": "mock-chat"},
                    cancel_token=tok,
                    stream_read_timeout=10.0,
                    total_timeout_sec=10.0,
                ):
                    out_events.append(item)
                gen_done.set()

            tg = threading.Thread(target=_run_gen, daemon=True)
            tg.start()
            self.assertTrue(self.llm.first_chunk_sent.wait(timeout=3.0))
            t_cancel = time.monotonic()
            tok.cancel()
            self.assertTrue(gen_done.wait(timeout=3.0))
            self.assertLess(time.monotonic() - t_cancel, 3.0)
            self.assertEqual(out_events[-1][0], "error")
            self.llm.release_hang.set()

    def test_g6_fallbacks_anthropic_thinking_and_truncated(self) -> None:
        self._enable_vault("kb-main")

        # 1. Strip chat_template_kwargs on 400 while staying in stream channel
        self.llm.reset(mode="reject_thinking_kwarg_then_stream")
        ev_strip = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_strip[-1][0], "done")
        self.assertEqual(ev_strip[-1][1]["channel"], "stream")
        self.assertEqual(len(self.llm.requests), 2)

        # 2. Fallback to plain when stream=True gets 400
        self.llm.reset(mode="reject_stream_400_then_plain")
        ev_plain = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_plain[-1][0], "done")
        self.assertEqual(ev_plain[-1][1]["channel"], "plain")

        # 3. Thinking empty -> exactly 1 retry at 8192 succeeds
        self.llm.reset(mode="thinking_empty_then_8192")
        ev_think_ok = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_think_ok[-1][0], "done")
        self.assertEqual(len(self.llm.requests), 2)
        self.assertEqual(self.llm.requests[1]["body"]["max_tokens"], 8192)

        # 4. Thinking empty twice -> error with "关闭思考" hint
        self.llm.reset(mode="thinking_always_empty")
        ev_think_fail = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_think_fail[-1][0], "error")
        self.assertIn("关闭思考", ev_think_fail[-1][1]["error"])

        # 5. Truncated finish_reason=length -> done.truncated=True
        self.llm.reset(mode="length_truncated")
        ev_trunc = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_trunc[-1][0], "done")
        self.assertTrue(ev_trunc[-1][1]["truncated"])

        # 6. Anthropic protocol plain
        self._api("/api/llm/config", {
            "provider": "anthropic",
            "protocol": "anthropic",
            "base_url": self.llm.base_url,
            "model": "claude-mock",
            "api_key": "ant-key",
        })
        self._enable_vault("kb-main")
        self.llm.reset(mode="anthropic_plain", reply_text="Anthropic 回答 [1]")
        ev_ant = self._ask_sse({"vault_id": "kb-main", "question": "网关限流"})
        self.assertEqual(ev_ant[-1][0], "done")
        self.assertEqual(ev_ant[-1][1]["channel"], "plain")
        self.assertIn("Anthropic 回答", "".join(p["text"] for n, p in ev_ant if n == "delta"))

    def test_g7_followup_isolation_missing_concepts_and_route(self) -> None:
        self._enable_vault("kb-main")

        # Solo second question baseline
        solo = self._api("/api/playground/inspect", {
            "vault_id": "kb-main",
            "question": "发布流程是什么？",
            "mode": "wiki_context",
        })["result"]

        # Follow-up carrying a first question with an unseen term ("超导量子")
        events = self._ask_sse({
            "vault_id": "kb-main",
            "question": "发布流程是什么？",
            "history": [{"q": "超导量子网关限流是多少", "a": "上一轮回答"}],
        })
        ev_res = events[0][1]["result"]
        self.assertEqual(ev_res["route"], solo["route"])
        self.assertNotIn("超导量子", json.dumps(ev_res.get("missing_concepts") or [], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
