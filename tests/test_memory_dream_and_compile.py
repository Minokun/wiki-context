"""Phase 3 tests: AutoDream consolidation (enrich, merge, dry-run, hallucinated ID guard) & compiler Step 2.5 ACL buckets."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.compiler import compile_vault  # noqa: E402
from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.memory import MemoryEngine, MemoryStore  # noqa: E402
from wiki_context.memory_dream import draft_memory_fields, dream_memory, enrich_memory_note  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestMemoryDreamAndCompile(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_dream_enrich_merge_dry_run_and_hallucinated_id_guard(self) -> None:
        eng = MemoryEngine(self.root / "global_mem", flat_layout=False)
        n_thin, _ = eng.save(
            "使用 uvicorn 启动服务时加 --workers 1 以保证状态锁一致性。",
            kind="procedure",
            scope="global",
        )
        n_dup1, _ = eng.save(
            "回复代码问题时先给出结论。",
            kind="preference",
            scope="global",
            auto_merge=False,
        )
        n_dup2, _ = eng.save(
            "输出技术方案时先写架构图再写源码细节。",
            kind="preference",
            scope="global",
            auto_merge=False,
        )

        def mock_llm(_sys_p: str, _usr_p: str) -> str:
            return json.dumps({
                "enrich": [
                    {
                        "id": n_thin.note_id,
                        "add_triggers": ["本地启动崩溃", "多进程锁冲突"],
                        "add_entities": ["uvicorn"],
                    },
                    {
                        "id": "mem-hallucinated-999",
                        "add_triggers": ["ignored"],
                    },
                ],
                "merge": [
                    {
                        "source_ids": [n_dup1.note_id, n_dup2.note_id],
                        "merged_text": "回答技术方案与代码问题时，先给结论和架构，再展开源码细节。",
                        "kind": "preference",
                        "triggers": ["输出风格", "回答格式"],
                        "why": "合并同类输出偏好",
                        "pinned": True,
                    }
                ],
                "conflicts": [],
            }, ensure_ascii=False)

        # Dry run makes zero disk changes
        dry_rep = dream_memory(eng, llm_fn=mock_llm, dry_run=True)
        self.assertTrue(dry_rep["dry_run"])
        self.assertEqual(len(dry_rep["enriched"]), 1)
        self.assertEqual(len(dry_rep["merged"]), 1)
        self.assertEqual(len(eng.list_notes(status="active")), 3)

        # Apply dream
        rep = dream_memory(eng, llm_fn=mock_llm, dry_run=False)
        self.assertFalse(rep["dry_run"])
        self.assertEqual(len(rep["enriched"]), 1)
        self.assertEqual(len(rep["merged"]), 1)
        self.assertEqual(set(rep["superseded_ids"]), {n_dup1.note_id, n_dup2.note_id})

        # Enriched memory now hits colloquial trigger
        hits = eng.recall("本地启动崩溃")
        self.assertEqual(hits[0][0].note_id, n_thin.note_id)

        # Originals are preserved on disk as superseded (never deleted)
        old1 = eng.get_note(n_dup1.note_id)
        assert old1 is not None
        self.assertEqual(old1.status, "superseded")
        self.assertTrue(old1.file_path.is_file())

        # Merged note is active & in CORE.md
        new_id = rep["merged"][0]["new_id"]
        merged_note = eng.get_note(new_id)
        assert merged_note is not None
        self.assertEqual(merged_note.status, "active")
        self.assertIn(new_id, eng.read_core_markdown())

    def test_compile_step25_acl_buckets_and_no_4000_truncation(self) -> None:
        vault = self.root / "kb"
        init_vault(vault, name="kb", layout="zh")
        (vault / "史料" / "公开").mkdir(parents=True, exist_ok=True)
        (vault / "史料" / "机密").mkdir(parents=True, exist_ok=True)
        (vault / "史料" / "公开" / "pub.md").write_text("# Public\n公开规范。\n", encoding="utf-8")
        (vault / "史料" / "机密" / "sec.md").write_text("# Secret\n机密报价。\n", encoding="utf-8")

        cfg = VaultConfig.load(vault)
        cfg.wiki_root.mkdir(parents=True, exist_ok=True)
        # Pre-existing synthesis page > 5000 chars with sentinel at end (past 4000 chars!)
        long_padding = "A" * 4500
        sentinel = "SENTINEL_BEYOND_4000_CHARS"
        (cfg.wiki_root / "实战经验与勘误汇总-公开.md").write_text(
            f"---\ntitle: 实战经验与勘误汇总-公开\ntype: synthesis\nstatus: draft\nsources:\n  - 史料/公开/pub.md\n---\n\n{long_padding}\n{sentinel}\n",
            encoding="utf-8",
        )
        sync_vault(vault)

        store = MemoryStore(vault)
        store.remember("公开规范的补充经验", kind="insight", related_sources=["史料/公开/pub.md"])
        store.remember("机密报价的内部注意事项", kind="insight", related_sources=["史料/机密/sec.md"])

        captured_prompts: list[str] = []

        def mock_compile_llm(_sys_p: str, usr_p: str) -> str:
            captured_prompts.append(usr_p)
            if "机密" in usr_p and "实战经验与勘误汇总-机密" in usr_p:
                return (
                    "---\ntitle: \"实战经验与勘误汇总-机密\"\ntype: synthesis\nstatus: draft\n"
                    "sources:\n  - 史料/机密/sec.md\n---\n\n# 机密经验\n- 机密报价注意事项。\n"
                )
            if "实战经验与勘误汇总-公开" in usr_p:
                return (
                    "---\ntitle: \"实战经验与勘误汇总-公开\"\ntype: synthesis\nstatus: draft\n"
                    f"sources:\n  - 史料/公开/pub.md\n---\n\n# 公开经验\n- {sentinel}\n- 公开规范补充。\n"
                )
            return "---\ntitle: \"Page\"\ntype: synthesis\nstatus: draft\nsources:\n  - 史料/公开/pub.md\n---\n\n# Page\nContent.\n"

        compile_vault(vault, llm_fn=mock_compile_llm)

        # Verify confidential and public notes did NOT merge into a single page
        pub_text = (cfg.wiki_root / "实战经验与勘误汇总-公开.md").read_text(encoding="utf-8")
        sec_text = (cfg.wiki_root / "实战经验与勘误汇总-机密.md").read_text(encoding="utf-8")
        self.assertNotIn("史料/机密/sec.md", pub_text)
        self.assertIn("史料/公开/pub.md", pub_text)
        self.assertIn("史料/机密/sec.md", sec_text)

        # Verify prompt passed full existing page including SENTINEL beyond 4000 chars
        pub_prompts = [p for p in captured_prompts if "Consolidate the following" in p and "实战经验与勘误汇总-公开" in p]
        self.assertEqual(len(pub_prompts), 1)
        self.assertIn(sentinel, pub_prompts[0])

    def test_draft_memory_fields_global_and_vault_and_scrub(self) -> None:
        captured: list[str] = []

        def mock_global_llm(_sys_p: str, usr_p: str) -> str:
            captured.append(usr_p)
            return json.dumps({
                "kind": "rule",
                "triggers": ["部署禁令", "latest 标签", "线上回滚"],
                "why": "上周用 latest 导致线上回滚失败",
                "tags": ["#Deploy", "docker"],
                "entities": ["Docker", "latest"],
                "pinned": False,  # even if LLM says false, rule auto-pins in global mode
            }, ensure_ascii=False)

        draft = draft_memory_fields(
            "生产发布禁止使用 latest 镜像（sk-secret1234567890abcdef1234），上周把线上回滚搞挂了。",
            is_global=True,
            llm_fn=mock_global_llm,
        )
        self.assertIn("sk-secret1234567890abcdef1234", captured[0])
        self.assertNotIn("[REDACTED", captured[0])
        self.assertEqual(draft["kind"], "rule")
        self.assertTrue(draft["pinned"])
        self.assertEqual(draft["triggers"], ["部署禁令", "latest 标签", "线上回滚"])
        self.assertEqual(draft["tags"], ["Deploy", "docker"])
        self.assertEqual(draft["why"], "上周用 latest 导致线上回滚失败")

        # Invalid or cross-mode kind falls back cleanly and vault mode never pins
        def mock_vault_invalid_kind(_sys_p: str, _usr_p: str) -> str:
            return json.dumps({
                "kind": "preference",  # global-only kind, invalid for vault
                "triggers": ["接口超时", "重试策略"],
                "why": "",
                "tags": ["api"],
                "entities": [],
                "pinned": True,
            }, ensure_ascii=False)

        v_draft = draft_memory_fields(
            "旧版文档写的超时是 5s，实际网关已改为 30s。",
            is_global=False,
            existing_kind="errata",
            llm_fn=mock_vault_invalid_kind,
        )
        self.assertEqual(v_draft["kind"], "errata")
        self.assertFalse(v_draft["pinned"])
        self.assertEqual(v_draft["triggers"], ["接口超时", "重试策略"])

    def test_enrich_memory_note_non_destructive_and_core_sync(self) -> None:
        eng = MemoryEngine(self.root / "global_enrich", flat_layout=False)
        note, _ = eng.save(
            "以后代码评审一律先给风险点，再给逐行建议。",
            kind="fact",
            scope="global",
            triggers=["用户自定义触发词"],
            tags=["manual"],
            why="用户自填背景",
            pinned=False,
        )
        self.assertNotIn(note.note_id, eng.read_core_markdown())

        def mock_llm(_sys_p: str, _usr_p: str) -> str:
            return json.dumps({
                "kind": "preference",
                "triggers": ["代码评审", "CR 风格", "用户自定义触发词"],
                "why": "AI 提取的原因不应覆盖已有",
                "tags": ["review", "cr"],
                "entities": ["Code Review"],
                "pinned": True,
            }, ensure_ascii=False)

        res = enrich_memory_note(eng, note.note_id, auto_kind=True, auto_pinned=True, llm_fn=mock_llm)
        updated = res["note"]
        self.assertEqual(updated.kind, "preference")
        self.assertTrue(updated.pinned)
        self.assertEqual(updated.why, "用户自填背景")
        self.assertIn("用户自定义触发词", updated.triggers)
        self.assertIn("代码评审", updated.triggers)
        self.assertIn("manual", updated.tags)
        self.assertIn("review", updated.tags)
        self.assertIn(note.note_id, eng.read_core_markdown())

        # auto_kind=False preserves caller-selected kind
        note2, _ = eng.save("项目部署在港服。", kind="fact", scope="global", pinned=False)
        res2 = enrich_memory_note(eng, note2.note_id, auto_kind=False, auto_pinned=False, llm_fn=mock_llm)
        self.assertEqual(res2["note"].kind, "fact")
        self.assertFalse(res2["note"].pinned)

    def test_console_autofill_and_enrich_http_endpoints(self) -> None:
        cfg_dir = self.root / "cfg"
        home_dir = self.root / "home"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        home_dir.mkdir(parents=True, exist_ok=True)

        state = ConsoleState(config_dir=cfg_dir, client_home=home_dir, enable_watcher=False)
        srv = create_console_server(state, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        try:
            with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                html = resp.read().decode("utf-8")
            m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
            assert m is not None
            csrf = m.group(1)

            def post_json(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-WCTX-CSRF": csrf},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read().decode("utf-8"))

            # 1. Without configured LLM, /api/memory/autofill returns 400 with Chinese hint
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                post_json("/api/memory/autofill", {"vault_id": "__global__", "text": "回复简洁点"})
            try:
                self.assertEqual(ctx.exception.code, 400)
                err_body = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertIn("尚未配置整理大模型", err_body["error"])
            finally:
                ctx.exception.close()

            # 2. Configure local LLM (no API key needed) and mock build_http_llm_caller
            post_json("/api/llm/config", {
                "provider": "local",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "qwen2.5:7b",
            })

            def fake_llm(_sys_p: str, _usr_p: str) -> str:
                return json.dumps({
                    "kind": "preference",
                    "triggers": ["回复风格", "简洁输出", "别太啰嗦"],
                    "why": "",
                    "tags": ["style"],
                    "entities": [],
                    "pinned": True,
                }, ensure_ascii=False)

            with mock.patch("wiki_context.memory_dream.build_http_llm_caller", return_value=fake_llm):
                af = post_json("/api/memory/autofill", {
                    "vault_id": "__global__",
                    "text": "以后所有技术回复直接给结论和代码，不要铺垫。",
                })
                self.assertEqual(af["kind"], "preference")
                self.assertTrue(af["pinned"])
                self.assertIn("回复风格", af["triggers"])

                created = post_json("/api/memory/create", {
                    "vault_id": "__global__",
                    "kind": "fact",
                    "text": "以后所有技术回复直接给结论和代码，不要铺垫。",
                    "triggers": [],
                    "tags": [],
                })
                nid = created["note_id"]
                enriched = post_json("/api/memory/enrich", {
                    "vault_id": "__global__",
                    "note_id": nid,
                    "auto_kind": True,
                    "auto_pinned": True,
                })
                self.assertEqual(enriched["kind"], "preference")
                self.assertTrue(enriched["pinned"])
                self.assertEqual(enriched["tags"], ["style"])
                self.assertIn("简洁输出", enriched["triggers"])
        finally:
            srv.shutdown()
            srv.server_close()
            state.close()


if __name__ == "__main__":
    unittest.main()
