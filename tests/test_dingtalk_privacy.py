"""Unit tests for opt-in privacy gates across config, context, mcp_server, kb_hub, and gateway."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wiki_context.config import (  # noqa: E402
    VaultConfig,
    assert_vault_llm_allowed,
    compute_vault_policy_key,
    is_private_vault,
)
from wiki_context.context import ContextPackEngine, Principal  # noqa: E402
from wiki_context.gateway import (  # noqa: E402
    GatewayRoutesMixin,
    MultiVaultGateway,
    TokenRegistry,
    create_http_server,
    is_direct_loopback_request,
)
from wiki_context.gateway_ask import GatewayAskManager, GatewayJob  # noqa: E402
from wiki_context.indexer import rebuild_index  # noqa: E402
from wiki_context.kb_hub import HUB_TOOLS_SPEC, KBHubService, _scrub_boundary_note_concepts  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import TelemetryStore  # noqa: E402


def _make_vault(
    root: Path,
    *,
    name: str,
    doc_name: str = "note.md",
    content: str = "# 主题\n\n这是关于弓网检测与接触网故障分析的测试文档。\n",
    sensitive: bool | None = None,
    llm_egress: str | None = None,
    extra_cfg: dict | None = None,
) -> Path:
    (root / "sources").mkdir(parents=True, exist_ok=True)
    (root / "mirrors").mkdir(parents=True, exist_ok=True)
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    (root / "sources" / doc_name).write_text(content, encoding="utf-8")
    cfg: dict = {"name": name, "layout": "en"}
    if sensitive is not None:
        cfg["sensitive"] = sensitive
    if llm_egress is not None:
        cfg["llm_egress"] = llm_egress
    if extra_cfg:
        cfg.update(extra_cfg)
    (root / "vault.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    sync_vault(root)
    rebuild_index(root)
    return root


def _http_req(
    url: str,
    *,
    method: str = "GET",
    token: str = "tok_admin",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    hdrs = {"Authorization": f"Bearer {token}"} if token else {}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


class _MockHandler:
    def __init__(self, peer: str, headers: dict[str, str] | None = None):
        self.client_address = (peer, 12345)
        self.headers = headers or {}

    def _client_ip(self) -> str:
        return GatewayRoutesMixin._client_ip(self)  # type: ignore[arg-type]


class TestConfigPrivacyHelpers(unittest.TestCase):
    def test_defaults_and_strict_redaction_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v"
            vdir.mkdir()
            (vdir / "vault.json").write_text(json.dumps({"name": "legacy"}), encoding="utf-8")
            cfg = VaultConfig.load(vdir, strict=True)
            self.assertFalse(cfg.sensitive)
            self.assertEqual(cfg.llm_egress, "")
            self.assertEqual(cfg.redaction_epoch, 0)
            self.assertEqual(cfg.redaction_state, "idle")
            self.assertEqual(cfg.last_compiled_redaction_epoch, 0)
            key0 = compute_vault_policy_key(vdir, cfg)

            (vdir / "vault.json").write_text(
                json.dumps({
                    "name": "legacy",
                    "redaction_epoch": 2,
                    "redaction_state": "pending",
                    "last_compiled_redaction_epoch": 1,
                }),
                encoding="utf-8",
            )
            cfg2 = VaultConfig.load(vdir, strict=True)
            self.assertEqual(cfg2.redaction_epoch, 2)
            self.assertEqual(cfg2.redaction_state, "pending")
            self.assertEqual(cfg2.last_compiled_redaction_epoch, 1)
            self.assertNotEqual(key0, compute_vault_policy_key(vdir, cfg2))

            (vdir / "vault.json").write_text(json.dumps({"name": "bad", "redaction_epoch": True}), encoding="utf-8")
            with self.assertRaises(ValueError):
                VaultConfig.load(vdir, strict=True)

            (vdir / "vault.json").write_text(json.dumps({"name": "bad", "redaction_state": "bogus"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                VaultConfig.load(vdir, strict=True)

    def test_is_private_vault_and_assert_llm_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            cfg_dir.mkdir()
            vdir = Path(td) / "v"
            vdir.mkdir()

            def _cfg(**kwargs) -> VaultConfig:
                return VaultConfig(root=vdir, name="test", **kwargs)

            # Default OFF allows cloud and empty base_url
            c_off = _cfg()
            self.assertFalse(is_private_vault(c_off, vault_id="v1", config_dir=cfg_dir))
            assert_vault_llm_allowed(c_off, "https://api.openai.com/v1", vault_id="v1", config_dir=cfg_dir)
            assert_vault_llm_allowed(c_off, "", vault_id="v1", config_dir=cfg_dir)

            # sensitive=True with llm_egress="allow" MUST stay restricted to only_local
            c_sens_allow = _cfg(sensitive=True, llm_egress="allow")
            self.assertTrue(is_private_vault(c_sens_allow, vault_id="v1", config_dir=cfg_dir))
            assert_vault_llm_allowed(c_sens_allow, "http://127.0.0.1:11434/v1", vault_id="v1", config_dir=cfg_dir)
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(c_sens_allow, "https://api.openai.com/v1", vault_id="v1", config_dir=cfg_dir)
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(c_sens_allow, "", vault_id="v1", config_dir=cfg_dir)

            # only_local without sensitive=True
            c_local = _cfg(sensitive=False, llm_egress="only_local")
            self.assertTrue(is_private_vault(c_local, vault_id="v1", config_dir=cfg_dir))
            assert_vault_llm_allowed(c_local, "http://localhost:8000/v1", vault_id="v1", config_dir=cfg_dir)
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(c_local, "", vault_id="v1", config_dir=cfg_dir)

            # forbid blocks ALL LLMs including loopback
            c_forbid = _cfg(sensitive=False, llm_egress="forbid")
            self.assertTrue(is_private_vault(c_forbid, vault_id="v1", config_dir=cfg_dir))
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(c_forbid, "http://127.0.0.1:11434/v1", vault_id="v1", config_dir=cfg_dir)
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(c_forbid, "", vault_id="v1", config_dir=cfg_dir)

            # console.json private_vaults marks an otherwise unrestricted vault private
            (cfg_dir / "console.json").write_text(
                json.dumps({"private_vaults": ["priv_reg"]}), encoding="utf-8"
            )
            self.assertTrue(is_private_vault(c_off, vault_id="priv_reg", config_dir=cfg_dir))
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(c_off, "https://api.openai.com/v1", vault_id="priv_reg", config_dir=cfg_dir)
            with self.assertRaises(PermissionError):
                assert_vault_llm_allowed(c_off, "", vault_id="priv_reg", config_dir=cfg_dir)


class TestContextMcpAndHubPrivacy(unittest.TestCase):
    def test_hub_tools_spec_byte_identical_invariants(self) -> None:
        self.assertEqual(len(HUB_TOOLS_SPEC), 7)
        compact = json.dumps(HUB_TOOLS_SPEC, ensure_ascii=False, separators=(",", ":"))
        default = json.dumps(HUB_TOOLS_SPEC, ensure_ascii=False)
        self.assertEqual(len(compact), 3640)
        self.assertEqual(len(default), 3926)
        for tool in HUB_TOOLS_SPEC:
            self.assertIs(tool["annotations"]["openWorldHint"], False)

    def test_context_boundary_notes_suppress_both_concept_echoes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v_pub = _make_vault(Path(td) / "pub", name="pub")
            v_ol = _make_vault(Path(td) / "ol", name="ol", sensitive=False, llm_egress="only_local")
            snap = SimpleNamespace(summary={}, docs_by_source={}, docs=())
            plan = SimpleNamespace(question="secret", focus_terms=(), weighted_tokens=set())

            eng_pub = ContextPackEngine(v_pub)
            notes_echo = eng_pub._collect_boundary_notes(
                snap,
                [],
                plan=plan,
                in_vault_unpacked=["薪资秘密", "期权池"],
                uncovered_facets=["离职补偿", "裁员名单"],
            )
            joined_echo = "\n".join(notes_echo)
            self.assertIn("薪资秘密", joined_echo)
            self.assertIn("离职补偿", joined_echo)

            notes_omit = eng_pub._collect_boundary_notes(
                snap,
                [],
                plan=plan,
                in_vault_unpacked=["薪资秘密", "期权池"],
                uncovered_facets=["离职补偿", "裁员名单"],
                omit_query=True,
            )
            joined_omit = "\n".join(notes_omit)
            for secret_term in ("薪资秘密", "期权池", "离职补偿", "裁员名单"):
                self.assertNotIn(secret_term, joined_omit)

            eng_ol = ContextPackEngine(v_ol)
            notes_ol = eng_ol._collect_boundary_notes(
                snap,
                [],
                plan=plan,
                in_vault_unpacked=["薪资秘密"],
                uncovered_facets=["离职补偿"],
            )
            joined_ol = "\n".join(notes_ol)
            self.assertNotIn("薪资秘密", joined_ol)
            self.assertNotIn("离职补偿", joined_ol)

    def test_mcp_service_private_vault_redacts_telemetry_audit_and_omits_query(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "console.json").write_text(
                json.dumps({"private_vaults": ["priv_v"]}), encoding="utf-8"
            )
            vdir = _make_vault(Path(td) / "priv", name="priv_v")
            audit_path = Path(td) / "audit.jsonl"
            tel = TelemetryStore(db_path=Path(td) / "tel.sqlite", async_writer=False)
            try:
                with patch.dict(os.environ, {"WCTX_AUDIT_LOG": str(audit_path)}, clear=False):
                    svc = KBService(
                        vdir,
                        telemetry=tel,
                        telemetry_vault_id="priv_v",
                        config_dir=cfg_dir,
                    )
                try:
                    captured: dict = {}
                    orig_build = svc.context_engine.build

                    def _spy(*args, **kwargs):
                        captured["omit_query"] = kwargs.get("omit_query")
                        return orig_build(*args, **kwargs)

                    with patch.object(svc.context_engine, "build", side_effect=_spy):
                        out = svc.tool_context({"question": "薪资敏感问题", "focus_terms": ["年终奖"]})
                    self.assertTrue(captured.get("omit_query"))
                    svc._record_telemetry(
                        principal=Principal(uid="alice"),
                        tool="wiki_context",
                        args={"question": "薪资敏感问题", "focus_terms": ["年终奖"]},
                        out={**out, "missing_concepts": ["秘密词"]},
                        elapsed_ms=1.0,
                        is_err=False,
                        is_remote=False,
                    )
                    svc._write_audit(
                        "alice",
                        "wiki_context",
                        {"question": "薪资敏感问题"},
                        {**out, "missing_concepts": ["秘密词"]},
                        1.0,
                    )
                    con = sqlite3.connect(str(tel.db_path))
                    try:
                        row = con.execute(
                            "SELECT query_redacted, focus_terms_json, missing_concepts_json, hit_sources_json FROM mcp_invocations"
                        ).fetchone()
                    finally:
                        con.close()
                    self.assertEqual(row[0], "")
                    self.assertEqual(json.loads(row[1]), [])
                    self.assertEqual(json.loads(row[2]), [])
                    self.assertEqual(json.loads(row[3]), [])
                    audit_rec = json.loads(audit_path.read_text(encoding="utf-8").strip())
                    self.assertEqual(audit_rec["query"], "")
                    self.assertEqual(audit_rec["missing_concepts"], [])
                finally:
                    svc.close()
            finally:
                tel.close()

    def test_kb_hub_policy_precedence_and_omit_query_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            cfg_dir.mkdir()
            v_sens_allow = _make_vault(
                Path(td) / "sa", name="sa", sensitive=True, llm_egress="allow"
            )
            v_forbid = _make_vault(
                Path(td) / "fb", name="fb", sensitive=False, llm_egress="forbid"
            )
            (cfg_dir / "console.json").write_text(
                json.dumps({
                    "vaults": [
                        {"id": "sa", "name": "sa", "kind": "local", "path": str(v_sens_allow)},
                        {"id": "fb", "name": "fb", "kind": "local", "path": str(v_forbid)},
                    ]
                }),
                encoding="utf-8",
            )
            hub = KBHubService(config_dir=cfg_dir)
            try:
                # Without WCTX_USER / WCTX_INTERNAL_MODEL=1, both sensitive+allow and forbid are blocked
                with patch.dict(os.environ, {"WCTX_USER": "", "WCTX_INTERNAL_MODEL": ""}, clear=False):
                    r_sa = hub.tool_context({"vaults": ["sa"], "question": "测试"})
                    self.assertEqual(r_sa.get("code"), "SENSITIVE_GUARD_REQUIRED")
                    r_fb = hub.tool_context({"vaults": ["fb"], "question": "测试"})
                    self.assertEqual(r_fb.get("code"), "SENSITIVE_GUARD_REQUIRED")

                with patch.dict(os.environ, {"WCTX_USER": "alice", "WCTX_INTERNAL_MODEL": "1"}, clear=False):
                    st_sa = hub.tool_status({"vault": "sa"})
                    self.assertTrue(st_sa["sensitive"])
                    self.assertEqual(st_sa["vault_llm_egress"], "only_local")

                    disc = hub.tool_discover({"include_sensitive": True})
                    by_id = {v["id"]: v for v in disc["vaults"]}
                    self.assertEqual(by_id["sa"]["vault_llm_egress"], "only_local")
                    self.assertTrue(by_id["fb"]["sensitive"])
                    self.assertEqual(by_id["fb"]["vault_llm_egress"], "forbid")

                    handle, _p, _pm, _ec, _em = hub._acquire_local_handle(hub.registry.reload_if_needed()[0]["sa"])
                    assert handle is not None
                    seen_args: dict = {}

                    def _fake_ctx(a, principal=None):
                        seen_args.update(a)
                        return {
                            "context_markdown": "ok",
                            "wiki_hits": [],
                            "primary_hits": [],
                            "boundary_notes": [
                                "概念「内部薪资, 职级表」在可见知识库中存在相关记录",
                                "多面问题中关于「期权池, 回购价」的证据未完整进槽",
                                "目录「images」下另有 2 个图片/非文档文件未做全文收录",
                            ],
                        }

                    try:
                        with patch.object(handle.service, "tool_context", side_effect=_fake_ctx):
                            res = hub.tool_context({"vaults": ["sa"], "question": "测试问题"})
                    finally:
                        handle.release()

                    self.assertTrue(seen_args.get("omit_query"))
                    notes_joined = "\n".join(res["boundary_notes"])
                    for leak in ("内部薪资", "职级表", "期权池", "回购价"):
                        self.assertNotIn(leak, notes_joined)
                    self.assertIn("images", notes_joined)
            finally:
                hub.close()

        self.assertEqual(
            _scrub_boundary_note_concepts("Concept(s) [foo, bar] appear outside"),
            "Some query concept(s) appear outside",
        )
        self.assertEqual(
            _scrub_boundary_note_concepts("In-vault facet(s) [baz] were not covered"),
            "In-vault Some in-vault facet(s) were not covered",
        )


class TestGatewayDirectLoopbackAndSixRoutes(unittest.TestCase):
    def test_is_direct_loopback_request_rejects_proxy_headers_and_non_loopback(self) -> None:
        self.assertTrue(is_direct_loopback_request(_MockHandler("127.0.0.1")))
        self.assertTrue(is_direct_loopback_request(_MockHandler("::1")))
        self.assertFalse(is_direct_loopback_request(_MockHandler("192.168.1.10")))
        for hdr in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Proto", "X-Forwarded-Host"):
            self.assertFalse(is_direct_loopback_request(_MockHandler("127.0.0.1", {hdr: "1.2.3.4"})))
            self.assertFalse(is_direct_loopback_request(_MockHandler("127.0.0.1", {hdr.lower(): ""})))

    def test_upsert_vault_refreshes_on_policy_key_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = _make_vault(Path(td) / "v", name="v")
            tok = TokenRegistry(env_tokens="tok_admin")
            gw = MultiVaultGateway({"v": vdir}, tokens=tok, enforce_sensitive_env=False)
            try:
                svc1 = gw.upsert_vault("v", vdir)
                self.assertIs(gw.upsert_vault("v", vdir), svc1)
                (vdir / "vault.json").write_text(
                    json.dumps({"name": "v", "redaction_epoch": 1}), encoding="utf-8"
                )
                svc2 = gw.upsert_vault("v", vdir)
                self.assertIsNot(svc1, svc2)
            finally:
                gw.close()

    def test_all_six_routes_and_zero_dingtalk_routes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            cfg_dir.mkdir()
            v_priv = _make_vault(
                Path(td) / "priv",
                name="私有群库",
                content="# 内部讨论\n\n这是私有群聊测试内容。\n",
                sensitive=False,
                llm_egress="only_local",
            )
            v_pub = _make_vault(
                Path(td) / "pub",
                name="公开库",
                content="# 公开文档\n\n这是公开技术文档。\n",
            )
            tok_file = Path(td) / "tokens.json"
            tok_file.write_text(
                json.dumps({
                    "tokens": [
                        {
                            "uid": "admin",
                            "token": "tok_admin",
                            "groups": ["all"],
                            "allowed_vaults": ["*"],
                            "scopes": ["kb:context", "kb:ask", "kb:remote_proxy"],
                        }
                    ]
                }),
                encoding="utf-8",
            )
            tok = TokenRegistry(token_file=tok_file)

            def _run_suite(*, with_ask_manager: bool) -> None:
                gw = MultiVaultGateway(
                    {"priv": v_priv, "pub": v_pub},
                    tokens=tok,
                    enforce_sensitive_env=False,
                    config_dir=cfg_dir,
                )
                # Default vault is intentionally the private vault to verify zero ID leak!
                gw.default_vault_id = "priv"
                if with_ask_manager:
                    mgr = GatewayAskManager(
                        gw,
                        remote_vaults_provider=lambda: {
                            "rem_priv": {
                                "name": "远端私有",
                                "gateway_url": "http://127.0.0.1:19999",
                                "token": "t",
                                "sensitive": True,
                                "vault_llm_egress": "only_local",
                            }
                        },
                    )
                    gw.ask_manager = mgr
                srv = create_http_server(gw, host="127.0.0.1", port=0)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                base = f"http://127.0.0.1:{port}"
                proxy = {"X-Forwarded-For": "10.0.0.5"}
                try:
                    # 0. Zero /v1/dingtalk/* routes
                    for m in ("GET", "POST", "DELETE"):
                        st, _ = _http_req(f"{base}/v1/dingtalk/status", method=m)
                        self.assertEqual(st, 404)

                    # 1. GET /healthz
                    st, h_local = _http_req(f"{base}/healthz")
                    self.assertEqual(st, 200)
                    self.assertIn("priv", h_local["vaults"])
                    self.assertEqual(h_local["default_vault"], "priv")

                    st, h_proxy = _http_req(f"{base}/healthz", headers=proxy)
                    self.assertEqual(st, 200)
                    self.assertNotIn("priv", h_proxy["vaults"])
                    self.assertIn("pub", h_proxy["vaults"])
                    self.assertEqual(h_proxy["default_vault"], "pub")

                    # 2. GET /v1/vaults & GET /v1/capabilities
                    st, v_local = _http_req(f"{base}/v1/vaults")
                    self.assertEqual(st, 200)
                    self.assertEqual({x["id"] for x in v_local["vaults"]}, {"priv", "pub"})
                    self.assertEqual(v_local["default"], "priv")

                    st, v_proxy = _http_req(f"{base}/v1/vaults", headers=proxy)
                    self.assertEqual(st, 200)
                    self.assertEqual({x["id"] for x in v_proxy["vaults"]}, {"pub"})
                    self.assertEqual(v_proxy["default"], "pub")

                    st, c_local = _http_req(f"{base}/v1/capabilities")
                    self.assertEqual(st, 200)
                    self.assertIn("priv", {x["id"] for x in c_local["vaults"]})

                    st, c_proxy = _http_req(f"{base}/v1/capabilities", headers=proxy)
                    self.assertEqual(st, 200)
                    c_ids = {x["id"] for x in c_proxy["vaults"]}
                    self.assertNotIn("priv", c_ids)
                    self.assertNotIn("rem_priv", c_ids)
                    self.assertIn("pub", c_ids)

                    # 3. GET / POST / DELETE /mcp & /mcp/priv
                    for route in ("/mcp", "/mcp/priv"):
                        st_g, body_g = _http_req(f"{base}{route}", method="GET", headers=proxy)
                        self.assertEqual(st_g, 403)
                        self.assertEqual(body_g.get("code"), "PRIVATE_LOCAL_ONLY")
                        st_d, body_d = _http_req(f"{base}{route}", method="DELETE", headers=proxy)
                        self.assertEqual(st_d, 403)
                        self.assertEqual(body_d.get("code"), "PRIVATE_LOCAL_ONLY")
                        st_p, body_p = _http_req(
                            f"{base}{route}",
                            method="POST",
                            body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            headers=proxy,
                        )
                        self.assertEqual(st_p, 403)
                        self.assertEqual(body_p.get("code"), "PRIVATE_LOCAL_ONLY")
                    st_ok, _ = _http_req(
                        f"{base}/mcp/priv",
                        method="POST",
                        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    )
                    self.assertEqual(st_ok, 200)
                    st_pub_mcp, _ = _http_req(
                        f"{base}/mcp/pub",
                        method="POST",
                        body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        headers=proxy,
                    )
                    self.assertEqual(st_pub_mcp, 200)

                    # 4. /v1/context (single + multi + proxy_remote), /v1/read, /v1/search, /v1/list
                    for ep, payload in (
                        ("/v1/context", {"vault": "priv", "question": "内部讨论"}),
                        ("/v1/read", {"vault": "priv", "source": "sources/note.md"}),
                        ("/v1/search", {"vault": "priv", "query": "内部"}),
                        ("/v1/list", {"vault": "priv"}),
                        ("/v1/visual", {"vault": "priv", "source": "sources/note.md"}),
                    ):
                        st_x, b_x = _http_req(f"{base}{ep}", method="POST", body=payload, headers=proxy)
                        self.assertEqual(st_x, 403, ep)
                        self.assertEqual(b_x.get("code"), "PRIVATE_LOCAL_ONLY", ep)

                    if with_ask_manager:
                        # Auto mode excludes private vault rather than 403ing whole request
                        st_auto, b_auto = _http_req(
                            f"{base}/v1/context",
                            method="POST",
                            body={"vaults": ["auto"], "question": "公开文档"},
                            headers=proxy,
                        )
                        self.assertEqual(st_auto, 200)
                        self.assertEqual(b_auto["vaults"], ["pub"])

                        # Explicit private in multi_vault_context -> 403 PRIVATE_LOCAL_ONLY
                        st_m, b_m = _http_req(
                            f"{base}/v1/context",
                            method="POST",
                            body={"vaults": ["priv"], "question": "内部"},
                            headers=proxy,
                        )
                        self.assertEqual(st_m, 403)
                        self.assertEqual(b_m.get("code"), "PRIVATE_LOCAL_ONLY")

                        # Remote private proxy -> 403 PRIVATE_LOCAL_ONLY
                        st_rp, b_rp = _http_req(
                            f"{base}/v1/context",
                            method="POST",
                            body={"vault": "rem_priv", "question": "远端"},
                            headers=proxy,
                        )
                        self.assertEqual(st_rp, 403)
                        self.assertEqual(b_rp.get("code"), "PRIVATE_LOCAL_ONLY")

                        # 5. /v1/ask explicit private -> 403 PRIVATE_LOCAL_ONLY
                        st_ask, b_ask = _http_req(
                            f"{base}/v1/ask",
                            method="POST",
                            body={"vaults": ["priv"], "question": "内部"},
                            headers=proxy,
                        )
                        self.assertEqual(st_ask, 403)
                        self.assertEqual(b_ask.get("code"), "PRIVATE_LOCAL_ONLY")

                        # 6. /v1/jobs/* GET / SSE / DELETE block private job on proxied request
                        job = GatewayJob(
                            job_id="job_priv_test",
                            owner_uid="admin",
                            session_id="s1",
                            question="内部",
                            topic="内部",
                            requested_mode="fast",
                            effective_mode="fast",
                            vault_ids=["priv"],
                            vault_names=["私有群库"],
                            sensitive=True,
                            ttl_sec=60.0,
                            has_private_vault=True,
                        )
                        gw.ask_manager._jobs[job.job_id] = job
                        st_jg, b_jg = _http_req(f"{base}/v1/jobs/{job.job_id}", headers=proxy)
                        self.assertEqual(st_jg, 403)
                        self.assertEqual(b_jg.get("code"), "PRIVATE_LOCAL_ONLY")
                        st_je, b_je = _http_req(f"{base}/v1/jobs/{job.job_id}/events", headers=proxy)
                        self.assertEqual(st_je, 403)
                        self.assertEqual(b_je.get("code"), "PRIVATE_LOCAL_ONLY")
                        st_jd, b_jd = _http_req(f"{base}/v1/jobs/{job.job_id}", method="DELETE", headers=proxy)
                        self.assertEqual(st_jd, 403)
                        self.assertEqual(b_jd.get("code"), "PRIVATE_LOCAL_ONLY")
                        self.assertEqual(job.status, "running")
                        # Direct loopback can still inspect & cancel
                        st_jl, _ = _http_req(f"{base}/v1/jobs/{job.job_id}")
                        self.assertEqual(st_jl, 200)
                        st_jdl, _ = _http_req(f"{base}/v1/jobs/{job.job_id}", method="DELETE")
                        self.assertEqual(st_jdl, 200)
                        self.assertEqual(job.status, "cancelled")
                finally:
                    srv.shutdown()
                    srv.server_close()
                    gw.close()

            _run_suite(with_ask_manager=False)
            _run_suite(with_ask_manager=True)


if __name__ == "__main__":
    unittest.main()
