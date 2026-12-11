"""Offline integration tests (G2, G3, G6, G7, G8, G9, G10) for Step B4 Console Agent Services."""
from __future__ import annotations

import json
import os
import re
import select
import socket
import sqlite3
import stat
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
from urllib.parse import urlparse
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.gateway import GatewayRoutesMixin, MultiVaultGateway, TokenRegistry, _HighBacklogHTTPServer  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import TelemetryStore  # noqa: E402


def _parse_sse(raw: bytes) -> list[tuple[str, Any]]:
    text = raw.decode("utf-8", errors="replace")
    events: list[tuple[str, Any]] = []
    ev = "message"
    lines: list[str] = []
    for line in text.splitlines():
        if line == "":
            if lines:
                body = "\n".join(lines)
                try:
                    events.append((ev, json.loads(body)))
                except ValueError:
                    events.append((ev, body))
                ev = "message"
                lines = []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            ev = line[6:].strip()
        elif line.startswith("data:"):
            lines.append(line[5:].lstrip())
    if lines:
        body = "\n".join(lines)
        try:
            events.append((ev, json.loads(body)))
        except ValueError:
            events.append((ev, body))
    return events


class _FakeAgentLLMServer:
    """Mock OpenAI SSE server driving tool_calls + citations + slow stream scenarios."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.mode = "tool_loop"  # tool_loop | unsupported_400 | slow_hang
        self.target_vault = "local-ok"
        self.query_text = "限流"
        self.answer_text = "根据知识库 [1]，系统默认限流阈值为 3500 RPS。"
        self.slow_chunk_sent = threading.Event()
        self.release_slow = threading.Event()
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                nbytes = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(nbytes) if nbytes > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                with parent._lock:
                    parent.requests.append({"path": self.path, "body": body})
                    mode = parent.mode
                    target_v = parent.target_vault
                    q_txt = parent.query_text
                    ans = parent.answer_text

                msgs = body.get("messages") or []
                has_tools = bool(body.get("tools"))
                has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in msgs)
                is_stream = bool(body.get("stream"))

                if has_tools and mode == "unsupported_400":
                    err = json.dumps({"error": {"message": "tools are not supported by this model"}}).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    self.wfile.flush()
                    return

                if not is_stream:
                    msg_obj: dict[str, Any] = {"role": "assistant", "content": ans}
                    fin_r = "stop"
                    if has_tools and not has_tool_result and mode != "slow_hang":
                        msg_obj = {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "kb_context",
                                    "arguments": json.dumps(
                                        {"vault": target_v, "question": q_txt, "focus_terms": [q_txt]},
                                        ensure_ascii=False,
                                    ),
                                },
                            }],
                        }
                        fin_r = "tool_calls"
                    payload = json.dumps({"choices": [{"index": 0, "message": msg_obj, "finish_reason": fin_r}]}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    self.wfile.flush()
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                def _emit_chunk(choice_delta: dict[str, Any], fin: str | None = None) -> None:
                    chunk = {"choices": [{"index": 0, "delta": choice_delta, "finish_reason": fin}]}
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                # Probe check or tool invocation step
                if has_tools and not has_tool_result and mode != "slow_hang":
                    _emit_chunk({
                        "tool_calls": [{
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "kb_context",
                                "arguments": json.dumps(
                                    {"vault": target_v, "question": q_txt, "focus_terms": [q_txt]},
                                    ensure_ascii=False,
                                ),
                            },
                        }]
                    })
                    _emit_chunk({}, fin="tool_calls")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return

                if mode == "slow_hang":
                    _emit_chunk({"content": "开始分析"})
                    parent.slow_chunk_sent.set()
                    deadline = time.monotonic() + 15.0
                    while time.monotonic() < deadline and not parent.release_slow.is_set():
                        try:
                            r, _, _ = select.select([self.connection], [], [], 0.05)
                            if r and self.connection.recv(1, socket.MSG_PEEK) == b"":
                                break
                        except OSError:
                            break
                        time.sleep(0.05)
                    return

                mid = max(1, len(ans) // 2)
                _emit_chunk({"content": ans[:mid]})
                _emit_chunk({"content": ans[mid:]}, fin="stop")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def reset(self, *, mode: str = "tool_loop", target_vault: str | None = None) -> None:
        with self._lock:
            self.requests.clear()
            self.mode = mode
            if target_vault is not None:
                self.target_vault = target_vault
        self.slow_chunk_sent.clear()
        self.release_slow.clear()

    def close(self) -> None:
        self.release_slow.set()
        self.srv.shutdown()
        self.srv.server_close()


class _SpyGatewayServer:
    """Real MultiVaultGateway wrapped with path spy and controllable hang switches."""

    def __init__(self, gw: MultiVaultGateway) -> None:
        self.gw = gw
        self.paths: list[str] = []
        self.hang_vaults = False
        self.hang_context = False
        self.vaults_entered = threading.Event()
        self.context_entered = threading.Event()
        self.release_hang = threading.Event()
        self._lock = threading.Lock()
        parent = self

        class SpyHandler(GatewayRoutesMixin, BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            gateway = gw

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _wait_hang(self) -> None:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not parent.release_hang.is_set():
                    try:
                        r, _, _ = select.select([self.connection], [], [], 0.05)
                        if r and self.connection.recv(1, socket.MSG_PEEK) == b"":
                            return
                    except OSError:
                        return
                    time.sleep(0.05)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path.rstrip("/") or "/"
                with parent._lock:
                    parent.paths.append(f"GET {path}")
                    hang_v = parent.hang_vaults
                if path == "/v1/vaults" and hang_v:
                    parent.vaults_entered.set()
                    self._wait_hang()
                    return
                if not self.try_gateway_get(path):
                    self._send_json(404, {"error": f"Not found: {path}"})

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path.rstrip("/") or "/"
                with parent._lock:
                    parent.paths.append(f"POST {path}")
                    hang_c = parent.hang_context
                if path == "/v1/context" and hang_c:
                    parent.context_entered.set()
                    self._wait_hang()
                    return
                if not self.try_gateway_post(path):
                    self._send_json(404, {"error": f"Not found: {path}"})

        self.srv = _HighBacklogHTTPServer(("127.0.0.1", 0), SpyHandler)
        self.port = self.srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def clear_paths(self) -> None:
        with self._lock:
            self.paths.clear()

    def close(self) -> None:
        self.release_hang.set()
        self.srv.shutdown()
        self.srv.server_close()
        self.gw.close()


class TestAssistantConsoleService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "cfg"
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(parents=True)

        # Build local vaults
        self.v_local_ok = self.root / "v_local_ok"
        init_vault(self.v_local_ok, name="本地规范库", layout="zh")
        (self.v_local_ok / "史料" / "公开").mkdir(parents=True, exist_ok=True)
        (self.v_local_ok / "史料" / "公开" / "限流.md").write_text(
            "# 限流规范\n默认限流阈值为 3500 RPS。\n",
            encoding="utf-8",
        )
        # Long file (> 3500 chars) for truncation test
        long_lines = [f"第 {i:03d} 条细则：服务超时配置与熔断策略详细说明。" * 2 for i in range(1, 140)]
        (self.v_local_ok / "史料" / "公开" / "长文档.md").write_text("\n".join(long_lines) + "\n", encoding="utf-8")
        sync_vault(self.v_local_ok)

        self.v_local_sens = self.root / "v_local_sens"
        init_vault(self.v_local_sens, name="本地敏感库", layout="zh")
        (self.v_local_sens / "史料").mkdir(parents=True, exist_ok=True)
        (self.v_local_sens / "史料" / "绝密.md").write_text("# 绝密方案\n内部代号 OMEGA-77。\n", encoding="utf-8")
        sync_vault(self.v_local_sens)

        # Build remote vaults behind spy gateway
        self.v_rem_pub = self.root / "v_rem_pub"
        init_vault(self.v_rem_pub, name="远端研发库", layout="zh")
        (self.v_rem_pub / "史料").mkdir(parents=True, exist_ok=True)
        (self.v_rem_pub / "史料" / "网关文档.md").write_text("# 远端网关\n限流阈值为 3500 RPS。\n", encoding="utf-8")
        sync_vault(self.v_rem_pub)

        self.v_rem_sens = self.root / "v_rem_sens"
        init_vault(self.v_rem_sens, name="远端敏感库", layout="zh")
        rs_cfg = json.loads((self.v_rem_sens / "vault.json").read_text(encoding="utf-8"))
        rs_cfg["sensitive"] = True
        (self.v_rem_sens / "vault.json").write_text(json.dumps(rs_cfg), encoding="utf-8")
        (self.v_rem_sens / "史料").mkdir(parents=True, exist_ok=True)
        (self.v_rem_sens / "史料" / "机密.md").write_text("# 远端机密\n秘密参数 ZETA-99。\n", encoding="utf-8")
        sync_vault(self.v_rem_sens)

        self.rem_tok_file = self.root / "rem_tokens.json"
        self.rem_tok_file.write_text(
            json.dumps({
                "tokens": [
                    {"uid": "u_allow", "token": "tok_allow", "groups": ["all"], "llm_egress_policy": "allow"},
                    {"uid": "u_forbid", "token": "tok_forbid", "groups": ["all"], "llm_egress_policy": "forbid"},
                    {"uid": "u_local", "token": "tok_local", "groups": ["all"], "llm_egress_policy": "only_local"},
                    {"uid": "u_legacy", "token": "tok_legacy", "groups": ["all"]},
                ]
            }),
            encoding="utf-8",
        )
        self.rem_tel_db = self.root / "rem_tel.sqlite"
        self.rem_tel = TelemetryStore(db_path=self.rem_tel_db, async_writer=False)
        with mock.patch.dict(os.environ, {"WCTX_USER": "gw_owner", "WCTX_INTERNAL_MODEL": "1"}):
            gw = MultiVaultGateway(
                {"rem_pub": self.v_rem_pub, "rem_sens": self.v_rem_sens},
                tokens=TokenRegistry(token_file=self.rem_tok_file),
                telemetry=self.rem_tel,
                instance_id="rem-gw-1",
            )
        self.spy_gw = _SpyGatewayServer(gw)

        self.llm = _FakeAgentLLMServer()
        self.state = ConsoleState(config_dir=self.cfg_dir, client_home=self.fake_home, enable_watcher=False)
        self.state.maybe_auto_generate_domain_profile_async = lambda *a, **kw: False  # type: ignore[method-assign]
        self.srv = create_console_server(self.state, host="127.0.0.1", port=0)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

        with urllib.request.urlopen(f"{self.base}/api/bootstrap", timeout=5) as resp:
            boot = json.loads(resp.read().decode("utf-8"))
        self.csrf = str(boot["csrfToken"])

        # Configure local loopback mock LLM & onboard local vaults
        self._api("/api/llm/config", {
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "mock-agent",
            "api_key": "local-key",
        })
        self._api("/api/vaults/onboard", {
            "path": str(self.v_local_ok),
            "vault_id": "local-ok",
            "storage_mode": "in_place",
            "auto_compile": False,
        })
        self._api("/api/vaults/onboard", {
            "path": str(self.v_local_sens),
            "vault_id": "local-sens",
            "storage_mode": "in_place",
            "auto_compile": False,
        })
        c_sens = json.loads((self.v_local_sens / "vault.json").read_text(encoding="utf-8"))
        c_sens["sensitive"] = True
        (self.v_local_sens / "vault.json").write_text(json.dumps(c_sens), encoding="utf-8")
        with mock.patch.dict(os.environ, {"WCTX_USER": "local_owner", "WCTX_INTERNAL_MODEL": "1"}):
            self.state.gateway.upsert_vault("local-sens", self.v_local_sens)

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.state.close()
        self.spy_gw.close()
        self.llm.close()
        self._tmp.cleanup()

    def _api(self, path: str, body: dict[str, Any] | None = None, *, base: str | None = None, csrf: str | None = None) -> Any:
        tgt_base = base or self.base
        hdrs = {"X-WCTX-CSRF": csrf or self.csrf}
        data = None
        method = "GET"
        if body is not None:
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            method = "POST"
        req = urllib.request.Request(f"{tgt_base}{path}", data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _agent_ask_sse(self, body: dict[str, Any], *, timeout: float = 10.0) -> list[tuple[str, Any]]:
        req = urllib.request.Request(
            f"{self.base}/api/assistant/agent-ask",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            self.assertEqual(resp.headers.get("Connection"), "close")
            return _parse_sse(resp.read())

    def _connect_remote_as(self, local_id: str, remote_vid: str, token: str) -> None:
        from wiki_context.console import _StateTx

        def _mut(tx: _StateTx) -> None:
            vaults = [v for v in (tx.console.get("vaults") or []) if isinstance(v, dict) and v.get("id") != local_id]
            vaults.append({
                "id": local_id,
                "kind": "remote",
                "remote_vault_id": remote_vid,
                "name": local_id,
                "layout": "zh",
                "gateway_url": self.spy_gw.base_url,
                "added_at": "2026-12-06T16:00:00+08:00",
            })
            tx.console["vaults"] = vaults
            assert tx.remotes is not None
            tx.remotes.setdefault("credentials", {})[local_id] = {
                "token": token,
                "updated_at": "2026-12-06T16:00:00+08:00",
            }
            tx.save_remotes = True

        self.state._mutate_state(_mut, touch_remotes=True)

    def test_g2_unified_guard_egress_iron_law_undeclared_cross_pool_and_redaction(self) -> None:
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._connect_remote_as("rem-forbid", "rem_pub", "tok_forbid")
        self._connect_remote_as("rem-undec", "rem_pub", "tok_legacy")
        self._connect_remote_as("rem-local", "rem_pub", "tok_local")
        self._connect_remote_as("rem-sens", "rem_sens", "tok_legacy")

        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "local-sens", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-local", "enabled": True})

        # 1. Unified pre-guard: disabled -> 404 across ALL /api/assistant/* routes
        with self.state._lock:
            cd = self.state._load_console_data()
            cd.setdefault("assistant", {})["disabled"] = True
            self.state._save_console_data(cd)
        for ep, payload in [
            ("/api/assistant/config", None),
            ("/api/assistant/history/list", None),
            ("/api/assistant/history/get?conv_id=conv_aaaa", None),
            ("/api/assistant/config", {"vault_id": "local-ok", "enabled": True}),
            ("/api/assistant/agent-ask", {"vault_ids": ["local-ok"], "question": "hi"}),
            ("/api/assistant/history/delete", {"conv_id": "conv_aaaa"}),
            ("/api/assistant/remote-confirm", {"vault_id": "rem-undec", "confirmed": True}),
            ("/api/assistant/remote-description", {"vault_id": "rem-undec", "manual_description": "d"}),
            ("/api/assistant/citation-read", {"vault_id": "local-ok", "source": "史料/公开/限流.md"}),
            ("/api/assistant/reset-tool-cache", {}),
        ]:
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._api(ep, payload)
            ctx.exception.close()
            self.assertEqual(ctx.exception.code, 404, f"Expected 404 on {ep}")
        with self.state._lock:
            cd = self.state._load_console_data()
            cd.setdefault("assistant", {})["disabled"] = False
            self.state._save_console_data(cd)

        # 2. Non-loopback bind -> 403 across ALL /api/assistant/* routes
        with mock.patch("wiki_context.console._is_loopback_host", return_value=False):
            srv2 = create_console_server(self.state, host="0.0.0.0", port=0, allow_remote_admin=True)
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
            try:
                base2 = f"http://127.0.0.1:{srv2.server_address[1]}"
                boot2 = self._api("/api/bootstrap", base=base2)
                csrf2 = boot2["csrfToken"]
                for ep, payload in [
                    ("/api/assistant/config", None),
                    ("/api/assistant/history/list", None),
                    ("/api/assistant/history/get?conv_id=conv_aaaa", None),
                    ("/api/assistant/config", {"vault_id": "local-ok", "enabled": True}),
                    ("/api/assistant/agent-ask", {"vault_ids": ["local-ok"], "question": "hi"}),
                    ("/api/assistant/history/delete", {"conv_id": "conv_aaaa"}),
                    ("/api/assistant/remote-confirm", {"vault_id": "rem-undec", "confirmed": True}),
                    ("/api/assistant/remote-description", {"vault_id": "rem-undec", "manual_description": "d"}),
                    ("/api/assistant/citation-read", {"vault_id": "local-ok", "source": "史料/公开/限流.md"}),
                    ("/api/assistant/reset-tool-cache", {}),
                ]:
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        self._api(ep, payload, base=base2, csrf=csrf2)
                    ctx.exception.close()
                    self.assertEqual(ctx.exception.code, 403, f"Expected 403 on {ep}")
            finally:
                srv2.shutdown()
                srv2.server_close()

        # 3. Remote forbid -> 403 (0 context / 0 LLM)
        self.spy_gw.clear_paths()
        self.llm.reset()
        with self.assertRaises(urllib.error.HTTPError) as ctx_f:
            self._api("/api/assistant/config", {"vault_id": "rem-forbid", "enabled": True})
        ctx_f.exception.close()
        self.assertEqual(ctx_f.exception.code, 403)
        self.assertFalse(any("/v1/context" in p for p in self.spy_gw.paths))
        self.assertEqual(len(self.llm.requests), 0)

        # 4. Sensitive remote iron law + non-loopback block + confirm cannot bypass
        cfg = self._api("/api/assistant/config")
        self.assertTrue(cfg["vaults"]["rem-sens"]["sensitive"])
        self.assertEqual(cfg["vaults"]["rem-sens"]["llm_egress"], "only_local")
        with self.assertRaises(urllib.error.HTTPError) as ctx_sc:
            self._api("/api/assistant/remote-confirm", {"vault_id": "rem-sens", "confirmed": True})
        ctx_sc.exception.close()
        self.assertEqual(ctx_sc.exception.code, 403)

        # Non-sensitive undeclared: cannot enable before confirm; works after confirm; invalidates on provider change
        self._api("/api/assistant/remote-description", {"vault_id": "rem-undec", "manual_description": "手填研发描述"})
        with self.assertRaises(urllib.error.HTTPError) as ctx_u1:
            self._api("/api/assistant/config", {"vault_id": "rem-undec", "enabled": True})
        ctx_u1.exception.close()
        self.assertEqual(ctx_u1.exception.code, 403)

        self._api("/api/assistant/remote-confirm", {"vault_id": "rem-undec", "confirmed": True, "also_enable": True})
        cfg = self._api("/api/assistant/config")
        self.assertTrue(cfg["vaults"]["rem-undec"]["authorized"])
        self.assertEqual(cfg["vaults"]["rem-undec"]["manual_description"], "手填研发描述")

        # Provider upgrades tok_legacy -> only_local -> old undeclared confirmation auto-invalidates; manual_description survives!
        tok_doc = json.loads(self.rem_tok_file.read_text(encoding="utf-8"))
        for r in tok_doc["tokens"]:
            if r["token"] == "tok_legacy":
                r["llm_egress_policy"] = "only_local"
        time.sleep(0.02)
        self.rem_tok_file.write_text(json.dumps(tok_doc), encoding="utf-8")
        cfg_after = self._api("/api/assistant/config")
        self.assertEqual(cfg_after["vaults"]["rem-undec"]["llm_egress"], "only_local")
        self.assertEqual(cfg_after["vaults"]["rem-undec"]["manual_description"], "手填研发描述")

        # Restore back to undeclared -> old confirm is gone so needs_undeclared_confirm is True again!
        for r in tok_doc["tokens"]:
            if r["token"] == "tok_legacy":
                r.pop("llm_egress_policy", None)
        time.sleep(0.02)
        self.rem_tok_file.write_text(json.dumps(tok_doc), encoding="utf-8")
        cfg_back = self._api("/api/assistant/config")
        self.assertTrue(cfg_back["vaults"]["rem-undec"]["needs_undeclared_confirm"])

        # Switch to non-loopback model -> rem-sens cannot enable
        self._api("/api/llm/config", {
            "provider": "custom",
            "protocol": "openai",
            "base_url": "https://api.example.com/v1",
            "model": "cloud-v1",
            "api_key": "sk-cloud",
        })
        with self.assertRaises(urllib.error.HTTPError) as ctx_rs:
            self._api("/api/assistant/config", {"vault_id": "rem-sens", "enabled": True})
        ctx_rs.exception.close()
        self.assertEqual(ctx_rs.exception.code, 403)

        # Restore local LLM for cross-pool + redaction checks
        self._api("/api/llm/config", {
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "mock-agent",
            "api_key": "local-key",
        })
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "local-sens", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-local", "enabled": True})

        # 5. Cross-sensitive-pool 403 (0 remote calls)
        self.spy_gw.clear_paths()
        with self.assertRaises(urllib.error.HTTPError) as ctx_p1:
            self._agent_ask_sse({"vault_ids": ["local-sens", "rem-allow"], "question": "混合检查"})
        ctx_p1.exception.close()
        self.assertEqual(ctx_p1.exception.code, 403)
        self.assertEqual(self.spy_gw.paths, [])

        with self.assertRaises(urllib.error.HTTPError) as ctx_p2:
            self._agent_ask_sse({"vault_ids": ["rem-local", "rem-allow"], "question": "远端混问"})
        ctx_p2.exception.close()
        self.assertEqual(ctx_p2.exception.code, 403)
        self.assertFalse(any("/v1/context" in p for p in self.spy_gw.paths))

        # 6. Sensitive / only_local session -> rem-local + local-ok works, 0 /mcp calls, BOTH telemetry DBs redacted!
        self.spy_gw.clear_paths()
        self.llm.reset(mode="tool_loop", target_vault="rem-local")
        evs = self._agent_ask_sse({"vault_ids": ["local-ok", "rem-local"], "question": "绝密限流参数查询"})
        names = [n for n, _ in evs]
        self.assertIn("done", names)
        meta_ev = next(p for n, p in evs if n == "meta")
        self.assertTrue(meta_ev["incognito"])
        self.assertFalse(any("/mcp" in p for p in self.spy_gw.paths))

        self.state.telemetry.flush()
        with sqlite3.connect(self.cfg_dir / "telemetry.sqlite") as con:
            lrows = con.execute(
                "SELECT tool, query_redacted, focus_terms_json, missing_concepts_json, hit_sources_json "
                "FROM mcp_invocations ORDER BY id ASC"
            ).fetchall()
        self.assertGreaterEqual(len(lrows), 2)
        for _t, q_r, f_j, m_j, h_j in lrows:
            self.assertEqual(q_r, "")
            self.assertEqual(f_j, "[]")
            self.assertEqual(m_j, "[]")
            self.assertEqual(h_j, "[]")

        with sqlite3.connect(self.rem_tel_db) as con:
            rrows = con.execute(
                "SELECT tool, query_redacted, focus_terms_json, missing_concepts_json, hit_sources_json, primary_count "
                "FROM mcp_invocations ORDER BY id ASC"
            ).fetchall()
        self.assertGreaterEqual(len(rrows), 1)
        for _t, q_r, f_j, m_j, h_j, _p in rrows:
            self.assertEqual(q_r, "")
            self.assertEqual(f_j, "[]")
            self.assertEqual(m_j, "[]")
            self.assertEqual(h_j, "[]")

    def test_g6_llm_test_probe_isolation_and_tool_cache_lifecycle(self) -> None:
        self.llm.reset(mode="unsupported_400")
        before_console = (self.cfg_dir / "console.json").read_text(encoding="utf-8")
        res = self._api("/api/llm/test", {"probe_tools": True})
        self.assertIn("tool_support", res)
        self.assertFalse(res["tool_support"]["supported"])
        # Non-mutating: neither memory cache nor console.json changed
        self.assertFalse(self.state._tool_support_cache.is_unsupported(self.llm.base_url, "mock-agent"))
        self.assertEqual((self.cfg_dir / "console.json").read_text(encoding="utf-8"), before_console)

        # Agent run triggers memory cache recording; reset clears it; saving config clears it
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        evs = self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "限流阈值是多少？"})
        self.assertEqual(evs[-1][0], "done")
        self.assertTrue(self._api("/api/assistant/config")["tool_support_degraded"])
        self._api("/api/assistant/reset-tool-cache", {})
        self.assertFalse(self._api("/api/assistant/config")["tool_support_degraded"])

        self.state._tool_support_cache.mark_unsupported(self.llm.base_url, "mock-agent")
        self.assertTrue(self._api("/api/assistant/config")["tool_support_degraded"])
        self._api("/api/llm/config", {"model": "mock-agent"})
        self.assertFalse(self._api("/api/assistant/config")["tool_support_degraded"])

    def test_g7_cancellable_preflight_and_hung_tool_replacement_under_3s(self) -> None:
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})

        # Part A: hung /v1/vaults preflight replaced by second ask in <3s
        self.spy_gw.hang_vaults = True
        r1_out: list[tuple[str, Any]] = []
        t1_done = threading.Event()
        t0 = time.monotonic()

        def _run_req1() -> None:
            try:
                r1_out.extend(self._agent_ask_sse({"vault_ids": ["rem-allow"], "question": "预检挂起"}))
            finally:
                t1_done.set()

        th1 = threading.Thread(target=_run_req1, daemon=True)
        th1.start()
        self.assertTrue(self.spy_gw.vaults_entered.wait(timeout=3.0))

        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        r2 = self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "限流阈值"})
        self.assertEqual(r2[-1][0], "done")
        self.assertTrue(t1_done.wait(timeout=3.0))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0)
        err_ev = next((p for n, p in r1_out if n == "error"), None)
        self.assertIsNotNone(err_ev)
        self.assertEqual(err_ev["code"], "replaced")
        self.spy_gw.hang_vaults = False

        # Part B: hung /v1/context tool execution replaced in <3s
        self.spy_gw.hang_context = True
        self.spy_gw.release_hang.clear()
        self.llm.reset(mode="tool_loop", target_vault="rem-allow")
        r3_out: list[tuple[str, Any]] = []
        t3_done = threading.Event()
        t0_b = time.monotonic()

        def _run_req3() -> None:
            try:
                r3_out.extend(self._agent_ask_sse({"vault_ids": ["rem-allow"], "question": "工具挂起"}))
            finally:
                t3_done.set()

        th3 = threading.Thread(target=_run_req3, daemon=True)
        th3.start()
        self.assertTrue(self.spy_gw.context_entered.wait(timeout=3.0))

        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        r4 = self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "限流阈值"})
        self.assertEqual(r4[-1][0], "done")
        self.assertTrue(t3_done.wait(timeout=3.0))
        self.assertLess(time.monotonic() - t0_b, 3.0)
        err_ev3 = next((p for n, p in r3_out if n == "error"), None)
        self.assertIsNotNone(err_ev3)
        self.assertEqual(err_ev3["code"], "replaced")
        self.spy_gw.hang_context = False

    def test_g8_citation_read_local_remote_zero_page_truncation_and_revocation(self) -> None:
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})

        # Add errata note attached to 限流.md
        self._api("/api/memory/create", {
            "vault_id": "local-ok",
            "kind": "errata",
            "text": "生产集群已临时调整为 4000 RPS",
            "related_sources": ["史料/公开/限流.md"],
        })

        # 1. Local lines + errata_pins
        r_loc = self._api("/api/assistant/citation-read", {
            "vault_id": "local-ok",
            "source": "史料/公开/限流.md",
            "start_line": 1,
            "end_line": 10,
            "mode": "lines",
        })
        self.assertEqual(r_loc["status"], "ok")
        self.assertIn("3500 RPS", r_loc["content"])
        self.assertTrue(any("4000 RPS" in p["text"] for p in r_loc["errata_pins"]))

        # 2. Local long truncation <= 3000 chars
        r_long = self._api("/api/assistant/citation-read", {
            "vault_id": "local-ok",
            "source": "史料/公开/长文档.md",
            "start_line": 1,
            "end_line": 135,
            "mode": "lines",
        })
        self.assertTrue(r_long["truncated"])
        self.assertLessEqual(len(r_long["content"]), 3000)

        # 3. 0-based page_num preserved (not dropped as falsy)
        r_zero = self._api("/api/assistant/citation-read", {
            "vault_id": "local-ok",
            "source": "史料/公开/限流.md",
            "page_num": 0,
            "mode": "lines",
        })
        self.assertEqual(r_zero["status"], "ok")
        self.assertEqual(r_zero["page_num"], 0)
        self.assertIn("3500 RPS", r_zero["content"])

        # 4. Remote citation-read uses /v1/read (0 /mcp requests)
        self.spy_gw.clear_paths()
        r_rem = self._api("/api/assistant/citation-read", {
            "vault_id": "rem-allow",
            "source": "史料/网关文档.md",
            "start_line": 1,
            "end_line": 20,
            "mode": "lines",
        })
        self.assertEqual(r_rem["status"], "ok")
        self.assertIn("3500 RPS", r_rem["content"])
        self.assertFalse(any("/mcp" in p for p in self.spy_gw.paths))

        # 5. Disabled vault -> 403
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": False})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._api("/api/assistant/citation-read", {"vault_id": "local-ok", "source": "史料/公开/限流.md"})
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 403)

    def test_g9_concurrent_state_mutations_rename_migration_and_offline_tolerance(self) -> None:
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})

        # Create persisted conversation referencing local-ok
        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        evs = self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "改名前问答"})
        conv_id = next(p["conv_id"] for n, p in evs if n == "meta")

        # Register an unreachable remote vault to verify partial tolerance
        dead_port_url = "http://127.0.0.1:1"
        with self.state._lock:
            cd = self.state._load_console_data()
            cd["vaults"].append({"id": "rem-dead", "kind": "remote", "remote_vault_id": "dead", "gateway_url": dead_port_url})
            cd.setdefault("assistant", {}).setdefault("enabled_vaults", {})["rem-dead"] = {
                "base_url": self.llm.base_url,
                "model": "mock-agent",
            }
            self.state._save_console_data(cd)
        evs_partial = self._agent_ask_sse({"vault_ids": ["local-ok", "rem-dead"], "question": "降级容错"})
        meta_p = next(p for n, p in evs_partial if n == "meta")
        self.assertEqual(meta_p["vault_ids"], ["local-ok"])
        self.assertEqual([x["id"] for x in meta_p["excluded_vaults"]], ["rem-dead"])

        # High concurrency lock stress + rename_vault_id
        errors: list[Exception] = []

        def _mut_worker(idx: int) -> None:
            try:
                for step in range(8):
                    if idx == 0 and step == 4:
                        self.state.rename_vault_id("local-ok", "local-renamed", sync_clients=False)
                    elif idx % 3 == 0:
                        self.state.set_memory_mcp_enabled(bool((idx + step) % 2))
                    elif idx % 3 == 1:
                        self.state.set_remote_manual_description("rem-allow", f"并发描述-{idx}-{step}")
                    else:
                        self.state.set_vault_watch("local-sens", enabled=bool(step % 2))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_mut_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        # Verify console.json valid & migrated enabled_vaults + conversation history
        final_console = json.loads((self.cfg_dir / "console.json").read_text(encoding="utf-8"))
        self.assertIn("local-renamed", [v["id"] for v in final_console["vaults"]])
        ev_map = final_console["assistant"]["enabled_vaults"]
        self.assertIn("local-renamed", ev_map)
        self.assertNotIn("local-ok", ev_map)
        conv_doc = self._api(f"/api/assistant/history/get?conv_id={conv_id}")
        self.assertIn("local-renamed", conv_doc["vault_ids"])
        self.assertNotIn("local-ok", conv_doc["vault_ids"])

    def test_g10_conversation_privacy_locks_and_anti_resurrection(self) -> None:
        self._connect_remote_as("rem-local", "rem_pub", "tok_local")
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "local-sens", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-local", "enabled": True})

        # 1. Ordinary conversation persists with 0600 & NO evidence body text
        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        evs = self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "限流规范是多少"})
        conv_id = next(p["conv_id"] for n, p in evs if n == "meta")
        conv_file = self.cfg_dir / "conversations" / f"{conv_id}.json"
        self.assertTrue(conv_file.is_file())
        self.assertEqual(stat.S_IMODE(conv_file.stat().st_mode), 0o600)
        doc = json.loads(conv_file.read_text(encoding="utf-8"))
        self.assertEqual(doc["turns"][0]["status"], "done")
        for c in doc["turns"][0]["citations"]:
            self.assertNotIn("snippet", c)
            self.assertNotIn("errata_pins", c)

        hist_list = self._api("/api/assistant/history/list")
        self.assertTrue(any(c["id"] == conv_id for c in hist_list["conversations"]))

        # 2. Sensitive session writes 0 files
        before_files = set((self.cfg_dir / "conversations").glob("*.json"))
        self.llm.reset(mode="tool_loop", target_vault="local-sens")
        evs_s = self._agent_ask_sse({"vault_ids": ["local-sens"], "question": "内部代号是什么"})
        meta_s = next(p for n, p in evs_s if n == "meta")
        self.assertTrue(meta_s["incognito"])
        self.assertEqual(meta_s["conv_id"], "")
        self.assertEqual(set((self.cfg_dir / "conversations").glob("*.json")), before_files)

        # 3. Persisted ordinary conversation Turn 2 mixing in sensitive -> 403
        with self.assertRaises(urllib.error.HTTPError) as ctx_mix:
            self._agent_ask_sse({"conv_id": conv_id, "vault_ids": ["local-ok", "local-sens"], "question": "混入敏感"})
        ctx_mix.exception.close()
        self.assertEqual(ctx_mix.exception.code, 403)

        # 4. Policy A (Phase 2): non-sensitive vault stays authorized across model switch & persisted conversation continues seamlessly
        self._api("/api/llm/config", {"model": "mock-agent-v2"})
        cfg_after_switch = self._api("/api/assistant/config")
        self.assertTrue(cfg_after_switch["vaults"]["local-ok"]["authorized"])
        evs_cont = self._agent_ask_sse({"conv_id": conv_id, "vault_ids": ["local-ok"], "question": "换模型续问"})
        self.assertEqual(evs_cont[-1][0], "done")
        conv_after = self._api(f"/api/assistant/history/get?conv_id={conv_id}")
        self.assertEqual(conv_after["model_signature"]["model"], "mock-agent-v2")

        # Switch back to mock-agent for anti-resurrection test
        self._api("/api/llm/config", {"model": "mock-agent"})

        # 5. Anti-resurrection: delete while Turn 2 is actively streaming -> cancelled & never re-written!
        self.llm.reset(mode="slow_hang", target_vault="local-ok")
        stream_done = threading.Event()
        stream_events: list[tuple[str, Any]] = []

        def _run_slow_t2() -> None:
            try:
                stream_events.extend(
                    self._agent_ask_sse({"conv_id": conv_id, "vault_ids": ["local-ok"], "question": "长流测试"})
                )
            finally:
                stream_done.set()

        th_slow = threading.Thread(target=_run_slow_t2, daemon=True)
        th_slow.start()
        self.assertTrue(self.llm.slow_chunk_sent.wait(timeout=3.0))

        del_res = self._api("/api/assistant/history/delete", {"conv_id": conv_id})
        self.assertTrue(del_res["deleted"])
        self.assertTrue(stream_done.wait(timeout=4.0))
        self.assertFalse(conv_file.exists())
        with self.assertRaises(urllib.error.HTTPError) as ctx_404:
            self._api(f"/api/assistant/history/get?conv_id={conv_id}")
        ctx_404.exception.close()
        self.assertEqual(ctx_404.exception.code, 404)

    def test_citation_read_honors_nonzero_line_range(self) -> None:
        self._connect_remote_as("rem-long", "rem_pub", "tok_allow")
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-long", "enabled": True})

        long_lines = [f"LINE_{i:03d}: benchmark line payload" for i in range(1, 165)]
        for vault_dir in (self.v_local_ok, self.v_rem_pub):
            target = vault_dir / "史料" / "公开" / "超长文档.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("\n".join(long_lines) + "\n", encoding="utf-8")
            sync_vault(vault_dir)

        self.state.gateway.upsert_vault("local-ok", self.v_local_ok)
        self.spy_gw.gw.upsert_vault("rem_pub", self.v_rem_pub)

        for vid in ("local-ok", "rem-long"):
            res = self._api("/api/assistant/citation-read", {
                "vault_id": vid,
                "source": "史料/公开/超长文档.md",
                "start_line": 135,
                "end_line": 145,
                "mode": "lines",
            })
            self.assertEqual(res["status"], "ok")
            self.assertIn("LINE_128", res["content"])
            self.assertIn("LINE_138", res["content"])
            self.assertNotIn("LINE_001", res["content"])

    def test_phase2_dedicated_llm_auth_decoupling_and_history_ops(self) -> None:
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._connect_remote_as("rem-undec", "rem_pub", "tok_legacy")
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "local-sens", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})
        self._api("/api/assistant/remote-confirm", {"vault_id": "rem-undec", "confirmed": True, "also_enable": True})

        # 1. Dedicated assistant.llm (custom) with separate assistant_api_key; saving /api/llm/config must NOT wipe assistant_api_key
        cfg_custom = self._api("/api/assistant/llm", {
            "mode": "custom",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "qa-dedicated-model",
            "api_key": "qa-secret-token",
        })
        self.assertEqual(cfg_custom["llm_mode"], "custom")
        self.assertEqual(cfg_custom["model"], "qa-dedicated-model")
        self.assertTrue(cfg_custom["has_dedicated_api_key"])
        # Non-sensitive local & remote allow stay authorized; undeclared requires reconfirm on model change
        self.assertTrue(cfg_custom["vaults"]["local-ok"]["authorized"])
        self.assertTrue(cfg_custom["vaults"]["rem-allow"]["authorized"])
        self.assertTrue(cfg_custom["vaults"]["rem-undec"]["needs_undeclared_confirm"])
        self.assertFalse(cfg_custom["vaults"]["rem-undec"]["authorized"])

        # Updating compiler LLM must preserve assistant_api_key
        self._api("/api/llm/config", {"model": "compiler-other", "api_key": "compiler-new-key"})
        cfg_still = self._api("/api/assistant/config")
        self.assertEqual(cfg_still["llm_mode"], "custom")
        self.assertEqual(cfg_still["model"], "qa-dedicated-model")
        self.assertTrue(cfg_still["has_dedicated_api_key"])

        # Switching dedicated QA model to non-loopback dynamically blocks sensitive vault
        cfg_cloud = self._api("/api/assistant/llm", {
            "mode": "custom",
            "protocol": "openai",
            "base_url": "https://api.example.com/v1",
            "model": "cloud-qa",
        })
        self.assertFalse(cfg_cloud["vaults"]["local-sens"]["authorized"])
        self.assertTrue(cfg_cloud["vaults"]["local-ok"]["authorized"])

        # Switch back to inherit (local loopback mock)
        self._api("/api/llm/config", {"model": "mock-agent", "base_url": self.llm.base_url})
        cfg_inh = self._api("/api/assistant/llm", {"mode": "inherit"})
        self.assertEqual(cfg_inh["llm_mode"], "inherit")
        self.assertEqual(cfg_inh["model"], "mock-agent")
        self.assertTrue(cfg_inh["vaults"]["local-sens"]["authorized"])

        # 2. History rename (preserves updated_at) and keyword search (?q=)
        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        evs = self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "查询限流默认阈值"})
        conv_id = next(p["conv_id"] for n, p in evs if n == "meta")
        before_doc = self._api(f"/api/assistant/history/get?conv_id={conv_id}")
        ren = self._api("/api/assistant/history/rename", {"conv_id": conv_id, "title": "限流策略专题讨论"})
        self.assertEqual(ren["conversation"]["title"], "限流策略专题讨论")
        self.assertEqual(ren["conversation"]["updated_at"], before_doc["updated_at"])

        q_hit = self._api("/api/assistant/history/list?q=%E4%B8%93%E9%A2%98")
        self.assertEqual([c["id"] for c in q_hit["conversations"]], [conv_id])
        q_miss = self._api("/api/assistant/history/list?q=nonexistent_xyz_999")
        self.assertEqual(q_miss["conversations"], [])


if __name__ == "__main__":
    unittest.main()
