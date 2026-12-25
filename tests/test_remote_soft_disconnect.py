"""Tests for non-destructive remote vault soft-disconnect and one-click reconnect."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.agent_triggers import collect_vault_summaries, _collect_catalog_counts  # noqa: E402
from wiki_context.clients import inspect_all_clients  # noqa: E402
from wiki_context.console import (  # noqa: E402
    ConsoleState,
    create_console_server,
    reconcile_remote_gateways_in_config,
)
from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server  # noqa: E402
from wiki_context.kb_hub import VaultRegistry  # noqa: E402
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


def _post_json(url: str, payload: dict, *, csrf: str = "") -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if csrf:
        headers["X-WCTX-CSRF"] = csrf
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw}
        return exc.code, body


def _get_json(url: str, *, csrf: str = "") -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if csrf:
        headers["X-WCTX-CSRF"] = csrf
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _fetch_csrf(base: str) -> str:
    with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
        html = resp.read().decode("utf-8")
    m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
    assert m is not None, "csrfToken not found in console index HTML"
    return m.group(1)


class TestRemoteSoftDisconnect(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

        # Remote provider server with two vaults: company & market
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
        self.tok = "wctx_soft_disc_token"
        tok_file = self.srv_cfg / "tokens.json"
        tok_file.write_text(
            json.dumps({
                "tokens": [{
                    "id": "tok_sd",
                    "uid": "wxk",
                    "token_sha256": hashlib.sha256(self.tok.encode("utf-8")).hexdigest(),
                    "groups": ["reader"],
                    "allowed_vaults": ["*"],
                }]
            }),
            encoding="utf-8",
        )
        self.gw = MultiVaultGateway(
            {"wiki-remote": self.v_company, "market": self.v_market},
            tokens=TokenRegistry(token_file=tok_file),
            config_dir=self.srv_cfg,
            watch_console_file=False,
        )
        self.srv = create_http_server(self.gw, host="127.0.0.1", port=0)
        self.srv_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

        # Local client with a configured legacy AI tool (Claude) preserving third-party MCP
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
            token=self.tok,
            sync_clients=True,
        )

    def tearDown(self) -> None:
        self.state.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.gw.close()
        self._td.cleanup()

    def test_soft_disconnect_hides_from_active_consumers_and_reconnect_restores(self) -> None:
        # Both vaults initially connected and synced to Claude
        before = {v["id"]: v for v in self.state.list_vaults_detailed(refresh_remote=True)}
        self.assertEqual(set(before.keys()), {"wiki-remote", "market"})
        self.assertTrue(before["market"]["ready"])
        self.assertFalse(before["market"]["disconnected"])

        claude_before = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("third-party", claude_before["mcpServers"])
        self.assertIn("wiki-remote", claude_before["mcpServers"])
        self.assertIn("market", claude_before["mcpServers"])

        # Soft-disconnect `market`
        disc = self.state.disconnect_remote_vault("market", sync_clients=True)
        self.assertTrue(disc["disconnected"])
        self.assertTrue(disc["disconnected_at"])

        # Record & credentials remain intact
        listed = {v["id"]: v for v in self.state.list_vaults_detailed(refresh_remote=True)}
        self.assertIn("market", listed)
        self.assertTrue(listed["market"]["disconnected"])
        self.assertFalse(listed["market"]["ready"])
        self.assertEqual(listed["market"]["online_error"], "")
        self.assertTrue(listed["market"]["has_token"])
        self.assertTrue(listed["wiki-remote"]["ready"])
        self.assertFalse(listed["wiki-remote"]["disconnected"])

        rem_doc = json.loads((self.cli_cfg / "remotes.json").read_text(encoding="utf-8"))
        self.assertIn("market", rem_doc.get("credentials", {}))
        self.assertEqual(rem_doc.get("ignored_remote_vaults"), None)

        # Claude keeps third-party + wiki-remote, removes market
        claude_after = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("third-party", claude_after["mcpServers"])
        self.assertIn("wiki-remote", claude_after["mcpServers"])
        self.assertNotIn("market", claude_after["mcpServers"])

        # Active consumers exclude disconnected `market`
        reg_entries, _ = VaultRegistry(self.cli_cfg).reload_if_needed()
        self.assertIn("wiki-remote", reg_entries)
        self.assertNotIn("market", reg_entries)

        summaries = collect_vault_summaries(config_dir=self.cli_cfg)
        self.assertEqual([s["id"] for s in summaries], ["wiki-remote"])
        self.assertEqual(_collect_catalog_counts(self.cli_cfg)["remote"], 1)

        legacy_summaries = collect_vault_summaries(
            [{"server_name": "market", "mode": "bridge"}],
            config_dir=self.cli_cfg,
        )
        self.assertEqual(legacy_summaries, [])

        mem_vaults = _load_all_registered_vaults(self.cli_cfg)
        self.assertEqual([v["id"] for v in mem_vaults], ["wiki-remote"])

        # Gateway context excludes disconnected vault
        gw_remotes = self.state._get_gateway_remote_vaults()
        self.assertIn("wiki-remote", gw_remotes)
        self.assertNotIn("market", gw_remotes)

        # Assistant config reports disconnected=True, authorized=False
        asst_cfg = self.state.get_assistant_config(skip_remote_probe=False)
        m_asst = asst_cfg["vaults"]["market"]
        self.assertTrue(m_asst["disconnected"])
        self.assertFalse(m_asst["authorized"])
        self.assertFalse(m_asst["enabled"])
        self.assertFalse(m_asst["online"])

        # Query & test refuse disconnected vault cleanly
        with self.assertRaises(ValueError):
            self.state.query_registered_vault("market", "客户方案")
        test_res = self.state.test_remote_vault("market")
        self.assertFalse(test_res["ok"])
        self.assertIn("已手动断开", test_res["error"])

        # Reconcile/auto-discovery does NOT resurrect disconnected `market`
        rec_res = reconcile_remote_gateways_in_config(self.cli_cfg, timeout=3.0)
        self.assertEqual(rec_res["added"], [])
        self.assertEqual(rec_res["updated"], [])
        after_rec = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
        self.assertTrue(after_rec["market"]["disconnected"])

        # One-click reconnect restores record, metadata, assistant, and Claude MCP
        reconn = self.state.reconnect_remote_vault("market", sync_clients=True)
        self.assertFalse(reconn["disconnected"])
        self.assertGreaterEqual(reconn["docs"], 1)

        listed_back = {v["id"]: v for v in self.state.list_vaults_detailed(refresh_remote=True)}
        self.assertTrue(listed_back["market"]["ready"])
        self.assertFalse(listed_back["market"]["disconnected"])

        claude_back = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("third-party", claude_back["mcpServers"])
        self.assertIn("wiki-remote", claude_back["mcpServers"])
        self.assertIn("market", claude_back["mcpServers"])

        reg_back, _ = VaultRegistry(self.cli_cfg).reload_if_needed()
        self.assertIn("market", reg_back)

    def test_reconnect_failure_keeps_disconnected_state(self) -> None:
        self.state.disconnect_remote_vault("market", sync_clients=False)

        # Shut down the remote gateway so reconnect cannot reach it
        self.srv.shutdown()
        self.srv.server_close()

        with self.assertRaises(Exception):
            self.state.reconnect_remote_vault("market", sync_clients=False)

        listed = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
        self.assertTrue(listed["market"]["disconnected"])
        self.assertFalse(listed["market"]["ready"])

        # Re-open a fresh server so tearDown succeeds cleanly
        self.srv = create_http_server(self.gw, host="127.0.0.1", port=0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def test_http_disconnect_and_reconnect_round_trip(self) -> None:
        console_srv = create_console_server(self.state, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{console_srv.server_address[1]}"
        threading.Thread(target=console_srv.serve_forever, daemon=True).start()
        try:
            csrf = _fetch_csrf(base)
            st, disc = _post_json(
                f"{base}/api/remotes/disconnect",
                {"vault_id": "market", "sync_clients": True},
                csrf=csrf,
            )
            self.assertEqual(st, 200)
            self.assertTrue(disc["disconnected"])

            st, ov = _get_json(f"{base}/api/overview", csrf=csrf)
            self.assertEqual(st, 200)
            claude = next(c for c in ov["clients"] if c["id"] == "claude")
            # Active vaults count excludes disconnected `market`, so claude stays synced
            self.assertEqual(claude["total_vaults"], 1)
            self.assertEqual(claude["matched_count"], 1)
            self.assertEqual(claude["sync_status"], "synced")

            st, reconn = _post_json(
                f"{base}/api/remotes/reconnect",
                {"vault_id": "market", "sync_clients": True},
                csrf=csrf,
            )
            self.assertEqual(st, 200)
            self.assertFalse(reconn["disconnected"])

            st, ov2 = _get_json(f"{base}/api/overview", csrf=csrf)
            self.assertEqual(st, 200)
            claude2 = next(c for c in ov2["clients"] if c["id"] == "claude")
            self.assertEqual(claude2["total_vaults"], 2)
            self.assertEqual(claude2["matched_count"], 2)
            self.assertEqual(claude2["sync_status"], "synced")
        finally:
            console_srv.shutdown()
            console_srv.server_close()

        # Quick sanity check that inspect_all_clients still finds claude
        clients = {c["id"]: c for c in inspect_all_clients(home=self.cli_home)}
        self.assertIn("market", clients["claude"]["configured_servers"])

    def test_remote_host_metadata_and_batch_disconnect_reconnect(self) -> None:
        # Seed node metadata in remotes.json: wiki-remote matched by instance_id, market matched by gateway_url fallback
        rem_path = self.cli_cfg / "remotes.json"
        rem_doc = json.loads(rem_path.read_text(encoding="utf-8"))
        rem_doc["nodes"] = {
            "inst_spark": {
                "instance_id": "inst_spark",
                "host": "spark-3f84",
                "active_url": self.srv_url,
                "urls": [self.srv_url],
            }
        }
        rem_path.write_text(json.dumps(rem_doc, ensure_ascii=False, indent=2), encoding="utf-8")

        con_path = self.cli_cfg / "console.json"
        con_doc = json.loads(con_path.read_text(encoding="utf-8"))
        for v in con_doc["vaults"]:
            if v["id"] == "wiki-remote":
                v["instance_id"] = "inst_spark"
            else:
                v.pop("instance_id", None)
        con_path.write_text(json.dumps(con_doc, ensure_ascii=False, indent=2), encoding="utf-8")

        listed = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
        self.assertEqual(listed["wiki-remote"]["remote_host"], "spark-3f84")
        self.assertEqual(listed["market"]["remote_host"], "spark-3f84")

        console_srv = create_console_server(self.state, host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{console_srv.server_address[1]}"
        threading.Thread(target=console_srv.serve_forever, daemon=True).start()
        try:
            csrf = _fetch_csrf(base)
            st, disc = _post_json(
                f"{base}/api/remotes/batch-disconnect",
                {"vault_ids": ["wiki-remote", "market"], "sync_clients": True},
                csrf=csrf,
            )
            self.assertEqual(st, 200)
            self.assertEqual(disc["count"], 2)
            self.assertEqual(set(disc["disconnected_ids"]), {"wiki-remote", "market"})

            after_disc = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
            self.assertTrue(after_disc["wiki-remote"]["disconnected"])
            self.assertTrue(after_disc["market"]["disconnected"])
            rem_after = json.loads(rem_path.read_text(encoding="utf-8"))
            self.assertIn("wiki-remote", rem_after["credentials"])
            self.assertIn("market", rem_after["credentials"])

            st, reconn = _post_json(
                f"{base}/api/remotes/batch-reconnect",
                {"vault_ids": ["wiki-remote", "market"], "sync_clients": True},
                csrf=csrf,
            )
            self.assertEqual(st, 200)
            self.assertEqual(reconn["count"], 2)
            self.assertEqual(reconn["failed"], [])
            after_reconn = {v["id"]: v for v in self.state.list_vaults_detailed(skip_remote_probe=True)}
            self.assertFalse(after_reconn["wiki-remote"]["disconnected"])
            self.assertFalse(after_reconn["market"]["disconnected"])
            self.assertTrue(after_reconn["wiki-remote"]["ready"])
            self.assertTrue(after_reconn["market"]["ready"])
        finally:
            console_srv.shutdown()
            console_srv.server_close()


if __name__ == "__main__":
    unittest.main()
