"""Tests for token-bound pairing tickets, standalone gateway hot-reload, and remote vault auto-discovery."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.clients import inspect_all_clients, sync_client_mcp_config  # noqa: E402
from wiki_context.console import (  # noqa: E402
    ConsoleState,
    build_standalone_gateway_context,
    reconcile_remote_gateways_in_config,
)
from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server  # noqa: E402
from wiki_context.kb_hub import KBHubService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _make_indexed_vault(path: Path, *, name: str, doc_name: str, content: str, layout: str = "zh") -> Path:
    init_vault(path, name=name, layout=layout)
    src_dir = path / ("史料" if layout == "zh" else "sources")
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / doc_name).write_text(content, encoding="utf-8")
    sync_vault(path)
    return path


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    payload: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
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


class TestPairingBoundToToken(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.cfg_dir = self.root / "cfg"
        self.client_home = self.root / "home"
        self.client_home.mkdir(parents=True, exist_ok=True)
        self.state = ConsoleState(
            config_dir=self.cfg_dir,
            client_home=self.client_home,
            enable_watcher=False,
        )
        v1 = _make_indexed_vault(
            self.root / "v1",
            name="公司库",
            doc_name="手册.md",
            content="# 手册\n主备切换延迟不超过 5 秒。\n",
        )
        self.state.onboard_and_register(path=str(v1), vault_id="wiki", name="公司库")
        self.state.start_lan_gateway(host="127.0.0.1", port=0)

    def tearDown(self) -> None:
        self.state.close()
        self._td.cleanup()

    def test_bound_pairing_reuses_exact_token_and_never_mints_duplicate(self) -> None:
        created = self.state.create_token(
            uid="lai",
            label="莱总",
            groups=["reader"],
            allowed_vaults=["*"],
            llm_egress_policy="only_local",
        )
        tid = created["record"]["id"]
        orig_tok = created["token"]
        orig_sha = hashlib.sha256(orig_tok.encode("utf-8")).hexdigest()

        # Generate two pairing tickets for the SAME token -> still only 1 token in tokens.json
        t1 = self.state.create_pairing_ticket(
            token_id=tid,
            ttl_sec=300,
            allow_loopback=True,
            urls_override=[f"http://127.0.0.1:{self.state.get_lan_gateway_status()['port']}"],
        )
        t2 = self.state.create_pairing_ticket(
            token_id=tid,
            ttl_sec=900,
            allow_loopback=True,
            urls_override=[f"http://127.0.0.1:{self.state.get_lan_gateway_status()['port']}"],
        )
        self.assertEqual(t1["token_id"], tid)
        self.assertEqual(t1["token_label"], "莱总")
        self.assertEqual(t2["token_id"], tid)
        self.assertEqual(len(self.state.list_tokens_public()), 1)

        # Decode ticket1 and redeem via ConsoleState
        from wiki_context.discovery import decode_pairing_code

        p1 = decode_pairing_code(t1["code"], allow_loopback=True)
        redeemed = self.state.redeem_pairing_ticket(p1["otp_id"], p1["otp_secret"], client_label="DESKTOP-GNV4TT2")
        self.assertEqual(redeemed["token"], orig_tok)
        self.assertEqual(
            hashlib.sha256(redeemed["token"].encode("utf-8")).hexdigest(),
            orig_sha,
        )
        self.assertEqual(redeemed["record"]["label"], "莱总")
        self.assertEqual(len(self.state.list_tokens_public()), 1)

        # Single-use enforcement: 2nd redeem of same ticket must fail
        with self.assertRaises(ValueError):
            self.state.redeem_pairing_ticket(p1["otp_id"], p1["otp_secret"], client_label="Replay")

        # Standalone gateway context redemption path must also reuse the exact bound token
        gw_ctx = build_standalone_gateway_context(self.cfg_dir, token_file=self.state.tokens_file)
        try:
            p2 = decode_pairing_code(t2["code"], allow_loopback=True)
            redeemed2 = gw_ctx["on_redeem_pairing"](p2["otp_id"], p2["otp_secret"], "WIN-OFFICE")
            self.assertEqual(redeemed2["token"], orig_tok)
            self.assertEqual(len(self.state.list_tokens_public()), 1)
        finally:
            gw_ctx["telemetry"].close()

    def test_bound_pairing_rejects_disabled_expired_rotated_deleted_and_legacy_tokens(self) -> None:
        from wiki_context.discovery import decode_pairing_code

        lan_url = f"http://127.0.0.1:{self.state.get_lan_gateway_status()['port']}"

        # 1. Disabled token
        tok_dis = self.state.create_token(uid="u-dis", label="禁用", groups=["reader"], allowed_vaults=["*"])
        ticket_dis = self.state.create_pairing_ticket(
            token_id=tok_dis["record"]["id"], allow_loopback=True, urls_override=[lan_url]
        )
        self.state.update_token(tok_dis["record"]["id"], disabled=True)
        with self.assertRaises(ValueError):
            self.state.create_pairing_ticket(
                token_id=tok_dis["record"]["id"], allow_loopback=True, urls_override=[lan_url]
            )
        p_dis = decode_pairing_code(ticket_dis["code"], allow_loopback=True)
        with self.assertRaisesRegex(ValueError, "禁用"):
            self.state.redeem_pairing_ticket(p_dis["otp_id"], p_dis["otp_secret"])

        # 2. Expired token
        tok_exp = self.state.create_token(uid="u-exp", label="过期", groups=["reader"], allowed_vaults=["*"])
        ticket_exp = self.state.create_pairing_ticket(
            token_id=tok_exp["record"]["id"], allow_loopback=True, urls_override=[lan_url]
        )
        self.state.update_token(tok_exp["record"]["id"], expires_at="2020-01-01T00:00:00+08:00")
        with self.assertRaises(ValueError):
            self.state.create_pairing_ticket(
                token_id=tok_exp["record"]["id"], allow_loopback=True, urls_override=[lan_url]
            )
        p_exp = decode_pairing_code(ticket_exp["code"], allow_loopback=True)
        with self.assertRaisesRegex(ValueError, "过期"):
            self.state.redeem_pairing_ticket(p_exp["otp_id"], p_exp["otp_secret"])

        # 3. Rotated token
        tok_rot = self.state.create_token(uid="u-rot", label="重置", groups=["reader"], allowed_vaults=["*"])
        ticket_rot = self.state.create_pairing_ticket(
            token_id=tok_rot["record"]["id"], allow_loopback=True, urls_override=[lan_url]
        )
        self.state.rotate_token(tok_rot["record"]["id"])
        p_rot = decode_pairing_code(ticket_rot["code"], allow_loopback=True)
        with self.assertRaisesRegex(ValueError, "变更"):
            self.state.redeem_pairing_ticket(p_rot["otp_id"], p_rot["otp_secret"])

        # 4. Deleted token
        tok_del = self.state.create_token(uid="u-del", label="删除", groups=["reader"], allowed_vaults=["*"])
        ticket_del = self.state.create_pairing_ticket(
            token_id=tok_del["record"]["id"], allow_loopback=True, urls_override=[lan_url]
        )
        self.state.delete_token(tok_del["record"]["id"])
        p_del = decode_pairing_code(ticket_del["code"], allow_loopback=True)
        with self.assertRaisesRegex(ValueError, "删除"):
            self.state.redeem_pairing_ticket(p_del["otp_id"], p_del["otp_secret"])

        # 5. Legacy token without saved raw secret (copyable=False)
        tok_leg = self.state.create_token(uid="u-leg", label="旧版", groups=["reader"], allowed_vaults=["*"])
        sec_path = self.cfg_dir / "token_secrets.json"
        sec_doc = json.loads(sec_path.read_text(encoding="utf-8"))
        sec_doc["secrets"].pop(tok_leg["record"]["id"], None)
        sec_path.write_text(json.dumps(sec_doc), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "未保存密钥原文"):
            self.state.create_pairing_ticket(
                token_id=tok_leg["record"]["id"], allow_loopback=True, urls_override=[lan_url]
            )


class TestGatewayHotReload(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        self.v1 = _make_indexed_vault(
            self.root / "v1",
            name="一号库",
            doc_name="alpha.md",
            content="# Alpha\n一号库默认超时为 12 秒。\n",
        )
        self.v2 = _make_indexed_vault(
            self.root / "v2",
            name="二号库",
            doc_name="beta.md",
            content="# Beta\n二号库备用端口是 19443。\n",
        )
        self.console_file = self.cfg_dir / "console.json"
        self.console_file.write_text(
            json.dumps({"vaults": [{"id": "v1", "name": "一号库", "path": str(self.v1)}]}),
            encoding="utf-8",
        )
        self.tok_file = self.cfg_dir / "tokens.json"
        self.tok = "wctx_hotreload_test_token"
        self.tok_file.write_text(
            json.dumps({
                "tokens": [{
                    "id": "tok_hr",
                    "uid": "tester",
                    "token_sha256": hashlib.sha256(self.tok.encode("utf-8")).hexdigest(),
                    "groups": ["reader"],
                    "allowed_vaults": ["*"],
                }]
            }),
            encoding="utf-8",
        )
        self.reg = TokenRegistry(token_file=self.tok_file)
        self.gw = MultiVaultGateway(
            {"v1": self.v1},
            tokens=self.reg,
            config_dir=self.cfg_dir,
            watch_console_file=True,
        )
        self.srv = create_http_server(self.gw, host="127.0.0.1", port=0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.gw.close()
        self._td.cleanup()

    def _write_console(self, obj: object) -> None:
        tmp = self.console_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        # Ensure mtime_ns moves forward on fast filesystems
        os.replace(tmp, self.console_file)

    def test_hot_add_corrupt_lkg_and_deferred_close_on_remove(self) -> None:
        st, body = _http_json(f"{self.base}/v1/vaults", token=self.tok)
        self.assertEqual(st, 200)
        self.assertEqual([v["id"] for v in body["vaults"]], ["v1"])

        # Add v2 dynamically without restarting gateway
        self._write_console({
            "vaults": [
                {"id": "v1", "name": "一号库", "path": str(self.v1)},
                {"id": "v2", "name": "二号库", "path": str(self.v2)},
            ]
        })
        st, body = _http_json(f"{self.base}/v1/vaults", token=self.tok)
        self.assertEqual(st, 200)
        self.assertEqual(sorted(v["id"] for v in body["vaults"]), ["v1", "v2"])

        st, ctx = _http_json(
            f"{self.base}/v1/context",
            method="POST",
            token=self.tok,
            payload={"vault": "v2", "question": "备用端口是多少？"},
        )
        self.assertEqual(st, 200)
        self.assertIn("19443", ctx.get("context_markdown", ""))

        st, mcp_res = _http_json(
            f"{self.base}/mcp/v2",
            method="POST",
            token=self.tok,
            payload={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        self.assertEqual(st, 200)
        self.assertIn("result", mcp_res)

        # Corrupt JSON must keep LKG services intact
        self.console_file.write_text("{corrupt json", encoding="utf-8")
        st, body = _http_json(f"{self.base}/v1/vaults", token=self.tok)
        self.assertEqual(st, 200)
        self.assertEqual(sorted(v["id"] for v in body["vaults"]), ["v1", "v2"])

        # Hold v2 in-flight while removing it -> must close only after checkout exits
        closed_events: list[str] = []
        with self.gw.checkout_service("v2") as (vid, pinned_svc):
            self.assertEqual(vid, "v2")
            assert pinned_svc is not None
            orig_close = pinned_svc.close

            def _tracked_close() -> None:
                closed_events.append("closed")
                orig_close()

            pinned_svc.close = _tracked_close  # type: ignore[method-assign]
            self._write_console({
                "vaults": [
                    {"id": "v1", "name": "一号库", "path": str(self.v1)},
                ]
            })
            self.assertTrue(self.gw.reload_vaults_if_needed())
            self.assertEqual(closed_events, [])  # Still pinned in flight
            self.assertNotIn("v2", self.gw.services)
            # In-flight query still works cleanly
            res = pinned_svc.tool_status()
            self.assertGreaterEqual(res["docs"], 1)
        # Immediately after checkout exits, deferred close completes
        self.assertEqual(closed_events, ["closed"])

        st, body = _http_json(f"{self.base}/v1/vaults", token=self.tok)
        self.assertEqual(st, 200)
        self.assertEqual([v["id"] for v in body["vaults"]], ["v1"])


class TestRemoteAutoDiscoveryAndSync(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

        # Remote server A with v1 initially
        self.srv_cfg = self.root / "srv-cfg"
        self.srv_cfg.mkdir(parents=True, exist_ok=True)
        self.v1 = _make_indexed_vault(
            self.root / "srv-v1",
            name="远端一号",
            doc_name="one.md",
            content="# 远端一号\n初始知识库内容。\n",
        )
        self.v2 = _make_indexed_vault(
            self.root / "srv-v2",
            name="远端二号",
            doc_name="two.md",
            content="# 远端二号\n新增远端库自动同步验证。\n",
        )
        self.srv_console = self.srv_cfg / "console.json"
        self.srv_console.write_text(
            json.dumps({"vaults": [{"id": "v1", "name": "远端一号", "path": str(self.v1)}]}),
            encoding="utf-8",
        )
        self.tok = "wctx_autodiscover_token"
        tok_file = self.srv_cfg / "tokens.json"
        tok_file.write_text(
            json.dumps({
                "tokens": [{
                    "id": "tok_ad",
                    "uid": "client-b",
                    "token_sha256": hashlib.sha256(self.tok.encode("utf-8")).hexdigest(),
                    "groups": ["reader"],
                    "allowed_vaults": ["*"],
                }]
            }),
            encoding="utf-8",
        )
        self.gw = MultiVaultGateway(
            {"v1": self.v1},
            tokens=TokenRegistry(token_file=tok_file),
            config_dir=self.srv_cfg,
            watch_console_file=True,
        )
        self.srv = create_http_server(self.gw, host="127.0.0.1", port=0)
        self.srv_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

        # Client B with 1 connected legacy client (Claude) + 1 installed unconnected client (Cursor)
        self.cli_home = self.root / "home-b"
        (self.cli_home / ".cursor").mkdir(parents=True, exist_ok=True)
        (self.cli_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"third-party": {"command": "echo", "args": ["keep"]}}}),
            encoding="utf-8",
        )
        self.cli_cfg = self.root / "cli-cfg"
        self.state_b = ConsoleState(
            config_dir=self.cli_cfg,
            client_home=self.cli_home,
            enable_watcher=False,
        )

    def tearDown(self) -> None:
        self.state_b.close()
        self.srv.shutdown()
        self.srv.server_close()
        self.gw.close()
        self._td.cleanup()

    def _add_v2_on_server(self) -> None:
        self.srv_console.write_text(
            json.dumps({
                "vaults": [
                    {"id": "v1", "name": "远端一号", "path": str(self.v1)},
                    {"id": "v2", "name": "远端二号", "path": str(self.v2)},
                ]
            }),
            encoding="utf-8",
        )

    def test_autodiscover_mounts_new_vault_syncs_connected_client_and_respects_ignore(self) -> None:
        self.state_b.connect_remote_gateway(
            gateway_url=self.srv_url,
            token=self.tok,
            sync_clients=False,
        )
        # Connect ONLY Claude in legacy per-vault mode; leave Cursor unconnected
        desired_init = self.state_b.build_desired_client_servers(vault_ids=["v1"], mode="auto", topology="legacy")
        sync_client_mcp_config(
            "claude",
            desired_init,
            remove_unlisted_wctx=True,
            home=self.cli_home,
            config_dir=self.cli_cfg,
        )

        # Hot-add v2 on server A
        self._add_v2_on_server()

        # Trigger list_vaults_detailed(refresh_remote=True) on client B
        listed = self.state_b.list_vaults_detailed(refresh_remote=True)
        self.assertEqual(sorted(v["id"] for v in listed), ["v1", "v2"])

        # Claude (already connected) MUST automatically receive v2 while preserving third-party MCP + v1
        claude_cfg = json.loads((self.cli_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("third-party", claude_cfg["mcpServers"])
        self.assertIn("v1", claude_cfg["mcpServers"])
        self.assertIn("v2", claude_cfg["mcpServers"])

        # Cursor (unconnected) MUST stay untouched
        clients_by_id = {c["id"]: c for c in inspect_all_clients(home=self.cli_home)}
        self.assertEqual(clients_by_id["cursor"]["configured_servers"], {})

        # Manually disconnect v2 -> added to ignored_remote_vaults, NOT resurrected
        rem_res = self.state_b.remove_vault_detailed("v2")
        self.assertTrue(rem_res["removed"])
        rem_doc = json.loads((self.cli_cfg / "remotes.json").read_text(encoding="utf-8"))
        self.assertIn("v2", rem_doc.get("ignored_remote_vaults", {}).get(self.srv_url, []))

        sync_again = self.state_b.sync_remote_gateways(sync_clients=True)
        self.assertEqual(sync_again["added"], [])
        self.assertEqual([v["id"] for v in self.state_b.list_vaults_detailed(refresh_remote=True)], ["v1"])

        # Explicit reconnect clears ignore list and restores v2
        self.state_b.connect_remote_gateway(
            gateway_url=self.srv_url,
            token=self.tok,
            selected_remote_ids=["v2"],
            sync_clients=False,
        )
        rem_doc2 = json.loads((self.cli_cfg / "remotes.json").read_text(encoding="utf-8"))
        self.assertNotIn(self.srv_url, rem_doc2.get("ignored_remote_vaults", {}))

    def test_unreachable_gateway_keeps_existing_entries(self) -> None:
        self.state_b.connect_remote_gateway(gateway_url=self.srv_url, token=self.tok, sync_clients=False)
        res = reconcile_remote_gateways_in_config(
            self.cli_cfg,
            pre_probed={(self.srv_url, self.tok): (None, "connection refused")},
        )
        self.assertEqual(res["added"], [])
        listed = self.state_b.list_vaults_detailed(skip_remote_probe=True)
        self.assertEqual([v["id"] for v in listed], ["v1"])

    def test_kb_hub_autodiscovers_new_remote_vault_without_console_state(self) -> None:
        self.state_b.connect_remote_gateway(gateway_url=self.srv_url, token=self.tok, sync_clients=False)
        self._add_v2_on_server()

        hub = KBHubService(
            config_dir=self.cli_cfg,
            start_reaper=False,
            auto_discover_remotes=True,
            remote_discover_ttl_sec=1.0,
        )
        try:
            disc = hub.tool_discover({"query": "远端"})
            ids = sorted(v["id"] for v in disc["vaults"])
            self.assertEqual(ids, ["v1", "v2"])
        finally:
            hub.close()

    def test_reconcile_auto_enables_on_egress_upgrade_only_once(self) -> None:
        self.state_b.connect_remote_gateway(gateway_url=self.srv_url, token=self.tok, sync_clients=False)
        # Seed cached_llm_egress='undeclared' and llm_compiler model, with v1 disabled
        cpath = self.cli_cfg / "console.json"
        cdata = json.loads(cpath.read_text(encoding="utf-8"))
        cdata["llm_compiler"] = {"base_url": "https://api.example.com/v1", "model": "test-model"}
        for v in cdata["vaults"]:
            if v["id"] == "v1":
                v["cached_llm_egress"] = "undeclared"
                v["cached_vault_llm_egress"] = "undeclared"
        cdata.setdefault("assistant", {})["enabled_vaults"] = {}
        cpath.write_text(json.dumps(cdata, ensure_ascii=False), encoding="utf-8")

        probe_allow = {
            (self.srv_url, self.tok): (
                {
                    "uid": "u1",
                    "groups": ["all"],
                    "vaults": [
                        {
                            "remote_vault_id": "v1",
                            "name": "一号库",
                            "layout": "zh",
                            "docs": 1,
                            "sections": 1,
                            "sensitive": False,
                            "llm_egress": "allow",
                            "vault_llm_egress": "allow",
                            "domain_profile": {},
                            "supports_search": True,
                            "generated_at": "",
                        }
                    ],
                },
                "",
            )
        }
        reconcile_remote_gateways_in_config(self.cli_cfg, pre_probed=probe_allow)
        after_up = json.loads(cpath.read_text(encoding="utf-8"))
        ev = after_up["assistant"]["enabled_vaults"]
        self.assertIn("v1", ev)
        self.assertEqual(ev["v1"]["model"], "test-model")

        # User manually disables v1 while it stays 'allow' -> subsequent reconcile must NOT resurrect it
        ev.pop("v1", None)
        cpath.write_text(json.dumps(after_up, ensure_ascii=False), encoding="utf-8")
        reconcile_remote_gateways_in_config(self.cli_cfg, pre_probed=probe_allow)
        after_stay = json.loads(cpath.read_text(encoding="utf-8"))
        self.assertNotIn("v1", after_stay["assistant"]["enabled_vaults"])


if __name__ == "__main__":
    unittest.main()
