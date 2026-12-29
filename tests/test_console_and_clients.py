"""End-to-end tests for Control Console (`wctx ui`), Folder Onboarding, Vault/Prefix ACL,
Multi-Client MCP Config Sync (DSH, Codex, Claude Code, WorkBuddy, Cursor), and Layer-4 Memory CRUD.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context import __version__  # noqa: E402
from wiki_context.cli import main as cli_main  # noqa: E402
from wiki_context.console import (  # noqa: E402
    ConsoleState,
    build_standalone_gateway_context,
    create_console_server,
    load_console_vault_map,
)
from wiki_context.discovery import PairingManager, probe_verified_pairing_endpoint  # noqa: E402
from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server  # noqa: E402
from wiki_context.ops import install_service, render_service_definition, run_doctor, uninstall_service  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.state_lock import write_daemon_info  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestConsoleAndClients(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "wctx-home"
        self.fake_home = self.root / "fake-user-home"
        self.fake_home.mkdir(parents=True)

        # Seed realistic pre-existing client configs to test lossless merging
        dsh_dir = self.fake_home / ".dsh" / "profiles" / "desktop"
        dsh_dir.mkdir(parents=True)
        (dsh_dir / "cordis.patch.yml").write_text(
            "disabled: !!js '!ctx.get(''profileContext'')'\n"
            "- insert:\n"
            "    - id: mcp-mt\n"
            "      name: '@deepseek-ai/dsh-mcp-client'\n"
            "      config:\n"
            "        serverName: mt\n"
            "        transport: stdio\n"
            "        command: node\n"
            "- id: preset-ptc\n"
            "  name: '@deepseek-ai/dsh-agent-preset'\n",
            encoding="utf-8",
        )

        codex_dir = self.fake_home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text(
            '[projects."/srv/app"]\ntrust_level = "trusted"\n\n'
            '[mcp_servers.magpie]\ncommand = "/bin/magpie"\nargs = ["mcp"]\n',
            encoding="utf-8",
        )

        (self.fake_home / ".claude.json").write_text(
            json.dumps({
                "lastReleaseNotesSeen": "2.1.0",
                "mcpServers": {
                    "magpie-memory": {"type": "stdio", "command": "/bin/magpie", "args": ["mcp"]},
                },
            }),
            encoding="utf-8",
        )
        (self.fake_home / ".workbuddy").mkdir(parents=True)
        (self.fake_home / ".cursor").mkdir(parents=True)
        (self.fake_home / ".gemini" / "config").mkdir(parents=True)
        magpie_dir = self.fake_home / ".config" / "magpie"
        magpie_dir.mkdir(parents=True)
        (magpie_dir / "library.json").write_text(
            json.dumps({
                "mcp": [
                    {
                        "name": "kb",
                        "transport": "stdio",
                        "command": "/usr/bin/python3",
                        "args": ["/legacy/kb_mcp.py", "--vault", "/legacy/vault"],
                        "agents": ["agy", "claude", "codex", "cursor"],
                        "local": True,
                    },
                    {"name": "magpie-memory", "transport": "stdio", "command": "/bin/magpie", "args": ["mcp"]},
                ],
                "applied": {
                    "agy": {"mcp": ["kb", "magpie-memory"]},
                    "dsh": {"mcp": ["magpie-memory"]},
                },
            }),
            encoding="utf-8",
        )

        self.state = ConsoleState(config_dir=self.cfg_dir, client_home=self.fake_home)
        self.srv = create_console_server(self.state, host="127.0.0.1", port=0)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

        # Fetch index.html to extract the dynamic CSRF token
        with urllib.request.urlopen(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
        assert m is not None
        self.csrf = m.group(1)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.state.close()
        self._tmp.cleanup()

    def _api(self, path: str, body: dict | None = None, *, csrf: str | None = "DEFAULT") -> dict:
        hdrs: dict[str, str] = {}
        if csrf == "DEFAULT":
            hdrs["X-WCTX-CSRF"] = self.csrf
        elif csrf is not None:
            hdrs["X-WCTX-CSRF"] = csrf
        data = None
        method = "GET"
        if body is not None:
            method = "POST"
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_security_guards_csrf_and_non_loopback_bind(self):
        # 1. Refuses non-loopback bind without allow_remote_admin
        with self.assertRaises(ValueError):
            create_console_server(self.state, host="0.0.0.0", port=0)

        # 2. Rejects /api/overview without CSRF header
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._api("/api/overview", csrf=None)
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 403)

    def test_full_console_workflow_onboard_tokens_acl_clients_and_memory(self):
        # 1. Prepare a raw non-empty document folder and onboard it in-place (zh layout)
        raw_folder = self.root / "研发规范资料"
        (raw_folder / "公开").mkdir(parents=True)
        (raw_folder / "机密").mkdir(parents=True)
        (raw_folder / "公开" / "网关限流规范.md").write_text(
            "# 网关限流规范\n默认单租户限流阈值为 3500 RPS。\n", encoding="utf-8"
        )
        (raw_folder / "机密" / "底价核算.md").write_text(
            "# 内部底价\n年度保底授权单价为 68 万元。\n", encoding="utf-8"
        )

        insp = self._api("/api/fs/inspect", {"path": str(raw_folder)})
        self.assertEqual(insp["kind"], "raw_documents_folder")
        self.assertEqual(insp["detected_layout"], "zh")
        self.assertTrue(insp["suggested_id"].startswith("wiki"))

        ob = self._api("/api/vaults/onboard", {
            "path": str(raw_folder),
            "vault_id": "wiki-rd",
            "name": "研发规范库",
            "layout": "zh",
            "storage_mode": "in_place",
        })
        self.assertEqual(ob["vault_id"], "wiki-rd")
        self.assertTrue((raw_folder / "史料" / "公开" / "网关限流规范.md").is_file())
        self.assertTrue((raw_folder / "史料_md" / ".index" / "current.json").is_file())

        # Add a confidential Wiki page referencing 史料/机密/底价核算.md to verify provenance ACL
        (raw_folder / "知识库" / "商务底价综述.md").write_text(
            "---\ntitle: 商务底价综述\nsources:\n  - 史料/机密/底价核算.md\n---\n\n# 商务底价综述\n年度保底 68 万。\n",
            encoding="utf-8",
        )
        self._api("/api/vaults/sync", {"vault_id": "wiki-rd"})

        # 2. Onboard a second empty vault (`wiki-hr`) + import an external folder into `wiki-rd`
        hr_folder = self.root / "hr-vault"
        self._api("/api/vaults/onboard", {"path": str(hr_folder), "vault_id": "wiki-hr", "name": "HR库", "layout": "en"})

        ext_folder = self.root / "外部交付材料"
        ext_folder.mkdir()
        (ext_folder / "sla.md").write_text("# 外部交付 SLA\n故障响应时间 <= 15 分钟。\n", encoding="utf-8")
        imp_res = self._api("/api/vaults/import-folder", {
            "vault_id": "wiki-rd",
            "external_folder": str(ext_folder),
            "target_subfolder": "交付标准",
        })
        self.assertEqual(imp_res["copied_count"], 1)

        # 3. Create restricted Bearer token (allowed ONLY `wiki-rd`, group `partner`)
        tok_res = self._api("/api/tokens/create", {
            "uid": "partner-bot",
            "label": "外部合作方只读令牌",
            "groups": ["partner"],
            "allowed_vaults": ["wiki-rd"],
        })
        raw_token = tok_res["token"]
        tok_id = tok_res["record"]["id"]
        self.assertTrue(raw_token.startswith("wctx_"))
        # Plaintext token must NEVER exist on disk
        self.assertNotIn(raw_token, (self.cfg_dir / "tokens.json").read_text(encoding="utf-8"))

        # Configure Role Prefix ACL (`allow: ["**"]`, `deny: ["史料/机密/**"]`)
        self._api("/api/acl/save", {
            "acl": {"partner": {"allow": ["**"], "deny": ["史料/机密/**"]}},
        })

        # Verify ACL Simulator
        sim_rd = self._api("/api/acl/simulate", {"token_id": tok_id, "vault_id": "wiki-rd"})
        self.assertTrue(sim_rd["vault_allowed"])
        self.assertEqual(sim_rd["denied_sources_count"], 1)
        self.assertIn("知识库/商务底价综述.md", sim_rd["denied_wiki"])

        sim_hr = self._api("/api/acl/simulate", {"token_id": tok_id, "vault_id": "wiki-hr"})
        self.assertFalse(sim_hr["vault_allowed"])

        # Verify live Gateway HTTP enforcement (`403` on unauthorized `wiki-hr`, redacted confidential on `wiki-rd`)
        gw_hdrs = {"Authorization": f"Bearer {raw_token}", "Content-Type": "application/json"}
        with urllib.request.urlopen(urllib.request.Request(f"{self.base}/v1/vaults", headers=gw_hdrs), timeout=5) as r:
            vlist = json.loads(r.read())
            self.assertEqual([v["id"] for v in vlist["vaults"]], ["wiki-rd"])

        with self.assertRaises(urllib.error.HTTPError) as hr_err:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"{self.base}/mcp/wiki-hr",
                    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
                    headers=gw_hdrs,
                    method="POST",
                ),
                timeout=5,
            )
        hr_err.exception.close()
        self.assertEqual(hr_err.exception.code, 403)

        # Public doc allowed vs Confidential doc blocked on `/v1/context`
        with urllib.request.urlopen(
            urllib.request.Request(
                f"{self.base}/v1/context",
                data=json.dumps({"vault": "wiki-rd", "question": "默认单租户限流阈值是多少？"}).encode(),
                headers=gw_hdrs,
                method="POST",
            ),
            timeout=5,
        ) as r_pub:
            self.assertIn("3500 RPS", json.loads(r_pub.read())["context_markdown"])

        with urllib.request.urlopen(
            urllib.request.Request(
                f"{self.base}/v1/context",
                data=json.dumps({"vault": "wiki-rd", "question": "年度保底授权单价是多少？"}).encode(),
                headers=gw_hdrs,
                method="POST",
            ),
            timeout=5,
        ) as r_sec:
            self.assertNotIn("68 万", json.loads(r_sec.read())["context_markdown"])

        # 4. Sync MCP Configs across ALL 6 AI clients (DSH, Codex, Claude Code, WorkBuddy, Cursor, Antigravity)
        sync_mcp = self._api("/api/clients/sync", {
            "client_ids": ["dsh", "codex", "claude", "workbuddy", "cursor", "agy"],
            "mode": "stdio",
            "vault_ids": ["wiki-rd", "wiki-hr"],
        })
        self.assertEqual(len(sync_mcp["results"]), 6)

        # Verify DSH preserved `!!js` & `mcp-mt` and bumped version on second sync
        dsh_text = (self.fake_home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("!!js '!ctx.get(''profileContext'')'", dsh_text)
        self.assertIn("id: mcp-mt", dsh_text)
        self.assertIn("serverName: 'wiki-rd'", dsh_text)
        self.assertIn("WCTX_MCP_VERSION: '1'", dsh_text)

        self._api("/api/clients/sync", {
            "client_ids": ["dsh"],
            "mode": "stdio",
            "vault_ids": ["wiki-rd"],
        })
        dsh_text_2 = (self.fake_home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("WCTX_MCP_VERSION: '2'", dsh_text_2)
        self.assertNotIn("serverName: 'wiki-hr'", dsh_text_2)

        # Verify Antigravity (`mcp_config.json`) & Magpie (`library.json`) also replaced legacy `kb` cleanly
        agy_obj = json.loads((self.fake_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("wiki-rd", agy_obj["mcpServers"])
        magpie_obj = json.loads((self.fake_home / ".config" / "magpie" / "library.json").read_text(encoding="utf-8"))
        magpie_names = [m["name"] for m in magpie_obj["mcp"]]
        self.assertIn("wiki-rd", magpie_names)
        self.assertNotIn("kb", magpie_names)
        self.assertEqual(magpie_obj["applied"]["agy"]["mcp"], ["wiki-rd", "wiki-memory", "magpie-memory"])
        self.assertEqual(magpie_obj["applied"]["dsh"]["mcp"], ["magpie-memory"])

        # Verify Codex preserved `[projects.*]` and `magpie`
        codex_text = (self.fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn('[projects."/srv/app"]', codex_text)
        self.assertIn("[mcp_servers.magpie]", codex_text)
        self.assertIn("[mcp_servers.wiki-rd]", codex_text)

        # Verify Claude Code preserved `magpie-memory` & `lastReleaseNotesSeen`
        claude_obj = json.loads((self.fake_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_obj["lastReleaseNotesSeen"], "2.1.0")
        self.assertIn("magpie-memory", claude_obj["mcpServers"])
        self.assertEqual(claude_obj["mcpServers"]["wiki-rd"]["type"], "stdio")

        # Verify WorkBuddy both stdio and streamable-http gateway modes
        wb_obj = json.loads((self.fake_home / ".workbuddy" / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(wb_obj["mcpServers"]["wiki-rd"]["type"], "stdio")

        prev_wb_http = self._api("/api/clients/preview", {
            "client_id": "workbuddy",
            "mode": "http",
            "vault_ids": ["wiki-rd"],
            "gateway_url": self.base,
            "token": raw_token,
        })
        wb_http_obj = json.loads(prev_wb_http["snippet"])
        self.assertEqual(wb_http_obj["mcpServers"]["wiki-rd"]["type"], "streamable-http")
        self.assertIn("Bearer ", wb_http_obj["mcpServers"]["wiki-rd"]["headers"]["Authorization"])

        # 5. Layer-4 Memory & Errata CRUD + 1-hop Errata Pin verification
        mem = self._api("/api/memory/create", {
            "vault_id": "wiki-rd",
            "kind": "errata",
            "text": "2026Q4 修订：默认单租户限流阈值已上调至 5000 RPS（原 3500 RPS 作废）",
            "related_sources": ["史料/公开/网关限流规范.md"],
            "tags": ["限流", "勘误"],
        })
        nid = mem["note_id"]

        q_out = self._api("/api/vaults/query", {"vault_id": "wiki-rd", "question": "默认单租户限流阈值是多少？"})
        self.assertIn("5000 RPS", q_out["context_markdown"])
        self.assertIn("📌", q_out["context_markdown"])

        # Edit memory
        upd = self._api("/api/memory/update", {
            "vault_id": "wiki-rd",
            "note_id": nid,
            "text": "2026Q4 最终修订：默认单租户限流阈值调整为 6000 RPS",
        })
        self.assertIn("6000 RPS", upd["text"])

        # Archive (forget) -> no longer injected
        self._api("/api/memory/update", {"vault_id": "wiki-rd", "note_id": nid, "status": "archived"})
        q_after_forget = self._api("/api/vaults/query", {"vault_id": "wiki-rd", "question": "默认单租户限流阈值是多少？"})
        self.assertNotIn("6000 RPS", q_after_forget["context_markdown"])

        # Delete permanently
        del_res = self._api("/api/memory/delete", {"vault_id": "wiki-rd", "note_id": nid})
        self.assertTrue(del_res["deleted"])

        # 6. Rename vault ID (`wiki-rd` -> `wiki`) -> updates token `allowed_vaults` + syncs all 6 AI clients
        ren = self._api("/api/vaults/rename", {"old_id": "wiki-rd", "new_id": "wiki", "sync_clients": True})
        self.assertEqual(ren["new_id"], "wiki")
        self.assertEqual(len(ren["client_sync"]), 6)
        with urllib.request.urlopen(urllib.request.Request(f"{self.base}/v1/vaults", headers=gw_hdrs), timeout=5) as r_ren:
            self.assertEqual([v["id"] for v in json.loads(r_ren.read())["vaults"]], ["wiki"])
        wb_after_ren = json.loads((self.fake_home / ".workbuddy" / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("wiki", wb_after_ren["mcpServers"])
        self.assertNotIn("wiki-rd", wb_after_ren["mcpServers"])

    def test_build_backend_version_doctor_and_service_helpers(self):
        # 1. Build backend version matches package __version__
        repo_root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(repo_root))
        try:
            import _build_backend

            self.assertEqual(_build_backend.VERSION, __version__)
            self.assertEqual(_build_backend.REQUIRES_PYTHON, ">=3.11")
            meta_text = _build_backend._metadata_bytes().decode("utf-8")
            self.assertIn("Requires-Python: >=3.11\n", meta_text)
            self.assertIn("License: Elastic-2.0\n", meta_text)
        finally:
            if str(repo_root) in sys.path:
                sys.path.remove(str(repo_root))

        # 2. Console /api/doctor endpoint & CLI doctor
        doc = self._api("/api/doctor")
        self.assertEqual(doc["version"], __version__)
        self.assertTrue(doc["python"]["ok"])
        py_check = next(c for c in doc["checks"] if c["id"] == "python")
        self.assertIn(">= 3.11", py_check["label"])
        self.assertTrue(any(c["id"] == "pdftotext" for c in doc["checks"]))
        self.assertIn("security_boundary", doc)

        cli_doc = run_doctor(config_dir=self.cfg_dir, client_home=self.fake_home)
        self.assertEqual(cli_doc["console"]["config_dir"], str(self.cfg_dir.resolve()))
        self.assertEqual(cli_main(["doctor", "--config-dir", str(self.cfg_dir), "--json"]), 0)

        # 3. Service definition rendering & security guardrails (launchd + systemd)
        with self.assertRaises(ValueError):
            render_service_definition("ui", host="0.0.0.0", port=8765, platform="darwin", home=self.fake_home)

        plist = render_service_definition(
            "gateway",
            host="127.0.0.1",
            port=8090,
            config_dir=self.cfg_dir,
            platform="darwin",
            home=self.fake_home,
        )
        self.assertEqual(plist["platform"], "launchd")
        self.assertIn("<string>io.wikicontext.gateway</string>", plist["content"])
        self.assertIn("--token-file", plist["content"])

        systemd = render_service_definition(
            "ui",
            host="127.0.0.1",
            port=8765,
            config_dir=self.cfg_dir,
            platform="linux",
            home=self.fake_home,
        )
        self.assertEqual(systemd["platform"], "systemd")
        self.assertIn("--no-browser", systemd["content"])

        inst = install_service(
            "gateway",
            config_dir=self.cfg_dir,
            platform="linux",
            home=self.fake_home,
            activate=False,
        )
        self.assertTrue(inst["installed"])
        self.assertTrue(Path(inst["service_path"]).is_file())
        uninst = uninstall_service("gateway", platform="linux", home=self.fake_home, activate=False)
        self.assertTrue(uninst["removed"])
        self.assertFalse(Path(inst["service_path"]).is_file())

        # 4. Console vault map loader for gateway reuse
        v_dir = self.root / "gw-reused-vault"
        v_dir.mkdir(parents=True)
        self._api("/api/vaults/onboard", {"path": str(v_dir), "vault_id": "wiki-gw", "layout": "en"})
        vmap, tok_file = load_console_vault_map(self.cfg_dir)
        self.assertIn("wiki-gw", vmap)
        self.assertEqual(tok_file, (self.cfg_dir / "tokens.json").resolve())

    def test_computer_a_to_computer_b_remote_connect_and_hybrid_auto_sync(self):
        # --- Computer A: Turn ON LAN sharing BEFORE creating any tokens (0 tokens -> 0 vaults exposed!) ---
        team_dir = self.root / "comp-a-team"
        (team_dir / "公开" / "运维手册").mkdir(parents=True)
        (team_dir / "机密").mkdir(parents=True)
        (team_dir / "公开" / "运维手册" / "服务器台账.md").write_text("# 服务器台账\n\n生产集群共 18 台 GPU 推理节点。\n", encoding="utf-8")
        (team_dir / "机密" / "薪酬预算.md").write_text("# 预算\n\n核心研发年终总包 900 万。\n", encoding="utf-8")

        self._api("/api/vaults/onboard", {"path": str(team_dir), "vault_id": "wiki-team", "name": "团队公共库", "layout": "zh"})

        # Verify 2-level graphical folder_tree extraction for visual ACL editor
        ov_a = self._api("/api/overview")
        team_v = next(v for v in ov_a["vaults"] if v["id"] == "wiki-team")
        tree_by_name = {n["name"]: n for n in team_v["folder_tree"]}
        self.assertIn("公开", tree_by_name)
        self.assertIn("机密", tree_by_name)
        self.assertEqual([c["prefix"] for c in tree_by_name["公开"]["children"]], ["史料/公开/运维手册/**"])

        # Start LAN gateway with ZERO tokens configured -> succeeds, exposes NO vaults to unauthenticated callers
        lan_status = self._api("/api/lan-gateway/start", {"host": "127.0.0.1", "port": 0})
        self.assertTrue(lan_status["running"])
        self.assertEqual(lan_status["active_token_count"], 0)
        comp_a_lan_url = f"127.0.0.1:{lan_status['port']}"  # Intentionally omit http:// to test normalization

        with urllib.request.urlopen(f"http://{comp_a_lan_url}/healthz", timeout=5) as r_unauth_hz:
            hz_unauth = json.loads(r_unauth_hz.read())
            self.assertEqual(hz_unauth["status"], "ok")
            self.assertEqual(hz_unauth["vaults"], {})

        # Now configure ACL & issue token on Computer A (hot-reloaded immediately without restarting LAN gateway)
        self._api("/api/acl/save", {"acl": {"teammate": {"allow": ["史料/公开/**"], "deny": ["史料/机密/**"]}}})
        tok_resp = self._api("/api/tokens/create", {
            "uid": "bob-macbook",
            "label": "B电脑同事令牌",
            "groups": ["teammate"],
            "allowed_vaults": ["wiki-team"],
        })
        bob_token = tok_resp["token"]

        # --- Computer B: Separate home & config_dir, has 1 local personal vault + connects to Computer A ---
        home_b = self.root / "fake-home-b"
        for sub_dir in (".dsh/profiles/desktop", ".codex", ".workbuddy", ".cursor", ".gemini/config"):
            (home_b / sub_dir).mkdir(parents=True, exist_ok=True)
        (home_b / ".claude.json").write_text("{}", encoding="utf-8")

        cfg_b = self.root / "wctx-home-b"
        state_b = ConsoleState(config_dir=cfg_b, client_home=home_b)
        srv_b = create_console_server(state_b, host="127.0.0.1", port=0)
        t_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
        t_b.start()
        base_b = f"http://127.0.0.1:{srv_b.server_address[1]}"
        try:
            with urllib.request.urlopen(f"{base_b}/", timeout=5) as r_html:
                m_csrf = re.search(r'"csrfToken":\s*"([^"]+)"', r_html.read().decode("utf-8"))
                assert m_csrf is not None
                csrf_b = m_csrf.group(1)

            def api_b(path: str, payload: dict | None = None) -> dict:
                hdrs = {"X-WCTX-CSRF": csrf_b, "Accept": "application/json"}
                data = None
                method = "GET"
                if payload is not None:
                    method = "POST"
                    hdrs["Content-Type"] = "application/json"
                    data = json.dumps(payload).encode("utf-8")
                req = urllib.request.Request(f"{base_b}{path}", data=data, headers=hdrs, method=method)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            # B also has its own local personal vault
            my_notes = self.root / "comp-b-personal"
            my_notes.mkdir(parents=True)
            (my_notes / "个人备忘.md").write_text("# 个人备忘\n\n周四下午牙医预约。\n", encoding="utf-8")
            api_b("/api/vaults/onboard", {"path": str(my_notes), "vault_id": "wiki-personal", "name": "个人笔记", "layout": "zh"})

            # B probes A's gateway with just address + token
            probed = api_b("/api/remotes/probe", {"gateway_url": comp_a_lan_url, "token": bob_token})
            self.assertEqual(probed["uid"], "bob-macbook")
            self.assertEqual([v["remote_vault_id"] for v in probed["vaults"]], ["wiki-team"])

            # B clicks "立即连接并自动配置" (sync_clients=True) — ZERO config snippet copy-paste!
            conn = api_b("/api/remotes/connect", {
                "gateway_url": comp_a_lan_url,
                "token": bob_token,
                "sync_clients": True,
            })
            self.assertEqual(len(conn["connected_vaults"]), 1)
            self.assertEqual(len(conn["client_sync"]), 6)

            # Overview on B shows both local + remote vaults, all 6 installed clients "synced", and never leaks raw token
            ov_b = api_b("/api/overview")
            ov_raw_str = json.dumps(ov_b, ensure_ascii=False)
            self.assertNotIn(bob_token, ov_raw_str)
            by_id = {v["id"]: v for v in ov_b["vaults"]}
            self.assertEqual(by_id["wiki-personal"]["kind"], "local")
            self.assertEqual(by_id["wiki-team"]["kind"], "remote")
            self.assertTrue(by_id["wiki-team"]["ready"])
            installed_clients = [c for c in ov_b["clients"] if c["installed"]]
            self.assertEqual(len(installed_clients), 6)
            for c in installed_clients:
                self.assertEqual(c["sync_status"], "synced", f"Client {c['id']} not synced: {c}")
                self.assertEqual(c["matched_count"], 2)

            # Verify hybrid configs written on Computer B:
            # WorkBuddy: wiki-personal -> stdio, wiki-team -> streamable-http with Bearer token
            wb_b = json.loads((home_b / ".workbuddy" / "mcp.json").read_text(encoding="utf-8"))
            self.assertEqual(wb_b["mcpServers"]["wiki-personal"]["type"], "stdio")
            self.assertEqual(wb_b["mcpServers"]["wiki-team"]["type"], "streamable-http")
            self.assertEqual(wb_b["mcpServers"]["wiki-team"]["url"], f"http://127.0.0.1:{lan_status['port']}/mcp/wiki-team")

            # DSH: wiki-personal -> serve, wiki-team -> bridge with WCTX_TOKEN in env (not leaked in args)
            dsh_b = (home_b / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
            self.assertIn("serverName: 'wiki-personal'", dsh_b)
            self.assertIn("serverName: 'wiki-team'", dsh_b)
            self.assertIn("WCTX_TOKEN:", dsh_b)

            # B tests querying A's remote vault right inside B's UI playground (ACL enforced by A!)
            q_pub = api_b("/api/vaults/query", {"vault_id": "wiki-team", "question": "生产集群有多少台 GPU 推理节点？"})
            self.assertIn("18 台", q_pub["context_markdown"])
            q_sec = api_b("/api/vaults/query", {"vault_id": "wiki-team", "question": "核心研发年终总包是多少？"})
            self.assertNotIn("900 万", q_sec["context_markdown"])

            # Local gateway map on B only includes B's own local vault, never re-exporting A's remote vault
            vmap_b, _ = load_console_vault_map(cfg_b)
            self.assertEqual(list(vmap_b.keys()), ["wiki-personal"])

            # CLI `wctx remote list` works cleanly on B
            self.assertEqual(cli_main(["remote", "list", "--config-dir", str(cfg_b)]), 0)
        finally:
            srv_b.shutdown()
            srv_b.server_close()
            state_b.close()
            self._api("/api/lan-gateway/stop", {})

    def test_rename_vault_id_updates_tokens_and_clients(self) -> None:
        raw_dir = self.root / "研发规范"
        raw_dir.mkdir(parents=True)
        (raw_dir / "架构.md").write_text("# 架构\n\n采用无状态边缘网关。\n", encoding="utf-8")

        # Auto-slugify Chinese folder name -> defaults to "wiki"
        onb = self._api("/api/vaults/onboard", {"path": str(raw_dir), "name": "研发规范", "layout": "zh"})
        self.assertEqual(onb["vault_id"], "wiki")

        # Suppose a legacy vault had id "kb-legacy"; rename it to "wiki-eng" and verify token + client sync
        legacy_dir = self.root / "legacy"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "doc.md").write_text("# Legacy\n\nV1 spec.\n", encoding="utf-8")
        self._api("/api/vaults/onboard", {"path": str(legacy_dir), "vault_id": "kb-legacy", "name": "Legacy", "layout": "en"})
        self._api("/api/tokens/create", {"uid": "alice", "groups": ["reader"], "allowed_vaults": ["kb-legacy"]})
        self._api("/api/clients/sync", {"client_ids": ["claude", "dsh"]})

        ren = self._api("/api/vaults/rename", {"old_id": "kb-legacy", "new_id": "wiki-eng", "sync_clients": True})
        self.assertEqual(ren["new_id"], "wiki-eng")

        tokens_after = self._api("/api/overview")["tokens"]
        alice_tok = next(t for t in tokens_after if t["uid"] == "alice")
        self.assertEqual(alice_tok["allowed_vaults"], ["wiki-eng"])

        claude_cfg = json.loads((self.fake_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("wiki-eng", claude_cfg["mcpServers"])
        self.assertNotIn("kb-legacy", claude_cfg["mcpServers"])

    def test_mainstream_agent_discovery_formats_and_disconnect(self) -> None:
        # 1. Seed diverse mainstream agent configs inside self.fake_home (including JSONC comments + trailing comma)
        if sys.platform == "darwin":
            app_sup = self.fake_home / "Library" / "Application Support"
        elif sys.platform.startswith("win"):
            app_sup = self.fake_home / "AppData" / "Roaming"
        else:
            app_sup = self.fake_home / ".config"

        # VS Code (`servers` root key + JSONC // comment + trailing comma)
        vsc_dir = app_sup / "Code" / "User"
        vsc_dir.mkdir(parents=True, exist_ok=True)
        (vsc_dir / "mcp.json").write_text(
            '{\n'
            '  // Existing MCP server with URL literal inside string\n'
            '  "servers": {\n'
            '    "github": { "type": "http", "url": "https://api.githubcopilot.com/mcp/" },\n'
            '  },\n'
            '}\n',
            encoding="utf-8",
        )
        # Windsurf (`serverUrl` for HTTP)
        ws_dir = self.fake_home / ".codeium" / "windsurf"
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]}}}),
            encoding="utf-8",
        )
        # OpenCode (`mcp` root key, list `command`, `type: local` / `remote`)
        oc_dir = self.fake_home / ".config" / "opencode"
        oc_dir.mkdir(parents=True, exist_ok=True)
        (oc_dir / "opencode.json").write_text(
            json.dumps({"mcp": {"pencil": {"type": "local", "command": ["npx", "pencil"], "enabled": True}}}),
            encoding="utf-8",
        )
        # Zed (`context_servers` root key + JSONC comment)
        zed_dir = (app_sup / "Zed") if sys.platform.startswith("win") else (self.fake_home / ".config" / "zed")
        zed_dir.mkdir(parents=True, exist_ok=True)
        (zed_dir / "settings.json").write_text(
            '{\n  // Zed user settings\n  "theme": "One Dark",\n  "context_servers": {\n    "postgres": { "command": "npx", "args": ["pg-mcp"] }\n  }\n}\n',
            encoding="utf-8",
        )
        # Qwen Code (`~/.qwen/settings.json`), Kimi CLI, Kiro, Claude Desktop, LM Studio
        (self.fake_home / ".qwen").mkdir(parents=True, exist_ok=True)
        (self.fake_home / ".qwen" / "settings.json").write_text(
            json.dumps({"general": {"vim": False}, "mcpServers": {"pencil": {"command": "pencil"}}}),
            encoding="utf-8",
        )
        (self.fake_home / ".kimi-code").mkdir(parents=True, exist_ok=True)
        (self.fake_home / ".kimi-code" / "mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
        (self.fake_home / ".kiro" / "settings").mkdir(parents=True, exist_ok=True)
        (self.fake_home / ".kiro" / "settings" / "mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
        (app_sup / "Claude").mkdir(parents=True, exist_ok=True)
        (app_sup / "Claude" / "claude_desktop_config.json").write_text('{"mcpServers": {}}', encoding="utf-8")
        (self.fake_home / ".lmstudio").mkdir(parents=True, exist_ok=True)
        (self.fake_home / ".lmstudio" / "mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")

        # Skills-only decoy directories MUST NOT trigger false installation positives
        (self.fake_home / ".roo" / "skills").mkdir(parents=True, exist_ok=True)
        (self.fake_home / ".trae" / "skills").mkdir(parents=True, exist_ok=True)

        # 2. Prepare 1 vault and scan all supported mainstream agents
        docs_dir = self.root / "agent-scan-vault"
        docs_dir.mkdir(parents=True)
        (docs_dir / "spec.md").write_text("# 架构规范\n\n服务间通过 HTTPS 通信。\n", encoding="utf-8")
        self._api("/api/vaults/onboard", {"path": str(docs_dir), "vault_id": "wiki-core", "name": "核心规范", "layout": "zh"})

        scan = self._api("/api/clients/scan")
        self.assertGreaterEqual(scan["total_supported"], 18)
        by_id = {c["id"]: c for c in scan["clients"]}
        self.assertNotIn("gemini-cli", by_id)
        for expected_installed in ("vscode", "windsurf", "opencode", "zed", "qwen-code", "kimi", "kiro", "claude-desktop", "lmstudio"):
            self.assertTrue(by_id[expected_installed]["installed"], f"{expected_installed} should be detected")
        self.assertFalse(by_id["roo-code"]["installed"], "skills-only ~/.roo/skills must not trigger roo-code")
        self.assertFalse(by_id["trae"]["installed"], "skills-only ~/.trae/skills must not trigger trae")
        self.assertEqual(by_id["vscode"]["other_mcp_count"], 1)
        self.assertEqual(by_id["opencode"]["other_mcp_count"], 1)
        self.assertEqual(by_id["zed"]["other_mcp_count"], 1)

        # 3. Sync stdio configs into the diverse schemas & verify lossless preservation
        sync_targets = ["vscode", "windsurf", "opencode", "zed", "qwen-code", "kimi", "lmstudio"]
        sync_res = self._api("/api/clients/sync", {
            "client_ids": sync_targets,
            "mode": "stdio",
            "vault_ids": ["wiki-core"],
        })
        self.assertEqual(len(sync_res["results"]), len(sync_targets))

        vsc_cfg = json.loads((vsc_dir / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("github", vsc_cfg["servers"])
        self.assertEqual(vsc_cfg["servers"]["wiki-core"]["type"], "stdio")

        oc_cfg = json.loads((oc_dir / "opencode.json").read_text(encoding="utf-8"))
        self.assertIn("pencil", oc_cfg["mcp"])
        self.assertEqual(oc_cfg["mcp"]["wiki-core"]["type"], "local")
        self.assertIsInstance(oc_cfg["mcp"]["wiki-core"]["command"], list)
        self.assertTrue(oc_cfg["mcp"]["wiki-core"]["enabled"])

        zed_cfg = json.loads((zed_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(zed_cfg["theme"], "One Dark")
        self.assertIn("postgres", zed_cfg["context_servers"])
        self.assertIn("wiki-core", zed_cfg["context_servers"])

        # 4. Verify schema-specific HTTP snippets via /api/clients/preview
        p_ws = self._api("/api/clients/preview", {
            "client_id": "windsurf",
            "mode": "http",
            "vault_ids": ["wiki-core"],
            "gateway_url": "https://kb.example.com",
            "token": "wctx_demo_tok",
        })
        self.assertEqual(json.loads(p_ws["snippet"])["mcpServers"]["wiki-core"]["serverUrl"], "https://kb.example.com/mcp/wiki-core")

        p_qwen = self._api("/api/clients/preview", {
            "client_id": "qwen-code",
            "mode": "http",
            "vault_ids": ["wiki-core"],
            "gateway_url": "https://kb.example.com",
            "token": "wctx_demo_tok",
        })
        self.assertEqual(json.loads(p_qwen["snippet"])["mcpServers"]["wiki-core"]["httpUrl"], "https://kb.example.com/mcp/wiki-core")

        p_oc = self._api("/api/clients/preview", {
            "client_id": "opencode",
            "mode": "http",
            "vault_ids": ["wiki-core"],
            "gateway_url": "https://kb.example.com",
            "token": "wctx_demo_tok",
        })
        oc_http = json.loads(p_oc["snippet"])["mcp"]["wiki-core"]
        self.assertEqual(oc_http["type"], "remote")
        self.assertEqual(oc_http["url"], "https://kb.example.com/mcp/wiki-core")

        # 5. Re-scan must count matched wiki-core across synced diverse clients
        scan_after = self._api("/api/clients/scan")
        after_by_id = {c["id"]: c for c in scan_after["clients"]}
        for cid in sync_targets:
            self.assertEqual(after_by_id[cid]["sync_status"], "synced", f"{cid} not synced after write")
            self.assertEqual(after_by_id[cid]["matched_count"], 1)

        # 6. Disconnect opencode & vscode -> removes wiki-core, preserves unrelated MCPs AND preserves Magpie!
        disc = self._api("/api/clients/disconnect", {"client_ids": ["opencode", "vscode"]})
        self.assertEqual(len(disc["results"]), 2)
        oc_after_disc = json.loads((oc_dir / "opencode.json").read_text(encoding="utf-8"))
        self.assertIn("pencil", oc_after_disc["mcp"])
        self.assertNotIn("wiki-core", oc_after_disc["mcp"])
        vsc_after_disc = json.loads((vsc_dir / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("github", vsc_after_disc["servers"])
        self.assertNotIn("wiki-core", vsc_after_disc["servers"])
        magpie_after_disc = json.loads((self.fake_home / ".config" / "magpie" / "library.json").read_text(encoding="utf-8"))
        self.assertIn("wiki-core", [m["name"] for m in magpie_after_disc["mcp"]])

    def test_remote_admin_same_origin_post_and_keepalive_close_on_403(self):
        import http.client

        remote_srv = create_console_server(self.state, host="0.0.0.0", port=0, allow_remote_admin=True)
        remote_port = remote_srv.server_address[1]
        remote_thread = threading.Thread(target=remote_srv.serve_forever, daemon=True)
        remote_thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{remote_port}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
            m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
            assert m is not None
            remote_csrf = m.group(1)

            body = json.dumps({"path": str(self.root)}).encode("utf-8")
            host_hdr = f"10.10.10.90:{remote_port}"

            # 1. Same-origin remote POST succeeds when Host and Origin match
            conn = http.client.HTTPConnection("127.0.0.1", remote_port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/fs/inspect",
                    body=body,
                    headers={
                        "Host": host_hdr,
                        "Origin": f"http://{host_hdr}",
                        "Content-Type": "application/json",
                        "X-WCTX-CSRF": remote_csrf,
                    },
                )
                r_ok = conn.getresponse()
                ok_data = json.loads(r_ok.read().decode("utf-8"))
                self.assertEqual(r_ok.status, 200)
                self.assertIn("kind", ok_data)
            finally:
                conn.close()

            # 2. Cross-origin POST returns 403 and closes keep-alive socket so unread body cannot desync next request
            conn2 = http.client.HTTPConnection("127.0.0.1", remote_port, timeout=5)
            try:
                conn2.request(
                    "POST",
                    "/api/fs/inspect",
                    body=body,
                    headers={
                        "Host": host_hdr,
                        "Origin": "http://evil.example",
                        "Content-Type": "application/json",
                        "X-WCTX-CSRF": remote_csrf,
                    },
                )
                r_err = conn2.getresponse()
                err_data = json.loads(r_err.read().decode("utf-8"))
                self.assertEqual(r_err.status, 403)
                self.assertEqual(err_data.get("error"), "Cross-origin admin request blocked")
                self.assertEqual((r_err.getheader("Connection") or "").lower(), "close")
            finally:
                conn2.close()
        finally:
            remote_srv.shutdown()
            remote_srv.server_close()

    def test_managed_default_onboarding_dedup_mount_relink_and_safe_remove(self):
        import shutil

        # 1. Plain documents folder onboarded with DEFAULT storage_mode ("auto" -> "managed")
        raw_dir = self.root / "量化课程资料"
        (raw_dir / "因子库").mkdir(parents=True)
        (raw_dir / "因子库" / "动量策略.md").write_text(
            "# 动量策略\n\n夏普比率目标 2.4，最大回撤限制 8%。\n", encoding="utf-8"
        )
        orig_snapshot = sorted(p.relative_to(raw_dir).as_posix() for p in raw_dir.rglob("*"))

        insp = self._api("/api/fs/inspect", {"path": str(raw_dir)})
        self.assertEqual(insp["kind"], "raw_documents_folder")
        self.assertEqual(insp["recommended_storage_mode"], "managed")
        self.assertEqual(insp["file_count"], 1)

        ob = self._api("/api/vaults/onboard", {
            "path": str(raw_dir),
            "vault_id": "wiki-quant",
            "name": "量化资料",
            "layout": "zh",
        })
        self.assertEqual(ob["vault_id"], "wiki-quant")
        self.assertEqual(ob["storage_mode"], "managed")
        ws_path = Path(ob["workspace_path"])
        self.assertTrue(ws_path.is_dir())
        self.assertIn(self.cfg_dir.resolve(), ws_path.parents)
        # Original folder MUST remain 100% untouched!
        self.assertEqual(sorted(p.relative_to(raw_dir).as_posix() for p in raw_dir.rglob("*")), orig_snapshot)
        self.assertFalse((raw_dir / "vault.json").exists())
        self.assertFalse((raw_dir / "史料").exists())

        # 2. Re-onboarding the exact same raw_dir must deduplicate (no duplicate vault or workspace!)
        ob_dup = self._api("/api/vaults/onboard", {"path": str(raw_dir), "name": "量化资料"})
        self.assertEqual(ob_dup["vault_id"], "wiki-quant")
        self.assertEqual(ob_dup["onboard_mode"], "already_registered")
        ov = self._api("/api/overview")
        self.assertEqual(len([v for v in ov["vaults"] if v["id"] == "wiki-quant"]), 1)
        self.assertEqual(Path(ov["vaults_dir"]).resolve(), (self.cfg_dir / "vaults").resolve())
        qv = next(v for v in ov["vaults"] if v["id"] == "wiki-quant")
        self.assertEqual(qv["storage_mode"], "managed")
        self.assertEqual(Path(qv["sources_path"]).resolve(), raw_dir.resolve())
        self.assertTrue(qv["source_available"])
        self.assertTrue(any(n["name"] == "因子库" for n in qv["folder_tree"]))

        # 3. Zero-copy mount a second external folder via /api/vaults/mount-folder
        extra_dir = self.root / "额外研报"
        (extra_dir / "宏观").mkdir(parents=True)
        (extra_dir / "宏观" / "利率分析.md").write_text(
            "# 利率分析\n\n十年期国债收益率中枢为 2.35%。\n", encoding="utf-8"
        )
        mnt = self._api("/api/vaults/mount-folder", {
            "vault_id": "wiki-quant",
            "external_folder": str(extra_dir),
            "mount_name": "研报",
        })
        self.assertTrue(mnt["mounted"])
        self.assertEqual(mnt["mount_name"], "研报")
        self.assertEqual(sorted(p.relative_to(raw_dir).as_posix() for p in raw_dir.rglob("*")), orig_snapshot)

        q_mnt = self._api("/api/vaults/query", {"vault_id": "wiki-quant", "question": "十年期国债收益率中枢"})
        self.assertIn("2.35%", q_mnt["context_markdown"])
        ov_mnt = self._api("/api/overview")
        qv_mnt = next(v for v in ov_mnt["vaults"] if v["id"] == "wiki-quant")
        self.assertEqual(len(qv_mnt["source_mounts"]), 1)
        self.assertTrue(any(n["name"] == "研报" and n.get("mounted") for n in qv_mnt["folder_tree"]))

        # 4. Move primary folder -> offline detected -> relink restores online with 0 re-extraction!
        moved_dir = self.root / "量化课程资料-已移动"
        shutil.move(str(raw_dir), str(moved_dir))
        ov_off = self._api("/api/overview")
        qv_off = next(v for v in ov_off["vaults"] if v["id"] == "wiki-quant")
        self.assertFalse(qv_off["source_available"])
        self.assertIn("不可访问", qv_off.get("online_error", ""))

        rel = self._api("/api/vaults/relink", {
            "vault_id": "wiki-quant",
            "new_source_dir": str(moved_dir),
        })
        self.assertEqual(Path(rel["new_path"]).resolve(), moved_dir.resolve())
        self.assertEqual(rel["sync"]["converted"], 0)
        ov_back = self._api("/api/overview")
        qv_back = next(v for v in ov_back["vaults"] if v["id"] == "wiki-quant")
        self.assertTrue(qv_back["source_available"])

        # 5. Unmount extra folder -> original extra_dir stays untouched
        umnt = self._api("/api/vaults/unmount-folder", {"vault_id": "wiki-quant", "mount_name": "研报"})
        self.assertTrue(umnt["unmounted"])
        self.assertTrue((extra_dir / "宏观" / "利率分析.md").is_file())

        # 6. Safe remove with cleanup_workspace=True archives curated Wiki to .trash, removes cache, NEVER touches moved_dir!
        (ws_path / "知识库" / "策略精选.md").write_text("# 策略精选\n\n人工精修内容。\n", encoding="utf-8")
        rem = self._api("/api/vaults/remove", {"vault_id": "wiki-quant", "cleanup_workspace": True})
        self.assertTrue(rem["removed"])
        self.assertTrue(rem["workspace_cleaned"])
        archived = Path(rem["archived_to"])
        self.assertTrue(archived.is_dir())
        self.assertIn((self.cfg_dir / ".trash").resolve(), archived.parents)
        self.assertTrue((archived / "知识库" / "策略精选.md").is_file())
        self.assertFalse((archived / "史料_md").exists())
        self.assertTrue((moved_dir / "因子库" / "动量策略.md").is_file())

    def test_split_process_standalone_gateway_pairing_and_daemon_fallback(self):
        v_dir = self.root / "split-vault"
        init_vault(v_dir, name="SplitKB", layout="zh")
        (v_dir / "史料" / "readme.md").write_text("# 联调规范\n\n共享网关端口 8090。\n", encoding="utf-8")
        sync_vault(v_dir)
        ob = self._api("/api/vaults/onboard", {"path": str(v_dir), "vault_id": "wiki-split", "name": "SplitKB"})
        self.assertEqual(ob["vault_id"], "wiki-split")

        v_other = self.root / "split-other-vault"
        init_vault(v_other, name="OtherKB", layout="zh")
        (v_other / "史料" / "other.md").write_text("# 其他库\n\n仅授权给管理员。\n", encoding="utf-8")
        sync_vault(v_other)
        self._api("/api/vaults/onboard", {"path": str(v_other), "vault_id": "wiki-restricted", "name": "OtherKB"})

        vmap, default_tok_file = load_console_vault_map(self.cfg_dir)
        reg = TokenRegistry(token_file=default_tok_file)
        gw_ctx = build_standalone_gateway_context(self.cfg_dir, token_file=default_tok_file, registry=reg)
        gw = MultiVaultGateway(
            vmap,
            tokens=reg,
            telemetry=gw_ctx["telemetry"],
            instance_id=gw_ctx["instance_id"],
            fp=gw_ctx["fp"],
            on_redeem_pairing=gw_ctx["on_redeem_pairing"],
        )
        gw_srv = create_http_server(gw, host="127.0.0.1", port=0, allow_zero_tokens=True)
        gw_port = gw_srv.server_address[1]
        gw_thread = threading.Thread(target=gw_srv.serve_forever, daemon=True)
        gw_thread.start()

        consumer_cfg = self.root / "consumer-home"
        consumer_home = self.root / "consumer-user-home"
        consumer_home.mkdir()
        consumer_state = ConsoleState(config_dir=consumer_cfg, client_home=consumer_home, enable_watcher=False)
        try:
            # 1. Standalone gateway /healthz exposes shared instance_id + fp
            with urllib.request.urlopen(f"http://127.0.0.1:{gw_port}/healthz", timeout=3) as resp:
                hz = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(hz.get("instance_id"), self.state.instance_id)
            self.assertEqual(hz.get("fp"), self.state.fp)

            # 2. Ticket created in UI ConsoleState is stored in pairing_tickets.json and redeemed by standalone gateway
            ticket1 = self.state.pairing.create_pairing_code(
                host_label="split-host",
                instance_id=self.state.instance_id,
                fp=self.state.fp,
                urls=[f"http://127.0.0.1:{gw_port}"],
                allowed_vaults=["wiki-split"],
                groups=["reader"],
                allow_loopback=True,
            )
            best_url, _ = probe_verified_pairing_endpoint(
                [f"http://127.0.0.1:{gw_port}"],
                expected_instance_id=self.state.instance_id,
                expected_fp=self.state.fp,
            )
            self.assertEqual(best_url, f"http://127.0.0.1:{gw_port}")

            conn1 = consumer_state.connect_with_pairing_code(
                code=ticket1["code"],
                client_label="MacBook Test",
                allow_loopback=True,
            )
            self.assertEqual(conn1["instance_id"], self.state.instance_id)
            self.assertEqual(len(conn1["connected_vaults"]), 1)

            # Unconfigured ACL (`acl == {}`) allows paired `reader` tokens full read in their `allowed_vaults`
            paired_tok = consumer_state.get_remote_token(conn1["connected_vaults"][0]["id"])
            self.assertTrue(paired_tok.startswith("wctx_"))

            # 2b. `wctx remote pair <code>` CLI + `wctx bridge --vault` token resolution (AI self-install path)
            from wiki_context import cli as wctx_cli

            cli_cfg = self.root / "cli-consumer-home"
            ticket_cli = self.state.pairing.create_pairing_code(
                host_label="split-host",
                instance_id=self.state.instance_id,
                fp=self.state.fp,
                urls=[f"http://127.0.0.1:{gw_port}"],
                allowed_vaults=["wiki-split"],
                groups=["reader"],
                allow_loopback=True,
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wctx_cli.main([
                    "remote", "pair", ticket_cli["code"],
                    "--config-dir", str(cli_cfg), "--label", "Agent Box",
                    "--allow-loopback", "--no-sync-clients",
                ])
            self.assertEqual(rc, 0)
            pair_out = json.loads(buf.getvalue())
            self.assertNotIn("token", pair_out)
            cli_vid = pair_out["connected_vaults"][0]["id"]
            br_url, br_tok = wctx_cli._resolve_remote_bridge_target(cli_vid, str(cli_cfg))
            self.assertEqual(br_url, f"http://127.0.0.1:{gw_port}/mcp/wiki-split")
            self.assertTrue(br_tok.startswith("wctx_"))
            # Single-use: replaying the same code must fail
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    wctx_cli.main([
                        "remote", "pair", ticket_cli["code"],
                        "--config-dir", str(cli_cfg), "--allow-loopback", "--no-sync-clients",
                    ]),
                    2,
                )

            mcp_hdrs = {"Authorization": f"Bearer {paired_tok}", "Content-Type": "application/json"}

            def _mcp_tool(vault_id: str, tool_name: str, args: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{gw_port}/mcp/{vault_id}",
                    data=json.dumps({
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": args},
                    }).encode("utf-8"),
                    headers=mcp_hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r_mcp:
                    return json.loads(r_mcp.read().decode("utf-8"))

            wl_open = json.loads(_mcp_tool("wiki-split", "wiki_list", {})["result"]["content"][0]["text"])
            self.assertEqual(wl_open["count"], 1)
            self.assertEqual([d["source"] for d in wl_open["docs"]], ["史料/readme.md"])
            wc_open = _mcp_tool("wiki-split", "wiki_context", {"question": "共享网关端口是多少"})["result"]["content"][0]["text"]
            self.assertIn("8090", wc_open)

            # Unauthorized vault still blocked with HTTP 403 even when `acl == {}`
            with self.assertRaises(urllib.error.HTTPError) as unauth_v_err:
                _mcp_tool("wiki-restricted", "wiki_list", {})
            unauth_v_err.exception.close()
            self.assertEqual(unauth_v_err.exception.code, 403)

            # Hot-reload transition: once any folder ACL rule is configured (`staff` only), `reader` becomes fail-closed
            time.sleep(0.02)
            self._api("/api/acl/save", {"acl": {"staff": {"allow": ["**"], "deny": []}}})
            wl_restricted = json.loads(_mcp_tool("wiki-split", "wiki_list", {})["result"]["content"][0]["text"])
            self.assertEqual(wl_restricted["count"], 0)
            wc_restricted = _mcp_tool("wiki-split", "wiki_context", {"question": "共享网关端口是多少"})["result"]["content"][0]["text"]
            self.assertNotIn("8090", wc_restricted)

            # Single-use: replaying the same pairing code must fail
            with self.assertRaises(ValueError):
                consumer_state.connect_with_pairing_code(code=ticket1["code"], allow_loopback=True)

            # 3. Live-daemon fallback: if a pre-upgrade `wctx ui` daemon holds a ticket only in RAM,
            # standalone gateway forwards `/v1/pair/exchange` to `daemon.json` loopback port and reloads tokens
            write_daemon_info(
                self.cfg_dir,
                port=self.port,
                mode="console",
                gateway_port=gw_port,
                instance_id=self.state.instance_id,
            )
            orig_pairing = self.state.pairing
            try:
                self.state.pairing = PairingManager()  # memory-only simulation
                ticket2 = self.state.pairing.create_pairing_code(
                    host_label="split-host",
                    instance_id=self.state.instance_id,
                    fp=self.state.fp,
                    urls=[f"http://127.0.0.1:{gw_port}"],
                    allowed_vaults=["wiki-split"],
                    groups=["reader"],
                    allow_loopback=True,
                )
                req = urllib.request.Request(
                    f"http://127.0.0.1:{gw_port}/v1/pair/exchange",
                    data=json.dumps({
                        "otp_id": ticket2["otp_id"],
                        "otp_secret": json.loads(
                            __import__("base64").urlsafe_b64decode(
                                ticket2["code"][len("wctx1_"):] + "=" * (-len(ticket2["code"][len("wctx1_"):]) % 4)
                            ).decode("utf-8")
                        )["otp_secret"],
                        "client_label": "Daemon Fallback Client",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=4) as r_ex:
                    ex_data = json.loads(r_ex.read().decode("utf-8"))
                self.assertTrue(ex_data["token"].startswith("wctx_"))
                req_who = urllib.request.Request(
                    f"http://127.0.0.1:{gw_port}/v1/whoami",
                    headers={"Authorization": f"Bearer {ex_data['token']}"},
                )
                with urllib.request.urlopen(req_who, timeout=3) as r_who:
                    who_data = json.loads(r_who.read().decode("utf-8"))
                self.assertIn("daemon-fallback-client", who_data["uid"])
            finally:
                self.state.pairing = orig_pairing
        finally:
            consumer_state.close()
            gw_srv.shutdown()
            gw_srv.server_close()
            gw.close()
            gw_ctx["telemetry"].close()

    def test_remote_vault_update_token_syncs_clients_and_test_endpoint(self) -> None:
        raw_dir = self.root / "remote-src-update"
        raw_dir.mkdir(parents=True)
        (raw_dir / "标准.md").write_text("# 接触网标准\n\n导高范围 4000~5700mm。\n", encoding="utf-8")
        self._api("/api/vaults/onboard", {"path": str(raw_dir), "vault_id": "wiki-srv", "name": "远端主库", "layout": "zh"})

        tok1 = self._api("/api/tokens/create", {
            "uid": "alice",
            "label": "Alice v1",
            "groups": ["reader"],
            "allowed_vaults": ["wiki-srv"],
        })
        tok1_id = tok1["record"]["id"]
        tok1_secret = tok1["token"]
        lan_info = self._api("/api/lan-gateway/start", {"host": "127.0.0.1", "port": 0})
        gw_url = f"http://127.0.0.1:{lan_info['port']}"

        home_b = self.root / "home-b-upd"
        home_b.mkdir(parents=True)
        (home_b / ".claude.json").write_text("{}", encoding="utf-8")
        cfg_b = self.root / "cfg-b-upd"
        state_b = ConsoleState(config_dir=cfg_b, client_home=home_b)
        srv_b = create_console_server(state_b, host="127.0.0.1", port=0)
        threading.Thread(target=srv_b.serve_forever, daemon=True).start()
        base_b = f"http://127.0.0.1:{srv_b.server_address[1]}"
        try:
            with urllib.request.urlopen(f"{base_b}/", timeout=5) as r_html:
                m_csrf = re.search(r'"csrfToken":\s*"([^"]+)"', r_html.read().decode("utf-8"))
                assert m_csrf is not None
                csrf_b = m_csrf.group(1)

            def api_b(path: str, payload: dict | None = None) -> tuple[int, dict]:
                hdrs = {"X-WCTX-CSRF": csrf_b, "Accept": "application/json"}
                data = None
                method = "GET"
                if payload is not None:
                    method = "POST"
                    hdrs["Content-Type"] = "application/json"
                    data = json.dumps(payload).encode("utf-8")
                req = urllib.request.Request(f"{base_b}{path}", data=data, headers=hdrs, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    try:
                        return err.code, json.loads(err.read().decode("utf-8"))
                    finally:
                        err.close()

            # B has a local vault + connected remote vault
            local_dir = self.root / "b-local-upd"
            local_dir.mkdir(parents=True)
            (local_dir / "笔记.md").write_text("# 个人笔记\n\n本地库保留。\n", encoding="utf-8")
            st_c, _ = api_b("/api/vaults/onboard", {"path": str(local_dir), "vault_id": "wiki-local", "name": "本地库", "layout": "zh"})
            self.assertEqual(st_c, 200)
            st_c, _ = api_b("/api/remotes/connect", {"gateway_url": gw_url, "token": tok1_secret, "sync_clients": True})
            self.assertEqual(st_c, 200)

            # 1) /api/remotes/test returns ok=True initially
            st_c, t_ok = api_b("/api/remotes/test", {"vault_id": "wiki-srv"})
            self.assertEqual(st_c, 200)
            self.assertTrue(t_ok["ok"])
            self.assertEqual(t_ok["uid"], "alice")

            # 2) Rotate token on gateway -> /api/remotes/test immediately catches 401
            rot = self._api("/api/tokens/rotate", {"id": tok1_id})
            tok2_secret = rot["token"]
            self.assertNotEqual(tok1_secret, tok2_secret)
            st_c, t_fail = api_b("/api/remotes/test", {"vault_id": "wiki-srv"})
            self.assertEqual(st_c, 200)
            self.assertFalse(t_fail["ok"])
            self.assertIn("401", t_fail["error"])

            # 3) Updating with an invalid token fails cleanly without corrupting stored credentials
            st_bad, _ = api_b("/api/remotes/update", {"vault_id": "wiki-srv", "token": "wctx_invalid_999"})
            self.assertEqual(st_bad, 400)
            self.assertEqual(state_b.get_remote_token("wiki-srv"), tok1_secret)

            # 4) Updating with new valid token updates credential, cache, overview, AND client config while preserving local vault
            st_ok, upd = api_b("/api/remotes/update", {
                "vault_id": "wiki-srv",
                "gateway_url": gw_url,
                "token": tok2_secret,
                "sync_clients": True,
            })
            self.assertEqual(st_ok, 200)
            self.assertEqual(upd["uid"], "alice")
            self.assertEqual(state_b.get_remote_token("wiki-srv"), tok2_secret)

            _, ov_b = api_b("/api/overview")
            srv_info = next(v for v in ov_b["vaults"] if v["id"] == "wiki-srv")
            self.assertTrue(srv_info["ready"])
            self.assertEqual(srv_info["online_error"], "")

            claude_cfg = json.loads((home_b / ".claude.json").read_text(encoding="utf-8"))
            self.assertIn("wiki-local", claude_cfg["mcpServers"])
            self.assertIn("wiki-srv", claude_cfg["mcpServers"])
            self.assertEqual(claude_cfg["mcpServers"]["wiki-srv"]["headers"]["Authorization"], f"Bearer {tok2_secret}")
        finally:
            srv_b.shutdown()
            srv_b.server_close()
            state_b.close()
            self._api("/api/lan-gateway/stop", {})

    def test_gemini_desktop_detection_and_macos_sandbox_safe_command(self) -> None:
        import os
        from unittest.mock import patch
        from wiki_context.clients import (
            _is_macos_sandbox_exec_path,
            _unwrap_posix_wctx_shim,
            inspect_all_clients,
            resolve_wctx_command,
            sync_client_mcp_config,
        )

        home = self.root / "gemini-desktop-home"
        (home / "Library" / "Application Support" / "com.google.GeminiMacOS").mkdir(parents=True)
        (home / ".claude.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")

        real_dir = self.root / "app" / "wiki-context.app" / "Contents" / "Resources" / "resources" / "engine"
        real_dir.mkdir(parents=True)
        real_bin = real_dir / "wctx"
        real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        real_bin.chmod(0o755)

        shim_dir = self.root / "local-bin"
        shim_dir.mkdir(parents=True)
        shim_path = shim_dir / "wctx"
        shim_path.write_text(f"#!/bin/sh\nexec '{real_bin}' \"$@\"\n", encoding="utf-8")
        shim_path.chmod(0o755)

        fake_opt = (self.root / "fake-opt").resolve()
        fake_py = fake_opt / "python3"
        fake_py.parent.mkdir(parents=True)
        fake_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_py.chmod(0o755)
        fake_hb_wctx = fake_opt / "homebrew" / "bin" / "wctx"
        fake_hb_wctx.parent.mkdir(parents=True)
        fake_hb_wctx.write_text(f"#!{fake_py}\nprint('ok')\n", encoding="utf-8")
        fake_hb_wctx.chmod(0o755)

        fake_bad_opt_shim = fake_opt / "usr-local-shim-wctx"
        fake_bad_opt_shim.write_text(f"#!/bin/sh\nexec '{real_bin}' \"$@\"\n", encoding="utf-8")
        fake_bad_opt_shim.chmod(0o755)

        if os.name != "nt":
            self.assertEqual(_unwrap_posix_wctx_shim(shim_path), str(real_bin.resolve()))
            self.assertIsNone(_unwrap_posix_wctx_shim(real_bin))

        with (
            patch("wiki_context.clients.sys.platform", "darwin"),
            patch("wiki_context.clients._MACOS_SANDBOX_EXEC_PREFIXES", (f"{fake_opt}/", "/bin/", "/usr/bin/")),
            patch("wiki_context.clients._MACOS_SANDBOX_WCTX_CANDIDATES", (str(fake_hb_wctx),)),
        ):
            if os.name != "nt":
                self.assertFalse(_is_macos_sandbox_exec_path(shim_path))
                self.assertFalse(_is_macos_sandbox_exec_path(fake_bad_opt_shim))
                self.assertTrue(_is_macos_sandbox_exec_path(fake_hb_wctx))

            by_id = {c["id"]: c for c in inspect_all_clients(home=home)}
            if os.name != "nt":
                self.assertTrue(by_id["agy"]["installed"])
                self.assertIn("client_dir", by_id["agy"]["detected_via"])

            with patch.dict(os.environ, {"WCTX_SHIM_PATH": str(shim_path)}):
                self.assertEqual(resolve_wctx_command(sandbox_safe=False), (str(shim_path.resolve()), []))
                if os.name != "nt":
                    self.assertEqual(resolve_wctx_command(sandbox_safe=True), (str(fake_hb_wctx), []))

                vault_dir = self.root / "gemini-vault"
                vault_dir.mkdir(parents=True)
                servers = [{"server_name": "wiki", "mode": "stdio", "vault_path": str(vault_dir)}]

                sync_client_mcp_config("agy", servers, home=home, sync_magpie=False, sync_triggers=False)
                sync_client_mcp_config("claude", servers, home=home, sync_magpie=False, sync_triggers=False)

                by_id_after = {c["id"]: c for c in inspect_all_clients(home=home)}
                self.assertTrue(by_id_after["agy"]["command_ok"])
                self.assertEqual(by_id_after["agy"]["command_issues"], [])

        agy_cfg = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        claude_cfg = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertEqual(agy_cfg["mcpServers"]["wiki"]["command"], str(fake_hb_wctx))
        self.assertEqual(claude_cfg["mcpServers"]["wiki"]["command"], str(shim_path.resolve()))

    def test_auto_reload_after_upgrade_and_reload_stale_endpoint(self) -> None:
        # Sync DSH once, then simulate an older `last_synced_engine_version` in console.json
        vault = self.root / "reload-vault"
        vault.mkdir(parents=True)
        self._api("/api/vaults/onboard", {"path": str(vault), "vault_id": "wiki-reload", "layout": "en"})
        self._api("/api/clients/sync", {"client_ids": ["dsh"], "mode": "stdio", "vault_ids": ["wiki-reload"]})
        dsh_yml = self.fake_home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
        self.assertIn("WCTX_MCP_VERSION: '1'", dsh_yml.read_text(encoding="utf-8"))

        cfile = self.cfg_dir / "console.json"
        cdata = json.loads(cfile.read_text(encoding="utf-8"))
        self.assertEqual(cdata.get("last_synced_engine_version"), __version__)
        cdata["last_synced_engine_version"] = "0.5.0"
        cfile.write_text(json.dumps(cdata, ensure_ascii=False, indent=2), encoding="utf-8")

        ov_before = self._api("/api/overview")
        self.assertTrue(ov_before["mcp_engine_status"]["needs_client_reload"])

        # Auto-reload bumps DSH WCTX_MCP_VERSION and updates last_synced_engine_version
        rel = self.state.auto_reload_after_upgrade()
        self.assertEqual(rel["reloaded"], ["dsh"])
        self.assertIn("WCTX_MCP_VERSION: '2'", dsh_yml.read_text(encoding="utf-8"))
        # Second call is a no-op
        rel2 = self.state.auto_reload_after_upgrade()
        self.assertEqual(rel2["reloaded"], [])
        self.assertIn("WCTX_MCP_VERSION: '2'", dsh_yml.read_text(encoding="utf-8"))

        # Explicit reload-stale API bumps again for configured clients
        api_rel = self._api("/api/clients/reload-stale", {})
        self.assertIn("dsh", api_rel["reloaded"])
        self.assertIn("WCTX_MCP_VERSION: '3'", dsh_yml.read_text(encoding="utf-8"))

    def test_hermes_agent_discovery_lossless_yaml_sync_and_disconnect(self) -> None:
        from wiki_context.clients import (
            _inspect_hermes_yaml,
            inspect_all_clients,
            sync_client_mcp_config,
        )

        # 1. Skills-only ~/.hermes must NOT trigger false-positive installation
        iso_home = self.root / "hermes-iso-home"
        (iso_home / ".hermes" / "skills" / "some-skill").mkdir(parents=True)
        iso_by_id = {c["id"]: c for c in inspect_all_clients(home=iso_home)}
        self.assertFalse(iso_by_id["hermes"]["installed"])
        self.assertEqual(iso_by_id["hermes"]["format"], "hermes-yaml")

        # 2. Config without mcp_servers section appends cleanly; config with {} replaces cleanly
        no_sec_cfg = iso_home / ".hermes" / "config.yaml"
        no_sec_cfg.write_text("model: deepseek-chat\n", encoding="utf-8")
        iso_by_id2 = {c["id"]: c for c in inspect_all_clients(home=iso_home)}
        self.assertTrue(iso_by_id2["hermes"]["installed"])

        v_local = self.root / "hermes-v-local"
        init_vault(v_local, name="HermesLocal", layout="en")
        sync_vault(v_local)
        sync_client_mcp_config(
            "hermes",
            [{"server_name": "wiki-local", "mode": "stdio", "vault_path": str(v_local)}],
            home=iso_home,
            sync_magpie=False,
            sync_triggers=False,
        )
        no_sec_after = no_sec_cfg.read_text(encoding="utf-8")
        self.assertTrue(no_sec_after.startswith("model: deepseek-chat\n\nmcp_servers:\n"))
        self.assertIn("wiki-local:", no_sec_after)
        self.assertIn("WCTX_CLIENT: 'hermes'", no_sec_after)

        empty_map_home = self.root / "hermes-empty-map"
        (empty_map_home / ".hermes").mkdir(parents=True)
        empty_cfg = empty_map_home / ".hermes" / "config.yaml"
        empty_cfg.write_text("model: gpt-4o\nmcp_servers: {}\ntelemetry:\n  enabled: false\n", encoding="utf-8")
        sync_client_mcp_config(
            "hermes",
            [{"server_name": "wiki-local", "mode": "stdio", "vault_path": str(v_local)}],
            home=empty_map_home,
            sync_magpie=False,
            sync_triggers=False,
        )
        empty_after = empty_cfg.read_text(encoding="utf-8")
        self.assertNotIn("mcp_servers: {}", empty_after)
        self.assertIn("mcp_servers:\n  wiki-local:", empty_after)
        self.assertIn("telemetry:\n  enabled: false\n", empty_after)

        # 3. Full realistic ~/.hermes/config.yaml on self.fake_home via Console APIs
        hermes_dir = self.fake_home / ".hermes"
        hermes_dir.mkdir(parents=True, exist_ok=True)
        hermes_cfg = hermes_dir / "config.yaml"
        hermes_cfg.write_text(
            "# Hermes config header\n"
            "model:\n"
            "  default: claude-sonnet-4\n"
            "\n"
            "# Example commented mcp_servers block (must NOT be modified!):\n"
            "# mcp_servers:\n"
            "#   time:\n"
            "#     command: uvx\n"
            "#     args: [\"mcp-server-time\"]\n"
            "\n"
            "mcp_servers:\n"
            "  wiki-memory:\n"
            "    command: /Users/test/.local/bin/wctx\n"
            "    args:\n"
            "      - memory\n"
            "      - serve\n"
            "    env:\n"
            "      WCTX_USER: tester\n"
            "  blender:\n"
            "    command: /Users/test/.local/bin/uvx\n"
            "    args:\n"
            "      - blender-mcp\n"
            "    env:\n"
            "      DO_NOT_TRACK: '1'\n"
            "  wiki:\n"
            "    command: /Users/test/.local/bin/wctx\n"
            "    args:\n"
            "      - serve\n"
            "      - --vault\n"
            "      - /tmp/old-wiki\n"
            "  wiki-remote:\n"
            "    command: /Users/test/.local/bin/wctx\n"
            "    args:\n"
            "      - bridge\n"
            "      - --url\n"
            "      - http://100.64.195.4:8090/mcp/wiki\n"
            "  wiki-http:\n"
            "    url: http://10.0.0.5:8090/mcp/wiki\n"
            "    headers:\n"
            "      Authorization: 'Bearer wctx_legacy_tok'\n"
            "  cua-driver:\n"
            "    command: '/Applications/Cua Spaces.app/Contents/Helpers/cua-driver'\n"
            "    args: ['mcp', '--embedded']\n"
            "\n"
            "telemetry:\n"
            "  shared_metrics:\n"
            "    enabled: false\n"
            "\n"
            "gateway:\n"
            "  service_install_choice: install\n"
            "\n"
            "# =============================================================================\n"
            "# Web Dashboard\n"
            "# =============================================================================\n",
            encoding="utf-8",
        )

        parsed_wctx, other_cnt = _inspect_hermes_yaml(hermes_cfg)
        self.assertEqual(other_cnt, 2)
        self.assertEqual(set(parsed_wctx.keys()), {"wiki-memory", "wiki", "wiki-remote", "wiki-http"})
        self.assertEqual(parsed_wctx["wiki-memory"]["mode"], "memory")
        self.assertEqual(parsed_wctx["wiki"]["mode"], "stdio")
        self.assertEqual(parsed_wctx["wiki"]["vault_path"], "/tmp/old-wiki")
        self.assertEqual(parsed_wctx["wiki-remote"]["mode"], "bridge")
        self.assertEqual(parsed_wctx["wiki-remote"]["url"], "http://100.64.195.4:8090/mcp/wiki")
        self.assertEqual(parsed_wctx["wiki-http"]["mode"], "http")
        self.assertEqual(parsed_wctx["wiki-http"]["url"], "http://10.0.0.5:8090/mcp/wiki")

        scan = self._api("/api/clients/scan")
        h_scan = {c["id"]: c for c in scan["clients"]}["hermes"]
        self.assertTrue(h_scan["installed"])
        self.assertEqual(h_scan["other_mcp_count"], 2)
        self.assertEqual(h_scan["wctx_server_count"], 4)
        self.assertTrue(h_scan["triggers_supported"])

        # Onboard a vault and preview + sync Hermes via Console API
        self._api("/api/vaults/onboard", {"path": str(v_local), "vault_id": "wiki-core", "layout": "en"})
        prev_res = self._api(
            "/api/clients/preview",
            {"client_id": "hermes", "mode": "http", "vault_ids": ["wiki-core"], "gateway_url": "http://127.0.0.1:8090", "token": "wctx_abc", "include_memory": True},
        )
        self.assertIn("mcp_servers:", prev_res["snippet"])
        self.assertIn("url: 'http://127.0.0.1:8090/mcp/wiki-core'", prev_res["snippet"])
        self.assertIn("Authorization: 'Bearer wctx_abc'", prev_res["snippet"])

        # Sync in stdio + memory mode
        self._api("/api/clients/sync", {"client_ids": ["hermes"], "mode": "stdio", "vault_ids": ["wiki-core"], "include_memory": True})
        after_stdio = hermes_cfg.read_text(encoding="utf-8")
        # Unrelated sections, commented # mcp_servers:, blender, cua-driver, and banner preserved verbatim
        self.assertIn('# mcp_servers:\n#   time:\n#     command: uvx\n#     args: ["mcp-server-time"]', after_stdio)
        self.assertIn("  blender:\n    command: /Users/test/.local/bin/uvx\n    args:\n      - blender-mcp\n    env:\n      DO_NOT_TRACK: '1'", after_stdio)
        self.assertIn("  cua-driver:\n    command: '/Applications/Cua Spaces.app/Contents/Helpers/cua-driver'\n    args: ['mcp', '--embedded']", after_stdio)
        self.assertIn("telemetry:\n  shared_metrics:\n    enabled: false", after_stdio)
        self.assertIn("# Web Dashboard", after_stdio)
        self.assertNotIn("wiki-http:", after_stdio)
        self.assertIn("wiki-core:", after_stdio)
        self.assertIn("wiki-memory:", after_stdio)
        self.assertIn("WCTX_CLIENT: 'hermes'", after_stdio)

        # Partial sync (remove_unlisted_wctx=False) adds bridge entry while keeping wiki-core & wiki-memory
        sync_client_mcp_config(
            "hermes",
            [{"server_name": "wiki-team", "mode": "bridge", "url": "http://10.0.0.9:8090/mcp/team", "token": "wctx_team_tok"}],
            remove_unlisted_wctx=False,
            home=self.fake_home,
            sync_magpie=False,
            sync_triggers=False,
        )
        parsed_partial, other_partial = _inspect_hermes_yaml(hermes_cfg)
        self.assertEqual(other_partial, 2)
        self.assertEqual(set(parsed_partial.keys()), {"wiki-memory", "wiki-core", "wiki-team"})
        self.assertEqual(parsed_partial["wiki-team"]["mode"], "bridge")

        # Sync in HTTP mode and verify yaml.safe_load if PyYAML is available
        sync_client_mcp_config(
            "hermes",
            [{"server_name": "wiki-core", "mode": "http", "url": "http://127.0.0.1:8090/mcp/wiki-core", "token": "wctx_tok_http"}],
            remove_unlisted_wctx=True,
            home=self.fake_home,
            sync_magpie=False,
            sync_triggers=False,
        )
        after_http = hermes_cfg.read_text(encoding="utf-8")
        self.assertIn("Authorization: 'Bearer wctx_tok_http'", after_http)
        try:
            import yaml  # type: ignore

            loaded = yaml.safe_load(after_http)
            self.assertEqual(loaded["mcp_servers"]["wiki-core"]["url"], "http://127.0.0.1:8090/mcp/wiki-core")
            self.assertEqual(loaded["mcp_servers"]["wiki-core"]["headers"]["Authorization"], "Bearer wctx_tok_http")
            self.assertIn("blender", loaded["mcp_servers"])
            self.assertIn("cua-driver", loaded["mcp_servers"])
        except ImportError:
            pass

        # Disconnect via API -> removes all wctx entries, keeps blender & cua-driver & comments
        self._api("/api/clients/disconnect", {"client_ids": ["hermes"]})
        parsed_disc, other_disc = _inspect_hermes_yaml(hermes_cfg)
        self.assertEqual(parsed_disc, {})
        self.assertEqual(other_disc, 2)
        after_disc = hermes_cfg.read_text(encoding="utf-8")
        self.assertIn("blender:", after_disc)
        self.assertIn("cua-driver:", after_disc)
        self.assertIn("# Web Dashboard", after_disc)

        # Disconnect when ONLY wctx servers exist -> leaves `mcp_servers: {}`
        self._api("/api/clients/disconnect", {})  # no-op with empty client_ids
        sync_client_mcp_config(
            "hermes",
            [],
            remove_unlisted_wctx=True,
            home=empty_map_home,
            sync_magpie=False,
            sync_triggers=False,
        )
        self.assertIn("mcp_servers: {}", empty_cfg.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
