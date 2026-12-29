"""Memory broker delivery ("connect = subscribe").

Covers the three delivery paths that make wiki-context Agent Memory reachable from any
AI client that connects to the MCP, without per-agent adapters:
- connect-time Core Memory digest in `wiki-memory` `initialize` instructions;
- cross-project memory fusion inside local `wctx serve` vault servers;
- the DeepSeek Harness trigger client (`~/.dsh/AGENTS.md` managed routing rule).
"""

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
    MANAGED_BEGIN,
    MANAGED_END,
    dsh_plugin_path,
    inspect_client_triggers,
    run_session_hook,
    sync_client_triggers,
)
from wiki_context.clients import sync_client_mcp_config  # noqa: E402
from wiki_context.memory import TRUST_TIER_OBSERVED, MemoryEngine, MemoryNote  # noqa: E402
from wiki_context.memory_broker import MemoryBroker, is_federation_enabled, select_fusion  # noqa: E402
from wiki_context.memory_mcp import GlobalMemoryService, handle_memory_jsonrpc_message  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402

EVA_QUESTION = "EVA S31 首页的视觉方案是什么"
EVA_TEXT = "EVA S31 首页（AURA 表盘）经用户认可的视觉方案：白天晴空蓝、夜晚黑曜石暗夜加银河星云。"
RULE_TEXT = "汇报必须精炼：不要写函数名与 PID。"


def _note(i: int, text: str) -> MemoryNote:
    return MemoryNote(
        note_id=f"m{i}",
        kind="fact",
        status="active",
        author="tester",
        created_at="2026-01-01T00:00:00Z",
        related_sources=(),
        tags=(),
        text=text,
        file_path=Path(f"m{i}.md"),
        tokens=frozenset(),
    )


