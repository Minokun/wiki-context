"""Offline integration tests (G2, G3, G6, G7, G8, G9, G10) for Step B4 Console Agent Services."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import select
import socket
import sqlite3
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import closing
import http.client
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
        self.rem_tel.close()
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

        # 2. Non-loopback bind with allow_remote_admin allows /api/assistant/* routes
        with mock.patch("wiki_context.console._is_loopback_host", return_value=False):
            srv2 = create_console_server(
                self.state, host="0.0.0.0", port=0, allow_remote_admin=True, require_remote_token=False,
            )
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
            try:
                base2 = f"http://127.0.0.1:{srv2.server_address[1]}"
                boot2 = self._api("/api/bootstrap", base=base2)
                csrf2 = boot2["csrfToken"]
                cfg2 = self._api("/api/assistant/config", base=base2, csrf=csrf2)
                self.assertIn("vaults", cfg2)
                hist2 = self._api("/api/assistant/history/list", base=base2, csrf=csrf2)
                self.assertIn("conversations", hist2)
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
        with closing(sqlite3.connect(self.cfg_dir / "telemetry.sqlite")) as con:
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

        with closing(sqlite3.connect(self.rem_tel_db)) as con:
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
        if os.name != "nt":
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

    def test_w2a_export_report_16mib_413_and_60char_filename(self) -> None:
        from wiki_context.console import MAX_EXPORT_REPORT_BYTES

        self.assertEqual(MAX_EXPORT_REPORT_BYTES, 16 * 1024 * 1024)

        # 1. > 4 MiB and <= 16 MiB succeeds on /api/assistant/export-report & truncates safe_name to 60 chars
        long_title = "A" * 75
        big_md = "# 报告\n" + ("x" * (5 * 1024 * 1024))
        req = urllib.request.Request(
            f"{self.base}/api/assistant/export-report",
            data=json.dumps({
                "title": long_title,
                "question": "Q",
                "markdown": big_md,
                "format": "md",
            }).encode("utf-8"),
            headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            cd = resp.headers.get("Content-Disposition") or ""
            self.assertIn("filename*=UTF-8''", cd)
            self.assertIn(f"{'A' * 60}.md", cd)
            self.assertNotIn(f"{'A' * 61}.md", cd)
            body_bytes = resp.read()
            self.assertGreater(len(body_bytes), 5 * 1024 * 1024)

        # 2. > 16 MiB JSON body on /api/assistant/export-report returns HTTP 413
        over_16m_payload = json.dumps({
            "title": "超大报告",
            "markdown": "y" * (MAX_EXPORT_REPORT_BYTES + 1024),
            "format": "md",
        }).encode("utf-8")
        conn_413 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn_413.putrequest("POST", "/api/assistant/export-report")
            conn_413.putheader("X-WCTX-CSRF", self.csrf)
            conn_413.putheader("Content-Type", "application/json")
            conn_413.putheader("Content-Length", str(len(over_16m_payload)))
            conn_413.endheaders()
            try:
                conn_413.send(over_16m_payload)
            except (BrokenPipeError, ConnectionResetError):
                pass
            resp_413 = conn_413.getresponse()
            resp_413.read()
            self.assertEqual(resp_413.status, 413)
        finally:
            conn_413.close()

        # 3. Post-build bytes > 16 MiB also returns HTTP 413
        with mock.patch("wiki_context.console.build_markdown_report", return_value="z" * (MAX_EXPORT_REPORT_BYTES + 10)):
            req_post = urllib.request.Request(
                f"{self.base}/api/assistant/export-report",
                data=json.dumps({"title": "构建超限", "markdown": "ok", "format": "md"}).encode("utf-8"),
                headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_post_413:
                urllib.request.urlopen(req_post, timeout=10)
            ctx_post_413.exception.close()
            self.assertEqual(ctx_post_413.exception.code, 413)

        # 4. Other POST routes keep 4 MiB limit
        other_over_4m = json.dumps({"conv_id": "conv_a", "title": "t" * (4 * 1024 * 1024 + 512)}).encode("utf-8")
        conn_400 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn_400.putrequest("POST", "/api/assistant/history/rename")
            conn_400.putheader("X-WCTX-CSRF", self.csrf)
            conn_400.putheader("Content-Type", "application/json")
            conn_400.putheader("Content-Length", str(len(other_over_4m)))
            conn_400.endheaders()
            try:
                conn_400.send(other_over_4m)
            except (BrokenPipeError, ConnectionResetError):
                pass
            resp_400 = conn_400.getresponse()
            resp_400.read()
            self.assertEqual(resp_400.status, 400)
        finally:
            conn_400.close()

    def test_w2a_skip_remote_probe_fast_paths_and_cached_supports_search(self) -> None:
        # 1. Connect, update, and test persist cached_supports_search
        conn = self._api("/api/remotes/connect", {
            "gateway_url": self.spy_gw.base_url,
            "token": "tok_allow",
            "remote_vault_ids": ["rem_pub"],
            "sync_clients": False,
        })
        rem_vid = conn["connected_vaults"][0]["id"]
        self._api("/api/remotes/update", {"vault_id": rem_vid, "sync_clients": False})
        self._api("/api/remotes/test", {"vault_id": rem_vid})
        cdata = json.loads((self.cfg_dir / "console.json").read_text(encoding="utf-8"))
        rem_rec = next(v for v in cdata["vaults"] if v["id"] == rem_vid)
        self.assertIn("cached_supports_search", rem_rec)
        self.assertTrue(rem_rec["cached_supports_search"])

        # Enable remote vault + insert a synthetic undeclared confirmation entry to verify skip_remote_probe skips pruning
        self._api("/api/assistant/config", {"vault_id": rem_vid, "enabled": True})
        with self.state._lock:
            cd = self.state._load_console_data()
            cd.setdefault("assistant", {}).setdefault("remote_undeclared_confirmations", {})[rem_vid] = {
                "gateway_url": self.spy_gw.base_url,
                "remote_vault_id": "rem_pub",
                "base_url": self.llm.base_url,
                "model": "mock-agent",
            }
            self.state._save_console_data(cd)
            self.state._remote_probe_cache.clear()

        # 2. Hang remote gateway /v1/vaults and verify both ?skip_remote_probe=1 paths return immediately without probing
        self.spy_gw.hang_vaults = True
        self.spy_gw.clear_paths()
        try:
            t0 = time.monotonic()
            ov = self._api("/api/overview?skip_remote_probe=1")
            cfg = self._api("/api/assistant/config?skip_remote_probe=1")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            self.assertEqual(self.spy_gw.paths, [])

            ov_rem = next(v for v in ov["vaults"] if v["id"] == rem_vid)
            self.assertFalse(ov_rem["ready"])
            self.assertTrue(ov_rem["probe_pending"])
            self.assertEqual(ov_rem["online_error"], "")

            self.assertTrue(cfg["remote_probe_skipped"])
            cfg_rem = cfg["vaults"][rem_vid]
            self.assertIsNone(cfg_rem["online"])
            self.assertTrue(cfg_rem["probe_pending"])
            self.assertEqual(cfg_rem["online_error"], "")
            self.assertFalse(cfg_rem["authorized"])
            self.assertTrue(cfg_rem["boot_eligible"])
            self.assertTrue(cfg_rem["supports_search"])

            # stale_confirm_ids must NOT be pruned during skip_remote_probe
            cd_after = json.loads((self.cfg_dir / "console.json").read_text(encoding="utf-8"))
            self.assertIn(rem_vid, cd_after["assistant"]["remote_undeclared_confirmations"])
        finally:
            self.spy_gw.hang_vaults = False

    def test_w2a_q1_q2_q3_console_routes_and_cache_invalidation(self) -> None:
        # Q1: list_vaults_detailed reads ima_stub_count / ima_stub_items from .ima_sync_state.json
        ima_dir = self.root / "ima_v"
        init_vault(ima_dir, name="IMA存根库", layout="zh")
        (ima_dir / ".ima_sync_state.json").write_text(
            json.dumps({
                "kb_id": "kb_1",
                "items": {
                    "m1": {"title": "存根文档A", "rel_path": "存根文档A.md", "is_stub": True},
                    "m2": {"title": "存根文档B", "rel_path": "存根文档B.md", "is_stub": True},
                    "m3": {"title": "完整文档C", "rel_path": "完整文档C.md"},
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        with self.state._lock:
            cd = self.state._load_console_data()
            cd["vaults"].append({
                "id": "ima-stub",
                "kind": "local",
                "source_type": "ima",
                "ima_kb_id": "kb_1",
                "storage_mode": "managed",
                "name": "IMA存根库",
                "layout": "zh",
                "path": str(ima_dir),
            })
            self.state._save_console_data(cd)

        detailed = self.state.list_vaults_detailed(skip_remote_probe=True)
        ima_entry = next(v for v in detailed if v["id"] == "ima-stub")
        self.assertEqual(ima_entry["ima_stub_count"], 2)
        self.assertEqual([x["media_id"] for x in ima_entry["ima_stub_items"]], ["m1", "m2"])

        # Q2: POST /api/vaults/import-content on managed local vault writes wiki_root only, rejects remote & ima, keeps 4 MiB limit
        ext_src = self.root / "managed_raw_src"
        ext_src.mkdir(parents=True)
        (ext_src / "intro.md").write_text("# Intro\nHello.\n", encoding="utf-8")
        onb = self._api("/api/vaults/onboard", {
            "path": str(ext_src),
            "vault_id": "managed-q2",
            "storage_mode": "managed",
            "auto_compile": False,
        })
        self.assertEqual(onb["storage_mode"], "managed")

        imp1 = self._api("/api/vaults/import-content", {
            "vault_id": "managed-q2",
            "title": "安全剪藏测试",
            "content": "<h1>剪藏标题</h1><script>alert(1)</script><p>有效正文段落。</p>",
            "content_format": "html",
            "folder": "剪藏区",
        })
        self.assertEqual(imp1["status"], "imported")
        self.assertEqual(imp1["imported_count"], 1)
        self.assertEqual(list(ext_src.rglob("*")), [ext_src / "intro.md"])

        imp_dup = self._api("/api/vaults/import-content", {
            "vault_id": "managed-q2",
            "title": "安全剪藏测试",
            "content": "<h1>剪藏标题</h1><p>有效正文段落。</p>",
            "content_format": "html",
            "folder": "剪藏区",
        })
        self.assertEqual(imp_dup["status"], "skipped_duplicate")
        self.assertEqual(imp_dup["skipped_count"], 1)

        # ima & remote must be rejected
        with self.assertRaises(urllib.error.HTTPError) as ctx_ima:
            self._api("/api/vaults/import-content", {"vault_id": "ima-stub", "content": "# test"})
        ctx_ima.exception.close()
        self.assertEqual(ctx_ima.exception.code, 400)

        self._connect_remote_as("rem-q2", "rem_pub", "tok_allow")
        with self.assertRaises(urllib.error.HTTPError) as ctx_rem:
            self._api("/api/vaults/import-content", {"vault_id": "rem-q2", "content": "# test"})
        ctx_rem.exception.close()
        self.assertEqual(ctx_rem.exception.code, 400)

        # Q3: save_llm_compiler_config persists asr_cmd & clears _unsynced_cache under _lock, and L2432 passes self.config_dir
        (self.v_local_ok / "史料" / "公开" / "meeting.mp3").write_bytes(b"ID3dummy-audio-data")
        ov_before = self._api("/api/overview?skip_remote_probe=1")
        loc_before = next(v for v in ov_before["vaults"] if v["id"] == "local-ok")
        self.assertEqual(loc_before["unsynced_count"], 0)

        saved_llm = self._api("/api/llm/config", {"asr_cmd": "whisper {input} --output_dir {output}"})
        self.assertEqual(saved_llm["asr_cmd"], "whisper {input} --output_dir {output}")
        self.assertTrue(saved_llm["asr_ready"])

        ov_after = self._api("/api/overview?skip_remote_probe=1")
        loc_after = next(v for v in ov_after["vaults"] if v["id"] == "local-ok")
        self.assertEqual(loc_after["unsynced_count"], 1)

    def test_w2a_shared_preflight_and_local_at_vault_mention(self) -> None:
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})

        # 1. Local @库名 ("本地规范库" from VaultConfig.name, with CJK chars directly around it) locks to local-ok and skips remote /v1/vaults preflight
        self.spy_gw.hang_vaults = True
        self.spy_gw.clear_paths()
        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        try:
            evs = self._agent_ask_sse({
                "vault_ids": ["local-ok", "rem-allow"],
                "question": "请帮我查@本地规范库的限流阈值是多少",
            })
            self.assertEqual(evs[-1][0], "done")
            meta_ev = next(p for n, p in evs if n == "meta")
            self.assertEqual(meta_ev["vault_ids"], ["local-ok"])
            self.assertEqual(self.spy_gw.paths, [])
        finally:
            self.spy_gw.hang_vaults = False

        # 2. Email/token like user@local-ok must NOT trigger @vault mention locking
        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        evs_email = self._agent_ask_sse({
            "vault_ids": ["local-ok", "rem-allow"],
            "question": "联系 user@local-ok 查询限流阈值",
        })
        meta_email = next(p for n, p in evs_email if n == "meta")
        self.assertEqual(meta_email["vault_ids"], ["local-ok", "rem-allow"])

        # 3. Same-name local vaults disambiguation: enabled filter -> in_req filter -> sensitive pool conflict 403
        v_dup_ok = self.root / "v_dup_ok"
        init_vault(v_dup_ok, name="同名研发库", layout="zh")
        (v_dup_ok / "史料").mkdir(parents=True, exist_ok=True)
        (v_dup_ok / "史料" / "a.md").write_text("# A\n限流 3500 RPS。\n", encoding="utf-8")
        sync_vault(v_dup_ok)
        self._api("/api/vaults/onboard", {
            "path": str(v_dup_ok),
            "vault_id": "dup-ok",
            "storage_mode": "in_place",
            "auto_compile": False,
        })

        v_dup_sens = self.root / "v_dup_sens"
        init_vault(v_dup_sens, name="同名研发库", layout="zh")
        (v_dup_sens / "史料").mkdir(parents=True, exist_ok=True)
        (v_dup_sens / "史料" / "b.md").write_text("# B\n秘密。\n", encoding="utf-8")
        sync_vault(v_dup_sens)
        self._api("/api/vaults/onboard", {
            "path": str(v_dup_sens),
            "vault_id": "dup-sens",
            "storage_mode": "in_place",
            "auto_compile": False,
        })
        c_ds = json.loads((v_dup_sens / "vault.json").read_text(encoding="utf-8"))
        c_ds["sensitive"] = True
        (v_dup_sens / "vault.json").write_text(json.dumps(c_ds), encoding="utf-8")
        with mock.patch.dict(os.environ, {"WCTX_USER": "local_owner", "WCTX_INTERNAL_MODEL": "1"}):
            self.state.gateway.upsert_vault("dup-sens", v_dup_sens)

        # 3a. None enabled -> 403
        self._api("/api/assistant/config", {"vault_id": "dup-ok", "enabled": False})
        self._api("/api/assistant/config", {"vault_id": "dup-sens", "enabled": False})
        with self.assertRaises(urllib.error.HTTPError) as ctx_unauth:
            self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "查 @同名研发库"})
        ctx_unauth.exception.close()
        self.assertEqual(ctx_unauth.exception.code, 403)

        # 3b. Only dup-ok enabled -> locks to dup-ok
        self._api("/api/assistant/config", {"vault_id": "dup-ok", "enabled": True})
        self.llm.reset(mode="tool_loop", target_vault="dup-ok")
        evs_dup1 = self._agent_ask_sse({"vault_ids": ["local-ok", "dup-ok"], "question": "查 @同名研发库"})
        self.assertEqual(next(p for n, p in evs_dup1 if n == "meta")["vault_ids"], ["dup-ok"])

        # 3c. Both dup-ok and dup-sens enabled; if only dup-ok is in req_vids -> in_req disambiguates to dup-ok
        self._api("/api/assistant/config", {"vault_id": "dup-sens", "enabled": True})
        self.llm.reset(mode="tool_loop", target_vault="dup-ok")
        evs_dup2 = self._agent_ask_sse({"vault_ids": ["local-ok", "dup-ok"], "question": "查 @同名研发库"})
        self.assertEqual(next(p for n, p in evs_dup2 if n == "meta")["vault_ids"], ["dup-ok"])

        # 3d. Remote vault sharing the same name "同名研发库" alongside enabled dup-sens -> sensitive pool conflict 403 with @vault_id hints
        with self.state._lock:
            cd = self.state._load_console_data()
            for v in cd["vaults"]:
                if v["id"] == "rem-allow":
                    v["name"] = "同名研发库"
            self.state._save_console_data(cd)
        with self.assertRaises(urllib.error.HTTPError) as ctx_conflict:
            self._agent_ask_sse({"vault_ids": ["local-ok"], "question": "查 @同名研发库"})
        err_body = json.loads(ctx_conflict.exception.read().decode("utf-8"))
        ctx_conflict.exception.close()
        self.assertEqual(ctx_conflict.exception.code, 403)
        self.assertIn("@dup-sens", err_body["error"])
        self.assertIn("@rem-allow", err_body["error"])

    def test_q4_research_plan_isolation_slot_release_and_skip_stage1_passthrough(self) -> None:
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        # 1. Sensitive isolation: cloud LLM + local-sens or local-sens + rem-allow must be rejected with 403
        with self.assertRaises(urllib.error.HTTPError) as ctx_mix:
            self._api("/api/assistant/research-plan", {
                "vault_ids": ["local-sens", "rem-allow"],
                "question": "敏感混合规划测试",
            })
        ctx_mix.exception.close()
        self.assertEqual(ctx_mix.exception.code, 403)
        self.assertIsNone(self.state._assistant_sessions._active)

        # 2. Valid research-plan returns sanitized plan, does NOT persist conversation history, and releases slot
        before_convs = len(self.state.conversations.list_conversations())
        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        self.llm.answer_text = json.dumps(
            {
                "title": "限流架构深研",
                "outline": ["一、核心参数", "二、实施建议"],
                "sub_questions": [{"query": "系统默认限流阈值", "focus_terms": ["限流", "RPS"]}],
            },
            ensure_ascii=False,
        )
        plan_res = self._api("/api/assistant/research-plan", {
            "vault_ids": ["local-ok"],
            "question": "系统默认限流是多少？",
        })
        self.assertEqual(plan_res["title"], "限流架构深研")
        self.assertEqual(plan_res["outline"], ["一、核心参数", "二、实施建议"])
        self.assertEqual(plan_res["sub_questions"], [{"query": "系统默认限流阈值", "focus_terms": ["限流", "RPS"]}])
        self.assertEqual(len(self.state.conversations.list_conversations()), before_convs)
        self.assertIsNone(self.state._assistant_sessions._active)

        # 3. Passing research_plan into /api/assistant/agent-ask (mode=deep_research) skips Stage 1 LLM call
        self.llm.reset(mode="tool_loop", target_vault="local-ok")
        self.llm.answer_text = "深研结论：默认限流 3500 RPS [1][99]。"
        evs = self._agent_ask_sse({
            "vault_ids": ["local-ok"],
            "question": "系统默认限流是多少？",
            "mode": "deep_research",
            "research_plan": {
                "title": "自定义深研大纲",
                "outline": ["一、自定义章节"],
                "sub_questions": [{"query": "限流阈值", "focus_terms": ["3500"]}],
            },
        })
        # Only 1 LLM call (Stage 3 synthesis) — Stage 1 planning was skipped!
        self.assertEqual(len(self.llm.requests), 1)
        deltas = "".join(p.get("text", "") for n, p in evs if n == "delta")
        self.assertEqual(deltas, "深研结论：默认限流 3500 RPS [1]。")
        done = next(p for n, p in evs if n == "done")
        self.assertEqual(done["research_plan"]["title"], "自定义深研大纲")
        self.assertEqual(done["chars"], len(deltas))

    def test_auto_enable_on_vault_connect_respects_sensitivity_and_egress(self) -> None:
        # 1. Newly onboarded non-sensitive local vault is auto-enabled and authorized when LLM is ready
        new_local_src = self.root / "new_local_src"
        new_local_src.mkdir(parents=True)
        (new_local_src / "guide.md").write_text("# 新手指南\n默认配置说明。\n", encoding="utf-8")
        ob_ok = self.state.onboard_and_register(path=str(new_local_src), vault_id="auto-local-ok", name="自动开启库", layout="zh", auto_compile=False)
        self.assertEqual(ob_ok["vault_id"], "auto-local-ok")

        # 2. Sensitive existing local vault onboarded while assistant LLM is cloud must NOT be auto-enabled
        self._api("/api/assistant/llm", {
            "mode": "custom",
            "base_url": "https://api.example.com/v1",
            "model": "cloud-qa",
            "api_key": "sk-cloud-auto-test",
        })
        new_sens_ws = self.root / "new_sens_ws"
        init_vault(new_sens_ws, name="敏感新库", layout="zh")
        vcfg = json.loads((new_sens_ws / "vault.json").read_text(encoding="utf-8"))
        vcfg["sensitive"] = True
        (new_sens_ws / "vault.json").write_text(json.dumps(vcfg), encoding="utf-8")
        with mock.patch.dict(os.environ, {"WCTX_USER": "local_owner", "WCTX_INTERNAL_MODEL": "1"}):
            self.state.onboard_and_register(path=str(new_sens_ws), vault_id="auto-local-sens", name="敏感新库", layout="zh", auto_compile=False, storage_mode="in_place")

        # 3. Remote gateway connection auto-enables allow, leaves forbid & undeclared disabled
        self.state.connect_remote_gateway(
            gateway_url=self.spy_gw.base_url,
            token="tok_allow",
            selected_remote_ids=["rem_pub"],
        )
        # Connect forbid and undeclared on the same gateway with distinct local IDs via connect_remote_gateway
        # First verify rem_pub with tok_allow is enabled, then test forbid & undeclared with isolated gateway tokens
        cfg_cloud = self._api("/api/assistant/config")
        self.assertTrue(cfg_cloud["vaults"]["auto-local-ok"]["enabled"])
        self.assertTrue(cfg_cloud["vaults"]["auto-local-ok"]["authorized"])
        self.assertFalse(cfg_cloud["vaults"]["auto-local-sens"]["enabled"])
        self.assertFalse(cfg_cloud["vaults"]["auto-local-sens"]["authorized"])
        self.assertTrue(cfg_cloud["vaults"]["rem_pub"]["enabled"])
        self.assertTrue(cfg_cloud["vaults"]["rem_pub"]["authorized"])

        # Test forbid & undeclared remote vaults do NOT auto-enable, while only_local auto-enables only under local LLM
        state2 = ConsoleState(config_dir=self.root / "cfg_auto_remote", client_home=self.fake_home, enable_watcher=False)
        try:
            state2.save_llm_compiler_config({"provider": "local", "base_url": self.llm.base_url, "model": "mock-agent", "api_key": "sk-local"})
            state2.connect_remote_gateway(gateway_url=self.spy_gw.base_url, token="tok_forbid", selected_remote_ids=["rem_pub"])
            cfg2_forbid = state2.get_assistant_config()
            self.assertFalse(cfg2_forbid["vaults"]["rem_pub"]["enabled"])
        finally:
            state2.close()

        state3 = ConsoleState(config_dir=self.root / "cfg_auto_undec", client_home=self.fake_home, enable_watcher=False)
        try:
            state3.save_llm_compiler_config({"provider": "local", "base_url": self.llm.base_url, "model": "mock-agent", "api_key": "sk-local"})
            state3.connect_remote_gateway(gateway_url=self.spy_gw.base_url, token="tok_legacy", selected_remote_ids=["rem_pub"])
            cfg3_undec = state3.get_assistant_config()
            self.assertFalse(cfg3_undec["vaults"]["rem_pub"]["enabled"])
        finally:
            state3.close()

        state4 = ConsoleState(config_dir=self.root / "cfg_auto_local_only", client_home=self.fake_home, enable_watcher=False)
        try:
            state4.save_llm_compiler_config({"provider": "local", "base_url": self.llm.base_url, "model": "mock-agent", "api_key": "sk-local"})
            state4.connect_remote_gateway(gateway_url=self.spy_gw.base_url, token="tok_local", selected_remote_ids=["rem_pub"])
            cfg4_local = state4.get_assistant_config()
            self.assertTrue(cfg4_local["vaults"]["rem_pub"]["enabled"])
            self.assertTrue(cfg4_local["vaults"]["rem_pub"]["authorized"])
        finally:
            state4.close()

    def test_w2_vlm_runtime_persistence_isolation_and_sensitive_dual_guard(self) -> None:
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._api("/api/assistant/config", {"vault_id": "local-sens", "enabled": True})

        # Seed a visual PNG inside local-sens for /api/assistant/visual-asset check
        png_hdr = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0) + b"\x00\x00\x00\x00"
        (self.v_local_sens / "史料" / "diagram.png").write_bytes(png_hdr)
        sync_vault(self.v_local_sens)
        with mock.patch.dict(os.environ, {"WCTX_USER": "local_owner", "WCTX_INTERNAL_MODEL": "1"}):
            self.state.gateway.upsert_vault("local-sens", self.v_local_sens)

        # 1. Compiler has supports_vision=True (no independent vlm_model).
        # Switching Q&A to custom mode MUST NOT inherit compiler_rt["supports_vision"].
        self._api("/api/llm/config", {
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "compiler-vlm",
            "supports_vision": True,
            "vlm_model": "",
        })
        cfg_custom = self._api("/api/assistant/llm", {
            "mode": "custom",
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "qa-text-only",
        })
        self.assertEqual(cfg_custom["llm_mode"], "custom")
        self.assertFalse(cfg_custom["supports_vision"])
        self.assertEqual(cfg_custom["vlm_mode"], "inherit_compiler")
        self.assertFalse(cfg_custom["vlm_ready"])
        self.assertFalse(cfg_custom["visual_ready_for_session"])

        # 2. When compiler DOES have an independent vlm_model, custom Q&A with vlm_mode='inherit_compiler'
        # inherits the independent HttpVLMProvider while still keeping supports_vision=False!
        self._api("/api/llm/config", {
            "supports_vision": False,
            "vlm_protocol": "openai",
            "vlm_base_url": self.llm.base_url,
            "vlm_model": "compiler-indep-vlm",
            "vlm_api_key": "comp-vlm-key",
        })
        cfg_inh_vlm = self._api("/api/assistant/config")
        self.assertFalse(cfg_inh_vlm["supports_vision"])
        self.assertEqual(cfg_inh_vlm["vlm_mode"], "inherit_compiler")
        self.assertTrue(cfg_inh_vlm["vlm_ready"])
        self.assertTrue(cfg_inh_vlm["visual_ready_for_session"])

        # 3. Configure Q&A custom external VLM -> stores assistant_vlm_api_key in llm_secret.json,
        # sets visual_ready_for_session=False when sensitive vault is active (without blocking text Q&A
        # or /api/assistant/visual-asset!).
        cfg_ext_vlm = self._api("/api/assistant/llm", {
            "mode": "custom",
            "provider": "local",
            "protocol": "openai",
            "base_url": self.llm.base_url,
            "model": "qa-text-only",
            "vlm_mode": "custom",
            "vlm_protocol": "anthropic",
            "vlm_base_url": "https://api.anthropic.com/v1",
            "vlm_model": "claude-3-7-sonnet",
            "vlm_api_key": "sk-ant-vlm-secret-999",
        })
        self.assertEqual(cfg_ext_vlm["vlm_mode"], "custom")
        self.assertFalse(cfg_ext_vlm["supports_vision"])
        self.assertTrue(cfg_ext_vlm["vlm_ready"])
        self.assertTrue(cfg_ext_vlm["has_vlm_api_key"])
        # Sensitive vault remains authorized for text Q&A, while visual_ready_for_session is False!
        self.assertTrue(cfg_ext_vlm["vaults"]["local-sens"]["authorized"])
        self.assertFalse(cfg_ext_vlm["visual_ready_for_session"])

        sec_doc = json.loads((self.cfg_dir / "llm_secret.json").read_text(encoding="utf-8"))
        self.assertEqual(sec_doc["assistant_vlm_api_key"], "sk-ant-vlm-secret-999")
        self.assertEqual(sec_doc["vlm_api_key"], "comp-vlm-key")

        # /api/assistant/visual-asset uses cur_base (loopback), so local thumbnail preview still works!
        req_vis = urllib.request.Request(
            f"{self.base}/api/assistant/visual-asset?vault_id=local-sens&source=%E5%8F%B2%E6%96%99/diagram.png&asset=diagram.png",
            headers={"X-WCTX-CSRF": self.csrf},
        )
        with urllib.request.urlopen(req_vis, timeout=5) as resp_vis:
            self.assertEqual(resp_vis.status, 200)
            self.assertEqual(resp_vis.read(), png_hdr)

        # Text Q&A on local-sens still works cleanly even with external custom VLM configured!
        self.llm.reset(mode="tool_loop", target_vault="local-sens")
        self.llm.query_text = "绝密"
        self.llm.answer_text = "根据[1]，代号为 OMEGA-77。"
        evs_sens = self._agent_ask_sse({"vault_ids": ["local-sens"], "question": "绝密方案代号是什么"})
        self.assertEqual(evs_sens[-1][0], "done")
        meta_sens = next(p for n, p in evs_sens if n == "meta")
        eph_ws_id = meta_sens["ephemeral_ws_id"]
        self.assertTrue(eph_ws_id)
        # Ephemeral workspace stays alive after single-turn SSE done!
        ws_eph = self._api(f"/api/assistant/workspace?ephemeral_ws_id={eph_ws_id}")
        self.assertTrue(ws_eph["ephemeral"])
        eph_dir = self.state.workspaces.get_workspace_dir(eph_ws_id)
        self.assertTrue(eph_dir.is_dir())
        # Destroy explicitly via close-ephemeral
        closed = self._api("/api/assistant/workspace/close-ephemeral", {"ephemeral_ws_id": eph_ws_id})
        self.assertTrue(closed["closed"])
        self.assertFalse(eph_dir.exists())

        # Switching Q&A VLM to disabled clears visual readiness
        cfg_dis = self._api("/api/assistant/llm", {"vlm_mode": "disabled"})
        self.assertEqual(cfg_dis["vlm_mode"], "disabled")
        self.assertFalse(cfg_dis["supports_vision"])
        self.assertFalse(cfg_dis["vlm_ready"])
        self.assertFalse(cfg_dis["visual_ready_for_session"])

    def test_w2_workspace_studio_office_preview_export_and_save_wiki(self) -> None:
        self._api("/api/assistant/config", {"vault_id": "local-ok", "enabled": True})
        self._connect_remote_as("rem-allow", "rem_pub", "tok_allow")
        self._api("/api/assistant/config", {"vault_id": "rem-allow", "enabled": True})

        # Add an Office .xlsx file into local-ok sources_root and snapshot its SHA-256
        from wiki_context.ooxml_builder import build_xlsx
        xlsx_bytes = build_xlsx(sheets=[{
            "name": "Metrics",
            "headers": ["Service", "RPS", "Limit"],
            "rows": [["gateway", 3500, "=B2*2"]],
        }])
        xlsx_src = self.v_local_ok / "史料" / "公开" / "metrics.xlsx"
        xlsx_src.write_bytes(xlsx_bytes)
        sync_vault(self.v_local_ok)
        self.state.gateway.upsert_vault("local-ok", self.v_local_ok)
        src_sha_before = hashlib.sha256(xlsx_src.read_bytes()).hexdigest()

        # Scripted multi-step mock OpenAI SSE server driving:
        # Turn 1: kb_context + doc_draft + office_build (xlsx) -> final answer [1]
        # Turn 2: doc_patch + office_patch + office_inspect -> final answer [1]
        turn_calls: list[list[dict[str, Any]]] = []
        created_aid: dict[str, str] = {}

        class _ScriptedStudioLLM:
            def __init__(self) -> None:
                self.phase = "turn1"
                self.step = 0
                parent = self

                class H(BaseHTTPRequestHandler):
                    protocol_version = "HTTP/1.1"

                    def log_message(self, format: str, *args) -> None:  # noqa: A002
                        return

                    def do_POST(self) -> None:  # noqa: N802
                        n = int(self.headers.get("Content-Length") or "0")
                        body = json.loads((self.rfile.read(n) if n > 0 else b"{}").decode("utf-8"))
                        msgs = body.get("messages") or []
                        turn_calls.append(body)
                        tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]

                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.end_headers()

                        def emit(delta: dict[str, Any], fin: str | None = None) -> None:
                            c = {"choices": [{"index": 0, "delta": delta, "finish_reason": fin}]}
                            self.wfile.write(f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode("utf-8"))
                            self.wfile.flush()

                        if parent.phase == "turn1":
                            if not tool_msgs:
                                tcs = [
                                    {
                                        "index": 0,
                                        "id": "call_ctx",
                                        "type": "function",
                                        "function": {"name": "kb_context", "arguments": json.dumps({"vault": "local-ok", "question": "限流"})},
                                    },
                                    {
                                        "index": 1,
                                        "id": "call_draft",
                                        "type": "function",
                                        "function": {
                                            "name": "doc_draft",
                                            "arguments": json.dumps({
                                                "title": "限流方案",
                                                "blocks": [
                                                    {"block_id": "b1", "type": "heading", "level": 1, "text": "限流方案"},
                                                    {"block_id": "b2", "type": "paragraph", "text": "初始阈值 3500 RPS [1]。"},
                                                ],
                                                "content": "# 限流方案\n\n初始阈值 3500 RPS [1]。",
                                            }, ensure_ascii=False),
                                        },
                                    },
                                    {
                                        "index": 2,
                                        "id": "call_ob",
                                        "type": "function",
                                        "function": {
                                            "name": "office_build",
                                            "arguments": json.dumps({
                                                "format": "xlsx",
                                                "title": "限流配置表",
                                                "sheets": [{"name": "Config", "headers": ["Item", "Value"], "rows": [["RPS", 3500], ["Double", "=B2*2"]]}],
                                            }, ensure_ascii=False),
                                        },
                                    },
                                ]
                                emit({"tool_calls": tcs})
                                emit({}, fin="tool_calls")
                                self.wfile.write(b"data: [DONE]\n\n")
                                self.wfile.flush()
                                return
                            emit({"content": "已完成草稿与表格构建 [1]。"}, fin="stop")
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                            return

                        # turn2
                        if not tool_msgs:
                            aid = created_aid["aid"]
                            tcs = [
                                {
                                    "index": 0,
                                    "id": "call_dp",
                                    "type": "function",
                                    "function": {
                                        "name": "doc_patch",
                                        "arguments": json.dumps({"block_id": "b2", "op": "replace", "content": "调整后阈值 4000 RPS [1]。"}, ensure_ascii=False),
                                    },
                                },
                                {
                                    "index": 1,
                                    "id": "call_op",
                                    "type": "function",
                                    "function": {
                                        "name": "office_patch",
                                        "arguments": json.dumps({
                                            "artifact_id": aid,
                                            "operations": [{"sheet": "Config", "cell": "B2", "value": 4000}],
                                        }, ensure_ascii=False),
                                    },
                                },
                                {
                                    "index": 2,
                                    "id": "call_oi",
                                    "type": "function",
                                    "function": {
                                        "name": "office_inspect",
                                        "arguments": json.dumps({"vault": "local-ok", "source": "史料/公开/metrics.xlsx"}),
                                    },
                                },
                            ]
                            emit({"tool_calls": tcs})
                            emit({}, fin="tool_calls")
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                            return
                        emit({"content": "已按 [1] 暂存修改并更新表格。"}, fin="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()

                self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
                self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"
                threading.Thread(target=self.srv.serve_forever, daemon=True).start()

            def close(self) -> None:
                self.srv.shutdown()
                self.srv.server_close()

        studio_llm = _ScriptedStudioLLM()
        self.addCleanup(studio_llm.close)
        self._api("/api/assistant/llm", {
            "mode": "custom",
            "provider": "local",
            "protocol": "openai",
            "base_url": studio_llm.base_url,
            "model": "studio-mock",
        })

        # Turn 1
        evs1 = self._agent_ask_sse({
            "vault_ids": ["local-ok"],
            "question": "请起草限流方案并生成 xlsx 配置表",
            "workbench_active": True,
        })
        meta1 = next(p for n, p in evs1 if n == "meta")
        done1 = next(p for n, p in evs1 if n == "done")
        arts1 = [p for n, p in evs1 if n == "artifact"]
        conv_id = meta1["conv_id"]
        self.assertEqual(meta1["workspace_id"], conv_id)
        self.assertEqual(done1["workspace_id"], conv_id)
        self.assertGreaterEqual(done1["workspace_rev"], 1)
        self.assertIn("visual_candidates", done1)
        ob_art = next(a for a in arts1 if a.get("kind") == "office_build")
        created_aid["aid"] = ob_art["artifact_id"]

        # GET /api/assistant/workspace
        ws1 = self._api(f"/api/assistant/workspace?conv_id={conv_id}")
        self.assertEqual(ws1["status"], "ok")
        self.assertEqual(ws1["ws_id"], conv_id)
        self.assertFalse(ws1["ephemeral"])
        self.assertEqual(ws1["title"], "限流方案")
        self.assertEqual(len(ws1["blocks"]), 2)
        self.assertEqual(len(ws1["artifacts"]), 1)
        self.assertGreaterEqual(len(ws1["snapshots"]), 2)

        # Verify EvidencePool persisted across turns: Turn 2 hydrates [1] and emits diff_hunk
        studio_llm.phase = "turn2"
        evs2 = self._agent_ask_sse({
            "conv_id": conv_id,
            "vault_ids": ["local-ok"],
            "question": "请将阈值改为 4000 RPS",
            "workbench_active": True,
        })
        hunks_sse = [p for n, p in evs2 if n == "diff_hunk"]
        self.assertEqual(len(hunks_sse), 1)
        self.assertEqual(hunks_sse[0]["op"], "replace")
        self.assertEqual(hunks_sse[0]["block_id"], "b2")
        deltas2 = "".join(p.get("text", "") for n, p in evs2 if n == "delta")
        self.assertIn("[1]", deltas2)

        # Workspace now has 1 pending hunk
        ws2 = self._api(f"/api/assistant/workspace?conv_id={conv_id}")
        self.assertEqual(len(ws2["pending_hunks"]), 1)
        hunk_id = ws2["pending_hunks"][0]["hunk_id"]
        rev_cur = ws2["rev"]

        # CAS 409 conflict check on save & diff-action
        with self.assertRaises(urllib.error.HTTPError) as ctx_409:
            self._api("/api/assistant/workspace/save", {
                "conv_id": conv_id,
                "base_rev": 0,
                "title": "stale",
                "blocks": [],
            })
        err_409 = json.loads(ctx_409.exception.read().decode("utf-8"))
        ctx_409.exception.close()
        self.assertEqual(ctx_409.exception.code, 409)
        self.assertEqual(err_409["latest_rev"], rev_cur)

        # Accept hunk
        ws3 = self._api("/api/assistant/workspace/diff-action", {
            "conv_id": conv_id,
            "hunk_id": hunk_id,
            "action": "accept",
            "base_rev": rev_cur,
        })
        self.assertEqual(ws3["pending_hunks"], [])
        self.assertIn("4000 RPS", ws3["blocks"][1]["text"])

        # Save manual edit + Rollback to rev 1
        ws4 = self._api("/api/assistant/workspace/save", {
            "conv_id": conv_id,
            "base_rev": ws3["rev"],
            "title": "手动编辑标题",
            "content": "# 手动编辑标题\n\n手动段落。",
        })
        self.assertEqual(ws4["title"], "手动编辑标题")
        ws5 = self._api("/api/assistant/workspace/rollback", {
            "conv_id": conv_id,
            "target_rev": 1,
            "base_rev": ws4["rev"],
        })
        self.assertEqual(ws5["title"], "限流方案")
        self.assertIn("3500 RPS", ws5["blocks"][1]["text"])

        # POST /api/assistant/workspace/import-turn
        ws6 = self._api("/api/assistant/workspace/import-turn", {
            "conv_id": conv_id,
            "title": "导入研究报告",
            "answer": "# 导入标题\n\n结论来自 [7]。",
            "citations": [{"n": 7, "vault_id": "local-ok", "vault_name": "本地规范库", "layer": "primary", "source": "史料/公开/限流.md", "snippet": "3500 RPS"}],
        })
        self.assertEqual(ws6["title"], "导入研究报告")
        hydrated_pool = self.state.workspaces.load_evidence_pool(conv_id)
        self.assertTrue(any(c.get("n") == 7 for c in hydrated_pool))

        # POST /api/assistant/office-preview & GET /api/assistant/workspace-preview (including traversal 403!)
        prev_res = self._api("/api/assistant/office-preview", {
            "conv_id": conv_id,
            "artifact_id": created_aid["aid"],
        })
        self.assertEqual(prev_res["status"], "ok")
        self.assertEqual(prev_res["kind"], "xlsx")
        self.assertEqual(prev_res["inspect"]["sheets"][0]["rows"][0][1], 4000)

        # Also test vault source office-preview
        src_prev = self._api("/api/assistant/office-preview", {
            "vault_id": "local-ok",
            "source": "史料/公开/metrics.xlsx",
        })
        self.assertEqual(src_prev["status"], "ok")
        self.assertEqual(src_prev["kind"], "xlsx")

        # Seed fake PNG preview & test workspace-preview + path traversal block
        pdir = self.state.workspaces.get_preview_dir(conv_id, created_aid["aid"], prev_res["rev"])
        (pdir / "page-1.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        req_ok_png = urllib.request.Request(
            f"{self.base}/api/assistant/workspace-preview?ws_id={conv_id}&aid={created_aid['aid']}&rev={prev_res['rev']}&file=page-1.png",
            headers={"X-WCTX-CSRF": self.csrf},
        )
        with urllib.request.urlopen(req_ok_png, timeout=5) as r_png:
            self.assertEqual(r_png.status, 200)
            self.assertEqual(r_png.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(r_png.read(), b"\x89PNG\r\n\x1a\nfake")

        with self.assertRaises(urllib.error.HTTPError) as ctx_trav:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{self.base}/api/assistant/workspace-preview?ws_id={conv_id}&aid={created_aid['aid']}&rev={prev_res['rev']}&file=../../secret.png",
                    headers={"X-WCTX-CSRF": self.csrf},
                ),
                timeout=5,
            )
        ctx_trav.exception.close()
        self.assertEqual(ctx_trav.exception.code, 403)

        # POST /api/assistant/export-artifact for md, docx, xlsx, pptx + >4MiB (<=16MiB) + >16MiB 413
        for fmt_case in ("md", "docx", "xlsx", "pptx"):
            req_exp = urllib.request.Request(
                f"{self.base}/api/assistant/export-artifact",
                data=json.dumps({
                    "format": fmt_case,
                    "title": f"导出测试-{fmt_case}",
                    "markdown": "# 标题\n\n| A | B |\n|---|---|\n| 1 | 2 |\n",
                }, ensure_ascii=False).encode("utf-8"),
                headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_exp, timeout=10) as r_exp:
                self.assertEqual(r_exp.status, 200)
                self.assertEqual(r_exp.headers.get("X-Content-Type-Options"), "nosniff")
                exp_bytes = r_exp.read()
                if fmt_case != "md":
                    with zipfile.ZipFile(io.BytesIO(exp_bytes), "r") as zf:
                        self.assertIsNone(zf.testzip())

        # > 4 MiB export-artifact succeeds
        req_big = urllib.request.Request(
            f"{self.base}/api/assistant/export-artifact",
            data=json.dumps({"format": "md", "title": "大文件", "markdown": "x" * (5 * 1024 * 1024)}).encode("utf-8"),
            headers={"X-WCTX-CSRF": self.csrf, "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_big, timeout=10) as r_big:
            self.assertEqual(r_big.status, 200)
            self.assertGreater(len(r_big.read()), 5 * 1024 * 1024)

        # POST /api/assistant/workspace/save-wiki: writes to wiki_root, blocks remote & traversal, leaves sources_root untouched
        save_res = self._api("/api/assistant/workspace/save-wiki", {
            "conv_id": conv_id,
            "vault_id": "local-ok",
            "relative_path": "沉淀/限流总结.md",
        })
        self.assertTrue(save_res["ok"])
        saved_wiki_file = self.v_local_ok / save_res["path"]
        self.assertTrue(saved_wiki_file.is_file())
        self.assertEqual(hashlib.sha256(xlsx_src.read_bytes()).hexdigest(), src_sha_before)

        with self.assertRaises(urllib.error.HTTPError) as ctx_rem_save:
            self._api("/api/assistant/workspace/save-wiki", {
                "conv_id": conv_id,
                "vault_id": "rem-allow",
                "relative_path": "bad.md",
            })
        ctx_rem_save.exception.close()
        self.assertEqual(ctx_rem_save.exception.code, 403)

        with self.assertRaises(urllib.error.HTTPError) as ctx_trav_save:
            self._api("/api/assistant/workspace/save-wiki", {
                "conv_id": conv_id,
                "vault_id": "local-ok",
                "relative_path": "../史料/evil.md",
            })
        ctx_trav_save.exception.close()
        self.assertEqual(ctx_trav_save.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
