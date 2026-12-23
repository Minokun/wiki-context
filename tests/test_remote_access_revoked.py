"""Tests for automatic remote vault access revocation and auto-restore."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.agent_triggers import _collect_catalog_counts, collect_vault_summaries  # noqa: E402
from wiki_context.console import (  # noqa: E402
    ConsoleState,
    create_console_server,
    reconcile_remote_gateways_in_config,
)
from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server  # noqa: E402
from wiki_context.kb_hub import KBHubService, VaultRegistry  # noqa: E402
from wiki_context.memory_mcp import _load_all_registered_vaults  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _make_indexed_vault(path: Path, *, name: str, doc_name: str, content: str) -> Path:
    init_vault(path, name=name, layout="zh")
    src_dir = path / "史料"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / doc_name).write_text(content, encoding="utf-8")
    sync_vault(path)
    return path


def _fetch_csrf(base: str) -> str:
    with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
        html = resp.read().decode("utf-8")
    m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
    assert m is not None, "csrfToken not found in console index HTML"
    return m.group(1)


def _get_json(url: str, *, csrf: str = "") -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if csrf:
        headers["X-WCTX-CSRF"] = csrf
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class TestRemoteAccessRevoked(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

        self.srv_cfg = self.root / "srv-cfg"
        self.srv_cfg.mkdir(parents=True, exist_ok=True)
        self.v_company = _make_indexed_vault(
            self.root / "srv-company",
            name="公司知识库",
            doc_name="guide.md",
            content="# 公司手册\n研发流程说明。\n",
        )
        self.v_market = _make_indexed_vault(
            self.root / "srv-market",
            name="市场部知识库",
            doc_name="sales.md",
            content="# 市场资料\n客户拓展方案。\n",
        )
        self.tok_a = "wctx_rev_tok_a"
        self.tok_b = "wctx_rev_tok_b"
        self.tok_file = self.srv_cfg / "tokens.json"
        self._write_tokens(["*"])

        self.gw = MultiVaultGateway(
            {"wiki-remote": self.v_company, "market": self.v_market},
            tokens=TokenRegistry(token_file=self.tok_file),
            config_dir=self.srv_cfg,
            watch_console_file=False,
        )
        self.srv = create_http_server(self.gw, host="127.0.0.1", port=0)
        self.srv_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

        self.cli_home = self.root / "home-b"
        self.cli_home.mkdir(parents=True, exist_ok=True)
        (self.cli_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"third-party": {"command": "echo", "args": ["keep"]}}}),
            encoding="utf-8",
        )
        self.cli_cfg = self.root / "cli-cfg"
        self.state = ConsoleState(
            config_dir=self.cli_cfg,
            client_home=self.cli_home,
            enable_watcher=False,
        )
        self.state.connect_remote_gateway(
            gateway_url=self.srv_url,
            token=self.tok_a,
            sync_clients=True,
        )

    def tearDown(self) -> None:
        self.state.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.gw.close()
        self._td.cleanup()

    def _write_tokens(self, tok_a_allowed: list[str], tok_b_allowed: list[str] | None = None) -> None:
        tokens = [
            {
                "id": "tok_a",
                "uid": "wxk",
                "token_sha256": hashlib.sha256(self.tok_a.encode("utf-8")).hexdigest(),
                "groups": ["reader"],
                "allowed_vaults": tok_a_allowed,
            }
        ]
        if tok_b_allowed is not None:
            tokens.append({
                "id": "tok_b",
                "uid": "mkt",
                "token_sha256": hashlib.sha256(self.tok_b.encode("utf-8")).hexdigest(),
                "groups": ["reader"],
                "allowed_vaults": tok_b_allowed,
            })
        tmp = self.tok_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tokens": tokens}, ensure_ascii=False), encoding="utf-8")
        # Ensure mtime_ns strictly advances so TokenRegistry reloads immediately
        prev_ns = self.tok_file.stat().st_mtime_ns if self.tok_file.exists() else 0
        os.replace(tmp, self.tok_file)
        cur_ns = self.tok_file.stat().st_mtime_ns
        if cur_ns <= prev_ns:
            bump = (prev_ns + 1_000_000) / 1e9
            os.utime(self.tok_file, (bump, bump))

    def test_token_narrow_auto_revokes_cleans_clients_and_restores(self) -> None:
        claude_before = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("third-party", claude_before["mcpServers"])
        self.assertIn("wiki-remote", claude_before["mcpServers"])
        self.assertIn("market", claude_before["mcpServers"])

        # Narrow token on server: only wiki-remote allowed
        self._write_tokens(["wiki-remote"])

        sync_res = self.state.sync_remote_gateways(sync_clients=True)
        self.assertEqual(sync_res["revoked"], ["market"])
        self.assertEqual(sync_res["restored"], [])
        self.assertEqual(sync_res["added"], [])

        # Repeat sync must be idempotent
        sync_res_2 = self.state.sync_remote_gateways(sync_clients=True)
        self.assertEqual(sync_res_2["revoked"], [])
        self.assertEqual(sync_res_2["restored"], [])

        # Vault record & credentials preserved, market marked access_revoked
        listed = {v["id"]: v for v in self.state.list_vaults_detailed(refresh_remote=True)}
        self.assertIn("market", listed)
        self.assertTrue(listed["market"]["access_revoked"])
        self.assertFalse(listed["market"]["disconnected"])
        self.assertFalse(listed["market"]["ready"])
        self.assertIn("令牌已收回", listed["market"]["access_revoked_reason"])
        self.assertIn("令牌已收回", listed["market"]["online_error"])
        self.assertTrue(listed["market"]["has_token"])
        self.assertTrue(listed["wiki-remote"]["ready"])
        self.assertFalse(listed["wiki-remote"]["access_revoked"])

        # Claude removes market while keeping third-party and wiki-remote
        claude_after = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("third-party", claude_after["mcpServers"])
        self.assertIn("wiki-remote", claude_after["mcpServers"])
        self.assertNotIn("market", claude_after["mcpServers"])

        # All active consumers exclude revoked market
        reg_entries, _ = VaultRegistry(self.cli_cfg).reload_if_needed()
        self.assertIn("wiki-remote", reg_entries)
        self.assertNotIn("market", reg_entries)

        summaries = collect_vault_summaries(config_dir=self.cli_cfg)
        self.assertEqual([s["id"] for s in summaries], ["wiki-remote"])
        self.assertEqual(_collect_catalog_counts(self.cli_cfg)["remote"], 1)
        self.assertEqual(
            collect_vault_summaries([{"server_name": "market", "mode": "bridge"}], config_dir=self.cli_cfg),
            [],
        )
        self.assertEqual([v["id"] for v in _load_all_registered_vaults(self.cli_cfg)], ["wiki-remote"])
        self.assertIn("wiki-remote", self.state._get_gateway_remote_vaults())
        self.assertNotIn("market", self.state._get_gateway_remote_vaults())

        # Assistant config reports access_revoked=True, online=False, authorized=False
        asst_cfg = self.state.get_assistant_config(skip_remote_probe=False)
        m_asst = asst_cfg["vaults"]["market"]
        self.assertTrue(m_asst["access_revoked"])
        self.assertFalse(m_asst["disconnected"])
        self.assertFalse(m_asst["authorized"])
        self.assertFalse(m_asst["enabled"])
        self.assertFalse(m_asst["online"])

        # Direct query refuses revoked vault
        with self.assertRaisesRegex(ValueError, "收回"):
            self.state.query_registered_vault("market", "客户方案")

        # Overview reports Claude as still synced (active vaults excludes revoked market)
        console_srv = create_console_server(self.state, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{console_srv.server_address[1]}"
        threading.Thread(target=console_srv.serve_forever, daemon=True).start()
        try:
            csrf = _fetch_csrf(base)
            st, ov = _get_json(f"{base}/api/overview", csrf=csrf)
            self.assertEqual(st, 200)
            claude = next(c for c in ov["clients"] if c["id"] == "claude")
            self.assertEqual(claude["total_vaults"], 1)
            self.assertEqual(claude["matched_count"], 1)
            self.assertEqual(claude["sync_status"], "synced")
        finally:
            console_srv.shutdown()
            console_srv.server_close()

        # Re-grant permission on server -> auto-restores & re-syncs Claude
        self._write_tokens(["*"])
        restore_res = self.state.sync_remote_gateways(sync_clients=True)
        self.assertEqual(restore_res["restored"], ["market"])
        self.assertEqual(restore_res["revoked"], [])

        listed_back = {v["id"]: v for v in self.state.list_vaults_detailed(refresh_remote=True)}
        self.assertTrue(listed_back["market"]["ready"])
        self.assertFalse(listed_back["market"]["access_revoked"])

        claude_back = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("third-party", claude_back["mcpServers"])
        self.assertIn("wiki-remote", claude_back["mcpServers"])
        self.assertIn("market", claude_back["mcpServers"])

        reg_back, _ = VaultRegistry(self.cli_cfg).reload_if_needed()
        self.assertIn("market", reg_back)

    def test_network_error_and_401_do_not_revoke(self) -> None:
        # Connection refused
        res_net = reconcile_remote_gateways_in_config(
            self.cli_cfg,
            pre_probed={(self.srv_url, self.tok_a): (None, "connection refused")},
        )
        self.assertEqual(res_net["revoked"], [])
        # HTTP 401 auth error
        res_401 = reconcile_remote_gateways_in_config(
            self.cli_cfg,
            pre_probed={(self.srv_url, self.tok_a): (None, "远程网关鉴权失败（HTTP 401）：令牌无效")},
        )
        self.assertEqual(res_401["revoked"], [])

        listed = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
        self.assertFalse(listed["market"]["access_revoked"])
        self.assertFalse(listed["wiki-remote"]["access_revoked"])
        claude_cfg = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("market", claude_cfg["mcpServers"])
        self.assertIn("wiki-remote", claude_cfg["mcpServers"])

    def test_multi_token_same_gateway_does_not_cross_revoke(self) -> None:
        self.state.remove_vault_detailed("market")
        self._write_tokens(["wiki-remote"], ["market"])
        self.state.connect_remote_gateway(
            gateway_url=self.srv_url,
            token=self.tok_b,
            selected_remote_ids=["market"],
            sync_clients=True,
        )

        # Syncing both tokens keeps both vaults healthy
        sync_res = self.state.sync_remote_gateways(sync_clients=True)
        self.assertEqual(sync_res["revoked"], [])
        # Probe only tok_a -> must never revoke tok_b's market
        res_only_a = reconcile_remote_gateways_in_config(
            self.cli_cfg,
            pre_probed={
                (self.srv_url, self.tok_a): (
                    {
                        "uid": "wxk",
                        "groups": ["reader"],
                        "allowed_vaults": ["wiki-remote"],
                        "vaults": [{
                            "remote_vault_id": "wiki-remote",
                            "name": "公司知识库",
                            "layout": "zh",
                            "docs": 1,
                            "sections": 1,
                            "sensitive": False,
                            "llm_egress": "allow",
                            "vault_llm_egress": "allow",
                            "domain_profile": {},
                            "supports_search": True,
                            "generated_at": "",
                        }],
                    },
                    "",
                ),
                (self.srv_url, self.tok_b): (None, "temporary timeout"),
            },
        )
        self.assertEqual(res_only_a["revoked"], [])
        listed = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
        self.assertFalse(listed["market"]["access_revoked"])
        self.assertFalse(listed["wiki-remote"]["access_revoked"])

    def test_kb_hub_revokes_and_restores_sole_remote_vault(self) -> None:
        self.state.remove_vault_detailed("wiki-remote")
        # Now `market` is the sole remote vault
        self._write_tokens(["wiki-remote"])

        hub = KBHubService(
            config_dir=self.cli_cfg,
            start_reaper=False,
            auto_discover_remotes=True,
            remote_discover_ttl_sec=0.0,
        )
        try:
            disc1 = hub.tool_discover({"query": "市场"})
            # market revoked and ignored wiki-remote is NOT resurrected
            ids1 = {v["id"] for v in disc1["vaults"]}
            self.assertEqual(ids1, set())
            reg = VaultRegistry(self.cli_cfg)
            reg_entries, _ = reg.reload_if_needed()
            self.assertEqual(reg_entries, {})
            self.assertEqual([e.vault_id for e in reg.probeable_remotes()], ["market"])

            # Re-grant market on server; hub must still probe probeable_remotes and auto-restore market
            self._write_tokens(["market"])
            hub._last_remote_discover_ts = 0.0
            disc2 = hub.tool_discover({"query": "市场"})
            ids2 = {v["id"] for v in disc2["vaults"]}
            self.assertIn("market", ids2)
        finally:
            hub.close()

    def test_manual_disconnect_on_revoked_prevents_auto_restore(self) -> None:
        self._write_tokens(["wiki-remote"])
        self.state.sync_remote_gateways(sync_clients=True)

        listed = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
        self.assertTrue(listed["market"]["access_revoked"])

        # User manually disconnects the revoked vault
        disc = self.state.disconnect_remote_vault("market", sync_clients=True)
        self.assertTrue(disc["disconnected"])

        listed_disc = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
        self.assertTrue(listed_disc["market"]["disconnected"])
        self.assertFalse(listed_disc["market"]["access_revoked"])

        # Server restores permission -> manual disconnect must NOT auto-restore
        self._write_tokens(["*"])
        res = self.state.sync_remote_gateways(sync_clients=True)
        self.assertEqual(res["restored"], [])

        listed_after = {v["id"]: v for v in self.state.list_vaults_detailed(refresh_remote=True)}
        self.assertTrue(listed_after["market"]["disconnected"])
        self.assertFalse(listed_after["market"]["ready"])
        self.assertFalse(listed_after["market"]["access_revoked"])


if __name__ == "__main__":
    unittest.main()
