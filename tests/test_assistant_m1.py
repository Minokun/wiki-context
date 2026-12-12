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
            try:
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
            finally:
                state.close()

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

    def test_streaming_cite_filter_sanitize_plan_and_exclusion_hint(self) -> None:
        from wiki_context.assistant import (
            _StreamingCiteFilter,
            _sanitize_research_plan,
            _select_fair_read_candidates,
            build_agent_system_prompt,
            estimate_tokens,
        )

        # 1. _StreamingCiteFilter: 8-char buffer drops OOB [n], preserves valid [n], [label](url), [人工勘误], handles reset_delta & flush
        emitted: list[tuple[str, Any]] = []
        valid = {1, 2}
        flt = _StreamingCiteFilter(lambda: valid, lambda k, v: emitted.append((k, v)))
        for ch in ["结论见", "[", "1", "]", "和[", "99", "]，", "详见[文档](url)及[人工勘误]", "尾部[12"]:
            flt("delta", ch)
        flt.flush()
        text_out = "".join(v for k, v in emitted if k == "delta")
        self.assertEqual(text_out, "结论见[1]和，详见[文档](url)及[人工勘误]尾部[12")
        self.assertEqual(flt.emitted_chars, len(text_out))

        # reset_delta discards buffered '[' and resets emitted_chars
        emitted.clear()
        flt2 = _StreamingCiteFilter(lambda: {1}, lambda k, v: emitted.append((k, v)))
        flt2("delta", "思考[9")
        flt2("reset_delta", None)
        flt2("delta", "正式[1][5]")
        flt2.flush()
        self.assertEqual(emitted, [("delta", "思考"), ("reset_delta", None), ("delta", "正式[1]")])
        self.assertEqual(flt2.emitted_chars, len("正式[1]"))

        # 2. _sanitize_research_plan enforces hard length/count limits
        raw_plan = {
            "title": "T" * 120,
            "outline": [f"节{i}-" + "X" * 150 for i in range(20)],
            "sub_questions": [
                {"query": f"Q{i}-" + "Y" * 300, "focus_terms": [f"F{j}-" + "Z" * 60 for j in range(12)]}
                for i in range(10)
            ],
        }
        clean_plan = _sanitize_research_plan(raw_plan, "默认问题")
        self.assertLessEqual(len(clean_plan["title"]), 80)
        self.assertEqual(len(clean_plan["outline"]), 12)
        self.assertTrue(all(len(o) <= 120 for o in clean_plan["outline"]))
        self.assertEqual(len(clean_plan["sub_questions"]), 6)
        self.assertTrue(all(len(sq["query"]) <= 240 for sq in clean_plan["sub_questions"]))
        self.assertTrue(all(len(sq["focus_terms"]) <= 8 for sq in clean_plan["sub_questions"]))
        self.assertTrue(all(all(len(t) <= 40 for t in sq["focus_terms"]) for sq in clean_plan["sub_questions"]))

        # 3. Fair round-robin read candidate selection with score=None median imputation
        picked = _select_fair_read_candidates(
            [
                {"vault_id": "v_local", "source": "a.md", "start": 10, "end": 20, "page_num": None, "score": 50.0, "kind": "other_match"},
                {"vault_id": "v_local", "source": "b.md", "start": 30, "end": 40, "page_num": None, "score": 40.0, "kind": "read_more"},
                {"vault_id": "v_remote", "source": "r.md", "start": 50, "end": 60, "page_num": None, "score": None, "kind": "read_more"},
            ],
            target_vaults=["v_local", "v_remote"],
            limit=2,
            seen_keys=set(),
        )
        self.assertEqual([p["vault_id"] for p in picked], ["v_local", "v_remote"])

        # 4. exclusion_hint injection keeps prompt delta <= 150 tokens
        base_cat = [{"id": "v1", "name": "库1", "docs": 10, "domain_profile": {"domain": "弓网检测"}}]
        excl_cat = [{"id": "v1", "name": "库1", "docs": 10, "domain_profile": {"domain": "弓网检测", "exclusion_hint": "不含财务报销与人事制度"}}]
        p_base = build_agent_system_prompt(base_cat)
        p_excl = build_agent_system_prompt(excl_cat)
        self.assertIn("不适用: 不含财务报销与人事制度", p_excl)
        self.assertLessEqual(estimate_tokens(p_excl) - estimate_tokens(p_base), 150)

    def test_deep_research_stage2_read_stage3_22k_guard_and_oob_filter(self) -> None:
        import json as _json
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from wiki_context.assistant import deep_research_answer, format_evidence_entry

        requests_seen: list[dict[str, Any]] = []
        # ~1800 chars (~2100 tokens) per doc: 5 docs on sq1 => ~10,500 tokens (< 13,500 so kb_read fires!),
        # plus 6 docs on sq2 => > 22,000 tokens at Stage 3 so 22k guard triggers!
        med_snippet = ("系统限流参数详细说明与校准步骤记录。" * 100).strip()

        class MockLLM(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or "0")
                body = _json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                requests_seen.append(body)
                reply = "报告结论：限流 3500 RPS [1][99]。"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                for part in ["报告结论：限流 3500 RPS [", "1][", "99", "]。"]:
                    chunk = {"choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}]}
                    self.wfile.write(f"data: {_json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(
                    f"data: {_json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n".encode("utf-8")
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockLLM)
        import threading
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            pool = EvidencePool()
            # Pre-seed 20 large citations so Stage 3 triggers AGENT_INPUT_TOKEN_GUARD (22,000) cleanly
            # while remaining < 13,500? No, let's build citations during kb_context + kb_read!
            tool_calls_log: list[tuple[str, dict[str, Any]]] = []

            sq_call_count = 0

            def exec_tool(name: str, args: dict[str, Any], _tok: Any) -> dict[str, Any]:
                nonlocal sq_call_count
                tool_calls_log.append((name, dict(args)))
                if name == "kb_context":
                    sq_call_count += 1
                    n_docs = 5 if sq_call_count == 1 else 6
                    added = pool.add_context_result(
                        str(args["vault"]),
                        "工程库",
                        {
                            "primary_hits": [
                                {
                                    "source": f"doc_r{sq_call_count}_{i}.md",
                                    "heading": f"节 {i}",
                                    "line_start": 1,
                                    "line_end": 10,
                                    "score": 20.0 - i,
                                    "windowed": (i == 0),
                                    "read_more": {"source": f"doc_r{sq_call_count}_0.md", "start": 80, "end": 120} if i == 0 else None,
                                    "content": med_snippet,
                                }
                                for i in range(n_docs)
                            ]
                        },
                    )
                    cits = [c for c, _ in added]
                    return {
                        "hits_count": len(cits),
                        "citations": cits,
                        "read_candidates": [
                            {
                                "vault_id": str(args["vault"]),
                                "source": f"doc_r{sq_call_count}_0.md",
                                "start": 80,
                                "end": 120,
                                "page_num": None,
                                "score": 20.0,
                                "kind": "read_more",
                            }
                        ],
                    }
                if name == "kb_read":
                    cit, _ = pool.add_read_result(
                        vault_id=str(args["vault"]),
                        vault_name="工程库",
                        source=str(args["source"]),
                        line_start=int(args.get("start") or 80),
                        line_end=int(args.get("end") or 120),
                        page_num=None,
                        text="第100行核心参数：3500 RPS。",
                    )
                    return {"hits_count": 1, "citations": [cit]}
                return {"hits_count": 0, "citations": []}

            custom_plan = {
                "title": "限流方案",
                "outline": ["一、结论"],
                "sub_questions": [
                    {"query": "限流参数", "focus_terms": ["RPS"]},
                    {"query": "熔断配置", "focus_terms": ["熔断"]},
                ],
            }
            events = list(
                deep_research_answer(
                    question="系统限流参数是多少？",
                    vault_catalog=[{"id": "eng", "name": "工程库"}],
                    execute_tool=exec_tool,
                    fallback_retrieve_all=lambda _q, _t: {},
                    get_evidence_snapshot=pool.snapshot,
                    research_plan=custom_plan,
                    history=[{"q": "旧问题", "a": "旧回答"}],
                    llm_runtime={
                        "protocol": "openai",
                        "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                        "model": "mock-dr",
                        "api_key": "sk-test",
                    },
                )
            )
        finally:
            srv.shutdown()
            srv.server_close()

        # Passed custom research_plan skips Stage 1 LLM call (only 1 LLM request for Stage 3!)
        self.assertEqual(len(requests_seen), 1)
        # Stage 2 triggered kb_read
        self.assertTrue(any(n == "kb_read" for n, _ in tool_calls_log))
        # Stage 3 dropped OOB [99] and aligned done.chars
        deltas = "".join(p for e, p in events if e == "delta")
        self.assertEqual(deltas, "报告结论：限流 3500 RPS [1]。")
        done = next(p for e, p in events if e == "done")
        self.assertEqual(done["chars"], len(deltas))
        self.assertTrue(done["evidence_truncated"])
        self.assertLess(done["evidence_kept_count"], len(pool.snapshot()[0]))
        # Stage 3 input obeyed 22k guard (history dropped first, then rebuilt via format_evidence_entry)
        sent_msgs = requests_seen[0]["messages"]
        self.assertEqual(len(sent_msgs), 2)  # system + user (history dropped)


if __name__ == "__main__":
    unittest.main()
