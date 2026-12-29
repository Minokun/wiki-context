"""P2 tests: 19-client `mode='hub'` migration, O(1) trigger layer, preview diff, rollback, and 100-vault smoke."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wiki_context.agent_triggers import (  # noqa: E402
    _resolve_trigger_topology,
    build_session_bootstrap,
    collect_vault_summaries,
    render_managed_rule_block,
    render_skill_markdown,
    run_session_hook,
)
from wiki_context.clients import (  # noqa: E402
    CLIENT_BY_ID,
    CLIENT_SPECS,
    discover_vaults_from_clients,
    explicit_kb_user,
    inspect_client,
    preview_client_mcp_diff,
    sync_client_mcp_config,
)
from wiki_context.console import ConsoleState  # noqa: E402
from wiki_context.kb_hub import HUB_TOOLS_SPEC, KBHubService  # noqa: E402
from wiki_context.search import GlobalSQLiteBudget  # noqa: E402


def _seed_console(cfg_dir: Path, vaults: list[dict], *, topology: str = "hub", mem_enabled: bool = True) -> None:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "console.json").write_text(
        json.dumps(
            {
                "client_mcp_topology": topology,
                "memory_mcp_enabled": mem_enabled,
                "vaults": vaults,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


class TestClientsHubMigration(unittest.TestCase):
    def test_explicit_kb_user_rejects_os_user_and_sentinels(self) -> None:
        with mock.patch.dict(os.environ, {"USER": "alice_os"}, clear=True):
            self.assertEqual(explicit_kb_user(), "")
        with mock.patch.dict(os.environ, {"WCTX_USER": "anonymous"}, clear=True):
            self.assertEqual(explicit_kb_user(), "")
        with mock.patch.dict(os.environ, {"WCTX_USER": "local"}, clear=True):
            self.assertEqual(explicit_kb_user(), "")
        with mock.patch.dict(os.environ, {"WCTX_USER": "alice"}, clear=True):
            self.assertEqual(explicit_kb_user(), "alice")

    def test_all_19_clients_and_magpie_roundtrip_and_identity_guardrails(self) -> None:
        self.assertEqual(len(CLIENT_SPECS), 19)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cfg_dir = Path(td) / "cfg"
            v_local = Path(td) / "v_local"
            v_local.mkdir(parents=True)
            _seed_console(cfg_dir, [{"id": "v1", "name": "V1", "kind": "local", "path": str(v_local)}])

            # Pre-populate Magpie library with a third-party MCP entry
            magpie = home / ".config" / "magpie" / "library.json"
            magpie.parent.mkdir(parents=True, exist_ok=True)
            magpie.write_text(
                json.dumps({"mcp": [{"name": "third-party", "command": "npx", "args": ["foo"]}], "applied": {}}),
                encoding="utf-8",
            )

            desired = [
                {"server_name": "wiki-kb", "mode": "hub", "config_dir": str(cfg_dir)},
                {"server_name": "wiki-memory", "mode": "memory", "config_dir": str(cfg_dir)},
            ]

            clean_env = {"USER": "os_leak_user"}
            for _k in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA", "SYSTEMROOT"):
                if _k in os.environ:
                    clean_env[_k] = os.environ[_k]
            with mock.patch.dict(os.environ, clean_env, clear=True):
                for spec in CLIENT_SPECS:
                    cpath = spec.config_path(home)
                    cpath.parent.mkdir(parents=True, exist_ok=True)
                    # Seed a pre-existing file so `.wctx.bak` creation is verified.
                    if spec.format == "codex-toml":
                        cpath.write_text('[mcp_servers.other]\ncommand = "npx"\nargs = ["x"]\n', encoding="utf-8")
                    elif spec.format == "hermes-yaml":
                        cpath.write_text("mcp_servers:\n  other:\n    command: 'npx'\n    args:\n      - 'x'\n", encoding="utf-8")
                    elif spec.format == "dsh-yaml":
                        cpath.write_text("- insert:\n    - id: 'other-mcp'\n      name: 'other'\n", encoding="utf-8")
                    else:
                        rk = "servers" if spec.format == "vscode-json" else (
                            "context_servers" if spec.format == "zed-json" else (
                                "mcp" if spec.format == "opencode-json" else "mcpServers"
                            )
                        )
                        cpath.write_text(json.dumps({rk: {"other": {"command": "npx", "args": ["x"]}}}), encoding="utf-8")

                    sync_client_mcp_config(
                        spec.id,
                        desired,
                        remove_unlisted_wctx=True,
                        home=home,
                        config_dir=cfg_dir,
                    )
                    self.assertTrue(cpath.with_name(f"{cpath.name}.wctx.bak").is_file(), spec.id)
                    raw_text = cpath.read_text(encoding="utf-8")
                    self.assertNotIn("os_leak_user", raw_text, spec.id)
                    self.assertNotIn("WCTX_INTERNAL_MODEL", raw_text, spec.id)
                    self.assertNotIn("WCTX_GROUPS", raw_text, spec.id)
                    self.assertIn("other", raw_text, spec.id)

                    inspected = inspect_client(spec, home=home)["configured_servers"]
                    self.assertEqual(inspected["wiki-kb"]["mode"], "hub", spec.id)
                    self.assertEqual(inspected["wiki-memory"]["mode"], "memory", spec.id)

                # Magpie preserved third-party and added wiki-kb/wiki-memory without OS USER
                mag_text = magpie.read_text(encoding="utf-8")
                self.assertIn("third-party", mag_text)
                self.assertIn("wiki-kb", mag_text)
                self.assertIn("wiki-memory", mag_text)
                self.assertNotIn("os_leak_user", mag_text)

                # discover_vaults_from_clients ignores hub and memory
                self.assertEqual(discover_vaults_from_clients(home=home), [])

                # DSH remove_unlisted_wctx=False preserves hub
                sync_client_mcp_config(
                    "dsh",
                    [{"server_name": "wiki-memory", "mode": "memory", "config_dir": str(cfg_dir)}],
                    remove_unlisted_wctx=False,
                    home=home,
                    config_dir=cfg_dir,
                )
                dsh_after = inspect_client(CLIENT_BY_ID["dsh"], home=home)["configured_servers"]
                self.assertIn("wiki-kb", dsh_after)
                self.assertEqual(dsh_after["wiki-kb"]["mode"], "hub")

            # Explicit WCTX_USER IS emitted for hub/memory when configured
            with mock.patch.dict(os.environ, {"WCTX_USER": "explicit_alice"}, clear=True):
                sync_client_mcp_config("claude", desired, home=home, config_dir=cfg_dir)
                self.assertIn("explicit_alice", CLIENT_BY_ID["claude"].config_path(home).read_text(encoding="utf-8"))


class TestO1TriggerLayer(unittest.TestCase):
    def test_three_state_topology_empty_guard_and_o1_size_with_20_vaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            vaults = [
                {
                    "id": f"v-{i:02d}",
                    "name": f"专业知识库-{i:02d}",
                    "kind": "local" if i % 4 else "remote",
                    "path": str(Path(td) / f"v{i}") if i % 4 else "",
                    "sensitive": (i % 5 == 0),
                    "cached_sensitive": (i % 5 == 0) if i % 4 == 0 else False,
                    "domain_profile": {"domain": f"领域{i}", "entity_hints": [f"实体{i}"]},
                }
                for i in range(20)
            ]
            # 1. hub + memory_mcp_enabled=False -> all 4 renderers still emit wiki-kb!
            _seed_console(cfg_dir, vaults, topology="hub", mem_enabled=False)
            hub_only = [{"server_name": "wiki-kb", "mode": "hub", "config_dir": str(cfg_dir)}]
            self.assertEqual(_resolve_trigger_topology(hub_only, config_dir=cfg_dir), "hub")
            self.assertEqual(collect_vault_summaries(hub_only, config_dir=cfg_dir), [])

            rule_nomem = render_managed_rule_block(hub_only, config_dir=cfg_dir)
            self.assertIn("wiki-kb.kb_context", rule_nomem)
            self.assertNotIn("v-05", rule_nomem)

            skill_nomem = render_skill_markdown(hub_only, config_dir=cfg_dir)
            self.assertIn("kb_discover", skill_nomem)
            self.assertIn("kb_context", skill_nomem)
            self.assertNotIn("v-05", skill_nomem)

            boot_nomem = build_session_bootstrap(config_dir=cfg_dir)
            self.assertIn("20 total", boot_nomem)
            self.assertIn("wiki-kb.kb_context", boot_nomem)
            self.assertNotIn("v-05", boot_nomem)

            dsh_out, dsh_rc = run_session_hook("dsh", config_dir=cfg_dir, stdin_text="{}")
            self.assertEqual(dsh_rc, 0)
            self.assertIn("wiki-kb", dsh_out)
            self.assertIn("20 vaults", dsh_out)

            # 2. hub + memory=True -> O(1) managed rule block (<= 1,800 chars with 20 vaults)
            _seed_console(cfg_dir, vaults, topology="hub", mem_enabled=True)
            hub_mem = [
                {"server_name": "wiki-kb", "mode": "hub", "config_dir": str(cfg_dir)},
                {"server_name": "wiki-memory", "mode": "memory", "config_dir": str(cfg_dir)},
            ]
            rule_full = render_managed_rule_block(hub_mem, config_dir=cfg_dir)
            self.assertLessEqual(len(rule_full), 1800, f"rule block too big: {len(rule_full)}")
            self.assertIn("wiki-kb.kb_context", rule_full)
            self.assertIn("memory_recall", rule_full)

            # 3. Pure http/bridge desired list forces legacy topology
            remote_only = [{"server_name": "rem", "mode": "http", "url": "http://127.0.0.1:8090/mcp/rem"}]
            self.assertEqual(_resolve_trigger_topology(remote_only, config_dir=cfg_dir), "legacy")
            self.assertEqual(_resolve_trigger_topology([], config_dir=cfg_dir), "legacy")
            self.assertEqual(_resolve_trigger_topology([{"server_name": "wiki-memory", "mode": "memory"}], config_dir=cfg_dir), "legacy")


class TestPreviewDiffAndRollback(unittest.TestCase):
    def test_preview_diff_and_legacy_hub_legacy_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cfg_dir = Path(td) / "cfg"
            v1 = Path(td) / "v1"
            v2 = Path(td) / "v2"
            v1.mkdir()
            v2.mkdir()
            state = ConsoleState(config_dir=cfg_dir, client_home=home, enable_watcher=False)
            try:
                _seed_console(
                    cfg_dir,
                    [
                        {"id": "alpha", "name": "Alpha", "kind": "local", "path": str(v1)},
                        {"id": "beta", "name": "Beta", "kind": "local", "path": str(v2)},
                    ],
                    topology="legacy",
                    mem_enabled=True,
                )
                # 1. Start in legacy mode
                leg_desired = state.build_desired_client_servers(mode="auto")
                self.assertEqual({s["server_name"] for s in leg_desired}, {"alpha", "beta", "wiki-memory"})
                # Pure http mode never emits wiki-kb or wiki-memory
                http_desired = state.build_desired_client_servers(mode="http", gateway_url="http://127.0.0.1:8090", topology="hub")
                self.assertEqual({s["server_name"] for s in http_desired}, {"alpha", "beta"})

                sync_client_mcp_config("claude", leg_desired, home=home, config_dir=cfg_dir)

                # 2. Preview switch to hub
                hub_desired = state.build_desired_client_servers(mode="auto", topology="hub")
                self.assertEqual({s["server_name"] for s in hub_desired}, {"wiki-kb", "wiki-memory"})
                diff = preview_client_mcp_diff("claude", hub_desired, remove_unlisted_wctx=True, home=home)
                self.assertEqual(diff["will_add"], ["wiki-kb"])
                self.assertEqual(diff["will_keep"], ["wiki-memory"])
                self.assertEqual(diff["will_remove"], ["alpha", "beta"])

                # 3. Apply hub -> rollback to legacy -> re-apply hub
                state.set_client_mcp_topology("hub")
                sync_client_mcp_config("claude", hub_desired, home=home, config_dir=cfg_dir)
                self.assertEqual(set(inspect_client(CLIENT_BY_ID["claude"], home=home)["configured_servers"].keys()), {"wiki-kb", "wiki-memory"})

                state.set_client_mcp_topology("legacy")
                leg2 = state.build_desired_client_servers(mode="auto")
                sync_client_mcp_config("claude", leg2, home=home, config_dir=cfg_dir)
                self.assertEqual(set(inspect_client(CLIENT_BY_ID["claude"], home=home)["configured_servers"].keys()), {"alpha", "beta", "wiki-memory"})

                state.set_client_mcp_topology("hub")
                hub2 = state.build_desired_client_servers(mode="auto")
                sync_client_mcp_config("claude", hub2, home=home, config_dir=cfg_dir)
                self.assertEqual(set(inspect_client(CLIENT_BY_ID["claude"], home=home)["configured_servers"].keys()), {"wiki-kb", "wiki-memory"})

                # Verify console HTTP /api/overview exposes client_mcp_topology + hub_configured + synced status
                import re
                import urllib.request
                from wiki_context.console import create_console_server
                srv = create_console_server(state, host="127.0.0.1", port=0)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    with urllib.request.urlopen(f"{base}/", timeout=5) as r_idx:
                        html = r_idx.read().decode("utf-8")
                    m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
                    self.assertIsNotNone(m)
                    csrf_tok = m.group(1)
                    req = urllib.request.Request(f"{base}/api/overview", headers={"X-WCTX-CSRF": csrf_tok})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        ov = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(ov["client_mcp_topology"], "hub")
                    claude_ov = next(c for c in ov["clients"] if c["id"] == "claude")
                    self.assertTrue(claude_ov["hub_configured"])
                    self.assertEqual(claude_ov["sync_status"], "synced")
                    self.assertEqual(claude_ov["matched_count"], claude_ov["total_vaults"])
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                state.close()


class TestHundredVaultHubSmoke(unittest.TestCase):
    def test_100_vault_registry_constrained_budget_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            vaults = []
            for i in range(100):
                vp = Path(td) / f"v-{i:03d}"
                vp.mkdir()
                (vp / "vault.json").write_text(
                    json.dumps(
                        {
                            "name": f"库{i:03d}",
                            "sensitive": False,
                            "domain_profile": {
                                "domain": f"工程专题域 {i:03d}",
                                "entity_hints": [f"设备{i:03d}", "标准"],
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                vaults.append({"id": f"v-{i:03d}", "name": f"库{i:03d}", "kind": "local", "path": str(vp)})
            _seed_console(cfg_dir, vaults, topology="hub")

            budget = GlobalSQLiteBudget(soft_nofile=256)
            self.assertEqual(budget.tier, "constrained")
            self.assertEqual(budget.total_budget, 32)
            t0 = time.perf_counter()
            hub = KBHubService(config_dir=cfg_dir, sqlite_budget=budget, start_reaper=False)
            try:
                resp = hub.tool_discover({"query": "设备042"})
                cold_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(cold_ms, 1500.0, f"cold discover too slow: {cold_ms:.1f}ms")
                self.assertEqual(resp["vaults"][0]["id"], "v-042")

                tools_resp = hub.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(len(tools_resp["result"]["tools"]), 7)
                self.assertLessEqual(len(json.dumps(HUB_TOOLS_SPEC, ensure_ascii=False)), 4500)

                def _worker(idx: int) -> str:
                    r = hub.tool_discover({"query": f"设备{idx:03d}"})
                    return r["vaults"][0]["id"]

                with ThreadPoolExecutor(max_workers=8) as pool:
                    out = list(pool.map(_worker, range(40)))
                self.assertEqual(out[0], "v-000")
                self.assertEqual(out[39], "v-039")
                st = hub.tool_status({})
                self.assertEqual(st["registered_vaults"], 100)
                self.assertLessEqual(len(st["loaded_vaults"]), st["max_loaded_vaults"])
            finally:
                hub.close()
            self.assertEqual(budget.stats()["in_use"], 0)


if __name__ == "__main__":
    unittest.main()