class TestMemoryBrokerDelivery(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.wctx_home = self.root / "wctx_home"
        self.wctx_home.mkdir(parents=True)
        self._saved = {
            k: os.environ.get(k)
            for k in ("WCTX_HOME", "WCTX_FEDERATE_MEMORY", "WCTX_MCP_MEMORY_INJECT", "WCTX_CLIENT", "WCTX_PROJECT")
        }
        os.environ["WCTX_HOME"] = str(self.wctx_home)
        for k in ("WCTX_FEDERATE_MEMORY", "WCTX_MCP_MEMORY_INJECT", "WCTX_CLIENT", "WCTX_PROJECT"):
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def _make_repo(self, name: str) -> Path:
        repo = self.root / name
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", f"https://github.com/acme/{name}.git"],
            cwd=repo,
            check=True,
        )
        return repo

    def _make_vault(self, name: str) -> Path:
        vault = self.root / name
        init_vault(vault, name=name, layout="zh")
        (vault / "史料").mkdir(parents=True, exist_ok=True)
        (vault / "史料" / "policy.md").write_text("# 保险条款\n\n保险期限为 90 天。\n", encoding="utf-8")
        sync_vault(vault)
        return vault

    def _write_console(self, vault: Path, *, enabled: bool, extra: dict | None = None) -> None:
        doc = {
            "version": 2,
            "memory_mcp_enabled": enabled,
            "vaults": [{"id": "kb", "kind": "local", "path": str(vault)}],
        }
        doc.update(extra or {})
        (self.wctx_home / "console.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    def _seed_memory(self) -> tuple[MemoryEngine, str, str]:
        eng = MemoryEngine(self.wctx_home / "memory", flat_layout=False)
        eng.save(RULE_TEXT, kind="rule", scope="global", pinned=True, author="claude", triggers=["汇报风格"])
        pk = "github.com/acme/eva-watch"
        repo = self._make_repo("eva-watch")
        note, _meta = eng.save(
            EVA_TEXT,
            kind="preference",
            scope="project",
            project=pk,
            project_path=str(repo),
            pinned=True,
            author="dsh",
            triggers=["EVA S31 首页设计", "AURA home UI"],
        )
        eng.save("other-app 的项目记忆不应出现在 EVA 会话", kind="fact", scope="project", project="github.com/acme/other-app", author="dsh")
        eng.save(" stocks 因子备忘：动量因子需要复权价格。", kind="fact", scope="global", author="claude", triggers=["动量因子"])
        return eng, pk, note.note_id

    # -- 1. wiki-memory: connect = subscribe --------------------------------- #

    def test_connect_instructions_deliver_confirmed_core_and_project_digest(self) -> None:
        eng, pk, _nid = self._seed_memory()
        agent_note, _ = eng.save("agy 私有 agent 记忆", kind="fact", scope="agent", agent="agy", author="agy")
        observed_note, _ = eng.save("未确认的会话观测", kind="fact", scope="global", trust_tier=TRUST_TIER_OBSERVED, author="harvester")

        svc = GlobalMemoryService(config_dir=self.wctx_home)
        repo = self.root / "eva-watch"
        r_init = handle_memory_jsonrpc_message(
            svc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "clientInfo": {"name": "DeepSeek Harness"},
                    "roots": [{"uri": repo.as_uri()}],
                },
            },
        )
        self.assertEqual(svc.client_name, "dsh")  # clientInfo alias, no WCTX_CLIENT env needed
        text = r_init["result"]["instructions"]
        self.assertIn("memory broker", text)
        self.assertIn("Memory digest", text)
        self.assertIn(f"Project: `{pk}`", text)
        self.assertIn(RULE_TEXT, text)
        self.assertIn(EVA_TEXT, text)
        self.assertNotIn("other-app 的项目记忆", text)
        self.assertNotIn("agy 私有 agent 记忆", text)  # another agent's agent-scoped note
        self.assertNotIn("未确认的会话观测", text)  # trust_tier < 2 never ships passively
        self.assertNotIn("动量因子", text)  # non-core global facts need an explicit recall

        # Without a workspace (shared app-level server outside any git repo): global Core only + guidance to pass `project`
        old_cwd = Path.cwd()
        os.chdir(self.root)
        try:
            svc_shared = GlobalMemoryService(config_dir=self.wctx_home)
            shared = svc_shared.connect_instructions()
            self.assertIn(RULE_TEXT, shared)
            self.assertNotIn(EVA_TEXT, shared)
            self.assertIn("none resolved", shared)

            # Fallback 1: WCTX_PROJECT resolves project digest without initialize roots
            os.environ["WCTX_PROJECT"] = str(repo)
            try:
                via_env = GlobalMemoryService(config_dir=self.wctx_home).connect_instructions()
                self.assertIn(f"Project: `{pk}`", via_env)
                self.assertIn(EVA_TEXT, via_env)
            finally:
                os.environ.pop("WCTX_PROJECT", None)

            # Fallback 2: cwd inside a git repo resolves project digest without roots or WCTX_PROJECT
            os.chdir(repo)
            via_cwd = GlobalMemoryService(config_dir=self.wctx_home).connect_instructions()
            self.assertIn(f"Project: `{pk}`", via_cwd)
            self.assertIn(EVA_TEXT, via_cwd)
        finally:
            os.chdir(old_cwd)

        # Digest respects a tight budget and the kill switch
        tight = svc.broker.build_digest(workspace_path=str(repo), max_chars=1300)
        self.assertLessEqual(len(tight), 1300)
        self.assertIn(RULE_TEXT, tight)
        os.environ["WCTX_MCP_MEMORY_INJECT"] = "0"
        self.assertEqual(svc.broker.build_digest(workspace_path=str(repo)), "")
        self.assertNotIn("Memory digest", svc.connect_instructions())
        os.environ.pop("WCTX_MCP_MEMORY_INJECT", None)

        # Incognito blocks passive delivery only; explicit recall keeps working
        incognito = self.wctx_home / "memory" / "incognito.json"
        incognito.write_text(json.dumps({"enabled": True}), encoding="utf-8")
        self.assertEqual(svc.broker.build_digest(workspace_path=str(repo)), "")
        self.assertEqual(svc.broker.fusion_lookup(EVA_QUESTION), [])
        rec = svc.tool_recall({"query": "汇报风格"})
        self.assertEqual([m["id"] for m in rec["memories"]][:1], [self._rule_id(eng)])
        incognito.unlink()

        # Explicit recall is not trust-gated: an observed note is visible on request
        ids = [m["id"] for m in svc.tool_recall({"query": "会话观测", "scope": "all"})["memories"]]
        self.assertIn(observed_note.note_id, ids)

    @staticmethod
    def _rule_id(eng: MemoryEngine) -> str:
        for n, _sc in eng.recall("汇报风格", scope="global", limit=3, record_access=False):
            if n.text == RULE_TEXT:
                return n.note_id
        return ""

    def test_digest_and_fusion_honor_private_projects(self) -> None:
        eng, pk, nid = self._seed_memory()
        self.assertIn(EVA_TEXT, MemoryBroker(self.wctx_home).build_digest(project_key=pk))
        (self.wctx_home / "console.json").write_text(
            json.dumps({"version": 2, "private_projects": ["github.com/acme/eva-watch"]}), encoding="utf-8"
        )
        self.assertNotIn(EVA_TEXT, MemoryBroker(self.wctx_home).build_digest(project_key=pk))
        self.assertEqual(
            [b["id"] for b in MemoryBroker(self.wctx_home).fusion_lookup(EVA_QUESTION)],
            [],
        )
        # the note itself is still in the store
        self.assertIsNotNone(eng.get_note(nid))

    def test_digest_reserves_budget_for_project_when_many_global_rules_exist(self) -> None:
        eng, pk, _nid = self._seed_memory()
        for idx in range(12):
            eng.save(
                f"全局强制规范 {idx:02d}：" + ("必须严格遵循统一架构边界、审计脱敏与回归门禁要求。" * 4),
                kind="rule",
                scope="global",
                pinned=True,
                author="claude",
            )
        digest = MemoryBroker(self.wctx_home).build_digest(project_key=pk)
        self.assertLessEqual(len(digest), 2400)
        self.assertIn("Core Memory — global rules", digest)
        self.assertIn("Current project — pinned rules", digest)
        self.assertIn(EVA_TEXT, digest)

    def test_select_fusion_dominance_gate(self) -> None:
        self.assertEqual(select_fusion([(_note(1, "a"), 8.0), (_note(2, "b"), 5.0)]), [])  # below the absolute floor
        self.assertEqual([n.note_id for n, _ in select_fusion([(_note(1, "a"), 60.0), (_note(2, "b"), 30.0)])], ["m1"])
        kept = select_fusion([(_note(1, "a"), 55.9), (_note(2, "b"), 35.7), (_note(3, "c"), 9.9)])
        self.assertEqual([n.note_id for n, _ in kept], ["m1", "m2"])
        self.assertEqual(len(select_fusion([( _note(i, str(i)), 40.0 - i) for i in range(6)], max_notes=2)), 2)

    # -- 2. Local vault servers: query-time fusion --------------------------- #

    def test_local_vault_server_fuses_cross_project_memory(self) -> None:
        eng, _pk, nid = self._seed_memory()
        vault = self._make_vault("kb")
        self._write_console(vault, enabled=True)
        svc = KBService(vault, local_memory=True)
        try:
            self.assertIsNotNone(svc.broker)

            out = svc.tool_context({"question": EVA_QUESTION})
            self.assertEqual([b["id"] for b in out["federated_memory_hits"]], [nid])
            self.assertEqual(out["federated_memory_hits"][0]["label"], "M1")
            self.assertEqual(out["memory_count"], 1)
            md = out["context_markdown"]
            self.assertIn("## 附加B、 跨项目记忆", md)
            self.assertIn(f"[M1 | {nid} | preference | project:eva-watch", md)
            self.assertIn(EVA_TEXT, md)
            # Vault gap is still reported honestly, plus an explicit pointer to the covering memory
            self.assertTrue(out["missing_concepts"])
            self.assertIn("EVA", out["memory_covered_concepts"])
            self.assertIn("缺词预警", md)
            self.assertIn("已被上方跨项目记忆", md)

            # Topic-adjacent but unrelated question: no passive memory injection
            out2 = svc.tool_context({"question": "保险期限是多少天"})
            self.assertEqual(out2["federated_memory_hits"], [])
            self.assertNotIn("跨项目记忆", out2["context_markdown"])
            self.assertEqual(out2["memory_count"], 0)

            # Explicit passthrough: this vault has no notes of its own, yet memory queries are answered
            rec = svc.tool_memory_recall({"query": "AURA home UI"})
            self.assertEqual(rec["count"], 0)
            self.assertEqual([g["id"] for g in rec["global_memories"]][:1], [nid])
            self.assertEqual(rec["global_source"], "wiki-memory")
            boot = svc.tool_memory_recall({})
            self.assertIn(RULE_TEXT, [g["text"] for g in boot["global_memories"]])
            self.assertNotIn("global_memories", svc.tool_memory_recall({"query": "AURA", "include_global": False}))

            # Instructions and tool descriptions advertise the attached broker
            self.assertIn("跨项目记忆已接入", svc.build_server_instructions())
            specs = {t["name"]: t for t in svc.build_tools_spec()}
            self.assertIn("global_memories", specs["wiki_memory_recall"]["description"])
            self.assertIn("project", specs["wiki_context"]["inputSchema"]["properties"])
        finally:
            svc.close()

    def test_federation_off_ramps(self) -> None:
        self._seed_memory()
        vault = self._make_vault("kb")
        self._write_console(vault, enabled=True)

        # Multi-user gateway / default construction never attaches personal memory
        self.assertTrue(is_federation_enabled(vault, allow_local=True))
        self.assertFalse(is_federation_enabled(vault, allow_local=False))
        with KBService(vault) as svc:
            self.assertIsNone(svc.broker)

        # Unregistered standalone vaults stay hermetic even when the switch is on ...
        standalone = self._make_vault("standalone")
        self.assertFalse(is_federation_enabled(standalone, allow_local=True))
        # ... unless explicitly forced, and the env switch overrides the console flag both ways
        os.environ["WCTX_FEDERATE_MEMORY"] = "1"
        self.assertTrue(is_federation_enabled(standalone, allow_local=True))
        os.environ["WCTX_FEDERATE_MEMORY"] = "0"
        self.assertFalse(is_federation_enabled(vault, allow_local=True))
        os.environ.pop("WCTX_FEDERATE_MEMORY", None)

        # Omitting memory_mcp_enabled defaults to enabled for registered local vaults
        (self.wctx_home / "console.json").write_text(
            json.dumps({"version": 2, "vaults": [{"id": "kb", "kind": "local", "path": str(vault)}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertTrue(is_federation_enabled(vault, allow_local=True))
        self.assertFalse(is_federation_enabled(standalone, allow_local=True))

        # Switch off -> no broker -> tools and instructions stay exactly as before
        self._write_console(vault, enabled=False)
        svc = KBService(vault, local_memory=True)
        try:
            self.assertIsNone(svc.broker)
            out = svc.tool_context({"question": EVA_QUESTION})
            self.assertEqual(out["federated_memory_hits"], [])
            self.assertNotIn("跨项目记忆已接入", svc.build_server_instructions())
            self.assertNotIn("global_memories", svc.tool_memory_recall({"query": "AURA home UI"}))
        finally:
            svc.close()

    # -- 3. DeepSeek Harness trigger client ---------------------------------- #

    def test_dsh_trigger_client_manages_agents_md_routing_rule(self) -> None:
        home = self.root / "home"
        (home / ".dsh" / "profiles" / "desktop").mkdir(parents=True)
        agents = home / ".dsh" / "AGENTS.md"
        agents.write_text("# 全局规则\n\n不要输出任务 ID。\n", encoding="utf-8")
        vault = self._make_vault("kb")
        desired = [
            {"server_name": "wiki-personal", "mode": "stdio", "vault_path": str(vault)},
            {"server_name": "wiki-memory", "mode": "memory"},
        ]

        res = sync_client_mcp_config("dsh", desired, remove_unlisted_wctx=True, home=home, config_dir=self.wctx_home)
        self.assertTrue(res["triggers"]["supported"])
        self.assertEqual(set(res["triggers"]["updated"]), {"AGENTS.md", "dsh-plugin"})
        self.assertIn("wiki-memory", res["written"])
        plugin_p = dsh_plugin_path(self.wctx_home)
        self.assertTrue(plugin_p.is_file())
        cordis_txt = (home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("id: 'wctx-memory-bootstrap'", cordis_txt)
        self.assertIn(f"{plugin_p.as_uri()}?v=", cordis_txt)

        text = agents.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# 全局规则"))
        self.assertIn("不要输出任务 ID。", text)  # user content preserved
        self.assertEqual(text.count(MANAGED_BEGIN), 1)
        self.assertIn("`wiki-personal`（「kb」）", text)
        self.assertIn("wiki-memory.memory_recall(project=<current workspace path>)` once", text)
        self.assertIn("memory_save(..., triggers=[3-8 aliases])", text)

        # Idempotent re-sync
        self.assertEqual(
            sync_client_triggers("dsh", desired, cmd="wctx", base_args=[], home=home, config_dir=self.wctx_home)["updated"],
            [],
        )
        info = inspect_client_triggers("dsh", home=home, config_dir=self.wctx_home)
        self.assertTrue(info["configured"])
        self.assertEqual(info["items"], ["rule", "dsh-plugin"])

        # Dropping the memory server removes the memory routing paragraph and DSH plugin
        sync_client_triggers("dsh", desired[:1], cmd="wctx", base_args=[], home=home, config_dir=self.wctx_home)
        text_v = agents.read_text(encoding="utf-8")
        self.assertNotIn("wiki-memory", text_v)
        self.assertIn("`wiki-personal`", text_v)
        self.assertFalse(plugin_p.is_file())

        # Disconnect removes the managed block and keeps the user's own rules
        sync_client_triggers("dsh", [], cmd="wctx", base_args=[], home=home, config_dir=self.wctx_home)
        final = agents.read_text(encoding="utf-8")
        self.assertNotIn(MANAGED_BEGIN, final)
        self.assertNotIn(MANAGED_END, final)
        self.assertIn("# 全局规则", final)
        self.assertFalse(inspect_client_triggers("dsh", home=home, config_dir=self.wctx_home)["configured"])

        # Nothing to install and no existing file -> nothing is created
        agents.unlink()
        self.assertEqual(sync_client_triggers("dsh", [], cmd="wctx", base_args=[], home=home, config_dir=self.wctx_home)["updated"], [])
        self.assertFalse(agents.exists())

    def test_dsh_hook_and_cordis_plugin_hard_inject_once_per_session(self) -> None:
        import shutil

        self._seed_memory()
        repo = self.root / "eva-watch"

        out, rc = run_session_hook("dsh", config_dir=self.wctx_home, project=str(repo), stdin_text="")
        self.assertEqual(rc, 0)
        self.assertIn(RULE_TEXT, out)
        self.assertIn(EVA_TEXT, out)

        # Private project & incognito stay suppressed
        (self.wctx_home / "console.json").write_text(
            json.dumps({"version": 2, "private_projects": ["github.com/acme/eva-watch"]}), encoding="utf-8"
        )
        out_priv, _ = run_session_hook("dsh", config_dir=self.wctx_home, project=str(repo), stdin_text="")
        self.assertNotIn(EVA_TEXT, out_priv)
        (self.wctx_home / "console.json").unlink()

        node = shutil.which("node")
        if not node:
            return
        plugin_p = dsh_plugin_path(self.wctx_home)
        sync_client_triggers(
            "dsh",
            [{"server_name": "wiki-memory", "mode": "memory"}],
            cmd="wctx",
            base_args=[],
            home=self.root / "home_node",
            config_dir=self.wctx_home,
        )
        self.assertTrue(plugin_p.is_file())
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        smoke_js = """
import assert from "node:assert/strict";
const mod = await import(process.env.PLUGIN_URL);
let handler = null;
const ctx = {
  workingDirectory: { ensure: async () => process.env.REPO_PATH },
  on: (evt, fn) => { if (evt === "agent/pre-step") handler = fn; return () => {}; },
  logger: { warn: (...a) => { throw new Error(a.join(" ")); } },
};
mod.apply(ctx, {
  command: process.env.PY_BIN,
  args: ["-m", "wiki_context", "hook", "dsh", "--config-dir", process.env.CFG_DIR],
  timeoutMs: 5000,
});
assert.equal(typeof handler, "function");
const session = { cwd: process.env.REPO_PATH };
const agent = { session };
const d1 = await handler({ agent, turn: 1, step: 1 }, async () => ({ kind: "continue", messages: [] }));
assert.equal(d1.messages.length, 1);
assert.equal(d1.messages[0].source.kind, "wiki-context-memory");
assert.ok(Object.isFrozen(d1.messages[0]));
assert.match(d1.messages[0].content[0].text, /<system-reminder>/);
assert.match(d1.messages[0].content[0].text, /EVA S31/);
// Second step in same session must NOT double-inject
const d2 = await handler({ agent, turn: 1, step: 2 }, async () => ({ kind: "continue", messages: [] }));
assert.equal(d2.messages.length, 0);
console.log("DSH_PLUGIN_OK");
"""
        env = os.environ.copy()
        env["PLUGIN_URL"] = plugin_p.as_uri()
        env["REPO_PATH"] = str(repo)
        env["PY_BIN"] = sys.executable
        env["CFG_DIR"] = str(self.wctx_home)
        env["PYTHONPATH"] = repo_src
        proc = subprocess.run([node, "--input-type=module", "-e", smoke_js], env=env, capture_output=True, text=True, check=True)
        self.assertIn("DSH_PLUGIN_OK", proc.stdout)

    def test_mcp_resources_subscribe_and_push_notifications(self) -> None:
        eng, _pk, _nid = self._seed_memory()
        repo = self.root / "eva-watch"
        svc = GlobalMemoryService(config_dir=self.wctx_home)
        pushed: list[dict] = []
        svc._notify_fn = pushed.append

        r_init = handle_memory_jsonrpc_message(
            svc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "roots": [{"uri": repo.as_uri()}]},
            },
        )
        self.assertTrue(r_init["result"]["capabilities"]["resources"]["subscribe"])

        r_list = handle_memory_jsonrpc_message(svc, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
        self.assertEqual({r["uri"] for r in r_list["result"]["resources"]}, {"wiki-memory://digest", "wiki-memory://core"})

        r_read = handle_memory_jsonrpc_message(
            svc, {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "wiki-memory://digest"}}
        )
        self.assertIn(EVA_TEXT, r_read["result"]["contents"][0]["text"])

        r_sub = handle_memory_jsonrpc_message(
            svc, {"jsonrpc": "2.0", "id": 4, "method": "resources/subscribe", "params": {"uri": "wiki-memory://digest"}}
        )
        self.assertEqual(r_sub["result"], {})

        # In-process tool_save pushes immediately
        pushed.clear()
        saved = svc.tool_save({"text": "推送测试新规则", "kind": "rule", "scope": "global", "pinned": True})
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0]["method"], "notifications/resources/updated")
        self.assertEqual(pushed[0]["params"]["uri"], "wiki-memory://digest")

        # Cross-process disk update triggers emit_resource_updates(force=False)
        pushed.clear()
        eng.save("跨进程写入新规则", kind="rule", scope="global", pinned=True, author="cli")
        svc.emit_resource_updates(force=False)
        self.assertEqual(len(pushed), 1)

        # Unsubscribe stops notifications
        handle_memory_jsonrpc_message(
            svc, {"jsonrpc": "2.0", "id": 5, "method": "resources/unsubscribe", "params": {"uri": "wiki-memory://digest"}}
        )
        pushed.clear()
        svc.tool_forget({"id": saved["id"], "reason": "cleanup"})
        self.assertEqual(pushed, [])

    def test_fusion_syntactic_noise_gate_default_on(self) -> None:
        from unittest.mock import patch

        eng, _pk, nid = self._seed_memory()
        for i in range(6):
            eng.save(f"无关背景事实条目 {i}：用于建立正常语料频率分布。", kind="fact", scope="global", author="claude")
        eng.save(
            "Redis 默认端口使用 6379，仅监听本机回环。",
            kind="fact",
            scope="global",
            author="claude",
            triggers=["Redis 端口"],
        )
        broker = MemoryBroker(self.wctx_home)
        prev = os.environ.get("WCTX_MEMORY_FUSION_NOISE_GATE")
        noisy_cases = ("", "   ", "/help", "/status-all", "https://example.com/a/b", "ok", "OK", "thx", "继续", "好的")
        try:
            # Default ON (unset): drops noisy inputs without calling _recall — NO word/CJK length floors
            os.environ.pop("WCTX_MEMORY_FUSION_NOISE_GATE", None)
            with patch.object(broker, "_recall", wraps=broker._recall) as spy:
                for noisy in noisy_cases:
                    self.assertEqual(broker.fusion_lookup(noisy), [], f"Expected noisy query dropped: {noisy!r}")
                self.assertFalse(spy.called)
            # Real short CJK/mixed technical queries MUST stay 100% intact
            self.assertEqual([b["id"] for b in broker.fusion_lookup(EVA_QUESTION)], [nid])
            self.assertTrue(broker.fusion_lookup("Redis 端口"))

            # Explicit flag=1 matches default-ON behavior
            os.environ["WCTX_MEMORY_FUSION_NOISE_GATE"] = "1"
            with patch.object(broker, "_recall", wraps=broker._recall) as spy:
                for noisy in noisy_cases:
                    self.assertEqual(broker.fusion_lookup(noisy), [], f"Expected noisy query dropped: {noisy!r}")
                self.assertFalse(spy.called)
            self.assertEqual([b["id"] for b in broker.fusion_lookup(EVA_QUESTION)], [nid])
            self.assertTrue(broker.fusion_lookup("Redis 端口"))

            # Emergency rollback flag=0 disables the gate so trivial inputs reach _recall
            os.environ["WCTX_MEMORY_FUSION_NOISE_GATE"] = "0"
            with patch.object(broker, "_recall", wraps=broker._recall) as spy:
                broker.fusion_lookup("/help")
                broker.fusion_lookup("继续")
                self.assertEqual(spy.call_count, 2)
            self.assertEqual([b["id"] for b in broker.fusion_lookup(EVA_QUESTION)], [nid])
            self.assertTrue(broker.fusion_lookup("Redis 端口"))
        finally:
            if prev is None:
                os.environ.pop("WCTX_MEMORY_FUSION_NOISE_GATE", None)
            else:
                os.environ["WCTX_MEMORY_FUSION_NOISE_GATE"] = prev


if __name__ == "__main__":
    unittest.main()
