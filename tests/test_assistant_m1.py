"""Tests for v0.6.0 M1 features:
- P0-1: Inline visual_assets propagation in EvidencePool + authenticated visual-asset reader.
- P0-2: Save assistant answer as Wiki Note (in cfg.wiki_root, never sources_root) or Layer-4 Memory.
"""

from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path

from wiki_context.assistant_tools import EvidencePool
from wiki_context.config import VaultConfig
from wiki_context.console import ConsoleState
from wiki_context.context import Principal
from wiki_context.indexer import rebuild_index
from wiki_context.scaffold import init_vault

# Minimal valid 1x1 transparent PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class TestAssistantM1(unittest.TestCase):
    def test_evidence_pool_propagates_and_merges_visual_assets(self) -> None:
        pool = EvidencePool()
        added1 = pool.add_context_result(
            "v1",
            "测试库",
            {
                "primary_hits": [
                    {
                        "source": "史料/arch.md",
                        "heading": "系统架构",
                        "line_start": 10,
                        "line_end": 20,
                        "content": "架构说明段落 1",
                        "visual_assets": ["fig1.png", "fig2.png"],
                    }
                ]
            },
        )
        self.assertEqual(len(added1), 1)
        self.assertEqual(added1[0][0]["visual_assets"], ["fig1.png", "fig2.png"])

        # Overlapping line range merges and deduplicates visual_assets up to cap 4
        added2 = pool.add_context_result(
            "v1",
            "测试库",
            {
                "primary_hits": [
                    {
                        "source": "史料/arch.md",
                        "heading": "系统架构",
                        "line_start": 18,
                        "line_end": 30,
                        "content": "架构说明段落 2",
                        "visual_assets": ["fig2.png", "fig3.png", "fig4.png", "fig5.png"],
                    }
                ]
            },
        )
        self.assertTrue(added2[0][1])
        self.assertEqual(
            added2[0][0]["visual_assets"],
            ["fig1.png", "fig2.png", "fig3.png", "fig4.png"],
        )

    def test_read_visual_asset_and_save_note_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg_dir = root / "config"
            vault_dir = root / "vault"
            init_vault(vault_dir, layout="zh", name="工程库")
            vcfg = VaultConfig.load(vault_dir)

            # Create a source doc and a standalone image in sources_root
            src_doc = vcfg.sources_root / "design.md"
            src_doc.write_text("# 设计文档\n\n参见示意图。\n", encoding="utf-8")
            img_file = vcfg.sources_root / "diagram.png"
            img_file.write_bytes(TINY_PNG)
            rebuild_index(vault_dir)

            state = ConsoleState(
                config_dir=cfg_dir,
                extra_vault_specs={"eng": vault_dir},
                enable_watcher=False,
            )

            img_rel = img_file.relative_to(vault_dir).as_posix()
            # Unauthorized vault returns 403
            st_unauth, payload_unauth, _ = state.read_assistant_visual_asset(
                vault_id="eng",
                source=img_rel,
                asset="diagram.png",
            )
            self.assertEqual(st_unauth, 403)
            self.assertIn("error", payload_unauth)

            # Enable vault for assistant in console.json
            with state._lock:
                cdata = state._load_console_data()
                asst = cdata.setdefault("assistant", {})
                ev = asst.setdefault("enabled_vaults", {})
                ev["eng"] = {"enabled": True, "model": "test-model"}
                state._save_console_data(cdata)

            # Authorized vault returns PNG bytes
            st_ok, img_bytes, mime = state.read_assistant_visual_asset(
                vault_id="eng",
                source=img_rel,
                asset="diagram.png",
            )
            self.assertEqual(st_ok, 200)
            self.assertEqual(mime, "image/png")
            self.assertEqual(img_bytes, TINY_PNG)

            # P0-2A: Save as wiki_note -> strictly inside cfg.wiki_root, NOT sources_root
            src_rel = src_doc.relative_to(vault_dir).as_posix()
            res_wiki = state.save_assistant_note(
                vault_id="eng",
                mode="wiki_note",
                title="4C缺陷识别架构结论",
                question="4C缺陷识别架构是怎么设计的？",
                answer="采用端边云协同架构，边缘端做初筛，云端做多模态复核 [1]。",
                citations=[
                    {
                        "n": 1,
                        "vault_id": "eng",
                        "vault_name": "工程库",
                        "source": src_rel,
                        "heading": "设计文档",
                        "line_start": 1,
                        "line_end": 3,
                    }
                ],
            )
            self.assertTrue(res_wiki["ok"])
            self.assertEqual(res_wiki["mode"], "wiki_note")
            saved_file = vault_dir / res_wiki["path"]
            self.assertTrue(saved_file.exists())
            self.assertTrue(saved_file.resolve().is_relative_to(vcfg.wiki_root.resolve()))
            self.assertFalse(saved_file.resolve().is_relative_to(vcfg.sources_root.resolve()))
            content = saved_file.read_text(encoding="utf-8")
            self.assertIn("type: note", content)
            self.assertIn("status: draft", content)
            self.assertIn("端边云协同架构", content)
            self.assertIn(src_rel, content)

            # Duplicate title deduplicates cleanly
            res_wiki_2 = state.save_assistant_note(
                vault_id="eng",
                mode="wiki_note",
                title="4C缺陷识别架构结论",
                answer="补充结论。",
            )
            self.assertTrue(res_wiki_2["filename"].endswith("-2.md"))

            # Newly saved wiki_note is immediately searchable via gateway
            svc = state.gateway.services["eng"]
            search_res = svc.tool_search(
                {"query": "端边云协同架构", "k": 5},
                principal=Principal(uid="console-admin", groups=("admin",)),
            )
            wiki_hits = search_res.get("wiki_hits") or []
            self.assertTrue(
                any(res_wiki["path"] in str(h.get("source") or "") for h in wiki_hits),
                f"Expected saved note in wiki_hits, got: {wiki_hits}",
            )

            # P0-2B: Save as Layer-4 memory
            res_mem = state.save_assistant_note(
                vault_id="eng",
                mode="memory",
                title="优先使用多模态复核",
                question="复核策略是什么？",
                answer="高置信度告警直接输出，低置信度告警走多模态复核。",
                citations=[{"n": 1, "source": src_rel}],
                memory_kind="decision",
            )
            self.assertTrue(res_mem["ok"])
            self.assertEqual(res_mem["mode"], "memory")
            self.assertTrue(res_mem["note_id"])

            mem_list = state.list_memories("eng", status="active")
            items = mem_list.get("items") or mem_list.get("notes") or []
            matched = [it for it in items if it.get("note_id") == res_mem["note_id"]]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["kind"], "decision")
            self.assertIn("assistant-saved", matched[0].get("tags") or [])
            self.assertIn(src_rel, matched[0].get("related_sources") or [])

            # Cross-vault citations stay in Markdown body but are excluded from YAML sources:
            # and duplicate-title suffixing avoids lint errors
            from wiki_context.lint import lint_vault

            res_cross = state.save_assistant_note(
                vault_id="eng",
                mode="wiki_note",
                title="4C缺陷识别架构结论",
                question="跨库引用测试",
                answer="跨库结合结论 [1][2]。",
                citations=[
                    {"n": 1, "vault_id": "eng", "vault_name": "工程库", "source": src_rel},
                    {"n": 2, "vault_id": "other-vault", "vault_name": "他库", "source": "史料/foreign.md"},
                ],
            )
            cross_content = (vault_dir / res_cross["path"]).read_text(encoding="utf-8")
            self.assertIn("史料/foreign.md", cross_content)
            fm_block = cross_content.split("---", 2)[1]
            self.assertIn(src_rel, fm_block)
            self.assertNotIn("foreign.md", fm_block)
            lint_res = lint_vault(vault_dir)
            self.assertEqual(lint_res["error_count"], 0, f"Unexpected lint errors: {lint_res['errors']}")

    def test_conversation_store_persists_visual_assets(self) -> None:
        from wiki_context.conversation_store import ConversationStore

        with tempfile.TemporaryDirectory() as td:
            store = ConversationStore(Path(td) / "convs")
            cid = store.new_conv_id()
            tid = store.begin_turn(
                conv_id=cid,
                question="图在哪？",
                model_signature={"base_url": "http://127.0.0.1:8000", "model": "m1"},
                vault_ids=["eng"],
            )
            store.finish_turn(
                conv_id=cid,
                turn_id=tid,
                answer="见图 [1]。",
                status="done",
                citations=[
                    {
                        "n": 1,
                        "vault_id": "eng",
                        "vault_name": "工程库",
                        "layer": "primary",
                        "source": "史料/arch.pdf",
                        "page_num": 0,
                        "snippet": "should be stripped",
                        "visual_assets": ["p0_fig1.png", "p0_fig2.png"],
                    }
                ],
            )
            loaded = store.get_conversation(cid)
            assert loaded is not None
            saved_cit = loaded["turns"][0]["citations"][0]
            self.assertEqual(saved_cit["visual_assets"], ["p0_fig1.png", "p0_fig2.png"])
            self.assertNotIn("snippet", saved_cit)


if __name__ == "__main__":
    unittest.main()
