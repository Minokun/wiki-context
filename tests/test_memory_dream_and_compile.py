"""Phase 3 tests: AutoDream consolidation (enrich, merge, dry-run, hallucinated ID guard) & compiler Step 2.5 ACL buckets."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.compiler import compile_vault  # noqa: E402
from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.memory import MemoryEngine, MemoryStore  # noqa: E402
from wiki_context.memory_dream import dream_memory  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
