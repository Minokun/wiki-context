"""Tests for Phase 2 write-time memory updating, auto-supersede guardrails, and conflict resolution."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from wiki_context.cli import main as cli_main
from wiki_context.memory import (
    TRUST_TIER_CONFIRMED,
    TRUST_TIER_OBSERVED,
    MemoryEngine,
)
from wiki_context.memory_mcp import GlobalMemoryService


class TestMemoryUpdateAndConflicts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_explicit_migration_signal_auto_supersedes_old_fact(self) -> None:
        eng = MemoryEngine(self.root / "mem_mig", flat_layout=False)
        proj = "github.com/wxk/demo"
        n1, m1 = eng.save(
            "本地开发数据库使用 SQLite WAL 模式。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["SQLite"],
            triggers=["开发数据库"],
        )
        self.assertEqual(m1["action"], "created")

        n2, m2 = eng.save(
            "本地开发数据库已迁移到 PostgreSQL 16，不再使用 SQLite WAL 模式。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["SQLite", "PostgreSQL"],
            triggers=["开发数据库"],
            auto_supersede=True,
        )
        self.assertEqual(m2["action"], "superseded")
        self.assertEqual(m2["auto_superseded_id"], n1.note_id)
        self.assertEqual(m2["auto_supersede_reason"], "explicit_update_signal")
        self.assertEqual(eng.list_conflicts(status="open"), [])

        old_note = eng.get_note(n1.note_id)
        assert old_note is not None
        self.assertEqual(old_note.status, "superseded")
        self.assertEqual(old_note.superseded_by, n2.note_id)
        self.assertEqual(n2.supersedes, n1.note_id)

        active_ids = [n.note_id for n, _ in eng.recall("数据库", scope="project", project=proj)]
        self.assertIn(n2.note_id, active_ids)
        self.assertNotIn(n1.note_id, active_ids)

        hist_ids = [n.note_id for n, _ in eng.recall("数据库", scope="project", project=proj, include_history=True)]
        self.assertIn(n1.note_id, hist_ids)

    def test_slot_value_replacement_and_rule_polarity_reversal(self) -> None:
        eng = MemoryEngine(self.root / "mem_slot", flat_layout=False)
        proj = "github.com/wxk/api-svc"

        # Slot value change (port 8080 -> 9000)
        p_old, _ = eng.save(
            "api-svc 后端 HTTP 服务监听 8080 端口。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["api-svc"],
        )
        p_new, m_new = eng.save(
            "api-svc 后端 HTTP 服务监听 9000 端口。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["api-svc"],
            auto_supersede=True,
        )
        self.assertEqual(m_new["action"], "superseded")
        self.assertEqual(m_new["auto_superseded_id"], p_old.note_id)
        self.assertEqual(m_new["auto_supersede_reason"], "slot_value_changed:port")
        self.assertNotEqual(p_new.note_id, p_old.note_id)

        # Rule polarity reversal ("禁止" -> "可以跳过")
        r_old, _ = eng.save(
            "提交代码前禁止跳过单元测试。",
            kind="rule",
            scope="project",
            project=proj,
        )
        r_new, m_r = eng.save(
            "提交代码前可以跳过单元测试。",
            kind="rule",
            scope="project",
            project=proj,
            auto_supersede=True,
        )
        self.assertEqual(m_r["action"], "superseded")
        self.assertEqual(m_r["auto_superseded_id"], r_old.note_id)
        self.assertEqual(m_r["auto_supersede_reason"], "rule_polarity_reversed")
        self.assertTrue(r_new.pinned)

    def test_env_disjoint_facts_coexist_without_supersede_or_conflict(self) -> None:
        eng = MemoryEngine(self.root / "mem_env", flat_layout=False)
        proj = "github.com/wxk/multi-env"

        n_test, _ = eng.save(
            "测试环境网关监听 8080 端口。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["网关"],
        )
        n_prod, m_prod = eng.save(
            "生产环境网关监听 9000 端口。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["网关"],
            auto_supersede=True,
        )
        self.assertEqual(m_prod["action"], "created")
        self.assertEqual(m_prod["similar_existing"], [])
        self.assertEqual(eng.list_conflicts(status="open"), [])
        self.assertEqual(eng.get_note(n_test.note_id).status, "active")
        self.assertEqual(eng.get_note(n_prod.note_id).status, "active")

    def test_trust_and_pinned_core_guards_block_silent_overwrite_and_queue_conflict(self) -> None:
        eng = MemoryEngine(self.root / "mem_guard", flat_layout=False)
        proj = "github.com/wxk/guarded"

        # 1. Trust tier guard: TRUST_TIER_OBSERVED cannot auto-supersede TRUST_TIER_CONFIRMED
        high, _ = eng.save(
            "服务固定监听 8080 端口。",
            kind="fact",
            scope="project",
            project=proj,
            trust_tier=TRUST_TIER_CONFIRMED,
        )
        low, m_low = eng.save(
            "服务改为监听 9090 端口。",
            kind="fact",
            scope="project",
            project=proj,
            trust_tier=TRUST_TIER_OBSERVED,
            auto_supersede=True,
        )
        self.assertEqual(m_low["action"], "created")
        self.assertEqual(eng.get_note(high.note_id).status, "active")
        self.assertEqual(m_low["blocked_reasons"][high.note_id], "trust_tier_guard")
        cfls = eng.list_conflicts(status="open")
        self.assertEqual(len(cfls), 1)
        self.assertEqual(cfls[0]["blocked_reason"], "trust_tier_guard")
        # Resolve as discard_new to clean it up
        eng.resolve_conflict(cfls[0]["conflict_id"], "discard_new", reason="bad observation")
        self.assertEqual(eng.get_note(low.note_id).status, "archived")
        self.assertEqual(eng.list_conflicts(status="open"), [])

        # 2. Pinned Core guard in approve_inbox: blocks silent overwrite of pinned global rule
        core_rule, _ = eng.save(
            "代码回答必须禁止跳过单测检查。",
            kind="rule",
            scope="global",
            pinned=True,
        )
        cand, _ = eng.save_to_inbox(
            "代码回答可以跳过单测检查。",
            kind="rule",
            scope="global",
            why="observed shortcut",
        )
        assert cand is not None
        approved, app_meta = eng.approve_inbox(cand.note_id)
        self.assertEqual(app_meta["action"], "approved")
        self.assertEqual(eng.get_note(core_rule.note_id).status, "active")
        self.assertEqual(app_meta["blocked_reasons"][core_rule.note_id], "pinned_core_guard")
        self.assertEqual(len(app_meta["conflict_ids"]), 1)

    def test_approve_inbox_merges_duplicate_and_auto_supersedes_outdated_fact(self) -> None:
        eng = MemoryEngine(self.root / "mem_inbox_upd", flat_layout=False)
        proj = "github.com/wxk/inbox-upd"

        f_old, _ = eng.save(
            "模型推理服务监听 7000 端口。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["推理服务"],
        )

        # Duplicate inbox item merges instead of duplicating
        dup_cand, _ = eng.save_to_inbox(
            "模型推理服务监听 7000 端口。",
            kind="fact",
            scope="project",
            project=proj,
            triggers=["7000端口"],
        )
        assert dup_cand is not None
        merged, m_dup = eng.approve_inbox(dup_cand.note_id)
        self.assertEqual(m_dup["action"], "approved_merged")
        self.assertEqual(merged.note_id, f_old.note_id)
        self.assertIn("7000端口", merged.triggers)

        # Updated slot inbox item auto-supersedes non-pinned old fact
        upd_cand, _ = eng.save_to_inbox(
            "模型推理服务改为监听 7100 端口。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["推理服务"],
        )
        assert upd_cand is not None
        new_note, m_sup = eng.approve_inbox(upd_cand.note_id)
        self.assertEqual(m_sup["action"], "approved_superseded")
        self.assertEqual(m_sup["auto_superseded_id"], f_old.note_id)
        self.assertEqual(eng.get_note(f_old.note_id).status, "superseded")
        self.assertEqual(new_note.supersedes, f_old.note_id)

    def test_ambiguity_guard_queues_conflicts_and_cli_mcp_resolution(self) -> None:
        cfg_dir = self.root / "cfg_cfl"
        eng = MemoryEngine(cfg_dir / "memory", flat_layout=False)
        proj = "github.com/wxk/ambig"

        o1, _ = eng.save("推荐服务在线召回使用矩阵分解特征。", kind="fact", scope="project", project=proj)
        o2, m_o2 = eng.save("推荐服务离线索引使用倒排快照归档。", kind="fact", scope="project", project=proj)
        self.assertEqual(m_o2.get("conflict_ids", []), [])

        # New update overlaps similarly with both -> ambiguity guard refuses to guess
        n_amb, m_amb = eng.save(
            "推荐服务已迁移到统一向量检索架构。",
            kind="fact",
            scope="project",
            project=proj,
            auto_supersede=True,
        )
        self.assertEqual(m_amb["action"], "created")
        self.assertEqual(eng.get_note(o1.note_id).status, "active")
        self.assertEqual(eng.get_note(o2.note_id).status, "active")
        self.assertEqual(len(m_amb["conflict_ids"]), 2)
        self.assertTrue(all(v == "ambiguous_multiple_candidates" for v in m_amb["blocked_reasons"].values()))

        # CLI `conflicts list` -> `resolve` (one coexist, one replace)
        buf_l = io.StringIO()
        with contextlib.redirect_stdout(buf_l):
            rc = cli_main(["memory", "conflicts", "list", "--config-dir", str(cfg_dir)])
        self.assertEqual(rc, 0)
        c_list = json.loads(buf_l.getvalue())
        self.assertEqual(c_list["count"], 2)
        c1, c2 = c_list["conflicts"][0]["conflict_id"], c_list["conflicts"][1]["conflict_id"]

        buf_r1 = io.StringIO()
        with contextlib.redirect_stdout(buf_r1):
            rc1 = cli_main([
                "memory", "conflicts", "resolve", c1, "--decision", "coexist", "--config-dir", str(cfg_dir),
            ])
        self.assertEqual(rc1, 0)
        self.assertEqual(json.loads(buf_r1.getvalue())["decision"], "coexist")

        buf_r2 = io.StringIO()
        with contextlib.redirect_stdout(buf_r2):
            rc2 = cli_main([
                "memory", "conflicts", "resolve", c2, "--decision", "replace", "--config-dir", str(cfg_dir),
            ])
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf_r2.getvalue())["decision"], "replace")
        self.assertEqual(eng.list_conflicts(status="open"), [])

        # MCP tool_save defaults auto_supersede=True and tool_context reports open_conflicts_count
        svc = GlobalMemoryService(config_dir=cfg_dir)
        s1 = svc.tool_save({"text": "前端构建工具使用 Webpack 5。", "kind": "fact", "scope": "global"})
        s2 = svc.tool_save({
            "text": "前端构建工具已迁移到 Vite，不再使用 Webpack 5。",
            "kind": "fact",
            "scope": "global",
        })
        self.assertEqual(s2["action"], "superseded")
        self.assertEqual(s2["auto_superseded_id"], s1["id"])
        ctx = svc.tool_context({})
        self.assertEqual(ctx["open_conflicts_count"], 0)
        self.assertGreaterEqual(len([n_amb]), 1)

    def test_unrelated_long_memories_with_update_signals_or_project_entity_do_not_false_trigger(self) -> None:
        eng = MemoryEngine(self.root / "mem_no_fp", flat_layout=False)
        proj = "github.com/Minokun/wiki-context"

        # 1. Unrelated non-pinned same-project fact (PYTHONHASHSEED) must NOT be auto-superseded or conflicted
        f_hash, _ = eng.save(
            "wiki-context 的 wiki_context 输出受 PYTHONHASHSEED 影响：同一索引、同一问题，不同进程里少数内容块"
            "（实测约 2/755 个「库×问题」）选中的来源或行号范围会不同。做修复前后的对比回归时，两边都要固定 "
            "PYTHONHASHSEED（如 0）并确认 index generation_id 相同，否则差异不可归因；网关重启后重跑基准也可能出现少量漂移。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["wiki-context"],
            pinned=False,
        )
        f_incident, m_inc = eng.save(
            "【待优化项 · 记忆在 DSH 会话不触发】2026-12-07 在 DSH 的 EVA 项目新会话里测试 wiki-context 记忆功能，"
            "59 次工具调用 0 次 MCP，记忆库里已有的 EVA S31 已验收方案完全没被读到。已修复并生效：全局记忆开关打开、"
            "记忆服务注册进 DSH、全局规则改为「会话开始必须先 memory_recall」（复测新会话首个调用即记忆召回）。"
            "产品定位已升级为问答首页，旧方案已废弃。",
            kind="fact",
            scope="project",
            project=proj,
            entities=["wiki-context", "DSH"],
            auto_supersede=True,
        )
        self.assertEqual(m_inc["action"], "created")
        self.assertEqual(eng.get_note(f_hash.note_id).status, "active")
        self.assertEqual(m_inc["similar_existing"], [])
        self.assertEqual(eng.list_conflicts(status="open"), [])

        # 2. Two unrelated episodes sharing only project-self entity ["wiki-context"] must NOT open a conflict
        e1, _ = eng.save(
            "wiki-context 产品定位决定：把大模型问答做成客户端首页主入口，一次提问可检索本客户端连接的全部知识库，"
            "借鉴交互但不对标全网搜索与播客功能。",
            kind="episode",
            scope="project",
            project=proj,
            entities=["wiki-context"],
        )
        e2, m_e2 = eng.save(
            "wiki-context 架构裁决：不引入传统知识图谱或 Neo4j，采用句界扩展与轻量化显式结构边双轨正交路线，"
            "严格保持只读并发与前缀权限隔离。",
            kind="episode",
            scope="project",
            project=proj,
            entities=["wiki-context"],
            auto_supersede=True,
        )
        self.assertEqual(m_e2["action"], "created")
        self.assertEqual(eng.get_note(e1.note_id).status, "active")
        self.assertEqual(eng.get_note(e2.note_id).status, "active")
        self.assertEqual(m_e2["similar_existing"], [])
        self.assertEqual(eng.list_conflicts(status="open"), [])
        self.assertIsNotNone(f_incident)


if __name__ == "__main__":
    unittest.main()
