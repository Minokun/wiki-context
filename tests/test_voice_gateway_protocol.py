"""Tests for `wiki-context` Universal Voice/Assistant Gateway Protocol v1."""

from __future__ import annotations

import json
import os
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

from wiki_context.config import save_domain_profile  # noqa: E402
from wiki_context.console import ConsoleState  # noqa: E402
from wiki_context.discovery import UDP_DISCOVERY_MAGIC, LanDiscoveryResponder  # noqa: E402
from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server  # noqa: E402
from wiki_context.gateway_ask import (  # noqa: E402
    GatewayAskManager,
    StreamingSpeechNormalizer,
    classify_ask_mode,
    sanitize_for_speech,
)
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import apply_secret_scrub  # noqa: E402


def _parse_sse(raw_bytes: bytes) -> list[tuple[str, str, Any]]:
    text = raw_bytes.decode("utf-8", errors="replace")
    events: list[tuple[str, str, Any]] = []
    cur_id = ""
    cur_ev = "message"
    cur_data: list[str] = []
    for line in text.splitlines():
        if line == "":
            if cur_data:
                joined = "\n".join(cur_data)
                try:
                    events.append((cur_id, cur_ev, json.loads(joined)))
                except ValueError:
                    events.append((cur_id, cur_ev, joined))
                cur_id = ""
                cur_ev = "message"
                cur_data = []
        elif line.startswith(":"):
            continue
        elif line.startswith("id:"):
            cur_id = line[3:].strip()
        elif line.startswith("event:"):
            cur_ev = line[6:].strip()
        elif line.startswith("data:"):
            cur_data.append(line[5:].lstrip())
    if cur_data:
        joined = "\n".join(cur_data)
        try:
            events.append((cur_id, cur_ev, json.loads(joined)))
        except ValueError:
            events.append((cur_id, cur_ev, joined))
    return events


