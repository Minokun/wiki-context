"""Tests for automatic AI client trigger layer (`agent_triggers.py`), SessionStart hooks, and Magpie WCTX_CLIENT fix."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.agent_triggers import (  # noqa: E402
    AGY_HOOK_KEY,
    MANAGED_BEGIN,
    MANAGED_END,
    build_session_bootstrap,
    inspect_client_triggers,
    run_session_hook,
)
from wiki_context.clients import (  # noqa: E402
    disconnect_client_mcp_config,
    inspect_all_clients,
    sync_client_mcp_config,
)
from wiki_context.config import save_domain_profile  # noqa: E402
from wiki_context.console import ConsoleState  # noqa: E402
from wiki_context.mcp_server import KBService, handle_jsonrpc_message  # noqa: E402
from wiki_context.memory import MemoryEngine  # noqa: E402
from wiki_context.memory_mcp import GlobalMemoryService, handle_memory_jsonrpc_message  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestAgentTriggers(unittest.TestCase):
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

    def _init_sample_project(self, name: str = "demo-repo") -> Path:
        repo = self.root / name
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", f"https://github.com/acme/{name}.git"],
            cwd=repo,
            check=True,
        )
        return repo

    def test_session_bootstrap_and_hooks_resolve_project_and_vaults(self) -> None:
        cfg_dir = self.root / "wctx_home"
        home = self.root / "home"
        home.mkdir(parents=True)

        # Empty config_dir -> hook outputs "{}" gracefully
        out_empty, rc_empty = run_session_hook("agy", config_dir=cfg_dir, stdin_text="not-json")
        self.assertEqual(rc_empty, 0)
        self.assertEqual(out_empty, "{}")

        vault = self.root / "tech_vault"
        init_vault(vault, name="弓网科技", layout="zh")
        save_domain_profile(
            vault,
            {
                "domain": "轨道交通弓网与接触网检测算法",
                "entity_hints": ["受电弓", "接触线", "6C"],
                "query_tips": "按检测对象与模块检索",
            },
        )
        sync_vault(vault)

        repo = self._init_sample_project("alpha-app")
        st = ConsoleState(
            config_dir=cfg_dir,
            extra_vault_specs={"wiki": vault},
            client_home=home,
            enable_watcher=False,
        )
        try:
            st.set_memory_mcp_enabled(True)
            eng = MemoryEngine(cfg_dir / "memory", flat_layout=False)
            eng.save("全局偏好看结论再看细节", kind="preference", scope="global", triggers=["输出风格"])
            eng.save(
                "alpha-app 必须使用 pytest -q 跑回归",
                kind="fact",
                scope="project",
                project="github.com/acme/alpha-app",
                triggers=["测试命令"],
            )
            eng.save(
                "other-app 使用 npm test",
                kind="fact",
                scope="project",
                project="github.com/acme/other-app",
                triggers=["前端测试"],
            )
        finally:
            st.close()

        md = build_session_bootstrap(config_dir=cfg_dir, workspace_path=str(repo))
        self.assertIn("`wiki`（「弓网科技」）", md)
        self.assertIn("轨道交通弓网与接触网检测算法", md)
        self.assertIn("github.com/acme/alpha-app", md)
        self.assertIn("全局偏好看结论再看细节", md)
        self.assertIn("alpha-app 必须使用 pytest -q 跑回归", md)
        self.assertNotIn("other-app 使用 npm test", md)
        self.assertIn("`project=", md)

        # AGY stdin contract (workspacePaths)
        agy_out, agy_rc = run_session_hook(
            "agy",
            config_dir=cfg_dir,
            stdin_text=json.dumps({"workspacePaths": [str(repo)], "cwd": str(home)}),
        )
        self.assertEqual(agy_rc, 0)
        agy_obj = json.loads(agy_out)
        sys_msg = agy_obj["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("alpha-app 必须使用 pytest -q 跑回归", sys_msg)

        # Claude Code stdin contract (cwd)
        claude_out, claude_rc = run_session_hook(
            "claude",
            config_dir=cfg_dir,
            stdin_text=json.dumps({"cwd": str(repo)}),
        )
        self.assertEqual(claude_rc, 0)
        claude_obj = json.loads(claude_out)
        self.assertEqual(claude_obj["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("`wiki`（「弓网科技」）", claude_obj["hookSpecificOutput"]["additionalContext"])

    def test_sync_and_disconnect_triggers_across_clients_and_magpie_fix(self) -> None:
        home = self.root / "home"
        cfg_dir = self.root / "wctx_home"

        # Pre-seed user files across clients to ensure zero-loss merging and clean removal
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".gemini" / "GEMINI.md").write_text("# My Personal AGY Rules\n\nKeep code simple.\n", encoding="utf-8")
        (home / ".gemini" / "config" / "hooks.json").write_text(
            json.dumps({"custom-lint": {"enabled": True, "PostToolUse": []}}, indent=2) + "\n",
            encoding="utf-8",
        )

        (home / ".claude").mkdir(parents=True)
        (home / ".claude.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
        (home / ".claude" / "CLAUDE.md").write_text("# Claude User Rules\n", encoding="utf-8")
        (home / ".claude" / "settings.json").write_text(
            json.dumps(
                {
                    "model": "sonnet",
                    "hooks": {
                        "SessionStart": [{"hooks": [{"type": "command", "command": "/usr/local/bin/cc-status"}]}],
                        "Stop": [{"hooks": [{"type": "command", "command": "/usr/local/bin/cc-status"}]}],
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        (home / ".codex").mkdir(parents=True)
        (home / ".codex" / "AGENTS.md").write_text("## Global Memory\n\nExisting note.\n", encoding="utf-8")
        (home / ".cursor").mkdir(parents=True)

        (home / ".config" / "magpie").mkdir(parents=True)
        (home / ".config" / "magpie" / "library.json").write_text('{"mcp": [], "applied": {}}\n', encoding="utf-8")

        vault = self.root / "v1"
        init_vault(vault, name="量化", layout="zh")
        save_domain_profile(vault, {"domain": "股票量化交易与技术分析", "entity_hints": ["A股", "因子"]})
        sync_vault(vault)

        st = ConsoleState(
            config_dir=cfg_dir,
            extra_vault_specs={"wiki-2": vault},
            client_home=home,
            enable_watcher=False,
        )
        try:
            st.set_memory_mcp_enabled(True)
            desired = st.build_desired_client_servers()
            for cid in ("agy", "claude", "codex", "cursor"):
                res = sync_client_mcp_config(
                    cid,
                    desired,
                    remove_unlisted_wctx=True,
                    home=home,
                    config_dir=cfg_dir,
                )
                self.assertTrue(res["triggers"]["supported"], cid)

            # Idempotent second sync should make zero changes
            res2 = sync_client_mcp_config(
                "claude",
                desired,
                remove_unlisted_wctx=True,
                home=home,
                config_dir=cfg_dir,
            )
            self.assertEqual(res2["triggers"]["updated"], [])

            # Inspect clients reports trigger flags
            by_id = {c["id"]: c for c in inspect_all_clients(home=home)}
            self.assertTrue(by_id["agy"]["triggers_configured"])
            self.assertEqual(set(by_id["agy"]["trigger_items"]), {"hook", "skill", "rule"})
            self.assertTrue(by_id["claude"]["triggers_configured"])
            self.assertEqual(set(by_id["claude"]["trigger_items"]), {"hook", "rule"})
            self.assertTrue(by_id["codex"]["triggers_configured"])
            self.assertTrue(by_id["cursor"]["triggers_configured"])

            # Verify AGY files & custom rules preserved
            hooks_obj = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("custom-lint", hooks_obj)
            self.assertIn(AGY_HOOK_KEY, hooks_obj)
            agy_cmd = hooks_obj[AGY_HOOK_KEY]["SessionStart"][0]["command"]
            self.assertIn("hook agy", agy_cmd)
            self.assertIn("--config-dir", agy_cmd)

            agy_skill = (home / ".gemini" / "config" / "skills" / "wiki-context" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("股票量化交易与技术分析", agy_skill)
            gemini_md = (home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
            self.assertIn("# My Personal AGY Rules", gemini_md)
            self.assertIn(MANAGED_BEGIN, gemini_md)

            # Verify Claude settings preserved cc-status and added wctx hook claude
            c_settings = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(c_settings["model"], "sonnet")
            ss_cmds = [
                h["command"]
                for entry in c_settings["hooks"]["SessionStart"]
                for h in entry["hooks"]
            ]
            self.assertIn("/usr/local/bin/cc-status", ss_cmds)
            self.assertEqual(sum("hook claude" in c for c in ss_cmds), 1)
            self.assertIn("Stop", c_settings["hooks"])

            # Verify Magpie library does NOT stamp WCTX_CLIENT="cursor"
            magpie_lib = json.loads((home / ".config" / "magpie" / "library.json").read_text(encoding="utf-8"))
            for m in magpie_lib["mcp"]:
                self.assertNotIn("WCTX_CLIENT", m.get("env", {}))

            # Disconnecting agy & claude removes managed triggers cleanly while preserving user content
            disconnect_client_mcp_config("agy", home=home, config_dir=cfg_dir)
            hooks_after = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("custom-lint", hooks_after)
            self.assertNotIn(AGY_HOOK_KEY, hooks_after)
            self.assertFalse((home / ".gemini" / "config" / "skills" / "wiki-context" / "SKILL.md").exists())
            gemini_after = (home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
            self.assertIn("# My Personal AGY Rules", gemini_after)
            self.assertNotIn(MANAGED_BEGIN, gemini_after)
            self.assertNotIn(MANAGED_END, gemini_after)

            disconnect_client_mcp_config("claude", home=home, config_dir=cfg_dir)
            c_after = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            ss_after = [
                h["command"]
                for entry in c_after["hooks"]["SessionStart"]
                for h in entry["hooks"]
            ]
            self.assertEqual(ss_after, ["/usr/local/bin/cc-status"])
            claude_md_after = (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("# Claude User Rules", claude_md_after)
            self.assertNotIn(MANAGED_BEGIN, claude_md_after)

            disconnect_client_mcp_config("codex", home=home, config_dir=cfg_dir)
            codex_after = (home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("## Global Memory", codex_after)
            self.assertNotIn(MANAGED_BEGIN, codex_after)

            disconnect_client_mcp_config("cursor", home=home, config_dir=cfg_dir)
            self.assertFalse((home / ".cursor" / "skills" / "wiki-context" / "SKILL.md").exists())
        finally:
            st.close()

    def test_mcp_initialize_normalizes_client_name_when_env_unset(self) -> None:
        old_cli = os.environ.pop("WCTX_CLIENT", None)
        try:
            cfg_dir = self.root / "wctx_home"
            svc_mem = GlobalMemoryService(config_dir=cfg_dir)
            handle_memory_jsonrpc_message(
                svc_mem,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "Antigravity IDE"}},
                },
            )
            self.assertEqual(svc_mem.client_name, "agy")

            vault = self.root / "v_kb"
            init_vault(vault, name="kb", layout="en")
            sync_vault(vault)
            svc_kb = KBService(vault)
            try:
                handle_jsonrpc_message(
                    svc_kb,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "Claude Code"}},
                    },
                )
                self.assertEqual(svc_kb.client_name, "claude")
            finally:
                svc_kb.close()

            svc_hermes = KBService(vault)
            try:
                handle_jsonrpc_message(
                    svc_hermes,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "Hermes Agent"}},
                    },
                )
                self.assertEqual(svc_hermes.client_name, "hermes")
            finally:
                svc_hermes.close()
        finally:
            if old_cli is not None:
                os.environ["WCTX_CLIENT"] = old_cli

    def test_hermes_sync_and_disconnect_triggers_skill_and_soul_md(self) -> None:
        cfg_dir = self.root / "wctx_home_hermes"
        home = self.root / "hermes_user_home"
        hermes_dir = home / ".hermes"
        hermes_dir.mkdir(parents=True)
        (hermes_dir / "config.yaml").write_text("model: test\n", encoding="utf-8")
        (hermes_dir / "SOUL.md").write_text("You are Hermes Agent. Be direct.\n", encoding="utf-8")

        vault = self.root / "hermes_vault"
        init_vault(vault, name="HermesVault", layout="zh")
        save_domain_profile(
            vault,
            {
                "domain": "量化研究与系统架构文档",
                "entity_hints": ["回测引擎", "因子库"],
                "query_tips": "按模块名称检索",
            },
        )
        sync_vault(vault)

        st = ConsoleState(
            config_dir=cfg_dir,
            extra_vault_specs={"wiki": vault},
            client_home=home,
            enable_watcher=False,
        )
        try:
            st.set_memory_mcp_enabled(True)
            desired = st.build_desired_client_servers()
            sync_client_mcp_config("hermes", desired, home=home, config_dir=cfg_dir)

            trig = inspect_client_triggers("hermes", home=home, config_dir=cfg_dir)
            self.assertEqual(trig, {"supported": True, "configured": True, "items": ["skill", "rule"]})

            skill_file = hermes_dir / "skills" / "wiki-context" / "SKILL.md"
            self.assertTrue(skill_file.is_file())
            skill_txt = skill_file.read_text(encoding="utf-8")
            self.assertIn("name: wiki-context", skill_txt)
            self.assertIn("量化研究与系统架构文档", skill_txt)

            soul_txt = (hermes_dir / "SOUL.md").read_text(encoding="utf-8")
            self.assertIn("You are Hermes Agent. Be direct.", soul_txt)
            self.assertIn(MANAGED_BEGIN, soul_txt)
            self.assertIn(MANAGED_END, soul_txt)

            disconnect_client_mcp_config("hermes", home=home, config_dir=cfg_dir)
            self.assertFalse(skill_file.exists())
            soul_after = (hermes_dir / "SOUL.md").read_text(encoding="utf-8")
            self.assertIn("You are Hermes Agent. Be direct.", soul_after)
            self.assertNotIn(MANAGED_BEGIN, soul_after)
            self.assertNotIn(MANAGED_END, soul_after)

            trig_after = inspect_client_triggers("hermes", home=home, config_dir=cfg_dir)
            self.assertEqual(trig_after, {"supported": True, "configured": False, "items": []})
        finally:
            st.close()


if __name__ == "__main__":
    unittest.main()
