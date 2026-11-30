"""Phase 1 tests: MemoryEngine v2, FTS5 triggers recall, dedup/supersede, TTL, project resolution, and wiki-memory MCP."""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.cli import main as wctx_main  # noqa: E402
from wiki_context.memory import MemoryEngine, MemoryStore, resolve_project_key  # noqa: E402
from wiki_context.memory_mcp import (  # noqa: E402
    GlobalMemoryService,
    handle_memory_jsonrpc_message,
    selftest_memory_mcp,
)
from wiki_context.scaffold import init_vault  # noqa: E402


class TestMemoryV2Engine(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_v1_backward_compat_and_auto_sqlite_rebuild(self) -> None:
        vault = self.root / "kb"
        init_vault(vault, name="kb", layout="zh")
        notes_dir = vault / "记忆"
        notes_dir.mkdir(parents=True, exist_ok=True)
        v1_file = notes_dir / "mem-20261120-010203-abcdef.md"
        v1_file.write_text(
            "---\n"
            'id: "mem-20261120-010203-abcdef"\n'
            'kind: "insight"\n'
            'status: "active"\n'
            'author: "human"\n'
            'created_at: "2026-11-20T01:02:03Z"\n'
            "related_sources: []\n"
            "tags:\n"
            '  - "ops"\n'
            "---\n\n"
            "网关默认监听 8090 端口。\n",
            encoding="utf-8",
        )

        store = MemoryStore(vault)
        notes = store.list_notes(status="active")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].note_id, "mem-20261120-010203-abcdef")
        self.assertEqual(notes[0].kind, "insight")
        self.assertTrue((notes_dir / ".index" / "memory.sqlite").is_file())

        # Delete sqlite and verify transparent rebuild
        (notes_dir / ".index" / "memory.sqlite").unlink()
        hits = store.recall("8090")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0].note_id, "mem-20261120-010203-abcdef")
        self.assertTrue((notes_dir / ".index" / "memory.sqlite").is_file())

    def test_triggers_colloquial_recall_without_body_overlap(self) -> None:
        eng = MemoryEngine(self.root / "global_mem", flat_layout=False)
        note, meta = eng.save(
            "提交代码前必须运行 python3 -m unittest 全量测试套件。",
            kind="rule",
            scope="global",
            triggers=["CI规范", "发版检查", "提PR前", "回归测试"],
            entities=["unittest"],
            why="避免破坏主分支稳定性",
        )
        self.assertEqual(meta["action"], "created")
        self.assertTrue(note.pinned)

        hits = eng.recall("发版检查需要注意什么")
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0][0].note_id, note.note_id)

        # Query-less bootstrap returns Core Memory first
        boot = eng.recall("")
        self.assertEqual(len(boot), 1)
        self.assertEqual(boot[0][0].note_id, note.note_id)
        self.assertIn("CORE.md", str(self.root / "global_mem" / "CORE.md"))
        self.assertTrue((self.root / "global_mem" / "CORE.md").is_file())

    def test_dedup_merge_conflict_hint_and_supersede(self) -> None:
        eng = MemoryEngine(self.root / "mem", flat_layout=False)
        n1, m1 = eng.save(
            "本地开发数据库使用 SQLite WAL 模式并开启 busy_timeout。",
            kind="fact",
            scope="project",
            project="github.com/wxk/demo",
            triggers=["数据库", "sqlite"],
            entities=["SQLite"],
        )
        self.assertEqual(m1["action"], "created")

        # Near-identical save merges instead of duplicating
        n_dup, m_dup = eng.save(
            "本地开发数据库使用 SQLite WAL 模式并开启 busy_timeout。",
            kind="fact",
            scope="project",
            project="github.com/wxk/demo",
            triggers=["并发锁"],
        )
        self.assertEqual(m_dup["action"], "merged")
        self.assertEqual(n_dup.note_id, n1.note_id)
        self.assertIn("并发锁", n_dup.triggers)

        # Moderate overlap triggers conflict hint
        n2, m2 = eng.save(
            "本地开发数据库已迁移到 PostgreSQL 16，不再使用 SQLite WAL。",
            kind="fact",
            scope="project",
            project="github.com/wxk/demo",
            entities=["SQLite", "PostgreSQL"],
        )
        self.assertEqual(m2["action"], "created")
        self.assertTrue(any(s["id"] == n1.note_id for s in m2["similar_existing"]))

        # Explicit supersede marks old note superseded and removes it from active recall
        n3, m3 = eng.save(
            "开发数据库统一使用 PostgreSQL 16。",
            kind="fact",
            scope="project",
            project="github.com/wxk/demo",
            supersedes=n1.note_id,
            triggers=["数据库"],
        )
        self.assertEqual(m3["action"], "superseded")
        old_reloaded = eng.get_note(n1.note_id)
        assert old_reloaded is not None
        self.assertEqual(old_reloaded.status, "superseded")
        self.assertEqual(old_reloaded.superseded_by, n3.note_id)
        self.assertTrue(old_reloaded.valid_until)

        active_ids = [n.note_id for n, _ in eng.recall("数据库", scope="project", project="github.com/wxk/demo")]
        self.assertIn(n3.note_id, active_ids)
        self.assertNotIn(n1.note_id, active_ids)

        hist_ids = [
            n.note_id
            for n, _ in eng.recall("数据库", scope="project", project="github.com/wxk/demo", include_history=True)
        ]
        self.assertIn(n1.note_id, hist_ids)

    def test_ttl_expiration_and_lint(self) -> None:
        eng = MemoryEngine(self.root / "mem_ttl", flat_layout=False)
        past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        n_exp, _ = eng.save("临时排查端口 9999", kind="episode", scope="global", expires_at=past)
        n_keep, _ = eng.save("长期偏好中文注释", kind="preference", scope="global")

        active_ids = [n.note_id for n in eng.list_notes(status="active")]
        self.assertNotIn(n_exp.note_id, active_ids)
        self.assertIn(n_keep.note_id, active_ids)

        rep = eng.lint_memory(apply_expire=True)
        self.assertIn(n_exp.note_id, rep["expired_archived"])
        reloaded = eng.get_note(n_exp.note_id)
        assert reloaded is not None
        self.assertEqual(reloaded.status, "archived")
        self.assertGreaterEqual(rep["thin_triggers_count"], 1)

    def test_resolve_project_key_safety_and_git_remote(self) -> None:
        self.assertEqual(resolve_project_key(Path.home()), ("", "", "none"))
        self.assertEqual(resolve_project_key("/"), ("", "", "none"))
        self.assertEqual(resolve_project_key("/tmp"), ("", "", "none"))

        repo = self.root / "myproj"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "config").write_text(
            '[core]\n\tbare = false\n[remote "origin"]\n\turl = git@github.com:wxk/wiki-context.git\n',
            encoding="utf-8",
        )
        sub = repo / "src" / "pkg"
        sub.mkdir(parents=True)
        key, name, src = resolve_project_key(sub)
        self.assertEqual(key, "github.com/wxk/wiki-context")
        self.assertEqual(name, "wiki-context")
        self.assertEqual(src, "explicit")

        self.assertEqual(resolve_project_key("github.com/foo/bar"), ("github.com/foo/bar", "bar", "explicit"))

    def test_global_mcp_and_vault_federation_and_cli(self) -> None:
        self.assertEqual(selftest_memory_mcp(), 0)

        cfg_dir = self.root / "wctx_home"
        cfg_dir.mkdir(parents=True)
        vault = self.root / "v_ops"
        init_vault(vault, name="OpsKB", layout="en")
        MemoryStore(vault).remember(
            "Redis 集群密码轮换后需要重启网关。",
            kind="insight",
            triggers=["缓存重启", "Redis连接失败"],
        )
        (cfg_dir / "console.json").write_text(
            json.dumps({"vaults": [{"id": "ops", "name": "OpsKB", "kind": "local", "path": str(vault)}]}),
            encoding="utf-8",
        )

        svc = GlobalMemoryService(config_dir=cfg_dir)
        resp_ctx = handle_memory_jsonrpc_message(
            svc,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_context", "arguments": {}}},
        )
        ctx_out = json.loads(resp_ctx["result"]["content"][0]["text"])
        self.assertEqual(ctx_out["registered_vaults"][0]["id"], "ops")

        resp_rec = handle_memory_jsonrpc_message(
            svc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "memory_recall", "arguments": {"query": "缓存重启"}},
            },
        )
        rec_out = json.loads(resp_rec["result"]["content"][0]["text"])
        self.assertIn("vault_memories", rec_out)
        self.assertEqual(rec_out["vault_memories"][0]["source_vault"], "ops")

        # CLI import & lint smoke test
        imp_file = self.root / "magpie_export.json"
        imp_file.write_text(
            json.dumps({
                "memories": [
                    {"text": "用户习惯用 pytest/unittest 跑验证", "kind": "preference", "tags": ["test"]},
                ]
            }),
            encoding="utf-8",
        )
        rc = wctx_main(["memory", "import", "--config-dir", str(cfg_dir), "--file", str(imp_file)])
        self.assertEqual(rc, 0)
        rc_lint = wctx_main(["memory", "lint", "--config-dir", str(cfg_dir)])
        self.assertEqual(rc_lint, 0)


if __name__ == "__main__":
    unittest.main()