class _FakeProtocolLLM:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.mode = "ok"
        self.delay_sec = 0.0
        self.reply_text = "根据 **4C规范** [1]，接触网检测速度为 160km/h，详见 https://intranet.example.com/4c (L10-L20)。"
        self.disconnect_event = threading.Event()
        self.entered_event = threading.Event()
        self.release_event = threading.Event()
        self._lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                with parent._lock:
                    parent.requests.append(body)
                    mode = parent.mode
                    delay = parent.delay_sec
                    reply = parent.reply_text

                parent.entered_event.set()
                if delay > 0:
                    time.sleep(delay)

                if mode == "hang_until_cancel":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    deadline = time.monotonic() + 5.0
                    sock = self.connection
                    while time.monotonic() < deadline and not parent.release_event.is_set():
                        try:
                            r, _, _ = select.select([sock], [], [], 0.05)
                            if r and sock.recv(1, socket.MSG_PEEK) == b"":
                                parent.disconnect_event.set()
                                return
                        except OSError:
                            parent.disconnect_event.set()
                            return
                    return

                has_tools = bool(body.get("tools"))
                msgs = body.get("messages") or []
                has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
                ct_kwargs = body.get("chat_template_kwargs") or {}
                thinking_disabled = ct_kwargs.get("enable_thinking") is False

                if mode == "empty_thinking_then_ok" and not thinking_disabled:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    chunk = {
                        "id": "cmpl_t",
                        "choices": [{"index": 0, "delta": {"reasoning_content": "Let me reason internally..."}, "finish_reason": None}],
                    }
                    end_chunk = {
                        "id": "cmpl_t",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                    }
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                    self.wfile.write(f"data: {json.dumps(end_chunk)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return

                if has_tools and not has_tool_result:
                    # Extract vault id from system prompt catalog (`- `<vid>`（...）`) or default to "wiki"
                    sys_txt = ""
                    for m in msgs:
                        if isinstance(m, dict) and m.get("role") == "system":
                            sys_txt = str(m.get("content") or "")
                            break
                    target_vid = "wiki"
                    if "`wiki-remote`" in sys_txt:
                        target_vid = "wiki-remote"
                    elif "`wiki-b`" in sys_txt:
                        target_vid = "wiki-b"
                    tc_payload = {
                        "id": "cmpl_tc",
                        "choices": [{
                            "index": 0,
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "kb_context",
                                        "arguments": json.dumps({"vault": target_vid, "question": "4C检测"}),
                                    },
                                }],
                            },
                            "finish_reason": "tool_calls",
                        }],
                    }
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(f"data: {json.dumps(tc_payload)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                if not thinking_disabled and mode != "empty_thinking_then_ok":
                    rc = {"id": "cmpl_1", "choices": [{"index": 0, "delta": {"reasoning_content": "分析过程"}, "finish_reason": None}]}
                    self.wfile.write(f"data: {json.dumps(rc)}\n\n".encode("utf-8"))
                mid = max(1, len(reply) // 2)
                for part in (reply[:mid], reply[mid:]):
                    c = {"id": "cmpl_1", "choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}]}
                    self.wfile.write(f"data: {json.dumps(c)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                fin = {"id": "cmpl_1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                self.wfile.write(f"data: {json.dumps(fin)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.release_event.set()
        self.srv.shutdown()
        self.srv.server_close()


def _http_req(
    url: str,
    *,
    token: str = "",
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
) -> tuple[int, bytes]:
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if payload is not None:
        hdrs.setdefault("Content-Type", "application/json")
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        exc.close()
        return exc.code, body


class VoiceGatewayProtocolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._old_env = {k: os.environ.get(k) for k in ("WCTX_USER", "WCTX_INTERNAL_MODEL")}
        os.environ["WCTX_USER"] = "tester"
        os.environ["WCTX_INTERNAL_MODEL"] = "1"

        self.v_wiki = self.root / "vaults" / "wiki"
        init_vault(self.v_wiki, name="弓网科技", layout="zh")
        (self.v_wiki / "史料" / "4c.md").write_text(
            "# 4C检测规范\n接触网 4C 检测速度为 160km/h，支持绝缘子缺陷自动识别。\n",
            encoding="utf-8",
        )
        save_domain_profile(self.v_wiki, {"domain": "轨道交通弓网检测", "entity_hints": ["4C检测"]})
        sync_vault(self.v_wiki)

        self.v_b = self.root / "vaults" / "wiki-b"
        init_vault(self.v_b, name="运维手册", layout="zh")
        (self.v_b / "史料" / "ops.md").write_text(
            "# 运维手册\n4C 检测车载相机标定周期为 30 天。\n",
            encoding="utf-8",
        )
        sync_vault(self.v_b)

        self.v_sens = self.root / "vaults" / "wiki-priv"
        init_vault(self.v_sens, name="个人隐私", layout="zh")
        vjson = self.v_sens / "vault.json"
        cfg = json.loads(vjson.read_text(encoding="utf-8"))
        cfg["sensitive"] = True
        vjson.write_text(json.dumps(cfg), encoding="utf-8")
        (self.v_sens / "史料" / "wallet.md").write_text(
            "# 钱包记录\n助记词: alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima\n"
            "地址: 0x1234567890abcdef1234567890abcdef12345678\nPIN码：5216\n"
            "正常说明: 个人项目备忘条目 ALPHA-1。\n",
            encoding="utf-8",
        )
        sync_vault(self.v_sens)

        self.llm = _FakeProtocolLLM()
        self.llm_rt: dict[str, Any] = {
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "mock-chat",
            "api_key": "sk-mock",
            "max_tokens": 1024,
            "disable_thinking": False,
        }
        self.remote_vaults: dict[str, dict[str, Any]] = {}

        self.tok_file = self.root / "tokens.json"
        self.tok_file.write_text(
            json.dumps({
                "version": 2,
                "tokens": [
                    {
                        "id": "tok_ctx",
                        "uid": "ctx-only",
                        "token": "tok_ctx_only",
                        "groups": ["reader"],
                        "allowed_vaults": ["wiki"],
                        "scopes": ["kb:context"],
                    },
                    {
                        "id": "tok_ask",
                        "uid": "eva-s31",
                        "token": "tok_eva_ask",
                        "groups": ["reader"],
                        "allowed_vaults": ["wiki", "wiki-b", "wiki-priv"],
                        "scopes": ["kb:context", "kb:ask"],
                    },
                    {
                        "id": "tok_peer",
                        "uid": "peer-2",
                        "token": "tok_peer_ask",
                        "groups": ["reader"],
                        "allowed_vaults": ["wiki", "wiki-remote"],
                        "scopes": ["kb:context", "kb:ask", "kb:remote_proxy"],
                    },
                    {
                        "id": "tok_mix",
                        "uid": "mix-tester",
                        "token": "tok_mix_ask",
                        "groups": ["reader"],
                        "allowed_vaults": ["wiki-priv", "wiki-remote"],
                        "scopes": ["kb:context", "kb:ask", "kb:remote_proxy"],
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.reg = TokenRegistry(token_file=self.tok_file)
        self.gw = MultiVaultGateway(
            {"wiki": self.v_wiki, "wiki-b": self.v_b, "wiki-priv": self.v_sens},
            tokens=self.reg,
            instance_id="inst_test01",
            fp="sha256:abcdef123456",
        )
        self.gw.ask_manager = GatewayAskManager(
            self.gw,
            llm_runtime_provider=lambda: dict(self.llm_rt),
            remote_vaults_provider=lambda: dict(self.remote_vaults),
            max_inflight=2,
        )
        self.srv = create_http_server(self.gw, host="127.0.0.1", port=0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.gw.close()
        self.llm.close()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def test_01_capabilities_and_scope_enforcement(self) -> None:
        st, raw = _http_req(f"{self.base}/v1/capabilities", token="tok_ctx_only")
        self.assertEqual(st, 200)
        caps = json.loads(raw.decode("utf-8"))
        self.assertEqual(caps["protocol_version"], "1.0")
        self.assertFalse(caps["features"]["ask"])
        self.assertFalse(caps["features"]["remote_proxy"])
        self.assertEqual([v["id"] for v in caps["vaults"]], ["wiki"])

        # Context-only token gets 403 on /v1/ask
        st_ask, raw_ask = _http_req(
            f"{self.base}/v1/ask",
            token="tok_ctx_only",
            method="POST",
            payload={"question": "4C检测速度"},
        )
        self.assertEqual(st_ask, 403)
        self.assertEqual(json.loads(raw_ask)["code"], "SCOPE_REQUIRED")

        # Ask token sees ask=True & its allowed vaults
        st2, raw2 = _http_req(f"{self.base}/v1/capabilities", token="tok_eva_ask")
        self.assertEqual(st2, 200)
        caps2 = json.loads(raw2.decode("utf-8"))
        self.assertTrue(caps2["features"]["ask"])
        self.assertTrue(caps2["features"]["ask_ready"])
        self.assertEqual({v["id"] for v in caps2["vaults"]}, {"wiki", "wiki-b", "wiki-priv"})

    def test_02_three_tier_thinking_modes_and_empty_thinking_fallback(self) -> None:
        self.assertEqual(classify_ask_mode("4C检测速度是多少", "auto", vault_count=1)["effective_mode"], "fast")
        self.assertEqual(classify_ask_mode("对比一下4C和2C的区别", "auto", vault_count=1)["effective_mode"], "think")
        self.assertEqual(classify_ask_mode("帮我深度分析弓网系统最近状况", "auto", vault_count=1)["effective_mode"], "deep")

        # fast sends enable_thinking=False
        st, raw = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={"question": "4C检测速度", "vaults": ["wiki"], "mode": "fast", "stream": False},
        )
        self.assertEqual(st, 200)
        self.assertEqual(self.llm.requests[-1]["chat_template_kwargs"], {"enable_thinking": False})

        # think enables thinking, and retries once with disable_thinking=True when upstream returns empty thinking
        self.llm.requests.clear()
        self.llm.mode = "empty_thinking_then_ok"
        st2, raw2 = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={"question": "4C检测速度", "vaults": ["wiki"], "mode": "think", "stream": False},
        )
        self.assertEqual(st2, 200)
        self.assertGreaterEqual(len(self.llm.requests), 2)
        self.assertNotIn("chat_template_kwargs", self.llm.requests[0])
        self.assertEqual(self.llm.requests[-1]["chat_template_kwargs"], {"enable_thinking": False})

    def test_03_speech_sanitizer_and_secret_redaction(self) -> None:
        md = "### 标题\n根据[文档](https://a.example.com/x) [1] (L12-L20)：\n- 速率 **160km/h**\n```python\nprint(1)\n```"
        spoken = sanitize_for_speech(md)
        self.assertNotIn("https://", spoken)
        self.assertNotIn("[1]", spoken)
        self.assertNotIn("L12-L20", spoken)
        self.assertNotIn("**", spoken)
        self.assertNotIn("print(1)", spoken)
        self.assertIn("160km/h", spoken)

        norm = StreamingSpeechNormalizer()
        s_parts = [norm.feed(c) for c in ("根据[1", "] **标准** https://a.co", "/x 速度 160。")]
        s_parts.append(norm.flush())
        merged = "".join(s_parts)
        self.assertNotIn("[1]", merged)
        self.assertNotIn("**", merged)
        self.assertNotIn("https://", merged)
        self.assertIn("160", merged)

        # Extended redaction on wallet / PIN / mnemonic without damaging normal prose
        raw_secret = (
            "助记词: alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima\n"
            "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima\n"
            "钱包 0x1234567890abcdef1234567890abcdef12345678 PIN码：5216\n"
            "This is a normal English sentence that should remain completely untouched."
        )
        scrubbed = apply_secret_scrub(raw_secret)
        self.assertNotIn("alpha bravo", scrubbed)
        self.assertNotIn("0x1234567890abcdef1234567890abcdef12345678", scrubbed)
        self.assertNotIn("5216", scrubbed)
        self.assertIn("normal English sentence", scrubbed)

        # /v1/context also scrubs sensitive output
        st, raw_ctx = _http_req(
            f"{self.base}/v1/context",
            token="tok_eva_ask",
            method="POST",
            payload={"vault": "wiki-priv", "question": "钱包助记词"},
        )
        self.assertEqual(st, 200)
        ctx_md = json.loads(raw_ctx)["context_markdown"]
        self.assertNotIn("alpha bravo", ctx_md)
        self.assertNotIn("0x1234567890abcdef", ctx_md)
        self.assertNotIn("5216", ctx_md)

    def test_04_sync_sse_and_json_with_voice_profile(self) -> None:
        st, raw_sse = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            headers={"Accept": "text/event-stream"},
            payload={
                "question": "4C检测速度是多少",
                "vaults": ["wiki"],
                "mode": "fast",
                "output_profile": {"channel": "voice", "max_chars": 150, "plain_speech": True},
            },
        )
        self.assertEqual(st, 200)
        events = _parse_sse(raw_sse)
        ev_names = [e[1] for e in events]
        self.assertIn("ack", ev_names)
        self.assertIn("delta", ev_names)
        self.assertEqual(ev_names[-1], "done")
        done_payload = events[-1][2]
        self.assertNotIn("https://", done_payload["answer_speech"])
        self.assertNotIn("[1]", done_payload["answer_speech"])
        self.assertTrue(done_payload["grounded"])
        self.assertTrue(len(done_payload["sources"]) >= 1)

    def test_05_sync_to_async_handoff_and_last_event_id_resume(self) -> None:
        self.llm.delay_sec = 0.35
        st, raw_sse = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            headers={"Accept": "text/event-stream"},
            payload={
                "question": "4C检测速度是多少",
                "vaults": ["wiki"],
                "mode": "fast",
                "latency_budget": {"sync_deadline_ms": 60, "allow_async_handoff": True},
            },
        )
        self.assertEqual(st, 200)
        events = _parse_sse(raw_sse)
        names = [e[1] for e in events]
        self.assertIn("ack", names)
        self.assertEqual(names[-1], "handoff")
        handoff = events[-1][2]
        handoff_id = events[-1][0]
        self.assertEqual(handoff_id, events[-2][0])
        self.assertEqual(handoff_id, str(handoff["last_seq"]))

        # Subscribe via Last-Event-ID using handoff's own SSE id on /v1/jobs/{id}/events
        st_ev, raw_ev = _http_req(
            f"{self.base}{handoff['stream_url']}",
            token="tok_eva_ask",
            headers={"Last-Event-ID": str(handoff_id)},
        )
        self.assertEqual(st_ev, 200)
        resumed = _parse_sse(raw_ev)
        resumed_names = [e[1] for e in resumed]
        self.assertIn("delta", resumed_names)
        self.assertEqual(resumed_names[-1], "done")
        self.assertNotIn("ack", resumed_names)

        # Deep mode immediate 202 JSON handoff
        self.llm.delay_sec = 0.1
        st_j, raw_j = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={
                "question": "全面梳理4C检测",
                "vaults": ["wiki"],
                "mode": "deep",
                "stream": False,
                "latency_budget": {"sync_deadline_ms": 2000, "allow_async_handoff": True},
            },
        )
        self.assertEqual(st_j, 202)
        h_obj = json.loads(raw_j)
        time.sleep(0.3)
        st_poll, raw_poll = _http_req(f"{self.base}/v1/jobs/{h_obj['job_id']}", token="tok_eva_ask")
        self.assertEqual(st_poll, 200)
        self.assertIn(json.loads(raw_poll)["status"], {"running", "done"})

    def test_06_cancellation_and_multi_tenant_isolation(self) -> None:
        self.llm.mode = "hang_until_cancel"
        st, raw_j = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={
                "question": "深度分析4C检测",
                "vaults": ["wiki"],
                "mode": "deep",
                "stream": False,
                "latency_budget": {"sync_deadline_ms": 100, "allow_async_handoff": True},
            },
        )
        self.assertEqual(st, 202)
        job_id = json.loads(raw_j)["job_id"]
        self.assertTrue(self.llm.entered_event.wait(timeout=2.0))

        # Other principal cannot view or cancel this job -> 404
        st_other, _ = _http_req(f"{self.base}/v1/jobs/{job_id}", token="tok_peer_ask")
        self.assertEqual(st_other, 404)
        st_other_del, _ = _http_req(f"{self.base}/v1/jobs/{job_id}", token="tok_peer_ask", method="DELETE")
        self.assertEqual(st_other_del, 404)

        # Owner deletes job -> cancels upstream socket
        st_del, raw_del = _http_req(f"{self.base}/v1/jobs/{job_id}", token="tok_eva_ask", method="DELETE")
        self.assertEqual(st_del, 200)
        self.assertEqual(json.loads(raw_del)["status"], "cancelled")
        self.assertTrue(self.llm.disconnect_event.wait(timeout=2.0))

    def test_07_idempotency_and_session_isolation(self) -> None:
        st1, raw1 = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={
                "question": "4C检测速度",
                "vaults": ["wiki"],
                "mode": "fast",
                "session_id": "s_eva",
                "idempotency_key": "idem_1",
                "stream": False,
            },
        )
        st2, raw2 = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={
                "question": "4C检测速度",
                "vaults": ["wiki"],
                "mode": "fast",
                "session_id": "s_eva",
                "idempotency_key": "idem_1",
                "stream": False,
            },
        )
        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        self.assertEqual(json.loads(raw1)["job_id"], json.loads(raw2)["job_id"])

        # Follow-up on same session_id carries history for eva-s31, but peer-2 with same session_id does not
        self.llm.requests.clear()
        _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={"question": "那它的缺陷识别呢", "vaults": ["wiki"], "mode": "fast", "session_id": "s_eva", "stream": False},
        )
        eva_msgs = self.llm.requests[-1]["messages"]
        self.assertTrue(any(m.get("role") == "assistant" for m in eva_msgs))

        self.llm.requests.clear()
        _http_req(
            f"{self.base}/v1/ask",
            token="tok_peer_ask",
            method="POST",
            payload={"question": "那它的缺陷识别呢", "vaults": ["wiki"], "mode": "fast", "session_id": "s_eva", "stream": False},
        )
        peer_msgs = self.llm.requests[-1]["messages"]
        self.assertFalse(any(m.get("role") == "assistant" for m in peer_msgs))

    def test_08_sensitive_vault_egress_lock(self) -> None:
        # Cloud LLM base_url -> 403 EGRESS_FORBIDDEN before touching upstream
        self.llm.requests.clear()
        self.llm_rt["base_url"] = "https://api.deepseek.com/v1"
        st, raw = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={"question": "个人项目备忘", "vaults": ["wiki-priv"], "mode": "fast", "session_id": "priv_s", "stream": False},
        )
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(raw)["code"], "EGRESS_FORBIDDEN")
        self.assertEqual(len(self.llm.requests), 0)

        # Loopback local LLM -> 200 OK & incognito (no history saved)
        self.llm_rt["base_url"] = self.llm.base_url
        st_ok, raw_ok = _http_req(
            f"{self.base}/v1/ask",
            token="tok_eva_ask",
            method="POST",
            payload={"question": "个人项目备忘", "vaults": ["wiki-priv"], "mode": "fast", "session_id": "priv_s", "stream": False},
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(json.loads(raw_ok)["sensitive"])
        self.assertEqual(self.gw.ask_manager._sessions.get_history("eva-s31", "priv_s"), [])

        # Mixing sensitive local vault + remote vault -> 403 POOL_ISOLATION
        self.remote_vaults["wiki-remote"] = {
            "id": "wiki-remote",
            "name": "公司知识库",
            "layout": "zh",
            "gateway_url": "http://127.0.0.1:9",
            "remote_vault_id": "wiki",
            "token": "rem_secret_tok",
            "docs": 1,
            "sections": 1,
            "sensitive": False,
            "llm_egress": "allow",
            "supports_search": True,
        }
        try:
            st_mix, raw_mix = _http_req(
                f"{self.base}/v1/ask",
                token="tok_mix_ask",
                method="POST",
                payload={"question": "混查测试", "vaults": ["wiki-priv", "wiki-remote"], "mode": "fast", "stream": False},
            )
            self.assertEqual(st_mix, 403)
            self.assertEqual(json.loads(raw_mix)["code"], "POOL_ISOLATION")
        finally:
            self.remote_vaults.pop("wiki-remote", None)

    def test_09_remote_proxy_and_multi_vault_auto(self) -> None:
        # Start upstream remote gateway serving wiki-b as "wiki"
        rem_tok_file = self.root / "rem_tokens.json"
        rem_tok_file.write_text(
            json.dumps({"version": 2, "tokens": [{"uid": "bridge", "token": "rem_secret_tok", "groups": ["reader"], "allowed_vaults": ["wiki"], "scopes": ["kb:context"]}]}),
            encoding="utf-8",
        )
        rem_gw = MultiVaultGateway({"wiki": self.v_b}, tokens=TokenRegistry(token_file=rem_tok_file))
        rem_srv = create_http_server(rem_gw, host="127.0.0.1", port=0)
        rem_url = f"http://127.0.0.1:{rem_srv.server_address[1]}"
        threading.Thread(target=rem_srv.serve_forever, daemon=True).start()
        try:
            self.remote_vaults["wiki-remote"] = {
                "id": "wiki-remote",
                "name": "公司知识库",
                "layout": "zh",
                "gateway_url": rem_url,
                "remote_vault_id": "wiki",
                "token": "rem_secret_tok",
                "docs": 1,
                "sections": 1,
                "sensitive": False,
                "llm_egress": "allow",
                "supports_search": True,
            }
            # Without kb:remote_proxy -> 403
            st_no, _ = _http_req(
                f"{self.base}/v1/context",
                token="tok_eva_ask",
                method="POST",
                payload={"vault": "wiki-remote", "question": "标定周期"},
            )
            self.assertEqual(st_no, 403)

            # With kb:remote_proxy -> 200 via /v1/context & /v1/ask
            st_ctx, raw_ctx = _http_req(
                f"{self.base}/v1/context",
                token="tok_peer_ask",
                method="POST",
                payload={"vault": "wiki-remote", "question": "标定周期"},
            )
            self.assertEqual(st_ctx, 200)
            self.assertIn("30 天", json.loads(raw_ctx)["context_markdown"])

            st_mv, raw_mv = _http_req(
                f"{self.base}/v1/context",
                token="tok_peer_ask",
                method="POST",
                payload={"vaults": ["auto"], "question": "4C检测 标定周期"},
            )
            self.assertEqual(st_mv, 200)
            mv_obj = json.loads(raw_mv)
            self.assertEqual(set(mv_obj["vaults"]), {"wiki", "wiki-remote"})

            st_ask, raw_ask = _http_req(
                f"{self.base}/v1/ask",
                token="tok_peer_ask",
                method="POST",
                payload={"question": "4C检测车载相机标定周期", "vaults": ["wiki", "wiki-remote"], "mode": "fast", "stream": False},
            )
            self.assertEqual(st_ask, 200)
        finally:
            rem_srv.shutdown()
            rem_srv.server_close()
            rem_gw.close()

    def test_10_concurrency_guard_busy_429_without_blocking_context(self) -> None:
        self.llm.mode = "hang_until_cancel"
        job_ids = []
        for idx in range(2):
            st, raw = _http_req(
                f"{self.base}/v1/ask",
                token="tok_eva_ask",
                method="POST",
                payload={"question": f"深度分析 {idx}", "vaults": ["wiki"], "mode": "deep", "stream": False, "latency_budget": {"sync_deadline_ms": 50}},
            )
            self.assertEqual(st, 202)
            job_ids.append(json.loads(raw)["job_id"])

        # 3rd concurrent ask immediately returns 429 BUSY
        st3, raw3 = _http_req(
            f"{self.base}/v1/ask",
            token="tok_peer_ask",
            method="POST",
            payload={"question": "第三个问题", "vaults": ["wiki"], "mode": "fast", "stream": False},
        )
        self.assertEqual(st3, 429)
        self.assertEqual(json.loads(raw3)["code"], "BUSY")

        # /v1/context remains unblocked and returns 200
        st_ctx, _ = _http_req(
            f"{self.base}/v1/context",
            token="tok_ctx_only",
            method="POST",
            payload={"vault": "wiki", "question": "4C检测"},
        )
        self.assertEqual(st_ctx, 200)

        for jid in job_ids:
            _http_req(f"{self.base}/v1/jobs/{jid}", token="tok_eva_ask", method="DELETE")

    def test_11_pairing_explicit_vaults_and_udp_discovery(self) -> None:
        cfg_dir = self.root / "console_cfg"
        state = ConsoleState(config_dir=cfg_dir, extra_vault_specs={"wiki": self.v_wiki}, enable_watcher=False)
        try:
            with self.assertRaises(ValueError):
                state.create_pairing_ticket(allowed_vaults=[], auto_start_gateway=False, allow_loopback=True)

            # Bind local lan gateway briefly on ephemeral port and verify pairing scopes
            srv = create_http_server(state.gateway, host="127.0.0.1", port=0, allow_zero_tokens=True)
            state._lan_server = srv
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            ticket = state.create_pairing_ticket(
                allowed_vaults=["wiki"],
                scopes=["kb:context", "kb:ask"],
                auto_start_gateway=False,
                allow_loopback=True,
            )
            conn_res = state.connect_with_pairing_code(
                code=ticket["code"],
                client_label="EVA-S31",
                allow_loopback=True,
            )
            self.assertEqual(conn_res["groups"], ["reader"])
            minted_tok = state.get_remote_token("wiki-remote")
            self.assertTrue(minted_tok.startswith("wctx_"))
            minted_scopes = state.token_registry.get_token_scopes(f"Bearer {minted_tok}")
            self.assertEqual(minted_scopes, ("kb:context", "kb:ask"))
            state.stop_lan_gateway()
        finally:
            state.close()

        # Verify UDP responder payload carries protocol_version + capabilities
        resp = LanDiscoveryResponder(
            instance_id="inst_udp",
            fp="sha256:udp",
            host_label="mac-test",
            get_gateway_port=lambda: 8090,
            get_capabilities=lambda: ["context", "ask", "jobs"],
        )
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        resp._sock = sock
        resp._thread = threading.Thread(target=resp._loop, daemon=True)
        resp._thread.start()
        cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        cli.settimeout(2.0)
        try:
            cli.sendto(UDP_DISCOVERY_MAGIC, sock.getsockname())
            data, _ = cli.recvfrom(2048)
            obj = json.loads(data.decode("utf-8"))
            self.assertEqual(obj["protocol_version"], "1.0")
            self.assertEqual(obj["capabilities"], ["context", "ask", "jobs"])
        finally:
            cli.close()
            resp.stop()


if __name__ == "__main__":
    unittest.main()
