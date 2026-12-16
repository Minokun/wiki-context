from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from wiki_context.assistant import (
    AGENT_INPUT_TOKEN_GUARD,
    FIXED_NO_HIT_TEXT,
    CancelToken,
    ToolSupportCache,
    _compact_vault_catalog,
    _extract_citation_blocks,
    _format_turn_history_for_agent,
    _trim_pairs_to_budget,
    agent_answer,
    answer,
    build_agent_system_prompt,
    build_evidence_bundle,
    build_messages,
    deep_research_answer,
)
from wiki_context.assistant_tools import AgentToolExecutor, EvidencePool


def _start_mock_llm(reply_text: str = "综合结论 [1]。"):
    seen_requests: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
            seen_requests.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            chunk = {"choices": [{"index": 0, "delta": {"content": reply_text}, "finish_reason": None}]}
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.write(
                f"data: {json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n".encode("utf-8")
            )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, seen_requests


class TestPhase3AssistantHardening(unittest.TestCase):
    def test_answer_oversized_question_errors_before_retrieve_and_single_evidence_pretrim(self) -> None:
        called = False

        def fake_retrieve(_q: str, _terms: list[str] | None) -> dict[str, Any]:
            nonlocal called
            called = True
            return {"primary_hits": [{"source": "a.md", "content": "ok"}]}

        huge_q = "超长问题 " * 12000
        rt = {"protocol": "openai", "base_url": "http://127.0.0.1:9999/v1", "model": "mock-m", "api_key": "sk-test"}
        evs = list(answer(retrieve_fn=fake_retrieve, question=huge_q, llm_runtime=rt))
        self.assertFalse(called)
        self.assertEqual(evs[0][0], "error")
        self.assertNotIn(FIXED_NO_HIT_TEXT, str(evs))

        # Oversized retrieval payload trims BEFORE single evidence emit and preserves idx
        srv, reqs = _start_mock_llm("依据文档 [1]。")
        try:
            huge_block = "细节内容 " * 1500

            def big_retrieve(_q: str, _terms: list[str] | None) -> dict[str, Any]:
                return {
                    "primary_hits": [
                        {"source": f"doc_{i}.md", "content": f"条目 {i}: {huge_block}"}
                        for i in range(18)
                    ]
                }

            rt2 = {"protocol": "openai", "base_url": f"http://127.0.0.1:{srv.server_port}/v1", "model": "mock-m", "api_key": "sk-test"}
            evs2 = list(answer(retrieve_fn=big_retrieve, question="摘要？", history=[{"q": "旧Q", "a": "旧A"}], llm_runtime=rt2))
        finally:
            srv.shutdown()
            srv.server_close()

        ev_events = [p for n, p in evs2 if n == "evidence"]
        self.assertEqual(len(ev_events), 1)
        self.assertEqual(evs2[0][0], "evidence")
        kept = ev_events[0]["citations"]
        self.assertLess(len(kept), 18)
        for i, c in enumerate(kept):
            self.assertEqual(c["idx"], i)
        self.assertEqual(len(reqs), 1)

    def test_agent_round1_compacts_catalog_descriptions_before_dropping_vault_ids(self) -> None:
        verbose_cat = [
            {
                "id": f"v{i}",
                "name": f"Vault {i}",
                "docs": 100,
                "domain_profile": {
                    "domain": "领域描述 " * 40,
                    "entity_hints": [f"关键词{j}" for j in range(6)],
                    "query_tips": "检索提示 " * 40,
                    "exclusion_hint": "排除范围 " * 20,
                },
                "manual_description": "人工补充 " * 60,
            }
            for i in range(25)
        ]
        compacted = _compact_vault_catalog(verbose_cat, 2)
        self.assertEqual([v["id"] for v in compacted], [f"v{i}" for i in range(25)])
        self.assertLess(len(build_agent_system_prompt(compacted)), len(build_agent_system_prompt(verbose_cat)))

        # Oversized question rejected cleanly in agent_answer & deep_research_answer before Stage 1
        rt = {"protocol": "openai", "base_url": "http://127.0.0.1:9999/v1", "model": "mock-m", "api_key": "sk-test"}
        huge_q = "研究超长问题 " * 12000
        a_evs = list(
            agent_answer(
                question=huge_q,
                vault_catalog=[{"id": "v1", "name": "V1"}],
                execute_tool=lambda *_a: {},
                fallback_retrieve_all=lambda *_a: {},
                llm_runtime=rt,
            )
        )
        self.assertEqual(a_evs[0][0], "error")
        self.assertEqual(a_evs[0][1]["code"], "input_too_large")

        dr_evs = list(
            deep_research_answer(
                question=huge_q,
                vault_catalog=[{"id": "v1", "name": "V1"}],
                execute_tool=lambda *_a: {},
                fallback_retrieve_all=lambda *_a: {},
                llm_runtime=rt,
            )
        )
        self.assertEqual(dr_evs[0][0], "error")
        self.assertEqual(dr_evs[0][1]["code"], "input_too_large")

    def test_fallback_retrieve_all_round_robin_and_forced_kept_citations_without_mutating_pool(self) -> None:
        pool = EvidencePool()
        vmeta = {
            "v1": {"id": "v1", "name": "Vault 1", "kind": "local"},
            "v2": {"id": "v2", "name": "Vault 2", "kind": "local"},
        }

        def local_ctx(vid: str, _q: str, _ft: Any, _mt: int) -> dict[str, Any]:
            return {
                "primary_hits": [
                    {"source": f"{vid}_doc_{i}.md", "content": f"Content {vid} {i}", "score": 10.0 - i}
                    for i in range(3)
                ]
            }

        ex = AgentToolExecutor(
            pool=pool,
            vault_meta=vmeta,
            force_omit_query=False,
            local_context_fn=local_ctx,
        )
        fb = ex.fallback_retrieve_all("test query", CancelToken())
        cits = fb["citations"]
        self.assertEqual([c["vault_id"] for c in cits], ["v1", "v2", "v1", "v2", "v1", "v2"])

        # _run_forced_or_degraded on cached_unsupported ("degraded") trims pre-emit with round-robin
        srv, reqs = _start_mock_llm("降级回复 [1]。")
        try:
            big_snip = "长文本片段 " * 1200

            def big_fb(_q: str, _t: Any) -> dict[str, Any]:
                # Simulate build_evidence_bundle-style result without "snippet"
                hits_a = [{"source": f"a_{i}.md", "content": f"A{i}: {big_snip}"} for i in range(10)]
                return {"primary_hits": hits_a}

            cache = ToolSupportCache()
            rt = {"protocol": "openai", "base_url": f"http://127.0.0.1:{srv.server_port}/v1", "model": "mock-m", "api_key": "sk-test"}
            cache.mark_unsupported(rt["base_url"], rt["model"], "no tools")
            evs = list(
                agent_answer(
                    question="触发降级裁剪",
                    vault_catalog=[{"id": "v1", "name": "V1"}],
                    execute_tool=lambda *_a: {},
                    fallback_retrieve_all=big_fb,
                    llm_runtime=rt,
                    tool_support_cache=cache,
                )
            )
        finally:
            srv.shutdown()
            srv.server_close()

        ev_emits = [p for n, p in evs if n == "evidence"]
        done_meta = [p for n, p in evs if n == "done"][0]
        self.assertEqual(len(ev_emits), 1)
        self.assertTrue(done_meta["evidence_truncated"])
        self.assertEqual(len(ev_emits[0]["citations"]), done_meta["evidence_kept_count"])
        self.assertLess(done_meta["evidence_kept_count"], 10)
        self.assertEqual(len(reqs), 1)

    def test_stage3_round_robin_vaults_immutable_pool_and_non_snippet_fallback(self) -> None:
        # Verify _extract_citation_blocks handles build_evidence_bundle citations lacking "snippet"
        bundle_cits, bundle_text = build_evidence_bundle({
            "primary_hits": [{"source": "s1.md", "content": "No-snippet block text"}],
        })
        self.assertNotIn("snippet", bundle_cits[0])
        pairs = _extract_citation_blocks(bundle_cits, bundle_text)
        self.assertIn("No-snippet block text", pairs[0][1])

        # Stage 3 fair vault_id round-robin: v1 fills first 10 pool slots, v2 has 10 later slots.
        # Under 22k guard, kept_citations MUST retain items from BOTH v1 and v2 while pool remains unmutated.
        pool = EvidencePool()
        med_snip = "证据主体内容 " * 550

        srv, _reqs = _start_mock_llm("跨库结论 [1][2]。")
        try:
            def exec_tool(name: str, args: dict[str, Any], _t: Any) -> dict[str, Any]:
                vid = str(args["vault"])
                added = pool.add_context_result(
                    vid,
                    f"Vault {vid}",
                    {
                        "primary_hits": [
                            {"source": f"{vid}_{i}.md", "content": f"{vid}-{i}: {med_snip}", "score": 20.0 - i}
                            for i in range(6)
                        ]
                    },
                )
                return {"hits_count": len(added), "citations": [c for c, _ in added]}

            plan = {
                "title": "跨库测试",
                "outline": ["一、结论"],
                "sub_questions": [
                    {"query": "子问题1", "focus_terms": ["A"]},
                    {"query": "子问题2", "focus_terms": ["B"]},
                ],
            }
            evs = list(
                deep_research_answer(
                    question="跨库公平性测试",
                    vault_catalog=[{"id": "v1", "name": "V1"}, {"id": "v2", "name": "V2"}],
                    execute_tool=exec_tool,
                    fallback_retrieve_all=lambda *_a: {},
                    get_evidence_snapshot=pool.snapshot,
                    research_plan=plan,
                    llm_runtime={
                        "protocol": "openai",
                        "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                        "model": "mock-m",
                        "api_key": "sk-test",
                    },
                )
            )
        finally:
            srv.shutdown()
            srv.server_close()

        done = [p for n, p in evs if n == "done"][0]
        self.assertTrue(done["evidence_truncated"])
        kept_cits = done["kept_citations"]
        self.assertEqual(done["evidence_kept_count"], len(kept_cits))
        # EvidencePool itself stays immutable
        self.assertLess(len(kept_cits), len(pool.snapshot()[0]))
        kept_vaults = {c["vault_id"] for c in kept_cits}
        self.assertEqual(kept_vaults, {"v1", "v2"})

    def test_three_path_history_bounds_hq_and_stage1_stays_isolated(self) -> None:
        long_q = "超长历史提问 " * 200
        hist = [
            {
                "q": long_q,
                "a": "上一轮完整回答 " * 150,
                "status": "cancelled",
                "cited_sources": [{"vault_name": "K1", "source": "a.md", "heading": "H"}],
            }
        ]
        _sys_p, b_msgs = build_messages(question="当前", evidence_text="[1] e", history=hist)
        a_msgs = _format_turn_history_for_agent(hist)
        self.assertLessEqual(len(b_msgs[0]["content"]), 600)
        self.assertLessEqual(len(a_msgs[0]["content"]), 600)
        self.assertEqual(b_msgs[0]["content"], a_msgs[0]["content"])
        self.assertIn("中断", b_msgs[1]["content"])

        # Stage 1 research plan receives ZERO history prose
        srv, reqs = _start_mock_llm('{"title":"报告","outline":["一、核心"],"sub_questions":[{"query":"q1","focus_terms":["t1"]},{"query":"q2","focus_terms":["t2"]}]}')
        try:
            pool = EvidencePool()

            def exec_ok(name: str, args: dict[str, Any], _t: Any) -> dict[str, Any]:
                added = pool.add_context_result(
                    str(args["vault"]),
                    "V1",
                    {"primary_hits": [{"source": "d.md", "content": "Short hit", "score": 10.0}]},
                )
                return {"hits_count": len(added), "citations": [c for c, _ in added]}

            list(
                deep_research_answer(
                    question="规划隔离测试",
                    vault_catalog=[{"id": "v1", "name": "V1"}],
                    execute_tool=exec_ok,
                    fallback_retrieve_all=lambda *_a: {},
                    get_evidence_snapshot=pool.snapshot,
                    history=[{"q": "HISTORY_SECRET_Q", "a": "HISTORY_SECRET_A"}],
                    llm_runtime={
                        "protocol": "openai",
                        "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                        "model": "mock-m",
                        "api_key": "sk-test",
                    },
                )
            )
        finally:
            srv.shutdown()
            srv.server_close()

        stage1_req = json.dumps(reqs[0], ensure_ascii=False)
        stage3_req = json.dumps(reqs[-1], ensure_ascii=False)
        self.assertNotIn("HISTORY_SECRET", stage1_req)
        self.assertIn("HISTORY_SECRET", stage3_req)

    def test_trim_pairs_keeps_history_first_and_prioritizes_current_turn(self) -> None:
        pairs = [
            (
                {"n": i, "vault_id": "v1", "source": f"doc_{i}.md", "snippet": f"S{i} " + ("内容" * 40)},
                f"[{i}] (v1) doc_{i}.md\nS{i} " + ("内容" * 40),
            )
            for i in range(1, 61)
        ]

        def _measure(ev: str, keep_h: bool) -> int:
            return len(ev) + (500 if keep_h else 0)

        kept, _ev, use_hist, trunc = _trim_pairs_to_budget(
            pairs,
            target_cap=2200,
            measure_fn=_measure,
            round_robin_by_vault=True,
            preferred_ns={58, 59, 60},
        )
        self.assertTrue(use_hist)
        self.assertTrue(trunc)
        kept_ns = {int(c["n"]) for c in kept}
        self.assertTrue({58, 59, 60}.issubset(kept_ns))
        self.assertLess(len(kept), len(pairs))

    def test_agent_history_5_turns_head_tail_and_forced_preserves_history(self) -> None:
        hist = [
            {
                "q": f"问题{i}",
                "a": f"开头关键信息{i} " + ("填充正文" * 550) + f" 结尾核心结论{i}",
                "status": "done",
            }
            for i in range(1, 7)
        ]
        a_msgs = _format_turn_history_for_agent(hist)
        self.assertEqual(len(a_msgs), 10)  # 5 recent turns * 2 messages
        self.assertEqual(a_msgs[0]["content"], "问题2")
        self.assertIn("开头关键信息6", a_msgs[-1]["content"])
        self.assertIn("结尾核心结论6", a_msgs[-1]["content"])
        self.assertIn("前文中间已略", a_msgs[-1]["content"])
        self.assertLessEqual(len(a_msgs[-1]["content"]), 1600)

        # Simulate accumulated EvidencePool (>22k tokens) + max_rounds=1 forced synthesis
        pool = EvidencePool()
        big_snip = "历史累计证据片段内容 " * 140
        pool.add_context_result(
            "v1",
            "V1",
            {"primary_hits": [{"source": f"old_{i}.md", "content": big_snip} for i in range(45)]},
        )

        seen_requests: list[dict[str, Any]] = []
        call_idx = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                nonlocal call_idx
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}
                seen_requests.append(body)
                call_idx += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                if call_idx == 1:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "kb_context",
                                    "arguments": json.dumps({"vault": "v1", "question": "4C示例图"}, ensure_ascii=False),
                                },
                            }
                        ]
                    }
                    self.wfile.write(f"data: {json.dumps({'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})}\n\n".encode("utf-8"))
                    self.wfile.write(f"data: {json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]})}\n\n".encode("utf-8"))
                else:
                    self.wfile.write(
                        f"data: {json.dumps({'choices': [{'index': 0, 'delta': {'content': '基于当前4C图片结论 [46]。'}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode("utf-8")
                    )
                    self.wfile.write(f"data: {json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n".encode("utf-8"))

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def exec_tool(name: str, args: dict[str, Any], _tok: Any) -> dict[str, Any]:
                added = pool.add_context_result(
                    "v1",
                    "V1",
                    {"primary_hits": [{"source": "4C示例图.md", "content": "当前轮4C示例图证据内容"}]},
                )
                return {"hits_count": len(added), "citations": [c for c, _ in added], "tool_text": "[46] 4C示例图"}

            evs = list(
                agent_answer(
                    question="我说把图片提取出来显示",
                    vault_catalog=[{"id": "v1", "name": "V1"}],
                    execute_tool=exec_tool,
                    fallback_retrieve_all=lambda *_a: {},
                    get_evidence_snapshot=pool.snapshot,
                    history=[{"q": "上海103项目4C示例图在哪", "a": "前文已定位4C接触网标注规范含附图"}],
                    llm_runtime={
                        "protocol": "openai",
                        "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                        "model": "mock-m",
                        "api_key": "sk-test",
                    },
                    max_rounds=1,
                )
            )
        finally:
            srv.shutdown()
            srv.server_close()

        done = [p for k, p in evs if k == "done"][0]
        self.assertEqual(done["retrieval_mode"], "agent_forced")
        self.assertTrue(done["evidence_truncated"])
        forced_req_text = json.dumps(seen_requests[-1], ensure_ascii=False)
        self.assertIn("上海103项目4C示例图在哪", forced_req_text)
        self.assertIn("前文已定位4C接触网标注规范含附图", forced_req_text)
        self.assertIn("当前轮4C示例图证据内容", forced_req_text)

    def test_followup_agent_injects_prior_evidence_and_emits_referenced_citations_without_tools(self) -> None:
        from wiki_context.assistant import ToolSupportCache, agent_answer

        pool = EvidencePool()
        c1_res = pool.add_context_result(
            "v1",
            "弓网库",
            {
                "primary_hits": [
                    {
                        "source": "史料/4C.docx",
                        "heading": "C_CLSDXXJ",
                        "line_start": 10,
                        "line_end": 20,
                        "content": "#### C_CLSDXXJ\n吊弦线夹缺陷说明。\n[附图: image3.png]",
                        "visual_assets": ["image3.png"],
                    }
                ]
            },
        )
        c2_res = pool.add_context_result(
            "v1",
            "弓网库",
            {
                "primary_hits": [
                    {
                        "source": "史料/other.docx",
                        "heading": "OTHER",
                        "line_start": 1,
                        "line_end": 5,
                        "content": "无关条目内容。",
                        "visual_assets": ["image9.png"],
                    }
                ]
            },
        )
        self.assertEqual(len(c1_res), 1)
        self.assertEqual(len(c2_res), 1)
        n1 = int(c1_res[0][0]["n"])
        reply = f"#### C_CLSDXXJ\n吊弦线夹说明见 [{n1}]。\n\n![吊弦示例](wctx-asset://{n1}/image3.png)"
        srv, reqs = _start_mock_llm(reply)
        tool_calls = 0

        def _exec_tool(_n: str, _a: dict[str, Any], _t: Any) -> dict[str, Any]:
            nonlocal tool_calls
            tool_calls += 1
            return {"tool_text": "", "folded_summary": "", "hits_count": 0, "citations": []}

        try:
            rt = {
                "protocol": "openai",
                "base_url": f"http://127.0.0.1:{srv.server_port}/v1",
                "model": "mock-m",
                "api_key": "sk-test",
            }
            events = list(
                agent_answer(
                    question="把吊弦逐项图文展示",
                    vault_catalog=[{"id": "v1", "name": "弓网库", "kind": "local", "description": "4C规范"}],
                    execute_tool=_exec_tool,
                    fallback_retrieve_all=lambda _q, _t: {},
                    get_evidence_snapshot=pool.snapshot,
                    history=[{"q": "4C有哪些部件", "a": f"主要有吊弦线夹 [{n1}]。"}],
                    llm_runtime=rt,
                    tool_support_cache=ToolSupportCache(),
                    has_local_vault=True,
                )
            )
        finally:
            srv.server_close()

        self.assertEqual(tool_calls, 0)
        sent_user = reqs[0]["messages"][-1]["content"]
        self.assertIn("<prior_evidence>", sent_user)
        self.assertIn(f"[附图: image3.png -> 展示原图请直接粘贴: ![image3.png](wctx-asset://{n1}/image3.png)]", sent_user)
        sys_p = build_agent_system_prompt([{"id": "v1", "name": "弓网库", "kind": "local", "description": "desc"}])
        self.assertNotIn("`[n]`", sys_p)
        self.assertNotIn("`[1]`", sys_p)
        done = [p for e, p in events if e == "done"][0]
        self.assertEqual(done["retrieval_mode"], "no_retrieval_followup")
        self.assertEqual(done["tool_calls"], 0)
        ev_events = [p for e, p in events if e == "evidence"]
        self.assertEqual(len(ev_events), 1)
        emitted_ns = [int(c["n"]) for c in ev_events[0]["citations"]]
        self.assertEqual(emitted_ns, [n1])


if __name__ == "__main__":
    unittest.main()
