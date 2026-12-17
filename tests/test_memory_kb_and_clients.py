"""Phase 2 tests: Wiki-anchored errata pin rendering, wiki_memory_recall, ACL preservation, and clients.py memory sync."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.clients import (  # noqa: E402
    discover_vaults_from_clients,
    inspect_all_clients,
    render_client_snippet,
    sync_client_mcp_config,
)
from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.console import ConsoleState  # noqa: E402
from wiki_context.context import PrefixACLPolicy, Principal  # noqa: E402
from wiki_context.mcp_server import KBService, handle_jsonrpc_message  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestMemoryKBAndClients(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._old_user = os.environ.get("WCTX_USER")
        os.environ["WCTX_USER"] = "tester"

    def tearDown(self) -> None:
        if self._old_user is None:
            os.environ.pop("WCTX_USER", None)
        else:
            os.environ["WCTX_USER"] = self._old_user
        self._td.cleanup()

    def test_wiki_anchored_errata_pin_renders_under_wiki_block(self) -> None:
        vault = self.root / "kb"
        init_vault(vault, name="kb", layout="zh")
        (vault / "史料" / "公开").mkdir(parents=True, exist_ok=True)
        (vault / "史料" / "公开" / "gateway.md").write_text(
            "# Gateway Spec\n\n默认限流阈值为 5000 RPS。\n",
            encoding="utf-8",
        )
        cfg = VaultConfig.load(vault)
        cfg.wiki_root.mkdir(parents=True, exist_ok=True)
        (cfg.wiki_root / "网关限流.md").write_text(
            "---\ntitle: 网关限流\nsources:\n  - 史料/公开/gateway.md\n---\n"
            "# 网关限流\n\n## 核心指标\n网关限流阈值记录为 5000 RPS。\n",
            encoding="utf-8",
        )
        sync_vault(vault)

        svc = KBService(vault)
        try:
            r_rem = handle_jsonrpc_message(
                svc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "wiki_remember",
                        "arguments": {
                            "text": "该 Wiki 页面里的 5000 RPS 已在热修后调整为 12000 RPS。",
                            "kind": "errata",
                            "related_sources": ["知识库/网关限流.md"],
                            "triggers": ["限流阈值变更", "网关QPS"],
                        },
                    },
                },
            )
            assert r_rem is not None
            rem_out = json.loads(r_rem["result"]["content"][0]["text"])
            self.assertTrue(rem_out["saved"])
            nid = rem_out["note_id"]

            ctx = svc.tool_context({"question": "网关限流 5000 RPS 核心指标"})
            md = ctx["context_markdown"]
            self.assertIn(f"知识页勘误/变更通知 {nid}", md)
            self.assertIn("12000 RPS", md)

            # wiki_memory_recall finds it by colloquial trigger & respects ACL
            r_rec = handle_jsonrpc_message(
                svc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "wiki_memory_recall", "arguments": {"query": "网关QPS"}},
                },
            )
            assert r_rec is not None
            rec_out = json.loads(r_rec["result"]["content"][0]["text"])
            self.assertEqual(rec_out["count"], 1)
            self.assertEqual(rec_out["memories"][0]["id"], nid)

            # Restricted user denied access to 史料/公开 cannot see the note
            guest = Principal(uid="g", groups=("guest",))
            svc.policy = PrefixACLPolicy({"guest": {"deny": ["史料/公开"]}})
            rec_denied = svc.tool_memory_recall({"query": "网关QPS"}, principal=guest)
            self.assertEqual(rec_denied["count"], 0)
        finally:
            svc.close()

    def test_clients_sync_memory_mode_across_formats(self) -> None:
        home = self.root / "home"
        home.mkdir(parents=True)
        (home / ".claude.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
        (home / ".cursor").mkdir(parents=True)
        (home / ".codex").mkdir(parents=True)
        (home / ".dsh" / "profiles" / "desktop").mkdir(parents=True)
        (home / ".hermes").mkdir(parents=True)
        (home / ".hermes" / "config.yaml").write_text("model: test\n", encoding="utf-8")
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".config" / "magpie").mkdir(parents=True)
        (home / ".config" / "magpie" / "library.json").write_text('{"mcp": [], "applied": {}}\n', encoding="utf-8")

        vault = self.root / "v1"
        init_vault(vault, name="v1", layout="en")
        sync_vault(vault)

        cfg_dir = self.root / "wctx_home"
        st = ConsoleState(
            config_dir=cfg_dir,
            extra_vault_specs={"v1": vault},
            client_home=home,
            enable_watcher=False,
        )
        try:
            # Default: memory_mcp_enabled is True
            self.assertTrue(st.get_memory_mcp_enabled())
            d_default = st.build_desired_client_servers()
            self.assertEqual([s["server_name"] for s in d_default], ["v1", "wiki-memory"])

            st.set_memory_mcp_enabled(False)
            self.assertFalse(st.get_memory_mcp_enabled())
            d_off = st.build_desired_client_servers()
            self.assertEqual([s["server_name"] for s in d_off], ["v1"])

            st.set_memory_mcp_enabled(True)
            desired = st.build_desired_client_servers()
            self.assertEqual([s["server_name"] for s in desired], ["v1", "wiki-memory"])

            for cid in ("claude", "cursor", "agy", "codex", "dsh", "hermes", "opencode", "vscode"):
                snip = render_client_snippet(cid, desired)
                self.assertIn("wiki-memory", snip)
                self.assertIn("memory", snip)

            for cid in ("claude", "cursor", "agy", "codex", "dsh", "hermes"):
                sync_client_mcp_config(cid, desired, remove_unlisted_wctx=True, home=home)

            # Verify DSH preserves wiki-memory even with remove_unlisted_wctx=False
            sync_client_mcp_config("dsh", [{"server_name": "v1", "mode": "stdio", "vault_path": str(vault)}], remove_unlisted_wctx=False, home=home)

            inspected = {c["id"]: c for c in inspect_all_clients(home=home)}
            for cid in ("claude", "cursor", "agy", "codex", "dsh", "hermes"):
                srvs = inspected[cid]["configured_servers"]
                self.assertIn("wiki-memory", srvs)
                self.assertEqual(srvs["wiki-memory"]["mode"], "memory")
                self.assertEqual(srvs["wiki-memory"]["vault_path"], "")

            # discover_vaults_from_clients should only find real vaults, not wiki-memory
            disc = discover_vaults_from_clients(home=home)
            self.assertEqual([d["id"] for d in disc], ["v1"])

            # Console __global__ memory CRUD
            created = st.create_memory("__global__", text="优先用中文回复", kind="preference", triggers=["语言偏好"])
            self.assertEqual(created["scope"], "global")
            listed = st.list_memories("__global__")
            self.assertEqual(len(listed["notes"]), 1)
            self.assertEqual(listed["notes"][0]["triggers"], ["语言偏好"])
        finally:
            st.close()


if __name__ == "__main__":
    unittest.main()
