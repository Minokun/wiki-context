"""P1 tests for remote `/v1/*` federation, A2 sanitization, egress hardening, and stale-process regex."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wiki_context.assistant import AssistantCancelled, CancelToken  # noqa: E402
from wiki_context.assistant_tools import validate_sensitive_pool_selection  # noqa: E402
from wiki_context.context import Principal  # noqa: E402
from wiki_context.gateway import (  # noqa: E402
    MultiVaultGateway,
    TokenRegistry,
    create_http_server,
    merge_llm_egress,
    resolve_effective_llm_egress,
    resolve_vault_llm_egress,
)
from wiki_context.gateway_ask import GatewayAskManager  # noqa: E402
from wiki_context.indexer import rebuild_index  # noqa: E402
from wiki_context.kb_hub import KBHubService, VaultRegistryEntry  # noqa: E402
from wiki_context.memory import MemoryStore  # noqa: E402
from wiki_context.ops import detect_stale_mcp_processes  # noqa: E402
from wiki_context.remote_client import RemoteVaultClient, sanitize_remote_context_a2  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import TelemetryStore  # noqa: E402

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _make_vault(
    root: Path,
    *,
    name: str,
    docs: dict[str, str],
    bins: dict[str, bytes] | None = None,
    sensitive: bool = False,
    llm_egress: str = "",
    domain_profile: dict | None = None,
) -> Path:
    init_vault(root, name=name)
    for rel, body in docs.items():
        p = root / "sources" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    for rel, raw in (bins or {}).items():
        p = root / "sources" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    cfg_p = root / "vault.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["name"] = name
    cfg["sensitive"] = sensitive
    if llm_egress:
        cfg["llm_egress"] = llm_egress
    if domain_profile is not None:
        cfg["domain_profile"] = domain_profile
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    sync_vault(root)
    rebuild_index(root)
    return root


def _http_json(url: str, *, token: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class TestEgressPrimitivesAndPoolMatrix(unittest.TestCase):
    def test_merge_vault_and_effective_egress_truth_table(self) -> None:
        self.assertEqual(merge_llm_egress("allow", "undeclared"), "undeclared")
        self.assertEqual(merge_llm_egress("allow", "only_local"), "only_local")
        self.assertEqual(merge_llm_egress("only_local", "forbid"), "forbid")
        self.assertEqual(merge_llm_egress("allow", "weird_value"), "undeclared")
        self.assertEqual(merge_llm_egress("allow", vault_sensitive=True), "only_local")

        self.assertEqual(resolve_vault_llm_egress("", vault_sensitive=False), "allow")
        self.assertEqual(resolve_vault_llm_egress("only_local", vault_sensitive=False), "only_local")
        self.assertEqual(resolve_vault_llm_egress("forbid", vault_sensitive=False), "forbid")
        self.assertEqual(resolve_vault_llm_egress("allow", vault_sensitive=True), "only_local")

        # Legacy empty vault_llm_egress behavior preserved
        self.assertEqual(resolve_effective_llm_egress("", vault_sensitive=False), "undeclared")
        self.assertEqual(resolve_effective_llm_egress("allow", vault_sensitive=False), "allow")
        # Vault-level restriction overrides permissive token
        self.assertEqual(resolve_effective_llm_egress("allow", vault_sensitive=False, vault_llm_egress="only_local"), "only_local")
        self.assertEqual(resolve_effective_llm_egress("allow", vault_sensitive=False, vault_llm_egress="forbid"), "forbid")
        # Normal remote vault paired with only_local token
        self.assertEqual(resolve_effective_llm_egress("only_local", vault_sensitive=False, vault_llm_egress="allow"), "only_local")

    def test_pool_mutex_matrix_distinguishes_vault_vs_token_egress(self) -> None:
        # Local non-sensitive with vault_llm_egress="only_local" + normal remote -> 403 POOL_ISOLATION
        r1 = validate_sensitive_pool_selection([
            {"id": "l1", "kind": "local", "sensitive": False, "vault_llm_egress": "only_local", "llm_egress": "only_local"},
            {"id": "r1", "kind": "remote", "sensitive": False, "vault_llm_egress": "allow", "llm_egress": "allow"},
        ])
        self.assertFalse(r1["allowed"])
        self.assertEqual(r1["code"], 403)
        self.assertTrue(r1["force_omit_query"])

        # Normal remote with only_local TOKEN (vault_llm_egress="allow") + normal local -> 200, force_omit_query=True, llm_egress="only_local"
        r2 = validate_sensitive_pool_selection([
            {"id": "l1", "kind": "local", "sensitive": False, "vault_llm_egress": "allow", "llm_egress": "only_local"},
            {"id": "r1", "kind": "remote", "sensitive": False, "vault_llm_egress": "allow", "llm_egress": "only_local"},
        ])
        self.assertTrue(r2["allowed"])
        self.assertEqual(r2["code"], 200)
        self.assertTrue(r2["force_omit_query"])
        self.assertEqual(r2["llm_egress"], "only_local")

        # Remote forbid + another remote -> 403
        r3 = validate_sensitive_pool_selection([
            {"id": "r1", "kind": "remote", "sensitive": False, "vault_llm_egress": "forbid", "llm_egress": "forbid"},
            {"id": "r2", "kind": "remote", "sensitive": False, "vault_llm_egress": "allow", "llm_egress": "allow"},
        ])
        self.assertFalse(r3["allowed"])
        self.assertEqual(r3["code"], 403)


class TestSanitizeRemoteContextA2(unittest.TestCase):
    def test_strips_memory_json_and_sections_and_section3_only(self) -> None:
        raw = {
            "context_markdown": (
                "## 一、专题综述\n"
                "概述内容。\n\n"
                "## 二、原文证据\n"
                "史料正文提到「跨项目记忆」这个词汇时必须原样保留。\n\n"
                "## 附加、运维记忆\n"
                "- 不应该出现的运维记忆\n\n"
                "## 附加B、跨项目记忆\n"
                "- 不应该出现的跨项目记忆\n\n"
                "## 三、缺口与提示\n"
                "- 💡 已被跨项目记忆 [M#] 覆盖：偏好设置\n"
                "- 💡 Covered by cross-project memory [M1]: coding style\n"
                "- ⚠️ 缺少温度阈值证据\n"
            ),
            "memory_hits": [{"id": "m1"}],
            "standalone_notes": [{"id": "m2"}],
            "federated_memory_hits": [{"id": "m3"}],
            "global_memories": [{"id": "m4"}],
            "memory_covered_concepts": ["偏好设置"],
            "memory_count": 9,
            "wiki_hits": [{"source": "wiki/a.md", "errata_pins": [{"id": "e1", "text": "fix 1"}]}],
            "primary_hits": [{"source": "sources/a.md", "errata_pins": [{"id": "e1", "text": "fix 1"}, {"id": "e2", "text": "fix 2"}]}],
        }
        clean = sanitize_remote_context_a2(raw, "rem-alpha")
        for key in ("memory_hits", "standalone_notes", "federated_memory_hits", "global_memories", "memory_covered_concepts"):
            self.assertNotIn(key, clean)
        md = clean["context_markdown"]
        self.assertIn("史料正文提到「跨项目记忆」这个词汇时必须原样保留。", md)
        self.assertNotIn("不应该出现的运维记忆", md)
        self.assertNotIn("不应该出现的跨项目记忆", md)
        self.assertNotIn("已被跨项目记忆 [M#]", md)
        self.assertNotIn("cross-project memory [M1]", md)
        self.assertIn("缺少温度阈值证据", md)
        self.assertEqual(clean["errata_pin_count"], 2)
        self.assertEqual(clean["memory_count"], 2)
        self.assertEqual(clean["wiki_hits"][0]["errata_pins"][0]["vault"], "rem-alpha")
        self.assertEqual({p["vault"] for p in clean["primary_hits"][0]["errata_pins"]}, {"rem-alpha"})


class TestLiveRemoteFederationAndGateway(unittest.TestCase):
    def test_end_to_end_gateway_v1_and_hub_federation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v_pub = _make_vault(
                root / "pub",
                name="RemotePub",
                docs={"spec.md": "# 弓网参数\n\n接触线拉出值上限为 300mm。\n"},
                bins={"diagram.png": _TINY_PNG},
                domain_profile={"domain": "远端弓网标准", "entity_hints": ["拉出值", "接触线"]},
            )
            ms = MemoryStore(v_pub)
            ms.remember("勘误：拉出值告警下调为 280mm。", kind="errata", related_sources=["sources/spec.md"])
            ms.remember("普通运维备忘：不应经 errata_only 返回。", kind="insight", related_sources=[])

            v_only_local = _make_vault(
                root / "ol",
                name="LocalOnlyNonSens",
                docs={"plan.md": "# 内部方案\n\n仅本机模型可读。\n"},
                sensitive=False,
                llm_egress="only_local",
            )
            v_forbid = _make_vault(
                root / "fb",
                name="ForbidNonSens",
                docs={"ban.md": "# 禁外发\n\n禁止调用大模型。\n"},
                sensitive=False,
                llm_egress="forbid",
            )

            tok_file = root / "tokens.json"
            tok_file.write_text(
                json.dumps({
                    "tokens": [
                        {
                            "uid": "hub_allow",
                            "token": "tok_allow",
                            "groups": ["all"],
                            "scopes": ["kb:context", "kb:ask", "kb:remote_proxy"],
                            "llm_egress_policy": "allow",
                        },
                        {
                            "uid": "hub_local",
                            "token": "tok_local",
                            "groups": ["all"],
                            "scopes": ["kb:context", "kb:ask", "kb:remote_proxy"],
                            "llm_egress_policy": "only_local",
                        },
                    ]
                }),
                encoding="utf-8",
            )
            tel_db = root / "tel.db"
            tel = TelemetryStore(db_path=tel_db)
            reg = TokenRegistry(token_file=tok_file)
            gw = MultiVaultGateway(
                {"rpub": v_pub, "ol": v_only_local, "fb": v_forbid},
                tokens=reg,
                telemetry=tel,
                instance_id="gw-p1",
            )
            gw.ask_manager = GatewayAskManager(
                gw,
                llm_runtime_provider=lambda: {"ready": True, "base_url": "https://api.example.com/v1", "model": "gpt"},
                remote_vaults_provider=lambda: {},
            )
            srv = create_http_server(gw, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"

            cfg_dir = root / "hub_cfg"
            cfg_dir.mkdir()
            (cfg_dir / "remotes.json").write_text(
                json.dumps({"version": 2, "credentials": {"rem-pub": {"token": "tok_allow"}}}),
                encoding="utf-8",
            )
            (cfg_dir / "console.json").write_text(
                json.dumps({
                    "vaults": [
                        {
                            "id": "rem-pub",
                            "name": "RemotePub",
                            "kind": "remote",
                            "gateway_url": base,
                            "remote_vault_id": "rpub",
                            "cached_vault_llm_egress": "allow",
                            "cached_supports_search": True,
                            "domain_profile": {"domain": "远端弓网标准", "entity_hints": ["拉出值"]},
                        },
                        {
                            "id": "loc-ol",
                            "name": "LocalOnlyNonSens",
                            "kind": "local",
                            "path": str(v_only_local),
                        },
                    ]
                }),
                encoding="utf-8",
            )

            hub = KBHubService(config_dir=cfg_dir, start_reaper=False)
            try:
                # /v1/vaults exposes vault_llm_egress separately from effective llm_egress
                st_v, vresp = _http_json(f"{base}/v1/vaults", token="tok_local")
                self.assertEqual(st_v, 200)
                by_id = {x["id"]: x for x in vresp["vaults"]}
                self.assertEqual(by_id["rpub"]["vault_llm_egress"], "allow")
                self.assertEqual(by_id["rpub"]["llm_egress"], "only_local")
                self.assertTrue(by_id["rpub"]["supports_list"])
                self.assertTrue(by_id["rpub"]["supports_visual"])
                self.assertEqual(by_id["ol"]["vault_llm_egress"], "only_local")
                self.assertEqual(by_id["fb"]["vault_llm_egress"], "forbid")

                # /v1/context with forbid vault -> force_omit_query=True, /v1/ask -> 403 EGRESS_FORBIDDEN
                st_ask, ask_res = _http_json(
                    f"{base}/v1/ask",
                    token="tok_allow",
                    method="POST",
                    payload={"question": "secret question", "vaults": ["fb"]},
                )
                self.assertEqual(st_ask, 403)
                self.assertEqual(ask_res.get("code"), "EGRESS_FORBIDDEN")

                # Hub remote context (errata_only=True) returns errata_pins stamped with vault, zero insight notes
                ctx = hub.tool_context({"question": "接触线拉出值上限", "vaults": ["rem-pub"]})
                self.assertEqual(ctx["route_status"], "ok")
                self.assertEqual(ctx["errata_pin_count"], 1)
                self.assertEqual(ctx["memory_count"], 1)
                self.assertIn("280mm", ctx["context_markdown"])
                self.assertNotIn("普通运维备忘", ctx["context_markdown"])
                self.assertEqual(ctx["primary_hits"][0]["errata_pins"][0]["vault"], "rem-pub")

                # Local sensitive=False, llm_egress=only_local + remote -> POOL_ISOLATION
                mix = hub.tool_context({"question": "test", "vaults": ["loc-ol", "rem-pub"]})
                self.assertEqual(mix.get("code"), "POOL_ISOLATION")
                self.assertTrue(mix.get("force_omit_query"))

                # Hub remote search / read / list / status
                srch, is_err = hub.tool_search({"vault": "rem-pub", "query": "拉出值"})
                self.assertFalse(is_err, srch)
                self.assertGreaterEqual(len(srch.get("hits") or ()), 1)

                rd, is_err = hub.tool_read({"vault": "rem-pub", "source": "sources/spec.md", "start": 1, "end": 20})
                self.assertFalse(is_err, rd)
                self.assertIn("300mm", rd.get("text", ""))

                lst, is_err = hub.tool_list({"vault": "rem-pub"})
                self.assertFalse(is_err, lst)
                self.assertGreaterEqual(len(lst.get("docs") or ()), 1)

                st_rem = hub.tool_status({"vault": "rem-pub"})
                self.assertEqual(st_rem["status"], "online")
                self.assertEqual(st_rem["vault_llm_egress"], "allow")

                # /v1/visual raw image/* + X-WCTX-Visual-Meta via Hub
                vis, is_err = hub.tool_inspect_visual({"vault": "rem-pub", "source": "sources/diagram.png"})
                self.assertFalse(is_err, vis)
                self.assertIsInstance(vis, list)
                self.assertEqual(vis[1]["type"], "image")
                self.assertEqual(vis[1]["mimeType"], "image/png")

                # /v1/visual JSON fallback when Accept: application/json
                req_j = urllib.request.Request(
                    f"{base}/v1/visual",
                    data=json.dumps({"vault": "rpub", "source": "sources/diagram.png"}).encode("utf-8"),
                    headers={
                        "Authorization": "Bearer tok_allow",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req_j, timeout=5) as rj:
                    self.assertEqual(rj.status, 200)
                    self.assertIn("application/json", rj.headers.get("Content-Type", ""))
                    jbody = json.loads(rj.read().decode("utf-8"))
                    self.assertEqual(jbody["content"][1]["type"], "image")

                # /v1/visual returns 429 VISUAL_BUSY when semaphore saturated
                self.assertTrue(gw._visual_sem.acquire(blocking=False))
                self.assertTrue(gw._visual_sem.acquire(blocking=False))
                try:
                    st_busy, busy_body = _http_json(
                        f"{base}/v1/visual",
                        token="tok_allow",
                        method="POST",
                        payload={"vault": "rpub", "source": "sources/diagram.png"},
                    )
                    self.assertEqual(st_busy, 429)
                    self.assertEqual(busy_body.get("code"), "VISUAL_BUSY")
                finally:
                    gw._visual_sem.release()
                    gw._visual_sem.release()

                # Verify telemetry redaction for restricted / forbid vault
                st_fb_ctx, _ = _http_json(
                    f"{base}/v1/context",
                    token="tok_allow",
                    method="POST",
                    payload={"vault": "fb", "question": "SUPER_SECRET_QUERY"},
                )
                self.assertEqual(st_fb_ctx, 200)
                tel.flush()
                with contextlib.closing(sqlite3.connect(tel_db)) as con:
                    fb_rows = con.execute(
                        "SELECT query_redacted, hit_sources_json FROM mcp_invocations WHERE vault_id='fb'"
                    ).fetchall()
                self.assertTrue(fb_rows)
                for q_red, h_json in fb_rows:
                    self.assertEqual(q_red, "")
                    self.assertEqual(h_json, "[]")
            finally:
                hub.close()
                srv.shutdown()
                srv.server_close()
                gw.close()
                tel.close()

    def test_legacy_404_cached_supports_search_false_and_cancel_token(self) -> None:
        class _LegacyHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                if self.path == "/v1/context":
                    time.sleep(2.5)
                    try:
                        body = json.dumps({"context_markdown": "late"}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except OSError:
                        return
                    return
                body = json.dumps({"error": "Not found"}).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _LegacyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_dir = Path(td)
                (cfg_dir / "remotes.json").write_text(
                    json.dumps({"version": 2, "credentials": {"old-v": {"token": "t1"}}}),
                    encoding="utf-8",
                )
                client = RemoteVaultClient(cfg_dir)
                ent_no_search = VaultRegistryEntry(
                    vault_id="old-v",
                    name="Old",
                    kind="remote",
                    gateway_url=base,
                    remote_vault_id="old",
                    cached_supports_search=False,
                )
                self.assertEqual(client.search(ent_no_search, {"query": "x"}).get("code"), "REMOTE_UNSUPPORTED")

                ent_404 = VaultRegistryEntry(
                    vault_id="old-v",
                    name="Old",
                    kind="remote",
                    gateway_url=base,
                    remote_vault_id="old",
                    cached_supports_search=True,
                )
                self.assertEqual(client.search(ent_404, {"query": "x"}).get("code"), "REMOTE_UNSUPPORTED")
                self.assertEqual(client.list(ent_404, {}).get("code"), "REMOTE_UNSUPPORTED")
                vis_err, is_err = client.inspect_visual(ent_404, {"source": "sources/a.png"})
                self.assertTrue(is_err)
                self.assertEqual(vis_err.get("code"), "REMOTE_UNSUPPORTED")

                # CancelToken aborts slow /v1/context promptly
                tok = CancelToken()
                timer = threading.Timer(0.15, lambda: tok.cancel("test"))
                timer.start()
                t0 = time.monotonic()
                try:
                    with self.assertRaises(AssistantCancelled):
                        client.context(ent_404, {"question": "slow"}, cancel_token=tok)
                finally:
                    timer.cancel()
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.9, f"CancelToken took too long: {elapsed:.2f}s")
        finally:
            srv.shutdown()
            srv.server_close()


class TestOpsStaleProcessRegex(unittest.TestCase):
    def test_detect_stale_mcp_processes_matches_hub_memory_and_legacy_serve(self) -> None:
        fake_ps = "\n".join([
            "101 Mon Dec 20 10:00:00 2026 /usr/local/bin/wctx serve --vault /tmp/a",
            "102 Mon Dec 20 10:00:00 2026 /usr/local/bin/wctx memory serve",
            "103 Mon Dec 20 10:00:00 2026 /usr/local/bin/wctx hub serve",
            "104 Mon Dec 20 10:00:00 2026 /usr/local/bin/wctx observe --foo",
        ])
        with tempfile.NamedTemporaryFile() as eng:
            os.utime(eng.name, (time.time() + 3600, time.time() + 3600))
            with mock.patch("wiki_context.ops.subprocess.run") as mrun:
                mrun.return_value = mock.Mock(returncode=0, stdout=fake_ps)
                found = detect_stale_mcp_processes(engine_path=eng.name)
        pids = [item["pid"] for item in found]
        self.assertEqual(pids, [101, 102, 103])


if __name__ == "__main__":
    unittest.main()
